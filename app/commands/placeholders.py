"""Create placeholder Stash galleries for newly discovered Reddit posts.

The gallery (title, Reddit post URL, Photographer) appears in Stash right away, so posts can be
browsed while the media is still downloading in the background. The normal gallery sync later
attaches the downloaded images/scenes to the same gallery (matched by post URL).
"""

import json

from app.database.database import SessionLocal
from app.database.models import RedditPost
from app.stash.client import StashClient, StashError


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
            # Existing placeholder: refresh its external media URLs (e.g. replace an old embed with a direct video).
            if media_urls:
                desired_urls = [url] + media_urls
                if list(gallery.get("urls") or []) != desired_urls:
                    try:
                        stash.update_gallery_urls(gallery["id"], desired_urls)
                        gallery["urls"] = desired_urls
                        updated += 1
                    except StashError as exc:
                        print(f"Could not update placeholder media URLs for gallery {gallery['id']}: {exc}")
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
            existing[url] = {
                "id": gallery_id,
                "title": title,
                "urls": [url] + media_urls,
                "photographer": photographer,
                "performers": [],
                "scenes": [],
            }
            created += 1
        except StashError as exc:
            print(f"Could not create placeholder gallery for {url}: {exc}")

    if created or updated:
        print(f"Placeholder galleries created: {created}, updated: {updated}")
    return {"placeholder_galleries_created": created}
