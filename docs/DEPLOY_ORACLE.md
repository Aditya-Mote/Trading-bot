# Run the bot on Oracle Cloud (Always Free)

This guide puts the bot on a free Oracle Cloud VM, keeps it running with systemd, and shows how to
read its logs and update it. It assumes **Binance Demo Trading** keys (`BINANCE_LIVE=false`).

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
  The usual fix is to upgrade the account to **Pay As You Go**: Always Free shapes stay free and aren't
  reclaimed as idle. Set a budget alert at a small amount (Billing → Budgets) so nothing paid sneaks in.
- **"Out of host capacity"** when creating an A1 VM means your region has no free Arm capacity right now.
  Try another availability domain, try again later, or use an E2.1.Micro VM (1 GB is enough for this bot).
- **Binance blocks some countries** (the US among them) with HTTP 451 "restricted location". The VM's
  region counts, not yours. If `--check` in step 4 fails with 451, the region can't be used for Binance.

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

## 2. Log in

```bash
chmod 600 ~/Downloads/ssh-key-*.key
ssh -i ~/Downloads/ssh-key-*.key ubuntu@<PUBLIC_IP>
```

(On Windows use PowerShell, same command, or PuTTY with the key converted to `.ppk`.)

Update the OS once:

```bash
sudo apt-get update && sudo apt-get -y upgrade
sudo timedatectl set-timezone Asia/Kolkata    # optional: log times in your time zone
sudo reboot                                    # then ssh in again
```

## 3. Get the code and install

```bash
git clone https://github.com/Aditya-Mote/Trading-bot.git
cd Trading-bot
git checkout rebuild-demo
bash deploy/setup.sh
```

`setup.sh` installs Python and venv, creates `.venv`, installs `requirements.txt`, copies `.env.example`
to `.env`, and installs the systemd service and a weekly log rotation. It's safe to run again.

## 4. Add demo keys and test

1. Make demo keys: log in at <https://demo.binance.com> → Futures → API Management → Create API.
   Give the key **Futures** permission only. Under IP access restrictions, add the VM's public IP.
2. Put them in `.env` on the VM:

   ```bash
   nano .env        # set BINANCE_API_KEY= and BINANCE_API_SECRET=, keep BINANCE_LIVE=false
   ```

   Save with Ctrl+O, Enter, Ctrl+X.
3. Run the check. It places no orders:

   ```bash
   .venv/bin/python -m bot.run --check
   .venv/bin/python -m pytest -q
   ```

   You should see `Mode: DEMO`, a USDT balance, `Max leverage for TRXUSDT`, the bands, and
   `Check finished. Keys work; no orders placed.`

| Error | Meaning |
|---|---|
| `451` / restricted location | Binance blocks this VM's region. See step 0. |
| `-2015` invalid API key, IP or permissions | Wrong key, key not from demo.binance.com, IP not whitelisted, or Futures not enabled. |
| `LEVERAGE=29 is above Binance's maximum` | Lower `LEVERAGE` in `.env`. |

## 5. Run it as a service

```bash
sudo systemctl enable --now trading-bot     # start now and on every boot
systemctl status trading-bot
```

The unit is in [`deploy/trading-bot.service`](../deploy/trading-bot.service). How it behaves:

- Starts on boot, once the network is up.
- If the bot crashes or loses the network at startup, systemd restarts it after 30 s.
- If it fails 5 times in 10 minutes, systemd gives up and leaves it stopped until you look.
- When the bot stops itself on purpose (Binance's position differs from what it expected), the restart
  finds a position open and exits again, so it ends up stopped. It never guesses its way back into a trade.
  Check the position on Binance, close it by hand, then `sudo systemctl restart trading-bot`.
- `sudo systemctl stop trading-bot` stops it and it stays stopped. **Stopping does not close an open position.**

## 6. Logs

```bash
journalctl -u trading-bot -f               # live (Ctrl+C stops watching, not the bot)
journalctl -u trading-bot --since today
journalctl -u trading-bot | grep ORDER     # every order placed
tail -f ~/Trading-bot/bot.log              # same lines, also kept in the repo folder
```

`bot.log` rotates weekly and keeps 8 weeks (`/etc/logrotate.d/trading-bot`). The bot logs one line per
minute, so disk use is tiny.

## 7. Update the code

Only update while the bot is flat (the last `pos=` in the log is `FLAT`), because a restart with an
open position makes the bot refuse to start.

```bash
cd ~/Trading-bot
bash deploy/update.sh               # or: bash deploy/update.sh main
```

`update.sh` asks you to confirm the bot is flat, stops the service, pulls, reinstalls requirements,
runs the tests and `--check`, then starts the bot again. It stops at the first error and leaves the bot stopped.

To change a setting, edit `.env`, then `sudo systemctl restart trading-bot`.

## 8. Going live later (real money)

Do this only after the demo has run cleanly for a while.

1. Create a **live** key on binance.com with **Futures only, withdrawals off, restricted to the VM's IP**.
2. In `.env`: put in the live key and secret and set `BINANCE_LIVE=true`. Consider lowering `QUANTITY` and `LEVERAGE` first.
3. Run `--check`, confirm it says `Mode: LIVE`, then `sudo systemctl restart trading-bot`.

## Quick reference

| Task | Command |
|---|---|
| Status | `systemctl status trading-bot` |
| Start / stop / restart | `sudo systemctl start\|stop\|restart trading-bot` |
| Don't start on boot | `sudo systemctl disable trading-bot` |
| Live log | `journalctl -u trading-bot -f` |
| Check keys, no orders | `.venv/bin/python -m bot.run --check` |
| Update | `bash deploy/update.sh` |
