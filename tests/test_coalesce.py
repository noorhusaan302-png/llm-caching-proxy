"""Tests for request coalescing: identical requests that arrive while the first one is still
waiting on the model must cause one upstream call, not one each.
Run from the repo folder:   gcc -O2 -pthread -o proxy main.c -lssl -lcrypto && python3 tests/test_coalesce.py

The fake servers can hold their answers back (mock.gate), and the proxy reports how many requests
are waiting (/proxy/stats), so the tests line every request up first instead of relying on timing.
STRESS_SECONDS sets how long the random stress test runs (default 8).
"""
import json, os, random, socket, struct, subprocess, sys, threading, time, unittest
sys.path.insert(0, os.path.dirname(__file__))
from mock_ollama import MockOllama
from mock_anthropic import MockAnthropic

PROXY = os.environ.get("PROXY_BIN", "./proxy")
STRESS_SECONDS = float(os.environ.get("STRESS_SECONDS", "8"))
KEY_A = {"x-api-key": "sk-ant-test-AAAA", "anthropic-version": "2023-06-01"}

def free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]

def raw_request(path, payload, headers=None):
    body = json.dumps(payload).encode()
    extra = "".join(f"{k}: {v}\r\n" for k, v in (headers or {}).items())
    return (f"POST {path} HTTP/1.1\r\nHost: localhost\r\n{extra}"
            f"Content-Type: application/json\r\nContent-Length: {len(body)}\r\n\r\n").encode() + body

def post(port, path, payload, headers=None, timeout=90):
    """One request. Returns {"status", "cache", "text", "wire"}; wire is every byte of the reply
    except the X-Cache line, so a miss and a replay of it compare equal."""
    s = socket.create_connection(("127.0.0.1", port), timeout=timeout)
    data = b""
    try:
        s.sendall(raw_request(path, payload, headers))
        while chunk := s.recv(65536):
            data += chunk
    finally:
        s.close()
    head, _, text = data.partition(b"\r\n\r\n")
    lines = head.decode("latin-1").split("\r\n")
    hdrs = {k.strip().lower(): v.strip() for k, _, v in (l.partition(":") for l in lines[1:])}
    parts = lines[0].split()
    cache = hdrs.get("x-cache")
    wire = data.replace(f"X-Cache: {cache}\r\n".encode(), b"", 1) if cache else data
    return {"status": int(parts[1]) if len(parts) > 1 else 0, "cache": cache,
            "text": text.decode("utf-8", "replace"), "wire": wire}

def stats(port):
    s = socket.create_connection(("127.0.0.1", port), timeout=30)
    data = b""
    try:
        s.sendall(b"GET /proxy/stats HTTP/1.1\r\nHost: localhost\r\n\r\n")
        while chunk := s.recv(65536):
            data += chunk
    finally:
        s.close()
    return json.loads(data.partition(b"\r\n\r\n")[2])

def wait_for(cond, timeout=60, what="condition"):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if cond():
            return
        time.sleep(0.02)
    raise AssertionError(f"timed out waiting for {what}")

def start_proxy(upstream_port, **env):
    port = free_port()
    proc = subprocess.Popen([PROXY], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                            env={**os.environ, "PROXY_PORT": str(port), "UPSTREAM": f"127.0.0.1:{upstream_port}",
                                 # The 64-client herd checks require 63 followers and
                                 # a concurrent stats request to occupy workers.
                                 "PROXY_WORKERS": "128", "CACHE_CAPACITY": "100", **env})
    def up():
        try:
            stats(port); return True
        except OSError:
            return False
    wait_for(up, 30, "the proxy to start")
    return proc, port

class Herd:
    """n threads that all call fn(i) at the same moment."""
    def __init__(self, n, fn):
        self.results = [None] * n
        barrier = threading.Barrier(n)
        def run(i):
            barrier.wait()
            try:
                self.results[i] = fn(i)
            except Exception as e:      # a hang or a reset shows up as a failed test, not a stuck one
                self.results[i] = e
        self.threads = [threading.Thread(target=run, args=(i,), daemon=True) for i in range(n)]
        for t in self.threads: t.start()

    def join(self, timeout=120):
        end = time.monotonic() + timeout
        for t in self.threads:
            t.join(max(0.0, end - time.monotonic()))
        if any(t.is_alive() for t in self.threads):
            raise AssertionError("some requests never finished")
        for r in self.results:
            if isinstance(r, Exception):
                raise r
        return self.results

