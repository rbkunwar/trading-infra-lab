#!/usr/bin/env python3
"""Small read-only dashboard for ops-pi and prod-vm. Standard library only.

Reads both Netdata agents over localhost (the Pi arrives through an SSH reverse
tunnel), the SSH log of prod-vm, and Tailscale's status. Works out the alerts,
and keeps a log of when a node stops answering.
"""
import json
import os
import re
import subprocess
import threading
import time
from collections import Counter, deque
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, quote, urlparse
from urllib.request import urlopen

HERE = Path(__file__).resolve().parent
PORT = int(os.environ.get("DASH_PORT", "8600"))
STATE = Path(os.environ.get("STATE_DIRECTORY", str(HERE)))
EVENTS_FILE = STATE / "events.json"
LINK_FILE = STATE / "link.json"
SERVICES = os.environ.get(
    "DASH_SERVICES",
    "infra-dashboard portfolio-dashboard netdata tailscaled cron ssh ufw").split()
PI_SERVICES = os.environ.get(
    "DASH_PI_SERVICES", "pi-tunnel tv-webhook netdata ssh cron chrony NetworkManager").split()

# [warning, critical]. Change a limit here; the page and the alerts both follow.
LIMITS = {
    "cpu": [80, 95],          # % busy, average of 5 minutes
    "mem": [85, 95],          # % used
    "disk": [80, 90],         # % full
    "swap": [50, 80],         # % used
    "net": [50000, 90000],    # kbit/s in + out, average of 5 minutes
    "temp": [70, 80],         # degrees C
    "link": [1000, 3000],     # ms for the Pi to answer prod-vm
}
RANGES = {3600, 21600, 86400, 604800}
POINTS = 180
CACHE_SECONDS = 10
WATCH_SECONDS = 30
SECURITY_SECONDS = 60
FAILS_BEFORE_DOWN = 3  # ~90 s, so one slow reply is not logged as an outage

NODES = {
    "pi": {"name": "ops-pi", "url": os.environ.get("PI_URL", "http://127.0.0.1:19998"),
           "temp": "sensors.temperature_cpu_thermal-virtual-0_temp1_input"},
    "vm": {"name": "prod-vm", "url": os.environ.get("VM_URL", "http://127.0.0.1:19999"),
           "temp": None},
}

pool = ThreadPoolExecutor(max_workers=6)
lock = threading.Lock()
cache = {}
security = {}
reach = {k: {"up": None, "fails": 0, "seen": None} for k in NODES}


def load_json(path):
    try:
        return json.loads(path.read_text())
    except (OSError, ValueError):
        return []


def save_json(path, value):
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(value))
    tmp.replace(path)


