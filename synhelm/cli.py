"""Command line interface. Every action in the browser UI is available here."""
from __future__ import annotations

import argparse
import sys
import time

from . import __version__, bootstrap, config, engine, hf, jobs, models, opencode, ports, server, share, sysinfo, tools


def size(n) -> str:
    n = float(n or 0)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if n < 1024 or unit == "TB":
            return ("%d %s" if unit == "B" else "%.1f %s") % (n, unit)
        n /= 1024


def table(rows, headers) -> None:
    rows = [[str(c) for c in r] for r in rows]
    widths = [max(len(h), *(len(r[i]) for r in rows)) if rows else len(h) for i, h in enumerate(headers)]
    line = lambda r: "  ".join(c.ljust(w) for c, w in zip(r, widths)).rstrip()
    print(line(headers))
    print(line(["-" * w for w in widths]))
    for r in rows:
        print(line(r))


class _Progress:
    def __init__(self):
        self.last, self.msg, self.width = 0.0, "", 0

    def __call__(self, job):
        now = time.time()
        if job.message != self.msg and not job.total:
            self._end()
            self.msg = job.message
            print(job.message, flush=True)
            return
        if job.total and (now - self.last > 0.25 or job.done >= job.total):
            self.last, self.msg = now, job.message
            pct = 100.0 * job.done / job.total
            text = "  %s  %5.1f%%  %s / %s  %s/s" % (job.message[:46], pct, size(job.done), size(job.total), size(job.speed))
            self.width = max(self.width, len(text))
            sys.stdout.write("\r" + text.ljust(self.width))
            sys.stdout.flush()

    def _end(self):
        if self.width:
            sys.stdout.write("\n")
            self.width = 0


def run_job(kind, title, fn) -> int:
    prog = _Progress()
    job = jobs.run_sync(kind, title, fn, prog)
    prog._end()
    if job.status == "done":
        if isinstance(job.result, str) and job.result:
            print(job.result)
        return 0
    print("Cancelled." if job.status == "cancelled" else "Error: %s" % job.error, file=sys.stderr)
    return 1


# ---- commands -------------------------------------------------------------

def cmd_ui(a):
    from . import web
    return web.serve(a.host, a.port, not a.no_browser)


def cmd_setup(a):
    ok = bootstrap.ensure_deps(force=True)
    print("Requirements are installed." if ok else "Requirements are not fully installed (see above).")
    return 0 if ok else 1


def cmd_doctor(a):
    s, e, o, srv, cfg = sysinfo.summary(), engine.status(), opencode.status(), server.status(), config.load()
    gpu = ", ".join("%s (%s)" % (g["name"], size(g["vram"])) for g in s["gpus"]) or "none detected"
    rows = [
        ("System", "%s %s, Python %s, %d CPUs, %s RAM" % (s["platform"], s["arch"], s["python"], s["cpus"], size(s["ram"]))),
        ("GPU", gpu),
        ("Compute mode", "%s%s" % (cfg["compute"].upper(), "" if e["ready_for_mode"] else "  (engine for this mode not installed yet - downloaded on first start)")),
        ("Engine", "%s [%s]  %s" % (e["version"], e["kind"], e["path"]) if e["installed"] else "NOT INSTALLED  ->  engine install"),
        ("Models", "%d in library (%s)" % (len(models.scan()), cfg["models_dir"])),
        ("Server", "%s  %s" % (srv["state"], srv.get("model") or "")),
        ("opencode", "%s  %s" % (o["version"], o["path"]) if o["installed"] else "NOT INSTALLED  ->  tools install opencode"),
        ("opencode config", "%s  (%s)" % (o["config_path"], "configured" if o["configured"] else "not configured  ->  opencode configure")),
        ("Optional deps", "psutil " + ("ok" if s["psutil"] else "missing  ->  setup")),
        ("Data folder", str(config.HOME)),
    ]
    w = max(len(r[0]) for r in rows)
    for k, v in rows:
        print("%s  %s" % (k.ljust(w), v))
    return 0


def cmd_models(a):
    if a.action == "list":
        items = models.scan()
        if not items:
            print("No models yet. Try:  hf search qwen coder   or   models import <file.gguf>")
            return 0
        table([[m["id"], size(m["size"]), m["quant"] or "-", m["meta"].get("context_length") or "-",
                "yes" if m["meta"].get("tools") else "-", m["source"], m["path"]] for m in items],
              ["ID", "SIZE", "QUANT", "CTX", "TOOLS", "SOURCE", "PATH"])
        return 0
    if a.action == "import":
        mode = "copy" if a.copy else "move" if a.move else "link"
        return run_job("import", "import", lambda j: models.import_model(a.path, mode, j))
    if a.action == "export":
        return run_job("export", "export", lambda j: models.export_model(a.model, a.dest, j))
    if a.action == "remove":
        print(models.remove(a.model, a.delete))
        return 0


