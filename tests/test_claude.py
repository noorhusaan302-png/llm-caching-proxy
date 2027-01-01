"""Tests for the proxy in front of the Claude API (POST /v1/messages), using a fake API server.
Run from the repo folder:   gcc -O2 -pthread -o proxy main.c -lssl -lcrypto && python3 tests/test_claude.py
"""
import concurrent.futures as cf, json, os, shutil, subprocess, sys, tempfile, time, unittest
sys.path.insert(0, os.path.dirname(__file__))
from mock_anthropic import MockAnthropic
from client import request

PROXY = os.environ.get("PROXY_BIN", "./proxy")
PORT, MOCK_PORT = 8091, 18434
KEY_A = {"x-api-key": "sk-ant-test-AAAA", "anthropic-version": "2023-06-01"}
KEY_B = {"x-api-key": "sk-ant-test-BBBB", "anthropic-version": "2023-06-01"}

def start_proxy(port, upstream, **env):
    """Starts the proxy and returns (process, log_path). The log is kept so tests can read it."""
    with tempfile.NamedTemporaryFile(prefix="proxy-log-", suffix=".txt", delete=False) as log:
        proc = subprocess.Popen([PROXY], stdout=log, stderr=subprocess.STDOUT,
                                env={**os.environ, "PROXY_PORT": str(port), "UPSTREAM": upstream, **env})
    time.sleep(0.5)
    return proc, log.name

def read_file(path):
    with open(path) as f:
        return f.read()

def message(prompt, stream=False, model="claude-mock"):
    body = {"model": model, "max_tokens": 64, "messages": [{"role": "user", "content": prompt}]}
    if stream:
        body["stream"] = True
    return body

def send(prompt, headers=KEY_A, port=PORT, **kw):
    """Returns (status_line, x_cache, body_text)."""
    _, status, h, text = request("/v1/messages", message(prompt, **kw), port=port, headers=headers)
    return status, h.get("x-cache"), text

class ClaudeApiTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.api = MockAnthropic(delay=0.2, port=MOCK_PORT)
        cls.proc, cls.log = start_proxy(PORT, f"127.0.0.1:{MOCK_PORT}")

    @classmethod
    def tearDownClass(cls):
        cls.proc.kill(); cls.proc.wait()
        cls.api.stop()
        os.unlink(cls.log)

    def test_messages_miss_then_hit_is_byte_identical(self):
        s1, c1, t1 = send("what is a mutex?")
        s2, c2, t2 = send("what is a mutex?")
        self.assertIn("200", s1)
        self.assertEqual((c1, c2), ("MISS", "HIT"))
        self.assertEqual(t1, t2)                       # same message id: it really is a replay
        self.assertIn("usage", json.loads(t2))

    def test_replies_tell_the_client_the_connection_closes(self):
        # SDKs keep connections open; without this header they reuse a socket the proxy has closed.
        for _ in range(2):                             # a miss, then a hit
            _, _, h, _ = request("/v1/messages", message("close check"), port=PORT, headers=KEY_A)
            self.assertEqual(h["connection"], "close")

    def test_sdk_client_headers_do_not_bypass_the_cache(self):
        headers = {**KEY_A, "X-Stainless-Lang": "python", "X-Stainless-Retry-Count": "0"}
        _, c1, t1 = send("sdk headers", headers=headers)
        _, c2, t2 = send("sdk headers", headers={**headers, "X-Stainless-Retry-Count": "1"})
        self.assertEqual((c1, c2), ("MISS", "HIT"))
        self.assertEqual(t1, t2)

    def test_claude_headers_are_forwarded(self):
        headers = {**KEY_A, "anthropic-beta": "some-beta-2025-01-01"}
        status, _, _ = send("header check", headers=headers)
        self.assertIn("200", status)
        seen = self.api.last_headers
        self.assertEqual(seen["x-api-key"], KEY_A["x-api-key"])
        self.assertEqual(seen["anthropic-version"], "2023-06-01")
        self.assertEqual(seen["anthropic-beta"], "some-beta-2025-01-01")
        self.assertEqual(seen["host"], f"127.0.0.1:{MOCK_PORT}")

    def test_authorization_bearer_is_forwarded(self):
        headers = {"Authorization": "Bearer test-token", "anthropic-version": "2023-06-01"}
        status, _, _ = send("bearer check", headers=headers)
        self.assertIn("200", status)
        self.assertEqual(self.api.last_headers["authorization"], "Bearer test-token")

    def test_different_api_keys_never_share_an_entry(self):
        _, c1, a1 = send("shared prompt", headers=KEY_A)
        _, c2, b1 = send("shared prompt", headers=KEY_B)
        _, c3, a2 = send("shared prompt", headers=KEY_A)
        _, c4, b2 = send("shared prompt", headers=KEY_B)
        self.assertEqual((c1, c2, c3, c4), ("MISS", "MISS", "HIT", "HIT"))
        self.assertNotEqual(a1, b1)                    # key B got its own answer from upstream
        self.assertEqual((a1, b1), (a2, b2))

    def test_missing_key_is_not_served_from_cache(self):
        send("needs a key")                            # cached for KEY_A
        status, cache, text = send("needs a key", headers={"anthropic-version": "2023-06-01"})
        self.assertIn("401", status)
        self.assertEqual(cache, "MISS")
        self.assertIn("authentication_error", text)

    def test_different_api_version_is_a_different_entry(self):
        _, c1, _ = send("version prompt")
        _, c2, _ = send("version prompt", headers={**KEY_A, "anthropic-version": "2099-01-01"})
        self.assertEqual((c1, c2), ("MISS", "MISS"))

    def test_streaming_is_cached_and_replayed(self):
        _, c1, t1 = send("stream me", stream=True)
        _, c2, t2 = send("stream me", stream=True)
        self.assertEqual((c1, c2), ("MISS", "HIT"))
        self.assertEqual(t1, t2)
        self.assertIn("event: message_stop", t2)
        _, c3, _ = send("stream me")                   # same prompt, not streamed: its own entry
        self.assertEqual(c3, "MISS")

    def _assert_not_cached(self, prompt, **kw):
        before = self.api.calls
        _, c1, _ = send(prompt, **kw)
        _, c2, _ = send(prompt, **kw)
        self.assertEqual((c1, c2), ("MISS", "MISS"))
        self.assertEqual(self.api.calls - before, 2)   # second request reached upstream again

    def test_stream_cut_before_message_stop_is_not_cached(self):
        self._assert_not_cached("__cut_stream__", stream=True)

    def test_stream_ending_in_error_event_is_not_cached(self):
        self._assert_not_cached("__error_mid_stream__", stream=True)

    def test_api_errors_are_not_cached(self):
        self._assert_not_cached("__overloaded__")

    def test_other_endpoints_pass_through(self):
        _, status, h, text = request("/v1/models", method="GET", port=PORT, headers=KEY_A)
        self.assertIn("200", status)
        self.assertEqual(h["x-cache"], "BYPASS")
        self.assertIn("claude-mock", text)
        _, _, h2, _ = request("/v1/messages/count_tokens", message("count me"), port=PORT, headers=KEY_A)
        self.assertEqual(h2["x-cache"], "BYPASS")

    def test_stats_endpoint_counts_hits_and_misses(self):
        def stats():
            _, status, _, text = request("/proxy/stats", method="GET", port=PORT)
            self.assertIn("200", status)
            return json.loads(text)
        before, calls = stats(), self.api.calls
        send("stats prompt"); send("stats prompt"); send("stats prompt")
        after = stats()
        self.assertEqual(after["hits"] - before["hits"], 2)
        self.assertEqual(after["misses"] - before["misses"], 1)
        self.assertEqual(after["entries"] - before["entries"], 1)
        self.assertEqual(self.api.calls - calls, 1)    # the stats calls never reached upstream

    def test_api_key_never_appears_in_the_log(self):
        send("log check", headers=KEY_A)
        send("log check", headers={"Authorization": "Bearer secret-token-xyz", "anthropic-version": "2023-06-01"})
        request('/unknown?token=private-query-token', method='GET', port=PORT)
        log = read_file(self.log)
        self.assertIn("/v1/messages", log)             # the request was logged...
        self.assertNotIn("sk-ant-test", log)           # ...without the credentials
        self.assertNotIn("secret-token-xyz", log)
        self.assertNotIn("private-query-token", log)

