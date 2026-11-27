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
        self.gateway = gw.Gateway("127.0.0.1", chat_port, max_per_ip=3)
        self.ws_server = await serve(self.gateway.handle, "127.0.0.1", 0,
                                     process_request=self.gateway.process_request,
                                     max_size=gw.MAX_FRAME_BYTES)
        port = self.ws_server.sockets[0].getsockname()[1]
        self.base = f"127.0.0.1:{port}"

    async def asyncTearDown(self):
        self.ws_server.close()
        await self.ws_server.wait_closed()
        self.chat.shutdown()
        self.chat_thread.join(timeout=3)

    async def join(self, name):
        ws = await connect(f"ws://{self.base}/ws")
        await ws.send(json.dumps({"type": "join", "username": name}))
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


if __name__ == "__main__":
    unittest.main()
