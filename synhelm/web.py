"""Browser UI backend: a small JSON API on the standard library HTTP server.

The API can read folders and start programs, so it only answers requests that
address it by a local host name and, for anything that changes state, that come
from its own page (JSON body + same-origin check).
"""
from __future__ import annotations

import json
import os
import string
import threading
import urllib.parse
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from . import __version__, config, engine, hf, jobs, models, opencode, ports, qr, server, share, sysinfo, tools

STATIC = Path(__file__).resolve().parent / "static"
_SECRET = ("api_key", "hf_token")


class ApiError(Exception):
    def __init__(self, message, code=400):
        super().__init__(message)
        self.code = code


def _settings_public() -> dict:
    s = config.load()
    for k in _SECRET:
        s[k + "_set"] = bool(s[k])
        s[k] = ""
    return s


def _disk_free() -> int:
    try:
        import shutil
        return shutil.disk_usage(config.models_dir()).free
    except OSError:
        return 0


def api_state(q):
    return {
        "version": __version__, "home": str(config.HOME), "sys": sysinfo.summary(), "disk_free": _disk_free(),
        "settings": _settings_public(), "models": models.scan(), "engine": engine.status(),
        "server": server.status(), "opencode": opencode.status(), "jobs": jobs.all_jobs(),
    }


def api_fs(q):
    """Folder listing for the path picker."""
    raw = (q.get("path") or "").strip()
    if not raw:
        roots = [str(Path.home())]
        if os.name == "nt":
            roots += ["%s:\\" % d for d in string.ascii_uppercase if os.path.exists("%s:\\" % d)]
        else:
            roots.append("/")
        return {"path": "", "parent": "", "dirs": [{"name": r, "path": r} for r in roots], "files": []}
    p = Path(raw).expanduser()
    if not p.is_dir():
        raise ApiError("Not a folder: %s" % p)
    p = p.resolve()
    exts = tuple(x for x in (q.get("ext") or ".gguf").lower().split(",") if x)
    dirs, files = [], []
    try:
        for e in sorted(os.scandir(p), key=lambda e: e.name.lower()):
            if e.name.startswith((".", "$")):
                continue
            try:
                if e.is_dir():
                    dirs.append({"name": e.name, "path": e.path})
                elif e.name.lower().endswith(exts):
                    files.append({"name": e.name, "path": e.path, "size": e.stat().st_size})
            except OSError:
                continue
    except OSError as e:
        raise ApiError("Cannot open %s: %s" % (p, e.strerror or e))
    parent = "" if p.parent == p else str(p.parent)
    return {"path": str(p), "parent": parent, "dirs": dirs, "files": files}


def _job(kind, title, fn):
    return {"job": jobs.start(kind, title, fn).id}


def _need(b, *keys):
    for k in keys:
        if not str(b.get(k, "")).strip():
            raise ApiError("Missing value: %s" % k)
    return [b[k] for k in keys] if len(keys) > 1 else b[keys[0]]


def api_settings(b):
    changes = {k: v for k, v in b.items() if k in config.DEFAULTS}
    for k in _SECRET:           # blank means "keep", the explicit clear flag removes
        if k in changes and not changes[k] and not b.get("clear_" + k):
            del changes[k]
    config.save(changes)
    return {"ok": True}


def api_compute(b):
    """Switch between GPU and CPU mode; fetch the matching engine if it is missing."""
    mode = _need(b, "mode")
    config.save({"compute": mode})
    if engine.satisfies(mode):
        return {"ok": True}
    return _job("engine", "Install %s engine" % mode.upper(), lambda j: engine.ensure(mode, j))


def api_server_start(b):
    model = _need(b, "model")
    opts = {k: b[k] for k in ("compute", "host", "port", "ctx", "gpu_layers", "threads", "extra_args") if k in b}
    config.save(opts)   # validate now so mistakes surface immediately, not inside the job
    return _job("server", "Start server: %s" % model, lambda j: server.start(model, j))


def api_opencode_configure(b):
    return opencode.write(b.get("scope", "global"), b.get("project_dir", ""), b.get("default_model", ""))