@unittest.skipUnless(shutil.which("openssl"), "needs the openssl command to make a test certificate")
class TlsUpstreamTests(unittest.TestCase):
    """HTTPS upstream with a self-signed test certificate. Verification stays on in the proxy:
    the certificate is only accepted when UPSTREAM_CA_FILE points at it."""
    TLS_PORT = 18443

    @classmethod
    def setUpClass(cls):
        cls.dir = tempfile.mkdtemp()
        cls.cert, cls.keyfile = os.path.join(cls.dir, "cert.pem"), os.path.join(cls.dir, "key.pem")
        subprocess.run(["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "1",
                        "-subj", "/CN=localhost", "-addext", "subjectAltName=DNS:localhost",
                        "-keyout", cls.keyfile, "-out", cls.cert], check=True, capture_output=True)
        cls.api = MockAnthropic(delay=0.0, port=cls.TLS_PORT, certfile=cls.cert, keyfile=cls.keyfile)
        cls.procs = []

    @classmethod
    def tearDownClass(cls):
        for proc, log in cls.procs:
            proc.kill(); proc.wait(); os.unlink(log)
        cls.api.stop()
        shutil.rmtree(cls.dir)

    def proxy(self, port, upstream, **env):
        proc, log = start_proxy(port, upstream, **env)
        self.procs.append((proc, log))
        return log

    def test_https_upstream_with_trusted_cert_is_cached(self):
        self.proxy(8092, f"https://localhost:{self.TLS_PORT}", UPSTREAM_CA_FILE=self.cert)
        s1, c1, t1 = send("tls prompt", port=8092)
        s2, c2, t2 = send("tls prompt", port=8092)
        self.assertIn("200", s1)
        self.assertEqual((c1, c2), ("MISS", "HIT"))
        self.assertEqual(t1, t2)
        self.assertEqual(self.api.last_headers["x-api-key"], KEY_A["x-api-key"])
        _, c3, t3 = send("tls stream", port=8092, stream=True)
        _, c4, t4 = send("tls stream", port=8092, stream=True)
        self.assertEqual((c3, c4), ("MISS", "HIT"))
        self.assertEqual(t3, t4)

    def test_parallel_requests_over_tls(self):
        self.proxy(8095, f"https://localhost:{self.TLS_PORT}", UPSTREAM_CA_FILE=self.cert)
        with cf.ThreadPoolExecutor(20) as pool:        # 20 handshakes at once, then 20 hits
            first = list(pool.map(lambda i: send(f"tls parallel {i}", port=8095), range(20)))
            again = list(pool.map(lambda i: send(f"tls parallel {i}", port=8095), range(20)))
        self.assertTrue(all(c == "MISS" for _, c, _ in first))
        self.assertTrue(all(c == "HIT" for _, c, _ in again))
        self.assertEqual([t for _, _, t in first], [t for _, _, t in again])

    def test_tenant_and_credential_isolation_over_tls(self):
        a, b = "a" * 64, "b" * 64
        self.proxy(8096, f"https://localhost:{self.TLS_PORT}", UPSTREAM_CA_FILE=self.cert,
                   PROXY_TENANT_KEYS=','.join((a, b)))
        def call(tenant, key):
            return send("tls tenant isolation", port=8096,
                        headers={**KEY_A, "x-api-key": key, "X-Proxy-Tenant-Key": tenant})
        bodies = {}
        for tenant, key in ((a, "first"), (b, "first"), (a, "second")):
            first = call(tenant, key)
            again = call(tenant, key)
            self.assertEqual((first[1], again[1]), ("MISS", "HIT"))
            self.assertEqual(first[2], again[2])
            bodies[(tenant, key)] = first[2]
        self.assertEqual(len(set(bodies.values())), 3)
        with cf.ThreadPoolExecutor(12) as pool:
            rows = list(pool.map(lambda i: call(a if i % 2 else b, "first"), range(12)))
        self.assertTrue(all(status.startswith("HTTP/1.1 200") and cache == "HIT"
                            for status, cache, _ in rows))
        self.assertTrue(all(row[2] == bodies[(a if i % 2 else b, "first")]
                            for i, row in enumerate(rows)))

    def test_untrusted_cert_is_rejected(self):
        log = self.proxy(8093, f"https://localhost:{self.TLS_PORT}")   # no UPSTREAM_CA_FILE
        before = self.api.calls
        status, _, _ = send("should not arrive", port=8093)
        self.assertIn("502", status)
        self.assertEqual(self.api.calls, before)       # the request (and the API key) was never sent
        self.assertIn("TLS connection", read_file(log))

    def test_cert_for_another_name_is_rejected(self):
        # The certificate is for "localhost" only, so reaching the same server as 127.0.0.1 must fail.
        self.proxy(8094, f"https://127.0.0.1:{self.TLS_PORT}", UPSTREAM_CA_FILE=self.cert)
        before = self.api.calls
        status, _, _ = send("wrong name", port=8094)
        self.assertIn("502", status)
        self.assertEqual(self.api.calls, before)

if __name__ == "__main__":
    unittest.main(verbosity=2)
