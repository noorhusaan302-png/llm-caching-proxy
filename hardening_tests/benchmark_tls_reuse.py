"""Repeat the unpaced, four-client TLS reuse workload with resource tracing.

Requires Docker, openssl and unused localhost ports 8443 and 18080.  Runs only
against a local mock. The Linux CI smoke can use --baseline 1 --stress 0.
"""
import argparse
import collections
import concurrent.futures
import datetime
import http.client
import json
import os
from pathlib import Path
import re
import secrets
import ssl
import statistics
import subprocess
import sys
import tempfile
import threading
import time

from mock_ollama import MockOllama
from tls_integration import docker_mock_host, make_ca, run

ROOT = Path(__file__).resolve().parent.parent
os.chdir(ROOT)


def utc():
    return datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="milliseconds")


def cpu_snapshot():
    """Total process CPU as a percentage of all logical CPUs, from ps."""
    try:
        output = subprocess.run(["ps", "-A", "-o", "%cpu="], check=True, capture_output=True, text=True, timeout=3).stdout
        return round(sum(float(line.strip()) for line in output.splitlines() if line.strip()) / (os.cpu_count() or 1), 2)
    except (OSError, ValueError, subprocess.SubprocessError):
        return None


def java_processes():
    """Observe Java workloads without inspecting their arguments or stopping them."""
    output = subprocess.run(["ps", "-A", "-o", "pid=,comm="], check=True,
                            capture_output=True, text=True, timeout=3).stdout
    processes = []
    for line in output.splitlines():
        fields = line.strip().split(None, 1)
        if len(fields) == 2 and os.path.basename(fields[1]).lower() == "java":
            processes.append(int(fields[0]))
    return processes


def wait_for_java_exit():
    """Wait for a sustained Java-free interval; never signal another process."""
    clear_since = None
    announced = False
    while True:
        running = java_processes()
        if running:
            clear_since = None
            if not announced:
                print(json.dumps({"waiting_for_java": running, "timestamp": utc()}), flush=True)
                announced = True
        else:
            if clear_since is None:
                clear_since = time.monotonic()
            if time.monotonic() - clear_since >= 30:
                return
        time.sleep(3)


