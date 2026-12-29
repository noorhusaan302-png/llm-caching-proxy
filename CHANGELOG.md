# Changelog

## 1.0.0-rc.1 (release candidate, not tagged or published)

### Fixed
- Startup failed with `poll: Invalid argument` when the descriptor limit was
  below 513, including the macOS default of 256.
- A temporary `accept()` failure such as descriptor exhaustion ended the server.
- Error responses such as 413 could be lost to a TCP reset while the client was
  still uploading.
- Rejected clients that paused for more than 250 ms before finishing an upload
  were reset. The window is now 2 s and configurable.
- A full rejection pool closed the newest connection immediately. It now
  reclaims the oldest.
- Shutdown dropped queued requests and could wait without limit.

### Added
- `/readyz`, JSON event and request logs, `REJECT_LINGER_MS`,
  `SHUTDOWN_TIMEOUT_SECONDS`, `LOG_REQUESTS`, `scripts/check_proxy.py`.
- Operations, TLS integration and late-client tests.
- Digest-pinned base images, version-pinned packages, commit-pinned CI action,
  container CI job, Compose restart and log rotation.

### Changed
- `/metrics` field `reject_fallback` is now `reject_evicted`; `version` added.
