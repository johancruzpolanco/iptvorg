#!/usr/bin/env python3
"""
Micro-puente Dailymotion -> HLS para canales dominicanos (fuera de Cloudflare).

Resuelve unicamente los playlists (.m3u8) desde Dailymotion y reescribe los
segmentos de video/audio para que el reproductor (IPTV Smarters, VLC, etc.)
los descargue directamente desde dmcdn.net (0 MB de video en este servidor).

Variables de entorno:
  PORT        Puerto HTTP (por defecto 8787; Render/Koyeb/Fly lo inyectan).
  BRIDGE_KEY  Clave opcional. Si se define, exige cabecera X-Bridge-Key o ?key=.
"""

import json
import os
import re
import shutil
import subprocess
import time
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

HOST = "0.0.0.0"
PORT = int(os.environ.get("PORT", "8787"))
BRIDGE_KEY = os.environ.get("BRIDGE_KEY", "").strip()
CURL = shutil.which("curl.exe") or shutil.which("curl") or "curl"
UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
)

CHANNELS = {
    "colorvision": {
        "name": "Color Visión",
        "video_id": "x7gy059",
        "player_id": "x12s8a",
        "embedder": "https://colorvision.com.do/en-vivo/",
        "config_url": None,
        "config_slug": None,
    },
    "teleantillas": {
        "name": "Teleantillas",
        "video_id": "x8mwmvs",
        "player_id": "xh27b",
        "embedder": "https://teleantillas.com.do/",
        "config_url": "https://teleantillas.com.do/config/streams.json",
        "config_slug": "en-vivo",
    },
    "telesistema": {
        "name": "Telesistema 11",
        "video_id": "x80ac48",
        "player_id": "xh27c",
        "embedder": "https://telesistema11.com.do/",
        "config_url": "https://telesistema11.com.do/config/streams.json",
        "config_slug": "en-vivo",
    },
    "coral": {
        "name": "Coral 39",
        "video_id": "x84nyz2",
        "player_id": "xh279",
        "embedder": "https://telesistema11.com.do/coral/",
        "config_url": "https://telesistema11.com.do/config/streams.json",
        "config_slug": "coral",
    },
}

CONFIG_TTL = 3600  # 1 hora
MASTER_TTL = 300   # 5 minutos

_config_cache = {}
_master_cache = {}


def curl_get(url, headers=None, timeout=12, include_headers=False):
    cmd = [CURL, "-sL", "--max-time", str(timeout), "-A", UA]
    if include_headers:
        cmd.append("-i")
    for k, v in (headers or {}).items():
        cmd += ["-H", f"{k}: {v}"]
    cmd.append(url)
    res = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout + 3)
    return res.stdout


def resolve_video_id(slug):
    ch = CHANNELS[slug]
    cfg_url = ch["config_url"]
    if not cfg_url:
        return ch["video_id"], ch["player_id"]
    now = time.time()
    cached = _config_cache.get(slug)
    if cached and now - cached["at"] < CONFIG_TTL:
        return cached["video_id"], cached["player_id"]
    try:
        raw = curl_get(cfg_url, timeout=6)
        data = json.loads(raw)
        entry = data.get("streams", {}).get(ch["config_slug"], {})
        vid = entry.get("general") or ch["video_id"]
        pid = entry.get("player") or ch["player_id"]
        _config_cache[slug] = {"at": now, "video_id": vid, "player_id": pid}
        return vid, pid
    except Exception:
        return ch["video_id"], ch["player_id"]


