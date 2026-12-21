/**
 * Proxy HLS para IPTV (Cloudflare Worker).
 *
 * Funcionalidades:
 *   1. /lista.m3u, /rd.m3u, /lista_limpia.m3u, /radios_rd.m3u
 *      Sirve las listas del repo con Content-Type "audio/x-mpegurl" (necesario
 *      para IPTV Smarters) y cache en el borde (caches.default, 5 min) sin el
 *      cache rigido de 7 dias de jsDelivr.
 *   2. /live/<canal>/playlist.m3u8
 *      Proxy para Grupo Telemicro (Telecentro 13, Telemicro 5, Digital 15)
 *      inyectando Referer. Si el master apunta directo al nodo IP con TLS
 *      propio (72.251.5.171:8443), los segmentos van directos sin gastar cuota.
 *   3. /tva/<canal>.m3u8 y /tvap?u=<url>
 *      Puente dual para tvabierta.net:
 *        - Sistema "canales" (/video/canales/<id>/portal-session -> cookie
 *          __Secure-tva-canal por canal en hls-us2.tvabierta.net).
 *        - Sistema "secure" (POST /api/tv/secure/session -> cookie global
 *          .tvabierta.net -> /secure-route/<id> -> /secure-hls/<id>.m3u8).
 *      Prueba automaticamente el sistema correspondiente, cae al otro si recibe
 *      404/410, recuerda que modo usa cada canal y comparte cookies en el cache
 *      local del datacenter de Cloudflare para no saturar el origen.
 *   4. /h/<payload>.<firma>/<ruta>
 *      Proxy firmado con HMAC-SHA256 (PROXY_KEY) para canales que exigen
 *      Referer o User-Agent (reescribe master, variantes, segmentos y claves).
 *   5. /pluto/<id>.m3u8 y /pluto/<region>/<id>.m3u8
 *      Genera y cachea tokens de boot.pluto.tv por region (mx/ar/cl LATAM,
 *      es Espana, us EE.UU.) usando X-Forwarded-For regional y redirige (302)
 *      al stitcher oficial para que el video no gaste peticiones del Worker.
 *   6. Proteccion opcional de cuota (/k/<CLIENT_KEY>/...):
 *      Si defines el secreto CLIENT_KEY en Cloudflare, el Worker exige ese
 *      prefijo en todas las rutas para que terceros no consuman tus 100k req/dia.
 *      Si CLIENT_KEY no esta definido, todas las rutas funcionan abiertas igual
 *      que siempre (100% retrocompatible).
 */

const ORIGIN = "https://live4.telemicro.com.do";
const REFERER = "https://telemicro.com.do/";

const REPO_RAW_BASE =
  "https://raw.githubusercontent.com/johancruzpolanco/iptvorg/main/";

const LIST_FILES = new Set([
  "lista.m3u",
  "rd.m3u",
  "lista_limpia.m3u",
  "radios_rd.m3u",
]);

const USER_AGENT =
  "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 " +
  "(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36";

const ALLOWED_LIVE_PATH = /^\/live\/[A-Za-z0-9_-]+\/[A-Za-z0-9_.-]+$/;

// --- Univision O&O (WXTV 41 Nueva York, etc. via nodo US del Worker) ---
const UNIVISION_ORIGIN = "https://streaming-live-fcdn.api.prd.univisionnow.com";
const UNIVISION_REFERER = "https://www.univisionnow.com/";
const UNIVISION_ROUTE =
  /^\/univision\/((?:wxtv|wltv|wgbo|kxln|kuvn|kmex|kftr|unieast|uniwest|galaeast|galawest|tudn)\/[A-Za-z0-9_=,+%./-]+)$/;

// --- Canales con cabeceras (/h/<payload>.<firma>/<ruta>) ---
const HDR_ROUTE = /^\/h\/([A-Za-z0-9_-]+)\.([A-Za-z0-9_-]+)(\/.*)$/;
const HDR_SIG_BYTES = 16;

// --- Pluto TV (/pluto/<id>.m3u8 o /pluto/<region>/<id>.m3u8) ---
const PLUTO_ROUTE = /^\/pluto\/(?:([a-z]{2})\/)?([0-9a-f]{24})\.m3u8$/;
const PLUTO_BOOT = "https://boot.pluto.tv/v4/start";
const PLUTO_TOKEN_TTL_MS = 6 * 60 * 60 * 1000;

// IPs por region para que boot.pluto.tv emita un JWT valido para esa parrilla.
const PLUTO_XFF = {
  mx: "200.68.128.83",
  ar: "190.210.0.1",
  cl: "190.196.70.1",
  es: "88.1.0.1",
  us: "8.8.8.8",
};

const plutoSessions = new Map(); // region -> { at, token, stitcher, params }

// --- tvabierta (puente dual: "canales" + "secure") ---
const TVA_SESSION_URL = "https://tvabierta.net/api/tv/secure/session";
const TVA_ROUTE_BASE = "https://hls.tvabierta.net/secure-route/";
const TVA_CANALES_ORIGIN = "https://hls-us2.tvabierta.net";
const TVA_CANALES_MEDIA = TVA_CANALES_ORIGIN + "/video/canales/";

const TVA_SECURE_HOSTS = new Set([
  "hls-us2.tvabierta.net",
  "hls-us.tvabierta.net",
  "ca.tvabierta.net",
  "hls.tvabierta.net",
]);

const TVA_SESSION_TTL_MS = 4 * 60 * 1000;
const TVA_MODE_TTL_MS = 10 * 60 * 1000;
const TVA_ROUTE = /^\/tva\/([A-Za-z0-9_-]+)\.m3u8$/;
const DM_ROUTE = /^\/dm\/([a-z0-9_-]+)(?:\/(video|audio|v\d+))?\.m3u8$/;
const TVA_CANAL_PATH_RX = /^\/video\/canales\/([A-Za-z0-9_-]+)\//;

// IPs bloqueadas por abuso de cuota y bloqueo de bots VLC fuera de RD.
const BLOQUEADAS = new Set([
  "148.75.197.164",
  "38.49.172.121",
  "40.233.119.34",
]);

// Canales que sabemos que usan /video/canales/<id>/portal-session para ahorrar
// una ida en frio (si cambia, el fallback automatico corrige el modo en memoria).
const TVA_CANALES_HINT = new Set([
  "004", "005", "007", "008", "009", "010", "011", "023", "029", "033",
  "abcnews", "atb", "bloomberg", "boliviatv", "boliviatv2", "canatv",
  "caracol", "makinatv", "misioneltv", "nexxo", "nica4", "noticiasahora",
  "ntn24", "panamericana", "rte", "sinart", "telearuba",
  "telemicrointernacional", "tlt", "ucl", "wapa", "willax", "zol",
]);

