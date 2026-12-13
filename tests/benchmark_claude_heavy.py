"""Heavy benchmark: the proxy in front of the real Claude API, at a realistic size.

Where tests/benchmark_claude.py is a quick 200-request check, this script runs the larger
experiments behind the numbers in the README. Each experiment is a subcommand:

    workload     N requests drawn from the 500-question pool (tests/prompt_pool.py) with a Zipf skew,
                 sent through a fresh proxy by 1 or more concurrent clients. Optional --stream.
    direct-once  every question in the pool sent straight to the API once (the no-cache baseline).
    herd         N identical requests for a new question sent at the same moment (thundering herd).
    overhead     fresh, never-repeated questions sent alternately direct and through the proxy.
    report       reads the JSON files of the runs above and prints the summary tables.

Every run is seeded, so the same command sends the same requests in the same order. Token counts
and stop reasons come from the API's responses; nothing is estimated. A ledger file in the output
folder adds up the spend of every run, and a run stops before the total goes over --total-cap.

The API key is read from ANTHROPIC_API_KEY and is never printed or written to any file.
Pass --mock to any subcommand to run it against the fake API instead (no key, no cost).
"""
import argparse, hashlib, http.client, json, os, random, socket, ssl, statistics, subprocess, sys, threading, time
sys.path.insert(0, os.path.dirname(__file__))
from prompt_pool import SYSTEM_PROMPT, build_pool, fresh_prompts
from benchmark_claude import PRICES, PRICE_SOURCE, API_HOST, API_VERSION, percentile, free_port, proxy_stats

RETRY_STATUSES = (429, 500, 502, 503, 504, 529)


# ---------------------------------------------------------------- spend tracking
class Ledger:
    """Spend of every run, kept in <out>/ledger.json, plus a thread-safe counter for this run."""
    def __init__(self, out_dir, run_name, model, run_cap, total_cap, mock):
        self.path = os.path.join(out_dir, "ledger.json")
        self.run_name, self.model, self.mock = run_name, model, mock
        self.price_in, self.price_out = PRICES[model]
        self.lock = threading.Lock()
        self.spent, self.api_requests = 0.0, 0
        self.before = 0.0 if mock else sum(r["spend"] for r in self._load())
        self.run_cap, self.total_cap = run_cap, total_cap
        if self.before >= total_cap:
            sys.exit(f"Refusing to run: the ledger already shows ${self.before:.4f}, at the ${total_cap} cap.")

    def _load(self):
        try:
            with open(self.path) as f:
                return json.load(f)
        except FileNotFoundError:
            return []

    def cost(self, tin, tout):
        return (tin * self.price_in + tout * self.price_out) / 1e6

    def charge(self, tin, tout):
        """Called for every response the API produced. Returns False once a cap is reached."""
        with self.lock:
            self.spent += self.cost(tin, tout)
            return self.spent < self.run_cap and self.before + self.spent < self.total_cap

    def count_request(self):
        with self.lock:
            self.api_requests += 1

    def save(self):
        if self.mock:
            return
        rows = self._load()
        rows.append({"run": self.run_name, "model": self.model, "spend": round(self.spent, 6),
                     "api_requests": self.api_requests, "at": time.strftime("%Y-%m-%d %H:%M:%S")})
        with open(self.path, "w") as f:
            json.dump(rows, f, indent=1)


# ---------------------------------------------------------------- HTTP clients
def build_body(model, prompt, max_tokens, stream):
    body = {"model": model, "max_tokens": max_tokens, "system": SYSTEM_PROMPT,
            "messages": [{"role": "user", "content": prompt}]}
    if stream:
        body["stream"] = True
    return json.dumps(body).encode()


def dechunk(data):
    out, pos = b"", 0
    while True:
        eol = data.index(b"\r\n", pos)
        size = int(data[pos:eol].split(b";")[0], 16)
        if size == 0:
            return out
        out += data[eol + 2:eol + 2 + size]
        pos = eol + 2 + size + 2


