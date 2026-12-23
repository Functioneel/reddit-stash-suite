"""Agent configuration.

Values come from the YAML file in CONFIG_FILE (default /config/config.yaml).
Environment variables override the file, so secrets can live in .env instead.
"""

import copy
import os

import yaml

DEFAULTS = {
    "stash": {
        "url": "http://localhost:9999",
        "api_key": "",
    },
    "reddit": {
        "cookies": "/config/reddit-cookies.json",
        "request_delay_seconds": 2,
        # Reddit shut down its RSS feeds in November 2026; the sync skips the RSS scan unless this is on.
        "rss_scan": False,
        # How many recent posts to read from a subreddit/user/multireddit source per scan.
        "source_post_limit": 500,
    },
    "downloads": {
        "root": "/Stash/Download/Reddit",
        "max_attempts": 5,
        # gallery-dl browser emulation (headers/TLS); Reddit blocks the default client. Empty to disable.
        "gallery_dl_browser": "firefox",
    },
    "database": {
        "path": "/data/reddit-agent.db",
    },
    "agent": {
        "token": "",
        # How many single-post / bulk downloads run at the same time.
        "download_workers": 6,
    },
    "media_cache": {
        "max_mb": 1024,
        "workers": 2,
        "static_prefix": "",
    },
    "retention": {
        # Keep the newest N downloaded Reddit posts; older ones are deleted unless marked
        # with an o_counter >= keep_ocount on one of their Stash scenes/images. 0 disables pruning.
        "max_posts": 500,
        "keep_ocount": 1,
    },
    "dry_run": False,
}

# env var -> (section, key)
ENV_OVERRIDES = {
    "STASH_URL": ("stash", "url"),
    "STASH_API_KEY": ("stash", "api_key"),
    "AGENT_TOKEN": ("agent", "token"),
    "DOWNLOADS_ROOT": ("downloads", "root"),
    "DATABASE_PATH": ("database", "path"),
    "REDDIT_COOKIES": ("reddit", "cookies"),
    "DOWNLOAD_WORKERS": ("agent", "download_workers"),
    "MEDIA_CACHE_MB": ("media_cache", "max_mb"),
    "MEDIA_CACHE_WORKERS": ("media_cache", "workers"),
    "MEDIA_CACHE_STATIC_PREFIX": ("media_cache", "static_prefix"),
}

DATA_DIR = os.environ.get("DATA_DIR", "/data")
LOG_DIR = os.environ.get("LOG_DIR", "/logs")


def config_file():
    return os.environ.get("CONFIG_FILE", "/config/config.yaml")


def _merge(base, override):
    for key, value in (override or {}).items():
        if isinstance(value, dict) and isinstance(base.get(key), dict):
            _merge(base[key], value)
        elif value is not None:
            base[key] = value
    return base


def load_config(path=None):
    path = path or config_file()
    config = copy.deepcopy(DEFAULTS)

    if os.path.exists(path):
        with open(path) as f:
            _merge(config, yaml.safe_load(f) or {})

    for env, (section, key) in ENV_OVERRIDES.items():
        value = os.environ.get(env)
        if value:
            config[section][key] = value

    config["stash"]["url"] = str(config["stash"]["url"]).rstrip("/")
    config["downloads"]["root"] = os.path.normpath(config["downloads"]["root"])
    try:
        workers = int((config.get("agent") or {}).get("download_workers") or 6)
    except (TypeError, ValueError):
        workers = 6
    config.setdefault("agent", {})["download_workers"] = max(1, min(workers, 8))
    cache = config.setdefault("media_cache", {})
    for key, default in (("max_mb", 1024), ("workers", 2)):
        try:
            cache[key] = int(cache.get(key) or default)
        except (TypeError, ValueError):
            cache[key] = default
    cache["max_mb"] = max(64, cache["max_mb"])
    cache["workers"] = max(1, min(8, cache["workers"]))
    cache["static_prefix"] = str(cache.get("static_prefix") or "").strip()
    return config
