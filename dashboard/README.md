# Infra dashboard

One page for all the lab machines, hosted on `prod-vm`, readable from any of my own devices.

```
ops-pi   Netdata :19999 ──SSH reverse tunnel──► prod-vm 127.0.0.1:19998 ─┐
prod-vm  Netdata 127.0.0.1:19999 ────────────────────────────────────────┤
lab-vm   Netdata ──┐                                                     │
laptop   Netdata ──┴─► Netdata Cloud ──HTTPS, read token────────────────┤
                                                                         ▼
phone / laptop ──Tailscale (private HTTPS)──► prod-vm 127.0.0.1:8600  server.py
```

- `server.py`: Python standard library only, read-only, listens on localhost only.
- `index.html`: the page. No outside scripts.
- `lab-security.plugin`: a small Netdata plugin that reports security facts from ops-pi, lab-vm and a Mac.
- `infra-dashboard.service`: runs it on `prod-vm` as its own no-login user, max 100 MB RAM.
- `pi-tunnel.service`: lends the Pi's Netdata to `prod-vm`.

**Why on prod-vm:** it keeps working when the Pi stops, and the connection log records when that happened (evidence for INC-002). "Stopped answering" means the Pi, its internet or the tunnel failed; compare with "Up for" to see if it really restarted.

**Why Tailscale:** no public port, no password page to attack. Only devices signed in to my own Tailscale account can open it.

**Why Netdata Cloud for the extra machines:** each one only connects *out* to Netdata Cloud, so no port is opened on it and a laptop works from any Wi-Fi. The trade-offs: it depends on Netdata Cloud being up, the token never expires (keep it secret, delete and replace it if it leaks), and the token only sees how many Netdata alerts a machine has, not their names. ops-pi and prod-vm are still read directly, which is faster and keeps working without the internet.

**A laptop is never "down":** when the Mac sleeps or travels, its card shows *Asleep or away* and no alert is raised.

## What it shows

![The dashboard](screenshot.png)

Everything important fits on one screen. Click a machine for the rest.

| Section | What it answers |
|---|---|
| Alerts | What needs attention now? Each one flashes (critical red, warning yellow) and says how to fix it. |
| Machine cards | CPU, memory, disk, temperature, uptime or battery, network |
| Chart | CPU, memory, network, temperature, disk wait or load, for 1 hour to 7 days |
| Security | On every machine: firewall, blocked attacks, password logins, open ports, waiting security updates |
| Who sends data to whom | How each machine's numbers reach prod-vm, and how my phone reads them. A moving green line means data is flowing, red means broken, grey means asleep |
| Restarts | When each machine last restarted, how long it has been up, and when it restarts next. Every machine restarts once a week (see below); "update waiting" means an installed update needs that restart |
| Click a machine | Memory, services, kernel, swap, connection log; for prod-vm also who attacked and who logged in |

"no sensor" is correct for cloud VMs: the real hardware belongs to Oracle.

### Alert limits

Set in `LIMITS` at the top of `server.py`. The gauges, charts and alerts all use them.

| | Warning | Critical |
|---|---|---|
| CPU busy (5 min average) | 80% | 95% |
| Memory used | 85% | 95% |
| Disk `/` full | 80% | 90% |
| Swap used (not on a Mac, where macOS sizes swap itself) | 50% | 80% |
| Network in + out (5 min average) | 50 Mbit/s | 90 Mbit/s |
| Pi temperature | 70 °C | 80 °C |
| Pi reply time | 1000 ms | 3000 ms |

Also critical: a node that stops answering, a service that failed or keeps crashing, the firewall off, a page made public with Tailscale Funnel, and a login as root or with a password. A firewall that is off on another machine is a warning. Netdata's own alerts are added to the list.

**Security data without root:** the dashboard user is only in the `systemd-journal` group, so it can read logs but change nothing.

**Pi services** come from the Pi's Netdata, so nothing extra runs there. It reports the state but not how often a service restarted. Choose which ones to show with `PI_SERVICES` in `server.py`.

## Install

