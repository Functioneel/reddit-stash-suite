import hmac
import json
import os
import threading
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from urllib.parse import urljoin, urlparse

import requests
from apscheduler.schedulers.background import BackgroundScheduler
from apscheduler.triggers.interval import IntervalTrigger
from fastapi import Depends, FastAPI, Header, HTTPException, Query, Request, Response, status
from fastapi.responses import FileResponse, JSONResponse, StreamingResponse
from pydantic import BaseModel, Field

from app import __version__
from app.commands import performer_links, placeholders, retention, source_scan
from app.database.database import SessionLocal
from app.database.models import RedditSource
from app.providers.reddit.rss import CookieError, login_cookie_status, parse_cookie_export, save_cookies
from app.reddit.parser import parse_post_url, parse_source_input
from app.runtime import media_cache as media_cache_module
from app.runtime import post_downloads, runner, ui_settings
from app.runtime import scene_posters as scene_posters_module
from app.runtime.sync_state import read_status, write_status
from app.settings import DATA_DIR, load_config
from app.stash.client import StashClient, StashError

SCHEDULER_CONFIG_FILE = os.path.join(DATA_DIR, "scheduler-config.json")
JOB_ID = "reddit-sync"
# First automatic run after enabling, when no sync ever ran.
FIRST_RUN_DELAY = timedelta(minutes=5)
# An overdue run (e.g. after a restart) starts this long after startup.
OVERDUE_RUN_DELAY = timedelta(minutes=1)

config = load_config()
scheduler = BackgroundScheduler(timezone="UTC")
_media_cache = None


def get_media_cache():
    global _media_cache
    if _media_cache is None:
        _media_cache = media_cache_module.make_media_cache(config)
    return _media_cache


_scene_poster_cache = None


def get_scene_poster_cache():
    global _scene_poster_cache
    if _scene_poster_cache is None:
        _scene_poster_cache = scene_posters_module.make_scene_poster_cache(config)
    return _scene_poster_cache


# POST /api/download with wait=true returns 202 with the running job after this long.
DOWNLOAD_WAIT_SECONDS = 30 * 60


class SchedulerConfig(BaseModel):
    enabled: bool = False
    interval_hours: float = Field(default=1, gt=0)


class CookiesRequest(BaseModel):
    # Cookie-Editor JSON export or Netscape cookies.txt, as pasted.
    cookies: str = Field(max_length=200_000)


class PostListRequest(BaseModel):
    # Post links as seen in the browser (userscript) or shared from the phone.
    urls: list[str] = Field(min_length=1, max_length=200)


class DownloadRequest(BaseModel):
    url: str
    wait: bool = False


class SourceRequest(BaseModel):
    # Subreddit/user: r/NAME, u/NAME, @NAME, a bare name (subreddit), or a full Reddit URL.
    url: str = Field(max_length=500)


class SourceCheckRequest(BaseModel):
    # false: only manually added sources; true: also performer Reddit URLs.
    all: bool = False


class ClearDownloadsRequest(BaseModel):
    # None = all finished jobs, or a status such as "failed".
    status: str | None = None


class PerformerLinkRequest(BaseModel):
    performer_id: str | None = None
    # true: remove every performer from downloaded Reddit scenes/images/galleries
    all: bool = False


class OptionsRequest(BaseModel):
    external_media_only: bool | None = None
    source_post_limit: int | None = None
    retention_max_posts: int | None = None
    retention_keep_ocount: int | None = None


class WeightsConfigRequest(BaseModel):
    config: dict


def source_to_dict(source):
    if source.source_type == "multireddit":
        owner, _, multi = (source.source_name or "").partition("/")
        label = "m/" + (source.source_name or "")
        url = f"https://www.reddit.com/user/{owner}/m/{multi}/"
    elif source.source_type == "subreddit":
        label = "r/" + (source.source_name or "")
        url = "https://www.reddit.com/r/" + (source.source_name or "") + "/"
    else:
        label = "u/" + (source.source_name or "")
        url = "https://www.reddit.com/user/" + (source.source_name or "") + "/"
    return {
        "id": source.id,
        "source_type": source.source_type,
        "source_name": source.source_name,
        "label": label,
        "url": url,
        "last_scan": source.last_scan.isoformat() if source.last_scan else None,
        "manual": source.performer_id is None,
        "paused": bool(source.paused),
    }


