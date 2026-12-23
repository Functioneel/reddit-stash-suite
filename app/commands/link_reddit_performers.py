from collections import defaultdict

from sqlalchemy.orm import joinedload

from app.commands.gallery_sync import performer_map
from app.commands.import_reddit import media_kind
from app.database.database import SessionLocal
from app.database.models import DownloadedFile
from app.stash.client import StashClient, StashError


def _stale_reset(db, file_ids, stale_ids):
    for file_id in stale_ids:
        file = next((f for f in file_ids if f["id"] == file_id), None)
        if file is None:
            continue
        kind = media_kind(file["path"])
        values = {"stash_imported": False, "performer_linked": False}
        if kind == "video":
            values["scene_id"] = None
        elif kind == "image":
            values["image_id"] = None
        else:
            values["scene_id"] = None
            values["image_id"] = None
        db.query(DownloadedFile).filter(DownloadedFile.id == file_id).update(values, synchronize_session=False)


def run(config):
    """Add the source's performer to every imported scene and image."""
    dry_run = bool(config.get("dry_run"))
    stash = StashClient.from_config(config)
    db = SessionLocal()

    linked = no_mapping = stale = errors = 0

    try:
        performers = performer_map(db)
        if not performers:
            files_count = (
                db.query(DownloadedFile)
                .filter(DownloadedFile.stash_imported.is_(True), DownloadedFile.performer_linked.is_(False))
                .count()
            )
            print(f"Linked: 0, without performer mapping: {files_count}, stale: 0, errors: 0")
            return {"performers_linked": 0, "link_errors": 0}

        rows = (
            db.query(DownloadedFile)
            .options(joinedload(DownloadedFile.post))
            .filter(DownloadedFile.stash_imported.is_(True), DownloadedFile.performer_linked.is_(False))
            .all()
        )
        print(f"Files to link: {len(rows)}")
        if not rows:
            print("Linked: 0, without performer mapping: 0, stale: 0, errors: 0")
            return {"performers_linked": 0, "link_errors": 0}

        if dry_run:
            for file in rows:
                post = file.post
                performer_id = performers.get((post.source or "").strip().lower()) if post else None
                if not performer_id:
                    no_mapping += 1
                    continue
                kind = media_kind(file.path)
                object_id = file.scene_id if kind == "video" else file.image_id if kind == "image" else None
                if not object_id:
                    continue
                stash_kind = "scene" if kind == "video" else "image"
                print(f"DRY RUN - would link performer {performer_id} to {stash_kind} {object_id}")
                linked += 1
            print(f"Linked: {linked}, without performer mapping: {no_mapping}, stale: {stale}, errors: {errors}")
            return {"performers_linked": linked, "link_errors": errors}

        # Group files per Stash object; objects are queried and mutated in GraphQL batches.
        per_kind = {
            "scene": defaultdict(lambda: {"performer_id": None, "file_ids": [], "file_rows": []}),
            "image": defaultdict(lambda: {"performer_id": None, "file_ids": [], "file_rows": []}),
        }
        for file in rows:
            post = file.post
            performer_id = performers.get((post.source or "").strip().lower()) if post else None
            if not performer_id:
                no_mapping += 1
                continue
            kind = media_kind(file.path)
            if kind == "video":
                stash_kind, object_id = "scene", file.scene_id
            elif kind == "image":
                stash_kind, object_id = "image", file.image_id
            else:
                continue
            if not object_id:
                continue
            entry = per_kind[stash_kind][str(object_id)]
            entry["performer_id"] = str(performer_id)
            entry["file_ids"].append(file.id)
            entry["file_rows"].append({"id": file.id, "path": file.path})

        for stash_kind, entries in per_kind.items():
            if not entries:
                continue
            object_ids = list(entries)
            try:
                existing_map = stash.get_performer_sets(stash_kind, object_ids)
            except StashError as exc:
                errors += len(object_ids)
                print(f"Could not read {stash_kind} performers: {exc}")
                continue

            update_ops = []
            update_meta = []
            linked_now = []
            stale_ids = []
            for object_id in object_ids:
                entry = entries[object_id]
                performer_id = entry["performer_id"]
                existing = existing_map.get(object_id)
                if existing is None:
                    stale += 1
                    stale_ids.extend(row["id"] for row in entry["file_rows"])
                    print(f"{stash_kind} {object_id} no longer exists in Stash")
                    continue
                if performer_id in existing:
                    linked_now.extend(entry["file_ids"])
                    linked += 1
                    continue
                field = "sceneUpdate" if stash_kind == "scene" else "imageUpdate"
                input_type = "SceneUpdateInput" if stash_kind == "scene" else "ImageUpdateInput"
                update_ops.append(
                    {
                        "field": field,
                        "input_type": input_type,
                        "input": {"id": object_id, "performer_ids": sorted(existing | {performer_id})},
                    }
                )
                update_meta.append((object_id, entry))

            if update_ops:
                try:
                    results = stash.mutate_batch(update_ops)
                except StashError as exc:
                    errors += len(update_ops)
                    print(f"Could not link {stash_kind} performers: {exc}")
                    results = []
                for (object_id, entry), result in zip(update_meta, results, strict=False):
                    if result.get("ok"):
                        linked_now.extend(entry["file_ids"])
                        linked += 1
                    elif "not found" in str(result.get("error", "")).lower():
                        stale += 1
                        stale_ids.extend(row["id"] for row in entry["file_rows"])
                        print(f"{stash_kind} {object_id} no longer exists in Stash: {result.get('error')}")
                    else:
                        errors += 1
                        print(f"Could not link {stash_kind} {object_id}: {result.get('error')}")

            if linked_now:
                db.query(DownloadedFile).filter(DownloadedFile.id.in_(linked_now)).update(
                    {DownloadedFile.performer_linked: True}, synchronize_session=False
                )
            if stale_ids:
                all_rows = [row for entry in entries.values() for row in entry["file_rows"]]
                _stale_reset(db, all_rows, stale_ids)
            db.commit()

    except Exception:
        db.rollback()
        raise
    finally:
        db.close()

    print(f"Linked: {linked}, without performer mapping: {no_mapping}, stale: {stale}, errors: {errors}")
    return {"performers_linked": linked, "link_errors": errors}
