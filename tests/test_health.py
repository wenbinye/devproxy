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
