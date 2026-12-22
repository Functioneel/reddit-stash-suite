"""Retention for downloaded Reddit posts.

Keep the newest `retention.max_posts` posts (default 500). Older posts are deleted from Stash and
disk unless one of their Stash scenes/images has an o_counter of at least `retention.keep_ocount`
(default 1). Deleted posts stay in the agent database (marked deleted) so scans do not re-download
them.
"""

import os
from datetime import datetime

from app.database.database import SessionLocal
from app.database.models import DownloadedFile, RedditPost
from app.runtime import ui_settings
from app.stash.client import StashClient, StashError



def _sort_key(post):
    return (post.posted_at or post.created_at or datetime.min, post.id or 0)


def _is_marked(stash, files, keep_ocount):
    scene_ids = {str(file.scene_id) for file in files if file.scene_id is not None}
    image_ids = {str(file.image_id) for file in files if file.image_id is not None}
    for scene_id in scene_ids:
        try:
            if stash.get_o_counter("scene", scene_id) >= keep_ocount:
                return True
        except StashError:
            # If Stash cannot answer, keep the post rather than deleting marked content.
            return True
    for image_id in image_ids:
        try:
            if stash.get_o_counter("image", image_id) >= keep_ocount:
                return True
        except StashError:
            return True
    return False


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


def _delete_post_media(stash, files, root):
    """Delete a post's Stash objects and files. Returns True only if everything succeeded."""
    scenes = {str(file.scene_id) for file in files if file.scene_id is not None}
    images = {str(file.image_id) for file in files if file.image_id is not None}
    galleries = {str(file.gallery_id) for file in files if file.gallery_id is not None}
    ok = True

    for gallery_id in galleries:
        try:
            stash.destroy_gallery(gallery_id)
        except StashError as exc:
            ok = False
            print(f"Retention: could not delete gallery {gallery_id}: {exc}")
    for scene_id in scenes:
        try:
            stash.destroy_scene(scene_id, delete_file=True)
        except StashError as exc:
            ok = False
            print(f"Retention: could not delete scene {scene_id}: {exc}")
    for image_id in images:
        try:
            stash.destroy_image(image_id, delete_file=True)
        except StashError as exc:
            ok = False
            print(f"Retention: could not delete image {image_id}: {exc}")

    # Stash removes files it owns; clean up anything it did not (not imported / already missing in Stash).
    for file in files:
        if not _remove_file(file.path, root):
            ok = False
    return ok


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
        "posts_would_delete": 0,
        "posts_delete_failed": 0,
    }
    if max_posts <= 0:
        return result

    stash = StashClient.from_config(config)
    root = config["downloads"]["root"]
    db = SessionLocal()

    try:
        posts = (
            db.query(RedditPost)
            .filter(RedditPost.downloaded.is_(True), RedditPost.deleted.isnot(True))
            .all()
        )
        posts.sort(key=_sort_key, reverse=True)

        recent = posts[:max_posts]
        older = posts[max_posts:]
        result["posts_kept_recent"] = len(recent)
        if not older:
            return result

        print(f"Retention: {len(posts)} downloaded posts, keeping newest {len(recent)}, checking {len(older)} older")
        for post in reversed(older):
            files = db.query(DownloadedFile).filter_by(reddit_post_id=post.id).all()
            if keep_ocount > 0 and _is_marked(stash, files, keep_ocount):
                result["posts_kept_marked"] += 1
                continue

            if dry_run:
                print(f"DRY RUN - would delete old Reddit post: {post.title or post.url}")
                result["posts_would_delete"] += 1
                continue

            if not _delete_post_media(stash, files, root):
                # Keep the post and its file rows so the next run retries; do not mark it deleted.
                result["posts_delete_failed"] += 1
                print(f"Retention: keeping post for retry (Stash/file deletion failed): {post.title or post.url}")
                continue

            for file in files:
                db.delete(file)
            post.deleted = True
            post.downloaded = True
            db.commit()
            result["posts_deleted"] += 1
            print(f"Deleted old Reddit post: {post.title or post.url}")

        if dry_run:
            print(f"DRY RUN - would delete {result['posts_would_delete']} old post(s)")
        else:
            print(
                f"Retention done: deleted {result['posts_deleted']}, kept {result['posts_kept_marked']} marked old post(s), "
                f"failed: {result['posts_delete_failed']}"
            )
        return result
    except Exception:
        db.rollback()
        raise
    finally:
        db.close()