def list_sources(manual_only=True):
    post_downloads.ensure_db(config)
    db = SessionLocal()
    try:
        query = db.query(RedditSource)
        if manual_only:
            query = query.filter(RedditSource.performer_id.is_(None))
        sources = query.order_by(RedditSource.source_type, RedditSource.source_name).all()
        return [source_to_dict(source) for source in sources]
    finally:
        db.close()


def load_scheduler_config():
    data = {"enabled": False, "interval_hours": 1.0}
    try:
        with open(SCHEDULER_CONFIG_FILE) as f:
            data.update(json.load(f))
    except (OSError, ValueError):
        pass
    return data


def save_scheduler_config(data):
    os.makedirs(DATA_DIR, exist_ok=True)
    temp_file = SCHEDULER_CONFIG_FILE + ".tmp"
    with open(temp_file, "w") as f:
        json.dump(data, f, indent=2)
    os.replace(temp_file, SCHEDULER_CONFIG_FILE)


def _parse_time(value):
    try:
        return datetime.fromisoformat(value) if value else None
    except ValueError:
        return None


def compute_next_run(interval, last_started_at, now=None):
    """Next run based on the last sync, so restarts and config pushes never postpone it."""
    now = now or datetime.now(UTC)
    if last_started_at is None:
        return now + FIRST_RUN_DELAY

    candidate = last_started_at + interval
    return max(candidate, now + OVERDUE_RUN_DELAY) if candidate < now else candidate


def scheduled_sync():
    try:
        result = runner.start_sync("scheduler", wait=True)
        print(f"Scheduled sync finished with exit code {result['exit_code']}", flush=True)
    except runner.AlreadyRunning:
        print("Scheduled sync skipped: sync already running", flush=True)


def apply_scheduler_config(data):
    """(Re)schedule the job. Does nothing when the job already matches the config."""
    job = scheduler.get_job(JOB_ID)

    if not data["enabled"]:
        if job:
            scheduler.remove_job(JOB_ID)
        return

    interval = timedelta(hours=float(data["interval_hours"]))
    if job and job.trigger.interval == interval:
        return

    last_started = _parse_time(read_status().get("last_started_at"))
    next_run = compute_next_run(interval, last_started)

    scheduler.add_job(
        scheduled_sync,
        trigger=IntervalTrigger(seconds=interval.total_seconds(), start_date=next_run, timezone="UTC"),
        id=JOB_ID,
        replace_existing=True,
        max_instances=1,
        coalesce=True,
        misfire_grace_time=3600,
    )


def get_scheduler_status():
    data = load_scheduler_config()
    job = scheduler.get_job(JOB_ID)
    next_run_at = job.next_run_time.astimezone(UTC).isoformat() if job and job.next_run_time else None
    return {
        "enabled": bool(data["enabled"]),
        "interval_hours": float(data["interval_hours"]),
        "next_run_at": next_run_at,
    }


def require_token(authorization: str | None = Header(default=None)):
    token = config["agent"]["token"]
    if not token:
        return
    if not hmac.compare_digest((authorization or "").encode(), f"Bearer {token}".encode()):
        raise HTTPException(status_code=401, detail="Missing or wrong API token")


@asynccontextmanager
async def lifespan(app):
    if not config["agent"]["token"]:
        print("WARNING: AGENT_TOKEN is not set; the API is open to everyone who can reach this port.", flush=True)

    post_downloads.mark_interrupted()
    scheduler.start()
    try:
        apply_scheduler_config(load_scheduler_config())
        if os.environ.get("SCENE_POSTER_WARM_ON_START", "1") != "0":
            threading.Thread(target=warm_scene_posters, name="scene-poster-warm-startup", daemon=True).start()
        yield
    finally:
        scheduler.shutdown(wait=False)


app = FastAPI(title="Reddit Stash Agent API", version=__version__, lifespan=lifespan)
api = [Depends(require_token)]


@app.get("/api/health")
def health():
    return {
        "status": "ok",
        "service": "reddit-stash-agent",
        "version": __version__,
        "auth_required": bool(config["agent"]["token"]),
    }


@app.get("/api/status", dependencies=api)
def get_status():
    result = read_status()
    result["scheduler"] = get_scheduler_status()
    result["reddit_cookies"] = login_cookie_status(config["reddit"]["cookies"])
    result["last_download"] = post_downloads.last_job()
    result["version"] = __version__
    return result