let tvaGlobalSession = null; // { at, cookie }
const tvaCanalSessions = new Map(); // id -> { until, cookie }
const tvaModes = new Map(); // id -> "canales" | "secure"
let dmBridgeCache = { url: "", at: 0 };
const DM_BRIDGE_CACHE_TTL_MS = 30 * 1000;
const dmRawCache = new Map(); // slug -> { at, video_id, is_short, stream_inf, media_inf, video_url, audio_url, video_header, audio_header }
const dmInFlight = new Map(); // "slug/track" -> Promise<{ status, body, headers }>
let dmBundleCheckedAt = 0;
const DM_RAW_TTL_MS = 55 * 60 * 1000; // Tokens dmcdn duran horas; TV renueva cada ~50 min
const DM_BUNDLE_CHECK_TTL_MS = 2 * 60 * 1000;
const DM_VIDEO_WINDOW_SEC = 24; // 4 segs de 6s u 8 segs de 3s -> arranque ultrarapido
const DM_AUDIO_WINDOW_SEC = 42; // +18s extra para que audio SIEMPRE empiece antes del video
const DM_RANGE_BYTES = 16384; // HTTP 206 Range: descarga solo ultimos 16 KB (~100 ms vs 1.8 s)
const DM_VARIANT_CACHE_SEC = 2;

const CORS = {
  "Access-Control-Allow-Origin": "*",
  "Access-Control-Allow-Methods": "GET, HEAD, OPTIONS",
  "Access-Control-Allow-Headers": "Range",
  "Access-Control-Expose-Headers": "Content-Length, Content-Range",
};

export default {
  async fetch(request, env, ctx) {
    const clientIp = request.headers.get("CF-Connecting-IP") || "";
    if (BLOQUEADAS.has(clientIp)) {
      return new Response("Forbidden", { status: 403 });
    }
    const pais = request.cf && request.cf.country;
    const uaCliente = request.headers.get("User-Agent") || "";
    if (/VLC/i.test(uaCliente) && pais !== "DO") {
      return new Response("Forbidden", { status: 403 });
    }

    const rawUrl = new URL(request.url);
    const key = (env && env.PROXY_KEY) || "";
    const clientKey = ((env && env.CLIENT_KEY) || "").trim();
    const dmBridge = await resolveDmBridgeUrl(env);
    const dmBridgeKey = ((env && env.DM_BRIDGE_KEY) || "").trim();

    if (request.method === "OPTIONS") {
      return new Response(null, { status: 204, headers: CORS });
    }

    // Auto-registro del tunel y sync proactivo del bundle desde el TV.
    if (request.method === "POST" && rawUrl.pathname === "/dm/register") {
      return dmBridgeRegister(request, env);
    }
    if (request.method === "POST" && rawUrl.pathname === "/dm/sync") {
      return dmBridgeSync(request, env);
    }

    if (request.method !== "GET" && request.method !== "HEAD") {
      return new Response("Method not allowed", { status: 405, headers: CORS });
    }

    // Soporte opcional de prefijo /k/<token>/... para proteger la cuota diaria.
    let pathname = rawUrl.pathname;
    let baseSelf = rawUrl.origin;
    const km = pathname.match(/^\/k\/([^/]+)(\/.*)?$/);
    if (km) {
      if (clientKey && !constantTimeEqual(km[1], clientKey)) {
        return new Response("Clave de cliente invalida", { status: 403, headers: CORS });
      }
      baseSelf = rawUrl.origin + "/k/" + km[1];
      pathname = km[2] || "/";
    } else if (clientKey) {
      return new Response("Acceso restringido (falta /k/<CLIENT_KEY>/...)", {
        status: 403,
        headers: CORS,
      });
    }

    const url = new URL(rawUrl.href);
    url.pathname = pathname;

    // Pagina de estado / ayuda en la raiz.
    if (pathname === "/" || pathname === "") {
      return new Response(
        "Proxy IPTV Activo\n\n" +
          "Listas disponibles:\n" +
          "  Completa:       " + baseSelf + "/lista.m3u\n" +
          "  Solo RD:        " + baseSelf + "/rd.m3u\n" +
          "  Limpia (24/7):  " + baseSelf + "/lista_limpia.m3u\n" +
          "  Radios RD:      " + baseSelf + "/radios_rd.m3u\n\n" +
          "Puentes y rutas:\n" +
          "  Telemicro:      " + baseSelf + "/live/telecentrocast_1080p/playlist.m3u8\n" +
          "  Univision 41:   " + baseSelf + "/univision/wxtv/wxtv.isml/hls/wxtv.m3u8\n" +
          "  tvabierta:      " + baseSelf + "/tva/011.m3u8  (estado: " + baseSelf + "/tva/estado)\n" +
          "  Dailymotion:    " + baseSelf + "/dm/colorvision.m3u8  (diag: " + baseSelf + "/dm/diag) -> " +
          (dmBridge ? "ACTIVO" : "INACTIVO (falta DM_BRIDGE_URL)") + "\n" +
          "  Pluto TV:       " + baseSelf + "/pluto/mx/<id>.m3u8\n" +
          "  Cabeceras /h/:  " +
          (key ? "ACTIVO (PROXY_KEY configurada)" : "INACTIVO (falta secreto PROXY_KEY)") + "\n" +
          "  Proteccion /k/: " +
          (clientKey ? "ACTIVA (CLIENT_KEY configurada)" : "ABIERTA (CLIENT_KEY opcional no definida)") + "\n",
        { status: 200, headers: { "Content-Type": "text/plain; charset=utf-8", ...CORS } }
      );
    }

    // Servir cualquiera de las listas M3U generadas en el repositorio.
    const listName = pathname.startsWith("/") ? pathname.slice(1) : pathname;
    if (LIST_FILES.has(listName)) {
      return servePlaylistFile(request, listName, key, baseSelf, ctx);
    }

    // Compatibilidad hacia atras con enlaces antiguos de /teleantillas/playlist.m3u8.
    if (pathname === "/teleantillas/playlist.m3u8") {
      return dmEdgeProxy(request, "teleantillas", "", dmBridge, dmBridgeKey, baseSelf, env, ctx);
    }
    if (pathname === "/teleantillas/estado") {
      if (dmBridge) {
        return dmBridgeProxy(request, "/estado", dmBridge, dmBridgeKey, baseSelf);
      }
      return new Response(
        "Teleantillas usa /dm/teleantillas.m3u8 (configura DM_BRIDGE_URL en el Worker).\n",
        { status: 200, headers: { "Content-Type": "text/plain; charset=utf-8", ...CORS } }
      );
    }

    if (pathname === "/dm/estado" || pathname === "/dm/diag") {
      const targetPath = pathname === "/dm/diag" ? "/diag" : "/estado";
      return dmBridgeProxy(request, targetPath, dmBridge, dmBridgeKey, baseSelf);
    }

    const dm = pathname.match(DM_ROUTE);
    if (dm) {
      return dmEdgeProxy(request, dm[1], dm[2] || "", dmBridge, dmBridgeKey, baseSelf, env, ctx);
    }

    const hdr = pathname.match(HDR_ROUTE);
    if (hdr) {
      return headerProxy(request, url, hdr, key, baseSelf);
    }

    const pl = pathname.match(PLUTO_ROUTE);
    if (pl) {
      try {
        return await pluto(pl[1] || "mx", pl[2]);
      } catch (err) {
        return new Response("Pluto TV: " + err.message, { status: 502, headers: CORS });
      }
    }

    if (pathname === "/tva/estado") {
      return tvaStatus();
    }

    const tva = pathname.match(TVA_ROUTE);
    if (tva) {
      try {
        return await tvaChannel(tva[1], request, baseSelf);
      } catch (err) {
        return new Response("tvabierta: " + err.message, { status: 502, headers: CORS });
      }
    }

    if (pathname === "/tvap") {
      try {
        return await tvaProxy(request, url, baseSelf);
      } catch (err) {
        return new Response("tvabierta: " + err.message, { status: 502, headers: CORS });
      }
    }

    const uni = pathname.match(UNIVISION_ROUTE);
    if (uni) {
      return univision(request, url, uni[1], baseSelf);
    }

    if (!ALLOWED_LIVE_PATH.test(pathname)) {
      return new Response("Ruta no permitida", { status: 403, headers: CORS });
    }

    return telemicro(request, url, baseSelf);
  },
};

