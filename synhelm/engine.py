"""The inference engine: llama.cpp's `llama-server` (OpenAI-compatible, tool calling).

Prebuilt binaries come from the llama.cpp GitHub releases, or from an archive or
binary already on disk when there is no network. Several builds can be installed
side by side (for example a Vulkan and a CPU build); the compute mode setting
("gpu" or "cpu") decides which one runs, and a missing one is downloaded on demand.
"""
from __future__ import annotations

import os
import re
import shutil
import subprocess
import tarfile
import zipfile
from pathlib import Path

from . import config, net, sysinfo

RELEASES = "https://api.github.com/repos/ggml-org/llama.cpp/releases?per_page=12"
EXE = "llama-server.exe" if os.name == "nt" else "llama-server"
MARK = "synhelm-build.json"
GPU_KINDS = ("cuda", "metal", "vulkan", "rocm", "intel")
_OS_TOKENS = {"windows": ("-win-",), "macos": ("-macos-",), "linux": ("-ubuntu-", "-linux-")}
_NOTES = {
    "cuda": "NVIDIA GPUs. Fastest on NVIDIA; large download (includes the CUDA runtime).",
    "vulkan": "Any modern GPU (NVIDIA, AMD, Intel). Small download.",
    "rocm": "AMD GPUs through ROCm.",
    "intel": "Intel GPUs and accelerators.",
    "metal": "Metal GPU acceleration built in; also runs CPU-only.",
    "cpu": "CPU only. Works everywhere, slowest.",
    "other": "",
}
_version_cache: dict = {}


def kind_of(name: str) -> str:
    """Guess the acceleration type of a llama.cpp build from its archive/folder name."""
    n = name.lower()
    if "cuda" in n:
        return "cuda"
    if "vulkan" in n:
        return "vulkan"
    if "rocm" in n or "hip" in n:
        return "rocm"
    if "sycl" in n or "openvino" in n:
        return "intel"
    if "macos" in n:
        return "metal"
    if "cpu" in n or re.search(r"-(ubuntu|linux)-(x64|arm64)$", re.sub(r"\.(zip|tar\.gz)$", "", n)):
        return "cpu"
    return "other"


def installed_builds() -> list:
    out = []
    if not config.ENGINE_DIR.is_dir():
        return out
    for d in config.ENGINE_DIR.iterdir():
        if not d.is_dir() or d.name == "downloads":
            continue
        hits = sorted(d.rglob(EXE), key=lambda p: len(p.parts))
        if not hits:
            continue
        info = config.read_json(d / MARK, {})
        out.append({"folder": d.name, "path": str(hits[0]), "kind": info.get("kind") or kind_of(d.name),
                    "asset": info.get("asset") or d.name, "mtime": hits[0].stat().st_mtime})
    out.sort(key=lambda b: -b["mtime"])
    return out


def _pinned() -> str:
    p = config.load()["engine_path"]
    return p if p and Path(p).is_file() else ""


def find_binary(compute: str = "") -> str:
    """Best llama-server for the compute mode: a pinned custom path, then a matching
    installed build, then any installed build, then one on PATH."""
    compute = compute or config.load()["compute"]
    if _pinned():
        return _pinned()
    builds = installed_builds()
    order = GPU_KINDS + ("other", "cpu") if compute == "gpu" else ("cpu", "metal", "other", "vulkan", "intel", "rocm", "cuda")
    for k in order:
        for b in builds:
            if b["kind"] == k:
                return b["path"]
    return shutil.which("llama-server") or ""


def satisfies(compute: str) -> bool:
    """Is a suitable engine for this compute mode already installed?"""
    if _pinned():
        return True
    builds = installed_builds()
    if compute == "gpu" and builds:
        return any(b["kind"] in GPU_KINDS for b in builds)
    return bool(builds) or bool(shutil.which("llama-server"))


def version(path: str) -> str:
    if not path:
        return ""
    try:
        key = (path, os.path.getmtime(path))
    except OSError:
        return ""
    if key not in _version_cache:
        try:
            r = subprocess.run([path, "--version"], capture_output=True, text=True, timeout=20,
                               stdin=subprocess.DEVNULL, cwd=str(Path(path).parent), env=run_env(path),
                               creationflags=sysinfo.NO_WINDOW)
            text = (r.stderr or "") + (r.stdout or "")
            m = re.search(r"version:\s*(.+)", text)
            _version_cache[key] = m.group(1).strip() if m else (text.strip().splitlines() or ["unknown"])[0]
        except (OSError, subprocess.SubprocessError) as e:
            _version_cache[key] = "cannot run (%s)" % e
    return _version_cache[key]


