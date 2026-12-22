#!/usr/bin/env bash
set -euo pipefail

PROJECT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd -P)"
APP_DIR="${APP_DIR:-/opt/atri-qq-bot}"

echo "[atri] Installing Atri QQ bot to ${APP_DIR}"

if [[ "$(id -u)" -ne 0 ]]; then
  echo "Please run with sudo: sudo bash deploy/cloud/install-ubuntu.sh"
  exit 1
fi

apt-get update
apt-get install -y python3 python3-venv python3-pip rsync

mkdir -p "${APP_DIR}"
APP_DIR="$(cd "${APP_DIR}" && pwd -P)"
if ! id -u atri >/dev/null 2>&1; then
  useradd --system --home-dir "${APP_DIR}" --shell /usr/sbin/nologin atri
fi
if [[ "${PROJECT_DIR}" != "${APP_DIR}" ]]; then
  # 部署目录也可能是当前数据根目录，更新发行文件时保留本机配置和历史。
  rsync -a --checksum \
    --exclude "/.env" --exclude "/.git/" --exclude "/data/" --exclude "/logs/" \
    --exclude ".venv" --exclude "__pycache__" --exclude ".pytest_cache" --exclude "*.log" \
    "${PROJECT_DIR}/" "${APP_DIR}/"
  rsync -a --ignore-existing \
    --include "/README.md" --include "/voice/" \
    --include "/voice/asr-hotwords.json" --include "/voice/tts-pronunciations.json" \
    --exclude "*" "${PROJECT_DIR}/data/" "${APP_DIR}/data/"
fi

cd "${APP_DIR}"
python3 -m venv .venv
.venv/bin/python -m pip install -U pip
.venv/bin/python -m pip install -e ".[dev]"

if [[ ! -f ".env" ]]; then
  (umask 077; cp --no-clobber deploy/cloud/cloud.env.example .env)
  echo "[atri] Created ${APP_DIR}/.env. Edit OWNER_QQ and model settings before first use."
fi

mkdir -p "${APP_DIR}/data/cache" "${APP_DIR}/data/runtime" "${APP_DIR}/data/voice" \
  "${APP_DIR}/data/stickers" "${APP_DIR}/logs"
if [[ -d /root/.cache/ms-playwright && ! -e "${APP_DIR}/data/ms-playwright" ]]; then
  mv /root/.cache/ms-playwright "${APP_DIR}/data/ms-playwright"
  echo "[atri] Moved Playwright browsers to ${APP_DIR}/data/ms-playwright."
fi
mkdir -p "${APP_DIR}/data/ms-playwright"
chown -R atri:atri "${APP_DIR}"
chmod 600 "${APP_DIR}/.env"

install -m 644 deploy/cloud/atri-qq-bot.service /etc/systemd/system/atri-qq-bot.service
install -m 644 deploy/cloud/sticker-gallery.service /etc/systemd/system/sticker-gallery.service
systemctl daemon-reload
systemctl enable atri-qq-bot.service
if grep -Eq '^(STICKER_GALLERY_PASSWORD|STICKER_HYDRATION_TOKEN)=.+' "${APP_DIR}/.env"; then
  systemctl enable sticker-gallery.service
else
  echo "[atri] sticker-gallery.service not enabled: set STICKER_GALLERY_PASSWORD first."
fi

echo "[atri] Installed. Useful commands:"
echo "  sudo systemctl start atri-qq-bot"
echo "  sudo systemctl status atri-qq-bot"
echo "  sudo journalctl -u atri-qq-bot -f"
echo
echo "[atri] NapCat must connect to ws://127.0.0.1:8765/onebot on the same server."
