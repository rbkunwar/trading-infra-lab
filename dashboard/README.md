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

## Undo
```bash
sudo tailscale serve reset                                   # prod-vm
sudo systemctl disable --now infra-dashboard                 # prod-vm
sudo systemctl disable --now pi-tunnel                       # ops-pi
```

## Good to know
- If the Pi freezes, the old tunnel can hold its port on `prod-vm` for a while, so the Pi may take several minutes to reappear after it restarts.
- The history comes from Netdata on each node; only the connection log is stored by the dashboard.
