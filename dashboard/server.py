#!/usr/bin/env python3
"""Small read-only dashboard for ops-pi and prod-vm. Standard library only.

Reads both Netdata agents over localhost (the Pi arrives through an SSH reverse
tunnel), and keeps a log of when a node stops answering.
"""
import json
import os
import subprocess
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, quote, urlparse
from urllib.request import urlopen

HERE = Path(__file__).resolve().parent
PORT = int(os.environ.get("DASH_PORT", "8600"))
EVENTS_FILE = Path(os.environ.get("STATE_DIRECTORY", str(HERE))) / "events.json"
SERVICES = os.environ.get(
    "DASH_SERVICES", "infra-dashboard netdata tailscaled cron ssh").split()
RANGES = {3600, 21600, 86400, 604800}
POINTS = 180
CACHE_SECONDS = 10
WATCH_SECONDS = 30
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
reach = {k: {"up": None, "fails": 0, "seen": None} for k in NODES}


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


def collect(node, seconds):
    jobs = {
        "cpu": ("system.cpu", seconds, POINTS),
        "avail": ("mem.available", seconds, POINTS),
        "wait": ("system.io_some_pressure", seconds, POINTS),
        "net": ("system.net", seconds, POINTS),
        "ram": ("system.ram", 60, 1),
        "disk": ("disk_space./", 120, 1),
        "uptime": ("system.uptime", 60, 1),
        "clock": ("system.clock_sync_state", 120, 1),
    }
    if NODES[node]["temp"]:
        jobs["temp"] = (NODES[node]["temp"], seconds, POINTS)
    futures = {k: pool.submit(series, node, *a) for k, a in jobs.items()}
    alarms = pool.submit(get, node, "/api/v1/alarms?active")
    raw = {}
    for key, f in futures.items():
        try:
            raw[key] = f.result(timeout=15)
        except Exception:  # one missing chart must not blank the page
            raw[key] = []
    if not raw["cpu"]:
        raise ConnectionError("no data")

    ram = total(last(raw["ram"]))
    disk = last(raw["disk"])
    temp = last(raw.get("temp", []))
    # iowait is time spent waiting, not working, so it is not counted as busy
    cpu = [[t, total(d, skip=("iowait", "idle"))] for t, d in raw["cpu"]]
    mem = [[t, 100 * (1 - d["avail"] / ram) if ram and d.get("avail") is not None else None]
           for t, d in raw["avail"]]
    try:
        active = [{"level": a["status"], "text": a["summary"]}
                  for a in alarms.result(timeout=10)["alarms"].values()]
    except Exception:
        active = None
    space = disk.get("used", 0) + disk.get("avail", 0)
    return {
        "charts": {
            "cpu": cpu, "mem": mem,
            "wait": [[t, d.get("some 10")] for t, d in raw["wait"]],
            "net": [[t, total(d)] for t, d in raw["net"]],
            "temp": [[t, d.get("input")] for t, d in raw.get("temp", [])],
        },
        "uptime": last(raw["uptime"]).get("uptime"),
        "clock_synced": None if not raw["clock"] or last(raw["clock"]).get("state") is None
        else last(raw["clock"])["state"] >= 1,
        "temp": temp.get("input"),
        "ram_mib": ram,
        "disk_pct": 100 * disk["used"] / space if space else None,
        "disk_free_gib": disk.get("avail"),
        "alerts": active,
    }


def services():
    try:
        out = subprocess.run(
            ["systemctl", "show", *SERVICES, "-p", "Id,LoadState,ActiveState,SubState,NRestarts"],
            capture_output=True, text=True, timeout=5).stdout
    except Exception:
        return []
    rows = []
    for block in out.strip().split("\n\n"):
        p = dict(line.split("=", 1) for line in block.splitlines() if "=" in line)
        if p.get("LoadState") == "loaded":
            rows.append({"name": p["Id"].removesuffix(".service"), "active": p["ActiveState"],
                         "sub": p["SubState"], "restarts": int(p.get("NRestarts") or 0)})
    return rows


def load_events():
    try:
        return json.loads(EVENTS_FILE.read_text())
    except (OSError, ValueError):
        return []


events = load_events()


def record(node, kind, when):
    with lock:
        events.append({"t": int(when), "node": node, "kind": kind})
        del events[:-200]
        tmp = EVENTS_FILE.with_suffix(".tmp")
        tmp.write_text(json.dumps(events))
        tmp.replace(EVENTS_FILE)


def watch():
    """Log an event whenever a node stops or starts answering."""
    for node in NODES:
        past = [e["kind"] for e in events if e["node"] == node]
        if past:
            reach[node]["up"] = past[-1] == "up"
    while True:
        for node, r in reach.items():
            try:
                get(node, "/api/v1/data?chart=system.uptime&after=-5&points=1&format=json")
                if r["up"] is False:
                    record(node, "up", time.time())
                r.update(up=True, fails=0, seen=int(time.time()))
            except Exception:
                r["fails"] += 1
                if r["fails"] == FAILS_BEFORE_DOWN and r["up"] is not False:
                    record(node, "down", r["seen"] or time.time())
                    r["up"] = False
        time.sleep(WATCH_SECONDS)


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
        recent = events[-12:][::-1]
    return {"now": int(time.time()), "range": seconds, "nodes": nodes,
            "services": services(), "events": recent}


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
    # localhost only: Tailscale is the one way in
    ThreadingHTTPServer(("127.0.0.1", PORT), Handler).serve_forever()
