# Run the bot on a server instead of your laptop

This guide moves the portfolio bot (`bot.portfolio`) to an always-on Ubuntu server and keeps it running
with systemd. It uses a free Oracle Cloud VM. Any Ubuntu 24.04 server with 1 GB of memory works the same
way from step 2 on, for example Amazon Lightsail (1 GB, $7 a month in Dec 2026). It assumes **Binance Demo Trading** keys (`BINANCE_LIVE=false`).

> **Keys.** Never commit `.env` or paste keys into code, issues or chat. This repo leaked live keys
> before. `.env` is git-ignored, and `setup.sh` sets it to `chmod 600`.

## 0. What Oracle gives you for free (checked Dec 2026)

From Oracle's [Always Free Resources](https://docs.oracle.com/en-us/iaas/Content/FreeTier/resourceref.htm) page:

| Resource | Free allowance |
|---|---|
| Ampere A1 (Arm) `VM.Standard.A1.Flex` | **2 OCPUs and 12 GB RAM in total** (1,500 OCPU-hours and 9,000 GB-hours a month). One VM, or two 1-OCPU VMs. |
| AMD `VM.Standard.E2.1.Micro` | Up to 2 VMs, each 1/8 OCPU, 1 GB RAM |
| Boot + block storage | 200 GB in total (each boot volume is about 50 GB) |
| Outbound data | 10 TB a month |

Things that bite:

- **The A1 allowance was halved on 15 June 2026** (it used to be 4 OCPUs / 24 GB). Older blog posts are wrong. ([InfoQ](https://www.infoq.com/news/2026/07/oracle-cloud-free-tier-limits/))
- **Home region only.** Always Free VMs must be in the home region you picked at sign-up, and it can't be changed.
- **Idle VMs get reclaimed.** On a free account, Oracle may take back a VM whose CPU, network and (on A1) memory
  use all stay under 20% for 7 days. This bot uses almost nothing, so it *will* look idle.
  Oracle emails first, and a reclaimed VM is stopped, not deleted, so you can start it again in the console.
  Many users report that upgrading the account to **Pay As You Go** (Always Free shapes stay free) prevents this,
  but Oracle doesn't confirm it. If you upgrade, set a budget alert at a small amount (Billing → Budgets).
- **"Out of host capacity"** when creating an A1 VM means your region has no free Arm capacity right now.
  Try another availability domain, try again later, or use an E2.1.Micro VM (1 GB is enough for this bot).
- **Binance blocks some countries** (the US among them) with HTTP 451 "restricted location". The VM's
  region counts, not yours. The move in step 2 tests this before it changes anything.

## 1. Create the VM

1. Sign in at <https://cloud.oracle.com>. Make sure the region at the top right is your **home region**.
2. Menu → **Compute → Instances → Create instance**.
3. **Name:** `trading-bot`.
4. **Image and shape → Edit**
   - Image: **Canonical Ubuntu 24.04** (Python 3.12 comes with it; the bot needs 3.10+).
   - Shape: **Ampere → VM.Standard.A1.Flex**, 1 OCPU, 6 GB RAM. (Fallback: **AMD → VM.Standard.E2.1.Micro**.)
     Look for the *Always Free-eligible* tag.
5. **Networking:** keep the default new VCN and public subnet, and **Assign a public IPv4 address**.
6. **SSH keys:** choose *Generate a key pair for me* and **download the private key** (you can't get it again),
   or paste your own public key (`~/.ssh/id_ed25519.pub`).
7. **Boot volume:** leave the default size.
8. **Create.** When it shows *Running*, copy the **Public IP address**.

**Firewall.** The bot only makes outgoing connections, so nothing needs opening. The default security list
allows SSH (port 22) from anywhere. To tighten it: Networking → Virtual cloud networks → your VCN →
Security Lists → Default → edit the port 22 rule, set Source CIDR to `<your home IP>/32`.

## 2. Move the bot

Do this on the laptop, in the folder of the bot that is trading now, with the latest code. The bot can keep
running for the first part.

```bat
cd C:\Users\Admin\Trading-bot
python -m bot.move_to_server <PUBLIC_IP>
```

It uses the newest `ssh-key-*.key` or `*.pem` in Downloads (or give one with `--key`), and then:

1. checks that the server can reach Binance's demo and market data,
2. installs the bot on the server,
3. asks you to press Ctrl+C in the bot's window (**not** `--close`, which sells everything), copies `.env`,
   the saved state and the history, and runs `--check` on the server, which places no orders,
4. starts the bot on the server, where it also starts by itself after a reboot.

The positions and stops stay at Binance throughout. If something fails before step 4, nothing has moved
and you can start the bot on the laptop again. If the demo key only allows certain IP addresses, add the
server's address on Binance first.

**Only one copy may trade the account.** The bot's lock only works within one computer, so the move leaves
`portfolio_moved.txt` in the laptop's folder. While it is there, `bot.portfolio` refuses to run on the laptop,
`--close` included, and prints the commands to use instead.

## 3. Look after it

Log in with `ssh -i <key file> ubuntu@<PUBLIC_IP>`, then `cd Trading-bot`.

| Task | Command |
|---|---|
| Is it running? | `systemctl status portfolio-bot` |
| Live log | `journalctl -u portfolio-bot -f` (Ctrl+C stops watching, not the bot) |
| Today's plan, no orders | `.venv/bin/python -m bot.portfolio --check` |
| Stop, positions stay open | `sudo systemctl stop portfolio-bot` |
| Start | `sudo systemctl start portfolio-bot` |
| **Emergency stop, closes everything** | `.venv/bin/python -m bot.portfolio --close` |
| Trade again after that | `.venv/bin/python -m bot.portfolio --resume`, then start |
| Update the code | `bash deploy/update.sh` |
| Results report | `.venv/bin/python -m bot.demo_report --no-open`, then copy `demo_report.html` |

- After a crash, systemd restarts the bot in 30 seconds. After 5 failures in 10 minutes it stays stopped until
  you look. Nothing messages you when that happens, so check now and then.
- While the bot is stopped, the shorts keep their stops at Binance, but the loss limits don't work.
- `portfolio.log` rotates weekly and keeps 8 weeks.
- The unit is [`deploy/portfolio-bot.service`](../deploy/portfolio-bot.service).

| Error | Meaning |
|---|---|
| `451` / restricted location | Binance blocks the server's country. Use another region. |
| `-2015` invalid API key, IP or permissions | Wrong key, or the key doesn't allow the server's IP address. |
| `The account has positions this bot did not open` | `portfolio_state.json` is missing or old. Don't delete anything; copy the right one over. |

## 4. Move back to the laptop

1. On the server: `sudo systemctl disable --now portfolio-bot`.
2. Copy `portfolio_state.json` and `portfolio_history.csv` from the server into the laptop's folder.
3. Delete `portfolio_moved.txt` there and run `python -m bot.portfolio`.

## The old single-coin bot

`setup.sh` also installs `trading-bot.service` for `bot.run`, switched off. It can't share an account with the
portfolio bot, and starting one stops the other. Its strategy lost money in every backtest.
