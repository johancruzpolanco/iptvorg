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
 *   6. /ts/<id>.m3u8 (y /dm/colorvision.m3u8)
 *      Canales que tvabierta publica en fMP4 con audio aparte
 *      (tvabierta.net/dm/<id>.m3u8): el Worker los pasa a HLS v3 MPEG-TS sin
 *      recodificar, para que IPTV Smarters los reproduzca bien y sin usar el TV.
 *   7. Proteccion opcional de cuota (/k/<CLIENT_KEY>/...):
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

// --- tvabierta /dm/ (fMP4 -> MPEG-TS en el Worker) ---
const TVD_BASE = "https://tvabierta.net/dm/";
const TVD_ROUTE =
  /^\/ts\/(x[0-9a-z]{4,8})(?:\.m3u8|\/(\d{3,4})\/(?:index\.m3u8|(\d{1,10})-(\d)-(\d{1,10})-(\d)\.ts))$/;
// Canales de /dm/ que ya no necesitan el TV: tvabierta los publica en abierto.
const TVD_CHANNELS = { colorvision: "x7gy059" };

// Solo se atiende a IPs de Republica Dominicana (pais segun Cloudflare). Si no se
// conoce el pais, o es Tor ("T1"), tambien se bloquea.
const PAIS_PERMITIDO = "DO";
// Unica excepcion: build_list.py en GitHub Actions, que revisa los canales desde
// EE.UU. Manda en esta cabecera una firma HMAC hecha con PROXY_KEY.
const REVISION_HEADER = "X-Revision";
const REVISION_TEXTO = "revision-github";

