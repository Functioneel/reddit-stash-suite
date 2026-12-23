import os
import time

from fastapi.testclient import TestClient

from app.api import server
from app.runtime import media_cache as media_cache_module
from app.runtime.media_cache import MediaCache, ensure_faststart

AUTH = {"Authorization": "Bearer test-token"}


class FakeStreamResponse:
    def __init__(self, chunks, status_code=200, headers=None):
        self.chunks = list(chunks)
        self.status_code = status_code
        self.headers = headers or {}
        self.closed = False

    def iter_content(self, chunk_size=64 * 1024):
        yield from self.chunks

    def close(self):
        self.closed = True

    def __enter__(self):
        return self

    def __exit__(self, *args):
        self.close()


def test_media_cache_prefetch_and_cached_path(tmp_path, monkeypatch):
    payload = b"\x00\x00\x00\x10ftypmoov" + b"x" * 2048
    monkeypatch.setattr(
        media_cache_module.requests,
        "get",
        lambda url, **kwargs: FakeStreamResponse(
            [payload[:100], payload[100:]], headers={"Content-Length": str(len(payload))}
        ),
    )
    cache = MediaCache(str(tmp_path / "cache"), max_bytes=1024 * 1024, workers=1)
    url = "https://media.redgifs.com/Test-mobile.mp4"
    assert cache.get_path(url) is None
    result = cache.prefetch(url)
    assert result == {"cached": False, "queued": True}
    deadline = time.time() + 3
    while cache.is_pending(url) and time.time() < deadline:
        time.sleep(0.02)
    path = cache.get_path(url)
    assert path and os.path.getsize(path) == len(payload)
    assert path.endswith(".mp4")
    assert cache.static_path_for(url) == "/gmp-cache/" + os.path.basename(path)
    assert cache.prefetch(url) == {"cached": True, "queued": False}
    assert cache.stats()["files"] == 1
    cache.close()


def test_media_cache_evicts_lru(tmp_path):
    cache = MediaCache(str(tmp_path / "cache"), max_bytes=100, workers=1)
    cache.max_bytes = 100
    for index in range(3):
        path = os.path.join(cache.cache_dir, f"old{index}.mp4")
        with open(path, "wb") as handle:
            handle.write(b"x" * 60)
        os.utime(path, (1000 + index, 1000 + index))
    newest = os.path.join(cache.cache_dir, "new.mp4")
    with open(newest, "wb") as handle:
        handle.write(b"x" * 60)
    cache._evict(keep=newest)
    remaining = sorted(os.listdir(cache.cache_dir))
    assert "old0.mp4" not in remaining
    assert "new.mp4" in remaining
    cache.close()


def test_ensure_faststart_remuxes_only_when_moov_missing(tmp_path, monkeypatch):
    at_front = tmp_path / "front.mp4"
    at_front.write_bytes(b"\x00\x00\x00\x10ftypmoov" + b"x" * 100)
    calls = []

    def fake_run(args, capture_output, text, timeout):
        calls.append(args)
        out = args[-1]
        with open(out, "wb") as handle:
            handle.write(b"\x00\x00\x00\x10ftypmoovremuxed")

        class Result:
            returncode = 0

        return Result()

    monkeypatch.setattr(media_cache_module.shutil, "which", lambda name: "ffmpeg")
    monkeypatch.setattr(media_cache_module.subprocess, "run", fake_run)
    ensure_faststart(str(at_front))
    assert calls == []

    at_end = tmp_path / "end.mp4"
    at_end.write_bytes(b"\x00\x00\x00\x10ftypfree" + b"x" * 70_000 + b"moov")
    ensure_faststart(str(at_end))
    assert len(calls) == 1
    assert b"moov" in at_end.read_bytes()[:64]
    assert not os.path.exists(str(at_end) + ".faststart")


def test_media_proxy_prefetch_redirect_and_range(tmp_path, monkeypatch):
    cache_dir = str(tmp_path / "cache")
    cache = MediaCache(cache_dir, max_bytes=1024 * 1024, workers=1)

    class FakeClock:
        pass

    # Avoid any real network in this API test.
    def fail_get(*args, **kwargs):
        raise AssertionError("unexpected network")

    monkeypatch.setattr(media_cache_module.requests, "get", fail_get)
    monkeypatch.setattr(server, "get_media_cache", lambda: cache)
    url = "https://media.redgifs.com/Clip-mobile.mp4"
    path = cache.path_for(url)
    with open(path, "wb") as handle:
        handle.write(b"0123456789")
    os.chmod(path, 0o644)

    with TestClient(server.app) as client:
        # Invalid hosts rejected.
        bad = client.get("/api/media-proxy?url=https://example.com/a.mp4", headers=AUTH)
        assert bad.status_code == 400

        # Default: cached file served directly with Range support.
        full = client.get(f"/api/media-proxy?url={url}", headers=AUTH)
        assert full.status_code == 200 and full.content == b"0123456789"
        assert full.headers["accept-ranges"] == "bytes"
        part = client.get(f"/api/media-proxy?url={url}", headers={**AUTH, "Range": "bytes=2-5"})
        assert part.status_code == 206 and part.content == b"2345"
        assert part.headers["content-range"] == "bytes 2-5/10"
        invalid_range = client.get(f"/api/media-proxy?url={url}", headers={**AUTH, "Range": "bytes=50-"})
        assert invalid_range.status_code == 416

        # With a static prefix configured: 302 to nginx static cache.
        monkeypatch.setitem(server.config["media_cache"], "static_prefix", "/gmp-cache/")
        redirect = client.get(f"/api/media-proxy?url={url}", headers=AUTH, follow_redirects=False)
        assert redirect.status_code == 302
        assert redirect.headers["location"] == "/gmp-cache/" + cache.filename_for(url)

        # Prefetch request without wait returns 202 JSON for a new URL.
        monkeypatch.setitem(server.config["media_cache"], "static_prefix", "")
        queued_response = client.get(
            "/api/media-proxy?url=https://media.redgifs.com/new.mp4&prefetch=1",
            headers=AUTH,
        )
        assert queued_response.status_code == 202
        assert queued_response.json()["queued"] is True

        # Status endpoint reports cache stats.
        status_response = client.get("/api/media-cache/status", headers=AUTH)
        assert status_response.status_code == 200
        assert status_response.json()["files"] >= 1
    cache.close()


def test_media_proxy_tee_caches_full_stream(tmp_path, monkeypatch):
    cache = MediaCache(str(tmp_path / "cache"), max_bytes=1024 * 1024, workers=1)
    monkeypatch.setattr(server, "get_media_cache", lambda: cache)
    monkeypatch.setitem(server.config["media_cache"], "static_prefix", "")
    payload = b"\x00\x00\x00\x10ftypmoov" + b"z" * 5000

    def fake_request(method, url, **kwargs):
        return FakeStreamResponse([payload[:1000], payload[1000:]], headers={"Content-Type": "video/mp4"})

    monkeypatch.setattr(server.requests, "request", fake_request)
    url = "https://media.redgifs.com/tee.mp4"
    with TestClient(server.app) as client:
        response = client.get(f"/api/media-proxy?url={url}", headers=AUTH)
        assert response.status_code == 200 and response.content == payload
    path = cache.get_path(url)
    assert path and open(path, "rb").read() == payload
    cache.close()
