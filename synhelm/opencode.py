"""opencode integration: detect/install the CLI and write its provider config."""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

from . import config, models, server, sysinfo, tools

PROVIDER_ID = "synhelm"
PROVIDER_NAME = "Local (SYNHELM)"
_ver = {"t": 0.0, "path": "", "v": ""}


def global_config_path() -> Path:
    base = os.environ.get("XDG_CONFIG_HOME") or str(Path.home() / ".config")
    d = Path(base) / "opencode"
    for name in ("opencode.json", "opencode.jsonc", "config.json"):
        if (d / name).exists():
            return d / name
    return d / "opencode.json"


def config_path(scope: str = "global", project_dir: str = "") -> Path:
    if scope == "project":
        d = Path(project_dir.strip().strip('"')).expanduser()
        if not project_dir.strip() or not d.is_dir():
            raise ValueError("Project folder not found: %s" % (project_dir or "(empty)"))
        for name in ("opencode.json", "opencode.jsonc"):
            if (d / name).exists():
                return d / name
        return d / "opencode.json"
    return global_config_path()


def binary() -> str:
    return tools.find("opencode")


def version() -> str:
    path = binary()
    if not path:
        return ""
    if _ver["path"] != path or time.time() - _ver["t"] > 120:
        try:
            r = subprocess.run([path, "--version"], capture_output=True, text=True, timeout=20,
                               creationflags=sysinfo.NO_WINDOW)
            v = (r.stdout or r.stderr).strip().splitlines()
            last = v[-1].strip() if v else "unknown"
            _ver.update(t=time.time(), path=path, v=last[9:] if last.lower().startswith("opencode ") else last)
        except (OSError, subprocess.SubprocessError):
            _ver.update(t=time.time(), path=path, v="unknown")
    return _ver["v"]


