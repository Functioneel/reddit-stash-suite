"""Single post downloads requested over the API.

They run in a worker thread of the API server, next to (not inside) the sync. Job state and logs
are stored in a small SQLite database (WAL, one row per job/log line) instead of rewriting one
large JSON file on every log line. Existing post-downloads.json data is migrated on first use.
"""

import json
import os
import sqlite3
import sys
import threading
import traceback
import uuid
from concurrent.futures import ThreadPoolExecutor

from app.database.database import init_db
from app.runtime.sync_state import utc_now
from app.settings import DATA_DIR

JOBS_FILE = os.path.join(DATA_DIR, "post-downloads.json")
DB_FILE = os.path.join(DATA_DIR, "post-downloads.db")
KEEP_JOBS = 50
KEEP_LOG_LINES = 500
ACTIVE = ("queued", "running")

_JOB_COLUMNS = (
    "id",
    "seq",
    "url",
    "status",
    "created_at",
    "started_at",
    "finished_at",
    "step",
    "step_count",
    "step_label",
    "progress",
    "error",
    "error_code",
    "result",
)

_lock = threading.Lock()
_events = {}
_executor = None
_executor_lock = threading.Lock()
_retention_lock = threading.Lock()
_db_ready = False
_conn = None


def _get_executor(config):
    global _executor
    with _executor_lock:
        if _executor is None:
            workers = int((config.get("agent") or {}).get("download_workers") or 6)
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


def _ensure_store():
    """Open the job SQLite DB once and migrate the legacy JSON file if needed."""
    global _conn
    if _conn is not None:
        return _conn
    os.makedirs(DATA_DIR, exist_ok=True)
    conn = sqlite3.connect(DB_FILE, timeout=30, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA synchronous=NORMAL")
    conn.execute("PRAGMA busy_timeout=30000")
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS jobs (
            id TEXT PRIMARY KEY,
            seq INTEGER NOT NULL,
            url TEXT NOT NULL,
            status TEXT NOT NULL,
            created_at TEXT,
            started_at TEXT,
            finished_at TEXT,
            step INTEGER DEFAULT 0,
            step_count INTEGER DEFAULT 0,
            step_label TEXT,
            progress REAL DEFAULT 0.0,
            error TEXT,
            error_code TEXT,
            result TEXT
        )
        """
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS job_logs (
            job_id TEXT NOT NULL,
            seq INTEGER NOT NULL,
            line TEXT NOT NULL,
            PRIMARY KEY (job_id, seq)
        )
        """
    )
    conn.execute("CREATE INDEX IF NOT EXISTS ix_jobs_status ON jobs(status)")
    conn.commit()

    if conn.execute("SELECT COUNT(*) FROM jobs").fetchone()[0] == 0 and os.path.exists(JOBS_FILE):
        try:
            with open(JOBS_FILE) as f:
                legacy = json.load(f)
        except (OSError, ValueError):
            legacy = []
        if isinstance(legacy, list):
            for seq, job in enumerate(legacy):
                if not isinstance(job, dict) or not job.get("id"):
                    continue
                _insert_job(conn, job, seq=seq)
            conn.commit()
    _conn = conn
    return _conn


def _job_to_row(job, seq):
    result = job.get("result")
    result_json = None if result is None else json.dumps(result)
    return (
        str(job.get("id")),
        seq,
        str(job.get("url") or ""),
        str(job.get("status") or "queued"),
        job.get("created_at"),
        job.get("started_at"),
        job.get("finished_at"),
        int(job.get("step") or 0),
        int(job.get("step_count") or 0),
        job.get("step_label"),
        float(job.get("progress") or 0.0),
        job.get("error"),
        job.get("error_code"),
        result_json,
    )


