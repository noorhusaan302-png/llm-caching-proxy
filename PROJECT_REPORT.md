# LLM proxy implementation report

> Historical log of earlier iterations. Statements below describe the code at
> the time each section was written. Current status is in
> [PRODUCTION_READINESS.md](PRODUCTION_READINESS.md).

## Fixes and changes

- Invalid Content-Length and unsupported request Transfer-Encoding are rejected.
- Responses with a short declared body, failed reads, incomplete headers, or
  chunked transfer encoding are not inserted into cache. Responses carrying
  Set-Cookie, Cache-Control, or Vary are conservatively not cached.
- Authorization, x-api-key, Cookie, request Cache-Control and non-JSON content
  types bypass the shared cache. x-api-key and Cookie are now forwarded.
- Socket read/write timeouts default to 120 seconds and can be changed with
  `IO_TIMEOUT_SECONDS`. Request paths are no longer written to routine logs.
- Added tests for truncated responses, invalid and duplicate lengths, and x-api-key bypass;
  retained existing LRU, parallel, streaming and recovery tests.

Changes are local. Modified files: `main.c`, `tests/test_proxy.py`,
`tests/mock_ollama.py`, `README.md`, `BENCHMARK_REPORT.md`; new local files
include `tests/benchmark_local.py`, `tests/benchmark_mixed.py`,
`benchmark_after.jsonl`, `.dockerignore`, `compose.yaml`, and this report.

## Validation

`cc -Wall -Wextra -O2 -pthread -o /tmp/noor-llm-check-proxy main.c &&
PROXY_BIN=/tmp/noor-llm-check-proxy python3 tests/test_proxy.py` passed 19
integration tests. The real-model repeated benchmarks and the earlier baseline
are in `BENCHMARK_REPORT.md`, including workload differences; the measurements
preceded the final timeout and content-type restrictions. No memory, leak or
sanitizer measurements were collected. Docker is not installed, so the Docker
image, Compose semantics, health checks, and runtime networking remain untested.

## Remaining work before publication

The HTTP parser is deliberately limited: it does not robustly handle all HTTP
framing, arbitrary forwarding headers, TLS, or upstream
connect deadlines. A split upstream status line and malformed responses need
additional coverage. The cache has no TTL, explicit invalidation, byte budget,
single-flight coalescing, or tenant isolation for unauthenticated users. It is
entry-count limited only, and caches potentially sensitive prompts in memory.
A thread is spawned per connection without a worker limit. Security review,
fuzzing, load and memory tests, and a Docker runtime check remain necessary.
This is suitable as a prototype with these caveats; it is not ready to present
as production-ready or as a completed inference accelerator. Recruiter-facing
material should describe the limitations and measured workload rather than
claim production reliability or unqualified speedups.

## Portfolio iteration

The proxy now implements insertion TTL, an aggregate cache byte budget, LRU
eviction under both limits, and one miss producer per key. If the leader fails
or the response cannot be stored, a waiting caller can take over. The default
loopback instance bypasses all caching until explicitly opted in as a trusted
local service. Recognized credential headers bypass the cache even after opt-in.
The proxy rejects overlong forwarded headers rather than silently truncating
them, and waits for upstream headers before emitting the response status and
cache marker. It rejects unsupported or ambiguous framing detected in that
header block and uses a bounded nonblocking connect per upstream address.

Seven new policy and protocol tests and one timeout recovery test exercise
TTL, byte accounting, identical misses, default bypass, model options,
malformed or fragmented upstream headers, and late upstream recovery.
See the final test totals and measured workloads in the reports. Files changed
include `main.c`, the two Python test suites and mock server, benchmark harness
and JSONL data, Compose, README, guides, CI and ignore rules. The proxy uses
the C/POSIX runtime without a new package dependency. Compose and workflow
YAML parsed locally. Docker is missing, so image build and runtime are pending.
Received request bodies and intermediate buffers can still make RSS higher
than the cache byte limit. The workload is local, bounded and controlled by
the harness. The proxy still needs an exhaustive protocol audit and bounded
worker resources for wider deployment.

### Resume wording

- Built a C inference reverse proxy with expiry, byte-bounded LRU eviction
  and concurrent miss coalescing. Verified coalescing with 12 simultaneous
  identical requests and a single upstream call.
- Benchmarked locally hosted Qwen with repeated workloads across client
  counts, prompt sizes and cache ratios, reporting throughput, latency,
  error counts and proxy RSS.

### GitHub readiness checklist

- [x] Local integration suite, benchmark protocol, raw results and guide.
- [x] Read-only CI workflow definition and ignore rules for local binaries,
  Python bytecode and environment files.