def proxy_post(port, body, headers):
    """One request to the proxy over a raw socket, so the exact bytes and the time to the first
    byte can be recorded. Returns a dict; 'wire' is the response with the X-Cache line removed."""
    extra = "".join(f"{k}: {v}\r\n" for k, v in headers.items())
    req = (f"POST /v1/messages HTTP/1.1\r\nHost: 127.0.0.1\r\n{extra}"
           f"Content-Length: {len(body)}\r\n\r\n").encode() + body
    start = time.perf_counter()
    s = socket.create_connection(("127.0.0.1", port), timeout=300)
    ttfb = first_delta = None
    data = b""
    try:
        s.sendall(req)
        while chunk := s.recv(65536):
            now = time.perf_counter()
            if ttfb is None:
                ttfb = now
            data += chunk
            if first_delta is None and b"content_block_delta" in data:
                first_delta = now
    finally:
        s.close()
    end = time.perf_counter()
    head, _, payload = data.partition(b"\r\n\r\n")
    lines = head.decode("latin-1").split("\r\n")
    hdrs = {k.strip().lower(): v.strip() for k, _, v in (l.partition(":") for l in lines[1:])}
    status = int(lines[0].split()[1]) if len(lines[0].split()) > 1 else 0
    wire = data.replace(b"X-Cache: " + hdrs.get("x-cache", "").encode() + b"\r\n", b"", 1)
    if "chunked" in hdrs.get("transfer-encoding", ""):
        try:
            payload = dechunk(payload)
        except (ValueError, IndexError):
            pass
    ms = lambda t: (t - start) * 1000 if t is not None else None
    return {"ms": ms(end), "ttfb_ms": ms(ttfb), "first_delta_ms": ms(first_delta), "status": status,
            "cache": hdrs.get("x-cache", "?"), "retry_after": hdrs.get("retry-after"),
            "body": payload.decode("utf-8", "replace"), "wire": wire}


class Direct:
    def __init__(self, host, port, tls):
        self.host, self.port = host, port
        self.ctx = ssl.create_default_context() if tls else None

    def post(self, body, headers):
        start = time.perf_counter()
        if self.ctx:
            conn = http.client.HTTPSConnection(self.host, self.port, context=self.ctx, timeout=300)
        else:
            conn = http.client.HTTPConnection(self.host, self.port, timeout=300)
        try:
            conn.request("POST", "/v1/messages", body=body, headers=headers)
            resp = conn.getresponse()
            ttfb = time.perf_counter()
            text = resp.read().decode("utf-8", "replace")
            end = time.perf_counter()
            return {"ms": (end - start) * 1000, "ttfb_ms": (ttfb - start) * 1000, "first_delta_ms": None,
                    "status": resp.status, "cache": "DIRECT", "retry_after": resp.getheader("retry-after"),
                    "body": text, "wire": None}
        finally:
            conn.close()


def parse_response(text, stream):
    """(input_tokens, output_tokens, stop_reason) from a Messages API response body."""
    usage, stop = {}, None
    if stream:
        for line in text.splitlines():
            if line.startswith("data: "):
                ev = json.loads(line[6:])
                if ev.get("type") == "message_start":
                    usage.update(ev["message"].get("usage", {}))
                elif ev.get("type") == "message_delta":
                    usage.update(ev.get("usage", {}))
                    stop = ev.get("delta", {}).get("stop_reason") or stop
    else:
        obj = json.loads(text)
        usage, stop = obj.get("usage", {}), obj.get("stop_reason")
    tin = (usage.get("input_tokens") or 0) + (usage.get("cache_creation_input_tokens") or 0) \
        + (usage.get("cache_read_input_tokens") or 0)
    return tin, usage.get("output_tokens") or 0, stop


class Stopped(Exception):
    pass


def send(post, body, stream, ledger, counters):
    """Sends one request with retries on rate limits / overload. Returns the record of the final
    attempt. Every attempt that was not a cache hit reached the API and is counted."""
    for attempt in range(8):
        try:
            r = post(body)
        except OSError as e:
            with ledger.lock:
                counters["connection_errors"] += 1
            if attempt == 7:
                raise
            time.sleep(min(2 ** attempt, 30))
            continue
        if r["cache"] != "HIT":
            ledger.count_request()
        with ledger.lock:
            counters["status"][str(r["status"])] = counters["status"].get(str(r["status"]), 0) + 1
        if r["status"] == 200:
            break
        if r["status"] in RETRY_STATUSES and attempt < 7:
            with ledger.lock:
                counters["retries"] += 1
            try:
                wait = float(r["retry_after"])
            except (TypeError, ValueError):
                wait = 2 ** attempt
            time.sleep(min(max(wait, 0.5), 60))
            continue
        raise SystemExit(f"HTTP {r['status']}: {r['body'][:300]}")
    tin, tout, stop = parse_response(r["body"], stream)
    r.update(input_tokens=tin, output_tokens=tout, stop_reason=stop, attempts=attempt + 1)
    if r["cache"] != "HIT" and not ledger.charge(tin, tout):
        raise Stopped("spend cap reached")
    return r


