# Infra dashboard

One page for both nodes, hosted on `prod-vm`, readable from any of my own devices.

```
ops-pi   Netdata :19999 ──SSH reverse tunnel──► prod-vm 127.0.0.1:19998 ─┐
prod-vm  Netdata 127.0.0.1:19999 ────────────────────────────────────────┤
                                                                         ▼
phone / laptop ──Tailscale (private HTTPS)──► prod-vm 127.0.0.1:8600  server.py
```

- `server.py`: Python standard library only, read-only, listens on localhost only.
- `index.html`: the page. No outside scripts.
- `infra-dashboard.service`: runs it on `prod-vm` as its own no-login user, max 100 MB RAM.
- `pi-tunnel.service`: lends the Pi's Netdata to `prod-vm`.

**Why on prod-vm:** it keeps working when the Pi stops, and the connection log records when that happened (evidence for INC-002). "Stopped answering" means the Pi, its internet or the tunnel failed; compare with "Up for" to see if it really restarted.

**Why Tailscale:** no public port, no password page to attack. Only devices signed in to my own Tailscale account can open it.

## What it shows

![Dashboard, with example addresses](screenshot.png)

| Section | What it answers |
|---|---|
| Alerts | What needs attention now? Each one flashes (critical red, warning yellow) and says how to fix it. |
| Node cards | CPU, memory and disk gauges, uptime, network, clock, load, swap |
| Connection | Is the tunnel between the machines working, how fast does the Pi reply, when did it stop? |
| History | CPU, memory, network, disk wait, load, temperature for 1 hour to 7 days |
| Security | Blocked SSH attempts, names tried, successful logins, firewall, public links, listening ports |
| Memory and services | What fills the memory, and is each service running, on both machines? |

### Alert limits

Set in `LIMITS` at the top of `server.py`. The gauges, charts and alerts all use them.

| | Warning | Critical |
|---|---|---|
| CPU busy (5 min average) | 80% | 95% |
| Memory used | 85% | 95% |
| Disk `/` full | 80% | 90% |
| Swap used | 50% | 80% |
| Network in + out (5 min average) | 50 Mbit/s | 90 Mbit/s |
| Pi temperature | 70 °C | 80 °C |
| Pi reply time | 1000 ms | 3000 ms |

Also critical: a node that stops answering, a service that failed or keeps crashing, the firewall off, a page made public with Tailscale Funnel, and a login as root or with a password. Netdata's own alerts are added to the list.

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

## Update

On `ops-pi`, copy the files over with the same `scp` as above. Then on `prod-vm`, repeat the two `install -m 644` lines and run:
```bash
sudo systemctl daemon-reload
sudo systemctl restart infra-dashboard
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
- The page refreshes every 15 seconds; the security section every minute.
- Alerts show only while the page is open. It does not send notifications.
