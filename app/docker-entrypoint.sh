#!/bin/bash
set -euo pipefail
BASE_DIR="${BASE_DIR:-/data/wakeify}"
TZ="${TZ:-America/New_York}"
CONTAINER_IP="${CONTAINER_IP:-192.168.1.11}"
MARKER="${BASE_DIR}/.docker-setup-done"
if [[ ! -f "${MARKER}" ]]; then
  echo "==> First-time setup (2-4 min) — HTTPS not ready until this finishes"
  apt-get update
  apt-get install -y --no-install-recommends curl wget iputils-ping net-tools avahi-utils tzdata libnss3-tools ffmpeg
  rm -rf /var/lib/apt/lists/*
  ln -sf "/usr/share/zoneinfo/${TZ}" /etc/localtime
  echo "${TZ}" >/etc/timezone
  if ! command -v mkcert >/dev/null 2>&1; then
    curl -L https://github.com/FiloSottile/mkcert/releases/latest/download/mkcert-v1.4.4-linux-amd64 -o /usr/local/bin/mkcert
    chmod +x /usr/local/bin/mkcert
  fi
  mkcert -install || true
  python3 -m pip install --no-cache-dir -r "${BASE_DIR}/app/requirements.txt"
  python3 -m pip install --no-cache-dir "${BASE_DIR}/playback"
  python3 -m pip uninstall -y alarm-playback 2>/dev/null || true
  touch "${MARKER}"
fi
mkdir -p "${BASE_DIR}/ssl" "${BASE_DIR}/data" "${BASE_DIR}/logs"
cd "${BASE_DIR}/ssl"
if [[ ! -f "${CONTAINER_IP}.pem" ]]; then
  mkcert -install 2>/dev/null || true
  mkcert srv.local "${CONTAINER_IP}" 2>/dev/null || true
  [[ -f srv.local+1.pem ]] && mv -f srv.local+1.pem srv.local.pem && mv -f srv.local+1-key.pem srv.local-key.pem 2>/dev/null || true
  cp -f srv.local.pem "${CONTAINER_IP}.pem" 2>/dev/null || true
  cp -f srv.local-key.pem "${CONTAINER_IP}-key.pem" 2>/dev/null || true
fi
cd "${BASE_DIR}/app"
exec python3 main.py
