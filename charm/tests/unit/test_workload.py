"""The health client, against a local HTTP server instead of the workload."""

import http.server
import json
import threading

import pytest

import workload

# conftest.py replaces workload.wait_for_health for the charm tests; keep the
# real function to test it here.
wait_for_health = workload.wait_for_health


@pytest.fixture
def health_server(monkeypatch: pytest.MonkeyPatch):
    """Serve the response set in `server.answer` and point the client at it."""

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):  # noqa: N802
            status, body = self.server.answer
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    server = http.server.HTTPServer(("127.0.0.1", 0), Handler)
    server.answer = (200, json.dumps({"status": "healthy", "version": "2.4.1"}).encode())
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    monkeypatch.setattr(workload, "HEALTH_URL", f"http://127.0.0.1:{server.server_port}/health")
    yield server
    server.shutdown()
    server.server_close()
    thread.join()


@pytest.fixture
def closed_port(monkeypatch: pytest.MonkeyPatch):
    """Point the client at a port nothing listens on."""
    server = http.server.HTTPServer(("127.0.0.1", 0), http.server.BaseHTTPRequestHandler)
    port = server.server_port
    server.server_close()
    monkeypatch.setattr(workload, "HEALTH_URL", f"http://127.0.0.1:{port}/health")


def test_get_health_returns_the_document(health_server):
    assert workload.get_health() == {"status": "healthy", "version": "2.4.1"}


def test_get_health_rejects_an_answer_that_is_not_an_object(health_server):
    health_server.answer = (200, b'["not", "an", "object"]')

    with pytest.raises(ValueError, match="unexpected answer"):
        workload.get_health()


def test_wait_for_health_returns_the_document_once_the_service_answers(health_server):
    assert wait_for_health(attempts=1, delay=0) == {"status": "healthy", "version": "2.4.1"}


def test_wait_for_health_gives_up_on_error_answers(health_server):
    health_server.answer = (503, b"{}")

    assert wait_for_health(attempts=2, delay=0) is None


def test_wait_for_health_gives_up_when_nothing_listens(closed_port):
    assert wait_for_health(attempts=2, delay=0) is None
