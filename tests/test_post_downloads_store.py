import json
import os
import subprocess
import time

from app.commands import download
from app.runtime import post_downloads


def _reset_store(monkeypatch, tmp_path):
    monkeypatch.setattr(post_downloads, "DATA_DIR", str(tmp_path))
    monkeypatch.setattr(post_downloads, "DB_FILE", os.path.join(str(tmp_path), "post-downloads.db"))
    monkeypatch.setattr(post_downloads, "JOBS_FILE", os.path.join(str(tmp_path), "post-downloads.json"))
    if post_downloads._conn is not None:
        try:
            post_downloads._conn.close()
        except Exception:
            pass
    monkeypatch.setattr(post_downloads, "_conn", None)
    monkeypatch.setattr(post_downloads, "_events", {})
    monkeypatch.setattr(post_downloads, "_db_ready", True)


def test_legacy_json_is_migrated_and_logs_are_append_only(monkeypatch, tmp_path):
    _reset_store(monkeypatch, tmp_path)
    legacy = [
        {
            "id": "legacy1",
            "url": "https://redd.it/abc",
            "status": "failed",
            "created_at": "2026-01-01T00:00:00+00:00",
            "started_at": None,
            "finished_at": None,
            "step": 1,
            "step_count": 5,
            "step_label": None,
            "progress": 0.2,
            "error": "boom",
            "error_code": "internal",
            "result": None,
            "log": ["old line"],
        }
    ]
    legacy_path = os.path.join(str(tmp_path), "post-downloads.json")
    with open(legacy_path, "w") as f:
        json.dump(legacy, f)
    before_mtime = os.path.getmtime(legacy_path)
    before_content = open(legacy_path, "rb").read()

    job = post_downloads.get_job("legacy1")
    assert job["id"] == "legacy1" and job["log"] == ["old line"] and job["error"] == "boom"

    for i in range(20):
        post_downloads._append_log("legacy1", f"new line {i}")
    after = post_downloads.get_job("legacy1")
    assert after["log"] == ["old line"] + [f"new line {i}" for i in range(20)]
    # Legacy file is untouched; logs live in SQLite.
    assert open(legacy_path, "rb").read() == before_content
    assert os.path.getmtime(legacy_path) == before_mtime


def test_log_trim_and_last_job_without_log(monkeypatch, tmp_path):
    _reset_store(monkeypatch, tmp_path)

    def runner(config, url, on_step=None):
        return {"ok": True}

    job = post_downloads.submit({}, "https://redd.it/logtrim", runner=runner)
    for _ in range(100):
        if post_downloads.get_job(job["id"])["status"] == "success":
            break
        time.sleep(0.02)
    for i in range(post_downloads.KEEP_LOG_LINES + 30):
        post_downloads._append_log(job["id"], f"line {i}")
    saved = post_downloads.get_job(job["id"])
    assert len(saved["log"]) == post_downloads.KEEP_LOG_LINES
    assert saved["log"][0] == "line 30"
    newest = post_downloads.last_job()
    assert newest["id"] == job["id"] and "log" not in newest


def test_status_does_not_read_large_logs(monkeypatch, tmp_path):
    _reset_store(monkeypatch, tmp_path)
    job = post_downloads.submit({}, "https://redd.it/status", runner=lambda c, u, on_step=None: {})
    for _ in range(100):
        if post_downloads.get_job(job["id"])["status"] == "success":
            break
        time.sleep(0.02)
    for i in range(1000):
        post_downloads._append_log(job["id"], f"line {i}")
    calls = []
    real_logs_for = post_downloads._logs_for

    def spy(conn, ids):
        calls.append(ids)
        return real_logs_for(conn, ids)

    monkeypatch.setattr(post_downloads, "_logs_for", spy)
    newest = post_downloads.last_job()
    assert newest["id"] == job["id"]
    assert calls == []  # last_job never fetches log lines


class _NoopExecutor:
    def submit(self, fn, *args):
        return None