def _insert_job(conn, job, seq=None):
    if seq is None:
        seq = conn.execute("SELECT COALESCE(MAX(seq), -1) + 1 FROM jobs").fetchone()[0]
    conn.execute(
        "INSERT OR REPLACE INTO jobs ("
        + ", ".join(_JOB_COLUMNS)
        + ") VALUES ("
        + ", ".join("?" for _ in _JOB_COLUMNS)
        + ")",
        _job_to_row(job, seq),
    )
    logs = [line for line in (job.get("log") or []) if str(line).strip()]
    if logs:
        logs = logs[-KEEP_LOG_LINES:]
        conn.executemany(
            "INSERT OR REPLACE INTO job_logs (job_id, seq, line) VALUES (?, ?, ?)",
            [(str(job["id"]), index, str(line)) for index, line in enumerate(logs)],
        )


def _row_to_job(row, logs=None):
    job = {
        "id": row["id"],
        "url": row["url"],
        "status": row["status"],
        "created_at": row["created_at"],
        "started_at": row["started_at"],
        "finished_at": row["finished_at"],
        "step": row["step"],
        "step_count": row["step_count"],
        "step_label": row["step_label"],
        "progress": row["progress"],
        "error": row["error"],
        "error_code": row["error_code"],
        "result": json.loads(row["result"]) if row["result"] else None,
    }
    job["log"] = list(logs or [])
    return job


def _logs_for(conn, job_ids):
    if not job_ids:
        return {}
    placeholders = ",".join("?" for _ in job_ids)
    rows = conn.execute(
        f"SELECT job_id, line FROM job_logs WHERE job_id IN ({placeholders}) ORDER BY job_id, seq",
        list(job_ids),
    ).fetchall()
    result = {}
    for row in rows:
        result.setdefault(row["job_id"], []).append(row["line"])
    return result


def _read_jobs(include_log=True):
    with _lock:
        conn = _ensure_store()
        rows = conn.execute("SELECT * FROM jobs ORDER BY seq ASC").fetchall()
        logs = _logs_for(conn, [row["id"] for row in rows]) if include_log else {}
        return [_row_to_job(row, logs.get(row["id"])) for row in rows]


def _trim_rows(conn, jobs):
    """Delete finished jobs beyond KEEP_JOBS and all logs of removed jobs."""
    finished = [job for job in jobs if job["status"] not in ACTIVE]
    keep_ids = {job["id"] for job in finished[-KEEP_JOBS:]}
    remove_ids = [job["id"] for job in jobs if job["status"] not in ACTIVE and job["id"] not in keep_ids]
    if remove_ids:
        conn.executemany("DELETE FROM jobs WHERE id = ?", [(job_id,) for job_id in remove_ids])
        conn.executemany("DELETE FROM job_logs WHERE job_id = ?", [(job_id,) for job_id in remove_ids])


def _trim(jobs):
    """In-memory equivalent of the trim rule (kept for callers/tests)."""
    finished = [job for job in jobs if job["status"] not in ACTIVE]
    keep = {id(job) for job in finished[-KEEP_JOBS:]}
    return [job for job in jobs if job["status"] in ACTIVE or id(job) in keep]


def _update(job_id, **fields):
    updates = {}
    for key, value in fields.items():
        if key not in _JOB_COLUMNS or key in ("id", "seq"):
            continue
        if key == "result":
            value = None if value is None else json.dumps(value)
        updates[key] = value
    if not updates:
        return get_job(job_id)
    with _lock:
        conn = _ensure_store()
        assignments = ", ".join(f"{key} = ?" for key in updates)
        conn.execute(f"UPDATE jobs SET {assignments} WHERE id = ?", [*updates.values(), str(job_id)])
        conn.commit()
        if "status" in updates and updates["status"] not in ACTIVE:
            rows = conn.execute("SELECT id, status FROM jobs ORDER BY seq ASC").fetchall()
            _trim_rows(conn, [{"id": row["id"], "status": row["status"]} for row in rows])
            conn.commit()
        row = conn.execute("SELECT * FROM jobs WHERE id = ?", (str(job_id),)).fetchone()
        if row is None:
            return None
        logs = _logs_for(conn, [str(job_id)]).get(str(job_id), [])
        return _row_to_job(row, logs)