On `ops-pi`, copy the files over:
```bash
scp -r ~/linux-project/trading-infra-lab/dashboard vm:/tmp/
```
On `prod-vm`:
```bash
sudo useradd --system --shell /usr/sbin/nologin --no-create-home dashsvc
sudo install -d -m 755 /opt/trading/dashboard
sudo install -m 644 /tmp/dashboard/server.py /tmp/dashboard/index.html /opt/trading/dashboard/
sudo install -m 644 /tmp/dashboard/infra-dashboard.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now infra-dashboard
curl -s localhost:8600 | grep title        # shows: <title>Trading Infra</title>
```
On `ops-pi`:
```bash
sed "s/YOUR_PI_USER/$USER/" ~/linux-project/trading-infra-lab/dashboard/pi-tunnel.service | sudo tee /etc/systemd/system/pi-tunnel.service
sudo systemctl daemon-reload
sudo systemctl enable --now pi-tunnel
```
On `prod-vm`, private access:
```bash
sudo tailscale up --accept-dns=false
sudo tailscale serve --bg 8600
tailscale serve status
```
Never use `tailscale funnel`: that would make the page public.

### Extra machines from Netdata Cloud

1. Connect each machine to Netdata Cloud (Netdata Cloud > Add Nodes). On a Mac: `brew install netdata`, put the claim token in `$(brew --prefix)/etc/netdata/claim.conf`, then `brew services start netdata`.
2. In Netdata Cloud: profile picture > User Settings > API Tokens > create one with scope `grafana-plugin` (the smallest one that can read data).
3. On `prod-vm`, save it where only root can read it, and say which machines to show. Names are as Netdata Cloud shows them; labels are optional:
```bash
sudo install -d -m 755 /etc/infra-dashboard
sudo install -m 600 /tmp/netdata-token /etc/infra-dashboard/netdata-token && rm /tmp/netdata-token
printf '%s\n' 'DASH_CLOUD_NODES=lab=lab-vm,mac=My-MacBook' "DASH_LABELS=mac=My MacBook" | sudo tee /etc/infra-dashboard/env
```
The service needs the token file to start (`LoadCredential`). With no extra machines, create it empty: `sudo install -m 600 /dev/null /etc/infra-dashboard/netdata-token`.


### Security facts from the other machines

`lab-security.plugin` runs inside Netdata, as Netdata's own user. It only reads, and sends numbers, never addresses or user names. On `ops-pi` and `lab-vm`, in the folder with the file:
```bash
sudo install -m 755 lab-security.plugin /etc/netdata/custom-plugins.d/
sudo usermod -aG systemd-journal netdata     # lets it count SSH logins in the log
sudo systemctl restart netdata
```
On a Mac:
```bash
mkdir -p "$(brew --prefix)/etc/netdata/custom-plugins.d"
install -m 755 lab-security.plugin "$(brew --prefix)/etc/netdata/custom-plugins.d/"
brew services restart netdata
```

## Weekly restarts

Every Sunday, Sydney time, an hour apart so they are never down together: **ops-pi 1:00, prod-vm 2:00, lab-vm 3:00**. A `systemd` timer does it: [config/weekly-restart.timer](../config/weekly-restart.timer) and [.service](../config/weekly-restart.service). Updates still install every day, but the VMs no longer restart on other days to finish them (`Unattended-Upgrade::Automatic-Reboot "false"`). If you change a time, change `WEEKLY_RESTART` in `server.py` too.
```bash
systemctl list-timers weekly-restart.timer      # when is the next one?
```

## Update

The working copy lives on `prod-vm`, in `~/trading-infra-lab`. Edit there, then:
```bash
cd ~/trading-infra-lab/dashboard
sudo install -m 644 server.py index.html /opt/trading/dashboard/
sudo install -m 644 infra-dashboard.service /etc/systemd/system/
sudo systemctl daemon-reload && sudo systemctl restart infra-dashboard
```
`prod-vm` faces the internet, so it holds no GitHub key. Commit there, then publish from `ops-pi`:
```bash
cd ~/linux-project/trading-infra-lab && git pull --ff-only vm:trading-infra-lab main && git push
```

## Undo
```bash
sudo tailscale serve reset                                   # prod-vm
sudo systemctl disable --now infra-dashboard                 # prod-vm
sudo systemctl disable --now pi-tunnel                       # ops-pi
```

## Good to know
- If the Pi freezes, the old tunnel can hold its port on `prod-vm` for a while, so the Pi may take several minutes to reappear after it restarts.
- The history comes from Netdata on each node; the dashboard stores only the connection log and one day of Pi reply times.
- Answers from Netdata Cloud are kept for 30 seconds, so an open page asks it about once every 30 seconds per chart.
- The page refreshes every 15 seconds; the security section every minute.
- Alerts show only while the page is open. It does not send notifications.
