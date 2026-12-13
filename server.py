#!/usr/bin/env python3
"""Pi dashboard server. Standard library only, no pip installs needed.

Serves index.html, proxies stock + weather data (cached), and stores the
to-do list in todos.json so it survives reboots.
"""
import json
import re
import shutil
import subprocess
import threading
import time
import urllib.parse
import urllib.error
import urllib.request
import uuid
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

BASE = Path(__file__).parent
CONFIG = json.loads((BASE / "config.json").read_text())
TODO_FILE = BASE / "todos.json"
UA = {"User-Agent": "Mozilla/5.0 (X11; Linux aarch64) pi-dashboard"}

todo_lock = threading.Lock()
cache = {}


def fetch_json(url):
    req = urllib.request.Request(url, headers=UA)
    with urllib.request.urlopen(req, timeout=10) as r:
        return json.load(r)


def cached(key, ttl, fn):
    """Return fresh data, or the last good data if the network call fails."""
    hit = cache.get(key)
    now = time.time()
    if hit and now - hit[0] < ttl:
        return hit[1]
    try:
        value = fn()
    except Exception as exc:  # network hiccup: fall back to stale data
        if hit:
            return hit[1]
        return {"error": str(exc)}
    cache[key] = (now, value)
    return value


# ---------- stocks ----------
YF = "https://query1.finance.yahoo.com/v8/finance/chart/"
DEFAULT_NAMES = {"^GSPC": "S&P 500", "^DJI": "Dow", "^IXIC": "Nasdaq", "BTC-USD": "Bitcoin"}
# chart timeline buttons: key -> (Yahoo range, Yahoo interval)
RANGES = {"1d": ("1d", "5m"), "5d": ("5d", "30m"), "1mo": ("1mo", "1h"),
          "6mo": ("6mo", "1d"), "1y": ("1y", "1d"), "5y": ("5y", "1wk")}
RANGE_TTL = {"1d": 60, "5d": 120, "1mo": 300, "6mo": 1800, "1y": 1800, "5y": 3600}


def sym_name(sym):
    return CONFIG.get("names", {}).get(sym) or DEFAULT_NAMES.get(sym, sym)


def layout_rows():
    # "symbol_rows" is a list of rows; fall back to the old flat "symbols" list as one row
    return CONFIG.get("symbol_rows") or [CONFIG.get("symbols", [])]


def thin_idx(n, limit):
    """Indexes that keep at most `limit` evenly spaced points, always including first and last."""
    if n <= limit:
        return list(range(n))
    return [int(i * (n - 1) / (limit - 1)) for i in range(limit)]


def yf_chart(symbol, rng, interval):
    url = "%s%s?interval=%s&range=%s" % (YF, urllib.parse.quote(symbol), interval, rng)
    return fetch_json(url)["chart"]["result"][0]


def series(res):
    """(timestamps, closes) with missing points removed."""
    ts = res.get("timestamp") or []
    cl = ((res.get("indicators") or {}).get("quote") or [{}])[0].get("close") or []
    pairs = [(t, c) for t, c in zip(ts, cl) if c is not None]
    return [p[0] for p in pairs], [p[1] for p in pairs]


def get_quote(symbol):
    res = yf_chart(symbol, "1d", "5m")
    meta = res["meta"]
    _, closes = series(res)
    price = meta["regularMarketPrice"]
    prev = meta.get("previousClose") or meta.get("chartPreviousClose")
    pct = (price - prev) / prev * 100 if prev else 0.0
    return {
        "symbol": symbol,
        "name": sym_name(symbol),
        "price": price,
        "change_pct": pct,
        "spark": [closes[i] for i in thin_idx(len(closes), 60)],
        "prev_close": prev,
        "day_high": meta.get("regularMarketDayHigh"),
        "day_low": meta.get("regularMarketDayLow"),
        "wk52_high": meta.get("fiftyTwoWeekHigh"),
        "wk52_low": meta.get("fiftyTwoWeekLow"),
        "volume": meta.get("regularMarketVolume"),
        "currency": meta.get("currency"),
        "exchange": meta.get("fullExchangeName") or meta.get("exchangeName"),
    }


def safe_quote(sym):
    try:
        return get_quote(sym)
    except Exception:
        return {"symbol": sym, "name": sym_name(sym), "price": None, "change_pct": None, "spark": []}


