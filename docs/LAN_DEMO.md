# Demo: laptop and phone on the same Wi-Fi

This runs the whole chat on your laptop. Your phone joins it over the Wi-Fi
using the laptop's IP address, and messages go both ways in real time.

```
 phone (browser) ──Wi-Fi──► laptop:8080  web gateway ──TCP──► laptop:5000  server.py ◄──TCP── laptop terminal client
```

## Why it didn't work before

| Problem | Fix |
|---|---|
| The web gateway listened on `127.0.0.1` only (correct on the VM behind Caddy). Only the laptop itself could reach it, so the phone got nothing. | New `--lan` option listens on `0.0.0.0` (every adapter). `lan_demo.py` uses it. |
| Nothing told you which IP to type on the phone. | The server, gateway and `lan_demo.py` now print the laptop's Wi-Fi IP and the exact link. |
| Windows Firewall silently blocks incoming connections, especially when the Wi-Fi is set as a "Public" network. | `lan_demo.py` checks the firewall and `python lan_demo.py --firewall` adds an allow rule for ports 5000 and 8080. |
| On Windows, `SO_REUSEADDR` let a second copy of the server bind port 5000 too, splitting users between two servers. | Windows now uses `SO_EXCLUSIVEADDRUSE`: a second copy fails with "already in use". |
| The server log showed every browser user as `127.0.0.1`, so you couldn't show the phone's address. | The gateway passes the device IP; the log now reads `phone@192.168.1.23 (via gateway 127.0.0.1:…)`. Only trusted from the laptop itself, so it can't be faked. |
| `client.py --host 0.0.0.0` gave a confusing error. | Clear message: use the laptop's IP, `0.0.0.0` is only for listening. |

## One-time setup (laptop)

PowerShell, in the project folder:

```powershell
pip install -r web/requirements.txt
pip install qrcode          # optional: prints a QR code the phone can scan
```

Windows Firewall, once. Open PowerShell with **Run as administrator**, go to
the project folder, then:

```powershell
python lan_demo.py --firewall
```

(It adds the rule and starts the demo. Ctrl+C it, then use a normal window from then on.)

## Running the demo

1. Laptop and phone on the **same Wi-Fi**. Turn off any VPN on both.
2. On the laptop:
   ```powershell
   python lan_demo.py
   ```
   It prints something like:
   ```
   Laptop Wi-Fi IP : 192.168.1.23
   TCP chat server : 192.168.1.23:5000   OK
   Web gateway     : http://192.168.1.23:8080   OK
   On the PHONE (same Wi-Fi), open in Chrome/Safari:
       http://192.168.1.23:8080
   ```
   Keep this window visible. The server's log lines are what the lecturer
   should watch: connects, joins, the phone's IP, leaves.
3. **Phone:** open the browser, type the `http://…:8080` link exactly
   (including `http://` and `:8080`), or scan the QR code. Enter a name, then tap **Join**.
4. **Laptop**, second PowerShell window in the project folder:
   ```powershell
   python client.py --host 192.168.1.23 --username laptop
   ```
   Use the IP that `lan_demo.py` printed, not `127.0.0.1`.
5. Send a message from each side. Both appear instantly on the other device.
6. Optional: on the phone tap **</>** (network inspector). It shows the phone's
   own IP and the TCP connection the gateway opened for it.

Stop everything with **Ctrl+C** in the `lan_demo.py` window.

## Showing it in Wireshark (hotspot)

Best setup: turn on the **phone's hotspot** and connect the laptop to it. Then
every chat packet between them crosses the laptop's **Wi-Fi** adapter.

1. Start `python lan_demo.py` and join from the phone and the laptop as above.
2. Open Wireshark and double-click the **Wi-Fi** interface. (If the *laptop*
   hosts the hotspot instead, pick the "Local Area Connection\*" adapter that
   shows a moving line when the phone loads the page.)
3. Filter:
   ```
   websocket.payload.text contains "text"
   ```
4. Type `hello` on the laptop, reply from the phone. Three packets appear:

| Packet | Direction | What it is |
|---|---|---|
| WebSocket Text | laptop:8080 → phone | `{"type":"message","from":"laptop","text":"hello",...}` |
| WebSocket Text **[MASKED]** | phone → laptop:8080 | `{"type":"message","text":"<your reply>",...}` |
| WebSocket Text | laptop:8080 → phone | the server's copy of the reply sent back (delivery confirmation) |

Click a packet; in the middle pane open **WebSocket → Line-based text data** to show the JSON.

Other useful filters:

| Filter | Shows |
|---|---|
| `tcp.port == 8080 && tcp.flags.syn == 1` | the phone's TCP three-way handshake to the laptop |
| `tcp.port == 8080` | everything on the phone's connection (pings, typing, ACKs) |
| `ip.addr == <phone IP>` | only the phone's traffic (its IP is in the server log) |

Why `frame contains "…"` misses the phone's message: browsers must **mask**
(XOR with a random 4-byte key) everything they send over a WebSocket (RFC 6455).
It's not encryption. Wireshark undoes it, which is why the
`websocket.payload.text` filter finds it. In LAN mode the gateway turns off
WebSocket compression so the laptop's messages are readable as plain bytes.

The laptop's own terminal client talks to `server.py` on the same machine,
so that leg never touches the Wi-Fi. On Windows it is only visible on the
"Adapter for loopback traffic capture" interface, filter `tcp.port == 5000`.
The Wi-Fi capture still shows the laptop's `hello` going out to the phone.

## What works over the local network

Text, private messages (`/msg`), replies, reactions, images, GIF links,
typing indicators and delivery ticks all work.

Voice notes and voice/video calls need the microphone and camera. Browsers only
allow those on HTTPS, so on `http://192.168…` those buttons hide themselves.
Show those on the live site (https://dessy-tcpchat.duckdns.org) instead.

## If the phone can't connect

| What you see | Cause and fix |
|---|---|
| Phone page keeps loading, then "site can't be reached" | Firewall. Run `python lan_demo.py --firewall` as administrator, or in Windows Security → Firewall → Allow an app, tick Python for **Private and Public**. |
| Still unreachable, firewall is fine | Many campus and hotel Wi-Fi networks block devices from talking to each other ("client isolation"). Turn on the **phone's hotspot**, connect the laptop to it, run `python lan_demo.py` again, and use the **new** IP it prints. |
| `lan_demo.py` shows two or more IPs | The first is the Wi-Fi one. Others are usually VirtualBox, Hyper-V or a VPN; if the first fails, try the others. |
| "Port 5000 is already in use" | Another copy is running (an old window). Close it and try again. |
| Phone opened `https://…` and fails | Type `http://`, not `https://`. Nothing serves HTTPS on the laptop. |

## Checking it from the terminal

```powershell
python -m unittest -v
```

`LanTests` and `test_lan_mode_phone_and_laptop_chat` start a server and
gateway on `0.0.0.0`, then connect through the laptop's real network address
(not loopback) and pass messages both ways.
