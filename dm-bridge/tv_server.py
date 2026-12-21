#!/data/data/com.termux/files/usr/bin/python
"""
Puente Dailymotion -> Cloudflare KV (v2) para Termux en Android TV (IP residencial RD).

Arquitectura optimizada:
  - Resuelve cada canal y selecciona de forma determinista UNA pista de video
    estable (hasta 720p, prefiriendo la mejor <= 3 Mbps) y su pista de audio
    exacta (group_A2 / aac-128). Sin indices posicionales v0/v1/v2.
  - Detecta automaticamente si el stream en dmcdn.net es corto (/s/, ~2 KB) o
    DVR largo (/d/, ~1.6-3.2 MB).
  - Pre-captura la cabecera estatica (#EXTM3U ... #EXT-X-MAP) mediante
    Range: bytes=0-1023 para que Cloudflare Worker solo descargue los ultimos
    12 KB (HTTP 206) en ~100 ms.
  - Conserva el mismo token sec2(...) hasta 50 min (validandolo cada 5 min con
    Range: bytes=0-63) para evitar cambios de #EXT-X-MAP y reducir escrituras KV.
"""

import json
import os
import re
import shutil
import subprocess
import threading
import time
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

HOST = "127.0.0.1"
PORT = int(os.environ.get("PORT", "8787"))
BRIDGE_KEY = os.environ.get("BRIDGE_KEY", "").strip()
WORKER_SYNC_URL = os.environ.get(
    "WORKER_SYNC_URL", "https://tc13.johanecruzpolanco.workers.dev/dm/sync"
).strip()
CURL = shutil.which("curl") or "/data/data/com.termux/files/usr/bin/curl"
UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
)

# Tope de bitrate: 720p HD (2.2 Mbps) max; evita 1080p (6.3 Mbps / 4.6 MB por seg)
MAX_BANDWIDTH = 3_000_000
CONFIG_TTL = 3600       # 1 hora para /config/streams.json
TOKEN_MAX_AGE = 3000    # 50 minutos (los tokens dmcdn duran varias horas)
CHECK_INTERVAL = 300    # Revisar salud cada 5 min; solo resincronizar si cambio algo

CHANNELS = {
    "colorvision": {
        "name": "Color Visión",
        "video_id": "x7gy059",
        "player_id": "x12s8a",
        "embedder": "https://colorvision.com.do/en-vivo/",
        "config_url": None,
        "config_slug": None,
        "prefer_height": 480,
    },
    "teleantillas": {
        "name": "Teleantillas",
        "video_id": "x8mwmvs",
        "player_id": "xh27b",
        "embedder": "https://teleantillas.com.do/",
        "config_url": "https://teleantillas.com.do/config/streams.json",
        "config_slug": "en-vivo",
        "prefer_height": 480,
    },
    "telesistema": {
        "name": "Telesistema 11",
        "video_id": "x80ac48",
        "player_id": "xh27c",
        "embedder": "https://telesistema11.com.do/",
        "config_url": "https://telesistema11.com.do/config/streams.json",
        "config_slug": "en-vivo",
        "prefer_height": 720,
    },
    "coral": {
        "name": "Coral 39",
        "video_id": "x84nyz2",
        "player_id": "xh279",
        "embedder": "https://telesistema11.com.do/coral/",
        "config_url": "https://telesistema11.com.do/config/streams.json",
        "config_slug": "coral",
        "prefer_height": 480,
    },
}

_lock = threading.Lock()
_config_cache = {}
_channel_cache = {}  # slug -> resolved dict


def curl_get(url, headers=None, timeout=10, include_headers=False):
    cmd = [CURL, "-4", "-sL", "--http1.1", "--max-time", str(timeout), "-A", UA]
    if include_headers:
        cmd.append("-i")
    for k, v in (headers or {}).items():
        cmd += ["-H", f"{k}: {v}"]
    cmd.append(url)
    res = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout + 3)
    return res.stdout


def curl_status_ok(url):
    """Comprueba en ~150 ms que el token dmcdn siga respondiendo 200/206."""
    cmd = [
        CURL, "-4", "-sL", "--http1.1", "--max-time", "6",
        "-H", "Range: bytes=0-63",
        "-o", "/dev/null", "-w", "%{http_code}", url,
    ]
    try:
        res = subprocess.run(cmd, capture_output=True, text=True, timeout=8)
        return res.stdout.strip() in ("200", "206")
    except Exception:
        return False


def fetch_variant_header(url):
    """Obtiene los primeros 1200 bytes (cabeceras + #EXT-X-MAP) con Range."""
    raw = curl_get(url, headers={"Range": "bytes=0-1200"}, timeout=8)
    lines = []
    for line in raw.splitlines():
        s = line.strip()
        if not s:
            continue
        if s.startswith("#EXTINF:") or s.startswith("#EXT-X-PROGRAM-DATE-TIME:"):
            break
        if s.startswith("#EXT-X-MEDIA-SEQUENCE:"):
            continue
        if s.startswith("#"):
            if 'URI="' in s:
                s = re.sub(
                    r'URI="([^"]+)"',
                    lambda m: f'URI="{urllib.parse.urljoin(url, m.group(1))}"',
                    s,
                )
            lines.append(s)
    if not lines or not lines[0].startswith("#EXTM3U"):
        return ""
    return "\n".join(lines)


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


