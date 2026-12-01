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

    Shared by the config parser and the CLI so both accept exactly the same
    declarations.
    """
    return check.startswith("/") or check.startswith(("http://", "https://"))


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
    parts = urlsplit(url)
    host = parts.hostname or "127.0.0.1"
    conn_port = parts.port or (443 if parts.scheme == "https" else 80)
    path = parts.path or "/"
    if parts.query:
        path = f"{path}?{parts.query}"
    conn_cls = (
        http.client.HTTPSConnection if parts.scheme == "https" else http.client.HTTPConnection
    )
    conn = conn_cls(host, conn_port, timeout=timeout)
    try:
        conn.request("GET", path, headers={"User-Agent": "devproxy-health-check"})
        resp = conn.getresponse()
        status = resp.status
        resp.read()  # drain the body so the connection can be closed cleanly
    except (OSError, http.client.HTTPException) as e:
        return False, str(e) or type(e).__name__
    finally:
        conn.close()
    if _OK_MIN <= status <= _OK_MAX:
        return True, ""
    return False, f"HTTP {status}"
