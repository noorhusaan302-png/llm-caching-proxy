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

Measured on 2026-12-12 against the real API with `python3 tests/benchmark_claude.py`: model `claude-haiku-5-5`, non-streaming, `max_tokens` 60. The workload is 200 requests drawn from 50 developer questions with a Zipf-like skew (weight 1/k^1.1, seed 42), which came to 41 distinct prompts, sent once straight to the API and once through the proxy. Token counts are the `usage` values returned by the API.

| Metric | Direct to API | Through the proxy |
| :--- | :--- | :--- |
| Cache hit rate | n/a | 79.5% (159 hits, 41 misses) |
| Latency p50 / p95, cache miss | 570 ms / 670 ms | 621 ms / 728 ms |
| Latency p50 / p95, cache hit | n/a | 0.2 ms / 0.5 ms |
| Total time waiting on responses | 116.2 s | 25.8 s |
| Input / output tokens billed | 8,557 / 11,982 | 1,752 / 2,456 |
| Cost | $0.006847 | $0.001403 (79.5% less) |

Price used: $0.10 per million input tokens and $0.50 per million output tokens for `claude-haiku-5-5`, from https://platform.claude.com/docs/en/about-claude/pricing on 2026-12-12. This is one run; both sides open a new connection for every request.

How much the cache saves depends on how often your prompts repeat. The benchmark's repeat pattern is made up (a few questions asked often, most asked rarely), so quote the hit rate next to any saving.

```bash
export ANTHROPIC_API_KEY=...                # read from the environment, never printed or saved
python3 tests/benchmark_claude.py           # real API; refuses to run if it could cost more than $2
python3 tests/benchmark_claude.py --mock    # fake API, no key: only checks that the script works
```

## What gets cached

| Request | Behavior |
| :--- | :--- |
| `POST /api/generate`, `/api/chat` (Ollama) | Cached |
| `POST /v1/chat/completions`, `/v1/completions` (OpenAI-compatible) | Cached |
| `POST /v1/messages` (Claude API) | Cached |
| `GET /proxy/stats` | Answered by the proxy: `{"hits": 3, "misses": 1, "entries": 1, "capacity": 100}` |
| Everything else (`/api/tags`, `/api/pull`, ...) | Passed through, never cached |

- **Cache key:** the path, a hash of the credentials (`x-api-key` and `Authorization`), the `anthropic-version` and `anthropic-beta` headers, and the exact request body. The model, prompt, messages and options all have to match, so the same prompt sent to two models gets two entries.
- **Streaming works.** A streamed response is forwarded live as it arrives, recorded, and replayed on the next identical request.
- **Only successful responses are cached.** Errors always go back to the model.
- Every response has an `X-Cache` header: `HIT`, `MISS` or `BYPASS`.

## Configuration

Set with environment variables:

| Variable | Default | Meaning |
| :--- | :--- | :--- |
| `PROXY_PORT` | `8080` | Port the proxy listens on |
| `PROXY_BIND` | `127.0.0.1` | Address the proxy listens on. The default accepts connections from this computer only; `0.0.0.0` opens it to the network (the Docker image sets this) |
| `UPSTREAM` | `127.0.0.1:11434` | Your LLM server, as `host:port` (plain HTTP) or `https://host[:port]` (TLS, port 443 by default) |
| `CACHE_CAPACITY` | `100` | Number of responses kept; the least recently used is evicted |
| `UPSTREAM_CA_FILE` | not set | Extra CA certificates (PEM file) to trust for an `https://` upstream, on top of the system's |

```bash
UPSTREAM=127.0.0.1:1234 CACHE_CAPACITY=1000 ./proxy   # e.g. LM Studio on port 1234
```

## How it works

- **Thread per connection.** Each client gets its own POSIX thread, so one slow model call doesn't block anyone else.
- **LRU cache.** A doubly linked list keeps entries in order of use, and a hash table finds an entry in O(1). One mutex protects both.
- **Raw sockets.** HTTP is parsed by hand on POSIX stream sockets. The only dependency beyond libc is OpenSSL, for TLS to `https://` upstreams and for hashing API keys.

## Tests

The tests run against a fake Ollama server (`tests/mock_ollama.py`) and a fake Claude API (`tests/mock_anthropic.py`), so no GPU, model or API key is needed.

```bash
gcc -O2 -pthread -o proxy main.c -lssl -lcrypto
python3 tests/test_proxy.py        # 18 integration tests (Ollama and OpenAI endpoints)
python3 tests/test_claude.py       # 18 integration tests (Claude API, HTTPS upstream)
python3 tests/benchmark.py --mock  # latency and throughput
```

They cover hits and misses, byte-identical replay, streaming, the Ollama, OpenAI and Claude endpoints, pass-through, errors, LRU eviction, 20 parallel misses, and 1,000 requests from 50 clients. The Claude tests also check that the API headers are forwarded, that two API keys never share a cache entry, that the key never appears in the log, and that an HTTPS upstream with an untrusted certificate, or a certificate for a different name, is refused. Both suites also pass under AddressSanitizer, UndefinedBehaviorSanitizer and ThreadSanitizer.

## Limitations

- **Exact match only.** "What is a mutex?" and "what is a mutex" are different entries. There is no semantic matching.
- **Cached answers repeat.** With a temperature above 0 you'd normally get a different answer each time; through the cache you get the first one until it's evicted.
- **In memory only.** The cache is empty after a restart, and entries don't expire by time.
- **The proxy itself listens on plain HTTP.** The upstream can be HTTPS, but your app talks to the proxy without TLS, so keep the two on the same machine or a trusted network.
- **One new upstream connection per miss.** Connections aren't reused, so a miss to an HTTPS API pays for a TLS handshake each time. Outbound HTTP proxies (`HTTPS_PROXY`) aren't supported.
- **Size limits.** Request bodies up to 8 MB; responses up to 32 MB are cached, larger ones just pass through.
- **A client that disconnects mid-stream** gets no cache entry for that request.

## Project structure

```text
llm-caching-proxy/
├── main.c               # Proxy, worker threads, LRU cache, HTTP handling
├── Dockerfile
├── tests/
│   ├── mock_ollama.py        # Fake Ollama server for testing
│   ├── mock_anthropic.py     # Fake Claude API for testing
│   ├── client.py             # Tiny raw-socket HTTP client used by the tests
│   ├── test_proxy.py         # Integration tests (Ollama, OpenAI)
│   ├── test_claude.py        # Integration tests (Claude API, HTTPS)
│   ├── benchmark.py          # Latency and throughput benchmark
│   └── benchmark_claude.py   # Cost and latency benchmark against the Claude API
└── README.md
```