def cmd_hf(a):
    if a.action == "search":
        res = hf.search(" ".join(a.query), a.limit, not a.all)
        table([[r["id"], r["downloads"], r["likes"], r["updated"]] for r in res], ["REPOSITORY", "DOWNLOADS", "LIKES", "UPDATED"])
        print("\nNext:  hf files <repository>")
    elif a.action == "starters":
        table([[s["repo"], "~%d GB" % s["need"], s["family"], s["note"]] for s in hf.STARTERS],
              ["REPOSITORY", "MEMORY", "FAMILY", "NOTE"])
    elif a.action == "files":
        info = hf.files(a.repo)
        if not info["files"]:
            print("%s has no GGUF files. Search for a GGUF conversion, e.g.:  hf search %s gguf"
                  % (info["repo"], info["repo"].split("/")[1]))
            return 1
        table([[f["path"], size(f["size"]), f["quant"] or "-"] for f in info["files"]], ["FILE", "SIZE", "QUANT"])
        print("\nNext:  hf download %s <file>" % info["repo"])
    elif a.action == "download":
        return run_job("download", "download", lambda j: "Saved to " + hf.download(a.repo, a.file, j))
    return 0


def cmd_engine(a):
    if a.action == "status":
        e = engine.status()
        print("Compute mode: %s" % e["compute"].upper())
        print("Active:       %s" % ("%s [%s]  %s" % (e["version"], e["kind"], e["path"]) if e["installed"] else "not installed"))
        for b in e["builds"]:
            print("  %s %-7s %s" % ("*" if b["active"] else " ", b["kind"], b["folder"]))
    elif a.action == "list":
        info = engine.list_assets("cpu" if a.cpu else "gpu" if a.gpu else "")
        print("llama.cpp %s builds for this machine:" % info["tag"])
        table([[x["name"], x["kind"], size(x["size"]), "recommended" if x["recommended"] else ""] for x in info["assets"]],
              ["BUILD", "TYPE", "DOWNLOAD", ""])
    elif a.action == "install":
        if a.archive:
            return run_job("engine", "engine", lambda j: "Installed " + engine.install_archive(a.archive, j))
        mode = "cpu" if a.cpu else "gpu" if a.gpu else ""
        return run_job("engine", "engine", lambda j: "Installed " + engine.install(a.name or "", j, mode))
    elif a.action == "use":
        p = engine.use(a.path)
        print("Using %s" % p if p else "Custom engine cleared; using managed builds.")
    elif a.action == "remove":
        print(engine.remove_build(a.folder))
    elif a.action == "mode":
        config.save({"compute": a.mode})
        print("Compute mode: %s" % a.mode.upper())
        if not engine.satisfies(a.mode):
            return run_job("engine", "engine", lambda j: "Installed " + engine.ensure(a.mode, j))
    return 0


def _print_status(st):
    print("State:   %s" % st["state"])
    if st.get("hint"):
        print("Reason:  %s" % st["hint"])
    if st.get("model"):
        print("Model:   %s" % st["model"])
    if st.get("pid"):
        print("Mode:    %s   Context: %s   PID: %s" % ((st.get("compute") or "?").upper(), st.get("ctx"), st["pid"]))
    print("API:     %s" % st["base_url"])


def cmd_server(a):
    if a.action == "start":
        opts = {"compute": "cpu" if a.cpu else "gpu" if a.gpu else None, "host": a.host, "port": a.port,
                "ctx": a.ctx, "gpu_layers": a.gpu_layers, "threads": a.threads, "extra_args": a.extra_args}
        rc = run_job("server", "server", lambda j: server.start(a.model, j, timeout=a.timeout, **opts))
        _print_status(server.status())
        if rc:
            print("\nLast log lines:\n" + server.logs(15), file=sys.stderr)
        return rc
    if a.action == "stop":
        print("Server stopped." if server.stop() else "Server was not running.")
    elif a.action == "status":
        _print_status(server.status())
    elif a.action == "logs":
        print(server.logs(a.lines))
    elif a.action == "test":
        r = server.test_chat()
        print("%s\n\n(%s tokens in %ss%s)" % (r["reply"], r["tokens"], r["seconds"],
                                             ", %s tok/s" % r["tokens_per_second"] if r["tokens_per_second"] else ""))
    return 0


