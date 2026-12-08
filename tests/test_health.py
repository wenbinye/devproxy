"""The optional HTTP health check.

The TCP probe answers "is something listening on this port"; the health check
answers "does the app actually answer correctly". Only an explicitly declared
health_check turns the second question on -- the default behavior (TCP only)
must stay exactly as it was.
"""

import threading
from http.server import BaseHTTPRequestHandler
from http.server import ThreadingHTTPServer

from devproxy.gateway.health import health_url
from devproxy.gateway.health import probe


class _Handler(BaseHTTPRequestHandler):
    """Answers with the status code given in the ``status`` query parameter."""

    protocol_version = "HTTP/1.1"

    def do_GET(self):  # noqa: N802 - the name is fixed by BaseHTTPRequestHandler
        status = 200
        if "?" in self.path:
            query = self.path.split("?", 1)[1]
            for part in query.split("&"):
                key, _, value = part.partition("=")
                if key == "status":
                    status = int(value)
        body = b"ok" if status == 200 else b"nope"
        self.send_response(status)
        self.send_header("Content-Type", "text/plain")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, format, *args):  # noqa: A002 - the base class fixes this name
        pass


def _serve():
    """Start an HTTP server on a free port; return (server, port)."""
    server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server, server.server_address[1]


# --------------------------------- URL building


def test_health_url_uses_the_app_port_for_a_path():
    assert health_url("/api/v1/health", 8080) == "http://127.0.0.1:8080/api/v1/health"


def test_health_url_adds_the_missing_leading_slash():
    assert health_url("api/v1/health", 8080) == "http://127.0.0.1:8080/api/v1/health"


def test_health_url_keeps_a_full_url_as_it_is():
    assert health_url("https://example.test/health", 8080) == "https://example.test/health"


# --------------------------------- Probing


def test_probe_succeeds_on_2xx():
    server, port = _serve()
    try:
        ok, reason = probe("/health", port)
    finally:
        server.shutdown()
    assert ok is True
    assert reason == ""


def test_probe_fails_on_server_error():
    server, port = _serve()
    try:
        ok, reason = probe("/health?status=503", port)
    finally:
        server.shutdown()
    assert ok is False
    assert "503" in reason


def test_probe_fails_on_not_found():
    server, port = _serve()
    try:
        ok, reason = probe("/missing?status=404", port)
    finally:
        server.shutdown()
    assert ok is False
    assert "404" in reason


def test_probe_fails_when_nothing_listens():
    # A port nobody listens on: the app is not up yet.
    server, port = _serve()
    server.shutdown()
    server.server_close()
    ok, reason = probe("/health", port)
    assert ok is False
    assert reason


def test_probe_uses_the_full_url_when_given():
    server, port = _serve()
    try:
        ok, _ = probe(f"http://127.0.0.1:{port}/health", 1)
    finally:
        server.shutdown()
    assert ok is True


# --------------------------------- malformed URLs (P2-3)


def test_is_valid_check_rejects_a_malformed_port():
    """`http://127.0.0.1:abc/x` 通过前缀校验后会在 probe 里炸 ValueError：必须在声明处就拒绝。"""
    from devproxy.gateway.health import is_valid_check

    assert is_valid_check("http://127.0.0.1:abc/x") is False


def test_is_valid_check_rejects_an_unterminated_ipv6_host():
    """`http://[::1` 连 urlsplit 都过不去：同样在声明处拒绝，而不是 probe 里抛裸异常。"""
    from devproxy.gateway.health import is_valid_check

    assert is_valid_check("http://[::1") is False


def test_probe_reports_a_malformed_url_as_a_failed_probe():
    """兜底：即使畸形 URL 到了 probe()，也是探测失败，绝不是裸 ValueError/traceback。"""
    ok, reason = probe("http://127.0.0.1:abc/x", 1)
    assert ok is False
    assert reason


# --------------------------------- oversized response body (P2-11)


class _HugeBodyHandler(BaseHTTPRequestHandler):
    """Declares a multi-MB body but sends only a slice, then stops talking."""

    protocol_version = "HTTP/1.1"

    def do_GET(self):  # noqa: N802 - the name is fixed by BaseHTTPRequestHandler
        declared = 8 * 1024 * 1024
        self.send_response(200)
        self.send_header("Content-Type", "application/octet-stream")
        self.send_header("Content-Length", str(declared))
        self.end_headers()
        try:
            self.wfile.write(b"x" * 8192)  # far less than declared; the rest never comes
        except OSError:
            pass  # the probe closed early -- exactly the behavior under test
        self.connection.close()

    def log_message(self, format, *args):  # noqa: A002 - the base class fixes this name
        pass


def test_probe_does_not_download_a_huge_response_body():
    """read() 只取一小片用于干净关连接：声明 8MB 只发 8KB，也必须立即判成功。"""
    import time as _time

    server = ThreadingHTTPServer(("127.0.0.1", 0), _HugeBodyHandler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    port = server.server_address[1]
    try:
        started = _time.monotonic()
        ok, reason = probe("/health", port, timeout=5)
        elapsed = _time.monotonic() - started
    finally:
        server.shutdown()
        server.server_close()
    assert ok is True, f"a truncated huge body must still count as 2xx: {reason}"
    # 未加 read(4096) 时，无参数 read() 会等满 Content-Length：要么超时失败，要么拖满 2 秒
    assert elapsed < 1.0, f"probe must not wait for the undelivered body (took {elapsed:.2f}s)"