# ---------------------------------------------------------------- setup helpers
def zipf_workload(unique, total, skew, seed):
    rng = random.Random(seed)
    weights = [1.0 / (k ** skew) for k in range(1, unique + 1)]
    return rng.choices(range(unique), weights=weights, k=total)


def start_proxy(binary, upstream, capacity, extra_env=None):
    port = free_port()
    proc = subprocess.Popen([binary], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                            env={**os.environ, "PROXY_PORT": str(port), "UPSTREAM": upstream,
                                 "CACHE_CAPACITY": str(capacity), **(extra_env or {})})
    for _ in range(100):
        try:
            proxy_stats(port)
            return proc, port
        except OSError:
            time.sleep(0.05)
    proc.kill()
    sys.exit("proxy did not start")


def proc_memory(pid):
    """Peak and current resident memory of a process, in KiB, from /proc (Linux only)."""
    out = {}
    try:
        with open(f"/proc/{pid}/status") as f:
            for line in f:
                if line.startswith(("VmHWM", "VmRSS")):
                    k, v = line.split(":")
                    out[k] = int(v.split()[0])
    except OSError:
        pass
    return out


class Env:
    """API endpoint and headers, real or mock."""
    def __init__(self, args):
        self.mock = None
        if args.mock:
            from mock_anthropic import MockAnthropic
            mp = free_port()
            self.mock = MockAnthropic(delay=args.mock_delay, port=mp)
            self.direct, self.upstream, key = Direct("127.0.0.1", mp, False), f"127.0.0.1:{mp}", "mock-key"
        else:
            key = os.environ.get("ANTHROPIC_API_KEY", "").strip()
            if not key:
                sys.exit("Set ANTHROPIC_API_KEY first (or pass --mock).")
            self.direct, self.upstream = Direct(API_HOST, 443, True), f"https://{API_HOST}"
        self.headers = {"x-api-key": key, "anthropic-version": API_VERSION, "content-type": "application/json"}

    def stop(self):
        if self.mock:
            self.mock.stop()


def new_counters():
    return {"status": {}, "retries": 0, "connection_errors": 0}


def slim(r, extra):
    """What is kept per request in the results file (never the headers or the key)."""
    keep = {k: (round(r[k], 3) if isinstance(r[k], float) else r[k]) for k in
            ("ms", "ttfb_ms", "first_delta_ms", "status", "cache", "input_tokens", "output_tokens",
             "stop_reason", "attempts")}
    keep["wire_sha256"] = hashlib.sha256(r["wire"]).hexdigest() if r.get("wire") else None
    keep["bytes"] = len(r["wire"]) if r.get("wire") else len(r["body"])
    keep.update(extra)
    return keep


def write_json(path, obj):
    with open(path, "w") as f:
        json.dump(obj, f, indent=1)
    print(f"wrote {path}")


