from datetime import UTC, datetime, timedelta

import pytest
from fastapi.testclient import TestClient

from app.api import server

AUTH = {"Authorization": "Bearer test-token"}


@pytest.fixture()
def client():
    with TestClient(server.app) as test_client:
        yield test_client


def test_health_is_public(client):
    response = client.get("/api/health")
    assert response.status_code == 200
    assert response.json()["auth_required"] is True


def test_token_required(client):
    assert client.get("/api/status").status_code == 401
    assert client.get("/api/status", headers={"Authorization": "Bearer wrong"}).status_code == 401
    assert client.post("/api/sync").status_code == 401
    assert client.get("/api/status", headers=AUTH).status_code == 200


def test_config_push_does_not_postpone_next_run(client):
    body = {"enabled": True, "interval_hours": 6}
    first = client.put("/api/config", json=body, headers=AUTH).json()
    assert first["next_run_at"]

    for _ in range(3):
        client.get("/api/status", headers=AUTH)
        again = client.put("/api/config", json=body, headers=AUTH).json()
    assert again["next_run_at"] == first["next_run_at"]

    changed = client.put("/api/config", json={"enabled": True, "interval_hours": 2}, headers=AUTH).json()
    assert changed["interval_hours"] == 2.0

    off = client.put("/api/config", json={"enabled": False, "interval_hours": 2}, headers=AUTH).json()
    assert off["next_run_at"] is None


def test_invalid_interval_rejected(client):
    response = client.put("/api/config", json={"enabled": True, "interval_hours": 0}, headers=AUTH)
    assert response.status_code == 422


def test_cancel_without_sync(client):
    assert client.post("/api/sync/cancel", headers=AUTH).status_code == 409


def test_compute_next_run():
    now = datetime(2026, 1, 1, 12, tzinfo=UTC)
    interval = timedelta(hours=6)

    assert server.compute_next_run(interval, None, now) == now + server.FIRST_RUN_DELAY
    assert server.compute_next_run(interval, now - timedelta(hours=1), now) == now + timedelta(hours=5)
    assert server.compute_next_run(interval, now - timedelta(days=2), now) == now + server.OVERDUE_RUN_DELAY


def test_download_requires_token_and_valid_link(client):
    assert client.post("/api/download", json={"url": "https://redd.it/abc"}).status_code == 401
    response = client.post("/api/download", json={"url": "https://example.com/x"}, headers=AUTH)
    assert response.status_code == 400
    assert "Not a Reddit post link" in response.json()["detail"]


def test_download_queues_job(client, monkeypatch):
    job = {"id": "j1", "url": "https://redd.it/abc", "status": "queued"}
    monkeypatch.setattr(server.post_downloads, "submit", lambda config, url: job)
    monkeypatch.setattr(server.post_downloads, "get_job", lambda job_id: job if job_id == "j1" else None)

    response = client.post("/api/download", json={"url": "https://redd.it/abc"}, headers=AUTH)
    assert response.status_code == 202
    assert response.json()["id"] == "j1"
    assert client.get("/api/download/j1", headers=AUTH).json()["status"] == "queued"
    assert client.get("/api/download/nope", headers=AUTH).status_code == 404


def test_update_cookies(client, tmp_path, monkeypatch):
    import json
    import time

    path = tmp_path / "reddit-cookies.json"
    monkeypatch.setitem(server.config["reddit"], "cookies", str(path))
    export = [
        {"domain": ".reddit.com", "name": "reddit_session", "value": "abc", "expirationDate": time.time() + 3 * 86400}
    ]

    assert client.put("/api/cookies", json={"cookies": json.dumps(export)}).status_code == 401
    response = client.put("/api/cookies", json={"cookies": json.dumps(export)}, headers=AUTH)
    assert response.status_code == 200
    assert response.json()["present"] is True
    assert json.loads(path.read_text())[0]["value"] == "abc"

    bad = client.put("/api/cookies", json={"cookies": "[]"}, headers=AUTH)
    assert bad.status_code == 400
    assert "reddit_session" in bad.json()["detail"]


