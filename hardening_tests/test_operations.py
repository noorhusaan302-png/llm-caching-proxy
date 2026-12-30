"""Release-gate coverage: resource limits, connection teardown, shutdown, health and logs."""
import json
import os
import resource
import signal
import socket
import subprocess
import tempfile
import time
import unittest

from client import ask, request
from mock_ollama import MockOllama


def free_port():
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        return listener.getsockname()[1]


def read_all(conn):
    data = bytearray()
    while part := conn.recv(65536):
        data.extend(part)
    return bytes(data)


class OperationsTests(unittest.TestCase):
    def start(self, delay=0.05, upstream_port=None, fd_limit=None, **settings):
        upstream = None
        if upstream_port is None:
            upstream = MockOllama(delay=delay, port=0)
            self.addCleanup(upstream.stop)
            upstream_port = upstream.server.server_port
        self.port = free_port()
        log = tempfile.TemporaryFile(mode="w+t")
        self.addCleanup(log.close)
        self.log = log

        def limit():
            hard = resource.getrlimit(resource.RLIMIT_NOFILE)[1]
            resource.setrlimit(resource.RLIMIT_NOFILE, (fd_limit, hard))

        process = subprocess.Popen(
            [os.path.abspath(os.environ.get("PROXY_BIN", "./proxy"))],
            env={**os.environ, "PROXY_PORT": str(self.port), "UPSTREAM": f"127.0.0.1:{upstream_port}",
                 "CACHE_TRUSTED_LOCAL": "1", **settings},
            stdout=subprocess.DEVNULL, stderr=log, preexec_fn=limit if fd_limit else None)
        self.process = process

        def stop():
            if process.poll() is None:
                process.terminate()
            try:
                process.wait(timeout=10)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait()
            log.seek(0)
            text = log.read()
            for marker in ("AddressSanitizer", "ThreadSanitizer", "runtime error:", "LeakSanitizer"):
                self.assertNotIn(marker, text)
        self.addCleanup(stop)
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            try:
                with socket.create_connection(("127.0.0.1", self.port), timeout=0.2):
                    return upstream
            except OSError:
                if process.poll() is not None:
                    break
                time.sleep(0.02)
        log.seek(0)
        self.fail("proxy did not start: " + log.read())

    def connect(self):
        conn = socket.create_connection(("127.0.0.1", self.port), timeout=5)
        self.addCleanup(conn.close)
        return conn

    def health(self):
        return request("/healthz", method="GET", port=self.port, timeout=5)[1]

    def saturate(self, **settings):
        """One busy worker and one queued socket, so the next connection is rejected."""
        upstream = self.start(PROXY_WORKERS="1", PROXY_QUEUE="1", **settings)
        # The startup probe may still occupy the one-slot queue, so wait for a 200.
        deadline = time.monotonic() + 5
        while "200" not in self.health():
            self.assertLess(time.monotonic(), deadline, "proxy never became idle")
            time.sleep(0.02)
        busy = self.connect()
        busy.sendall(b"POST /api/generate HTTP/1.1\r\nHost: localhost\r\n")
        time.sleep(0.1)
        queued = self.connect()
        time.sleep(0.1)
        return upstream, busy, queued

    def test_starts_and_serves_with_256_descriptors(self):
        self.start(fd_limit=256)
        self.assertIn("200", self.health())

    def test_survives_descriptor_exhaustion(self):
        self.start(fd_limit=32, PROXY_WORKERS="2", PROXY_QUEUE="64", IO_TIMEOUT_SECONDS="1")
        idle = []
        for _ in range(60):
            try:
                idle.append(socket.create_connection(("127.0.0.1", self.port), timeout=0.3))
            except OSError:
                break
        time.sleep(0.5)
        self.assertIsNone(self.process.poll(), "accept failure must not end the server")
        for conn in idle:
            conn.close()
        time.sleep(1.5)
        self.assertIn("200", self.health())

    def test_late_upload_after_rejection_is_not_reset(self):
        self.saturate()
        conn = self.connect()
        conn.sendall(b"POST /api/generate HTTP/1.1\r\nHost: localhost\r\nContent-Length: 10\r\n\r\n")
        self.assertIn(b"503", conn.recv(1024))
        time.sleep(0.6)  # slower than the former 250 ms drain window
        conn.sendall(b"01234")
        time.sleep(0.1)
        conn.sendall(b"56789")
        self.assertEqual(conn.recv(1024), b"")

    def test_oversized_body_rejection_is_readable(self):
        self.start()
        conn = self.connect()
        size = 9 * 1024 * 1024
        conn.sendall(f"POST /api/generate HTTP/1.1\r\nHost: localhost\r\nContent-Length: {size}\r\n\r\n".encode())
        conn.sendall(b"x" * size)
        self.assertIn(b"413 Payload Too Large", read_all(conn))

    def test_shutdown_finishes_active_and_queued_requests(self):
        upstream = self.start(delay=0.6, PROXY_WORKERS="1", PROXY_QUEUE="4")
        conns = []
        for index in range(2):
            body = json.dumps({"model": "m", "prompt": f"drain {index}", "stream": False}).encode()
            conn = self.connect()
            conn.sendall(b"POST /api/generate HTTP/1.1\r\nHost: localhost\r\nContent-Length: " +
                         str(len(body)).encode() + b"\r\n\r\n" + body)
            conns.append(conn)
        time.sleep(0.2)
        self.process.send_signal(signal.SIGTERM)
        for conn in conns:
            self.assertIn(b"200 OK", read_all(conn))
        self.assertEqual(self.process.wait(timeout=5), 0)
        self.assertEqual(upstream.calls, 2)

    def test_shutdown_is_bounded_by_deadline(self):
        self.start(SHUTDOWN_TIMEOUT_SECONDS="1", IO_TIMEOUT_SECONDS="60", PROXY_WORKERS="1")
        self.connect()  # idle client pins the only worker
        time.sleep(0.2)
        started = time.monotonic()
        self.process.terminate()
        self.assertEqual(self.process.wait(timeout=5), 1)
        self.assertLess(time.monotonic() - started, 3)

    def test_readiness_tracks_the_upstream(self):
        upstream = self.start()
        self.assertIn("200", request("/readyz", method="GET", port=self.port)[1])
        upstream.stop()
        self.assertIn("503", request("/readyz", method="GET", port=self.port)[1])
        self.assertIn("200", self.health())

    def test_request_logs_are_json_without_secrets_or_prompts(self):
        key = "d" * 64
        self.start(LOG_REQUESTS="1", CACHE_TRUSTED_LOCAL="0", PROXY_TENANT_KEYS=key)
        payload = {"model": "m", "prompt": "private-prompt-text", "stream": False}
        for _ in range(2):
            request("/api/generate", payload, port=self.port, tenant_key=key)
        request("/api/generate", payload, port=self.port, tenant_key="e" * 64)
        request('/unknown?token="secret-query', method="GET", port=self.port)
        self.process.terminate()
        self.process.wait(timeout=5)
        self.log.seek(0)
        text = self.log.read()
        rows = [json.loads(line) for line in text.splitlines()]
        requests = [row for row in rows if row["event"] == "request"]
        self.assertEqual([(row["status"], row["cache"]) for row in requests],
                         [(200, "MISS"), (200, "HIT"), (401, "NONE"), (404, "BYPASS")])
        self.assertIn("shutdown_complete", [row["event"] for row in rows])
        for secret in (key, "e" * 64, "private-prompt-text", "secret-query"):
            self.assertNotIn(secret, text)


if __name__ == "__main__":
    unittest.main(verbosity=2)