def fetch_master(slug, force=False):
    now = time.time()
    cached = _master_cache.get(slug)
    if not force and cached and now - cached["at"] < MASTER_TTL:
        return cached

    ch = CHANNELS[slug]
    vid, pid = resolve_video_id(slug)
    dm_headers = {
        "Referer": "https://geo.dailymotion.com/",
        "Origin": "https://geo.dailymotion.com",
    }

    last_err = "sin respuesta"
    for _ in range(3):
        meta_url = (
            f"https://www.dailymotion.com/player/metadata/video/{vid}"
            f"?embedder={urllib.parse.quote(ch['embedder'], safe='')}"
            f"&geo=1&player-id={pid}"
        )
        raw_meta = curl_get(meta_url, headers=dm_headers, timeout=10)
        try:
            meta = json.loads(raw_meta)
        except Exception:
            last_err = "metadata invalida"
            continue
        if meta.get("error"):
            err = meta["error"]
            last_err = f"DM {err.get('code')}: {err.get('raw_message') or err.get('title')}"
            continue
        autos = (meta.get("qualities") or {}).get("auto") or []
        if not autos:
            last_err = "sin calidad auto (fuera del aire?)"
            continue
        auto_url = autos[0]["url"]

        raw_master = curl_get(auto_url, headers=dm_headers, timeout=10, include_headers=True)
        parts = re.split(r"\r?\n\r?\n", raw_master)
        master_txt = parts[-1] if parts else raw_master
        if "#EXTM3U" not in master_txt:
            hdrs = parts[-2] if len(parts) >= 2 else raw_master[:300]
            status = next((l.strip() for l in hdrs.splitlines() if l.startswith("HTTP/")), "sin HTTP")
            xerr = next((l.strip() for l in hdrs.splitlines() if l.lower().startswith("x-error-code:")), "")
            last_err = f"cdndirector {status} {xerr}".strip()
            continue

        variants = {}
        out_lines = []
        idx = 0

        def register_variant(abs_url):
            nonlocal idx
            clean_url = abs_url.split("#")[0]
            key = f"v{idx}"
            idx += 1
            variants[key] = clean_url
            return f"/dm/{slug}/{key}.m3u8"

        for line in master_txt.splitlines():
            s = line.strip()
            if not s:
                out_lines.append(line)
            elif s.startswith("#EXT-X-MEDIA") and 'URI="' in s:
                def _repl(m):
                    abs_u = urllib.parse.urljoin(auto_url, m.group(1))
                    return f'URI="{register_variant(abs_u)}"'
                out_lines.append(re.sub(r'URI="([^"]+)"', _repl, line))
            elif s.startswith("#"):
                out_lines.append(line)
            else:
                abs_u = urllib.parse.urljoin(auto_url, s)
                out_lines.append(register_variant(abs_u))

        if not variants:
            last_err = "master sin variantes"
            continue

        entry = {
            "at": time.time(),
            "video_id": vid,
            "playlist": "\n".join(out_lines) + "\n",
            "variants": variants,
        }
        _master_cache[slug] = entry
        return entry

    raise RuntimeError(last_err)


def fetch_variant(slug, vkey):
    m = fetch_master(slug, force=False)
    target = m["variants"].get(vkey)
    if not target:
        m = fetch_master(slug, force=True)
        target = m["variants"].get(vkey)
    if not target:
        raise KeyError("variante no encontrada")

    txt = curl_get(target, timeout=10)
    if "#EXTM3U" not in txt:
        m = fetch_master(slug, force=True)
        target = m["variants"].get(vkey)
        if not target:
            raise KeyError("variante no encontrada tras renovar")
        txt = curl_get(target, timeout=10)
    if "#EXTM3U" not in txt:
        raise RuntimeError("variante no devolvio #EXTM3U")

    out = []
    for line in txt.splitlines():
        s = line.strip()
        if not s:
            out.append(line)
        elif s.startswith("#"):
            if 'URI="' in s:
                line = re.sub(
                    r'URI="([^"]+)"',
                    lambda mt: f'URI="{urllib.parse.urljoin(target, mt.group(1))}"',
                    line,
                )
            out.append(line)
        else:
            out.append(urllib.parse.urljoin(target, s))
    return "\n".join(out) + "\n"


