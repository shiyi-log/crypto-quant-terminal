#!/usr/bin/env python3
"""Small dependency-free health, readiness, and Prometheus check.

The check deliberately treats an unavailable upstream market provider as a
readiness failure. A process can be alive while the trading data required for
any strategy decision is unavailable.
"""
from __future__ import annotations

import argparse
import json
import time
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen


def fetch(url: str, timeout: float) -> tuple[int, dict[str, object] | None, float]:
    started = time.monotonic()
    request = Request(url, headers={"Accept": "application/json"})
    try:
        with urlopen(request, timeout=timeout) as response:
            body = response.read()
            status = response.status
    except HTTPError as exc:
        body = exc.read()
        status = exc.code
    except URLError as exc:
        raise RuntimeError(f"request failed: {exc.reason}") from exc
    elapsed = time.monotonic() - started
    try:
        payload = json.loads(body.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        payload = None
    return status, payload if isinstance(payload, dict) else None, elapsed


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--mode", choices=("health", "readiness", "metrics"), required=True)
    parser.add_argument("--url", default="http://127.0.0.1:8892/api/v1/health")
    parser.add_argument("--timeout", type=float, default=5.0)
    args = parser.parse_args()
    try:
        status, payload, elapsed = fetch(args.url, args.timeout)
    except RuntimeError as exc:
        if args.mode == "metrics":
            print("quant_api_up 0")
            print("quant_api_request_errors_total 1")
        else:
            print(json.dumps({"status": "unreachable", "error": str(exc)}))
        return 1

    api_status = str((payload or {}).get("status", "unknown"))
    connected = bool((payload or {}).get("connected", False))
    runtime = (payload or {}).get("runtime", {})
    can_trade = bool(runtime.get("can_trade", (payload or {}).get("can_trade", False))) if isinstance(runtime, dict) else False
    up = status < 500
    ready = (
        up
        and api_status not in {"unavailable", "not_configured", "unknown"}
        and connected
        and can_trade
    )
    if args.mode == "metrics":
        print(f"quant_api_up {int(up)}")
        print(f"quant_api_connected {int(connected)}")
        print(f"quant_api_can_trade {int(can_trade)}")
        print(f"quant_api_ready {int(ready)}")
        print(f"quant_api_request_duration_seconds {elapsed:.6f}")
        print(f"quant_api_http_status {status}")
        return 0 if up else 1

    result = {
        "status": api_status if args.mode == "health" else ("ready" if ready else "not_ready"),
        "http_status": status,
        "connected": connected,
        "can_trade": can_trade,
        "request_duration_seconds": round(elapsed, 6),
    }
    print(json.dumps(result, ensure_ascii=False))
    return 0 if (up if args.mode == "health" else ready) else 1


if __name__ == "__main__":
    raise SystemExit(main())