events = load_json(EVENTS_FILE)
link = deque(load_json(LINK_FILE), maxlen=86400 // WATCH_SECONDS)  # [time, ms or None], 24 h


def run(*cmd, timeout=20):
    return subprocess.run(cmd, capture_output=True, text=True, timeout=timeout).stdout


# ---------- Netdata ----------

def get(node, path, timeout=8):
    with urlopen(NODES[node]["url"] + path, timeout=timeout) as r:
        return json.load(r)


def series(node, chart, seconds, points=POINTS):
    """Return [(unix_time, {dimension: value or None})], oldest first."""
    d = get(node, f"/api/v1/data?chart={quote(chart)}&after=-{seconds}"
                  f"&points={points}&group=average&format=json")
    names = d["labels"][1:]
    return [(row[0], dict(zip(names, row[1:]))) for row in reversed(d["data"])]


def total(dims, skip=()):
    vals = [v for k, v in dims.items() if k not in skip]
    return None if not vals or any(v is None for v in vals) else sum(abs(v) for v in vals)


def last(rows):
    for _, dims in reversed(rows):
        if all(v is not None for v in dims.values()):
            return dims
    return {}


# iowait is time spent waiting, not working, so it is not counted as busy
NOT_BUSY = ("iowait", "idle")


def collect(node, seconds):
    jobs = {
        "cpu": ("system.cpu", seconds, POINTS),
        "avail": ("mem.available", seconds, POINTS),
        "wait": ("system.io_some_pressure", seconds, POINTS),
        "net": ("system.net", seconds, POINTS),
        "load": ("system.load", seconds, POINTS),
        "cpu5": ("system.cpu", 300, 1),
        "net5": ("system.net", 300, 1),
        "ram": ("system.ram", 60, 1),
        "swap": ("mem.swap", 60, 1),
        "disk": ("disk_space./", 120, 1),
        "uptime": ("system.uptime", 60, 1),
        "clock": ("system.clock_sync_state", 120, 1),
        "procs": ("system.active_processes", 60, 1),
    }
    if NODES[node]["temp"]:
        jobs["temp"] = (NODES[node]["temp"], seconds, POINTS)
    futures = {k: pool.submit(series, node, *a) for k, a in jobs.items()}
    alarms = pool.submit(get, node, "/api/v1/alarms?active")
    info = pool.submit(get, node, "/api/v1/info")
    raw = {}
    for key, f in futures.items():
        try:
            raw[key] = f.result(timeout=15)
        except Exception:  # one missing chart must not blank the page
            raw[key] = []
    if not raw["cpu"]:
        raise ConnectionError("no data")
    try:
        active = [{"level": a["status"], "name": a["name"], "text": a["summary"]}
                  for a in alarms.result(timeout=10)["alarms"].values()]
    except Exception:
        active = None
    try:
        about = info.result(timeout=10)
    except Exception:
        about = {}

    ram = last(raw["ram"])
    ram_total = total(ram)
    avail = last(raw["avail"]).get("avail")
    disk = last(raw["disk"])
    space = disk.get("used", 0) + disk.get("avail", 0)
    swap = last(raw["swap"])
    net5 = last(raw["net5"])
    clock = last(raw["clock"]).get("state")
    memory = None
    if ram_total and avail is not None:
        free = min(ram.get("free", 0), avail)
        memory = {"used": ram_total - avail, "cache": avail - free, "free": free}
    return {
        "charts": {
            "cpu": [[t, total(d, skip=NOT_BUSY)] for t, d in raw["cpu"]],
            "mem": [[t, 100 * (1 - d["avail"] / ram_total)
                     if ram_total and d.get("avail") is not None else None]
                    for t, d in raw["avail"]],
            "wait": [[t, d.get("some 10")] for t, d in raw["wait"]],
            "net": [[t, total(d)] for t, d in raw["net"]],
            "load": [[t, d.get("load5")] for t, d in raw["load"]],
            "temp": [[t, d.get("input")] for t, d in raw.get("temp", [])],
        },
        "cpu_pct": total(last(raw["cpu5"]), skip=NOT_BUSY),
        "mem_pct": 100 * (1 - avail / ram_total) if memory else None,
        "disk_pct": 100 * disk["used"] / space if space else None,
        "swap_pct": 100 * swap["used"] / total(swap) if swap and total(swap) else None,
        "net_in": abs(net5["received"]) if "received" in net5 else None,
        "net_out": abs(net5["sent"]) if "sent" in net5 else None,
        "memory_mib": memory,
        "disk_gib": {"used": disk["used"], "free": disk["avail"]} if space else None,
        "uptime": last(raw["uptime"]).get("uptime"),
        "clock_synced": None if clock is None else clock >= 1,
        "temp": last(raw.get("temp", [])).get("input"),
        "load": last(raw["load"]).get("load5"),
        "processes": last(raw["procs"]).get("active"),
        "cores": about.get("cores_total"),
        "os": " ".join(filter(None, [about.get("os_name"), (about.get("os_version") or "").split(" (")[0]])),
        "kernel": about.get("kernel_version"),
        "netdata_alerts": active,
    }


def pi_service(name):
    """State of one Pi service, from the Pi's Netdata (last minute, so no restart count)."""
    row = {"node": "pi", "name": name, "state": "unknown", "restarts": None}
    try:
        dims = last(series("pi", f"systemdunits_service-units.unit_{name}_service_state", 60, 1))
        if dims:
            row["state"] = {"active": "ok", "failed": "failed", "activating": "loop"}.get(
                max(dims, key=dims.get), "off")
    except Exception:  # unknown to Netdata, or the Pi did not answer
        pass
    return row


def services():
    try:
        out = run("systemctl", "show", *SERVICES, "-p",
                  "Id,LoadState,ActiveState,SubState,NRestarts,UnitFileState", timeout=5)
    except Exception:
        return []
    rows = []
    for block in out.strip().split("\n\n"):
        p = dict(line.split("=", 1) for line in block.splitlines() if "=" in line)
        if p.get("LoadState") != "loaded":
            continue  # removed services disappear from the page
        if p["ActiveState"] == "inactive" and p.get("UnitFileState") == "disabled":
            continue  # switched off on purpose
        looping = p["SubState"].startswith("auto-restart")
        state = ("loop" if looping else "failed" if p["ActiveState"] == "failed"
                 else "ok" if p["ActiveState"] == "active" else "off")
        rows.append({"node": "vm", "name": p["Id"].removesuffix(".service"), "state": state,
                     "restarts": int(p.get("NRestarts") or 0)})
    return rows


# ---------- Security (prod-vm, the machine that faces the internet) ----------

LINE = re.compile(r"^(\d+)\.\d+ \S+\[(\d+)\]: (.*)$")
BAD = re.compile(r"(?:^Invalid|authenticating|by invalid) user (.*?) ?(?:from )?(\S+) port \d+")
GOOD = re.compile(r"^Accepted (\S+) for (\S+) from (\S+) port \d+")


tried, accepted = {}, {}  # SSH connections of the last 24 hours, by process id
ssh_lock = threading.Lock()


def follow_ssh_log():
    """Read one day of the SSH log, then wait for new lines, like tail -f.

    Re-reading the log on a timer opened 1 GB of journal files each time and
    pushed other programs out of memory on this small machine.
    """
    newest = 0
    while True:
        # follow mode only shows lines since the last restart, so read the past first
        for follow in ([], ["-f", "--no-tail"]):
            since = max(newest, int(time.time()) - 86400)
            with subprocess.Popen(
                    ["journalctl", "-q", *follow, "-t", "sshd", "-t", "sshd-session",
                     f"--since=@{since}", "-o", "short-unix", "--no-hostname", "--no-pager"],
                    stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True,
                    errors="replace") as p:
                for raw in p.stdout:
                    newest = note_ssh_line(raw) or newest
        time.sleep(30)  # journalctl ended; start it again


def note_ssh_line(raw):
    m = LINE.match(raw)
    if not m:
        return None
    t, pid, text = int(m[1]), m[2], m[3]
    with ssh_lock:
        if g := GOOD.match(text):
            accepted[pid] = (t, (g[3], g[2], g[1]))
        elif (b := BAD.search(text)) and pid not in tried:
            tried[pid] = (t, b[1][:24] or "(empty)", b[2])  # one connection = one attempt
    return t


def read_ssh_log():
    now = int(time.time())
    with ssh_lock:
        return count_ssh(now)


def count_ssh(now):
    for seen in (tried, accepted):
        for pid in [p for p, row in seen.items() if row[0] < now - 86400]:
            del seen[pid]
    good = {}
    for t, who in accepted.values():
        row = good.setdefault(who, {"count": 0, "last": 0})
        row["count"] += 1
        row["last"] = max(row["last"], t)
    hours = [0] * 24
    for t, _, _ in tried.values():
        hours[min(23, max(0, 23 - (now - t) // 3600))] += 1
    names = Counter(n for _, n, _ in tried.values())
    sources = Counter(ip for _, _, ip in tried.values())
    return {
        "attempts": len(tried), "sources": len(sources), "hours": hours, "until": now,
        "names": names.most_common(4), "names_other": len(tried) - sum(
            c for _, c in names.most_common(4)),
        "top_sources": sources.most_common(5),
        "logins": sorted(({"ip": k[0], "user": k[1], "how": k[2], **v} for k, v in good.items()),
                         key=lambda r: -r["last"])[:6],
        "log_ok": bool(tried or accepted),
    }


def read_tailscale():
    serve = json.loads(run("tailscale", "serve", "status", "--json") or "{}")
    public = sorted(a for a, on in (serve.get("AllowFunnel") or {}).items() if on)
    status = json.loads(run("tailscale", "status", "--json") or "{}")
    devices = [{"name": p.get("DNSName", "").split(".")[0] or p.get("HostName", "?"),
                "online": bool(p.get("Online"))} for p in (status.get("Peer") or {}).values()]
    return {"public_links": public, "devices": sorted(devices, key=lambda d: not d["online"]),
            "vpn": status.get("BackendState") == "Running"}


def read_ports():
    """Ports that listen beyond localhost and Tailscale."""
    ports = set()
    for line in run("ss", "-Hltn").splitlines():
        addr, _, port = line.split()[3].rpartition(":")
        if not addr.startswith(("127.", "[::1]", "100.", "[fd7a:")):
            ports.add(int(port))
    return {"ports": sorted(ports)}


def read_firewall():
    conf = Path("/etc/ufw/ufw.conf").read_text()
    return {"firewall": "ENABLED=yes" in conf
            and run("systemctl", "is-active", "ufw").strip() == "active"}


def watch_security():
    while True:
        for part in (read_ssh_log, read_tailscale, read_ports, read_firewall):
            try:
                security.update(part())
            except Exception:  # show the parts that work; the page marks the rest unknown
                pass
        time.sleep(SECURITY_SECONDS)


# ---------- Link between the two machines ----------

def record(node, kind, when):
    with lock:
        events.append({"t": int(when), "node": node, "kind": kind})
        del events[:-200]
        save_json(EVENTS_FILE, events)


def watch():
    """Time the Pi's replies; log an event when a node stops or starts answering."""
    for node in NODES:
        past = [e["kind"] for e in events if e["node"] == node]
        if past:
            reach[node]["up"] = past[-1] == "up"
    rounds = 0
    while True:
        for node, r in reach.items():
            start, ms = time.time(), None
            try:
                get(node, "/api/v1/data?chart=system.uptime&after=-5&points=1&format=json")
                ms = round((time.time() - start) * 1000, 1)
                if r["up"] is False:
                    record(node, "up", time.time())
                r.update(up=True, fails=0, seen=int(time.time()))
            except Exception:
                r["fails"] += 1
                if r["fails"] == FAILS_BEFORE_DOWN and r["up"] is not False:
                    record(node, "down", r["seen"] or time.time())
                    r["up"] = False
            if node == "pi":
                with lock:
                    link.append([int(start), ms])
        rounds += 1
        if rounds % 10 == 0:
            with lock:
                save_json(LINK_FILE, list(link))
        time.sleep(WATCH_SECONDS)


def link_summary():
    cutoff = time.time() - 86400
    with lock:
        rows = [r for r in link if r[0] >= cutoff]
    good = sorted(r[1] for r in rows if r[1] is not None)
    # 5-minute averages keep the page small
    buckets = {}
    for t, ms in rows:
        buckets.setdefault(t // 300 * 300, []).append(ms)
    points = []
    for t, values in sorted(buckets.items()):
        ok = [v for v in values if v is not None]
        points.append([t, sum(ok) / len(ok) if ok else None])
    return {"up": reach["pi"]["fails"] == 0 and reach["pi"]["seen"] is not None,
            "now": rows[-1][1] if rows else None,
            "typical": good[len(good) // 2] if good else None,
            "answered_pct": 100 * len(good) / len(rows) if rows else None,
            "since": rows[0][0] if rows else None, "points": points}


# ---------- Alerts ----------

# What to do about each alert. Commands are typed on the machine the alert names.
FIX = {
    "disk": "Find what is big: sudo du -xh / --max-depth=2 | sort -h | tail",
    "mem": "See what uses it: ps aux --sort=-rss | head",
    "cpu": "See what is busy: top",
    "swap": "See what uses memory: ps aux --sort=-rss | head",
    "temp": "Check the fan and give it more air.",
    "net": "See which programs are connected: sudo ss -tunp",
    "link": "Check the home internet. On ops-pi: systemctl status pi-tunnel",
    "system_post_update_reboot_status": "Restart it at a quiet time: sudo reboot",
    "30min_ram_swapped_out": "Normal after a restart; clears by itself in about 30 minutes. "
                             "If it keeps coming back: ps aux --sort=-rss | head",
}


def find_alerts(nodes, svc, sec, lnk):
    found = []

    def add(level, where, title, detail, fix):
        found.append({"level": level, "where": where, "title": title,
                      "detail": detail, "fix": fix})

    def limit(key, value, where, title, fmt):
        if value is None:
            return
        warn, crit = LIMITS[key]
        if value >= warn:
            add("critical" if value >= crit else "warning", where, title,
                f"{fmt(value)} now. Warning at {fmt(warn)}, critical at {fmt(crit)}.", FIX[key])

    def pct(v):
        return f"{v:.0f}%"

    for n in nodes.values():
        name = n["name"]
        if not n["online"]:
            add("critical", name, "Not answering",
                "The machine, its internet or the tunnel is down.",
                "Check its power and internet. If it is on, run on it: "
                + ("systemctl status pi-tunnel" if n is nodes["pi"] else "systemctl status netdata"))
            continue
        limit("disk", n["disk_pct"], name, "Disk is filling up", pct)
        limit("mem", n["mem_pct"], name, "Memory is high", pct)
        limit("cpu", n["cpu_pct"], name, "CPU is busy", pct)
        limit("swap", n["swap_pct"], name, "Swap is high", pct)
        limit("temp", n["temp"], name, "Too hot", lambda v: f"{v:.0f} °C")
        if n["net_in"] is not None and n["net_out"] is not None:
            limit("net", n["net_in"] + n["net_out"], name, "Network is very busy",
                  lambda v: f"{v / 1000:.0f} Mbit/s")
        if n["clock_synced"] is False:
            add("warning", name, "Clock is not synced", "Log and trade times may be wrong.",
                "Check it with: timedatectl")
        if n["netdata_alerts"] is None:
            add("warning", name, "Netdata alerts could not be read", "Netdata did not answer.",
                "Check it with: systemctl status netdata")
        for a in n["netdata_alerts"] or []:
            add("critical" if a["level"] == "CRITICAL" else "warning", name, a["text"],
                "Reported by Netdata.",
                FIX.get(a["name"], "Open Netdata and search for: " + a["name"]))
    if nodes["pi"]["online"]:
        limit("link", lnk["now"], "link", "Slow link between the machines", lambda v: f"{v:.0f} ms")
    for s in svc:
        if s["state"] not in ("ok", "unknown"):
            word = {"loop": "keeps restarting", "failed": "has failed", "off": "is not running"}
            add("critical" if s["state"] != "off" else "warning", nodes[s["node"]]["name"],
                f"{s['name']} {word[s['state']]}",
                "" if s["restarts"] is None else f"Restarted {s['restarts']:,} times.",
                f"See why: journalctl -u {s['name']} -n 30")
    if sec.get("public_links"):
        add("critical", "security", "A page is open to the whole internet",
            ", ".join(sec["public_links"]),
            "On prod-vm: tailscale funnel status, then turn that link off.")
    if sec.get("firewall") is False:
        add("critical", "security", "Firewall is off", "prod-vm is not filtering traffic.",
            "Allow SSH first, or you lock yourself out: sudo ufw allow OpenSSH && sudo ufw enable")
    for row in sec.get("logins", []):
        if row["how"] == "password" or row["user"] == "root":
            add("critical", "security", "Unexpected kind of login",
                f"{row['user']} logged in with {row['how']} from {row['ip']}.",
                "If it was not you, remove the key or password and check: last")
    return sorted(found, key=lambda a: a["level"] != "critical")


# ---------- Web server ----------

def build(seconds):
    nodes = {}
    for key, cfg in NODES.items():
        entry = {"name": cfg["name"], "seen": reach[key]["seen"]}
        try:
            if reach[key]["fails"]:  # a frozen node must not slow the page down
                raise ConnectionError
            entry.update(collect(key, seconds), online=True)
        except Exception:
            entry["online"] = False
        nodes[key] = entry
    with lock:
        recent = events[-8:][::-1]
    svc, sec, lnk = services(), dict(security), link_summary()
    if nodes["pi"]["online"]:
        svc += pool.map(pi_service, PI_SERVICES)
    return {"now": int(time.time()), "range": seconds, "nodes": nodes, "services": svc,
            "events": recent, "link": lnk, "security": sec, "limits": LIMITS,
            "alerts": find_alerts(nodes, svc, sec, lnk)}


build_lock = threading.Lock()


def snapshot(seconds):
    with build_lock:  # several open tabs share one collection
        hit = cache.get(seconds)
        if not hit or time.time() - hit[0] > CACHE_SECONDS:
            hit = (time.time(), json.dumps(build(seconds)).encode())
            cache[seconds] = hit
        return hit[1]


class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        url = urlparse(self.path)
        if url.path == "/":
            return self.reply(200, "text/html; charset=utf-8", (HERE / "index.html").read_bytes())
        if url.path == "/api/summary":
            try:
                seconds = int(parse_qs(url.query).get("range", ["21600"])[0])
            except ValueError:
                seconds = 0
            if seconds not in RANGES:
                return self.reply(400, "text/plain", b"bad range")
            return self.reply(200, "application/json", snapshot(seconds))
        self.reply(404, "text/plain", b"not found")

    def reply(self, code, ctype, body):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass


if __name__ == "__main__":
    threading.Thread(target=watch, daemon=True).start()
    threading.Thread(target=follow_ssh_log, daemon=True).start()
    threading.Thread(target=watch_security, daemon=True).start()
    # localhost only: Tailscale is the one way in
    ThreadingHTTPServer(("127.0.0.1", PORT), Handler).serve_forever()
