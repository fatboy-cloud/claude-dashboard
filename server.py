#!/usr/bin/env python3
"""Pi dashboard server. Standard library only, no pip installs needed.

Serves index.html, proxies stock + weather data (cached), and stores the
to-do list in todos.json so it survives reboots.
"""
import json
import threading
import time
import urllib.parse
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
def get_quote(symbol):
    url = ("https://query1.finance.yahoo.com/v8/finance/chart/"
           + urllib.parse.quote(symbol) + "?interval=1d&range=1d")
    meta = fetch_json(url)["chart"]["result"][0]["meta"]
    price = meta["regularMarketPrice"]
    prev = meta.get("previousClose") or meta.get("chartPreviousClose")
    pct = (price - prev) / prev * 100 if prev else 0.0
    return {
        "symbol": symbol,
        "name": CONFIG.get("names", {}).get(symbol, symbol),
        "price": price,
        "change_pct": pct,
    }


def safe_quote(sym):
    try:
        return get_quote(sym)
    except Exception:
        return {"symbol": sym, "name": CONFIG.get("names", {}).get(sym, sym),
                "price": None, "change_pct": None}


def build_stocks():
    # "symbol_rows" is a list of rows; fall back to the old flat "symbols" list as one row
    layout = CONFIG.get("symbol_rows") or [CONFIG.get("symbols", [])]
    flat = [sym for row in layout for sym in row]
    with ThreadPoolExecutor(max_workers=6) as pool:
        by_sym = dict(zip(flat, pool.map(safe_quote, flat)))
    rows = [[by_sym[sym] for sym in row] for row in layout]
    return {"rows": rows, "updated": int(time.time())}


# ---------- weather ----------
def build_weather():
    w = CONFIG["weather"]
    imperial = w.get("units", "fahrenheit") == "fahrenheit"
    params = {
        "latitude": w["latitude"],
        "longitude": w["longitude"],
        "current": "temperature_2m,apparent_temperature,relative_humidity_2m,weather_code,wind_speed_10m",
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


thumb_cache = {}  # G-code filename -> Moonraker path of its largest thumbnail


def thumb_path(filename):
    """Moonraker path of the largest thumbnail embedded in a G-code file, or None."""
    if not filename or len(filename) > 300:
        return None
    if filename in thumb_cache:
        return thumb_cache[filename]
    try:
        meta = moon_get("/server/files/metadata?filename=" + urllib.parse.quote(filename))["result"]
        thumbs = meta.get("thumbnails") or []
        if not thumbs:
            return None
        best = max(thumbs, key=lambda t: t.get("width", 0) * t.get("height", 0))
        folder = filename.rsplit("/", 1)[0] + "/" if "/" in filename else ""
        path = "/server/files/gcodes/" + urllib.parse.quote(folder + best["relative_path"])
    except Exception:
        return None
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
    out["fluidd_url"] = cfg.get("fluidd_url") or "%s://%s" % (
        urllib.parse.urlsplit(url).scheme, urllib.parse.urlsplit(url).hostname)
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
        elif path == "/api/stocks":
            self.send_json(cached("stocks", 60, build_stocks))
        elif path == "/api/weather":
            self.send_json(cached("weather", 600, build_weather))
        elif path == "/api/printer":
            self.send_json(build_printer())
        elif path == "/api/printer/thumb":
            self.send_thumb(urllib.parse.parse_qs(parts.query).get("f", [""])[0])
        elif path == "/api/todos":
            with todo_lock:
                self.send_json(load_todos())
        else:
            self.send_json({"error": "not found"}, 404)

    def do_POST(self):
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
