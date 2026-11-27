#!/usr/bin/env bash
# Tells DuckDNS this VM's current public IP. Run every 5 minutes by
# duckdns-update.timer. Only needed if the Azure public IP is dynamic,
# but harmless otherwise. Reads DUCKDNS_DOMAIN and DUCKDNS_TOKEN from
# /etc/duckdns.env (root-only, never committed to git).
set -euo pipefail
source /etc/duckdns.env
result=$(curl -fsS --max-time 15 "https://www.duckdns.org/update?domains=${DUCKDNS_DOMAIN}&token=${DUCKDNS_TOKEN}&ip=")
echo "DuckDNS update for ${DUCKDNS_DOMAIN}: ${result}"
[ "$result" = "OK" ]