def build_stocks():
    layout = layout_rows()
    flat = [sym for row in layout for sym in row]
    with ThreadPoolExecutor(max_workers=6) as pool:
        by_sym = dict(zip(flat, pool.map(safe_quote, flat)))
    rows = [[by_sym[sym] for sym in row] for row in layout]
    return {"rows": rows, "updated": int(time.time())}


def safe_chart(args):
    sym, key = args
    try:
        rng, interval = RANGES[key]
        res = yf_chart(sym, rng, interval)
        ts, cl = series(res)
        idx = thin_idx(len(cl), 240)
        prev = res["meta"].get("chartPreviousClose") if key == "1d" else None
        return {"t": [ts[i] for i in idx], "c": [cl[i] for i in idx], "prev": prev}
    except Exception:
        return None


def build_charts(key):
    flat = [sym for row in layout_rows() for sym in row]
    with ThreadPoolExecutor(max_workers=6) as pool:
        results = list(pool.map(safe_chart, [(sym, key) for sym in flat]))
    return {"range": key, "charts": dict(zip(flat, results))}


# ---------- weather ----------
def build_weather():
    w = CONFIG["weather"]
    imperial = w.get("units", "fahrenheit") == "fahrenheit"
    params = {
        "latitude": w["latitude"],
        "longitude": w["longitude"],
        "current": "temperature_2m,apparent_temperature,relative_humidity_2m,weather_code,wind_speed_10m,is_day",
        "daily": "weather_code,temperature_2m_max,temperature_2m_min,precipitation_probability_max,sunrise,sunset",
        "temperature_unit": "fahrenheit" if imperial else "celsius",
        "wind_speed_unit": "mph" if imperial else "kmh",
        "timezone": "auto",
        "forecast_days": 5,
    }
    data = fetch_json("https://api.open-meteo.com/v1/forecast?" + urllib.parse.urlencode(params))
    data["location_name"] = w.get("location_name", "")
    data["wind_unit"] = "mph" if imperial else "km/h"
    return data


# ---------- printer (Moonraker, the API behind Fluidd) ----------
def moon_get(path, timeout=4, raw=False):
    cfg = CONFIG.get("printer") or {}
    headers = dict(UA)
    if cfg.get("api_key"):
        headers["X-Api-Key"] = cfg["api_key"]
    req = urllib.request.Request(cfg["url"].rstrip("/") + path, headers=headers)
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read() if raw else json.load(r)


meta_cache = {}   # G-code filename -> (time fetched, Moonraker file metadata)
thumb_cache = {}  # G-code filename -> Moonraker path of its largest thumbnail


def file_meta(filename):
    """Moonraker's metadata for a G-code file (layer count, layer height, thumbnails...), or None."""
    if not filename or len(filename) > 300:
        return None
    hit = meta_cache.get(filename)
    if hit and time.time() - hit[0] < 300:
        return hit[1]
    try:
        meta = moon_get("/server/files/metadata?filename=" + urllib.parse.quote(filename))["result"]
    except Exception:
        return None
    if len(meta_cache) > 30:
        meta_cache.clear()
    meta_cache[filename] = (time.time(), meta)
    return meta


def thumb_path(filename):
    """Moonraker path of the largest thumbnail embedded in a G-code file, or None."""
    if filename in thumb_cache:
        return thumb_cache[filename]
    meta = file_meta(filename)
    thumbs = (meta or {}).get("thumbnails") or []
    if not thumbs:
        return None
    best = max(thumbs, key=lambda t: t.get("width", 0) * t.get("height", 0))
    folder = filename.rsplit("/", 1)[0] + "/" if "/" in filename else ""
    path = "/server/files/gcodes/" + urllib.parse.quote(folder + best["relative_path"])
    if len(thumb_cache) > 50:
        thumb_cache.clear()
    thumb_cache[filename] = path
    return path


