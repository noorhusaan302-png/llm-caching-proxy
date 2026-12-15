"""Thundering herd benchmark: N identical requests for a new question, all sent at the same
moment, with request coalescing off (COALESCE=0) and on, on the same proxy binary.

The upstream is the fake Claude API (tests/mock_anthropic.py) answering after a fixed delay, so
this needs no API key and costs nothing. The numbers show what the proxy does, not what the real
API would do: "billed tokens" are the usage values of the answers the fake API produced.

Usage:  python3 tests/benchmark_coalesce.py [--sizes 16 64] [--trials 3] [--delay 1.9] [--stream]
"""
import argparse, json, os, sys, threading, time
sys.path.insert(0, os.path.dirname(__file__))
from mock_anthropic import MockAnthropic
from prompt_pool import fresh_prompts
from benchmark_claude import percentile, free_port, proxy_stats
from benchmark_claude_heavy import build_body, proxy_post, start_proxy

HEADERS = {"x-api-key": "mock-key", "anthropic-version": "2023-06-01", "content-type": "application/json"}


def herd(port, body, n):
    """n identical requests released together. Returns (wall seconds, list of per-request results)."""
    barrier, results = threading.Barrier(n + 1), [None] * n
    def go(k):
        barrier.wait()
        results[k] = proxy_post(port, body, HEADERS)
    threads = [threading.Thread(target=go, args=(k,)) for k in range(n)]
    for t in threads: t.start()
    barrier.wait()
    start = time.perf_counter()
    for t in threads: t.join()
    return time.perf_counter() - start, results


def main():
    ap = argparse.ArgumentParser(description="Identical simultaneous requests, coalescing off vs on (fake API).")
    ap.add_argument("--sizes", type=int, nargs="+", default=[16, 64])
    ap.add_argument("--trials", type=int, default=3)
    ap.add_argument("--delay", type=float, default=1.9, help="seconds the fake API takes per call (default: %(default)s)")
    ap.add_argument("--stream", action="store_true")
    ap.add_argument("--proxy-bin", default=os.environ.get("PROXY_BIN", "./proxy"))
    ap.add_argument("--out", default=None, help="also write the raw numbers to this JSON file")
    args = ap.parse_args()

    mock = MockAnthropic(delay=args.delay, port=free_port())
    upstream = f"127.0.0.1:{mock.server.server_address[1]}"
    rows = []
    try:
        for mode in ("0", "1"):
            proc, port = start_proxy(args.proxy_bin, upstream, 1000, {"COALESCE": mode})
            try:
                for n in args.sizes:
                    calls, tokens, walls, lat, ok, distinct = [], [], [], [], 0, []
                    for t in range(args.trials):
                        prompt = fresh_prompts(1, f"coalesce{mode}x{n}x{t}")[0]
                        body = build_body("claude-mock", prompt, 600, args.stream)
                        tok0 = mock.billed_input_tokens + mock.billed_output_tokens
                        wall, results = herd(port, body, n)
                        calls.append(mock.calls_by_prompt[prompt])
                        tokens.append(mock.billed_input_tokens + mock.billed_output_tokens - tok0)
                        walls.append(wall)
                        lat += [r["ms"] for r in results]
                        ok += sum(r["status"] == 200 for r in results)
                        distinct.append(len({r["wire"] for r in results}))
                    stats = proxy_stats(port)
                    rows.append({"coalesce": mode == "1", "n": n, "trials": args.trials, "upstream_calls": calls,
                                 "billed_tokens": tokens, "wall_s": walls, "ok": ok, "requests": n * args.trials,
                                 "distinct_answers": distinct, "p50_ms": percentile(lat, 50), "p99_ms": percentile(lat, 99),
                                 "proxy_stats": stats})
            finally:
                proc.kill(); proc.wait()
    finally:
        mock.stop()

    print(f"\nFake API, {args.delay} s per call, {'streaming' if args.stream else 'non-streaming'}, {args.trials} trials per row "
          f"(calls and tokens are per trial, wall time is the median trial, latency is over all requests).\n")
    print("| Identical requests | Coalescing | Upstream calls | Billed tokens | 200 replies | Wall time | Latency p50 / p99 |")
    print("| :--- | :--- | :--- | :--- | :--- | :--- | :--- |")
    for r in rows:
        spread = lambda xs: str(xs[0]) if len(set(xs)) == 1 else f"{min(xs)} to {max(xs)}"
        print(f"| {r['n']} | {'on' if r['coalesce'] else 'off'} | {spread(r['upstream_calls'])} | {spread(r['billed_tokens'])} "
              f"| {r['ok']}/{r['requests']} | {sorted(r['wall_s'])[len(r['wall_s']) // 2]:.2f} s "
              f"| {r['p50_ms']:,.0f} / {r['p99_ms']:,.0f} ms |")
    if args.out:
        with open(args.out, "w") as f:
            json.dump({"mock": True, "delay_s": args.delay, "stream": args.stream, "rows": rows}, f, indent=1)


if __name__ == "__main__":
    main()
