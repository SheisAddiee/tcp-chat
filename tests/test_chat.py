"""
Automated tests. Each test starts a real server on a free port and talks to it
over real TCP sockets.

Run from the project folder:  python -m unittest -v
"""

from __future__ import annotations

import json
import os
import socket
import sys
import threading
import time
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import server as server_module                     # noqa: E402
from protocol import FrameReader, encode           # noqa: E402
from server import ChatServer                      # noqa: E402


class RawClient:
    """Minimal test client that speaks the protocol over a raw TCP socket."""

    def __init__(self, port: int):
        self.sock = socket.create_connection(("127.0.0.1", port), timeout=3)
        self.reader = FrameReader(self.sock)

    def send(self, msg: dict) -> None:
        self.sock.sendall(encode(msg))

    def recv(self) -> dict | None:
        return self.reader.read()

    def recv_type(self, kind: str) -> dict:
        """Read until a message of this type arrives (skips join/leave notices)."""
        while True:
            msg = self.recv()
            if msg is None:
                raise AssertionError(f"connection closed while waiting for {kind}")
            if msg["type"] == kind:
                return msg

    def join(self, name: str) -> dict:
        self.send({"type": "join", "username": name})
        return self.recv()

    def close(self) -> None:
        try:
            self.sock.close()
        except OSError:
            pass


