"""Start, stop and inspect the llama-server process that opencode talks to.

The server is spawned detached and tracked through data/server.json, so the
browser UI and the CLI see (and can stop) the same server, and it keeps running
when the panel is closed.
"""
from __future__ import annotations

import os
import shlex
import socket
import subprocess
import time
import urllib.error
import urllib.request
from pathlib import Path

from . import config, engine, models, net, sysinfo

LOG_FILE = config.LOG_DIR / "llama-server.log"
_procs: dict = {}  # pid -> Popen, for servers started by this process (lets us reap them)


def client_host(host: str) -> str:
    return "127.0.0.1" if host in ("0.0.0.0", "::", "") else host


def base_url(state=None) -> str:
    s = state or config.load()
    return "http://%s:%d/v1" % (client_host(s["host"]), int(s["port"]))


def _state() -> dict:
    st = config.read_json(config.SERVER_STATE_FILE, {})
    return st if isinstance(st, dict) else {}


def _alive(pid: int) -> bool:
    p = _procs.get(pid)
    if p is not None:
        return p.poll() is None
    if not sysinfo.pid_alive(pid):
        return False
    name = sysinfo.pid_name(pid)
    return not name or "llama" in name   # guard against a recycled pid


def _health(st: dict) -> str:
    url = "http://%s:%d/health" % (client_host(st["host"]), int(st["port"]))
    try:
        with urllib.request.urlopen(url, timeout=2) as r:
            return "ready" if r.status == 200 else "loading"
    except urllib.error.HTTPError as e:
        return "loading" if e.code == 503 else "error"
    except Exception:
        return "loading"


MIN_AUTO_CTX = 8192
_OOM = ("outofdevicememory", "out of memory", "failed to allocate", "cudamalloc failed", "unable to allocate")


def diagnose() -> str:
    """Plain-language reason for a failed start, read from the end of the log."""
    text = logs(120).lower()
    if any(k in text for k in _OOM):
        return ("The model and its context did not fit in memory. Use a smaller context window, "
                "a smaller model or quantization, fewer GPU layers, or CPU only mode.")
    if "address already in use" in text or "couldn't bind" in text:
        return "The port is already in use by another program. Choose a different port."
    if "invalid argument" in text or "unknown argument" in text or "error: invalid" in text:
        return "llama-server rejected one of the arguments. Check the extra arguments field."
    if "failed to load model" in text or "error loading model" in text:
        return "llama-server could not load this model file. It may be damaged, or too new for this engine build."
    return ""


def _out_of_memory() -> bool:
    text = logs(120).lower()
    return any(k in text for k in _OOM)


def status() -> dict:
    st = _state()
    pid = int(st.get("pid") or 0)
    if not pid:
        return {"state": "stopped", "base_url": base_url(), "model": st.get("model") if st.get("stopped") else None}
    if not _alive(pid):
        p = _procs.pop(pid, None)
        code = p.returncode if p is not None else None
        return {"state": "crashed", "base_url": base_url(), "model": st.get("model"), "exit_code": code,
                "hint": diagnose()}
    h = _health(st)
    if h == "ready" and not st.get("ready_at"):
        st["ready_at"] = time.time()
        config.write_json(config.SERVER_STATE_FILE, st)
    return {"state": h, "pid": pid, "model": st.get("model"), "model_file": st.get("model_file"),
            "host": st["host"], "port": st["port"], "ctx": st.get("ctx"), "started": st.get("started"),
            "compute": st.get("compute", ""),
            "base_url": base_url(st), "command": st.get("command", "")}


def _port_free(host: str, port: int) -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        try:
            s.bind((client_host(host) if host != "0.0.0.0" else host, port))
            return True
        except OSError:
            return False


