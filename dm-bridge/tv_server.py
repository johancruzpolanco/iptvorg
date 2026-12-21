#!/data/data/com.termux/files/usr/bin/python
"""
Puente Dailymotion v3 para Termux en Android TV (IP residencial RD).

Color Vision, Teleantillas y Telesistema 11 solo existen 24/7 en Dailymotion,
que entrega HLS v7 fMP4 con audio y video en pistas SEPARADAS. IjkPlayer
(IPTV Smarters) lo reproduce mal: re-descarga el init.mp4 en cada recarga,
abre dos conexiones por cada trozo y desincroniza audio/video. Por eso aqui:

    dmcdn.net (fMP4, audio + video separados)
       -> ffmpeg -c copy (sin recodificar, ~0 % CPU), un proceso por canal,
          arrancado bajo demanda y compartido por todos los que lo ven
       -> HLS v3 MPEG-TS con audio y video juntos, guardado en RAM
       -> cloudflared (tunel)  -> IPTV Smarters / VLC / TiviMate

Puertos:
  8787 (publico, por el tunel): /live/<canal>.m3u8, /live/<canal>/index.m3u8,
       /live/<canal>/seg/<n>.ts, /health, /estado (con clave)
  8788 (solo ffmpeg, nunca expuesto): /src/... (playlists fuente recortadas)
       y /ingest/... (ffmpeg sube aqui los .ts con PUT)

Pasos 1 y 2 de Dailymotion (metadata + cdndirector) tienen que salir de esta
IP; los trozos de dmcdn.net no, pero igual los baja ffmpeg desde aqui.
"""

import hashlib
import json
import math
import os
import re
import shutil
import subprocess
import threading
import time
import urllib.parse
from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

HOST = "127.0.0.1"
PORT = int(os.environ.get("PORT", "8787"))
INTERNAL_PORT = int(os.environ.get("INTERNAL_PORT", "8788"))
BRIDGE_KEY = os.environ.get("BRIDGE_KEY", "").strip()
PREFIX = os.environ.get("PREFIX", "/data/data/com.termux/files/usr")
HOME = os.environ.get("HOME", "/data/data/com.termux/files/home")
LOGDIR = os.path.join(HOME, "dm-bridge", "logs")
CURL = shutil.which("curl") or PREFIX + "/bin/curl"
FFMPEG = shutil.which("ffmpeg") or PREFIX + "/bin/ffmpeg"
UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
)

MAX_BANDWIDTH = 3_000_000   # 720p (~2.2 Mbps) como tope; evita 1080p
CONFIG_TTL = 3600           # cache de /config/streams.json
TOKEN_REFRESH = 45 * 60     # renovar tokens de canales apagados cada 45 min
RANGE_TAIL = 8192           # playlists DVR (/d/, ~3 MB): solo los ultimos 8 KB (~50 trozos)
SRC_BACKLOG = 14.0          # segundos de fuente que ffmpeg toma al arrancar en frio
SRC_BACKLOG_RESTART = 3.0   # al reiniciar ffmpeg con gente mirando: casi en vivo
OUT_SEG_TIME = 3            # duracion objetivo de cada .ts (keyframes cada ~3 s)
OUT_LIST = 7                # trozos anunciados en el playlist del cliente
OUT_KEEP = 12               # trozos guardados en RAM (para clientes lentos)
IDLE_STOP = 120             # apagar ffmpeg tras 120 s sin nadie pidiendo el canal
READY_SEGS = 3              # en frio, esperar a tener 3 trozos antes de responder
READY_TIMEOUT = 12.0
STALL_RESTART = 25.0        # sin trozo nuevo en 25 s con gente mirando -> reiniciar

