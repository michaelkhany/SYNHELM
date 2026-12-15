"""Paths and persistent settings. Standard library only."""
from __future__ import annotations

import json
import os
import threading
from pathlib import Path

APP_DIR = Path(__file__).resolve().parent.parent
HOME = Path(os.environ.get("SYNHELM_HOME") or APP_DIR / "data").expanduser().resolve()

ENGINE_DIR = HOME / "engine"
LOG_DIR = HOME / "logs"
SETTINGS_FILE = HOME / "settings.json"
SERVER_STATE_FILE = HOME / "server.json"
META_CACHE_FILE = HOME / "meta_cache.json"

DEFAULTS = {
    "models_dir": str(HOME / "models"),
    "extra_dirs": [],        # folders scanned in place (never modified)
    "linked_files": [],      # single .gguf files registered in place
    "engine_path": "",       # pinned custom llama-server binary; empty = managed builds
    "compute": "gpu",        # "gpu" (accelerated, default) or "cpu" (CPU only)
    "host": "127.0.0.1",
    "port": 8080,
    "ctx": 32768,
    "gpu_layers": "auto",    # "auto" or an integer
    "threads": 0,            # 0 = let llama-server decide
    "api_key": "",
    "extra_args": "",
    "hf_token": "",
    "hf_endpoint": "https://huggingface.co",
    "ui_port": 7860,
}

_lock = threading.RLock()


def ensure_dirs() -> None:
    for d in (HOME, ENGINE_DIR, LOG_DIR):
        d.mkdir(parents=True, exist_ok=True)


def read_json(path: Path, default):
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return default


def write_json(path: Path, data) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2)
    os.replace(tmp, path)


def load() -> dict:
    with _lock:
        s = dict(DEFAULTS)
        stored = read_json(SETTINGS_FILE, {})
        if isinstance(stored, dict):
            s.update({k: v for k, v in stored.items() if k in DEFAULTS})
        return s


def save(changes: dict) -> dict:
    """Merge validated changes into the stored settings."""
    with _lock:
        s = load()
        for k, v in changes.items():
            if k not in DEFAULTS:
                continue
            d = DEFAULTS[k]
            if isinstance(d, int) and not isinstance(d, bool):
                v = int(v)
            elif isinstance(d, list):
                v = [str(x) for x in v]
            elif k == "gpu_layers":
                v = "auto" if str(v).strip().lower() in ("", "auto") else int(v)
            else:
                v = str(v).strip()
            s[k] = v
        if s["compute"] not in ("gpu", "cpu"):
            raise ValueError("compute must be 'gpu' or 'cpu'")
        if not 1 <= s["port"] <= 65535:
            raise ValueError("port must be between 1 and 65535")
        if s["ctx"] < 512:
            raise ValueError("context size must be at least 512")
        if not s["models_dir"]:
            s["models_dir"] = DEFAULTS["models_dir"]
        s["hf_endpoint"] = (s["hf_endpoint"] or DEFAULTS["hf_endpoint"]).rstrip("/")
        ensure_dirs()
        write_json(SETTINGS_FILE, s)
        return s


def models_dir() -> Path:
    p = Path(load()["models_dir"]).expanduser()
    p.mkdir(parents=True, exist_ok=True)
    return p
