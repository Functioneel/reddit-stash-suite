"""Create placeholder Stash galleries for newly discovered Reddit posts.

The gallery (title, Reddit post URL, Photographer) appears in Stash right away, so posts can be
browsed while the media is still downloading in the background. The normal gallery sync later
attaches the downloaded images/scenes to the same gallery (matched by post URL).
"""

import json
import re

from app.database.database import SessionLocal
from app.database.models import RedditPost
from app.stash.client import StashClient, StashError

VIDEO_MEDIA_PATTERN = re.compile(r"\.(?:mp4|webm|mov|m4v)(?:$|[?#])|redgifs\.com/ifr/", re.IGNORECASE)


def is_video_media_url(url):
    return bool(url and VIDEO_MEDIA_PATTERN.search(str(url)))


COMPANION_MARKER = "#stash-image-"


def companion_scene_marker(image_id):
    return f"{COMPANION_MARKER}{image_id}"


def is_companion_scene(scene):
    return any(COMPANION_MARKER in str(url or "") for url in (scene or {}).get("urls") or [])


def placeholder_scene_ids(gallery):
    """Fileless scenes linked to a gallery (created for external placeholder videos)."""
    return {
        str(scene["id"])
        for scene in (gallery or {}).get("scenes") or []
        if not (scene.get("files") or []) and scene.get("urls") and not is_companion_scene(scene)
    }


def companion_scene_map(gallery):
    """Stash image ID -> fileless Climax companion scene ID."""
    result = {}
    for scene in (gallery or {}).get("scenes") or []:
        if scene.get("files"):
            continue
        for url in scene.get("urls") or []:
            match = re.search(r"#stash-image-(\d+)", str(url or ""))
            if match:
                result[match.group(1)] = str(scene["id"])
    return result


def ensure_companion_scenes(stash, gallery, post_title, post_url, image_ids):
    """Create fileless companion scenes (for Climax O tracking) for downloaded images."""
    existing = companion_scene_map(gallery)
    ids = []
    added = []
    ordered_ids = sorted(
        {str(image_id) for image_id in image_ids},
        key=lambda value: (0, int(value)) if value.isdigit() else (1, value),
    )
    for index, key in enumerate(ordered_ids, start=1):
        if key in existing:
            ids.append(existing[key])
            continue
        marker = companion_scene_marker(key)
        base_url = (post_url or "https://www.reddit.com/").split("#", 1)[0]
        title = f"{post_title or 'Reddit image'} (image {index})"
        try:
            scene_id = stash.create_fileless_scene(title, [base_url + marker])
            existing[key] = scene_id
            ids.append(scene_id)
            added.append(scene_id)
        except StashError as exc:
            print(f"Could not create Climax companion scene for image {key}: {exc}")
    if added and gallery and gallery.get("id") is not None:
        # Link immediately so a later failure/retry cannot create duplicate companion scenes.
        existing_ids = {str(scene.get("id")) for scene in gallery.get("scenes") or [] if scene.get("id") is not None}
        try:
            stash.set_gallery_scene_ids(gallery["id"], existing_ids | set(added))
        except StashError as exc:
            print(f"Could not link companion scenes to gallery {gallery['id']}: {exc}")
    return ids


def update_gallery_scenes_after_download(stash, gallery, gallery_id, real_scene_ids, extra_scene_ids=None):
    """Link real scenes (and image companions) and remove external placeholder fileless scenes."""
    existing = (gallery or {}).get("scenes") or []
    placeholders = placeholder_scene_ids(gallery)
    real_existing = {str(scene["id"]) for scene in existing if str(scene["id"]) not in placeholders}
    wanted = real_existing | {str(scene_id) for scene_id in real_scene_ids} | {str(s) for s in extra_scene_ids or []}
    existing_ids = {str(scene["id"]) for scene in existing}
    if wanted != existing_ids:
        try:
            stash.set_gallery_scene_ids(gallery_id, wanted)
        except StashError as exc:
            print(f"Could not update scenes of gallery {gallery_id}: {exc}")
    for scene_id in placeholders:
        try:
            stash.destroy_scene(scene_id, delete_file=False)
        except StashError as exc:
            print(f"Could not remove placeholder scene {scene_id}: {exc}")


def _media_urls(row):
    try:
        values = json.loads(row.media_urls or "[]")
        return [str(value) for value in values if value] if isinstance(values, list) else []
    except (TypeError, ValueError):
        return []


