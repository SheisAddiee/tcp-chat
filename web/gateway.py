"""
Web gateway: lets browsers join the TCP chat.

Browsers cannot open raw TCP sockets, only WebSockets. This process sits
between the two:

    browser --WebSocket--> gateway --TCP (same JSON protocol)--> server.py

Each browser tab gets its own TCP connection to the chat server, so to the
server a web user is just another client. All chat rules (usernames, rate
limits, message size, private messages) are still enforced by server.py;
the gateway only translates "one WebSocket message" into "one JSON line".

It also serves the static chat page in web/static/, so one process is all
you need locally:

    python server.py
    python web/gateway.py          then open http://localhost:8080

On the VM, Caddy sits in front and adds HTTPS (see deploy/Caddyfile).

Needs: pip install -r web/requirements.txt   (only the 'websockets' package)
"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import mimetypes
import os
import sys
from collections import deque
from http import HTTPStatus
from pathlib import Path

from websockets.asyncio.server import ServerConnection, serve
from websockets.datastructures import Headers
from websockets.exceptions import ConnectionClosed
from websockets.http11 import Request, Response

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT.parent))
from protocol import MAX_FRAME_BYTES, ProtocolError, encode  # noqa: E402
from server import blocked_ips, load_dotenv  # noqa: E402

STATIC_DIR = ROOT / "static"
KEEPALIVE_SECONDS = 20     # server.py drops clients silent for 60 s
LOOPBACK = {"127.0.0.1", "::1"}

log = logging.getLogger("chat-gateway")

SECURITY_HEADERS = {
    "Content-Security-Policy": (
        "default-src 'self'; connect-src 'self' ws: wss:; img-src 'self' data:; "
        "style-src 'self'; script-src 'self'; frame-ancestors 'none'; base-uri 'none'"
    ),
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
    "Permissions-Policy": "camera=(), microphone=(), geolocation=()",
}


class Gateway:
    def __init__(self, chat_host: str, chat_port: int, max_per_ip: int):
        self.chat_host = chat_host
        self.chat_port = chat_port
        self.max_per_ip = max_per_ip
        self.per_ip: dict[str, int] = {}
        self.blocked = blocked_ips()

    # ---- who is connecting ----

    @staticmethod
    def client_ip(ws: ServerConnection) -> str:
        peer = ws.remote_address[0] if ws.remote_address else "?"
        # Behind Caddy every request comes from loopback; Caddy puts the real
        # address in X-Forwarded-For. Only trust that header from loopback.
        forwarded = ws.request.headers.get("X-Forwarded-For") if ws.request else None
        if peer in LOOPBACK and forwarded:
            return forwarded.split(",")[-1].strip()
        return peer

    # ---- plain HTTP: static files and a health check ----

    async def process_request(self, ws: ServerConnection, request: Request):
        path = request.path.split("?", 1)[0]
        if path == "/ws":
            return None                       # continue with the WebSocket handshake
        if path == "/healthz":
            ok = await self._chat_server_up()
            body = b"ok\n" if ok else b"chat server unreachable\n"
            status = HTTPStatus.OK if ok else HTTPStatus.SERVICE_UNAVAILABLE
            return self._response(status, body, "text/plain; charset=utf-8", cache=False)
        return self._static(path)

    def _static(self, path: str) -> Response:
        name = "index.html" if path in ("", "/") else path.lstrip("/")
        target = (STATIC_DIR / name).resolve()
        if STATIC_DIR not in target.parents or not target.is_file():
            return self._response(HTTPStatus.NOT_FOUND, b"Not found\n", "text/plain; charset=utf-8")
        ctype = mimetypes.guess_type(target.name)[0] or "application/octet-stream"
        if ctype.startswith("text/") or ctype in ("application/javascript", "image/svg+xml"):
            ctype += "; charset=utf-8"
        return self._response(HTTPStatus.OK, target.read_bytes(), ctype,
                              cache=target.name != "index.html")

    @staticmethod
    def _response(status: HTTPStatus, body: bytes, ctype: str, cache: bool = True) -> Response:
        headers = Headers(SECURITY_HEADERS)
        headers["Content-Type"] = ctype
        headers["Content-Length"] = str(len(body))
        headers["Cache-Control"] = "public, max-age=300" if cache else "no-cache"
        return Response(status.value, status.phrase, headers, body)

    async def _chat_server_up(self) -> bool:
        try:
            _, writer = await asyncio.wait_for(
                asyncio.open_connection(self.chat_host, self.chat_port), timeout=2)
        except (OSError, asyncio.TimeoutError):
            return False
        writer.close()
        return True

    # ---- WebSocket <-> TCP bridge ----

    async def handle(self, ws: ServerConnection) -> None:
        ip = self.client_ip(ws)
        if ip in self.blocked:
            log.warning("Refused blocked address %s", ip)
            await self._send_error(ws, "blocked", "You can't join this chat.")
            await ws.close(1008, "blocked")
            return
        if self.per_ip.get(ip, 0) >= self.max_per_ip:
            log.warning("Refused %s: too many tabs open", ip)
            await self._send_error(ws, "too_many_connections", "Too many open chat tabs from your network")
            await ws.close(1008, "too many connections")
            return
        self.per_ip[ip] = self.per_ip.get(ip, 0) + 1
        try:
            await self._bridge(ws, ip)
        finally:
            self.per_ip[ip] -= 1
            if self.per_ip[ip] <= 0:
                del self.per_ip[ip]

    async def _bridge(self, ws: ServerConnection, ip: str) -> None:
        try:
            reader, writer = await asyncio.open_connection(
                self.chat_host, self.chat_port, limit=MAX_FRAME_BYTES + 2)
        except OSError as exc:
            log.error("Cannot reach chat server for %s: %s", ip, exc)
            await self._send_error(ws, "server_unreachable", "The chat server is offline. Try again shortly.")
            await ws.close(1011, "chat server unreachable")
            return

        local = writer.get_extra_info("sockname")
        log.info("Web client %s bridged via TCP %s:%s", ip, local[0], local[1])
        # Pings we send for keepalive get pongs back. TCP keeps replies in
        # order, so a FIFO of who sent each ping tells us which pong to hide.
        ping_origin: deque[str] = deque()
        write_lock = asyncio.Lock()

        async def send_tcp(message: dict) -> None:
            async with write_lock:
                writer.write(encode(message))
                await writer.drain()

        async def browser_to_server() -> None:
            async for data in ws:
                if not isinstance(data, str):
                    await self._send_error(ws, "bad_message", "Send text frames only")
                    continue
                try:
                    message = json.loads(data)
                    if not isinstance(message, dict) or not isinstance(message.get("type"), str):
                        raise ValueError
                    if message["type"] == "ping":
                        ping_origin.append("browser")
                    # Re-encoding guarantees exactly one line per message, so a
                    # browser can never inject extra frames into the TCP stream.
                    await send_tcp(message)
                except (ValueError, ProtocolError):
                    await self._send_error(ws, "bad_message", "Messages must be JSON objects with a 'type'")

        async def server_to_browser() -> None:
            while True:
                line = await reader.readline()
                if not line:
                    return                                    # server sent FIN
                text = line.decode("utf-8", errors="replace").strip()
                if not text:
                    continue
                if '"type":"pong"' in text and ping_origin and ping_origin.popleft() == "gateway":
                    continue
                await ws.send(text)

        async def keepalive() -> None:
            while True:
                await asyncio.sleep(KEEPALIVE_SECONDS)
                ping_origin.append("gateway")
                await send_tcp({"type": "ping"})

        tasks = [asyncio.create_task(t()) for t in (browser_to_server, server_to_browser, keepalive)]
        try:
            done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
            for task in done:
                exc = task.exception()
                if exc and not isinstance(exc, (ConnectionClosed, ConnectionError)):
                    log.warning("Bridge for %s ended with %r", ip, exc)
        finally:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            writer.close()               # FIN to the chat server -> it announces the leave
            try:
                await writer.wait_closed()
            except OSError:
                pass
            await ws.close()
            log.info("Web client %s disconnected", ip)

    @staticmethod
    async def _send_error(ws: ServerConnection, code: str, text: str) -> None:
        try:
            await ws.send(json.dumps({"type": "error", "code": code, "text": text}))
        except ConnectionClosed:
            pass


async def run(args: argparse.Namespace) -> None:
    gateway = Gateway(args.chat_host, args.chat_port, args.max_per_ip)
    origins = [o.strip() for o in args.origins.split(",") if o.strip()] or None
    async with serve(
        gateway.handle, args.host, args.port,
        process_request=gateway.process_request,
        origins=origins,                 # blocks other websites from opening our socket
        max_size=MAX_FRAME_BYTES,
        ping_interval=25, ping_timeout=20,
        server_header=None,
    ) as server:
        log.info("Web gateway on http://%s:%d -> chat server %s:%d",
                 args.host, args.port, args.chat_host, args.chat_port)
        loop = asyncio.get_running_loop()
        stop = loop.create_future()
        for sig in ("SIGINT", "SIGTERM"):
            try:
                import signal
                loop.add_signal_handler(getattr(signal, sig), stop.set_result, None)
            except (NotImplementedError, RuntimeError):
                pass                      # Windows: Ctrl+C still raises KeyboardInterrupt
        await stop
        server.close()


def main() -> None:
    load_dotenv(str(ROOT.parent / ".env"))
    parser = argparse.ArgumentParser(description="WebSocket gateway for the TCP chat")
    parser.add_argument("--host", default=os.getenv("WEB_HOST", "127.0.0.1"))
    parser.add_argument("--port", type=int, default=int(os.getenv("WEB_PORT", "8080")))
    parser.add_argument("--chat-host", default=os.getenv("GATEWAY_CHAT_HOST", "127.0.0.1"))
    parser.add_argument("--chat-port", type=int, default=int(os.getenv("CHAT_PORT", "5000")))
    parser.add_argument("--max-per-ip", type=int, default=int(os.getenv("WEB_MAX_PER_IP", "5")))
    parser.add_argument("--origins", default=os.getenv("WEB_ALLOWED_ORIGINS", ""),
                        help="comma-separated, e.g. https://mychat.duckdns.org (empty = allow any)")
    args = parser.parse_args()
    logging.basicConfig(level=os.getenv("LOG_LEVEL", "INFO"),
                        format="%(asctime)s %(levelname)s [gateway] %(message)s")
    logging.getLogger("websockets").setLevel(logging.WARNING)
    try:
        asyncio.run(run(args))
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
