/**
 * Proxy HLS para IPTV (Cloudflare Worker).
 *
 * ---------------------------------------------------------------------------
 * TELEMICRO (Telecentro 13, Telemicro 5, Digital 15)
 * ---------------------------------------------------------------------------
 *
 * Telemicro exige cabecera Referer en TODAS las peticiones (playlist y
 * segmentos .ts). IPTV Smarters no manda cabeceras propias: ignora las lineas
 * #EXTVLCOPT de la lista y tampoco entiende el sufijo "|Referer=..." en la
 * URL. Resultado: 403 en Smarters aunque en VLC funcione.
 *
 * Este Worker recibe la peticion sin cabeceras, le anade el Referer y la
 * reenvia a Telemicro. La URL que pones en la lista queda limpia y funciona
 * en cualquier reproductor.
 *
 * El master trae la variante con URL absoluta a live4 (https://live4.../live/
 * 13/chunks.m3u8?nimblesessionid=X; antes era relativa). Se cambia por la del
 * Worker: si no, el reproductor la pide directo, sin Referer y desde otra IP
 * que la de la sesion, y da 403. Los segmentos de chunks.m3u8 son relativos
 * (l_13_....ts?...) y se resuelven solos contra el Worker.
 *
 * Uso:  https://<tu-worker>.workers.dev/live/13/playlist.m3u8
 *
 * ---------------------------------------------------------------------------
 * TELEANTILLAS
 * ---------------------------------------------------------------------------
 *
 * teleantillas.com.do emite con un embed de Dailymotion. El enlace HLS de
 * Dailymotion lleva un token sec2(...) que caduca, asi que no se puede fijar
 * en la lista: el Worker lo saca en cada momento haciendo lo mismo que el
 * reproductor de la pagina:
 *
 *   1. Lee la pagina y saca el id del video del embed de Dailymotion.
 *   2. Pide el metadata del video con Referer de teleantillas.com.do. Sin el,
 *      Dailymotion contesta DM016 ("Teleantillas ha limitado su acceso").
 *   3. Pide el master con User-Agent de navegador. Sin el, 403 (E005).
 *
 * Las variantes (480p, 240p) se sirven desde el Worker para poder renovar el
 * token sin que el reproductor se entere. Los segmentos .ts van directos a
 * dmcdn.net, que no pide cabeceras, y no gastan peticiones del Worker.
 *
 * Si Dailymotion no da la senal, /teleantillas/playlist.m3u8 devuelve un
 * master con el enlace de tvabierta para que el canal no se quede en negro.
 * /teleantillas/estado dice cual de los dos se esta usando y por que.
 *
 * Uso:  https://<tu-worker>.workers.dev/teleantillas/playlist.m3u8
 *
 * ---------------------------------------------------------------------------
 * CANALES CON CABECERAS (los de iptv-org con http-referrer / http-user-agent)
 * ---------------------------------------------------------------------------
 *
 * Unos 70 canales de iptv-org solo funcionan si el reproductor manda un
 * Referer o un User-Agent concreto (atributos http-referrer / http-user-agent
 * del #EXTINF y lineas #EXTVLCOPT). Smarters no los manda, asi que al servir
 * /lista.m3u el Worker cambia la URL de esos canales por una suya:
 *
 *   https://<tu-worker>.workers.dev/h/<token>/<ruta original>?<query original>
 *
 * El token lleva el origen (https://host:puerto) y las cabeceras, firmados
 * con HMAC. Sin firma el Worker seria un proxy abierto: solo acepta tokens
 * que haya emitido el mismo, y cada token sirve solo para su origen.
 *
 * Cada .m3u8 que pasa por aqui se reescribe: variantes, segmentos, claves
 * (EXT-X-KEY) y EXT-X-MAP pasan tambien por el Worker con las mismas
 * cabeceras, porque estos CDNs suelen pedir el Referer tambien en los .ts.
 * Si el CDN manda a otro host (redireccion o URL absoluta) se firma un token
 * para ese host.
 *
 * Requiere el secreto PROXY_KEY en el Worker (cualquier texto largo y
 * aleatorio). Sin el, /lista.m3u se sirve sin tocar.
 *
 * No arregla canales con bloqueo geografico (el Worker sale por el centro de
 * datos de Cloudflare mas cercano al que ve el canal) ni CDNs que bloqueen
 * las IPs de Cloudflare.
 *
 * ---------------------------------------------------------------------------
 * PLUTO TV
 * ---------------------------------------------------------------------------
 *
 * Pluto solo da la senal real con un token de sesion (boot.pluto.tv) que
 * dura 24 h, asi que no se puede fijar en la lista. Sin token el stitcher
 * responde 200 con un video de relleno, y jmp2.uk/plu-... (el de iptv-org)
 * da 403 "channel not permitted for partner" a los canales de Latinoamerica.
 *
 * /pluto/<id>.m3u8 pide un token (se guarda unas horas), y redirige al
 * master del stitcher con el token puesto. El reproductor sigue la
 * redireccion y pide variantes y segmentos directo a Pluto: cada canal que
 * se abre gasta una sola peticion del Worker.
 *
 * El token se pide con X-Forwarded-For de Mexico para que la sesion sea de
 * Latinoamerica aunque el Worker salga por un centro de datos de EE. UU. La
 * IP con la que se pide el token no tiene que ser la del que mira.
 *
 * Uso:  https://<tu-worker>.workers.dev/pluto/5dcde437229eff00091b6c30.m3u8
 */