# ---------------------------------------------------------------- experiments
def cmd_workload(args):
    pool = build_pool()
    workload = zipf_workload(len(pool), args.requests, args.skew, args.seed)
    ledger = Ledger(args.out, args.name, args.model, args.max_cost, args.total_cap, args.mock)
    env = Env(args)
    proc, port = start_proxy(args.proxy_bin, env.upstream, args.capacity)
    counters = new_counters()
    records = [None] * len(workload)
    next_i, finished, lock, stop = [0], [0], threading.Lock(), threading.Event()
    post = lambda body: proxy_post(port, body, env.headers)

    def worker():
        while not stop.is_set():
            with lock:
                i = next_i[0]
                if i >= len(workload):
                    return
                next_i[0] += 1
            body = build_body(args.model, pool[workload[i]], args.max_tokens, args.stream)
            try:
                r = send(post, body, args.stream, ledger, counters)
            except Stopped:
                stop.set()
                return
            records[i] = slim(r, {"i": i, "prompt": workload[i]})
            with lock:
                finished[0] += 1
                if finished[0] % 500 == 0:
                    print(f"  {args.name}: {finished[0]}/{len(workload)}", flush=True)

    def run_pass():
        next_i[0] = finished[0] = 0
        t0 = time.perf_counter()
        threads = [threading.Thread(target=worker) for _ in range(args.clients)]
        for t in threads: t.start()
        for t in threads: t.join()
        return time.perf_counter() - t0

    try:
        wall = run_pass()
        stats = proxy_stats(port)
        warm = None
        if args.warm_pass and not stop.is_set():   # same requests again, cache now warm: all hits
            cold_records = records[:]
            records[:] = [None] * len(workload)
            warm_wall = run_pass()
            warm = {"wall_s": warm_wall, "records": [r for r in records if r]}
            records[:] = cold_records
        mem = proc_memory(proc.pid)
        stats_end = proxy_stats(port)
    finally:
        proc.kill(); proc.wait()
        env.stop()
        ledger.save()
    out = {"experiment": "workload", "name": args.name, "mock": args.mock, "model": args.model,
           "pool": len(pool), "requests": args.requests, "skew": args.skew, "seed": args.seed,
           "max_tokens": args.max_tokens, "stream": args.stream, "clients": args.clients,
           "capacity": args.capacity, "completed": sum(1 for r in records if r), "stopped_early": stop.is_set(),
           "wall_s": wall, "proxy_stats": stats, "proxy_stats_end": stats_end, "proxy_memory_kib": mem,
           "counters": counters, "spend": ledger.spent, "api_requests": ledger.api_requests,
           "price_per_mtok": PRICES[args.model], "records": [r for r in records if r]}
    if warm:
        out["warm_pass"] = {"wall_s": warm["wall_s"], "records": warm["records"]}
    write_json(os.path.join(args.out, f"{args.name}.json"), out)
    print(summarize_workload(out))


def cmd_direct_once(args):
    pool = build_pool()
    ledger = Ledger(args.out, args.name, args.model, args.max_cost, args.total_cap, args.mock)
    env = Env(args)
    counters, records = new_counters(), []
    try:
        for idx, prompt in enumerate(pool[:args.limit]):
            body = build_body(args.model, prompt, args.max_tokens, False)
            try:
                r = send(lambda b: env.direct.post(b, env.headers), body, False, ledger, counters)
            except Stopped:
                break
            records.append(slim(r, {"prompt": idx}))
            if (idx + 1) % 50 == 0:
                print(f"  {args.name}: {idx + 1} sent", flush=True)
    finally:
        env.stop()
        ledger.save()
    write_json(os.path.join(args.out, f"{args.name}.json"),
               {"experiment": "direct-once", "name": args.name, "mock": args.mock, "model": args.model,
                "max_tokens": args.max_tokens, "counters": counters, "spend": ledger.spent,
                "api_requests": ledger.api_requests, "price_per_mtok": PRICES[args.model], "records": records})


def cmd_herd(args):
    ledger = Ledger(args.out, args.name, args.model, args.max_cost, args.total_cap, args.mock)
    env = Env(args)
    proc, port = start_proxy(args.proxy_bin, env.upstream, 1000)
    counters, trials = new_counters(), []
    try:
        for n in args.sizes:
            for t in range(args.trials):
                prompt = fresh_prompts(1, f"herd{n}x{t}")[0]
                body = build_body(args.model, prompt, args.max_tokens, False)
                before = proxy_stats(port)
                barrier, results = threading.Barrier(n), [None] * n

                def go(k):
                    barrier.wait()
                    results[k] = send(lambda b: proxy_post(port, b, env.headers), body, False, ledger, counters)
                threads = [threading.Thread(target=go, args=(k,)) for k in range(n)]
                for th in threads: th.start()
                for th in threads: th.join()
                after = proxy_stats(port)
                follow = send(lambda b: proxy_post(port, b, env.headers), body, False, ledger, counters)
                caches = [r["cache"] for r in results]
                bodies = {hashlib.sha256(r["wire"]).hexdigest() for r in results}
                trials.append({"concurrent": n, "trial": t, "miss_responses": caches.count("MISS"),
                               "hit_responses": caches.count("HIT"),
                               "upstream_calls": after["misses"] - before["misses"],
                               "distinct_answers": len(bodies), "next_request": follow["cache"],
                               "spend_so_far": ledger.spent})
                print(f"  herd n={n} trial {t}: {trials[-1]}", flush=True)
    finally:
        proc.kill(); proc.wait()
        env.stop()
        ledger.save()
    write_json(os.path.join(args.out, f"{args.name}.json"),
               {"experiment": "herd", "name": args.name, "mock": args.mock, "model": args.model,
                "max_tokens": args.max_tokens, "trials": trials, "counters": counters,
                "spend": ledger.spent, "api_requests": ledger.api_requests})


