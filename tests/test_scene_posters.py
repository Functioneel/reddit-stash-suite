from fastapi.testclient import TestClient

from app.api import server
from app.runtime import scene_posters as scene_posters_module
from app.runtime.scene_posters import ScenePosterCache


def test_scene_poster_generates_first_frame_with_ffmpeg(tmp_path, monkeypatch):
    source = tmp_path / "clip.mp4"
    source.write_bytes(b"fake video")
    cache = ScenePosterCache(str(tmp_path / "posters"), workers=1)
    calls = []

    def fake_run(args, capture_output, text, timeout):
        calls.append(args)
        out = args[-1]
        with open(out, "wb") as handle:
            handle.write(b"\xff\xd8fakejpeg")

        class Result:
            returncode = 0

        return Result()

    monkeypatch.setattr(scene_posters_module.shutil, "which", lambda name: "ffmpeg")
    monkeypatch.setattr(scene_posters_module.subprocess, "run", fake_run)
    path = cache.generate(42, str(source))
    assert path == cache.path_for(42)
    assert open(path, "rb").read() == b"\xff\xd8fakejpeg"
    assert len(calls) == 1
    assert calls[0][1:2] == ["-v"]
    assert "0.05" in calls[0]
    assert str(source) in calls[0]
    # Next request reuses the cached file without invoking ffmpeg again.
    assert cache.generate(42, str(source)) == path
    assert len(calls) == 1
    cache.close()


def test_scene_poster_retries_start_frame_when_first_extract_fails(tmp_path, monkeypatch):
    source = tmp_path / "clip.mp4"
    source.write_bytes(b"fake video")
    cache = ScenePosterCache(str(tmp_path / "posters"), workers=1)
    seeks = []

    def fake_run(args, capture_output, text, timeout):
        seeks.append(args[args.index("-ss") + 1])

        class Result:
            returncode = 1 if len(seeks) == 1 else 0

        if len(seeks) == 2:
            with open(args[-1], "wb") as handle:
                handle.write(b"\xff\xd8second")
        return Result()

    monkeypatch.setattr(scene_posters_module.shutil, "which", lambda name: "ffmpeg")
    monkeypatch.setattr(scene_posters_module.subprocess, "run", fake_run)
    path = cache.generate(7, str(source))
    assert seeks == ["0.05", "0"]
    assert path and open(path, "rb").read() == b"\xff\xd8second"
    cache.close()


def test_scene_poster_warm_generates_missing_posters(tmp_path):
    import threading
    import time

    cache = ScenePosterCache(str(tmp_path / "posters"), workers=1)
    started = threading.Event()

    def fake_extract(scene_id, source_path):
        started.set()
        with open(cache.path_for(scene_id), "wb") as handle:
            handle.write(b"\xff\xd8warmed")
        return True

    cache._extract = fake_extract
    queued = cache.warm([(101, "/tmp/a.mp4"), (102, "/tmp/b.mp4")], workers=1)
    assert queued == 2
    deadline = time.time() + 3
    while time.time() < deadline and not (cache.get_path(101) and cache.get_path(102)):
        time.sleep(0.01)
    assert started.is_set()
    assert cache.get_path(101)
    assert cache.get_path(102)
    # Existing posters are skipped on the next warm pass.
    assert cache.warm([(101, "/tmp/a.mp4"), (102, "/tmp/b.mp4")], workers=1) == 0
    cache.close()


def test_scene_poster_endpoint_serves_cached_jpeg(tmp_path, monkeypatch):
    cache = ScenePosterCache(str(tmp_path / "posters"), workers=1)
    path = cache.path_for(2825)
    with open(path, "wb") as handle:
        handle.write(b"\xff\xd8cached")
    monkeypatch.setattr(server, "get_scene_poster_cache", lambda: cache)
    client = TestClient(server.app)
    response = client.get("/api/scene-poster/2825")
    assert response.status_code == 200
    assert response.headers["content-type"] == "image/jpeg"
    assert response.content == b"\xff\xd8cached"

    # Missing scene returns 404 rather than bubbling a Stash error.
    class BrokenClient:
        @classmethod
        def from_config(cls, config):
            return cls()

        def query(self, query, variables=None):
            raise RuntimeError("stash down")

    monkeypatch.setattr(server.StashClient, "from_config", BrokenClient.from_config)
    missing = client.get("/api/scene-poster/9999")
    assert missing.status_code == 404
    cache.close()