def cmd_tools(a):
    if a.action == "list":
        st = tools.status()
        rows = [[t["id"], "installed" if t["installed"] else "missing", t["version"] or "-", t["about"][:70]]
                for t in st["catalog"] + st["system"]]
        rows += [[t["id"], "with engine" if t["installed"] else "needs engine", "-", t["about"][:70]] for t in st["bundled"]]
        table(rows, ["TOOL", "STATE", "VERSION", "WHAT IT IS FOR"])
    elif a.action == "install":
        ids = [t["id"] for t in tools.CATALOG if not tools.find(t["id"])] if a.tool == "all" else [a.tool]
        if not ids:
            print("Everything is already installed.")
        rc = 0
        for i in ids:
            fn = (lambda j, i=i: "Installed " + tools.install_archive(i, a.archive, j)) if a.archive else \
                 (lambda j, i=i: "Installed " + tools.install(i, j))
            rc |= run_job("tool", i, fn)
        return rc
    elif a.action == "uninstall":
        print(tools.uninstall(a.tool))
    elif a.action == "bench":
        return run_job("benchmark", "bench", lambda j: tools.benchmark(a.model, j))
    elif a.action == "quantize":
        return run_job("quantize", "quantize", lambda j: tools.quantize(a.model, a.type, j))
    return 0


def cmd_opencode(a):
    if a.action == "status":
        o = opencode.status()
        print("opencode:  %s" % ("%s  %s" % (o["version"], o["path"]) if o["installed"] else "not installed  (tools install opencode)"))
        print("Config:    %s  (%s)" % (o["config_path"], "local provider configured" if o["configured"] else "not configured"))
        if o["default_model"]:
            print("Default:   %s" % o["default_model"])
    elif a.action == "configure":
        default = a.default
        if default is None:
            default = server.status().get("model") or ""
        elif default:
            default = models.find(default)["id"]
        r = opencode.write("project" if a.project else "global", a.project or "", default)
        print("Wrote %s  (%d models%s)" % (r["path"], r["models"], ", default %s" % r["default"] if r["default"] else ""))
        if r["backup"]:
            print("Previous config saved as %s" % r["backup"])
    elif a.action == "show":
        print(opencode.preview(a.default or ""))
    elif a.action == "install":
        return run_job("tool", "opencode", lambda j: "Installed " + opencode.install(j))
    elif a.action == "run":
        return opencode.run_foreground(a.dir, a.args, a.admin)
    return 0


def cmd_share(a):
    if a.action == "serve":
        return share.serve()
    if a.action == "start":
        share.start()
    elif a.action == "stop":
        print("Sharing stopped." if share.stop() else "Sharing was not running.")
        return 0
    elif a.action == "set":
        share.save({a.key: a.value})
    elif a.action in ("adduser", "passwd"):
        import getpass
        pw = a.password or getpass.getpass("Password for %s: " % a.name)
        if a.action == "passwd" and a.name.lower() not in (u.lower() for u in share.load()["users"]):
            raise ValueError("No user named %s" % a.name)
        print("Saved user %s" % share.set_user(a.name, pw))
        return 0
    elif a.action in ("enable", "disable"):
        print("%s %sd" % (share.set_user(a.name, enabled=a.action == "enable"), a.action))
        return 0
    elif a.action == "deluser":
        share.remove_user(a.name)
        print("Removed %s" % a.name)
        return 0
    p = share.public()
    st, s = p["status"], p["settings"]
    print("Sharing:  %s" % ("running (pid %s)" % st["pid"] if st["running"] else "stopped"))
    for u in st["urls"]:
        print("Address:  %s" % u)
    print("Login:    %s" % ("required" if s["require_login"] else "not required (guests allowed)"))
    print("Limits:   %s tokens per reply, %s per minute, %s per day, %d at once" % (
        s["max_tokens"] or "unlimited", s["per_minute"] or "unlimited", s["per_day"] or "unlimited", s["max_concurrent"]))
    if p["users"]:
        table([[u["name"], "yes" if u["enabled"] else "no", u["requests"], u["tokens"]] for u in p["users"]],
              ["USER", "ENABLED", "MESSAGES TODAY", "TOKENS TODAY"])
    else:
        print("Users:    none yet  ->  share adduser <name>")
    return 0