def build_printer():
    cfg = CONFIG.get("printer") or {}
    url = (cfg.get("url") or "").rstrip("/")
    if not url:
        return {"configured": False}
    out = {"configured": True, "online": False, "name": cfg.get("name", "Printer")}
    # Fluidd's web UI normally sits on port 80 of the same machine as Moonraker (:7125)
    out["fluidd_url"] = fluidd_base(cfg)
    try:
        headers = dict(UA)
        if cfg.get("api_key"):
            headers["X-Api-Key"] = cfg["api_key"]
        q = url + "/printer/objects/query?print_stats&display_status&virtual_sdcard&extruder&heater_bed"
        req = urllib.request.Request(q, headers=headers)
        with urllib.request.urlopen(req, timeout=4) as r:
            st = json.load(r)["result"]["status"]
        ps = st.get("print_stats", {})
        progress = (st.get("display_status") or {}).get("progress") or 0
        if not progress:
            progress = (st.get("virtual_sdcard") or {}).get("progress") or 0
        elapsed = ps.get("print_duration") or 0
        remaining = (elapsed / progress - elapsed) if progress > 0.01 else None
        out.update({
            "online": True,
            "state": ps.get("state", "unknown"),
            "filename": ps.get("filename", ""),
            "progress": progress,
            "elapsed": elapsed,
            "remaining": remaining,
            "nozzle": (st.get("extruder") or {}).get("temperature", 0),
            "bed": (st.get("heater_bed") or {}).get("temperature", 0),
        })
        fn = ps.get("filename", "")
        if fn and ps.get("state") in ("printing", "paused", "complete") and thumb_path(fn):
            out["thumb"] = "/api/printer/thumb?f=" + urllib.parse.quote(fn)
    except Exception:
        pass
    return out


def moon_post(path, body=None, timeout=10):
    cfg = CONFIG.get("printer") or {}
    headers = dict(UA)
    headers["Content-Type"] = "application/json"
    if cfg.get("api_key"):
        headers["X-Api-Key"] = cfg["api_key"]
    data = json.dumps(body or {}).encode()
    req = urllib.request.Request(cfg["url"].rstrip("/") + path, data=data, headers=headers, method="POST")
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.load(r)


# ---------- printer controls ----------
# Used when Fluidd has no presets saved (or can't be reached). Override with "presets" under "printer" in config.json.
DEFAULT_PRESETS = [
    {"name": "PLA", "extruder": 210, "heater_bed": 60},
    {"name": "PETG", "extruder": 240, "heater_bed": 80},
    {"name": "ABS", "extruder": 250, "heater_bed": 100},
    {"name": "ASA", "extruder": 260, "heater_bed": 105},
    {"name": "TPU", "extruder": 225, "heater_bed": 50},
]
HEATER_RE = re.compile(r"^(extruder\d*|heater_bed|heater_generic [\w-]+|temperature_fan [\w-]+)$")


def heater_cmd(name, target):
    target = max(0.0, min(float(target), 400.0))
    if name.startswith("temperature_fan "):
        return "SET_TEMPERATURE_FAN_TARGET TEMPERATURE_FAN=%s TARGET=%g" % (name.split(" ", 1)[1], target)
    return "SET_HEATER_TEMPERATURE HEATER=%s TARGET=%g" % (name.split(" ", 1)[-1], target)


def fluidd_presets():
    """Temperature presets saved in Fluidd (Moonraker database), as {name, heaters{}, gcode}."""
    try:
        raw = moon_get("/server/database/item?namespace=fluidd&key=uiSettings.dashboard.tempPresets")["result"]["value"]
    except Exception:
        return None
    out = []
    for p in raw if isinstance(raw, list) else []:
        heaters = {}
        for name, v in ((p or {}).get("values") or {}).items():
            if isinstance(v, dict) and v.get("active", True) and v.get("value") is not None and HEATER_RE.match(name):
                heaters[name] = v["value"]
        if p.get("name") and (heaters or p.get("gcode")):
            out.append({"name": str(p["name"])[:40], "heaters": heaters, "gcode": p.get("gcode") or ""})
    return out


def temp_presets():
    hit = cache.get("presets")
    if hit and time.time() - hit[0] < 60:
        return hit[1]
    cfg = CONFIG.get("printer") or {}
    presets = None if cfg.get("presets") else fluidd_presets()
    source = "fluidd"
    if not presets:
        source = "config" if cfg.get("presets") else "default"
        presets = [{"name": p["name"], "gcode": p.get("gcode", ""),
                    "heaters": {k: v for k, v in p.items() if HEATER_RE.match(k)}}
                   for p in (cfg.get("presets") or DEFAULT_PRESETS)]
    cache["presets"] = (time.time(), (presets, source))
    return presets, source