@app.get("/api/dashboard", dependencies=api)
def get_dashboard(downloads: int = Query(default=20, ge=1, le=post_downloads.KEEP_JOBS)):
    """Status and recent download jobs in one request for the Stash plugin page."""
    return {"status": get_status(), "downloads": post_downloads.list_jobs(downloads)}


@app.get("/api/config", dependencies=api)
def get_config():
    return get_scheduler_status()


@app.put("/api/config", dependencies=api)
def update_config(new_config: SchedulerConfig):
    data = {"enabled": new_config.enabled, "interval_hours": float(new_config.interval_hours)}
    save_scheduler_config(data)
    apply_scheduler_config(data)
    return get_scheduler_status()


@app.post("/api/sync", status_code=status.HTTP_202_ACCEPTED, dependencies=api)
def start_sync():
    try:
        result = runner.start_sync("api")
    except runner.AlreadyRunning:
        raise HTTPException(status_code=409, detail="Sync already running") from None
    except runner.StartError as exc:
        raise HTTPException(status_code=500, detail=str(exc)) from None

    return {"accepted": True, "pid": result["pid"], "message": "Sync started"}


@app.post("/api/sync/cancel", status_code=status.HTTP_202_ACCEPTED, dependencies=api)
def cancel_sync():
    if not runner.cancel_sync():
        raise HTTPException(status_code=409, detail="No sync running that this agent can cancel")
    return {"accepted": True, "message": "Cancel requested"}


@app.get("/api/logs", dependencies=api)
def get_logs(lines: int = Query(default=200, ge=1, le=5000)):
    log_file = read_status().get("log_file")
    return {"log_file": log_file, "lines": runner.tail(log_file, lines).splitlines()}


@app.post("/api/logs/clear", dependencies=api)
def clear_logs():
    """Delete the stored sync run logs of the current/last run."""
    current = read_status()
    if current.get("running"):
        raise HTTPException(status_code=409, detail="A sync is running; cancel it before clearing logs")
    removed = runner.clear_logs()
    current["log_file"] = None
    write_status(current)
    print(f"Sync logs cleared ({removed} files)", flush=True)
    return {"cleared": removed}


@app.post("/api/download", status_code=status.HTTP_202_ACCEPTED, dependencies=api)
def download_post(request: DownloadRequest, response: Response):
    """Queue a download of one Reddit post. wait=true blocks until it ends (200)."""
    try:
        parse_post_url(request.url)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from None

    job = post_downloads.submit(config, request.url)
    if request.wait:
        job = post_downloads.wait(job["id"], DOWNLOAD_WAIT_SECONDS)
        if job["status"] not in post_downloads.ACTIVE:
            response.status_code = status.HTTP_200_OK
    return job


@app.get("/api/download/{job_id}", dependencies=api)
def get_download(job_id: str):
    job = post_downloads.get_job(job_id)
    if job is None:
        raise HTTPException(status_code=404, detail="Unknown download")
    return job


@app.get("/api/downloads", dependencies=api)
def list_downloads(limit: int = Query(default=20, ge=1, le=post_downloads.KEEP_JOBS)):
    return {"downloads": post_downloads.list_jobs(limit)}


@app.post("/api/downloads/clear", dependencies=api)
def clear_downloads(request: ClearDownloadsRequest):
    """Remove finished download jobs from the recent list (and their logs). Active jobs stay."""
    result = post_downloads.clear_jobs(request.status)
    if result["removed"]:
        print(f"Download history cleared ({result['removed']} jobs)", flush=True)
    return result


@app.put("/api/cookies", dependencies=api)
def update_cookies(request: CookiesRequest):
    """Replace the Reddit login cookies used for RSS and downloads."""
    try:
        cookies = parse_cookie_export(request.cookies)
    except CookieError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from None

    path = config["reddit"]["cookies"]
    save_cookies(cookies, path)
    print(f"Reddit cookies updated ({len(cookies)} cookies)", flush=True)
    return login_cookie_status(path)


@app.get("/api/options", dependencies=api)
def get_options():
    settings = ui_settings.load_settings()
    retention = ui_settings.retention_settings(config)
    return {
        "external_media_only": bool(settings.get("external_media_only")),
        "source_post_limit": ui_settings.source_post_limit(config),
        "retention_max_posts": retention["max_posts"],
        "retention_keep_ocount": retention["keep_ocount"],
    }


