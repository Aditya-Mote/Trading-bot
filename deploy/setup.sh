#!/usr/bin/env bash
# One-time setup on a fresh Ubuntu VM. Run from the repo folder:
#   bash deploy/setup.sh
# Safe to run again. It never touches .env if one already exists.
set -euo pipefail

DIR="$(cd "$(dirname "$0")/.." && pwd)"
RUN_AS="${SUDO_USER:-$USER}"
cd "$DIR"

echo "==> Installing system packages"
sudo apt-get update -y
sudo apt-get install -y python3 python3-venv python3-pip git

echo "==> Creating virtualenv in $DIR/.venv"
python3 -m venv .venv
.venv/bin/pip install --upgrade pip
.venv/bin/pip install -r requirements.txt

if [ ! -f .env ]; then
  cp .env.example .env
  echo "==> Created .env from .env.example. Put your DEMO keys in it."
fi
chmod 600 .env

echo "==> Installing systemd service (runs as $RUN_AS)"
sed -e "s#__USER__#$RUN_AS#g" -e "s#__DIR__#$DIR#g" deploy/trading-bot.service \
  | sudo tee /etc/systemd/system/trading-bot.service >/dev/null
sed -e "s#__DIR__#$DIR#g" deploy/trading-bot.logrotate \
  | sudo tee /etc/logrotate.d/trading-bot >/dev/null
sudo systemctl daemon-reload

cat <<MSG

Done. Next:
  1. nano $DIR/.env                 (paste demo key + secret, keep BINANCE_LIVE=false)
  2. .venv/bin/python -m bot.run --check
  3. sudo systemctl enable --now trading-bot
  4. journalctl -u trading-bot -f   (watch it; Ctrl+C stops watching, not the bot)
MSG
