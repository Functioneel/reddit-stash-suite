"""Retention for downloaded Reddit posts.

Keep the newest `retention.max_posts` posts (default 500). Older posts are deleted from Stash and
disk unless one of their Stash scenes/images has an o_counter of at least `retention.keep_ocount`
(default 1). Deleted posts stay in the agent database (marked deleted) so scans do not re-download
them.
"""

import os
from collections import defaultdict
from datetime import datetime

from app.commands.placeholders import placeholder_scene_ids
from app.database.database import SessionLocal
from app.database.models import DownloadedFile, RedditPost
from app.runtime import ui_settings
from app.stash.client import StashClient, StashError


def _sort_key(post):
    return (post.posted_at or post.created_at or datetime.min, post.id or 0)


def _is_marked(files, keep_ocount, scene_counters, image_counters):
    if scene_counters is None or image_counters is None:
        # If Stash cannot answer, keep the post rather than deleting marked content.
        return True
    for file in files:
        if file.scene_id is not None:
            value = scene_counters.get(str(file.scene_id))
            if value is not None and value >= keep_ocount:
                return True
        if file.image_id is not None:
            value = image_counters.get(str(file.image_id))
            if value is not None and value >= keep_ocount:
                return True
    return False


def _is_missing_error(error):
    text = str(error or "").lower()
    return "not found" in text or "does not exist" in text


def _load_o_counters(stash, files):
    scene_ids = {str(file.scene_id) for file in files if file.scene_id is not None}
    image_ids = {str(file.image_id) for file in files if file.image_id is not None}
    try:
        return stash.get_o_counters("scene", scene_ids), stash.get_o_counters("image", image_ids)
    except StashError as exc:
        print(f"Retention: could not read O Count from Stash, keeping older downloaded posts: {exc}")
        return None, None


def _remove_file(path, root):
    """Remove a downloaded file and empty parent folders. Returns False if it still exists."""
    if not path:
        return True
    path_abs = os.path.abspath(path)
    root_abs = os.path.abspath(root)
    try:
        if os.path.commonpath([root_abs, path_abs]) != root_abs:
            return True
        if os.path.isfile(path_abs):
            os.remove(path_abs)
    except OSError as exc:
        print(f"Retention: could not remove file {path}: {exc}")
        return not os.path.exists(path_abs)
    try:
        folder = os.path.dirname(path_abs)
        while folder and os.path.abspath(folder) != root_abs and os.path.commonpath([root_abs, folder]) == root_abs:
            try:
                os.rmdir(folder)
            except OSError:
                break
            folder = os.path.dirname(folder)
    except OSError:
        pass
    return not os.path.exists(path_abs)


def _delete_post_media(stash, files, root, gallery_info=None):
    """Delete a post's Stash objects and files in one batched Stash mutation. Returns True on success."""
    scenes = sorted({str(file.scene_id) for file in files if file.scene_id is not None})
    images = sorted({str(file.image_id) for file in files if file.image_id is not None})
    galleries = sorted({str(file.gallery_id) for file in files if file.gallery_id is not None})
    operations = []
    ok = True

    for gallery_id in galleries:
        gallery_scenes = None
        if gallery_info and str(gallery_info.get("id")) == gallery_id:
            gallery_scenes = gallery_info.get("scenes") or []
        else:
            try:
                gallery_scenes = stash.get_gallery_scenes(gallery_id) or []
            except StashError as exc:
                ok = False
                print(f"Retention: could not delete gallery {gallery_id}: {exc}")
                continue
        for scene in gallery_scenes:
            # Delete agent-created fileless placeholder / Climax companion scenes.
            if not (scene.get("files") or []) and scene.get("urls"):
                operations.append(
                    {
                        "field": "sceneDestroy",
                        "input_type": "SceneDestroyInput",
                        "input": {"id": str(scene["id"]), "delete_file": False, "delete_generated": True},
                        "select": None,
                    }
                )
        operations.append(
            {
                "field": "galleryDestroy",
                "input_type": "GalleryDestroyInput",
                "input": {"ids": [gallery_id], "delete_file": False, "delete_generated": True},
                "select": None,
            }
        )

    for scene_id in scenes:
        operations.append(
            {
                "field": "sceneDestroy",
                "input_type": "SceneDestroyInput",
                "input": {"id": scene_id, "delete_file": True, "delete_generated": True},
                "select": None,
            }
        )
    for image_id in images:
        operations.append(
            {
                "field": "imageDestroy",
                "input_type": "ImageDestroyInput",
                "input": {"id": image_id, "delete_file": True, "delete_generated": True},
                "select": None,
            }
        )

    if operations:
        try:
            results = stash.mutate_batch(operations)
            for result in results:
                if not result.get("ok"):
                    if _is_missing_error(result.get("error")):
                        # Already deleted (e.g. a previous partial attempt or external cleanup).
                        continue
                    ok = False
                    print(f"Retention: could not delete Stash object: {result.get('error')}")
        except StashError as exc:
            ok = False
            print(f"Retention: could not delete Stash objects: {exc}")

    # Stash removes files it owns; clean up anything it did not (not imported / already missing in Stash).
    for file in files:
        if not _remove_file(file.path, root):
            ok = False
    return ok