class ChatServerTests(unittest.TestCase):
    def setUp(self):
        self.server = ChatServer("127.0.0.1", 0)
        self.port = self.server.bind()
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.clients: list[RawClient] = []

    def tearDown(self):
        for c in self.clients:
            c.close()
        self.server.shutdown()
        self.thread.join(timeout=3)

    def client(self, name: str | None = None) -> RawClient:
        c = RawClient(self.port)
        self.clients.append(c)
        if name:
            reply = c.join(name)
            self.assertEqual(reply["type"], "join_ok", reply)
        return c

    # ---- same-Wi-Fi demo (phone <-> laptop) ----

    def test_lan_addresses_never_loopback(self):
        for ip in server_module.lan_addresses():
            self.assertFalse(ip.startswith("127."), ip)
            self.assertNotEqual(ip, "0.0.0.0")

    def test_gateway_device_ip_accepted_from_this_machine(self):
        c = RawClient(self.port)
        self.clients.append(c)
        c.send({"type": "join", "username": "phone", "client": "web", "via": "192.168.1.50"})
        self.assertEqual(c.recv()["type"], "join_ok")
        client = self.server.clients["phone"]
        self.assertEqual(client.via, "192.168.1.50")
        self.assertIn("192.168.1.50", client.label)

    def test_bad_gateway_device_ip_ignored(self):
        c = RawClient(self.port)
        self.clients.append(c)
        c.send({"type": "join", "username": "odd", "via": "not-an-ip"})
        self.assertEqual(c.recv()["type"], "join_ok")
        self.assertIsNone(self.server.clients["odd"].via)

    # ---- identification ----

    def test_join_returns_online_users(self):
        self.client("alice")
        bob = RawClient(self.port)
        self.clients.append(bob)
        reply = bob.join("bob")
        self.assertEqual(reply["type"], "join_ok")
        self.assertEqual(reply["users"], ["alice", "bob"])

    def test_duplicate_username_rejected_case_insensitive(self):
        self.client("alice")
        dup = RawClient(self.port)
        self.clients.append(dup)
        reply = dup.join("ALICE")
        self.assertEqual(reply["code"], "username_taken")
        self.assertIsNone(dup.recv(), "server should close the rejected connection")

    def test_invalid_username_rejected(self):
        c = RawClient(self.port)
        self.clients.append(c)
        self.assertEqual(c.join("a b!")["code"], "bad_username")

    def test_must_join_first(self):
        c = RawClient(self.port)
        self.clients.append(c)
        c.send({"type": "message", "text": "hi"})
        self.assertEqual(c.recv()["code"], "join_required")

    # ---- messaging ----

    def test_join_is_announced_to_others(self):
        alice = self.client("alice")
        self.client("bob")
        note = alice.recv_type("system")
        self.assertEqual((note["event"], note["username"]), ("join", "bob"))

    def test_group_message_reaches_everyone(self):
        alice, bob, carol = self.client("alice"), self.client("bob"), self.client("carol")
        alice.send({"type": "message", "text": "hello all"})
        for c in (alice, bob, carol):
            msg = c.recv_type("message")
            self.assertEqual((msg["from"], msg["text"]), ("alice", "hello all"))

    def test_private_message_only_reaches_target(self):
        alice, bob, carol = self.client("alice"), self.client("bob"), self.client("carol")
        alice.send({"type": "private", "to": "bob", "text": "secret"})
        self.assertEqual(bob.recv_type("private")["text"], "secret")
        self.assertEqual(alice.recv_type("private")["to"], "bob")   # sender's echo
        # carol must not get it: everything carol receives before the public message
        alice.send({"type": "message", "text": "public"})
        seen = []
        while True:
            msg = carol.recv()
            seen.append(msg["type"])
            if msg["type"] == "message":
                break
        self.assertNotIn("private", seen)

    def test_private_to_unknown_user(self):
        alice = self.client("alice")
        alice.send({"type": "private", "to": "ghost", "text": "hi"})
        self.assertEqual(alice.recv_type("error")["code"], "no_such_user")

    def test_users_command(self):
        alice = self.client("alice")
        self.client("bob")
        alice.send({"type": "users"})
        self.assertEqual(alice.recv_type("user_list")["users"], ["alice", "bob"])

    def test_ping_pong(self):
        alice = self.client("alice")
        alice.send({"type": "ping"})
        self.assertEqual(alice.recv_type("pong")["type"], "pong")

    # ---- TCP byte-stream framing ----

    def test_message_split_across_several_tcp_segments(self):
        """One message delivered in pieces must be reassembled."""
        alice, bob = self.client("alice"), self.client("bob")
        frame = encode({"type": "message", "text": "split message"})
        for i in range(0, len(frame), 5):
            alice.sock.sendall(frame[i:i + 5])
            time.sleep(0.01)
        self.assertEqual(bob.recv_type("message")["text"], "split message")

    def test_several_messages_in_one_send(self):
        """Several messages arriving in one recv() must be separated."""
        alice, bob = self.client("alice"), self.client("bob")
        alice.sock.sendall(b"".join(encode({"type": "message", "text": f"m{i}"}) for i in range(3)))
        self.assertEqual([bob.recv_type("message")["text"] for _ in range(3)], ["m0", "m1", "m2"])

    def test_newline_inside_text_does_not_break_framing(self):
        alice, bob = self.client("alice"), self.client("bob")
        alice.send({"type": "message", "text": "line1\nline2"})
        self.assertEqual(bob.recv_type("message")["text"], "line1\nline2")

    def test_invalid_json_gets_error_and_connection_survives(self):
        alice = self.client("alice")
        alice.sock.sendall(b"{not json}\n")
        self.assertEqual(alice.recv_type("error")["code"], "bad_message")
        alice.send({"type": "ping"})
        self.assertEqual(alice.recv_type("pong")["type"], "pong")

    def test_other_malformed_inputs_do_not_crash_server(self):
        alice = self.client("alice")
        bad_frames = [
            b"[1, 2, 3]\n",                      # valid JSON but not an object
            b'{"text": "no type field"}\n',       # missing type
            b'{"type": 42}\n',                    # type is not a string
            b"\xff\xfe\xfd\n",                    # invalid UTF-8
        ]
        for frame in bad_frames:
            alice.sock.sendall(frame)
            self.assertEqual(alice.recv_type("error")["code"], "bad_message", frame)
        alice.send({"type": "private", "to": "alice"})          # missing text
        self.assertEqual(alice.recv_type("error")["code"], "empty")
        alice.send({"type": "message", "text": ["not", "a", "string"]})
        self.assertEqual(alice.recv_type("error")["code"], "empty")
        alice.send({"type": "dance"})                           # unknown type
        self.assertEqual(alice.recv_type("error")["code"], "unknown_type")
        # server is still healthy and serving new users
        self.client("bob")

    def test_oversized_frame_disconnects(self):
        alice = self.client("alice")
        alice.sock.sendall(b"x" * 40_000)   # no newline, larger than MAX_FRAME_BYTES
        self.assertEqual(alice.recv_type("error")["code"], "too_large")
        # The server then closes cleanly (FIN, read returns None), not with a
        # reset that would have thrown away the error on Windows.
        self.assertIsNone(alice.recv())

    # ---- validation ----

    def test_empty_and_too_long_messages_rejected(self):
        alice = self.client("alice")
        alice.send({"type": "message", "text": "   "})
        self.assertEqual(alice.recv_type("error")["code"], "empty")
        alice.send({"type": "message", "text": "x" * 2001})
        self.assertEqual(alice.recv_type("error")["code"], "too_long")

    def test_rate_limit(self):
        alice = self.client("alice")
        for i in range(25):
            alice.send({"type": "message", "text": str(i)})
        self.assertEqual(alice.recv_type("error")["code"], "rate_limited")

    # ---- disconnection ----

    def test_graceful_leave_is_announced(self):
        alice, bob = self.client("alice"), self.client("bob")
        bob.send({"type": "leave"})
        note = alice.recv_type("system")
        while note["event"] != "leave":
            note = alice.recv_type("system")
        self.assertEqual((note["username"], note["reason"]), ("bob", "left"))

    def test_abrupt_disconnect_is_detected(self):
        """Client closes the socket without sending 'leave' (like a crash)."""
        alice, bob = self.client("alice"), self.client("bob")
        bob.sock.close()
        note = alice.recv_type("system")
        while note["event"] != "leave":
            note = alice.recv_type("system")
        self.assertEqual(note["username"], "bob")
        alice.send({"type": "users"})
        self.assertEqual(alice.recv_type("user_list")["users"], ["alice"])

    def test_username_reusable_after_disconnect(self):
        bob = self.client("bob")
        bob.send({"type": "leave"})
        time.sleep(0.2)
        self.client("bob")   # asserts join_ok

    def test_reconnect_while_three_clients_stay_connected(self):
        """Brief requirement: >= 3 simultaneous clients, one reconnects while others stay."""
        alice, bob, carol = self.client("alice"), self.client("bob"), self.client("carol")
        bob.sock.close()                                   # bob drops abruptly
        for c in (alice, carol):
            note = c.recv_type("system")
            while not (note["event"] == "leave" and note["username"] == "bob"):
                note = c.recv_type("system")

        bob2 = self.client("bob")                          # bob reconnects (new socket, new port)
        for c in (alice, carol):
            note = c.recv_type("system")
            self.assertEqual((note["event"], note["username"]), ("join", "bob"))

        bob2.send({"type": "message", "text": "I'm back"})
        for c in (alice, carol, bob2):
            self.assertEqual(c.recv_type("message")["text"], "I'm back")
        alice.send({"type": "message", "text": "welcome back"})
        for c in (alice, carol, bob2):
            self.assertEqual(c.recv_type("message")["text"], "welcome back")

    def test_idle_client_times_out(self):
        old = server_module.IDLE_TIMEOUT
        server_module.IDLE_TIMEOUT = 0.5
        done = threading.Event()
        try:
            alice = self.client("alice")
            self.client("bob")                              # bob just needs to be online
            alice.sock.settimeout(5)

            def keep_alice_alive():
                while not done.wait(0.1):
                    alice.send({"type": "ping"})
            threading.Thread(target=keep_alice_alive, daemon=True).start()

            note = alice.recv_type("system")       # bob joined
            while note["event"] != "leave":
                note = alice.recv_type("system")   # bob says nothing -> times out
            self.assertEqual(note["username"], "bob")
            self.assertIn("timed out", note["reason"])
        finally:
            done.set()
            server_module.IDLE_TIMEOUT = old

    def test_server_shutdown_notifies_clients(self):
        alice = self.client("alice")
        self.server.shutdown()
        note = alice.recv_type("system")
        self.assertEqual(note["event"], "shutdown")
        self.assertIsNone(alice.recv())

    # ---- concurrency ----

    def test_many_concurrent_clients(self):
        clients = [self.client(f"user{i}") for i in range(30)]
        clients[0].send({"type": "message", "text": "hi everyone"})
        for c in clients:
            self.assertEqual(c.recv_type("message")["text"], "hi everyone")


    # ---- public deployment features ----

    def test_new_user_receives_recent_public_history(self):
        alice = self.client("alice")
        bob = self.client("bob")
        alice.send({"type": "message", "text": "first"})
        alice.send({"type": "private", "to": "bob", "text": "secret"})
        alice.send({"type": "message", "text": "second"})
        bob.recv_type("private")
        self.assertEqual(alice.recv_type("message")["text"], "first")
        self.assertEqual(alice.recv_type("message")["text"], "second")
        carol = RawClient(self.port)
        self.clients.append(carol)
        reply = carol.join("carol")
        texts = [m["text"] for m in reply["history"]]
        self.assertEqual(texts, ["first", "second"])  # private message not kept

    def test_history_is_capped(self):
        self.server.history = server_module.deque(maxlen=3)
        alice = self.client("alice")
        for i in range(5):
            alice.send({"type": "message", "text": f"m{i}"})
            alice.recv_type("message")
        reply = RawClient(self.port)
        self.clients.append(reply)
        texts = [m["text"] for m in reply.join("bob")["history"]]
        self.assertEqual(texts, ["m2", "m3", "m4"])

    def test_per_ip_connection_limit(self):
        limit = server_module.MAX_PER_IP
        ip = "203.0.113.7"   # documentation address; loopback is exempt
        claims = [self.server._claim_ip(ip) for _ in range(limit + 1)]
        self.assertEqual(claims, [True] * limit + [False])
        self.server._release_ip(ip)
        self.assertTrue(self.server._claim_ip(ip))
        for _ in range(limit):
            self.server._release_ip(ip)
        self.assertNotIn(ip, self.server.per_ip)
        self.assertTrue(all(self.server._claim_ip("127.0.0.1") for _ in range(limit + 5)))

    def test_blocked_ip_refused(self):
        self.server.blocked = {"198.51.100.9"}
        self.assertFalse(self.server._claim_ip("198.51.100.9"))
        self.assertTrue(self.server._claim_ip("198.51.100.10"))


    # ---- chat-app features (typing, ticks, reactions, replies, attachments, stats) ----

    def test_typing_goes_to_others_and_is_throttled(self):
        alice, bob = self.client("alice"), self.client("bob")
        alice.send({"type": "typing"})
        alice.send({"type": "typing"})            # within 1.5 s: dropped
        alice.send({"type": "message", "text": "done"})
        self.assertEqual(bob.recv_type("typing")["from"], "alice")
        nxt = bob.recv_type("message")             # no second typing notice before it
        self.assertEqual(nxt["text"], "done")

    def test_private_typing_only_reaches_target(self):
        alice, bob, carol = self.client("alice"), self.client("bob"), self.client("carol")
        alice.send({"type": "typing", "to": "bob"})
        alice.send({"type": "message", "text": "x"})
        note = bob.recv_type("typing")
        self.assertTrue(note["private"])
        self.assertEqual(carol.recv_type("message")["text"], "x")   # carol saw no typing first
        bob.recv_type("message")

    def test_ack_reports_delivery_and_echoes_cid(self):
        alice, bob = self.client("alice"), self.client("bob")
        alice.send({"type": "message", "text": "hi", "cid": "c1"})
        echo = alice.recv_type("message")
        self.assertEqual((echo["cid"], echo["text"]), ("c1", "hi"))
        ack = alice.recv_type("ack")
        self.assertEqual((ack["cid"], ack["delivered_to"], ack["mid"]), ("c1", 1, echo["mid"]))
        alice.send({"type": "private", "to": "bob", "text": "dm", "cid": "c2"})
        self.assertEqual(alice.recv_type("ack")["delivered_to"], 1)
        self.assertEqual(bob.recv_type("private")["cid"], "c2")

    def test_terminal_style_messages_get_no_ack(self):
        alice = self.client("alice")
        self.client("bob")                              # bob just needs to be online
        alice.send({"type": "message", "text": "no cid"})
        alice.send({"type": "ping"})
        self.assertEqual(alice.recv_type("message")["text"], "no cid")
        self.assertEqual(alice.recv()["type"], "pong")             # nothing in between

    def test_reaction_toggles_and_is_kept_in_history(self):
        alice, bob = self.client("alice"), self.client("bob")
        alice.send({"type": "message", "text": "react to me"})
        mid = bob.recv_type("message")["mid"]
        bob.send({"type": "react", "mid": mid, "emoji": "👍"})
        r = alice.recv_type("reaction")
        self.assertEqual((r["mid"], r["emoji"], r["users"], r["by"]), (mid, "👍", ["bob"], "bob"))
        carol = RawClient(self.port)
        self.clients.append(carol)
        hist = carol.join("carol")["history"]
        self.assertEqual(hist[-1]["reactions"], {"👍": ["bob"]})
        bob.send({"type": "react", "mid": mid, "emoji": "👍"})    # toggle off
        self.assertEqual(alice.recv_type("reaction")["users"], [])

    def test_bad_reactions_rejected(self):
        alice = self.client("alice")
        alice.send({"type": "react", "mid": 999, "emoji": "👍"})
        self.assertEqual(alice.recv_type("error")["code"], "not_found")
        alice.send({"type": "react", "mid": 1, "emoji": "💩"})
        self.assertEqual(alice.recv_type("error")["code"], "bad_reaction")

    def test_reply_quotes_original(self):
        alice, bob = self.client("alice"), self.client("bob")
        alice.send({"type": "message", "text": "original message"})
        mid = bob.recv_type("message")["mid"]
        bob.send({"type": "message", "text": "my reply", "reply_to": mid})
        reply = alice.recv_type("message")
        while reply["text"] != "my reply":
            reply = alice.recv_type("message")
        self.assertEqual(reply["reply_to"], {"mid": mid, "from": "alice", "text": "original message"})

    def test_attachment_links_validated(self):
        alice, bob = self.client("alice"), self.client("bob")
        good = {"kind": "voice", "url": "/media/" + "a" * 32 + ".webm", "duration": 4.26,
                "peaks": [10, 50, 90], "evil": "<script>"}
        alice.send({"type": "message", "text": "", "attachment": good})
        msg = bob.recv_type("message")
        self.assertEqual(msg["attachment"], {"kind": "voice", "url": good["url"],
                                             "duration": 4.3, "peaks": [10, 50, 90]})
        gif = {"kind": "gif", "url": "https://media2.giphy.com/media/abc123/giphy.gif"}
        alice.send({"type": "message", "text": "lol", "attachment": gif})
        self.assertEqual(bob.recv_type("message")["attachment"]["url"], gif["url"])
        for bad in ({"kind": "voice", "url": "https://evil.example/x.webm"},
                    {"kind": "image", "url": "/media/../../etc/passwd"},
                    {"kind": "image", "url": "https://media.giphy.com/media/x/giphy.gif"},  # giphy only for gif
                    {"kind": "exe", "url": "/media/" + "b" * 32 + ".png"},
                    "not a dict"):
            alice.send({"type": "message", "text": "x", "attachment": bad})
            self.assertEqual(alice.recv_type("error")["code"], "bad_attachment", bad)

    # ---- calls (signalling only; media is WebRTC over UDP) ----

    def web_client(self, name):
        c = RawClient(self.port)
        self.clients.append(c)
        c.send({"type": "join", "username": name, "client": "web"})
        self.assertEqual(c.recv_type("join_ok")["username"], name)
        return c

    def test_call_signalling_is_relayed_one_to_one(self):
        alice, bob = self.web_client("alice"), self.web_client("bob")
        carol = self.web_client("carol")
        sdp = {"type": "offer", "sdp": "v=0\r\n" + "a=x\r\n" * 200}
        steps = [(alice, bob, {"action": "invite", "video": False}),
                 (bob, alice, {"action": "accept"}),
                 (alice, bob, {"action": "offer", "sdp": sdp}),
                 (bob, alice, {"action": "ice", "candidate": {"candidate": "candidate:1 1 udp 1 1.2.3.4 5 typ host"}}),
                 (alice, bob, {"action": "end"})]
        for sender, receiver, extra in steps:
            to = "bob" if receiver is bob else "alice"
            sender.send({"type": "call", "to": to, "call_id": "k1", **extra})
            got = receiver.recv_type("call")
            self.assertEqual((got["action"], got["call_id"]), (extra["action"], "k1"))
            self.assertEqual(got["from"], "alice" if sender is alice else "bob")
            for key, value in extra.items():
                self.assertEqual(got[key], value)
        carol.send({"type": "ping"})
        self.assertEqual(carol.recv()["type"], "pong")      # carol saw none of it

    def test_call_to_terminal_or_offline_user_is_refused(self):
        alice = self.web_client("alice")
        self.client("termy")                                  # joins without client=web
        alice.send({"type": "call", "to": "termy", "call_id": "k2", "action": "invite"})
        self.assertEqual(alice.recv_type("call")["reason"], "not_web")
        alice.send({"type": "call", "to": "ghost", "call_id": "k3", "action": "invite"})
        self.assertEqual(alice.recv_type("call")["reason"], "offline")
        alice.send({"type": "call", "to": "termy", "call_id": "k4", "action": "dance"})
        self.assertEqual(alice.recv_type("error")["code"], "bad_call")

    def test_ice_bursts_do_not_hit_the_chat_rate_limit(self):
        alice, bob = self.web_client("alice"), self.web_client("bob")
        for i in range(40):
            alice.send({"type": "call", "to": "bob", "call_id": "k5", "action": "ice", "candidate": {"n": i}})
        for i in range(40):
            self.assertEqual(bob.recv_type("call")["candidate"], {"n": i})
        alice.send({"type": "message", "text": "still allowed to chat"})
        self.assertEqual(bob.recv_type("message")["text"], "still allowed to chat")

    def test_accepted_calls_are_counted(self):
        alice, bob = self.web_client("alice"), self.web_client("bob")
        bob.send({"type": "call", "to": "alice", "call_id": "k6", "action": "accept"})
        alice.recv_type("call")
        self.assertEqual(self.server.snapshot()["calls"], 1)

    def test_long_history_is_trimmed_to_fit_one_frame(self):
        alice = self.client("alice")
        for i in range(20):
            alice.send({"type": "message", "text": f"{i:02d}" + "x" * 1990})
            alice.recv_type("message")
            time.sleep(0.5 if i % 18 == 17 else 0)     # stay under the rate limit
        late = RawClient(self.port)
        self.clients.append(late)
        reply = late.join("late")
        self.assertEqual(reply["type"], "join_ok")
        self.assertLess(len(reply["history"]), 20)
        self.assertTrue(reply["history"][-1]["text"].startswith("19"))   # newest kept

    def test_stats_probe(self):
        alice, bob = self.client("alice"), self.client("bob")
        alice.send({"type": "message", "text": "one"})
        bob.recv_type("message")
        probe = RawClient(self.port)
        self.clients.append(probe)
        probe.send({"type": "stats"})
        stats = probe.recv()
        self.assertEqual(stats["type"], "stats")
        self.assertEqual((stats["online"], stats["messages_public"]), (2, 1))
        self.assertEqual(stats["messages_per_minute"][-1], 1)
        self.assertEqual(len(stats["messages_per_minute"]), 60)
        self.assertGreater(stats["bytes_in"], 0)
        self.assertGreater(stats["bytes_out"], 0)
        self.assertIsNone(probe.recv())                     # server closes after replying
        self.assertNotIn("127.0.0.1", json.dumps(stats))   # no IP addresses exposed