def test_post_lookup_and_batch_download(client, tmp_path, monkeypatch):
    from app.database.database import SessionLocal
    from app.database.models import RedditPost

    monkeypatch.setitem(server.config["database"], "path", str(tmp_path / "agent.db"))
    monkeypatch.setattr(server.post_downloads, "_db_ready", False)
    monkeypatch.setattr(server.post_downloads, "_read_jobs", lambda: [])
    submitted = []
    monkeypatch.setattr(
        server.post_downloads,
        "submit",
        lambda config, url: submitted.append(url) or {"id": f"job{len(submitted)}", "status": "queued"},
    )

    server.post_downloads.ensure_db(server.config)
    db = SessionLocal()
    db.add(RedditPost(reddit_id="t3_aaa", url="https://www.reddit.com/comments/aaa/", downloaded=True))
    db.add(RedditPost(reddit_id="t3_ccc", url="https://www.reddit.com/comments/ccc/", downloaded=False))
    db.commit()
    db.close()

    urls = [
        "https://www.reddit.com/r/x/comments/aaa/title/",
        "https://www.reddit.com/r/x/comments/bbb/title/",
        "https://www.reddit.com/r/x/comments/ccc/title/",
        "https://www.reddit.com/r/x/s/ShareCode1",
        "https://example.com/nope",
    ]
    assert client.post("/api/posts/lookup", json={"urls": urls}).status_code == 401

    lookup = client.post("/api/posts/lookup", json={"urls": urls}, headers=AUTH).json()["posts"]
    assert [p["status"] for p in lookup] == ["downloaded", "new", "new", "unknown", "invalid"]
    assert submitted == []

    response = client.post("/api/posts/download", json={"urls": urls}, headers=AUTH)
    assert response.status_code == 202
    body = response.json()
    assert submitted == urls[1:4]
    assert body["counts"] == {"downloaded": 1, "queued": 3, "invalid": 1}

    assert client.post("/api/posts/lookup", json={"urls": []}, headers=AUTH).status_code == 422


def test_userscript_is_served_prefilled(client):
    response = client.get("/reddit-stash-agent.user.js")
    assert response.status_code == 200
    script = response.text
    assert "// ==UserScript==" in script
    assert "__AGENT_URL__" not in script and "__VERSION__" not in script
    assert 'const DEFAULT_AGENT_URL = "http://testserver";' in script
    assert "test-token" not in script


def test_dashboard_combines_status_and_downloads(client, monkeypatch):
    monkeypatch.setattr(
        server.post_downloads,
        "list_jobs",
        lambda limit=20: [{"id": "j1", "url": "https://redd.it/a", "status": "success", "log": []}],
    )
    assert client.get("/api/dashboard").status_code == 401
    response = client.get("/api/dashboard?downloads=5", headers=AUTH)
    assert response.status_code == 200
    body = response.json()
    assert body["status"]["version"] == server.__version__
    assert body["downloads"][0]["id"] == "j1"
    assert client.get("/api/dashboard?downloads=0", headers=AUTH).status_code == 422


def test_check_sources_creates_placeholders_only_for_new_and_changed_posts(client, monkeypatch):
    new_post = {"reddit_id": "t3_new", "url": "u1", "title": "new", "media_urls": []}
    changed_post = {"reddit_id": "t3_changed", "url": "u2", "title": "changed", "media_urls": ["m"]}
    recorded = []
    monkeypatch.setattr(server.post_downloads, "ensure_db", lambda config: None)
    monkeypatch.setattr(
        server.source_scan,
        "scan_sources",
        lambda config, manual_only=False: {
            "sources_scanned": 1,
            "sources_failed": 0,
            "posts_new": 1,
            "posts_known": 5,
            "new_urls": ["u1"],
            "new_posts": [new_post],
            "updated_posts": [changed_post],
        },
    )
    monkeypatch.setattr(server.retention, "run", lambda config, dry_run=False: {"posts_deleted": 0})
    monkeypatch.setattr(
        server.placeholders,
        "create_placeholder_galleries",
        lambda config, posts: recorded.extend(posts) or {"placeholder_galleries_created": 1},
    )
    monkeypatch.setattr(server.placeholders, "pending_posts", lambda: [])
    monkeypatch.setattr(server.ui_settings, "external_media_only", lambda: True)

    response = client.post("/api/sources/check", json={"all": False}, headers=AUTH)
    assert response.status_code == 200
    assert [p["reddit_id"] for p in recorded] == ["t3_new", "t3_changed"]
    assert "updated_posts" not in response.json()
    assert response.json()["external_media_only"] is True
