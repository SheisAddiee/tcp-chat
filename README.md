# TCP Chat (CSC 423)

[![CI/CD pipeline](https://github.com/SheisAddiee/tcp-chat/actions/workflows/pipeline.yml/badge.svg)](https://github.com/SheisAddiee/tcp-chat/actions/workflows/pipeline.yml)

A multi-user, real-time chat application built directly on TCP sockets in Python, deployed on a Microsoft Azure virtual machine. It uses only the standard library: no frameworks and no `pip install` for the chat itself.

Repository: https://github.com/SheisAddiee/tcp-chat

- Group chat and private (one-to-one) messages
- Unique usernames (case-insensitive)
- Newline-delimited JSON protocol with proper framing over the TCP byte stream
- Detects graceful leaves, crashed clients, idle/dead connections and server shutdown
- Per-client outbound queues, so one slow client cannot hold up the others
- Input validation, message size limits, rate limiting and a server-side connection/error log
- 59 automated tests over real sockets (the 25 from the assignment, plus 34 for the public version)
- Public version: a browser chat over HTTPS that shares one room with the terminal clients, with voice and video calls over UDP (WebRTC), voice notes, images and GIFs, reactions, replies, typing indicators, delivery ticks, a live network inspector and a `/stats` dashboard; plus a Windows `.exe` release ([docs/PUBLISHING.md](docs/PUBLISHING.md), demo script in [docs/DEMO.md](docs/DEMO.md))
- Tools for the four TCP experiments and a separate TCP vs UDP comparison ([docs/EXPERIMENTS.md](docs/EXPERIMENTS.md))

The full write-up, with all measurements, packet captures and analysis, is in the lab report (CSC 423 Laboratory Technical Report).

## Live server

| | |
|---|---|
| Browser chat | **https://dessy-tcpchat.duckdns.org** (same room, over HTTPS) |
| Live stats | https://dessy-tcpchat.duckdns.org/stats |
| Terminal client | `python client.py --host dessy-tcpchat.duckdns.org --username <name>` |
| Windows client | [Latest release](https://github.com/SheisAddiee/tcp-chat/releases/latest) (`tcp-chat.exe`, just double-click) |
| Address | `102.37.218.84` (DuckDNS name `dessy-tcpchat.duckdns.org`) |
| Ports | `5000` TCP chat · `443` HTTPS for the browser · `80` only for the certificate and redirect · `3478` + `49160–49200` UDP for the call relay |
| Cloud | Microsoft Azure, South Africa North (Johannesburg) |
| VM | `tcp-chat-vm`, Standard_B2ats_v2 (2 vCPU, 1 GiB RAM), Ubuntu Server 24.04 LTS |

Port 5000 is the raw TCP service from the assignment. The browser chat goes through a small
WebSocket gateway that opens a normal TCP connection to the same server for each browser tab, so
browser and terminal users are in the same room. The next section explains how.

The version submitted for CSC 423 is tagged `csc423-submission`.

## The live chat: how it works

![Chat on a laptop](docs/images/chat-desktop.webp)

### What people can do

| Feature | How |
|---|---|
| Chat in one public room | Open the site, pick a username, type. Enter sends, Shift+Enter adds a new line |
| Private messages | Tap a name in the people list (or `/msg <user> <text>`). Only that person sees it |
| Reply to a message | Hover a message (tap it on a phone) → **Reply**. The reply shows a quote of the original |
| React | Hover or tap → 👍 ❤️ 😂 😮 🎉 👀. Tap a reaction again to remove yours |
| Voice notes | Tap the mic, speak (up to 2 minutes), tap send. Others see a waveform and press play |
| Pictures and GIFs | Picture button, paste, or drag a file in. Big photos are shrunk to 1600 px first |
| GIF search | **GIF** button (powered by Giphy) |
| Voice and video calls | Phone icon next to a name (or `/call <user>`). Starts as voice; either person can switch the camera on. Browser users only |
| Typing indicator | "ada is typing…" under the messages, and next to the name in the people list |
| Delivery ticks | 🕓 sending → ✓ the server has it → ✓✓ handed to the other people online (hover for the count) |
| Mentions | `@name` highlights the message for that person and plays a sound |
| Recent history | New arrivals see the last 50 public messages |
| Network inspector | The **</>** button: connection path, live round-trip time, and every frame on the wire |
| Live stats | The chart button, or `/stats`: online users, messages per minute, bytes, joins and leaves |
| Themes | Light or dark (sun/moon button); follows the device setting the first time |
| Terminal and `.exe` users | Same room over raw TCP. They see replies, reactions and links to voice notes and pictures as text |

Commands in the browser: `/help`, `/msg <user> <text>`, `/call <user>`, `/users`, `/inspect`, `/stats`, `/clear`, `/quit`.
Commands in the terminal client: `/msg <user> <text>`, `/users`, `/quit`.

<p>
<img src="docs/images/chat-mobile.webp" alt="Chat on a phone, light theme" width="260">
<img src="docs/images/network-inspector.webp" alt="Network inspector showing frames" width="560">
</p>

### The path a message takes

```mermaid
flowchart LR
    B1["Browser<br/>(phone or laptop)"] -- "HTTPS + WebSocket (wss)<br/>port 443, TLS" --> CAD
    B1 <-. "call audio/video: RTP over UDP<br/>(direct when NATs allow)" .-> B2["Another browser"]
    B1 <-. "UDP via relay<br/>when direct fails" .-> TURN
    T1["Terminal client / tcp-chat.exe"] -- "raw TCP, port 5000<br/>newline-delimited JSON" --> SRV
    subgraph VM["Azure VM · dessy-tcpchat.duckdns.org"]
      CAD["Caddy<br/>Let's Encrypt certificate<br/>ends TLS"] -- "WebSocket on 127.0.0.1:8080" --> GW
      GW["web/gateway.py<br/>one TCP connection per browser tab<br/>stores voice notes and pictures"] -- "TCP 127.0.0.1:ephemeral → 127.0.0.1:5000<br/>same JSON lines as the terminal" --> SRV
      SRV["server.py :5000<br/>usernames, routing, rate limits,<br/>history, reactions, stats"]
      GW --- MED[("media/<br/>kept 7 days")]
      TURN["coturn :3478<br/>STUN + TURN relay<br/>UDP 49160-49200"]
    end
```

1. **Your browser** opens one secure WebSocket to `wss://dessy-tcpchat.duckdns.org/ws`. Browsers
   can't open raw TCP sockets, which is why the gateway exists.
2. **Caddy** holds the HTTPS certificate (free from Let's Encrypt, renewed automatically). It
   decrypts the traffic and passes the WebSocket on to the gateway on the same machine.
3. **The gateway** opens an ordinary TCP connection to `server.py` for each tab. It turns each
   WebSocket message into one JSON line ending in `\n`, and each line from the server back into a
   WebSocket message. It doesn't make any chat decisions.
4. **The server** handles the gateway's connections exactly like terminal clients: it checks the
   username, applies the rate limit, and queues the message for everyone else.
5. **Terminal users** skip steps 1–3 and connect straight to port 5000.
6. **Calls** are the exception: only their set-up goes this way. The audio and video go over UDP
   (dotted lines), see [Voice and video calls](#voice-and-video-calls-over-udp).

### One message, frame by frame

This is what the network inspector shows when `nas` sends "hello" while `ada` (browser) and
`term_user` (terminal) are online:

```mermaid
sequenceDiagram
    participant N as nas (browser)
    participant G as Gateway
    participant S as server.py :5000
    participant A as ada (browser)
    participant T as term_user (terminal)
    N->>G: {"type":"typing"}  (while typing, max 1 per 1.5 s)
    G->>S: same line + \n
    S->>A: {"type":"typing","from":"nas"}
    S->>T: (typing notice, which the terminal client ignores)
    N->>G: {"type":"message","text":"hello","cid":"c1"}
    G->>S: same line + \n
    S->>A: {"type":"message","from":"nas","text":"hello","mid":42,"cid":"c1",...}
    S->>T: same message (prints "[12:01] nas: hello")
    S->>N: same message (echo, so nas sees ✓)
    S->>N: {"type":"ack","cid":"c1","mid":42,"delivered_to":2}  (✓✓)
```

- `cid` is a random id the browser picks, so it can match the echo to the bubble it already drew.
- `mid` is the server's id for the message. Reactions (`react`) and replies (`reply_to`) refer to it.
- `delivered_to` counts how many other connections the server handed the message to. TCP's own
  ACKs can't tell the browser this, because they only confirm bytes reached the server's kernel.
- Terminal clients don't send a `cid`, so they get no `ack`. The original assignment protocol
  works unchanged.

### Voice notes and pictures

Files never travel through the TCP chat server:

```mermaid
sequenceDiagram
    participant N as nas (browser)
    participant G as Gateway
    participant S as server.py
    participant A as ada (browser)
    N->>G: binary WebSocket frame: header + file bytes
    Note over G: checks the real type from the first bytes<br/>(WebM/OGG/MP4 audio, PNG/JPEG/WebP/GIF)<br/>max 3 MB, 20 uploads per 10 min per IP
    G-->>N: {"type":"upload_ok","url":"/media/3f2a….webm"}
    N->>G: {"type":"message","attachment":{"kind":"voice","url":"/media/3f2a….webm",...}}
    G->>S: one JSON line (a few hundred bytes)
    S->>A: message with the link
    A->>G: GET /media/3f2a….webm (byte ranges, so it also plays on iPhones)
```

A 2 MB voice note inside the TCP stream would hold up every message queued behind it on that
connection (head-of-line blocking), and the server's 16 KB frame limit protects its memory. So only
the link is chatted, the way real chat apps keep media on a separate store. Files are deleted
after 7 days.

### Voice and video calls over UDP

The chat itself is TCP. Calls use **WebRTC**, which sends audio and video as RTP packets over
**UDP**. So the app uses both transports, each for what it suits.

```mermaid
sequenceDiagram
    participant N as nas (browser)
    participant S as server.py (TCP)
    participant A as ada (browser)
    participant T as coturn (STUN/TURN on the VM)
    N->>S: call · invite
    S->>A: call · invite (ringing)
    A->>S: call · accept
    S->>N: call · accept
    N->>T: STUN: what's my public IP:port? (UDP)
    A->>T: STUN (UDP)
    N->>S: call · offer (SDP: codecs, DTLS fingerprint)
    S->>A: call · offer
    A->>S: call · answer (SDP)
    S->>N: call · answer
    N-->>A: call · ice candidates, both ways, via the server
    Note over N,A: ICE tries each address pair and picks one that works
    N->>A: audio/video: RTP over UDP, encrypted (DTLS-SRTP), direct...
    N->>T: ...or through the TURN relay if no direct path exists
    T->>A: relayed UDP
    N->>S: call · end
    S->>A: call · end
```

- **Signalling goes over TCP** through `server.py`, as `{"type":"call","action":...}` messages to
  one person. The server checks the action, forwards it, and refuses calls to terminal users or
  offline people. ICE candidates arrive in bursts, so call messages have their own rate limit
  (150 per 10 s) instead of the chat's 20.
- **Media goes over UDP** and never touches the chat server. If the server restarts mid-call, the
  call keeps going; the call panel says "chat server offline, call still on UDP".
- **NAT traversal:** STUN tells each browser its public address. When both are behind strict NAT
  (common on mobile networks), TURN on the VM relays the UDP packets. The gateway gives each browser
  a TURN password that expires after 12 hours: an HMAC of the expiry time with a secret that only
  the gateway and coturn know.
- **Why UDP:** a late voice packet is useless. UDP lets a lost packet stay lost (a 20 ms skip),
  while TCP would hold back everything behind it until it's resent. The inspector's **Call over
  UDP** box shows the live result: transport, direct or relayed path, round trip, jitter, packet
  loss and packets per second.

### The stats dashboard

![Live stats dashboard](docs/images/stats-dashboard.webp)

Every 3 seconds the page asks the gateway for `/stats.json`. The gateway opens a short TCP
connection to the server, sends one line, `{"type":"stats"}`, reads one line back, and the server
closes the connection. The numbers live only in memory and contain no IP addresses.

### What is stored, and for how long

| Data | Where | How long |
|---|---|---|
| Public messages | Server memory (last 50) | Until the server restarts |
| Private messages | Nowhere; passed straight to the recipient | Not kept |
| Voice notes, pictures | `/opt/tcp-chat/media` on the VM | 7 days (or sooner if the folder passes 500 MB) |
| Usernames, IP addresses | Server log (journald), for joins and disconnects | Until the log rotates |
| Stats counters | Server memory | Until the server restarts |
| Calls | Nowhere; never recorded. Encrypted end to end (DTLS-SRTP), even through the relay | Not kept |

## Project layout

| File | Purpose |
|---|---|
| `protocol.py` | Message encoding and framing (shared by server, client and tests) |
| `server.py` | Multi-client TCP server |
| `client.py` | Terminal chat client |
| `lan_demo.py` | One command for the classroom demo: chat between the laptop and a phone on the same Wi-Fi |
| `test_framing.py` | Framing test against the live server: three messages in one send, one message in 2-byte pieces |
| `tests/test_chat.py` | Server tests (25 from the assignment + 18 for history, limits, typing, ticks, reactions, replies, attachments, calls and stats + 6 for same-Wi-Fi use) |
| `tests/test_gateway.py` | 19 tests for the web gateway: bridging, phone-over-Wi-Fi, version endpoint, uploads, media serving, stats, GIF parsing, TURN passwords (needs `pip install -r web/requirements.txt`) |
| `web/gateway.py` | WebSocket ↔ TCP bridge for browsers; also serves the chat page |
| `web/static/` | Browser chat page and `/stats` dashboard (HTML, CSS, JS; no external libraries) |
| `experiments/compare_tcp_udp.py` | TCP vs UDP comparison: numbered messages, loss/order/latency (separate from the chat) |
| `experiments/tcp_bench.py` | RTT, throughput, slow-receiver flow control, RST abort, split-message framing demo |
| `experiments/netem.sh` | Controlled loss/delay on the loopback interface with `tc netem` |
| `experiments/plot_results.py` | Draws the TCP vs UDP chart (`experiments/benchmark_comparison.png`) |
| `captures/` | Wireshark packet captures for the experiments |
| `results/` | Saved test output |
| `docs/EXPERIMENTS.md` | Step-by-step commands for the TCP experiments and the comparison |
| `docs/TEST_LOG.md` | Test log |
| `docs/PUBLISHING.md` | How the public version is deployed and run |
| `docs/DEMO.md` | Step-by-step demo script for presenting the project |
| `docs/LAN_DEMO.md` | Laptop + phone on the same Wi-Fi: setup, firewall, troubleshooting |
| `deploy/` | systemd services, VM setup script, `publish_web.sh` (HTTPS with Caddy + DuckDNS) |
| `.github/workflows/pipeline.yml` | CI/CD: lint and tests (Linux + Windows) on every push; deploy to the VM and smoke-test the live site on `main` ([docs/CICD.md](docs/CICD.md)) |
| `.github/workflows/release.yml` | Windows client build on every `v*` tag |
| `deploy/update.sh` | Deploys new code to the VM with a health check and automatic rollback |
| `deploy/smoke_test.py` | Checks the live site from outside: HTTPS, `/version.json`, TCP port 5000 |
| `docs/CICD.md` | How the pipeline works and the one-time setup |
| `.env.example` | Configuration template (copy to `.env`) |

## Application architecture

```mermaid
flowchart LR
    subgraph C1["Client process: alice (client.py)"]
      UI1[input loop] --> S1[TCP socket<br/>ephemeral port]
      R1[receive thread] --- S1
      P1[ping thread<br/>every 20 s] --> S1
    end
    subgraph C2["Client process: bob"]
      S2[TCP socket<br/>ephemeral port]
    end
    subgraph SRV["Server process (server.py) on 0.0.0.0:5000"]
      L[Listening socket :5000<br/>accept loop] -->|accept returns a new socket per client| H1
      L --> H2
      H1[alice: reader thread<br/>FrameReader + validation] --> RT[Router<br/>group / private / users / ping]
      H2[bob: reader thread] --> RT
      RT --> D[(clients dict<br/>username -> connection<br/>guarded by lock)]
      RT --> Q1[alice outbound queue] --> W1[alice writer thread<br/>sendall]
      RT --> Q2[bob outbound queue] --> W2[bob writer thread]
      LOG[connection/error log<br/>journald]
    end
    S1 <== "TCP connection 1<br/>newline-delimited JSON" ==> H1
    W1 ==> S1
    S2 <== "TCP connection 2" ==> H2
    W2 ==> S2
```

Each TCP connection is identified by its 4-tuple (client IP, client port, server IP, 5000). The server's listening socket stays on port 5000. `accept()` returns a new connected socket for every client, and that socket is served by its own reader and writer threads.

## Run locally

Requires Python 3.9 or newer.

```bash
# terminal 1
python server.py --port 5000

# terminal 2
python client.py --host 127.0.0.1 --port 5000 --username alice

# terminal 3
python client.py --host 127.0.0.1 --port 5000 --username bob
```

To try the browser version as well (Python 3.10+):

```bash
pip install -r web/requirements.txt
python web/gateway.py          # then open http://localhost:8080
```

### Phone and laptop on the same Wi-Fi

```bash
python lan_demo.py             # starts server + gateway on 0.0.0.0, prints the link for the phone
```

The phone opens `http://<laptop-ip>:8080` and the laptop runs
`python client.py --host <laptop-ip> --username laptop`. Firewall setup and
troubleshooting are in [docs/LAN_DEMO.md](docs/LAN_DEMO.md).

Chat commands:

| Input | Action |
|---|---|
| `hello everyone` | Send to everyone |
| `/msg bob hi` | Private message to bob |
| `/users` | List online users |
| `/help` | Show commands |
| `/quit` | Leave the chat |

Run the tests and save the output:

```powershell
python -m unittest discover -s tests -v 2>&1 | Tee-Object results\test_log_automated.txt
```
(On Linux/macOS: `... 2>&1 | tee results/test_log_automated.txt`.)

## Message protocol

Every message is one JSON object followed by a newline (`\n`). TCP delivers a stream of bytes with no message boundaries, so the newline marks where each message ends. `json.dumps` escapes newlines inside text as `\n`, so a raw newline byte can only mean "end of message".

**Client → server**

| type | fields | meaning |
|---|---|---|
| `join` | `username` | Must be the first message |
| `message` | `text` | Group message |
| `private` | `to`, `text` | One-to-one message |
| `users` | – | Ask for the online list |
| `ping` | – | Keep-alive (sent every 20 s) |
| `leave` | – | Graceful exit |

**Server → client**

| type | fields | meaning |
|---|---|---|
| `join_ok` | `username`, `users`, `ts` | Join accepted |
| `message` | `from`, `text`, `ts` | Group message |
| `private` | `from`, `to`, `text`, `ts` | Private message (also echoed to the sender) |
| `system` | `event` (`join`/`leave`/`shutdown`), `username`, `reason`, `text`, `ts` | Presence and server notices |
| `user_list` | `users` | Reply to `users` |
| `pong` | `ts` | Reply to `ping` |
| `error` | `code`, `text` | e.g. `username_taken`, `no_such_user`, `rate_limited`, `bad_message`, `unknown_type` |

Example exchange:

```
C→S {"type":"join","username":"alice"}
S→C {"type":"join_ok","username":"alice","users":["alice","bob"],"ts":"2026-11-10T09:50:23+00:00"}
C→S {"type":"message","text":"hello bob"}
S→* {"type":"message","from":"alice","text":"hello bob","ts":"2026-11-10T09:50:24+00:00"}
```

### Additions for the public version

These are optional fields and message types. Clients that don't know them (like the original
terminal client) simply ignore them, so the assignment protocol above still works unchanged.

| Direction | type / field | meaning |
|---|---|---|
| C→S | `join.client` | `"web"` or `"terminal"`, shown in the people list and on the stats page |
| C→S | `message.cid`, `private.cid` | Client message id; echoed back, and the server replies with an `ack` |
| S→C | `ack` (`cid`, `mid`, `delivered_to`) | How many connected clients the message was handed to (✓✓ in the browser) |
| S→C | `message.mid` | Server id of a public message, used for reactions and replies |
| C→S | `message.reply_to` | `mid` of the message being replied to; the server attaches a short quote |
| C↔S | `typing` (`to` optional) | "Someone is typing"; throttled to one per 1.5 s, not counted as a message |
| C→S | `react` (`mid`, `emoji`) | Toggle one of 👍 ❤️ 😂 😮 🎉 👀 on a recent public message |
| S→C | `reaction` (`mid`, `emoji`, `users`, `by`) | Current list of who reacted with that emoji |
| C→S | `message.attachment` | `{kind: voice/image/gif, url, duration?, peaks?, w?, h?}`; the URL must be a `/media/…` link from the gateway or a Giphy link |
| C→S | `stats` (as the first and only message) | One-shot request for the dashboard numbers; the server answers and closes |

Files never travel through the chat server. The browser sends a voice note or picture to the web
gateway as a binary WebSocket frame. The gateway checks the real file type from its first bytes,
saves it, and returns a short link, and only that link goes into the chat message. Real chat apps
keep media on a separate store for the same reason: large files would hold up everyone else's
messages on the same connection, and the 16 KB frame limit protects the server's memory.

## How disconnections are handled

| Situation | What TCP does | How the server notices | Server log |
|---|---|---|---|
| User types `/quit` | Client sends `leave`, then FIN | `leave` message | `alice ... left` |
| Client process closed | OS sends FIN (or RST if unread data was left) | `recv()` returns `b""` or raises `ConnectionResetError` | `connection closed` / `connection reset` |
| Abort with RST (`tcp_bench.py abort`) | RST, no FIN | `ConnectionResetError` | `connection reset` |
| Wi-Fi drops / laptop sleeps | Nothing is sent | No data for 60 s (`IDLE_TIMEOUT`); TCP keepalive as a backup | `timed out` |
| Server stops or restarts | Server sends a `shutdown` notice, then closes every socket | Client `recv()` returns `b""` | `Shutting down, notifying clients` |

In every case the server removes the user, closes the socket and tells the remaining users.

## Cloud deployment (Microsoft Azure)

### Architecture

```mermaid
flowchart LR
    A["Terminal client<br/>src port: ephemeral"] -- "TCP → 102.37.218.84:5000" --> PIP
    B["Browser"] -- "HTTPS 443 → dessy-tcpchat.duckdns.org" --> PIP
    DNS["DuckDNS<br/>dessy-tcpchat.duckdns.org → 102.37.218.84"] -. "name lookup" .-> B
    ADM["Admin laptop"] -. "SSH TCP 22 (key login only)" .-> PIP
    subgraph AZ["Azure free account · resource group csc423-tcp-chat · South Africa North"]
      PIP["Public IP 102.37.218.84 (Standard)<br/>translated to the VM's private IP 10.0.0.4"] --> NSG
      subgraph VNET["Virtual network → subnet"]
        NSG["Network security group<br/>allow TCP 5000, 80, 443 from Any<br/>allow 3478 + UDP 49160-49200 (call relay)<br/>allow TCP 22 from Any (key-only SSH)<br/>DenyAllInBound (default)"] --> VM
        VM["tcp-chat-vm · Standard_B2ats_v2 · Ubuntu 24.04<br/>systemd: chat-server, chat-gateway, caddy, coturn<br/>server.py on 0.0.0.0:5000 · gateway on 127.0.0.1:8080"]
      end
    end
```

The TCP path is: client socket (laptop IP : ephemeral port) → home/mobile NAT → internet → Azure public IP (translated to the VM's private address 10.0.0.4) → network security group check → VM network interface → kernel TCP stack → `server.py` listening socket.

### Azure services used

| Service | What it does here |
|---|---|
| **Virtual Machines** (Standard_B2ats_v2, Linux) | Runs Ubuntu and the Python server. A raw TCP server needs a machine with an open port; HTTP-only services such as App Service or Azure Functions don't accept arbitrary TCP connections. |
| **Public IP address** (Standard) | The fixed address clients connect to |
| **Virtual network + subnet** | The private network the VM sits in |
| **Network security group** | Stateful firewall: allows TCP 5000 and SSH 22; everything else is blocked by `DenyAllInBound` |
| **Managed disk** (64 GiB Premium SSD, P6) | The VM's OS disk |
| **Resource group** `csc423-tcp-chat` | Holds everything above, so cleanup is one delete |
| **systemd** (on the VM) | Runs the server as a service: starts on boot, restarts on failure, logs to journald |

### How it was deployed

1. Created resource group `csc423-tcp-chat` and VM `tcp-chat-vm` in **South Africa North**: Ubuntu Server 24.04 LTS (x64), size **Standard_B2ats_v2** (B1s was not available to the free-trial subscription in the UK regions), SSH public key login with username `azureuser`, 64 GiB Premium SSD, auto-shutdown off.
2. Added an NSG inbound rule: TCP port **5000**, source Any, Allow.
3. Connected from Windows PowerShell (see "Working from Windows" for the key-file permissions fix):
   ```powershell
   ssh -i <your-key>.pem azureuser@102.37.218.84
   ```
4. On the VM, cloned the repository and installed the service:
   ```bash
   git clone https://github.com/SheisAddiee/tcp-chat.git
   cd tcp-chat && sudo bash deploy/setup_vm.sh
   ```
   `setup_vm.sh` installs Python and the network tools, creates an unprivileged `chat` user, copies the server to `/opt/tcp-chat`, and enables the `chat-server` systemd service.
5. Checked it from the VM and from the laptop:
   ```bash
   sudo systemctl status chat-server
   sudo journalctl -u chat-server -f
   ```
   ```powershell
   Test-NetConnection 102.37.218.84 -Port 5000      # TcpTestSucceeded : True
   ```

### Start, restart and stop

```bash
sudo systemctl start chat-server
sudo systemctl restart chat-server     # clients get a shutdown notice, then can reconnect
sudo systemctl stop chat-server        # SIGTERM → clients notified → sockets closed
sudo journalctl -u chat-server -n 20   # recent log
```

### Cost

| Item | List price | Paid by |
|---|---|---|
| Standard_B2ats_v2 Linux VM | about $0.0122/hour (about $8.91/month) | Free account allowance (750 hours/month of B2ats v2 Linux VMs) |
| 64 GiB Premium SSD (P6) | – | Free account allowance |
| Standard public IPv4 | about $0.005/hour | $200 trial credit |
| Network traffic | negligible | Free allowance / trial credit |

Expected cost: **$0 out of pocket**. The free trial subscription has a spending limit and cannot charge the card unless it is manually upgraded to pay-as-you-go. The trial credit expires on 12 December 2026, after which Azure disables the subscription.

### Cleanup (after grading)

1. Download the captures and logs.
2. Azure portal → Resource groups → `csc423-tcp-chat` → **Delete resource group**. This removes the VM, disk, public IP, NSG and virtual network together.
3. Check Cost Management a day later, and delete the SSH key file from the laptop.

## Working from Windows

The server, `tcpdump` and `tc netem` run on the Azure VM. Everything else runs on the Windows laptop.

| Where | What runs there |
|---|---|
| Windows laptop | `client.py`, `test_framing.py`, Wireshark, `tcp_bench.py rtt/abort/split` against the cloud server, the automated tests |
| Azure VM (via `ssh`) | `server.py` service, `tcpdump`, `netem.sh`, `compare_tcp_udp.py`, `tcp_bench.py sink/throughput` |

**Fix the key-file permissions once** (otherwise `ssh` refuses with "UNPROTECTED PRIVATE KEY FILE"):
```powershell
icacls .\<your-key>.pem /inheritance:r
icacls .\<your-key>.pem /grant:r "$($env:USERNAME):(R)"
```

| Linux command in the docs | On Windows PowerShell |
|---|---|
| `python3 ...` | `python ...` |
| Download captures | `scp -i <your-key>.pem "azureuser@102.37.218.84:~/tcp-chat/*.pcap" .\captures\` |
| `nc -vz <IP> 5000` | `Test-NetConnection <IP> -Port 5000` |
| `printf ... \| nc <IP> 5000` (framing demo) | `python experiments\tcp_bench.py split --host <IP> --port 5000` |
| `sudo ...` | Run inside the SSH session on the VM |

## Demo preparation

To present the live chat (browser, phone, terminal, network inspector and stats), follow the
7-minute script in [docs/DEMO.md](docs/DEMO.md). The notes below are for questions about the TCP
server itself.

**Change the listening port live** (e.g. to 6001):
```bash
sudo sed -i 's/^CHAT_PORT=.*/CHAT_PORT=6001/' /opt/tcp-chat/.env
sudo systemctl restart chat-server
sudo ss -ltnp | grep python            # confirm LISTEN on 0.0.0.0:6001
```
Then edit the NSG rule (VM → Networking → `allow-chat-5000` or the port 5000 rule → change the port to 6001). Clients connect with `--port 6001`. If the NSG isn't updated, the client times out.

**Diagnose a failed connection**, working outwards from the server:

| Check | Command | What it tells you |
|---|---|---|
| Process running? | `systemctl status chat-server` | Crashed or stopped |
| Listening where? | `sudo ss -ltnp` | Must be `0.0.0.0:5000`, not `127.0.0.1:5000` |
| Local connect? | `nc -vz 127.0.0.1 5000` (on the VM) | Rules out the app |
| OS firewall? | `sudo ufw status` | Port blocked inside the VM |
| Cloud firewall? | VM → Networking → inbound rules | Missing rule → client **times out** (SYN dropped by `DenyAllInBound`) |
| Remote connect? | `Test-NetConnection 102.37.218.84 -Port 5000` | "Refused" = reached the host, nothing listening. "Timed out" = blocked on the way |
| On the wire? | `sudo tcpdump -ni any tcp port 5000` | SYN with no SYN-ACK = app not listening; no SYN = blocked before the VM |

**Show framing live:** `python experiments\tcp_bench.py split --host 102.37.218.84 --port 5000` sends a join message in two halves with a 2-second gap. The server only answers once the newline arrives, then rejects a malformed line without crashing.

## Security

| Area | What was done |
|---|---|
| Open ports | TCP 5000 (chat), 80/443 (browser chat via Caddy) and SSH 22 are open; all other inbound traffic is blocked by the NSG. The gateway itself listens only on 127.0.0.1. SSH is open to any address because the laptop's public IP kept changing on the mobile network (102.91.78.106, later 102.91.101.251), and a single-IP rule would have locked us out. |
| Login | SSH key authentication only; no password login |
| Secrets | No passwords, keys or tokens in the code or this repository. Settings come from environment variables (`.env`, git-ignored; `.env.example` holds only non-secret defaults). The SSH key is kept outside the project folder, and `*.pem` / `*.key` are git-ignored. |
| Process isolation | The server runs as an unprivileged `chat` user with systemd hardening (`ProtectSystem=strict`, `NoNewPrivileges`) |
| Input handling | Size limits, JSON validation, username rules, rate limiting, 10-second join timeout, maximum client count |
| Logging | Connections, joins, rejections, malformed input and disconnect reasons, with client IP:port (journald). Message text is not logged |
| Browser path | HTTPS with a Let's Encrypt certificate (Caddy). The WebSocket only accepts pages from this domain (origin check). Content-Security-Policy blocks outside scripts; messages are always shown as plain text |
| Abuse limits | 20 messages per 10 s per connection, 5 connections per IP address, a blocklist (`CHAT_BLOCKED_IPS`), at most 100 users |
| Uploads | File type checked from the file's bytes (never the name), no SVG, 3 MB cap, 20 uploads per 10 minutes per IP, random file names, deleted after 7 days |
| API keys | The Giphy key, TURN secret and DuckDNS token live only on the VM (`/opt/tcp-chat/.env`, `/etc/duckdns.env`), never in this repository |
| Calls | Encrypted end to end by WebRTC (DTLS-SRTP). TURN needs a password that expires after 12 h; coturn refuses to relay into private networks, caps sessions and bandwidth, and only relays UDP |

**The terminal connection on port 5000 is not encrypted.** This was deliberate for the assignment: it's about observing TCP, and with TLS the captures would show only encrypted records. The browser chat added later does use TLS (HTTPS), ending at Caddy on the VM. To encrypt the terminal client too, both ends would wrap their sockets with Python's `ssl` module, using the same certificate.

## Limitations and future work

- The terminal client's TCP connection is not encrypted (the browser path is)
- SSH is reachable from any address; a fixed admin IP would be safer
- No accounts or passwords (usernames only), so anyone can use any free name
- History is only the last 50 public messages, in memory; a restart clears it
- Ticks show the server handed a message to other connections, not that someone read it
- Moderation is basic: block an IP address or delete a media file by hand
- Calls are one-to-one and browser-only; a group call would need a media server (SFU)
- Single server, no load balancer or failover
- One reader and one writer thread per client suits a class-sized chat; thousands of users would need `asyncio`/`selectors`
- Future work: accounts, saved history in a database, read receipts, encrypted terminal connections, and rooms besides `#general`
