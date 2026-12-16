"""Network sharing: a small gateway that lets other devices on the local network
chat with the running model, and nothing else.

The control panel and llama-server keep listening on this computer only. The
gateway is a separate detached process (so it survives closing the panel) that
asks visitors to sign in, then passes llama-server's own chat page through to
them along with the few API calls that page needs to converse, applying the
limits configured here. Everything else llama-server offers is refused. Users, limits and the port live in data/share.json
and are picked up by a running gateway without a restart (port and bind address
excepted).

Traffic is plain HTTP: fine on a home or office network you trust, not something
to expose to the internet.
"""
from __future__ import annotations

import collections
import hashlib
import hmac
import http.client
import ipaddress
import json
import os
import re
import secrets
import socket
import subprocess
import sys
import threading
import time
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from . import config, server, sysinfo

SHARE_FILE = config.HOME / "share.json"
USAGE_FILE = config.HOME / "share_usage.json"
STATE_FILE = config.HOME / "share_state.json"
SESSIONS_FILE = config.HOME / "share_sessions.json"
LOG_FILE = config.LOG_DIR / "share.log"
LOGIN_PAGE = Path(__file__).resolve().parent / "static" / "login.html"

DEFAULTS = {
    "port": 8090,
    "bind": "0.0.0.0",          # 0.0.0.0 = every network interface, or one specific local address
    "title": "SYNHELM chat",
    "require_login": True,      # False = anyone on the network can chat as a guest
    "lan_only": True,           # refuse clients whose address is not a private/local one
    "max_tokens": 0,            # longest reply in tokens; 0 = no limit, the model stops when it is done
    "max_input_chars": 24000,   # longest conversation a client may send
    "per_minute": 10,           # messages per user per minute (0 = unlimited)
    "per_day": 0,               # messages per user per day (0 = unlimited)
    "max_concurrent": 2,        # replies being generated at once, all users together
    "session_hours": 12,        # how long a login lasts
    "system_prompt": "",        # optional instructions placed before every conversation
    "users": {},                # name -> {salt, hash, enabled, created}
}
_INT_LIMITS = {"port": (1, 65535), "max_tokens": (0, 1000000), "max_input_chars": (200, 2000000),
               "per_minute": (0, 100000), "per_day": (0, 10000000), "max_concurrent": (1, 64),
               "session_hours": (1, 24 * 90)}
_NAME = re.compile(r"[A-Za-z0-9_.\-]{1,32}")
_PBKDF2_ROUNDS = 200_000
_lock = threading.RLock()


# ---- settings and users ----------------------------------------------------

def load() -> dict:
    with _lock:
        s = dict(DEFAULTS)
        stored = config.read_json(SHARE_FILE, {})
        if isinstance(stored, dict):
            s.update({k: v for k, v in stored.items() if k in DEFAULTS})
        if not isinstance(s["users"], dict):
            s["users"] = {}
        return s


def save(changes: dict) -> dict:
    with _lock:
        s = load()
        for k, v in changes.items():
            if k not in DEFAULTS or k == "users":
                continue
            if k in _INT_LIMITS:
                v = int(v)
                lo, hi = _INT_LIMITS[k]
                if not lo <= v <= hi:
                    raise ValueError("%s must be between %d and %d" % (k.replace("_", " "), lo, hi))
            elif isinstance(DEFAULTS[k], bool):
                v = v if isinstance(v, bool) else str(v).strip().lower() in ("1", "true", "yes", "on")
            else:
                v = str(v).strip()
            s[k] = v
        if s["bind"] != "0.0.0.0":
            try:
                ipaddress.IPv4Address(s["bind"])
            except ValueError:
                raise ValueError("The listen address must be 0.0.0.0 or one of this computer's IPv4 addresses.")
        s["title"] = s["title"][:60] or DEFAULTS["title"]
        s["system_prompt"] = s["system_prompt"][:8000]
        config.write_json(SHARE_FILE, s)
        return s


def _hash(password: str, salt: str) -> str:
    return hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), bytes.fromhex(salt), _PBKDF2_ROUNDS).hex()


