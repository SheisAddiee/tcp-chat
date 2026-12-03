"""
Web gateway: lets browsers join the TCP chat.

Browsers cannot open raw TCP sockets, only WebSockets. This process sits
between the two:

    browser --WebSocket--> gateway --TCP (same JSON protocol)--> server.py

Each browser tab gets its own TCP connection to the chat server, so to the
server a web user is just another client. All chat rules (usernames, rate
limits, message size, private messages) are still enforced by server.py;
the gateway only translates "one WebSocket message" into "one JSON line".

The gateway also does the things a chat server shouldn't carry in its
message stream:

- serves the chat page and the /stats dashboard (web/static/)
- stores voice notes, images and GIFs (binary WebSocket frames) in a media
  folder and hands back a short link; only that link travels over TCP
- optional GIF search through Giphy, with the API key kept on the server

Run locally:

    python server.py
    python web/gateway.py          then open http://localhost:8080

Phone on the same Wi-Fi (classroom demo):

    python lan_demo.py             starts both and prints the address to open
    (or: python web/gateway.py --lan)

On the VM, Caddy sits in front and adds HTTPS (see deploy/Caddyfile.template).

Needs: pip install -r web/requirements.txt   (only the 'websockets' package)
"""

from __future__ import annotations

import argparse
import asyncio
import base64
import hashlib
import hmac
import json
import logging
import mimetypes
import os
import re
import secrets
import signal
import sys
import time
import urllib.parse
import urllib.request
from collections import defaultdict, deque
from http import HTTPStatus
from pathlib import Path

from websockets.asyncio.server import ServerConnection, serve
from websockets.datastructures import Headers
from websockets.exceptions import ConnectionClosed
from websockets.http11 import Request, Response

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT.parent))
from protocol import MAX_FRAME_BYTES, ProtocolError, encode  # noqa: E402
from server import GIPHY_URL_RE, blocked_ips, lan_addresses, load_dotenv  # noqa: E402

STATIC_DIR = ROOT / "static"
KEEPALIVE_SECONDS = 20     # server.py drops clients silent for 60 s
LOOPBACK = {"127.0.0.1", "::1"}
PAGES = {"/": "index.html", "": "index.html", "/stats": "stats.html"}

# What each attachment kind may contain, detected from the file's first bytes
# (never from the name or the browser's claim). SVG is deliberately absent.
MEDIA_TYPES = {
    "webm": "audio/webm", "ogg": "audio/ogg", "m4a": "audio/mp4",
    "gif": "image/gif", "png": "image/png", "jpg": "image/jpeg", "webp": "image/webp",
}
ALLOWED_BY_KIND = {
    "voice": {"webm", "ogg", "m4a"},
    "image": {"png", "jpg", "webp", "gif"},
    "gif": {"gif", "webp"},
}
MEDIA_NAME_RE = re.compile(r"^[a-f0-9]{32}\.(webm|ogg|m4a|gif|png|jpg|webp)$")

log = logging.getLogger("chat-gateway")

SECURITY_HEADERS = {
    "Content-Security-Policy": (
        "default-src 'self'; connect-src 'self' ws: wss:; "
        "img-src 'self' data: blob: https://*.giphy.com; media-src 'self' blob:; "
        "style-src 'self'; script-src 'self'; frame-ancestors 'none'; base-uri 'none'"
    ),
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
    "Permissions-Policy": "camera=(self), microphone=(self), geolocation=()",
}


def sniff(data: bytes) -> str | None:
    """Work out the real file type from its magic bytes."""
    if data[:6] in (b"GIF87a", b"GIF89a"):
        return "gif"
    if data[:8] == b"\x89PNG\r\n\x1a\n":
        return "png"
    if data[:3] == b"\xff\xd8\xff":
        return "jpg"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "webp"
    if data[:4] == b"\x1a\x45\xdf\xa3":
        return "webm"
    if data[:4] == b"OggS":
        return "ogg"
    if data[4:8] == b"ftyp":
        return "m4a"
    return None


