"""
Classroom demo: chat between this laptop and a phone on the same Wi-Fi.

    python lan_demo.py

What it does:
  1. starts the TCP chat server (server.py) on 0.0.0.0:5000
  2. starts the web gateway (web/gateway.py --lan) on 0.0.0.0:8080
  3. finds this laptop's Wi-Fi IP address and checks both ports answer on it
  4. on Windows, checks the firewall lets other devices in
  5. prints the address to open on the phone (and a QR code if the
     'qrcode' package is installed: pip install qrcode)

Ctrl+C stops both programs.

"0.0.0.0" means "listen on every network adapter". 127.0.0.1 would only
accept connections from this laptop itself, which is why a phone could not
connect before.
"""

from __future__ import annotations

import argparse
import os
import signal
import socket
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))
from server import lan_addresses  # noqa: E402

FIREWALL_RULE = "TCP Chat LAN demo"


def port_free(port: int) -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        # Same options server.py uses, so the answer matches what it will see.
        if sys.platform == "win32":
            s.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        else:
            s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            s.bind(("0.0.0.0", port))
            return True
        except OSError:
            return False


def wait_for_port(host: str, port: int, seconds: float = 10) -> bool:
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        try:
            with socket.create_connection((host, port), timeout=1):
                return True
        except OSError:
            time.sleep(0.2)
    return False


def http_ok(url: str) -> bool:
    try:
        with urllib.request.urlopen(url, timeout=3) as resp:
            return resp.status == 200
    except OSError:
        return False


def windows_firewall_ok(ports: tuple) -> bool | None:
    """True if our allow rule exists, False if not, None if we can't tell."""
    if sys.platform != "win32":
        return None
    try:
        out = subprocess.run(["netsh", "advfirewall", "firewall", "show", "rule", f"name={FIREWALL_RULE}"],
                             capture_output=True, text=True, timeout=10).stdout
    except (OSError, subprocess.SubprocessError):
        return None
    return all(str(p) in out for p in ports)


def add_firewall_rule(ports: tuple) -> bool:
    cmd = ["netsh", "advfirewall", "firewall", "add", "rule", f"name={FIREWALL_RULE}",
           "dir=in", "action=allow", "protocol=TCP",
           f"localport={','.join(str(p) for p in ports)}", "profile=any"]
    try:
        result = subprocess.run(cmd, capture_output=True, text=True, timeout=15)
    except (OSError, subprocess.SubprocessError):
        return False
    return result.returncode == 0


def print_qr(url: str) -> None:
    try:
        import qrcode  # type: ignore
    except ImportError:
        print("  (For a scannable QR code here: pip install qrcode)")
        return
    qr = qrcode.QRCode(border=1)
    qr.add_data(url)
    qr.make(fit=True)
    try:
        qr.print_ascii(invert=True)
    except UnicodeEncodeError:            # old Windows console code page
        print("  (QR code can't be drawn in this window; type the link instead)")


def main() -> int:
    parser = argparse.ArgumentParser(description="Run the chat for phones on the same Wi-Fi")
    parser.add_argument("--chat-port", type=int, default=5000)
    parser.add_argument("--web-port", type=int, default=8080)
    parser.add_argument("--firewall", action="store_true",
                        help="Windows: add the inbound firewall rule (run the terminal as Administrator)")
    args = parser.parse_args()
    ports = (args.chat_port, args.web_port)

    import importlib.util
    if importlib.util.find_spec("websockets") is None:
        print("The web gateway needs the 'websockets' package. Run:\n"
              f"  {Path(sys.executable).name} -m pip install -r web/requirements.txt")
        return 1

    if args.firewall:
        if add_firewall_rule(ports):
            print(f"Firewall rule '{FIREWALL_RULE}' added for TCP {ports[0]} and {ports[1]}.")
        else:
            print("Could not add the firewall rule. Open the terminal with 'Run as administrator' and try again.")
            return 1

    for port in ports:
        if not port_free(port):
            print(f"Port {port} is already in use. Another copy of the chat is probably running;\n"
                  "close that window (or Ctrl+C it) and run this again.")
            return 1

    ips = lan_addresses()
    if not ips:
        print("This computer has no network address. Connect it to Wi-Fi first.")
        return 1

    def on_term(_signum, _frame):
        raise KeyboardInterrupt           # same clean shutdown as Ctrl+C
    signal.signal(signal.SIGTERM, on_term)
    if hasattr(signal, "SIGBREAK"):       # Windows: console window closed / Ctrl+Break
        signal.signal(signal.SIGBREAK, on_term)

    env = dict(os.environ, PYTHONUNBUFFERED="1")
    py = sys.executable
    procs = [
        subprocess.Popen([py, str(ROOT / "server.py"), "--host", "0.0.0.0", "--port", str(args.chat_port)],
                         cwd=ROOT, env=env),
        subprocess.Popen([py, str(ROOT / "web" / "gateway.py"), "--lan", "--port", str(args.web_port),
                          "--chat-port", str(args.chat_port)], cwd=ROOT, env=env),
    ]
    try:
        if not (wait_for_port("127.0.0.1", args.chat_port) and wait_for_port("127.0.0.1", args.web_port)):
            print("The server or gateway did not start. Read the error above.")
            return 1

        ip = ips[0]
        url = f"http://{ip}:{args.web_port}"
        tcp_ok = wait_for_port(ip, args.chat_port, 3)
        web_ok = http_ok(f"{url}/healthz")
        fw = windows_firewall_ok(ports)

        line = "=" * 64
        print(f"\n{line}")
        print("  CHAT IS RUNNING ON THIS LAPTOP")
        print(line)
        print(f"  Laptop Wi-Fi IP : {ip}" + (f"   (other adapters: {', '.join(ips[1:])})" if ips[1:] else ""))
        print(f"  TCP chat server : {ip}:{args.chat_port}   {'OK' if tcp_ok else 'NOT REACHABLE'}")
        print(f"  Web gateway     : {url}   {'OK' if web_ok else 'NOT REACHABLE'}")
        print()
        print("  On the PHONE (same Wi-Fi), open in Chrome/Safari:")
        print(f"      {url}")
        print_qr(url)
        print()
        print("  On the LAPTOP, terminal client (new window):")
        print(f"      python client.py --host {ip} --username laptop")
        print("  or open the same link in the laptop's browser.")
        if fw is False:
            print()
            print("  !! Windows Firewall may block the phone. Fix once (Administrator terminal):")
            print("     python lan_demo.py --firewall")
            print("     or allow Python on 'Private' AND 'Public' networks when Windows asks.")
        print(line)
        print("  Server and gateway logs appear below. Ctrl+C stops everything.\n")

        while all(p.poll() is None for p in procs):
            time.sleep(0.5)
        print("One of the programs stopped; shutting down the other.")
        return 1
    except KeyboardInterrupt:
        print("\nStopping...")
        return 0
    finally:
        for p in procs:
            if p.poll() is None:
                p.terminate()
        for p in procs:
            try:
                p.wait(timeout=5)
            except subprocess.TimeoutExpired:
                p.kill()


if __name__ == "__main__":
    sys.exit(main())
