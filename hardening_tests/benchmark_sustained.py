"""Closed-loop local load. Use a prebuilt proxy and, optionally, local Ollama."""
import argparse
import collections
import concurrent.futures
import hashlib
import json
import os
from pathlib import Path
import random
import re
import secrets
import socket
import statistics
import subprocess
import sys
import tempfile
import time
import threading
import uuid

from client import request
from mock_ollama import MockOllama


def free_port():
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        return listener.getsockname()[1]


def process_usage(pid):
    output = subprocess.check_output(["ps", "-o", "rss=,time=", "-p", str(pid)], text=True)
    rss, elapsed = output.split()
    cpu = 0.0
    for component in elapsed.split(":"):
        cpu = cpu * 60 + float(component)
    return int(rss), cpu


def summarize(values):
    if not values:
        return None
    ordered = sorted(values)
    return {
        "p50_ms": statistics.median(ordered),
        **{f"p{p}_ms": ordered[(p * len(ordered) + 99) // 100 - 1] for p in (95, 99)},
    }


def valid_mock_body(body, prompt):
    """Check the complete deterministic mock response for the submitted prompt."""
    try:
        return json.loads(body) == {
            "model": "qwen2.5-coder:1.5b",
            "response": '[qwen2.5-coder:1.5b] He said "hi" to ' + prompt,
            "done": True,
        }
    except (ValueError, UnicodeError, TypeError):
        return False


def valid_tenant_body(body, prompt):
    try:
        data = json.loads(body)
        answer = data.pop("response")
        prefix = '[qwen2.5-coder:1.5b] He said "hi" to ' + prompt
        return data == {"model": "qwen2.5-coder:1.5b", "done": True} and bool(re.fullmatch(re.escape(prefix) + r" \[call [1-9][0-9]*\]", answer))
    except (ValueError, TypeError, KeyError):
        return False


def valid_real_body(body):
    """A real model's text is not predictable; require a complete, well-formed generation."""
    try:
        data = json.loads(body)
        return (data["model"] == "qwen2.5-coder:1.5b" and data["done"] is True
                and isinstance(data["response"], str) and bool(data["response"]))
    except (ValueError, TypeError, KeyError):
        return False


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--binary", required=True, type=Path)
    parser.add_argument("--real", action="store_true")
    parser.add_argument("--upstream-port", type=int, default=11435)
    parser.add_argument("--clients", type=int, default=4)
    parser.add_argument("--seconds", type=int, default=10)
    parser.add_argument("--hit-ratio", type=float, default=0.5)
    parser.add_argument("--padding", type=int, default=0)
    parser.add_argument("--workers", type=int, default=8)
    parser.add_argument("--queue", type=int, default=16)
    parser.add_argument("--baseline", action="store_true", help="Binary lacks /metrics")
    parser.add_argument("--tenants", type=int, default=0, help="Use at least four independent mock tenants, one per client")
    args = parser.parse_args()
    if not (1 <= args.clients <= 64 and 1 <= args.seconds <= 3600
            and 0 <= args.hit_ratio <= 1 and 0 <= args.padding <= 8192):
        parser.error("workload exceeds local bounds")
    if args.tenants and (args.tenants < 4 or args.tenants != args.clients or args.baseline):
        parser.error("tenant mode requires at least four tenants, one per client")

    mock = None if args.real else MockOllama(delay=0.05, port=0, vary_by_call=bool(args.tenants))
    tenant_keys = [secrets.token_hex(32) for _ in range(args.tenants)]
    upstream = args.upstream_port if args.real else mock.server.server_port
    port = free_port()
    proxy_log = tempfile.TemporaryFile(mode="w+t")
    io_timeout = 60 if args.real else 15
    proxy = subprocess.Popen([str(args.binary.resolve())], env={
        **os.environ, "PROXY_PORT": str(port), "UPSTREAM": f"127.0.0.1:{upstream}",
        "CACHE_TRUSTED_LOCAL": "0" if args.tenants else "1", "PROXY_TENANT_KEYS": ",".join(tenant_keys), "PROXY_WORKERS": str(args.workers),
        "PROXY_QUEUE": str(args.queue), "IO_TIMEOUT_SECONDS": str(io_timeout),
    }, stdout=subprocess.DEVNULL, stderr=proxy_log)
    prefix = uuid.uuid4().hex
    padding = "x" * args.padding

    def call(prompt, tenant=None):
        return request("/api/generate", {
            "model": "qwen2.5-coder:1.5b", "prompt": prefix + prompt + padding,
            "options": {"num_predict": 8, "temperature": 0}, "stream": False,
        }, port=port, timeout=io_timeout + 5, tenant_key=tenant)

    try:
        startup = time.monotonic() + 15
        while True:
            try:
                with socket.create_connection(("127.0.0.1", port), timeout=0.25) as ready:
                    ready.sendall(b"GET /healthz HTTP/1.1\r\nHost: localhost\r\nConnection: close\r\n\r\n")
                    if b"200 OK" in ready.recv(1024):
                        break
            except OSError:
                if proxy.poll() is not None or time.monotonic() >= startup:
                    raise RuntimeError("Proxy did not start")
                time.sleep(0.05)
        references = []
        for key in tenant_keys or [None]:
            initial = call("warm key", key)
            assert initial[2].get("x-cache") == "MISS"
            assert (valid_real_body(initial[3]) if args.real else
                    valid_tenant_body(initial[3], prefix + "warm key" + padding) if args.tenants else True)
            assert call("warm key", key)[3] == initial[3]
            references.append(initial[3])
        # Ollama stamps each generation with its creation time and durations, so
        # bodies identify their owner in both modes.
        if args.tenants and len(set(references)) != len(references):
            raise RuntimeError("Initial tenant responses are not distinct")
        owners = {body: i for i, body in enumerate(references)} if args.tenants else {}
        owner_lock = threading.Lock()
        rss, cpu_before = process_usage(proxy.pid)
        max_rss = rss
        peak_queue = None
        peak_bytes = None
        start = time.monotonic()
        deadline = start + args.seconds

        completed = [0] * args.clients
        timeline = []

        def worker(worker_id):
            randomizer = random.Random(worker_id)
            events = []
            reference = references[worker_id] if args.tenants else references[0]
            while time.monotonic() < deadline:
                completed[worker_id] = len(events)
                hit = randomizer.random() < args.hit_ratio
                prompt = "warm key" if hit else f"miss {worker_id} {len(events)}"
                try:
                    ms, status, headers, body = call(prompt, tenant_keys[worker_id] if args.tenants else None)
                    code = int(status.split()[1])
                    cache = headers.get("x-cache")
                    well_formed = (valid_real_body(body) if args.real else
                                   valid_tenant_body(body, prefix + prompt + padding) if args.tenants else
                                   valid_mock_body(body, prefix + prompt + padding))
                    valid_body = well_formed and (not hit or cache != "HIT" or body == reference)
                    if args.tenants:
                        with owner_lock:
                            if owners.setdefault(body, worker_id) != worker_id:
                                valid_body = False
                    if args.tenants and hit and cache == "MISS" and valid_body:
                        reference = body
                    events.append((ms, code, cache, valid_body, hit, time.monotonic() - start, None))
                except (OSError, ValueError, IndexError) as exc:
                    events.append((None, 0, None, False, hit, time.monotonic() - start,
                                   f"{type(exc).__name__}:{getattr(exc, 'errno', None)}:"
                                   f"{getattr(exc, 'request_stage', 'parse')}:"
                                   f"bytes={getattr(exc, 'response_bytes', 0)}:"
                                   f"complete503={getattr(exc, 'complete_503', False)}"))
            return events

        with concurrent.futures.ThreadPoolExecutor(args.clients) as pool:
            jobs = [pool.submit(worker, i) for i in range(args.clients)]
            while not all(job.done() for job in jobs):
                current_rss = process_usage(proxy.pid)[0]
                max_rss = max(max_rss, current_rss)
                elapsed = time.monotonic() - start
                if elapsed >= 60 * (len(timeline) + 1):
                    timeline.append({"minute": len(timeline) + 1, "proxy_rss_kib": current_rss,
                                     "requests_completed": sum(completed)})
                    print(json.dumps(timeline[-1]), file=sys.stderr, flush=True)
                if not args.baseline:
                    try:
                        _, status, _, raw = request("/metrics", method="GET", port=port, timeout=0.3)
                        if "200" in status:
                            metrics = json.loads(raw)
                            peak_queue = max(peak_queue or 0, metrics["queued"])
                            peak_bytes = max(peak_bytes or 0, metrics["cache_bytes"])
                    except (OSError, ValueError, KeyError):
                        pass
                concurrent.futures.wait(jobs, timeout=0.5)
        wall = time.monotonic() - start
        final_metrics = None
        if not args.baseline:
            _, status, _, raw = request("/metrics", method="GET", port=port, timeout=2)
            if "200" in status:
                final_metrics = json.loads(raw)
        rss, cpu_after = process_usage(proxy.pid)
        rows = [row for job in jobs for row in job.result()]
        successes = [row for row in rows if row[1] == 200]
        print(json.dumps({
            "mode": "local_qwen" if args.real else "mock_50ms",
            "tenant_count": args.tenants,
            "binary_sha256": hashlib.sha256(args.binary.read_bytes()).hexdigest(),
            "timeline": timeline,
            "proxy_log_events": dict(collections.Counter(
                json.loads(line)["event"] for line in (proxy_log.seek(0), proxy_log.readlines())[1])),
            "binary": args.binary.name, "clients": args.clients, "workers": None if args.baseline else args.workers,
            "queue_limit": None if args.baseline else args.queue, "duration_seconds": wall,
            "target_hit_ratio": args.hit_ratio, "padding_chars": len(padding), "requests": len(rows),
            "successes": len(successes), "successful_requests_per_second": len(successes) / wall,
            "overload_responses": sum(row[1] == 503 for row in rows),
            "transport_errors": sum(row[1] == 0 for row in rows),
            "transport_error_types": dict(collections.Counter(row[6] for row in rows if row[1] == 0)),
            "other_http_errors": sum(row[1] not in (0, 200, 503) for row in rows),
            "incorrect_warm_response_body": sum(not row[3] and row[4] for row in successes),
            "incorrect_response_body": sum(not row[3] for row in successes),
            "warm_requests_served_as_miss": sum(row[4] and row[2] == "MISS" for row in successes),
            "warm_miss_elapsed_seconds_first_100": [round(row[5], 3) for row in sorted(successes, key=lambda r: r[5]) if row[4] and row[2] == "MISS"][:100],
            "unexpected_unique_request_hit": sum(not row[4] and row[2] == "HIT" for row in successes),
            "unrecognized_cache_status": sum(row[2] not in ("HIT", "MISS") for row in successes),
            "actual_hit_ratio": sum(row[2] == "HIT" for row in successes) / len(successes) if successes else None,
            "hit": summarize([row[0] for row in successes if row[2] == "HIT"]),
            "miss": summarize([row[0] for row in successes if row[2] == "MISS"]),
            "proxy_cpu_seconds": round(cpu_after - cpu_before, 3),
            "sampled_peak_proxy_rss_kib": max(max_rss, rss), "sampled_peak_queue": peak_queue,
            "sampled_peak_cache_bytes": peak_bytes, "final_metrics": final_metrics,
        }))
    finally:
        proxy.terminate()
        try:
            proxy.wait(timeout=20)
        except subprocess.TimeoutExpired:
            proxy.kill()
            proxy.wait()
        if mock:
            mock.stop()


if __name__ == "__main__":
    main()
