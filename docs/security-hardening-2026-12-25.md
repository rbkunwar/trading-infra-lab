# Security hardening, round 1 (2026-12-25)

Why: these machines will run **Trading Bot Part 2**. ops-pi will be the bot's main machine; prod-vm and lab-vm will assist it. Before anything holds exchange keys, the base has to be tight. This page records what was found, what changed, how it was tested, and how to undo each change.

Method: audit first (read-only), then one change at a time, **lab-vm first, then prod-vm**, testing after every step. I typed every command myself.

## 1. Audit: what we found

Same read-only script on all three machines (`ufw status`, `ss -tulpn`, `sshd -T`, users, keys, services).

| # | Finding | Where | Risk |
|---|---|---|---|
| 1 | SSH (port 22) open to the **whole internet** | prod-vm, lab-vm | 🔴 high: target of 1,000+ attempts a day |
| 2 | Outgoing traffic unrestricted | all | 🟠 a hacked bot could send keys anywhere |
| 3 | `root` may log in with a key | all | 🟠 |
| 4 | Loose SSH: 6 tries, 120 s login time, X11 on | all | 🟡 |
| 5 | `rpcbind` (port 111) running, not needed | VMs | 🟡 |
| 6 | Unused accounts with passwords: `rabin`, `adminrabin` (**sudo**) | prod-vm | 🟡 |
| 7 | ops-pi accepts SSH passwords | ops-pi | 🟡 home network only |

Good already: ufw on everywhere (default deny incoming), VM password logins off, automatic security updates, AppArmor on.

## 2. Step 1: SSH only through Tailscale (fixes #1)

Idea: SSH answers only on the private Tailscale network card (`tailscale0`), never on the public one. To the internet, port 22 stops existing.

**Order matters:** first move my own connections onto Tailscale, then close the public door. Otherwise I lock myself out.

```bash
# on ops-pi: point the SSH aliases at the Tailscale names (backup first)
cp ~/.ssh/config ~/.ssh/config.bak-$(date +%F)
sed -i '/^Host lab$/,/^Host /s/^\(\s*\)HostName .*/\1HostName lab-vm/' ~/.ssh/config
ssh -o StrictHostKeyChecking=accept-new lab 'echo "OK: $(hostname) via Tailscale"'

# then on the VM: allow SSH on tailscale0 only, remove "from anywhere"
ssh -t lab 'sudo ufw allow in on tailscale0 to any port 22 proto tcp comment "SSH via Tailscale only" && sudo ufw delete allow OpenSSH && sudo ufw status numbered'
```
Same for prod-vm (`HostName` = its Tailscale name), then `sudo systemctl restart pi-tunnel`: the Pi's Netdata tunnel uses the same `vm` alias, so one change moved both.

Result (both VMs):
```
     To                         Action      From
[ 1] 22/tcp on tailscale0       ALLOW IN    Anywhere                   # SSH via Tailscale only
[ 2] 22/tcp (v6) on tailscale0  ALLOW IN    Anywhere (v6)              # SSH via Tailscale only
```

Tests:

| Test | Result |
|---|---|
| ops-pi → VM over Tailscale | ✅ works, server sees me from `100.x` |
| internet → VM port 22 | ✅ `nc: ... timed out` (no answer at all) |
| other VM → VM over Oracle's private network | ✅ timed out |
| VM → VM over Tailscale | ✅ `succeeded` |
| dashboard, Pi tunnel | ✅ still up |

"Timed out" is better than "refused": the port gives attackers no answer at all.

Side effect (accepted): my MacBook can no longer `ssh vm` directly. It goes **Mac → Pi → VM**. The Pi is now the single way in, a pattern called a **jump host** (or bastion).

