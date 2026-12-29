# LLM proxy developer guide

This project is a small C reverse proxy for local inference. It gives you a
concrete way to study socket I/O, HTTP framing, thread coordination and cache
policy. Start with the Python client and a single request before reading the
cache code.

```mermaid
flowchart LR
    C[Client] --> W[Bounded worker pool]
    W --> P[Parse HTTP request]
    P --> E{Eligible for caching?}
    E -->|No| U[Local upstream]
    E -->|Yes| K[Lookup key in cache]
    K -->|Hit| C
    K -->|Miss leader| U
    K -->|Same key in flight| K
    U --> R[Validate headers and relay response]
    R --> C
    R -->|Complete and eligible| K
```

## Read the code in this order

1. Read `tests/client.py` to see the request bytes and the response reader.
2. Follow `main` and `handle_client` in `main.c`. Start with bypass so you
   can trace the accepted socket, request body, upstream connection and cleanup.
3. Study `complete_response`, then trace the hit and miss paths.
4. Read `cache_lookup`, `cache_put`, `cache_remove` and `flight_end`.
5. Read `tests/mock_ollama.py`, both test suites and the benchmark driver.
6. Use `BENCHMARK_REPORT.md` to connect the code to measured behavior.

## Request lifecycle and invariants

Each admitted TCP connection is taken by one worker from a fixed pool. It reads bounded headers and a
bounded Content-Length body. The proxy forwards selected headers and requests
connection closure from the upstream. It waits for complete upstream headers
before relaying them and inserts its own cache status header. Response bytes
continue to stream while an eligible response is recorded. A complete declared
length must match the bytes received before insertion. Chunked responses can
be relayed but are excluded from caching. Close-delimited streams depend on
the upstream following that protocol correctly. Socket timeouts bound
individual I/O waits. DNS resolution and total request time have separate
limitations.

The key is endpoint plus exact body, so a different model, option, message
history or raw JSON representation can produce a different key. The cache
only accepts requests with supported content types and bypasses recognized
credential and cache-control headers. Each process has one cache. For multiple
trust domains, run separate instances with separate ingress controls or leave
caching disabled. A caller-provided identity header would not be proof of
tenant identity.

The hash table locates candidate entries and full string equality checks
for collisions. The doubly linked list keeps the most recently used entry
at the front and the eviction candidate at the back. A mutex protects both
indexes, the byte accounting and the list of active misses. TTL uses elapsed
monotonic time since insertion. A hit updates recency without extending TTL.
Expired entries are removed on access, and the entry and byte budgets still
bound resident entries that are never accessed again. The byte budget includes
keys, responses and entry structs. Threads, allocator overhead, response
recording buffers and temporary copies sit outside that budget.

A miss registers a producer under the same mutex as the lookup. Followers
wait on a condition variable, recheck after waking and can hit the completed
entry. If a producer fails or the response is uncacheable, another worker
can become the producer. Independent keys do network I/O concurrently.
The worker copies a cached response while holding the mutex and writes
after unlocking, so eviction cannot invalidate a client buffer. This is
simpler than reference counting but adds copying and lock time.

## Changes and verification

The original implementation had entry-count eviction, could replay a
truncated response and could run duplicate upstream requests for the same
key. Earlier work added framing checks and credential bypass. The current
version adds TTL, a resident byte budget, opt-in caching, coalescing and
bounded connect and socket waits. See the implementation report and raw
benchmark records for comparisons.

```sh
cc -Wall -Wextra -Werror -O2 -pthread -o proxy main.c
python3 -m unittest discover -s tests -v
python3 tests/benchmark_mixed.py --count 40 --workers 4
```

Start an already-installed local Ollama server and see the README for the
equivalent real-model command. Cache ratios are constructed, and the
benchmark excludes priming from timing. RSS is sampled after each workload.
Short runs make p95 unstable. Compare matching concurrency, prompts, model,
and cache ratios. Compare response headers and bytes independently of timings.

## Interview questions

- **Why both a hash table and a list?** A table provides expected constant-time
  lookup, while the list provides constant-time recency updates and eviction
  after lookup. A poor bucket distribution can still increase lookup cost.
- **How do you prevent two workers from becoming the producer?** Lookup and
  producer registration occur in the same critical section. A follower
  waits and checks the predicate again because wakeups can be spurious.
- **How is TTL different from LRU?** TTL limits how long an answer is eligible
  for reuse. LRU decides which resident entry to remove under capacity pressure.
- **Does the memory limit bound process RSS?** It bounds accounted resident
  cache entries. Temporary allocations, stacks and allocator behavior require
  separate measurements and limits.
- **Can sampling options just be omitted from the key?** No. Two requests with
  different settings may have different semantics. Exact bytes preserve those
  differences at the price of missing semantically equivalent payloads.
- **Why do misses sometimes get slower at higher concurrency?** Upstream model
  capacity and queuing dominate. Compare latency and throughput together.

## Exercises

1. Trace two identical requests through the mock. Make the first response
   too large for the byte budget and predict the second request's cache status.
2. Add a test for two different prompt options sent in parallel and verify
   both response bodies and upstream call counts.
3. Add a resident cache byte gauge under the cache mutex. Compare it with
   process RSS for different payload sizes and explain the gap.
4. Design explicit invalidation for a model update. Explain how an in-flight
   response started before invalidation should behave.
5. Compare fixed client counts on 0%, 50% and 100% hit workloads. Explain why
   the results do not predict the hit rate of a production service.

## Production iteration and overload

The accept loop and workers share a ring of socket descriptors. The accept
loop enqueues under the mutex and signals a worker. A worker dequeues and then
releases the mutex before socket or cache I/O. The pool lock and cache lock
never need to be held together.

When every queue slot is occupied, the accept loop sends a 503, half-closes,
and keeps the socket in a fixed array of 512, discarding input until the peer
closes, `REJECT_LINGER_MS` passes or 64 KiB arrives. Closing a TCP socket with
unread input sends a reset, which can destroy a response the client has not
read yet. When the array is full the oldest entry is closed to make room.
Only live descriptors are passed to `poll()`, which fails when the count
exceeds the process descriptor limit. Workers apply a similar one-second
half-close after error responses.

On SIGTERM or SIGINT the listener closes, workers finish active and queued
requests, pending rejections drain, and an alarm forces exit status 1 if this
takes longer than `SHUTDOWN_TIMEOUT_SECONDS`.

The HTTP reader checks field lines before forwarding. A monotonic deadline
bounds request ingestion and the time to receive upstream headers. Fixed
length responses stop at their declared body boundary. Chunked and
connection-delimited streams are relayed without cache insertion. One
connection still serves one request; TLS, shared authentication and total
stream deadlines belong to the deployment boundary or future work.

**Interview question:** Why does bounding the queue matter if the pool is
already bounded? A worker cap limits processing concurrency. The queue cap
also bounds admitted waiting sockets and makes overload visible. It does
not bound remote retry traffic, so clients and ingress need limits.

**Exercise:** Run the sustained benchmark with four workers and queue sizes
four and 16. Compare queue high water, client-side errors and p99. Identify
which metrics include health probes and explain why a deeper queue can
increase latency without increasing model capacity.

For Linux sanitizer checks, compile the same source with GCC using
`-fsanitize=address`, `undefined`, and `thread` in separate builds.
Set `PROXY_BIN` and run the integration suite for each build. The test
harness captures and checks proxy diagnostics. A Debian ARM64 container
passed all 33 tests for each sanitizer in the local run. Sanitizers cover
only the paths and schedules exercised by those tests.
