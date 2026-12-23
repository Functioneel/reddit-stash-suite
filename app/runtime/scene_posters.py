"""On-demand first-frame posters for local Stash scenes, cached as small JPEGs.

Stash's generated scene screenshot often comes from a later timestamp and coverless scenes
return a giant SVG play icon instead. Gallery Mixed Player requests /gmp-thumb/<scene_id> so the
peek/backdrop poster matches the start of the video.
"""

import os
import shutil
import subprocess
import tempfile
import threading
from collections import deque
from concurrent.futures import ThreadPoolExecutor

from app.settings import DATA_DIR


class ScenePosterCache:
    def __init__(self, cache_dir, max_files=2000, workers=2):
        self.cache_dir = cache_dir
        self.max_files = max(64, int(max_files))
        os.makedirs(self.cache_dir, exist_ok=True)
        self._lock = threading.Lock()
        self._pending = {}
        self._executor = ThreadPoolExecutor(
            max_workers=max(1, min(int(workers), 4)),
            thread_name_prefix="scene-poster",
        )

    def key_for(self, scene_id):
        return str(int(scene_id))

    def path_for(self, scene_id):
        return os.path.join(self.cache_dir, self.key_for(scene_id) + ".jpg")

    def get_path(self, scene_id):
        path = self.path_for(scene_id)
        with self._lock:
            if os.path.isfile(path) and os.path.getsize(path) > 0:
                try:
                    os.utime(path, None)
                except OSError:
                    pass
                return path
        return None

    def generate(self, scene_id, source_path, timeout=None):
        existing = self.get_path(scene_id)
        if existing:
            return existing
        event = None
        with self._lock:
            event = self._pending.get(scene_id)
            if event is None:
                event = threading.Event()
                self._pending[scene_id] = event
                self._executor.submit(self._run, scene_id, source_path)
        event.wait(12.0 if timeout is None else timeout)
        return self.get_path(scene_id)

    def _run(self, scene_id, source_path):
        try:
            self._extract(scene_id, source_path)
        finally:
            with self._lock:
                event = self._pending.pop(scene_id, None)
            if event is not None:
                event.set()

    def warm(self, items, workers=3):
        """Generate missing posters in background threads, newest-first order as supplied."""
        todo = deque()
        for scene_id, source_path in items:
            try:
                scene_id = int(scene_id)
            except (TypeError, ValueError):
                continue
            if source_path and self.get_path(scene_id) is None:
                todo.append((scene_id, source_path))
        if not todo:
            return 0
        total = len(todo)
        count_lock = threading.Lock()

        def worker():
            while True:
                with count_lock:
                    if not todo:
                        return
                    scene_id, source_path = todo.popleft()
                if self.get_path(scene_id) is not None:
                    continue
                event = None
                with self._lock:
                    event = self._pending.get(scene_id)
                    if event is None:
                        event = threading.Event()
                        self._pending[scene_id] = event
                        own = True
                    else:
                        own = False
                if not own:
                    continue
                try:
                    self._extract(scene_id, source_path)
                finally:
                    with self._lock:
                        event = self._pending.pop(scene_id, None)
                    if event is not None:
                        event.set()

        for index in range(max(1, min(int(workers), 4))):
            threading.Thread(target=worker, name=f"scene-poster-warm-{index}", daemon=True).start()
        return total

    def _extract(self, scene_id, source_path):
        ffmpeg = shutil.which("ffmpeg")
        if not ffmpeg or not source_path or not os.path.isfile(source_path):
            return False
        fd, temp_path = tempfile.mkstemp(prefix=".part-", suffix=".jpg", dir=self.cache_dir)
        os.close(fd)
        try:
            for seek in ("0.05", "0"):
                try:
                    result = subprocess.run(
                        [
                            ffmpeg,
                            "-v",
                            "error",
                            "-y",
                            "-ss",
                            seek,
                            "-i",
                            source_path,
                            "-frames:v",
                            "1",
                            "-vf",
                            "scale=640:-2",
                            "-q:v",
                            "4",
                            temp_path,
                        ],
                        capture_output=True,
                        text=True,
                        timeout=30,
                    )
                except (OSError, subprocess.SubprocessError):
                    continue
                if result.returncode == 0 and os.path.isfile(temp_path) and os.path.getsize(temp_path) > 0:
                    try:
                        os.chmod(temp_path, 0o644)
                    except OSError:
                        pass
                    os.replace(temp_path, self.path_for(scene_id))
                    self._evict()
                    return True
            return False
        finally:
            try:
                if os.path.exists(temp_path):
                    os.remove(temp_path)
            except OSError:
                pass

    def _evict(self):
        entries = []
        try:
            names = os.listdir(self.cache_dir)
        except OSError:
            return
        for name in names:
            if name.startswith(".part-"):
                continue
            path = os.path.join(self.cache_dir, name)
            try:
                stat = os.stat(path)
            except OSError:
                continue
            if os.path.isfile(path):
                entries.append((stat.st_mtime, path))
        if len(entries) <= self.max_files:
            return
        entries.sort()
        for _mtime, path in entries[: len(entries) - self.max_files]:
            try:
                os.remove(path)
            except OSError:
                pass

    def close(self):
        try:
            self._executor.shutdown(wait=False, cancel_futures=True)
        except Exception:
            pass

    def stats(self):
        files = 0
        total = 0
        try:
            for name in os.listdir(self.cache_dir):
                if name.startswith(".part-"):
                    continue
                path = os.path.join(self.cache_dir, name)
                if os.path.isfile(path):
                    files += 1
                    total += os.path.getsize(path)
        except OSError:
            pass
        return {"dir": self.cache_dir, "files": files, "bytes": total}


def make_scene_poster_cache(config):
    cache_config = (config or {}).get("scene_posters") or {}
    directory = cache_config.get("dir") or os.path.join(DATA_DIR, "scene-posters")
    try:
        max_files = int(cache_config.get("max_files") or 2000)
    except (TypeError, ValueError):
        max_files = 2000
    return ScenePosterCache(directory, max_files=max_files)
