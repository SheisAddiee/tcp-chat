# Demo script (about 8–9 minutes)

A walk-through for showing the project, with what to point at and the networking idea each part
shows. Replace `tcpchat-ade.duckdns.org` with your own address.

## Before you start

- Laptop: one browser tab with the chat (`https://tcpchat-ade.duckdns.org`), one with `/stats`,
  and a PowerShell window ready to run the terminal client.
- Phone: on **mobile data**, not the same Wi-Fi, so it's clearly coming from outside. Open the chat
  page and pick a name.
- Sound on, and say the microphone permission "Allow" once before the demo.
- Post one or two messages earlier so the history and the stats chart aren't empty.

## 1. Three ways in, one room (1 min)

1. Join on the laptop as `nas`, and on the phone as `ada`.
2. In PowerShell:
   ```powershell
   python client.py --host tcpchat-ade.duckdns.org --username lecturer_demo
   ```
3. Send a message from each. Everyone sees everything. In the people list, the green dot means
   browser and the amber dot means terminal.

**Say:** "The terminal client speaks raw TCP to port 5000. Browsers can't open TCP sockets, so they
use a WebSocket to a small gateway, and the gateway opens a normal TCP connection to the same
server for each tab. To the server, a browser user is just another TCP client."

## 2. Look inside the connection (2 min)

1. On the laptop click the **</>** button (network inspector).
2. **Connection path** shows the real route: browser → TLS on port 443 → Caddy → gateway →
   `TCP 127.0.0.1:xxxxx → 127.0.0.1:5000`.

   **Say:** "That's this tab's TCP four-tuple. Each tab gets its own ephemeral port, while the
   server stays on 5000."
3. **Round-trip time:** pings go every 3 seconds while the inspector is open.

   **Say:** "This is an application-level ping. It measures the whole path, including the
   gateway and the server's queues, not just the network."
4. Send a message. Two frames appear: `message ↑` and the echo `message ↓`, then `ack ↓`. Click
   the `↑` one. The hex view highlights the last byte, `0a`.

   **Say:** "TCP is a byte stream with no message boundaries. Every message is one line of JSON,
   and the newline byte `0x0A` is the frame delimiter. JSON escapes newlines inside text, so this
   byte can only mean end of message."
5. Point at the ticks: one ✓ appears when the server echoes the message, and ✓✓ ("Delivered to
   2 people") when the `ack` arrives.

   **Say:** "TCP's own ACKs only prove the bytes reached the server's kernel. This is an
   application-level acknowledgement saying the server handed the message to N other
   connections."

## 3. Chat features (2 min)

- **Typing:** start typing on the phone; "ada is typing…" shows on the laptop. These notices are
  throttled to one per 1.5 seconds so they can't flood the connection.
- **Reactions and replies:** hover a message on the laptop (tap it on the phone), react 🎉, then
  reply to it. The terminal client prints both as plain text.
- **Private message:** tap a name in the people list. The terminal user doesn't see it.
- **Mention:** type `@nas …` on the phone. The laptop highlights it and plays a sound.
- **Voice note:** tap the mic on the phone, say a sentence, send. Play it on the laptop.
- **Picture or GIF:** paste or drag an image on the laptop.

**Say (about media):** "Files don't go through the chat server. Look in the inspector: the upload
is a binary frame marked 'gateway', and only the short link goes over TCP. A 2 MB voice note
inside the TCP stream would block every message queued behind it on that connection
(head-of-line blocking), and the 16 KB frame limit protects the server's memory."

## 3b. A call over UDP (1–2 min)

1. On the laptop, open the inspector (**</>**), then tap the phone icon next to `ada`. Answer on
   the phone. Turn the camera on from either side.
2. Point at **Call over UDP** in the inspector: transport UDP (RTP), path direct or via relay,
   round trip, jitter, packet loss, packets per second.

   **Say:** "The chat runs on TCP, but the call runs on UDP. The frames list shows the `call ·
   offer`, `answer` and `ice` messages: that's the set-up, sent over TCP through my server. The
   voice itself never touches my server. It's RTP packets over UDP, straight between the two
   browsers, or through the TURN relay on the VM when the mobile network won't allow that."
3. **Say:** "Look at packet loss. With UDP, a lost packet is gone, and the audio skips 20 ms and
   carries on. Over TCP, one lost segment would stall everything behind it until it's resent:
   head-of-line blocking, the same thing we measured in Experiment 2. That's why real-time voice
   uses UDP."
4. **The best moment (optional):** while the call is running, restart the chat server on the VM
   (`sudo systemctl restart chat-server`). The chat shows "Reconnecting…", but **the call keeps
   going**: the call panel says "chat server offline, call still on UDP". The TCP connection
   dropped; the UDP media flow didn't depend on it.

## 4. Live dashboard (1 min)

Switch to the `/stats` tab. Point at online now (browser vs terminal), messages per minute, bytes
in and out of the server, recent joins and leaves. Close the terminal client with `/quit` and
watch "lecturer_demo left" appear.

**Say:** "Every 3 seconds the gateway opens a short TCP connection, sends `{"type":"stats"}`, gets
one line back, and the server closes it with a FIN. You can see the whole round trip here: a few
milliseconds."

## 5. Resilience (1 min, optional)

On the VM: `sudo systemctl restart chat-server`. The browsers show "The server is restarting…",
reconnect on their own with backoff, and say "Reconnected." The terminal client reports the
disconnect.

**Say:** "The server sends a shutdown notice before closing, so clients know it was deliberate.
The browser retries 1, 2, 4… seconds apart instead of hammering the server."

## If something goes wrong

| Problem | Quick fix |
|---|---|
| Mic button does nothing | The page must be on `https://`; check the browser's mic permission |
| Voice note won't play on an iPhone | Rare format mismatch (Chrome records WebM, Safari records MP4); play it on the laptop |
| Phone can't connect | Switch the phone between Wi-Fi and mobile data; check `/healthz` |
| Call rings but never connects | Check the Azure rule for 3478 and 49160–49200 (PUBLISHING.md 6c); try both devices on Wi-Fi |
| Everything is down | `sudo systemctl restart chat-server chat-gateway caddy coturn` |
