#!/usr/bin/env python3
"""netmon lightweight VPS monitor probe (Python stdlib + SQLite3)."""

import json
import os
import platform
import re
import shutil
import sqlite3
import subprocess
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
TOKEN = os.environ.get("NETMON_TOKEN", "change-me")
PORT = int(os.environ.get("NETMON_PORT", "8899"))
DB_PATH = os.environ.get("NETMON_DB", os.path.join(BASE_DIR, "data.db"))
PING_TARGET = "119.29.29.29"
SAMPLE_INTERVAL = 3
RAW_RETENTION = 36 * 3600       # 原始 3 秒采样保留 36 小时
AGG_RETENTION = 35 * 86400      # 分钟聚合数据保留 35 天


def parse_quota_gb():
    raw = os.environ.get("NETMON_QUOTA_GB", "600").strip()
    try:
        val = float(raw)
        return max(0.0, val)
    except ValueError:
        return 600.0


QUOTA_GB = parse_quota_gb()


def detect_iface():
    env_iface = os.environ.get("NETMON_IFACE", "").strip()
    if env_iface:
        return env_iface
    # 优先从默认路由查找出口网卡
    try:
        with open("/proc/net/route", "r", encoding="utf-8") as f:
            next(f, None)
            for line in f:
                parts = line.split()
                if len(parts) >= 2 and parts[1] == "00000000":
                    return parts[0]
    except OSError:
        pass
    # 兜底：从 /proc/net/dev 选 eth0 或第一个非 lo 网卡
    candidates = []
    try:
        with open("/proc/net/dev", "r", encoding="utf-8") as f:
            for line in f:
                if ":" not in line:
                    continue
                name = line.split(":", 1)[0].strip()
                if name and name != "lo":
                    candidates.append(name)
    except OSError:
        pass
    if "eth0" in candidates:
        return "eth0"
    return candidates[0] if candidates else "eth0"


IFACE = detect_iface()


def read_os_name():
    try:
        with open("/etc/os-release", "r", encoding="utf-8") as f:
            for line in f:
                if line.startswith("PRETTY_NAME="):
                    return line.split("=", 1)[1].strip().strip('"')
    except OSError:
        pass
    return f"{platform.system()} {platform.release()}"


def read_meminfo():
    mi = {}
    with open("/proc/meminfo", "r", encoding="utf-8") as f:
        for line in f:
            parts = line.split()
            if len(parts) >= 2:
                mi[parts[0].rstrip(":")] = int(parts[1])
    total = mi.get("MemTotal", 0)
    if "MemAvailable" in mi:
        avail = mi["MemAvailable"]
    else:
        avail = mi.get("MemFree", 0) + mi.get("Buffers", 0) + mi.get("Cached", 0)
    return total, avail


def get_sys_spec():
    mem_total_kb, _ = read_meminfo()
    du = shutil.disk_usage("/")
    return {
        "os": read_os_name(),
        "kernel": os.uname().release,
        "cpu_cores": os.cpu_count() or 1,
        "mem_total_mb": round(mem_total_kb / 1024),
        "disk_total_gb": round(du.total / 1073741824, 1),
        "iface": IFACE,
        "ping_target": PING_TARGET,
        "quota_gb": QUOTA_GB,
    }


SYS_SPEC = get_sys_spec()


