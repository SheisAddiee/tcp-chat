# Publishing the chat

This takes the CSC 423 chat from "a server on port 5000" to a public chat room:

- **Browser chat** at `https://<you>.duckdns.org`, with HTTPS, working on phones and laptops
- **Terminal client** for anyone who wants it: a Windows `.exe` on GitHub Releases, or `python client.py`
- Both kinds of users are in the **same room**, because the browser side is just another TCP client of `server.py`

```
                    HTTPS / WSS (443)                       TCP (loopback)
 browser ───────────────────────────► Caddy ──► web/gateway.py ─────────────► server.py :5000
                                     (TLS,      (one TCP connection              ▲
                                    certificate)  per browser tab)               │
 tcp-chat.exe / client.py ───────────────────────────────────────────────────────┘
                    plain TCP (5000)
```

Everything runs on the Azure VM you already have (`azureuser@102.37.218.84`, Ubuntu).
Total cost: ₦0 while the VM stays within Azure's free allowance (see [Keeping it free](#7-keeping-it-free-and-online)).

---

## 0. Before you change anything: freeze the graded version

If the lecturer may still look at the repository, mark the submitted state first so it can
always be found:

```powershell
git tag csc423-submission
git push origin csc423-submission
```

Anyone can then view exactly what was submitted at
`https://github.com/SheisAddiee/tcp-chat/tree/csc423-submission`.

## 1. Get a free subdomain (DuckDNS)

1. Go to <https://www.duckdns.org> and sign in (GitHub or Google is easiest).
2. Type a name in the **sub domain** box, e.g. `tcpchat-ade`, and click **add domain**.
3. In the **current ip** field next to it, enter `102.37.218.84` and click **update ip**.
4. Copy the **token** shown at the top of the page. Keep it private: it's a password for your
   subdomain. Never put it in GitHub.

Check it from PowerShell (it can take a minute):

```powershell
nslookup tcpchat-ade.duckdns.org
```

It should answer with `102.37.218.84`.

## 2. Open ports 80 and 443 in Azure

Caddy needs port 80 to prove to Let's Encrypt that you own the domain, and port 443 for HTTPS.

1. Azure portal → **Virtual machines** → your VM → **Networking** (or **Network settings**).
2. **Create port rule** → **Inbound port rule**.
3. Fill in:
   - Destination port ranges: `80,443`
   - Protocol: **TCP**
   - Action: **Allow**
   - Priority: `310` (any number not already used)
   - Name: `Allow-HTTP-HTTPS`
4. **Add**. Port 5000 stays open as it is now for the terminal client.

## 3. Push the new code to GitHub

From your project folder on Windows:

```powershell
git add .
git commit -m "Publish: browser chat, web gateway, HTTPS deploy, Windows release"
git push
```

The **tests** workflow runs automatically. Check the **Actions** tab on GitHub; it should go green.

## 4. Deploy on the VM

```powershell
ssh azureuser@102.37.218.84
```

Then on the VM:

```bash
cd ~/tcp-chat        # wherever you cloned it; use: git clone https://github.com/SheisAddiee/tcp-chat.git  if it isn't there
git pull
sudo DUCKDNS_TOKEN=paste-your-token bash deploy/publish_web.sh tcpchat-ade.duckdns.org
```

The script:

- installs Caddy and a Python environment for the gateway
- copies the app to `/opt/tcp-chat`
- starts three services: `chat-server`, `chat-gateway` and `caddy`
- gets an HTTPS certificate
- with `DUCKDNS_TOKEN` set, keeps DuckDNS pointed at the VM every 5 minutes (the token goes
  into `/etc/duckdns.env`, readable only by root)

