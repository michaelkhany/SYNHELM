"""Hugging Face Hub: search GGUF repos, list their files, download with resume."""
from __future__ import annotations

import os
import re
import urllib.parse
from pathlib import Path

from . import config, models, net


# Well-known open models that handle tool calling, smallest first. "need" is a rough
# memory figure in GB for a Q4 quantization with a working context.
STARTERS = [
    {"repo": "unsloth/Qwen3-1.7B-GGUF", "label": "Qwen3 1.7B", "need": 2, "note": "Tiny; for testing the setup"},
    {"repo": "bartowski/Qwen2.5-Coder-3B-Instruct-GGUF", "label": "Qwen2.5 Coder 3B", "need": 3, "note": "Small coder"},
    {"repo": "unsloth/Qwen3-4B-GGUF", "label": "Qwen3 4B", "need": 4, "note": "Good tool calling for its size"},
    {"repo": "bartowski/Qwen2.5-Coder-7B-Instruct-GGUF", "label": "Qwen2.5 Coder 7B", "need": 6, "note": "Solid coder"},
    {"repo": "unsloth/Qwen3-8B-GGUF", "label": "Qwen3 8B", "need": 7, "note": "General + tools"},
    {"repo": "bartowski/Qwen2.5-Coder-14B-Instruct-GGUF", "label": "Qwen2.5 Coder 14B", "need": 11, "note": "Strong coder"},
    {"repo": "unsloth/gpt-oss-20b-GGUF", "label": "gpt-oss 20B", "need": 14, "note": "Reasoning, agentic"},
    {"repo": "unsloth/Devstral-Small-2507-GGUF", "label": "Devstral Small 24B", "need": 17, "note": "Built for coding agents"},
    {"repo": "unsloth/Qwen3-Coder-30B-A3B-Instruct-GGUF", "label": "Qwen3 Coder 30B", "need": 20, "note": "Best local agent coder"},
    # Liquid AI's LFM family: official GGUF builds, designed to run fast on CPUs and small GPUs.
    {"repo": "LiquidAI/LFM2.5-1.2B-Instruct-GGUF", "label": "LFM2.5 1.2B Instruct", "need": 2, "note": "Very fast, even on CPU", "family": "Liquid AI (LFM)"},
    {"repo": "LiquidAI/LFM3-1.7B-GGUF", "label": "LFM3 1.7B", "need": 2, "note": "Newest small LFM", "family": "Liquid AI (LFM)"},
    {"repo": "LiquidAI/LFM2.5-2.6B-GGUF", "label": "LFM2.5 2.6B", "need": 3, "note": "Small general model", "family": "Liquid AI (LFM)"},
    {"repo": "LiquidAI/LFM2.5-8B-A1B-GGUF", "label": "LFM2.5 8B-A1B", "need": 6, "note": "Mixture of experts; quick for its size", "family": "Liquid AI (LFM)"},
    {"repo": "LiquidAI/LFM2.5-24B-A2B-GGUF", "label": "LFM2.5 24B-A2B", "need": 16, "note": "Largest LFM; best for agent work", "family": "Liquid AI (LFM)"},
]
for _s in STARTERS:
    _s.setdefault("family", "Coding agents")


def _endpoint() -> str:
    return os.environ.get("HF_ENDPOINT", "").rstrip("/") or config.load()["hf_endpoint"]


def _headers() -> dict:
    token = config.load()["hf_token"] or os.environ.get("HF_TOKEN", "")
    return {"Authorization": "Bearer " + token} if token else {}


def normalize_repo(text: str) -> str:
    """Accept 'owner/name', hf.co URLs and 'hf.co/owner/name' forms."""
    t = text.strip().strip("/")
    t = re.sub(r"^(https?://)?(www\.)?(huggingface\.co|hf\.co)/", "", t)
    parts = [p for p in t.split("/") if p]
    if len(parts) < 2 or not all(re.fullmatch(r"[\w.\-]+", p) for p in parts[:2]):
        raise ValueError("Expected a repository like 'owner/name', got '%s'" % text.strip())
    return "/".join(parts[:2])


def search(query: str, limit: int = 30, gguf_only: bool = True) -> list:
    q = {"search": query.strip(), "sort": "downloads", "direction": "-1", "limit": str(limit)}
    if gguf_only:
        q["filter"] = "gguf"
    data = net.get_json("%s/api/models?%s" % (_endpoint(), urllib.parse.urlencode(q)), _headers())
    return [{"id": m.get("id", ""), "downloads": m.get("downloads", 0), "likes": m.get("likes", 0),
             "gated": bool(m.get("gated")), "updated": (m.get("lastModified") or m.get("createdAt") or "")[:10]}
            for m in data if isinstance(m, dict) and m.get("id")]


def files(repo: str) -> dict:
    repo = normalize_repo(repo)
    url = "%s/api/models/%s/tree/main?recursive=true" % (_endpoint(), repo)
    tree = net.get_json(url, _headers())
    out, other = [], 0
    for f in tree:
        if f.get("type") != "file":
            continue
        path = f.get("path", "")
        if not path.lower().endswith(".gguf"):
            other += 1
            continue
        size = (f.get("lfs") or {}).get("size") or f.get("size") or 0
        out.append({"path": path, "size": size, "quant": models.quant_of(path),
                    "mmproj": os.path.basename(path).lower().startswith("mmproj")})
    out.sort(key=lambda f: (f["mmproj"], f["size"]))
    return {"repo": repo, "files": out, "other_files": other}


def _safe_rel(filename: str) -> Path:
    rel = Path(filename.replace("\\", "/"))
    if rel.is_absolute() or ".." in rel.parts or not rel.name.lower().endswith(".gguf"):
        raise ValueError("Refusing unexpected file name: %s" % filename)
    return rel


def download(repo: str, filename: str, job) -> str:
    """Download one GGUF (and its sibling parts if it is a split model)."""
    repo = normalize_repo(repo)
    rel = _safe_rel(filename)
    listing = {f["path"]: f for f in files(repo)["files"]}
    if filename not in listing:
        raise ValueError("%s has no file named %s" % (repo, filename))
    wanted = [filename]
    m = re.search(r"-\d{5}-of-(\d{5})\.gguf$", filename, re.I)
    if m:
        prefix = filename[: m.start()]
        wanted = sorted(p for p in listing if p.startswith(prefix) and re.search(r"-\d{5}-of-\d{5}\.gguf$", p, re.I))
    dest_dir = config.models_dir() / repo.replace("/", "__")
    first = None
    for i, name in enumerate(wanted, 1):
        dest = dest_dir / _safe_rel(name).name
        first = first or dest
        label = "Downloading %s" % dest.name + (" (%d/%d)" % (i, len(wanted)) if len(wanted) > 1 else "")
        job.phase(label)
        url = "%s/%s/resolve/main/%s" % (_endpoint(), repo, urllib.parse.quote(name))
        net.download(url, dest, job, _headers(), expected_size=listing[name]["size"])
    return str(first or dest_dir / rel.name)
