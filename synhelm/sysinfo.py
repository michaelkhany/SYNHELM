"""Host facts: OS, memory, GPUs, process liveness. psutil is used when present."""
from __future__ import annotations

import os
import platform
import shutil
import subprocess
import sys
import time

try:
    import psutil  # type: ignore
except Exception:  # optional
    psutil = None

NO_WINDOW = 0x08000000 if os.name == "nt" else 0


def os_key() -> str:
    return {"win32": "windows", "darwin": "macos"}.get(sys.platform, "linux")


def arch_key() -> str:
    m = platform.machine().lower()
    if m in ("amd64", "x86_64", "x64"):
        return "x64"
    if m in ("arm64", "aarch64"):
        return "arm64"
    return m


def total_ram() -> int:
    if psutil:
        return int(psutil.virtual_memory().total)
    try:
        if os.name == "nt":
            import ctypes

            class MS(ctypes.Structure):
                _fields_ = [("dwLength", ctypes.c_ulong), ("dwMemoryLoad", ctypes.c_ulong)] + \
                           [(n, ctypes.c_ulonglong) for n in ("total", "avail", "tpf", "apf", "tv", "av", "aev")]

            ms = MS()
            ms.dwLength = ctypes.sizeof(MS)
            ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(ms))
            return int(ms.total)
        return os.sysconf("SC_PAGE_SIZE") * os.sysconf("SC_PHYS_PAGES")
    except Exception:
        return 0


def gpus() -> list:
    out = []
    smi = shutil.which("nvidia-smi")
    if smi:
        try:
            r = subprocess.run([smi, "--query-gpu=name,memory.total", "--format=csv,noheader,nounits"],
                               capture_output=True, text=True, timeout=8, creationflags=NO_WINDOW)
            for line in r.stdout.splitlines():
                name, _, mem = line.rpartition(",")
                if name.strip():
                    out.append({"name": name.strip(), "vram": int(float(mem)) * 1024 * 1024, "vendor": "nvidia"})
        except (OSError, ValueError, subprocess.SubprocessError):
            pass
    if sys.platform == "darwin" and arch_key() == "arm64":
        out.append({"name": "Apple Silicon (Metal, shared memory)", "vram": total_ram(), "vendor": "apple"})
    return out


_cache = {"t": 0.0, "v": None}


def summary() -> dict:
    if _cache["v"] and time.time() - _cache["t"] < 300:
        return _cache["v"]
    v = {
        "os": os_key(), "arch": arch_key(),
        "platform": "%s %s" % (platform.system(), platform.release()),
        "python": platform.python_version(),
        "cpus": os.cpu_count() or 0,
        "ram": total_ram(),
        "gpus": gpus(),
        "psutil": bool(psutil),
    }
    _cache.update(t=time.time(), v=v)
    return v


def pid_alive(pid: int) -> bool:
    if not pid or pid <= 0:
        return False
    if psutil:
        try:
            return psutil.Process(pid).status() != psutil.STATUS_ZOMBIE
        except psutil.Error:
            return False
    if os.name == "nt":
        import ctypes

        k = ctypes.windll.kernel32
        h = k.OpenProcess(0x1000, False, int(pid))  # PROCESS_QUERY_LIMITED_INFORMATION
        if not h:
            return False
        code = ctypes.c_ulong()
        ok = k.GetExitCodeProcess(h, ctypes.byref(code))
        k.CloseHandle(h)
        return bool(ok) and code.value == 259  # STILL_ACTIVE
    try:
        os.kill(pid, 0)
        return True
    except PermissionError:
        return True
    except OSError:
        return False


def pid_name(pid: int) -> str:
    if psutil:
        try:
            return psutil.Process(pid).name().lower()
        except psutil.Error:
            return ""
    return ""


def kill_tree(pid: int, timeout: float = 6.0) -> None:
    """Terminate a process and its children."""
    if psutil:
        try:
            p = psutil.Process(pid)
            procs = p.children(recursive=True) + [p]
        except psutil.Error:
            return
        for q in procs:
            try:
                q.terminate()
            except psutil.Error:
                pass
        _, alive = psutil.wait_procs(procs, timeout=timeout)
        for q in alive:
            try:
                q.kill()
            except psutil.Error:
                pass
        return
    if os.name == "nt":
        subprocess.run(["taskkill", "/PID", str(pid), "/T", "/F"], capture_output=True, creationflags=NO_WINDOW)
        return
    import signal

    try:
        os.kill(pid, signal.SIGTERM)
        end = time.time() + timeout
        while time.time() < end and pid_alive(pid):
            time.sleep(0.2)
        if pid_alive(pid):
            os.kill(pid, signal.SIGKILL)
    except OSError:
        pass
