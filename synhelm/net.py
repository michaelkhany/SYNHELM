"""Small HTTP helpers on urllib: JSON GET/POST and resumable downloads."""
from __future__ import annotations

import json
import os
import socket
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

USER_AGENT = "synhelm/0.1"
CHUNK = 1024 * 256


class NetError(RuntimeError):
    pass


class _Redirect(urllib.request.HTTPRedirectHandler):
    """Drop the Authorization header when a redirect leaves the original host
    (Hugging Face redirects to pre-signed CDN URLs that reject extra credentials)."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        new = super().redirect_request(req, fp, code, msg, headers, newurl)
        if new is not None and urllib.parse.urlsplit(newurl).netloc != urllib.parse.urlsplit(req.full_url).netloc:
            new.headers = {k: v for k, v in new.headers.items() if k.lower() != "authorization"}
            new.unredirected_hdrs = {k: v for k, v in new.unredirected_hdrs.items() if k.lower() != "authorization"}
        return new


_opener = urllib.request.build_opener(_Redirect)


def _explain(e: Exception, url: str) -> NetError:
    host = urllib.parse.urlsplit(url).netloc
    if isinstance(e, urllib.error.HTTPError):
        hint = {401: " (a token is required - set one in Settings)",
                403: " (access denied - gated model? accept its license on the website and set a token)",
                404: " (not found)", 429: " (rate limited - try again later)"}.get(e.code, "")
        return NetError("%s answered HTTP %d%s" % (host, e.code, hint))
    if isinstance(e, (urllib.error.URLError, socket.timeout, TimeoutError, ConnectionError)):
        reason = getattr(e, "reason", e)
        return NetError("Cannot reach %s - are you offline? (%s)" % (host, reason))
    return NetError(str(e))


def _request(url: str, headers=None, data=None):
    h = {"User-Agent": USER_AGENT, "Accept": "application/json"}
    h.update(headers or {})
    body = None
    if data is not None:
        body = json.dumps(data).encode()
        h["Content-Type"] = "application/json"
    return urllib.request.Request(url, data=body, headers=h)


def get_json(url: str, headers=None, timeout: float = 20, data=None):
    try:
        with _opener.open(_request(url, headers, data), timeout=timeout) as r:
            return json.loads(r.read().decode("utf-8", "replace"))
    except ValueError as e:
        raise NetError("Unexpected (non-JSON) answer from %s" % urllib.parse.urlsplit(url).netloc) from e
    except Exception as e:
        raise _explain(e, url) from e


def download(url: str, dest: Path, job, headers=None, expected_size: int = 0) -> Path:
    """Download url to dest. Resumes from dest + '.part' when the server allows it."""
    dest = Path(dest)
    dest.parent.mkdir(parents=True, exist_ok=True)
    part = dest.with_name(dest.name + ".part")
    if dest.exists() and (not expected_size or dest.stat().st_size == expected_size):
        job.update(done=dest.stat().st_size, total=dest.stat().st_size)
        return dest

    have = part.stat().st_size if part.exists() else 0
    h = {"User-Agent": USER_AGENT, "Accept": "*/*"}
    h.update(headers or {})
    if have:
        h["Range"] = "bytes=%d-" % have
    try:
        try:
            resp = _opener.open(urllib.request.Request(url, headers=h), timeout=30)
        except urllib.error.HTTPError as e:
            if e.code == 416 and have:  # the .part file is already the whole file
                os.replace(part, dest)
                return dest
            raise
        with resp:
            if resp.status == 206:
                mode = "ab"
            else:
                mode, have = "wb", 0
            length = int(resp.headers.get("Content-Length") or 0)
            total = have + length if length else expected_size
            job.update(done=have, total=total)
            with open(part, mode) as f:
                while True:
                    job.check()
                    chunk = resp.read(CHUNK)
                    if not chunk:
                        break
                    f.write(chunk)
                    have += len(chunk)
                    job.update(done=have)
    except NetError:
        raise
    except (urllib.error.URLError, socket.timeout, TimeoutError, ConnectionError) as e:
        raise _explain(e, url) from e
    if total and have < total:
        raise NetError("Download interrupted at %d of %d bytes. Start it again to resume." % (have, total))
    os.replace(part, dest)
    return dest