class LanTests(unittest.TestCase):
    """The server listens on 0.0.0.0, and devices reach it by the LAN address."""

    def setUp(self):
        ips = server_module.lan_addresses()
        if not ips:
            self.skipTest("no network adapter with an IPv4 address")
        self.ip = ips[0]
        self.server = ChatServer("0.0.0.0", 0)
        self.port = self.server.bind()
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.socks = []

    def tearDown(self):
        for s in self.socks:
            s.close()
        self.server.shutdown()
        self.thread.join(timeout=3)

    def connect(self, host):
        sock = socket.create_connection((host, self.port), timeout=3)
        self.socks.append(sock)
        return sock, FrameReader(sock)

    def test_message_between_lan_and_local_clients(self):
        phone, phone_r = self.connect(self.ip)
        laptop, laptop_r = self.connect("127.0.0.1")
        phone.sendall(encode({"type": "join", "username": "phone"}))
        self.assertEqual(phone_r.read()["type"], "join_ok")
        laptop.sendall(encode({"type": "join", "username": "laptop"}))
        self.assertEqual(laptop_r.read()["type"], "join_ok")
        self.assertEqual(self.server.clients["phone"].addr[0], self.ip)

        phone.sendall(encode({"type": "message", "text": "from the phone"}))
        laptop.sendall(encode({"type": "message", "text": "from the laptop"}))
        got_laptop = got_phone = None
        while got_laptop is None:
            m = laptop_r.read()
            if m["type"] == "message" and m["from"] == "phone":
                got_laptop = m
        while got_phone is None:
            m = phone_r.read()
            if m["type"] == "message" and m["from"] == "laptop":
                got_phone = m
        self.assertEqual(got_laptop["text"], "from the phone")
        self.assertEqual(got_phone["text"], "from the laptop")

    def test_remote_client_cannot_claim_another_ip(self):
        sock, reader = self.connect(self.ip)       # not loopback
        sock.sendall(encode({"type": "join", "username": "faker", "via": "10.9.9.9"}))
        self.assertEqual(reader.read()["type"], "join_ok")
        self.assertIsNone(self.server.clients["faker"].via)

    def test_second_server_on_same_port_fails(self):
        other = ChatServer("0.0.0.0", self.port)
        with self.assertRaises(OSError):
            other.bind()


if __name__ == "__main__":
    unittest.main()
