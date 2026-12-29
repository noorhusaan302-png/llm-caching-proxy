# Production readiness: 1.0.0-rc.1

**Verdict: local release candidate, not approved for production.** The local
gates include unresolved transport failures under unpaced TLS load. Hosted CI and any real
deployment are unverified. Nothing has been committed, tagged, pushed or
deployed.

## Checklist

| Gate | Status | Evidence and how to reproduce |
| --- | --- | --- |
| Build with `-Werror`, 49 tests | PASS | macOS and Linux: `python3 -m unittest discover -s tests -v` |
| ASan, UBSan, TSan | PASS | 49 tests each, no reports; GCC 14 container, Linux ARM64, `--security-opt seccomp=unconfined` for the test run only |
| Starts under a 256-descriptor limit; survives exhaustion | PASS | `tests/test_operations.py` |
| Concurrency, coalescing, upstream failure and timeout | PASS | `tests/test_cache_policy.py`, `tests/test_proxy.py` |
| Rejection pool bounded and recovers | PASS | `python3 tests/rejection_exhaustion.py ./proxy`: 800 of 800 read 503, peak 512 |
| Resets under the 16/32/48-client saturation workload | PASS | 0 in 9 runs; the previous code also had 0 |
| No reset for any rejected client | **FAIL** | Clients still uploading after 2 s, past 64 KiB, or evicted from a full pool can be reset. `tests/late_client_probe.py`: 20/20 at 3 s |
| Graceful and bounded shutdown | PASS | Active and queued requests finish; forced exit 1 at the deadline; `tests/test_operations.py` |
| 60-minute multi-tenant soak, real model | PASS | 60,183 requests, 0 errors, 0 wrong bodies, flat RSS; native macOS binary, light load |
| TLS, authentication, tenant isolation, rate limit, restart | PASS | `python3 tests/tls_integration.py`, 18 checks against a mock upstream: `tls_integration_results.json` |
| Keys and prompts absent from logs | PASS | TLS integration and `tests/test_operations.py` |
| Health, readiness, JSON logs, alert check | PASS | `scripts/check_proxy.py` returned ok when up, critical when stopped |
| Alert delivery, dashboards, on-call | UNVERIFIED | No monitoring system is configured |
| Crash restart and rollback | PASS | Local Compose rehearsal; see `DEPLOYMENT.md` |
| Images and packages pinned | PASS | Alpine by digest, packages by version (Alpine revisions float), CI action by commit |
| Vulnerability scan | PASS | Docker Scout, 2026-12-28: 0C 0H 0M 0L on proxy (20 packages) and TLS (22). Point in time |
| Workflow lint and local equivalents | PASS | `actionlint` 1.7.12; compile, tests, sanitizers and Compose steps run locally |
| Hosted CI | UNVERIFIED | Never run; x86_64 is therefore untested |
| TLS-path overload | **PARTIAL** | Closing Nginx-generated 503 responses reduced Docker Desktop guest `TIME_WAIT` pressure; an unpaced 60-second local mock trial returned 43,338 responses without client errors. The 12 timeouts from a separate reuse trial were not reproduced in 20 baseline and five CPU-load trials; their cause remains unknown. Native Linux x86-64 and hosted CI remain unverified. |
| Parser fuzzing, independent security review | UNVERIFIED | |
| Real certificates, renewal, firewall, secret storage | UNVERIFIED | |
| Real deployment and capacity under production traffic | UNVERIFIED | |

## Accepted-or-not decision

The failing gate is inherent to closing sockets on a deadline: any finite
window can be outwaited, and an unlimited one would let slow clients hold
descriptors. Raising `REJECT_LINGER_MS` (up to 10 s) moves the boundary and
keeps slots occupied longer. Releasing requires accepting this behaviour, with
clients treating a reset like a 503 and retrying with backoff.

## Manual actions before production

1. Decide whether the reset limitation is acceptable.
2. Review the diff and commit it. Most of the project is still untracked.
3. Push to a branch and confirm all CI jobs pass.
4. Tag `v1.0.0-rc.1` on the green commit.
5. Choose a host; provide a CA-issued certificate, renewal, firewall rules and
   tenant keys in a secret store.
6. Schedule `scripts/check_proxy.py` and route exit 2 to someone.
7. Load test on the target host with its real model and expected concurrency.
8. Have someone else review the HTTP parser and authentication, and fuzz them.

## Resume wording supported by this evidence

- Built a bounded-worker C caching proxy for local LLM servers with per-tenant
  cache namespaces, request coalescing, TTL/LRU eviction and graceful shutdown.
- Verified it with a 60-minute local soak against Qwen 2.5 Coder 1.5B: 60,183
  requests across four tenants with no errors or cross-tenant responses.
  Cache-hit p95 was 0.5 ms against 546 ms for misses, on one laptop.

A subsequent local TLS-path test completed 1,096 correctly matched tenant cache hits in 60.31 seconds under 200 ms per-client pacing. An unpaced run produced many errors; later tracing localized the resets to Docker Desktop guest forwarding under ephemeral-port pressure. A targeted 503 close change passed the unpaced 60-second mock trial above. The separate 12-timeout episode and native Linux x86-64 behavior remain unverified. See `BENCHMARK_REPORT.md`.

A fresh final-source sanitizer run passed 49 tests under each of ASan, UBSan and TSan in Linux ARM64 Docker with a test-only unconfined seccomp profile. Docker Scout returned zero matches on both locally built images. `actionlint` passed locally; hosted CI remains unverified.