GET = {
    "/api/state": api_state,
    "/api/fs": api_fs,
    "/api/hf/search": lambda q: {"results": hf.search(q.get("q", ""), gguf_only=q.get("all") != "1")},
    "/api/hf/files": lambda q: hf.files(q.get("repo", "")),
    "/api/hf/starters": lambda q: {"starters": hf.STARTERS},
    "/api/engine/assets": lambda q: engine.list_assets(),
    "/api/server/logs": lambda q: {"text": server.logs(int(q.get("lines") or 300))},
    "/api/tools": lambda q: tools.status(),
    "/api/share": lambda q: share.public(),
    "/api/ports": lambda q: {"ports": ports.overview()},
    "/api/qr": lambda q: {"svg": qr.svg(q.get("text", ""))},
    "/api/opencode/preview": lambda q: {"json": opencode.preview(q.get("default_model", "")),
                                        "path": str(opencode.global_config_path())},
}

POST = {
    "/api/settings": api_settings,
    "/api/compute": api_compute,
    "/api/jobs/cancel": lambda b: {"ok": bool(jobs.get(int(b.get("id", 0))) and jobs.get(int(b["id"])).cancel() is None)},
    "/api/models/import": lambda b: _job("import", "Import %s" % os.path.basename(str(_need(b, "path")).rstrip("\\/")),
                                         lambda j: models.import_model(b["path"], b.get("mode", "link"), j)),
    "/api/models/export": lambda b: _job("export", "Save %s" % _need(b, "id", "dest")[0],
                                         lambda j: models.export_model(b["id"], b["dest"], j)),
    "/api/models/remove": lambda b: {"message": models.remove(_need(b, "id"), bool(b.get("delete")))},
    "/api/hf/download": lambda b: _job("download", "Download %s" % os.path.basename(_need(b, "repo", "file")[1]),
                                       lambda j: hf.download(b["repo"], b["file"], j)),
    "/api/engine/install": lambda b: _job("engine", "Install engine %s" % (b.get("name") or "(recommended)"),
                                          lambda j: engine.install(b.get("name", ""), j)),
    "/api/engine/install_archive": lambda b: _job("engine", "Install engine from archive",
                                                  lambda j: engine.install_archive(_need(b, "path"), j)),
    "/api/engine/use": lambda b: {"path": engine.use(b.get("path", ""))},
    "/api/engine/remove": lambda b: {"message": engine.remove_build(_need(b, "folder"))},
    "/api/server/start": api_server_start,
    "/api/server/stop": lambda b: {"stopped": server.stop()},
    "/api/server/test": lambda b: server.test_chat(),
    "/api/tools/install": lambda b: _job("tool", "Install %s" % _need(b, "id"), lambda j: tools.install(b["id"], j)),
    "/api/tools/install_archive": lambda b: _job("tool", "Install %s from file" % _need(b, "id", "path")[0],
                                                 lambda j: tools.install_archive(b["id"], b["path"], j)),
    "/api/tools/uninstall": lambda b: {"message": tools.uninstall(_need(b, "id"))},
    "/api/tools/benchmark": lambda b: _job("benchmark", "Benchmark %s" % _need(b, "model"),
                                           lambda j: tools.benchmark(b["model"], j)),
    "/api/tools/quantize": lambda b: _job("quantize", "Quantize %s to %s" % tuple(_need(b, "model", "type")),
                                          lambda j: tools.quantize(b["model"], b["type"], j)),
    "/api/share/settings": lambda b: bool(share.save(b)) and {"ok": True},
    "/api/share/start": lambda b: share.start(),
    "/api/share/stop": lambda b: {"stopped": share.stop()},
    "/api/share/user": lambda b: {"name": share.set_user(_need(b, "name"), b.get("password", ""), b.get("enabled"))},
    "/api/share/user/remove": lambda b: share.remove_user(_need(b, "name")) or {"ok": True},
    "/api/opencode/configure": api_opencode_configure,
    "/api/opencode/launch": lambda b: {"message": opencode.launch(b.get("project_dir", ""), bool(b.get("admin")))},
    "/api/ports/free": lambda b: {"message": ports.free(int(_need(b, "port")))},
}