def run_env(path: str) -> dict:
    env = dict(os.environ)
    d = str(Path(path).parent)
    for var in ("LD_LIBRARY_PATH", "DYLD_LIBRARY_PATH") if os.name != "nt" else ():
        env[var] = d + (os.pathsep + env[var] if env.get(var) else "")
    return env


def status() -> dict:
    compute = config.load()["compute"]
    path = find_binary(compute)
    builds = installed_builds()
    active = next((b for b in builds if b["path"] == path), None)
    return {"path": path, "version": version(path), "installed": bool(path), "compute": compute,
            "kind": active["kind"] if active else ("custom" if path else ""),
            "pinned": bool(_pinned()), "ready_for_mode": satisfies(compute),
            "builds": [{"folder": b["folder"], "kind": b["kind"], "asset": b["asset"],
                        "active": b["path"] == path} for b in builds]}


def _classify(name: str) -> dict:
    """Describe a release asset for this machine, or return {} if it does not apply."""
    n = name.lower()
    if not n.startswith("llama-") or not n.endswith((".zip", ".tar.gz")) or "-bin-" not in n:
        return {}
    o, a = sysinfo.os_key(), sysinfo.arch_key()
    if not any(t in n for t in _OS_TOKENS[o]) or "android" in n:
        return {}
    bare = n.replace(".tar.gz", "").replace(".zip", "")
    if not bare.endswith("-" + a):
        return {}
    variant = re.sub(r"^llama-[^-]+-bin-[a-z]+-?", "", bare[: -len(a) - 1]) or "cpu"
    kind = kind_of(n)
    return {"variant": variant, "kind": kind, "note": _NOTES[kind]}


def list_assets(compute: str = "") -> dict:
    """Assets of the newest llama.cpp release that has binaries, filtered to this
    OS/arch, with the best match for the compute mode first."""
    compute = compute or config.load()["compute"]
    releases = net.get_json(RELEASES, {"Accept": "application/vnd.github+json"})
    rel = next((r for r in releases if len(r.get("assets") or []) > 5), None)
    if not rel:
        raise RuntimeError("No llama.cpp release with prebuilt binaries was found.")
    out = []
    for a in rel["assets"]:
        c = _classify(a["name"])
        if c:
            c.update(name=a["name"], size=a.get("size", 0), url=a["browser_download_url"])
            out.append(c)
    order = ["metal", "vulkan", "cuda", "cpu"] if compute == "gpu" else ["cpu", "metal", "vulkan"]
    best = None
    for k in order:
        cands = [x for x in out if x["kind"] == k]
        if cands:
            best = min(cands, key=lambda x: (len(x["variant"]), x["name"]))
            break
    rank = {k: i for i, k in enumerate(["metal", "vulkan", "cuda", "cpu", "rocm", "intel", "other"])}
    for x in out:
        x["recommended"] = x is best
    out.sort(key=lambda x: (not x["recommended"], rank.get(x["kind"], 9), x["name"]))
    companions = [{"name": a["name"], "url": a["browser_download_url"], "size": a.get("size", 0)}
                  for a in rel["assets"] if a["name"].lower().startswith("cudart-")]
    for x in out:
        if x["kind"] == "cuda":
            suffix = x["name"].split("-bin-", 1)[1]
            comp = next((c for c in companions if c["name"].split("-bin-", 1)[-1] == suffix), None)
            if comp:
                x["companion"] = comp
                x["size"] += comp["size"]
    return {"tag": rel["tag_name"], "assets": out, "compute": compute}


def extract(archive: Path, dest: Path, job) -> None:
    job.phase("Extracting %s" % archive.name)
    job.check()
    dest.mkdir(parents=True, exist_ok=True)
    name = archive.name.lower()
    if name.endswith(".zip"):
        with zipfile.ZipFile(archive) as z:
            z.extractall(dest)
    elif name.endswith((".tar.gz", ".tgz", ".tar.xz", ".tar")):
        with tarfile.open(archive) as t:
            if hasattr(tarfile, "data_filter"):
                t.extractall(dest, filter="data")
            else:
                root = os.path.realpath(dest)
                for m in t.getmembers():
                    target = os.path.realpath(os.path.join(root, m.name))
                    if os.path.commonpath([root, target]) != root:
                        raise RuntimeError("Unsafe path in archive: %s" % m.name)
                t.extractall(dest)
    else:
        raise ValueError("Unsupported archive type: %s (expected .zip or .tar.gz)" % archive.name)


