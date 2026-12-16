"""Companion tools: well-known offline programs that opencode and local models
benefit from. Each is detected on PATH or installed into data/tools/<id>/ from
its GitHub release (or from an archive on disk when there is no network).

Also wraps the utilities that ship inside the llama.cpp engine archive
(llama-bench, llama-quantize).
"""
from __future__ import annotations

import os
import re
import shutil
import subprocess
import threading
from pathlib import Path

from . import config, engine, jobs, models, net, sysinfo

TOOLS_DIR = config.HOME / "tools"
_EXE = ".exe" if os.name == "nt" else ""

CATALOG = [
    {"id": "opencode", "name": "opencode", "bin": "opencode", "repo": "anomalyco/opencode", "style": "opencode",
     "category": "Agent",
     "about": "The agentic coding CLI this panel serves models to. Standalone binary, no Node.js needed."},
    {"id": "ripgrep", "name": "ripgrep (rg)", "bin": "rg", "repo": "BurntSushi/ripgrep", "style": "rust",
     "category": "Agent helpers",
     "about": "Fast code search. opencode's grep and file-listing tools run on it; without a local copy "
              "opencode tries to download one, which fails offline."},
    {"id": "fzf", "name": "fzf", "bin": "fzf", "repo": "junegunn/fzf", "style": "go",
     "category": "Agent helpers",
     "about": "Fuzzy finder used for quick file lookup, by agents and in your own shell."},
    {"id": "fd", "name": "fd", "bin": "fd", "repo": "sharkdp/fd", "style": "rust",
     "category": "Agent helpers",
     "about": "Fast, .gitignore-aware file finder. A handy shell tool for the agent on large repositories."},
    {"id": "uv", "name": "uv", "bin": "uv", "repo": "astral-sh/uv", "style": "rust",
     "category": "Agent helpers",
     "about": "Python package and tool runner (uv / uvx). Lets the agent create environments and run "
              "Python-based MCP servers and linters from its cache."},
]
_BY_ID = {t["id"]: t for t in CATALOG}

# Detected only (too large or too system-specific to bundle).
SYSTEM = [
    {"id": "git", "name": "Git", "bin": "git",
     "about": "opencode snapshots and undoes changes through git, and agents rely on it constantly.",
     "hint": "Install from https://git-scm.com/downloads or your package manager."},
]

BUNDLED = [
    {"id": "llama-bench", "name": "llama-bench", "about": "Measures tokens per second for a model on this machine."},
    {"id": "llama-quantize", "name": "llama-quantize",
     "about": "Re-compresses a GGUF to a smaller quantization so it fits your memory."},
    {"id": "llama-cli", "name": "llama-cli", "about": "Chat with a model straight from the terminal."},
]

QUANT_TYPES = ["Q4_K_M", "Q5_K_M", "Q6_K", "Q8_0", "Q4_K_S", "Q3_K_M", "Q2_K"]
_ver: dict = {}


def _tokens(style: str):
    """(must-contain substrings, substrings that lower preference) for this machine."""
    o, a = sysinfo.os_key(), sysinfo.arch_key()
    if style == "rust":
        cpu = {"x64": "x86_64", "arm64": "aarch64"}.get(a, a)
        plat = {"windows": "pc-windows-msvc", "macos": "apple-darwin", "linux": "unknown-linux-musl"}[o]
        return [cpu + "-" + plat], []
    if style == "go":
        return ["%s_%s" % ({"macos": "darwin"}.get(o, o), {"x64": "amd64"}.get(a, a))], []
    if style == "opencode":
        return ["opencode-%s-%s" % ({"macos": "darwin"}.get(o, o), a)], ["baseline", "musl", "desktop"]
    raise ValueError(style)


def _pick_asset(tool: dict, assets: list):
    must, avoid = _tokens(tool["style"])
    cands = []
    for a in assets:
        n = a["name"].lower()
        if not n.endswith((".zip", ".tar.gz", ".tgz")) or not all(m in n for m in must):
            continue
        cands.append((sum(x in n for x in avoid), len(n), a))
    if not cands and tool["style"] == "rust" and sysinfo.os_key() == "linux":
        gnu = [m.replace("musl", "gnu") for m in must]
        cands = [(0, len(a["name"]), a) for a in assets
                 if a["name"].lower().endswith(".tar.gz") and all(m in a["name"].lower() for m in gnu)]
    return min(cands, key=lambda c: c[:2])[2] if cands else None