def power_target():
    """What Power off does: a Moonraker power device if one exists (or is named in config), else shut down the host."""
    cfg = CONFIG.get("printer") or {}
    if cfg.get("power_device"):
        return {"device": cfg["power_device"]}
    hit = cache.get("power")
    if hit and time.time() - hit[0] < 300:
        return hit[1]
    try:
        devs = moon_get("/machine/device_power/devices")["result"]["devices"]
        info = {"device": devs[0]["device"]} if devs else {"device": None}
    except Exception:
        info = {"device": None}
    cache["power"] = (time.time(), info)
    return info


def printer_action(action):
    gcode = {"home": "G28", "qgl": "QUAD_GANTRY_LEVEL"}
    if action in gcode:
        # Moonraker answers once the move is finished, so allow a few minutes
        moon_post("/printer/gcode/script", {"script": gcode[action]}, timeout=600)
    elif action == "cancel":
        moon_post("/printer/print/cancel")
    elif action == "power_off":
        dev = power_target().get("device")
        if dev:
            moon_post("/machine/device_power/device?device=%s&action=off" % urllib.parse.quote(dev))
        else:
            moon_post("/machine/shutdown")
    else:
        raise ValueError("unknown action")


def printer_preheat(name):
    presets, _ = temp_presets()
    if name == "__cooldown__":
        heaters = {"extruder": 0, "heater_bed": 0}
        gcode = ""
    else:
        p = next((p for p in presets if p["name"] == name), None)
        if not p:
            raise ValueError("unknown preset")
        heaters, gcode = p["heaters"], p.get("gcode") or ""
    lines = [heater_cmd(k, v) for k, v in heaters.items()]
    if gcode:
        lines.append(gcode)
    if lines:
        moon_post("/printer/gcode/script", {"script": "\n".join(lines)}, timeout=30)


def fluidd_base(cfg):
    u = urllib.parse.urlsplit((cfg.get("url") or "").rstrip("/"))
    return cfg.get("fluidd_url") or "%s://%s" % (u.scheme, u.hostname)


def temp_sensor_names():
    """Extra temperature objects Klipper reports (chamber, MCU, Pi...), cached for 5 minutes."""
    hit = cache.get("printer_objects")
    if hit and time.time() - hit[0] < 300:
        return hit[1]
    try:
        names = moon_get("/printer/objects/list")["result"]["objects"]
    except Exception:
        return []
    out = [n for n in names if n.startswith(("temperature_sensor ", "temperature_fan ", "heater_generic "))]
    cache["printer_objects"] = (time.time(), out)
    cache["has_qgl"] = "quad_gantry_level" in names
    return out


def webcam_info():
    """Where the browser can load the webcam from. Uses Moonraker's webcam list, else guesses /webcam/."""
    cfg = CONFIG.get("printer") or {}
    hit = cache.get("webcam")
    if hit and time.time() - hit[0] < 300:
        return hit[1]
    base = fluidd_base(cfg).rstrip("/") + "/"
    absolute = lambda u: urllib.parse.urljoin(base, u) if u else ""
    if cfg.get("webcam_url"):
        info = {"stream": cfg["webcam_url"], "snapshot": cfg.get("webcam_snapshot_url", ""),
                "service": "mjpegstreamer", "rotation": 0, "flip_h": False, "flip_v": False}
    else:
        try:
            cams = moon_get("/server/webcams/list")["result"]["webcams"]
        except Exception:
            cams = None
        cam = next((c for c in (cams or []) if c.get("enabled", True)), None)
        if cam:
            info = {"stream": absolute(cam.get("stream_url")), "snapshot": absolute(cam.get("snapshot_url")),
                    "service": cam.get("service", ""), "rotation": int(cam.get("rotation") or 0),
                    "flip_h": bool(cam.get("flip_horizontal")), "flip_v": bool(cam.get("flip_vertical"))}
        else:
            info = {"stream": absolute("/webcam/?action=stream"), "snapshot": absolute("/webcam/?action=snapshot"),
                    "service": "mjpegstreamer", "rotation": 0, "flip_h": False, "flip_v": False}
        if cams is None:
            return info  # Moonraker didn't answer: don't cache the guess
    cache["webcam"] = (time.time(), info)
    return info