def parse_master_best(master_txt, base_url, prefer_height):
    """
    Extrae de forma determinista el mejor video <= MAX_BANDWIDTH y su audio
    exacto. Devuelve dict con stream_inf, media_inf, video_url, audio_url, height.
    """
    lines = master_txt.splitlines()
    media_by_group = {}
    streams = []

    i = 0
    while i < len(lines):
        line = lines[i].strip()
        if line.startswith("#EXT-X-MEDIA:") and "TYPE=AUDIO" in line.upper():
            gm = re.search(r'GROUP-ID="([^"]+)"', line)
            um = re.search(r'URI="([^"]+)"', line)
            if gm and um:
                abs_u = urllib.parse.urljoin(base_url, um.group(1)).split("#")[0]
                media_line = line
                if "AUTOSELECT=" not in media_line.upper():
                    media_line = media_line.replace("DEFAULT=YES", "DEFAULT=YES,AUTOSELECT=YES")
                media_by_group[gm.group(1)] = {"line": media_line, "url": abs_u}
        elif line.startswith("#EXT-X-STREAM-INF:"):
            bm = re.search(r"BANDWIDTH=(\d+)", line)
            rm = re.search(r"RESOLUTION=\d+x(\d+)", line)
            am = re.search(r'AUDIO="([^"]+)"', line)
            nxt = lines[i + 1].strip() if i + 1 < len(lines) else ""
            if nxt and not nxt.startswith("#"):
                abs_u = urllib.parse.urljoin(base_url, nxt).split("#")[0]
                streams.append({
                    "bw": int(bm.group(1)) if bm else 0,
                    "height": int(rm.group(1)) if rm else 0,
                    "audio_group": am.group(1) if am else "",
                    "inf": line,
                    "url": abs_u,
                })
                i += 1
        i += 1

    if not streams:
        return None

    eligible = [s for s in streams if s["bw"] <= MAX_BANDWIDTH] or streams
    # Ordenar por cercania a prefer_height (y mayor bitrate dentro del tope)
    eligible.sort(key=lambda s: (s["height"] >= prefer_height, s["bw"]), reverse=True)
    best = eligible[0]

    aud = media_by_group.get(best["audio_group"])
    if not aud and media_by_group:
        aud = list(media_by_group.values())[-1]

    return {
        "stream_inf": best["inf"],
        "media_inf": aud["line"] if aud else "",
        "video_url": best["url"],
        "audio_url": aud["url"] if aud else "",
        "height": best["height"],
        "bw": best["bw"],
    }


def resolve_channel(slug, force=False):
    now = time.time()
    with _lock:
        cached = _channel_cache.get(slug)
    if not force and cached and now - cached["at"] < TOKEN_MAX_AGE:
        return cached

    ch = CHANNELS[slug]
    vid, pid = resolve_video_id(slug)
    dm_headers = {
        "Referer": "https://geo.dailymotion.com/",
        "Origin": "https://geo.dailymotion.com",
    }

    best_parsed = None
    last_err = "sin respuesta"
    # Hasta 3 intentos (en Telesistema a veces cdndirector devuelve solo 480p y en el 2do da 720p)
    for attempt in range(3):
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
            last_err = "sin calidad auto"
            continue
        auto_url = autos[0]["url"]

        raw_master = curl_get(auto_url, headers=dm_headers, timeout=10, include_headers=True)
        parts = re.split(r"\r?\n\r?\n", raw_master)
        master_txt = parts[-1] if parts else raw_master
        if "#EXTM3U" not in master_txt:
            hdrs = parts[-2] if len(parts) >= 2 else raw_master[:250]
            status = next((l.strip() for l in hdrs.splitlines() if l.startswith("HTTP/")), "sin HTTP")
            xerr = next((l.strip() for l in hdrs.splitlines() if l.lower().startswith("x-error-code:")), "")
            last_err = f"cdndirector {status} {xerr}".strip()
            continue

        parsed = parse_master_best(master_txt, auto_url, ch["prefer_height"])
        if not parsed:
            last_err = "master sin variantes"
            continue
        best_parsed = parsed
        # Si ya alcanzo la altura preferida (ej. 720p en Telesistema), listo.
        if parsed["height"] >= ch["prefer_height"]:
            break

    if not best_parsed:
        raise RuntimeError(last_err)

    # Detectar si es playlist corto (/s/, ~2 KB nativo como Teleantillas) o DVR (/d/)
    is_short = "/s/" in best_parsed["video_url"]
    video_header = "" if is_short else fetch_variant_header(best_parsed["video_url"])
    audio_header = ""
    if not is_short and best_parsed["audio_url"]:
        audio_header = fetch_variant_header(best_parsed["audio_url"])

    entry = {
        "at": time.time(),
        "video_id": vid,
        "is_short": is_short,
        "height": best_parsed["height"],
        "stream_inf": best_parsed["stream_inf"],
        "media_inf": best_parsed["media_inf"],
        "video_url": best_parsed["video_url"],
        "audio_url": best_parsed["audio_url"],
        "video_header": video_header,
        "audio_header": audio_header,
    }
    with _lock:
        _channel_cache[slug] = entry
    return entry


