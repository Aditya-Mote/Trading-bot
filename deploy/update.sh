#!/usr/bin/env bash
# Pull the latest code and restart the portfolio bot. Run from the repo folder:
#   bash deploy/update.sh [branch]
# Positions and stops stay open at Binance during the restart.
set -euo pipefail

DIR="$(cd "$(dirname "$0")/.." && pwd)"
BRANCH="${1:-$(git -C "$DIR" rev-parse --abbrev-ref HEAD)}"
cd "$DIR"

if systemctl is-active --quiet trading-bot; then
  echo "The old single-coin bot (trading-bot) is running. Stop it first, once it is flat."
  exit 1
fi

echo "==> Stopping bot"
sudo systemctl stop portfolio-bot || true

echo "==> Pulling $BRANCH"
git fetch origin "$BRANCH"
git checkout "$BRANCH"
git pull --ff-only origin "$BRANCH"

bash deploy/setup.sh

echo "==> Running tests (about 3 minutes)"
.venv/bin/python -m pytest -q

echo "==> Checking keys and today's plan (no orders)"
.venv/bin/python -m bot.portfolio --check

echo "==> Starting bot"
sudo systemctl enable --now portfolio-bot
sudo systemctl --no-pager status portfolio-bot | head -n 5