class Handler(BaseHTTPRequestHandler):
    server_version = "synhelm/" + __version__
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):
        pass

    def _send(self, code, body: bytes, ctype="application/json"):
        self.send_response(code)
        self.send_header("Content-Type", ctype + ("; charset=utf-8" if "json" in ctype or "text" in ctype else ""))
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        self.wfile.write(body)

    def _json(self, data, code=200):
        self._send(code, json.dumps(data).encode())

    def _host_ok(self) -> bool:
        host = (self.headers.get("Host") or "").lower()
        name = host.rsplit(":", 1)[0] if not host.endswith("]") else host
        return name in self.server.allowed_hosts

    def _origin_ok(self) -> bool:
        origin = self.headers.get("Origin")
        if not origin:
            return self.headers.get("Sec-Fetch-Site") in (None, "same-origin", "none")
        return urllib.parse.urlsplit(origin).netloc.lower() == (self.headers.get("Host") or "").lower()

    def _dispatch(self, fn, arg):
        try:
            self._json(fn(arg))
        except ApiError as e:
            self._json({"error": str(e)}, e.code)
        except (ValueError, RuntimeError, OSError) as e:
            self._json({"error": str(e) or e.__class__.__name__}, 400)
        except Exception as e:  # unexpected: report, keep serving
            import traceback
            traceback.print_exc()
            self._json({"error": "Internal error: %s" % e}, 500)

    def do_GET(self):
        if not self._host_ok():
            return self._json({"error": "forbidden host"}, 403)
        url = urllib.parse.urlsplit(self.path)
        if url.path in ("/", "/index.html"):
            return self._send(200, (STATIC / "index.html").read_bytes(), "text/html")
        fn = GET.get(url.path)
        if not fn:
            return self._json({"error": "not found"}, 404)
        if not self._origin_ok():
            return self._json({"error": "forbidden origin"}, 403)
        q = {k: v[-1] for k, v in urllib.parse.parse_qs(url.query).items()}
        self._dispatch(fn, q)

    def do_POST(self):
        try:
            n = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            n = -1
        if n < 0 or n > 1 << 20:
            self.close_connection = True
            return self._json({"error": "bad request"}, 400)
        raw = self.rfile.read(n) if n else b""   # always drain the body so the connection stays in sync
        if not self._host_ok() or not self._origin_ok():
            return self._json({"error": "forbidden"}, 403)
        if "application/json" not in (self.headers.get("Content-Type") or ""):
            return self._json({"error": "JSON body required"}, 415)
        fn = POST.get(urllib.parse.urlsplit(self.path).path)
        if not fn:
            return self._json({"error": "not found"}, 404)
        try:
            body = json.loads(raw.decode("utf-8") or "{}") if n else {}
            if not isinstance(body, dict):
                raise ValueError
        except ValueError:
            return self._json({"error": "invalid JSON"}, 400)
        self._dispatch(fn, body)


def serve(host: str = "127.0.0.1", port: int = 0, open_browser: bool = True) -> int:
    config.ensure_dirs()
    port = port or config.load()["ui_port"]
    httpd = None
    for candidate in [port] + list(range(port + 1, port + 20)):
        try:
            httpd = ThreadingHTTPServer((host, candidate), Handler)
            break
        except OSError:
            continue
    if httpd is None:
        print("Could not open a port near %d for the UI." % port)
        return 1
    httpd.daemon_threads = True
    httpd.allowed_hosts = {"localhost", "127.0.0.1", "[::1]", host.lower()}
    shown = "127.0.0.1" if host in ("0.0.0.0", "") else host
    url = "http://%s:%d/" % (shown, httpd.server_address[1])
    print("S Y N H E L M  %s  -  Synchronize. Control. Orchestrate." % __version__)
    print("by Dr. Michael B.Khani, Ing.")
    print("  UI:    %s" % url)
    print("  Data:  %s" % config.HOME)
    if host not in ("127.0.0.1", "localhost"):
        print("  WARNING: listening on %s - anyone who can reach this port can control the panel." % host)
    print("Press Ctrl+C to quit the panel (a running model server keeps running).")
    if open_browser:
        threading.Timer(0.6, lambda: webbrowser.open(url)).start()
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        print("\nBye.")
    finally:
        httpd.server_close()
    return 0
