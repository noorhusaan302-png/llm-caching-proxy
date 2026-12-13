"""Benchmark: the proxy in front of the real Claude API (POST /v1/messages).

It replays one workload twice, a set of short developer questions where some repeat more than
others: first straight to the API (baseline), then through the proxy. It reports the cache hit
rate, latency for misses and hits, and the tokens and dollars billed with and without the cache.
Token counts come from the "usage" field of every API response; nothing is estimated.

Usage (from the repo folder, after building ./proxy):
    export ANTHROPIC_API_KEY=...            # read from the environment, never printed or saved
    python3 tests/benchmark_claude.py

    python3 tests/benchmark_claude.py --mock   # no key needed: fake API, to check the script itself

The script starts its own proxy on a free port and stops it at the end.
"""
import argparse, http.client, json, os, random, socket, ssl, subprocess, sys, time
sys.path.insert(0, os.path.dirname(__file__))

API_HOST = "api.anthropic.com"
API_VERSION = "2023-06-01"

# Dollars per million tokens (input, output). Checked on 2026-12-12 against PRICE_SOURCE.
# Prices change: check the page, or pass --input-price / --output-price.
PRICE_SOURCE = "https://platform.claude.com/docs/en/about-claude/pricing"
MODEL_SOURCE = "https://platform.claude.com/docs/en/models/overview"
PRICES = {
    "claude-haiku-5-5":  (0.10, 0.50),    # for prompts up to 100,000 tokens
    "claude-sonnet-5-5": (2.00, 10.00),
    "claude-opus-5-5":   (4.00, 20.00),
}

SYSTEM = "You are a concise assistant for software developers. Answer in at most two sentences."

PROMPTS = [
    "What is a mutex?",
    "What is the difference between a process and a thread?",
    "What does the HTTP status code 502 mean?",
    "What is a race condition?",
    "Explain what an LRU cache is.",
    "What is the difference between TCP and UDP?",
    "What does git rebase do?",
    "What is a deadlock?",
    "What is the difference between a stack and a heap?",
    "What is a hash table?",
    "What does the static keyword do in C?",
    "What is a segmentation fault?",
    "What is the difference between malloc and calloc?",
    "What is a file descriptor?",
    "What is TLS used for?",
    "What does idempotent mean for an HTTP request?",
    "What is the difference between PUT and PATCH?",
    "What is a reverse proxy?",
    "What is a memory leak?",
    "What does O(1) mean?",
    "What is a pointer in C?",
    "What is the difference between a list and a tuple in Python?",
    "What is a Docker image?",
    "What is the difference between a container and a virtual machine?",
    "What is a foreign key in SQL?",
    "What is an index in a database?",
    "What is a REST API?",
    "What is JSON?",
    "What does chmod 755 do?",
    "What is a symbolic link?",
    "What is an environment variable?",
    "What is a unit test?",
    "What is continuous integration?",
    "What is a pull request?",
    "What does git stash do?",
    "What is a merge conflict?",
    "What is DNS?",
    "What is a port number?",
    "What is a socket?",
    "What is Server-Sent Events (SSE)?",
    "What is chunked transfer encoding?",
    "What is a semaphore?",
    "What is a condition variable?",
    "What is undefined behavior in C?",
    "What does AddressSanitizer detect?",
    "What is a data race?",
    "What is a linked list?",
    "What is binary search?",
    "What is recursion?",
    "What is a callback function?",
]
LANGS = ["C", "Python", "Go", "Rust", "Java"]


def build_prompts(n):
    """The first 50 are the questions above; past that, the same questions asked per language."""
    out = list(PROMPTS[:n])
    i = 0
    while len(out) < n:
        out.append(f"{PROMPTS[i % len(PROMPTS)]} Give an example in {LANGS[(i // len(PROMPTS)) % len(LANGS)]}.")
        i += 1
        if i >= len(PROMPTS) * len(LANGS):
            sys.exit(f"--unique can be at most {len(PROMPTS) * (len(LANGS) + 1)}")
    return out