def push_bundle_to_worker():
    if not WORKER_SYNC_URL or not BRIDGE_KEY:
        return False
    with _lock:
        snapshot = dict(_channel_cache)
    if not snapshot:
        return False
    bundle = {}
    for slug, m in snapshot.items():
        bundle[slug] = {
            "at": int(m["at"] * 1000),
            "video_id": m["video_id"],
            "is_short": m["is_short"],
            "height": m["height"],
            "stream_inf": m["stream_inf"],
            "media_inf": m["media_inf"],
            "video_url": m["video_url"],
            "audio_url": m["audio_url"],
            "video_header": m["video_header"],
            "audio_header": m["audio_header"],
        }
    payload = json.dumps({"channels": bundle})
    cmd = [
        CURL, "-4", "-sS", "--max-time", "10", "-X", "POST", WORKER_SYNC_URL,
        "-H", "Content-Type: application/json",
        "-H", f"X-Bridge-Key: {BRIDGE_KEY}",
        "--data-binary", payload,
    ]
    try:
        res = subprocess.run(cmd, capture_output=True, text=True, timeout=13)
        return res.returncode == 0
    except Exception:
        return False


def maintain_channels(force_all=False):
    changed = False
    now = time.time()
    for slug in CHANNELS:
        with _lock:
            cur = _channel_cache.get(slug)
        need_refresh = force_all or (cur is None) or (now - cur["at"] >= TOKEN_MAX_AGE)
        if not need_refresh and cur:
            # Validar que el token actual siga vivo en dmcdn.net
            if not curl_status_ok(cur["video_url"]):
                need_refresh = True
        if need_refresh:
            try:
                resolve_channel(slug, force=True)
                changed = True
            except Exception:
                pass
    if changed or force_all:
        push_bundle_to_worker()


def background_loop():
    time.sleep(2)
    maintain_channels(force_all=True)
    while True:
        time.sleep(CHECK_INTERVAL)
        try:
            maintain_channels(force_all=False)
        except Exception:
            pass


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

        if path == "/":
            self.send_text(200, "Puente Dailymotion TV v2 activo\n")
            return

        if path in ("/diag", "/estado"):
            force = (path == "/diag")
            lines = ["Diagnostico en vivo del puente Dailymotion v2 (Android TV):"]
            for slug, ch in CHANNELS.items():
                t0 = time.time()
                try:
                    m = resolve_channel(slug, force=force)
                    dt = round((time.time() - t0) * 1000)
                    mode = "DIRECTO /s/" if m["is_short"] else "RANGE206 /d/"
                    age = int(time.time() - m["at"])
                    lines.append(
                        f"  OK    {ch['name']:16s} ({m['video_id']}) -> "
                        f"{m['height']}p [{mode}] edad={age}s ({dt} ms)"
                    )
                except Exception as e:
                    dt = round((time.time() - t0) * 1000)
                    lines.append(f"  FALLO {ch['name']:16s} -> {e} ({dt} ms)")
            if force:
                push_bundle_to_worker()
            self.send_text(200, "\n".join(lines) + "\n")
            return

        m_raw = re.match(r"^/dm-raw/([a-z0-9_-]+)\.json$", path)
        if m_raw and m_raw.group(1) in CHANNELS:
            slug = m_raw.group(1)
            force = "force=1" in parts.query
            try:
                m = resolve_channel(slug, force=force)
                if force:
                    threading.Thread(target=push_bundle_to_worker, daemon=True).start()
                self.send_text(
                    200,
                    json.dumps({
                        "at": int(m["at"] * 1000),
                        "video_id": m["video_id"],
                        "is_short": m["is_short"],
                        "height": m["height"],
                        "stream_inf": m["stream_inf"],
                        "media_inf": m["media_inf"],
                        "video_url": m["video_url"],
                        "audio_url": m["audio_url"],
                        "video_header": m["video_header"],
                        "audio_header": m["audio_header"],
                    }),
                    "application/json; charset=utf-8",
                )
            except Exception as e:
                self.send_text(502, f"Error {slug}: {e}\n")
            return

        self.send_text(404, "No encontrado\n")

    def log_message(self, fmt, *args):
        pass


if __name__ == "__main__":
    print(f"Puente Dailymotion TV v2 escuchando en http://{HOST}:{PORT}/", flush=True)
    threading.Thread(target=background_loop, daemon=True).start()
    ThreadingHTTPServer((HOST, PORT), Handler).serve_forever()
