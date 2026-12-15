"""The model library: GGUF files in the models folder plus files/folders linked in place."""
from __future__ import annotations

import os
import re
import shutil
import threading
from pathlib import Path

from . import config, gguf

_SPLIT = re.compile(r"-(\d{5})-of-(\d{5})\.gguf$", re.I)
_QUANT = re.compile(r"(?<![A-Za-z0-9])((?:IQ|Q)\d[A-Za-z0-9_]*|BF16|F16|F32)(?![A-Za-z0-9])", re.I)
_meta_lock = threading.Lock()
_meta = None


def quant_of(name: str) -> str:
    m = _QUANT.findall(name)
    return m[-1].upper() if m else ""


def _slug(stem: str) -> str:
    s = re.sub(r"[^a-z0-9._-]+", "-", stem.lower()).strip("-.")
    return s or "model"


def _is_model_file(p: Path) -> bool:
    n = p.name.lower()
    if not n.endswith(".gguf") or n.startswith("mmproj"):
        return False
    m = _SPLIT.search(n)
    return not m or m.group(1) == "00001"   # show a split model once, by its first part


def parts_of(path: Path) -> list:
    """All files that make up a model (several for split GGUFs)."""
    m = _SPLIT.search(path.name)
    if not m:
        return [path]
    prefix = path.name[: m.start()]
    return sorted(p for p in path.parent.glob("*.gguf") if p.name.startswith(prefix) and _SPLIT.search(p.name))


def _walk(root: Path):
    try:
        for dirpath, dirnames, filenames in os.walk(root):
            dirnames[:] = [d for d in dirnames if not d.startswith(".")]
            for fn in filenames:
                p = Path(dirpath) / fn
                if _is_model_file(p):
                    yield p
    except OSError:
        return


def _metadata(path: Path, st) -> dict:
    global _meta
    with _meta_lock:
        if _meta is None:
            _meta = config.read_json(config.META_CACHE_FILE, {})
        key = "%s|%d|%d" % (path, st.st_size, int(st.st_mtime))
        if key in _meta:
            return _meta[key]
        try:
            m = gguf.read_metadata(path)
        except (OSError, ValueError) as e:
            m = {"error": str(e)}
        _meta[key] = m
        try:
            config.write_json(config.META_CACHE_FILE, _meta)
        except OSError:
            pass
        return m


def scan() -> list:
    s = config.load()
    lib = config.models_dir()
    found = []  # (path, source)
    seen = set()

    def add(p: Path, source: str):
        try:
            key = os.path.normcase(str(p.resolve()))
        except OSError:
            return
        if key not in seen and p.is_file():
            seen.add(key)
            found.append((p, source))

    for p in _walk(lib):
        add(p, "library")
    for d in s["extra_dirs"]:
        for p in _walk(Path(d)):
            add(p, "linked")
    for f in s["linked_files"]:
        p = Path(f)
        if _is_model_file(p):
            add(p, "linked")

    out, used = [], set()
    for p, source in sorted(found, key=lambda x: x[0].name.lower()):
        parts = parts_of(p)
        try:
            st = p.stat()
            size = sum(q.stat().st_size for q in parts)
        except OSError:
            continue
        stem = _SPLIT.sub("", p.name) if _SPLIT.search(p.name) else p.stem
        base = _slug(stem)
        mid, i = base, 2
        while mid in used:
            mid, i = "%s-%d" % (base, i), i + 1
        used.add(mid)
        out.append({"id": mid, "file": p.name, "path": str(p), "size": size, "parts": len(parts),
                    "source": source, "quant": quant_of(p.name), "meta": _metadata(p, st)})
    return out


def find(model_id: str) -> dict:
    """Look a model up by id, file name or path."""
    items = scan()
    for m in items:
        if model_id in (m["id"], m["file"], m["path"]):
            return m
    hits = [m for m in items if model_id.lower() in m["id"]]
    if len(hits) == 1:
        return hits[0]
    if hits:
        raise ValueError("'%s' matches several models: %s" % (model_id, ", ".join(h["id"] for h in hits)))
    raise ValueError("No model named '%s'. Run `models list` to see what is installed." % model_id)


