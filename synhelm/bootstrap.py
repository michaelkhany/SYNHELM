"""First-run dependency installer. Standard library only.

Requirements go into data/.deps/<python-and-platform tag>/ with `pip --target`,
so nothing touches the system Python, no virtualenv has to be activated, and it
works on "externally managed" Linux Pythons. If a `wheels/` folder sits next to
run.py it is used instead of the network (for air-gapped machines).

A failed install is never fatal: every requirement is optional at runtime.
"""
from __future__ import annotations

import hashlib
import importlib.util
import os
import platform
import re
import subprocess
import sys
import time

from . import config

REQ_FILE = config.APP_DIR / "requirements.txt"
WHEELS_DIR = config.APP_DIR / "wheels"
RETRY_AFTER = 24 * 3600  # after a failed install, wait this long before retrying on its own


def _tag() -> str:
    return "py%d%d-%s-%s" % (sys.version_info[0], sys.version_info[1], sys.platform, platform.machine().lower() or "any")


def deps_dir():
    return config.HOME / ".deps" / _tag()


def _requirements():
    try:
        lines = REQ_FILE.read_text(encoding="utf-8").splitlines()
    except OSError:
        return [], ""
    reqs = [ln.strip() for ln in lines if ln.strip() and not ln.strip().startswith("#")]
    return reqs, hashlib.sha256("\n".join(reqs).encode()).hexdigest()[:16]


def _missing(reqs):
    out = []
    for r in reqs:
        name = re.split(r"[<>=!~\[; ]", r, maxsplit=1)[0].replace("-", "_")
        if importlib.util.find_spec(name) is None:
            out.append(r)
    return out


def _pip_available() -> bool:
    if importlib.util.find_spec("pip") is not None:
        return True
    try:
        subprocess.run([sys.executable, "-m", "ensurepip", "--default-pip"], check=True,
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=180)
        importlib.invalidate_caches()
        return importlib.util.find_spec("pip") is not None
    except (OSError, subprocess.SubprocessError):
        return False


def ensure_deps(force: bool = False) -> bool:
    """Make requirements importable. Returns True when everything is available."""
    target = deps_dir()
    if target.is_dir() and str(target) not in sys.path:
        sys.path.insert(0, str(target))
    reqs, digest = _requirements()
    missing = _missing(reqs)
    if not missing:
        return True
    if os.environ.get("SYNHELM_NO_INSTALL") and not force:
        return False

    failed = target / ".failed"
    if not force and failed.exists() and time.time() - failed.stat().st_mtime < RETRY_AFTER:
        return False

    say = lambda m: print("[setup] " + m, file=sys.stderr, flush=True)
    say("First run: installing %s ..." % ", ".join(missing))
    target.mkdir(parents=True, exist_ok=True)
    ok = False
    if not _pip_available():
        say("pip is not available for this Python; skipping.")
    else:
        cmd = [sys.executable, "-m", "pip", "install", "--disable-pip-version-check", "--no-input",
               "--quiet", "--upgrade", "--target", str(target), "--retries", "1", "--timeout", "10"]
        if WHEELS_DIR.is_dir():
            cmd += ["--no-index", "--find-links", str(WHEELS_DIR)]
        try:
            r = subprocess.run(cmd + missing, timeout=600)
            ok = r.returncode == 0
        except (OSError, subprocess.SubprocessError) as e:
            say("pip failed: %s" % e)

    if str(target) not in sys.path:
        sys.path.insert(0, str(target))
    importlib.invalidate_caches()
    ok = ok and not _missing(reqs)
    if ok:
        failed.unlink(missing_ok=True) if sys.version_info >= (3, 8) else None
        (target / ".stamp").write_text(digest, encoding="utf-8")
        say("Done.")
    else:
        failed.write_text(str(time.time()), encoding="utf-8")
        say("Could not install optional requirements (offline?). Continuing without them.")
        say("Retry any time with:  python run.py setup")
    return ok
