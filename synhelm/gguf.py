"""Minimal GGUF header reader: just enough metadata to describe a model."""
from __future__ import annotations

import struct

_FIXED = {0: 1, 1: 1, 2: 2, 3: 2, 4: 4, 5: 4, 6: 4, 7: 1, 10: 8, 11: 8, 12: 8}
_FMT = {0: "<B", 1: "<b", 2: "<H", 3: "<h", 4: "<I", 5: "<i", 6: "<f", 7: "<?", 10: "<Q", 11: "<q", 12: "<d"}
_STRING, _ARRAY = 8, 9
_MAX_KEEP = 1 << 20   # strings longer than this are skipped, not kept
_MAX_KV = 4096


class GGUFError(ValueError):
    pass


def _read(f, n: int) -> bytes:
    b = f.read(n)
    if len(b) != n:
        raise GGUFError("truncated file")
    return b


def _u64(f) -> int:
    return struct.unpack("<Q", _read(f, 8))[0]


def _string(f, keep: bool = True):
    n = _u64(f)
    if n > (1 << 32):
        raise GGUFError("corrupt string length")
    if keep and n <= _MAX_KEEP:
        return _read(f, n).decode("utf-8", "replace")
    f.seek(n, 1)
    return None


def _value(f, t: int, keep: bool):
    if t in _FIXED:
        b = _read(f, _FIXED[t])
        return struct.unpack(_FMT[t], b)[0] if keep else None
    if t == _STRING:
        return _string(f, keep)
    if t == _ARRAY:
        (et,) = struct.unpack("<I", _read(f, 4))
        n = _u64(f)
        if et in _FIXED:
            f.seek(n * _FIXED[et], 1)
        elif et == _STRING:
            for _ in range(n):
                f.seek(_u64(f), 1)
        else:
            for _ in range(n):
                _value(f, et, False)
        return None
    raise GGUFError("unknown value type %d" % t)


def read_metadata(path) -> dict:
    """Return a small description dict. Raises GGUFError/OSError on bad files."""
    with open(path, "rb", buffering=1 << 20) as f:
        if _read(f, 4) != b"GGUF":
            raise GGUFError("not a GGUF file")
        (version,) = struct.unpack("<I", _read(f, 4))
        if version < 2:
            raise GGUFError("unsupported GGUF version %d" % version)
        _u64(f)  # tensor count
        n_kv = _u64(f)
        if n_kv > _MAX_KV:
            raise GGUFError("corrupt header")
        kv = {}
        for _ in range(n_kv):
            key = _string(f) or ""
            (t,) = struct.unpack("<I", _read(f, 4))
            keep = key.startswith("general.") or key.endswith(".context_length") or key == "tokenizer.chat_template"
            v = _value(f, t, keep)
            if keep and v is not None:
                kv[key] = v
    arch = kv.get("general.architecture", "")
    tmpl = kv.get("tokenizer.chat_template") or ""
    return {
        "arch": arch,
        "name": kv.get("general.name", ""),
        "size_label": kv.get("general.size_label", ""),
        "context_length": int(kv.get(arch + ".context_length", 0) or 0),
        "has_chat_template": bool(tmpl),
        "tools": "tool" in tmpl,
    }
