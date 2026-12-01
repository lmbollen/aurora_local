#!/bin/sh
# Create a self-signed certificate for the TLS listener on first start.
set -e
CERT="${TLS_CERT:-/certs/server.crt}"; KEY="${TLS_KEY:-/certs/server.key}"
if [ ! -f "$CERT" ]; then
  mkdir -p "$(dirname "$CERT")"
  openssl req -x509 -newkey rsa:2048 -nodes -days 7300 \
    -subj "/CN=${REAL_HOSTNAME:-overseas-mqtt.dotelspt.com}" \
    -addext "subjectAltName=DNS:${REAL_HOSTNAME:-overseas-mqtt.dotelspt.com},DNS:*.dotelspt.com" \
    -keyout "$KEY" -out "$CERT" 2>/dev/null
  echo "generated self-signed certificate $CERT"
fi
exec python -u /app/proxy.py
