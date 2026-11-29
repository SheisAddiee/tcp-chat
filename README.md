# TCP Chat (CSC 423)

A multi-user, real-time chat application built directly on TCP sockets in Python, deployed on a Microsoft Azure virtual machine. It uses only the standard library: no frameworks and no `pip install` for the chat itself.

Repository: https://github.com/SheisAddiee/tcp-chat

- Group chat and private (one-to-one) messages
- Unique usernames (case-insensitive)
- Newline-delimited JSON protocol with proper framing over the TCP byte stream
- Detects graceful leaves, crashed clients, idle/dead connections and server shutdown
- Per-client outbound queues, so one slow client cannot hold up the others
- Input validation, message size limits, rate limiting and a server-side connection/error log
- 54 automated tests over real sockets (the 25 from the assignment, plus 29 for the public version)
- Public version: a browser chat over HTTPS that shares one room with the terminal clients, with voice notes, images and GIFs, reactions, replies, typing indicators, delivery ticks, a live network inspector and a `/stats` dashboard; plus a Windows `.exe` release ([docs/PUBLISHING.md](docs/PUBLISHING.md), demo script in [docs/DEMO.md](docs/DEMO.md))
- Tools for the four TCP experiments and a separate TCP vs UDP comparison ([docs/EXPERIMENTS.md](docs/EXPERIMENTS.md))

The full write-up, with all measurements, packet captures and analysis, is in the lab report (CSC 423 Laboratory Technical Report).

## Live server

| | |
|---|---|
| Address | `102.37.218.84` |
| Port / protocol | `5000` / TCP |
| Connect | `python client.py --host 102.37.218.84 --port 5000 --username <name>` |
| Cloud | Microsoft Azure, South Africa North (Johannesburg) |
| VM | `tcp-chat-vm`, Standard_B2ats_v2 (2 vCPU, 1 GiB RAM), Ubuntu Server 24.04 LTS |
| Browser chat | `https://dessy-tcpchat.duckdns.org` (same room, over HTTPS) |
| Windows client | [Latest release](https://github.com/SheisAddiee/tcp-chat/releases/latest) |

Port 5000 is the raw TCP service from the assignment; use the client program for it. The browser
chat goes through a small WebSocket gateway that opens a normal TCP connection to the same server
for each browser tab, so browser and terminal users see each other. How it's set up is in
[docs/PUBLISHING.md](docs/PUBLISHING.md).

The version submitted for CSC 423 is tagged `csc423-submission`.

## Project layout

| File | Purpose |
|---|---|
| `protocol.py` | Message encoding and framing (shared by server, client and tests) |
| `server.py` | Multi-client TCP server |
| `client.py` | Terminal chat client |
| `test_framing.py` | Framing test against the live server: three messages in one send, one message in 2-byte pieces |
| `tests/test_chat.py` | Server tests (25 from the assignment + 14 for history, limits, typing, ticks, reactions, replies, attachments and stats) |
| `tests/test_gateway.py` | 15 tests for the web gateway: bridging, uploads, media serving, stats, GIF parsing (needs `pip install -r web/requirements.txt`) |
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
| `deploy/` | systemd services, VM setup script, `publish_web.sh` (HTTPS with Caddy + DuckDNS) |
| `.github/workflows/` | Tests on every push; Windows client build on every `v*` tag |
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
    A["Client 1<br/>laptop<br/>src port: ephemeral"] -- "TCP → 102.37.218.84:5000" --> PIP
    B["Client 2<br/>src port: ephemeral"] -- "TCP → 102.37.218.84:5000" --> PIP
    ADM["Admin laptop"] -. "SSH TCP 22 (key login only)" .-> PIP
    subgraph AZ["Azure free account · resource group csc423-tcp-chat · South Africa North"]
      PIP["Public IP 102.37.218.84 (Standard)<br/>translated to the VM's private IP 10.0.0.4"] --> NSG
      subgraph VNET["Virtual network → subnet"]
        NSG["Network security group<br/>allow TCP 5000 from Any<br/>allow TCP 22 from Any (key-only SSH)<br/>DenyAllInBound (default)"] --> VM
        VM["tcp-chat-vm · Standard_B2ats_v2 · Ubuntu 24.04<br/>systemd: chat-server (user 'chat')<br/>server.py listening 0.0.0.0:5000"]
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
| Open ports | TCP 5000 (chat) and SSH 22 are open; all other inbound traffic is blocked by the NSG. SSH is open to any address because the laptop's public IP kept changing on the mobile network (102.91.78.106, later 102.91.101.251), and a single-IP rule would have locked us out. |
| Login | SSH key authentication only; no password login |
| Secrets | No passwords, keys or tokens in the code or this repository. Settings come from environment variables (`.env`, git-ignored; `.env.example` holds only non-secret defaults). The SSH key is kept outside the project folder, and `*.pem` / `*.key` are git-ignored. |
| Process isolation | The server runs as an unprivileged `chat` user with systemd hardening (`ProtectSystem=strict`, `NoNewPrivileges`) |
| Input handling | Size limits, JSON validation, username rules, rate limiting, 10-second join timeout, maximum client count |
| Logging | Connections, joins, rejections, malformed input and disconnect reasons, with client IP:port (journald) |

**TLS was not used**, so chat traffic is readable on the network. This was deliberate: the assignment is about observing TCP, and with TLS the captures would show only encrypted records. Only test messages were sent. For real use, both ends would wrap their sockets with Python's `ssl` module (TLS over TCP), with a certificate for a domain name.

## Limitations and future work

- No TLS encryption (see Security)
- SSH is reachable from any address; a fixed admin IP would be safer
- No accounts or passwords (usernames only)
- No message history; messages sent while a user is offline are not stored
- No delivery receipts: TCP confirms bytes reached the server's kernel, not that the other user read them
- Single server, no load balancer or failover
- One reader and one writer thread per client suits a class-sized chat; thousands of users would need `asyncio`/`selectors`
- Browser UI through a WebSocket gateway (WebSocket starts as an HTTP request, then upgrades the same TCP connection)
