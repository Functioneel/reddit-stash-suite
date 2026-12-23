from collections import defaultdict
from types import SimpleNamespace

from sqlalchemy import or_

from app.commands.download_post import post_photographer
from app.commands.import_reddit import media_kind
from app.commands.placeholders import placeholder_scene_ids
from app.database.database import SessionLocal
from app.database.models import DownloadedFile, RedditPost, RedditSource
from app.stash.client import StashClient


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


def _gallery_create_op(title, url, photographer, performer_id):
    payload = {"title": title, "urls": [url]}
    if photographer:
        payload["photographer"] = photographer
    if performer_id:
        payload["performer_ids"] = [str(performer_id)]
    return {"field": "galleryCreate", "input_type": "GalleryCreateInput", "input": payload}


class _BatchFailure(Exception):
    pass


def _run_batch(stash, operations):
    if not operations:
        return []
    return stash.mutate_batch(operations)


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

        rows = (
            db.query(
                DownloadedFile.id.label("file_id"),
                DownloadedFile.reddit_post_id.label("reddit_post_id"),
                DownloadedFile.path.label("path"),
                DownloadedFile.image_id.label("image_id"),
                DownloadedFile.scene_id.label("scene_id"),
                DownloadedFile.gallery_id.label("file_gallery_id"),
                RedditPost.id.label("post_id"),
                RedditPost.reddit_id.label("reddit_id"),
                RedditPost.url.label("post_url"),
                RedditPost.title.label("post_title"),
                RedditPost.author.label("post_author"),
                RedditPost.source.label("post_source"),
            )
            .join(RedditPost, DownloadedFile.reddit_post_id == RedditPost.id)
            .filter(or_(DownloadedFile.image_id.isnot(None), DownloadedFile.scene_id.isnot(None)))
            .order_by(DownloadedFile.id)
            .all()
        )
        post_groups = {}
        for row in rows:
            if row.reddit_post_id not in post_groups:
                post_groups[row.reddit_post_id] = {
                    "post": SimpleNamespace(
                        id=row.post_id,
                        reddit_id=row.reddit_id,
                        url=row.post_url,
                        title=row.post_title,
                        author=row.post_author,
                        source=row.post_source,
                    ),
                    "files": [],
                }
            post_groups[row.reddit_post_id]["files"].append(
                {
                    "id": row.file_id,
                    "path": row.path,
                    "image_id": row.image_id,
                    "scene_id": row.scene_id,
                    "gallery_id": row.file_gallery_id,
                }
            )

        if not post_groups:
            print("No Reddit media to sync")
            return {"galleries_created": 0, "gallery_images_added": 0, "gallery_scenes_added": 0}

        # Release the read transaction before the long Stash phase; writes happen in phase 4.
        db.rollback()

        gallery_map = stash.get_reddit_gallery_map()
        gallery_images = defaultdict(set)
        valid_image_ids = set()
        image_tags = {}
        image_photographers = {}
        for image in stash.get_images(config["downloads"]["root"], mode="gallery_sync"):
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

        print(f"Posts with media: {len(post_groups)}, existing Reddit galleries: {len(gallery_map)}")

        # ---- Phase 1: pre-create missing galleries in batches ----
        to_create = []
        post_plan = []
        for post_group in post_groups.values():
            post = post_group["post"]
            if not post.url:
                skipped += 1
                continue
            title = post.title or post.reddit_id
            photographer = post_photographer(post)
            performer_id = performers.get((post.source or "").strip().lower())
            gallery = gallery_map.get(post.url)
            if gallery is None:
                if dry_run:
                    print(f"DRY RUN - would create gallery: {title}")
                    created += 1
                    continue
                print(f"Creating gallery: {title}")
                plan = {
                    "group": post_group,
                    "title": title,
                    "photographer": photographer,
                    "performer_id": performer_id,
                    "gallery": None,
                }
                to_create.append(plan)
            else:
                plan = {
                    "group": post_group,
                    "title": title,
                    "photographer": photographer,
                    "performer_id": performer_id,
                    "gallery": gallery,
                }
            post_plan.append(plan)

        if to_create and not dry_run:
            operations = [
                _gallery_create_op(plan["title"], plan["group"]["post"].url, plan["photographer"], plan["performer_id"])
                for plan in to_create
            ]
            results = _run_batch(stash, operations)
            for plan, result in zip(to_create, results, strict=False):
                post = plan["group"]["post"]
                if not result.get("ok"):
                    print(f"Could not create gallery for {post.url}: {result.get('error')}")
                    continue
                gallery_id = str((result.get("data") or {}).get("id"))
                gallery = {
                    "id": gallery_id,
                    "title": plan["title"],
                    "urls": [post.url],
                    "photographer": plan["photographer"],
                    "performers": [{"id": str(plan["performer_id"])}] if plan["performer_id"] else [],
                    "tags": [],
                    "scenes": [],
                }
                gallery_map[post.url] = gallery
                plan["gallery"] = gallery
                created += 1

        # ---- Phase 2: collect updates for all posts ----
        gallery_updates = {}  # gallery_id -> {"input": {...}, "meta": ...}
        add_image_ops = []  # operations to add images to galleries
        add_image_meta = []
        image_updates = {}  # image_id -> {"input": {...}, "missing_files": [], "reasons": set()}
        scene_updates = {}  # scene_id -> {"input": {...}, "missing_files": []}
        destroy_scene_ops = []
        destroy_scene_ids = []
        stale_resets = {}  # file_id -> values
        file_gallery_targets = {}  # file_id -> int gallery_id

        def schedule_gallery_update(gallery, meta):
            gallery_id = str(gallery["id"])
            entry = gallery_updates.setdefault(gallery_id, {"input": {"id": gallery_id}, "meta": {"gallery": gallery}})
            entry["input"].update(meta.pop("input"))
            entry["meta"].update(meta)
            return entry

        for plan in post_plan:
            post_group = plan["group"]
            title = plan["title"]
            photographer = plan["photographer"]
            performer_id = plan["performer_id"]
            gallery = plan["gallery"]
            if gallery is None:
                # Dry-run new gallery (already counted) or a failed creation.
                continue
            post = post_group["post"]
            files = post_group["files"]
            gallery_id = str(gallery["id"])

            # Drop stale image references left behind by externally deleted/partially pruned media.
            for file_row in files:
                if (
                    file_row["image_id"] is not None
                    and media_kind(file_row["path"]) == "image"
                    and str(file_row["image_id"]) not in valid_image_ids
                ):
                    print(
                        f"Image {file_row['image_id']} no longer exists in Stash, "
                        f"re-import next sync: {file_row['path']}"
                    )
                    stale_resets[file_row["id"]] = {
                        "image_id": None,
                        "gallery_id": None,
                        "stash_imported": False,
                        "performer_linked": False,
                    }
                    file_row["image_id"] = None
                    file_row["gallery_id"] = None
            image_ids = sorted({str(f["image_id"]) for f in files if f["image_id"] is not None} & valid_image_ids)
            scene_ids = sorted({str(f["scene_id"]) for f in files if f["scene_id"] is not None})
            if not image_ids and not scene_ids:
                skipped += 1
                continue

            meta = {"input": {}, "post": post, "files": files}
            if gallery.get("title") != title:
                meta["input"]["title"] = title
                meta["retitled"] = True
            if photographer and gallery.get("photographer") != photographer:
                meta["input"]["photographer"] = photographer
                meta["photographer_changed"] = True

            # Missing images -> addGalleryImages (one mutation per post/gallery).
            missing = [image_id for image_id in image_ids if image_id not in gallery_images.get(gallery_id, set())]
            if missing:
                add_image_ops.append(
                    {
                        "field": "addGalleryImages",
                        "input_type": "GalleryAddInput",
                        "input": {"gallery_id": gallery_id, "image_ids": missing},
                        "select": None,
                    }
                )
                add_image_meta.append((gallery, gallery_id, missing))

            existing_scenes = {str(scene["id"]) for scene in gallery.get("scenes") or []}
            placeholders = placeholder_scene_ids(gallery)
            real_existing = {sid for sid in existing_scenes if sid not in placeholders}
            wanted_scenes = real_existing | set(scene_ids)
            if set(scene_ids) - existing_scenes:
                meta["scenes_added"] = len(set(scene_ids) - existing_scenes)
            if wanted_scenes != existing_scenes:
                meta["input"]["scene_ids"] = sorted(wanted_scenes)
                meta["scene_ids_changed"] = sorted(wanted_scenes)
            for scene_id in sorted(placeholders):
                destroy_scene_ops.append(
                    {
                        "field": "sceneDestroy",
                        "input_type": "SceneDestroyInput",
                        "input": {"id": scene_id, "delete_file": False, "delete_generated": True},
                        "select": None,
                    }
                )
                destroy_scene_ids.append((gallery_id, scene_id))

            linked_ids = {str(p["id"]) for p in (gallery or {}).get("performers") or []}
            if performer_id and str(performer_id) not in linked_ids:
                meta["input"]["performer_ids"] = sorted(linked_ids | {str(performer_id)})
                meta["performer_linked"] = True
                meta["linked_performer_id"] = str(performer_id)

            if meta["input"]:
                schedule_gallery_update(gallery, meta)

            favorite_tag = next(
                (tag for tag in (gallery or {}).get("tags") or [] if str(tag.get("name") or "").lower() == "favorite"),
                None,
            )
            favorite_id = str(favorite_tag["id"]) if favorite_tag else None

            for file_row in files:
                if file_row["image_id"] is not None:
                    image_id = str(file_row["image_id"])
                    if image_id in valid_image_ids:
                        reason = None
                        if favorite_id and favorite_id not in image_tags.get(image_id, set()):
                            reason = "favorite"
                            image_tags[image_id] = image_tags.get(image_id, set()) | {favorite_id}
                            entry = image_updates.setdefault(
                                image_id, {"input": {"id": image_id}, "reasons": set(), "files": []}
                            )
                            entry["input"]["tag_ids"] = sorted(image_tags[image_id])
                            entry["reasons"].add(reason)
                        if photographer and image_photographers.get(image_id) != photographer:
                            entry = image_updates.setdefault(
                                image_id, {"input": {"id": image_id}, "reasons": set(), "files": []}
                            )
                            entry["input"]["photographer"] = photographer
                            entry["reasons"].add("photographer")
                        if image_id in image_updates:
                            image_updates[image_id]["files"].append(file_row)
                if file_row["scene_id"] is not None and favorite_id:
                    scene_id = str(file_row["scene_id"])
                    if favorite_id not in scene_tags.get(scene_id, set()):
                        scene_tags[scene_id] = scene_tags.get(scene_id, set()) | {favorite_id}
                        scene_updates.setdefault(scene_id, {"input": {"id": scene_id}, "files": []})
                        scene_updates[scene_id]["input"]["tag_ids"] = sorted(scene_tags[scene_id])
                        scene_updates[scene_id]["files"].append(file_row)

                try:
                    if file_row["id"] not in stale_resets and int(gallery_id) != file_row["gallery_id"]:
                        file_gallery_targets[file_row["id"]] = int(gallery_id)
                except (TypeError, ValueError):
                    pass

        # ---- Phase 3: execute batched mutations ----
        if not dry_run:
            # Gallery updates (title, photographer, scenes, performer)
            gallery_error_ids = set()
            if gallery_updates:
                ops = [
                    {"field": "galleryUpdate", "input_type": "GalleryUpdateInput", "input": entry["input"]}
                    for entry in gallery_updates.values()
                ]
                results = _run_batch(stash, ops)
                for (gallery_id, entry), result in zip(gallery_updates.items(), results, strict=False):
                    meta = entry["meta"]
                    gallery = meta["gallery"]
                    if not result.get("ok"):
                        gallery_error_ids.add(gallery_id)
                        print(f"Could not update gallery {gallery_id}: {result.get('error')}")
                        continue
                    if meta.get("retitled"):
                        gallery["title"] = entry["input"]["title"]
                        updated += 1
                    if meta.get("photographer_changed"):
                        gallery["photographer"] = entry["input"]["photographer"]
                    if meta.get("scenes_added"):
                        scenes_added += meta["scenes_added"]
                    if meta.get("scene_ids_changed") is not None:
                        kept = set(meta["scene_ids_changed"])
                        gallery["scenes"] = [scene for scene in gallery.get("scenes") or [] if str(scene["id"]) in kept]
                    if meta.get("performer_linked"):
                        linked_ids = {str(p["id"]) for p in gallery.get("performers") or []}
                        target = str(meta.get("linked_performer_id"))
                        if target not in linked_ids:
                            gallery.setdefault("performers", []).append({"id": target})
                            performers_linked += 1

            # Add missing images to galleries
            if add_image_ops:
                results = _run_batch(stash, add_image_ops)
                for (_gallery, gallery_id, missing), result in zip(add_image_meta, results, strict=False):
                    if result.get("ok"):
                        gallery_images[gallery_id].update(missing)
                        images_added += len(missing)
                    else:
                        print(f"Failed to add {len(missing)} images to gallery {gallery_id}: {result.get('error')}")
                        skipped += 1

            # Image updates (favorite tag and/or photographer)
            if image_updates:
                ops = [
                    {"field": "imageUpdate", "input_type": "ImageUpdateInput", "input": entry["input"]}
                    for entry in image_updates.values()
                ]
                results = _run_batch(stash, ops)
                for (image_id, entry), result in zip(image_updates.items(), results, strict=False):
                    if result.get("ok"):
                        if "photographer" in entry["input"]:
                            image_photographers[image_id] = entry["input"]["photographer"]
                    else:
                        error = result.get("error")
                        if _is_not_found(error):
                            for file_row in entry["files"]:
                                stale_resets[file_row["id"]] = {
                                    "image_id": None,
                                    "stash_imported": False,
                                    "performer_linked": False,
                                }
                        print(f"Could not update image {image_id}: {error}")

            # Scene favorite tag updates
            if scene_updates:
                ops = [
                    {"field": "sceneUpdate", "input_type": "SceneUpdateInput", "input": entry["input"]}
                    for entry in scene_updates.values()
                ]
                results = _run_batch(stash, ops)
                for (scene_id, entry), result in zip(scene_updates.items(), results, strict=False):
                    if not result.get("ok"):
                        error = result.get("error")
                        if _is_not_found(error):
                            for file_row in entry["files"]:
                                stale_resets[file_row["id"]] = {
                                    "scene_id": None,
                                    "stash_imported": False,
                                    "performer_linked": False,
                                }
                        print(f"Could not apply Favorite tag to scene {scene_id}: {error}")

            # Placeholder scene cleanup (destructive, batched)
            if destroy_scene_ops:
                results = _run_batch(stash, destroy_scene_ops)
                for (_gallery_id, scene_id), result in zip(destroy_scene_ids, results, strict=False):
                    if not result.get("ok"):
                        print(f"Could not remove placeholder scene {scene_id}: {result.get('error')}")

        # ---- Phase 4: short DB writes using targeted UPDATEs (no long ORM transactions) ----
        if stale_resets:
            for file_id, values in stale_resets.items():
                db.query(DownloadedFile).filter(DownloadedFile.id == file_id).update(values, synchronize_session=False)
        if file_gallery_targets:
            by_gallery = defaultdict(list)
            for file_id, target in file_gallery_targets.items():
                by_gallery[target].append(file_id)
            for target, file_ids in by_gallery.items():
                db.query(DownloadedFile).filter(DownloadedFile.id.in_(file_ids)).update(
                    {DownloadedFile.gallery_id: target}, synchronize_session=False
                )
        if stale_resets or file_gallery_targets:
            db.commit()

    finally:
        db.close()

    print(
        f"Galleries created: {created}, retitled: {updated}, images added: {images_added}, "
        f"scene links added: {scenes_added}, performers linked: {performers_linked}, skipped: {skipped}"
    )
    return {"galleries_created": created, "gallery_images_added": images_added, "gallery_scenes_added": scenes_added}