@app.put("/api/options", dependencies=api)
def update_options(request: OptionsRequest):
    ui_settings.update_settings(request.model_dump(exclude_unset=True))
    return get_options()


@app.get("/api/weights", dependencies=api)
def get_weights():
    return ui_settings.load_settings().get("weights") or {"active_preset": "Default", "presets": {"Default": {}}}


@app.put("/api/weights", dependencies=api)
def update_weights(request: WeightsConfigRequest):
    return ui_settings.save_weights(request.config)


@app.get("/api/sources", dependencies=api)
def get_sources(all: bool = Query(default=False)):
    """Subreddits and users added in the UI (or all sources with all=true)."""
    return {"sources": list_sources(manual_only=not all)}


@app.post("/api/sources", dependencies=api)
def add_source(request: SourceRequest):
    try:
        source_type, source_name = parse_source_input(request.url)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from None

    post_downloads.ensure_db(config)
    db = SessionLocal()
    try:
        existing = (
            db.query(RedditSource)
            .filter(
                RedditSource.performer_id.is_(None),
                RedditSource.source_type == source_type,
                RedditSource.source_name == source_name,
            )
            .first()
        )
        if existing is not None:
            return {"source": source_to_dict(existing), "already_exists": True}

        source = RedditSource(performer_id=None, source_type=source_type, source_name=source_name)
        db.add(source)
        db.commit()
        db.refresh(source)
        print(f"Manual Reddit source added: {source_type}:{source_name}", flush=True)
        return {"source": source_to_dict(source), "already_exists": False}
    finally:
        db.close()


@app.delete("/api/sources/{source_id}", dependencies=api)
def remove_source(source_id: int):
    post_downloads.ensure_db(config)
    db = SessionLocal()
    try:
        source = db.query(RedditSource).filter_by(id=source_id).first()
        if source is None:
            raise HTTPException(status_code=404, detail="Unknown source")
        if source.performer_id is not None:
            raise HTTPException(
                status_code=400,
                detail="This source comes from a Stash performer; remove the Reddit URL on the performer instead",
            )
        label = source_to_dict(source)["label"]
        db.delete(source)
        db.commit()
        print(f"Manual Reddit source removed: {source.source_type}:{source.source_name}", flush=True)
        return {"removed": True, "label": label}
    finally:
        db.close()


@app.post("/api/sources/check", dependencies=api)
def check_sources(request: SourceCheckRequest):
    """Scan sources for recent posts and queue the new ones for download."""
    post_downloads.ensure_db(config)
    flushed_any = False
    placeholder_galleries_created = 0

    def flush_posts(posts):
        nonlocal flushed_any, placeholder_galleries_created
        flushed_any = True
        outcome = placeholders.create_placeholder_galleries(config, posts) or {}
        placeholder_galleries_created += int(outcome.get("placeholder_galleries_created") or 0)
        return outcome

    try:
        result = source_scan.scan_sources(config, manual_only=not request.all, on_posts=flush_posts)
    except TypeError as exc:
        if "on_posts" not in str(exc):
            raise
        # Compatibility for callers/tests that replace scan_sources without on_posts support.
        result = source_scan.scan_sources(config, manual_only=not request.all)
    new_posts = result.get("new_posts") or []
    updated_posts = result.get("updated_posts") or []
    result.pop("new_urls", None)
    result.pop("new_posts", None)
    result.pop("updated_posts", None)
    if flushed_any:
        result["placeholder_galleries_created"] = placeholder_galleries_created
    try:
        result.update(retention.run(config, dry_run=False))
    except Exception as exc:
        print(f"Retention failed: {type(exc).__name__}: {exc}", flush=True)
    try:
        if (new_posts or updated_posts) and not flushed_any:
            result.update(placeholders.create_placeholder_galleries(config, new_posts + updated_posts))
    except Exception as exc:
        print(f"Placeholder galleries failed: {type(exc).__name__}: {exc}", flush=True)
    pending_posts = placeholders.pending_posts()
    sync_started = False
    posts = []
    queued = 0

    if ui_settings.external_media_only():
        return {**result, "queued": 0, "sync_started": False, "external_media_only": True, "posts": []}

    # Queue every pending post, including placeholders created while External media only was on.
    new_urls = [post.get("url") for post in pending_posts if post.get("url")]

    # A large batch is much faster through the sync pipeline (parallel gallery-dl downloads and
    # one Stash scan for all files) than as individual post-download jobs.
    if len(new_urls) > 25:
        try:
            runner.start_sync("api")
            sync_started = True
            queued = len(new_urls)
            print(f"Started bulk sync for {len(new_urls)} new posts", flush=True)
        except runner.AlreadyRunning:
            posts = post_downloads.submit_many(config, new_urls)
            queued = sum(1 for post in posts if post.get("status") == "queued")
        except runner.StartError as exc:
            print(f"Could not start bulk sync ({exc}); queueing individual post downloads", flush=True)
            posts = post_downloads.submit_many(config, new_urls)
            queued = sum(1 for post in posts if post.get("status") == "queued")
    elif new_urls:
        posts = post_downloads.submit_many(config, new_urls)
        queued = sum(1 for post in posts if post.get("status") == "queued")

    return {
        **result,
        "queued": queued,
        "sync_started": sync_started,
        "posts": posts,
    }