def provider_block(model_ids=None) -> dict:
    """The provider entry: every library model is listed, so switching models in the
    panel never needs a config rewrite."""
    s = config.load()
    entries = {}
    for m in models.scan():
        if model_ids and m["id"] not in model_ids:
            continue
        if m["meta"].get("error"):
            continue
        ctx = int(s["ctx"])
        native = m["meta"].get("context_length") or 0
        if native:
            ctx = min(ctx, native)
        entries[m["id"]] = {"name": "%s (local)" % m["id"],
                            "limit": {"context": ctx, "output": max(1024, min(8192, ctx // 4))}}
    options = {"baseURL": server.base_url(s)}
    if s["api_key"]:
        options["apiKey"] = s["api_key"]
    return {"npm": "@ai-sdk/openai-compatible", "name": PROVIDER_NAME, "options": options, "models": entries}


def build(existing=None, default_model: str = "") -> dict:
    cfg = dict(existing or {})
    cfg.setdefault("$schema", "https://opencode.ai/config.json")
    providers = dict(cfg.get("provider") or {})
    providers[PROVIDER_ID] = provider_block()
    cfg["provider"] = providers
    if default_model:
        if default_model not in providers[PROVIDER_ID]["models"]:
            raise ValueError("Model '%s' is not in the library." % default_model)
        ref = "%s/%s" % (PROVIDER_ID, default_model)
        cfg["model"] = ref
        cfg["small_model"] = ref   # titles/summaries stay local too, so no cloud calls
    return cfg


def _read_existing(path: Path):
    if not path.exists():
        return {}
    text = path.read_text(encoding="utf-8-sig")
    if not text.strip():
        return {}
    try:
        data = json.loads(text)
    except ValueError:
        raise ValueError("%s has comments or syntax this tool cannot edit safely. "
                         "Paste the snippet shown in the panel into it by hand instead." % path)
    if not isinstance(data, dict):
        raise ValueError("%s does not contain a JSON object." % path)
    return data


def preview(default_model: str = "") -> str:
    return json.dumps(build({}, default_model), indent=2)


def write(scope: str = "global", project_dir: str = "", default_model: str = "") -> dict:
    path = config_path(scope, project_dir)
    existing = _read_existing(path)
    cfg = build(existing, default_model)
    backup = ""
    if path.exists():
        b = path.with_name(path.name + ".bak")
        shutil.copy2(path, b)
        backup = str(b)
    config.write_json(path, cfg)
    return {"path": str(path), "backup": backup, "models": len(cfg["provider"][PROVIDER_ID]["models"]),
            "default": cfg.get("model", "")}


def status() -> dict:
    path = global_config_path()
    configured, default = False, ""
    try:
        cfg = _read_existing(path)
        configured = PROVIDER_ID in (cfg.get("provider") or {})
        default = cfg.get("model", "")
    except (ValueError, OSError):
        pass
    return {"installed": bool(binary()), "path": binary(), "version": version(),
            "config_path": str(path), "configured": configured, "default_model": default,
            "provider_id": PROVIDER_ID}


def install(job) -> str:
    path = tools.install("opencode", job)
    _ver["t"] = 0.0
    return path


def _project(project_dir: str) -> str:
    d = Path((project_dir or "").strip().strip('"') or os.getcwd()).expanduser()
    if not d.is_dir():
        raise ValueError("Folder not found: %s" % d)
    return str(d)


def admin_command(exe: str, cwd: str) -> str:
    """Windows: the cmd.exe arguments that open opencode in `cwd` with the panel's tools on PATH.
    An elevated process does not inherit this process's environment, so PATH is set inside it."""
    path = ";".join(tools.path_dirs())
    return '/k "set "PATH=%s;%%PATH%%" && cd /d "%s" && "%s""' % (path, cwd, exe)


def _sudo_line(exe: str, cwd: str, args=()) -> list:
    """macOS/Linux: sudo keeps your HOME (so opencode finds your config) and gets the tools on PATH."""
    path = os.pathsep.join(tools.path_dirs() + [os.environ.get("PATH", "")])
    return ["sudo", "--preserve-env=HOME,XDG_CONFIG_HOME,XDG_DATA_HOME,TERM", "env", "PATH=" + path, exe, *args]


def run_foreground(project_dir: str = "", args=(), admin: bool = False) -> int:
    """Run opencode in this terminal, with panel-installed tools on PATH."""
    exe = binary()
    if not exe:
        raise RuntimeError("opencode is not installed. Install it with `tools install opencode`.")
    cwd = _project(project_dir)
    try:
        if admin and os.name == "nt":
            print(launch(cwd, admin=True))
            return 0
        if admin:
            return subprocess.call(_sudo_line(exe, cwd, args), cwd=cwd)
        return subprocess.call([exe, *args], cwd=cwd, env=tools.env())
    except KeyboardInterrupt:
        return 130


def launch(project_dir: str, admin: bool = False) -> str:
    """Open opencode in a new terminal window (from the browser UI).
    admin=True asks the operating system for administrator rights first."""
    exe = binary()
    if not exe:
        raise RuntimeError("opencode is not installed yet. Install it from the Tools tab.")
    cwd, env = _project(project_dir), tools.env()
    if os.name == "nt":
        if admin:
            import ctypes
            rc = ctypes.windll.shell32.ShellExecuteW(None, "runas", "cmd.exe", admin_command(exe, cwd), cwd, 1)
            if rc <= 32:
                raise RuntimeError("Administrator rights were not granted (the prompt was cancelled or refused).")
            return "Opened opencode as administrator in a new window"
        subprocess.Popen(["cmd.exe", "/k", exe], cwd=cwd, env=env, creationflags=subprocess.CREATE_NEW_CONSOLE)
        return "Opened opencode in a new window"
    import shlex
    if admin:
        line = "cd %s && exec %s" % (shlex.quote(cwd), " ".join(shlex.quote(c) for c in _sudo_line(exe, cwd)))
    else:
        line = "cd %s && PATH=%s exec %s" % (shlex.quote(cwd), shlex.quote(env["PATH"]), shlex.quote(exe))
    what = "opencode with sudo (enter your password in the terminal)" if admin else "opencode"
    if sys.platform == "darwin":
        script = 'tell application "Terminal"\nactivate\ndo script "%s"\nend tell' % line.replace("\\", "\\\\").replace('"', '\\"')
        subprocess.Popen(["osascript", "-e", script])
        return "Opened %s in Terminal" % what
    for term, flag in (("x-terminal-emulator", "-e"), ("gnome-terminal", "--"), ("konsole", "-e"),
                       ("xfce4-terminal", "-x"), ("xterm", "-e")):
        t = shutil.which(term)
        if t:
            subprocess.Popen([t, flag, "sh", "-c", line], start_new_session=True)
            return "Opened %s in %s" % (what, term)
    raise RuntimeError("No terminal emulator found. Run this yourself:  python run.py opencode run%s \"%s\""
                       % (" --admin" if admin else "", cwd))