function constantTimeEqual(a, b) {
  if (typeof a !== "string" || typeof b !== "string" || a.length !== b.length) {
    return false;
  }
  let diff = 0;
  for (let i = 0; i < a.length; i++) {
    diff |= a.charCodeAt(i) ^ b.charCodeAt(i);
  }
  return diff === 0;
}

// ---------------------------------------------------------------------------
// Listas M3U con Cache API de borde
// ---------------------------------------------------------------------------

async function servePlaylistFile(request, fileName, key, baseSelf, ctx) {
  const cache = typeof caches !== "undefined" ? caches.default : null;
  const cacheKey = new Request(
    baseSelf + "/__list_cache/" + fileName + (key ? "?k=1" : "?k=0"),
    { method: "GET" }
  );

  if (cache && request.method === "GET") {
    const hit = await cache.match(cacheKey);
    if (hit) return hit;
  }

  let r;
  try {
    r = await fetch(REPO_RAW_BASE + fileName, {
      headers: { "User-Agent": USER_AGENT, Accept: "*/*" },
      cf: { cacheTtl: 300, cacheEverything: true },
    });
  } catch (err) {
    return new Response("Error obteniendo " + fileName + ": " + err, {
      status: 502,
      headers: CORS,
    });
  }
  if (!r.ok) {
    return new Response(fileName + " devolvio HTTP " + r.status, {
      status: r.status === 404 ? 404 : 502,
      headers: CORS,
    });
  }

  let text = await r.text();
  if (key && (/http-(?:referrer|user-agent)=/i.test(text) || /#EXTVLCOPT:http-/i.test(text))) {
    text = await rewriteList(text, key, baseSelf);
  }
  // Si se accede con /k/<CLIENT_KEY>/, ajusta los enlaces del propio Worker en la lista.
  const rawOrigin = new URL(baseSelf).origin;
  if (baseSelf !== rawOrigin) {
    text = text.split(rawOrigin + "/").join(baseSelf + "/");
  }

  const resp = new Response(request.method === "HEAD" ? null : text, {
    status: 200,
    headers: {
      "Content-Type": "audio/x-mpegurl; charset=utf-8",
      "Cache-Control": "public, max-age=300",
      ...CORS,
    },
  });

  if (cache && request.method === "GET") {
    const p = cache.put(cacheKey, resp.clone());
    if (ctx && typeof ctx.waitUntil === "function") ctx.waitUntil(p);
  }
  return resp;
}

// ---------------------------------------------------------------------------
// Telemicro
// ---------------------------------------------------------------------------

async function telemicro(request, url, baseSelf) {
  const path = url.pathname.replace(/^\/live\/55\//, "/live/telemicrocast_1080p/");
  const target = ORIGIN + path + url.search;
  let upstream;
  try {
    upstream = await fetchUpstream(request, target, { Referer: REFERER });
  } catch (err) {
    return new Response("Error contactando el origen: " + err, {
      status: 502,
      headers: CORS,
    });
  }
  if (request.method === "HEAD" || !upstream.ok || !url.pathname.endsWith(".m3u8")) {
    return passThrough(upstream, target);
  }
  const text = await upstream.text();
  return playlistResponse(text.split(ORIGIN + "/").join(baseSelf + "/"));
}

async function univision(request, url, subPath, baseSelf) {
  const target = UNIVISION_ORIGIN + "/" + subPath + url.search;
  let upstream;
  try {
    upstream = await fetchUpstream(request, target, {
      Referer: UNIVISION_REFERER,
      Origin: "https://www.univisionnow.com",
    });
  } catch (err) {
    return new Response("Error contactando Univision: " + err, {
      status: 502,
      headers: CORS,
    });
  }
  const finalBase = upstream.url || target;
  const ctype = (upstream.headers.get("Content-Type") || "").toLowerCase();
  const isM3U8 = /mpegurl/.test(ctype) || /\.m3u8$/i.test(new URL(finalBase).pathname);
  if (request.method === "HEAD" || !upstream.ok || !isM3U8) {
    return passThrough(upstream, target);
  }
  const wrap = (u) => {
    try {
      const abs = new URL(u, finalBase);
      if (abs.origin === UNIVISION_ORIGIN) {
        return baseSelf + "/univision" + abs.pathname + abs.search;
      }
      return abs.href;
    } catch (_) {
      return u;
    }
  };
  const body = (await upstream.text())
    .split(/\r?\n/)
    .map((line) => {
      const t = line.trim();
      if (!t) return line;
      if (t.startsWith("#")) {
        return line.replace(/URI="([^"]+)"/g, (_, u) => 'URI="' + wrap(u) + '"');
      }
      return wrap(t);
    })
    .join("\n");
  return playlistResponse(body);
}

function fetchUpstream(request, target, extraHeaders) {
  const headers = new Headers({
    "User-Agent": USER_AGENT,
    Accept: "*/*",
    ...extraHeaders,
  });
  const range = request && request.headers.get("Range");
  if (range) headers.set("Range", range);

  return fetch(target, {
    method: (request && request.method) || "GET",
    headers,
    redirect: "follow",
  });
}

function passThrough(upstream, target) {
  const out = new Headers(CORS);
  const ctype = upstream.headers.get("Content-Type");
  if (ctype) out.set("Content-Type", ctype);
  for (const h of ["Content-Length", "Content-Range", "Accept-Ranges"]) {
    const v = upstream.headers.get(h);
    if (v) out.set(h, v);
  }
  if (new URL(target).pathname.endsWith(".m3u8")) {
    out.set("Cache-Control", "no-cache, no-store, must-revalidate");
  } else {
    out.set("Cache-Control", "public, max-age=60");
  }
  return new Response(upstream.body, {
    status: upstream.status,
    statusText: upstream.statusText,
    headers: out,
  });
}

function playlistResponse(body) {
  return new Response(body, {
    status: 200,
    headers: {
      "Content-Type": "application/vnd.apple.mpegurl",
      "Cache-Control": "no-cache, no-store, must-revalidate",
      ...CORS,
    },
  });
}

// ---------------------------------------------------------------------------
// Canales con cabeceras (Referer / User-Agent) firmados con HMAC
// ---------------------------------------------------------------------------

let hmacKey = { secret: null, key: null };

async function headerProxy(request, url, match, key, baseSelf) {
  if (!key) {
    return new Response("Falta el secreto PROXY_KEY en el Worker", {
      status: 503,
      headers: CORS,
    });
  }
  const [, payload, sig, path] = match;
  let origin, referer, ua;
  try {
    if (!(await verifySig(key, payload, sig))) throw new Error("firma");
    [origin, referer, ua] = JSON.parse(b64urlDecode(payload));
  } catch (err) {
    return new Response("Token invalido", { status: 403, headers: CORS });
  }

  const target = origin + path + url.search;
  const extra = {};
  if (referer) {
    extra.Referer = referer;
    try {
      extra.Origin = new URL(referer).origin;
    } catch (_) {}
  }
  if (ua) extra["User-Agent"] = ua;

  let upstream;
  try {
    upstream = await fetchUpstream(request, target, extra);
  } catch (err) {
    return new Response("Error contactando el origen: " + err, {
      status: 502,
      headers: CORS,
    });
  }

  const final = upstream.url || target;
  const ctype = (upstream.headers.get("Content-Type") || "").toLowerCase();
  const named = /mpegurl/.test(ctype) || /\.m3u8?$/i.test(new URL(final).pathname);
  const maybe = !ctype || ctype.startsWith("text/");
  if (request.method === "HEAD" || !upstream.ok || !(named || maybe)) {
    return passThrough(upstream, target);
  }

  const text = await upstream.text();
  if (!text.trimStart().startsWith("#EXTM3U")) {
    return new Response(text, {
      status: upstream.status,
      headers: { ...CORS, "Content-Type": ctype || "text/plain" },
    });
  }
  return playlistResponse(
    await rewritePlaylist(text, final, referer, ua, key, baseSelf)
  );
}

async function rewritePlaylist(text, base, referer, ua, key, self) {
  const tokens = new Map();
  const wrap = async (u) => {
    let abs;
    try {
      abs = new URL(u, base);
    } catch (_) {
      return u;
    }
    if (abs.protocol !== "http:" && abs.protocol !== "https:") return u;
    return self + (await hdrPath(key, abs, referer, ua, tokens));
  };

  const out = [];
  for (const line of text.split(/\r?\n/)) {
    const t = line.trim();
    if (!t) {
      out.push(line);
    } else if (t.startsWith("#")) {
      let rewritten = "";
      let last = 0;
      for (const m of line.matchAll(/URI="([^"]+)"/g)) {
        rewritten += line.slice(last, m.index) + 'URI="' + (await wrap(m[1])) + '"';
        last = m.index + m[0].length;
      }
      out.push(rewritten + line.slice(last));
    } else {
      out.push(await wrap(t));
    }
  }
  return out.join("\n");
}