def build_workload(unique, total, skew, seed):
    """Picks `total` prompts out of `unique` with a Zipf-like skew: prompt number k is chosen with
    weight 1/k^skew, so a few questions repeat a lot and most only a little. Seeded, so every run
    (and both phases) sees exactly the same sequence."""
    rng = random.Random(seed)
    weights = [1.0 / (k ** skew) for k in range(1, unique + 1)]
    return rng.choices(range(unique), weights=weights, k=total)


def request_body(model, prompt, max_tokens, stream):
    body = {"model": model, "max_tokens": max_tokens, "system": SYSTEM,
            "messages": [{"role": "user", "content": prompt}]}
    if stream:
        body["stream"] = True
    return json.dumps(body).encode()    # same prompt -> same bytes -> same cache key


def parse_usage(text, stream):
    """Returns (input_tokens, output_tokens, other_input_tokens) from an API response body."""
    usage = {}
    if stream:    # message_start carries the input count, the last message_delta the output count
        for line in text.splitlines():
            if not line.startswith("data: "):
                continue
            event = json.loads(line[6:])
            if event.get("type") == "message_start":
                usage.update(event["message"].get("usage", {}))
            elif event.get("type") == "message_delta":
                usage.update(event.get("usage", {}))
    else:
        usage = json.loads(text).get("usage", {})
    other = (usage.get("cache_creation_input_tokens") or 0) + (usage.get("cache_read_input_tokens") or 0)
    return usage["input_tokens"], usage["output_tokens"], other


class Target:
    """Where to send requests: the API directly, or the proxy. One new connection per request in
    both cases, so the comparison is like for like (the proxy also opens one per miss)."""
    def __init__(self, host, port, tls):
        self.host, self.port, self.tls = host, port, tls
        self.ctx = ssl.create_default_context() if tls else None   # certificates verified as usual

    def post(self, path, body, headers):
        """Returns (milliseconds, status, response_headers, body_text)."""
        start = time.perf_counter()
        if self.tls:
            conn = http.client.HTTPSConnection(self.host, self.port, context=self.ctx, timeout=120)
        else:
            conn = http.client.HTTPConnection(self.host, self.port, timeout=120)
        try:
            conn.request("POST", path, body=body, headers=headers)
            resp = conn.getresponse()
            text = resp.read().decode()
            ms = (time.perf_counter() - start) * 1000
            return ms, resp.status, {k.lower(): v for k, v in resp.getheaders()}, text
        finally:
            conn.close()


def error_summary(text):
    """The API's error type and message. Never includes request headers."""
    try:
        err = json.loads(text).get("error", {})
        return f"{err.get('type')}: {err.get('message')}"
    except (ValueError, AttributeError):
        return text[:200]


class Budget:
    """Hard stop on spend: counts what the API reports as billed and aborts past the cap."""
    def __init__(self, cap, price_in, price_out):
        self.cap, self.price_in, self.price_out, self.spent = cap, price_in, price_out, 0.0

    def cost(self, tokens_in, tokens_out):
        return (tokens_in * self.price_in + tokens_out * self.price_out) / 1e6

    def charge(self, tokens_in, tokens_out):
        self.spent += self.cost(tokens_in, tokens_out)
        if self.spent > self.cap:
            sys.exit(f"Stopped: spend so far ${self.spent:.4f} is over the --max-cost cap of ${self.cap:.2f}.")