- [ ] Review staged files and history with a dedicated credential scanner.
- [ ] Run hosted CI and verify the image and host network mapping using Docker.
- [ ] Add bounded worker capacity, TLS or a trusted ingress, stronger HTTP
  validation and isolation before considering shared deployment.

This is a credible internship project for discussing memory accounting,
concurrent state and measurement. The presentation should describe the
trusted local scope and the short benchmark workloads explicitly.

The optimized build passed all 27 tests. The same 27 passed under
UndefinedBehaviorSanitizer with `UBSAN_OPTIONS=halt_on_error=1`. The combined
AddressSanitizer/UndefinedBehaviorSanitizer executable did not open its
listen socket within the test startup deadline on this Mac, including a
standalone launch. That run was stopped. AddressSanitizer and leak coverage
remain unverified. The combined build exposed a compile-time warning on
`sprintf`; key assembly was changed to bounded copies using the already
computed allocation size, with the same key bytes.

## Production engineering iteration

The proxy replaces unbounded threads with a fixed worker pool, a bounded
FIFO and overload 503s. Signal handling stops new accepts and closes queued
connections while active workers finish. A short bounded drain reduced
transport resets when rejecting excess local requests under sustained load.
JSON metrics expose queue high water, active work, allocation accounting,
cache, errors and cumulative timing, without prompt data.