def _activate(folder: Path, asset_name: str) -> str:
    hits = sorted(folder.rglob(EXE), key=lambda p: len(p.parts))
    if not hits:
        shutil.rmtree(folder, ignore_errors=True)
        raise RuntimeError("The archive does not contain %s" % EXE)
    exe = hits[0]
    if os.name != "nt":
        for f in exe.parent.iterdir():
            if f.is_file() and not f.suffix:
                f.chmod(f.stat().st_mode | 0o755)
    config.write_json(folder / MARK, {"kind": kind_of(asset_name), "asset": asset_name})
    config.save({"engine_path": ""})   # an explicit install replaces any pinned custom binary
    return str(exe)


def _folder_for(archive_name: str) -> Path:
    stem = re.sub(r"\.(zip|tar\.gz|tgz|tar\.xz|tar)$", "", archive_name, flags=re.I)
    return config.ENGINE_DIR / re.sub(r"[^\w.\-]+", "_", stem)


def install(asset_name: str, job, compute: str = "") -> str:
    """Download and install a release build (asset_name '' = best for the compute mode)."""
    job.update(message="Looking up llama.cpp releases")
    assets = list_assets(compute)["assets"]
    if not assets:
        raise RuntimeError("No prebuilt llama.cpp binary exists for %s/%s. Build it from source and "
                           "use `engine use <path>`." % (sysinfo.os_key(), sysinfo.arch_key()))
    a = next((x for x in assets if x["name"] == asset_name), None) if asset_name else assets[0]
    if not a:
        raise ValueError("Unknown engine build: %s" % asset_name)
    cache = config.ENGINE_DIR / "downloads"
    folder = _folder_for(a["name"])
    job.phase("Downloading %s" % a["name"])
    archive = net.download(a["url"], cache / a["name"], job)
    comp = a.get("companion")
    carch = None
    if comp:
        job.phase("Downloading %s" % comp["name"])
        carch = net.download(comp["url"], cache / comp["name"], job)
    if folder.exists():
        shutil.rmtree(folder)
    extract(archive, folder, job)
    exe = _activate(folder, a["name"])
    if carch:
        tmp = folder / "_cudart"
        extract(carch, tmp, job)
        bindir = Path(exe).parent
        for f in tmp.rglob("*"):
            if (f.is_file() or f.is_symlink()) and not (bindir / f.name).exists():
                shutil.move(str(f), str(bindir / f.name))
        shutil.rmtree(tmp, ignore_errors=True)
        carch.unlink(missing_ok=True)
    archive.unlink(missing_ok=True)
    return exe


def ensure(compute: str, job) -> str:
    """Return an engine for the compute mode, downloading one if it is missing.
    Offline with only a different build installed, fall back to that build."""
    if satisfies(compute):
        return find_binary(compute)
    try:
        return install("", job, compute)
    except net.NetError as e:
        fallback = find_binary(compute)
        if not fallback:
            raise RuntimeError("No llama.cpp engine is installed and it could not be downloaded: %s  "
                               "Offline? Install one from a release archive (Engine tab or "
                               "`engine install --archive <file>`)." % e)
        job.update(message="Could not download a %s build (%s); using the installed one." % (compute.upper(), e))
        return fallback


def install_archive(path: str, job) -> str:
    """Offline install from a llama.cpp release archive already on disk."""
    p = Path(path.strip().strip('"')).expanduser()
    if not p.is_file():
        raise ValueError("File not found: %s" % p)
    folder = _folder_for(p.name)
    if folder.exists():
        shutil.rmtree(folder)
    extract(p, folder, job)
    return _activate(folder, p.name)


def remove_build(folder: str) -> str:
    b = next((x for x in installed_builds() if x["folder"] == folder), None)
    if not b:
        raise ValueError("No installed build named %s" % folder)
    shutil.rmtree(config.ENGINE_DIR / b["folder"])
    return "Removed %s" % b["asset"]


def use(path: str) -> str:
    """Pin a custom llama-server binary ('' un-pins and returns to managed builds)."""
    if not path.strip():
        config.save({"engine_path": ""})
        return ""
    p = Path(path.strip().strip('"')).expanduser()
    if p.is_dir():
        p = p / EXE
    if not p.is_file():
        raise ValueError("llama-server not found at %s" % p)
    v = version(str(p.resolve()))
    if v.startswith("cannot run"):
        raise ValueError("%s %s" % (p, v))
    config.save({"engine_path": str(p.resolve())})
    return str(p.resolve())
