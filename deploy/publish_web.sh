#!/usr/bin/env bash
# Publishes the chat to the internet: browser site over HTTPS + the existing
# TCP server on port 5000. Run on the Ubuntu VM from the project folder:
#
#   sudo bash deploy/publish_web.sh mychat.duckdns.org
#
# Optional: keep DuckDNS pointed at this VM automatically
#   sudo DUCKDNS_TOKEN=your-token bash deploy/publish_web.sh mychat.duckdns.org
#
# Safe to run again after every `git pull` to deploy updates.
set -euo pipefail

DOMAIN="${1:-}"
if [[ ! "$DOMAIN" =~ ^[A-Za-z0-9]([A-Za-z0-9.-]*[A-Za-z0-9])?$ ]] || [[ "$DOMAIN" != *.* ]]; then
  echo "Usage: sudo bash deploy/publish_web.sh <your-subdomain>.duckdns.org"
  exit 1
fi
if [ "$(id -u)" -ne 0 ]; then
  echo "Run with sudo."
  exit 1
fi
if [ ! -f server.py ] || [ ! -f web/gateway.py ]; then
  echo "Run this from the tcp-chat project folder (where server.py is)."
  exit 1
fi

APP_DIR=/opt/tcp-chat
step() { echo; echo "==> $*"; }

step "Installing packages (python venv, curl)"
apt-get update -y
apt-get install -y python3 python3-venv curl

step "Installing Caddy (HTTPS reverse proxy)"
if ! command -v caddy >/dev/null; then
  # Ubuntu's own package is simplest and is signed by Ubuntu.
  if ! apt-get install -y caddy; then
    echo "   Not in Ubuntu's archive; using Caddy's official repository"
    apt-get install -y debian-keyring debian-archive-keyring apt-transport-https gnupg
    curl -1sLf 'https://dl.cloudsmith.io/public/caddy/stable/gpg.key' \
      | gpg --batch --yes --dearmor -o /usr/share/keyrings/caddy-stable-archive-keyring.gpg
    curl -1sLf 'https://dl.cloudsmith.io/public/caddy/stable/debian.deb.txt' \
      > /etc/apt/sources.list.d/caddy-stable.list
    chmod o+r /usr/share/keyrings/caddy-stable-archive-keyring.gpg /etc/apt/sources.list.d/caddy-stable.list
    apt-get update -y
    apt-get install -y caddy
  fi
fi
caddy version

step "Creating service user 'chat'"
id chat >/dev/null 2>&1 || useradd --system --no-create-home --shell /usr/sbin/nologin chat

step "Copying the app to $APP_DIR"
mkdir -p "$APP_DIR/web/static" "$APP_DIR/deploy"
cp protocol.py server.py client.py "$APP_DIR"/
cp web/gateway.py web/requirements.txt "$APP_DIR/web/"
cp web/static/* "$APP_DIR/web/static/"
cp deploy/duckdns-update.sh "$APP_DIR/deploy/"
chmod 755 "$APP_DIR/deploy/duckdns-update.sh"
[ -f "$APP_DIR/.env" ] || cp .env.example "$APP_DIR/.env"
mkdir -p "$APP_DIR/media"

# Only allow the chat page on our own domain to open the WebSocket.
if grep -q '^WEB_ALLOWED_ORIGINS=' "$APP_DIR/.env"; then
  sed -i "s|^WEB_ALLOWED_ORIGINS=.*|WEB_ALLOWED_ORIGINS=https://$DOMAIN|" "$APP_DIR/.env"
else
  echo "WEB_ALLOWED_ORIGINS=https://$DOMAIN" >> "$APP_DIR/.env"
fi

step "Setting up calls: coturn STUN/TURN relay on port 3478"
apt-get install -y coturn openssl
if ! grep -q '^TURN_SECRET=..*' "$APP_DIR/.env"; then
  sed -i '/^TURN_SECRET=/d' "$APP_DIR/.env"
  echo "TURN_SECRET=$(openssl rand -hex 32)" >> "$APP_DIR/.env"
fi
if grep -q '^TURN_HOST=' "$APP_DIR/.env"; then
  sed -i "s|^TURN_HOST=.*|TURN_HOST=$DOMAIN|" "$APP_DIR/.env"
else
  echo "TURN_HOST=$DOMAIN" >> "$APP_DIR/.env"
fi
TURN_SECRET=$(grep '^TURN_SECRET=' "$APP_DIR/.env" | cut -d= -f2-)
PUBLIC_IP=$(getent ahostsv4 "$DOMAIN" | awk 'NR==1{print $1}')
[ -n "$PUBLIC_IP" ] || PUBLIC_IP=$(curl -4 -fsS --max-time 5 https://ifconfig.me || true)
PRIVATE_IP=$(hostname -I | awk '{print $1}')
echo "   public IP $PUBLIC_IP, private IP $PRIVATE_IP"
sed -e "s|__PUBLIC_IP__|$PUBLIC_IP|" -e "s|__PRIVATE_IP__|$PRIVATE_IP|g" \
    -e "s|__DOMAIN__|$DOMAIN|" -e "s|__SECRET__|$TURN_SECRET|" \
    deploy/turnserver.conf.template > /etc/turnserver.conf
chown root:turnserver /etc/turnserver.conf 2>/dev/null || true
chmod 640 /etc/turnserver.conf
[ -f /etc/default/coturn ] && sed -i 's/^#\?TURNSERVER_ENABLED=.*/TURNSERVER_ENABLED=1/' /etc/default/coturn
systemctl enable coturn
systemctl restart coturn

