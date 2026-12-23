"""Scan Reddit subreddit/user/multireddit sources for recent posts.

Reddit shut down its RSS feeds (November 2026), so the agent reads the listing JSON directly with
the Reddit cookies. New posts are stored in reddit_posts for the normal download/import pipeline.
"""

import html
import json
import re
import time
from datetime import UTC, datetime

import requests

from app.database.database import SessionLocal
from app.database.models import RedditPost, RedditSource, utcnow
from app.providers.reddit.rss import load_cookie_header
from app.reddit.weights import apply_subreddit_weights
from app.runtime import ui_settings

BROWSER_USER_AGENT = "Mozilla/5.0 (Windows NT 10.0; Win64; x64; rv:140.0) Gecko/20100101 Firefox/140.0"
DEFAULT_POST_LIMIT = 500
LISTING_TIMEOUT = 30


class SourceScanError(Exception):
    pass


def _posted_at(value):
    try:
        return datetime.fromtimestamp(float(value), UTC).replace(tzinfo=None)
    except (TypeError, ValueError, OverflowError):
        return None


IMAGE_EXT_PATTERN = re.compile(r"\.(?:jpe?g|png|gif|webp|avif|bmp)(?:$|[?#])", re.IGNORECASE)
VIDEO_EXT_PATTERN = re.compile(r"\.(?:mp4|webm|mov|m4v)(?:$|[?#])", re.IGNORECASE)


def _media_key(data):
    """Canonical key for the same media posted by multiple Reddit posts (for same-batch dedup)."""
    url = str(data.get("url") or data.get("url_overridden_by_dest") or "").strip()
    domain = str(data.get("domain") or "").lower()
    if domain == "redgifs.com" or "redgifs.com/" in url:
        match = re.search(r"redgifs\.com/(?:watch|ifr)/([A-Za-z0-9]+)", url, re.IGNORECASE)
        if match:
            return "redgifs:" + match.group(1).lower()
        embed_html = str(((data.get("media") or {}).get("oembed") or {}).get("html") or "")
        match = re.search(r"redgifs\.com/(?:watch|ifr)/([A-Za-z0-9]+)", embed_html, re.IGNORECASE)
        if match:
            return "redgifs:" + match.group(1).lower()

    if data.get("is_gallery"):
        metadata = data.get("media_metadata") or {}
        ids = sorted(str(key).lower() for key in metadata.keys())
        if ids:
            return "gallery:" + ",".join(ids)

    if url:
        clean = html.unescape(url).split("?", 1)[0].split("#", 1)[0].rstrip("/")
        if domain in ("i.redd.it", "i.imgur.com", "imgur.com", "v.redd.it", "v.reddit.com") or IMAGE_EXT_PATTERN.search(clean) or VIDEO_EXT_PATTERN.search(clean):
            return "url:" + clean.lower()
        match = re.search(r"redd\.it/([A-Za-z0-9]+)", clean, re.IGNORECASE)
        if match:
            return "redd.it:" + match.group(1).lower()
    return None


def _media_urls(data):
    """External media URLs for a post's placeholder gallery (images, direct videos, embeds)."""
    urls = []

    def add(value):
        value = html.unescape(str(value or "").strip()).replace("&amp;", "&")
        if value and value not in urls:
            urls.append(value)

    hint = str(data.get("post_hint") or "").lower()
    domain = str(data.get("domain") or "").lower()
    url = str(data.get("url") or data.get("url_overridden_by_dest") or "")

    if data.get("is_gallery"):
        metadata = data.get("media_metadata") or {}
        gallery_data = data.get("gallery_data") or {}
        for item in gallery_data.get("items") or []:
            media = metadata.get(item.get("media_id")) or {}
            if media.get("status") not in (None, "valid"):
                continue
            source = media.get("s") or {}
            media_url = source.get("u") or source.get("gif") or source.get("mp4")
            if media_url:
                add(html.unescape(media_url).partition("?")[0].replace("/preview.", "/i.", 1))
        if not urls:
            for media in metadata.values():
                if (media.get("status") in (None, "valid")):
                    source = media.get("s") or {}
                    media_url = source.get("u") or source.get("gif") or source.get("mp4")
                    if media_url:
                        add(html.unescape(media_url).partition("?")[0].replace("/preview.", "/i.", 1))

    if domain == "redgifs.com" or "redgifs.com/watch/" in url or "redgifs.com/ifr/" in url:
        # Prefer redgifs' direct MP4 (has audio) derived from the oEmbed poster URL. Reddit's own
        # preview MP4 (v.redd.it) is silent, so use it only as a fallback.
        oembed = ((data.get("media") or {}).get("oembed") or (data.get("secure_media") or {}).get("oembed") or {})
        thumb_url = str(oembed.get("thumbnail_url") or "")
        direct = re.match(r"https?://media\.redgifs\.com/(.+?)-(?:poster|mobile|silent)\.jpe?g", thumb_url, re.IGNORECASE)
        if direct:
            add(f"https://media.redgifs.com/{direct.group(1)}-mobile.mp4")
        else:
            preview_video = (data.get("preview") or {}).get("reddit_video_preview") or {}
            if preview_video.get("fallback_url"):
                add(preview_video["fallback_url"])
            else:
                match = re.search(r"redgifs\.com/(?:watch|ifr)/([A-Za-z0-9]+)", url, re.IGNORECASE)
                if match:
                    add(f"https://www.redgifs.com/ifr/{match.group(1)}")
                else:
                    embed_html = str(oembed.get("html") or "")
                    embed = re.search(r'src="([^"]+)"', embed_html)
                    if embed:
                        add(embed.group(1))
                    for frame in re.findall(r'src="([^"]+)"', str((data.get("secure_media_embed") or {}).get("content") or "")):
                        add(frame)

    if data.get("is_video") or domain in ("v.redd.it", "v.reddit.com"):
        reddit_video = ((data.get("secure_media") or data.get("media") or {}).get("reddit_video")) or {}
        preview_video = (data.get("preview") or {}).get("reddit_video_preview") or {}
        fallback = reddit_video.get("fallback_url") or preview_video.get("fallback_url")
        if fallback:
            add(fallback)

    if not urls:
        if domain in ("i.redd.it", "i.imgur.com", "imgur.com") or hint == "image" or IMAGE_EXT_PATTERN.search(url):
            add(url)
        elif VIDEO_EXT_PATTERN.search(url):
            add(url)
        # For link posts with only a Reddit preview, use the preview image as placeholder.
        previews = (data.get("preview") or {}).get("images") or []
        if not urls and previews:
            add((previews[0].get("source") or {}).get("url"))
        if not urls and data.get("thumbnail") and str(data.get("thumbnail")).startswith("http"):
            add(data.get("thumbnail"))

    return urls


