"""Bounded on-disk cache and background prefetch for external placeholder videos.

The player requests next/previous external clips through /gmp-proxy. Warming those small MP4s
into a local cache turns the swipe-time request into a local static file read with Range support
(see the /gmp-cache/ nginx location) instead of a fresh upstream request through Python.
"""

import hashlib
import os
import shutil
import subprocess
import tempfile
import threading
from concurrent.futures import ThreadPoolExecutor
from urllib.parse import urlparse

import requests

from app.settings import DATA_DIR

USER_AGENT = "Mozilla/5.0 (Windows NT 10.0; Win64; x64; rv:140.0) Gecko/20100101 Firefox/140.0"
MAX_FILE_BYTES = 300 * 1024 * 1024
PREFETCH_TIMEOUT = (10, 120)
CACHE_FILE_SUFFIXES = (".mp4", ".webm", ".mov", ".m4v")


def _url_suffix(url):
    path = urlparse(str(url or "")).path.lower()
    for suffix in CACHE_FILE_SUFFIXES:
        if path.endswith(suffix):
            return suffix
    return ".mp4"


def _moov_at_front(path):
    try:
        with open(path, "rb") as f:
            head = f.read(64 * 1024)
    except OSError:
        return True
    return b"moov" in head


def ensure_faststart(path):
    """Best-effort remux with moov at the front when a cached clip is not faststart."""
    if _moov_at_front(path):
        return path
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        return path
    remuxed = path + ".faststart"
    try:
        result = subprocess.run(
            [ffmpeg, "-v", "error", "-y", "-i", path, "-c", "copy", "-movflags", "+faststart", remuxed],
            capture_output=True,
            text=True,
            timeout=60,
        )
        if result.returncode == 0 and os.path.getsize(remuxed) > 0:
            os.replace(remuxed, path)
    except (OSError, subprocess.SubprocessError):
        pass
    finally:
        try:
            if os.path.exists(remuxed):
                os.remove(remuxed)
        except OSError:
            pass
    return path


class MediaCache:
    def __init__(self, cache_dir, max_bytes=1024 * 1024 * 1024, workers=2, prefetch_wait_timeout=15.0):
        self.cache_dir = cache_dir
        self.max_bytes = max(64 * 1024 * 1024, int(max_bytes))
        self.prefetch_wait_timeout = prefetch_wait_timeout
        os.makedirs(self.cache_dir, exist_ok=True)
        self._lock = threading.Lock()
        self._pending = {}  # url -> threading.Event
        self._executor = ThreadPoolExecutor(
            max_workers=max(1, min(int(workers), 8)),
            thread_name_prefix="media-prefetch",
        )

    def key_for(self, url):
        return hashlib.sha256(str(url).encode("utf-8")).hexdigest()

    def filename_for(self, url):
        return self.key_for(url) + _url_suffix(url)

    def path_for(self, url):
        return os.path.join(self.cache_dir, self.filename_for(url))

    def static_path_for(self, url):
        return "/gmp-cache/" + self.filename_for(url)

    def get_path(self, url):
        path = self.path_for(url)
        with self._lock:
            if os.path.isfile(path):
                try:
                    os.utime(path, None)
                except OSError:
                    pass
                return path
        return None

    def is_pending(self, url):
        with self._lock:
            return url in self._pending

    def wait_for_pending(self, url, timeout=None):
        with self._lock:
            event = self._pending.get(url)
        if event is None:
            return self.get_path(url)
        event.wait(self.prefetch_wait_timeout if timeout is None else timeout)
        return self.get_path(url)

    def prefetch(self, url):
        if self.get_path(url):
            return {"cached": True, "queued": False}
        with self._lock:
            if url in self._pending:
                return {"cached": False, "queued": True, "pending": True}
            event = threading.Event()
            self._pending[url] = event
        try:
            self._executor.submit(self._run_prefetch, url)
        except RuntimeError:
            with self._lock:
                self._pending.pop(url, None)
            event.set()
            return {"cached": False, "queued": False}
        return {"cached": False, "queued": True}

    def _run_prefetch(self, url):
        try:
            self._download(url)
        finally:
            with self._lock:
                event = self._pending.pop(url, None)
            if event is not None:
                event.set()

    def _download(self, url):
        temp_path = None
        try:
            with requests.get(
                url,
                headers={"User-Agent": USER_AGENT, "Accept": "*/*"},
                stream=True,
                timeout=PREFETCH_TIMEOUT,
                allow_redirects=True,
            ) as response:
                if response.status_code >= 400:
                    return False
                length = int(response.headers.get("Content-Length") or 0)
                if length > MAX_FILE_BYTES:
                    return False
                fd, temp_path = tempfile.mkstemp(prefix=".part-", dir=self.cache_dir)
                size = 0
                with os.fdopen(fd, "wb") as handle:
                    for chunk in response.iter_content(chunk_size=64 * 1024):
                        if not chunk:
                            continue
                        size += len(chunk)
                        if size > MAX_FILE_BYTES:
                            handle.close()
                            os.remove(temp_path)
                            return False
                        handle.write(chunk)
                if size <= 0:
                    os.remove(temp_path)
                    return False
                try:
                    os.chmod(temp_path, 0o644)
                except OSError:
                    pass
                ensure_faststart(temp_path)
                final_path = self.path_for(url)
                os.replace(temp_path, final_path)
                temp_path = None
                self._evict(keep=final_path)
                return True
        except (OSError, requests.RequestException):
            return False
        finally:
            if temp_path:
                try:
                    os.remove(temp_path)
                except OSError:
                    pass

    def open_temp(self):
        fd, path = tempfile.mkstemp(prefix=".part-", dir=self.cache_dir)
        return os.fdopen(fd, "wb"), path

    def commit_temp(self, url, temp_path):
        try:
            os.chmod(temp_path, 0o644)
        except OSError:
            pass
        ensure_faststart(temp_path)
        final_path = self.path_for(url)
        os.replace(temp_path, final_path)
        self._evict(keep=final_path)
        return final_path

    def _evict(self, keep=None):
        entries = []
        total = 0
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
            if not os.path.isfile(path):
                continue
            total += stat.st_size
            entries.append((stat.st_mtime, stat.st_size, path))
        if total <= self.max_bytes:
            return
        entries.sort()
        for _mtime, size, path in entries:
            if total <= self.max_bytes:
                break
            if keep and os.path.abspath(path) == os.path.abspath(keep):
                continue
            try:
                os.remove(path)
                total -= size
            except OSError:
                pass

    def close(self):
        try:
            self._executor.shutdown(wait=False, cancel_futures=True)
        except Exception:
            pass

    def stats(self):
        files = []
        total = 0
        try:
            for name in os.listdir(self.cache_dir):
                if name.startswith(".part-"):
                    continue
                path = os.path.join(self.cache_dir, name)
                if os.path.isfile(path):
                    size = os.path.getsize(path)
                    total += size
                    files.append(name)
        except OSError:
            pass
        return {"dir": self.cache_dir, "files": len(files), "bytes": total, "max_bytes": self.max_bytes}


def make_media_cache(config):
    cache_config = (config or {}).get("media_cache") or {}
    directory = cache_config.get("dir") or os.path.join(DATA_DIR, "media-cache")
    try:
        max_mb = int(cache_config.get("max_mb") or 1024)
    except (TypeError, ValueError):
        max_mb = 1024
    try:
        workers = int(cache_config.get("workers") or 2)
    except (TypeError, ValueError):
        workers = 2
    return MediaCache(directory, max_bytes=max_mb * 1024 * 1024, workers=workers)