async function rewriteList(text, key, self) {
  const tokens = new Map();
  const out = [];
  let entry = null;
  for (const line of text.split(/\r?\n/)) {
    if (line.startsWith("#EXTINF")) {
      if (entry) out.push(...entry);
      entry = [line];
    } else if (!entry) {
      out.push(line);
    } else if (!line.trim() || line.startsWith("#")) {
      entry.push(line);
    } else {
      out.push(...(await rewriteEntry(entry, line.trim(), key, self, tokens)));
      entry = null;
    }
  }
  if (entry) out.push(...entry);
  return out.join("\n");
}

async function rewriteEntry(lines, link, key, self, tokens) {
  const extinf = lines[0];
  let referer = extinfAttr(extinf, "http-referrer");
  let ua = extinfAttr(extinf, "http-user-agent");

  const rest = [];
  for (const line of lines.slice(1)) {
    const m = line.match(/^#EXTVLCOPT:http-(referrer|user-agent)=(.*)$/i);
    if (!m) {
      rest.push(line);
    } else if (m[1].toLowerCase() === "referrer") {
      referer = referer || m[2].trim();
    } else {
      ua = ua || m[2].trim();
    }
  }

  let target = link;
  const bar = link.indexOf("|");
  if (bar !== -1) {
    target = link.slice(0, bar);
    for (const kv of link.slice(bar + 1).split("&")) {
      const i = kv.indexOf("=");
      if (i === -1) continue;
      let v = kv.slice(i + 1);
      try {
        v = decodeURIComponent(v);
      } catch (_) {}
      const k = kv.slice(0, i).toLowerCase();
      if (k === "referer" || k === "referrer") referer = referer || v;
      else if (k === "user-agent") ua = ua || v;
    }
  }

  let abs = null;
  try {
    abs = new URL(target);
  } catch (_) {}
  if (
    (!referer && !ua) ||
    !abs ||
    (abs.protocol !== "http:" && abs.protocol !== "https:")
  ) {
    return [...lines, link];
  }

  const clean = extinf.replace(/\s+http-(?:referrer|user-agent)="[^"]*"/g, "");
  return [clean, ...rest, self + (await hdrPath(key, abs, referer, ua, tokens))];
}

function extinfAttr(extinf, name) {
  const m = extinf.match(new RegExp("\\s" + name + '="([^"]*)"'));
  return m ? m[1].trim() : "";
}

async function hdrPath(key, abs, referer, ua, cache) {
  const id = abs.origin + "\n" + (referer || "") + "\n" + (ua || "");
  let token = cache.get(id);
  if (!token) {
    const fields = ua ? [abs.origin, referer || "", ua] : [abs.origin, referer || ""];
    const payload = b64urlEncode(new TextEncoder().encode(JSON.stringify(fields)));
    token = payload + "." + (await hmacSig(key, payload));
    cache.set(id, token);
  }
  return "/h/" + token + abs.pathname + abs.search;
}

async function hmacSig(secret, data) {
  if (hmacKey.secret !== secret) {
    hmacKey = {
      secret,
      key: await crypto.subtle.importKey(
        "raw",
        new TextEncoder().encode(secret),
        { name: "HMAC", hash: "SHA-256" },
        false,
        ["sign"]
      ),
    };
  }
  const mac = await crypto.subtle.sign(
    "HMAC",
    hmacKey.key,
    new TextEncoder().encode(data)
  );
  return b64urlEncode(new Uint8Array(mac).slice(0, HDR_SIG_BYTES));
}

async function verifySig(secret, payload, sig) {
  const expected = await hmacSig(secret, payload);
  return constantTimeEqual(expected, sig);
}

function b64urlEncode(bytes) {
  let bin = "";
  for (const b of bytes) bin += String.fromCharCode(b);
  return btoa(bin).replace(/\+/g, "-").replace(/\//g, "_").replace(/=+$/, "");
}

function b64urlDecode(s) {
  const bin = atob(s.replace(/-/g, "+").replace(/_/g, "/"));
  return new TextDecoder().decode(Uint8Array.from(bin, (c) => c.charCodeAt(0)));
}

// ---------------------------------------------------------------------------
// Pluto TV multi-region (mx / ar / cl / es / us)
// ---------------------------------------------------------------------------

async function pluto(region, id) {
  const reg = PLUTO_XFF[region] ? region : "mx";
  const s = await plutoToken(reg);
  const target =
    s.stitcher + "/v2/stitch/hls/channel/" + id + "/master.m3u8?" + s.params +
    "&jwt=" + encodeURIComponent(s.token) + "&masterJWTPassthrough=true";
  return new Response(null, {
    status: 302,
    headers: { Location: target, "Cache-Control": "no-store", ...CORS },
  });
}

async function plutoToken(region) {
  const current = plutoSessions.get(region);
  if (current && Date.now() - current.at < PLUTO_TOKEN_TTL_MS) {
    return current;
  }
  const q = new URLSearchParams({
    appName: "web",
    appVersion: "9.0.0",
    deviceVersion: "126.0.0",
    deviceModel: "web",
    deviceMake: "chrome",
    deviceType: "web",
    clientID: crypto.randomUUID(),
    clientModelNumber: "1.0.0",
    serverSideAds: "false",
  });
  const r = await fetch(PLUTO_BOOT + "?" + q, {
    headers: {
      "User-Agent": USER_AGENT,
      Accept: "application/json",
      "X-Forwarded-For": PLUTO_XFF[region] || PLUTO_XFF.mx,
    },
  });
  const data = await r.json().catch(() => null);
  const stitcher = data && data.servers && data.servers.stitcher;
  if (!r.ok || !data || !data.sessionToken || !stitcher) {
    throw new Error("boot.pluto.tv (" + region + ") HTTP " + r.status);
  }
  const session = {
    at: Date.now(),
    token: data.sessionToken,
    stitcher: stitcher.replace(/\/+$/, ""),
    params: data.stitcherParams || "",
  };
  plutoSessions.set(region, session);
  return session;
}

// ---------------------------------------------------------------------------
// tvabierta: puente dual ("canales" por canal + "secure" global)
// ---------------------------------------------------------------------------

function extractCookies(headers) {
  let list = [];
  if (typeof headers.getSetCookie === "function") {
    list = headers.getSetCookie();
  } else {
    const sc = headers.get("set-cookie");
    if (sc) list = [sc];
  }
  return list.map((c) => c.split(";")[0].trim()).filter(Boolean).join("; ");
}

async function cacheGetCookie(cachePath) {
  try {
    if (typeof caches === "undefined") return null;
    const hit = await caches.default.match("https://tva-cache.local/" + cachePath);
    if (!hit) return null;
    return await hit.json();
  } catch (_) {
    return null;
  }
}

async function cachePutCookie(cachePath, obj, maxAgeSec) {
  try {
    if (typeof caches === "undefined") return;
    await caches.default.put(
      "https://tva-cache.local/" + cachePath,
      new Response(JSON.stringify(obj), {
        headers: {
          "Content-Type": "application/json",
          "Cache-Control": "public, max-age=" + Math.max(15, Math.floor(maxAgeSec)),
        },
      })
    );
  } catch (_) {}
}

/** Cookie global de /api/tv/secure/session (.tvabierta.net), renovada cada 4 min. */
async function tvaGlobalCookie(force) {
  if (!force && tvaGlobalSession && Date.now() - tvaGlobalSession.at < TVA_SESSION_TTL_MS) {
    return tvaGlobalSession.cookie;
  }
  if (!force) {
    const cached = await cacheGetCookie("global");
    if (cached && cached.cookie && Date.now() < cached.until) {
      tvaGlobalSession = { at: Date.now(), cookie: cached.cookie };
      return cached.cookie;
    }
  }
  const r = await fetch(TVA_SESSION_URL, {
    method: "POST",
    headers: {
      "User-Agent": USER_AGENT,
      Accept: "*/*",
      Origin: "https://tvabierta.net",
      Referer: "https://tvabierta.net/",
    },
  });
  const jar = extractCookies(r.headers);
  if (!r.ok || !jar) {
    throw new Error("secure/session no dio cookie (HTTP " + r.status + ")");
  }
  tvaGlobalSession = { at: Date.now(), cookie: jar };
  await cachePutCookie("global", { cookie: jar, until: Date.now() + TVA_SESSION_TTL_MS }, 240);
  return jar;
}

/** Cookie propia por canal (/video/canales/<id>/portal-session -> __Secure-tva-canal). */
async function tvaCanalCookie(id, force) {
  const mem = tvaCanalSessions.get(id);
  if (!force && mem && Date.now() < mem.until) {
    return mem.cookie;
  }
  if (!force) {
    const cached = await cacheGetCookie("canal/" + id);
    if (cached && cached.cookie && Date.now() < cached.until) {
      tvaCanalSessions.set(id, cached);
      return cached.cookie;
    }
  }
  const r = await fetch(TVA_CANALES_MEDIA + id + "/portal-session", {
    method: "POST",
    headers: {
      "User-Agent": USER_AGENT,
      Accept: "application/json",
      Origin: "https://tvabierta.net",
      Referer: "https://tvabierta.net/",
    },
  });
  const jar = extractCookies(r.headers);
  const data = await r.json().catch(() => null);
  if (!r.ok || !jar) {
    throw new Error("portal-session " + id + ": HTTP " + r.status);
  }
  const ttlSec = data && Number.isFinite(data.ttl) && data.ttl >= 30 ? Math.min(90, data.ttl / 2) : 60;
  const entry = { cookie: jar, until: Date.now() + ttlSec * 1000 };
  tvaCanalSessions.set(id, entry);
  await cachePutCookie("canal/" + id, entry, ttlSec);
  return jar;
}

async function tvaFetchWithCookie(target, cookie, request) {
  const headers = new Headers({
    "User-Agent": USER_AGENT,
    Accept: "*/*",
    Origin: "https://tvabierta.net",
    Referer: "https://tvabierta.net/",
    Cookie: cookie,
  });
  const range = request && request.headers.get("Range");
  if (range) headers.set("Range", range);
  return fetch(target, {
    method: (request && request.method) || "GET",
    headers,
    redirect: "follow",
  });
}

/** Intenta abrir un canal por el sistema "canales" (/video/canales/<id>/<id>.m3u8). */
async function tvaTryCanales(name, request) {
  const media = TVA_CANALES_MEDIA + name + "/" + name + ".m3u8";
  let r = null;
  for (const force of [false, true]) {
    const cookie = await tvaCanalCookie(name, force);
    r = await tvaFetchWithCookie(media, cookie, request);
    if ((r.status === 401 || r.status === 403) && !force) continue;
    break;
  }
  return { r, media };
}

/** Intenta abrir un canal por el sistema "secure" (/secure-route/<id> -> /secure-hls/<id>.m3u8). */
async function tvaTrySecure(name, request) {
  let r = null;
  let media = null;
  for (const force of [false, true]) {
    const cookie = await tvaGlobalCookie(force);
    const rr = await tvaFetchWithCookie(TVA_ROUTE_BASE + name, cookie, null);
    if ((rr.status === 401 || rr.status === 403) && !force) continue;
    if (!rr.ok) throw new Error("secure-route " + name + ": HTTP " + rr.status);
    const data = await rr.json().catch(() => null);
    let origin;
    try {
      origin = new URL(data.url);
    } catch (_) {
      throw new Error("secure-route sin url");
    }
    if (origin.protocol !== "https:" || !TVA_SECURE_HOSTS.has(origin.hostname)) {
      throw new Error("nodo no permitido: " + (data && data.url));
    }
    media = origin.origin + "/secure-hls/" + name + ".m3u8";
    r = await tvaFetchWithCookie(media, cookie, request);
    if ((r.status === 401 || r.status === 403) && !force) continue;
    break;
  }
  return { r, media };
}

/** /tva/<canal>.m3u8: prueba primero el sistema recordado/esperado y cae al otro si falla. */
async function tvaChannel(name, request, self) {
  const known = tvaModes.get(name);
  const fresh = known && Date.now() - known.at < TVA_MODE_TTL_MS;
  const preferred = fresh
    ? known.mode
    : TVA_CANALES_HINT.has(name)
    ? "canales"
    : "secure";
  const order = preferred === "canales" ? ["canales", "secure"] : ["secure", "canales"];

  let lastErr = null;
  let lastResp = null;
  let lastMedia = null;

  for (const mode of order) {
    try {
      const res =
        mode === "canales"
          ? await tvaTryCanales(name, request)
          : await tvaTrySecure(name, request);
      if (res.r && res.r.ok) {
        tvaModes.set(name, { mode, at: Date.now() });
        return tvaDeliver(res.r, res.media, request, self);
      }
      if (!lastResp && res.r) {
        lastResp = res.r;
        lastMedia = res.media;
      }
    } catch (err) {
      lastErr = err;
    }
  }

  tvaModes.delete(name);
  if (lastResp) {
    return tvaDeliver(lastResp, lastMedia, request, self);
  }
  throw lastErr || new Error("sin respuesta en ambos sistemas");
}

/** /tvap?u=<url absoluta>: sirve variantes y segmentos con la cookie correspondiente. */
async function tvaProxy(request, url, self) {
  let target;
  try {
    target = new URL(url.searchParams.get("u") || "");
  } catch (_) {
    return new Response("Ruta invalida", { status: 400, headers: CORS });
  }
  if (target.protocol !== "https:" || !TVA_SECURE_HOSTS.has(target.hostname)) {
    return new Response("Ruta no permitida", { status: 403, headers: CORS });
  }

  const cm = target.pathname.match(TVA_CANAL_PATH_RX);
  let r;
  if (cm && target.origin === TVA_CANALES_ORIGIN) {
    const canalId = cm[1];
    r = await tvaFetchWithCookie(target.href, await tvaCanalCookie(canalId, false), request);
    if (r.status === 401 || r.status === 403) {
      r = await tvaFetchWithCookie(target.href, await tvaCanalCookie(canalId, true), request);
    }
  } else {
    r = await tvaFetchWithCookie(target.href, await tvaGlobalCookie(false), request);
    if (r.status === 401 || r.status === 403) {
      r = await tvaFetchWithCookie(target.href, await tvaGlobalCookie(true), request);
    }
  }
  return tvaDeliver(r, target.href, request, self);
}

async function tvaDeliver(r, base, request, self) {
  const ctype = r.headers.get("Content-Type") || "";
  const isM3U8 =
    /mpegurl/i.test(ctype) || new URL(base).pathname.endsWith(".m3u8");
  if ((request && request.method === "HEAD") || !r.ok || !isM3U8) {
    return passThrough(r, base);
  }
  const finalBase = r.url || base;
  const wrap = (u) =>
    self + "/tvap?u=" + encodeURIComponent(new URL(u, finalBase).href);
  const body = (await r.text())
    .split(/\r?\n/)
    .map((line) => {
      if (!line) return line;
      if (line.startsWith("#")) {
        return line.replace(/URI="([^"]+)"/g, (_, u) => 'URI="' + wrap(u) + '"');
      }
      return wrap(line);
    })
    .join("\n");
  return playlistResponse(body);
}

async function tvaStatus() {
  const lines = ["Estado del puente tvabierta:"];
  try {
    const c11 = await tvaTryCanales("011", null);
    lines.push(
      "  [canales] Telesistema (011) -> " + c11.media + " (HTTP " + c11.r.status + ")"
    );
  } catch (err) {
    lines.push("  [canales] FALLO en 011: " + err.message);
  }
  try {
    const c20 = await tvaTrySecure("020", null);
    lines.push(
      "  [secure]  Cielo TV (020)    -> " + c20.media + " (HTTP " + c20.r.status + ")"
    );
  } catch (err) {
    lines.push("  [secure]  FALLO en 020: " + err.message);
  }
  if (tvaModes.size) {
    lines.push("\nCanales resueltos en este nodo:");
    for (const [id, m] of tvaModes) {
      lines.push("  " + id + ": " + m.mode);
    }
  }
  return new Response(lines.join("\n") + "\n", {
    status: 200,
    headers: {
      "Content-Type": "text/plain; charset=utf-8",
      "Cache-Control": "no-store",
      ...CORS,
    },
  });
}

// ---------------------------------------------------------------------------
// Micro-puente externo de Dailymotion (Color Vision, Teleantillas, Telesistema)
// ---------------------------------------------------------------------------

async function resolveDmBridgeUrl(env) {
  const now = Date.now();
  if (dmBridgeCache.url && now - dmBridgeCache.at < DM_BRIDGE_CACHE_TTL_MS) {
    return dmBridgeCache.url;
  }
  if (env && env.DM_BRIDGE) {
    try {
      const kvUrl = ((await env.DM_BRIDGE.get("url")) || "").trim().replace(/\/+$/, "");
      if (kvUrl) {
        dmBridgeCache = { url: kvUrl, at: now };
        return kvUrl;
      }
    } catch (_) {}
  }
  const fallback = ((env && env.DM_BRIDGE_URL) || "").trim().replace(/\/+$/, "");
  if (fallback) {
    dmBridgeCache = { url: fallback, at: now };
  }
  return fallback;
}

async function dmBridgeRegister(request, env) {
  const expectedKey = ((env && (env.DM_BRIDGE_KEY || env.PROXY_KEY)) || "").trim();
  const providedKey = (request.headers.get("X-Bridge-Key") || "").trim();
  if (!expectedKey || !constantTimeEqual(providedKey, expectedKey)) {
    return new Response("Forbidden\n", { status: 403, headers: CORS });
  }
  if (!env || !env.DM_BRIDGE) {
    return new Response("KV DM_BRIDGE no enlazado\n", { status: 503, headers: CORS });
  }
  let body;
  try {
    body = await request.json();
  } catch (_) {
    return new Response("JSON invalido\n", { status: 400, headers: CORS });
  }
  const raw = String((body && body.url) || "").trim().replace(/\/+$/, "");
  let parsed;
  try {
    parsed = new URL(raw);
  } catch (_) {
    return new Response("URL invalida\n", { status: 400, headers: CORS });
  }
  if (parsed.protocol !== "https:") {
    return new Response("Solo se permiten URLs https://\n", { status: 400, headers: CORS });
  }
  await env.DM_BRIDGE.put("url", parsed.origin);
  dmBridgeCache = { url: parsed.origin, at: Date.now() };
  return new Response("OK: registrado " + parsed.origin + "\n", {
    status: 200,
    headers: { "Content-Type": "text/plain; charset=utf-8", ...CORS },
  });
}

async function dmBridgeSync(request, env) {
  const expectedKey = ((env && (env.DM_BRIDGE_KEY || env.PROXY_KEY)) || "").trim();
  const providedKey = (request.headers.get("X-Bridge-Key") || "").trim();
  if (!expectedKey || !constantTimeEqual(providedKey, expectedKey)) {
    return new Response("Forbidden\n", { status: 403, headers: CORS });
  }
  if (!env || !env.DM_BRIDGE) {
    return new Response("KV DM_BRIDGE no enlazado\n", { status: 503, headers: CORS });
  }
  let body;
  try {
    body = await request.json();
  } catch (_) {
    return new Response("JSON invalido\n", { status: 400, headers: CORS });
  }
  const channels = body && body.channels;
  if (!channels || typeof channels !== "object") {
    return new Response("Falta channels\n", { status: 400, headers: CORS });
  }
  const now = Date.now();
  const clean = {};
  for (const [slug, ch] of Object.entries(channels)) {
    if (ch && ch.video_url && ch.stream_inf) {
      clean[slug] = {
        at: ch.at || now,
        video_id: ch.video_id || "",
        is_short: Boolean(ch.is_short),
        height: ch.height || 0,
        stream_inf: ch.stream_inf,
        media_inf: ch.media_inf || "",
        video_url: ch.video_url,
        audio_url: ch.audio_url || "",
        video_header: ch.video_header || "",
        audio_header: ch.audio_header || "",
      };
      dmRawCache.set(slug, clean[slug]);
    }
  }
  await env.DM_BRIDGE.put("bundle_v2", JSON.stringify({ at: now, channels: clean }));
  dmBundleCheckedAt = now;
  return new Response("OK: synced " + Object.keys(clean).length + " channels (v2)\n", {
    status: 200,
    headers: { "Content-Type": "text/plain; charset=utf-8", ...CORS },
  });
}

async function dmFetchChannel(slug, bridgeBase, bridgeKey, env, force) {
  const now = Date.now();
  const cached = dmRawCache.get(slug);
  if (!force && cached && now - cached.at < DM_RAW_TTL_MS) {
    return cached;
  }
  // 1. Leer bundle_v2 pre-sincronizado desde Cloudflare KV (~20 ms, cero salto al TV).
  if (!force && env && env.DM_BRIDGE && now - dmBundleCheckedAt > DM_BUNDLE_CHECK_TTL_MS) {
    dmBundleCheckedAt = now;
    try {
      const rawBundle = await env.DM_BRIDGE.get("bundle_v2", "json");
      if (rawBundle && rawBundle.channels && now - (rawBundle.at || 0) < DM_RAW_TTL_MS) {
        for (const [k, v] of Object.entries(rawBundle.channels)) {
          if (v && v.video_url) {
            dmRawCache.set(k, v);
          }
        }
        const hit = dmRawCache.get(slug);
        if (hit && now - hit.at < DM_RAW_TTL_MS) return hit;
      }
    } catch (_) {}
  }
  // 2. Fallback: consultar al TV via tunel (y guardar en memoria).
  if (!bridgeBase) {
    throw new Error("sin bundle en KV y sin DM_BRIDGE_URL");
  }
  const headers = new Headers({ "User-Agent": USER_AGENT, Accept: "application/json" });
  if (bridgeKey) headers.set("X-Bridge-Key", bridgeKey);
  const url = bridgeBase + "/dm-raw/" + slug + ".json" + (force ? "?force=1" : "");
  const r = await fetch(url, { headers, redirect: "follow" });
  if (!r.ok) {
    throw new Error("dm-raw " + slug + " HTTP " + r.status);
  }
  const data = await r.json();
  if (!data || !data.video_url) {
    throw new Error("dm-raw " + slug + " invalido");
  }
  const entry = { at: data.at || Date.now(), ...data };
  dmRawCache.set(slug, entry);
  return entry;
}

/**
 * Construye el master minimalista (1 video + 1 audio).
 * SIEMPRE enruta video y audio por /dm/<slug>/video.m3u8 y /audio.m3u8 para
 * garantizar que la ventana de audio (42s) cubra 100% la de video (24s) —
 * incluso en Teleantillas (/s/), cuyo video nativo en dmcdn empieza 64s antes
 * que su audio y traba a IjkPlayer.
 */
function dmBuildMaster(slug, ch, baseSelf) {
  const out = ["#EXTM3U", "#EXT-X-VERSION:7"];
  const warmTracks = ["video"];
  if (ch.media_inf && ch.audio_url) {
    const mediaLine = ch.media_inf.replace(
      /URI="[^"]+"/,
      'URI="' + baseSelf + "/dm/" + slug + '/audio.m3u8"'
    );
    out.push(mediaLine);
    warmTracks.push("audio");
  }
  out.push(ch.stream_inf, baseSelf + "/dm/" + slug + "/video.m3u8");
  return { body: out.join("\n") + "\n", warmTracks };
}

