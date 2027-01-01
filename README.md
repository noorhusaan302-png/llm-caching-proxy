# LLM Caching Proxy

A drop-in cache for LLMs, written in C. Point your app at the proxy instead of Ollama, and repeated requests come back from memory in under a millisecond instead of re-running the model. It also works in front of the Claude API over HTTPS, where a repeated request costs nothing.

No code changes: the proxy speaks the same API as your LLM server and returns its responses byte for byte.

```
your app  ──►  proxy :8080  ──►  Ollama :11434
                  │
                  └── same request again? answered from memory
```

## Try it in 2 minutes

You need [Ollama](https://ollama.com) running with any model, and a Mac or Linux terminal.

1. Download and build the proxy:

   ```bash
   git clone https://github.com/noorhusaan302-png/llm-caching-proxy.git
   cd llm-caching-proxy
   gcc -O2 -pthread -o proxy main.c -lssl -lcrypto
   ./proxy
   ```

   The build needs the OpenSSL headers: `sudo apt install libssl-dev` on Debian/Ubuntu. On a Mac, `brew install openssl` and add `-I$(brew --prefix openssl)/include -L$(brew --prefix openssl)/lib` to the gcc command.

2. In a second terminal, send the same prompt twice (swap in a model you have, e.g. `llama3.2`):

   ```bash
   curl -i http://localhost:8080/api/generate \
     -d '{"model":"llama3.2","prompt":"What is a mutex?","stream":false}'
   ```

3. The first reply says `X-Cache: MISS` and takes as long as the model. The second says `X-Cache: HIT` and comes back instantly.

To use it in your own app, change the port from `11434` to `8080`. Nothing else changes.

Questions or bugs? [Open an issue](https://github.com/noorhusaan302-png/llm-caching-proxy/issues).

## Why

Local models are slow, and apps repeat themselves: the same system prompt, the same test prompts during development, the same question from different users. Each repeat costs seconds of GPU time. This proxy remembers the answer.

## Results

| Metric | Result | Setup |
| :--- | :--- | :--- |
| Cache hit latency | about 0.5 ms (vs 1,000 ms for the model) | Mock server with a 1 s delay |
| Cached throughput | about 5,000 requests/sec, 0 errors | 1,000 requests from 50 concurrent clients |
| 20 concurrent 1-second LLM calls | about 1 s total instead of 20 s | Mock server |

Reproduce with `python3 tests/benchmark.py --mock`.

## Quick start

**1. Run the proxy**

```bash
gcc -O2 -pthread -o proxy main.c -lssl -lcrypto
./proxy
```

Or with Docker:

```bash
docker build -t llm-caching-proxy .
docker run -p 8080:8080 --add-host=host.docker.internal:host-gateway llm-caching-proxy
```

**2. Point your app at port 8080 instead of 11434**

```bash
curl http://localhost:8080/api/generate \
  -d '{"model":"llama3.2","prompt":"What is a mutex?","stream":false}'
```

Run it twice. The second reply is instant and carries the header `X-Cache: HIT`.

It works the same way with the OpenAI-style API:

```python
from openai import OpenAI
client = OpenAI(base_url="http://localhost:8080/v1", api_key="ollama")
```

## Use it with the Claude API

Set `UPSTREAM` to an `https://` address and the proxy connects over TLS. The server's certificate is always verified.

```bash
UPSTREAM=https://api.anthropic.com ./proxy
```

Then send your requests to the proxy instead of `api.anthropic.com`. Your API key goes in the request as usual and is passed on to the API:

```bash
curl -i http://localhost:8080/v1/messages \
  -H "x-api-key: $ANTHROPIC_API_KEY" \
  -H "anthropic-version: 2023-06-01" \
  -H "content-type: application/json" \
  -d '{"model":"claude-haiku-5-5","max_tokens":100,"messages":[{"role":"user","content":"What is a mutex?"}]}'
```

Run it twice. The first reply says `X-Cache: MISS` and is billed by the API. The second says `X-Cache: HIT`, never leaves your machine, and costs nothing.

With the Python SDK, only the base URL changes:

```python
import anthropic
client = anthropic.Anthropic(base_url="http://localhost:8080")
```

- **Keys are kept apart.** A hash of the API key is part of the cache key, so an answer paid for with one key is never served to a request using another. The key is never logged and never kept in the cache.
- **Streaming works** (`"stream": true`). A stream is only cached if it reached its final `message_stop` event.
- **The link from your app to the proxy is plain HTTP.** Run the proxy on the same machine as your app, or on a network you trust, because the API key travels over that link.

### Claude API results

Measured on 2026-12-12 against the real API (`api.anthropic.com`) with `tests/benchmark_claude_heavy.py`. About 53,000 requests in total, 8,698 of which reached the API.

These runs were made before cache entries had a time limit. Entries now expire after 300 seconds by default, and a run that takes longer than that will hit less often. To repeat the tables, set `CACHE_TTL_SECONDS=86400`.

**Workload.** A pool of 500 distinct developer questions (`tests/prompt_pool.py`): concepts from operating systems, concurrency, databases, networking, programming languages and engineering practice, coding tasks in 8 languages, error messages and "X vs Y" comparisons. Every request carries the same system prompt (about 400 tokens; about 535 input tokens per request in all). Requests are drawn from the pool with a Zipf-like skew: question k is picked with weight 1/k^s, seed 42, so the same command always sends the same sequence. `max_tokens` is 600, and 8% of Haiku answers (41 of 500) stopped there; the rest ended on their own. Both the proxy and the direct baseline open a new connection for every request. Token counts are the `usage` values returned by the API.

Prices: `claude-haiku-5-5` $0.10 / $0.50 and `claude-sonnet-5-5` $2 / $10 per million input / output tokens, from https://platform.claude.com/docs/en/about-claude/pricing on 2026-12-12.

**Cost and waiting time.** `claude-haiku-5-5`, non-streaming, 5,000 requests per run, one client, cache big enough for every question.

| Skew s | Distinct questions sent | Hit rate | Cost without cache | Cost through proxy | Saved | Total wait without / with cache |
| :--- | :--- | :--- | :--- | :--- | :--- | :--- |
| 0.8 | 487 | 90.3% | $1.120 | $0.110 | 90.2% | 2.7 h / 15.9 min |
| 1.1 | 439 | 91.2% | $1.104 | $0.099 | 91.0% | 2.6 h / 14.3 min |
| 1.4 | 307 | 93.9% | $1.062 | $0.069 | 93.5% | 2.5 h / 9.9 min |

"Without cache" was not measured by sending all 5,000 requests straight to the API. Instead every question in the pool was sent straight to the API once, and the cost and time of that request were multiplied by the number of times the question appears in the workload. "Through proxy" is what the API actually billed during the proxied run. With 5,000 requests over 500 questions, a cache that holds every question can't drop below a 90% hit rate, so the skew barely moves it; the cache size table below shows lower hit rates.

**Latency.** Skew 1.1 run, measured by the client from connect to the last byte.

| | p50 | p95 | p99 |
| :--- | :--- | :--- | :--- |
| Cache hit (4,561 requests) | 0.1 ms | 0.3 ms | 0.4 ms |
| Cache miss through the proxy (439) | 1,904 ms | 2,969 ms | 3,374 ms |
| Straight to the API (500) | 1,924 ms | 2,942 ms | 3,416 ms |

**Added latency on a miss.** 250 new questions straight to the API and 250 through the proxy, alternating which goes first, `max_tokens` 20, every one a miss. Median 429.0 ms direct and 428.4 ms through the proxy: a difference of -0.6 ms, 95% bootstrap confidence interval -8.9 ms to +9.1 ms. Any overhead the proxy adds is smaller than the API's own variation at this sample size.

**Cache size.** Skew 1.1, 5,000 requests, 439 distinct questions, with the cache limited by `CACHE_CAPACITY`. Each run's hit rate equals an LRU simulation of the same request sequence exactly.

| `CACHE_CAPACITY` | Hit rate | Cost through proxy | Saved |
| :--- | :--- | :--- | :--- |
| 50 | 62.4% | $0.421 | 61.9% |
| 100 | 73.9% | $0.291 | 73.6% |
| 200 | 83.9% | $0.179 | 83.7% |
| 1000 (holds all) | 91.2% | $0.099 | 91.0% |

**Concurrent clients.** Same skew 1.1 workload, fresh cache, then the same 5,000 requests again with the cache warm.

| Clients | Throughput, cold cache | Hit rate | Hit p50 / p99 | Miss p50 / p99 | Rate-limit (429) replies, retried | Errors | Throughput, warm cache |
| :--- | :--- | :--- | :--- | :--- | :--- | :--- | :--- |
| 1 | 5.8 req/s | 91.2% | 0.1 / 0.4 ms | 1,904 / 3,374 ms | 0 | 0 | not run |
| 16 | 82.9 req/s | 90.3% | 0.1 / 0.4 ms | 1,912 / 3,434 ms | 0 | 0 | 4,483 req/s |
| 64 | 78.3 req/s | 89.6% | 0.1 / 0.5 ms | 1,877 / 3,427 ms | 653 | 0 | 4,539 req/s |

At 64 clients the account's API rate limit, not the proxy, set the pace: 653 requests got a 429 and were retried after a wait, so 64 clients were no faster than 16. Warm-cache throughput was limited by the Python test client on a 2-core machine, not by the proxy. The hit rate is a little lower with many clients because the proxy does not merge identical requests that are in flight at the same time: with 16 clients there were 486 upstream calls for 439 questions (47 duplicates), with 64 clients 522 (83 duplicates). Sending the same new question from N clients at the same instant gave 16 upstream calls for N = 16 (3 of 3 trials); for N = 64 all 64 reached the API, 21 to 25 of them were answered and billed, and the rest were refused with a 429 and then answered from the cache when retried.

The duplicate upstream calls in this section were measured before the proxy merged identical requests in flight; see [Identical requests in flight](#identical-requests-in-flight) for what it does now.

**Streaming.** 600 streamed requests (`"stream": true`), skew 1.1, 174 distinct questions, 71.0% hit rate. All 426 hits were byte-for-byte the same as the recorded stream (the whole HTTP response, apart from the `X-Cache` line). Time to the first byte: 349 ms p50 / 473 ms p95 on a miss, 0.2 ms / 0.3 ms on a hit. A hit replays the whole stream at once, not at the model's pace.

**A pricier model.** `claude-sonnet-5-5`, 1,000 requests, skew 1.1, 245 distinct questions: 75.5% hit rate, $1.62 billed instead of $6.80 (76.2% less; here "without cache" is each cached answer's own `usage` times the number of times it was served). Miss p50 4,816 ms through the proxy, 4,611 ms straight to the API (100 requests). Sonnet's answers were longer: 68% of them stopped at `max_tokens` 600.

**Memory.** Peak resident memory of the proxy (`VmHWM`): 7.5 MB idle, 10.7 MB with 487 cached Haiku responses (about 3 KB each, plus the key, which contains the full request body), 19.4 MB during the 64-client run.

How much the cache saves depends on how often your prompts repeat. The repeat pattern here is made up (a Zipf-like skew over a fixed pool of questions), so quote the hit rate next to any saving.

```bash
export ANTHROPIC_API_KEY=...                # read from the environment, never printed or saved
python3 tests/benchmark_claude.py           # quick check: 200 requests, refuses to run if it could cost more than $2
CACHE_TTL_SECONDS=86400 python3 tests/benchmark_claude_heavy.py workload --skew 1.1 --max-tokens 600 --out results   # one run of the tables above
python3 tests/benchmark_claude_heavy.py --help                                                # all experiments
python3 tests/benchmark_claude.py --mock    # fake API, no key: only checks that the script works
```

## What gets cached

| Request | Behavior |
| :--- | :--- |
| `POST /api/generate`, `/api/chat` (Ollama) | Cached |
| `POST /v1/chat/completions`, `/v1/completions` (OpenAI-compatible) | Cached |
| `POST /v1/messages` (Claude API) | Cached |
| `GET /proxy/stats`, `/healthz`, `/readyz`, `/metrics` | Answered by the proxy, see the counters below |
| Everything else (`/api/tags`, `/api/pull`, ...) | Passed through, never cached |

- **Cache key:** the path, a hash of the credentials (`x-api-key` and `Authorization`), the `anthropic-version` and `anthropic-beta` headers, and the exact request body. The model, prompt, messages and options all have to match, so the same prompt sent to two models gets two entries.
- **Streaming works.** A streamed response is forwarded live as it arrives, recorded, and replayed on the next identical request.
- **Unknown request headers skip the cache.** A header the proxy doesn't know could change the answer, so that request goes straight to the model (`X-Cache: BYPASS`). The `X-Stainless-*` headers that the OpenAI and Anthropic SDKs add are fine.
- **Only successful responses are cached.** Errors always go back to the model.
- Every response has an `X-Cache` header: `HIT`, `MISS` or `BYPASS`.

`GET /proxy/stats` returns the proxy's counters as JSON:

```json
{"hits": 3, "misses": 1, "entries": 1, "capacity": 100, "coalesced": 0, "in_flight": 0, "waiting": 0}
```

| Field | Meaning |
| :--- | :--- |
| `hits` | Requests answered straight from the cache |
| `misses` | Cacheable requests sent upstream |
| `coalesced` | Requests that waited for an identical request already on its way upstream and were answered from its response |
| `entries`, `capacity` | Responses in the cache now, and the most it keeps |
| `in_flight` | Upstream calls that other requests can currently wait on (0 when idle) |
| `waiting` | Requests waiting on one of those right now |

## Identical requests in flight

A cache alone doesn't help when the same new request arrives several times at once: the first one hasn't finished, so nothing is cached yet, and every copy goes to the model and is billed. The proxy merges them. The first request makes the upstream call; identical requests that arrive while it is running wait, and are then answered from its response. "Identical" means the same cache key, so different bodies or different API keys are never merged.

N identical requests for a new question sent at the same moment, with merging off and on (same binary, `COALESCE=0` vs the default):

| Identical requests | Merging | Upstream calls | Billed tokens | Wall time | Latency p50 / p99 |
| :--- | :--- | :--- | :--- | :--- | :--- |
| 16 | off | 16 | 7,520 to 7,696 | 1.91 s | 1,908 / 1,921 ms |
| 16 | on | 1 | 478 to 483 | 1.90 s | 1,902 / 1,904 ms |
| 64 | off | 64 | 30,336 to 30,656 | 1.99 s | 1,925 / 1,986 ms |
| 64 | on | 1 | 475 to 477 | 1.92 s | 1,911 / 1,923 ms |

**These numbers are from a fake API, not the real one.** The upstream was `tests/mock_anthropic.py` answering after a fixed 1.9 s (close to the median miss measured against the real API above), on a 2-core machine, 3 trials per row, all replies 200 and byte-identical within a trial when merging is on. "Billed tokens" are the `usage` values of the answers the fake API produced, per trial. The fake API has no rate limit, so with merging off all 64 calls are answered; the real API refused most of them with a 429. Reproduce with `python3 tests/benchmark_coalesce.py`.

The same Zipf workload as in the Claude API results (5,000 requests, skew 1.1, 439 distinct questions), again against the fake API with a 1.9 s delay (`tests/benchmark_claude_heavy.py workload --mock --mock-delay 1.9`):

| Clients | Upstream calls, merging off | Upstream calls, merging on | Requests answered by waiting |
| :--- | :--- | :--- | :--- |
| 16 | 479 (40 duplicates) | 439 (0 duplicates) | 40 |
| 64 | 604 (165 duplicates) | 439 (0 duplicates) | 181 |

How it behaves:

- **A request that waited gets `X-Cache: HIT`.** Its reply is byte for byte what a cache hit would be. `/proxy/stats` counts it under `coalesced`, not `hits`.
- **Streaming is not shared live.** A waiting request gets the whole recorded stream at once when the first request's stream has finished, so its time to the first byte is the first request's total time. Sending the stream to every waiting client as it arrives is future work.
- **Only complete, successful responses are shared.** If the first request fails (an error status, a cut-off body, a response too large to cache), the waiting requests start over: one of them makes the upstream call and the rest wait for that one, so a failing upstream gets one call at a time instead of all of them at once. A request waits behind at most two others; after that it makes its own call, so every client gets an answer of its own and N requests never cause more than N upstream calls.
- **Waiting is bounded.** A request waits at most `COALESCE_TIMEOUT_MS` (default 2 minutes) for the request ahead of it. Then one waiting request makes a new upstream call and the others wait for that one.
- **Clients that leave.** If the first request's client disconnects while others are waiting, the proxy keeps reading the upstream response for them. A waiting client whose connection is reset stops waiting within a quarter of a second; one that closes normally is only noticed when its answer is written.
- `COALESCE=0` turns all of this off.

## Cache isolation

By default, eligible cache keys include the request path, body, relevant version headers, and a SHA-256 digest of the full forwarded API key and authorization value. Different credentials have separate cache entries. Anonymous requests share an anonymous cache namespace, so the default is suitable only when that sharing is acceptable.

Set `PROXY_TENANT_KEYS` to comma-separated, distinct 64-character hexadecimal secrets to isolate cache namespaces. A supplied invalid tenant key is rejected; requests without a tenant key bypass the cache when keys are configured. Tenant keys are not forwarded upstream. Set `CACHE_STRICT_TRUST=1` to require a tenant key or explicit trusted-local mode and bypass credential-bearing requests. `CACHE_TRUSTED_LOCAL=1` enables anonymous caching in a single trusted local domain and bypasses credential-bearing requests; `CACHE_TRUSTED_LOCAL=0` disables anonymous caching without a configured tenant. Keep the proxy behind an authenticated TLS ingress when used by multiple tenants.

## Configuration

Set with environment variables:

| Variable | Default | Meaning |
| :--- | :--- | :--- |
| `PROXY_PORT` | `8080` | Port the proxy listens on |
| `PROXY_BIND` | `127.0.0.1` | Address the proxy listens on. The default accepts connections from this computer only; `0.0.0.0` opens it to the network (the Docker image sets this) |
| `UPSTREAM` | `127.0.0.1:11434` | Your LLM server, as `host:port` (plain HTTP) or `https://host[:port]` (TLS, port 443 by default) |
| `CACHE_CAPACITY` | `100` | Number of responses kept; the least recently used is evicted |
| `UPSTREAM_CA_FILE` | not set | Extra CA certificates (PEM file) to trust for an `https://` upstream, on top of the system's |
| `COALESCE` | `1` | `0` stops identical requests in flight from being merged: each one goes upstream |
| `COALESCE_TIMEOUT_MS` | `120000` | Longest a request waits for an identical request ahead of it before a new upstream call is made |
| `CACHE_TTL_SECONDS` | `300` | How long a cached response is kept |
| `CACHE_MAX_BYTES` | `67108864` | Most memory the cached responses can use in total (64 MiB) |
| `IO_TIMEOUT_SECONDS` | `120` | Longest wait for the upstream to send something, and for a client to finish sending its request. Raise it if your model can take longer than this to answer |
| `PROXY_WORKERS` | `32` | Requests handled at the same time |
| `PROXY_QUEUE` | `64` | Connections that can wait for a worker; when it is full the proxy answers 503 |
| `REJECT_LINGER_MS` | `2000` | How long a rejected client may keep uploading before the connection is reset |
| `SHUTDOWN_TIMEOUT_SECONDS` | `25` | Longest the proxy waits for running requests when it is stopped |
| `LOG_REQUESTS` | `0` | `1` logs each request |
| `PROXY_TENANT_KEYS`, `CACHE_STRICT_TRUST`, `CACHE_TRUSTED_LOCAL` | not set | See [Cache isolation](#cache-isolation) |

```bash
UPSTREAM=127.0.0.1:1234 CACHE_CAPACITY=1000 ./proxy   # e.g. LM Studio on port 1234
```

## How it works

- **Worker pool.** A fixed number of POSIX threads take connections from a bounded queue, so one slow model call doesn't block anyone else and a burst of clients can't start unlimited threads.
- **LRU cache.** A doubly linked list keeps entries in order of use, and a hash table finds an entry in O(1). One mutex protects both.
- **In-flight table.** A second hash table, with its own mutex, holds one entry per request that is on its way upstream right now. The first request for a key creates the entry and makes the call; identical requests sleep on the entry's condition variable. The entry is reference-counted, so it outlives whichever side finishes first, and the first request always wakes the others on its way out, whether it succeeded or not. Neither mutex is held during network I/O.
- **Raw sockets.** HTTP is parsed by hand on POSIX stream sockets. The only dependency beyond libc is OpenSSL, for TLS to `https://` upstreams and for hashing API keys.

## Tests

The tests run against a fake Ollama server (`tests/mock_ollama.py`) and a fake Claude API (`tests/mock_anthropic.py`), so no GPU, model or API key is needed.

```bash
gcc -O2 -pthread -o proxy main.c -lssl -lcrypto
python3 -m unittest discover -s tests            # 71 tests
python3 -m unittest discover -s hardening_tests  # 51 tests
./proxy & python3 tests/benchmark.py --mock      # latency and throughput
```

They cover hits and misses, byte-identical replay, streaming, the Ollama, OpenAI and Claude endpoints, pass-through, errors, LRU eviction, 20 parallel misses, and 1,000 requests from 50 clients. The Claude tests also check that the API headers are forwarded, that two API keys never share a cache entry, that the key never appears in the log, and that an HTTPS upstream with an untrusted certificate, or a certificate for a different name, is refused. The coalescing tests send 16 and 64 identical requests at once (JSON and streaming, Ollama and Claude endpoints) and check for exactly one upstream call and identical replies; check that different bodies and different API keys are never merged; make the first request fail (a 500, a cut-off body, a stall past the timeout) and check that the others recover within a fixed number of upstream calls; disconnect clients while they wait; and finish with a random stress test (24 clients, a few keys at a time, an upstream that fails at random; `STRESS_SECONDS` sets its length). The rest cover the worker pool and queue, timeouts, cache limits, header checks and tenant isolation. Before the SDK header fix, both suites also passed under AddressSanitizer, UndefinedBehaviorSanitizer and ThreadSanitizer on Linux ARM64.

## Limitations

- **Exact match only.** "What is a mutex?" and "what is a mutex" are different entries. There is no semantic matching.
- **Cached answers repeat.** With a temperature above 0 you'd normally get a different answer each time; through the cache you get the first one until it's evicted.
- **In memory only.** The cache is empty after a restart.
- **The proxy itself listens on plain HTTP.** The upstream can be HTTPS, but your app talks to the proxy without TLS, so keep the two on the same machine or a trusted network.
- **One new upstream connection per miss.** Connections aren't reused, so a miss to an HTTPS API pays for a TLS handshake each time. Outbound HTTP proxies (`HTTPS_PROXY`) aren't supported.
- **Size limits.** Request bodies up to 8 MB; responses up to 32 MB are cached, larger ones just pass through.
- **A client that disconnects mid-stream** gets no cache entry for that request, unless identical requests were waiting on it.
- **Merged requests don't stream live.** A request that waited for an identical one gets the whole response at once (see [Identical requests in flight](#identical-requests-in-flight)).

## Project structure

```text
llm-caching-proxy/
├── main.c               # Proxy, worker pool, LRU cache, HTTP handling
├── Dockerfile
├── tests/
│   ├── mock_ollama.py        # Fake Ollama server for testing
│   ├── mock_anthropic.py     # Fake Claude API for testing
│   ├── client.py             # Tiny raw-socket HTTP client used by the tests
│   ├── test_proxy.py         # Integration tests (Ollama, OpenAI)
│   ├── test_claude.py        # Integration tests (Claude API, HTTPS)
│   ├── test_coalesce.py      # Concurrency tests (identical requests in flight)
│   ├── benchmark.py          # Latency and throughput benchmark
│   ├── benchmark_coalesce.py # Identical simultaneous requests, merging off vs on (fake API)
│   ├── benchmark_claude.py   # Quick cost and latency benchmark against the Claude API
│   ├── benchmark_claude_heavy.py  # Larger Claude API experiments (cost, cache size, concurrency, streaming)
│   ├── prompt_pool.py        # The 500 developer questions used by the heavy benchmark
│   └── test_*.py             # Limits, timeouts, header checks, worker pool, tenant isolation
├── hardening_tests/     # Cache policy, operations and TLS tests
└── README.md
```