// live4, NO live2: live2 reparte entre dos backends, la sesion
// (nimblesessionid) se crea en uno y el segmento se pide al otro -> 403/404.
const ORIGIN = "https://live4.telemicro.com.do";

const REFERER = "https://telemicro.com.do/";

// Fuente de la lista. Se usa raw (no jsDelivr) porque su cache es de 5 minutos
// en vez de 7 dias; lo unico que le falta es el Content-Type, que ponemos aqui.
const LISTA_RAW =
  "https://raw.githubusercontent.com/johancruzpolanco/iptvorg/main/lista.m3u";
const USER_AGENT =
  "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 " +
  "(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36";

// Solo dejamos pasar las rutas de streaming. Sin esto el Worker seria un
// proxy abierto que cualquiera podria usar para lo que quisiera a tu costa.
const ALLOWED_PATH = /^\/live\/[A-Za-z0-9_-]+\/[A-Za-z0-9_.-]+$/;

// --- Teleantillas ---

const TA_PAGE = "https://teleantillas.com.do/";

// Id del embed a dia de hoy. Solo se usa si la pagina no responde o cambia de
// estructura y no aparece el id en ella.
const TA_FALLBACK_VIDEO = "x8mwmvs";

// Respaldo si Dailymotion no da la senal: el mismo enlace que da tvabierta.
const TA_FALLBACK_URL = "https://hls.tvabierta.net/hls/010.m3u8";

// El token dura horas; pidiendo un master nuevo cada 10 minutos nunca llega a
// caducar en mitad de una sesion. La pagina cambia mucho menos.
const TA_PAGE_TTL_MS = 60 * 60 * 1000;
const TA_MASTER_TTL_MS = 10 * 60 * 1000;

// Dailymotion devuelve 403 (E005) de vez en cuando a peticiones correctas; con
// un token nuevo suele pasar al siguiente intento.
const TA_ATTEMPTS = 3;

// Tras un fallo no se vuelve a preguntar a Dailymotion durante este tiempo:
// con varios reproductores abiertos cada peticion repetiria los 3 intentos.
const TA_FAILURE_TTL_MS = 60 * 1000;

// false: los .ts van directos a Dailymotion.
// true:  tambien pasan por el Worker. Solo hace falta si el canal aparece en
//        Smarters pero el video no arranca.
const TA_PROXY_SEGMENTS = false;

// Con TA_PROXY_SEGMENTS solo se reenvian segmentos de Dailymotion.
const TA_SEGMENT_HOST = /(^|\.)dmcdn\.net$/;

// /teleantillas/playlist.m3u8 (master) y /teleantillas/v480.m3u8 (variantes).
const TA_ROUTE = /^\/teleantillas\/([A-Za-z0-9_-]+)\.m3u8$/;

// --- Canales con cabeceras ---

// /h/<payload>.<firma>/<ruta del origen>
const HDR_ROUTE = /^\/h\/([A-Za-z0-9_-]+)\.([A-Za-z0-9_-]+)(\/.*)$/;

// Bytes de HMAC-SHA256 que se guardan en la URL (16 = 128 bits, de sobra).
const HDR_SIG_BYTES = 16;

