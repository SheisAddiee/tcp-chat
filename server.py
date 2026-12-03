"""
Multi-user TCP chat server.

Concurrency model
-----------------
- Main thread: accept() loop on the listening socket.
- Per client, two threads:
    reader thread  -> reads frames, validates them, routes them
    writer thread  -> drains that client's outbound queue with sendall()
  Broadcasting only puts messages on queues, so one slow or stuck client
  can never block the server from delivering to everyone else.

Run:  python server.py            (host/port from .env or environment)
      python server.py --port 5000
"""

from __future__ import annotations

import argparse
import copy
import ipaddress
import logging
import os
import queue
import re
import signal
import socket
import sys
import threading
import time
from collections import Counter, deque
from datetime import datetime, timezone
from typing import Dict, Optional

from protocol import RECV_CHUNK, FrameReader, FrameTooLarge, ProtocolError, encode

# ---------------------------------------------------------------- settings ---

USERNAME_RE = re.compile(r"^[A-Za-z0-9_]{2,20}$")
MAX_TEXT_CHARS = 2000
MAX_CLIENTS = 100
JOIN_TIMEOUT = 10          # seconds a new connection has to send "join"
IDLE_TIMEOUT = 60          # drop clients silent for this long (clients ping every 20s)
OUTBOUND_QUEUE_SIZE = 200  # if a client falls this far behind, drop it
DRAIN_TIMEOUT = 0.5        # seconds to read leftover client data before closing (avoids RST)
DRAIN_LIMIT = 1_000_000    # never read more than this while closing
RATE_LIMIT = (20, 10.0)    # max 20 messages per 10 seconds per client
MAX_PER_IP = int(os.getenv("CHAT_MAX_PER_IP", "5"))      # direct TCP connections per address
HISTORY_SIZE = int(os.getenv("CHAT_HISTORY_SIZE", "50"))  # recent public messages kept in memory
# The web gateway connects from loopback on behalf of every browser user and
# applies its own per-IP limit, so loopback is not counted here.
TRUSTED_LOCAL = {"127.0.0.1", "::1"}


REACTIONS = ("👍", "❤️", "😂", "😮", "🎉", "👀")   # allowed emoji reactions
TYPING_THROTTLE = 1.5      # forward at most one "typing" notice per client per 1.5 s
CLIENT_KINDS = {"web", "terminal"}
# Attachments are never sent through this server: the web gateway stores the
# file and the chat message only carries a link to it (like a real chat app's
# media CDN). Only these link shapes are accepted.
MEDIA_URL_RE = re.compile(r"^/media/[a-f0-9]{32}\.(webm|ogg|m4a|mp4|gif|png|jpg|webp)$")
GIPHY_URL_RE = re.compile(r"^https://media[0-9]?\.giphy\.com/media/[A-Za-z0-9/._-]{1,200}\.(gif|webp)(\?[A-Za-z0-9=&._-]{0,200})?$")
ATTACHMENT_KINDS = {"voice", "image", "gif"}
# Calls: the server only relays the set-up messages ("signalling") between two
# browsers. The audio and video then flow over UDP (WebRTC), either directly
# between the two browsers or through the TURN relay - never through this server.
CALL_ACTIONS = {"invite", "accept", "decline", "cancel", "busy", "offer", "answer", "ice", "media", "end"}
CALL_RATE_LIMIT = (150, 10.0)   # ICE candidates come in bursts, so calls get their own budget


def blocked_ips() -> set:
    """Addresses listed in CHAT_BLOCKED_IPS (comma-separated) are refused."""
    return {ip.strip() for ip in os.getenv("CHAT_BLOCKED_IPS", "").split(",") if ip.strip()}

log = logging.getLogger("chat-server")


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def lan_addresses() -> list:
    """
    IPv4 addresses other devices on the same network can use to reach this
    machine, best guess first. Connecting a UDP socket sends no packets; it
    only asks the OS which local address it would use for that route, which
    is normally the Wi-Fi or Ethernet adapter.
    """
    found: list = []

    def add(ip: str) -> None:
        try:
            addr = ipaddress.IPv4Address(ip)
        except ValueError:
            return
        if addr.is_loopback or addr.is_link_local or addr.is_unspecified or ip in found:
            return
        found.append(ip)

    for target in ("8.8.8.8", "192.168.0.1", "10.255.255.255"):
        try:
            with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as probe:
                probe.connect((target, 80))
                add(probe.getsockname()[0])
        except OSError:
            pass
    try:
        for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
            add(info[4][0])
    except OSError:
        pass
    return found


