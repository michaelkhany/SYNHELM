"""Find out which program is holding a TCP port, and close it on request.

Used when the model server or the sharing gateway cannot start because a port is
busy, typically a llama-server left over from an earlier run.
"""
from __future__ import annotations

import os
import re
import shutil
import socket
import subprocess
import time

from . import config, sysinfo

_PROTECTED = {0, 4}      # idle/system processes on Windows; never touched


def _run(cmd: list) -> str:
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=10, stdin=subprocess.DEVNULL,
                           creationflags=sysinfo.NO_WINDOW)
        return r.stdout or ""
    except (OSError, subprocess.SubprocessError):
        return ""


def _pids(port: int) -> set:
    pids = set()
    ps = sysinfo.psutil
    if ps:
        try:
            for c in ps.net_connections(kind="inet"):
                if c.status == ps.CONN_LISTEN and c.laddr and c.laddr.port == port and c.pid:
                    pids.add(c.pid)
            return pids
        except (ps.Error, OSError, RuntimeError):
            pids.clear()                      # e.g. macOS without root: fall back to system tools
    if os.name == "nt":
        for line in _run(["netstat", "-ano", "-p", "TCP"]).splitlines():
            parts = line.split()
            if len(parts) >= 5 and parts[3].upper() == "LISTENING" and parts[1].rsplit(":", 1)[-1] == str(port):
                if parts[4].isdigit():
                    pids.add(int(parts[4]))
    elif shutil.which("lsof"):
        for line in _run(["lsof", "-nP", "-iTCP:%d" % port, "-sTCP:LISTEN", "-t"]).split():
            if line.isdigit():
                pids.add(int(line))
    elif shutil.which("ss"):
        for m in re.finditer(r"pid=(\d+)", _run(["ss", "-ltnpH", "sport = :%d" % port])):
            pids.add(int(m.group(1)))
    return pids


def _name(pid: int) -> str:
    ps = sysinfo.psutil
    if ps:
        try:
            return ps.Process(pid).name()
        except ps.Error:
            return ""
    if os.name == "nt":
        out = _run(["tasklist", "/FI", "PID eq %d" % pid, "/FO", "CSV", "/NH"])
        m = re.match(r'"([^"]+)"', out.strip())
        return m.group(1) if m else ""
    return _run(["ps", "-p", str(pid), "-o", "comm="]).strip()


def _cmdline(pid: int) -> str:
    ps = sysinfo.psutil
    if ps:
        try:
            return " ".join(ps.Process(pid).cmdline())
        except ps.Error:
            return ""
    return ""


def in_use(port: int, host: str = "127.0.0.1") -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.settimeout(0.5)
        try:
            return s.connect_ex((host, int(port))) == 0
        except OSError:
            return False


def listeners(port: int) -> list:
    """Programs listening on the port, each described for a human."""
    model_pid = int(config.read_json(config.SERVER_STATE_FILE, {}).get("pid") or 0)
    share_pid = int(config.read_json(config.HOME / "share_state.json", {}).get("pid") or 0)
    out = []
    for pid in sorted(_pids(int(port))):
        name = _name(pid)
        low, cmd = name.lower(), _cmdline(pid).lower()
        if pid == model_pid:
            role, kind = "the model server started by SYNHELM", "model"
        elif pid == share_pid:
            role, kind = "SYNHELM network sharing", "share"
        elif "llama-server" in low or "llama_server" in low:
            role, kind = "a llama-server that SYNHELM is not tracking (probably left over from an earlier run)", "leftover"
        elif "share" in cmd and "serve" in cmd and "run.py" in cmd:
            role, kind = "a SYNHELM sharing gateway left over from an earlier run", "leftover"
        else:
            role, kind = "another program", "other"
        out.append({"pid": pid, "name": name or "unknown", "role": role, "kind": kind,
                    "protected": pid in _PROTECTED or pid == os.getpid()})
    return out


def describe(port: int) -> str:
    who = listeners(port)
    if not who:
        return ""
    return ", ".join("%s (process %d)" % (w["name"], w["pid"]) for w in who)


def overview() -> list:
    """The ports SYNHELM uses and what currently holds each."""
    from . import share
    rows = [("Model server", config.load()["port"]), ("Network sharing", share.load()["port"])]
    out = []
    for label, port in rows:
        who = listeners(port)
        out.append({"label": label, "port": port, "busy": bool(who) or in_use(port), "by": who})
    return out


def free(port: int) -> str:
    """Close whatever is listening on the port. Raises if it cannot be freed."""
    from . import server, share
    port = int(port)
    who = listeners(port)
    if not who:
        if in_use(port):
            raise RuntimeError("Port %d is busy, but the program holding it could not be identified. "
                               "It may belong to another user or to the system; try again as administrator." % port)
        return "Port %d is already free." % port
    closed = []
    for w in who:
        if w["protected"]:
            raise RuntimeError("Port %d is held by %s (process %d), which is a system process or this panel "
                               "itself and will not be closed. Choose a different port instead."
                               % (port, w["name"], w["pid"]))
        if w["kind"] == "model":
            server.stop()
        elif w["kind"] == "share":
            share.stop()
        else:
            sysinfo.kill_tree(w["pid"])
        closed.append("%s (process %d)" % (w["name"], w["pid"]))
    end = time.time() + 5
    while time.time() < end and _pids(port):
        time.sleep(0.25)
    if _pids(port):
        raise RuntimeError("Could not close %s. It may need administrator rights to stop." % ", ".join(closed))
    return "Closed %s. Port %d is free." % (", ".join(closed), port)
