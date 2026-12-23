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
# Flush placeholder galleries to Stash every N newly discovered/changed posts so a large scan
# starts showing placeholders immediately instead of waiting for all sources and downloads.
PLACEHOLDER_FLUSH_POSTS = 100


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
        if (
            domain in ("i.redd.it", "i.imgur.com", "imgur.com", "v.redd.it", "v.reddit.com")
            or IMAGE_EXT_PATTERN.search(clean)
            or VIDEO_EXT_PATTERN.search(clean)
        ):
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
                if media.get("status") in (None, "valid"):
                    source = media.get("s") or {}
                    media_url = source.get("u") or source.get("gif") or source.get("mp4")
                    if media_url:
                        add(html.unescape(media_url).partition("?")[0].replace("/preview.", "/i.", 1))

    if domain == "redgifs.com" or "redgifs.com/watch/" in url or "redgifs.com/ifr/" in url:
        # Prefer redgifs' direct MP4 (has audio) derived from the oEmbed poster URL. Reddit's own
        # preview MP4 (v.redd.it) is silent, so use it only as a fallback.
        oembed = (data.get("media") or {}).get("oembed") or (data.get("secure_media") or {}).get("oembed") or {}
        thumb_url = str(oembed.get("thumbnail_url") or "")
        direct = re.match(
            r"https?://media\.redgifs\.com/(.+?)-(?:poster|mobile|silent)\.jpe?g", thumb_url, re.IGNORECASE
        )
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
                    embed_content = str((data.get("secure_media_embed") or {}).get("content") or "")
                    for frame in re.findall(r'src="([^"]+)"', embed_content):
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
        # Reddit ignores ?sort=new on profile listings; /new.json is the reliable newest listing.
        return f"https://www.reddit.com/user/{source_name}/new.json"
    if source_type == "subreddit":
        return f"https://www.reddit.com/r/{source_name}/.json"
    if source_type == "multireddit":
        owner, _, multi = (source_name or "").partition("/")
        if owner and multi:
            # Multireddit .json ignores ?sort=new and returns hot; use the explicit /new.json path.
            return f"https://www.reddit.com/user/{owner}/m/{multi}/new.json"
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


def fetch_source_posts(
    config,
    source_type,
    source_name,
    limit=None,
    session=None,
    is_known=None,
    incremental=True,
):
    """Recent posts of a subreddit/user/multireddit via Reddit's JSON listing with pagination.

    With incremental=True and is_known, stop paging as soon as a known (already stored) post is
    reached; sorted-new listings only get older after that. Weighted multireddit pools still need
    the full candidate window.
    """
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
    http = session or requests
    stop_on_known = bool(incremental and is_known and not weights)

    while len(posts) < fetch_limit:
        params = {"limit": min(100, max(fetch_limit - len(posts), 1)), "sort": "new", "raw_json": "1"}
        if after:
            params["after"] = after
        try:
            response = http.get(endpoint, params=params, headers=headers, timeout=LISTING_TIMEOUT)
        except requests.RequestException as exc:
            raise SourceScanError(f"could not reach Reddit for {source_type}:{source_name}: {exc}") from None
        try:
            status_code = response.status_code
            if status_code == 404:
                raise SourceScanError(f"Not found or private: {source_type}:{source_name}")
            if status_code == 403:
                raise SourceScanError(
                    f"Reddit refused {source_type}:{source_name} (HTTP 403; cookies may be expired or it is private)"
                )
            if status_code >= 400:
                raise SourceScanError(f"Reddit returned HTTP {status_code} for {source_type}:{source_name}")
            try:
                listing = response.json().get("data") or {}
            except ValueError:
                raise SourceScanError(f"Reddit returned no JSON for {source_type}:{source_name}") from None
        finally:
            close = getattr(response, "close", None)
            if close:
                close()

        children = listing.get("children") or []
        page_ids = []
        if stop_on_known:
            for child in children:
                if child.get("kind") != "t3":
                    continue
                data = child.get("data") or {}
                if data.get("stickied") or data.get("pinned"):
                    continue
                post_id = str(data.get("id") or "").lower()
                if post_id:
                    page_ids.append(f"t3_{post_id}")
        known_on_page = set(is_known(page_ids)) if stop_on_known and page_ids else set()
        reached_known = False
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
            reddit_id = f"t3_{post_id}"
            if stop_on_known and reddit_id in known_on_page:
                reached_known = True
                break
            seen.add(post_id)
            permalink = data.get("permalink") or f"/comments/{post_id}/"
            post_url = "https://www.reddit.com" + permalink if str(permalink).startswith("/") else str(permalink)
            posts.append(
                {
                    "reddit_id": reddit_id,
                    "title": data.get("title"),
                    "url": post_url,
                    "author": data.get("author"),
                    "subreddit": data.get("subreddit"),
                    "posted_at": _posted_at(data.get("created_utc")),
                    "media_urls": _media_urls(data),
                    "media_key": _media_key(data),
                }
            )

        if reached_known:
            break
        after = listing.get("after")
        if not after or not children:
            break

    if source_type == "multireddit" and weights:
        posts = apply_subreddit_weights(posts, weights, limit)
    return posts


