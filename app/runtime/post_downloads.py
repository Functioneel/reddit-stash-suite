"""Single post downloads requested over the API.

They run one at a time in a worker thread of the API server, next to (not inside) the sync.
Jobs are kept in post-downloads.json, so callers can read the result after the request
(e.g. a Stash task, whose output nobody receives).
"""

import json
import os
import sys
import threading
import traceback
import uuid
from concurrent.futures import ThreadPoolExecutor

from app.database.database import init_db
from app.runtime.sync_state import utc_now
from app.settings import DATA_DIR

JOBS_FILE = os.path.join(DATA_DIR, "post-downloads.json")
KEEP_JOBS = 50
KEEP_LOG_LINES = 500
ACTIVE = ("queued", "running")

_lock = threading.Lock()
_events = {}
_executor = None
_executor_lock = threading.Lock()
_retention_lock = threading.Lock()
_db_ready = False


def _get_executor(config):
    global _executor
    with _executor_lock:
        if _executor is None:
            workers = int((config.get("agent") or {}).get("download_workers") or 3)
            workers = max(1, min(workers, 8))
            _executor = ThreadPoolExecutor(max_workers=workers, thread_name_prefix="post-download")
        return _executor


class _ThreadTee:
    """stdout that also copies lines printed by a download worker into its job log."""

    def __init__(self, stream):
        self.stream = stream
        self.sinks = {}

    def write(self, text):
        sink = self.sinks.get(threading.get_ident())
        if sink:
            sink(text)
        return self.stream.write(text)

    def flush(self):
        self.stream.flush()

    def __getattr__(self, name):
        return getattr(self.stream, name)


_tee = None


def _install_tee():
    global _tee
    if _tee is None:
        _tee = _ThreadTee(sys.stdout)
        sys.stdout = _tee
    return _tee


def _read_jobs():
    try:
        with open(JOBS_FILE) as f:
            return json.load(f)
    except (OSError, ValueError):
        return []


def _trim(jobs):
    """Keep every queued or running job and the newest KEEP_JOBS finished ones, in order.

    Trimming queued jobs as well lost them when many posts were sent at once: the worker then
    found no job to update and the download failed before it started.
    """
    finished = [job for job in jobs if job["status"] not in ACTIVE]
    keep = {id(job) for job in finished[-KEEP_JOBS:]}
    return [job for job in jobs if job["status"] in ACTIVE or id(job) in keep]


def _write_jobs(jobs):
    os.makedirs(DATA_DIR, exist_ok=True)
    temp_file = JOBS_FILE + ".tmp"
    with open(temp_file, "w") as f:
        json.dump(_trim(jobs), f, indent=2)
    os.replace(temp_file, JOBS_FILE)


def _update(job_id, **fields):
    with _lock:
        jobs = _read_jobs()
        for job in jobs:
            if job["id"] == job_id:
                job.update(fields)
                _write_jobs(jobs)
                return job
    return None


def _append_log(job_id, text):
    lines = [line for line in text.splitlines() if line.strip()]
    if not lines:
        return
    with _lock:
        jobs = _read_jobs()
        for job in jobs:
            if job["id"] == job_id:
                job["log"] = (job.get("log") or []) + lines
                del job["log"][:-KEEP_LOG_LINES]
                _write_jobs(jobs)
                return


def get_job(job_id):
    return next((job for job in _read_jobs() if job["id"] == job_id), None)


def list_jobs(limit=20):
    return list(reversed(_read_jobs()))[:limit]


def clear_jobs(status=None):
    """Remove finished download jobs (all, or only those with the given status). Active jobs stay."""
    with _lock:
        jobs = _read_jobs()
        keep = []
        removed = 0
        for job in jobs:
            if job.get("status") in ACTIVE:
                keep.append(job)
            elif status and job.get("status") != status:
                keep.append(job)
            else:
                removed += 1
        if removed:
            _write_jobs(keep)
        return {"removed": removed, "remaining": len(keep)}


def last_job():
    """Newest job without its log, for /api/status."""
    jobs = _read_jobs()
    if not jobs:
        return None
    return {key: value for key, value in jobs[-1].items() if key != "log"}


def mark_interrupted():
    """Jobs that were queued or running when the server stopped."""
    with _lock:
        jobs = _read_jobs()
        changed = False
        for job in jobs:
            if job["status"] in ACTIVE:
                job.update(status="interrupted", finished_at=utc_now(), error="Agent restarted during the download")
                changed = True
        if changed:
            _write_jobs(jobs)


