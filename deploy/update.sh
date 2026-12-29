#!/usr/bin/env bash
# Pull the latest code and restart the bot. Run from the repo folder:
#   bash deploy/update.sh [branch]
set -euo pipefail

DIR="$(cd "$(dirname "$0")/.." && pwd)"
BRANCH="${1:-$(git -C "$DIR" rev-parse --abbrev-ref HEAD)}"
cd "$DIR"

echo "A restart with a position open makes the bot refuse to start."
echo "Only update while the bot is flat (check: journalctl -u trading-bot | grep pos= | tail -1)."
read -r -p "Is the bot flat (pos=FLAT)? [y/N] " ok
[ "$ok" = "y" ] || { echo "Aborted."; exit 1; }

echo "==> Stopping bot"
sudo systemctl stop trading-bot || true

echo "==> Pulling $BRANCH"
git fetch origin "$BRANCH"
git checkout "$BRANCH"
git pull --ff-only origin "$BRANCH"
.venv/bin/pip install -r requirements.txt

echo "==> Running tests"
.venv/bin/python -m pytest -q

echo "==> Re-installing service file in case it changed"
RUN_AS="${SUDO_USER:-$USER}"
sed -e "s#__USER__#$RUN_AS#g" -e "s#__DIR__#$DIR#g" deploy/trading-bot.service \
  | sudo tee /etc/systemd/system/trading-bot.service >/dev/null
sudo systemctl daemon-reload

echo "==> Checking keys and bands (no orders)"
.venv/bin/python -m bot.run --check

echo "==> Starting bot"
sudo systemctl start trading-bot
sudo systemctl --no-pager status trading-bot | head -n 5
