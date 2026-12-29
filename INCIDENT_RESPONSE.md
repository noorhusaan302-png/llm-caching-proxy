# Incident response

Start with these, and save the output before restarting anything, because a
restart clears counters and the cache.

```sh
docker compose -f compose.tls.yaml ps
docker compose -f compose.tls.yaml logs --since 30m > incident.log
docker compose -f compose.tls.yaml exec proxy wget -qO- http://127.0.0.1:8080/metrics
```

Logs carry no prompts or keys. nginx access logs carry client IP addresses.

| Symptom | Likely cause | Check | Action |
| --- | --- | --- | --- |
| 502, `upstream_error` `connect` | Model server down or unreachable | `/readyz` | Restart the model server. The proxy recovers by itself; cached entries keep serving. |
| 502, `upstream_error` `headers` or `truncated` | Model server crashing, timing out or sending unsupported framing | Model server log, `IO_TIMEOUT_SECONDS` | Fix upstream. Failed and partial responses are not cached. |
| 503 from the proxy, `overload` events | Queue full | `active`, `queued`, `duration_ms` | Reduce client concurrency or retries. Raise workers only if the model server has spare capacity. |
| 503 from nginx, `limiting requests` in its log | Per-IP rate limit | nginx log | Back off the client, or revise the limit deliberately. |
| 401 | Wrong or unconfigured tenant key | Client configuration | Reissue the key. |
| Container unhealthy | All workers busy, so `/healthz` is rejected too | `active` equals workers | Treat as overload first. Restart if it persists with an idle model server. |
| `accept_error` with `fatal:false` | Descriptor or socket memory exhaustion | `ulimit -n`, connection count | Raise the limit or find the connection source. The proxy keeps running. |
| `accept_error` or `poll_error` then exit | Unexpected socket failure | `errno` | Compose restarts it. Keep the log for diagnosis. |
| `shutdown_timeout` | A request outlived the drain limit | Client latency | Expected for very long generations. Raise the limit together with `stop_grace_period`. |
| Memory growth | Large concurrent responses or uploads | `cache_bytes`, container stats | Lower workers or `CACHE_MAX_BYTES`. Each worker can hold an 8 MB request and a 32 MB response. |
| Stale answers after a model update | Cached responses | Model version | Restart the proxy to clear the cache. |

## Suspected cross-tenant leak or key exposure

1. Stop external access: `docker compose -f compose.tls.yaml stop tls`.
2. Save logs and note the image ID and commit.
3. Generate new tenant keys and recreate the proxy, which also clears the cache.
4. Determine how the key or response was exposed before reopening. A shared key
   means a shared cache namespace by design.
5. Report it privately as described in [SECURITY.md](SECURITY.md).

## Certificate problem

Replace `fullchain.pem` and `privkey.pem` in `TLS_CERT_DIR`, then run
`docker compose -f compose.tls.yaml restart tls`. Verify the expiry with
`openssl x509 -enddate -noout -in fullchain.pem`. Renewal is not automated.
