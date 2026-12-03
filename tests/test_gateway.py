"""
Tests for the WebSocket gateway (web/gateway.py).

A real chat server and a real gateway run on free ports; the tests connect
with WebSocket clients the same way a browser does.
Skipped automatically if the 'websockets' package is not installed.
"""

from __future__ import annotations

import asyncio
import json
import os
import sys
import tempfile
import threading
import unittest
import urllib.request

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "web"))

try:
    from websockets.asyncio.client import connect
    from websockets.asyncio.server import serve
    import gateway as gw
except ImportError:  # pragma: no cover
    gw = None

from server import ChatServer  # noqa: E402


@unittest.skipIf(gw is None, "websockets not installed (pip install -r web/requirements.txt)")
class GatewayTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.chat = ChatServer("127.0.0.1", 0)
        chat_port = self.chat.bind()
        self.chat_thread = threading.Thread(target=self.chat.serve_forever, daemon=True)
        self.chat_thread.start()
        self.media = tempfile.TemporaryDirectory()
        self.gateway = gw.Gateway("127.0.0.1", chat_port, max_per_ip=3,
                                  media_dir=gw.Path(self.media.name), max_upload=200_000)
        self.ws_server = await serve(self.gateway.handle, "127.0.0.1", 0,
                                     process_request=self.gateway.process_request,
                                     max_size=self.gateway.max_upload + 65536)
        port = self.ws_server.sockets[0].getsockname()[1]
        self.base = f"127.0.0.1:{port}"

    async def asyncTearDown(self):
        self.ws_server.close()
        await self.ws_server.wait_closed()
        self.chat.shutdown()
        self.chat_thread.join(timeout=3)
        self.media.cleanup()

    async def join(self, name):
        ws = await connect(f"ws://{self.base}/ws", max_size=None)
        info = json.loads(await ws.recv())
        self.assertEqual(info["type"], "gateway_info")
        await ws.send(json.dumps({"type": "join", "username": name, "client": "web"}))
        reply = json.loads(await ws.recv())
        self.assertEqual(reply["type"], "join_ok", reply)
        return ws

    async def recv_type(self, ws, kind):
        while True:
            msg = json.loads(await asyncio.wait_for(ws.recv(), 3))
            if msg["type"] == kind:
                return msg

    async def test_browser_users_chat_through_tcp_server(self):
        a = await self.join("web_a")
        b = await self.join("web_b")
        await a.send(json.dumps({"type": "message", "text": "hello over websocket"}))
        self.assertEqual((await self.recv_type(b, "message"))["text"], "hello over websocket")
        await b.send(json.dumps({"type": "private", "to": "web_a", "text": "dm"}))
        self.assertEqual((await self.recv_type(a, "private"))["from"], "web_b")
        await a.close()
        await b.close()

    async def test_version_endpoint(self):
        def fetch():
            opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
            with opener.open(f"http://{self.base}/version.json", timeout=3) as resp:
                return resp.status, json.loads(resp.read())
        status, body = await asyncio.to_thread(fetch)
        self.assertEqual(status, 200)
        self.assertIn("version", body)            # "dev" locally; the commit id on the server

    async def test_server_learns_the_browser_device_ip(self):
        ws = await connect(f"ws://{self.base}/ws")
        await ws.recv()                                   # gateway_info
        # a browser trying to pretend to be another device is overwritten
        await ws.send(json.dumps({"type": "join", "username": "phone", "client": "web", "via": "6.6.6.6"}))
        self.assertEqual(json.loads(await ws.recv())["type"], "join_ok")
        self.assertEqual(self.chat.clients["phone"].via, "127.0.0.1")
        await ws.close()

    async def test_lan_mode_phone_and_laptop_chat(self):
        ips = gw.lan_addresses()
        if not ips:
            self.skipTest("no network adapter with an IPv4 address")
        lan = await serve(self.gateway.handle, "0.0.0.0", 0, process_request=self.gateway.process_request)
        try:
            port = lan.sockets[0].getsockname()[1]
            opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))   # direct, like a phone

            def fetch():
                with opener.open(f"http://{ips[0]}:{port}/", timeout=3) as resp:
                    return resp.read()
            self.assertIn(b"<html", (await asyncio.to_thread(fetch)).lower())
            try:   # websockets 15+ would route through an HTTP proxy if one is configured; a phone has none
                phone = await connect(f"ws://{ips[0]}:{port}/ws", proxy=None)
            except TypeError:                                 # websockets 13-14: no proxy support
                phone = await connect(f"ws://{ips[0]}:{port}/ws")
            info = json.loads(await phone.recv())
            self.assertEqual(info["client_ip"], ips[0])      # shown in the network inspector
            await phone.send(json.dumps({"type": "join", "username": "phone", "client": "web"}))
            self.assertEqual(json.loads(await phone.recv())["type"], "join_ok")
            laptop = await self.join("laptop")
            await phone.send(json.dumps({"type": "message", "text": "hi from phone"}))
            self.assertEqual((await self.recv_type(laptop, "message"))["text"], "hi from phone")
            await laptop.send(json.dumps({"type": "message", "text": "hi from laptop"}))
            while True:
                m = await self.recv_type(phone, "message")
                if m["from"] == "laptop":
                    break
            self.assertEqual(m["text"], "hi from laptop")
            self.assertEqual(self.chat.clients["phone"].via, ips[0])
            await phone.close()
            await laptop.close()
        finally:
            lan.close()
            await lan.wait_closed()

    async def test_newline_in_text_cannot_inject_a_second_frame(self):
        a = await self.join("web_a")
        b = await self.join("web_b")
        sneaky = 'x\n{"type":"message","text":"injected"}'
        await a.send(json.dumps({"type": "message", "text": sneaky}))
        self.assertEqual((await self.recv_type(b, "message"))["text"], sneaky)
        await a.send(json.dumps({"type": "message", "text": "next"}))
        self.assertEqual((await self.recv_type(b, "message"))["text"], "next")
        await a.close()
        await b.close()

    async def test_bad_json_gets_error_and_socket_stays_open(self):
        a = await self.join("web_a")
        await a.send("not json")
        self.assertEqual((await self.recv_type(a, "error"))["code"], "bad_message")
        await a.send(json.dumps({"type": "ping"}))
        await self.recv_type(a, "pong")
        await a.close()

    async def test_gateway_keepalive_pongs_are_hidden(self):
        a = await self.join("web_a")
        # Pretend the gateway's keepalive fired: its pong must not reach the browser,
        # while the browser's own ping still gets exactly one pong.
        orig = gw.KEEPALIVE_SECONDS
        try:
            gw.KEEPALIVE_SECONDS = 0.05
            b = await self.join("web_b")
            await asyncio.sleep(0.3)
            await b.send(json.dumps({"type": "ping"}))
            await b.send(json.dumps({"type": "users"}))
            seen = []
            while True:
                msg = json.loads(await asyncio.wait_for(b.recv(), 3))
                seen.append(msg["type"])
                if msg["type"] == "user_list":
                    break
            self.assertEqual(seen.count("pong"), 1, seen)
            await b.close()
        finally:
            gw.KEEPALIVE_SECONDS = orig
        await a.close()

    async def test_closing_tab_announces_leave(self):
        a = await self.join("web_a")
        b = await self.join("web_b")
        await a.close()
        note = await self.recv_type(b, "system")
        self.assertEqual(note["event"], "leave")
        await b.close()

    async def test_per_ip_limit(self):
        sockets = [await connect(f"ws://{self.base}/ws") for _ in range(3)]
        extra = await connect(f"ws://{self.base}/ws")
        msg = json.loads(await asyncio.wait_for(extra.recv(), 3))
        while msg["type"] == "gateway_info":     # (not expected, but be tolerant)
            msg = json.loads(await asyncio.wait_for(extra.recv(), 3))
        self.assertEqual(msg["code"], "too_many_connections")
        for s in sockets + [extra]:
            await s.close()

    async def test_static_page_and_health(self):
        def get(path):
            with urllib.request.urlopen(f"http://{self.base}{path}", timeout=3) as r:
                return r.status, r.headers, r.read()
        status, headers, body = await asyncio.to_thread(get, "/")
        self.assertEqual(status, 200)
        self.assertIn(b"TCP Chat", body)
        self.assertIn("default-src 'self'", headers["Content-Security-Policy"])
        status, _, body = await asyncio.to_thread(get, "/healthz")
        self.assertEqual((status, body), (200, b"ok\n"))
        with self.assertRaises(urllib.error.HTTPError) as ctx:
            await asyncio.to_thread(get, "/../server.py")
        self.assertEqual(ctx.exception.code, 404)


    # ---- media, stats, GIFs ----

    def http(self, path, headers=None):
        req = urllib.request.Request(f"http://{self.base}{path}", headers=headers or {})
        with urllib.request.urlopen(req, timeout=3) as r:
            return r.status, r.headers, r.read()

    @staticmethod
    def frame(header: dict, data: bytes) -> bytes:
        h = json.dumps(header).encode()
        return len(h).to_bytes(4, "big") + h + data

    async def test_gateway_info_describes_the_tcp_connection(self):
        ws = await connect(f"ws://{self.base}/ws")
        info = json.loads(await ws.recv())
        self.assertEqual(info["tcp_remote"], f"127.0.0.1:{self.gateway.chat_port}")
        self.assertRegex(info["tcp_local"], r"^127\.0\.0\.1:\d+$")
        self.assertEqual(info["uploads"], ["gif", "image", "voice"])
        self.assertFalse(info["gif_search"])
        await ws.close()

    async def test_upload_store_send_and_fetch_with_range(self):
        a = await self.join("web_a")
        b = await self.join("web_b")
        png = b"\x89PNG\r\n\x1a\n" + bytes(range(256)) * 4
        await a.send(self.frame({"type": "upload", "id": "u1", "kind": "image"}, png))
        ok = await self.recv_type(a, "upload_ok")
        self.assertEqual((ok["id"], ok["mime"], ok["size"]), ("u1", "image/png", len(png)))
        self.assertRegex(ok["url"], r"^/media/[a-f0-9]{32}\.png$")
        # The link (not the file) goes through the TCP chat server.
        await a.send(json.dumps({"type": "message", "text": "pic",
                                 "attachment": {"kind": "image", "url": ok["url"]}}))
        msg = await self.recv_type(b, "message")
        self.assertEqual(msg["attachment"]["url"], ok["url"])
        status, headers, body = await asyncio.to_thread(self.http, ok["url"])
        self.assertEqual((status, body, headers["Content-Type"]), (200, png, "image/png"))
        status, headers, body = await asyncio.to_thread(self.http, ok["url"], {"Range": "bytes=8-15"})
        self.assertEqual((status, body), (206, png[8:16]))
        self.assertEqual(headers["Content-Range"], f"bytes 8-15/{len(png)}")
        await a.close()
        await b.close()

    async def test_bad_uploads_refused(self):
        a = await self.join("web_a")
        cases = [
            ({"type": "upload", "id": "x1", "kind": "image"}, b"<svg onload=alert(1)>"),   # not an image
            ({"type": "upload", "id": "x2", "kind": "voice"}, b"\x89PNG\r\n\x1a\n1234"),     # png as voice
            ({"type": "upload", "id": "x3", "kind": "image"}, b"\x89PNG\r\n\x1a\n" + b"0" * 210_000),
            ({"type": "upload", "id": "x4", "kind": "exe"}, b"MZ"),
        ]
        for header, data in cases:
            await a.send(self.frame(header, data))
            err = await self.recv_type(a, "upload_error")
            self.assertEqual(err["id"], header["id"])
        await a.send(b"\x00\x00\x00\x05nope!")
        self.assertEqual((await self.recv_type(a, "upload_error"))["text"], "Bad upload")
        self.assertEqual(os.listdir(self.media.name), [])
        await a.close()

    async def test_media_paths_are_locked_down(self):
        for path in ("/media/../server.py", "/media/" + "a" * 32 + ".png", "/media/x.svg"):
            with self.assertRaises(urllib.error.HTTPError) as ctx:
                await asyncio.to_thread(self.http, path)
            self.assertEqual(ctx.exception.code, 404)

    async def test_stats_json(self):
        a = await self.join("web_a")
        await a.send(json.dumps({"type": "message", "text": "count me"}))
        await self.recv_type(a, "message")
        self.gateway._stats_cache = (0.0, None)
        status, _, body = await asyncio.to_thread(self.http, "/stats.json")
        stats = json.loads(body)
        self.assertEqual(status, 200)
        self.assertEqual((stats["online"], stats["clients"]["web"], stats["messages_public"]), (1, 1, 1))
        self.assertEqual(stats["gateway"]["websockets_open"], 1)
        status, _, body = await asyncio.to_thread(self.http, "/stats")
        self.assertIn(b"stats.js", body)
        await a.close()

    async def test_gif_search_off_without_key(self):
        with self.assertRaises(urllib.error.HTTPError) as ctx:
            await asyncio.to_thread(self.http, "/api/gifs?q=cat")
        self.assertEqual(ctx.exception.code, 404)

    def test_giphy_response_parsing(self):
        payload = {"data": [
            {"title": "cat", "images": {
                "downsized": {"url": "https://media2.giphy.com/media/abc/giphy.gif?cid=1&rid=2", "width": "200", "height": "150"},
                "fixed_width_small": {"url": "https://media2.giphy.com/media/abc/100w.gif?cid=1"}}},
            {"title": "evil", "images": {"downsized": {"url": "https://evil.example/x.gif"}}},
        ]}
        results = gw.Gateway._parse_giphy(payload)
        self.assertEqual(results, [{"url": "https://media2.giphy.com/media/abc/giphy.gif",
                                    "preview": "https://media2.giphy.com/media/abc/100w.gif",
                                    "title": "cat", "w": 200, "h": 150}])

    def test_turn_credentials(self):
        self.assertEqual(self.gateway.ice_servers(), [{"urls": ["stun:stun.l.google.com:19302"]}])
        g = gw.Gateway("127.0.0.1", 1, 1, media_dir=gw.Path(self.media.name),
                       turn_host="chat.example.org", turn_secret="s3cret")
        stun, turn = g.ice_servers()
        self.assertEqual(stun["urls"], ["stun:chat.example.org:3478"])
        self.assertIn("turn:chat.example.org:3478?transport=udp", turn["urls"])
        expiry = int(turn["username"].split(":")[0])
        self.assertAlmostEqual(expiry, gw.time.time() + 12 * 3600, delta=5)
        import base64, hashlib, hmac
        want = base64.b64encode(hmac.new(b"s3cret", turn["username"].encode(), hashlib.sha1).digest()).decode()
        self.assertEqual(turn["credential"], want)
        self.assertNotIn("s3cret", json.dumps(turn))

    def test_media_cleanup(self):
        d = gw.Path(self.media.name)
        old, new = d / ("a" * 32 + ".png"), d / ("b" * 32 + ".png")
        old.write_bytes(b"x" * 10)
        new.write_bytes(b"y" * 10)
        os.utime(old, (0, 0))
        self.assertEqual(self.gateway.clean_media(max_age_days=7, max_total_mb=100), 1)
        self.assertEqual(os.listdir(d), [new.name])


if __name__ == "__main__":
    unittest.main()
