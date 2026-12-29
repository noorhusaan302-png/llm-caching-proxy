# Security policy

Report suspected vulnerabilities privately to the repository owner using
the hosting service's private reporting feature when enabled. Include the
revision, preconditions and observations with credentials and private prompts
redacted. Keep public reports limited to disclosure coordination.

The proxy is a trusted-network HTTP/1.x bridge. It binds to loopback by default.
Use a TLS ingress with authentication, authorization, request limits and
an allowlist of inference routes if external access is required. The proxy
itself forwards selected credentials but does not authenticate clients.
Only a trusted operator should set the fixed upstream. Restrict upstream
network egress and keep model administration endpoints behind a separate
boundary.

Caching is off by default. Opt-in is for one local trust domain per process.
Recognized Authorization, Cookie and API-key fields bypass this cache.
Set-Cookie, Vary, cache-controlled and lengthless upstream responses also
bypass it. This cannot infer private semantics from a successful headerless
response to an anonymous request. Keep caching disabled on shared instances.
Cache keys and responses remain in process memory during residence; protect
process inspection, crash dumps and host access.

For shared instances, configure `PROXY_TENANT_KEYS` as a comma-separated list
of distinct, randomly generated 64-character hexadecimal secrets (32 bytes
each). Clients send their secret in `X-Proxy-Tenant-Key`. Each configured key
has its own cache and in-flight request namespace. Missing credentials bypass
the cache; invalid or duplicate tenant headers are rejected. The proxy strips
this header before forwarding. Requests with upstream Authorization, Cookie,
or API-key headers bypass caching even when the tenant key is valid. Changing
tenant keys requires a process restart, which also clears the in-memory cache.

Tenant keys are bearer credentials: sharing one shares its namespace. The
proxy uses plain HTTP and does not restrict anonymous access to the upstream.
Use a trusted TLS and authentication ingress, restrict direct proxy access,
protect the environment and process memory, and issue a unique key per tenant.
`CACHE_TRUSTED_LOCAL=1` without `PROXY_TENANT_KEYS` remains strictly for one
trust domain and is not a multi-tenant mode.

The worker pool, bounded queue, deadlines for request ingestion and response
headers, and header and body limits reduce resource exposure. Shutdown has a
hard deadline. Socket I/O timeouts are not total streaming or DNS deadlines,
so a slow reader or a trickling upstream can hold a worker. Unsupported
request transfer coding and malformed header fields are rejected. Chunk
framing is relayed without caching or connection reuse. The test suite passes
under Linux ASan, UBSan and TSan; the parser has not been fuzzed and has had no
independent security review.

`/metrics` and `/readyz` are unauthenticated and share the inference port. The
provided nginx configuration does not expose them.

Cache eligibility also requires every request header to be in a small
allowlist of normalized fields. A request with any other header bypasses the
cache, including an unrecognized tenant or identity header. The proxy forwards
only its documented subset of headers. Tenant isolation depends on the keys in
`PROXY_TENANT_KEYS`; no other header authenticates a client.

Event logs contain no prompts, responses, keys or unrecognized paths.
