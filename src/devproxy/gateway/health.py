"""The optional HTTP health check.

The TCP probe answers "is something listening on this port"; the health check
answers "does the app actually answer correctly". It only runs when a route
declares health_check explicitly -- without it, readiness stays a plain TCP
connect.

The probe uses http.client directly instead of urllib.request: urllib honors
proxy environment variables (http_proxy/HTTPS_PROXY), and a developer's proxy
would otherwise swallow the localhost request.
"""

from __future__ import annotations

import http.client
from urllib.parse import urlsplit

# Anything 2xx counts as healthy; redirects, client/server errors and
# transport errors do not.
_OK_MIN = 200
_OK_MAX = 299


def is_valid_check(check: str) -> bool:
    """A health check is either a path ("/health") or a full http(s) URL.

    A full URL is really parsed: `urlsplit` plus accessing `.port` raise
    ValueError on malformed input (`http://127.0.0.1:abc/x`, `http://[::1`).
    Accepting those here would push the crash into probe(), where a foreground
    `up` dies with a traceback and a project-mode worker dies silently -- both
    must instead get a usage/config error at declaration time.
    """
    if check.startswith("/"):
        return True
    if not check.startswith(("http://", "https://")):
        return False
    try:
        parts = urlsplit(check)
        if not parts.hostname:
            return False
        _ = parts.port  # a malformed port (":abc", out of range) raises ValueError
    except ValueError:
        return False
    return True


def health_url(check: str, port: int) -> str:
    """The URL one probe hits. A path is expanded against the app's own port;
    a full http(s) URL is used as-is (so a route can point its check at a
    different host or port if it must)."""
    if check.startswith(("http://", "https://")):
        return check
    if not check.startswith("/"):
        check = "/" + check
    return f"http://127.0.0.1:{port}{check}"


def probe(check: str, port: int, timeout: float = 2.0) -> tuple[bool, str]:
    """One probe. Returns (ok, reason): reason is empty on success and a short
    description ("HTTP 503", "[Errno 111] Connection refused") otherwise."""
    url = health_url(check, port)
    try:
        parts = urlsplit(url)
        host = parts.hostname or "127.0.0.1"
        conn_port = parts.port or (443 if parts.scheme == "https" else 80)
        path = parts.path or "/"
        if parts.query:
            path = f"{path}?{parts.query}"
    except ValueError as e:
        # A malformed URL must surface as a failed probe, never as a bare
        # ValueError crashing the foreground `up` or a background worker
        return False, f"invalid health check URL {url!r}: {e}"
    conn_cls = (
        http.client.HTTPSConnection if parts.scheme == "https" else http.client.HTTPConnection
    )
    conn = conn_cls(host, conn_port, timeout=timeout)
    try:
        conn.request("GET", path, headers={"User-Agent": "devproxy-health-check"})
        resp = conn.getresponse()
        status = resp.status
        # Drain only a small slice: the body is irrelevant, this is just so the
        # connection can be closed cleanly. An unbounded read() would download
        # the whole response (a multi-MB asset endpoint would stall readiness).
        resp.read(4096)
    except (OSError, http.client.HTTPException) as e:
        return False, str(e) or type(e).__name__
    finally:
        conn.close()
    if _OK_MIN <= status <= _OK_MAX:
        return True, ""
    return False, f"HTTP {status}"
