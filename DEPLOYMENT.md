# Deployment, rollback and recovery

Nothing here has been run against a hosted environment. Every step below was
written for, and where noted rehearsed on, a local Docker Desktop ARM64 host.

## Before deploying

1. `python3 -m unittest discover -s tests -v` passes.
2. Hosted CI is green on the exact commit. It has not been run yet.
3. `docker compose build` then `docker scout cves <image>` on both images.
4. Record the commit, image IDs and the previous image tag.

## Deploy with TLS

`compose.tls.yaml` runs nginx on `127.0.0.1:8443` and keeps the proxy on the
internal network. Provide distinct 32-byte hexadecimal tenant keys and a
directory holding `fullchain.pem` and `privkey.pem`, readable by UID 10001.

```sh
export PROXY_TENANT_KEYS="$(openssl rand -hex 32),$(openssl rand -hex 32)"
export TLS_CERT_DIR=/absolute/path/to/certificates
export PROXY_IMAGE=llm-cache-proxy:1.0.0-rc.1
docker compose -f compose.tls.yaml up -d --build --wait
```

Keep the keys in a secret store or a mode-0600 env file outside the repository.
Anyone who can run `docker inspect` on the host can read them.

Publishing beyond loopback means editing the `ports` entry, and needs a
CA-issued certificate, certificate renewal, a firewall and a review of the
nginx per-IP limits (30 requests/second, burst 60, 16 connections).

For local plain-HTTP use, `docker compose up -d --build --wait` publishes the
proxy on `127.0.0.1:8080` without authentication.

## Verify after deploying

```sh
docker compose -f compose.tls.yaml ps          # both Up, proxy healthy
docker compose -f compose.tls.yaml exec proxy wget -qO- http://127.0.0.1:8080/readyz
curl --fail-with-body https://your-name:8443/api/generate \
  -H "X-Proxy-Tenant-Key: $KEY" -H 'Content-Type: application/json' \
  -d '{"model":"qwen2.5-coder:1.5b","prompt":"ping","stream":false}'
```

Repeat the request and expect `X-Cache: HIT`. A request without a key must
return 401. `/readyz` checks only that the model server accepts connections,
so the generation request is the real end-to-end check.

## Upgrade

Build under a new tag, then recreate. The old container stops accepting,
finishes admitted requests for up to `SHUTDOWN_TIMEOUT_SECONDS` (25, inside
Compose's 30-second grace period) and exits. New connections are refused in
the gap, and the cache starts empty.

```sh
export PROXY_IMAGE=llm-cache-proxy:<new-version>
docker compose -f compose.tls.yaml up -d --build --wait proxy
```

## Roll back

```sh
PROXY_IMAGE=llm-cache-proxy:<previous-version> \
  docker compose -f compose.tls.yaml up -d --no-build --wait proxy
```

Rehearsed with `compose.yaml`: from `1.0.0-rc.1` to an image built from the
previous source, and back, with a healthy service after each step. Keep the
previous image until the new one has served real traffic. Never `docker image
prune -a` in between.

Images older than `1.0.0-rc.1` do not support `LOG_REQUESTS`,
`SHUTDOWN_TIMEOUT_SECONDS` or `/readyz`, and ignore the new variables.

## Recovery

Both Compose files use `restart: unless-stopped`. A crashed or exited proxy is
restarted; this was checked by sending SIGTERM to the process inside the
container. A container stopped with `docker compose stop` stays stopped.
Docker does not restart a container merely because its healthcheck fails, so
alert on unhealthy status.

Cache and counters are in memory, so recovery needs no data restore.

## Monitoring

Run `python3 scripts/check_proxy.py --url http://127.0.0.1:8080` on a schedule.
Exit 2 means the proxy does not answer or the model server is unreachable;
exit 1 means requests were rejected or errored during the sampling interval.
With the TLS stack the proxy port is not published: run the check from a
container on the same network, or publish the port to loopback only.

Watch `queued`, `overloaded`, `proxy_errors`, `cache_bytes`,
`reject_active`, `reject_evicted` and container memory. The proxy does not
send alerts or export latency histograms; `duration_ms` in `request` events is
the source for latency percentiles. Compose rotates logs at 3 × 10 MB per
service.
