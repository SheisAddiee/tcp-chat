"""
Terminal chat client.

Usage:
    python client.py --host <server-ip> --port 5000 --username nas

Commands inside the chat:
    <text>              send to everyone
    /msg <user> <text>  private message
    /users              list who is online
    /help               show commands
    /quit               leave the chat
"""

from __future__ import annotations

import argparse
import os
import socket
import sys
import threading
from datetime import datetime

from protocol import FrameReader, ProtocolError, encode

PING_INTERVAL = 20  # seconds; keeps the server's idle timer from expiring

# The release build (GitHub Actions) writes _build_defaults.py with the public
# server address, so people who download the .exe can just double-click it.
try:
    from _build_defaults import DEFAULT_HOST  # type: ignore
except ImportError:
    DEFAULT_HOST = "127.0.0.1"

FROZEN = getattr(sys, "frozen", False)  # True when running as the packaged .exe


def pause_before_exit() -> None:
    """A double-clicked .exe closes its window at once; give people time to read."""
    if FROZEN:
        try:
            input("\nPress Enter to close...")
        except (EOFError, KeyboardInterrupt):
            pass


class ChatClient:
    def __init__(self, host: str, port: int, username: str):
        self.host, self.port, self.username = host, port, username
        self.sock: socket.socket | None = None
        self.send_lock = threading.Lock()   # input thread and ping thread both send
        self.stopped = threading.Event()

    # ---- connection ----

    def connect(self) -> bool:
        try:
            # create_connection() does the TCP three-way handshake (SYN, SYN-ACK, ACK)
            self.sock = socket.create_connection((self.host, self.port), timeout=10)
        except OSError as exc:
            print(f"Could not connect to {self.host}:{self.port}: {exc}")
            print("Check: is server.py running on that computer, are both devices on the same\n"
                  "Wi-Fi, and has its firewall allowed port", self.port, "(see docs/LAN_DEMO.md)?")
            return False
        self.sock.settimeout(None)
        local = self.sock.getsockname()
        print(f"Connected: local {local[0]}:{local[1]} -> server {self.host}:{self.port}")

        self.reader = FrameReader(self.sock)
        self.send({"type": "join", "username": self.username, "client": "terminal"})
        try:
            reply = self.reader.read()
        except (OSError, ProtocolError):
            reply = None
        if not reply:
            print("Server closed the connection during join.")
            return False
        if reply["type"] == "error":
            print(f"Join refused: {reply.get('text')}")
            return False
        print(f"Joined as {reply['username']}. Online: {', '.join(reply['users'])}")
        history = reply.get("history") or []
        if history:
            print(f"--- last {len(history)} messages ---")
            for old in history:
                self.show(old)
            print("---")
        print("Type /help for commands.\n")
        return True

    def send(self, message: dict) -> bool:
        try:
            with self.send_lock:
                self.sock.sendall(encode(message))
            return True
        except (OSError, ProtocolError) as exc:
            if not self.stopped.is_set():
                print(f"! send failed: {exc}")
            return False

    # ---- background threads ----

    def receive_loop(self) -> None:
        while not self.stopped.is_set():
            try:
                msg = self.reader.read()
            except ProtocolError:
                continue
            except OSError:
                msg = None
            if msg is None:
                if not self.stopped.is_set():
                    print("\n! Disconnected from server.")
                    self.stopped.set()
                    if FROZEN:
                        print("Close this window and open the app again to reconnect.")
                        threading.Event().wait(30)
                    os._exit(1)   # input() is blocking the main thread; exit the process
                return
            self.show(msg)

    def ping_loop(self) -> None:
        while not self.stopped.wait(PING_INTERVAL):
            self.send({"type": "ping"})

    # ---- display ----

    @staticmethod
    def _time(msg: dict) -> str:
        try:
            return datetime.fromisoformat(msg["ts"]).astimezone().strftime("%H:%M")
        except (KeyError, ValueError):
            return datetime.now().strftime("%H:%M")

    def _body(self, msg: dict) -> str:
        """Message text plus a readable note for replies and attachments."""
        parts = []
        quote = msg.get("reply_to")
        if quote:
            parts.append(f"(replying to {quote.get('from')}: \"{quote.get('text', '')[:40]}\") ")
        att = msg.get("attachment")
        if att:
            label = {"voice": "voice note", "image": "image", "gif": "GIF"}.get(att.get("kind"), "file")
            if att.get("duration"):
                secs = int(att["duration"])
                label += f" {secs // 60}:{secs % 60:02d}"
            url = att.get("url", "")
            if url.startswith("/"):
                url = f"https://{self.host}{url}"   # the browser site serves the file
            parts.append(f"[{label}] {url} ")
        parts.append(msg.get("text", ""))
        return "".join(parts).strip()

    def show(self, msg: dict) -> None:
        t = self._time(msg)
        kind = msg["type"]
        if kind == "message":
            who = "you" if msg["from"] == self.username else msg["from"]
            print(f"[{t}] {who}: {self._body(msg)}")
        elif kind == "private":
            if msg["from"] == self.username:
                print(f"[{t}] (private to {msg['to']}) you: {self._body(msg)}")
            else:
                print(f"[{t}] (private) {msg['from']}: {self._body(msg)}")
        elif kind == "reaction":
            if msg.get("by") != self.username and msg.get("emoji") and msg["by"] in msg.get("users", []):
                print(f"[{t}] * {msg['by']} reacted {msg['emoji']}")
        elif kind == "system":
            print(f"[{t}] * {msg.get('text')}")
        elif kind == "user_list":
            print(f"Online ({len(msg['users'])}): {', '.join(msg['users'])}")
        elif kind == "error":
            print(f"! {msg.get('text')}")
        # pong: nothing to show

    # ---- main loop ----

    def run(self) -> None:
        if not self.connect():
            pause_before_exit()
            sys.exit(1)
        threading.Thread(target=self.receive_loop, daemon=True).start()
        threading.Thread(target=self.ping_loop, daemon=True).start()
        try:
            while not self.stopped.is_set():
                line = input().strip()
                if line:
                    self.handle_input(line)
        except (EOFError, KeyboardInterrupt):
            pass
        self.quit()

    def handle_input(self, line: str) -> None:
        if not line.startswith("/"):
            self.send({"type": "message", "text": line})
            return
        cmd, _, rest = line.partition(" ")
        if cmd == "/msg":
            to, _, text = rest.partition(" ")
            if not to or not text:
                print("Usage: /msg <user> <text>")
            else:
                self.send({"type": "private", "to": to, "text": text})
        elif cmd == "/users":
            self.send({"type": "users"})
        elif cmd == "/quit":
            self.stopped.set()
        elif cmd == "/help":
            print(__doc__.split("Commands inside the chat:")[1])
        else:
            print("Unknown command. Type /help")

    def quit(self) -> None:
        self.stopped.set()
        self.send({"type": "leave"})
        try:
            self.sock.shutdown(socket.SHUT_RDWR)  # sends FIN: orderly close
        except OSError:
            pass
        self.sock.close()
        print("Bye.")


def main() -> None:
    parser = argparse.ArgumentParser(description="TCP chat client")
    parser.add_argument("--host", default=os.getenv("CHAT_HOST"))
    parser.add_argument("--port", type=int, default=int(os.getenv("CHAT_PORT", "5000")))
    parser.add_argument("--username", "-u")
    args = parser.parse_args()
    host = args.host
    if not host:
        if FROZEN or DEFAULT_HOST != "127.0.0.1":
            entered = input(f"Server [{DEFAULT_HOST}]: ").strip()
            host = entered or DEFAULT_HOST
        else:
            host = DEFAULT_HOST
    if host in ("0.0.0.0", ""):
        # 0.0.0.0 is what a SERVER listens on ("every adapter"); you can't connect to it.
        print("0.0.0.0 is a listening address, not a place to connect to.\n"
              "Use the server computer's IP (e.g. 192.168.1.23), or 127.0.0.1 on the same machine.")
        pause_before_exit()
        return
    username = args.username or input("Username (2-20 letters, digits or _): ").strip()
    ChatClient(host, args.port, username).run()


if __name__ == "__main__":
    main()
