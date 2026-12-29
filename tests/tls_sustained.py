"""Local TLS staging check against a mock upstream. Needs Docker and openssl.

Usage: python3 tests/tls_integration.py   (from the repository root)
Creates throwaway certificates and tenant keys in a temporary directory, starts
compose.tls.yaml on 127.0.0.1:8443, and removes the stack afterwards.
"""
import json, os, secrets, ssl, subprocess, sys, tempfile, time, concurrent.futures, threading, collections
from http.client import HTTPSConnection
from pathlib import Path
from mock_ollama import MockOllama

PROJECT = "noor-rc-tls"

def run(*args, **kwargs):
    return subprocess.run(args, check=True, capture_output=True, text=True, **kwargs).stdout

def make_ca(folder, name):
    run("openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "2", "-subj", f"/CN={name}",
        "-addext", "basicConstraints=critical,CA:TRUE", "-addext", "keyUsage=critical,keyCertSign",
        "-addext", "subjectKeyIdentifier=hash", "-addext", "authorityKeyIdentifier=keyid",
        "-keyout", f"{folder}/{name}.key", "-out", f"{folder}/{name}.pem")

def main():
    folder = tempfile.mkdtemp(prefix="proxy-tls-")
    os.chmod(folder, 0o755)
    make_ca(folder, "ca"); make_ca(folder, "other-ca")
    Path(folder, "ext").write_text("subjectAltName=DNS:localhost\nbasicConstraints=CA:FALSE\nauthorityKeyIdentifier=keyid\nsubjectKeyIdentifier=hash\n"
                                   "keyUsage=digitalSignature,keyEncipherment\nextendedKeyUsage=serverAuth\n")
    run("openssl", "req", "-newkey", "rsa:2048", "-nodes", "-subj", "/CN=localhost",
        "-keyout", f"{folder}/privkey.pem", "-out", f"{folder}/server.csr")
    run("openssl", "x509", "-req", "-in", f"{folder}/server.csr", "-CA", f"{folder}/ca.pem", "-CAkey",
        f"{folder}/ca.key", "-CAcreateserial", "-days", "2", "-extfile", f"{folder}/ext", "-out", f"{folder}/fullchain.pem")
    os.chmod(f"{folder}/privkey.pem", 0o644)   # throwaway key, read by container UID 10001

    keys = [secrets.token_hex(32), secrets.token_hex(32)]
    mock = MockOllama(delay=0.05, port=0, vary_by_call=True)
    upstream_port = mock.server.server_port
    env = {**os.environ, "PROXY_TENANT_KEYS": ",".join(keys), "TLS_CERT_DIR": folder,
           "UPSTREAM": f"host.docker.internal:{upstream_port}"}
    compose = ["docker", "compose", "-p", PROJECT, "-f", "compose.tls.yaml"]
    results = {}

    def check(name, condition, detail=""):
        results[name] = "PASS" if condition else f"FAIL {detail}"

    def call(key, prompt, ca="ca", host="localhost"):
        context = ssl.create_default_context(cafile=f"{folder}/{ca}.pem")
        conn = HTTPSConnection(host, 8443, context=context, timeout=15)
        headers = {"Content-Type": "application/json"}
        if key is not None:
            headers["X-Proxy-Tenant-Key"] = key
        try:
            conn.request("POST", "/api/generate", json.dumps({"model": "m", "prompt": prompt, "stream": False}), headers)
            response = conn.getresponse()
            return response.status, response.getheader("X-Cache"), response.read()
        finally:
            conn.close()

    try:
        run(*compose, "up", "-d", "--build", "--wait", "--wait-timeout", "120", env=env)
        time.sleep(1)
        a1, a2, b1, b2 = call(keys[0], "same"), call(keys[0], "same"), call(keys[1], "same"), call(keys[1], "same")
        check("tenant_miss_then_hit", [a1[1], a2[1], b1[1], b2[1]] == ["MISS", "HIT", "MISS", "HIT"], (a1, a2, b1, b2))
        check("tenant_isolation", a1[2] == a2[2] and b1[2] == b2[2] and a1[2] != b1[2])
        check("missing_key_401", call(None, "x")[0] == 401)
        check("invalid_key_401", call("0" * 64, "x")[0] == 401)
        for name, options in (("untrusted_ca_rejected", {"ca": "other-ca"}), ("hostname_mismatch_rejected", {"host": "127.0.0.1"})):
            try:
                call(keys[0], "x", **options)
                check(name, False, "handshake succeeded")
            except ssl.SSLCertVerificationError:
                check(name, True)
        with concurrent.futures.ThreadPoolExecutor(16) as pool:
            statuses = list(pool.map(lambda i: call(keys[0], "same")[0], range(120)))
        check("rate_limit_applies", 503 in statuses and 200 in statuses and set(statuses) <= {200, 503},
              {s: statuses.count(s) for s in set(statuses)})
        results["rate_limit_counts"] = {str(s): statuses.count(s) for s in set(statuses)}
        time.sleep(3)
        started = time.monotonic()
        latencies = []
        error_types = collections.Counter()
        error_lock = threading.Lock()
        def sustained(worker):
            counts = {"ok": 0, "wrong": 0, "errors": 0, "limited": 0}
            expected = a1[2] if worker % 2 == 0 else b1[2]
            while time.monotonic() - started < 60:
                time.sleep(.2)
                try:
                    call_started = time.monotonic()
                    result = call(keys[worker % 2], "same")
                    with error_lock: latencies.append((time.monotonic() - call_started) * 1000)
                    if result[0] == 503: counts["limited"] += 1
                    elif result[0] != 200: counts["errors"] += 1
                    elif result[1] != "HIT" or result[2] != expected: counts["wrong"] += 1
                    else: counts["ok"] += 1
                except Exception as exc:
                    counts["errors"] += 1
                    with error_lock: error_types[type(exc).__name__] += 1
            return counts
        with concurrent.futures.ThreadPoolExecutor(4) as workers:
            rows = list(workers.map(sustained, range(4)))
        results["sustained_tls"] = {key: sum(row[key] for row in rows) for key in rows[0]}
        results["error_types"] = dict(error_types)
        latencies.sort()
        results["latency_ms"] = {"p50": latencies[len(latencies)//2], "p95": latencies[(95*len(latencies)+99)//100-1]} if latencies else None
        results["compose_ps"] = run(*compose, "ps", "--format", "json", env=env)
        results["sustained_tls_seconds"] = round(time.monotonic() - started, 2)
        check("sustained_tls_correct", results["sustained_tls"]["wrong"] == 0 and results["sustained_tls"]["errors"] == 0 and results["sustained_tls"]["ok"] > 0)
        print(json.dumps(results, indent=1), flush=True)
        if any(str(value).startswith("FAIL") for value in results.values()):
            raise SystemExit(1)
        return
        time.sleep(3)
        mock.stop()
        check("upstream_down_502", call(keys[0], "while-down")[0] == 502)
        check("cached_entry_served_while_upstream_down", call(keys[0], "same")[1:] == ("HIT", a1[2]))
        mock = MockOllama(delay=0.05, port=upstream_port, vary_by_call=True)
        recovered = call(keys[0], "while-down")
        check("upstream_recovery", recovered[:2] == (200, "MISS"), recovered[:2])

        container = run(*compose, "ps", "-q", "proxy", env=env).strip()
        inspect = json.loads(run("docker", "inspect", container))[0]
        check("non_root", inspect["Config"]["User"] not in ("", "0", "root"))
        check("read_only_rootfs", inspect["HostConfig"]["ReadonlyRootfs"])
        check("proxy_port_not_published", not inspect["HostConfig"]["PortBindings"])
        run(*compose, "stop", "proxy", env=env)
        state = json.loads(run("docker", "inspect", container))[0]["State"]
        check("graceful_stop_exit_0", state["ExitCode"] == 0, state["ExitCode"])
        run(*compose, "start", "proxy", env=env)
        time.sleep(2)
        after = call(keys[0], "same")
        check("restart_recovery_with_empty_cache", after[:2] == (200, "MISS"), after[:2])
        logs = run(*compose, "logs", "--no-color", env=env)
        check("keys_and_prompts_absent_from_logs", not any(k in logs for k in keys) and "while-down" not in logs)
        check("structured_events_present", all(f'"event":"{e}"' in logs for e in ("startup", "request", "upstream_error", "shutdown_complete")))
    finally:
        subprocess.run(compose + ["down"], env=env, capture_output=True)
        mock.stop()
        for leftover in Path(folder).iterdir():
            leftover.unlink()
        os.rmdir(folder)
    print(json.dumps(results, indent=1))
    sys.exit(any(str(v).startswith("FAIL") for v in results.values()))

if __name__ == "__main__":
    main()