// IPs bloqueadas por abuso de cuota, sean del pais que sean.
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
const DM_BRIDGE_CACHE_TTL_MS = 15 * 1000; // tras reiniciar el TV, la URL nueva llega en <~45 s
// Canales que el puente del TV remuxea a HLS v3 MPEG-TS (ver dm-bridge/tv_server.py).
const DM_SLUGS = new Set(["colorvision", "teleantillas", "telesistema", "coral"]);
const DM_BANDWIDTH = 2400000;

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
    if (pais !== PAIS_PERMITIDO && !(await esRevisionGithub(request, env))) {
      return new Response("Forbidden", { status: 403 });
    }

    const rawUrl = new URL(request.url);
    const key = (env && env.PROXY_KEY) || "";
    const clientKey = ((env && env.CLIENT_KEY) || "").trim();

    if (request.method === "OPTIONS") {
      return new Response(null, { status: 204, headers: CORS });
    }

    // Auto-registro del tunel del TV (una escritura KV por cada arranque del tunel).
    if (request.method === "POST" && rawUrl.pathname === "/dm/register") {
      return dmBridgeRegister(request, env);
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
      const dmBridge = await resolveDmBridgeUrl(env);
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
          "  Color Vision:   " + baseSelf + "/dm/colorvision.m3u8  (tvabierta, sin TV)\n" +
          "  Puente del TV:  " + baseSelf + "/dm/teleantillas.m3u8  (estado: " + baseSelf + "/dm/estado) -> " +
          (dmBridge ? "TV registrado" : "INACTIVO (el TV no ha registrado su tunel)") + "\n" +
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

    // Teleantillas, Telesistema 11 y Coral 39: el TV en RD los remuxea; aqui solo
    // se entrega un master minimo que apunta a su tunel, asi que cuesta 1 peticion
    // por cada vez que se abre el canal. Color Vision sale solo de tvabierta (/ts/)
    // y no usa el TV: si tvabierta falla, responde 502.
    if (pathname === "/teleantillas/playlist.m3u8") {
      return dmMaster("teleantillas", "", env, ctx);
    }
    if (pathname === "/dm/estado" || pathname === "/dm/diag" || pathname === "/teleantillas/estado") {
      return dmBridgeStatus(env);
    }
    const dm = pathname.match(DM_ROUTE);
    if (dm) {
      if (!dm[2] && Object.hasOwn(TVD_CHANNELS, dm[1])) {
        try {
          return await tvdOpen(TVD_CHANNELS[dm[1]], baseSelf);
        } catch (err) {
          return new Response("tvabierta /dm/: " + err.message, { status: 502, headers: CORS });
        }
      }
      return dmMaster(dm[1], dm[2] || "", env, ctx);
    }

    const tvd = pathname.match(TVD_ROUTE);
    if (tvd) {
      try {
        if (!tvd[2]) return await tvdOpen(tvd[1], baseSelf);
        if (!tvd[3]) return await tvdIndex(tvd[1], +tvd[2]);
        return await tvdSegment(
          request, tvd[1], +tvd[2], tvd.slice(3, 7).map(Number), rawUrl.searchParams, ctx
        );
      } catch (err) {
        return new Response("tvabierta /dm/: " + err.message, { status: 502, headers: CORS });
      }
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

async function esRevisionGithub(request, env) {
  const firma = request.headers.get(REVISION_HEADER);
  const secreto = (env && env.PROXY_KEY) || "";
  if (!firma || !secreto) return false;
  if (request.method !== "GET" && request.method !== "HEAD") return false;
  return verifySig(secreto, REVISION_TEXTO, firma);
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
  for (const [slug, id] of Object.entries(TVD_CHANNELS)) {
    try {
      const height = await tvdBestHeight(id);
      await tvdTracks(id, height);
      lines.push("  [dm->ts]  " + slug + " (" + id + ") -> " + height + "p en vivo, sin TV");
    } catch (err) {
      lines.push("  [dm->ts]  FALLO en " + slug + ": " + err.message);
    }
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
// tvabierta /dm/: fMP4 (audio y video separados) -> HLS v3 MPEG-TS, sin TV
// ---------------------------------------------------------------------------
//
// tvabierta publica algunos canales (hoy Color Vision y Telemedios) como
// https://tvabierta.net/dm/<id>.m3u8, en fMP4 con el audio en otra pista.
// IjkPlayer (IPTV Smarters) reproduce mal ese formato, asi que aqui se juntan
// las dos pistas en trozos MPEG-TS de ~6 s. No se recodifica: solo se cambia el
// envoltorio. Cada trozo se calcula con sus numeros, sin guardar estado, y
// queda en la cache del borde para los demas que vean el mismo canal.

const tvdPlaylists = new Map(); // url -> { at, text }
const tvdInits = new Map(); // url -> { at, info }
const TVD_PLAYLIST_TTL_MS = 2000;
const TVD_INIT_TTL_MS = 10 * 60 * 1000;
const TVD_MAX_AGE_S = 90; // playlist mas viejo que esto = senal congelada
const TVD_GROUP_S = 6; // duracion buscada de cada .ts
const TVD_LIST = 5; // trozos anunciados
const TVD_TIMEOUT_MS = 8000;

async function tvdFetch(path, ttl) {
  const r = await fetch(TVD_BASE + path, {
    headers: { "User-Agent": USER_AGENT, Accept: "*/*" },
    signal: AbortSignal.timeout(TVD_TIMEOUT_MS),
    ...(ttl ? { cf: { cacheTtl: ttl, cacheEverything: true } } : {}),
  });
  if (!r.ok) {
    if (r.body) await r.body.cancel();
    throw new Error(path.split("?")[0] + ": HTTP " + r.status);
  }
  return r;
}

async function tvdText(path) {
  const hit = tvdPlaylists.get(path);
  if (hit && Date.now() - hit.at < TVD_PLAYLIST_TTL_MS) return hit.text;
  const text = await (await tvdFetch(path)).text();
  if (!text.trimStart().startsWith("#EXTM3U")) throw new Error(path + ": no es un M3U8");
  if (tvdPlaylists.size > 50) tvdPlaylists.clear();
  tvdPlaylists.set(path, { at: Date.now(), text });
  return text;
}

/** Mejor calidad de video (hasta 720p) anunciada en el master. */
async function tvdBestHeight(id) {
  const text = await tvdText(id + ".m3u8");
  const heights = [...text.matchAll(/live-h264-(\d+)\.m3u8/g)].map((m) => +m[1]);
  const ok = heights.filter((h) => h <= 720);
  const best = Math.max(...(ok.length ? ok : heights));
  if (!Number.isFinite(best)) throw new Error(id + ": master sin video h264");
  return best;
}

/** Trozos { n, dur, pdt } de una pista y el parametro startdate de su emision. */
function tvdParse(text, track) {
  const rx = new RegExp("^media-" + track + "-(\\d+)\\.m4s(?:\\?startdate=([^&\\s]+))?$");
  const segs = [];
  let dur = 0;
  let pdt = NaN;
  let start = "";
  for (const raw of text.split(/\r?\n/)) {
    const line = raw.trim();
    if (line.startsWith("#EXTINF:")) dur = parseFloat(line.slice(8));
    else if (line.startsWith("#EXT-X-PROGRAM-DATE-TIME:")) {
      pdt = Date.parse(line.slice(25).replace(/([+-]\d\d)(\d\d)$/, "$1:$2"));
    } else if (line && line[0] !== "#") {
      const m = line.match(rx);
      if (!m) throw new Error("trozo con nombre desconocido: " + line.slice(0, 60));
      start = m[2] || "";
      segs.push({ n: +m[1], dur, pdt });
      pdt = NaN;
    }
  }
  if (!segs.length) throw new Error("playlist de " + track + " vacio");
  return { segs, start };
}

async function tvdTracks(id, height) {
  const [v, a] = await Promise.all([
    tvdText(id + "/live-h264-" + height + ".m3u8"),
    tvdText(id + "/live-aac-128.m3u8"),
  ]);
  const video = tvdParse(v, "h264-" + height);
  const audio = tvdParse(a, "aac-128");
  const last = video.segs[video.segs.length - 1];
  if (Number.isFinite(last.pdt) && Date.now() - last.pdt > TVD_MAX_AGE_S * 1000) {
    throw new Error("senal congelada en el origen");
  }
  return { video, audio };
}

/** Rellena las horas que falten sumando duraciones desde el trozo anterior. */
function tvdTimes(segs) {
  for (let i = 1; i < segs.length; i++) {
    if (!Number.isFinite(segs[i].pdt)) segs[i].pdt = segs[i - 1].pdt + segs[i - 1].dur * 1000;
  }
  if (!segs.every((s) => Number.isFinite(s.pdt))) throw new Error("playlist sin hora de emision");
}

function tvdMaster(id, height, baseSelf) {
  const bw = height >= 720 ? 2600000 : height >= 480 ? 1700000 : 900000;
  const res = { 720: "1280x720", 480: "848x477", 240: "320x180" }[height];
  return playlistResponse(
    "#EXTM3U\n#EXT-X-VERSION:3\n#EXT-X-STREAM-INF:BANDWIDTH=" + bw +
      (res ? ",RESOLUTION=" + res : "") + "\n" +
      baseSelf + "/ts/" + id + "/" + height + "/index.m3u8\n"
  );
}

/** Abre el canal: comprueba que la senal este viva y devuelve el master. */
async function tvdOpen(id, baseSelf) {
  const height = await tvdBestHeight(id);
  await tvdTracks(id, height);
  return tvdMaster(id, height, baseSelf);
}

async function tvdIndex(id, height) {
  const { video, audio } = await tvdTracks(id, height);
  tvdTimes(video.segs);
  tvdTimes(audio.segs);
  const size = Math.min(4, Math.max(1, Math.round(TVD_GROUP_S / video.segs[video.segs.length - 1].dur)));
  const groups = new Map();
  for (const s of video.segs) {
    const g = Math.floor(s.n / size);
    if (!groups.has(g)) groups.set(g, []);
    groups.get(g).push(s);
  }
  // Las pistas llevan numeracion y duracion propias: cada trozo de audio va con
  // el grupo de video en cuya franja horaria empieza (con 0,25 s de margen), asi
  // ninguno se repite ni se pierde.
  const lastAudio = audio.segs[audio.segs.length - 1];
  const audioEnd = lastAudio.pdt + lastAudio.dur * 1000;
  const full = [];
  for (const [g, segs] of groups) {
    if (segs.length !== size) continue;
    const from = segs[0].pdt - 250;
    const dur = segs.reduce((n, s) => n + s.dur, 0);
    const to = from + dur * 1000;
    const a = audio.segs.filter((s) => s.pdt >= from && s.pdt < to);
    if (!a.length || a.length > 9 || a[0].pdt > from + 3500 || audioEnd < to) continue;
    full.push({ g, dur, v: segs[0].n, a: a[0].n, na: a.length });
  }
  full.sort((x, y) => x.g - y.g);
  // Solo el tramo final sin huecos.
  let from = full.length - 1;
  while (from > 0 && full[from - 1].g === full[from].g - 1) from--;
  const list = full.slice(Math.max(from, full.length - TVD_LIST));
  if (!list.length) throw new Error("sin trozos completos");
  const q = video.start || audio.start ? "?v=" + video.start + "&a=" + audio.start : "";
  const out = [
    "#EXTM3U",
    "#EXT-X-VERSION:3",
    "#EXT-X-TARGETDURATION:" + Math.ceil(Math.max(...list.map((x) => x.dur))),
    "#EXT-X-MEDIA-SEQUENCE:" + list[0].g,
  ];
  for (const x of list) {
    out.push("#EXTINF:" + x.dur.toFixed(3) + ",");
    out.push([x.v, size, x.a, x.na].join("-") + ".ts" + q);
  }
  return playlistResponse(out.join("\n") + "\n");
}

async function tvdInit(path, parse) {
  const hit = tvdInits.get(path);
  if (hit && Date.now() - hit.at < TVD_INIT_TTL_MS) return hit.info;
  const info = parse(new Uint8Array(await (await tvdFetch(path, 300)).arrayBuffer()));
  if (tvdInits.size > 50) tvdInits.clear();
  tvdInits.set(path, { at: Date.now(), info });
  return info;
}

async function tvdSegment(request, id, height, [first, count, firstAudio, audioCount], params, ctx) {
  if (count < 1 || count > 4 || audioCount < 1) return new Response("Ruta invalida", { status: 400, headers: CORS });
  const headers = {
    "Content-Type": "video/mp2t",
    "Cache-Control": "public, max-age=120",
    ...CORS,
  };
  if (request.method === "HEAD") return new Response(null, { status: 200, headers });

  const cache = typeof caches !== "undefined" ? caches.default : null;
  const cacheKey = new Request(request.url, { method: "GET" });
  if (cache) {
    const hit = await cache.match(cacheKey);
    if (hit) return hit;
  }

  const media = async (track, n, start) => {
    const path = id + "/media-" + track + "-" + n + ".m4s" +
      (start ? "?startdate=" + encodeURIComponent(start) : "");
    let err;
    for (let i = 0; i < 2; i++) {
      try {
        return new Uint8Array(await (await tvdFetch(path)).arrayBuffer());
      } catch (e) {
        err = e;
      }
    }
    throw err;
  };
  const run = (track, from, n, start) =>
    Promise.all(Array.from({ length: n }, (_, i) => media(track, from + i, start)));
  const [vInit, aInit, vSegs, aSegs] = await Promise.all([
    tvdInit(id + "/init-h264-" + height + ".mp4", parseInit),
    tvdInit(id + "/init-aac-128.mp4", parseInit),
    run("h264-" + height, first, count, params.get("v")),
    run("aac-128", firstAudio, audioCount, params.get("a")),
  ]);
  const resp = new Response(muxTs(vInit, vSegs, aInit, aSegs, first / count), {
    status: 200,
    headers,
  });
  if (cache && ctx && ctx.waitUntil) ctx.waitUntil(cache.put(cacheKey, resp.clone()).catch(() => {}));
  return resp;
}

// --- Lectura de MP4 ---

function mp4Boxes(b, start, end) {
  const out = [];
  let o = start;
  while (o + 8 <= end) {
    let size = u32(b, o);
    let head = 8;
    if (size === 1) {
      size = u32(b, o + 8) * 4294967296 + u32(b, o + 12);
      head = 16;
    } else if (size === 0) size = end - o;
    if (size < head || o + size > end) break;
    out.push({
      type: String.fromCharCode(b[o + 4], b[o + 5], b[o + 6], b[o + 7]),
      at: o,
      start: o + head,
      end: o + size,
    });
    o += size;
  }
  return out;
}

function u32(b, o) {
  return ((b[o] << 24) | (b[o + 1] << 16) | (b[o + 2] << 8) | b[o + 3]) >>> 0;
}

function mp4Path(b, box, ...types) {
  for (const t of types) {
    box = box && mp4Boxes(b, box.start, box.end).find((x) => x.type === t);
  }
  return box || null;
}

function parseInit(b) {
  const moov = mp4Boxes(b, 0, b.length).find((x) => x.type === "moov");
  const trak = moov && mp4Path(b, moov, "trak");
  const mdhd = trak && mp4Path(b, trak, "mdia", "mdhd");
  const stsd = trak && mp4Path(b, trak, "mdia", "minf", "stbl", "stsd");
  if (!mdhd || !stsd) throw new Error("init.mp4 invalido");
  const info = {
    timescale: u32(b, mdhd.start + (b[mdhd.start] === 1 ? 20 : 12)),
    offset: 0,
    dur: 0,
    size: 0,
    flags: 0,
  };
  const elst = mp4Path(b, trak, "edts", "elst");
  if (elst && b[elst.start] === 0 && u32(b, elst.start + 4) === 1) {
    const t = u32(b, elst.start + 12);
    if (t !== 0xffffffff) info.offset = t; // relleno inicial del codificador de audio
  }
  const trex = mp4Path(b, moov, "mvex", "trex");
  if (trex) {
    info.dur = u32(b, trex.start + 12);
    info.size = u32(b, trex.start + 16);
    info.flags = u32(b, trex.start + 20);
  }
  const entry = mp4Boxes(b, stsd.start + 8, stsd.end)[0];
  if (entry && (entry.type === "avc1" || entry.type === "avc3")) {
    const c = mp4Boxes(b, entry.start + 78, entry.end).find((x) => x.type === "avcC");
    if (!c) throw new Error("init.mp4 sin avcC");
    info.lenSize = (b[c.start + 4] & 3) + 1;
    const sets = [];
    let o = c.start + 5;
    for (const mask of [31, 255]) {
      let n = b[o++] & mask;
      while (n-- > 0) {
        const len = (b[o] << 8) | b[o + 1];
        sets.push(0, 0, 0, 1, ...b.subarray(o + 2, o + 2 + len));
        o += 2 + len;
      }
    }
    info.paramSets = Uint8Array.from(sets);
  } else if (entry && entry.type === "mp4a") {
    const e = mp4Boxes(b, entry.start + 28, entry.end).find((x) => x.type === "esds");
    if (!e) throw new Error("init.mp4 sin esds");
    let o = e.start + 4;
    const tag = () => {
      const t = b[o++];
      while (b[o++] & 0x80);
      return t;
    };
    if (tag() !== 3) throw new Error("esds invalido");
    o += 3;
    if (tag() !== 4) throw new Error("esds invalido");
    o += 13;
    if (tag() !== 5) throw new Error("esds invalido");
    info.aac = {
      profile: Math.min(3, Math.max(0, (b[o] >> 3) - 1)),
      freq: ((b[o] & 7) << 1) | (b[o + 1] >> 7),
      channels: (b[o + 1] >> 3) & 15,
    };
  } else {
    throw new Error("codec no soportado: " + (entry && entry.type));
  }
  return info;
}

/** Muestras { off, size, dts, cts, key } (en ticks de la pista) de un .m4s. */
function parseFragment(b, init, out) {
  let next = null;
  for (const moof of mp4Boxes(b, 0, b.length)) {
    if (moof.type !== "moof") continue;
    const traf = mp4Path(b, moof, "traf");
    if (!traf) continue;
    let { dur, size, flags } = init;
    let dts = next || 0;
    let off = 0;
    for (const x of mp4Boxes(b, traf.start, traf.end)) {
      const f = u32(b, x.start) & 0xffffff;
      let o = x.start + 4;
      if (x.type === "tfhd") {
        o += 4;
        if (f & 0x01) o += 8;
        if (f & 0x02) o += 4;
        if (f & 0x08) (dur = u32(b, o)), (o += 4);
        if (f & 0x10) (size = u32(b, o)), (o += 4);
        if (f & 0x20) flags = u32(b, o);
      } else if (x.type === "tfdt") {
        dts = b[x.start] === 1 ? u32(b, o) * 4294967296 + u32(b, o + 4) : u32(b, o);
      } else if (x.type === "trun") {
        const n = u32(b, o);
        o += 4;
        if (f & 0x01) (off = moof.at + (u32(b, o) | 0)), (o += 4);
        let firstFlags = null;
        if (f & 0x04) (firstFlags = u32(b, o)), (o += 4);
        for (let i = 0; i < n; i++) {
          let d = dur;
          let s = size;
          let fl = i === 0 && firstFlags !== null ? firstFlags : flags;
          let cts = 0;
          if (f & 0x100) (d = u32(b, o)), (o += 4);
          if (f & 0x200) (s = u32(b, o)), (o += 4);
          if (f & 0x400) (fl = u32(b, o)), (o += 4);
          if (f & 0x800) (cts = u32(b, o) | 0), (o += 4);
          if (off + s > b.length) throw new Error("trozo cortado");
          out.push({ b, off, size: s, dts, cts, key: !(fl & 0x10000) });
          off += s;
          dts += d;
        }
        next = dts;
      }
    }
  }
}

// --- Escritura de MPEG-TS ---

const TS_VIDEO = 0x100;
const TS_AUDIO = 0x101;
const TS_PMT = 0x1000;
const TS_WRAP = 8589934592; // 2^33

function crc32Mpeg(b) {
  let c = 0xffffffff;
  for (const x of b) {
    c ^= x << 24;
    for (let i = 0; i < 8; i++) c = c & 0x80000000 ? (c << 1) ^ 0x04c11db7 : c << 1;
  }
  return c >>> 0;
}

function psiPacket(pid, table) {
  const crc = crc32Mpeg(table);
  const p = new Uint8Array(188).fill(0xff);
  p.set([0x47, 0x40 | (pid >> 8), pid & 0xff, 0x10, 0]);
  p.set(table, 5);
  p.set([crc >>> 24, (crc >>> 16) & 255, (crc >>> 8) & 255, crc & 255], 5 + table.length);
  return p;
}

const TS_PAT_PACKET = psiPacket(0, [0x00, 0xb0, 13, 0, 1, 0xc1, 0, 0, 0, 1, 0xf0, 0x00]);
const TS_PMT_PACKET = psiPacket(TS_PMT, [
  0x02, 0xb0, 23, 0, 1, 0xc1, 0, 0, 0xe1, 0x00, 0xf0, 0,
  0x1b, 0xe1, 0x00, 0xf0, 0, // H.264
  0x0f, 0xe1, 0x01, 0xf0, 0, // AAC ADTS
]);

class TsWriter {
  constructor(size) {
    this.b = new Uint8Array(size);
    this.p = 0;
    this.count = { [TS_VIDEO]: 0, [TS_AUDIO]: 0 };
  }

  room(n) {
    if (this.p + n <= this.b.length) return;
    const bigger = new Uint8Array(Math.max(this.b.length * 2, this.p + n));
    bigger.set(this.b.subarray(0, this.p));
    this.b = bigger;
  }

  psi(packet, cc) {
    this.room(188);
    this.b.set(packet, this.p);
    this.b[this.p + 3] = 0x10 | (cc & 15);
    this.p += 188;
  }

  /**
   * Parte un PES en paquetes de 188 bytes. Con last=true alarga el PES con
   * paquetes de relleno hasta que el total del PID sea multiplo de 16: asi el
   * contador de continuidad enlaza con el trozo siguiente sin guardar estado.
   */
  pes(pid, data, len, pcr, key, last) {
    const af0 = pcr >= 0 ? 8 : 0;
    let left = Math.ceil((len + af0) / 184);
    if (last) {
      const extra = (16 - ((this.count[pid] + left) & 15)) & 15;
      if (len >= left + extra) left += extra;
    }
    this.room(left * 188);
    const b = this.b;
    let p = this.p;
    let cc = this.count[pid];
    let off = 0;
    while (off < len) {
      const start = off === 0;
      const n = Math.min(start ? 184 - af0 : 184, len - off - (left - 1));
      const af = 184 - n;
      b[p] = 0x47;
      b[p + 1] = (start ? 0x40 : 0) | (pid >> 8);
      b[p + 2] = pid & 0xff;
      b[p + 3] = (af ? 0x30 : 0x10) | (cc++ & 15);
      let q = p + 4;
      if (af) {
        b[q] = af - 1;
        if (af > 1) {
          b[q + 1] = 0;
          let fill = q + 2;
          if (start && pcr >= 0) {
            b[q + 1] = 0x10 | (key ? 0x40 : 0);
            b[q + 2] = Math.floor(pcr / 33554432) & 255;
            b[q + 3] = Math.floor(pcr / 131072) & 255;
            b[q + 4] = Math.floor(pcr / 512) & 255;
            b[q + 5] = Math.floor(pcr / 2) & 255;
            b[q + 6] = ((pcr % 2) << 7) | 0x7e;
            b[q + 7] = 0;
            fill = q + 8;
          }
          b.fill(0xff, fill, q + af);
        }
        q += af;
      }
      b.set(data.subarray(off, off + n), q);
      off += n;
      p += 188;
      left--;
    }
    this.p = p;
    this.count[pid] = cc;
  }
}

function putTime(b, o, prefix, t) {
  b[o] = (prefix << 4) | ((Math.floor(t / 1073741824) & 7) << 1) | 1;
  b[o + 1] = Math.floor(t / 4194304) & 255;
  b[o + 2] = ((Math.floor(t / 32768) & 127) << 1) | 1;
  b[o + 3] = Math.floor(t / 128) & 255;
  b[o + 4] = ((t % 128) << 1) | 1;
}

function pesHeader(b, streamId, pts, dts, payload) {
  const both = dts !== pts;
  const extra = both ? 10 : 5;
  const len = payload ? payload + 3 + extra : 0;
  b[0] = 0;
  b[1] = 0;
  b[2] = 1;
  b[3] = streamId;
  b[4] = len > 65535 ? 0 : len >> 8;
  b[5] = len > 65535 ? 0 : len & 255;
  b[6] = 0x84;
  b[7] = both ? 0xc0 : 0x80;
  b[8] = extra;
  putTime(b, 9, both ? 3 : 2, pts);
  if (both) putTime(b, 14, 1, dts);
  return 9 + extra;
}

function muxTs(vInit, vSegs, aInit, aSegs, seq) {
  const video = [];
  const audio = [];
  for (const s of vSegs) parseFragment(s, vInit, video);
  for (const s of aSegs) parseFragment(s, aInit, audio);
  if (!video.length || !audio.length) throw new Error("trozo sin muestras");

  const clock = (ticks, init, lead) => {
    const t = Math.round(((ticks - init.offset) / init.timescale) * 90000) + lead;
    return ((t % TS_WRAP) + TS_WRAP) % TS_WRAP;
  };
  let bytes = 0;
  let biggest = 0;
  for (const s of video) {
    bytes += s.size;
    if (s.size > biggest) biggest = s.size;
  }
  for (const s of audio) bytes += s.size;
  const ts = new TsWriter(Math.ceil((bytes * 1.05 + (video.length + audio.length) * 200) / 188) * 188 + 188 * 40);
  const tmp = new Uint8Array(biggest + vInit.paramSets.length + 4096);
  const abuf = new Uint8Array(16384);
  ts.psi(TS_PAT_PACKET, seq);
  ts.psi(TS_PMT_PACKET, seq);

  const { profile, freq, channels } = aInit.aac;
  let ai = 0;
  const writeAudio = (until) => {
    // Varias tramas AAC por PES (~140 ms) para no gastar paquetes en cabeceras.
    while (ai < audio.length && audio[ai].dts / aInit.timescale <= until) {
      const from = ai;
      let o = 14;
      while (ai < audio.length && ai - from < 6 && o + audio[ai].size + 7 < abuf.length) {
        const s = audio[ai++];
        const full = s.size + 7;
        abuf[o] = 0xff;
        abuf[o + 1] = 0xf1;
        abuf[o + 2] = (profile << 6) | (freq << 2) | (channels >> 2);
        abuf[o + 3] = ((channels & 3) << 6) | (full >> 11);
        abuf[o + 4] = (full >> 3) & 255;
        abuf[o + 5] = ((full & 7) << 5) | 0x1f;
        abuf[o + 6] = 0xfc;
        abuf.set(s.b.subarray(s.off, s.off + s.size), o + 7);
        o += full;
      }
      if (ai === from) throw new Error("trama de audio demasiado grande");
      const pts = clock(audio[from].dts, aInit, 126000);
      pesHeader(abuf, 0xc0, pts, pts, o - 14);
      ts.pes(TS_AUDIO, abuf, o, -1, true, ai === audio.length);
    }
  };

  for (let i = 0; i < video.length; i++) {
    const s = video[i];
    writeAudio(s.dts / vInit.timescale);
    const dts = clock(s.dts, vInit, 126000);
    const pts = clock(s.dts + s.cts, vInit, 126000);
    let o = pesHeader(tmp, 0xe0, pts, dts, 0);
    tmp.set([0, 0, 0, 1, 9, 0xf0], o); // delimitador de cuadro
    o += 6;
    if (s.key) {
      tmp.set(vInit.paramSets, o);
      o += vInit.paramSets.length;
    }
    // Longitud de cada NAL -> codigo de inicio 00 00 00 01.
    const end = s.off + s.size;
    let r = s.off;
    while (r + vInit.lenSize <= end) {
      let n = 0;
      for (let k = 0; k < vInit.lenSize; k++) n = n * 256 + s.b[r + k];
      r += vInit.lenSize;
      if (n <= 0 || r + n > end) break;
      if ((s.b[r] & 31) !== 9) {
        tmp[o] = tmp[o + 1] = tmp[o + 2] = 0;
        tmp[o + 3] = 1;
        tmp.set(s.b.subarray(r, r + n), o + 4);
        o += 4 + n;
      }
      r += n;
    }
    if (i === video.length - 1) writeAudio(Infinity);
    ts.pes(TS_VIDEO, tmp, o, clock(s.dts, vInit, 63000), s.key, i === video.length - 1);
  }
  return ts.b.subarray(0, ts.p);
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
      const kvUrl = ((await env.DM_BRIDGE.get("url", { cacheTtl: 30 })) || "").trim().replace(/\/+$/, "");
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

function dmMaster(slug, sub, env, ctx) {
  if (!DM_SLUGS.has(slug)) {
    return Promise.resolve(new Response("Canal desconocido\n", { status: 404, headers: CORS }));
  }
  return resolveDmBridgeUrl(env).then((bridge) => {
    if (!bridge) {
      return new Response("El puente del TV no esta registrado\n", { status: 503, headers: CORS });
    }
    const media = bridge + "/live/" + slug + "/index.m3u8";
    // Aviso en paralelo para que el TV arranque ffmpeg mientras el reproductor
    // abre su conexion al tunel (subpeticion: no cuenta en la cuota diaria).
    if (ctx && ctx.waitUntil && !sub) {
      ctx.waitUntil(fetch(bridge + "/live/" + slug + "/warm").catch(() => null));
    }
    if (sub) {
      // Rutas viejas /dm/<canal>/video.m3u8 y similares.
      return new Response(null, { status: 302, headers: { Location: media, ...CORS } });
    }
    return playlistResponse(
      "#EXTM3U\n#EXT-X-VERSION:3\n#EXT-X-STREAM-INF:BANDWIDTH=" + DM_BANDWIDTH + "\n" + media + "\n"
    );
  });
}

async function dmBridgeStatus(env) {
  const bridge = await resolveDmBridgeUrl(env);
  if (!bridge) {
    return new Response("El puente del TV no esta registrado\n", {
      status: 503,
      headers: { "Content-Type": "text/plain; charset=utf-8", ...CORS },
    });
  }
  const key = ((env && env.DM_BRIDGE_KEY) || "").trim();
  try {
    const r = await fetch(bridge + "/estado", { headers: key ? { "X-Bridge-Key": key } : {} });
    return new Response(r.body, {
      status: r.status,
      headers: {
        "Content-Type": r.headers.get("Content-Type") || "text/plain; charset=utf-8",
        "Cache-Control": "no-cache, no-store",
        ...CORS,
      },
    });
  } catch (err) {
    return new Response("El tunel del TV no responde: " + err + "\n", { status: 502, headers: CORS });
  }
}