HTTP changes validate physical header lines, enforce body framing limits
and deadlines, reject unsupported request modes, stop reading fixed-length
responses at their boundary, and bypass caching for responses whose length
cannot be proven from Content-Length. Tests cover fragmented valid input,
invalid header fields, chunked relay without caching, overload recovery and
shutdown. The strict behavior is informed by
[RFC 9112 HTTP message syntax and routing](https://www.rfc-editor.org/rfc/rfc9112.html).

The optimized and UBSan builds each passed the full 31-test suite followed
by a targeted invalid-header test. AddressSanitizer compiled but did not
reach its listen marker in the 12-second startup probe. ThreadSanitizer
aborted with an interceptor-runtime error, also after explicitly preloading
the indicated runtime library. Race and leak verification remain open.
Compose and workflow YAML parsed locally. Docker and hosted CI were
unavailable for runtime checks.

Files changed include `main.c`, test client and mock, integration tests,
sustained benchmark script and JSONL, Docker and Compose, CI, and the
README, deployment, security, readiness and developer guides. The baseline
for the sustained comparison was retained as a local compiled binary.
See BENCHMARK_REPORT.md for p50/p95/p99, CPU, memory, and overload outcomes.

Suggested resume wording:
- Replaced per-connection threads in a C inference proxy with a fixed worker
  pool, bounded queue, and visible overload responses; verified capacity and
  recovery in a 32-client local saturation test.
- Benchmarked local Qwen and mock inference separately, recording latency
  percentiles, throughput, queue high water, rejection outcomes and process RSS.

## Docker release-gate iteration

Docker Engine 29.10.2 and Compose 5.8.1 were reachable on ARM64. Both
projects' Compose configurations passed `docker compose config -q`.
Image builds were started but Docker image and runtime checks require
those builds to complete. Request validation now rejects missing or duplicate
Host fields on HTTP/1.1; the local native integration suite passed 33 tests.
No new sanitizer or container performance measurements have been confirmed.

## Docker release-gate iteration

Docker Engine 29.10.2 and Compose 5.8.1 were available on ARM64. The current
image built and ran as UID 65534 with a read-only root, 256 MiB memory limit
and two CPUs. Container smoke checks reached a host-side mock and observed a
cache miss followed by a hit. The Compose service reported healthy with its
768 MiB limit, read-only root and non-root user, then stopped cleanly.
All 33 integration tests passed in the ARM64 Alpine Linux test container.
The suite includes duplicate Host rejection and the existing overload,
eviction, coalescing, timeout and recovery checks.

The Alpine GCC test image could not link ASan, UBSan or TSan because their
runtime libraries were missing. Those builds did not execute. A separate
Debian-based compiler image is being evaluated. Hosted CI remains unverified.

The release-gate image scan of the initially built Alpine 3.20 proxy image
reported CVE-2025-60876 in BusyBox with no fixed version in the scan and
CVE-2026-107891 in musl with a fixed package version. The project Dockerfile
was moved to the supported Alpine 3.24 branch. A new image build and scan
are required before that change can be marked verified. The image scan was
point-in-time and does not establish exploitability.

The native repeated Qwen and mock measurements are in
`BENCHMARK_REPORT.md`. A Debian compiler image is being fetched to retry
Linux sanitizer coverage after the Alpine test environment lacked the runtime
libraries.

## Linux sanitizer and image scan follow-up

On Debian bookworm ARM64 in Docker using GCC 14.3, the same 33 integration
tests passed separately with AddressSanitizer, UndefinedBehaviorSanitizer and
ThreadSanitizer. Run the suite in the container with `-fsanitize=address`,
`undefined` or `thread`, then set `PROXY_BIN` to the compiled binary.
The earlier Alpine test environment lacked the sanitizer libraries.

The Alpine 3.24 image with `apk upgrade --no-cache` built, started as nobody
and returned a healthy response under a read-only root. A point-in-time Docker
Scout scan of that image reported seven advisories: six for BusyBox 1.37.0-r35
and one for musl 1.2.6-r3. Reported IDs are CVE-2026-38753, CVE-2026-38754,
CVE-2026-38755, CVE-2025-60876, CVE-2026-124747, CVE-2026-107891 and
CVE-2026-140044. Scout reported fixed package versions beyond those obtained
from the configured Alpine 3.24 repositories. Reachability and vendor status
require review before release. The earlier Alpine 3.20 image also had findings.
Docker runtime success does not resolve these image findings.

The existing general integration harness suppresses the proxy process stderr,
so a passing sanitizer suite does not guarantee that every sanitizer diagnostic
would be visible. The isolated cache-policy harness inherits stderr. Capturing
and asserting on sanitizer output for every spawned process remains necessary.

The Debian ARM64 sanitizer suite was rerun after changing the main integration
harness to capture proxy stderr and fail on sanitizer markers or abnormal exit.
AddressSanitizer, UndefinedBehaviorSanitizer and ThreadSanitizer each passed
33 tests. The cache-policy process stderr is inherited by the test runner.
These are bounded test workloads and do not establish absence of races or leaks.


The later Alpine 3.25 image built on ARM64, started as UID 65534 with a
read-only root and passed a local health probe. Docker Scout returned zero
advisory results for that image at the time of this scan. This is a point-in-
time package match and does not prove application security. The complete
integration suite and sanitizers were run in a Debian ARM64 container using
the same source. The 3.25 image still needs a fresh mock-upstream and Compose
check after its base change.

The Alpine 3.25 runtime subsequently passed a mock-upstream request and
identical cache-replay check with a read-only root, two CPUs and a 256 MiB
memory setting. The mock recorded one upstream call. Its Compose health
check was verified on the immediately preceding base image; rerunning Compose
on the final image remains prudent.

The final Alpine 3.25 Compose service subsequently reported healthy as
nobody with the configured 768 MiB memory limit and stopped cleanly.

A 30-minute mock soak was started with four clients and a 50% target hit
ratio. Results were not available at the time of this note. The run is
recorded at /tmp/noor-proxy-soak.jsonl when complete. Do not interpret an
empty file as a passing run.

## Soak discrepancy investigation

The original load harness treated every intentionally warm-key request as
requiring HIT, even after TTL expiration. With TTL set to one second in an
8.05-second controlled rerun, the corrected harness recorded seven warm-key
MISS responses, zero incorrect warm response bodies, zero unexpected hits on
unique requests and zero proxy errors across 1,106 successful requests. This
reproduces a mechanism consistent with the five earlier mismatches, but the
old log did not retain per-request details and cannot prove their individual
causes. The original startup probe also connected and closed without sending a
request. The new probe requests /healthz instead. A later completed run is summarized below.

The corrected 30-minute mock soak completed with 255,419 successful requests,
zero incorrect warm bodies, zero unexpected unique-key hits, zero transport
errors and zero proxy errors. Five warm-key requests were misses, consistent
with TTL expiry but without individual event timestamps to establish each
cause. See BENCHMARK_REPORT.md and soak_verified.jsonl.

Requests containing unrecognized headers now bypass the cache. A regression
test sent two distinct tenant-like headers with the same body and observed
two upstream requests. The proxy does not forward arbitrary headers and still
requires a trusted single-domain boundary. AddressSanitizer,
UndefinedBehaviorSanitizer and ThreadSanitizer each passed 34 tests in the
Debian ARM64 container after this change. A later completed run against the changed binary is summarized below.


## Final isolation soak

`python3 tests/benchmark_sustained.py --binary /tmp/noor-proxy-isolation --clients 4 --seconds 1800 --hit-ratio 0.5 --workers 8 --queue 16` completed 255,163 successful requests in 1,800.05 seconds, with zero transport errors, internal errors or incorrect warm response bodies. Eight warm requests were misses; expiry and capacity eviction are possible, but individual causes were not recorded. There were 127,568 capacity evictions. Raw results: `soak_isolation_final.jsonl`. Mock upstream only; this does not verify multi-tenant isolation.