@app.post("/api/retention/run", dependencies=api)
def run_retention():
    """Prune old Reddit posts beyond retention.max_posts unless marked with o_counter >= keep_ocount."""
    post_downloads.ensure_db(config)
    try:
        return retention.run(config, dry_run=False)
    except StashError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from None


@app.post("/api/performers/link", dependencies=api)
def link_performer(request: PerformerLinkRequest):
    performer_id = str(request.performer_id or "").strip()
    if not performer_id:
        raise HTTPException(status_code=400, detail="performer_id is required")
    post_downloads.ensure_db(config)
    try:
        return performer_links.link_performer(config, performer_id)
    except performer_links.PerformerLinkError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from None
    except StashError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from None


@app.post("/api/performers/unlink", dependencies=api)
def unlink_performer(request: PerformerLinkRequest):
    post_downloads.ensure_db(config)
    try:
        if request.all:
            return performer_links.unlink_all_performers(config)
        performer_id = str(request.performer_id or "").strip()
        if not performer_id:
            raise HTTPException(status_code=400, detail="performer_id is required unless all is true")
        return performer_links.unlink_performer(config, performer_id)
    except performer_links.PerformerLinkError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from None
    except StashError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from None


@app.post("/api/posts/lookup", dependencies=api)
def lookup_posts(request: PostListRequest):
    """Which of these posts the agent already has: downloaded | queued | new | unknown | invalid."""
    return {"posts": post_downloads.lookup(config, request.urls)}


@app.post("/api/posts/download", status_code=status.HTTP_202_ACCEPTED, dependencies=api)
def download_posts(request: PostListRequest):
    """Queue all posts the agent does not have yet (one download job each, run one after another)."""
    posts = post_downloads.submit_many(config, request.urls)
    counts = {}
    for post in posts:
        counts[post["status"]] = counts.get(post["status"], 0) + 1
    return {"posts": posts, "counts": counts}


MEDIA_PROXY_HOSTS = {"media.redgifs.com", "redgifs.com", "v.redd.it"}


def media_proxy_allowed(url):
    try:
        parsed = urlparse(url)
    except ValueError:
        return False
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        return False
    if parsed.port not in (None, 80, 443):
        return False
    host = parsed.hostname.lower().rstrip(".")
    return host in MEDIA_PROXY_HOSTS or host.endswith(".redgifs.com") or host.endswith(".redd.it")


MEDIA_CONTENT_TYPES = {
    ".mp4": "video/mp4",
    ".m4v": "video/mp4",
    ".webm": "video/webm",
    ".mov": "video/quicktime",
}