/**
 * Ensambla una variante en vivo usando SOLO los ultimos 16 KB (HTTP 206 Range)
 * + la cabecera estatica (#EXT-X-MAP) ya guardada en el bundle.
 * CPU < 1 ms, red ~100 ms (vs 1.8 s descargando 3.2 MB).
 */
function dmTrimTail(tailTxt, staticHeader, baseUrl, isAudio) {
  const startIdx = tailTxt.indexOf("#EXTINF:");
  const chunk = startIdx !== -1 ? tailTxt.slice(startIdx) : tailTxt;

  const segments = [];
  let curTags = [];
  for (const rawLine of chunk.split(/\r?\n/)) {
    const s = rawLine.trim();
    if (!s) continue;
    if (
      s.startsWith("#EXTINF:") ||
      s.startsWith("#EXT-X-PROGRAM-DATE-TIME:") ||
      s.startsWith("#EXT-X-DISCONTINUITY")
    ) {
      curTags.push(s);
    } else if (s.startsWith("#")) {
      if (curTags.length) curTags.push(s);
    } else {
      segments.push({ tags: curTags, url: new URL(s, baseUrl).href, raw: s });
      curTags = [];
    }
  }

  const targetSec = isAudio ? DM_AUDIO_WINDOW_SEC : DM_VIDEO_WINDOW_SEC;
  let kept = segments;
  if (segments.length > 0) {
    let accSec = 0;
    let keepCount = 0;
    for (let i = segments.length - 1; i >= 0; i--) {
      const inf = segments[i].tags.find((t) => t.startsWith("#EXTINF:"));
      const dur = inf ? parseFloat(inf.slice(8)) : 6;
      accSec += Number.isFinite(dur) && dur > 0 ? dur : 6;
      keepCount++;
      if (accSec >= targetSec) break;
    }
    if (keepCount < segments.length) {
      kept = segments.slice(segments.length - keepCount);
    }
  }

  let newSeq = 0;
  if (kept.length > 0) {
    const mNum = kept[0].raw.match(/-(\d+)\.(?:m4s|ts)(?:[?#]|$)/i);
    if (mNum) newSeq = parseInt(mNum[1], 10);
  }

  const headerLines = (staticHeader || "#EXTM3U\n#EXT-X-VERSION:6\n#EXT-X-TARGETDURATION:6").split(/\r?\n/);
  const out = [];
  let insertedSeq = false;
  for (const h of headerLines) {
    const t = h.trim();
    if (!t || t.startsWith("#EXT-X-MEDIA-SEQUENCE:")) continue;
    out.push(t);
    if (t.startsWith("#EXT-X-TARGETDURATION:")) {
      out.push("#EXT-X-MEDIA-SEQUENCE:" + newSeq);
      insertedSeq = true;
    }
  }
  if (!insertedSeq) out.push("#EXT-X-MEDIA-SEQUENCE:" + newSeq);
  for (const seg of kept) {
    for (const t of seg.tags) out.push(t);
    out.push(seg.url);
  }
  return out.join("\n") + "\n";
}

function dmExtractHeaderFromFull(txt, baseUrl) {
  const head = txt.length > 1200 ? txt.slice(0, 1200) : txt;
  const lines = [];
  for (const rawLine of head.split(/\r?\n/)) {
    const s = rawLine.trim();
    if (!s) continue;
    if (s.startsWith("#EXTINF:") || s.startsWith("#EXT-X-PROGRAM-DATE-TIME:")) break;
    if (s.startsWith("#EXT-X-MEDIA-SEQUENCE:")) continue;
    if (s.startsWith("#")) {
      lines.push(
        s.includes('URI="')
          ? s.replace(/URI="([^"]+)"/g, (_, u) => 'URI="' + new URL(u, baseUrl).href + '"')
          : s
      );
    }
  }
  return lines.join("\n");
}

async function dmFetchTrack(slug, track, ch, bridgeBase, bridgeKey, env) {
  const isAudio = track === "audio";
  const key = slug + "/" + track;
  const cache = typeof caches !== "undefined" ? caches.default : null;
  const cacheKey = new Request("https://dm-v2.local/" + key + ".m3u8");
  if (cache) {
    const hit = await cache.match(cacheKey);
    if (hit) return hit;
  }

  // Singleflight: si el pre-warm del master ya esta descargando esta pista,
  // reutiliza la misma promesa en vez de abrir una segunda peticion a dmcdn.
  let pending = dmInFlight.get(key);
  if (!pending) {
    pending = (async () => {
      let curCh = ch;
      let target = isAudio ? curCh.audio_url : curCh.video_url;
      let staticHdr = isAudio ? curCh.audio_header : curCh.video_header;

      const fetchOne = async (u, useRange) => {
        const h = { "User-Agent": USER_AGENT };
        if (useRange) h.Range = "bytes=-" + DM_RANGE_BYTES;
        return fetch(u, { headers: h, cf: { cacheTtl: 0 } });
      };

      // En /s/ (2 KB) pedir completo; en /d/ con cabecera estatica pedir solo ultimos 16 KB.
      const wantRange = !curCh.is_short && Boolean(staticHdr);
      let r = target ? await fetchOne(target, wantRange) : null;
      if (!r || (!r.ok && r.status !== 206)) {
        curCh = await dmFetchChannel(slug, bridgeBase, bridgeKey, env, true);
        target = isAudio ? curCh.audio_url : curCh.video_url;
        staticHdr = isAudio ? curCh.audio_header : curCh.video_header;
        if (!target) {
          return { status: 404, body: "Pista no disponible\n", isM3u8: false };
        }
        r = await fetchOne(target, !curCh.is_short && Boolean(staticHdr));
      }
      if (!r.ok && r.status !== 206) {
        return { status: 502, body: "dmcdn HTTP " + r.status + "\n", isM3u8: false };
      }

      const txt = await r.text();
      const finalUrl = r.url || target;
      if (!staticHdr) {
        staticHdr = dmExtractHeaderFromFull(txt, finalUrl);
        if (isAudio) curCh.audio_header = staticHdr;
        else curCh.video_header = staticHdr;
      }
      const body = dmTrimTail(txt, staticHdr, finalUrl, isAudio);
      if (cache) {
        await cache.put(
          cacheKey,
          new Response(body, {
            status: 200,
            headers: {
              "Content-Type": "application/vnd.apple.mpegurl",
              "Cache-Control": "public, max-age=" + DM_VARIANT_CACHE_SEC,
              ...CORS,
            },
          })
        );
      }
      return { status: 200, body, isM3u8: true };
    })().finally(() => {
      dmInFlight.delete(key);
    });
    dmInFlight.set(key, pending);
  }

  const res = await pending;
  if (!res.isM3u8) {
    return new Response(res.body, { status: res.status, headers: CORS });
  }
  return new Response(res.body, {
    status: 200,
    headers: {
      "Content-Type": "application/vnd.apple.mpegurl",
      "Cache-Control": "public, max-age=" + DM_VARIANT_CACHE_SEC,
      ...CORS,
    },
  });
}

async function dmEdgeProxy(request, slug, sub, bridgeBase, bridgeKey, baseSelf, env, ctx) {
  try {
    const ch = await dmFetchChannel(slug, bridgeBase, bridgeKey, env, false);
    if (!sub) {
      const { body, warmTracks } = dmBuildMaster(slug, ch, baseSelf);
      if (ctx && typeof ctx.waitUntil === "function" && warmTracks.length) {
        ctx.waitUntil(
          Promise.all(
            warmTracks.map((t) =>
              dmFetchTrack(slug, t, ch, bridgeBase, bridgeKey, env).catch(() => null)
            )
          )
        );
      }
      if (request && request.method === "HEAD") {
        return new Response(null, {
          status: 200,
          headers: { "Content-Type": "application/vnd.apple.mpegurl", ...CORS },
        });
      }
      return playlistResponse(body);
    }

    // Mapeo retrocompatible por si un reproductor tenia v0/v1/v2 en cache
    const track =
      sub === "audio" || sub === "v0" || sub === "v1" ? "audio" : "video";
    const resp = await dmFetchTrack(slug, track, ch, bridgeBase, bridgeKey, env);
    if (request && request.method === "HEAD") {
      return new Response(null, { status: resp.status, headers: resp.headers });
    }
    return resp;
  } catch (err) {
    return new Response("Error /dm/" + slug + ": " + err.message + "\n", {
      status: 502,
      headers: CORS,
    });
  }
}

async function dmBridgeProxy(request, path, bridgeBase, bridgeKey, baseSelf) {
  if (!bridgeBase) {
    return new Response(
      "Falta configurar la variable DM_BRIDGE_URL en el Worker (ej. https://iptvorg-dm-bridge.onrender.com)\n",
      { status: 503, headers: { "Content-Type": "text/plain; charset=utf-8", ...CORS } }
    );
  }
  const headers = new Headers({ "User-Agent": USER_AGENT, Accept: "*/*" });
  if (bridgeKey) headers.set("X-Bridge-Key", bridgeKey);

  let upstream;
  try {
    upstream = await fetch(bridgeBase + path, {
      method: (request && request.method) || "GET",
      headers,
      redirect: "follow",
    });
  } catch (err) {
    return new Response("Error contactando DM_BRIDGE_URL: " + err, {
      status: 502,
      headers: CORS,
    });
  }

  const ctype = upstream.headers.get("Content-Type") || "text/plain; charset=utf-8";
  if ((request && request.method === "HEAD") || !upstream.ok || !/mpegurl/i.test(ctype)) {
    return new Response(request && request.method === "HEAD" ? null : upstream.body, {
      status: upstream.status,
      headers: {
        "Content-Type": ctype,
        "Cache-Control": "no-cache, no-store",
        ...CORS,
      },
    });
  }

  let body = await upstream.text();
  // En el master (/dm/<slug>.m3u8), convierte rutas relativas /dm/... en URLs absolutas del Worker.
  if (/^\/dm\/[a-z0-9_-]+\.m3u8$/.test(path)) {
    body = body
      .split(/\r?\n/)
      .map((line) => {
        const t = line.trim();
        if (t.startsWith("/dm/")) return baseSelf + t;
        if (t.startsWith("#") && line.includes('URI="/dm/')) {
          return line.replace(/URI="(\/dm\/[^"]+)"/g, (_, p) => 'URI="' + baseSelf + p + '"');
        }
        return line;
      })
      .join("\n");
  }
  return playlistResponse(body);
}