def public_webcam():
    """Webcam settings for the browser. The stream and snapshot always go through this Pi,
    so remote viewers only need to reach the Pi, never the printer or the rest of the network."""
    info = webcam_info()
    return {"stream": "/api/printer/cam/stream" if info.get("stream") else "",
            "snapshot": "/api/printer/cam/snapshot" if info.get("snapshot") else "",
            "service": info.get("service", ""), "rotation": info.get("rotation", 0),
            "flip_h": info.get("flip_h", False), "flip_v": info.get("flip_v", False)}


CAM_SLOTS = threading.BoundedSemaphore(4)   # at most 4 live webcam streams at once
SNAPSHOT_MAX = 10 * 1024 * 1024


def build_printer_detail():
    """Everything the Printer page shows. build_printer() stays small for the home-page card."""
    cfg = CONFIG.get("printer") or {}
    if not (cfg.get("url") or "").strip():
        return {"configured": False}
    out = {"configured": True, "online": False, "name": cfg.get("name", "Printer"),
           "fluidd_url": fluidd_base(cfg)}
    try:
        sensors = temp_sensor_names()
        objs = ["print_stats", "display_status", "virtual_sdcard", "extruder", "heater_bed",
                "toolhead", "gcode_move", "fan", "idle_timeout"] + sensors
        st = moon_get("/printer/objects/query?" + "&".join(urllib.parse.quote(o) for o in objs))["result"]["status"]
    except Exception:
        return out
    ps = st.get("print_stats") or {}
    state = ps.get("state", "unknown")
    fn = ps.get("filename", "")
    active = state in ("printing", "paused")
    progress = (st.get("display_status") or {}).get("progress") or (st.get("virtual_sdcard") or {}).get("progress") or 0
    elapsed = ps.get("print_duration") or 0
    remaining = (elapsed / progress - elapsed) if progress > 0.01 else None
    meta = file_meta(fn) if fn else None
    meta = meta or {}

    # layer: prefer what the slicer reports to Klipper, else work it out from Z height
    info = ps.get("info") or {}
    z = ((st.get("gcode_move") or {}).get("gcode_position") or [0, 0, 0, 0])[2]
    lh = meta.get("layer_height")
    fl = meta.get("first_layer_height") or lh
    total = info.get("total_layer") or meta.get("layer_count")
    if not total and lh and meta.get("object_height"):
        total = int(round((meta["object_height"] - fl) / lh)) + 1
    cur, estimated = info.get("current_layer"), False
    if cur is None and active and lh and z and z > 0:
        cur, estimated = max(1, int(round((z - fl) / lh)) + 1), True
        if total:
            cur = min(cur, total)
    if state == "complete" and total:
        cur, estimated = total, False

    extra = []
    for name in sensors:
        s = st.get(name) or {}
        if s.get("temperature") is not None:
            extra.append({"name": name.split(" ", 1)[1].replace("_", " ").title(),
                          "temp": s["temperature"], "target": s.get("target")})
    gm, th = st.get("gcode_move") or {}, st.get("toolhead") or {}
    ex, bed = st.get("extruder") or {}, st.get("heater_bed") or {}
    out.update({
        "online": True, "state": state, "filename": fn, "message": ps.get("message", ""),
        "idle_state": (st.get("idle_timeout") or {}).get("state", ""),
        "progress": progress, "elapsed": elapsed, "remaining": remaining,
        "eta": int(time.time() + remaining) if remaining is not None and active else None,
        "filament_used_m": (ps.get("filament_used") or 0) / 1000,
        "layer": {"current": cur, "total": total, "estimated": estimated},
        "z": z,
        "nozzle": {"temp": ex.get("temperature", 0), "target": ex.get("target", 0), "power": ex.get("power", 0)},
        "bed": {"temp": bed.get("temperature", 0), "target": bed.get("target", 0), "power": bed.get("power", 0)},
        "sensors": extra,
        "speed_pct": round((gm.get("speed_factor") or 1) * 100),
        "flow_pct": round((gm.get("extrude_factor") or 1) * 100),
        "fan_pct": round(((st.get("fan") or {}).get("speed") or 0) * 100),
        "position": (th.get("position") or [0, 0, 0, 0])[:3],
        "homed": th.get("homed_axes", ""),
        "meta": {k: meta.get(k) for k in ("layer_height", "slicer", "filament_type", "filament_name",
                                          "estimated_time", "object_height", "filament_total")},
        "webcam": public_webcam(),
        "controls": {
            "qgl": cache.get("has_qgl", True),
            "presets": [p["name"] for p in temp_presets()[0]],
            "power": "device" if power_target().get("device") else "host",
        },
    })
    if fn and state in ("printing", "paused", "complete") and thumb_path(fn):
        out["thumb"] = "/api/printer/thumb?f=" + urllib.parse.quote(fn)
    return out