CHANNELS = {
    "colorvision": {
        "name": "Color Vision",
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


def log(msg):
    print(time.strftime("%Y-%m-%d %H:%M:%S ") + msg, flush=True)


# ---------------------------------------------------------------------------
# HTTP saliente (curl: misma huella TLS que ya funcionaba con Dailymotion)
# ---------------------------------------------------------------------------

def curl_fetch(url, headers=None, timeout=10):
    """Devuelve (codigo_http, texto)."""
    cmd = [CURL, "-4", "-sL", "--http1.1", "--max-time", str(timeout), "-A", UA,
           "-w", "\n__HTTP__%{http_code}"]
    for k, v in (headers or {}).items():
        cmd += ["-H", f"{k}: {v}"]
    cmd.append(url)
    try:
        res = subprocess.run(cmd, capture_output=True, timeout=timeout + 3)
    except Exception:
        return 0, ""
    out = res.stdout.decode("utf-8", "replace")
    body, _, code = out.rpartition("\n__HTTP__")
    try:
        return int(code.strip() or 0), body
    except ValueError:
        return 0, out


# ---------------------------------------------------------------------------
# Resolucion Dailymotion (metadata -> cdndirector -> master -> 1 video + 1 audio)
# ---------------------------------------------------------------------------

_config_cache = {}
_resolve_lock = {slug: threading.Lock() for slug in CHANNELS}
_resolved = {}  # slug -> dict


def resolve_video_id(slug):
    ch = CHANNELS[slug]
    if not ch["config_url"]:
        return ch["video_id"], ch["player_id"]
    now = time.time()
    hit = _config_cache.get(slug)
    if hit and now - hit["at"] < CONFIG_TTL:
        return hit["video_id"], hit["player_id"]
    try:
        code, raw = curl_fetch(ch["config_url"], timeout=6)
        entry = json.loads(raw).get("streams", {}).get(ch["config_slug"], {})
        vid = entry.get("general") or ch["video_id"]
        pid = entry.get("player") or ch["player_id"]
        _config_cache[slug] = {"at": now, "video_id": vid, "player_id": pid}
        return vid, pid
    except Exception:
        return ch["video_id"], ch["player_id"]


def parse_master(master_txt, base_url):
    lines = master_txt.splitlines()
    audio = {}
    streams = []
    for i, line in enumerate(lines):
        line = line.strip()
        if line.startswith("#EXT-X-MEDIA:") and "TYPE=AUDIO" in line.upper():
            g = re.search(r'GROUP-ID="([^"]+)"', line)
            u = re.search(r'URI="([^"]+)"', line)
            if g and u:
                audio[g.group(1)] = urllib.parse.urljoin(base_url, u.group(1)).split("#")[0]
        elif line.startswith("#EXT-X-STREAM-INF:"):
            nxt = lines[i + 1].strip() if i + 1 < len(lines) else ""
            if not nxt or nxt.startswith("#"):
                continue
            bw = re.search(r"BANDWIDTH=(\d+)", line)
            res = re.search(r"RESOLUTION=(\d+)x(\d+)", line)
            ag = re.search(r'AUDIO="([^"]+)"', line)
            cod = re.search(r'CODECS="([^"]+)"', line)
            streams.append({
                "bw": int(bw.group(1)) if bw else 0,
                "res": f"{res.group(1)}x{res.group(2)}" if res else "",
                "height": int(res.group(2)) if res else 0,
                "audio_group": ag.group(1) if ag else "",
                "codecs": cod.group(1) if cod else "",
                "url": urllib.parse.urljoin(base_url, nxt).split("#")[0],
            })
    if not streams:
        return None
    ok = [s for s in streams if s["bw"] <= MAX_BANDWIDTH] or sorted(streams, key=lambda s: s["bw"])[:1]
    best = max(ok, key=lambda s: s["bw"])
    best["audio_url"] = audio.get(best["audio_group"]) or (list(audio.values())[-1] if audio else "")
    return best


def resolve_channel(slug, force=False):
    """Resuelve (o devuelve de cache) la pista de video y audio de un canal."""
    with _resolve_lock[slug]:
        cur = _resolved.get(slug)
        if cur and not force and time.time() - cur["at"] < TOKEN_REFRESH:
            return cur
        ch = CHANNELS[slug]
        vid, pid = resolve_video_id(slug)
        dm_headers = {"Referer": "https://geo.dailymotion.com/", "Origin": "https://geo.dailymotion.com"}
        last_err = "sin respuesta"
        best = None
        for _ in range(3):
            meta_url = (
                f"https://www.dailymotion.com/player/metadata/video/{vid}"
                f"?embedder={urllib.parse.quote(ch['embedder'], safe='')}&geo=1&player-id={pid}"
            )
            code, raw = curl_fetch(meta_url, headers=dm_headers, timeout=10)
            try:
                meta = json.loads(raw)
            except Exception:
                last_err = f"metadata HTTP {code}"
                continue
            if meta.get("error"):
                err = meta["error"]
                last_err = f"DM {err.get('code')}: {err.get('raw_message') or err.get('title')}"
                continue
            autos = (meta.get("qualities") or {}).get("auto") or []
            if not autos:
                last_err = "sin calidad auto"
                continue
            code, master = curl_fetch(autos[0]["url"], headers=dm_headers, timeout=10)
            if "#EXTM3U" not in master:
                last_err = f"cdndirector HTTP {code}"
                continue
            parsed = parse_master(master, autos[0]["url"])
            if not parsed:
                last_err = "master sin variantes"
                continue
            if not best or parsed["bw"] > best["bw"]:
                best = parsed
            if parsed["height"] >= 720:
                break  # Telesistema a veces da solo 480p al primer intento
        if not best:
            raise RuntimeError(last_err)
        entry = {
            "at": time.time(),
            "video_id": vid,
            "video_url": best["url"],
            "audio_url": best["audio_url"],
            "height": best["height"],
            "res": best["res"],
            "bw": best["bw"],
            "codecs": best["codecs"],
            "is_dvr": "/d/" in best["url"],
            "headers": {},  # url de playlist -> (targetduration, map_uri) de la cabecera
        }
        if entry["is_dvr"]:
            for u in (entry["video_url"], entry["audio_url"]):
                get_header(entry, u)
        _resolved[slug] = entry
        log(f"[{slug}] resuelto {vid} {entry['res']} {'DVR /d/' if entry['is_dvr'] else 'corto /s/'}")
        return entry


# ---------------------------------------------------------------------------
# Playlists fuente recortadas para ffmpeg (alineadas por PROGRAM-DATE-TIME)
# ---------------------------------------------------------------------------

def parse_pdt(s):
    s = s.strip()
    try:
        return datetime.fromisoformat(s.replace("Z", "+00:00")).timestamp()
    except ValueError:
        pass
    for fmt in ("%Y-%m-%dT%H:%M:%S.%f%z", "%Y-%m-%dT%H:%M:%S%z"):
        try:
            return datetime.strptime(s, fmt).timestamp()
        except ValueError:
            pass
    return None


def parse_header(text, base_url):
    tdur, map_uri = 6, ""
    for line in text.splitlines():
        s = line.strip()
        if s.startswith("#EXT-X-TARGETDURATION:"):
            try:
                tdur = int(float(s.split(":", 1)[1]))
            except ValueError:
                pass
        elif s.startswith("#EXT-X-MAP:"):
            m = re.search(r'URI="([^"]+)"', s)
            if m:
                map_uri = urllib.parse.urljoin(base_url, m.group(1))
        elif s.startswith("#EXTINF:"):
            break
    return tdur, map_uri


def parse_segments(text, base_url):
    """Segmentos completos del texto (sirve tambien para el final de un Range)."""
    segs, dur, pdt, started = [], None, None, False
    mseq = re.search(r"#EXT-X-MEDIA-SEQUENCE:(\d+)", text)
    idx = int(mseq.group(1)) if mseq else None
    for line in text.splitlines():
        s = line.strip()
        if not s:
            continue
        if s.startswith("#EXTINF:"):
            started = True
            try:
                dur = float(s[8:].split(",")[0])
            except ValueError:
                dur = None
            continue
        if s.startswith("#EXT-X-PROGRAM-DATE-TIME:"):
            started = True
            pdt = parse_pdt(s.split(":", 1)[1])
            continue
        if s.startswith("#"):
            continue
        if started and dur:
            m = re.search(r"-(\d+)\.m4s", s)
            seq = int(m.group(1)) if m else idx
            if seq is not None:
                segs.append({"seq": seq, "dur": dur, "pdt": pdt,
                             "url": urllib.parse.urljoin(base_url, s)})
        if idx is not None:
            idx += 1
        dur, pdt = None, None
    return segs


def get_header(entry, url):
    """Cabecera fija (#EXT-X-MAP...) de un playlist DVR: se baja una vez por token."""
    hdr = entry["headers"].get(url)
    if not hdr:
        code, head = curl_fetch(url, headers={"Range": "bytes=0-1500"}, timeout=8)
        if code not in (200, 206) or "#EXTM3U" not in head:
            return None
        hdr = parse_header(head, url)
        entry["headers"][url] = hdr
    return hdr


def fetch_track(entry, url):
    """(targetduration, map_uri, segmentos) de una pista; None si el token fallo."""
    if entry["is_dvr"]:
        hdr = get_header(entry, url)
        if not hdr:
            return None
        code, tail = curl_fetch(url, headers={"Range": f"bytes=-{RANGE_TAIL}"}, timeout=8)
        if code not in (200, 206):
            return None
        segs = parse_segments(tail, url)
    else:
        code, full = curl_fetch(url, timeout=8)
        if code != 200 or "#EXTM3U" not in full:
            return None
        hdr = parse_header(full, url)
        segs = parse_segments(full, url)
    if not segs or not hdr[1]:
        return None
    entry.setdefault("obs", {})[url] = {"t": time.time(), "tdur": hdr[0], "map": hdr[1], "segs": segs[-8:]}
    return hdr[0], hdr[1], segs


def predict_track(entry, url, max_age=3600):
    """Ventana actual calculada sin bajar el playlist: los trozos de dmcdn van
    numerados y duran siempre lo mismo, asi que desde la ultima observacion se
    sabe cuales ya existen (con un trozo de margen). Ahorra 0.3-1.5 s en frio;
    la siguiente recarga de ffmpeg ya usa el playlist real."""
    obs = (entry.get("obs") or {}).get(url)
    if not obs or time.time() - obs["t"] > max_age:
        return None
    segs = list(obs["segs"])
    last = segs[-1]
    head, name = last["url"].rsplit("/", 1)
    if not re.search(r"-(\d+)\.m4s", name):
        return None
    ahead = int((time.time() - obs["t"]) / last["dur"]) - 1
    for i in range(1, ahead + 1):
        seq = last["seq"] + i
        segs.append({
            "seq": seq, "dur": last["dur"],
            "pdt": last["pdt"] + i * last["dur"] if last["pdt"] is not None else None,
            "url": head + "/" + re.sub(r"-(\d+)\.m4s", f"-{seq}.m4s", name, count=1),
        })
    return obs["tdur"], obs["map"], segs[-40:]


def window_by_duration(segs, seconds):
    out, acc = [], 0.0
    for s in reversed(segs):
        out.append(s)
        acc += s["dur"]
        if acc >= seconds:
            break
    return list(reversed(out))


def render_media(tdur, map_uri, segs):
    """Playlist para ffmpeg con init y trozos servidos desde la cache local."""
    out = ["#EXTM3U", "#EXT-X-VERSION:7", f"#EXT-X-TARGETDURATION:{tdur}",
           f"#EXT-X-MEDIA-SEQUENCE:{segs[0]['seq']}", f'#EXT-X-MAP:URI="{CACHE.local(map_uri, ".mp4")}"']
    for s in segs:
        out.append(f"#EXTINF:{s['dur']:.6f},")
        out.append(CACHE.local(s["url"], ".m4s"))
    return "\n".join(out) + "\n"


class SegCache:
    """Baja en paralelo cada trozo de dmcdn apenas aparece en el playlist, una
    sola vez aunque lo pidan varios, y se lo da a ffmpeg desde la RAM: el
    arranque en frio deja de depender de bajar los trozos uno por uno."""

    MAX_ITEMS = 48

    def __init__(self):
        self.lock = threading.Lock()
        self.items = OrderedDict()   # id -> Future(bytes | None)
        self.urls = {}               # id -> url de dmcdn
        self.pool = ThreadPoolExecutor(12)

    @staticmethod
    def key(url):
        return hashlib.sha1(url.encode()).hexdigest()[:20]

    def local(self, url, ext):
        k = self.key(url)
        with self.lock:
            self.urls[k] = url
        return f"http://{HOST}:{INTERNAL_PORT}/c/{k}{ext}"

    def prefetch(self, url):
        return self.future(self.key(url), url)

    def future(self, k, url=None):
        with self.lock:
            fut = self.items.get(k)
            if fut is not None:
                self.items.move_to_end(k)
                return fut
            url = url or self.urls.get(k)
            if not url:
                return None
            self.urls[k] = url
            fut = self.pool.submit(download, url)
            self.items[k] = fut
            while len(self.items) > self.MAX_ITEMS:
                old, _ = self.items.popitem(last=False)
                self.urls.pop(old, None)
            return fut

    def get(self, k, timeout=20):
        fut = self.future(k)
        if fut is None:
            return None
        try:
            data = fut.result(timeout)
        except Exception:
            data = None
        if data is None:
            with self.lock:   # que el proximo intento vuelva a bajarlo
                if self.items.get(k) is fut:
                    self.items.pop(k, None)
        return data


def download(url):
    for attempt in range(3):
        try:
            res = subprocess.run(
                [CURL, "-4", "-s", "--http1.1", "--max-time", "12", "-A", UA,
                 "-w", "%{http_code}", "-o", "-", url],
                capture_output=True, timeout=15)
            data, code = res.stdout[:-3], res.stdout[-3:]
            if code == b"200" and data:
                return data
        except Exception:
            pass
        time.sleep(0.3 * (attempt + 1))
    return None


CACHE = SegCache()


# ---------------------------------------------------------------------------
# Estado por canal: ffmpeg bajo demanda + trozos .ts en RAM
# ---------------------------------------------------------------------------

class Channel:
    def __init__(self, slug):
        self.slug = slug
        self.lock = threading.Condition()
        self.start_lock = threading.Lock()
        self.proc = None
        self.run = 0
        self.backlog = SRC_BACKLOG
        self.started_at = 0.0
        self.last_access = 0.0
        self.last_seg_at = 0.0
        self.last_restart = 0.0
        self.segs = []          # [{n, dur, data, disc, dcount}]
        self.next_n = 0
        self.dcount = 0
        self.pending = {}       # (run, nombre) -> bytes
        self.published = set()  # (run, nombre)
        self.run_has_seg = False
        self.viewers = {}       # ip -> ultima vez
        self.src_cache = (0.0, None)
        self.src_lock = threading.Lock()
        self.last_vseq = None
        self.predict_next = False

    # --- fuente para ffmpeg -------------------------------------------------
    def build_src(self):
        with self.src_lock:
            at, cached = self.src_cache
            if cached and time.time() - at < 1.0:
                return cached
            v = a = None
            if self.predict_next:
                self.predict_next = False
                entry = _resolved.get(self.slug)
                if entry and time.time() - entry["at"] < TOKEN_REFRESH:
                    v = predict_track(entry, entry["video_url"])
                    a = predict_track(entry, entry["audio_url"])
            for attempt in range(0 if (v and a) else 2):
                try:
                    entry = resolve_channel(self.slug, force=attempt > 0)
                except Exception as e:
                    log(f"[{self.slug}] error resolviendo: {e}")
                    return None
                with ThreadPoolExecutor(2) as ex:
                    fv = ex.submit(fetch_track, entry, entry["video_url"])
                    fa = ex.submit(fetch_track, entry, entry["audio_url"])
                    v, a = fv.result(), fa.result()
                if v and a:
                    break
                log(f"[{self.slug}] token sin respuesta, re-resolviendo")
                v = a = None
            if not v or not a:
                return None
            vsegs = window_by_duration(v[2], self.backlog)
            start = vsegs[0]["pdt"]
            if start is not None and all(s["pdt"] is not None for s in a[2]):
                asegs = [s for s in a[2] if s["pdt"] + s["dur"] > start - 0.5]
            else:
                asegs = window_by_duration(a[2], self.backlog + 3)
            if not asegs:
                asegs = a[2][-2:]
            # Si el token nuevo cae en otro origen con otra numeracion, ffmpeg se
            # quedaria esperando trozos que no llegan: mejor reiniciarlo.
            if self.last_vseq is not None and abs(vsegs[-1]["seq"] - self.last_vseq) > 40:
                log(f"[{self.slug}] numeracion cambio ({self.last_vseq} -> {vsegs[-1]['seq']}), reinicio")
                threading.Thread(target=self.restart, daemon=True).start()
            self.last_vseq = vsegs[-1]["seq"]
            for seg in vsegs + asegs:
                CACHE.prefetch(seg["url"])
            CACHE.prefetch(v[1])
            CACHE.prefetch(a[1])
            res = {
                "entry": entry,
                "video": render_media(v[0], v[1], vsegs),
                "audio": render_media(a[0], a[1], asegs),
            }
            self.src_cache = (time.time(), res)
            return res

    # --- ciclo de vida de ffmpeg -------------------------------------------
    def running(self):
        return self.proc is not None and self.proc.poll() is None

    def start(self, restart=False):
        with self.start_lock:
            self._start(restart)

    def _start(self, restart):
        with self.lock:
            if self.running():
                return
            self.run += 1
            self.backlog = SRC_BACKLOG_RESTART if restart and self.segs else SRC_BACKLOG
            self.src_cache = (0.0, None)
            self.last_vseq = None
            self.run_has_seg = False
            self.predict_next = not restart
            self.pending = {}
            self.started_at = time.time()
            self.last_seg_at = time.time()
            run = self.run
        threading.Thread(target=self.build_src, daemon=True).start()
        base = f"http://{HOST}:{INTERNAL_PORT}"
        cmd = [
            FFMPEG, "-hide_banner", "-nostdin", "-loglevel", "error",
            "-live_start_index", "0", "-http_persistent", "1", "-seg_max_retry", "3",
            "-rw_timeout", "15000000", "-m3u8_hold_counters", "40",
            "-analyzeduration", "3000000", "-probesize", "4000000",
            "-i", f"{base}/src/{self.slug}/master.m3u8",
            "-map", "0:v:0", "-map", "0:a:0", "-c", "copy", "-copyts",
            "-f", "hls", "-hls_time", str(OUT_SEG_TIME), "-hls_list_size", "6",
            "-hls_flags", "omit_endlist", "-hls_segment_type", "mpegts",
            "-method", "PUT",
            "-hls_segment_filename", f"{base}/ingest/{self.slug}/{run}/%d.ts",
            f"{base}/ingest/{self.slug}/{run}/index.m3u8",
        ]
        os.makedirs(LOGDIR, exist_ok=True)
        errlog = open(os.path.join(LOGDIR, f"ffmpeg-{self.slug}.log"), "wb")
        proc = subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=errlog)
        errlog.close()
        with self.lock:
            self.proc = proc
        log(f"[{self.slug}] ffmpeg #{run} iniciado (pid {proc.pid}, {'reinicio' if restart else 'frio'})")

    def stop(self, why=""):
        with self.lock:
            proc, self.proc = self.proc, None
        if proc and proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(5)
            except Exception:
                proc.kill()
        log(f"[{self.slug}] ffmpeg detenido {why}")

    def restart(self):
        if time.time() - self.last_restart < 5:
            return
        self.last_restart = time.time()
        self.stop("(reinicio)")
        self.start(restart=True)

    # --- trozos que sube ffmpeg --------------------------------------------
    def ingest(self, run, name, data):
        with self.lock:
            if run != self.run:
                return
            if name.endswith(".ts"):
                self.pending[(run, name)] = data
                return
            # Playlist de ffmpeg: publica en orden los trozos ya completos.
            dur = None
            for line in data.decode("utf-8", "replace").splitlines():
                line = line.strip()
                if line.startswith("#EXTINF:"):
                    try:
                        dur = float(line[8:].split(",")[0])
                    except ValueError:
                        dur = None
                elif line and not line.startswith("#"):
                    key = (run, line.rsplit("/", 1)[-1])
                    if dur and key not in self.published and key in self.pending:
                        disc = not self.run_has_seg and self.next_n > 0
                        if disc:
                            self.dcount += 1
                        self.segs.append({"n": self.next_n, "dur": dur, "disc": disc,
                                          "dcount": self.dcount, "data": self.pending.pop(key)})
                        self.published.add(key)
                        self.next_n += 1
                        self.run_has_seg = True
                        self.last_seg_at = time.time()
                        if os.environ.get("DM_DEBUG"):
                            log(f"[{self.slug}] trozo {self.next_n - 1} +{self.last_seg_at - self.started_at:.2f}s")
                    dur = None
            del self.segs[:-OUT_KEEP]
            if len(self.published) > 200:
                self.published = {k for k in self.published if k[0] == run}
            self.lock.notify_all()

    # --- clientes -----------------------------------------------------------
    def touch(self, ip):
        now = time.time()
        self.last_access = now
        if ip:
            self.viewers[ip] = now

    def playlist(self, wait=True):
        if not self.running():
            self.start(restart=bool(self.segs) and time.time() - self.last_seg_at < 30)
        deadline = time.time() + READY_TIMEOUT
        with self.lock:
            while wait and len(self.segs) < READY_SEGS and time.time() < deadline:
                self.lock.wait(0.25)
            segs = self.segs[-OUT_LIST:]
        if not segs:
            return None
        first = segs[0]
        dseq = first["dcount"] - (1 if first["disc"] else 0)
        tdur = max(1, math.ceil(max(s["dur"] for s in segs)))
        out = ["#EXTM3U", "#EXT-X-VERSION:3", f"#EXT-X-TARGETDURATION:{tdur}",
               f"#EXT-X-MEDIA-SEQUENCE:{first['n']}", f"#EXT-X-DISCONTINUITY-SEQUENCE:{dseq}"]
        for s in segs:
            if s["disc"]:
                out.append("#EXT-X-DISCONTINUITY")
            out.append(f"#EXTINF:{s['dur']:.3f},")
            out.append(f"seg/{s['n']}.ts")
        return "\n".join(out) + "\n"

    def segment(self, n):
        with self.lock:
            for s in self.segs:
                if s["n"] == n:
                    return s["data"]
        return None

    # --- vigilancia -----------------------------------------------------------
    def watchdog(self):
        now = time.time()
        for ip, t in list(self.viewers.items()):
            if now - t > 30:
                self.viewers.pop(ip, None)
        if self.proc is None:
            return
        if now - self.last_access > IDLE_STOP:
            self.stop(f"(sin clientes {IDLE_STOP} s)")
            with self.lock:
                self.segs, self.pending = [], {}
            return
        if not self.running():
            log(f"[{self.slug}] ffmpeg salio con codigo {self.proc.returncode}; reinicio")
            self.restart()
        elif now - self.last_seg_at > STALL_RESTART and now - self.started_at > STALL_RESTART:
            log(f"[{self.slug}] sin trozos nuevos en {int(now - self.last_seg_at)} s; reinicio")
            self.restart()

    def status(self):
        entry = _resolved.get(self.slug)
        now = time.time()
        return {
            "canal": CHANNELS[self.slug]["name"],
            "ffmpeg": (self.proc.pid if self.running() else None),
            "corrida": self.run,
            "trozos": len(self.segs),
            "ultimo_trozo_hace_s": round(now - self.last_seg_at, 1) if self.segs else None,
            "espectadores": len(self.viewers),
            "calidad": entry and entry["res"],
            "token_edad_s": entry and int(now - entry["at"]),
        }


STATE = {slug: Channel(slug) for slug in CHANNELS}


def background_loop():
    time.sleep(1)
    while True:
        for slug, ch in STATE.items():
            entry = _resolved.get(slug)
            stale = not entry or time.time() - entry["at"] >= TOKEN_REFRESH
            if stale and not ch.running():
                try:
                    entry = resolve_channel(slug, force=True)
                    for u in (entry["video_url"], entry["audio_url"]):
                        fetch_track(entry, u)   # base para predecir el arranque en frio
                except Exception as e:
                    log(f"[{slug}] pre-resolucion fallo: {e}")
        time.sleep(60)


def watchdog_loop():
    while True:
        time.sleep(3)
        for ch in STATE.values():
            try:
                ch.watchdog()
            except Exception as e:
                log(f"[{ch.slug}] watchdog: {e}")


# ---------------------------------------------------------------------------
# Servidores HTTP
# ---------------------------------------------------------------------------

class BaseHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def reply(self, code, body=b"", ctype="text/plain; charset=utf-8", cache="no-cache, no-store"):
        if isinstance(body, str):
            body = body.encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", cache)
        self.send_header("Access-Control-Allow-Origin", "*")
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def log_message(self, fmt, *args):
        pass


class PublicHandler(BaseHandler):
    """Lo que entra por el tunel de Cloudflare."""

    def do_HEAD(self):
        self.do_GET()

    def do_GET(self):
        parts = urllib.parse.urlsplit(self.path)
        path = parts.path
        ip = self.headers.get("CF-Connecting-IP") or self.client_address[0]

        if path == "/health":
            return self.reply(200, "ok\n")

        m = re.match(r"^/live/([a-z0-9_-]+)/seg/(\d+)\.ts$", path)
        if m and m.group(1) in STATE:
            ch = STATE[m.group(1)]
            ch.touch(ip)
            data = ch.segment(int(m.group(2)))
            if data is None:
                return self.reply(404, "trozo vencido\n")
            return self.reply(200, data, "video/mp2t", "public, max-age=60")

        m = re.match(r"^/live/([a-z0-9_-]+)/warm$", path)
        if m and m.group(1) in STATE:
            # El Worker avisa en cuanto entrega el master: ffmpeg arranca ~0.3 s antes.
            STATE[m.group(1)].touch(None)
            threading.Thread(target=STATE[m.group(1)].playlist, kwargs={"wait": False}, daemon=True).start()
            return self.reply(204, "")

        m = re.match(r"^/live/([a-z0-9_-]+)/index\.m3u8$", path)
        if m and m.group(1) in STATE:
            ch = STATE[m.group(1)]
            ch.touch(ip)
            body = ch.playlist(wait=self.command != "HEAD")
            if body is None:
                return self.reply(503, "canal no disponible, reintenta\n")
            return self.reply(200, body, "application/vnd.apple.mpegurl")

        m = re.match(r"^/live/([a-z0-9_-]+)\.m3u8$", path)
        if m and m.group(1) in STATE:
            slug = m.group(1)
            STATE[slug].touch(ip)
            threading.Thread(target=STATE[slug].playlist, kwargs={"wait": False}, daemon=True).start()
            return self.reply(200, master_for(slug, f"{slug}/index.m3u8"), "application/vnd.apple.mpegurl")

        key = (self.headers.get("X-Bridge-Key") or "").strip() or \
            (urllib.parse.parse_qs(parts.query).get("key") or [""])[0].strip()
        if BRIDGE_KEY and key != BRIDGE_KEY:
            return self.reply(403, "Forbidden\n")

        if path in ("/", "/estado", "/diag"):
            info = {slug: ch.status() for slug, ch in STATE.items()}
            return self.reply(200, json.dumps(info, indent=2, ensure_ascii=False) + "\n",
                              "application/json; charset=utf-8")
        return self.reply(404, "No encontrado\n")


def master_for(slug, media_uri):
    entry = _resolved.get(slug)
    bw = (entry and entry["bw"]) or 2200000
    res = f",RESOLUTION={entry['res']}" if entry and entry["res"] else ""
    return ("#EXTM3U\n#EXT-X-VERSION:3\n"
            f"#EXT-X-STREAM-INF:BANDWIDTH={bw}{res}\n{media_uri}\n")


class InternalHandler(BaseHandler):
    """Solo para ffmpeg en 127.0.0.1:8788 (no pasa por el tunel)."""

    def do_GET(self):
        mc = re.match(r"^/c/([0-9a-f]{20})\.(m4s|mp4)$", self.path.split("?")[0])
        if mc:
            data = CACHE.get(mc.group(1))
            if data is None:
                return self.reply(502, "")
            return self.reply(200, data, "video/mp4")
        m = re.match(r"^/src/([a-z0-9_-]+)/(master|v|a)\.m3u8$", urllib.parse.urlsplit(self.path).path)
        if not m or m.group(1) not in STATE:
            return self.reply(404, "No encontrado\n")
        slug, kind = m.group(1), m.group(2)
        t0 = time.time()
        src = STATE[slug].build_src()
        ch = STATE[slug]
        if os.environ.get("DM_DEBUG"):
            log(f"[{slug}] src {kind} +{t0 - ch.started_at:.2f}s build {time.time() - t0:.2f}s")
        if not src:
            return self.reply(502, "fuente no disponible\n")
        if kind == "master":
            e = src["entry"]
            codecs = f',CODECS="{e["codecs"]}"' if e["codecs"] else ""
            body = ("#EXTM3U\n#EXT-X-VERSION:7\n"
                    '#EXT-X-MEDIA:TYPE=AUDIO,GROUP-ID="aud",NAME="und",DEFAULT=YES,AUTOSELECT=YES,URI="a.m3u8"\n'
                    f'#EXT-X-STREAM-INF:BANDWIDTH={e["bw"]}{codecs},AUDIO="aud"\nv.m3u8\n')
        else:
            body = src["video" if kind == "v" else "audio"]
        return self.reply(200, body, "application/vnd.apple.mpegurl")

    def read_body(self):
        if "chunked" in (self.headers.get("Transfer-Encoding") or "").lower():
            chunks = []
            while True:
                size_line = self.rfile.readline()
                if not size_line:
                    break
                size = int(size_line.split(b";")[0].strip() or b"0", 16)
                if size == 0:
                    while self.rfile.readline() not in (b"\r\n", b"\n", b""):
                        pass
                    break
                chunks.append(self.rfile.read(size))
                self.rfile.readline()
            return b"".join(chunks)
        length = int(self.headers.get("Content-Length") or 0)
        return self.rfile.read(length) if length else b""

    def do_PUT(self):
        data = self.read_body()
        self.close_connection = True
        m = re.match(r"^/ingest/([a-z0-9_-]+)/(\d+)/([A-Za-z0-9_.-]+)$", self.path)
        if m and m.group(1) in STATE:
            STATE[m.group(1)].ingest(int(m.group(2)), m.group(3), data)
            return self.reply(201, "")
        return self.reply(404, "")

    do_POST = do_PUT

    def do_DELETE(self):
        self.close_connection = True
        return self.reply(204, "")


class Server(ThreadingHTTPServer):
    daemon_threads = True
    request_queue_size = 64

    def handle_error(self, request, client_address):
        # ffmpeg cierra tras subir cada trozo sin leer la respuesta y los
        # reproductores cortan descargas al cambiar de canal: no es un error.
        import sys
        if isinstance(sys.exc_info()[1], (BrokenPipeError, ConnectionResetError, TimeoutError)):
            return
        super().handle_error(request, client_address)


def kill_orphans():
    """ffmpeg de una corrida anterior del servidor (seguirian bajando video)."""
    mark = f"{HOST}:{INTERNAL_PORT}/src/".encode()
    for pid in os.listdir("/proc"):
        if not pid.isdigit():
            continue
        try:
            with open(f"/proc/{pid}/cmdline", "rb") as f:
                if mark in f.read():
                    os.kill(int(pid), 9)
                    log(f"ffmpeg huerfano {pid} eliminado")
        except Exception:
            pass


if __name__ == "__main__":
    kill_orphans()
    log(f"Puente Dailymotion v3 (remux MPEG-TS) en http://{HOST}:{PORT}/ (interno {INTERNAL_PORT})")
    internal = Server((HOST, INTERNAL_PORT), InternalHandler)
    threading.Thread(target=internal.serve_forever, daemon=True).start()
    threading.Thread(target=background_loop, daemon=True).start()
    threading.Thread(target=watchdog_loop, daemon=True).start()
    Server((HOST, PORT), PublicHandler).serve_forever()