def init_db(conn):
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA synchronous=NORMAL")
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS samples (
            t INTEGER PRIMARY KEY,
            down REAL, up REAL, ping REAL,
            cpu REAL, mem REAL, disk REAL, dfree REAL,
            load1 REAL, load5 REAL, load15 REAL,
            uptime INTEGER, conn INTEGER, rx INTEGER, tx INTEGER
        )
        """
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS samples_1m (
            t INTEGER PRIMARY KEY,
            down REAL, up REAL, ping REAL,
            cpu REAL, mem REAL, disk REAL, dfree REAL,
            load1 REAL, load5 REAL, load15 REAL,
            uptime INTEGER, conn INTEGER, rx INTEGER, tx INTEGER
        )
        """
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS monthly_traffic (
            month TEXT PRIMARY KEY,
            rx INTEGER NOT NULL DEFAULT 0,
            tx INTEGER NOT NULL DEFAULT 0
        )
        """
    )
    conn.commit()


_db_local = threading.local()


def get_reader_conn():
    conn = getattr(_db_local, "conn", None)
    if conn is None:
        conn = sqlite3.connect(DB_PATH, timeout=5)
        conn.row_factory = sqlite3.Row
        _db_local.conn = conn
    return conn


def row_to_dict(r):
    return {
        "t": r["t"],
        "down": r["down"],
        "up": r["up"],
        "ping": r["ping"],
        "cpu": r["cpu"],
        "mem": r["mem"],
        "disk": r["disk"],
        "dfree": r["dfree"],
        "load": [r["load1"], r["load5"], r["load15"]],
        "uptime": r["uptime"],
        "conn": r["conn"],
        "rx": r["rx"],
        "tx": r["tx"],
    }


def net_bytes():
    prefix = f"{IFACE}:"
    try:
        with open("/proc/net/dev", "r", encoding="utf-8") as f:
            for line in f:
                if line.strip().startswith(prefix):
                    p = line.split(":", 1)[1].split()
                    return int(p[0]), int(p[8])
    except (OSError, ValueError, IndexError):
        pass
    return 0, 0


_ping_lock = threading.Lock()
_latest_ping = None
_PING_RE_RTT = re.compile(r"(?:rtt|round-trip)[^=]*=\s*[\d.]+/([\d.]+)/")
_PING_RE_TIME = re.compile(r"time[=<]\s*([\d.]+)\s*ms")


def do_ping():
    try:
        out = subprocess.check_output(
            ["ping", "-c", "1", "-W", "2", PING_TARGET],
            text=True,
            stderr=subprocess.DEVNULL,
            timeout=5,
        )
        m = _PING_RE_RTT.search(out) or _PING_RE_TIME.search(out)
        if m:
            return round(float(m.group(1)), 1)
    except Exception:
        pass
    return None


def ping_loop():
    global _latest_ping
    while True:
        val = do_ping()
        with _ping_lock:
            _latest_ping = val
        time.sleep(SAMPLE_INTERVAL)


def get_ping():
    with _ping_lock:
        return _latest_ping


def cpu_times():
    with open("/proc/stat", "r", encoding="utf-8") as f:
        v = [int(x) for x in f.readline().split()[1:]]
    idle = v[3] + (v[4] if len(v) > 4 else 0)
    return idle, sum(v)


def sysinfo(pcpu):
    total_kb, avail_kb = read_meminfo()
    mem = round((1 - avail_kb / total_kb) * 100, 1) if total_kb > 0 else 0.0
    du = shutil.disk_usage("/")
    with open("/proc/loadavg", "r", encoding="utf-8") as f:
        load = [float(x) for x in f.read().split()[:3]]
    with open("/proc/uptime", "r", encoding="utf-8") as f:
        upt = int(float(f.read().split()[0]))
    conn_cnt = 0
    for path in ("/proc/net/tcp", "/proc/net/tcp6", "/proc/net/udp", "/proc/net/udp6"):
        try:
            with open(path, "r", encoding="utf-8") as f:
                conn_cnt += max(0, sum(1 for _ in f) - 1)
        except OSError:
            pass
    idle, total = cpu_times()
    cpu = None
    if pcpu:
        di, dt = idle - pcpu[0], total - pcpu[1]
        if dt > 0:
            cpu = round((1 - di / dt) * 100, 1)
    return (
        cpu,
        (idle, total),
        mem,
        round(du.used / du.total * 100, 1) if du.total > 0 else 0.0,
        round(du.free / 1073741824, 1),
        load,
        upt,
        conn_cnt,
    )


def aggregate_and_prune(conn, now_ts):
    # 将已完成分钟的原始数据聚合进 samples_1m
    cur_min = (now_ts // 60) * 60
    start_min = cur_min - 3600
    conn.execute(
        """
        INSERT OR REPLACE INTO samples_1m (
            t, down, up, ping, cpu, mem, disk, dfree,
            load1, load5, load15, uptime, conn, rx, tx
        )
        SELECT
            (t / 60) * 60 AS m,
            ROUND(AVG(down), 1), ROUND(AVG(up), 1), ROUND(AVG(ping), 1),
            ROUND(AVG(cpu), 1), ROUND(AVG(mem), 1),
            ROUND(AVG(disk), 1), ROUND(MIN(dfree), 1),
            ROUND(AVG(load1), 2), ROUND(AVG(load5), 2), ROUND(AVG(load15), 2),
            MAX(uptime), MAX(conn), MAX(rx), MAX(tx)
        FROM samples
        WHERE t >= ? AND t < ?
        GROUP BY m
        """,
        (start_min, cur_min),
    )
    conn.execute("DELETE FROM samples WHERE t < ?", (now_ts - RAW_RETENTION,))
    conn.execute("DELETE FROM samples_1m WHERE t < ?", (now_ts - AGG_RETENTION,))


def sample_loop():
    os.makedirs(os.path.dirname(DB_PATH) or ".", exist_ok=True)
    conn = sqlite3.connect(DB_PATH, timeout=10)
    init_db(conn)

    prx, ptx = net_bytes()
    pt = time.time()
    pcpu = None
    with open("/proc/uptime", "r", encoding="utf-8") as f:
        prev_upt = int(float(f.read().split()[0]))
    tick = 0

    while True:
        time.sleep(SAMPLE_INTERVAL)
        rx, tx = net_bytes()
        now = time.time()
        dt = max(0.1, now - pt)
        now_ts = int(now)
        cpu, pcpu, mem, disk, dfree, load, upt, conn_cnt = sysinfo(pcpu)

        # 处理重启/网卡计数重置，避免流量增量出现负数
        if upt < prev_upt:
            drx, dtx = rx, tx
        else:
            drx = rx - prx if rx >= prx else 0
            dtx = tx - ptx if tx >= ptx else 0

        down_kbs = round(drx / dt / 1024, 1)
        up_kbs = round(dtx / dt / 1024, 1)
        ping_val = get_ping()

        month = time.strftime("%Y-%m", time.localtime(now))
        try:
            conn.execute(
                """
                INSERT OR REPLACE INTO samples (
                    t, down, up, ping, cpu, mem, disk, dfree,
                    load1, load5, load15, uptime, conn, rx, tx
                ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                """,
                (
                    now_ts, down_kbs, up_kbs, ping_val,
                    cpu, mem, disk, dfree,
                    load[0], load[1], load[2],
                    upt, conn_cnt, rx, tx,
                ),
            )
            conn.execute(
                """
                INSERT INTO monthly_traffic (month, rx, tx) VALUES (?, ?, ?)
                ON CONFLICT(month) DO UPDATE SET rx = rx + excluded.rx, tx = tx + excluded.tx
                """,
                (month, drx, dtx),
            )
            tick += 1
            if tick % 20 == 0:
                aggregate_and_prune(conn, now_ts)
            conn.commit()
        except sqlite3.Error:
            pass

        prx, ptx, pt, prev_upt = rx, tx, now, upt


def query_bucketed(conn, table, since_ts, bucket_sec):
    sql = f"""
        SELECT
            MAX(t) AS t,
            ROUND(AVG(down), 1) AS down,
            ROUND(AVG(up), 1) AS up,
            ROUND(AVG(ping), 1) AS ping,
            ROUND(AVG(cpu), 1) AS cpu,
            ROUND(AVG(mem), 1) AS mem,
            ROUND(AVG(disk), 1) AS disk,
            ROUND(MIN(dfree), 1) AS dfree,
            ROUND(AVG(load1), 2) AS load1,
            ROUND(AVG(load5), 2) AS load5,
            ROUND(AVG(load15), 2) AS load15,
            MAX(uptime) AS uptime,
            ROUND(AVG(conn)) AS conn,
            MAX(rx) AS rx,
            MAX(tx) AS tx
        FROM {table}
        WHERE t >= ?
        GROUP BY (t / ?)
        ORDER BY t ASC
    """
    return [row_to_dict(r) for r in conn.execute(sql, (since_ts, bucket_sec)).fetchall()]


def query_range(conn, range_name):
    now_ts = int(time.time())
    if range_name == "live":
        rows = conn.execute(
            "SELECT * FROM samples WHERE t >= ? ORDER BY t ASC",
            (now_ts - 330,),
        ).fetchall()
        return [row_to_dict(r) for r in rows]

    cfg = {
        "1d": (86400, 300),        # 5 分钟桶，最多 ~288 点
        "7d": (7 * 86400, 1800),   # 30 分钟桶，最多 ~336 点
        "30d": (30 * 86400, 7200), # 2 小时桶，最多 ~360 点
    }
    span, bucket = cfg[range_name]
    since_ts = now_ts - span
    cnt = conn.execute("SELECT COUNT(*) FROM samples_1m WHERE t >= ?", (since_ts,)).fetchone()[0]
    table = "samples_1m" if cnt >= 2 else "samples"
    out = query_bucketed(conn, table, since_ts, bucket) if cnt >= 2 else [
        row_to_dict(r)
        for r in conn.execute(
            "SELECT * FROM samples WHERE t >= ? ORDER BY t ASC",
            (since_ts,),
        ).fetchall()
    ]
    # 保证最后一条是最新原始采样，顶部状态栏和卡片始终实时
    latest = conn.execute("SELECT * FROM samples ORDER BY t DESC LIMIT 1").fetchone()
    if latest and (not out or latest["t"] > out[-1]["t"]):
        out.append(row_to_dict(latest))
    return out


def query_legacy(conn, last_n, step):
    if last_n <= 3600:
        rows = conn.execute(
            "SELECT * FROM samples ORDER BY t DESC LIMIT ?",
            (last_n,),
        ).fetchall()
        rows.reverse()
        return [row_to_dict(r) for r in rows[::step]]
    since_ts = int(time.time()) - last_n * SAMPLE_INTERVAL
    bucket = max(60, step * SAMPLE_INTERVAL)
    cnt = conn.execute("SELECT COUNT(*) FROM samples_1m WHERE t >= ?", (since_ts,)).fetchone()[0]
    table = "samples_1m" if cnt >= 2 else "samples"
    return query_bucketed(conn, table, since_ts, bucket)


def query_info(conn):
    month = time.strftime("%Y-%m", time.localtime())
    row = conn.execute(
        "SELECT rx, tx FROM monthly_traffic WHERE month = ?",
        (month,),
    ).fetchone()
    info = dict(SYS_SPEC)
    info["month"] = month
    info["month_rx"] = row["rx"] if row else 0
    info["month_tx"] = row["tx"] if row else 0
    return info


HTML = """<!doctype html><meta charset=utf-8><meta name=viewport content='width=device-width,initial-scale=1'>
<title>节点监控</title><body style='font-family:sans-serif;margin:16px;background:#111;color:#eee'>
<h2>节点监控</h2><div id=info>加载中…</div><canvas id=c width=900 height=320 style='width:100%;background:#1a1a1a'></canvas>
<p style='color:#999'>蓝=下载 KB/s，绿=上传 KB/s，每 3 秒刷新，显示最近 5 分钟</p>
<script>
async function draw(){let r=await fetch('data.json?range=live');let last=await r.json();
let cur=last[last.length-1]||{};document.getElementById('info').textContent=
'当前 下载 '+(cur.down??'-')+' KB/s · 上传 '+(cur.up??'-')+' KB/s · 延迟 '+(cur.ping??'-')+' ms';
let c=document.getElementById('c'),x=c.getContext('2d');x.clearRect(0,0,900,320);
let max=Math.max(100,...last.map(p=>Math.max(p.down,p.up)));
for(let [k,col] of [['down','#4da3ff'],['up','#4dff88']]){x.strokeStyle=col;x.beginPath();
last.forEach((p,i)=>{let px=i/(Math.max(1,last.length-1))*880+10,py=300-p[k]/max*280;i?x.lineTo(px,py):x.moveTo(px,py)});x.stroke()}
x.fillStyle='#999';x.fillText('峰值 '+Math.round(max)+' KB/s',10,16)}
draw();setInterval(draw,3000)</script>"""


class H(BaseHTTPRequestHandler):
    def _send(self, code, body, content_type, extra_headers=None):
        self.send_response(code)
        self.send_header("Content-Type", content_type)
        self.send_header("Access-Control-Allow-Origin", "*")
        if extra_headers:
            for k, v in extra_headers.items():
                self.send_header(k, v)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        parsed = urlparse(self.path)
        path = parsed.path

        if path == "/favicon.ico" or path == f"/{TOKEN}/favicon.ico":
            self.send_response(204)
            self.end_headers()
            return

        if path == f"/{TOKEN}/" or path == f"/{TOKEN}":
            idx = os.path.join(BASE_DIR, "index.html")
            if os.path.exists(idx):
                with open(idx, "rb") as f:
                    b = f.read()
            else:
                b = HTML.encode("utf-8")
            self._send(200, b, "text/html; charset=utf-8", {"Cache-Control": "no-store"})
            return

        if path == f"/{TOKEN}/info.json":
            conn = get_reader_conn()
            b = json.dumps(query_info(conn), ensure_ascii=False).encode("utf-8")
            self._send(200, b, "application/json; charset=utf-8", {"Cache-Control": "no-store"})
            return

        if path == f"/{TOKEN}/data.json":
            qs = parse_qs(parsed.query)
            conn = get_reader_conn()
            rng = qs.get("range", [""])[0]
            if rng in ("live", "1d", "7d", "30d"):
                data = query_range(conn, rng)
            else:
                try:
                    last_n = int(qs.get("last", ["110"])[0] or 110)
                    step = int(qs.get("step", ["1"])[0] or 1)
                except ValueError:
                    self._send(400, b'{"error":"invalid parameters"}', "application/json")
                    return
                last_n = max(1, min(900000, last_n))
                step = max(1, min(10000, step))
                data = query_legacy(conn, last_n, step)
            b = json.dumps(data, separators=(",", ":")).encode("utf-8")
            self._send(200, b, "application/json", {"Cache-Control": "no-store"})
            return

        self.send_response(404)
        self.end_headers()

    def log_message(self, *args):
        pass


def main():
    os.makedirs(os.path.dirname(DB_PATH) or ".", exist_ok=True)
    conn = sqlite3.connect(DB_PATH, timeout=10)
    init_db(conn)
    conn.close()

    threading.Thread(target=ping_loop, daemon=True).start()
    threading.Thread(target=sample_loop, daemon=True).start()
    ThreadingHTTPServer(("0.0.0.0", PORT), H).serve_forever()


if __name__ == "__main__":
    main()