def _spawn(exe: str, m: dict, s: dict, ctx: int) -> None:
    cmd = [exe, "-m", m["path"], "--host", s["host"], "--port", str(s["port"]),
           "-c", str(ctx), "--alias", m["id"], "--jinja"]
    if s["compute"] == "cpu":
        cmd += ["-ngl", "0"]
    elif s["gpu_layers"] != "auto":
        cmd += ["-ngl", str(s["gpu_layers"])]
    if s["threads"] > 0:
        cmd += ["-t", str(s["threads"])]
    if s["api_key"]:
        cmd += ["--api-key", s["api_key"]]
    if s["extra_args"]:
        cmd += shlex.split(s["extra_args"], posix=os.name != "nt")

    masked = ["****" if s["api_key"] and c == s["api_key"] else c for c in cmd]
    shown = subprocess.list2cmdline(masked) if os.name == "nt" else " ".join(shlex.quote(c) for c in masked)
    config.ensure_dirs()
    log = open(LOG_FILE, "wb")
    log.write(("$ %s\n\n" % shown).encode())
    log.flush()
    kwargs = {}
    if os.name == "nt":
        kwargs["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP | sysinfo.NO_WINDOW
    else:
        kwargs["start_new_session"] = True
    try:
        p = subprocess.Popen(cmd, stdout=log, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL,
                             cwd=str(Path(exe).parent), env=engine.run_env(exe), **kwargs)
    finally:
        log.close()
    _procs[p.pid] = p
    config.write_json(config.SERVER_STATE_FILE, {
        "pid": p.pid, "model": m["id"], "model_file": m["file"], "host": s["host"], "port": s["port"],
        "ctx": ctx, "compute": s["compute"], "started": time.time(), "ready_at": None, "command": shown,
    })


def start(model_id: str, job, timeout: float = 0, **overrides) -> str:
    """Start llama-server for a model and wait until it answers.

    Downloads an engine for the chosen compute mode if none is installed. If the
    model runs out of memory while loading, the context window is halved (down to
    MIN_AUTO_CTX) and the start is retried; the size that worked is saved so the
    opencode configuration stays truthful.
    overrides: compute, host, port, ctx, gpu_layers, threads, api_key, extra_args."""
    overrides = {k: v for k, v in overrides.items() if v is not None and v != ""}
    s = config.save(overrides) if overrides else config.load()
    m = models.find(model_id)
    if m["meta"].get("error"):
        raise RuntimeError("%s is not a usable GGUF file: %s" % (m["file"], m["meta"]["error"]))
    exe = engine.ensure(s["compute"], job)
    stop()
    if not _port_free(s["host"], s["port"]):
        raise RuntimeError("Port %d is already in use by another program. Choose a different port." % s["port"])

    wanted = ctx = int(s["ctx"])
    deadline = time.time() + timeout if timeout else 0
    while True:
        job.phase("Loading %s (context %d, %s)" % (m["id"], ctx, s["compute"].upper()))
        _spawn(exe, m, s, ctx)
        try:
            while True:
                job.check()
                state = status()["state"]
                if state != "loading":
                    break
                if deadline and time.time() > deadline:
                    raise RuntimeError("The model is still loading after %d seconds. It keeps loading in the "
                                       "background; check `server status`." % timeout)
                time.sleep(0.5)
        except BaseException as e:
            if not isinstance(e, RuntimeError):
                stop()          # cancelled or interrupted: do not leave a half-started server
            raise
        if state == "ready":
            if ctx != wanted:
                config.save({"ctx": ctx})
                return ("Serving %s with a %d-token context: %d did not fit in memory, so it was reduced."
                        % (m["id"], ctx, wanted))
            return "Serving %s" % m["id"]
        if _out_of_memory() and ctx // 2 >= MIN_AUTO_CTX:
            ctx //= 2
            continue
        raise RuntimeError(diagnose() or "llama-server stopped while loading the model. See the log for details.")


def stop() -> bool:
    st = _state()
    pid = int(st.get("pid") or 0)
    was_running = bool(pid) and _alive(pid)
    if was_running:
        sysinfo.kill_tree(pid)
        p = _procs.pop(pid, None)
        if p is not None:
            try:
                p.wait(timeout=5)
            except subprocess.TimeoutExpired:
                p.kill()
    if pid:
        st.update(pid=0, stopped=True)
        config.write_json(config.SERVER_STATE_FILE, st)
    return was_running


def logs(lines: int = 200) -> str:
    try:
        with open(LOG_FILE, "rb") as f:
            f.seek(0, 2)
            size = f.tell()
            f.seek(max(0, size - 96 * 1024))
            text = f.read().decode("utf-8", "replace")
    except OSError:
        return ""
    return "\n".join(text.splitlines()[-lines:])


def test_chat(prompt: str = "Reply with one short sentence: are you working?") -> dict:
    st = status()
    if st["state"] != "ready":
        raise RuntimeError("The server is not ready (state: %s)." % st["state"])
    key = config.load()["api_key"]
    t0 = time.time()
    data = net.get_json(st["base_url"] + "/chat/completions",
                        {"Authorization": "Bearer " + key} if key else {}, timeout=180,
                        data={"model": st["model"], "max_tokens": 600,
                              "messages": [{"role": "user", "content": prompt}]})
    msg = (data.get("choices") or [{}])[0].get("message") or {}
    usage = data.get("usage") or {}
    t = data.get("timings") or {}
    return {"reply": (msg.get("content") or msg.get("reasoning_content") or "").strip(),
            "seconds": round(time.time() - t0, 2), "tokens": usage.get("completion_tokens", 0),
            "tokens_per_second": round(t.get("predicted_per_second") or 0, 1)}