Undo: `sudo ufw allow OpenSSH` (from Oracle's web **Console connection** if SSH were ever lost; firewalls only check *new* connections, so the open session never drops while testing).

## 3. Step 2: stricter SSH settings (fixes #3, #4)

A separate file instead of editing the main config: easy to see what changed, easy to undo (delete the file). Files in `sshd_config.d/` are read in name order and the **first** value wins, so `10-` beats the cloud image's `60-`.

```bash
ssh -t lab 'printf "%s\n" "# Our SSH hardening (trading-infra-lab, 2026-12-25)" "PermitRootLogin no" "MaxAuthTries 3" "LoginGraceTime 30" "X11Forwarding no" "ClientAliveInterval 300" "ClientAliveCountMax 2" | sudo tee /etc/ssh/sshd_config.d/10-hardening.conf && sudo sshd -t && sudo systemctl reload ssh'
```
- `sshd -t` **tests** the config first: a typo stops here, nothing breaks.
- `reload` applies it without dropping connections.

| Setting | Before | After | Why |
|---|---|---|---|
| PermitRootLogin | without-password | **no** | log in as a person, use `sudo` (logged) |
| MaxAuthTries | 6 | **3** | fewer guesses per connection |
| LoginGraceTime | 120 | **30** | half-open logins dropped sooner |
| X11Forwarding | yes | **no** | desktop windows, not used |
| ClientAliveInterval | 0 | **300** (×2) | dead sessions closed after ~10 min |

`AllowTcpForwarding` stays **yes** on prod-vm: the Pi tunnel needs it.

Proof:
```
$ sudo sshd -T | grep -E '^(permitrootlogin|maxauthtries|logingracetime|x11forwarding|clientaliveinterval) '
logingracetime 30;maxauthtries 3;clientaliveinterval 300;permitrootlogin no;x11forwarding no;
$ ssh root@<vm>
root@<vm>: Permission denied (publickey).
```

## 4. Step 3: clean-up (fixes #5, #6)

**Accounts on prod-vm** (`passwd -S`, `lastlog`, keys, groups):

| User | What | Decision |
|---|---|---|
| ubuntu | main admin account (key) | keep |
| trader1 | Ch2 project user, no password, no key | keep |
| opc | Oracle's built-in user; its key only prints "log in as ubuntu" (forced command) | leave |
| rabin | practice account, had a password, never logged in | **locked** |
| adminrabin | practice account with **sudo** and a password, never logged in | **locked** |

Why lock `adminrabin`: SSH passwords are off, but anyone who got into *any* account could `su adminrabin` with a guessed password and become root. Locked, not deleted, so it can be undone.

```bash
sudo usermod -L -e 1 rabin       # -L lock the password, -e 1 = expired (1970-01-02)
sudo usermod -L -e 1 adminrabin
sudo passwd -S adminrabin        # "L" = locked   (passwd -S takes ONE user at a time)
# undo: sudo usermod -U -e "" adminrabin
```

**rpcbind** (helper for NFS network drives; no NFS here):
```bash
sudo systemctl disable --now rpcbind.socket rpcbind.service
sudo systemctl mask rpcbind.socket rpcbind.service      # nothing can start it again
# result: rpcbind=inactive socket=masked, port 111 gone from ss
# undo: sudo systemctl unmask rpcbind.socket rpcbind.service && sudo systemctl enable --now rpcbind.socket
```

Also found: prod-vm's `ubuntu` has 3 keys: the Pi's, the one from VM creation, and one not yet identified. With SSH reachable only through Tailscale they cannot be used from the internet; to identify and remove next round.

## 5. Weekly maintenance window (same day)

Every machine restarts once a week, an hour apart so they are never down together (systemd timer, Sydney time, daylight saving handled): **ops-pi Sun 01:00, prod-vm 02:00, lab-vm 03:00**. Updates still install daily; the VMs no longer restart on random days to finish them (`Unattended-Upgrade::Automatic-Reboot "false"`). Files: [config/weekly-restart.timer](../config/weekly-restart.timer), [.service](../config/weekly-restart.service).
```
$ systemctl list-timers weekly-restart.timer
NEXT                          LEFT  ...  UNIT
Sun 2026-12-27 01:00:00 AEDT  ...        weekly-restart.timer
```
Trading firms patch and restart at the weekend, when markets are closed.

## 6. Still to do

- [ ] ops-pi: Mac → SSH key, then `PasswordAuthentication no` (most important next: the Pi will hold the bot)
- [ ] Step 4: outgoing firewall on the bot machine (allow only DNS, time, Tailscale, HTTPS to the exchange). Best done when the bot's exact needs are known
- [ ] identify and remove the unknown key on prod-vm `ubuntu`
- [ ] remove personal data from `adminrabin`'s comment (GECOS) field
- [ ] Oracle Security List: close port 22 there too (second layer)
- [ ] exchange API key (when the bot exists): **trade-only, no withdrawals**, locked to the bot's IP

## Interview angle

"How would you secure a trading server?" Remove it from the internet (private network / VPN, jump host), keys only, no root login, least privilege (lock unused accounts), turn off unused services, firewall both directions, patch in a planned maintenance window, monitor and alert, and **test every change from the outside**.