def pending_posts():
    """All Reddit posts that are queued for download but not downloaded yet."""
    db = SessionLocal()
    try:
        rows = (
            db.query(RedditPost)
            .filter(RedditPost.downloaded.is_(False), RedditPost.deleted.isnot(True))
            .all()
        )
        return [
            {
                "reddit_id": row.reddit_id,
                "url": row.url,
                "title": row.title,
                "author": row.author,
                "media_urls": _media_urls(row),
            }
            for row in rows
            if row.url
        ]
    finally:
        db.close()


def _author(author):
    author = (author or "").strip()
    if not author or author.lower() in ("[deleted]", "auto moderator", "automoderator"):
        return None
    return author


def _ensure_placeholder_scenes(stash, gallery_id, title, post_url, media_urls, existing_scene_ids, existing_scene_urls):
    """Create fileless scenes for external video placeholders and link them to the gallery."""
    added = []
    for media_url in media_urls:
        if not is_video_media_url(media_url) or media_url in existing_scene_urls:
            continue
        try:
            scene_id = stash.create_fileless_scene(
                (title or "Reddit video") + " (external placeholder)", [media_url, post_url]
            )
            added.append(scene_id)
            existing_scene_urls.add(media_url)
        except StashError as exc:
            print(f"Could not create placeholder scene for {media_url}: {exc}")
    if added:
        try:
            stash.set_gallery_scene_ids(gallery_id, set(existing_scene_ids) | set(added))
        except StashError as exc:
            print(f"Could not link placeholder scenes to gallery {gallery_id}: {exc}")
    return set(existing_scene_ids) | set(added)


def _scene_urls(scenes):
    urls = set()
    for scene in scenes or []:
        for url in scene.get("urls") or []:
            if url:
                urls.add(url)
    return urls


def create_placeholder_galleries(config, posts):
    """Create a Stash gallery for each post URL that does not have one yet."""
    if not posts:
        return {"placeholder_galleries_created": 0}

    stash = StashClient.from_config(config)
    try:
        existing = stash.get_reddit_gallery_map()
    except StashError as exc:
        print(f"Placeholder galleries skipped (Stash unavailable): {exc}")
        return {"placeholder_galleries_created": 0}

    created = 0
    updated = 0
    for post in posts:
        url = (post.get("url") or "").strip()
        if not url:
            continue
        media_urls = [value for value in post.get("media_urls") or [] if value and value != url]
        gallery = existing.get(url)
        if gallery:
            # Existing placeholder: refresh its external media URLs (e.g. replace an old embed with a direct video)
            # and make sure video placeholders have a fileless scene for Climax/player tracking.
            if media_urls:
                desired_urls = [url] + media_urls
                if list(gallery.get("urls") or []) != desired_urls:
                    try:
                        stash.update_gallery_urls(gallery["id"], desired_urls)
                        gallery["urls"] = desired_urls
                        updated += 1
                    except StashError as exc:
                        print(f"Could not update placeholder media URLs for gallery {gallery['id']}: {exc}")
            scenes = gallery.get("scenes") or []
            existing_scene_ids = {str(scene["id"]) for scene in scenes}
            existing_scene_urls = _scene_urls(scenes)
            before = set(existing_scene_ids)
            after = _ensure_placeholder_scenes(
                stash, gallery["id"], gallery.get("title"), url, media_urls, existing_scene_ids, existing_scene_urls
            )
            if after != before:
                # Reload scenes details for subsequent passes in this run.
                try:
                    fresh = stash.find_gallery_by_url(url)
                    gallery["scenes"] = (fresh or {}).get("scenes") or []
                except StashError:
                    pass
                updated += 1
            continue

        title = post.get("title") or post.get("reddit_id") or url
        try:
            gallery_id = str(stash.create_gallery(title, url, media_urls))
            photographer = _author(post.get("author"))
            if photographer:
                try:
                    stash.update_gallery_photographer(gallery_id, photographer)
                except StashError:
                    pass
            scene_ids = _ensure_placeholder_scenes(
                stash, gallery_id, title, url, media_urls, set(), set()
            )
            existing[url] = {
                "id": gallery_id,
                "title": title,
                "urls": [url] + media_urls,
                "photographer": photographer,
                "performers": [],
                "scenes": [{"id": scene_id, "urls": []} for scene_id in scene_ids],
            }
            created += 1
        except StashError as exc:
            print(f"Could not create placeholder gallery for {url}: {exc}")

    if created or updated:
        print(f"Placeholder galleries created: {created}, updated: {updated}")
    return {"placeholder_galleries_created": created}
