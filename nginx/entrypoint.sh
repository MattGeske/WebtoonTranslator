#!/bin/sh
set -eu

RUNTIME_DIR="/run/nginx-certs"
mkdir -p "$RUNTIME_DIR"

if [ -s /certs/cert.pem ] && [ -s /certs/key.pem ]; then
    cp /certs/cert.pem "$RUNTIME_DIR/cert.pem"
    cp /certs/key.pem "$RUNTIME_DIR/key.pem"
    chmod 644 "$RUNTIME_DIR/cert.pem"
    chmod 600 "$RUNTIME_DIR/key.pem"
    echo "[proxy] Loaded custom TLS certificate from /certs/cert.pem"
    openssl x509 -in "$RUNTIME_DIR/cert.pem" -noout -subject -dates 2>/dev/null || true
else
    echo "[proxy] WARNING: No custom TLS cert found at /certs/cert.pem + /certs/key.pem."
    echo "[proxy] Generating a temporary 365-day self-signed fallback certificate in $RUNTIME_DIR."
    echo "[proxy] To use your own TLS cert: place cert.pem and key.pem in ./data/certs/ and run: docker compose restart proxy"
    openssl req -x509 -newkey rsa:2048 -nodes \
        -keyout "$RUNTIME_DIR/key.pem" \
        -out "$RUNTIME_DIR/cert.pem" \
        -days 365 \
        -subj "/CN=webtoon-translator.local" \
        -addext "subjectAltName=DNS:localhost,DNS:webtoon-translator.local,IP:127.0.0.1" >/dev/null 2>&1
    chmod 644 "$RUNTIME_DIR/cert.pem"
    chmod 600 "$RUNTIME_DIR/key.pem"
fi

RAW_PORT="${HTTPS_PORT:-443}"
PORT_NUM="${RAW_PORT##*:}"
case "$PORT_NUM" in
    ''|*[!0-9]*) PORT_NUM="443" ;;
esac
if [ "$PORT_NUM" = "443" ]; then
    HTTPS_PORT_SUFFIX=""
else
    HTTPS_PORT_SUFFIX=":${PORT_NUM}"
fi
sed "s|__HTTPS_PORT_SUFFIX__|${HTTPS_PORT_SUFFIX}|g" \
    /etc/nginx/conf.d/default.conf.template > /etc/nginx/conf.d/default.conf

nginx -t
exec nginx -g "daemon off;"