def _listing_endpoint(source_type, source_name):
    if source_type == "user":
        return f"https://www.reddit.com/user/{source_name}/.json"
    if source_type == "subreddit":
        return f"https://www.reddit.com/r/{source_name}/.json"
    if source_type == "multireddit":
        owner, _, multi = (source_name or "").partition("/")
        if owner and multi:
            return f"https://www.reddit.com/user/{owner}/m/{multi}/.json"
    return None


def source_url(source_type, source_name):
    if source_type == "user":
        return f"https://www.reddit.com/user/{source_name}/"
    if source_type == "subreddit":
        return f"https://www.reddit.com/r/{source_name}/"
    if source_type == "multireddit":
        owner, _, multi = (source_name or "").partition("/")
        if owner and multi:
            return f"https://www.reddit.com/user/{owner}/m/{multi}/"
    return None


def fetch_source_posts(config, source_type, source_name, limit=None):
    """Recent posts of a subreddit/user/multireddit via Reddit's JSON listing with pagination."""
    endpoint = _listing_endpoint(source_type, source_name)
    if not endpoint:
        return []

    if limit is None:
        limit = ui_settings.source_post_limit(config)
    try:
        limit = max(1, int(limit))
    except (TypeError, ValueError):
        limit = DEFAULT_POST_LIMIT

    weights = ui_settings.active_subreddit_weights() if source_type == "multireddit" else {}
    fetch_limit = limit
    if weights:
        # Fetch a bigger candidate pool than the final limit so weighted quotas can fill it.
        fetch_limit = min(max(limit * 4, limit + 500), 2500)
        print(f"Applying subreddit weights ({len(weights)} rules), fetching up to {fetch_limit} candidates")

    headers = {"User-Agent": BROWSER_USER_AGENT, "Accept": "application/json"}
    cookie_header = load_cookie_header(config["reddit"]["cookies"])
    if cookie_header:
        headers["Cookie"] = cookie_header

    print(f"Reading {source_type}:{source_name} ({endpoint})")
    posts = []
    seen = set()
    after = None

    while len(posts) < fetch_limit:
        params = {"limit": min(100, max(fetch_limit - len(posts), 1)), "sort": "new", "raw_json": "1"}
        if after:
            params["after"] = after
        try:
            response = requests.get(endpoint, params=params, headers=headers, timeout=LISTING_TIMEOUT)
        except requests.RequestException as exc:
            raise SourceScanError(f"could not reach Reddit for {source_type}:{source_name}: {exc}") from None

        if response.status_code == 404:
            raise SourceScanError(f"Not found or private: {source_type}:{source_name}")
        if response.status_code == 403:
            raise SourceScanError(
                f"Reddit refused {source_type}:{source_name} (HTTP 403; cookies may be expired or it is private)"
            )
        if response.status_code >= 400:
            raise SourceScanError(f"Reddit returned HTTP {response.status_code} for {source_type}:{source_name}")
        try:
            listing = response.json().get("data") or {}
        except ValueError:
            raise SourceScanError(f"Reddit returned no JSON for {source_type}:{source_name}") from None

        children = listing.get("children") or []
        for child in children:
            if len(posts) >= fetch_limit:
                break
            if child.get("kind") != "t3":
                continue
            data = child.get("data") or {}
            if data.get("stickied") or data.get("pinned"):
                continue
            post_id = str(data.get("id") or "").lower()
            if not post_id or post_id in seen:
                continue
            seen.add(post_id)
            permalink = data.get("permalink") or f"/comments/{post_id}/"
            post_url = "https://www.reddit.com" + permalink if str(permalink).startswith("/") else str(permalink)
            posts.append(
                {
                    "reddit_id": f"t3_{post_id}",
                    "title": data.get("title"),
                    "url": post_url,
                    "author": data.get("author"),
                    "subreddit": data.get("subreddit"),
                    "posted_at": _posted_at(data.get("created_utc")),
                    "media_urls": _media_urls(data),
                    "media_key": _media_key(data),
                }
            )

        after = listing.get("after")
        if not after or not children:
            break

    if source_type == "multireddit" and weights:
        posts = apply_subreddit_weights(posts, weights, limit)
    return posts