def valid_ip(value) -> bool:
    try:
        ipaddress.ip_address(value)
        return True
    except (TypeError, ValueError):
        return False


def load_dotenv(path: str = ".env") -> None:
    """Tiny .env loader so we need no third-party packages."""
    if not os.path.exists(path):
        return
    with open(path, encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                key, value = line.split("=", 1)
                os.environ.setdefault(key.strip(), value.strip())


def enable_keepalive(sock: socket.socket) -> None:
    """
    Ask the OS to probe idle connections. If the other machine vanishes
    (power cut, network dropped) without sending FIN or RST, keepalive
    probes eventually fail and recv() raises an error instead of waiting forever.
    """
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)
    for name, value in (("TCP_KEEPIDLE", 30), ("TCP_KEEPINTVL", 10), ("TCP_KEEPCNT", 3)):
        if hasattr(socket, name):  # Linux options; skipped on other OSes
            sock.setsockopt(socket.IPPROTO_TCP, getattr(socket, name), value)


# -------------------------------------------------------------- statistics ---

class Stats:
    """Counters for the live /stats dashboard. Kept in memory only."""

    def __init__(self):
        self.lock = threading.Lock()
        self.started = time.time()
        self.connections = 0
        self.public = 0
        self.private = 0
        self.reactions = 0
        self.calls = 0
        self.attachments = Counter()   # voice / image / gif
        self.bytes_in = 0
        self.bytes_out = 0
        self.peak_online = 0
        self.per_minute: deque = deque(maxlen=60)   # [minute number, messages]
        self.events: deque = deque(maxlen=25)       # recent join/leave events

    def add_in(self, n: int) -> None:
        with self.lock:
            self.bytes_in += n

    def add_out(self, n: int) -> None:
        with self.lock:
            self.bytes_out += n

    def count_message(self, private: bool) -> None:
        minute = int(time.time() // 60)
        with self.lock:
            if private:
                self.private += 1
            else:
                self.public += 1
            if self.per_minute and self.per_minute[-1][0] == minute:
                self.per_minute[-1][1] += 1
            else:
                self.per_minute.append([minute, 1])

    def event(self, kind: str, username: str, client: str, reason: str = "") -> None:
        with self.lock:
            self.events.append({"ts": now_iso(), "event": kind, "username": username,
                                "client": client, "reason": reason})

    def snapshot(self) -> dict:
        now_minute = int(time.time() // 60)
        with self.lock:
            counts = {m: c for m, c in self.per_minute}
            return {
                "uptime_seconds": int(time.time() - self.started),
                "started": datetime.fromtimestamp(self.started, timezone.utc).isoformat(timespec="seconds"),
                "connections_total": self.connections,
                "messages_public": self.public,
                "messages_private": self.private,
                "reactions": self.reactions,
                "calls": self.calls,
                "attachments": {k: self.attachments.get(k, 0) for k in ("voice", "image", "gif")},
                "bytes_in": self.bytes_in,
                "bytes_out": self.bytes_out,
                "peak_online": self.peak_online,
                # oldest first, one number per minute for the last hour
                "messages_per_minute": [counts.get(now_minute - i, 0) for i in range(59, -1, -1)],
                "events": list(self.events),
            }


# ------------------------------------------------------------------ client ---

class ClientConnection:
    """One connected TCP client: its socket, identity and outbound queue."""

    def __init__(self, sock: socket.socket, addr: tuple, stats: Optional[Stats] = None):
        self.sock = sock
        self.addr = addr                       # (ip, port) of the client
        self.username: Optional[str] = None
        self.kind = "other"                    # "web", "terminal" or "other" (from the join message)
        self.stats = stats
        self.last_typing = 0.0
        self.probe = False                     # a stats request, not a chat user
        self.via = None                        # real device IP when joined through the web gateway
        self.outbox: "queue.Queue[Optional[bytes]]" = queue.Queue(OUTBOUND_QUEUE_SIZE)
        self.closed = threading.Event()
        self.recent = deque()                  # timestamps for rate limiting
        self.recent_calls = deque()            # same, for call signalling
        self.writer = threading.Thread(target=self._write_loop, daemon=True)
        self.writer.start()

    @property
    def label(self) -> str:
        name = self.username or "?"
        if self.via:
            return f"{name}@{self.via} (via gateway {self.addr[0]}:{self.addr[1]})"
        return f"{name}@{self.addr[0]}:{self.addr[1]}"

    def send(self, message: dict) -> bool:
        """Queue a message for this client. Returns False if it was dropped."""
        if self.closed.is_set():
            return False
        try:
            data = encode(message)
        except ProtocolError:
            log.error("Not sending an oversized %s frame to %s", message.get("type"), self.label)
            return False
        try:
            self.outbox.put_nowait(data)
            if self.stats:
                self.stats.add_out(len(data))
            return True
        except queue.Full:
            log.warning("%s is too slow (queue full), disconnecting", self.label)
            self.close(force=True)
            return False

    def _write_loop(self) -> None:
        while True:
            data = self.outbox.get()
            if data is None:          # sentinel: flush done, close socket
                break
            try:
                self.sock.sendall(data)
            except OSError:
                break
        self._shutdown_socket()

    def close(self, force: bool = False) -> None:
        """
        Close the connection. Normally pending messages are flushed first
        (e.g. an error reply), then the writer thread closes the socket.
        """
        if self.closed.is_set():
            return
        self.closed.set()
        if force:
            self._shutdown_socket(graceful=False)
        try:
            self.outbox.put_nowait(None)
        except queue.Full:
            self._shutdown_socket(graceful=False)

    def _shutdown_socket(self, graceful: bool = True) -> None:
        try:
            if graceful:
                # Half-close first: send FIN, then read and throw away anything
                # the client is still sending. Closing a socket while unread
                # data is waiting makes the OS send RST instead of FIN, and on
                # Windows that RST makes the client discard our last message
                # (for example the "too_large" error) before reading it.
                self.sock.shutdown(socket.SHUT_WR)
                self.sock.settimeout(DRAIN_TIMEOUT)
                deadline, drained = time.monotonic() + DRAIN_TIMEOUT, 0
                while time.monotonic() < deadline and drained < DRAIN_LIMIT:
                    chunk = self.sock.recv(RECV_CHUNK)
                    if not chunk:          # the client closed its side too
                        break
                    drained += len(chunk)
            # shutdown() also wakes our reader thread if it is blocked in recv()
            self.sock.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass
        self.sock.close()

    def rate_limited(self, calls: bool = False) -> bool:
        limit, window = CALL_RATE_LIMIT if calls else RATE_LIMIT
        recent = self.recent_calls if calls else self.recent
        t = time.monotonic()
        while recent and t - recent[0] > window:
            recent.popleft()
        if len(recent) >= limit:
            return True
        recent.append(t)
        return False


# ------------------------------------------------------------------ server ---

class ChatServer:
    def __init__(self, host: str = "0.0.0.0", port: int = 5000):
        self.host = host
        self.port = port
        self.clients: Dict[str, ClientConnection] = {}   # lower-case username -> client
        self.lock = threading.Lock()                      # guards self.clients
        self.stopping = threading.Event()
        self.listener: Optional[socket.socket] = None
        self.connection_count = 0
        self.per_ip: Dict[str, int] = {}                  # open connections per address
        self.history: deque = deque(maxlen=HISTORY_SIZE)  # recent public messages (RAM only)
        self.blocked = blocked_ips()
        self.stats = Stats()
        self.next_mid = 1                                  # id for each public message (reactions)

    # ---- lifecycle ----

    def bind(self) -> int:
        """Create the listening socket. Returns the actual port (useful when port=0)."""
        self.listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)  # SOCK_STREAM = TCP
        # Allow restarting immediately even if old connections are in TIME_WAIT
        # (Linux/macOS). Windows already allows that without the option.
        if sys.platform == "win32":
            # On Windows SO_REUSEADDR lets a SECOND server bind the same port and
            # silently take some of the connections. Exclusive use makes a second
            # copy fail loudly instead ("address already in use").
            self.listener.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        else:
            self.listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.listener.bind((self.host, self.port))
        self.listener.listen(64)   # backlog: completed handshakes waiting for accept()
        self.listener.settimeout(1.0)  # so the loop can notice shutdown requests
        self.port = self.listener.getsockname()[1]
        return self.port

    def serve_forever(self) -> None:
        if self.listener is None:
            self.bind()
        log.info("Listening on %s:%d (TCP)", self.host, self.port)
        if self.host in ("0.0.0.0", ""):
            for ip in lan_addresses():
                log.info("Other devices on this network can connect to %s:%d", ip, self.port)
        elif self.host in TRUSTED_LOCAL:
            log.warning("Bound to %s: only this computer can connect. "
                        "Use --host 0.0.0.0 for phones and other laptops.", self.host)
        while not self.stopping.is_set():
            try:
                # accept() returns a NEW socket for this client. The listening
                # socket stays on the same port and keeps accepting others.
                # Each connection is identified by its 4-tuple:
                # (client IP, client port, server IP, server port).
                sock, addr = self.listener.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            self.connection_count += 1
            if not self._claim_ip(addr[0]):
                log.warning("Refused %s:%d - too many connections from this address", *addr)
                try:
                    sock.sendall(encode({"type": "error", "code": "too_many_connections",
                                         "text": "Too many connections from your address"}))
                    sock.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass
                sock.close()
                continue
            # Loopback connections are the web gateway (one per browser tab) or
            # stats requests; their joins are still logged at INFO.
            log.log(logging.DEBUG if addr[0] in TRUSTED_LOCAL else logging.INFO,
                    "TCP connection accepted from %s:%d", *addr)
            threading.Thread(target=self._handle, args=(sock, addr), daemon=True).start()
        log.info("Accept loop stopped")

    def shutdown(self) -> None:
        if self.stopping.is_set():
            return
        log.info("Shutting down, notifying clients")
        self.stopping.set()
        with self.lock:
            clients = list(self.clients.values())
        for c in clients:
            c.send({"type": "system", "event": "shutdown", "text": "Server is shutting down", "ts": now_iso()})
            c.close()
        for c in clients:
            c.writer.join(timeout=2)
        if self.listener:
            self.listener.close()

    # ---- per-address connection limit ----

    def _claim_ip(self, ip: str) -> bool:
        if ip in TRUSTED_LOCAL:
            return True
        if ip in self.blocked:
            return False
        with self.lock:
            if self.per_ip.get(ip, 0) >= MAX_PER_IP:
                return False
            self.per_ip[ip] = self.per_ip.get(ip, 0) + 1
            return True

    def _release_ip(self, ip: str) -> None:
        if ip in TRUSTED_LOCAL:
            return
        with self.lock:
            left = self.per_ip.get(ip, 0) - 1
            if left > 0:
                self.per_ip[ip] = left
            else:
                self.per_ip.pop(ip, None)

    # ---- per-client handling ----

    def _handle(self, sock: socket.socket, addr: tuple) -> None:
        enable_keepalive(sock)
        client = ClientConnection(sock, addr, self.stats)
        reason = "disconnected"
        try:
            reader = self._join(client)
            if reader is None:
                return
            sock.settimeout(IDLE_TIMEOUT)
            while True:
                try:
                    msg = reader.read()
                except ProtocolError as exc:
                    log.warning("%s sent a malformed message: %s", client.label, exc)
                    client.send({"type": "error", "code": "bad_message", "text": str(exc)})
                    continue
                if msg is None:
                    reason = "connection closed"          # FIN received
                    break
                if msg["type"] == "leave":
                    reason = "left"
                    break
                self._route(client, msg)
        except socket.timeout:
            reason = "timed out"
        except FrameTooLarge:
            reason = "sent an oversized message"
            log.warning("%s exceeded the frame size limit", client.label)
            client.send({"type": "error", "code": "too_large", "text": "Message too large"})
        except (ConnectionResetError, BrokenPipeError):
            reason = "connection reset"                   # RST / crashed client
        except OSError as exc:
            reason = f"socket error ({exc.__class__.__name__})"
        finally:
            self._remove(client, reason)
            self._release_ip(addr[0])

    def _join(self, client: ClientConnection) -> Optional[FrameReader]:
        """
        First message must be {"type":"join","username":...}.
        Returns this connection's FrameReader on success (it may already hold
        bytes that arrived right after the join), or None if rejected.
        """
        client.sock.settimeout(JOIN_TIMEOUT)
        reader = FrameReader(client.sock, on_bytes=self.stats.add_in)
        closed_quietly = False
        try:
            msg = reader.read()
            closed_quietly = msg is None          # FIN before sending anything: a port check
        except (ProtocolError, FrameTooLarge, OSError):
            msg = None

        def reject(code: str, text: str) -> None:
            log.warning("Rejected %s:%d - %s", client.addr[0], client.addr[1], text)
            client.send({"type": "error", "code": code, "text": text})
            client.close()
            return None

        if msg and msg.get("type") == "stats":
            # One-shot statistics request (used by the web gateway's /stats page).
            client.probe = True
            client.send({"type": "stats", **self.snapshot()})
            client.close()
            return None
        if closed_quietly:
            log.debug("%s:%d connected and closed without joining (port check)", *client.addr)
            client.close()
            return None
        if not msg or msg.get("type") != "join":
            return reject("join_required", "First message must be a join")
        username = msg.get("username")
        if not isinstance(username, str) or not USERNAME_RE.match(username):
            return reject("bad_username", "Username must be 2-20 letters, digits or _")

        with self.lock:
            if self.stopping.is_set():
                return reject("shutting_down", "Server is shutting down")
            if len(self.clients) >= MAX_CLIENTS:
                return reject("server_full", "Server is full")
            if username.lower() in self.clients:
                return reject("username_taken", f"Username '{username}' is already in use")
            client.username = username
            client.kind = msg.get("client") if msg.get("client") in CLIENT_KINDS else "other"
            # The web gateway adds the browser's real address. Only believe it
            # from this machine, so a remote client can't claim another IP.
            if client.addr[0] in TRUSTED_LOCAL and valid_ip(msg.get("via")):
                client.via = msg["via"]
            self.clients[username.lower()] = client
            users = sorted(c.username for c in self.clients.values())
            kinds = {c.username: c.kind for c in self.clients.values()}
            history = copy.deepcopy(list(self.history))   # reactions may change while we send
            self.stats.connections += 1
            self.stats.peak_online = max(self.stats.peak_online, len(users))

        log.info("%s joined from %s client (%d online)", client.label, client.kind, len(users))
        self.stats.event("join", username, client.kind)
        reply = {"type": "join_ok", "username": username, "users": users, "kinds": kinds,
                 "history": history, "ts": now_iso()}
        # One frame may not exceed MAX_FRAME_BYTES, so long histories are
        # trimmed from the oldest end until the welcome message fits.
        while reply["history"]:
            try:
                encode(reply)
                break
            except ProtocolError:
                reply["history"] = reply["history"][max(1, len(reply["history"]) // 5):]
        client.send(reply)
        self._broadcast({"type": "system", "event": "join", "username": username, "client": client.kind,
                         "text": f"{username} joined the chat", "ts": now_iso()},
                        exclude=client)
        return reader

    def _route(self, client: ClientConnection, msg: dict) -> None:
        kind = msg["type"]

        if kind == "ping":
            client.send({"type": "pong", "ts": now_iso()})
            return
        if kind == "users":
            with self.lock:
                users = sorted(c.username for c in self.clients.values())
            client.send({"type": "user_list", "users": users})
            return
        if kind == "typing":
            self._typing(client, msg)
            return
        if kind == "react":
            self._react(client, msg)
            return
        if kind == "call":
            self._call(client, msg)
            return
        if kind not in ("message", "private"):
            client.send({"type": "error", "code": "unknown_type", "text": f"Unknown type '{kind}'"})
            return

        text = msg.get("text", "")
        attachment = self._clean_attachment(msg.get("attachment"))
        if attachment == "invalid":
            client.send({"type": "error", "code": "bad_attachment", "text": "That attachment isn't allowed"})
            return
        if not isinstance(text, str) or (not text.strip() and not attachment):
            client.send({"type": "error", "code": "empty", "text": "Message text is empty"})
            return
        if len(text) > MAX_TEXT_CHARS:
            client.send({"type": "error", "code": "too_long", "text": f"Max {MAX_TEXT_CHARS} characters"})
            return
        if client.rate_limited():
            client.send({"type": "error", "code": "rate_limited", "text": "Slow down"})
            return

        # Optional client message id: echoed back so the sender can match its
        # own message and show delivery ticks.
        cid = msg.get("cid")
        cid = cid if isinstance(cid, str) and 0 < len(cid) <= 40 else None

        extras = {}
        if attachment:
            extras["attachment"] = attachment
            with self.stats.lock:
                self.stats.attachments[attachment["kind"]] += 1

        if kind == "message":
            out = {"type": "message", "from": client.username, "text": text, "ts": now_iso(), **extras}
            with self.lock:
                quoted = self._quote(msg.get("reply_to"))
                if quoted:
                    out["reply_to"] = quoted
                out["mid"] = self.next_mid
                self.next_mid += 1
                self.history.append(out)   # private messages are never kept
            if cid:
                out = dict(out, cid=cid)
            self.stats.count_message(private=False)
            delivered = self._broadcast(dict(out))
            if cid:
                client.send({"type": "ack", "cid": cid, "mid": out["mid"], "delivered_to": delivered - 1})
            return

        target_name = msg.get("to")
        with self.lock:
            target = self.clients.get(str(target_name).lower())
        if target is None:
            client.send({"type": "error", "code": "no_such_user", "text": f"No user '{target_name}' online"})
            return
        out = {"type": "private", "from": client.username, "to": target.username,
               "text": text, "ts": now_iso(), **extras}
        if cid:
            out["cid"] = cid
        self.stats.count_message(private=True)
        ok = target.send(out)
        if target is not client:
            client.send(out)  # echo so the sender sees it was delivered to the server
        if cid:
            client.send({"type": "ack", "cid": cid, "delivered_to": 1 if ok else 0})

    @staticmethod
    def _clean_attachment(raw):
        """None if there is no attachment, 'invalid' if it's bad, else a safe copy."""
        if raw is None:
            return None
        if not isinstance(raw, dict) or raw.get("kind") not in ATTACHMENT_KINDS:
            return "invalid"
        url = raw.get("url")
        if not isinstance(url, str) or not (MEDIA_URL_RE.match(url) or
                                            (raw["kind"] == "gif" and GIPHY_URL_RE.match(url))):
            return "invalid"
        clean = {"kind": raw["kind"], "url": url}
        for key, top in (("duration", 300), ("w", 10000), ("h", 10000)):
            value = raw.get(key)
            if isinstance(value, (int, float)) and 0 < value <= top:
                clean[key] = round(float(value), 1) if key == "duration" else int(value)
        peaks = raw.get("peaks")   # voice-note waveform: up to 48 values 0-100
        if (isinstance(peaks, list) and 0 < len(peaks) <= 48
                and all(isinstance(v, int) and 0 <= v <= 100 for v in peaks)):
            clean["peaks"] = peaks
        return clean

    def _quote(self, mid) -> Optional[dict]:
        """Short copy of a recent public message being replied to. Caller holds the lock."""
        if not isinstance(mid, int):
            return None
        for m in self.history:
            if m.get("mid") == mid:
                quote = {"mid": mid, "from": m["from"], "text": m["text"][:140]}
                if m.get("attachment"):
                    quote["kind"] = m["attachment"]["kind"]
                return quote
        return None

    def _call(self, client: ClientConnection, msg: dict) -> None:
        """Relay one call-signalling message to the other person in the call."""
        action, call_id, to = msg.get("action"), msg.get("call_id"), msg.get("to")
        if (action not in CALL_ACTIONS or not isinstance(call_id, str) or not 0 < len(call_id) <= 40
                or not isinstance(to, str)):
            client.send({"type": "error", "code": "bad_call", "text": "Bad call message"})
            return
        if client.rate_limited(calls=True):
            client.send({"type": "error", "code": "rate_limited", "text": "Slow down"})
            return
        with self.lock:
            target = self.clients.get(to.lower())
        if target is None or target is client:
            client.send({"type": "call", "action": "unavailable", "call_id": call_id, "from": to,
                         "reason": "offline" if target is None else "self"})
            return
        if target.kind != "web":
            client.send({"type": "call", "action": "unavailable", "call_id": call_id,
                         "from": target.username, "reason": "not_web"})
            return
        out = {"type": "call", "action": action, "call_id": call_id, "from": client.username}
        for key in ("sdp", "candidate", "video", "reason"):
            if key in msg:
                out[key] = msg[key]
        if not target.send(out):
            client.send({"type": "call", "action": "unavailable", "call_id": call_id,
                         "from": target.username, "reason": "offline"})
            return
        if action == "accept":
            with self.stats.lock:
                self.stats.calls += 1
            log.info("Call %s: %s accepted a call from %s", call_id, client.username, target.username)
        elif action in ("invite", "end", "decline", "cancel"):
            log.info("Call %s: %s %s -> %s", call_id, client.username, action, target.username)

    def _typing(self, client: ClientConnection, msg: dict) -> None:
        """Tell others that someone is typing. Throttled; not counted as a message."""
        t = time.monotonic()
        if t - client.last_typing < TYPING_THROTTLE:
            return
        client.last_typing = t
        out = {"type": "typing", "from": client.username}
        to = msg.get("to")
        if to:
            with self.lock:
                target = self.clients.get(str(to).lower())
            if target is not None and target is not client:
                target.send(dict(out, private=True))
            return
        self._broadcast(out, exclude=client)

    def _react(self, client: ClientConnection, msg: dict) -> None:
        """Toggle an emoji reaction on a recent public message."""
        mid, emoji = msg.get("mid"), msg.get("emoji")
        if emoji not in REACTIONS:
            client.send({"type": "error", "code": "bad_reaction", "text": "That reaction isn't allowed"})
            return
        if client.rate_limited():
            client.send({"type": "error", "code": "rate_limited", "text": "Slow down"})
            return
        with self.lock:
            entry = next((m for m in self.history if m.get("mid") == mid), None)
            if entry is None:
                users = None
            else:
                reactions = entry.setdefault("reactions", {})
                users = reactions.setdefault(emoji, [])
                if client.username in users:
                    users.remove(client.username)
                else:
                    users.append(client.username)
                users = list(users)
                if not users:
                    del reactions[emoji]
        if users is None:
            client.send({"type": "error", "code": "not_found",
                         "text": "You can only react to recent public messages"})
            return
        with self.stats.lock:
            self.stats.reactions += 1
        self._broadcast({"type": "reaction", "mid": mid, "emoji": emoji,
                         "users": users, "by": client.username})

    def snapshot(self) -> dict:
        """Live numbers for the stats dashboard (no IP addresses)."""
        with self.lock:
            clients = list(self.clients.values())
            history = len(self.history)
        kinds = Counter(c.kind for c in clients)
        snap = self.stats.snapshot()
        snap.update(online=len(clients), max_clients=MAX_CLIENTS, history_kept=history,
                    clients={"web": kinds.get("web", 0), "terminal": kinds.get("terminal", 0),
                             "other": kinds.get("other", 0)},
                    server_time=now_iso())
        return snap

    def _broadcast(self, message: dict, exclude: Optional[ClientConnection] = None) -> int:
        """Queue a message for every client. Returns how many accepted it."""
        with self.lock:
            targets = [c for c in self.clients.values() if c is not exclude]
        return sum(1 for c in targets if c.send(message))   # outside the lock: queues never block

    def _remove(self, client: ClientConnection, reason: str) -> None:
        removed = False
        if client.username:
            with self.lock:
                if self.clients.get(client.username.lower()) is client:
                    del self.clients[client.username.lower()]
                    removed = True
        client.close()
        if client.probe:
            return
        log.log(logging.INFO if client.username else logging.DEBUG, "%s %s", client.label, reason)
        if removed:
            self.stats.event("leave", client.username, client.kind, reason)
        if removed and not self.stopping.is_set():
            text = (f"{client.username} left the chat" if reason == "left"
                    else f"{client.username} disconnected ({reason})")
            self._broadcast({"type": "system", "event": "leave", "username": client.username,
                             "reason": reason, "text": text, "ts": now_iso()})


# -------------------------------------------------------------------- main ---

def main() -> None:
    load_dotenv()
    parser = argparse.ArgumentParser(description="TCP chat server")
    parser.add_argument("--host", default=os.getenv("CHAT_HOST", "0.0.0.0"))
    parser.add_argument("--port", type=int, default=int(os.getenv("CHAT_PORT", "5000")))
    args = parser.parse_args()

    # Connection/error log: always to the console (journald on the VM),
    # and also to a file if LOG_FILE is set.
    handlers: list[logging.Handler] = [logging.StreamHandler()]
    log_file = os.getenv("LOG_FILE")
    if log_file:
        handlers.append(logging.FileHandler(log_file, encoding="utf-8"))
    logging.basicConfig(level=os.getenv("LOG_LEVEL", "INFO"),
                        format="%(asctime)s %(levelname)s %(message)s", handlers=handlers)

    server = ChatServer(args.host, args.port)
    server.bind()

    def stop(signum, _frame):
        log.info("Received signal %s", signal.Signals(signum).name)
        server.shutdown()

    signal.signal(signal.SIGINT, stop)
    signal.signal(signal.SIGTERM, stop)   # systemd sends SIGTERM on stop/restart
    server.serve_forever()


if __name__ == "__main__":
    main()
