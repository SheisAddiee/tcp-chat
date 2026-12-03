#!/usr/bin/env bash
# Deploys a new version of the code to an ALREADY PUBLISHED server, and rolls
# back to the previous version if the new one doesn't come up healthy.
#
# The CI/CD pipeline (.github/workflows/pipeline.yml) runs this on the VM after
# the tests pass. You can also run it by hand from the project folder:
#
#   sudo bash deploy/update.sh            # version label = current git commit
#   sudo bash deploy/update.sh abc1234    # explicit version label
#
# First-time setup (Caddy, DuckDNS, coturn, the 'chat' user, .env) is done by
# deploy/publish_web.sh. This script only swaps the code and restarts.
set -euo pipefail

APP_DIR=/opt/tcp-chat
BACKUP="$APP_DIR/.previous"
VERSION="${1:-$(git rev-parse --short HEAD 2>/dev/null || echo manual)}"
# Files the running app needs. Keep in step with publish_web.sh.
CODE_FILES=(protocol.py server.py client.py web/gateway.py web/requirements.txt deploy/duckdns-update.sh VERSION)

step() { echo; echo "==> $*"; }

if [ "$(id -u)" -ne 0 ]; then echo "Run with sudo."; exit 1; fi
if [ ! -f server.py ] || [ ! -f web/gateway.py ]; then
  echo "Run this from the tcp-chat project folder (where server.py is)."; exit 1
fi
if [ ! -d "$APP_DIR/venv" ] || [ ! -f "$APP_DIR/.env" ]; then
  echo "$APP_DIR is not set up yet. Run deploy/publish_web.sh <domain> once first."; exit 1
fi
if [[ ! "$VERSION" =~ ^[A-Za-z0-9._-]{1,40}$ ]]; then
  echo "Bad version label: $VERSION"; exit 1
fi

healthy() {
  # Both services running, the gateway can reach the chat server over TCP
  # (/healthz makes a real request to port 5000), and the gateway answering is
  # the one we just installed (not an old process still holding the port).
  local want="$1"
  for _ in $(seq 1 20); do
    if systemctl is-active --quiet chat-server && systemctl is-active --quiet chat-gateway \
       && curl -fsS --max-time 3 http://127.0.0.1:8080/healthz >/dev/null 2>&1 \
       && { [ -z "$want" ] || curl -fsS --max-time 3 http://127.0.0.1:8080/version.json 2>/dev/null | grep -q "\"$want\""; }; then
      return 0
    fi
    sleep 1
  done
  return 1
}

step "Saving the current version for rollback"
rm -rf "$BACKUP"
mkdir -p "$BACKUP/web/static" "$BACKUP/deploy"
for f in "${CODE_FILES[@]}"; do
  [ -f "$APP_DIR/$f" ] && cp -p "$APP_DIR/$f" "$BACKUP/$f"
done
cp -p "$APP_DIR"/web/static/* "$BACKUP/web/static/" 2>/dev/null || true
echo "   previous version: $(cat "$APP_DIR/VERSION" 2>/dev/null || echo unknown)"

step "Installing version $VERSION"
mkdir -p "$APP_DIR/web/static" "$APP_DIR/deploy"
cp protocol.py server.py client.py "$APP_DIR"/
cp web/gateway.py web/requirements.txt "$APP_DIR/web/"
rm -f "$APP_DIR"/web/static/*                 # drop files deleted from the repo
cp web/static/* "$APP_DIR/web/static/"
cp deploy/duckdns-update.sh "$APP_DIR/deploy/"
chmod 755 "$APP_DIR/deploy/duckdns-update.sh"
echo "$VERSION" > "$APP_DIR/VERSION"
install -m 644 deploy/chat-server.service deploy/chat-gateway.service /etc/systemd/system/
systemctl daemon-reload

step "Updating Python packages"
"$APP_DIR/venv/bin/pip" install --quiet -r "$APP_DIR/web/requirements.txt"
chown -R chat:chat "$APP_DIR"
chmod 600 "$APP_DIR/.env"

step "Restarting the chat server and web gateway"
systemctl restart chat-server
systemctl restart chat-gateway

step "Health check"
if healthy "$VERSION"; then
  echo "   OK: version $VERSION is live"
  exit 0
fi

echo "   FAILED: version $VERSION did not come up. Recent logs:"
journalctl -u chat-server -u chat-gateway -n 30 --no-pager || true

step "Rolling back to the previous version"
for f in "${CODE_FILES[@]}"; do
  if [ -f "$BACKUP/$f" ]; then cp -p "$BACKUP/$f" "$APP_DIR/$f"; else rm -f "$APP_DIR/$f"; fi
done
if compgen -G "$BACKUP/web/static/*" >/dev/null; then
  rm -f "$APP_DIR"/web/static/*
  cp -p "$BACKUP"/web/static/* "$APP_DIR/web/static/"
fi
chown -R chat:chat "$APP_DIR"
systemctl restart chat-server chat-gateway
# Older versions may not have /version.json, so only the basic checks here.
if healthy ""; then
  echo "   Rolled back; the previous version is running again."
else
  echo "   Rollback also unhealthy. Check: journalctl -u chat-server -u chat-gateway -n 50"
fi
exit 1