It finishes by printing `https://tcpchat-ade.duckdns.org is live`. If it doesn't, see
[Troubleshooting](#9-troubleshooting).

To deploy later changes, run the same `git pull` and `publish_web.sh` lines again. Leaving out
`DUCKDNS_TOKEN` on later runs is fine: the updater is already set up.

## 5. Try it

- Open `https://tcpchat-ade.duckdns.org` on your laptop **and** on your phone using mobile data
  (that proves it works from outside your Wi-Fi).
- Join with two different names and chat between them. Tap a name in the people list to send a
  private message.
- On the laptop, also run the terminal client. You should see each other's messages:

  ```powershell
  python client.py --host tcpchat-ade.duckdns.org --username nas_terminal
  ```

## 6. Release the Windows client

1. GitHub → your repo → **Settings** → **Secrets and variables** → **Actions** → **Variables** tab
   → **New repository variable**:
   - Name: `CHAT_PUBLIC_HOST`
   - Value: `tcpchat-ade.duckdns.org`

   (This is a variable, not a secret: it's just your public address.)
2. Tag a version and push it:

   ```powershell
   git tag v1.0.0
   git push origin v1.0.0
   ```

3. The **release** workflow builds `tcp-chat.exe` on a Windows machine, checks that it runs, and
   publishes a release with the `.exe` and a zip of the Python client. It takes about 3 minutes.
   Look under **Releases** on the repo page.

The "Download for Windows" link on the chat page already points to
`https://github.com/SheisAddiee/tcp-chat/releases/latest`.

People who double-click the `.exe` get asked for the server (Enter accepts your DuckDNS name) and
a username. Windows SmartScreen will warn that the app is unrecognised because it isn't
code-signed. They click **More info → Run anyway**. Signing certificates cost money, so this is
normal for student projects.

For the next release, bump the number: `v1.0.1`, `v1.1.0`, and so on.

## 6b. Voice notes, images and GIFs

These work as soon as you deploy, with no extra setup:

- **Voice notes:** tap the mic, speak, tap send (up to 2 minutes). Browsers only allow the
  microphone on HTTPS pages, so this works on your DuckDNS address but not on a plain `http://` IP.
- **Images and GIFs:** use the picture button, paste an image, or drag one onto the chat. Big
  photos are shrunk in the browser to 1600 px before upload.
- Files go to `/opt/tcp-chat/media` and are deleted after 7 days (or sooner if the folder passes
  500 MB). These limits can be changed in `/opt/tcp-chat/.env`.

**Optional GIF search.** Google shut down the Tenor GIF API on 30 June 2026, so the search box uses
Giphy, which needs a free API key:

1. Sign up at <https://developers.giphy.com>, create an app, and copy its API key.
2. On the VM: `sudo nano /opt/tcp-chat/.env` and add the line `GIPHY_API_KEY=your-key`.
3. `sudo systemctl restart chat-gateway`. A **GIF** button appears in the chat.

The key stays on the server. Browsers ask the gateway, and the gateway asks Giphy, so the key is
never sent to anyone's browser and never goes into GitHub.

**Removing a file someone posted:** each picture's address ends in its file name, e.g.
`/media/3f2a….png`. Run `sudo rm /opt/tcp-chat/media/3f2a….png` and it shows as "expired" for
everyone. To turn picture uploads off completely, set `WEB_UPLOADS=voice` in `.env` and restart
`chat-gateway`.

## 6c. Voice and video calls

Calls work browser to browser. The set-up messages (ring, accept, connection details) go through
the TCP chat server. The audio and video go over **UDP** (WebRTC): directly between the two
browsers when their networks allow it, otherwise through a relay (TURN) on the VM.

`publish_web.sh` installs and configures the relay (coturn) by itself. It creates a random secret
in `/opt/tcp-chat/.env`, and the gateway uses it to give each browser a password that expires
after 12 hours. You only need to open its ports in Azure, in one more inbound rule:

1. Azure portal → your VM → **Networking** → **Create port rule** → **Inbound port rule**.
2. Fill in:
   - Destination port ranges: `3478,49160-49200`
   - Protocol: **Any** (3478 is used over both UDP and TCP; 49160–49200 are UDP)
   - Action: **Allow**
   - Priority: `320`
   - Name: `Allow-TURN-calls`
3. **Add**, then run `sudo systemctl status coturn` on the VM. It should say `active (running)`.

Test it: open the chat on your laptop (Wi-Fi) and phone (mobile data), and tap the phone icon next
to the other name. During the call, the inspector's **Call over UDP** box shows whether it's going
**direct** or **via relay**. On mobile data it will often be the relay.

If calls ring but never connect ("no UDP path"), the relay ports are almost always the problem:
check the NSG rule above, then `sudo journalctl -u coturn -n 30`.

Data use: a voice call is about 50 kbit/s each way, and video about 0.5–1.5 Mbit/s. Only relayed
calls use the VM's bandwidth, and Azure's free allowance covers a class demo easily.

## 7. Keeping it free and online

- **Upgrade the Azure account to pay-as-you-go before the 30-day trial ends.** Microsoft's terms say
  you have to move to pay-as-you-go within 30 days, or once the $200 credit runs out, to keep
  getting the free services. If you don't, the VM is disabled and the site goes down. After
  upgrading, the free monthly amounts (including 750 hours of B2ats v2) still apply for 12 months
  from sign-up, and you're only charged for usage above them.
- **Set a budget alert** (Cost Management → Budgets → e.g. $2/month with an email alert) so any
  charge is noticed at once. Check **Cost analysis** after the first few days.
- **One VM only.** 750 free hours is enough for one VM running all month; a second VM would be billed.
- If the VM reboots, all services start again on their own (they're enabled in systemd).
- To take the site down, stop the VM in the portal, or run `sudo systemctl stop caddy chat-gateway chat-server`.

## 8. Running it day to day

| Task | Command (on the VM) |
|---|---|
| Live logs | `sudo journalctl -u chat-server -u chat-gateway -f` |
| HTTPS / Caddy logs | `sudo journalctl -u caddy -n 50` |
| Who's online right now | open the site, or use `/users` in the terminal client |
| Restart everything | `sudo systemctl restart chat-server chat-gateway` |
| Block an abusive IP | `sudo nano /opt/tcp-chat/.env` → `CHAT_BLOCKED_IPS=1.2.3.4,5.6.7.8` → restart both services |
| Health check | `curl https://tcpchat-ade.duckdns.org/healthz` → `ok` |
| Live numbers | open `https://tcpchat-ade.duckdns.org/stats` |
| Media folder size | `du -sh /opt/tcp-chat/media` |
| Call relay status | `sudo systemctl status coturn` · logs: `sudo journalctl -u coturn -n 30` |
| Deploy an update | `cd ~/tcp-chat && git pull && sudo bash deploy/publish_web.sh tcpchat-ade.duckdns.org` |

Restarting `chat-server` clears the in-memory history and disconnects everyone. Browser users are
reconnected automatically within a few seconds; terminal users have to run the client again.

**Built-in protections:**

- usernames are limited to 2–20 letters, digits or `_`
- each connection gets 20 messages per 10 seconds, of up to 2,000 characters
- at most 100 users at once
- up to 5 connections per IP address, for both the terminal port and the browser
- the WebSocket only accepts pages served from your own domain
- messages are always shown as plain text, so nobody can inject HTML or scripts

## 9. Troubleshooting

| Symptom | Likely cause | Fix |
|---|---|---|
| Script says "Not reachable yet" | DNS not pointing at the VM, or 80/443 closed | Check step 1 (`nslookup`) and step 2, then run the script again |
| Browser shows a certificate warning | Caddy couldn't get the certificate | `sudo journalctl -u caddy -n 50`; usually port 80 is blocked |
| Page loads but says "Chat server is offline" | `chat-server` stopped | `sudo systemctl status chat-server`, then `restart` |
| "Couldn't connect to the chat server" when joining | Gateway down | `sudo systemctl status chat-gateway` |
| Terminal client: connection refused / timed out | Port 5000 closed in the NSG, or wrong host | Check the NSG rule for 5000; use the DuckDNS name or the IP |
| "Too many connections from your address" | 5+ tabs/clients from one network (e.g. a whole class on one Wi-Fi) | Raise `CHAT_MAX_PER_IP` and `WEB_MAX_PER_IP` in `/opt/tcp-chat/.env`, then restart both services |
| Phone on the same Wi-Fi works, mobile data doesn't | Usually DNS caching | Wait a few minutes, or test with the IP first |

## 10. What's public, and privacy

- Anyone with the link can join and read the public room. There are no accounts, so anyone can
  use any name that's free at that moment.
- Public messages live only in RAM (the last 50), so a restart wipes them. Private messages are
  never stored; they just pass through.
- Voice notes and pictures are files on the VM for up to 7 days, and anyone with the link can
  open them. That includes ones sent in private messages. The join page says so.
- Calls are never recorded or stored. They're encrypted end to end by WebRTC (DTLS-SRTP), even
  through the relay. In a direct call, each browser learns the other's public IP address, which is
  how all peer-to-peer calling works.
- Browser traffic is encrypted (HTTPS/WSS). **Terminal client traffic on port 5000 is not**,
  because it's the plain-TCP protocol from the assignment. The chat page and the release notes say so.
- Server logs (journald) contain usernames and IP addresses for connection events, which is
  normal for troubleshooting and blocking abuse. Message text is not logged.
- SSH (port 22) is open to the internet with key-only login. For extra safety, change that NSG
  rule's source to "My IP".

## What changed in the code for publishing

| File | Change |
|---|---|
| `server.py` | Recent-history buffer sent on join (`CHAT_HISTORY_SIZE`), per-IP connection cap (`CHAT_MAX_PER_IP`, loopback exempt), IP block list (`CHAT_BLOCKED_IPS`). Protocol is unchanged apart from the extra `history` field in `join_ok`, which older clients ignore. |
| `client.py` | Shows history on join; release build has the public server baked in, asks for server and username when double-clicked, and pauses before closing so errors can be read. |
| `web/gateway.py` | New. WebSocket ↔ TCP bridge, static file server, `/healthz`, `/stats.json`, media uploads (type checked from the file's bytes, 3 MB cap, 20 per 10 min per IP), byte-range serving so audio plays on iPhones, optional Giphy search, origin check, per-IP limit. |
| `web/static/` | New. The browser chat and the `/stats` dashboard (HTML/CSS/JS, no external libraries or fonts). |
| `deploy/publish_web.sh`, `Caddyfile.template`, `chat-gateway.service`, `duckdns-update.*` | New. One-command HTTPS deployment. |
| `.github/workflows/` | New. Tests on every push; Windows `.exe` release on every `v*` tag. |
| `tests/test_chat.py`, `tests/test_gateway.py` | 18 new server tests and 16 gateway tests (59 in total). |
| Calls | `call` messages (invite, accept, offer, answer, ice, end…) relayed one-to-one by `server.py`; WebRTC in the browser; STUN/TURN via coturn (`deploy/turnserver.conf.template`); short-lived TURN passwords from the gateway. |
| Protocol additions | Typing, delivery acks, reactions, replies, attachment links, call signalling and a stats request. All optional, so the original terminal client still works. See the README's protocol section. |