// --- Pluto TV ---

// /pluto/<id del canal>.m3u8 (ids de 24 hex, como 5dcde437229eff00091b6c30).
const PLUTO_ROUTE = /^\/pluto\/([0-9a-f]{24})\.m3u8$/;

const PLUTO_BOOT = "https://boot.pluto.tv/v4/start";

// IP de Mexico (la que usa i.mjh.nz para esa region): sesion de Latinoamerica.
const PLUTO_XFF = "200.68.128.83";

// El token dura 24 h; renovandolo cada 6 nunca caduca a mitad de una sesion.
const PLUTO_TOKEN_TTL_MS = 6 * 60 * 60 * 1000;

let plutoSession = null; // { at, token, stitcher, params }

// --- tvabierta (sesion con cookie) ---
//
// Desde ~05/12/2026 tvabierta sirve sus canales desde nodos de EE.UU./Canada
// detras de una sesion: POST /api/tv/secure/session da una cookie (dominio
// .tvabierta.net); con ella, /secure-route/<canal> dice que nodo toca y
// /secure-hls/<canal>.m3u8 da la senal (los .ts tambien piden la cookie). Su
// web lo hace sola; un reproductor externo no, y /hls/<x>.m3u8 le da 401. Este
// Worker mantiene la sesion y sirve la senal reescrita para que el master, las
// variantes y los segmentos pasen por aqui (la cookie viaja en cada peticion).
//
// Uso:  https://<tu-worker>.workers.dev/tva/011.m3u8  (estado: /tva/estado)
const TVA_SESSION_URL = "https://tvabierta.net/api/tv/secure/session";
const TVA_ROUTE_BASE = "https://hls.tvabierta.net/secure-route/";
const TVA_SECURE_HOSTS = new Set([
  "hls-us2.tvabierta.net",
  "hls-us.tvabierta.net",
  "ca.tvabierta.net",
]);
// La web la renueva a los 5 min; a los 4 nunca caduca a mitad de peticion.
const TVA_SESSION_TTL_MS = 4 * 60 * 1000;
// /tva/<canal>.m3u8 (entrada) y /tvap?u=<url absoluta> (variantes y segmentos).
const TVA_ROUTE = /^\/tva\/([A-Za-z0-9_-]+)\.m3u8$/;

let tvaSession = null; // { at, cookie }

// Cache en memoria del isolate. Si Cloudflare lo recicla se vuelve a resolver.
let taVideo = { id: null, at: 0 };
let taMaster = null;
let taFailure = null;

const CORS = {
  "Access-Control-Allow-Origin": "*",
  "Access-Control-Allow-Methods": "GET, HEAD, OPTIONS",
  "Access-Control-Allow-Headers": "Range",
  "Access-Control-Expose-Headers": "Content-Length, Content-Range",
};