def _delete_placeholder_post(stash, post, galleries=None):
    """Delete a not-yet-downloaded post's placeholder gallery and any fileless placeholder scenes."""
    if not post.url:
        return True
    try:
        gallery = galleries.get(post.url) if galleries is not None else stash.find_gallery_by_url(post.url, light=True)
    except StashError as exc:
        print(f"Retention: could not look up placeholder gallery for {post.url}: {exc}")
        return False
    if gallery is None:
        return True

    operations = []
    placeholders = placeholder_scene_ids(gallery)
    for scene_id in sorted(placeholders):
        operations.append(
            {
                "field": "sceneDestroy",
                "input_type": "SceneDestroyInput",
                "input": {"id": str(scene_id), "delete_file": False, "delete_generated": True},
                "select": None,
            }
        )
    operations.append(
        {
            "field": "galleryDestroy",
            "input_type": "GalleryDestroyInput",
            "input": {"ids": [str(gallery["id"])], "delete_file": False, "delete_generated": True},
            "select": None,
        }
    )
    try:
        results = stash.mutate_batch(operations)
    except StashError as exc:
        print(f"Retention: could not delete placeholder gallery {gallery['id']}: {exc}")
        return False
    if not all(result.get("ok") for result in results):
        for result in results:
            if not result.get("ok"):
                print(f"Retention: could not delete placeholder of {post.url}: {result.get('error')}")
        return False
    return True


def _delete_placeholders_batch(stash, posts, galleries, result, dry_run, db):
    """Delete several old placeholder posts with two GraphQL batches (scenes, galleries)."""
    if dry_run:
        for post in posts:
            print(f"DRY RUN - would delete old placeholder post: {post.title or post.url}")
            result["posts_would_delete"] += 1
        return
    if galleries is None:
        result["posts_delete_failed"] += len(posts)
        return

    scene_ops = []
    scene_owners = []
    gallery_ops = []
    gallery_owners = []
    missing_gallery = []
    missing_ids = set()

    for post in posts:
        if not post.url:
            missing_gallery.append((post, True))
            continue
        gallery = galleries.get(post.url)
        if gallery is None:
            missing_gallery.append((post, True))
            continue
        for scene_id in sorted(placeholder_scene_ids(gallery)):
            scene_ops.append(
                {
                    "field": "sceneDestroy",
                    "input_type": "SceneDestroyInput",
                    "input": {"id": str(scene_id), "delete_file": False, "delete_generated": True},
                    "select": None,
                }
            )
            scene_owners.append(post)
        gallery_ops.append(
            {
                "field": "galleryDestroy",
                "input_type": "GalleryDestroyInput",
                "input": {"ids": [str(gallery["id"])], "delete_file": False, "delete_generated": True},
                "select": None,
            }
        )
        gallery_owners.append(post)

    failed = set()
    try:
        if scene_ops:
            for post, op_result in zip(scene_owners, stash.mutate_batch(scene_ops), strict=False):
                if not op_result.get("ok") and not _is_missing_error(op_result.get("error")):
                    failed.add(post.id)
                    print(
                        f"Retention: could not delete placeholder scene of {post.title or post.url}: "
                        f"{op_result.get('error')}"
                    )
        if gallery_ops:
            for post, op_result in zip(gallery_owners, stash.mutate_batch(gallery_ops), strict=False):
                if not op_result.get("ok") and not _is_missing_error(op_result.get("error")):
                    failed.add(post.id)
                    print(
                        f"Retention: could not delete placeholder gallery of {post.title or post.url}: "
                        f"{op_result.get('error')}"
                    )
    except StashError as exc:
        print(f"Retention: could not delete placeholder galleries: {exc}")
        result["posts_delete_failed"] += len(posts)
        return

    for post, _ok in missing_gallery:
        missing_ids.add(post.id)
        post.deleted = True
        result["posts_deleted"] += 1
        result["placeholder_posts_deleted"] += 1
        print(f"Deleted old placeholder post: {post.title or post.url}")
    for post in posts:
        if post.id in missing_ids:
            continue
        if post.id in failed:
            result["posts_delete_failed"] += 1
            print(f"Retention: keeping placeholder for retry: {post.title or post.url}")
            continue
        post.deleted = True
        result["posts_deleted"] += 1
        result["placeholder_posts_deleted"] += 1
        print(f"Deleted old placeholder post: {post.title or post.url}")
    db.commit()