class Handler(BaseHTTPRequestHandler):
    def send_text(self, code, body, ctype="text/plain; charset=utf-8"):
        data = body.encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Cache-Control", "no-cache, no-store")
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(data)

    def check_auth(self, query):
        if not BRIDGE_KEY:
            return True
        hdr = (self.headers.get("X-Bridge-Key") or "").strip()
        q = (urllib.parse.parse_qs(query).get("key") or [""])[0].strip()
        return hdr == BRIDGE_KEY or q == BRIDGE_KEY

    def do_HEAD(self):
        self.do_GET()

    def do_GET(self):
        parts = urllib.parse.urlsplit(self.path)
        path = parts.path

        if path == "/health":
            self.send_text(200, "ok\n")
            return

        if not self.check_auth(parts.query):
            self.send_text(403, "Forbidden\n")
            return

        proto = self.headers.get("X-Forwarded-Proto") or "http"
        host = self.headers.get("Host") or f"127.0.0.1:{PORT}"
        base = f"{proto}://{host}"

        if path == "/":
            lines = [
                "Puente Dailymotion -> HLS activo",
                f"Diagnostico en vivo: {base}/diag",
                f"Lista de prueba VLC: {base}/test.m3u",
                "",
            ]
            for slug, ch in CHANNELS.items():
                lines.append(f"  {ch['name']:16s} -> {base}/dm/{slug}.m3u8")
            self.send_text(200, "\n".join(lines) + "\n")
            return

        if path in ("/diag", "/estado"):
            lines = ["Diagnostico en vivo del puente Dailymotion:"]
            for slug, ch in CHANNELS.items():
                t0 = time.time()
                try:
                    m = fetch_master(slug, force=(path == "/diag"))
                    dt = round((time.time() - t0) * 1000)
                    lines.append(
                        f"  OK    {ch['name']:16s} ({m['video_id']}) -> "
                        f"{len(m['variants'])} pistas ({dt} ms)"
                    )
                except Exception as e:
                    dt = round((time.time() - t0) * 1000)
                    lines.append(f"  FALLO {ch['name']:16s} -> {e} ({dt} ms)")
            self.send_text(200, "\n".join(lines) + "\n")
            return

        if path == "/test.m3u":
            lines = ["#EXTM3U"]
            for slug, ch in CHANNELS.items():
                lines.append(f'#EXTINF:-1 group-title="DOMINICANOS",{ch["name"]}')
                lines.append(f"{base}/dm/{slug}.m3u8")
            self.send_text(200, "\n".join(lines) + "\n", "audio/x-mpegurl; charset=utf-8")
            return

        m_master = re.match(r"^/dm/([a-z0-9_-]+)\.m3u8$", path)
        if m_master and m_master.group(1) in CHANNELS:
            slug = m_master.group(1)
            try:
                master = fetch_master(slug)
                self.send_text(200, master["playlist"], "application/vnd.apple.mpegurl")
            except Exception as e:
                self.send_text(502, f"Error {slug}: {e}\n")
            return

        m_var = re.match(r"^/dm/([a-z0-9_-]+)/(v\d+)\.m3u8$", path)
        if m_var and m_var.group(1) in CHANNELS:
            slug, vkey = m_var.group(1), m_var.group(2)
            try:
                body = fetch_variant(slug, vkey)
                self.send_text(200, body, "application/vnd.apple.mpegurl")
            except Exception as e:
                self.send_text(502, f"Error variante {slug}/{vkey}: {e}\n")
            return

        self.send_text(404, "No encontrado\n")

    def log_message(self, fmt, *args):
        print(f"[{time.strftime('%H:%M:%S')}] {self.address_string()} {fmt % args}", flush=True)


if __name__ == "__main__":
    print(f"Puente Dailymotion escuchando en http://{HOST}:{PORT}/", flush=True)
    ThreadingHTTPServer((HOST, PORT), Handler).serve_forever()