class TracedHTTPSConnection(http.client.HTTPSConnection):
    """Same connection procedure as HTTPSConnection, with a stage marker."""
    def __init__(self, *args, stage, **kwargs):
        super().__init__(*args, **kwargs)
        self.stage = stage

    def connect(self):
        self.stage[0] = "tcp_connect"
        http.client.HTTPConnection.connect(self)
        self.stage[0] = "tls_handshake"
        hostname = self._tunnel_host if self._tunnel_host else self.host
        self.sock = self._context.wrap_socket(self.sock, server_hostname=hostname)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--baseline", type=int, default=20)
    parser.add_argument("--stress", type=int, default=5)
    parser.add_argument("--duration", type=float, default=10)
    parser.add_argument("--output", type=Path, default=Path("tls_reuse_results"))
    parser.add_argument("--wait-for-java", action="store_true", help="wait for Java workloads to exit and retry contaminated trials")
    args = parser.parse_args()
    if args.baseline < 1 or args.stress < 0 or args.duration <= 0:
        parser.error("baseline and duration must be positive; stress cannot be negative")
    args.output.mkdir(parents=True, exist_ok=True)
    if any(args.output.iterdir()):
        parser.error("output directory must be empty so previous evidence is preserved")
    keys = [secrets.token_hex(32) for _ in range(4)]
    project = "proxy-reuse-" + secrets.token_hex(4)
    compose = ["docker", "compose", "-p", project, "-f", "compose.tls.yaml"]
    mock = MockOllama(delay=0.001, port=0, vary_by_call=False, host=docker_mock_host())
    outcomes = []
    stressors = []
    with tempfile.TemporaryDirectory(prefix="tls-reuse-") as folder:
        os.chmod(folder, 0o755)
        make_ca(folder, "ca")
        Path(folder, "ext").write_text("subjectAltName=DNS:localhost\nbasicConstraints=CA:FALSE\nauthorityKeyIdentifier=keyid\nsubjectKeyIdentifier=hash\nkeyUsage=digitalSignature,keyEncipherment\nextendedKeyUsage=serverAuth\n")
        run("openssl", "req", "-newkey", "rsa:2048", "-nodes", "-subj", "/CN=localhost", "-keyout", f"{folder}/privkey.pem", "-out", f"{folder}/server.csr")
        run("openssl", "x509", "-req", "-in", f"{folder}/server.csr", "-CA", f"{folder}/ca.pem", "-CAkey", f"{folder}/ca.key", "-CAcreateserial", "-days", "2", "-extfile", f"{folder}/ext", "-out", f"{folder}/fullchain.pem")
        os.chmod(f"{folder}/privkey.pem", 0o644)
        env = {**os.environ, "TLS_CERT_DIR": folder, "PROXY_TENANT_KEYS": ",".join(keys), "UPSTREAM": f"host.docker.internal:{mock.server.server_port}", "LOG_REQUESTS": "0"}
        context = ssl.create_default_context(cafile=f"{folder}/ca.pem")
        body = json.dumps({"model": "m", "prompt": "same", "stream": False})
        expected = '[m] He said "hi" to same'
        proxy_name, tls_name = project + "-proxy-1", project + "-tls-1"

        def trial(label, index, attempt):
            started = time.time()
            started_monotonic = time.monotonic()
            deadline = started_monotonic + args.duration
            stop = threading.Event()
            samples, errors = [], []
            lock = threading.Lock()

            def sample():
                while not stop.is_set():
                    sample_data = {"timestamp": utc(), "host_cpu_percent_of_capacity_ps": cpu_snapshot()}
                    try:
                        sample_data["java_processes"] = java_processes()
                        # Include other local containers so background work is visible
                        # when interpreting the baseline measurements.
                        stats = subprocess.run(["docker", "stats", "--no-stream", "--format", "{{json .}}"], capture_output=True, text=True, timeout=5, check=True)
                        sample_data["containers"] = [json.loads(x) for x in stats.stdout.splitlines() if x]
                        metrics = subprocess.run(["docker", "exec", proxy_name, "wget", "-q", "-O", "-", "http://127.0.0.1:8080/metrics"], capture_output=True, text=True, timeout=3, check=True)
                        sample_data["proxy_metrics"] = json.loads(metrics.stdout)
                        sample_data["proxy_metrics_timestamp"] = utc()
                    except (OSError, ValueError, subprocess.SubprocessError) as exc:
                        sample_data["instrumentation_error"] = type(exc).__name__
                    samples.append(sample_data)
                    stop.wait(1)

            def worker(number):
                counts, latencies, conn = collections.Counter(), [], None
                while time.monotonic() < deadline:
                    stage, tick = ["connect"], time.monotonic()
                    try:
                        if conn is None or conn.sock is None:
                            conn = TracedHTTPSConnection("localhost", 8443, context=context, timeout=3, stage=stage)
                            conn.connect()
                            counts["connected"] += 1
                        else:
                            conn.stage = stage
                            counts["reused"] += 1
                        stage[0] = "send"
                        conn.request("POST", "/api/generate", body, {"Content-Type": "application/json", "X-Proxy-Tenant-Key": keys[number]})
                        stage[0] = "headers"
                        response = conn.getresponse()
                        stage[0] = "body"
                        payload = response.read()
                        counts["http_" + str(response.status)] += 1
                        if response.getheader("Connection", "").lower() == "close": counts["server_close"] += 1
                        if response.status == 200 and json.loads(payload).get("response") != expected: counts["wrong_body"] += 1
                        latencies.append((time.monotonic() - tick) * 1000)
                    except Exception as exc:
                        counts["error_" + stage[0] + "_" + type(exc).__name__] += 1
                        with lock:
                            errors.append({"timestamp": utc(), "worker": number, "stage": stage[0], "type": type(exc).__name__, "errno": getattr(exc, "errno", None)})
                        if conn: conn.close()
                        conn = None
                if conn: conn.close()
                return counts, latencies

            thread = threading.Thread(target=sample, daemon=True)
            thread.start()
            try:
                with concurrent.futures.ThreadPoolExecutor(4) as executor:
                    rows = list(executor.map(worker, range(4)))
            finally:
                workload_seconds = time.monotonic() - started_monotonic
                stop.set()
                thread.join(timeout=15)
            finished = time.time()
            counts, latencies = collections.Counter(), []
            for row, times in rows:
                counts.update(row)
                latencies.extend(times)
            latencies.sort()
            failures = bool(errors or counts.get("wrong_body") or
                            any(k.startswith("http_") and k not in ("http_200", "http_503") for k in counts) or
                            not samples or any(s.get("instrumentation_error") or s.get("host_cpu_percent_of_capacity_ps") is None for s in samples))
            contaminated = args.wait_for_java and any(s.get("java_processes") for s in samples)
            result = {"phase": label, "iteration": index, "attempt": attempt, "contaminated": contaminated, "started_unix": started, "finished_unix": finished, "started_utc": datetime.datetime.fromtimestamp(started, datetime.timezone.utc).isoformat(), "finished_utc": datetime.datetime.fromtimestamp(finished, datetime.timezone.utc).isoformat(), "counts": dict(counts), "errors": errors, "p50_ms": round(statistics.median(latencies), 3) if latencies else None, "p95_ms": round(latencies[int(.95 * (len(latencies)-1))], 3) if latencies else None, "resource_samples": samples, "failed": failures, "server_log_windows": {}}
            result.update({"workload_seconds": workload_seconds,
                           "successful_requests_per_second": counts["http_200"] / workload_seconds,
                           "http_503_per_second": counts["http_503"] / workload_seconds})
            stem = f"{label}-{index:02}-attempt-{attempt:02}"
            redacted_logs = {}
            for name, suffix in ((tls_name, "nginx"), (proxy_name, "proxy")):
                try:
                    log = subprocess.run(["docker", "logs", "--timestamps", "--since", str(started - 1), "--until", str(finished + 1), name], capture_output=True, text=True, timeout=20)
                    text, log_status = log.stdout + log.stderr, log.returncode
                except (OSError, subprocess.SubprocessError) as exc:
                    text, log_status = "log collection failed: " + type(exc).__name__, -1
                for key in keys: text = text.replace(key, "[REDACTED]")
                text = text.replace(body, "[REDACTED BODY]")
                lines = text.splitlines()
                result["server_log_windows"][suffix] = {"lines": len(lines), "first": lines[0].split()[0] if lines else None, "last": lines[-1].split()[0] if lines else None, "exit_code": log_status}
                result["failed"] |= log_status != 0
                redacted_logs[suffix] = text
            if result["failed"]:
                for suffix, text in redacted_logs.items():
                    (args.output / f"{stem}-{suffix}.log").write_text(text)
            (args.output / f"{stem}.json").write_text(json.dumps(result, indent=2) + "\n")
            print(json.dumps({"phase": label, "run": index, "counts": dict(counts), "errors": len(errors), "p95_ms": result["p95_ms"], "cpu": [s.get("host_cpu_percent_of_capacity_ps") for s in samples]}), flush=True)
            return result

        try:
            if args.wait_for_java:
                wait_for_java_exit()
            run(*compose, "up", "-d", "--build", "--wait", "--wait-timeout", "120", env=env)
            java_free_verified = args.wait_for_java
            for label, count in (("baseline", args.baseline), ("stress", args.stress)):
                for index in range(1, count + 1):
                    attempt = 0
                    while True:
                        attempt += 1
                        if args.wait_for_java and (not java_free_verified or java_processes()):
                            for process in stressors: process.terminate()
                            for process in stressors: process.wait(timeout=5)
                            stressors.clear()
                            wait_for_java_exit()
                            java_free_verified = True
                        if label == "stress" and not stressors:
                            for _ in range(min(4, max(1, (os.cpu_count() or 2) - 1))):
                                stressors.append(subprocess.Popen([sys.executable, "-c", "while True: pass"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL))
                        time.sleep(2)
                        result = trial(label, index, attempt)
                        if not result["contaminated"]:
                            outcomes.append(result)
                            break
                        print(json.dumps({"contaminated": label, "iteration": index, "attempt": attempt}), flush=True)
                        java_free_verified = False
                        for process in stressors: process.terminate()
                        for process in stressors: process.wait(timeout=5)
                        stressors.clear()
        finally:
            for process in stressors: process.terminate()
            for process in stressors: process.wait(timeout=5)
            subprocess.run(compose + ["down"], env=env, capture_output=True)
            mock.stop()
    (args.output / "summary.json").write_text(json.dumps({"timestamp": utc(), "duration_per_run": args.duration, "baseline_runs": args.baseline, "stress_runs": args.stress, "stress_cpu_processes": len(stressors), "runs_failed": sum(r["failed"] for r in outcomes), "runs": [{k: r[k] for k in ("phase", "iteration", "counts", "p50_ms", "p95_ms", "workload_seconds", "successful_requests_per_second", "http_503_per_second", "failed")} for r in outcomes]}, indent=2) + "\n")
    return int(any(r["failed"] for r in outcomes))


if __name__ == "__main__":
    raise SystemExit(main())
