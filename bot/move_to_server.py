"""Move the portfolio bot from this computer to an always-on Ubuntu server.

    python -m bot.move_to_server 203.0.113.7
    python -m bot.move_to_server 203.0.113.7 --key C:/Users/me/Downloads/ssh-key.key

Run it in the bot's folder. It installs the bot on the server and checks that the
server can reach Binance while the bot here keeps running. Then the bot here has to
be stopped (Ctrl+C, never --close), and its keys, saved state and history are copied
over. Only after the server's own check passes does the bot start there, so the open
positions carry on and two copies never trade at once.
"""

import argparse
import subprocess
from pathlib import Path

from .config import DEMO_REST, LIVE_REST
from .portfolio import (HALT_FILE, HISTORY_FILE, LOCK_FILE, MOVED_FILE, ROOT,
                        STATE_FILE)
from .safety import InstanceLock

REPO = "https://github.com/Aditya-Mote/Trading-bot.git"
BRANCH = "rebuild-demo"
FOLDER = "Trading-bot"      # inside the server user's home folder
SERVICE = "portfolio-bot"
# What the bot needs to carry on. The demo report keeps its own data file.
REQUIRED = [ROOT / ".env", STATE_FILE]
OPTIONAL = [HISTORY_FILE, HALT_FILE, ROOT / "portfolio.log", ROOT / "demo_report_data.json"]

INSTALL = f"""set -e
if [ -d {FOLDER}/.git ]; then
  cd {FOLDER} && git fetch -q origin {BRANCH} && git checkout -q {BRANCH} && git merge -q --ff-only origin/{BRANCH}
else
  command -v git >/dev/null || {{ sudo apt-get update -qq; sudo apt-get -o DPkg::Lock::Timeout=600 install -y -qq git; }}
  git clone -q -b {BRANCH} {REPO} {FOLDER} && cd {FOLDER}
fi
bash deploy/setup.sh"""

# Both hosts are needed: orders go to the demo, prices come from the real market.
REACH = " && ".join(
    f"curl -sS -o /dev/null -w '%{{http_code}} {host}\\n' {host}/fapi/v1/time"
    for host in (DEMO_REST, LIVE_REST))


class Server:
    def __init__(self, address: str, user: str, key: Path | None):
        self.login = f"{user}@{address}"
        self.options = ["-o", "StrictHostKeyChecking=accept-new", "-o", "ConnectTimeout=20",
                        "-o", "ServerAliveInterval=30"]
        if key:
            self.options += ["-i", str(key)]

    def run(self, command: str) -> int:
        """Run a command on the server and show its output here."""
        return subprocess.run(["ssh", *self.options, self.login, command]).returncode

    def read(self, command: str) -> tuple[int, str]:
        done = subprocess.run(["ssh", *self.options, self.login, command],
                              stdout=subprocess.PIPE, text=True)
        return done.returncode, done.stdout

    def copy(self, files: list[Path]) -> int:
        return subprocess.run(["scp", "-q", *self.options, *map(str, files),
                               f"{self.login}:{FOLDER}/"]).returncode

    def by_hand(self, command: str) -> str:
        key = [f'-i "{self.options[-1]}"'] if "-i" in self.options else []
        return " ".join(["ssh", *key, self.login, f'"{command}"'])


def find_key() -> Path | None:
    """The newest key downloaded from Oracle (ssh-key-*.key) or Amazon (*.pem)."""
    downloads = Path.home() / "Downloads"
    keys = [*downloads.glob("ssh-key-*.key"), *downloads.glob("*.pem")]
    return max(keys, key=lambda k: k.stat().st_mtime, default=None)


def prepare(server: Server) -> None:
    """Everything that can be done while the bot here keeps running."""
    print("1/4 Checking that the server can reach Binance", flush=True)
    code, answers = server.read(REACH)
    if code == 255:
        raise SystemExit("Could not log in to the server. Check the address, that the server is "
                         "running, and the key file (--key). Nothing was changed.")
    print(answers.strip())
    if code or [line.split()[0] for line in answers.splitlines()] != ["200", "200"]:
        raise SystemExit("Binance does not answer this server, probably because of the country it "
                         "is in. Use a server in another region. Nothing was changed.")
    if server.read(f"systemctl is-active {SERVICE}")[1].strip() == "active":
        raise SystemExit("The bot is already running on that server. Nothing was changed.")
    print("2/4 Installing the bot on the server (a few minutes)", flush=True)
    if server.run(INSTALL):
        raise SystemExit("The installation failed, see above. The bot here was not touched.")


def hand_over(server: Server) -> None:
    """Copy the saved state and start the bot there. The caller holds the lock."""
    go_back = ("Nothing was started on the server. To keep trading here, run "
               "python -m bot.portfolio")
    print("3/4 Copying the keys and the bot's saved files, and checking them there", flush=True)
    if server.copy(REQUIRED + [f for f in OPTIONAL if f.is_file()]):
        raise SystemExit(f"Copying failed. {go_back}")
    if server.run(f"cd {FOLDER} && chmod 600 .env && .venv/bin/python -m bot.portfolio --check"):
        raise SystemExit(f"The server's check failed, see above. {go_back}")

    print("4/4 Starting the bot on the server", flush=True)
    # Written first: if the connection drops now, the bot here must still stay off.
    log = server.by_hand(f"journalctl -u {SERVICE} -n 30 --no-pager")
    close = server.by_hand(f"cd {FOLDER} && .venv/bin/python -m bot.portfolio --close")
    MOVED_FILE.write_text(
        f"This bot now runs on the server {server.login}, so it must not run here.\n"
        f"See what it is doing:\n  {log}\n"
        f"Emergency stop (closes everything):\n  {close}\n", encoding="utf-8")
    # It trades as it starts, so give it time to show whether it stays up.
    if server.run(f"sudo systemctl enable --now {SERVICE} && sleep 45 && "
                  f"journalctl -u {SERVICE} -n 15 --no-pager -o cat && "
                  f"systemctl is-active {SERVICE}"):
        raise SystemExit("The server did not confirm that the bot is running. It stays off here, so "
                         f"that two copies can't trade. Look at the server:\n  {log}")
    print("\nDone. " + MOVED_FILE.read_text(encoding="utf-8"))


def main():
    p = argparse.ArgumentParser(description=__doc__,
                                formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("address", help="the server's public IP address")
    p.add_argument("--key", type=Path, help="private key file (default: newest in Downloads)")
    p.add_argument("--user", default="ubuntu")
    args = p.parse_args()

    if MOVED_FILE.is_file():
        raise SystemExit(MOVED_FILE.read_text(encoding="utf-8").strip())
    missing = [f.name for f in REQUIRED if not f.is_file()]
    if missing:
        raise SystemExit(f"{' and '.join(missing)} not found. Run this in the folder of the bot "
                         "that is trading now.")
    key = args.key or find_key()
    if key and not key.is_file():
        raise SystemExit(f"There is no key file at {key}")
    print(f"Using the key {key}" if key else "No key file found, using this computer's own key")
    server = Server(args.address, args.user, key)
    prepare(server)
    while True:
        try:
            lock = InstanceLock(LOCK_FILE)      # held until this command ends
            break
        except SystemExit:
            input("\nThe server is ready. Now click in the window where the bot is running and "
                  "press Ctrl+C\n(don't use --close). Then come back here and press Enter. ")
    hand_over(server)
    lock.file.close()


if __name__ == "__main__":
    main()