# ---------- fish feeder (ESP32) ----------
def build_feeder():
    """Status for the ESP32 fish feeder. The Pi fetches it, so the browser only
    ever talks to the Pi (same approach as the printer card)."""
    cfg = CONFIG.get("feeder") or {}
    url = (cfg.get("url") or "").rstrip("/")
    if not url:
        return {"configured": False}
    out = {"configured": True, "online": False, "name": cfg.get("name", "Fish feeder")}
    try:
        req = urllib.request.Request(url + "/status", headers=UA)
        with urllib.request.urlopen(req, timeout=3) as r:
            data = json.load(r)
    except Exception:
        return out  # feeder off or unreachable: card shows "offline"
    if isinstance(data, dict):
        out.update(data)
        out["online"] = True
    return out


# ---------- host Raspberry Pi status ----------
cpu_lock = threading.Lock()
cpu_state = {"idle": None, "total": None, "t": 0.0, "pct": None}


def read_cpu():
    with open("/proc/stat") as f:
        vals = [int(v) for v in f.readline().split()[1:9]]
    return vals[3] + vals[4], sum(vals)  # idle (+ iowait), total


def cpu_percent():
    """CPU use since the previous call (at least 1 s apart; shared by every browser)."""
    with cpu_lock:
        now = time.time()
        if cpu_state["pct"] is not None and now - cpu_state["t"] < 1.0:
            return cpu_state["pct"]
        idle, total = read_cpu()
        if cpu_state["idle"] is None:  # first call: take a short sample
            time.sleep(0.3)
            prev, (idle, total) = (idle, total), read_cpu()
        else:
            prev = (cpu_state["idle"], cpu_state["total"])
        dt, di = total - prev[1], idle - prev[0]
        pct = max(0, min(100, round(100 * (1 - di / dt)))) if dt > 0 else 0
        cpu_state.update(idle=idle, total=total, t=now, pct=pct)
        return pct


def cpu_temp():
    try:
        return int(Path("/sys/class/thermal/thermal_zone0/temp").read_text()) / 1000
    except Exception:
        return None


def parse_nmcli(text):
    """Active network from `nmcli -t -f IN-USE,SSID,SIGNAL dev wifi` (':' inside an SSID is escaped as '\\:')."""
    for line in text.splitlines():
        parts = re.split(r"(?<!\\):", line)
        if len(parts) >= 3 and parts[0].strip() == "*":
            sig = parts[-1].strip()
            return {"type": "wifi", "ssid": ":".join(parts[1:-1]).replace("\\:", ":"),
                    "signal": int(sig) if sig.isdigit() else None}
    return None


def wifi_proc():
    """Fallback for systems without NetworkManager: signal from /proc/net/wireless, SSID from iwgetid."""
    try:
        lines = Path("/proc/net/wireless").read_text().splitlines()[2:]
        for line in lines:
            fields = line.split()
            quality = float(fields[2].rstrip("."))
            if quality > 0:
                try:
                    ssid = subprocess.run(["iwgetid", "-r"], capture_output=True, text=True, timeout=2).stdout.strip()
                except Exception:
                    ssid = ""
                return {"type": "wifi", "ssid": ssid, "signal": min(100, round(quality / 70 * 100))}
    except Exception:
        pass
    return None


def wired():
    try:
        for p in sorted(Path("/sys/class/net").iterdir()):
            if p.name != "lo" and not p.name.startswith(("wl", "docker", "veth", "br-")) \
                    and (p / "operstate").read_text().strip() == "up":
                return {"type": "ethernet"}
    except Exception:
        pass
    return {"type": "none"}