def scan_sources(config, manual_only=False, limit=None, source_ids=None, on_posts=None):
    """Fetch recent posts of sources and add unseen ones to reddit_posts.

    Returns counts plus `new_urls` (newly added posts, in scan order). When `on_posts` is given,
    it receives batches of new/changed post dicts as they are discovered (after each source, and
    every PLACEHOLDER_FLUSH_POSTS posts) so callers can create placeholder galleries immediately.
    """
    db = SessionLocal()
    scanned = failed = added = skipped = duplicates = placeholder_galleries_created = 0
    new_urls = []
    new_posts = []
    updated_posts = []
    pending_placeholder_posts = []
    batch_media = {}
    existing_cache = {}
    delay = float(config.get("reddit", {}).get("request_delay_seconds") or 0)
    session = requests.Session()

    def flush_placeholders(force=False):
        nonlocal placeholder_galleries_created
        if on_posts is None or not pending_placeholder_posts:
            return
        if not force and len(pending_placeholder_posts) < PLACEHOLDER_FLUSH_POSTS:
            return
        batch = list(pending_placeholder_posts)
        try:
            outcome = on_posts(batch) or {}
        except Exception as exc:
            print(f"Placeholder galleries failed: {type(exc).__name__}: {exc}")
            return
        pending_placeholder_posts.clear()
        placeholder_galleries_created += int(outcome.get("placeholder_galleries_created") or 0)

    try:
        query = db.query(RedditSource).filter(RedditSource.paused.isnot(True))
        if manual_only:
            query = query.filter(RedditSource.performer_id.is_(None))
        if source_ids:
            query = query.filter(RedditSource.id.in_(source_ids))
        sources = query.all()
        print(f"Scanning Reddit sources: {len(sources)}")

        def lookup_known(reddit_ids):
            missing = [rid for rid in reddit_ids if rid and rid not in existing_cache]
            if missing:
                for start in range(0, len(missing), 500):
                    chunk = missing[start : start + 500]
                    for row in db.query(RedditPost).filter(RedditPost.reddit_id.in_(chunk)).all():
                        existing_cache[row.reddit_id] = row
            return {rid for rid in reddit_ids if rid in existing_cache}

        for index, source in enumerate(sources):
            if index and delay:
                time.sleep(delay)

            try:
                posts = fetch_source_posts(
                    config,
                    source.source_type,
                    source.source_name,
                    limit,
                    session=session,
                    is_known=lookup_known,
                )
            except SourceScanError as exc:
                failed += 1
                print(f"SOURCE FAILED {source.source_type}:{source.source_name}: {exc}")
                continue

            # One bulk lookup per source instead of one query per post.
            missing_ids = {
                post["reddit_id"] for post in posts if post.get("reddit_id") and post["reddit_id"] not in existing_cache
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
                    changed = False
                    if existing.posted_at is None and post.get("posted_at"):
                        existing.posted_at = post["posted_at"]
                        changed = True
                    if not existing.author and post.get("author"):
                        existing.author = post["author"]
                        changed = True
                    if post.get("media_urls"):
                        media_urls_json = json.dumps(post["media_urls"])
                        if existing.media_urls != media_urls_json:
                            existing.media_urls = media_urls_json
                            changed = True
                    if changed and existing.url:
                        changed_post = {
                            "reddit_id": existing.reddit_id,
                            "url": existing.url,
                            "title": existing.title,
                            "author": existing.author,
                            "media_urls": post.get("media_urls") or [],
                        }
                        updated_posts.append(changed_post)
                        if on_posts is not None:
                            pending_placeholder_posts.append(changed_post)
                            if len(pending_placeholder_posts) >= PLACEHOLDER_FLUSH_POSTS:
                                db.commit()
                                flush_placeholders(force=True)
                    skipped += 1
                    continue

                media_key = post.get("media_key")
                if media_key and media_key in batch_media:
                    duplicates += 1
                    print(f"SKIPPED duplicate media in batch: {post['reddit_id']} (same as {batch_media[media_key]})")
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
                new_post = {
                    "reddit_id": post["reddit_id"],
                    "url": post["url"],
                    "title": post.get("title"),
                    "author": post.get("author"),
                    "media_urls": post.get("media_urls") or [],
                }
                new_posts.append(new_post)
                if on_posts is not None:
                    pending_placeholder_posts.append(new_post)
                    if len(pending_placeholder_posts) >= PLACEHOLDER_FLUSH_POSTS:
                        db.commit()
                        flush_placeholders(force=True)
                added += 1
                new_here += 1
                if media_key:
                    batch_media[media_key] = post["reddit_id"]

            db.commit()
            flush_placeholders(force=True)
            scanned += 1
            print(f"{source.source_type}:{source.source_name}: {len(posts)} posts, {new_here} new")

    finally:
        session.close()
        db.close()

    # Avoid duplicate placeholder refreshes when the same existing post changed multiple times.
    deduped_updated = {}
    for post in updated_posts:
        deduped_updated[post["reddit_id"]] = post
    updated_posts = list(deduped_updated.values())

    print(
        f"Sources scanned: {scanned}, failed: {failed}, new posts: {added}, "
        f"known: {skipped}, duplicate media skipped: {duplicates}"
    )
    result = {
        "sources_scanned": scanned,
        "sources_failed": failed,
        "posts_new": added,
        "posts_known": skipped,
        "posts_duplicates": duplicates,
        "new_urls": new_urls,
        "new_posts": new_posts,
        "updated_posts": updated_posts,
    }
    if on_posts is not None:
        result["placeholder_galleries_created"] = placeholder_galleries_created
    return result


def run(config):
    from app.commands import placeholders

    flushed_any = False

    def flush_posts(posts):
        nonlocal flushed_any
        flushed_any = True
        return placeholders.create_placeholder_galleries(config, posts)

    try:
        result = scan_sources(config, on_posts=flush_posts)
    except TypeError as exc:
        if "on_posts" not in str(exc):
            raise
        # Compatibility for callers/tests that replace scan_sources without on_posts support.
        result = scan_sources(config)
    result.pop("new_urls", None)
    new_posts = result.pop("new_posts", [])
    updated_posts = result.pop("updated_posts", [])
    posts_to_update = new_posts + updated_posts
    try:
        if posts_to_update and not flushed_any:
            result.update(placeholders.create_placeholder_galleries(config, posts_to_update))
    except Exception as exc:
        print(f"Placeholder galleries failed: {type(exc).__name__}: {exc}")
    return result