export default {
  async fetch(request, env) {
    const url = new URL(request.url);
    const key = (env && env.PROXY_KEY) || "";

    if (request.method === "OPTIONS") {
      return new Response(null, { status: 204, headers: CORS });
    }
    if (request.method !== "GET" && request.method !== "HEAD") {
      return new Response("Method not allowed", { status: 405, headers: CORS });
    }

    // Pagina de ayuda, para que abrir la raiz no parezca un error.
    if (url.pathname === "/" || url.pathname === "") {
      return new Response(
        "Proxy IPTV\n\n" +
          "Lista:  " + url.origin + "/lista.m3u\n" +
          "Canal:  " + url.origin + "/live/13/playlist.m3u8\n" +
          "Canales con Referer/User-Agent: " +
          (key ? "por el Worker (/h/...)" : "SIN PROXY (falta el secreto PROXY_KEY)") + "\n" +
          "Teleantillas:  " + url.origin + "/teleantillas/playlist.m3u8" +
          "  (estado: " + url.origin + "/teleantillas/estado)\n" +
          "Pluto TV:  " + url.origin + "/pluto/<id>.m3u8\n" +
          "tvabierta (sesion):  " + url.origin + "/tva/011.m3u8" +
          "  (estado: " + url.origin + "/tva/estado)\n",
        { status: 200, headers: { "Content-Type": "text/plain", ...CORS } }
      );
    }

    // La lista, servida con el Content-Type correcto.
    //
    // raw.githubusercontent.com la entrega como "text/plain", y con eso IPTV
    // Smarters no la reconoce como playlist (el navegador tampoco: la pinta en
    // pantalla en vez de descargarla). jsDelivr si usa "audio/x-mpegurl", pero
    // cachea hasta 7 dias en el cliente y las purgas acaban en "Throttled".
    // Aqui se coge siempre de raw (la fuente, sin cache largo) y se reetiqueta.
    if (url.pathname === "/lista.m3u") {
      let r;
      try {
        r = await fetch(LISTA_RAW, {
          headers: { "User-Agent": USER_AGENT, Accept: "*/*" },
          cf: { cacheTtl: 300, cacheEverything: true },
        });
      } catch (err) {
        return new Response("Error obteniendo la lista: " + err, {
          status: 502,
          headers: CORS,
        });
      }
      if (!r.ok) {
        return new Response("La lista devolvio HTTP " + r.status, {
          status: 502,
          headers: CORS,
        });
      }
      // Sin clave no se pueden firmar los enlaces: la lista va tal cual.
      const body = key
        ? await rewriteList(await r.text(), key, url.origin)
        : r.body;
      return new Response(body, {
        status: 200,
        headers: {
          "Content-Type": "audio/x-mpegurl",
          "Cache-Control": "public, max-age=300",
          ...CORS,
        },
      });
    }

    if (url.pathname === "/teleantillas/estado") {
      return taStatus();
    }

    const ta = url.pathname.match(TA_ROUTE);
    if (ta) {
      try {
        return await teleantillas(ta[1]);
      } catch (err) {
        // Sin master de Dailymotion no hay variantes que servir: al que pide
        // el master se le da uno con tvabierta como unica variante. No un 302:
        // tras una redireccion hay reproductores (y el --check de
        // build_list.py) que resuelven los .ts relativos contra el Worker.
        if (ta[1] === "playlist") {
          return playlistResponse(
            "#EXTM3U\n#EXT-X-STREAM-INF:BANDWIDTH=1500000\n" + TA_FALLBACK_URL + "\n"
          );
        }
        return new Response("Teleantillas: " + err.message, {
          status: 502,
          headers: CORS,
        });
      }
    }

    if (url.pathname === "/teleantillas/seg") {
      let target;
      try {
        target = new URL(url.searchParams.get("u") || "");
      } catch (err) {
        return new Response("Segmento invalido", { status: 400, headers: CORS });
      }
      if (
        !TA_PROXY_SEGMENTS ||
        target.protocol !== "https:" ||
        !TA_SEGMENT_HOST.test(target.hostname)
      ) {
        return new Response("Ruta no permitida", { status: 403, headers: CORS });
      }
      return proxy(request, target.href, {});
    }

    const hdr = url.pathname.match(HDR_ROUTE);
    if (hdr) {
      return headerProxy(request, url, hdr, key);
    }

    const pl = url.pathname.match(PLUTO_ROUTE);
    if (pl) {
      try {
        return await pluto(pl[1]);
      } catch (err) {
        return new Response("Pluto TV: " + err.message, { status: 502, headers: CORS });
      }
    }

    if (url.pathname === "/tva/estado") {
      return tvaStatus();
    }

    const tva = url.pathname.match(TVA_ROUTE);
    if (tva) {
      try {
        return await tvaChannel(tva[1], request, url.origin);
      } catch (err) {
        return new Response("tvabierta: " + err.message, { status: 502, headers: CORS });
      }
    }

    if (url.pathname === "/tvap") {
      try {
        return await tvaProxy(request, url);
      } catch (err) {
        return new Response("tvabierta: " + err.message, { status: 502, headers: CORS });
      }
    }

    if (!ALLOWED_PATH.test(url.pathname)) {
      return new Response("Ruta no permitida", { status: 403, headers: CORS });
    }

    return telemicro(request, url);
  },
};

/**
 * /live/...: pide la ruta a Telemicro con el Referer. En los .m3u8 cambia las
 * URLs absolutas de ORIGIN por las del Worker (ver TELEMICRO arriba).
 */
async function telemicro(request, url) {
  // Conserva la query: el nimblesessionid viaja ahi y sin el da 404.
  const target = ORIGIN + url.pathname + url.search;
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
  return playlistResponse(text.split(ORIGIN + "/").join(url.origin + "/"));
}