def wifi_info():
    hit = cache.get("wifi")
    if hit and time.time() - hit[0] < 10:
        return hit[1]
    info = None
    try:
        out = subprocess.run(["nmcli", "-t", "-f", "IN-USE,SSID,SIGNAL", "dev", "wifi"],
                             capture_output=True, text=True, timeout=3).stdout
        info = parse_nmcli(out)
    except Exception:
        pass
    info = info or wifi_proc() or wired()
    cache["wifi"] = (time.time(), info)
    return info


def build_system():
    try:
        cpu = cpu_percent()
    except Exception:
        cpu = None
    disk = None
    try:
        d = shutil.disk_usage("/")
        disk = {"used": d.used, "total": d.total, "free": d.free, "pct": round(d.used / d.total * 100)}
    except Exception:
        pass
    return {"cpu": cpu, "temp_c": cpu_temp(), "disk": disk, "wifi": wifi_info()}


# ---------- to-dos ----------
def load_todos():
    try:
        return json.loads(TODO_FILE.read_text())
    except (FileNotFoundError, json.JSONDecodeError):
        return []


def save_todos(items):
    tmp = TODO_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(items, indent=2))
    tmp.replace(TODO_FILE)


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def send_json(self, obj, status=200):
        body = json.dumps(obj).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def read_body(self):
        length = int(self.headers.get("Content-Length") or 0)
        return json.loads(self.rfile.read(length) or b"{}")

    def send_cam_snapshot(self):
        url = webcam_info().get("snapshot")
        if not url:
            return self.send_json({"error": "no webcam snapshot"}, 404)
        try:
            with urllib.request.urlopen(urllib.request.Request(url, headers=UA), timeout=6) as r:
                ctype = r.headers.get("Content-Type", "image/jpeg")
                data = r.read(SNAPSHOT_MAX + 1)
        except Exception:
            return self.send_json({"error": "webcam unreachable"}, 502)
        if len(data) > SNAPSHOT_MAX or not ctype.startswith("image/"):
            return self.send_json({"error": "unexpected webcam response"}, 502)
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(data)

    def send_cam_stream(self):
        url = webcam_info().get("stream")
        if not url:
            return self.send_json({"error": "no webcam stream"}, 404)
        if not CAM_SLOTS.acquire(blocking=False):
            return self.send_json({"error": "too many webcam viewers"}, 503)
        upstream = None
        try:
            try:
                upstream = urllib.request.urlopen(urllib.request.Request(url, headers=UA), timeout=10)
            except Exception:
                return self.send_json({"error": "webcam unreachable"}, 502)
            ctype = upstream.headers.get("Content-Type", "")
            if not ctype.startswith(("multipart/", "image/")):
                return self.send_json({"error": "webcam stream is not MJPEG"}, 502)
            self.send_response(200)
            self.send_header("Content-Type", ctype)
            self.send_header("Cache-Control", "no-store")
            self.send_header("Connection", "close")
            self.end_headers()
            # relay frames until the viewer leaves the page or the camera stops
            while True:
                chunk = upstream.read1(64 * 1024)
                if not chunk:
                    break
                self.wfile.write(chunk)
                self.wfile.flush()
        except OSError:
            pass  # viewer disconnected or camera timed out
        finally:
            if upstream is not None:
                upstream.close()
            CAM_SLOTS.release()

    def send_thumb(self, filename):
        path = thumb_path(filename)
        if not path:
            return self.send_json({"error": "no thumbnail"}, 404)
        try:
            data = moon_get(path, timeout=6, raw=True)
        except Exception:
            return self.send_json({"error": "printer unreachable"}, 502)
        self.send_response(200)
        self.send_header("Content-Type", "image/jpeg" if path.lower().endswith((".jpg", ".jpeg")) else "image/png")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "max-age=3600")
        self.end_headers()
        self.wfile.write(data)

    def send_font(self, name):
        f = BASE / "fonts" / name
        if "/" in name or "\\" in name or name.startswith(".") or f.suffix not in (".ttf", ".woff2") or not f.is_file():
            return self.send_json({"error": "not found"}, 404)
        data = f.read_bytes()
        self.send_response(200)
        self.send_header("Content-Type", "font/woff2" if f.suffix == ".woff2" else "font/ttf")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "max-age=31536000")
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        parts = urllib.parse.urlsplit(self.path)
        path = parts.path
        if path in ("/", "/index.html"):
            body = (BASE / "index.html").read_bytes()
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        elif path.startswith("/fonts/"):
            self.send_font(path[len("/fonts/"):])
        elif path == "/api/stocks":
            self.send_json(cached("stocks", 60, build_stocks))
        elif path == "/api/weather":
            self.send_json(cached("weather", 600, build_weather))
        elif path == "/api/charts":
            key = urllib.parse.parse_qs(parts.query).get("range", ["1d"])[0]
            if key not in RANGES:
                return self.send_json({"error": "bad range"}, 400)
            self.send_json(cached("charts:" + key, RANGE_TTL[key], lambda: build_charts(key)))
        elif path == "/api/system":
            self.send_json(build_system())
        elif path == "/api/printer":
            self.send_json(build_printer())
        elif path == "/api/printer/detail":
            self.send_json(build_printer_detail())
        elif path == "/api/feeder":
            self.send_json(cached("feeder", 2, build_feeder))
        elif path == "/api/printer/cam/stream":
            self.send_cam_stream()
        elif path == "/api/printer/cam/snapshot":
            self.send_cam_snapshot()
        elif path == "/api/printer/thumb":
            self.send_thumb(urllib.parse.parse_qs(parts.query).get("f", [""])[0])
        elif path == "/api/todos":
            with todo_lock:
                self.send_json(load_todos())
        else:
            self.send_json({"error": "not found"}, 404)

    def do_POST(self):
        if self.path in ("/api/printer/action", "/api/printer/preheat"):
            return self.printer_post()
        if self.path != "/api/todos":
            return self.send_json({"error": "not found"}, 404)
        text = str(self.read_body().get("text", "")).strip()[:200]
        if not text:
            return self.send_json({"error": "text required"}, 400)
        with todo_lock:
            items = load_todos()
            items.append({"id": uuid.uuid4().hex[:8], "text": text, "done": False})
            save_todos(items)
            self.send_json(items, 201)

    def printer_post(self):
        # JSON only: browsers won't send that cross-site without a preflight this server never approves
        if not (self.headers.get("Content-Type") or "").startswith("application/json"):
            return self.send_json({"error": "json required"}, 415)
        if not ((CONFIG.get("printer") or {}).get("url") or "").strip():
            return self.send_json({"error": "printer not configured"}, 400)
        try:
            body = self.read_body()
            if self.path == "/api/printer/action":
                printer_action(str(body.get("action", "")))
            else:
                printer_preheat(str(body.get("preset", "")))
        except ValueError as exc:
            return self.send_json({"error": str(exc)}, 400)
        except urllib.error.HTTPError as exc:
            msg = ""
            try:
                msg = json.load(exc)["error"]["message"]
            except Exception:
                pass
            return self.send_json({"error": msg or "printer refused (%s)" % exc.code}, 502)
        except Exception:
            return self.send_json({"error": "printer unreachable"}, 502)
        self.send_json({"ok": True})

    def do_PATCH(self):
        if not self.path.startswith("/api/todos/"):
            return self.send_json({"error": "not found"}, 404)
        todo_id = self.path.rsplit("/", 1)[1]
        body = self.read_body()
        with todo_lock:
            items = load_todos()
            for item in items:
                if item["id"] == todo_id:
                    item["done"] = bool(body.get("done", item["done"]))
            save_todos(items)
            self.send_json(items)

    def do_DELETE(self):
        if not self.path.startswith("/api/todos/"):
            return self.send_json({"error": "not found"}, 404)
        target = self.path.rsplit("/", 1)[1]
        with todo_lock:
            items = load_todos()
            if target == "completed":
                items = [i for i in items if not i["done"]]
            else:
                items = [i for i in items if i["id"] != target]
            save_todos(items)
            self.send_json(items)


if __name__ == "__main__":
    server = ThreadingHTTPServer((CONFIG.get("host", "0.0.0.0"), CONFIG.get("port", 8080)), Handler)
    print(f"Dashboard running on port {CONFIG.get('port', 8080)}")
    server.serve_forever()