def _append_log(job_id, text):
    lines = [str(line) for line in text.splitlines() if str(line).strip()]
    if not lines:
        return
    with _lock:
        conn = _ensure_store()
        row = conn.execute("SELECT COALESCE(MAX(seq), -1) FROM job_logs WHERE job_id = ?", (str(job_id),)).fetchone()
        start = int(row[0]) + 1
        conn.executemany(
            "INSERT OR REPLACE INTO job_logs (job_id, seq, line) VALUES (?, ?, ?)",
            [(str(job_id), start + index, line) for index, line in enumerate(lines)],
        )
        cutoff = start + len(lines) - KEEP_LOG_LINES
        if cutoff > 0:
            conn.execute("DELETE FROM job_logs WHERE job_id = ? AND seq < ?", (str(job_id), cutoff))
        conn.commit()


def get_job(job_id):
    with _lock:
        conn = _ensure_store()
        row = conn.execute("SELECT * FROM jobs WHERE id = ?", (str(job_id),)).fetchone()
        if row is None:
            return None
        logs = _logs_for(conn, [str(job_id)]).get(str(job_id), [])
        return _row_to_job(row, logs)


def list_jobs(limit=20):
    with _lock:
        conn = _ensure_store()
        rows = conn.execute("SELECT * FROM jobs ORDER BY seq DESC LIMIT ?", (int(limit),)).fetchall()
        rows = list(reversed(rows))
        logs = _logs_for(conn, [row["id"] for row in rows])
        return [_row_to_job(row, logs.get(row["id"])) for row in rows]


def clear_jobs(status=None):
    """Remove finished download jobs (all, or only those with the given status). Active jobs stay."""
    with _lock:
        conn = _ensure_store()
        rows = conn.execute("SELECT id, status FROM jobs ORDER BY seq ASC").fetchall()
        remove = []
        for row in rows:
            if row["status"] in ACTIVE:
                continue
            if status and row["status"] != status:
                continue
            remove.append(row["id"])
        if remove:
            conn.executemany("DELETE FROM jobs WHERE id = ?", [(job_id,) for job_id in remove])
            conn.executemany("DELETE FROM job_logs WHERE job_id = ?", [(job_id,) for job_id in remove])
            conn.commit()
        remaining = conn.execute("SELECT COUNT(*) FROM jobs").fetchone()[0]
        return {"removed": len(remove), "remaining": int(remaining)}


def last_job():
    """Newest job without its log, for /api/status."""
    with _lock:
        conn = _ensure_store()
        row = conn.execute("SELECT * FROM jobs ORDER BY seq DESC LIMIT 1").fetchone()
        if row is None:
            return None
        job = _row_to_job(row)
        job.pop("log", None)
        return job


def mark_interrupted():
    """Jobs that were queued or running when the server stopped."""
    with _lock:
        conn = _ensure_store()
        rows = conn.execute("SELECT id FROM jobs WHERE status IN ('queued', 'running')").fetchall()
        for row in rows:
            conn.execute(
                "UPDATE jobs SET status = ?, finished_at = ?, error = ? WHERE id = ?",
                ("interrupted", utc_now(), "Agent restarted during the download", row["id"]),
            )
        if rows:
            conn.commit()


def submit(config, url, runner=None):
    """Queue a download, or return the queued/running job for the same link."""
    from app.commands import download_post

    runner = runner or download_post.run
    url = url.strip()

    with _lock:
        conn = _ensure_store()
        active_rows = conn.execute(
            "SELECT * FROM jobs WHERE status IN ('queued', 'running') ORDER BY seq DESC"
        ).fetchall()
        for row in active_rows:
            if row["url"] == url:
                return _row_to_job(row, _logs_for(conn, [row["id"]]).get(row["id"], []))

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
        _insert_job(conn, job)
        rows = conn.execute("SELECT id, status FROM jobs ORDER BY seq ASC").fetchall()
        _trim_rows(conn, [{"id": row["id"], "status": row["status"]} for row in rows])
        conn.commit()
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
                    f"Retention: deleted {pruned['posts_deleted']} old post(s), "
                    f"kept {pruned.get('kept_marked', 0)} marked",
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