/** Reenvia la peticion al origen con las cabeceras dadas y devuelve el cuerpo tal cual. */
async function proxy(request, target, extraHeaders) {
  let upstream;
  try {
    upstream = await fetchUpstream(request, target, extraHeaders);
  } catch (err) {
    return new Response("Error contactando el origen: " + err, {
      status: 502,
      headers: CORS,
    });
  }
  return passThrough(upstream, target);
}

/** Pide target al origen con UA de navegador, las cabeceras dadas y el Range del cliente. */
function fetchUpstream(request, target, extraHeaders) {
  const headers = new Headers({
    "User-Agent": USER_AGENT,
    Accept: "*/*",
    ...extraHeaders,
  });

  // Reenvia Range para que el reproductor pueda pedir trozos de segmento.
  const range = request.headers.get("Range");
  if (range) headers.set("Range", range);

  return fetch(target, {
    method: request.method,
    headers,
    redirect: "follow",
  });
}

/** Devuelve la respuesta del origen tal cual, con CORS y cache segun el tipo. */
function passThrough(upstream, target) {
  const out = new Headers(CORS);
  const ctype = upstream.headers.get("Content-Type");
  if (ctype) out.set("Content-Type", ctype);
  for (const h of ["Content-Length", "Content-Range", "Accept-Ranges"]) {
    const v = upstream.headers.get(h);
    if (v) out.set(h, v);
  }

  // Los playlists de directo caducan en segundos; los segmentos son
  // inmutables y conviene cachearlos para no repetir viajes al origen.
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

// ---------------------------------------------------------------------------
// Canales con cabeceras (Referer / User-Agent)
// ---------------------------------------------------------------------------

let hmacKey = { secret: null, key: null };

/**
 * /h/<payload>.<firma>/<ruta>: comprueba la firma, pide la ruta al origen del
 * token con sus cabeceras y, si es un .m3u8, lo reescribe para que todo lo que
 * cuelga de el (variantes, segmentos, claves) pase tambien por aqui.
 */
async function headerProxy(request, url, match, key) {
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
    // Lo que manda el navegador cuando el reproductor de la web pide el video.
    try {
      extra.Origin = new URL(referer).origin;
    } catch (err) {
      // Referer raro: se manda solo el Referer.
    }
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

  // Tras una redireccion las rutas relativas se resuelven contra el destino.
  const final = upstream.url || target;
  const ctype = (upstream.headers.get("Content-Type") || "").toLowerCase();
  const named = /mpegurl/.test(ctype) || /\.m3u8?$/i.test(new URL(final).pathname);
  // Hay origenes que dan el .m3u8 como text/plain o sin extension.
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
    await rewritePlaylist(text, final, referer, ua, key, url.origin)
  );
}

