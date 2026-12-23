"""Link and unlink Stash performers on downloaded Reddit scenes, images and galleries."""

from sqlalchemy.orm import joinedload

from app.database.database import SessionLocal
from app.database.models import DownloadedFile, RedditSource
from app.reddit.parser import parse_reddit_urls
from app.stash.client import StashClient


class PerformerLinkError(Exception):
    pass


def _performer_sources(stash, db, performer_id):
    """Lowercase Reddit names (users/subreddits) belonging to a performer."""
    performer_id = str(performer_id)
    performer = stash.get_performer(performer_id)
    if performer is None:
        raise PerformerLinkError(f"Performer {performer_id} not found in Stash")

    names = set()
    for _kind, name in parse_reddit_urls(performer.get("urls")):
        names.add(name.lower())
    for source in db.query(RedditSource).filter(RedditSource.performer_id == performer_id).all():
        if source.source_name:
            names.add(source.source_name.lower())
    return names


def _post_matches(post, names):
    if post is None or not names:
        return False
    if (post.source or "").strip().lower() in names:
        return True
    if (post.author or "").strip().lower() in names:
        return True
    url = (post.url or "").lower()
    return any(f"/r/{name}/" in url for name in names)


def _downloaded_files(db, names=None):
    files = db.query(DownloadedFile).options(joinedload(DownloadedFile.post)).all()
    if names is not None:
        files = [file for file in files if _post_matches(file.post, names)]
    return files


def _objects(files):
    scenes, images, galleries = set(), set(), set()
    for file in files:
        if file.scene_id is not None:
            scenes.add(str(file.scene_id))
        if file.image_id is not None:
            images.add(str(file.image_id))
        if file.gallery_id is not None:
            galleries.add(str(file.gallery_id))
    return scenes, images, galleries


def link_performer(config, performer_id):
    """Add the performer to every downloaded Reddit item whose source matches their Reddit URLs."""
    stash = StashClient.from_config(config)
    db = SessionLocal()
    try:
        names = _performer_sources(stash, db, performer_id)
        # Explicitly linking a performer resumes their Reddit sources again.
        for source in db.query(RedditSource).filter(RedditSource.performer_id == str(performer_id)).all():
            source.paused = False
        db.commit()
        files = _downloaded_files(db, names)
        scenes, images, galleries = _objects(files)

        linked = {"scenes_linked": 0, "images_linked": 0, "galleries_linked": 0}
        already = {"scenes_linked": 0, "images_linked": 0, "galleries_linked": 0}
        missing = 0
        for kind, ids, key in (
            ("scene", sorted(scenes), "scenes_linked"),
            ("image", sorted(images), "images_linked"),
            ("gallery", sorted(galleries), "galleries_linked"),
        ):
            for object_id in ids:
                result = stash.add_performer(kind, object_id, performer_id)
                if result == "added":
                    linked[key] += 1
                elif result == "exists":
                    already[key] += 1
                else:
                    missing += 1

        for file in files:
            if file.scene_id is not None or file.image_id is not None:
                file.performer_linked = True
        db.commit()

        print(
            f"Performer {performer_id} linked to Reddit downloads: {linked}, "
            f"already linked: {already}, missing: {missing} (sources: {sorted(names)})"
        )
        return {
            "performer_id": str(performer_id),
            "sources": sorted(names),
            "files": len(files),
            "missing": missing,
            "already": already,
            **linked,
        }
    except Exception:
        db.rollback()
        raise
    finally:
        db.close()


def unlink_performer(config, performer_id):
    """Remove one performer from all downloaded Reddit scenes, images and galleries."""
    stash = StashClient.from_config(config)
    db = SessionLocal()
    try:
        performer_id = str(performer_id)
        names = _performer_sources(stash, db, performer_id)
        # Stop the sync/source scans from checking this unlinked performer.
        for source in db.query(RedditSource).filter(RedditSource.performer_id == performer_id).all():
            source.paused = True
        db.commit()
        files = _downloaded_files(db)
        scenes, images, galleries = _objects(files)

        removed = {"scenes_unlinked": 0, "images_unlinked": 0, "galleries_unlinked": 0}
        for kind, ids, key in (
            ("scene", sorted(scenes), "scenes_unlinked"),
            ("image", sorted(images), "images_unlinked"),
            ("gallery", sorted(galleries), "galleries_unlinked"),
        ):
            for object_id in ids:
                if stash.remove_performer(kind, object_id, performer_id) == "removed":
                    removed[key] += 1

        # Keep the regular sync from re-adding this performer to existing matching files.
        for file in _downloaded_files(db, names) if names else []:
            file.performer_linked = True
        db.commit()

        print(f"Performer {performer_id} unlinked from Reddit downloads: {removed}")
        return {"performer_id": performer_id, **removed}
    except Exception:
        db.rollback()
        raise
    finally:
        db.close()


def unlink_all_performers(config):
    """Remove every performer from all downloaded Reddit scenes, images and galleries."""
    stash = StashClient.from_config(config)
    db = SessionLocal()
    try:
        # Pause every performer-backed source so unlinked performers are not checked or re-linked.
        for source in db.query(RedditSource).filter(RedditSource.performer_id.isnot(None)).all():
            source.paused = True
        db.commit()
        files = _downloaded_files(db)
        scenes, images, galleries = _objects(files)

        removed = {"scenes_unlinked": 0, "images_unlinked": 0, "galleries_unlinked": 0}
        links_removed = 0
        for kind, ids, key in (
            ("scene", sorted(scenes), "scenes_unlinked"),
            ("image", sorted(images), "images_unlinked"),
            ("gallery", sorted(galleries), "galleries_unlinked"),
        ):
            for object_id in ids:
                count = stash.clear_performers(kind, object_id)
                if count:
                    removed[key] += 1
                    links_removed += count

        for file in files:
            file.performer_linked = True
        db.commit()

        objects_unlinked = sum(removed.values())
        print(f"All performers unlinked from Reddit downloads: {removed}, links removed: {links_removed}")
        return {
            "objects_unlinked": objects_unlinked,
            "links_removed": links_removed,
            **removed,
        }
    except Exception:
        db.rollback()
        raise
    finally:
        db.close()