class RateLimiter:
    """At most `limit` events per `window` seconds per key."""

    def __init__(self, limit: int, window: float):
        self.limit, self.window = limit, window
        self.hits: dict[str, deque] = defaultdict(deque)

    def allow(self, key: str) -> bool:
        now = time.monotonic()
        q = self.hits[key]
        while q and now - q[0] > self.window:
            q.popleft()
        if len(q) >= self.limit:
            return False
        q.append(now)
        return True


class Gateway:
    def __init__(self, chat_host: str, chat_port: int, max_per_ip: int,
                 media_dir: Path | None = None, uploads: set[str] | None = None,
                 max_upload: int = 3 * 1024 * 1024, giphy_key: str = "",
                 turn_host: str = "", turn_secret: str = "", turn_port: int = 3478):
        self.chat_host = chat_host
        self.chat_port = chat_port
        self.max_per_ip = max_per_ip
        self.per_ip: dict[str, int] = {}
        self.blocked = blocked_ips()
        self.media_dir = media_dir or (ROOT.parent / "media")
        self.uploads = uploads if uploads is not None else set(ALLOWED_BY_KIND)
        self.max_upload = max_upload
        self.giphy_key = giphy_key
        self.turn_host, self.turn_secret, self.turn_port = turn_host, turn_secret, turn_port
        self.upload_limit = RateLimiter(20, 600)     # 20 uploads per 10 minutes per IP
        self.gif_limit = RateLimiter(30, 60)         # 30 GIF searches per minute per IP
        self.uploads_done = 0
        self._stats_cache: tuple[float, dict | None] = (0.0, None)
        if self.uploads:
            self.media_dir.mkdir(parents=True, exist_ok=True)

    # ---- who is connecting ----

    @staticmethod
    def _ip(peer: tuple | None, headers: Headers) -> str:
        ip = peer[0] if peer else "?"
        # Behind Caddy every request comes from loopback; Caddy puts the real
        # address in X-Forwarded-For. Only trust that header from loopback.
        forwarded = headers.get("X-Forwarded-For")
        if ip in LOOPBACK and forwarded:
            return forwarded.split(",")[-1].strip()
        return ip

    def client_ip(self, ws: ServerConnection) -> str:
        return self._ip(ws.remote_address, ws.request.headers if ws.request else Headers())

    # ---- plain HTTP: pages, media, stats, GIF search ----

    async def process_request(self, ws: ServerConnection, request: Request):
        parsed = urllib.parse.urlsplit(request.path)
        path = parsed.path
        if path == "/ws":
            return None                       # continue with the WebSocket handshake
        if path == "/healthz":
            ok = await self.server_stats() is not None
            return self._response(HTTPStatus.OK if ok else HTTPStatus.SERVICE_UNAVAILABLE,
                                  b"ok\n" if ok else b"chat server unreachable\n",
                                  "text/plain; charset=utf-8", cache=False)
        if path == "/stats.json":
            return await self._stats_response()
        if path == "/version.json":
            # Which commit is live. deploy/update.sh writes VERSION; the CI/CD
            # pipeline reads this after a deploy to prove the new code is running.
            try:
                version = (ROOT.parent / "VERSION").read_text().strip() or "dev"
            except OSError:
                version = "dev"
            return self._response(HTTPStatus.OK, json.dumps({"version": version}).encode() + b"\n",
                                  "application/json", cache=False)
        if path == "/api/gifs":
            ip = self._ip(ws.remote_address, request.headers)
            query = urllib.parse.parse_qs(parsed.query).get("q", [""])[0]
            return await self._gif_search(ip, query)
        if path.startswith("/media/"):
            return self._media(path[len("/media/"):], request.headers.get("Range"))
        return self._static(path)

    def _static(self, path: str) -> Response:
        name = PAGES.get(path, path.lstrip("/"))
        target = (STATIC_DIR / name).resolve()
        if STATIC_DIR not in target.parents or not target.is_file():
            return self._response(HTTPStatus.NOT_FOUND, b"Not found\n", "text/plain; charset=utf-8")
        ctype = mimetypes.guess_type(target.name)[0] or "application/octet-stream"
        if ctype.startswith("text/") or ctype in ("application/javascript", "image/svg+xml"):
            ctype += "; charset=utf-8"
        return self._response(HTTPStatus.OK, target.read_bytes(), ctype,
                              cache=not target.name.endswith(".html"))

    def _media(self, name: str, range_header: str | None) -> Response:
        if not MEDIA_NAME_RE.match(name) or not (self.media_dir / name).is_file():
            return self._response(HTTPStatus.NOT_FOUND, b"Not found (files are kept for 7 days)\n",
                                  "text/plain; charset=utf-8")
        data = (self.media_dir / name).read_bytes()
        ctype = MEDIA_TYPES[name.rsplit(".", 1)[1]]
        extra = {"Accept-Ranges": "bytes", "Cache-Control": "public, max-age=604800, immutable"}
        # Safari only plays audio if the server answers byte-range requests.
        m = re.fullmatch(r"bytes=(\d*)-(\d*)", range_header or "")
        if m and (m.group(1) or m.group(2)):
            size = len(data)
            if m.group(1):
                start = int(m.group(1))
                end = min(int(m.group(2)) if m.group(2) else size - 1, size - 1)
            else:                               # "bytes=-500": the last 500 bytes
                start, end = max(0, size - int(m.group(2))), size - 1
            if start > end or start >= size:
                return self._response(HTTPStatus.REQUESTED_RANGE_NOT_SATISFIABLE, b"",
                                      ctype, extra={"Content-Range": f"bytes */{size}"})
            extra["Content-Range"] = f"bytes {start}-{end}/{size}"
            return self._response(HTTPStatus.PARTIAL_CONTENT, data[start:end + 1], ctype, extra=extra)
        return self._response(HTTPStatus.OK, data, ctype, extra=extra)

    @staticmethod
    def _response(status: HTTPStatus, body: bytes, ctype: str, cache: bool = True,
                  extra: dict | None = None) -> Response:
        headers = Headers(SECURITY_HEADERS)
        headers["Content-Type"] = ctype
        headers["Content-Length"] = str(len(body))
        headers["Cache-Control"] = "public, max-age=300" if cache else "no-cache"
        for key, value in (extra or {}).items():
            if key in headers:
                del headers[key]
            headers[key] = value
        return Response(status.value, status.phrase, headers, body)

    def _json(self, obj: dict, status: HTTPStatus = HTTPStatus.OK) -> Response:
        return self._response(status, json.dumps(obj, ensure_ascii=False).encode(),
                              "application/json; charset=utf-8", cache=False)

    # ---- statistics ----

    async def server_stats(self) -> dict | None:
        """Ask the chat server for its numbers (one short TCP request, cached 2 s)."""
        cached_at, cached = self._stats_cache
        if cached is not None and time.monotonic() - cached_at < 2:
            return cached
        try:
            reader, writer = await asyncio.wait_for(
                asyncio.open_connection(self.chat_host, self.chat_port, limit=MAX_FRAME_BYTES * 4), 2)
            writer.write(encode({"type": "stats"}))
            await writer.drain()
            line = await asyncio.wait_for(reader.readline(), 2)
            writer.close()
            stats = json.loads(line)
        except (OSError, asyncio.TimeoutError, ValueError):
            return None
        self._stats_cache = (time.monotonic(), stats)
        return stats

    async def _stats_response(self) -> Response:
        stats = await self.server_stats()
        if stats is None:
            return self._json({"error": "chat server unreachable"}, HTTPStatus.SERVICE_UNAVAILABLE)
        files = [p for p in self.media_dir.glob("*") if p.is_file()] if self.media_dir.exists() else []
        stats["gateway"] = {
            "websockets_open": sum(self.per_ip.values()),
            "uploads_since_start": self.uploads_done,
            "media_files": len(files),
            "media_bytes": sum(p.stat().st_size for p in files),
        }
        return self._json(stats)

    # ---- calls: STUN/TURN servers for WebRTC ----

    def ice_servers(self) -> list[dict]:
        """
        Where browsers find their public address (STUN) and, if a direct UDP
        path is impossible, a relay (TURN) on our VM. TURN passwords use the
        standard "TURN REST API" scheme: username = expiry time, password =
        HMAC-SHA1 of it with a secret shared only with coturn. Nothing long-lived
        is ever sent to a browser.
        """
        if not (self.turn_host and self.turn_secret):
            return [{"urls": ["stun:stun.l.google.com:19302"]}]
        username = f"{int(time.time()) + 12 * 3600}:tcpchat"
        password = base64.b64encode(hmac.new(self.turn_secret.encode(), username.encode(),
                                             hashlib.sha1).digest()).decode()
        where = f"{self.turn_host}:{self.turn_port}"
        return [
            {"urls": [f"stun:{where}"]},
            {"urls": [f"turn:{where}?transport=udp", f"turn:{where}?transport=tcp"],
             "username": username, "credential": password},
        ]

    # ---- uploads (voice notes, images, GIFs) ----

    async def handle_upload(self, ws: ServerConnection, ip: str, frame: bytes) -> None:
        """
        Binary WebSocket frame = 4-byte header length + JSON header + file bytes.
        The file is checked and saved; the browser gets back a /media/... link
        that it then sends to the chat server inside a normal text message.
        """
        upload_id = None

        async def refuse(text: str) -> None:
            await self._safe_send(ws, {"type": "upload_error", "id": upload_id, "text": text})

        try:
            hlen = int.from_bytes(frame[:4], "big")
            header = json.loads(frame[4:4 + hlen])
            if not isinstance(header, dict):
                raise ValueError
        except ValueError:                     # includes bad JSON and bad UTF-8
            return await refuse("Bad upload")
        upload_id = str(header.get("id", ""))[:20]
        kind = header.get("kind")
        data = frame[4 + hlen:]
        if kind not in self.uploads:
            return await refuse("Uploads of this kind are turned off")
        if not data or len(data) > self.max_upload:
            return await refuse(f"Files must be under {self.max_upload // (1024 * 1024)} MB")
        ext = sniff(data)
        if ext not in ALLOWED_BY_KIND[kind]:
            return await refuse("That file type isn't supported")
        if not self.upload_limit.allow(ip):
            return await refuse("Too many uploads. Try again in a few minutes")
        name = f"{secrets.token_hex(16)}.{ext}"
        await asyncio.to_thread(self._write_file, name, data)
        self.uploads_done += 1
        log.info("Upload from %s: %s %s (%d bytes)", ip, kind, name, len(data))
        await self._safe_send(ws, {"type": "upload_ok", "id": upload_id, "url": f"/media/{name}",
                                   "mime": MEDIA_TYPES[ext], "size": len(data)})

    def _write_file(self, name: str, data: bytes) -> None:
        tmp = self.media_dir / (name + ".part")
        tmp.write_bytes(data)
        tmp.replace(self.media_dir / name)

    def clean_media(self, max_age_days: float, max_total_mb: float) -> int:
        """Delete files older than max_age_days, then the oldest until under max_total_mb."""
        if not self.media_dir.exists():
            return 0
        files = sorted((p for p in self.media_dir.iterdir() if p.is_file()), key=lambda p: p.stat().st_mtime)
        removed, cutoff = 0, time.time() - max_age_days * 86400
        total = sum(p.stat().st_size for p in files)
        for p in files:
            if p.stat().st_mtime < cutoff or total > max_total_mb * 1024 * 1024:
                total -= p.stat().st_size
                p.unlink(missing_ok=True)
                removed += 1
        return removed

    # ---- GIF search (optional, needs GIPHY_API_KEY) ----

    async def _gif_search(self, ip: str, query: str) -> Response:
        if not self.giphy_key or "gif" not in self.uploads:
            return self._json({"error": "GIF search is not set up"}, HTTPStatus.NOT_FOUND)
        if not self.gif_limit.allow(ip):
            return self._json({"error": "Too many searches"}, HTTPStatus.TOO_MANY_REQUESTS)
        query = query.strip()[:50]
        endpoint = "search" if query else "trending"
        params = {"api_key": self.giphy_key, "limit": "24", "rating": "g"}
        if query:
            params["q"] = query
        url = f"https://api.giphy.com/v1/gifs/{endpoint}?" + urllib.parse.urlencode(params)
        try:
            raw = await asyncio.to_thread(self._fetch, url)
            results = self._parse_giphy(json.loads(raw))
        except (OSError, ValueError) as exc:
            log.warning("GIF search failed: %s", exc)
            return self._json({"error": "GIF search is unavailable right now"}, HTTPStatus.BAD_GATEWAY)
        return self._json({"results": results, "attribution": "Powered by GIPHY"})

    @staticmethod
    def _fetch(url: str) -> bytes:
        req = urllib.request.Request(url, headers={"User-Agent": "tcp-chat-gateway"})
        with urllib.request.urlopen(req, timeout=6) as resp:
            return resp.read(2_000_000)

    @staticmethod
    def _parse_giphy(payload: dict) -> list[dict]:
        out = []
        for item in payload.get("data", []):
            images = item.get("images", {})
            full = images.get("downsized") or images.get("fixed_width") or {}
            small = images.get("fixed_width_small") or images.get("fixed_width") or full
            url = str(full.get("url", "")).split("?")[0]
            preview = str(small.get("url", "")).split("?")[0]
            if GIPHY_URL_RE.match(url) and GIPHY_URL_RE.match(preview):
                out.append({"url": url, "preview": preview, "title": str(item.get("title", ""))[:80],
                            "w": int(full.get("width") or 0), "h": int(full.get("height") or 0)})
        return out

    # ---- WebSocket <-> TCP bridge ----

    async def handle(self, ws: ServerConnection) -> None:
        ip = self.client_ip(ws)
        if ip in self.blocked:
            log.warning("Refused blocked address %s", ip)
            await self._safe_send(ws, {"type": "error", "code": "blocked", "text": "You can't join this chat."})
            await ws.close(1008, "blocked")
            return
        if self.per_ip.get(ip, 0) >= self.max_per_ip:
            log.warning("Refused %s: too many tabs open", ip)
            await self._safe_send(ws, {"type": "error", "code": "too_many_connections",
                                       "text": "Too many open chat tabs from your network"})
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
                self.chat_host, self.chat_port, limit=MAX_FRAME_BYTES * 4)
        except OSError as exc:
            log.error("Cannot reach chat server for %s: %s", ip, exc)
            await self._safe_send(ws, {"type": "error", "code": "server_unreachable",
                                       "text": "The chat server is offline. Try again shortly."})
            await ws.close(1011, "chat server unreachable")
            return

        local = writer.get_extra_info("sockname")
        remote = writer.get_extra_info("peername")
        headers = ws.request.headers if ws.request else Headers()
        log.info("Web client %s bridged via TCP %s:%s", ip, local[0], local[1])
        # First frame: tells the page how it is connected (shown in the network inspector).
        await self._safe_send(ws, {
            "type": "gateway_info",
            "client_ip": ip,
            "via_proxy": (ws.remote_address or ("",))[0] in LOOPBACK and "X-Forwarded-For" in headers,
            "secure": headers.get("X-Forwarded-Proto") == "https",
            "tcp_local": f"{local[0]}:{local[1]}",
            "tcp_remote": f"{remote[0]}:{remote[1]}",
            "uploads": sorted(self.uploads),
            "gif_search": bool(self.giphy_key) and "gif" in self.uploads,
            "max_upload": self.max_upload,
            "ice_servers": self.ice_servers(),
            "relay": bool(self.turn_host and self.turn_secret),
        })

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
                if isinstance(data, bytes):
                    await self.handle_upload(ws, ip, data)
                    continue
                try:
                    if len(data) > MAX_FRAME_BYTES:
                        raise ValueError
                    message = json.loads(data)
                    if not isinstance(message, dict) or not isinstance(message.get("type"), str):
                        raise ValueError
                    if message["type"] == "ping":
                        ping_origin.append("browser")
                    elif message["type"] == "join":
                        # Tell the server which device this really is; to the
                        # server every browser otherwise looks like 127.0.0.1.
                        # Overwritten here, so the browser can't fake it.
                        message["via"] = ip
                    # Re-encoding guarantees exactly one line per message, so a
                    # browser can never inject extra frames into the TCP stream.
                    await send_tcp(message)
                except (ValueError, ProtocolError):
                    await self._safe_send(ws, {"type": "error", "code": "bad_message",
                                               "text": "Messages must be JSON objects with a 'type', under 16 KB"})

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
    async def _safe_send(ws: ServerConnection, obj: dict) -> None:
        try:
            await ws.send(json.dumps(obj, ensure_ascii=False))
        except ConnectionClosed:
            pass


