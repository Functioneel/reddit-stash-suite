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
    gallery_id = gallery.get("id") if gallery else None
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
        url = base_url + marker
        title = f"{post_title or 'Reddit image'} (image {index})"
        try:
            scene_id = stash.create_fileless_scene(title, [url], gallery_id=gallery_id)
            existing[key] = scene_id
            ids.append(scene_id)
            if gallery is not None and gallery.get("id") is not None:
                scenes = gallery.get("scenes")
                if not isinstance(scenes, list):
                    scenes = []
                    gallery["scenes"] = scenes
                scenes.append({"id": scene_id, "title": title, "urls": [url], "files": []})
        except StashError as exc:
            print(f"Could not create Climax companion scene for image {key}: {exc}")
    return ids


def update_gallery_scenes_after_download(stash, gallery, gallery_id, real_scene_ids, extra_scene_ids=None):
    """Link real scenes (and existing companions) and remove external placeholder fileless scenes."""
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
    if placeholders:
        try:
            operations = [
                {
                    "field": "sceneDestroy",
                    "input_type": "SceneDestroyInput",
                    "input": {"id": str(scene_id), "delete_file": False, "delete_generated": True},
                    "select": None,
                }
                for scene_id in sorted(placeholders)
            ]
            results = stash.mutate_batch(operations)
            for scene_id, result in zip(sorted(placeholders), results, strict=False):
                if not result.get("ok"):
                    print(f"Could not remove placeholder scene {scene_id}: {result.get('error')}")
        except (AttributeError, StashError):
            for scene_id in placeholders:
                try:
                    stash.destroy_scene(scene_id, delete_file=False)
                except StashError as inner:
                    print(f"Could not remove placeholder scene {scene_id}: {inner}")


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
        rows = db.query(RedditPost).filter(RedditPost.downloaded.is_(False), RedditPost.deleted.isnot(True)).all()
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
                (title or "Reddit video") + " (external placeholder)",
                [media_url, post_url],
                gallery_id=gallery_id,
            )
            added.append(scene_id)
            existing_scene_urls.add(media_url)
        except StashError as exc:
            print(f"Could not create placeholder scene for {media_url}: {exc}")
    return set(existing_scene_ids) | set(added)


def _scene_create_operation(gallery_id, title, post_url, media_url):
    return {
        "field": "sceneCreate",
        "input_type": "SceneCreateInput",
        "input": {
            "title": (title or "Reddit video") + " (external placeholder)",
            "urls": [media_url, post_url],
            "gallery_ids": [str(gallery_id)],
        },
    }


def _gallery_create_operation(post, url, media_urls):
    payload = {
        "title": post.get("title") or post.get("reddit_id") or url,
        "urls": [url] + media_urls,
    }
    photographer = _author(post.get("author"))
    if photographer:
        payload["photographer"] = photographer
    return {
        "field": "galleryCreate",
        "input_type": "GalleryCreateInput",
        "input": payload,
    }


def _scene_urls(scenes):
    urls = set()
    for scene in scenes or []:
        for url in scene.get("urls") or []:
            if url:
                urls.add(url)
    return urls


def create_placeholder_galleries(config, posts):
    """Create/update Stash galleries for the given new or changed posts.

    Mutations are batched with GraphQL aliases and only the minimal gallery fields are loaded.
    """
    if not posts:
        return {"placeholder_galleries_created": 0}

    stash = StashClient.from_config(config)
    try:
        existing = stash.get_reddit_gallery_map(light=True)
    except StashError as exc:
        print(f"Placeholder galleries skipped (Stash unavailable): {exc}")
        return {"placeholder_galleries_created": 0}

    created = 0
    updated = 0
    update_ops = []
    update_targets = []
    new_posts = []

    for post in posts:
        url = (post.get("url") or "").strip()
        if not url:
            continue
        media_urls = [value for value in post.get("media_urls") or [] if value and value != url]
        gallery = existing.get(url)
        if gallery:
            if media_urls:
                desired_urls = [url] + media_urls
                if list(gallery.get("urls") or []) != desired_urls:
                    update_ops.append(
                        {
                            "field": "galleryUpdate",
                            "input_type": "GalleryUpdateInput",
                            "input": {"id": str(gallery["id"]), "urls": desired_urls},
                        }
                    )
                    update_targets.append(("urls", gallery, url, desired_urls))
            scenes = gallery.get("scenes")
            if not isinstance(scenes, list):
                scenes = []
                gallery["scenes"] = scenes
            existing_scene_urls = _scene_urls(scenes)
            missing_video_urls = [
                media_url
                for media_url in media_urls
                if is_video_media_url(media_url) and media_url not in existing_scene_urls
            ]
            for media_url in missing_video_urls:
                update_ops.append(_scene_create_operation(gallery["id"], gallery.get("title"), url, media_url))
                update_targets.append(("scene", gallery, url, media_url))
            continue

        new_posts.append((post, url, media_urls))

    # Existing galleries: batch URL refreshes and missing placeholder scene creations.
    if update_ops:
        results = stash.mutate_batch(update_ops)
        for (kind, gallery, url, payload), result in zip(update_targets, results, strict=False):
            if not result.get("ok"):
                print(f"Could not update placeholder gallery {gallery.get('id')} ({url}): {result.get('error')}")
                continue
            if kind == "urls":
                gallery["urls"] = payload
            else:
                scene_id = str((result.get("data") or {}).get("id"))
                gallery.setdefault("scenes", []).append({"id": scene_id, "urls": [payload, url]})
            updated += 1

    # New galleries: batch galleryCreate, then one batch for their placeholder scenes.
    if new_posts:
        create_ops = [_gallery_create_operation(post, url, media_urls) for post, url, media_urls in new_posts]
        create_results = stash.mutate_batch(create_ops)
        scene_ops = []
        scene_targets = []
        for (post, url, media_urls), result in zip(new_posts, create_results, strict=False):
            if not result.get("ok"):
                print(f"Could not create placeholder gallery for {url}: {result.get('error')}")
                continue
            gallery_id = str((result.get("data") or {}).get("id"))
            title = post.get("title") or post.get("reddit_id") or url
            photographer = _author(post.get("author"))
            gallery = {
                "id": gallery_id,
                "title": title,
                "urls": [url] + media_urls,
                "photographer": photographer,
                "performers": [],
                "scenes": [],
            }
            existing[url] = gallery
            created += 1
            for media_url in media_urls:
                if is_video_media_url(media_url):
                    scene_ops.append(_scene_create_operation(gallery_id, title, url, media_url))
                    scene_targets.append((gallery, url, media_url))
        if scene_ops:
            scene_results = stash.mutate_batch(scene_ops)
            for (gallery, url, media_url), result in zip(scene_targets, scene_results, strict=False):
                if not result.get("ok"):
                    print(f"Could not create placeholder scene for {media_url}: {result.get('error')}")
                    continue
                scene_id = str((result.get("data") or {}).get("id"))
                gallery["scenes"].append({"id": scene_id, "urls": [media_url, url]})

    if created or updated:
        print(f"Placeholder galleries created: {created}, updated: {updated}")
    return {"placeholder_galleries_created": created}
