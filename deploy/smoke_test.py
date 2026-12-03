"""
Checks the LIVE chat from the outside, the way a user would reach it.
Used by the CI/CD pipeline right after a deploy:

    python deploy/smoke_test.py dessy-tcpchat.duckdns.org --expect-version abc1234

Checks:
  1. https://<host>/healthz           web gateway up and able to reach the TCP server
  2. https://<host>/version.json      the version we just deployed is the one running
  3. TCP <host>:5000                  raw TCP request/response with the chat server
                                      (a stats request: it doesn't post anything in the chat)
  4. https://<host>/                  the chat page itself loads

Exits 0 if all pass, 1 otherwise. Retries for a short while, because the
services may still be starting.
"""

from __future__ import annotations

import argparse
import json
import socket
import sys
import time
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from protocol import FrameReader, encode  # noqa: E402


SCHEME = "https"


def get(url: str) -> tuple:
    req = urllib.request.Request(url, headers={"User-Agent": "tcp-chat-smoke-test"})
    with urllib.request.urlopen(req, timeout=10) as resp:
        return resp.status, resp.read()


def check_health(host: str) -> str:
    status, body = get(f"{SCHEME}://{host}/healthz")
    if status != 200:
        raise RuntimeError(f"/healthz returned {status}: {body!r}")
    return "gateway healthy, TCP server reachable from it"


def check_version(host: str, expected: str | None) -> str:
    _, body = get(f"{SCHEME}://{host}/version.json")
    live = json.loads(body).get("version")
    if expected and live != expected:
        raise RuntimeError(f"live version is {live!r}, expected {expected!r}")
    return f"live version {live}"


def check_tcp(host: str, port: int) -> str:
    start = time.perf_counter()
    with socket.create_connection((host, port), timeout=10) as sock:
        sock.settimeout(10)
        sock.sendall(encode({"type": "stats"}))
        reply = FrameReader(sock).read()
    ms = (time.perf_counter() - start) * 1000
    if not reply or reply.get("type") != "stats":
        raise RuntimeError(f"unexpected reply on TCP {port}: {reply!r}")
    return f"TCP {port} answered in {ms:.0f} ms ({reply.get('online', '?')} online)"


def check_page(host: str) -> str:
    status, body = get(f"{SCHEME}://{host}/")
    if status != 200 or b"<html" not in body.lower():
        raise RuntimeError(f"home page returned {status}")
    return f"chat page loads over {SCHEME.upper()}"


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("host")
    parser.add_argument("--port", type=int, default=5000)
    parser.add_argument("--expect-version")
    parser.add_argument("--wait", type=float, default=60, help="seconds to keep retrying")
    parser.add_argument("--http", action="store_true", help="plain HTTP (local testing, e.g. host 127.0.0.1:8080)")
    args = parser.parse_args()
    global SCHEME
    if args.http:
        SCHEME = "http"

    checks = [
        ("health", lambda: check_health(args.host)),
        ("version", lambda: check_version(args.host, args.expect_version)),
        ("tcp", lambda: check_tcp(args.host.split(":")[0], args.port)),
        ("page", lambda: check_page(args.host)),
    ]
    failed = False
    for name, check in checks:
        deadline = time.monotonic() + args.wait
        while True:
            try:
                print(f"PASS {name:8} {check()}")
                break
            except Exception as exc:  # noqa: BLE001 - report any failure the same way
                if time.monotonic() >= deadline:
                    print(f"FAIL {name:8} {exc}")
                    failed = True
                    break
                time.sleep(3)
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