def bootstrap_ci(xs, stat, n=10000, seed=1):
    rng = random.Random(seed)
    vals = sorted(stat([rng.choice(xs) for _ in xs]) for _ in range(n))
    return vals[int(0.025 * n)], vals[int(0.975 * n) - 1]


def cmd_overhead(args):
    ledger = Ledger(args.out, args.name, args.model, args.max_cost, args.total_cap, args.mock)
    env = Env(args)
    proc, port = start_proxy(args.proxy_bin, env.upstream, 1000)
    counters = new_counters()
    dq, pq = fresh_prompts(args.pairs, "direct"), fresh_prompts(args.pairs, "proxied")
    pairs = []
    try:
        for i in range(args.pairs):
            one = lambda q: send(lambda b: env.direct.post(b, env.headers),
                                 build_body(args.model, q, args.max_tokens, False), False, ledger, counters)
            two = lambda q: send(lambda b: proxy_post(port, b, env.headers),
                                 build_body(args.model, q, args.max_tokens, False), False, ledger, counters)
            try:
                if i % 2 == 0:            # alternate which goes first
                    d = one(dq[i]); p = two(pq[i])
                else:
                    p = two(pq[i]); d = one(dq[i])
            except Stopped:
                break
            assert p["cache"] == "MISS", "overhead prompts must all be misses"
            pairs.append({"direct": slim(d, {}), "proxied": slim(p, {}), "direct_first": i % 2 == 0})
            if (i + 1) % 50 == 0:
                print(f"  overhead: {i + 1}/{args.pairs} pairs", flush=True)
    finally:
        proc.kill(); proc.wait()
        env.stop()
        ledger.save()
    d_ms = [p["direct"]["ms"] for p in pairs]
    p_ms = [p["proxied"]["ms"] for p in pairs]
    diffs = [b - a for a, b in zip(d_ms, p_ms)]
    idx = list(range(len(pairs)))
    diff_of_medians = lambda ix: statistics.median(p_ms[i] for i in ix) - statistics.median(d_ms[i] for i in ix)
    summary = {"pairs": len(pairs), "direct_median_ms": statistics.median(d_ms),
               "proxied_median_ms": statistics.median(p_ms),
               "diff_of_medians_ms": diff_of_medians(idx), "diff_of_medians_ci95": bootstrap_ci(idx, diff_of_medians),
               "median_paired_diff_ms": statistics.median(diffs),
               "median_paired_diff_ci95": bootstrap_ci(diffs, statistics.median)}
    print(json.dumps(summary, indent=1))
    write_json(os.path.join(args.out, f"{args.name}.json"),
               {"experiment": "overhead", "name": args.name, "mock": args.mock, "model": args.model,
                "max_tokens": args.max_tokens, "summary": summary, "pairs": pairs, "counters": counters,
                "spend": ledger.spent, "api_requests": ledger.api_requests})


# ---------------------------------------------------------------- reporting
def lat(rows, field="ms"):
    xs = [r[field] for r in rows if r.get(field) is not None]
    if not xs:
        return "n/a"
    return f"p50 {percentile(xs, 50):.1f} / p95 {percentile(xs, 95):.1f} / p99 {percentile(xs, 99):.1f} ms (n={len(xs)})"