def path_dirs() -> list:
    """Folders of every panel-installed tool, plus the engine."""
    dirs = []
    for t in CATALOG:
        p = _local(t)
        if p:
            dirs.append(str(Path(p).parent))
    e = engine.find_binary()
    if e:
        dirs.append(str(Path(e).parent))
    return list(dict.fromkeys(dirs))


def env() -> dict:
    """Environment with every panel-installed tool (and the engine) on PATH."""
    out = dict(os.environ)
    out["PATH"] = os.pathsep.join(path_dirs() + [out.get("PATH", "")])
    return out


def _local(tool: dict) -> str:
    d = TOOLS_DIR / tool["id"]
    if d.is_dir():
        hits = sorted(d.rglob(tool["bin"] + _EXE), key=lambda p: len(p.parts))
        hits = [h for h in hits if h.is_file()]
        if hits:
            return str(hits[0])
    return ""


def find(tool_id: str) -> str:
    t = _BY_ID.get(tool_id) or next((s for s in SYSTEM if s["id"] == tool_id), None)
    if not t:
        return ""
    return (_local(t) if tool_id in _BY_ID else "") or shutil.which(t["bin"]) or ""


def _version(path: str) -> str:
    if not path:
        return ""
    try:
        key = (path, os.path.getmtime(path))
    except OSError:
        return ""
    if key not in _ver:
        try:
            r = subprocess.run([path, "--version"], capture_output=True, text=True, timeout=20,
                               stdin=subprocess.DEVNULL, creationflags=sysinfo.NO_WINDOW)
            lines = (r.stdout or r.stderr or "").strip().splitlines()
            _ver[key] = lines[0].strip()[:60] if lines else "unknown"
        except (OSError, subprocess.SubprocessError):
            _ver[key] = "unknown"
    return _ver[key]


def bundled_path(name: str) -> str:
    e = engine.find_binary()
    if not e:
        return ""
    p = Path(e).parent / (name + _EXE)
    return str(p) if p.is_file() else ""


def status() -> dict:
    out = {"catalog": [], "system": [], "bundled": [], "quant_types": QUANT_TYPES}
    for t in CATALOG:
        path = find(t["id"])
        out["catalog"].append({"id": t["id"], "name": t["name"], "about": t["about"], "category": t["category"],
                               "repo": t["repo"], "path": path, "installed": bool(path),
                               "managed": bool(path) and path == _local(t), "version": _version(path)})
    for t in SYSTEM:
        path = find(t["id"])
        out["system"].append({"id": t["id"], "name": t["name"], "about": t["about"], "hint": t["hint"],
                              "path": path, "installed": bool(path), "version": _version(path)})
    for t in BUNDLED:
        path = bundled_path(t["id"])
        out["bundled"].append(dict(t, path=path, installed=bool(path)))
    return out


def _finish(tool: dict, folder: Path) -> str:
    path = _local(tool)
    if not path:
        shutil.rmtree(folder, ignore_errors=True)
        raise RuntimeError("The archive does not contain %s" % (tool["bin"] + _EXE))
    if os.name != "nt":
        os.chmod(path, os.stat(path).st_mode | 0o755)
    return path


def install(tool_id: str, job) -> str:
    tool = _BY_ID.get(tool_id)
    if not tool:
        raise ValueError("Unknown tool: %s (known: %s)" % (tool_id, ", ".join(_BY_ID)))
    job.update(message="Looking up the latest %s release" % tool["name"])
    rel = net.get_json("https://api.github.com/repos/%s/releases/latest" % tool["repo"],
                       {"Accept": "application/vnd.github+json"})
    asset = _pick_asset(tool, rel.get("assets") or [])
    if not asset:
        raise RuntimeError("%s %s has no prebuilt download for %s/%s." %
                           (tool["name"], rel.get("tag_name", ""), sysinfo.os_key(), sysinfo.arch_key()))
    job.phase("Downloading %s" % asset["name"])
    archive = net.download(asset["browser_download_url"], TOOLS_DIR / "downloads" / asset["name"], job)
    folder = TOOLS_DIR / tool_id
    shutil.rmtree(folder, ignore_errors=True)
    engine.extract(archive, folder, job)
    archive.unlink(missing_ok=True)
    return _finish(tool, folder)