def _cached_file_response(request: Request, path: str):
    try:
        size = os.path.getsize(path)
    except OSError:
        raise HTTPException(status_code=502, detail="Cached media unavailable") from None
    content_type = MEDIA_CONTENT_TYPES.get(os.path.splitext(path)[1].lower(), "application/octet-stream")
    range_header = request.headers.get("range")
    start = 0
    end = size - 1
    status_code = 200
    headers = {"Accept-Ranges": "bytes", "Cache-Control": "public, max-age=3600"}
    if range_header:
        match = range_header.strip()
        if not match.startswith("bytes=") or "," in match:
            raise HTTPException(status_code=416, detail="Invalid Range header")
        spec = match[len("bytes=") :].strip()
        first, _, last = spec.partition("-")
        try:
            if first == "":
                suffix = int(last)
                if suffix <= 0:
                    raise ValueError
                start = max(0, size - suffix)
            else:
                start = int(first)
                end = int(last) if last else size - 1
            if start < 0 or start >= size or end < start:
                raise ValueError
            end = min(end, size - 1)
        except ValueError:
            return Response(status_code=416, headers={"Content-Range": f"bytes */{size}"})
        status_code = 206
        headers["Content-Range"] = f"bytes {start}-{end}/{size}"
    headers["Content-Length"] = str(max(0, end - start + 1))
    if request.method == "HEAD":
        return Response(status_code=status_code, headers=headers, media_type=content_type)

    file_handle = open(path, "rb")
    file_handle.seek(start)

    def file_body():
        remaining = end - start + 1
        try:
            while remaining > 0:
                chunk = file_handle.read(min(64 * 1024, remaining))
                if not chunk:
                    break
                remaining -= len(chunk)
                yield chunk
        finally:
            file_handle.close()

    return StreamingResponse(file_body(), status_code=status_code, media_type=content_type, headers=headers)


@app.get("/api/media-cache/status", dependencies=api)
def media_cache_status():
    return get_media_cache().stats()


SCENE_POSTER_QUERY = "query($id: ID!) { findScene(id: $id) { id files { path } } }"
SCENE_POSTER_WARM_QUERY = (
    "query($page: Int) { findScenes(filter: { per_page: 200, page: $page, "
    'sort: "created_at", direction: DESC }) { count scenes { id files { path } } } }'
)


def warm_scene_posters():
    """Fetch local scene paths from Stash and generate missing thumbnails in background."""
    try:
        client = StashClient.from_config(config)
        cache = get_scene_poster_cache()
        items = []
        page = 1
        while page <= 50:
            data = client.query(SCENE_POSTER_WARM_QUERY, {"page": page})
            result = (data or {}).get("findScenes") or {}
            scenes = result.get("scenes") or []
            total = int(result.get("count") or 0)
            for scene in scenes:
                files = scene.get("files") or []
                source_path = next((item.get("path") for item in files if item.get("path")), None)
                if source_path and scene.get("id") is not None:
                    items.append((scene["id"], source_path))
            if not scenes or page * 200 >= total:
                break
            page += 1
        queued = cache.warm(items)
        print(f"Scene poster warm: queued {queued} of {len(items)} local scenes", flush=True)
    except Exception as exc:
        print(f"Scene poster warm failed: {exc}", flush=True)


@app.get("/api/scene-poster/{scene_id}")
def scene_poster(scene_id: int):
    """Cached first-frame JPEG for a local Stash scene (used by /gmp-thumb/<id>)."""
    cache = get_scene_poster_cache()
    path = cache.get_path(scene_id)
    if not path:
        try:
            data = StashClient.from_config(config).query(SCENE_POSTER_QUERY, {"id": str(scene_id)})
        except Exception:
            raise HTTPException(status_code=404, detail="Scene poster unavailable") from None
        files = ((data or {}).get("findScene") or {}).get("files") or []
        source_path = next((item.get("path") for item in files if item.get("path")), None)
        if not source_path:
            raise HTTPException(status_code=404, detail="Scene file unavailable")
        path = cache.generate(scene_id, source_path)
    if not path:
        raise HTTPException(status_code=404, detail="Scene poster unavailable")
    return FileResponse(
        path,
        media_type="image/jpeg",
        headers={"Cache-Control": "public, max-age=86400"},
    )


def _serve_cached_media(request: Request, url: str, cache, cached_path: str):
    static_prefix = str((config.get("media_cache") or {}).get("static_prefix") or "").strip()
    if static_prefix:
        location = static_prefix.rstrip("/") + "/" + cache.filename_for(url)
        return Response(status_code=302, headers={"Location": location, "Cache-Control": "no-store"})
    return _cached_file_response(request, cached_path)