/** Cambia cada URL de un .m3u8 (lineas y URI="...") por su version /h/ del Worker. */
async function rewritePlaylist(text, base, referer, ua, key, self) {
  const tokens = new Map();
  const wrap = async (u) => {
    let abs;
    try {
      abs = new URL(u, base);
    } catch (err) {
      return u;
    }
    // skd://, data:... no se pueden (ni hace falta) pedir por aqui.
    if (abs.protocol !== "http:" && abs.protocol !== "https:") return u;
    return self + (await hdrPath(key, abs, referer, ua, tokens));
  };

  const out = [];
  for (const line of text.split(/\r?\n/)) {
    const t = line.trim();
    if (!t) {
      out.push(line);
    } else if (t.startsWith("#")) {
      // EXT-X-KEY, EXT-X-MAP, EXT-X-MEDIA, EXT-X-I-FRAME-STREAM-INF...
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

/**
 * Pasa por el Worker los canales de la lista que piden Referer o User-Agent
 * (atributos http-referrer / http-user-agent, lineas #EXTVLCOPT o sufijo
 * "|Referer=..."). Quita esas cabeceras de la entrada: ya las pone el Worker.
 */
async function rewriteList(text, key, self) {
  const tokens = new Map();
  const out = [];
  let entry = null; // lineas desde el #EXTINF hasta la URL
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

  // Sufijo estilo Kodi: https://...m3u8|Referer=...&User-Agent=...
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
      } catch (err) {
        // Se usa tal cual.
      }
      const k = kv.slice(0, i).toLowerCase();
      if (k === "referer" || k === "referrer") referer = referer || v;
      else if (k === "user-agent") ua = ua || v;
    }
  }

  let abs = null;
  try {
    abs = new URL(target);
  } catch (err) {
    // URL rara: se deja como venia.
  }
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

/** "/h/<token>/<ruta>?<query>" para pedir abs con esas cabeceras. */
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

/** Compara la firma en tiempo constante. */
async function verifySig(secret, payload, sig) {
  const expected = await hmacSig(secret, payload);
  if (expected.length !== sig.length) return false;
  let diff = 0;
  for (let i = 0; i < sig.length; i++) {
    diff |= expected.charCodeAt(i) ^ sig.charCodeAt(i);
  }
  return diff === 0;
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
// Pluto TV
// ---------------------------------------------------------------------------

/**
 * 302 al master del canal con un token valido. Redireccion y no master
 * reescrito: asi la sesion de video la abre el reproductor desde su IP, como
 * hace jmp2.uk (que Smarters ya sigue bien).
 */
async function pluto(id) {
  const s = await plutoToken();
  const target =
    s.stitcher + "/v2/stitch/hls/channel/" + id + "/master.m3u8?" + s.params +
    "&jwt=" + encodeURIComponent(s.token) + "&masterJWTPassthrough=true";
  return new Response(null, {
    status: 302,
    headers: { Location: target, "Cache-Control": "no-store", ...CORS },
  });
}

/** Sesion de Pluto (token, stitcher y sus parametros), renovada cada 6 h. */
async function plutoToken() {
  if (plutoSession && Date.now() - plutoSession.at < PLUTO_TOKEN_TTL_MS) {
    return plutoSession;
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
      "X-Forwarded-For": PLUTO_XFF,
    },
  });
  const data = await r.json().catch(() => null);
  const stitcher = data && data.servers && data.servers.stitcher;
  if (!r.ok || !data || !data.sessionToken || !stitcher) {
    throw new Error("boot.pluto.tv no dio token (HTTP " + r.status + ")");
  }
  plutoSession = {
    at: Date.now(),
    token: data.sessionToken,
    stitcher: stitcher.replace(/\/+$/, ""),
    params: data.stitcherParams || "",
  };
  return plutoSession;
}

// ---------------------------------------------------------------------------
// Teleantillas
// ---------------------------------------------------------------------------

async function teleantillas(name) {
  if (name === "playlist") {
    return playlistResponse((await taResolveMaster(false)).playlist);
  }

  // Si la variante falla (token caducado, cambio de servidor...) se pide un
  // master nuevo y se reintenta una vez.
  let status = 404;
  for (const force of [false, true]) {
    const src = (await taResolveMaster(force)).variants[name];
    if (!src) break;

    const r = await fetch(src, {
      headers: { "User-Agent": USER_AGENT, Accept: "*/*" },
    });
    if (!r.ok) {
      status = r.status;
      continue;
    }

    // Los segmentos vienen relativos a dmcdn.net: se pasan a absolutos para
    // que el reproductor no los pida al Worker.
    const base = r.url || src;
    const seg = (u) => {
      const abs = new URL(u, base).href;
      return TA_PROXY_SEGMENTS ? "seg?u=" + encodeURIComponent(abs) : abs;
    };
    const body = (await r.text())
      .split(/\r?\n/)
      .map((line) => {
        if (!line) return line;
        if (line.startsWith("#")) {
          return line.replace(/URI="([^"]+)"/, (_, u) => 'URI="' + seg(u) + '"');
        }
        return seg(line);
      })
      .join("\n");
    return playlistResponse(body);
  }

  return new Response("Variante no disponible (HTTP " + status + ")", {
    status: status === 404 ? 404 : 502,
    headers: CORS,
  });
}

/** Texto para comprobar a mano, tras desplegar, de donde sale la senal. */
async function taStatus() {
  let body;
  try {
    const m = await taResolveMaster(false);
    body =
      "OK: la senal sale de teleantillas.com.do (Dailymotion " + m.id + ")\n" +
      "Variantes: " + Object.keys(m.variants).join(", ") + "\n" +
      "Master pedido hace " + Math.round((Date.now() - m.at) / 1000) + " s\n";
  } catch (err) {
    body =
      "FALLO: " + err.message + "\n" +
      "Mientras tanto los reproductores van al respaldo: " + TA_FALLBACK_URL + "\n";
  }
  return new Response(body, {
    status: 200,
    headers: { "Content-Type": "text/plain; charset=utf-8", "Cache-Control": "no-store", ...CORS },
  });
}

