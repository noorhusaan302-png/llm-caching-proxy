# LLM Caching Proxy

A C reverse proxy for local Ollama and selected OpenAI-compatible endpoints.
It relays generation requests and reuses eligible responses for identical
requests, either inside one trusted domain or per tenant key.

Version: `1.0.0-rc.1`. See [production readiness](PRODUCTION_READINESS.md) for
what has and has not been verified.

## Architecture

```mermaid
flowchart LR
    C[Client] -->|TLS| N[nginx ingress: routes, rate limits]
    N -->|HTTP| A[Accept loop]
    C -.->|local use: plain HTTP| A
    A -->|queue has room| Q[Bounded queue]
    A -->|queue full| R[Rejection drain: 512 sockets, 503, 2 s, 64 KiB]
    Q --> W[Fixed worker pool]
    W -->|eligible lookup| K[Per-tenant TTL + byte-bounded LRU]
    W -->|miss leader or bypass| U[Model server]
    U --> W
    A --> L[JSON event log on stderr]
    W --> L
```

```mermaid
sequenceDiagram
    participant C as Client
    participant P as Proxy worker
    participant K as Cache
    participant U as Model server
    C->>P: POST /api/generate + tenant key
    P->>K: lookup(tenant, path, body)
    alt hit
        K-->>P: stored response
        P-->>C: response, X-Cache: HIT
    else miss
        Note over K: identical concurrent misses wait for this one
        P->>U: forward (tenant key removed)
        U-->>P: response
        P-->>C: relay, X-Cache: MISS or BYPASS
        P->>K: store if complete and eligible
    end
```

## Start locally

You need a C compiler with POSIX threads, and Python 3 for tests.
With Ollama already running locally, build and start the proxy with one command:

```sh
cc -Wall -Wextra -Werror -O2 -pthread -o proxy main.c && CACHE_TRUSTED_LOCAL=1 ./proxy
```

In another terminal, try a request:

```sh
curl -i http://127.0.0.1:8080/api/generate \
  -H 'Content-Type: application/json' \
  -d '{"model":"qwen2.5-coder:1.5b","prompt":"What is an LRU cache?","stream":false}'
```

Repeat the request to see `X-Cache: HIT`. The key covers the tenant, endpoint
and exact request body. Authorization, Cookie, x-api-key, request
Cache-Control, and unrecognized headers cause a bypass. For shared use, set
`PROXY_TENANT_KEYS` as described in [SECURITY.md](SECURITY.md).

## Recent local measurements and limitations

On macOS ARM64 with a local mock upstream, 20 ten-second TLS reuse trials
averaged 35.99 HTTP 200 responses/s and 1,205.46 rate-limit 503 responses/s;
five trials with additional CPU load averaged 35.98 HTTP 200 responses/s and
508.74 503 responses/s. These 503s are rejected requests, not successful model
responses. The previous 12 timeouts were **not reproduced**; their cause is
unknown. Summary: `tls-reuse-final-ast-done/summary.json`; detailed local captures are not published.

A separate single-client local Ollama Qwen 2.5 Coder 1.5B run with eight output
tokens measured cache-miss median/p95 of 45.78/54.93 ms (20 misses) and cache-hit
median/p95 of 0.23/1.03 ms (20 hits). The model was installed but not loaded
before the benchmark. These short local measurements do not establish production
capacity; hosted Linux CI and native Linux x86-64 remain unverified. Results:
`benchmark_qwen_ast_done.jsonl`.

## Configuration

| Variable | Default | Meaning |
| --- | --- | --- |
| `PROXY_BIND` | `127.0.0.1` | IPv4 bind address |
| `PROXY_PORT` | `8080` | Listen port |
| `UPSTREAM` | `127.0.0.1:11434` | Model server host and port |
| `PROXY_WORKERS` | `32` | Worker threads (max 128) |
| `PROXY_QUEUE` | `64` | Admitted sockets waiting for a worker (max 1024) |
| `PROXY_TENANT_KEYS` | unset | Up to 32 comma-separated 64-hex-character secrets |
| `CACHE_TRUSTED_LOCAL` | `0` | `1` caches for a single local trust domain |
| `CACHE_TTL_SECONDS` | `300` | Lifetime since insertion |
| `CACHE_CAPACITY` | `100` | Maximum cached entries |
| `CACHE_MAX_BYTES` | `67108864` | Accounted bytes for entries, keys and responses |
| `IO_TIMEOUT_SECONDS` | `120` | Socket timeout and upstream connect wait |
| `REJECT_LINGER_MS` | `2000` | How long a rejected socket may keep sending |
| `SHUTDOWN_TIMEOUT_SECONDS` | `25` | Graceful drain limit, then forced exit 1 |
| `LOG_REQUESTS` | `0` | `1` logs one JSON line per proxied request |

The Compose files default `PROXY_WORKERS=8`, `PROXY_QUEUE=16` and
`LOG_REQUESTS=1`.

## Operating it

| Endpoint | Meaning |
| --- | --- |
| `GET /healthz` | The process is accepting and a worker answered |
| `GET /readyz` | The model server accepts TCP connections |
| `GET /metrics` | JSON counters and gauges |

Events are written to stderr as one JSON object per line: `startup`,
`request`, `overload`, `upstream_error`, `accept_error`, `shutdown_begin`,
`shutdown_complete` and `shutdown_timeout`. They never contain prompts,
responses, tenant keys or unrecognized paths.

`scripts/check_proxy.py` turns health, readiness and counter changes into an
exit status of 0, 1 or 2 for a scheduler or monitoring agent. See
[DEPLOYMENT.md](DEPLOYMENT.md) and [INCIDENT_RESPONSE.md](INCIDENT_RESPONSE.md).

## Tests

```sh
cc -Wall -Wextra -Werror -O2 -pthread -o proxy main.c
python3 -m unittest discover -s tests -v   # 49 tests, ephemeral ports
python3 tests/tls_integration.py           # needs Docker and openssl
python3 tests/rejection_exhaustion.py ./proxy
python3 tests/late_client_probe.py ./proxy
```

Sustained and saturation commands are in
[BENCHMARK_REPORT.md](BENCHMARK_REPORT.md). The code walkthrough is in
[DEVELOPER_GUIDE.md](DEVELOPER_GUIDE.md).

## Limits

The proxy implements a subset of HTTP/1.x with fixed-length request bodies.
Chunked upstream replies are relayed without caching. It has no TLS of its
own, no total deadline on a streaming response and no timeout on DNS lookup.
Cached responses repeat one sampled output for the life of the entry, and a
model update can require a restart to clear the cache. The cache is in memory
and is lost on restart. Under overload, a rejected client that keeps sending
for more than `REJECT_LINGER_MS`, sends more than 64 KiB, or is evicted from a
full rejection pool can still receive a TCP reset after the 503.