def submit(config, url, runner=None):
    """Queue a download, or return the queued/running job for the same link."""
    from app.commands import download_post

    runner = runner or download_post.run
    url = url.strip()

    with _lock:
        jobs = _read_jobs()
        for job in reversed(jobs):
            if job["url"] == url and job["status"] in ACTIVE:
                return job

        job = {
            "id": uuid.uuid4().hex[:12],
            "url": url,
            "status": "queued",
            "created_at": utc_now(),
            "started_at": None,
            "finished_at": None,
            "step": 0,
            "step_count": len(download_post.STEPS),
            "step_label": None,
            "progress": 0.0,
            "error": None,
            "error_code": None,
            "result": None,
            "log": [],
        }
        jobs.append(job)
        _write_jobs(jobs)
        _events[job["id"]] = threading.Event()

    _get_executor(config).submit(_run, config, job["id"], url, runner)
    return job


def wait(job_id, timeout):
    event = _events.get(job_id)
    if event:
        event.wait(timeout)
    return get_job(job_id)


def ensure_db(config):
    """Open the agent DB once per server process (the API itself does not otherwise need it)."""
    global _db_ready
    with _lock:
        if not _db_ready:
            init_db(config["database"]["path"])
            _db_ready = True


def lookup(config, urls):
    """State of each post link: downloaded | queued | new | unknown (share link) | invalid.

    Used by the browser userscript to mark posts and to send only the ones the agent does not have.
    """
    from app.database.database import SessionLocal
    from app.database.models import RedditPost
    from app.reddit.parser import parse_post_url

    ensure_db(config)

    active = {}
    for job in _read_jobs():
        if job["status"] in ACTIVE:
            try:
                active[parse_post_url(job["url"])[0] or job["url"]] = job["id"]
            except ValueError:
                pass

    parsed = []
    for url in urls:
        try:
            reddit_id, _ = parse_post_url(url)
        except ValueError as exc:
            parsed.append({"url": url, "reddit_id": None, "status": "invalid", "error": str(exc)})
            continue
        parsed.append({"url": url, "reddit_id": reddit_id, "status": "new" if reddit_id else "unknown"})

    ids = [p["reddit_id"] for p in parsed if p["reddit_id"]]
    db = SessionLocal()
    try:
        downloaded = {
            row.reddit_id
            for row in db.query(RedditPost.reddit_id)
            .filter(RedditPost.reddit_id.in_(ids), RedditPost.downloaded.is_(True))
            .all()
        }
    finally:
        db.close()

    for post in parsed:
        key = post["reddit_id"] or post["url"]
        if post["reddit_id"] in downloaded:
            post["status"] = "downloaded"
        elif key in active:
            post["status"] = "queued"
            post["job_id"] = active[key]
    return parsed


def submit_many(config, urls):
    """Queue every link the agent does not have yet. Returns lookup() results with job_id for queued ones."""
    results = lookup(config, urls)
    for post in results:
        if post["status"] in ("new", "unknown"):
            post["job_id"] = submit(config, post["url"])["id"]
            post["status"] = "queued"
    return results


def _run(config, job_id, url, runner):
    from app.commands.download_post import PostDownloadError

    pending = [""]

    def collect(text):
        # print() writes text and newline separately; store whole lines only.
        pending[0] += text
        if "\n" in pending[0]:
            complete, pending[0] = pending[0].rsplit("\n", 1)
            _append_log(job_id, complete)

    tee = _install_tee()
    tee.sinks[threading.get_ident()] = collect
    _update(job_id, status="running", started_at=utc_now())

    def on_step(index, label):
        step_count = (get_job(job_id) or {}).get("step_count") or index
        _update(job_id, step=index, step_label=label, progress=round((index - 1) / step_count, 3))

    try:
        ensure_db(config)
        print(f"Post download {job_id}: {url}", flush=True)
        result = runner(config, url, on_step=on_step)
        _update(job_id, status="success", result=result, progress=1.0, step_label=None, finished_at=utc_now())
        try:
            from app.commands import retention

            with _retention_lock:
                pruned = retention.run(config)
            if pruned.get("posts_deleted"):
                print(
                    f"Retention: deleted {pruned['posts_deleted']} old post(s), kept {pruned.get('kept_marked', 0)} marked",
                    flush=True,
                )
        except Exception as exc:
            print(f"Retention cleanup failed: {type(exc).__name__}: {exc}", flush=True)
    except PostDownloadError as exc:
        print(f"Post download {job_id} failed ({exc.code}): {exc}", flush=True)
        _update(job_id, status="failed", error=str(exc), error_code=exc.code, finished_at=utc_now())
    except Exception as exc:
        traceback.print_exc(file=sys.stdout)
        _update(
            job_id, status="failed", error=f"{type(exc).__name__}: {exc}", error_code="internal", finished_at=utc_now()
        )
    finally:
        tee.sinks.pop(threading.get_ident(), None)
        _append_log(job_id, pending[0])
        event = _events.pop(job_id, None)
        if event:
            event.set()