def copy_file(src: Path, dst: Path, job, done_before: int = 0) -> int:
    dst.parent.mkdir(parents=True, exist_ok=True)
    tmp = dst.with_name(dst.name + ".part")
    done = done_before
    try:
        with open(src, "rb") as fi, open(tmp, "wb") as fo:
            while True:
                job.check()
                buf = fi.read(4 * 1024 * 1024)
                if not buf:
                    break
                fo.write(buf)
                done += len(buf)
                job.update(done=done)
        os.replace(tmp, dst)
    finally:
        if tmp.exists():
            tmp.unlink()
    return done


def _copy_parts(parts: list, dest_dir: Path, job) -> None:
    job.update(done=0, total=sum(p.stat().st_size for p in parts))
    done = 0
    for p in parts:
        target = dest_dir / p.name
        if target.exists():
            raise ValueError("%s already exists" % target)
        done = copy_file(p, target, job, done)


def import_model(path: str, mode: str, job) -> str:
    """mode: link (use in place) | copy | move (into the models folder)."""
    p = Path(path.strip().strip('"')).expanduser()
    if not p.exists():
        raise ValueError("Path not found: %s" % p)
    p = p.resolve()
    s = config.load()
    if p.is_dir():
        if mode != "link":
            raise ValueError("Folders can only be linked. Pick a .gguf file to copy or move.")
        if not any(True for _ in _walk(p)):
            raise ValueError("No .gguf models found in %s" % p)
        if str(p) not in s["extra_dirs"]:
            config.save({"extra_dirs": s["extra_dirs"] + [str(p)]})
        return "Linked folder %s" % p
    if p.suffix.lower() != ".gguf":
        raise ValueError("Only GGUF model files (.gguf) can be served. For other formats, "
                         "look for a GGUF conversion of the model on Hugging Face.")
    gguf.read_metadata(p)  # validates the file
    if mode == "link":
        if str(p) not in s["linked_files"]:
            config.save({"linked_files": s["linked_files"] + [str(p)]})
        return "Linked %s" % p.name
    parts = parts_of(p)
    lib = config.models_dir()
    if mode == "move":
        for q in parts:
            if (lib / q.name).exists():
                raise ValueError("%s already exists in the models folder" % q.name)
        for q in parts:
            job.update(message="Moving %s" % q.name)
            shutil.move(str(q), str(lib / q.name))
        return "Moved %s into the models folder" % p.name
    if mode == "copy":
        job.update(message="Copying %s" % p.name)
        _copy_parts(parts, lib, job)
        return "Copied %s into the models folder" % p.name
    raise ValueError("Unknown import mode: %s" % mode)


def export_model(model_id: str, dest: str, job) -> str:
    m = find(model_id)
    d = Path(dest.strip().strip('"')).expanduser()
    if not d.is_dir():
        raise ValueError("Destination folder not found: %s" % d)
    job.update(message="Saving %s to %s" % (m["file"], d))
    _copy_parts(parts_of(Path(m["path"])), d, job)
    return "Saved %s to %s" % (m["file"], d)


def remove(model_id: str, delete_file: bool = False) -> str:
    m = find(model_id)
    p = Path(m["path"])
    s = config.load()
    if m["source"] == "linked" and not delete_file:
        key = os.path.normcase(str(p))
        files = [f for f in s["linked_files"] if os.path.normcase(str(Path(f))) != key]
        if len(files) != len(s["linked_files"]):
            config.save({"linked_files": files})
            return "Unlinked %s (file kept)" % m["file"]
        for d in s["extra_dirs"]:
            if os.path.normcase(str(p)).startswith(os.path.normcase(str(Path(d))) + os.sep):
                config.save({"extra_dirs": [x for x in s["extra_dirs"] if x != d]})
                return "Unlinked folder %s (files kept)" % d
        raise ValueError("Could not find the link for %s" % m["file"])
    if not delete_file:
        raise ValueError("%s lives in the models folder; removing it deletes the file. Confirm deletion." % m["file"])
    for q in parts_of(p):
        q.unlink()
    config.save({"linked_files": [f for f in s["linked_files"] if Path(f) != p]})
    return "Deleted %s" % m["file"]


def unlink_dir(path: str) -> None:
    s = config.load()
    config.save({"extra_dirs": [d for d in s["extra_dirs"] if d != path]})