def summarize_workload(d):
    recs = d["records"]
    hits = [r for r in recs if r["cache"] == "HIT"]
    misses = [r for r in recs if r["cache"] != "HIT"]
    p_in, p_out = d["price_per_mtok"]
    cost = lambda rows: sum(r["input_tokens"] * p_in + r["output_tokens"] * p_out for r in rows) / 1e6
    # Hit identity: each hit must equal the bytes of a miss recorded for the same prompt.
    seen = {}
    for r in recs:
        if r["cache"] != "HIT":
            seen.setdefault(r["prompt"], set()).add(r["wire_sha256"])
    identical = sum(1 for r in hits if r["wire_sha256"] in seen.get(r["prompt"], ()))
    capped = sum(1 for r in misses if r["stop_reason"] == "max_tokens")
    lines = [f"{d['name']}: {d['model']} skew {d['skew']} cap {d['capacity']} clients {d['clients']} "
             f"stream {d['stream']} -> {len(recs)} requests, {len(set(r['prompt'] for r in recs))} distinct",
             f"  hit rate {len(hits) / max(1, len(recs)) * 100:.2f}% ({len(hits)} hits, {len(misses)} misses; "
             f"proxy counters {d['proxy_stats']})",
             f"  hits identical to a recorded miss: {identical}/{len(hits)}",
             f"  misses ending at max_tokens: {capped}/{len(misses)}",
             f"  miss latency {lat(misses)}", f"  hit latency  {lat(hits)}",
             f"  miss TTFB {lat(misses, 'ttfb_ms')}", f"  hit TTFB  {lat(hits, 'ttfb_ms')}",
             f"  wall {d['wall_s']:.1f} s, {len(recs) / d['wall_s']:.1f} req/s; total wait {sum(r['ms'] for r in recs) / 1000:.1f} s",
             f"  billed ${cost(misses):.4f}; same responses without cache ${cost(recs):.4f}",
             f"  counters {d['counters']}; memory {d.get('proxy_memory_kib')}; spend ${d['spend']:.4f}"]
    if d.get("warm_pass"):
        w = d["warm_pass"]
        wh = [r for r in w["records"] if r["cache"] == "HIT"]
        lines.append(f"  warm pass: {len(w['records'])} requests, {len(wh)} hits, {len(w['records']) / w['wall_s']:.0f} req/s, hit {lat(wh)}")
    return "\n".join(lines)


def cmd_report(args):
    for name in args.files:
        with open(name) as f:
            d = json.load(f)
        if d["experiment"] == "workload":
            print(summarize_workload(d))
        elif d["experiment"] == "overhead":
            print(d["name"], json.dumps(d["summary"]))
        elif d["experiment"] == "herd":
            for t in d["trials"]:
                print(d["name"], t)
        else:
            recs = d["records"]
            print(d["name"], f"{len(recs)} direct requests, latency {lat(recs)}, "
                  f"max_tokens stops {sum(1 for r in recs if r['stop_reason'] == 'max_tokens')}, spend ${d['spend']:.4f}")
        print()


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)

    def common(p, name):
        p.add_argument("--name", default=name, help="run name; results go to <out>/<name>.json")
        p.add_argument("--model", default="claude-haiku-5-5", choices=sorted(PRICES))
        p.add_argument("--max-tokens", type=int, default=300)
        p.add_argument("--out", default="results", help="output folder (default: %(default)s)")
        p.add_argument("--max-cost", type=float, default=2.0, help="cap on this run's spend in dollars")
        p.add_argument("--total-cap", type=float, default=12.0, help="cap on the ledger's total spend")
        p.add_argument("--proxy-bin", default=os.environ.get("PROXY_BIN", "./proxy"))
        p.add_argument("--mock", action="store_true", help="fake API (no key, no cost, numbers not real)")
        p.add_argument("--mock-delay", type=float, default=0.05)

    p = sub.add_parser("workload"); common(p, "workload")
    p.add_argument("--requests", type=int, default=5000)
    p.add_argument("--skew", type=float, default=1.1)
    p.add_argument("--seed", type=int, default=42)
    p.add_argument("--capacity", type=int, default=1000)
    p.add_argument("--clients", type=int, default=1)
    p.add_argument("--stream", action="store_true")
    p.add_argument("--warm-pass", action="store_true", help="afterwards, send the same requests again (all hits)")
    p.set_defaults(func=cmd_workload)

    p = sub.add_parser("direct-once"); common(p, "direct_once")
    p.add_argument("--limit", type=int, default=None, help="only the first N questions of the pool")
    p.set_defaults(func=cmd_direct_once)

    p = sub.add_parser("herd"); common(p, "herd")
    p.add_argument("--sizes", type=int, nargs="+", default=[16, 64])
    p.add_argument("--trials", type=int, default=3)
    p.set_defaults(func=cmd_herd)

    p = sub.add_parser("overhead"); common(p, "overhead")
    p.add_argument("--pairs", type=int, default=250)
    p.set_defaults(func=cmd_overhead)

    p = sub.add_parser("report"); p.add_argument("files", nargs="+"); p.set_defaults(func=cmd_report)

    args = ap.parse_args()
    if hasattr(args, "out"):
        os.makedirs(args.out, exist_ok=True)
    args.func(args)


if __name__ == "__main__":
    main()
