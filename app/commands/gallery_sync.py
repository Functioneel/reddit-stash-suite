from collections import defaultdict

from app.commands.download_post import post_photographer
from app.commands.import_reddit import media_kind
from app.commands.placeholders import ensure_companion_scenes, placeholder_scene_ids, update_gallery_scenes_after_download
from app.database.database import SessionLocal
from app.database.models import DownloadedFile, RedditSource
from app.stash.client import StashClient, StashError


def _is_not_found(error):
    return "not found" in str(error).lower()


def performer_map(db):
    """Lowercase source name -> Stash performer ID."""
    return {
        source.source_name.strip().lower(): str(source.performer_id)
        for source in db.query(RedditSource)
        .filter(RedditSource.performer_id.isnot(None), RedditSource.paused.isnot(True))
        .all()
        if source.source_name
    }


def run(config):
    """One Stash gallery per Reddit post with images, titled after the post and linked to the performer."""
    dry_run = bool(config.get("dry_run"))
    if dry_run:
        print("DRY RUN enabled")

    stash = StashClient.from_config(config)
    db = SessionLocal()

    created = updated = images_added = scenes_added = performers_linked = skipped = 0

    try:
        performers = performer_map(db)

        post_files = defaultdict(list)
        for file in db.query(DownloadedFile).all():
            if file.post and (file.image_id is not None or file.scene_id is not None):
                post_files[file.reddit_post_id].append(file)

        if not post_files:
            print("No Reddit media to sync")
            return {"galleries_created": 0, "gallery_images_added": 0, "gallery_scenes_added": 0}

        gallery_map = stash.get_reddit_gallery_map()
        gallery_images = defaultdict(set)
        valid_image_ids = set()
        image_tags = {}
        image_photographers = {}
        for image in stash.get_images(config["downloads"]["root"]):
            image_id = str(image["id"])
            valid_image_ids.add(image_id)
            image_tags[image_id] = {str(tag["id"]) for tag in image.get("tags") or []}
            image_photographers[image_id] = image.get("photographer")
            for gallery in image.get("galleries") or []:
                gallery_images[str(gallery["id"])].add(image_id)

        scene_tags = {}
        for gallery in gallery_map.values():
            for scene in gallery.get("scenes") or []:
                scene_tags[str(scene["id"])] = {str(tag["id"]) for tag in scene.get("tags") or []}

        print(f"Posts with media: {len(post_files)}, existing Reddit galleries: {len(gallery_map)}")

        for files in post_files.values():
            post = files[0].post
            if not post.url:
                skipped += 1
                continue

            title = post.title or post.reddit_id
            photographer = post_photographer(post)
            performer_id = performers.get((post.source or "").strip().lower())

            # Drop stale image references left behind by externally deleted/partially pruned media.
            for file in files:
                if (
                    file.image_id is not None
                    and media_kind(file.path) == "image"
                    and str(file.image_id) not in valid_image_ids
                ):
                    print(f"Image {file.image_id} no longer exists in Stash, re-import next sync: {file.path}")
                    file.image_id = None
                    file.gallery_id = None
                    file.stash_imported = False
                    file.performer_linked = False
                    if not dry_run:
                        db.commit()
            image_ids = sorted({str(f.image_id) for f in files if f.image_id is not None} & valid_image_ids)
            scene_ids = sorted({str(f.scene_id) for f in files if f.scene_id is not None})
            if not image_ids and not scene_ids:
                skipped += 1
                continue

            gallery = gallery_map.get(post.url)
            if gallery:
                gallery_id = str(gallery["id"])
                if gallery.get("title") != title:
                    if not dry_run:
                        stash.update_gallery_title(gallery_id, title)
                        gallery["title"] = title
                    updated += 1
            else:
                print(f"Creating gallery: {title}")
                gallery_id = None
                if not dry_run:
                    gallery_id = str(
                        stash.create_gallery(
                            title,
                            post.url,
                            photographer=photographer,
                            performer_ids=[performer_id] if performer_id else None,
                        )
                    )
                    gallery = {
                        "id": gallery_id,
                        "title": title,
                        "urls": [post.url],
                        "photographer": photographer,
                        "performers": [{"id": performer_id}] if performer_id else [],
                        "tags": [],
                        "scenes": [],
                    }
                    gallery_map[post.url] = gallery
                created += 1

            missing = [i for i in image_ids if i not in gallery_images.get(gallery_id, set())]
            if missing:
                if not dry_run:
                    try:
                        stash.add_gallery_images(gallery_id, missing)
                    except Exception as error:
                        print(f"Failed to add {len(missing)} images to gallery {gallery_id}: {error}")
                        skipped += 1
                        continue
                    gallery_images[gallery_id].update(missing)
                images_added += len(missing)

            companion_ids = []
            if gallery_id and not dry_run and image_ids:
                companion_ids = ensure_companion_scenes(stash, gallery, title, post.url, image_ids)

            placeholders = placeholder_scene_ids(gallery)
            if gallery_id and not dry_run and (scene_ids or placeholders or companion_ids):
                try:
                    existing_scenes = {str(s["id"]) for s in gallery.get("scenes") or []}
                    if set(scene_ids) - existing_scenes:
                        scenes_added += 1
                    update_gallery_scenes_after_download(stash, gallery, gallery_id, scene_ids, companion_ids)
                    real_existing = existing_scenes - placeholders
                    kept_ids = sorted(real_existing | set(scene_ids) | set(companion_ids))
                    gallery["scenes"] = [
                        {
                            "id": sid,
                            "files": [{"id": "kept"}],
                            "urls": [],
                            "tags": [{"id": tag_id} for tag_id in sorted(scene_tags.get(sid, set()))],
                        }
                        for sid in kept_ids
                    ]
                except Exception as error:
                    print(f"Failed to update scenes of gallery {gallery_id}: {error}")

            linked_ids = {str(p["id"]) for p in (gallery or {}).get("performers") or []}
            if performer_id and gallery_id and not dry_run and performer_id not in linked_ids:
                if stash.add_performer("gallery", gallery_id, performer_id, existing=linked_ids) in ("added", "exists"):
                    performers_linked += 1
                    linked_ids.add(performer_id)
                    gallery.setdefault("performers", []).append({"id": performer_id})

            favorite_tag = next(
                (
                    tag
                    for tag in (gallery or {}).get("tags") or []
                    if str(tag.get("name") or "").lower() == "favorite"
                ),
                None,
            )
            if favorite_tag and gallery_id and not dry_run:
                favorite_id = str(favorite_tag["id"])
                for file in files:
                    try:
                        if file.image_id is not None:
                            image_id = str(file.image_id)
                            known = image_tags.setdefault(image_id, set())
                            if favorite_id not in known:
                                result = stash.add_tag("image", image_id, favorite_id, existing=known)
                                if result in ("added", "exists"):
                                    known.add(favorite_id)
                        if file.scene_id is not None:
                            scene_id = str(file.scene_id)
                            known = scene_tags.setdefault(scene_id, set())
                            if favorite_id not in known:
                                result = stash.add_tag("scene", scene_id, favorite_id, existing=known)
                                if result in ("added", "exists"):
                                    known.add(favorite_id)
                    except StashError as error:
                        if _is_not_found(error):
                            if file.image_id is not None and media_kind(file.path) == "image":
                                file.image_id = None
                            if file.scene_id is not None and media_kind(file.path) == "video":
                                file.scene_id = None
                            file.stash_imported = False
                            file.performer_linked = False
                            db.commit()
                        print(f"Could not apply Favorite tag to {file.path}: {error}")

            if photographer and gallery_id and not dry_run:
                if (gallery or {}).get("photographer") != photographer:
                    try:
                        stash.update_gallery_photographer(gallery_id, photographer)
                        gallery["photographer"] = photographer
                    except StashError as error:
                        print(f"Could not set photographer of gallery {gallery_id}: {error}")
                for file in files:
                    if file.image_id is not None:
                        image_id = str(file.image_id)
                        if image_photographers.get(image_id) == photographer:
                            continue
                        try:
                            stash.update_image_photographer(image_id, photographer)
                            image_photographers[image_id] = photographer
                        except StashError as error:
                            if _is_not_found(error):
                                file.image_id = None
                                file.stash_imported = False
                                file.performer_linked = False
                                db.commit()
                            print(f"Could not set photographer of image {image_id}: {error}")

            if gallery_id and not dry_run:
                for file in files:
                    if file.gallery_id != int(gallery_id):
                        file.gallery_id = int(gallery_id)

        db.commit()

    finally:
        db.close()

    print(
        f"Galleries created: {created}, retitled: {updated}, images added: {images_added}, "
        f"scene links added: {scenes_added}, performers linked: {performers_linked}, skipped: {skipped}"
    )
    return {"galleries_created": created, "gallery_images_added": images_added, "gallery_scenes_added": scenes_added}