@app.api_route("/api/media-proxy", methods=["GET", "HEAD"])
def media_proxy(
    request: Request,
    url: str = Query(...),
    prefetch: int = Query(default=0),
    wait: int = Query(default=0),
):
    """Range-aware cache/proxy for external placeholder videos (host allowlisted)."""
    if not media_proxy_allowed(url):
        raise HTTPException(status_code=400, detail="Host is not allowed for media proxy")
    cache = get_media_cache()
    if prefetch or wait:
        result = cache.prefetch(url)
        if prefetch and not wait:
            return JSONResponse(status_code=202 if result.get("queued") else 200, content=result)
        cached_path = cache.wait_for_pending(url, timeout=30.0)
        if cached_path:
            return _serve_cached_media(request, url, cache, cached_path)
        # Prefetch failed or timed out: fall through to a direct upstream stream.

    cached_path = cache.get_path(url)
    if cached_path:
        return _serve_cached_media(request, url, cache, cached_path)

    current = url
    headers = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64; rv:140.0) Gecko/20100101 Firefox/140.0",
        "Accept": "*/*",
        "Accept-Encoding": "identity",
    }
    range_header = request.headers.get("range")
    if range_header:
        headers["Range"] = range_header
    if_range = request.headers.get("if-range")
    if if_range:
        headers["If-Range"] = if_range

    upstream = None
    for _ in range(4):
        try:
            upstream = requests.request(
                "GET" if request.method == "GET" else "HEAD",
                current,
                headers=headers,
                timeout=(10, 120),
                stream=True,
                allow_redirects=False,
            )
        except requests.RequestException as exc:
            raise HTTPException(status_code=502, detail=f"Media upstream failed: {exc}") from None
        if upstream.status_code in (301, 302, 303, 307, 308):
            location = upstream.headers.get("Location")
            upstream.close()
            if not location:
                raise HTTPException(status_code=502, detail="Media upstream redirect missing location")
            current = urljoin(current, location)
            if not media_proxy_allowed(current):
                raise HTTPException(status_code=400, detail="Media upstream redirected to a disallowed host")
            continue
        break
    if upstream is None:
        raise HTTPException(status_code=502, detail="Media upstream unavailable")

    response_headers = {}
    for name in (
        "Content-Length",
        "Content-Range",
        "Accept-Ranges",
        "ETag",
        "Last-Modified",
    ):
        value = upstream.headers.get(name)
        if value:
            response_headers[name] = value
    response_headers.setdefault("Accept-Ranges", "bytes")
    response_headers["Cache-Control"] = "public, max-age=3600"
    content_type = upstream.headers.get("Content-Type") or "application/octet-stream"
    status_code = upstream.status_code

    if request.method == "HEAD":
        upstream.close()
        return Response(status_code=status_code, headers=response_headers, media_type=content_type)

    tee_handle = None
    tee_path = None
    if not range_header and status_code == 200:
        try:
            tee_handle, tee_path = cache.open_temp()
        except OSError:
            tee_handle = tee_path = None

    def stream_body():
        nonlocal tee_handle, tee_path
        try:
            for chunk in upstream.iter_content(chunk_size=64 * 1024):
                if not chunk:
                    continue
                if tee_handle is not None:
                    try:
                        tee_handle.write(chunk)
                    except OSError:
                        try:
                            tee_handle.close()
                        except OSError:
                            pass
                        tee_handle = None
                        if tee_path:
                            try:
                                os.remove(tee_path)
                            except OSError:
                                pass
                            tee_path = None
                yield chunk
            if tee_handle is not None:
                try:
                    tee_handle.close()
                    if tee_path:
                        cache.commit_temp(url, tee_path)
                except OSError:
                    pass
                finally:
                    tee_handle = None
                    tee_path = None
        finally:
            upstream.close()
            if tee_handle is not None:
                try:
                    tee_handle.close()
                except OSError:
                    pass
            if tee_path:
                try:
                    os.remove(tee_path)
                except OSError:
                    pass

    return StreamingResponse(
        stream_body(),
        status_code=status_code,
        media_type=content_type,
        headers=response_headers,
    )


USERSCRIPT_FILE = os.path.join(os.path.dirname(os.path.dirname(__file__)), "userscript", "reddit-stash-agent.user.js")


@app.get("/reddit-stash-agent.user.js")
def userscript(request: Request):
    """Browser userscript (Tampermonkey/Violentmonkey), pre-filled with this agent's address. Holds no secrets."""
    base = str(request.base_url).rstrip("/")
    with open(USERSCRIPT_FILE, encoding="utf-8") as f:
        script = f.read()
    script = (
        script.replace("__AGENT_URL__", base)
        .replace("__AGENT_HOST__", request.url.hostname or "localhost")
        .replace("__VERSION__", __version__)
    )
    return Response(script, media_type="application/javascript; charset=utf-8")
