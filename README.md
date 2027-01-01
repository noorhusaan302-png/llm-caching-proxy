# LLM Caching Proxy

A bounded-worker C reverse proxy for local and HTTPS model servers. It caches eligible complete responses and coalesces matching concurrent misses. The proxy listens on loopback by default; use a TLS ingress when accepting connections from other machines.

## Build and run

On Linux, install a C compiler, pthreads, and OpenSSL development headers, then run:

```sh
cc -Wall -Wextra -Werror -O2 -pthread -o proxy main.c -lssl -lcrypto && ./proxy
```

The default upstream is `127.0.0.1:11434`. To use a verified HTTPS upstream, set `UPSTREAM=https://host:port`; the system trust store is used, and `UPSTREAM_CA_FILE` can add a trusted CA. Certificates and hostnames are checked.

## Cache and isolation

By default, eligible cache keys include the request path, body, relevant version headers, and a SHA-256 digest of the full forwarded API key and authorization value. Different credentials have separate cache entries. Anonymous requests share an anonymous cache namespace, so the default is suitable only when that sharing is acceptable.

Set `PROXY_TENANT_KEYS` to comma-separated, distinct 64-character hexadecimal secrets to isolate cache namespaces. A supplied invalid tenant key is rejected; requests without a tenant key bypass the cache when keys are configured. Tenant keys are not forwarded upstream. Set `CACHE_STRICT_TRUST=1` to require a tenant key or explicit trusted-local mode and bypass credential-bearing requests. `CACHE_TRUSTED_LOCAL=1` enables anonymous caching in a single trusted local domain and bypasses credential-bearing requests; `CACHE_TRUSTED_LOCAL=0` disables anonymous caching without a configured tenant. Keep the proxy behind an authenticated TLS ingress when used by multiple tenants.

`CACHE_TTL_SECONDS` controls entry lifetime (default 300 seconds), and `CACHE_MAX_BYTES` bounds aggregate cache storage (default 64 MiB). `IO_TIMEOUT_SECONDS` controls upstream and incoming-request deadlines. `PROXY_WORKERS` and `PROXY_QUEUE` bound admitted work; a full queue returns HTTP 503. `REJECT_LINGER_MS` bounds how long rejected clients may continue uploading. A client still uploading after the bound can receive a reset.

## Verification

```sh
cc -Wall -Wextra -Werror -O2 -pthread -o proxy main.c -lssl -lcrypto
python3 -m unittest discover -s tests -v
python3 -m unittest discover -s hardening_tests -v
```

The tests use local mock upstreams. Container builds use a non-root runtime and a pinned Alpine base. Hosted CI and production deployment are not verified by local tests. The repository license is in `LICENSE`.

Local Linux ARM64 verification passed 70 merged-suite tests and 51 earlier hardening tests in a normal build and under each of ASan, UBSan and TSan. Sanitizer containers used a test-only unconfined seccomp profile. The upstream TLS tests cover certificate verification, tenant and credential isolation, and concurrent requests.