def scan_sources(config, manual_only=False, limit=None, source_ids=None):
    """Fetch recent posts of sources and add unseen ones to reddit_posts.

    Returns counts plus `new_urls` (newly added posts, in scan order).
    """
    db = SessionLocal()
    scanned = failed = added = skipped = duplicates = 0
    new_urls = []
    new_posts = []
    batch_media = {}
    existing_cache = {}
    delay = float(config.get("reddit", {}).get("request_delay_seconds") or 0)

    try:
        query = db.query(RedditSource).filter(RedditSource.paused.isnot(True))
        if manual_only:
            query = query.filter(RedditSource.performer_id.is_(None))
        if source_ids:
            query = query.filter(RedditSource.id.in_(source_ids))
        sources = query.all()
        print(f"Scanning Reddit sources: {len(sources)}")

        for index, source in enumerate(sources):
            if index and delay:
                time.sleep(delay)

            try:
                posts = fetch_source_posts(config, source.source_type, source.source_name, limit)
            except SourceScanError as exc:
                failed += 1
                print(f"SOURCE FAILED {source.source_type}:{source.source_name}: {exc}")
                continue

            # One bulk lookup per source instead of one query per post.
            missing_ids = {
                post["reddit_id"]
                for post in posts
                if post.get("reddit_id") and post["reddit_id"] not in existing_cache
            }
            if missing_ids:
                missing_ids = list(missing_ids)
                for start in range(0, len(missing_ids), 500):
                    chunk = missing_ids[start : start + 500]
                    for row in db.query(RedditPost).filter(RedditPost.reddit_id.in_(chunk)).all():
                        existing_cache[row.reddit_id] = row

            source.last_scan = utcnow()
            new_here = 0
            for post in posts:
                existing = existing_cache.get(post["reddit_id"])
                if existing:
                    if existing.posted_at is None and post.get("posted_at"):
                        existing.posted_at = post["posted_at"]
                    if not existing.author and post.get("author"):
                        existing.author = post["author"]
                    if post.get("media_urls"):
                        media_urls_json = json.dumps(post["media_urls"])
                        if existing.media_urls != media_urls_json:
                            existing.media_urls = media_urls_json
                    skipped += 1
                    continue

                media_key = post.get("media_key")
                if media_key and media_key in batch_media:
                    duplicates += 1
                    print(
                        f"SKIPPED duplicate media in batch: {post['reddit_id']} "
                        f"(same as {batch_media[media_key]})"
                    )
                    continue

                post_source = source.source_name
                if source.source_type == "multireddit" and post.get("subreddit"):
                    post_source = post["subreddit"].lower()
                row = RedditPost(
                    reddit_id=post["reddit_id"],
                    source=post_source,
                    url=post["url"],
                    title=post.get("title"),
                    author=post.get("author"),
                    posted_at=post.get("posted_at"),
                    media_urls=json.dumps(post.get("media_urls") or []),
                    downloaded=False,
                )
                db.add(row)
                existing_cache[post["reddit_id"]] = row
                new_urls.append(post["url"])
                new_posts.append(
                    {
                        "reddit_id": post["reddit_id"],
                        "url": post["url"],
                        "title": post.get("title"),
                        "author": post.get("author"),
                        "media_urls": post.get("media_urls") or [],
                    }
                )
                added += 1
                new_here += 1
                if media_key:
                    batch_media[media_key] = post["reddit_id"]

            db.commit()
            scanned += 1
            print(f"{source.source_type}:{source.source_name}: {len(posts)} posts, {new_here} new")

    finally:
        db.close()

    print(
        f"Sources scanned: {scanned}, failed: {failed}, new posts: {added}, "
        f"known: {skipped}, duplicate media skipped: {duplicates}"
    )
    return {
        "sources_scanned": scanned,
        "sources_failed": failed,
        "posts_new": added,
        "posts_known": skipped,
        "posts_duplicates": duplicates,
        "new_urls": new_urls,
        "new_posts": new_posts,
    }


def run(config):
    result = scan_sources(config)
    result.pop("new_urls", None)
    new_posts = result.pop("new_posts", [])
    try:
        from app.commands import placeholders

        pending = placeholders.pending_posts()
        result.update(placeholders.create_placeholder_galleries(config, pending or new_posts))
    except Exception as exc:
        print(f"Placeholder galleries failed: {type(exc).__name__}: {exc}")
    return result