/** Id del video de Dailymotion que tiene puesto la pagina de Teleantillas. */
async function taVideoId() {
  if (taVideo.id && Date.now() - taVideo.at < TA_PAGE_TTL_MS) return taVideo.id;
  try {
    const r = await fetch(TA_PAGE, {
      headers: { "User-Agent": USER_AGENT, Accept: "text/html" },
    });
    const m =
      r.ok &&
      (await r.text()).match(/dailymotion\.com\/(?:embed\/)?video\/([A-Za-z0-9]+)/);
    if (m) {
      taVideo = { id: m[1], at: Date.now() };
      return m[1];
    }
  } catch (err) {
    // Pagina caida: seguimos con el ultimo id conocido.
  }
  return taVideo.id || TA_FALLBACK_VIDEO;
}

/** Metadata + master de Dailymotion para un video. Devuelve { text, base }. */
async function taFetchMaster(id) {
  const meta = await fetch(
    "https://www.dailymotion.com/player/metadata/video/" + id +
      "?embedder=" + encodeURIComponent(TA_PAGE),
    {
      headers: {
        Referer: TA_PAGE,
        "User-Agent": USER_AGENT,
        Accept: "application/json",
      },
    }
  );
  const data = await meta.json().catch(() => null);
  if (!data) throw new Error("metadata de Dailymotion: HTTP " + meta.status);
  if (data.error) {
    throw new Error(
      "Dailymotion " + data.error.code + ": " +
        (data.error.raw_message || data.error.title)
    );
  }
  const hls = ((data.qualities && data.qualities.auto) || []).find((q) =>
    /mpegurl/i.test(q.type || "")
  );
  if (!hls) throw new Error("Dailymotion no da enlace HLS (fuera del aire?)");

  const r = await fetch(hls.url, {
    headers: { "User-Agent": USER_AGENT, Accept: "*/*" },
  });
  const text = await r.text();
  if (!r.ok || !text.includes("#EXTM3U")) {
    throw new Error(
      "master de Dailymotion: HTTP " + r.status +
        (r.headers.get("X-Error-Code") ? " " + r.headers.get("X-Error-Code") : "")
    );
  }
  return { text, base: r.url || hls.url };
}

/**
 * Pide a Dailymotion un master nuevo (o devuelve el de cache) y lo reescribe
 * para que cada variante apunte al Worker: v480.m3u8, v240.m3u8...
 *
 * Devuelve { id, at, playlist, variants: { v480: "https://...dmcdn.net/..." } }.
 */