def run_phase(name, target, workload, prompts, args, headers, budget):
    """Sends the whole workload to one target. Returns a list of per-request records."""
    records, retries = [], 0
    for i, idx in enumerate(workload):
        body = request_body(args.model, prompts[idx], args.max_tokens, args.stream)
        for attempt in range(6):
            ms, status, resp_headers, text = target.post("/v1/messages", body, headers)
            if status == 200:
                break
            if status in (429, 500, 502, 503, 529) and attempt < 5:    # rate limit or overload: wait, retry
                retries += 1
                time.sleep(min(float(resp_headers.get("retry-after", 2 ** attempt)), 60))
                continue
            sys.exit(f"{name}: request {i + 1} failed with HTTP {status} ({error_summary(text)})")
        tokens_in, tokens_out, other = parse_usage(text, args.stream)
        cache = resp_headers.get("x-cache", "DIRECT")
        if cache != "HIT":                 # a hit never reached the API, so nothing was billed for it
            budget.charge(tokens_in, tokens_out)
        records.append({"prompt": idx, "ms": ms, "cache": cache, "input_tokens": tokens_in,
                        "output_tokens": tokens_out, "other_input_tokens": other})
        if (i + 1) % 25 == 0 or i + 1 == len(workload):
            print(f"  {name}: {i + 1}/{len(workload)} requests", flush=True)
        if args.min_interval:
            time.sleep(args.min_interval)
    return records, retries


def percentile(values, p):
    """Nearest-rank percentile."""
    if not values:
        return float("nan")
    ordered = sorted(values)
    return ordered[max(0, min(len(ordered) - 1, int(round(p / 100 * len(ordered) + 0.5)) - 1))]


def free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def start_proxy(upstream, capacity, binary):
    if not os.path.exists(binary):
        sys.exit(f"{binary} not found. Build it first: gcc -O2 -pthread -o proxy main.c -lssl -lcrypto")
    port = free_port()
    proc = subprocess.Popen([binary], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                            env={**os.environ, "PROXY_PORT": str(port), "UPSTREAM": upstream,
                                 "CACHE_CAPACITY": str(capacity)})
    for _ in range(50):                    # wait until it answers
        try:
            proxy_stats(port)
            return proc, port
        except OSError:
            time.sleep(0.1)
    proc.kill()
    sys.exit("The proxy did not start.")


def proxy_stats(port):
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
    try:
        conn.request("GET", "/proxy/stats")
        return json.loads(conn.getresponse().read())
    finally:
        conn.close()