def run(config, dry_run=None):
    retention = ui_settings.retention_settings(config)
    max_posts = int(retention.get("max_posts") or 0)
    keep_ocount = int(retention.get("keep_ocount") or 1)
    if dry_run is None:
        dry_run = bool(config.get("dry_run"))
    result = {
        "posts_kept_recent": 0,
        "posts_kept_marked": 0,
        "posts_deleted": 0,
        "placeholder_posts_deleted": 0,
        "posts_would_delete": 0,
        "posts_delete_failed": 0,
    }
    if max_posts <= 0:
        return result

    stash = StashClient.from_config(config)
    root = config["downloads"]["root"]
    db = SessionLocal()

    try:
        # Include pending placeholder posts too, so External media only mode is pruned as well.
        posts = db.query(RedditPost).filter(RedditPost.deleted.isnot(True)).all()
        posts.sort(key=_sort_key, reverse=True)

        recent = posts[:max_posts]
        older = posts[max_posts:]
        result["posts_kept_recent"] = len(recent)
        if not older:
            return result

        older_ids = [post.id for post in older if post.id is not None]
        files_by_post = defaultdict(list)
        if older_ids:
            for file in db.query(DownloadedFile).filter(DownloadedFile.reddit_post_id.in_(older_ids)).all():
                files_by_post[file.reddit_post_id].append(file)

        downloaded_older = [post for post in older if post.downloaded]
        counters_ready = False
        scene_counters = image_counters = None
        if keep_ocount > 0 and downloaded_older:
            all_older_files = [file for post in downloaded_older for file in files_by_post.get(post.id, [])]
            scene_counters, image_counters = _load_o_counters(stash, all_older_files)
            counters_ready = True

        has_placeholder_older = any(not post.downloaded for post in older)
        galleries = None
        if has_placeholder_older and not dry_run:
            try:
                galleries = stash.get_reddit_gallery_map(light=True)
            except StashError as exc:
                print(f"Retention: could not load placeholder galleries: {exc}")
                galleries = None

        print(
            f"Retention: {len(posts)} posts ({sum(1 for p in posts if p.downloaded)} downloaded, "
            f"{sum(1 for p in posts if not p.downloaded)} placeholder), keeping newest {len(recent)}, "
            f"checking {len(older)} older"
        )

        # Group old placeholders so they can be deleted with batched Stash mutations.
        placeholder_posts = []
        for post in reversed(older):
            if not post.downloaded:
                placeholder_posts.append(post)
                continue

            files = files_by_post.get(post.id, [])
            if keep_ocount > 0:
                if not counters_ready or _is_marked(files, keep_ocount, scene_counters, image_counters):
                    # Bulk lookup failed or a file is marked: keep the post conservatively.
                    result["posts_kept_marked"] += 1
                    continue

            if dry_run:
                print(f"DRY RUN - would delete old Reddit post: {post.title or post.url}")
                result["posts_would_delete"] += 1
                continue

            gallery_info = galleries.get(post.url) if galleries is not None and post.url else None
            if not _delete_post_media(stash, files, root, gallery_info=gallery_info):
                # Keep the post and its file rows so the next run retries; do not mark it deleted.
                result["posts_delete_failed"] += 1
                print(f"Retention: keeping post for retry (Stash/file deletion failed): {post.title or post.url}")
                continue

            db.query(DownloadedFile).filter(DownloadedFile.reddit_post_id == post.id).delete(synchronize_session=False)
            post.deleted = True
            post.downloaded = True
            db.commit()
            result["posts_deleted"] += 1
            print(f"Deleted old Reddit post: {post.title or post.url}")

        if placeholder_posts:
            _delete_placeholders_batch(stash, placeholder_posts, galleries, result, dry_run, db)

        if dry_run:
            print(f"DRY RUN - would delete {result['posts_would_delete']} old post(s)")
        else:
            print(
                f"Retention done: deleted {result['posts_deleted']}, "
                f"kept {result['posts_kept_marked']} marked old post(s), "
                f"failed: {result['posts_delete_failed']}"
            )
        return result
    except Exception:
        db.rollback()
        raise
    finally:
        db.close()