step "Python environment for the gateway"
[ -x "$APP_DIR/venv/bin/python" ] || python3 -m venv "$APP_DIR/venv"
"$APP_DIR/venv/bin/pip" install --quiet --upgrade pip
"$APP_DIR/venv/bin/pip" install --quiet -r "$APP_DIR/web/requirements.txt"
chown -R chat:chat "$APP_DIR"
chmod 600 "$APP_DIR/.env"

step "Installing services"
cp deploy/chat-server.service deploy/chat-gateway.service /etc/systemd/system/
systemctl daemon-reload
systemctl enable chat-server chat-gateway
systemctl restart chat-server
sleep 1
systemctl restart chat-gateway

if [ -n "${DUCKDNS_TOKEN:-}" ]; then
  step "Setting up the DuckDNS updater"
  SUB="${DOMAIN%%.duckdns.org}"
  umask 077
  printf 'DUCKDNS_DOMAIN=%s\nDUCKDNS_TOKEN=%s\n' "$SUB" "$DUCKDNS_TOKEN" > /etc/duckdns.env
  cp deploy/duckdns-update.service deploy/duckdns-update.timer /etc/systemd/system/
  systemctl daemon-reload
  systemctl enable --now duckdns-update.timer
  systemctl start duckdns-update.service && echo "   DuckDNS now points to this VM"
fi

step "Configuring Caddy for https://$DOMAIN"
sed "s|__DOMAIN__|$DOMAIN|" deploy/Caddyfile.template > /etc/caddy/Caddyfile
caddy validate --config /etc/caddy/Caddyfile --adapter caddyfile
systemctl enable caddy
systemctl reload caddy 2>/dev/null || systemctl restart caddy

if command -v ufw >/dev/null && ufw status | grep -q "Status: active"; then
  step "Opening ports in ufw"
  ufw allow 80/tcp
  ufw allow 443/tcp
  ufw allow 5000/tcp
  ufw allow 3478
  ufw allow 49160:49200/udp
fi

step "Checking"
sleep 2
systemctl --no-pager --lines=0 status chat-server chat-gateway caddy coturn | grep -E "●|Active:"
curl -fsS http://127.0.0.1:8080/healthz >/dev/null && echo "   Gateway OK"
echo "   Waiting for the HTTPS certificate (can take up to a minute)..."
for i in $(seq 1 12); do
  if curl -fsS --max-time 5 "https://$DOMAIN/healthz" >/dev/null 2>&1; then
    echo "   https://$DOMAIN is live"
    break
  fi
  sleep 5
  if [ "$i" -eq 12 ]; then
    echo "   Not reachable yet. Check that:"
    echo "     - $DOMAIN points to this VM's public IP (duckdns.org dashboard)"
    echo "     - Azure network security group allows inbound TCP 80 and 443"
    echo "     - logs: sudo journalctl -u caddy -n 50"
  fi
done

echo
echo "Done."
echo "  Browser chat : https://$DOMAIN"
echo "  Terminal     : python client.py --host $DOMAIN --port 5000"
echo "  Logs         : sudo journalctl -u chat-server -u chat-gateway -f"
echo
echo "For calls, the Azure network security group must also allow:"
echo "  UDP 3478, TCP 3478 and UDP 49160-49200 (see docs/PUBLISHING.md, step 6c)"