async function taResolveMaster(force) {
  const now = Date.now();
  if (!force && taMaster && now - taMaster.at < TA_MASTER_TTL_MS) {
    return taMaster;
  }
  if (taFailure && now - taFailure.at < TA_FAILURE_TTL_MS) {
    throw taFailure.error;
  }

  try {
    const id = await taVideoId();
    let master = null;
    let lastError = null;
    for (let i = 0; i < TA_ATTEMPTS && !master; i++) {
      try {
        master = await taFetchMaster(id);
      } catch (err) {
        lastError = err;
      }
    }
    if (!master) throw lastError;

    const variants = {};
    const lines = [];
    let pending = null;
    for (const line of master.text.split(/\r?\n/)) {
      if (line.startsWith("#EXT-X-STREAM-INF")) {
        const m = line.match(/NAME="([A-Za-z0-9_-]+)"/);
        const n = Object.keys(variants).length;
        pending = "v" + (m ? m[1] : n);
        if (variants[pending]) pending += "_" + n;
        lines.push(line);
      } else if (pending && line && !line.startsWith("#")) {
        variants[pending] = new URL(line, master.base).href;
        lines.push(pending + ".m3u8"); // relativa: se resuelve contra el Worker
        pending = null;
      } else {
        lines.push(line);
      }
    }
    if (!Object.keys(variants).length) {
      throw new Error("master de Dailymotion sin variantes");
    }

    taMaster = { id, at: Date.now(), playlist: lines.join("\n"), variants };
    taFailure = null;
    return taMaster;
  } catch (err) {
    taFailure = { at: Date.now(), error: err };
    throw err;
  }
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
// tvabierta (sesion con cookie)
// ---------------------------------------------------------------------------

/** Cookie de sesion de tvabierta (dominio .tvabierta.net), renovada cada 4 min. */
async function tvaCookie(force) {
  if (!force && tvaSession && Date.now() - tvaSession.at < TVA_SESSION_TTL_MS) {
    return tvaSession.cookie;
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
  // El runtime de Workers expone varias Set-Cookie con getSetCookie().
  let cookies = [];
  if (typeof r.headers.getSetCookie === "function") {
    cookies = r.headers.getSetCookie();
  } else {
    const sc = r.headers.get("set-cookie");
    if (sc) cookies = [sc];
  }
  const jar = cookies.map((c) => c.split(";")[0].trim()).filter(Boolean).join("; ");
  if (!r.ok || !jar) {
    throw new Error("no dio sesion (HTTP " + r.status + ")");
  }
  tvaSession = { at: Date.now(), cookie: jar };
  return jar;
}

/** Pide target al origen con la cookie de sesion y el Range del cliente. */
async function tvaFetch(target, request, force) {
  const cookie = await tvaCookie(force);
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

/** /secure-route/<canal> -> URL absoluta del master en el nodo asignado. */
async function tvaResolve(name, force) {
  const r = await tvaFetch(TVA_ROUTE_BASE + name, null, force);
  if (!r.ok) throw new Error("secure-route " + name + ": HTTP " + r.status);
  const data = await r.json().catch(() => null);
  let origin;
  try {
    origin = new URL(data.url);
  } catch (err) {
    throw new Error("secure-route sin url");
  }
  if (origin.protocol !== "https:" || !TVA_SECURE_HOSTS.has(origin.hostname)) {
    throw new Error("nodo no permitido: " + (data && data.url));
  }
  return origin.origin + "/secure-hls/" + name + ".m3u8";
}

/** /tva/<canal>.m3u8: resuelve el nodo, pide el master y lo reescribe. */
async function tvaChannel(name, request, self) {
  let r = null;
  let media = null;
  let lastError = null;
  // Si la cookie caduco (401/403) se renueva y se reintenta una vez.
  for (const force of [false, true]) {
    try {
      media = await tvaResolve(name, force);
      r = await tvaFetch(media, request, force);
    } catch (err) {
      lastError = err;
      r = null;
      continue;
    }
    if ((r.status === 401 || r.status === 403) && !force) continue;
    break;
  }
  if (!r) throw lastError || new Error("sin respuesta");
  return tvaDeliver(r, media, request, self);
}

/** /tvap?u=<url absoluta>: variantes y segmentos, con la cookie puesta. */
async function tvaProxy(request, url) {
  let target;
  try {
    target = new URL(url.searchParams.get("u") || "");
  } catch (err) {
    return new Response("Ruta invalida", { status: 400, headers: CORS });
  }
  if (target.protocol !== "https:" || !TVA_SECURE_HOSTS.has(target.hostname)) {
    return new Response("Ruta no permitida", { status: 403, headers: CORS });
  }
  let r = await tvaFetch(target.href, request, false);
  if (r.status === 401 || r.status === 403) {
    r = await tvaFetch(target.href, request, true);
  }
  return tvaDeliver(r, target.href, request, url.origin);
}

/** Pasa la respuesta: si es .m3u8 reescribe sus URLs por /tvap; si no, tal cual. */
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
        return line.replace(/URI="([^"]+)"/, (_, u) => 'URI="' + wrap(u) + '"');
      }
      return wrap(line);
    })
    .join("\n");
  return playlistResponse(body);
}

/** Texto para comprobar a mano, tras desplegar, si la sesion funciona. */
async function tvaStatus() {
  let body;
  try {
    const media = await tvaResolve("011", true);
    const r = await tvaFetch(media, null, false);
    body =
      "OK: sesion de tvabierta activa.\n" +
      "Telesistema (011) -> " + media + "\n" +
      "El master respondio HTTP " + r.status + ".\n";
  } catch (err) {
    body =
      "FALLO: " + err.message + "\n" +
      "Si tvabierta bloquea las IPs de Cloudflare, el puente no puede salir.\n";
  }
  return new Response(body, {
    status: 200,
    headers: {
      "Content-Type": "text/plain; charset=utf-8",
      "Cache-Control": "no-store",
      ...CORS,
    },
  });
}