def set_user(name: str, password: str = "", enabled=None) -> str:
    """Create a user, or change an existing user's password and/or enabled flag."""
    name = name.strip()
    if not _NAME.fullmatch(name):
        raise ValueError("User names use 1-32 letters, digits, dot, dash or underscore.")
    with _lock:
        s = load()
        key = next((k for k in s["users"] if k.lower() == name.lower()), None)
        if key is None:
            if not password:
                raise ValueError("A password is required for a new user.")
            key, s["users"][name] = name, {"enabled": True, "created": int(time.time())}
        u = s["users"][key]
        if password:
            if len(password) < 6:
                raise ValueError("Passwords need at least 6 characters.")
            u["salt"] = secrets.token_hex(16)
            u["hash"] = _hash(password, u["salt"])
        if enabled is not None:
            u["enabled"] = bool(enabled)
        config.write_json(SHARE_FILE, s)
        return key


def remove_user(name: str) -> None:
    with _lock:
        s = load()
        key = next((k for k in s["users"] if k.lower() == name.strip().lower()), None)
        if key is None:
            raise ValueError("No user named %s" % name)
        del s["users"][key]
        config.write_json(SHARE_FILE, s)


def verify(cfg: dict, name: str, password: str) -> str:
    """Return the canonical user name if the credentials are right, else ''."""
    key = next((k for k in cfg["users"] if k.lower() == str(name).strip().lower()), None)
    u = cfg["users"].get(key) if key else None
    salt = (u or {}).get("salt") or "00" * 16
    digest = _hash(str(password), salt)            # always hash: no timing hint about which names exist
    if u and u.get("enabled", True) and hmac.compare_digest(digest, u.get("hash", "")):
        return key
    return ""


def addresses() -> list:
    """This computer's IPv4 addresses on local networks."""
    found = []
    if sysinfo.psutil:
        try:
            for addrs in sysinfo.psutil.net_if_addrs().values():
                for a in addrs:
                    if a.family == socket.AF_INET:
                        found.append(a.address)
        except Exception:
            pass
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.connect(("10.255.255.255", 1))       # no packet is sent; this only picks the outgoing interface
            found.insert(0, s.getsockname()[0])
    except OSError:
        pass
    out = []
    for ip in found:
        try:
            a = ipaddress.IPv4Address(ip)
        except ValueError:
            continue
        if a.is_private and not a.is_loopback and not a.is_link_local and ip not in out:
            out.append(ip)
    return out


def usage_today() -> dict:
    data = config.read_json(USAGE_FILE, {})
    return data.get("users", {}) if data.get("date") == time.strftime("%Y-%m-%d") else {}


def public() -> dict:
    """Everything the panel shows; never includes password hashes."""
    s = load()
    use = usage_today()
    users = [{"name": n, "enabled": u.get("enabled", True), "created": u.get("created", 0),
              "requests": use.get(n, {}).get("requests", 0), "tokens": use.get(n, {}).get("tokens", 0)}
             for n, u in sorted(s["users"].items(), key=lambda x: x[0].lower())]
    guests = {n: v for n, v in use.items() if n.startswith("guest@")}
    settings = {k: v for k, v in s.items() if k != "users"}
    return {"settings": settings, "users": users, "guests": guests, "addresses": addresses(), "status": status()}


# ---- process control (called from the panel and the CLI) --------------------

def _ping(port: int) -> bool:
    try:
        with urllib.request.urlopen("http://127.0.0.1:%d/__synhelm/ping" % port, timeout=2) as r:
            return r.status == 200
    except Exception:
        return False


def status() -> dict:
    st = config.read_json(STATE_FILE, {})
    pid = int(st.get("pid") or 0)
    cfg = load()
    port = int(st.get("port") or cfg["port"])
    running = bool(pid) and sysinfo.pid_alive(pid) and _ping(port)
    bind = st.get("bind") or cfg["bind"]
    hosts = addresses() if bind == "0.0.0.0" else [bind]
    out = {"running": running, "port": port if running else cfg["port"], "bind": bind,
           "urls": ["http://%s:%d/" % (h, port if running else cfg["port"]) for h in hosts],
           "users": len(cfg["users"]), "require_login": cfg["require_login"]}
    if running:
        out["pid"] = pid
        out["started"] = st.get("started")
    return out


