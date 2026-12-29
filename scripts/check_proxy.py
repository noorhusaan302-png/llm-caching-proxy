#!/usr/bin/env python3
"""One-shot proxy health and alert check for cron or a monitoring agent.

Exit status: 0 healthy, 1 warning, 2 critical. Prints one JSON object.
Counters are compared across --interval seconds, so restarts do not raise alerts.
"""
import argparse
import json
import sys
import time
import urllib.error
import urllib.request


def fetch(base, path, timeout):
    try:
        with urllib.request.urlopen(base + path, timeout=timeout) as response:
            return response.status, response.read()
    except urllib.error.HTTPError as error:
        return error.code, b""
    except OSError:
        return 0, b""


def evaluate(health, ready, before, after):
    """Return (level, reasons) from two status codes and two metrics snapshots."""
    if health != 200:
        return 2, [f"healthz returned {health or 'no response'}"]
    critical, warning = [], []
    if ready != 200:
        critical.append("upstream unreachable")
    if before is None or after is None:
        warning.append("metrics unavailable")
    else:
        for counter, label in (("overloaded", "rejected for overload"), ("proxy_errors", "proxy errors")):
            delta = after[counter] - before[counter]
            if delta > 0:
                warning.append(f"{delta} {label}")
    return (2 if critical else 1 if warning else 0), critical + warning


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--url", default="http://127.0.0.1:8080")
    parser.add_argument("--interval", type=float, default=10)
    parser.add_argument("--timeout", type=float, default=5)
    args = parser.parse_args()

    def metrics():
        status, body = fetch(args.url, "/metrics", args.timeout)
        try:
            return json.loads(body) if status == 200 else None
        except ValueError:
            return None

    before = metrics()
    time.sleep(args.interval)
    health = fetch(args.url, "/healthz", args.timeout)[0]
    ready = fetch(args.url, "/readyz", args.timeout)[0]
    level, reasons = evaluate(health, ready, before, metrics())
    print(json.dumps({"level": ["ok", "warning", "critical"][level], "reasons": reasons}))
    sys.exit(level)


if __name__ == "__main__":
    main()