def install_archive(tool_id: str, path: str, job) -> str:
    tool = _BY_ID.get(tool_id)
    if not tool:
        raise ValueError("Unknown tool: %s" % tool_id)
    p = Path(path.strip().strip('"')).expanduser()
    if not p.is_file():
        raise ValueError("File not found: %s" % p)
    folder = TOOLS_DIR / tool_id
    shutil.rmtree(folder, ignore_errors=True)
    if p.name.lower() == (tool["bin"] + _EXE).lower():      # a bare binary
        folder.mkdir(parents=True)
        shutil.copy2(p, folder / p.name)
    else:
        engine.extract(p, folder, job)
    return _finish(tool, folder)


def uninstall(tool_id: str) -> str:
    tool = _BY_ID.get(tool_id)
    if not tool or not _local(tool):
        raise ValueError("%s was not installed by this panel." % tool_id)
    shutil.rmtree(TOOLS_DIR / tool_id)
    return "Removed %s" % tool["name"]


def _run(cmd: list, job, cwd: str) -> str:
    """Run a process, mirror its last output line into the job, honour cancel."""
    p = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL,
                         cwd=cwd, env=engine.run_env(cmd[0]), creationflags=sysinfo.NO_WINDOW)
    stop = threading.Event()

    def watch():
        while not stop.wait(0.3):
            if job._cancel.is_set():
                sysinfo.kill_tree(p.pid)
                return

    threading.Thread(target=watch, daemon=True).start()
    out = []
    try:
        for raw in p.stdout:
            line = raw.decode("utf-8", "replace").rstrip()
            if line:
                out.append(line)
                job.update(message=line[-160:])
        p.wait()
    finally:
        stop.set()
    job.check()
    if p.returncode != 0:
        raise RuntimeError("%s failed (exit %s):\n%s" % (Path(cmd[0]).name, p.returncode, "\n".join(out[-8:])))
    return "\n".join(out)


def _need(name: str) -> str:
    path = bundled_path(name)
    if not path:
        raise RuntimeError("%s is not available. It ships with the llama.cpp engine - install the engine first."
                           % name)
    return path


def benchmark(model_id: str, job) -> str:
    exe = _need("llama-bench")
    m = models.find(model_id)
    job.update(message="Benchmarking %s (this takes a minute)" % m["id"])
    s = config.load()
    cmd = [exe, "-m", m["path"], "-r", "2"]
    if s["compute"] == "cpu":
        cmd += ["-ngl", "0"]
    elif s["gpu_layers"] != "auto":
        cmd += ["-ngl", str(s["gpu_layers"])]
    text = _run(cmd, job, str(Path(exe).parent))
    table = [ln for ln in text.splitlines() if ln.lstrip().startswith("|")]
    return "\n".join(table) or text[-2000:]


def quantize(model_id: str, qtype: str, job) -> str:
    exe = _need("llama-quantize")
    qtype = qtype.strip().upper()
    if not re.fullmatch(r"[A-Z0-9_]{2,12}", qtype):
        raise ValueError("Invalid quantization type: %s" % qtype)
    m = models.find(model_id)
    if m["parts"] > 1:
        raise ValueError("Split models cannot be re-quantized here.")
    src = Path(m["path"])
    stem = src.stem
    if m["quant"]:
        stem = re.sub(re.escape(m["quant"]), "", stem, flags=re.I).rstrip("-._ ")
    dest = config.models_dir() / ("%s-%s.gguf" % (stem, qtype))
    if dest.exists():
        raise ValueError("%s already exists." % dest.name)
    cmd = [exe]
    if m["quant"] not in ("F16", "F32", "BF16"):
        cmd.append("--allow-requantize")
    cmd += [str(src), str(dest), qtype]
    job.update(message="Quantizing %s to %s" % (m["file"], qtype))
    try:
        _run(cmd, job, str(Path(exe).parent))
    except (jobs.Cancelled, RuntimeError):
        if dest.exists():
            dest.unlink()
        raise
    return "Created %s" % dest.name