def main():
    ap = argparse.ArgumentParser(description="Benchmark the caching proxy against the Claude API.")
    ap.add_argument("--model", default="claude-haiku-5-5", help="model ID (default: %(default)s)")
    ap.add_argument("--unique", type=int, default=50, help="number of distinct prompts (default: %(default)s)")
    ap.add_argument("--requests", type=int, default=200, help="requests per phase (default: %(default)s)")
    ap.add_argument("--skew", type=float, default=1.1, help="repeat skew: prompt k has weight 1/k^skew (default: %(default)s)")
    ap.add_argument("--seed", type=int, default=42, help="RNG seed for the workload (default: %(default)s)")
    ap.add_argument("--max-tokens", type=int, default=60, help="max_tokens per request (default: %(default)s)")
    ap.add_argument("--stream", action="store_true", help="use streaming responses (SSE)")
    ap.add_argument("--skip-baseline", action="store_true", help="skip the direct-to-API phase (halves the spend)")
    ap.add_argument("--input-price", type=float, help="$ per million input tokens (overrides the built-in table)")
    ap.add_argument("--output-price", type=float, help="$ per million output tokens (overrides the built-in table)")
    ap.add_argument("--max-cost", type=float, default=2.00, help="hard cap on total spend in dollars (default: %(default)s)")
    ap.add_argument("--max-requests", type=int, default=1000, help="hard cap on requests that may reach the API (default: %(default)s)")
    ap.add_argument("--min-interval", type=float, default=0.0, help="seconds to wait between requests, for low rate limits")
    ap.add_argument("--proxy-bin", default=os.environ.get("PROXY_BIN", "./proxy"), help="path to the proxy binary")
    ap.add_argument("--json-out", help="write the full results (no credentials) to this JSON file")
    ap.add_argument("--mock", action="store_true", help="use a fake local API instead of the real one (no key, no cost)")
    ap.add_argument("--mock-delay", type=float, default=0.3, help="seconds the fake API takes per request (default: %(default)s)")
    args = ap.parse_args()
    if args.unique < 1 or args.requests < 1 or args.max_tokens < 1:
        ap.error("--unique, --requests and --max-tokens must be at least 1")

    # --- prices ---
    if (args.input_price is None) != (args.output_price is None):
        ap.error("pass both --input-price and --output-price, or neither")
    if args.input_price is not None:
        price_in, price_out, price_note = args.input_price, args.output_price, "given on the command line"
    elif args.model in PRICES:
        price_in, price_out = PRICES[args.model]
        price_note = f"checked 2026-12-12 at {PRICE_SOURCE}"
    else:
        ap.error(f"no built-in price for {args.model}; look it up at {PRICE_SOURCE} and pass --input-price and --output-price")

    prompts = build_prompts(args.unique)
    workload = build_workload(args.unique, args.requests, args.skew, args.seed)
    phases = 1 if args.skip_baseline else 2
    budget = Budget(args.max_cost, price_in, price_out)

    # --- spend caps, checked before anything is sent ---
    if phases * args.requests > args.max_requests:
        sys.exit(f"Refusing to run: up to {phases * args.requests} requests could reach the API, "
                 f"over the --max-requests cap of {args.max_requests}.")
    # Worst case: every request is a miss, uses all of max_tokens, and each prompt is far longer
    # in tokens than it really is (1 token per 2 characters, plus overhead).
    worst_in = sum(len(request_body(args.model, prompts[i], args.max_tokens, args.stream)) // 2 + 50 for i in workload)
    worst = phases * budget.cost(worst_in, args.requests * args.max_tokens)
    if worst > args.max_cost:
        sys.exit(f"Refusing to run: worst-case spend ${worst:.2f} is over the --max-cost cap of ${args.max_cost:.2f}. "
                 f"Lower --requests or --max-tokens, or raise --max-cost.")

    # --- targets ---
    mock = None
    if args.mock:
        from mock_anthropic import MockAnthropic
        mock_port = free_port()
        mock = MockAnthropic(delay=args.mock_delay, port=mock_port)
        api_key, direct, upstream = "mock-key", Target("127.0.0.1", mock_port, tls=False), f"127.0.0.1:{mock_port}"
    else:
        api_key = os.environ.get("ANTHROPIC_API_KEY", "").strip()
        if not api_key:
            sys.exit("Set ANTHROPIC_API_KEY in the environment first (or use --mock).")
        direct, upstream = Target(API_HOST, 443, tls=True), f"https://{API_HOST}"
    headers = {"x-api-key": api_key, "anthropic-version": API_VERSION, "content-type": "application/json"}

    label = "MOCK RUN (fake API: latency, tokens and dollars below are NOT real API numbers)" if args.mock \
        else f"Real Claude API ({API_HOST})"
    print(f"== {label} ==")
    print(f"model {args.model}, {args.requests} requests over {args.unique} distinct prompts "
          f"(skew {args.skew}, seed {args.seed}), max_tokens {args.max_tokens}, "
          f"{'streaming' if args.stream else 'non-streaming'}")
    print(f"price assumption: ${price_in}/MTok input, ${price_out}/MTok output ({price_note})")
    print(f"worst-case spend for this run: ${worst:.4f} (cap ${args.max_cost:.2f})\n")

    baseline, base_retries = None, 0
    if not args.skip_baseline:
        baseline, base_retries = run_phase("direct", direct, workload, prompts, args, headers, budget)

    proc, port = start_proxy(upstream, max(100, args.unique), args.proxy_bin)
    try:
        proxied, proxy_retries = run_phase("proxy", Target("127.0.0.1", port, tls=False), workload, prompts, args, headers, budget)
        stats = proxy_stats(port)
    finally:
        proc.kill(); proc.wait()
        if mock:
            mock.stop()

    # --- results ---
    hits = [r for r in proxied if r["cache"] == "HIT"]
    misses = [r for r in proxied if r["cache"] != "HIT"]
    tok = lambda rows, field: sum(r[field] for r in rows)
    billed_in, billed_out = tok(misses, "input_tokens"), tok(misses, "output_tokens")
    # What the same responses would have cost with no cache: every response's usage, hits included.
    nocache_in, nocache_out = tok(proxied, "input_tokens"), tok(proxied, "output_tokens")
    cost_billed, cost_nocache = budget.cost(billed_in, billed_out), budget.cost(nocache_in, nocache_out)
    hit_rate = len(hits) / len(proxied)
    saved_pct = (1 - cost_billed / cost_nocache) * 100 if cost_nocache else 0.0

    def latency_line(name, rows):
        ms = [r["ms"] for r in rows]
        if not ms:
            return f"  {name:<28} (none)"
        return (f"  {name:<28} n={len(ms):<4} p50 {percentile(ms, 50):9.1f} ms   p95 {percentile(ms, 95):9.1f} ms   "
                f"sum {sum(ms) / 1000:8.2f} s")

    print(f"\n== Results: {label} ==")
    print(f"distinct prompts actually sent: {len(set(workload))} of {args.unique}")
    print(f"cache: {len(hits)} hits, {len(misses)} misses -> hit rate {hit_rate * 100:.1f}%   "
          f"(proxy counters: {stats['hits']} hits, {stats['misses']} misses, {stats['entries']} entries)")
    print("latency (one new connection per request; sum = total time spent waiting):")
    if baseline:
        print(latency_line("direct to API (baseline)", baseline))
    print(latency_line("through proxy, all", proxied))
    print(latency_line("through proxy, misses", misses))
    print(latency_line("through proxy, hits", hits))
    print("tokens and cost:")
    if baseline:
        b_in, b_out = tok(baseline, "input_tokens"), tok(baseline, "output_tokens")
        print(f"  direct to API (baseline)     {b_in:>8} input  {b_out:>8} output  ${budget.cost(b_in, b_out):.6f} billed")
    print(f"  through proxy, billed        {billed_in:>8} input  {billed_out:>8} output  ${cost_billed:.6f} billed")
    print(f"  same answers without cache   {nocache_in:>8} input  {nocache_out:>8} output  ${cost_nocache:.6f}")
    print(f"  saved by the cache           {nocache_in - billed_in:>8} input  {nocache_out - billed_out:>8} output  "
          f"${cost_nocache - cost_billed:.6f} ({saved_pct:.1f}%)")
    if base_retries or proxy_retries:
        print(f"retries after rate limits or overload (not counted in latency): direct {base_retries}, proxy {proxy_retries}")
    if tok(proxied, "other_input_tokens") or (baseline and tok(baseline, "other_input_tokens")):
        print("note: the API reported prompt-cache tokens, which are billed at other rates and are not in the costs above")
    print(f"spent on this run: ${budget.spent:.6f}")
    print("\nThe hit rate, and so the saving, depends on how often prompts repeat. This workload's repeat\n"
          "pattern is synthetic (see --unique, --requests, --skew); quote it together with the numbers.")
    if args.mock:
        print("\nMOCK RUN: do not quote these numbers. Run without --mock for real ones.")

    if args.json_out:
        summary = {"mock": args.mock, "model": args.model, "requests": args.requests, "unique": args.unique,
                   "skew": args.skew, "seed": args.seed, "max_tokens": args.max_tokens, "stream": args.stream,
                   "price_per_mtok": {"input": price_in, "output": price_out, "source": price_note},
                   "hits": len(hits), "misses": len(misses), "hit_rate": hit_rate, "proxy_stats": stats,
                   "billed": {"input_tokens": billed_in, "output_tokens": billed_out, "cost": cost_billed},
                   "without_cache": {"input_tokens": nocache_in, "output_tokens": nocache_out, "cost": cost_nocache},
                   "retries": {"direct": base_retries, "proxy": proxy_retries},
                   "baseline": baseline, "proxied": proxied}
        with open(args.json_out, "w") as f:
            json.dump(summary, f, indent=1)
        print(f"full results written to {args.json_out}")


if __name__ == "__main__":
    main()
