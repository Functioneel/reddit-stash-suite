"""Runtime settings changed from the Stash UI (stored in DATA_DIR/ui-settings.json)."""

import json
import os
import re
import threading

from app.settings import DATA_DIR

SETTINGS_FILE = os.path.join(DATA_DIR, "ui-settings.json")
_lock = threading.Lock()


def _defaults():
    return {
        "external_media_only": False,
        "source_post_limit": None,
        "retention_max_posts": None,
        "retention_keep_ocount": None,
        "weights": {"active_preset": "Default", "presets": {"Default": {}}},
    }


def normalize_subreddit(value):
    text = str(value or "").strip()
    text = re.sub(r"^https?://(?:www\.|old\.|m\.)?reddit\.com/", "", text, flags=re.IGNORECASE)
    text = text.strip("/")
    if text.lower().startswith("r/"):
        text = text[2:]
    if "/" in text:
        text = text.split("/", 1)[0]
    return text.strip().lower()


def _normalize_weights(raw):
    raw = raw if isinstance(raw, dict) else {}
    source_presets = raw.get("presets") if isinstance(raw.get("presets"), dict) else {}
    presets = {}
    for name, mapping in source_presets.items():
        preset_name = str(name or "").strip()
        if not preset_name or not isinstance(mapping, dict):
            continue
        cleaned = {}
        for subreddit, weight in mapping.items():
            key = normalize_subreddit(subreddit)
            if not key:
                continue
            try:
                number = float(weight)
            except (TypeError, ValueError):
                continue
            if number < 0:
                number = 0.0
            cleaned[key] = number
        presets[preset_name] = cleaned
    if not presets:
        presets = {"Default": {}}
    active = str(raw.get("active_preset") or "").strip()
    if active not in presets:
        active = "Default" if "Default" in presets else next(iter(presets))
    return {"active_preset": active, "presets": presets}


def load_settings():
    data = _defaults()
    try:
        with open(SETTINGS_FILE, encoding="utf-8") as f:
            stored = json.load(f)
        if isinstance(stored, dict):
            for key in ("external_media_only", "source_post_limit", "retention_max_posts", "retention_keep_ocount"):
                if key in stored:
                    data[key] = stored[key]
            if "weights" in stored:
                data["weights"] = _normalize_weights(stored["weights"])
    except (OSError, ValueError):
        pass
    data["weights"] = _normalize_weights(data.get("weights"))
    return data


def save_settings(data):
    os.makedirs(DATA_DIR, exist_ok=True)
    temp = SETTINGS_FILE + ".tmp"
    with _lock:
        with open(temp, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=2)
        os.replace(temp, SETTINGS_FILE)
    return data


def update_settings(fields):
    with _lock:
        data = load_settings()
        for key in ("external_media_only", "source_post_limit", "retention_max_posts", "retention_keep_ocount"):
            if key in fields:
                value = fields[key]
                if key == "external_media_only":
                    data[key] = bool(value)
                else:
                    if value is None or value == "":
                        data[key] = None
                    else:
                        number = max(0, int(value))
                        if key == "source_post_limit" and number < 1:
                            data[key] = None
                        else:
                            data[key] = number
        if "weights" in fields and fields["weights"] is not None:
            data["weights"] = _normalize_weights(fields["weights"])
        os.makedirs(DATA_DIR, exist_ok=True)
        temp = SETTINGS_FILE + ".tmp"
        with open(temp, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=2)
        os.replace(temp, SETTINGS_FILE)
    return data


def save_weights(weights):
    return update_settings({"weights": weights})["weights"]


def external_media_only():
    return bool(load_settings().get("external_media_only"))


def source_post_limit(config):
    stored = load_settings().get("source_post_limit")
    if stored is not None:
        return int(stored)
    return int((config.get("reddit") or {}).get("source_post_limit") or 500)


def retention_settings(config):
    base = config.get("retention") or {}
    stored = load_settings()
    max_posts = stored.get("retention_max_posts")
    keep_ocount = stored.get("retention_keep_ocount")
    if max_posts is None:
        max_posts = base.get("max_posts", 500)
    if keep_ocount is None:
        keep_ocount = base.get("keep_ocount", 1)
    return {"max_posts": int(max_posts or 0), "keep_ocount": int(keep_ocount or 0)}


def active_subreddit_weights():
    weights = load_settings().get("weights") or {}
    presets = weights.get("presets") or {}
    active = weights.get("active_preset")
    return dict(presets.get(active) or {})