def start() -> dict:
    if status()["running"]:
        raise RuntimeError("Network sharing is already running.")
    cfg = load()
    if cfg["require_login"] and not any(u.get("enabled", True) for u in cfg["users"].values()):
        raise RuntimeError("Add at least one user first (or turn off 'require login'), "
                           "otherwise nobody could sign in.")
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        try:
            s.bind((cfg["bind"], cfg["port"]))
        except OSError:
            from . import ports
            who = ports.describe(cfg["port"])
            if who:
                raise RuntimeError("Port %d is in use by %s. Close it from the Ports list (Server page) or with "
                                   "`ports free %d`, or choose a different port." % (cfg["port"], who, cfg["port"]))
            raise RuntimeError("Cannot listen on %s port %d: the address is not on this computer, or the port "
                               "is reserved." % (cfg["bind"], cfg["port"]))
    config.ensure_dirs()
    kwargs = {}
    if os.name == "nt":
        kwargs["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP | sysinfo.NO_WINDOW
    else:
        kwargs["start_new_session"] = True
    env = dict(os.environ, SYNHELM_HOME=str(config.HOME), PYTHONUNBUFFERED="1")
    with open(LOG_FILE, "ab") as log:
        p = subprocess.Popen([sys.executable, str(config.APP_DIR / "run.py"), "share", "serve"],
                             stdout=log, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL,
                             cwd=str(config.APP_DIR), env=env, **kwargs)
    config.write_json(STATE_FILE, {"pid": p.pid, "port": cfg["port"], "bind": cfg["bind"], "started": time.time()})
    end = time.time() + 15
    while time.time() < end:
        if _ping(cfg["port"]):
            return status()
        if p.poll() is not None:
            break
        time.sleep(0.3)
    stop()
    raise RuntimeError("The sharing gateway did not start. See %s" % LOG_FILE)


def stop() -> bool:
    st = config.read_json(STATE_FILE, {})
    pid = int(st.get("pid") or 0)
    was = bool(pid) and sysinfo.pid_alive(pid)
    if was:
        name = sysinfo.pid_name(pid)
        if not name or "python" in name or "synhelm" in name:   # guard against a recycled pid
            sysinfo.kill_tree(pid)
    if pid:
        config.write_json(STATE_FILE, {})
    return was


# ---- the gateway itself (runs in its own process: `share serve`) -------------

class _Sessions:
    """Sign-ins, kept on disk so visitors stay signed in when the gateway restarts.

    Only a SHA-256 of each session token is stored, so the file cannot be used to
    sign in. Each entry also remembers which password it was made with: changing a
    user's password ends that user's existing sessions."""

    def __init__(self):
        self.lock = threading.Lock()
        self.data = {}
        raw = config.read_json(SESSIONS_FILE, {})
        now = time.time()
        for k, v in (raw.items() if isinstance(raw, dict) else ()):
            if isinstance(v, list) and len(v) == 3 and isinstance(v[1], (int, float)) and v[1] > now:
                self.data[k] = (str(v[0]), float(v[1]), str(v[2]))

    @staticmethod
    def _key(token: str) -> str:
        return hashlib.sha256(token.encode()).hexdigest()

    def _save(self) -> None:
        now = time.time()
        self.data = {k: v for k, v in self.data.items() if v[1] > now}
        try:
            config.write_json(SESSIONS_FILE, {k: list(v) for k, v in self.data.items()})
        except OSError:
            pass

    def get(self, token: str):
        return self.data.get(self._key(token))

    def add(self, token: str, user: str, expires: float, stamp: str) -> None:
        with self.lock:
            self.data[self._key(token)] = (user, expires, stamp)
            self._save()

    def drop(self, token: str) -> None:
        with self.lock:
            if self.data.pop(self._key(token), None) is not None:
                self._save()


def _stamp(user_record: dict) -> str:
    return str(user_record.get("hash", ""))[:16]


class _Gateway:
    def __init__(self):
        self.sessions = _Sessions()
        self.fails = {}                          # ip -> [count, window start]
        self.recent = collections.defaultdict(collections.deque)   # user -> request times
        self.active = 0
        self.lock = threading.Lock()
        self._cfg, self._mtime = load(), 0.0

    def cfg(self) -> dict:
        try:
            m = SHARE_FILE.stat().st_mtime
        except OSError:
            m = 0.0
        if m != self._mtime:
            self._cfg, self._mtime = load(), m
        return self._cfg

    def record(self, user: str, tokens: int, request: bool) -> None:
        with self.lock:
            today = time.strftime("%Y-%m-%d")
            data = config.read_json(USAGE_FILE, {})
            if data.get("date") != today:
                data = {"date": today, "users": {}}
            u = data["users"].setdefault(user, {"requests": 0, "tokens": 0})
            u["requests"] += 1 if request else 0
            u["tokens"] += tokens
            try:
                config.write_json(USAGE_FILE, data)
            except OSError:
                pass

    def allow(self, user: str, cfg: dict) -> str:
        """'' if the user may send a message now, else the reason."""
        now = time.time()
        with self.lock:
            q = self.recent[user]
            while q and now - q[0] > 60:
                q.popleft()
            if cfg["per_minute"] and len(q) >= cfg["per_minute"]:
                return "You are sending messages too quickly. Wait a moment and try again."
            if cfg["per_day"] and usage_today().get(user, {}).get("requests", 0) >= cfg["per_day"]:
                return "You have reached today's message limit."
            if self.active >= cfg["max_concurrent"]:
                return "The model is busy with other requests. Try again in a moment."
            q.append(now)
            self.active += 1
        return ""

    def release(self) -> None:
        with self.lock:
            self.active = max(0, self.active - 1)


# What a signed-in visitor may reach on llama-server. Its chat page also knows how to
# run host commands (/tools), fetch arbitrary URLs (/cors-proxy), load and unload
# models and read other people's slots; none of that is passed through.
_STATIC = re.compile(r"/(_app/[A-Za-z0-9_.\-/]+|[A-Za-z0-9_.\-]+\.(?:png|ico|svg|webmanifest|json|js|css|txt|woff2?))")
_GET_JSON = {"/props", "/models", "/v1/models"}                 # passed through with host paths removed
_GET_PLAIN = {"/health", "/v1/health", "/v1/stream"}
_POST_CHAT = {"/v1/chat/completions", "/chat/completions"}
_POST_PLAIN = {"/v1/chat/completions/control", "/v1/streams/lookup", "/tokenize"}
_MAX_BODY = 32 << 20                                            # room for attached images and files
_HOST_PATH = re.compile(r"^(?:[A-Za-z]:[\\/]|/|\\\\).*[\\/]([^\\/]+)$")
_BADGE = ('<div style="position:fixed;left:50%%;top:0;transform:translateX(-50%%);z-index:2147483000;'
          'font:11px ui-monospace,Consolas,monospace;padding:1px 10px;border-radius:0 0 4px 4px;'
          'background:rgba(127,127,127,.18);color:inherit;opacity:.75">%s</div>')


def _scrub(value):
    """Replace absolute file paths (the host's folder layout) with bare file names."""
    if isinstance(value, dict):
        return {k: _scrub(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_scrub(v) for v in value]
    if isinstance(value, str) and len(value) < 1024:
        m = _HOST_PATH.match(value)
        if m and "\n" not in value:
            return m.group(1)
    return value


def _text_chars(messages) -> int:
    n = 0
    for m in messages:
        c = m.get("content") if isinstance(m, dict) else None
        if isinstance(c, str):
            n += len(c)
        elif isinstance(c, list):
            n += sum(len(p.get("text") or "") for p in c if isinstance(p, dict) and isinstance(p.get("text"), str))
    return n


class _Handler(BaseHTTPRequestHandler):
    server_version = "synhelm-share"
    protocol_version = "HTTP/1.1"
    gw: _Gateway = None  # set by serve()

    def log_message(self, fmt, *args):
        pass

    def _log(self, text: str) -> None:
        print("%s %s %s" % (time.strftime("%Y-%m-%d %H:%M:%S"), self.client_address[0], text), flush=True)

    def _send(self, code: int, body: bytes, ctype: str, extra=()) -> None:
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Referrer-Policy", "no-referrer")
        for k, v in extra:
            self.send_header(k, v)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def _json(self, data, code=200, extra=()) -> None:
        self._send(code, json.dumps(data).encode(), "application/json; charset=utf-8", extra)

    def _error(self, code: int, message: str) -> None:
        """An error in the shape llama-server uses, so its chat page shows the message."""
        self._json({"error": {"code": code, "message": message, "type": "synhelm_share"}}, code)

    def _client_ok(self, cfg) -> bool:
        if not cfg["lan_only"]:
            return True
        try:
            a = ipaddress.ip_address(self.client_address[0])
        except ValueError:
            return False
        return a.is_private or a.is_loopback or a.is_link_local

    def _user(self, cfg) -> str:
        cookie = self.headers.get("Cookie") or ""
        m = re.search(r"(?:^|;\s*)synhelm_session=([A-Za-z0-9_\-]{20,})", cookie)
        if m:
            sess = self.gw.sessions.get(m.group(1))
            if sess and sess[1] > time.time():
                u = cfg["users"].get(sess[0])
                if u and u.get("enabled", True) and _stamp(u) == sess[2]:
                    return sess[0]
            if sess:
                self.gw.sessions.drop(m.group(1))
        if not cfg["require_login"]:
            return "guest@" + self.client_address[0]
        return ""

    def _same_origin(self) -> bool:
        origin = self.headers.get("Origin")
        if origin is None:
            return self.headers.get("Sec-Fetch-Site") in (None, "same-origin", "none")
        return origin.split("://", 1)[-1].lower() == (self.headers.get("Host") or "").lower()

    def _clear_cookie(self):
        return ("Set-Cookie", "synhelm_session=; Path=/; Max-Age=0; HttpOnly; SameSite=Strict")

    # ---- routing ----

    def do_HEAD(self):
        self.do_GET()

    def do_GET(self):
        cfg = self.gw.cfg()
        if not self._client_ok(cfg):
            return self._error(403, "This service is only available on the local network.")
        path, _, query = self.path.partition("?")
        if path == "/__synhelm/ping":
            return self._json({"ok": True})
        if path == "/__synhelm/logout":
            m = re.search(r"synhelm_session=([A-Za-z0-9_\-]+)", self.headers.get("Cookie") or "")
            if m:
                self.gw.sessions.drop(m.group(1))
            self.send_response(303)
            self.send_header("Location", "/")
            self.send_header(*self._clear_cookie())
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        user = self._user(cfg)
        if not user:
            if "text/html" in (self.headers.get("Accept") or ""):
                page = LOGIN_PAGE.read_bytes().replace(b"{{TITLE}}", _html(cfg["title"]).encode())
                return self._send(200, page, "text/html; charset=utf-8",
                                  [("Content-Security-Policy", "default-src 'self' 'unsafe-inline'; frame-ancestors 'none'")])
            return self._error(401, "Please sign in again (reload the page).")
        if path in ("/", "/index.html"):
            return self._index(cfg, user)
        if path in _GET_JSON:
            return self._proxy_json(path, query)
        if path in _GET_PLAIN or path.startswith("/v1/stream/") or _STATIC.fullmatch(path):
            return self._proxy("GET", path, query, None)
        self._error(404, "Not available over network sharing.")

    def do_POST(self):
        cfg = self.gw.cfg()
        try:
            n = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            n = -1
        if n < 0 or n > _MAX_BODY:
            self.close_connection = True
            return self._error(413, "Request too large.")
        raw = self.rfile.read(n) if n else b""
        if not self._client_ok(cfg):
            return self._error(403, "This service is only available on the local network.")
        if not self._same_origin():
            return self._error(403, "forbidden")
        path, _, query = self.path.partition("?")
        if path == "/__synhelm/login":
            return self._login(cfg, raw)
        user = self._user(cfg)
        if not user:
            return self._error(401, "Please sign in again (reload the page).")
        if path in _POST_CHAT:
            return self._chat(cfg, user, path, raw)
        if path in _POST_PLAIN:
            return self._proxy("POST", path, query, raw)
        self._error(404, "Not available over network sharing.")

    def do_PUT(self):
        self.close_connection = True      # any body is left unread, so do not reuse this connection
        self._error(404, "Not available over network sharing.")

    do_DELETE = do_PATCH = do_OPTIONS = do_PUT

    # ---- sign-in ----

    def _login(self, cfg, raw):
        try:
            body = json.loads(raw.decode("utf-8") or "{}")
            if not isinstance(body, dict):
                raise ValueError
        except ValueError:
            return self._error(400, "invalid request")
        ip, now = self.client_address[0], time.time()
        f = self.gw.fails.get(ip)
        if f and now - f[1] > 300:
            f = None
            self.gw.fails.pop(ip, None)
        if f and f[0] >= 5:
            return self._error(429, "Too many failed attempts. Try again in a few minutes.")
        user = verify(cfg, body.get("user", ""), body.get("password", ""))
        if not user:
            self.gw.fails[ip] = [(f[0] if f else 0) + 1, f[1] if f else now]
            self._log("login failed for %r" % str(body.get("user", ""))[:40])
            return self._error(401, "Wrong user name or password.")
        self.gw.fails.pop(ip, None)
        token = secrets.token_urlsafe(32)
        life = cfg["session_hours"] * 3600
        self.gw.sessions.add(token, user, now + life, _stamp(cfg["users"][user]))
        self._log("login %s" % user)
        self._json({"user": user}, extra=[
            ("Set-Cookie", "synhelm_session=%s; Path=/; Max-Age=%d; HttpOnly; SameSite=Strict" % (token, life))])

    # ---- pass-through to llama-server ----

    def _upstream(self, method, path, query, body, accept_encoding="identity", ctype=None):
        """Open a request to llama-server. Returns (connection, response) or sends an error and returns None."""
        st = server.status()
        if st["state"] != "ready":
            if method == "GET" and "text/html" in (self.headers.get("Accept") or ""):
                # A person opening the page: a readable notice that retries by itself.
                page = ("<!doctype html><meta charset=utf-8><meta name=viewport content='width=device-width,"
                        "initial-scale=1'><meta http-equiv=refresh content=5><title>Model not running</title>"
                        "<body style='background:#0d0d0d;color:#cfcfcf;font:16px ui-monospace,Consolas,monospace;"
                        "padding:12vh 8vw'><p style='color:#fff;letter-spacing:.2em'>MODEL NOT RUNNING</p>"
                        "<p>The model is not running right now. Ask the host to start it.</p>"
                        "<p style='color:#777'>This page checks again every few seconds.</p>"
                        "<p><a style='color:#5fd75f' href='/__synhelm/logout'>sign out</a></p>")
                self._send(503, page.encode(), "text/html; charset=utf-8")
                return None
            self._error(503, "The model is not running right now. Ask the host to start it.")
            return None
        headers = {"Accept": self.headers.get("Accept") or "*/*", "Accept-Encoding": accept_encoding}
        if body is not None:
            headers["Content-Type"] = ctype or self.headers.get("Content-Type") or "application/json"
        key = config.load()["api_key"]
        if key:
            headers["Authorization"] = "Bearer " + key
        conn = http.client.HTTPConnection(server.client_host(st["host"]), int(st["port"]), timeout=900)
        try:
            conn.request(method, path + ("?" + query if query else ""), body, headers)
            return conn, conn.getresponse()
        except OSError:
            conn.close()
            self._error(502, "The model server is not answering.")
            return None

    def _relay(self, r, on_line=None) -> None:
        """Copy an upstream response to the client, streaming."""
        self.send_response(r.status)
        for h in ("Content-Type", "Content-Encoding", "Cache-Control", "ETag", "Last-Modified"):
            if r.getheader(h):
                self.send_header(h, r.getheader(h))
        self.send_header("X-Content-Type-Options", "nosniff")
        length = r.getheader("Content-Length")
        sse = "event-stream" in (r.getheader("Content-Type") or "")
        if length is not None and not sse:
            self.send_header("Content-Length", length)
        else:
            self.send_header("Connection", "close")
            self.send_header("X-Accel-Buffering", "no")
            self.close_connection = True
        self.end_headers()
        if self.command == "HEAD":
            return
        while True:
            chunk = r.readline() if sse else r.read1(65536)
            if not chunk:
                break
            if on_line:
                on_line(chunk)
            self.wfile.write(chunk)
            if sse:
                self.wfile.flush()

    def _proxy(self, method, path, query, body) -> None:
        up = self._upstream(method, path, query, body, self.headers.get("Accept-Encoding") or "identity")
        if not up:
            return
        conn, r = up
        try:
            self._relay(r)
        except (ConnectionError, OSError):
            self.close_connection = True
        finally:
            conn.close()

    def _proxy_json(self, path, query) -> None:
        up = self._upstream("GET", path, query, None)
        if not up:
            return
        conn, r = up
        try:
            raw = r.read()
            try:
                raw = json.dumps(_scrub(json.loads(raw.decode("utf-8")))).encode()
            except ValueError:
                pass
            self._send(r.status, raw, r.getheader("Content-Type") or "application/json; charset=utf-8")
        finally:
            conn.close()

    def _index(self, cfg, user) -> None:
        """The chat page itself, with a small 'signed in as / sign out' tab added."""
        import gzip
        up = self._upstream("GET", "/", "", None, "gzip")
        if not up:
            return
        conn, r = up
        try:
            raw = r.read()
            if r.getheader("Content-Encoding") == "gzip":
                raw = gzip.decompress(raw)
            if user.startswith("guest@"):
                label = "guest"
            else:
                label = '%s &middot; <a href="/__synhelm/logout" style="color:inherit">sign out</a>' % _html(user)
            badge = (_BADGE % label).encode()
            i = raw.rfind(b"</body>")
            page = raw[:i] + badge + raw[i:] if i >= 0 else raw + badge
            extra = []
            if "gzip" in (self.headers.get("Accept-Encoding") or ""):
                page, extra = gzip.compress(page, 5), [("Content-Encoding", "gzip")]
            self._send(r.status, page, r.getheader("Content-Type") or "text/html; charset=utf-8", extra)
        finally:
            conn.close()

    def _chat(self, cfg, user, path, raw) -> None:
        try:
            body = json.loads(raw.decode("utf-8"))
            msgs = body["messages"]
            if not isinstance(body, dict) or not isinstance(msgs, list) or not msgs:
                raise ValueError
        except (ValueError, KeyError, TypeError):
            return self._error(400, "invalid request")
        if _text_chars(msgs) > cfg["max_input_chars"]:
            return self._error(413, "This conversation is longer than the host allows. Start a new chat.")
        if server.status()["state"] != "ready":
            return self._error(503, "The model is not running right now. Ask the host to start it.")
        reason = self.gw.allow(user, cfg)
        if reason:
            return self._error(429, reason)
        tokens = [0]
        conn = None
        try:
            self.gw.record(user, 0, True)
            cap = cfg["max_tokens"]
            for k in ("max_tokens", "max_completion_tokens", "n_predict") if cap > 0 else ():
                v = body.get(k)
                if k == "max_tokens" or v is not None:
                    body[k] = min(v, cap) if isinstance(v, int) and not isinstance(v, bool) and v > 0 else cap
            if cfg["system_prompt"]:
                body["messages"] = [{"role": "system", "content": cfg["system_prompt"]}] + msgs
            if body.get("stream"):
                opts = body.get("stream_options") if isinstance(body.get("stream_options"), dict) else {}
                body["stream_options"] = dict(opts, include_usage=True)
            up = self._upstream("POST", path, "", json.dumps(body).encode(), ctype="application/json")
            if not up:
                return
            conn, r = up

            def watch(chunk: bytes) -> None:
                if b'"usage"' in chunk or b'"predicted_n"' in chunk:
                    m = re.search(rb'"completion_tokens"\s*:\s*(\d+)', chunk) or re.search(rb'"predicted_n"\s*:\s*(\d+)', chunk)
                    if m:
                        tokens[0] = max(tokens[0], int(m.group(1)))

            self._relay(r, watch)
        except (ConnectionError, OSError):
            self.close_connection = True            # the visitor left: closing upstream cancels generation
        finally:
            if conn:
                conn.close()
            self.gw.release()
            self.gw.record(user, tokens[0], False)
            self._log("chat %s %d tokens" % (user, tokens[0]))


def _html(text: str) -> str:
    return str(text).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;").replace('"', "&quot;")

def serve() -> int:
    """Run the gateway in the foreground (the detached process started by start())."""
    cfg = load()
    _Handler.gw = _Gateway()
    try:
        httpd = ThreadingHTTPServer((cfg["bind"], cfg["port"]), _Handler)
    except OSError as e:
        print("Cannot listen on %s:%d: %s" % (cfg["bind"], cfg["port"], e), flush=True)
        return 1
    httpd.daemon_threads = True
    print("%s sharing started on %s:%d (login %s)" % (time.strftime("%Y-%m-%d %H:%M:%S"), cfg["bind"], cfg["port"],
                                                      "required" if cfg["require_login"] else "not required"), flush=True)
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        httpd.server_close()
    return 0