def cmd_ports(a):
    if a.action == "free":
        who = ports.listeners(a.port)
        if who and not a.yes:
            for w in who:
                print("Port %d is held by %s (process %d): %s" % (a.port, w["name"], w["pid"], w["role"]))
            if input("Close it? [y/N] ").strip().lower() not in ("y", "yes"):
                print("Left running.")
                return 1
        print(ports.free(a.port))
        return 0
    for p in ports.overview():
        if p["by"]:
            for w in p["by"]:
                print("%-16s %5d  in use by %s (process %d): %s" % (p["label"], p["port"], w["name"], w["pid"], w["role"]))
        else:
            print("%-16s %5d  %s" % (p["label"], p["port"], "in use by an unidentified program" if p["busy"] else "free"))
    return 0


def cmd_config(a):
    if a.action == "set":
        config.save({a.key: a.value})
    s = config.load()
    for k in ("api_key", "hf_token"):
        if s[k]:
            s[k] = "****"
    for k, v in s.items():
        print("%-13s %s" % (k, v))
    return 0


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="python run.py", description="SYNHELM %s - Synchronize. Control. Orchestrate. Run local models "
                                "for the opencode agent. With no command, opens the browser UI." % __version__,
                                epilog="by Dr. Michael B.Khani, Ing.")
    p.add_argument("--version", action="version", version=__version__)
    sub = p.add_subparsers(dest="cmd", metavar="command")

    def group(name, help_, fn):
        g = sub.add_parser(name, help=help_)
        g.set_defaults(fn=fn)
        return g, g.add_subparsers(dest="action", metavar="action", required=True)

    u = sub.add_parser("ui", help="open the browser control panel (default)")
    u.add_argument("--host", default="127.0.0.1")
    u.add_argument("--port", type=int, default=0, help="UI port (default 7860)")
    u.add_argument("--no-browser", action="store_true", help="do not open a browser window")
    u.set_defaults(fn=cmd_ui)
    sub.add_parser("doctor", help="check the whole setup").set_defaults(fn=cmd_doctor)
    sub.add_parser("setup", help="(re)install Python requirements").set_defaults(fn=cmd_setup)

    _, m = group("models", "list, import, save and remove local models", cmd_models)
    m.add_parser("list", help="show the library")
    x = m.add_parser("import", help="load a .gguf file (or link a folder of them)")
    x.add_argument("path")
    x.add_argument("--copy", action="store_true", help="copy into the models folder")
    x.add_argument("--move", action="store_true", help="move into the models folder")
    x = m.add_parser("export", help="save a model to another folder or drive")
    x.add_argument("model")
    x.add_argument("dest")
    x = m.add_parser("remove", help="unlink a model, or delete it with --delete")
    x.add_argument("model")
    x.add_argument("--delete", action="store_true", help="delete the file from disk")

    _, h = group("hf", "search and download from Hugging Face", cmd_hf)
    x = h.add_parser("search", help="find GGUF repositories")
    x.add_argument("query", nargs="+")
    x.add_argument("--limit", type=int, default=20)
    x.add_argument("--all", action="store_true", help="include non-GGUF repositories")
    h.add_parser("starters", help="well-known models that work with coding agents")
    x = h.add_parser("files", help="list the GGUF files of a repository")
    x.add_argument("repo")
    x = h.add_parser("download", help="download a file (resumes if interrupted)")
    x.add_argument("repo")
    x.add_argument("file")

    _, e = group("engine", "install and select the llama.cpp engine", cmd_engine)
    e.add_parser("status")
    x = e.add_parser("list", help="builds available for this machine")
    x.add_argument("--cpu", action="store_true")
    x.add_argument("--gpu", action="store_true")
    x = e.add_parser("install", help="download a build (default: best for the compute mode)")
    x.add_argument("name", nargs="?", help="build name from `engine list`")
    x.add_argument("--cpu", action="store_true", help="the CPU-only build")
    x.add_argument("--gpu", action="store_true", help="the GPU build")
    x.add_argument("--archive", help="install offline from a llama.cpp release archive on disk")
    x = e.add_parser("mode", help="choose GPU-accelerated or CPU-only (installs what is missing)")
    x.add_argument("mode", choices=["gpu", "cpu"])
    x = e.add_parser("use", help="pin your own llama-server binary ('' to un-pin)")
    x.add_argument("path")
    x = e.add_parser("remove", help="delete an installed build")
    x.add_argument("folder")

    _, s = group("server", "run the model server opencode connects to", cmd_server)
    x = s.add_parser("start", help="serve a model (installs the engine if needed)")
    x.add_argument("model", help="model id, file name or path")
    x.add_argument("--gpu", action="store_true", help="GPU accelerated (default)")
    x.add_argument("--cpu", action="store_true", help="CPU only")
    x.add_argument("--ctx", type=int, help="context window in tokens (default 32768)")
    x.add_argument("--gpu-layers", help="'auto' or the number of layers to put on the GPU")
    x.add_argument("--threads", type=int)
    x.add_argument("--host")
    x.add_argument("--port", type=int)
    x.add_argument("--extra-args", help="extra llama-server arguments, quoted")
    x.add_argument("--timeout", type=int, default=600, help="seconds to wait for the model to load")
    s.add_parser("stop")
    s.add_parser("status")
    s.add_parser("test", help="send one chat message")
    x = s.add_parser("logs")
    x.add_argument("-n", "--lines", type=int, default=60)

    _, t = group("tools", "companion tools: opencode, ripgrep, fzf, fd, uv, benchmark, quantize", cmd_tools)
    t.add_parser("list")
    x = t.add_parser("install", help="download a tool ('all' = everything missing)")
    x.add_argument("tool")
    x.add_argument("--archive", help="install offline from a release archive or binary on disk")
    x = t.add_parser("uninstall")
    x.add_argument("tool")
    x = t.add_parser("bench", help="measure a model's speed")
    x.add_argument("model")
    x = t.add_parser("quantize", help="make a smaller copy of a model")
    x.add_argument("model")
    x.add_argument("type", help="e.g. " + ", ".join(tools.QUANT_TYPES[:4]))

    _, o = group("opencode", "connect opencode to the local server", cmd_opencode)
    o.add_parser("status")
    o.add_parser("install", help="download the opencode binary")
    x = o.add_parser("configure", help="write the local provider into opencode's config")
    x.add_argument("--project", metavar="DIR", help="write DIR/opencode.json instead of the global config")
    x.add_argument("--default", metavar="MODEL", help="make MODEL opencode's default ('' = leave unchanged; "
                   "omitted = the model being served)")
    x = o.add_parser("show", help="print the config snippet without writing it")
    x.add_argument("--default", metavar="MODEL")
    x = o.add_parser("run", help="start opencode here with the panel's tools on PATH")
    x.add_argument("--admin", action="store_true", help="run with administrator rights (UAC prompt on Windows, sudo elsewhere)")
    x.add_argument("dir", nargs="?", default="", help="project folder (default: current)")
    x.add_argument("args", nargs=argparse.REMAINDER, help="arguments passed to opencode")

    _, sh = group("share", "let other devices on your network use the chat (with logins and limits)", cmd_share)
    sh.add_parser("status")
    sh.add_parser("start")
    sh.add_parser("stop")
    sh.add_parser("serve", help="run the gateway in this terminal (normally started by `share start`)")
    x = sh.add_parser("set", help="e.g. share set max_tokens 2048")
    x.add_argument("key", choices=sorted(k for k in share.DEFAULTS if k != "users"))
    x.add_argument("value")
    for name, help_ in (("adduser", "create a user"), ("passwd", "change a user's password")):
        x = sh.add_parser(name, help=help_)
        x.add_argument("name")
        x.add_argument("--password", help="omit to be asked without echo")
    for name in ("enable", "disable", "deluser"):
        sh.add_parser(name).add_argument("name")

    _, pt = group("ports", "see what is using SYNHELM's ports, and close it", cmd_ports)
    pt.add_parser("list")
    x = pt.add_parser("free", help="close the program holding a port")
    x.add_argument("port", type=int)
    x.add_argument("-y", "--yes", action="store_true", help="do not ask for confirmation")

    _, c = group("config", "show or change settings", cmd_config)
    c.add_parser("show")
    x = c.add_parser("set", help="e.g. config set ctx 16384")
    x.add_argument("key", choices=sorted(k for k, v in config.DEFAULTS.items() if not isinstance(v, list)))
    x.add_argument("value")
    return p


def main(argv) -> int:
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(errors="replace")
        except (AttributeError, ValueError):
            pass
    config.ensure_dirs()
    args = build_parser().parse_args(argv or ["ui"])
    try:
        return int(args.fn(args) or 0)
    except KeyboardInterrupt:
        print("\nInterrupted.", file=sys.stderr)
        return 130
    except (ValueError, RuntimeError, OSError) as e:
        print("Error: %s" % e, file=sys.stderr)
        return 1