def generate(prompt, stream):
    return "/api/generate", {"model": "llama3", "prompt": prompt, "stream": stream}, None

def message(prompt, stream=False, headers=KEY_A):
    body = {"model": "claude-mock", "max_tokens": 64, "messages": [{"role": "user", "content": prompt}]}
    if stream:
        body["stream"] = True
    return "/v1/messages", body, headers

def open_socket(port, req, reset_on_close=False):
    """Sends a request and returns the socket without reading the answer."""
    s = socket.create_connection(("127.0.0.1", port), timeout=30)
    if reset_on_close:      # close() then sends a TCP reset, like a client that crashed
        s.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0))
    s.sendall(req)
    return s


class CoalesceTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.ollama = MockOllama(delay=0.1, port=free_port())
        cls.api = MockAnthropic(delay=0.1, port=free_port())
        cls.oproc, cls.oport = start_proxy(cls.ollama.server.server_address[1])
        cls.aproc, cls.aport = start_proxy(cls.api.server.server_address[1])
        cls.extra = []

    @classmethod
    def tearDownClass(cls):
        for proc in [cls.oproc, cls.aproc] + cls.extra:
            proc.kill(); proc.wait()
        cls.ollama.stop(); cls.api.stop()

    def tearDown(self):
        self.ollama.gate.set(); self.api.gate.set()
        for proc in (self.oproc, self.aproc):
            self.assertIsNone(proc.poll(), "the proxy died")

    def proxy(self, mock, **env):
        proc, port = start_proxy(mock.server.server_address[1], **env)
        self.extra.append(proc)
        return port

    def assert_settled(self, port):
        """Nothing in flight and nobody waiting once the requests are over (no leaked entries)."""
        def idle():
            s = stats(port)
            return s["in_flight"] == 0 and s["waiting"] == 0
        wait_for(idle, 30, "in_flight and waiting to return to 0")

    # --- N identical requests at once: one upstream call, N identical answers ---
    def herd(self, port, mock, req, n, prompt, check):
        path, payload, headers = req
        before = stats(port)
        mock.gate.clear()                       # the upstream holds its answer back...
        herd = Herd(n, lambda i: post(port, path, payload, headers))
        try:                                    # ...until all the others are waiting on the first
            wait_for(lambda: stats(port)["waiting"] == n - 1 and mock.calls_by_prompt.get(prompt) == 1,
                     what=f"one request upstream and {n - 1} waiting")
            self.assertEqual(stats(port)["in_flight"], 1)
        finally:
            mock.gate.set()
        results = herd.join()
        self.assertEqual([r["status"] for r in results], [200] * n)
        self.assertEqual(len({r["wire"] for r in results}), 1)        # byte for byte the same answer
        check(results[0]["text"])
        caches = [r["cache"] for r in results]
        self.assertEqual((caches.count("MISS"), caches.count("HIT")), (1, n - 1))
        self.assertEqual(mock.calls_by_prompt[prompt], 1)             # exactly one upstream call
        self.assert_settled(port)
        after = stats(port)
        self.assertEqual(after["misses"] - before["misses"], 1)
        self.assertEqual(after["coalesced"] - before["coalesced"], n - 1)
        self.assertEqual(after["hits"] - before["hits"], 0)
        again = post(port, path, payload, headers)                    # and it is in the cache now
        self.assertEqual((again["cache"], again["wire"]), ("HIT", results[0]["wire"]))
        self.assertEqual(mock.calls_by_prompt[prompt], 1)

    def test_ollama_json_16(self):
        p = "herd json 16"
        self.herd(self.oport, self.ollama, generate(p, False), 16, p, lambda t: self.assertIn(p, json.loads(t)["response"]))

    def test_ollama_json_64(self):
        p = "herd json 64"
        self.herd(self.oport, self.ollama, generate(p, False), 64, p, lambda t: self.assertIn(p, json.loads(t)["response"]))

    def test_ollama_stream_16(self):
        p = "herd stream 16"
        self.herd(self.oport, self.ollama, generate(p, True), 16, p, lambda t: self.assertIn('"done": true', t))

    def test_ollama_stream_64(self):
        p = "herd stream 64"
        self.herd(self.oport, self.ollama, generate(p, True), 64, p, lambda t: self.assertIn('"done": true', t))

    def test_claude_json_16(self):
        p = "claude herd json 16"
        self.herd(self.aport, self.api, message(p), 16, p, lambda t: self.assertIn(p, json.loads(t)["content"][0]["text"]))

    def test_claude_json_64(self):
        p = "claude herd json 64"
        self.herd(self.aport, self.api, message(p), 64, p, lambda t: self.assertIn(p, json.loads(t)["content"][0]["text"]))

    def test_claude_stream_16(self):
        p = "claude herd stream 16"
        self.herd(self.aport, self.api, message(p, stream=True), 16, p, lambda t: self.assertIn("event: message_stop", t))

    def test_claude_stream_64(self):
        p = "claude herd stream 64"
        self.herd(self.aport, self.api, message(p, stream=True), 64, p, lambda t: self.assertIn("event: message_stop", t))

    # --- requests that differ are never merged ---
    def test_different_bodies_are_not_coalesced(self):
        n, before = 16, stats(self.aport)
        prompts = [f"different body {i}" for i in range(n)]
        self.api.gate.clear()
        herd = Herd(n, lambda i: post(self.aport, *message(prompts[i])))
        try:        # all 16 are upstream at the same time, none of them waiting on another
            wait_for(lambda: all(self.api.calls_by_prompt.get(p) == 1 for p in prompts), what="16 upstream calls")
            self.assertEqual(stats(self.aport)["waiting"], 0)
        finally:
            self.api.gate.set()
        results = herd.join()
        for p, r in zip(prompts, results):
            self.assertEqual((r["status"], r["cache"]), (200, "MISS"))
            self.assertIn(p, json.loads(r["text"])["content"][0]["text"])   # each got its own answer
        self.assert_settled(self.aport)
        after = stats(self.aport)
        self.assertEqual(after["coalesced"] - before["coalesced"], 0)
        self.assertEqual(after["misses"] - before["misses"], n)

    def test_different_api_keys_are_not_coalesced(self):
        n, p, before = 8, "same body, different keys", stats(self.aport)
        keys = [{"x-api-key": f"sk-ant-test-key-{i}", "anthropic-version": "2023-06-01"} for i in range(n)]
        self.api.gate.clear()
        herd = Herd(n, lambda i: post(self.aport, *message(p, headers=keys[i])))
        try:
            wait_for(lambda: self.api.calls_by_prompt.get(p) == n, what="one upstream call per key")
            self.assertEqual(stats(self.aport)["waiting"], 0)
        finally:
            self.api.gate.set()
        results = herd.join()
        self.assertEqual([(r["status"], r["cache"]) for r in results], [(200, "MISS")] * n)
        self.assertEqual(len({json.loads(r["text"])["id"] for r in results}), n)   # nobody got another key's answer
        self.assert_settled(self.aport)
        self.assertEqual(stats(self.aport)["coalesced"] - before["coalesced"], 0)
        self.assertEqual(self.api.calls_by_prompt[p], n)

    def test_same_body_stream_and_json_are_not_coalesced(self):
        p = "stream and json"
        self.api.gate.clear()
        herd = Herd(2, lambda i: post(self.aport, *message(p, stream=bool(i))))
        try:
            wait_for(lambda: self.api.calls_by_prompt.get(p) == 2, what="two upstream calls")
        finally:
            self.api.gate.set()
        a, b = herd.join()
        self.assertEqual((a["cache"], b["cache"]), ("MISS", "MISS"))
        self.assertIn("event: message_stop", b["text"])
        self.assert_settled(self.aport)

    # --- the first request fails: the others must recover, without a stampede ---
    def flaky(self, prompt, stream, n=16):
        """The upstream fails the first call for `prompt` and answers the later ones."""
        port, before = self.aport, stats(self.aport)
        self.api.gate.clear()
        herd = Herd(n, lambda i: post(port, *message(prompt, stream=stream)))
        try:
            wait_for(lambda: stats(port)["waiting"] == n - 1, what="everyone to be waiting")
        finally:
            self.api.gate.set()
        results = herd.join()
        self.assert_settled(port)
        # One call failed, one more answered everybody else: 2 upstream calls, not n.
        self.assertEqual(self.api.calls_by_prompt[prompt], 2)
        after = stats(port)
        self.assertEqual(after["misses"] - before["misses"], 2)
        self.assertEqual(after["coalesced"] - before["coalesced"], n - 2)
        return results

    def test_leader_gets_500_followers_recover(self):
        p = "__flaky_500__ a"
        results = self.flaky(p, False)
        failed = [r for r in results if r["status"] == 500]
        good = [r for r in results if r["status"] == 200]
        self.assertEqual((len(failed), len(good)), (1, 15))       # only the first request saw the error
        self.assertEqual(failed[0]["cache"], "MISS")
        self.assertEqual(len({r["wire"] for r in good}), 1)
        self.assertIn(p, json.loads(good[0]["text"])["content"][0]["text"])
        self.assertEqual(sorted(r["cache"] for r in good), ["HIT"] * 14 + ["MISS"])

    def test_leader_body_cut_followers_recover(self):
        p = "__flaky_cut__ json"
        results = self.flaky(p, False)
        whole = []
        for r in results:
            self.assertEqual(r["status"], 200)
            try:
                whole.append((json.loads(r["text"])["content"][0]["text"], r))
            except ValueError:
                self.assertEqual(r["cache"], "MISS")              # the cut-off body went to the first request only
        self.assertEqual(len(whole), 15)
        self.assertEqual(len({r["wire"] for _, r in whole}), 1)
        self.assertIn(p, whole[0][0])

    def test_leader_stream_cut_followers_recover(self):
        p = "__flaky_cut__ stream"
        results = self.flaky(p, True)
        whole = [r for r in results if "event: message_stop" in r["text"]]
        cut = [r for r in results if "event: message_stop" not in r["text"]]
        self.assertEqual((len(whole), len(cut)), (15, 1))
        self.assertEqual(cut[0]["cache"], "MISS")
        self.assertEqual(len({r["wire"] for r in whole}), 1)

    def test_upstream_that_always_fails_answers_everyone_once(self):
        n, p, port = 16, "__always_500__ a", self.aport
        before = stats(port)
        self.api.gate.clear()
        herd = Herd(n, lambda i: post(port, *message(p)))
        try:
            wait_for(lambda: stats(port)["waiting"] == n - 1, what="everyone to be waiting")
        finally:
            self.api.gate.set()
        results = herd.join()                                     # nobody hangs
        self.assertEqual([r["status"] for r in results], [529] * n)   # everyone got the upstream's own error
        self.assertEqual([r["cache"] for r in results], ["MISS"] * n)
        self.assert_settled(port)
        self.assertEqual(self.api.calls_by_prompt[p], n)          # one call per request, never more
        self.assertEqual(stats(port)["coalesced"] - before["coalesced"], 0)

    def test_stalled_leader_times_out_and_followers_recover(self):
        # The first upstream call hangs for 4 s. Followers wait 0.5 s, then one of them asks again.
        n, p = 8, "__flaky_stall__ a"
        self.api.stall = 4.0
        port = self.proxy(self.api, COALESCE_TIMEOUT_MS="500")
        leader = Herd(1, lambda i: post(port, *message(p)))
        wait_for(lambda: self.api.calls_by_prompt.get(p) == 1, what="the first call to reach upstream")
        start = time.monotonic()
        def timed(i):
            r = post(port, *message(p))
            r["seconds"] = time.monotonic() - start
            return r
        followers = Herd(n - 1, timed).join()
        self.assertEqual([r["status"] for r in followers], [200] * (n - 1))
        self.assertLess(max(r["seconds"] for r in followers), 3.0)    # answered while the first call still hangs
        self.assertEqual(len({r["wire"] for r in followers}), 1)
        self.assertEqual(self.api.calls_by_prompt[p], 2)              # the stalled call + one more, not n
        first = leader.join()[0]                                      # the stalled request still gets its answer
        self.assertEqual(first["status"], 200)
        self.assertIn(p, json.loads(first["text"])["content"][0]["text"])
        self.assert_settled(port)
        self.assertEqual(self.api.calls_by_prompt[p], 2)

    # --- clients that go away ---
    def test_follower_disconnect_does_not_break_leader_or_leak(self):
        p, port = "follower leaves", self.aport
        req = raw_request(*message(p))
        self.api.gate.clear()
        try:
            leader = Herd(1, lambda i: post(port, *message(p)))
            wait_for(lambda: self.api.calls_by_prompt.get(p) == 1, what="the leader to reach upstream")
            stayer = Herd(1, lambda i: post(port, *message(p)))
            closer = open_socket(port, req)                       # will close normally
            crasher = open_socket(port, req, reset_on_close=True) # will reset the connection
            wait_for(lambda: stats(port)["waiting"] == 3, what="three followers")
            closer.close(); crasher.close()
            # The reset is noticed while waiting; that follower stops waiting right away.
            wait_for(lambda: stats(port)["waiting"] <= 2, 10, "the reset follower to stop waiting")
            self.assertEqual(stats(port)["in_flight"], 1)
        finally:
            self.api.gate.set()
        a, b = leader.join()[0], stayer.join()[0]
        self.assertEqual((a["status"], a["cache"], b["status"], b["cache"]), (200, "MISS", 200, "HIT"))
        self.assertEqual(a["wire"], b["wire"])
        self.assertEqual(self.api.calls_by_prompt[p], 1)
        self.assert_settled(port)

    def test_leader_disconnect_followers_still_get_the_answer(self):
        for label, reset in (("closed", False), ("reset", True)):
            p, port = f"leader leaves ({label})", self.aport
            self.api.gate.clear()
            try:
                leader = open_socket(port, raw_request(*message(p)), reset_on_close=reset)
                wait_for(lambda: self.api.calls_by_prompt.get(p) == 1, what="the leader to reach upstream")
                herd = Herd(5, lambda i: post(port, *message(p)))
                wait_for(lambda: stats(port)["waiting"] == 5, what="five followers")
                leader.close()
            finally:
                self.api.gate.set()
            results = herd.join()
            self.assertEqual([(r["status"], r["cache"]) for r in results], [(200, "HIT")] * 5)
            self.assertEqual(len({r["wire"] for r in results}), 1)
            self.assertIn(p, json.loads(results[0]["text"])["content"][0]["text"])
            self.assertEqual(self.api.calls_by_prompt[p], 1)      # the call was not thrown away and redone
            self.assert_settled(port)

    def test_lone_request_whose_client_resets_is_still_not_cached(self):
        # Unchanged behavior: with nobody waiting, a client that goes away ends the upstream call.
        p, port = "alone and leaving", self.aport
        self.api.gate.clear()
        try:
            s = open_socket(port, raw_request(*message(p)), reset_on_close=True)
            wait_for(lambda: self.api.calls_by_prompt.get(p) == 1, what="the request to reach upstream")
            s.close()
            time.sleep(0.2)
        finally:
            self.api.gate.set()
        self.assert_settled(port)
        r = post(port, *message(p))
        self.assertEqual((r["status"], r["cache"]), (200, "MISS"))
        self.assertEqual(self.api.calls_by_prompt[p], 2)

    # --- the switch ---
    def test_coalesce_off_sends_every_request_upstream(self):
        n, p = 16, "switch off"
        port = self.proxy(self.api, COALESCE="0")
        self.api.gate.clear()
        herd = Herd(n, lambda i: post(port, *message(p)))
        try:
            wait_for(lambda: self.api.calls_by_prompt.get(p) == n, what="16 upstream calls")
            self.assertEqual((stats(port)["waiting"], stats(port)["in_flight"]), (0, 0))
        finally:
            self.api.gate.set()
        results = herd.join()
        self.assertEqual([(r["status"], r["cache"]) for r in results], [(200, "MISS")] * n)
        s = stats(port)
        self.assertEqual((s["misses"], s["coalesced"], s["in_flight"], s["waiting"]), (n, 0, 0, 0))

    # --- random stress: many clients, few keys, an upstream that fails at random ---
    def test_stress_random_failures(self):
        # "__chaos__" prompts make the fake API answer, return a 500, cut the body or stall, at
        # random. Clients also give up at random. A tiny cache and a short wait keep every path busy.
        self.api.stall = 0.6
        port = self.proxy(self.api, CACHE_CAPACITY="4", COALESCE_TIMEOUT_MS="300")
        proc = self.extra[-1]
        calls_before = sum(v for k, v in self.api.calls_by_prompt.items() if k.startswith("__chaos__"))
        start, lock = time.monotonic(), threading.Lock()
        seen = {"requests": 0, "ok": 0, "hit": 0, "error": 0, "cut": 0, "abandoned": 0}
        problems = []

        def worker(seed):
            rng = random.Random(seed)
            while (elapsed := time.monotonic() - start) < STRESS_SECONDS:
                # 6 keys at a time, replaced by new (cold) ones twice a second
                p = f"__chaos__ {int(elapsed * 2)}-{rng.randrange(3)}"
                stream = rng.random() < 0.5
                req = message(p, stream=stream)
                with lock: seen["requests"] += 1
                if rng.random() < 0.1:                         # a client that gives up early
                    s = open_socket(port, raw_request(*req), reset_on_close=rng.random() < 0.5)
                    time.sleep(rng.random() * 0.05)
                    s.close()
                    with lock: seen["abandoned"] += 1
                    continue
                r = post(port, *req)
                if stream:
                    whole = "event: message_stop" in r["text"]
                else:
                    try:
                        whole = p in json.loads(r["text"])["content"][0]["text"]
                    except (ValueError, KeyError):
                        whole = False
                with lock:
                    if r["status"] == 500: seen["error"] += 1
                    elif r["status"] == 200 and whole: seen["ok"] += 1
                    elif r["status"] == 200: seen["cut"] += 1
                    if r["cache"] == "HIT": seen["hit"] += 1
                    # Errors and cut-off bodies may only ever reach the request that made the call.
                    if r["status"] not in (200, 500) or (r["cache"] == "HIT" and not (r["status"] == 200 and whole)):
                        problems.append((p, stream, r["status"], r["cache"], r["text"][:200]))
                    # A replayed answer must be for this exact request (right prompt, right format).
                    if r["cache"] == "HIT" and stream != ("event: message_start" in r["text"]):
                        problems.append((p, stream, "wrong format", r["text"][:200]))
                    if r["cache"] == "HIT" and stream and json.dumps(p.split()[-1])[1:-1] not in r["text"]:
                        problems.append((p, stream, "wrong prompt", r["text"][:200]))

        threads = [threading.Thread(target=worker, args=(i,), daemon=True) for i in range(24)]
        for t in threads: t.start()
        for t in threads: t.join(STRESS_SECONDS + 120)
        self.assertFalse(any(t.is_alive() for t in threads), "a request hung")
        self.assertEqual(problems[:5], [])
        self.assertIsNone(proc.poll(), "the proxy died")
        self.assert_settled(port)
        s = stats(port)
        calls = sum(v for k, v in self.api.calls_by_prompt.items() if k.startswith("__chaos__")) - calls_before
        print(f"\n  stress: {seen} upstream calls {calls} proxy stats {s}", flush=True)
        self.assertGreater(seen["ok"], 0)
        self.assertGreater(s["coalesced"], 0)
        self.assertLessEqual(calls, seen["requests"])             # never more upstream calls than requests
        self.assertEqual(calls, s["misses"])                      # and the proxy counted every one of them

if __name__ == "__main__":
    unittest.main(verbosity=2)