def test_clear_jobs_and_mark_interrupted(monkeypatch, tmp_path):
    _reset_store(monkeypatch, tmp_path)
    monkeypatch.setattr(post_downloads, "_get_executor", lambda config: _NoopExecutor())
    queued = post_downloads.submit({}, "https://redd.it/queued", runner=lambda c, u, on_step=None: {})
    post_downloads._update(queued["id"], status="running")
    post_downloads.mark_interrupted()
    interrupted = post_downloads.get_job(queued["id"])
    assert interrupted["status"] == "interrupted" and "restarted" in interrupted["error"]
    assert post_downloads.clear_jobs(status="interrupted")["removed"] == 1
    assert post_downloads.get_job(queued["id"]) is None


def test_submit_deduplicates_active_url(monkeypatch, tmp_path):
    _reset_store(monkeypatch, tmp_path)
    monkeypatch.setattr(post_downloads, "_get_executor", lambda config: _NoopExecutor())
    first = post_downloads.submit({}, "https://redd.it/dup", runner=lambda c, u, on_step=None: {})
    second = post_downloads.submit({}, "https://redd.it/dup", runner=lambda c, u, on_step=None: {})
    assert second["id"] == first["id"]


def test_permanent_failure_detection():
    def proc(stderr="", stdout="", code=1):
        return subprocess.CompletedProcess([], code, stdout, stderr)

    assert download.is_permanent_failure(proc("[reddit][error] NotFoundError: post\n"))
    assert download.is_permanent_failure(proc("HTTP Error 404 Not Found"))
    assert download.is_permanent_failure(proc("media has been deleted"))
    assert download.is_permanent_failure(proc("unsupported URL"))
    assert not download.is_permanent_failure(proc("[reddit][error] Connection timeout"))
    assert not download.is_permanent_failure(proc("downloading post 1404abc"))
    # Blocked errors are transient (not permanent).
    assert not download.is_permanent_failure(proc("[reddit][error] 403 Forbidden blocked by network security"))


def test_download_marks_no_media_and_permanent_errors_as_given_up(monkeypatch, tmp_path):
    from app.database.database import SessionLocal, init_db
    from app.database.models import DownloadedFile, RedditPost

    init_db(str(tmp_path / "agent.db"))
    db = SessionLocal()
    post_empty = RedditPost(
        reddit_id="t3_empty", url="https://www.reddit.com/comments/empty/", title="Empty", downloaded=False
    )
    post_gone = RedditPost(
        reddit_id="t3_gone", url="https://www.reddit.com/comments/gone/", title="Gone", downloaded=False
    )
    db.add_all([post_empty, post_gone])
    db.commit()
    ids = {post_empty.reddit_id: post_empty.id, post_gone.reddit_id: post_gone.id}
    db.close()

    root = tmp_path / "dl"
    root.mkdir()
    calls = []

    def fake_run(command, **kwargs):
        calls.append(command)
        url = command[-1]
        if "empty" in url:
            return subprocess.CompletedProcess(command, 0, "", "")
        return subprocess.CompletedProcess(command, 1, "", "[reddit][error] NotFoundError: gone\n")

    monkeypatch.setattr(download.subprocess, "run", fake_run)
    monkeypatch.setattr(download, "gallery_dl_options", lambda config: ["--cookies", "x"])
    config = {
        "downloads": {"root": str(root), "max_attempts": 5},
        "reddit": {"cookies": "x"},
        "agent": {"download_workers": 2},
    }
    result = download.run(config)
    assert result["posts_downloaded"] == 0
    assert result["downloads_failed"] == 2
    db = SessionLocal()
    try:
        posts = {p.reddit_id: p for p in db.query(RedditPost).filter(RedditPost.reddit_id.in_(ids)).all()}
        assert posts["t3_empty"].download_attempts == 5
        assert posts["t3_gone"].download_attempts == 5
        assert posts["t3_empty"].last_error == "no media files found"
        assert "NotFoundError" in posts["t3_gone"].last_error
    finally:
        db.query(DownloadedFile).delete()
        db.query(RedditPost).delete()
        db.commit()
        db.close()
