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

        gallery_map = stash.get_reddit_gallery_map()
        gallery_images = defaultdict(set)
        valid_image_ids = set()
        for image in stash.get_images(config["downloads"]["root"]):
            valid_image_ids.add(str(image["id"]))
            for gallery in image.get("galleries") or []:
                gallery_images[str(gallery["id"])].add(str(image["id"]))

        print(f"Posts with media: {len(post_files)}, existing Reddit galleries: {len(gallery_map)}")

        for files in post_files.values():
            post = files[0].post
            if not post.url:
                skipped += 1
                continue

            title = post.title or post.reddit_id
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
                    updated += 1
            else:
                print(f"Creating gallery: {title}")
                gallery_id = None if dry_run else str(stash.create_gallery(title, post.url))
                if gallery_id:
                    gallery_map[post.url] = {"id": gallery_id, "title": title, "performers": [], "scenes": []}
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
                    existing_scenes = {str(s["id"]) for s in (gallery or {}).get("scenes") or []}
                    if set(scene_ids) - existing_scenes:
                        scenes_added += 1
                    update_gallery_scenes_after_download(stash, gallery, gallery_id, scene_ids, companion_ids)
                    if gallery is not None:
                        real_existing = existing_scenes - placeholders
                        gallery["scenes"] = [
                            {"id": sid, "files": [{"id": "kept"}], "urls": []}
                            for sid in sorted(real_existing | set(scene_ids) | set(companion_ids))
                        ]
                except Exception as error:
                    print(f"Failed to update scenes of gallery {gallery_id}: {error}")

            performer_id = performers.get((post.source or "").strip().lower())
            linked_ids = {str(p["id"]) for p in (gallery or {}).get("performers") or []}
            if performer_id and gallery_id and not dry_run and performer_id not in linked_ids:
                if stash.add_performer("gallery", gallery_id, performer_id) == "added":
                    performers_linked += 1
                    gallery_map[post.url].setdefault("performers", []).append({"id": performer_id})

            favorite_tag = next(
                (
                    tag
                    for tag in (gallery or {}).get("tags") or []
                    if str(tag.get("name") or "").lower() == "favorite"
                ),
                None,
            )
            if favorite_tag and gallery_id and not dry_run:
                for file in files:
                    try:
                        if file.image_id is not None:
                            stash.add_tag("image", file.image_id, favorite_tag["id"])
                        if file.scene_id is not None:
                            stash.add_tag("scene", file.scene_id, favorite_tag["id"])
                    except StashError as error:
                        if _is_not_found(error):
                            file.image_id = None
                            file.stash_imported = False
                            file.performer_linked = False
                            db.commit()
                        print(f"Could not apply Favorite tag to {file.path}: {error}")

            photographer = post_photographer(post)
            if photographer and gallery_id and not dry_run:
                if (gallery or {}).get("photographer") != photographer:
                    try:
                        stash.update_gallery_photographer(gallery_id, photographer)
                        gallery_map.setdefault(post.url, {}).setdefault("photographer", photographer)
                        gallery_map[post.url]["photographer"] = photographer
                    except StashError as error:
                        print(f"Could not set photographer of gallery {gallery_id}: {error}")
                for file in files:
                    if file.image_id is not None:
                        try:
                            stash.update_image_photographer(str(file.image_id), photographer)
                        except StashError as error:
                            if _is_not_found(error):
                                file.image_id = None
                                file.stash_imported = False
                                file.performer_linked = False
                                db.commit()
                            print(f"Could not set photographer of image {file.image_id}: {error}")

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
