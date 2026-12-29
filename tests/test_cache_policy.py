"""Integration coverage for cache policies with isolated loopback ports."""
import concurrent.futures
import json
import os
import socket
import subprocess
import time
import unittest

from client import ask, request
from mock_ollama import MockOllama


class CachePolicyTests(unittest.TestCase):
    def start(self, vary_by_call=False, **settings):
        upstream = MockOllama(delay=0.12, port=0, vary_by_call=vary_by_call)
        self.addCleanup(upstream.stop)
        with socket.socket() as listener:
            listener.bind(("127.0.0.1", 0))
            self.port = listener.getsockname()[1]
        env = {**os.environ, "PROXY_PORT": str(self.port),
               "UPSTREAM": f"127.0.0.1:{upstream.server.server_port}",
               "CACHE_TRUSTED_LOCAL": "1", **settings}
        process = subprocess.Popen([os.path.abspath(os.environ.get("PROXY_BIN", "./proxy"))],
                                   env=env, stdout=subprocess.DEVNULL)
        self.process = process
        def stop():
            if process.poll() is None:
                process.terminate()
            process.wait(timeout=5)
        self.addCleanup(stop)
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            try:
                with socket.create_connection(("127.0.0.1", self.port), timeout=0.1):
                    return upstream
            except OSError:
                time.sleep(0.02)
        self.fail("proxy did not start")

    def ask(self, prompt):
        return ask(prompt, port=self.port)

    def test_cache_disabled_by_default(self):
        upstream = self.start(CACHE_TRUSTED_LOCAL="0")
        self.assertEqual([self.ask("same")[2] for _ in range(2)], ["BYPASS", "BYPASS"])
        self.assertEqual(upstream.calls, 2)

    def test_tenant_namespaces_anonymous_credentials_and_concurrency(self):
        upstream = self.start(vary_by_call=True, PROXY_TENANT_KEYS="a" * 64 + "," + "b" * 64)
        def call(tenant=None, auth=None, prompt="tenant"):
            from http.client import HTTPConnection
            headers = {"Content-Type": "application/json"}
            if tenant is not None: headers["X-Proxy-Tenant-Key"] = tenant
            if auth is not None: headers["Authorization"] = auth
            conn = HTTPConnection("127.0.0.1", self.port, timeout=5)
            try:
                conn.request("POST", "/api/generate", json.dumps({"model":"llama3", "prompt":prompt, "stream":False}), headers)
                response = conn.getresponse()
                return response.status, response.getheader("X-Cache"), response.read()
            finally:
                conn.close()
        a, b = "a" * 64, "b" * 64
        first_a = call(a)
        self.assertEqual(first_a[1], "MISS")
        self.assertEqual(call(a)[1:], ("HIT", first_a[2]))
        first_b = call(b)
        self.assertEqual(first_b[1], "MISS")
        self.assertNotEqual(first_a[2], first_b[2])
        self.assertEqual(call(b)[1:], ("HIT", first_b[2]))
        self.assertEqual([call()[1] for _ in range(2)], ["BYPASS", "BYPASS"])
        self.assertEqual([call(a, credential)[1] for credential in ("Bearer one", "Bearer two")], ["BYPASS", "BYPASS"])
        self.assertEqual(call("c" * 64)[0], 401)
        before = upstream.calls
        with concurrent.futures.ThreadPoolExecutor(12) as pool:
            result = list(pool.map(call, [a, b] * 6))
        self.assertTrue(all(row[1] == "HIT" for row in result))
        self.assertTrue(all(row[2] == (first_a[2] if index % 2 == 0 else first_b[2]) for index, row in enumerate(result)))
        self.assertEqual(upstream.calls, before)
        with concurrent.futures.ThreadPoolExecutor(12) as pool:
            cold = list(pool.map(lambda tenant: call(tenant, prompt="cold"), [a, b] * 6))
        self.assertEqual(upstream.calls - before, 2)
        self.assertEqual(sum(row[1] == "MISS" for row in cold), 2)
        self.assertEqual(len({row[2] for row in cold[::2]}), 1)
        self.assertEqual(len({row[2] for row in cold[1::2]}), 1)
        self.assertNotEqual(cold[0][2], cold[1][2])

    def test_identical_concurrent_misses_coalesce(self):
        upstream = self.start()
        with concurrent.futures.ThreadPoolExecutor(12) as pool:
            rows = list(pool.map(self.ask, ["same"] * 12))
        self.assertEqual(upstream.calls, 1)
        self.assertEqual(sum(row[2] == "MISS" for row in rows), 1)
        self.assertEqual(sum(row[2] == "HIT" for row in rows), 11)
        self.assertTrue(all(row[3] == rows[0][3] for row in rows))

    def test_entry_expires_despite_recent_hit(self):
        upstream = self.start(CACHE_TTL_SECONDS="1")
        self.assertEqual(self.ask("expiry")[2], "MISS")
        self.assertEqual(self.ask("expiry")[2], "HIT")
        time.sleep(1.1)
        self.assertEqual(self.ask("expiry")[2], "MISS")
        self.assertEqual(upstream.calls, 2)

    def test_byte_budget_evicts_resident_entries(self):
        self.start(CACHE_MAX_BYTES="650")
        first, second = "a" * 85, "b" * 85
        self.assertEqual(self.ask(first)[2], "MISS")
        self.assertEqual(self.ask(first)[2], "HIT")
        self.assertEqual(self.ask(second)[2], "MISS")
        self.assertEqual(self.ask(second)[2], "HIT")
        self.assertEqual(self.ask(first)[2], "MISS")

    def test_unknown_identity_header_never_uses_shared_cache(self):
        upstream = self.start()
        payload = b'{"model":"llama3","prompt":"same identity key","stream":false}'
        for identity in (b"tenant-one", b"tenant-two"):
            with socket.create_connection(("127.0.0.1", self.port), timeout=3) as conn:
                conn.sendall(b"POST /api/generate HTTP/1.1\r\nHost: localhost\r\nX-Tenant-ID: " +
                             identity + b"\r\nContent-Length: " + str(len(payload)).encode() +
                             b"\r\n\r\n" + payload)
                chunks = bytearray()
                while part := conn.recv(65536):
                    chunks.extend(part)
            self.assertIn(b"X-Cache: BYPASS", chunks)
        self.assertEqual(upstream.calls, 2)

    def test_model_options_are_part_of_the_key(self):
        upstream = self.start()
        for temperature, expected in [(0, "MISS"), (1, "MISS"), (0, "HIT")]:
            _, status, headers, _ = request("/api/generate", {
                "model": "llama3", "prompt": "same", "stream": False,
                "options": {"temperature": temperature},
            }, port=self.port)
            self.assertIn("200", status)
            self.assertEqual(headers["x-cache"], expected)
        self.assertEqual(upstream.calls, 2)

    def test_split_status_line_and_invalid_upstream(self):
        upstream = self.start()
        self.assertEqual(self.ask("split-status-test")[2], "MISS")
        self.assertEqual(self.ask("split-status-test")[2], "HIT")
        for _ in range(2):
            self.assertIn("502", self.ask("invalid-status-test")[1])
        self.assertEqual(upstream.calls, 3)

    def test_upstream_timeout_releases_waiters_and_recovers(self):
        upstream = self.start(IO_TIMEOUT_SECONDS="1")
        with concurrent.futures.ThreadPoolExecutor(2) as pool:
            results = list(pool.map(self.ask, ["slow-upstream-test"] * 2))
        self.assertTrue(all(any(code in row[1] for code in ("502", "503")) for row in results))
        self.assertEqual(self.ask("healthy")[2], "MISS")
        self.assertEqual(self.ask("healthy")[2], "HIT")
        self.assertGreaterEqual(upstream.calls, 2)

    def test_queue_overload_recovers(self):
        upstream = self.start(PROXY_WORKERS="1", PROXY_QUEUE="1", IO_TIMEOUT_SECONDS="2")
        with concurrent.futures.ThreadPoolExecutor(1) as executor:
            active = executor.submit(self.ask, "slow-upstream-test")
            deadline = time.monotonic() + 1
            while upstream.calls == 0 and time.monotonic() < deadline:
                time.sleep(0.01)
            self.assertEqual(upstream.calls, 1)
            with socket.create_connection(("127.0.0.1", self.port), timeout=3) as queued:
                queued.sendall(b"GET /healthz HTTP/1.1\r\nHost: localhost\r\n\r\n")
                with socket.create_connection(("127.0.0.1", self.port), timeout=3) as excess:
                    self.assertIn(b"503", excess.recv(1024))
                self.assertIn(b"200 OK", queued.recv(1024))
            self.assertIn("502", active.result()[1])
        _, status, _, metrics = request("/metrics", method="GET", port=self.port)
        self.assertIn("200", status)
        import json
        data = json.loads(metrics)
        self.assertEqual(data["overloaded"], 1)
        self.assertEqual(data["queued"], 0)

    def test_overload_slow_incomplete_request_receives_503_and_fin(self):
        upstream = self.start(PROXY_WORKERS="1", PROXY_QUEUE="1", IO_TIMEOUT_SECONDS="2")
        with concurrent.futures.ThreadPoolExecutor(1) as executor:
            active = executor.submit(self.ask, "slow-upstream-test")
            deadline = time.monotonic() + 1
            while upstream.calls == 0 and time.monotonic() < deadline:
                time.sleep(0.01)
            self.assertEqual(upstream.calls, 1)
            with socket.create_connection(("127.0.0.1", self.port), timeout=3) as queued:
                queued.sendall(b"GET /healthz HTTP/1.1\r\nHost: localhost\r\n\r\n")
                time.sleep(0.03)
                with socket.create_connection(("127.0.0.1", self.port), timeout=3) as excess:
                    excess.sendall(b"POST /api/generate HTTP/1.1\r\nHost: local")
                    response = excess.recv(1024)
                    self.assertIn(b"503 Service Unavailable", response)
                    excess.sendall(b"host\r\nContent-Length: 100\r\n\r\npartial")
                    excess.shutdown(socket.SHUT_WR)
                    self.assertEqual(excess.recv(1024), b"")
                with socket.create_connection(("127.0.0.1", self.port), timeout=3) as half_closed:
                    half_closed.sendall(b"POST /api/generate HTTP/1.1\r\nHost: incomplete")
                    half_closed.shutdown(socket.SHUT_WR)
                    chunks = bytearray()
                    while part := half_closed.recv(1024): chunks.extend(part)
                    self.assertIn(b"503 Service Unavailable", chunks)
                self.assertIn(b"200 OK", queued.recv(1024))
            self.assertIn("502", active.result()[1])

    def test_invalid_header_field_is_rejected(self):
        upstream = self.start()
        with socket.create_connection(("127.0.0.1", self.port), timeout=3) as conn:
            conn.sendall(b"GET /api/tags HTTP/1.1\r\nHost: localhost\r\nInvalid Name: value\r\n\r\n")
            self.assertIn(b"400 Bad Request", conn.recv(1024))
        self.assertEqual(upstream.calls, 0)

    def test_duplicate_host_is_rejected(self):
        upstream = self.start()
        with socket.create_connection(("127.0.0.1", self.port), timeout=3) as conn:
            conn.sendall(b"GET /api/tags HTTP/1.1\r\nHost: one\r\nHost: two\r\n\r\n")
            self.assertIn(b"400 Bad Request", conn.recv(1024))
        self.assertEqual(upstream.calls, 0)

    def test_fragmented_valid_request(self):
        self.start()
        with socket.create_connection(("127.0.0.1", self.port), timeout=3) as conn:
            conn.sendall(b"GET /healthz HTTP/1.1\r\nHost: local")
            time.sleep(0.03)
            conn.sendall(b"host\r\n\r\n")
            self.assertIn(b"200 OK", conn.recv(1024))

    def test_chunked_stream_is_relayed_without_caching(self):
        from http.client import HTTPConnection
        upstream = self.start()
        for _ in range(2):
            conn = HTTPConnection("127.0.0.1", self.port, timeout=3)
            try:
                conn.request("POST", "/api/generate", '{"prompt":"chunked-protocol-test"}')
                response = conn.getresponse()
                self.assertEqual(response.status, 200)
                self.assertEqual(response.getheader("X-Cache"), "BYPASS")
                self.assertEqual(response.read(), b"{}")
            finally:
                conn.close()
        self.assertEqual(upstream.calls, 2)

    def test_clean_shutdown_after_request(self):
        self.start()
        self.assertEqual(self.ask("drain")[2], "MISS")
        self.process.terminate()
        self.assertEqual(self.process.wait(timeout=3), 0)

    def test_oversized_entry_never_cached(self):
        self.start(CACHE_MAX_BYTES="1")
        self.assertEqual([self.ask("large")[2] for _ in range(2)], ["MISS", "MISS"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