def env_float(name: str, default: float) -> float:
    try:
        return float(os.getenv(name, default))
    except ValueError:
        return default


async def run(args: argparse.Namespace) -> None:
    uploads = {k.strip() for k in os.getenv("WEB_UPLOADS", "voice,image,gif").split(",")
               if k.strip() in ALLOWED_BY_KIND}
    gateway = Gateway(args.chat_host, args.chat_port, args.max_per_ip,
                      media_dir=Path(os.getenv("MEDIA_DIR", str(ROOT.parent / "media"))),
                      uploads=uploads,
                      max_upload=int(env_float("WEB_MAX_UPLOAD_MB", 3) * 1024 * 1024),
                      giphy_key=os.getenv("GIPHY_API_KEY", "").strip(),
                      turn_host=os.getenv("TURN_HOST", "").strip(),
                      turn_secret=os.getenv("TURN_SECRET", "").strip(),
                      turn_port=int(env_float("TURN_PORT", 3478)))
    origins = [o.strip() for o in args.origins.split(",") if o.strip()] or None
    lan_ips = lan_addresses() if args.host in ("0.0.0.0", "") else []
    if origins and lan_ips:
        # A copied server .env may only allow the public site; let the LAN
        # addresses in too, or phones get a refused WebSocket.
        origins += [f"http://{ip}:{args.port}" for ip in lan_ips]
        origins += [f"http://localhost:{args.port}", f"http://127.0.0.1:{args.port}"]
    max_age, max_total = env_float("MEDIA_MAX_AGE_DAYS", 7), env_float("MEDIA_MAX_TOTAL_MB", 500)

    async def janitor() -> None:
        while True:
            removed = await asyncio.to_thread(gateway.clean_media, max_age, max_total)
            if removed:
                log.info("Removed %d old media files", removed)
            await asyncio.sleep(3600)

    async with serve(
        gateway.handle, args.host, args.port,
        process_request=gateway.process_request,
        origins=origins,                 # blocks other websites from opening our socket
        max_size=gateway.max_upload + 64 * 1024,
        ping_interval=25, ping_timeout=20,
        server_header=None,
        # LAN demo: no permessage-deflate, so Wireshark shows the chat text as
        # plain bytes. (The public site keeps compression on.)
        compression=None if args.lan else "deflate",
    ) as server:
        log.info("Web gateway on http://%s:%d -> chat server %s:%d (uploads: %s, GIF search: %s, call relay: %s)",
                 args.host, args.port, args.chat_host, args.chat_port,
                 ",".join(sorted(uploads)) or "off", "on" if gateway.giphy_key else "off",
                 f"{gateway.turn_host}:{gateway.turn_port}" if gateway.turn_secret else "off (STUN only)")
        if lan_ips:
            log.info("Phones and laptops on the same Wi-Fi can open: %s",
                     "  or  ".join(f"http://{ip}:{args.port}" for ip in lan_ips))
        elif args.host in LOOPBACK:
            log.info("Listening on loopback only (fine behind Caddy). "
                     "For phones on your Wi-Fi run: python web/gateway.py --lan")
        janitor_task = asyncio.create_task(janitor())
        loop = asyncio.get_running_loop()
        stop = loop.create_future()
        for sig in (signal.SIGINT, signal.SIGTERM):
            try:
                loop.add_signal_handler(sig, stop.set_result, None)
            except (NotImplementedError, RuntimeError):
                pass                      # Windows: Ctrl+C still raises KeyboardInterrupt
        await stop
        janitor_task.cancel()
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
    parser.add_argument("--lan", action="store_true",
                        help="listen on every network adapter (0.0.0.0) so phones on the same Wi-Fi can connect")
    args = parser.parse_args()
    if args.lan:
        args.host = "0.0.0.0"
    logging.basicConfig(level=os.getenv("LOG_LEVEL", "INFO"),
                        format="%(asctime)s %(levelname)s [gateway] %(message)s")
    logging.getLogger("websockets").setLevel(logging.WARNING)
    try:
        asyncio.run(run(args))
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
