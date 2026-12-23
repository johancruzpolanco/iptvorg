#!/usr/bin/env python3
"""
Genera las listas M3U optimizadas para IPTV Smarters, TiviMate y reproductores HLS:

  - lista.m3u          Lista completa (RD + Internacionales + TDT + FAST)
  - lista_limpia.m3u   Sin canales [Geo-blocked], [Not 24/7] ni HTTP inseguros externos
  - rd.m3u             Edicion ligera: DOMINICANOS + Regionales RD + Radios RD + Telemundo US/PR
  - radios_rd.m3u      Emisoras dominicanas separadas de los canales de TV

Orden de grupos en lista.m3u:
  1. DOMINICANOS: canales nacionales/principales de RD (API tvabierta RD + enlaces
     propios mejorados y puentes del Worker), ordenados por numero de canal, con
     tvg-id rescatado automaticamente para tener guia EPG.
  2. DOMINICANOS - Regionales: canales provinciales y locales de RD (.do) de
     iptv-org y Free-TV que no salian en tvabierta, reunidos junto a DOMINICANOS.
  3. Radios RD: emisoras dominicanas separadas para no mezclar solo-audio en TV.
  4. Categorias en espanol (Noticias, Deportes, Peliculas, Series, Documentales,
     Infantiles, Entretenimiento, Musica, Cultura y educacion, Estilo de vida,
     Religiosos, Institucionales y Generales por pais) combinando:
       - Canales propios (Telemundo 47 NY, Telemundo PR, Telemundo 51 Miami, Telemundo 52 LA)
       - iptv-org (espanol + paises do/pr para no perder feeds sin etiqueta spa)
       - TDTChannels (Espana e Internacionales legales, usando sus mirrors como alternativas)
       - Free-TV (grupos hispanos revisados a mano)
       - tvabierta (categorias extra en espanol)
  5. Plataformas FAST gratuitas al final:
       - Pluto TV (Latinoamerica mx/ar/cl, EE.UU. Latino y Espana por el Worker)
       - Samsung TV Plus (EE.UU. Latino —mejor CDN desde RD— + Espana, sin DRM)
       - Rakuten TV (canales FAST en espanol)

Uso:
    python build_list.py                        genera todas las listas
    python build_list.py --check                verifica enlaces propios y de RD
    python build_list.py --check --drop-broken  omite los que fallen en --check
    python build_list.py --no-base              genera solo los canales de RD

Codigos de salida:  0 ok | 1 error irrecuperable | 2 --strict con fallos
"""

import argparse
import base64
import gzip
import hashlib
import hmac
import json
import os
import re
import socket
import sys
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor

BROWSER_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
)

GROUP = "DOMINICANOS"
GROUP_RD_REGIONAL = "DOMINICANOS - Regionales"
GROUP_RADIOS_RD = "Radios RD"

DEFAULT_OUTPUT = "lista.m3u"
CLEAN_OUTPUT = "lista_limpia.m3u"
RD_OUTPUT = "rd.m3u"
RADIOS_OUTPUT = "radios_rd.m3u"

SOURCE_URL = "https://iptv-org.github.io/iptv/languages/spa.m3u"
IPTVORG_EXTRA_COUNTRIES = [
    ("do", "https://iptv-org.github.io/iptv/countries/do.m3u"),
    ("pr", "https://iptv-org.github.io/iptv/countries/pr.m3u"),
]

TVABIERTA_API = "https://tvabierta.net/api/tv/channels.json"
TVABIERTA_CATEGORY = "RD"

# TDTChannels: JSON oficial con canales abiertos de Espana e Internacionales y
# multiples opciones de stream por canal.
TDTCHANNELS_JSON = "https://www.tdtchannels.com/lists/tv.json"

# Free-TV: lista curada a mano.
FREETV_URL = "https://raw.githubusercontent.com/Free-TV/IPTV/master/playlist.m3u8"
FREETV_GRUPOS = {
    "Argentina", "Chile", "Colombia", "Costa Rica", "Dominican Republic",
    "Mexico", "Paraguay", "Peru", "Spain", "Uruguay", "Venezuela", "News (ES)",
}

# Categorias adicionales de tvabierta en espanol.
TVABIERTA_EXTRA = {
    "HISPANOS": ("General", ""), "DEPORTES": ("Sports", ""),
    "PELICULAS": ("Movies", ""), "KIDS": ("Kids", ""), "MUSIC": ("Music", ""),
    "CULTURA": ("Culture", ""),
    "MX": ("General", "mx"), "PR": ("General", "pr"), "ES": ("General", "es"),
    "AR": ("General", "ar"), "CL": ("General", "cl"), "CO": ("General", "co"),
    "VE": ("General", "ve"), "HN": ("General", "hn"), "PE": ("General", "pe"),
    "GT": ("General", "gt"), "EC": ("General", "ec"), "BO": ("General", "bo"),
    "CR": ("General", "cr"), "PA": ("General", "pa"), "SV": ("General", "sv"),
}

# Canales que tvabierta mete en RD sin ser dominicanos.
NO_DOMINICANOS = {"bloomberg": "News"}

# Plataformas FAST (Pluto TV, Samsung TV Plus, Rakuten TV).
PLUTO_CHANNELS = "https://i.mjh.nz/PlutoTV/.channels.json.gz"
# Orden de preferencia: primero LATAM (mx, ar, cl), luego US en espanol, luego Espana.
PLUTO_REGIONES_LATAM = ["mx", "ar", "cl"]
PLUTO_GROUP = "Pluto TV"
PLUTO_ES_GROUP = "Pluto TV España"

SAMSUNG_CHANNELS = "https://i.mjh.nz/SamsungTVPlus/.channels.json.gz"
SAMSUNG_GROUP = "Samsung TV Plus"

RAKUTEN_ES_URL = "https://www.apsattv.com/rakuten_es.m3u"
RAKUTEN_GROUP = "Rakuten TV"

LG_URL = "https://www.apsattv.com/lg.m3u"
XUMO_URL = "https://www.apsattv.com/xumo.m3u"

# Canales de LG Channels (MX/ES/US) verificados con video real desde RD.
LG_VERIFICADOS = {
    "123gospanish": ("123 Go! en Español", "Kids"),
    "5minutecraftsspanish": ("Ideas en 5 Minutos", "Lifestyle"),
    "artflix": ("Artflix", "Movies"),
    "cineestrella": ("Cine Estrella", "Movies"),
    "cnnfast": ("CNN Fast", "News"),
    "estrellanews": ("Estrella News", "News"),
    "estrellatv": ("Estrella TV", "Entertainment"),
    "fueltv": ("Fuel TV", "Sports"),
    "grjngopelculasdeloeste": ("Grjngo - Películas del Oeste", "Movies"),
    "infast": ("Infast", "Lifestyle"),
    "lovewine": ("Love Wine", "Lifestyle"),
    "moconomy": ("Moconomy Documentales", "Documentary"),
    "mtrsprt1": ("MTRSPT1 Motorsport", "Sports"),
    "naturetime": ("Nature Time", "Documentary"),
    "newkid": ("New K-ID", "Music"),
    "qwestjazz": ("Qwest TV Jazz", "Music"),
    "tracelatinaalt": ("Trace Latina", "Music"),
    "travelxp": ("Travelxp", "Documentary"),
    "unbeaten": ("Unbeaten Deportes", "Sports"),
    "watchmojo": ("WatchMojo", "Entertainment"),
}

# Canales hispanos de Xumo Play sin DRM verificados con video real desde RD.
XUMO_VERIFICADOS = {
    "Caso Cerrado": ("Caso Cerrado 24/7", "Entertainment"),
    "Telemundo Acción": ("Telemundo Acción", "Series"),
    "AMERICATEVÉ": ("América TeVé (Miami 41)", "Entertainment"),
    "LUCHA PLUS": ("Lucha Plus", "Sports"),
    "Cine Romántico": ("Cine Romántico", "Movies"),
}

# Canales en espanol de Vizio y TCL verificados con video real desde RD.
VIZIO_URL = "https://www.apsattv.com/vizio.m3u"
VIZIO_VERIFICADOS = {
    "Aqui y Ahora": ("Aquí y Ahora", "News"),
    "Grandes Parejas": ("ViX Grandes Parejas", "Series"),
    "La Fea Más Bella": ("La Fea Más Bella", "Series"),
    "Todo Novelas Más Pasiones": ("Todo Novelas Más Pasiones", "Series"),
    "Sony One Dramon": ("Sony One Novelas", "Series"),
    "Shark Tank Latino": ("Shark Tank México", "Entertainment"),
}
TCL_URL = "https://www.apsattv.com/tcl.m3u"
TCL_VERIFICADOS = {
    "Love the Planet Spanish -TCL (Geo)": ("Love the Planet", "Documentary"),
}

# Guias de programacion (EPG XMLTV) para RD, Pluto (MX/AR/CL/ES), Samsung (US/ES) y TDT.
EPG_URLS = [
    "https://iptv-epg.org/files/epg-do.xml.gz",
    "https://i.mjh.nz/PlutoTV/mx.xml.gz",
    "https://i.mjh.nz/PlutoTV/ar.xml.gz",
    "https://i.mjh.nz/PlutoTV/es.xml.gz",
    "https://i.mjh.nz/SamsungTVPlus/us.xml.gz",
    "https://i.mjh.nz/SamsungTVPlus/es.xml.gz",
    "https://www.tdtchannels.com/epg/TV.xml.gz",
]
EPG_RD_ONLY = [
    "https://iptv-epg.org/files/epg-do.xml.gz",
]

DEFAULT_PROXY = "https://tc13.johanecruzpolanco.workers.dev"
PROXY_BASE = os.environ.get("PROXY_BASE", DEFAULT_PROXY).rstrip("/")
PROXY_KEY = os.environ.get("PROXY_KEY", "")
CLIENT_KEY = os.environ.get("CLIENT_KEY", "").strip()

TVA_HLS_RX = re.compile(r"^https://hls\.tvabierta\.net/hls/([A-Za-z0-9_-]+)\.m3u8$")
TVA_DM_RX = re.compile(r"^https://tvabierta\.net/dm/(x[0-9a-z]{4,8})\.m3u8$")
WORKER_TS_RX = re.compile(r"/ts/(x[0-9a-z]{4,8})\.m3u8$")
WORKER_TVA_RX = re.compile(r"/tva/([A-Za-z0-9_-]+)\.m3u8$")
UNIVISION_CDN_RX = re.compile(r"^https://streaming-live-fcdn\.api\.prd\.univisionnow\.com/(.+)$")
WORKER_UNI_RX = re.compile(r"/univision/(.+)$")

HDR_SIG_BYTES = 16


def effective_proxy(base, client_key=""):
    """Anade /k/<CLIENT_KEY> a la base del Worker si CLIENT_KEY esta configurada."""
    base = (base or "").rstrip("/")
    if not base or not client_key:
        return base
    if "/k/" in base:
        return base
    return "%s/k/%s" % (base, client_key)


def tva_bridge_url(url, proxy):
    """
    hls.tvabierta.net/hls/<x>.m3u8 -> <proxy>/tva/<x>.m3u8
    tvabierta.net/dm/<x>.m3u8      -> <proxy>/ts/<x>.m3u8 (el Worker lo pasa a MPEG-TS)
    o None si no aplica.
    """
    if not proxy:
        return None
    m = TVA_DM_RX.match(url or "")
    if m:
        return "%s/ts/%s.m3u8" % (proxy, m.group(1))
    m = TVA_HLS_RX.match(url or "")
    return "%s/tva/%s.m3u8" % (proxy, m.group(1)) if m else None


def aplicar_tva_bridge(canales, proxy):
    """Enruta por el Worker (/tva/) cada enlace de hls.tvabierta.net."""
    if not proxy:
        return canales
    for c in canales:
        nuevo = tva_bridge_url(c.get("url"), proxy)
        if nuevo:
            c["url"] = nuevo
        if c.get("alternatives"):
            c["alternatives"] = [tva_bridge_url(a, proxy) or a
                                 for a in c["alternatives"]]
    return canales


# Canales propios de RD: sustituyen al de la API con el mismo "api_name".
CHANNELS = [
    {
        "name": "Telecentro 13",
        "number": 13,
        "api_name": "telecentro",
        "tvg_id": "Telecentro.do",
        "url": "https://live4.telemicro.com.do/live/telecentrocast_1080p/playlist.m3u8",
        "proxy_path": "/live/telecentrocast_1080p/playlist.m3u8",
        "logo": "https://i.imgur.com/F17zNXh.png",
    },
    {
        "name": "Telemicro 5",
        "number": 5,
        "api_name": "telemicro",
        "tvg_id": "Telemicro.do",
        "url": "https://live4.telemicro.com.do/live/telemicrocast_1080p/playlist.m3u8",
        "proxy_path": "/live/telemicrocast_1080p/playlist.m3u8",
        "logo": "https://i.imgur.com/WhgySAk.png",
    },
    {
        "name": "Digital 15",
        "number": 15,
        "api_name": "digital15",
        "tvg_id": "Digital15.do",
        "url": "https://live4.telemicro.com.do/live/digital15cast_1080p/playlist.m3u8",
        "proxy_path": "/live/digital15cast_1080p/playlist.m3u8",
        "logo": "https://i.imgur.com/v3mkmZa.png",
    },
    {
        "name": "Teleantillas",
        "number": 10,
        "api_name": "teleantillas",
        "tvg_id": "Teleantillas.do",
        "url": "https://hls.tvabierta.net/hls/010.m3u8",
        "proxy_path": "/dm/teleantillas.m3u8",
        "sin_alternativas": True,
        "enlaces_api": ["https://cdn4.wind.do/streams/teleantilla/teleantilla_master.m3u8"],
        "logo": "https://tvabierta.net/010.png",
    },
    {
        "name": "Color Visión",
        "number": 9,
        "api_name": "colorvision",
        "tvg_id": "ColorVision.do",
        "url": "https://hls.tvabierta.net/hls/009.m3u8",
        "proxy_path": "/dm/colorvision.m3u8",
        "ya_en_tva": True,
        "sin_alternativas": True,
        "enlaces_api": ["https://cdn4.wind.do/streams/colorvision/colorvision_master.m3u8"],
        "logo": "https://tvabierta.net/009.png",
    },
    {
        "name": "Telesistema 11",
        "number": 11,
        "api_name": "telesistema",
        "tvg_id": "Telesistema11.do",
        "url": "https://hls.tvabierta.net/hls/011.m3u8",
        "proxy_path": "/dm/telesistema.m3u8",
        "sin_alternativas": True,
        "enlaces_api": ["https://cdn4.wind.do/streams/telesistema/telesistema_master.m3u8"],
        "logo": "https://tvabierta.net/011.png",
    },
    {
        "name": "Coral 39",
        "number": 39,
        "api_name": "coral",
        "tvg_id": "Coral39.do",
        "url": "https://hls.tvabierta.net/hls/039.m3u8",
        "proxy_path": "/dm/coral.m3u8",
        "sin_alternativas": True,
        "logo": "https://tvabierta.net/039.png",
    },
    {
        "name": "Antena 7",
        "number": 7,
        "api_name": "antena7",
        "tvg_id": "Antena7.do",
        "url": "https://ddycmnicl95kp.cloudfront.net/live/1odfmwd056bc/master.m3u8",
        "stream_page": "https://www.antena7.com.do/envivo-canal-7/",
        "alternatives": [
            "https://d3gie3ig6argu.cloudfront.net/ts:abr.m3u8",
            "https://hls.tvabierta.net/hls/007.m3u8",
        ],
        "ignorar_403": True,
        "logo": "https://tvabierta.net/007.png",
    },
    {
        "name": "RTVD 4",
        "number": 4,
        "api_name": "rtvd",
        "tvg_id": "RTVD4.do",
        # 720p fijo: el master anuncia primero 1080p a 22 Mbps y el servidor no da abasto.
        "url": "https://cdn.protvradiostream.com/canal4rd-1/canal4rd-1_720p/playlist.m3u8",
        "alternatives": [
            "https://cdn.protvradiostream.com/canal4rd-1/ngrp:canal4rd-1_all/playlist.m3u8",
            "https://hls.tvabierta.net/hls/004.m3u8",
        ],
        "logo": "https://tvabierta.net/004.png",
    },
    {
        "name": "TV Quisqueya",
        "number": 76,
        "api_name": "tvquisqueya",
        "tvg_id": "QuisqueyaTV.do",
        "url": "https://cloud5.livescast.com:19360/canaltvquisqueya/canaltvquisqueya.m3u8",
        "logo": "https://tvabierta.net/tvquisqueya.png",
    },
]

STREAM_URL_RX = re.compile(r'"streamUrl":"(https?:[^"]+?\.m3u8[^"]*)"')
M3U8_URL_RX = re.compile(r'm3u8_url&quot;:&quot;(https?:[^\s"<>]+?\.m3u8[^\s"<>]*?)&quot;')

# Canales propios fuera de RD (senales oficiales 1080p de Univision/TUDN/Galavision y Telemundo US/PR).
CANALES_EXTRA = [
    {
        "name": "Univision 41 (New York)",
        "category": "News",
        "country": "us",
        "tvg_id": "Univision.us@East",
        "en_rd": True,
        "url": "https://streaming-live-fcdn.api.prd.univisionnow.com/wxtv/wxtv.isml/hls/wxtv.m3u8",
        "proxy_path": "/univision/wxtv/wxtv.isml/hls/wxtv.m3u8",
        "alternatives": [
            "https://hls.tvabierta.net/hls/univision.m3u8",
        ],
        "logo": "https://upload.wikimedia.org/wikipedia/commons/thumb/a/af/Logo_Univision_2019.svg/960px-Logo_Univision_2019.svg.png",
    },
    {
        "name": "Univision 23 (Miami)",
        "category": "News",
        "country": "us",
        "tvg_id": "Univision.us@WLTVDT",
        "en_rd": True,
        "url": "https://streaming-live-fcdn.api.prd.univisionnow.com/wltv/wltv.isml/hls/wltv.m3u8",
        "proxy_path": "/univision/wltv/wltv.isml/hls/wltv.m3u8",
        "alternatives": [
            "http://168.228.44.241:9997/play/a09d/index.m3u8",
        ],
        "logo": "https://upload.wikimedia.org/wikipedia/commons/thumb/a/af/Logo_Univision_2019.svg/960px-Logo_Univision_2019.svg.png",
    },
    {
        "name": "TUDN",
        "category": "Sports",
        "country": "us",
        "tvg_id": "TUDN.us",
        "en_rd": True,
        "url": "https://streaming-live-fcdn.api.prd.univisionnow.com/tudn/tudn.isml/hls/tudn.m3u8",
        "proxy_path": "/univision/tudn/tudn.isml/hls/tudn.m3u8",
        "logo": "https://upload.wikimedia.org/wikipedia/commons/thumb/5/59/TUDN_Logo.svg/512px-TUDN_Logo.svg.png",
    },
    {
        "name": "Galavisión",
        "category": "Entertainment",
        "country": "us",
        "tvg_id": "Galavision.us@East",
        "en_rd": True,
        "url": "https://streaming-live-fcdn.api.prd.univisionnow.com/galaeast/galaeast.isml/hls/galaeast.m3u8",
        "proxy_path": "/univision/galaeast/galaeast.isml/hls/galaeast.m3u8",
        "alternatives": [
            "https://tc13.johanecruzpolanco.workers.dev/univision/galawest/galawest.isml/hls/galawest.m3u8",
        ],
        "logo": "https://upload.wikimedia.org/wikipedia/commons/thumb/6/64/Galavisi%C3%B3n_logo_2019.svg/512px-Galavisi%C3%B3n_logo_2019.svg.png",
    },
    {
        "name": "Univision (Este)",
        "category": "General",
        "country": "us",
        "tvg_id": "Univision.us@East",
        "url": "https://streaming-live-fcdn.api.prd.univisionnow.com/unieast/unieast.isml/hls/unieast.m3u8",
        "proxy_path": "/univision/unieast/unieast.isml/hls/unieast.m3u8",
        "alternatives": [
            "https://hls.tvabierta.net/hls/univision.m3u8",
        ],
        "logo": "https://upload.wikimedia.org/wikipedia/commons/thumb/a/af/Logo_Univision_2019.svg/960px-Logo_Univision_2019.svg.png",
    },
    {
        "name": "Univision (Oeste)",
        "category": "General",
        "country": "us",
        "tvg_id": "Univision.us@West",
        "url": "https://streaming-live-fcdn.api.prd.univisionnow.com/uniwest/uniwest.isml/hls/uniwest.m3u8",
        "proxy_path": "/univision/uniwest/uniwest.isml/hls/uniwest.m3u8",
        "logo": "https://upload.wikimedia.org/wikipedia/commons/thumb/a/af/Logo_Univision_2019.svg/960px-Logo_Univision_2019.svg.png",
    },
    {
        "name": "Univision 45 (Houston)",
        "category": "General",
        "country": "us",
        "url": "https://streaming-live-fcdn.api.prd.univisionnow.com/kxln/kxln.isml/hls/kxln.m3u8",
        "proxy_path": "/univision/kxln/kxln.isml/hls/kxln.m3u8",
        "logo": "https://upload.wikimedia.org/wikipedia/commons/thumb/a/af/Logo_Univision_2019.svg/960px-Logo_Univision_2019.svg.png",
    },
    {
        "name": "Univision 23 (Dallas)",
        "category": "General",
        "country": "us",
        "tvg_id": "UniMas.us@KUVNDT",
        "url": "https://streaming-live-fcdn.api.prd.univisionnow.com/kuvn/kuvn.isml/hls/kuvn.m3u8",
        "proxy_path": "/univision/kuvn/kuvn.isml/hls/kuvn.m3u8",
        "logo": "https://upload.wikimedia.org/wikipedia/commons/thumb/a/af/Logo_Univision_2019.svg/960px-Logo_Univision_2019.svg.png",
    },
    {
        "name": "Univision 66 (Chicago)",
        "category": "General",
        "country": "us",
        "tvg_id": "Univision.us@WGBODT",
        "url": "https://streaming-live-fcdn.api.prd.univisionnow.com/wgbo/wgbo.isml/hls/wgbo.m3u8",
        "proxy_path": "/univision/wgbo/wgbo.isml/hls/wgbo.m3u8",
        "logo": "https://upload.wikimedia.org/wikipedia/commons/thumb/a/af/Logo_Univision_2019.svg/960px-Logo_Univision_2019.svg.png",
    },
    {
        "name": "Univision 34 (Los Ángeles)",
        "category": "General",
        "country": "us",
        "tvg_id": "Univision.us@KMEXDT",
        "url": "https://streaming-live-fcdn.api.prd.univisionnow.com/kmex/kmex.isml/hls/kmex.m3u8",
        "proxy_path": "/univision/kmex/kmex.isml/hls/kmex.m3u8",
        "alternatives": [
            "https://hls.tvabierta.net/hls/univision.m3u8",
        ],
        "logo": "https://upload.wikimedia.org/wikipedia/commons/thumb/a/af/Logo_Univision_2019.svg/960px-Logo_Univision_2019.svg.png",
    },
    {
        "name": "UniMás 46 (Los Ángeles)",
        "category": "General",
        "country": "us",
        "tvg_id": "UniMas.us@KFTRDT",
        "url": "https://streaming-live-fcdn.api.prd.univisionnow.com/kftr/kftr.isml/hls/kftr.m3u8",
        "proxy_path": "/univision/kftr/kftr.isml/hls/kftr.m3u8",
        "logo": "https://upload.wikimedia.org/wikipedia/commons/thumb/3/34/Logo_UniM%C3%A1s_2021.svg/960px-Logo_UniM%C3%A1s_2021.svg.png",
    },
    {
        "name": "Telemundo 47 (New York)",
        "category": "News",
        "country": "us",
        "en_rd": True,
        "url": "https://d2kowtvrzzi7ps.cloudfront.net/11602/88889716/hls/master.m3u8"
               "?ads.xumo_channelId=88889716a&ads.xumo_streamId=88889716"
               "&ads.csid=nbc_us_PLATFORM_telemundonoticiasnoreste_ssai"
               "&ads.caid=TelemundoNoticiasNoreste&ads.appName=APP_NAME"
               "&ads.appVersion=APP_VERSION&ads._fw_app_bundle=APP_BUNDLE"
               "&ads._fw_content_category=IAB12&ads._fw_content_genre=news"
               "&ads._fw_content_language=es&ads._fw_content_rating=tv-g",
        "stream_page": "https://www.telemundo47.com/ver/",
        "stream_rx": M3U8_URL_RX,
        "solo_ruta": True,
        "alternatives": [
            "https://d368vp0qqzvkid.cloudfront.net/11603/88889716/hls/master.m3u8"
            "?ads.xumo_channelId=88889716a&ads.xumo_streamId=88889716"
            "&ads.csid=nbc_us_PLATFORM_telemundonoticiasnoreste_ssai"
            "&ads.caid=TelemundoNoticiasNoreste&ads.appName=APP_NAME"
            "&ads.appVersion=APP_VERSION&ads._fw_app_bundle=APP_BUNDLE"
            "&ads._fw_content_category=IAB12&ads._fw_content_genre=news"
            "&ads._fw_content_language=es&ads._fw_content_rating=tv-g",
        ],
        "logo": "https://image.xumo.com/v1/channels/channel/88889716/248x140.png?type=color_onBlack",
    },
    {
        "name": "Telemundo Puerto Rico",
        "category": "News",
        "country": "pr",
        "en_rd": True,
        "url": "https://d2kowtvrzzi7ps.cloudfront.net/11602/88889718/hls/playlist.m3u8"
               "?ads.xumo_channelId=88889718&ads.xumo_streamId=88889718"
               "&ads.csid=nbc_us_PLATFORM_telemundonoticiaspuertorico_ssai"
               "&ads.caid=telemundonoticiaspuertorico&ads.appName=APP_NAME"
               "&ads.appVersion=APP_VERSION&ads._fw_app_bundle=APP_BUNDLE"
               "&ads._fw_content_category=IAB12&ads._fw_content_genre=news"
               "&ads._fw_content_language=es&ads._fw_content_rating=tv-g",
        "stream_page": "https://www.telemundopr.com/en-vivo/",
        "stream_rx": M3U8_URL_RX,
        "solo_ruta": True,
        "alternatives": [
            "https://d368vp0qqzvkid.cloudfront.net/11603/88889718/hls/playlist.m3u8"
            "?ads.xumo_channelId=88889718&ads.xumo_streamId=88889718"
            "&ads.caid=telemundonoticiaspuertorico",
        ],
        "logo": "https://image.xumo.com/v1/channels/channel/88889718/248x140.png?type=color_onBlack",
    },
    {
        "name": "Telemundo 51 (Miami)",
        "category": "News",
        "country": "us",
        "en_rd": True,
        "url": "https://d2kowtvrzzi7ps.cloudfront.net/11602/88889703/hls/master.m3u8"
               "?ads.xumo_channelId=88889703a&ads.xumo_streamId=88889703"
               "&ads.csid=nbc_us_PLATFORM_telemundonoticiasfl_ssai"
               "&ads.caid=TelemundoNoticiasFL&ads.appName=APP_NAME"
               "&ads.appVersion=APP_VERSION&ads._fw_app_bundle=APP_BUNDLE"
               "&ads._fw_content_category=IAB12&ads._fw_content_genre=news"
               "&ads._fw_content_language=es&ads._fw_content_rating=tv-g",
        "stream_page": "https://www.telemundo51.com/en-vivo/",
        "stream_rx": M3U8_URL_RX,
        "solo_ruta": True,
        "alternatives": [
            "https://d368vp0qqzvkid.cloudfront.net/11603/88889703/hls/master.m3u8"
            "?ads.xumo_channelId=88889703a&ads.xumo_streamId=88889703"
            "&ads.caid=TelemundoNoticiasFL",
        ],
        "logo": "https://image.xumo.com/v1/channels/channel/88889703/248x140.png?type=color_onBlack",
    },
    {
        "name": "Telemundo 52 (Los Ángeles)",
        "category": "News",
        "country": "us",
        "url": "https://d2kowtvrzzi7ps.cloudfront.net/11602/88889714/hls/master.m3u8"
               "?ads.xumo_channelId=88889714a&ads.xumo_streamId=88889714"
               "&ads.csid=nbc_us_PLATFORM_telemundonoticiasca_ssai"
               "&ads.caid=TelemundoNoticiasCA&ads.appName=APP_NAME"
               "&ads.appVersion=APP_VERSION&ads._fw_app_bundle=APP_BUNDLE"
               "&ads._fw_content_category=IAB12&ads._fw_content_genre=news"
               "&ads._fw_content_language=es&ads._fw_content_rating=tv-g",
        "stream_page": "https://www.telemundo52.com/en-vivo/",
        "stream_rx": M3U8_URL_RX,
        "solo_ruta": True,
        "alternatives": [
            "https://d368vp0qqzvkid.cloudfront.net/11603/88889714/hls/master.m3u8"
            "?ads.xumo_channelId=88889714a&ads.xumo_streamId=88889714"
            "&ads.caid=TelemundoNoticiasCA",
        ],
        "logo": "https://image.xumo.com/v1/channels/channel/88889714/248x140.png?type=color_onBlack",
    },
    {
        "name": "Telemundo Texas",
        "category": "News",
        "country": "us",
        "url": "https://d2kowtvrzzi7ps.cloudfront.net/11602/88889717/hls/master.m3u8"
               "?ads.xumo_channelId=88889717a&ads.xumo_streamId=88889717"
               "&ads.csid=nbc_us_PLATFORM_telemundonoticiastx_ssai"
               "&ads.caid=TelemundoNoticiasTX&ads.appName=APP_NAME"
               "&ads.appVersion=APP_VERSION&ads._fw_app_bundle=APP_BUNDLE"
               "&ads._fw_content_category=IAB12&ads._fw_content_genre=news"
               "&ads._fw_content_language=es&ads._fw_content_rating=tv-g",
        "stream_page": "https://www.telemundolasvegas.com/en-vivo/",
        "stream_rx": M3U8_URL_RX,
        "solo_ruta": True,
        "alternatives": [
            "https://d368vp0qqzvkid.cloudfront.net/11603/88889717/hls/master.m3u8"
            "?ads.xumo_channelId=88889717a&ads.xumo_streamId=88889717"
            "&ads.caid=TelemundoNoticiasTX",
        ],
        "logo": "https://image.xumo.com/v1/channels/channel/88889717/248x140.png?type=color_onBlack",
    },
    {
        "name": "Daystar Español",
        "category": "Religious",
        "country": "us",
        "url": "https://live-mcl.cdn01.net/smarttv/64wj6m6d8/playlist.m3u8",
        "logo": "https://upload.wikimedia.org/wikipedia/commons/thumb/3/3e/Daystar_Television_Network_logo.svg/512px-Daystar_Television_Network_logo.svg.png",
    },
]

RESPALDOS = [
    {
        "name": "Telemedios Canal 8",
        "number": 8,
        "api_name": "telemedios",
        "tvg_id": "Telemedios.do",
        "url": "https://hls.tvabierta.net/hls/008.m3u8",
        "logo": "https://tvabierta.net/008.png",
    },
    {
        "name": "Teleuniverso 29",
        "number": 29,
        "api_name": "teleuniverso",
        "tvg_id": "Teleuniverso.do",
        "url": "https://hls.tvabierta.net/hls/029.m3u8",
        "logo": "https://tvabierta.net/029.png",
    },
    {
        "name": "Luna TV Canal 53",
        "number": 53,
        "api_name": "lunatv",
        "tvg_id": "LunaTV.do",
        "url": "https://stream.lunatv.do/hls/prueba.m3u8",
        "logo": "https://tvabierta.net/lunatv.png",
    },
]

# Emisoras de solo audio o radio-cabina que tvabierta mete en RD: se separan a Radios RD.
CLAVES_RADIO_RD = {
    "cdnradio", "makaoradio", "z101", "zol1065", "rumbafm",
}

# Diccionario ampliado de nombres limpios para canales de tvabierta.
NOMBRES = {
    # RD
    "a7tv": "A7 TV", "rnn": "RNN 27", "latinostvny": "Latinos TV NY",
    "boncheslatinostv": "Bonches Latinos TV", "manaclartv": "Manaclar TV",
    "canal19": "Cinevisión Canal 19", "elpuertotv": "El Puerto TV",
    "multivision": "Multivisión", "canalda": "Canalda 26",
    "hainavision": "Haina Visión", "bajotechotv": "Bajo Techo TV",
    "bellavision": "Bellavisión", "retv": "R&E TV", "lareina": "La Reina TV",
    "jimanitv": "Jimaní TV", "oepm": "OEPM TV", "colorvision": "Color Visión",
    "zonavision": "Zona Visión", "telecibao": "Telecibao",
    "cvvision": "CV Visión", "rtvd": "RTVD 4", "telesistema": "Telesistema 11",
    "teleunion": "Teleunión", "cielotv": "Cielo TV", "antena21": "Antena 21",
    "vtv32": "VTV 32", "cdn37": "CDN 37", "cdndeportes": "CDN Deportes",
    "cdnradio": "CDN Radio", "makaoradio": "Makao Radio",
    "acentotv": "Acento TV", "coral": "Coral 39", "supercanal": "Supercanal 33",
    "cotubanamatv": "Cotubanamá TV", "misioneltv": "Misión EL TV",
    "tvluz": "TV Luz", "santacruztv": "Santa Cruz TV", "makaotv": "Makao TV",
    "adoram": "Adoram TV", "adoramtv": "Adoram TV",
    "radioemanuel": "Radio Emanuel TV", "cocotv": "Coco TV",
    "cntmas": "CNT Más TV", "portaldigitaltv": "Portal Digital TV",
    "telecanal12": "Telecanal 12", "televisiondeleste": "Televisión del Este",
    "radio67tv": "Radio 67 TV", "canaldtvlatino": "Canal DTV Latino",
    "senaldigital": "Señal Digital TV", "visionndv": "Visión NDV",
    "carivision": "Carivisión", "canaldelsol": "Canal del Sol",
    "elseis": "El Seis", "14tv": "Canal 14", "ahoratv": "Ahora TV",
    "entelevision": "En Televisión", "altantotv": "Al Tanto TV",
    "super7": "Super 7 TV", "telecontacto": "Telecontacto",
    "jarabacoatv": "Jarabacoa TV", "microvision": "Microvisión 10",
    "readytelevision": "Ready TV Canal 6", "vallevision": "Vallevisión",
    "alegretvrd": "Alegre TV", "palmartv": "Palmar TV", "bonaotv": "Bonao TV",
    "latora": "La Tora TV", "chinolatv": "Chinola TV",
    "lunatv": "Luna TV Canal 53", "extra86": "Extra 86 TV",
    "romanatv": "Romana TV Canal 42", "zol": "Zol TV", "ztv": "ZTV",
    "tvo": "TVO", "vegateve": "Vega Teve", "sitvrd": "SiTV",
    "telemedios": "Telemedios Canal 8", "telefuturo": "Telefuturo 23",
    "teleimpacto": "Teleimpacto 52", "tvm": "TV Montaña Canal 10",
    "boreal": "Boreal TV", "aleluyatv": "Aleluya TV", "ametv": "AME 47",
    "caobatv": "Caoba TV", "cibaenatv": "Cibaeña TV", "ctt49": "CTT Canal 49",
    "dajatv": "Daja TV Canal 48", "ecovision": "Ecovisión",
    "eliaspinatv": "Elías Piña TV", "elreportero": "El Reportero TV",
    "elviviente": "El Viviente TV", "guaymatetv": "Guaymate TV",
    "hilandofino": "Hilando Fino TV", "laruta": "La Ruta TV",
    "lvm": "La Voz de María", "makinatv": "Makina TV",
    "miavision": "Miavisión", "micanal": "Mi Canal",
    "miturnotv": "Mi Turno TV", "nexxotv": "Nexxo TV", "nexxo": "Nexxo TV",
    "noticiassin": "Noticias SIN", "ondatv": "Onda TV", "rumba": "Rumba TV",
    "siembratv": "Siembra TV", "teledominicana": "Teledominicana",
    "telemetro": "Telemetro RD",
    "telemicrointernacional": "Telemicro Internacional",
    "telenovisa": "Telenovisa 43", "televidard": "Televida Canal 41",
    "tv3": "TV3", "tvh": "TV Higüey", "tvplata": "TV Plata", "tvs": "TVS",
    "vallenuevotv": "Valle Nuevo TV", "xtremochannel": "Xtremo Channel",
    "visionglobaltv": "Visión Global TV",
    # Otras categorias
    "bloomberg": "Bloomberg", "cnne": "CNN en Español",
    "f24e": "France 24 Español", "rte": "RT en Español", "kanald": "Kanal D",
    "cn247": "CN 24/7", "ejtv": "EJTV", "daystar": "Daystar", "24h": "24 Horas",
    "mpatv": "MPA TV", "tgn": "TGN", "bpskids": "BPS Kids", "ducktv": "Duck TV",
    "sensical": "Sensical", "zoomoo": "Zoomoo", "sat": "SAT-7 Kids",
    "canalsinnombre": "Extrema Kids", "energytvmusic": "Energy TV Music",
    "djazz": "DJazz", "lxhome": "LX Home", "vconline": "VC Online",
    "sealcolombia": "Señal Colombia", "tlt": "Tele Tuya", "willax": "Willax",
    "panamericana": "Panamericana", "latinape": "Latina",
    "canalantigua": "Canal Antigua", "penielfamiliar": "Peniel Familiar",
    "ecuavisa1": "Ecuavisa", "aragontv": "Aragón TV", "startve": "Star TVE",
    "monterrey": "Canal 6 Monterrey", "quierotv": "Quiero TV",
}

ALIAS = {
    "cdn": "cdn37", "elseis6": "elseis", "telesistema11": "telesistema",
    "coral39": "coral", "supercanal33": "supercanal", "rtvd4": "rtvd",
    "ame47": "ametv", "televida": "televidard", "televida41": "televidard",
    "rnn27": "rnn", "telefuturo23": "telefuturo", "teleimpacto52": "teleimpacto",
    "telemundonoreste": "telemundo47",
    "telemundonoticiasnoreste": "telemundo47",
    "telemundonoticiaspuertorico": "telemundopuertorico",
    "noticiastelemundopuertorico": "telemundopuertorico",
    "telemundonoticiasfl": "telemundo51",
    "telemundonoticiasflorida": "telemundo51",
    "telemundonoticiasca": "telemundo52",
    "telemundonoticiascalifornia": "telemundo52",
    "unimaswxtvdt": "univision41",
    "wxtv": "univision41",
    "univisionkmexdt": "univision34",
    "univisionwltvdt": "univision23",
    "univisionwgbodt": "univision66",
    "unimaskuvndt": "univision23",
    "unimaskftrdt": "unimas46",
    "telemundonoticiastx": "telemundotexas",
    "telemundonoticiastexas": "telemundotexas",
}

CAMBIOS_NOMBRE = [
    (r"^canal(?=[a-z])", ""),
    (r"canal(\d+)$", r"\1"),
    (r"(?:television|teve|tv|rd|fm)$", ""),
]

# --- Categorias en espanol ---
CATEGORIAS = {
    "documentary": "Documentales", "science": "Documentales",
    "travel": "Documentales", "outdoor": "Documentales", "documentales": "Documentales",
    "kids": "Infantiles", "animation": "Infantiles", "infantil": "Infantiles",
    "sports": "Deportes", "deportes": "Deportes",
    "news": "Noticias", "weather": "Noticias", "business": "Noticias",
    "noticias": "Noticias", "informativos": "Noticias",
    "movies": "Películas", "classic": "Películas", "películas": "Películas",
    "cine": "Películas",
    "series": "Series", "crimen y misterio": "Series",
    "music": "Música", "música": "Música",
    "religious": "Religiosos",
    "culture": "Cultura y educación", "education": "Cultura y educación",
    "cultural": "Cultura y educación",
    "lifestyle": "Estilo de vida", "cooking": "Estilo de vida",
    "cocina": "Estilo de vida", "estilo de vida": "Estilo de vida",
    "auto": "Estilo de vida", "shop": "Estilo de vida",
    "entertainment": "Entretenimiento", "comedy": "Entretenimiento",
    "reality": "Entretenimiento", "entretenimiento": "Entretenimiento",
    "family": "Entretenimiento", "relax": "Entretenimiento",
    "legislative": "Institucionales",
    "general": "Generales", "public": "Generales", "undefined": "Generales",
}

GENERALES = "Generales"

PRIORIDAD = [
    "Infantiles", "Documentales", "Deportes", "Religiosos", "Noticias",
    "Películas", "Series", "Música", "Cultura y educación", "Estilo de vida",
    "Entretenimiento", "Institucionales", GENERALES,
]

ORDEN_GRUPOS = [
    "Noticias", "Deportes", "Películas", "Series", "Documentales", "Infantiles",
    "Entretenimiento", "Música", "Cultura y educación", "Estilo de vida",
    "Religiosos", "Institucionales",
]

PALABRAS = [(g, re.compile(rx, re.I)) for g, rx in [
    ("Infantiles", r"\bkids?\b|niñ[oa]s|infantil|cartoon|\btoons?\b|dibujos"
                   r"|\bbaby\b|\bclan\b|disney|\bnick|anime|boing|pocoy"),
    ("Documentales", r"discovery|nat ?geo|national geographic|\bhistory\b"
                     r"|\bhistoria\b|documental|\bdocu|animal planet|naturaleza"
                     r"|\bnature\b|\bwild\b|\bviajes?\b|\btravel\b|ciencia"
                     r"|\bscience\b|odisea|curiosity"),
    ("Deportes", r"\bsports?\b|\bdeportes?\b|f[uú]tbol|\bgol\b|\bespn|\btudn"
                 r"|\btyc\b|\bdazn\b|\bgolf\b|\btenis\b|\bnba\b|\bnfl\b|\bmlb\b"
                 r"|\bufc\b|boxeo|\bracing\b|\bbein\b|real madrid|betis|sevilla fc"),
    ("Religiosos", r"iglesia|church|cristian|\bcristo\b|\bjes[uú]s\b|cat[oó]lic"
                   r"|evang|\bdios\b|gospel|\bewtn\b|\benlace\b"
                   r"|mar[ií]a ?visi[oó]n|\besne\b|adventist|\bhope\b|3abn"
                   r"|biblia|bible|ministerio"),
    ("Noticias", r"\bnews\b|noticia|\b24 ?h\b|24 horas|\bcnn\b|telediario"
                 r"|informativ|euronews|\bdw\b|france 24|\brt\b|telesur|ntn24"),
    ("Películas", r"\bcine\b|cinema|\bmovies?\b|pel[ií]culas|\bfilms?\b|\btcm\b"),
    ("Música", r"\bmusic|m[uú]sica|karaoke|reggaet|\bsalsa\b|bachata|hit tv"),
]]

PAISES = {
    "do": "República Dominicana", "ar": "Argentina", "bo": "Bolivia",
    "cl": "Chile", "co": "Colombia", "cr": "Costa Rica", "cu": "Cuba",
    "ec": "Ecuador", "es": "España", "gt": "Guatemala", "hn": "Honduras",
    "mx": "México", "ni": "Nicaragua", "pa": "Panamá", "pe": "Perú",
    "pr": "Puerto Rico", "py": "Paraguay", "sv": "El Salvador",
    "us": "Estados Unidos", "uy": "Uruguay", "ve": "Venezuela",
}
MIN_POR_PAIS = 10
OTROS_PAISES = "Otros países"

ON_CI = os.environ.get("GITHUB_ACTIONS") == "true"


def log(msg):
    print(msg, flush=True)


def warn(msg):
    print(("::warning::" if ON_CI else "AVISO: ") + msg, flush=True)


def error(msg):
    print(("::error::" if ON_CI else "ERROR: ") + msg, flush=True)


def summary(lines):
    path = os.environ.get("GITHUB_STEP_SUMMARY")
    if not path:
        return
    try:
        with open(path, "a", encoding="utf-8") as f:
            f.write("\n".join(lines) + "\n")
    except OSError as e:
        warn("no se pudo escribir el summary: %s" % e)


def leer(resp, tope=None, plazo=None):
    """Lee la respuesta con tope de bytes y tiempo total (evita cuelgues en Icecast)."""
    if tope is None and plazo is None:
        return resp.read()
    fin = time.monotonic() + plazo if plazo else None
    partes, total = [], 0
    while tope is None or total < tope:
        if fin and time.monotonic() >= fin:
            break
        trozo = resp.read1(64 * 1024 if tope is None else min(64 * 1024, tope - total))
        if not trozo:
            break
        partes.append(trozo)
        total += len(trozo)
    return b"".join(partes)


def peticion(url):
    """
    Request con User-Agent de navegador. Al Worker (que solo atiende IPs de RD) le
    agrega la firma que deja pasar la revision de GitHub; no se reenvia en redirecciones.
    """
    req = urllib.request.Request(url, headers={"User-Agent": BROWSER_UA})
    if PROXY_KEY and PROXY_BASE.startswith("https://") and url.startswith(PROXY_BASE + "/"):
        firma = hmac.new(PROXY_KEY.encode("utf-8"), b"revision-github", hashlib.sha256)
        req.add_unredirected_header("X-Revision", b64url(firma.digest()[:HDR_SIG_BYTES]))
    return req


def http_pedir(url, timeout=30, retries=3, tope=None, plazo=None):
    """GET con User-Agent de navegador y reintentos con backoff."""
    last = None
    for intento in range(retries):
        if intento:
            time.sleep(1.5 * intento)
        try:
            req = peticion(url)
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                cuerpo = leer(resp, tope, plazo)
                return cuerpo, resp.geturl(), resp.headers.get("Content-Type", "")
        except urllib.error.HTTPError as e:
            last = "HTTP %s" % e.code
            if e.code in (401, 403, 404, 410):
                break
        except Exception as e:  # noqa: BLE001
            last = str(e)
    raise RuntimeError(last or "fallo desconocido")


def http_get(url, timeout=30, retries=3, con_url=False):
    cuerpo, final, _ = http_pedir(url, timeout, retries)
    return (cuerpo, final) if con_url else cuerpo


# ----------------------------------------------------------------------
# Normalizacion y nombres de canales
# ----------------------------------------------------------------------


def clave_nombre(nombre):
    """'Antena 7 HD', 'antena-7', 'Antena7' -> 'antena7'."""
    nombre = unicodedata.normalize("NFKD", nombre or "").encode("ascii", "ignore")
    clave = re.sub(r"[^a-z0-9]", "", nombre.decode("ascii").lower())
    return re.sub(r"(?<=.)(?:fhd|uhd|hd|sd)$", "", clave)


def bonito(nombre):
    """
    Nombre limpio para mostrar: usa NOMBRES si existe; si no, limpia prefijos
    numericos y emojis, y separa automaticamente sufijos pegados ('Aleluyatv' -> 'Aleluya TV').
    """
    nombre = (nombre or "").strip()
    cn = clave_nombre(nombre)
    if cn in NOMBRES:
        return NOMBRES[cn]
    nombre = re.sub(r"^\d+\s*\|\s*", "", nombre)
    nombre = "".join(ch for ch in nombre
                     if unicodedata.category(ch)[0] in "LNPZ" or ch in "+&-./").strip()
    if not nombre:
        return "Canal"
    # Si viene todo pegado tipo "Aleluyatv" o "Makaoradio", separa TV / Radio.
    if " " not in nombre:
        m = re.match(r"^([A-Za-záéíóúñÁÉÍÓÚÑ]{3,})(tv|radio)$", nombre, re.I)
        if m:
            suf = "TV" if m.group(2).lower() == "tv" else "Radio"
            base = m.group(1)
            return base[:1].upper() + base[1:] + " " + suf
    return nombre[:1].upper() + nombre[1:]


def clave_canal(nombre):
    """Clave normalizada para detectar duplicados entre fuentes distintas."""
    nombre = re.sub(r"\([^)]*\)|\[[^\]]*\]|^\d+\s*\|", "", nombre or "")
    clave = clave_nombre(nombre)
    for rx, por in CAMBIOS_NOMBRE:
        corto = re.sub(rx, por, clave)
        if len(corto) >= 3:
            clave = corto
    return ALIAS.get(clave, clave)


def clave_enlace(url):
    """
    Clave canonica de URL. Normaliza hls.tvabierta.net/hls/<id>.m3u8 y
    <worker>/tva/<id>.m3u8 a la misma clave para que no se escapen duplicados
    como Coral / Coral 39 independientemente del orden en que se aplique el puente.
    """
    limpia = (url or "").split("|", 1)[0].strip()
    m_tva = TVA_HLS_RX.match(limpia)
    if m_tva:
        return "tvabierta.net/hls/%s.m3u8" % m_tva.group(1).lower()
    m_dm = TVA_DM_RX.match(limpia)
    if m_dm:
        return "tvabierta.net/dm/%s.m3u8" % m_dm.group(1)
    partes = urllib.parse.urlsplit(limpia)
    m_ts = WORKER_TS_RX.search(partes.path or "")
    if m_ts:
        return "tvabierta.net/dm/%s.m3u8" % m_ts.group(1)
    m_wtva = WORKER_TVA_RX.search(partes.path or "")
    if m_wtva:
        return "tvabierta.net/hls/%s.m3u8" % m_wtva.group(1).lower()
    m_uni = UNIVISION_CDN_RX.match(limpia)
    if m_uni:
        return "univisionnow.com/%s" % m_uni.group(1).lower()
    m_wuni = WORKER_UNI_RX.search(partes.path or "")
    if m_wuni:
        return "univisionnow.com/%s" % m_wuni.group(1).lower()
    clave = ((partes.hostname or "") + partes.path).lower()
    return clave + ("?" + partes.query if partes.query else "")


def numero_canal(c):
    for campo in ("logo", "stream"):
        m = re.search(r"/(\d{3})\.(?:png|jpe?g|m3u8)$", c.get(campo) or "")
        if m:
            return int(m.group(1))
    return None


def ordenar(canales):
    return sorted(canales, key=lambda c: (c.get("number") is None,
                                          c.get("number") or 0,
                                          c["name"].lower()))


def es_radio_rd(nombre, stream):
    """Detecta si una entrada de RD es emisora de solo audio (ej. Cdnradio, Makaoradio)."""
    cn = clave_nombre(nombre)
    if cn in CLAVES_RADIO_RD:
        return True
    if cn.endswith("radio") and "tv" not in cn:
        return True
    partes = urllib.parse.urlsplit(stream or "")
    ruta = (partes.path or "").lower()
    if not ruta.endswith((".m3u8", ".m3u")) and "radio" in (partes.hostname or "").lower():
        return True
    return False


def reparar_stream_rd(stream):
    """Corrige errores conocidos de tipeo en streams de la API (ej. '/.m3u8' -> '/playlist.m3u8')."""
    if stream.endswith("/.m3u8"):
        return stream[:-6] + "/playlist.m3u8", [stream[:-6] + "/index.m3u8", stream]
    return stream, []


def resolver_desde_pagina(canal):
    """Relee el stream desde la web oficial del canal si tiene 'stream_page'."""
    try:
        html = http_get(canal["stream_page"], timeout=20, retries=2).decode("utf-8", "replace")
    except RuntimeError as e:
        warn("%s: no se pudo leer %s (%s); se usa el enlace fijo"
             % (canal["name"], canal["stream_page"], e))
        return
    m = canal.get("stream_rx", STREAM_URL_RX).search(html)
    if not m:
        warn("%s: la pagina no trae el enlace; se usa el fijo" % canal["name"])
        return
    url = m.group(1).replace("\\/", "/").replace("&amp;", "&")
    if canal.get("solo_ruta"):
        distinto = url.split("?", 1)[0] != canal["url"].split("?", 1)[0]
    else:
        distinto = url != canal["url"]
    if distinto:
        warn("%s: la pagina da otro enlace (%s); se usa ese" % (canal["name"], url))
        canal["alternatives"] = [canal["url"]] + canal.get("alternatives", [])
        canal["url"] = url


def leer_tvabierta():
    try:
        return json.loads(http_get(TVABIERTA_API, timeout=30).decode("utf-8", "replace"))
    except (RuntimeError, ValueError) as e:
        warn("no se pudo leer la API de tvabierta (%s); van los canales propios "
             "y los enlaces de respaldo" % e)
        return None


def cargar_canales(data, proxy=""):
    """
    Devuelve (canales_tv_rd, radios_rd) de la categoria RD de tvabierta mas los
    canales propios y respaldos.
    """
    propios = {clave_nombre(c["api_name"]) for c in CHANNELS if c.get("api_name")}
    enlaces_propios = {clave_enlace(u) for c in CHANNELS
                       for u in [c["url"]] + c.get("alternatives", [])
                       + c.get("enlaces_api", [])}
    respaldos = {clave_nombre(c["api_name"]): c for c in RESPALDOS}
    canales = [dict(c) for c in CHANNELS]
    por_clave = {clave_nombre(c["api_name"]): c for c in canales if c.get("api_name")}
    radios = []

    for c in canales:
        if c.get("stream_page"):
            resolver_desde_pagina(c)

    if data is None:
        return ordenar(aplicar_tva_bridge(
            canales + [dict(c) for c in RESPALDOS], proxy)), radios

    importados = 0
    vistos = set()
    for c in data.get("channels", []):
        if c.get("category") != TVABIERTA_CATEGORY or not c.get("enabled", True):
            continue
        nombre = (c.get("name") or "").strip()
        stream = (c.get("stream") or "").strip()
        if not nombre or not stream:
            continue
        clave = clave_nombre(nombre)
        if clave in propios or clave_enlace(stream) in enlaces_propios:
            # Si tvabierta vuelve a publicar un canal que hoy depende del TV, --check
            # lo prueba y, si da video, se usa ese enlace en vez del puente.
            propio = por_clave.get(clave)
            puente = tva_bridge_url(stream, proxy)
            if propio and puente and propio.get("sin_alternativas") and not propio.get("ya_en_tva"):
                propio["candidato"] = puente
            continue
        if clave in NO_DOMINICANOS:
            continue

        stream_limpio, alts_reparadas = reparar_stream_rd(stream)
        canal = {
            "name": bonito(nombre),
            "api_name": nombre,
            "number": numero_canal(c),
            "url": stream_limpio,
            "logo": c.get("logo") or "",
            "tvg_id": (c.get("tvg_id") or "").strip(),
        }
        if alts_reparadas:
            canal["alternatives"] = alts_reparadas

        if clave in respaldos:
            ref = respaldos[clave]
            canal["name"] = ref["name"]
            canal["number"] = ref.get("number") or canal["number"]
            canal["logo"] = canal["logo"] or ref.get("logo", "")
            canal["tvg_id"] = canal["tvg_id"] or ref.get("tvg_id", "")
            if ref.get("url") and clave_enlace(ref["url"]) != clave_enlace(canal["url"]):
                canal["alternatives"] = canal.get("alternatives", []) + [ref["url"]]
            vistos.add(clave)

        if es_radio_rd(nombre, stream_limpio):
            radios.append(canal)
        else:
            canales.append(canal)
        importados += 1

    log("API tvabierta: %d entradas importadas de %s (%d TV, %d radios)"
        % (importados, TVABIERTA_CATEGORY, len(canales) - len(CHANNELS), len(radios)))

    for clave, ref in respaldos.items():
        if clave not in vistos:
            warn("%s no vino activo en la API; se usa el respaldo %s"
                 % (ref["name"], ref["url"]))
            canales.append(dict(ref))

    return (
        ordenar(aplicar_tva_bridge(canales, proxy)),
        ordenar(aplicar_tva_bridge(radios, proxy)),
    )


def bloque(nombre, url, grupo, logo="", tvg_id="", pais=""):
    attrs = []
    if tvg_id:
        attrs.append('tvg-id="%s"' % tvg_id)
    if logo:
        attrs.append('tvg-logo="%s"' % logo)
    if pais:
        attrs.append('tvg-country="%s"' % pais.upper())
    attrs.append('group-title="%s"' % grupo)
    return ["#EXTINF:-1 %s,%s" % (" ".join(attrs), nombre), url]


def build_block(channel, group=GROUP):
    """Bloque M3U de RD conservando tvg-id y tvg-country='DO' para EPG."""
    return bloque(
        channel["name"],
        channel["url"],
        group,
        channel.get("logo", ""),
        channel.get("tvg_id", ""),
        "do",
    )


def cargar_extra():
    canales = [dict(c) for c in CANALES_EXTRA]
    for c in canales:
        if c.get("stream_page"):
            resolver_desde_pagina(c)
    return canales


def bloque_extra(channel):
    return bloque(channel["name"], channel["url"], channel["category"],
                  channel.get("logo", ""), channel.get("tvg_id", ""),
                  channel.get("country", ""))


# ----------------------------------------------------------------------
# Parseo de listas M3U y fuentes adicionales
# ----------------------------------------------------------------------


def parse_blocks(text):
    header, blocks, current, started = [], [], [], False
    for line in text.splitlines():
        if line.startswith("#EXTINF"):
            if current:
                blocks.append(current)
            current = [line]
            started = True
        elif not started:
            header.append(line)
        else:
            current.append(line)
    if current:
        blocks.append(current)
    return header, blocks


def normalize_id(tvg_id):
    if not tvg_id:
        return None
    return tvg_id.split("@", 1)[0].strip().lower()


def block_tvg_id(block):
    extinf = block[0]
    marker = 'tvg-id="'
    i = extinf.find(marker)
    if i == -1:
        return None
    i += len(marker)
    j = extinf.find('"', i)
    if j == -1:
        return None
    return normalize_id(extinf[i:j])


def block_url(block):
    return next((l.strip() for l in block[1:] if l.strip() and not l.startswith("#")), "")


def necesita_cabeceras(block):
    return bool(re.search(r'\shttp-(?:referrer|user-agent)="[^"]+"', block[0])
                or any(l.upper().startswith("#EXTVLCOPT:HTTP-") for l in block[1:])
                or "|" in block_url(block))


def con_nombre(extinf, nombre):
    m = re.match(r'^(#EXTINF:[^\s,]*(?:\s+[\w-]+="[^"]*")*\s*,)', extinf)
    return (m.group(1) if m else extinf.rsplit(",", 1)[0] + ",") + nombre


def cargar_iptvorg_paises():
    """Descarga do.m3u y pr.m3u de iptv-org para rescatar canales sin etiqueta spa."""
    bloques = []
    for cc, url in IPTVORG_EXTRA_COUNTRIES:
        try:
            txt = http_get(url, timeout=45).decode("utf-8", "replace")
            for b in parse_blocks(txt)[1]:
                if 'tvg-country="' not in b[0]:
                    b = [b[0].replace("#EXTINF:-1 ", '#EXTINF:-1 tvg-country="%s" ' % cc.upper(), 1)] + b[1:]
                bloques.append(b)
        except RuntimeError as e:
            warn("no se pudo descargar iptv-org %s (%s)" % (cc, e))
    return bloques


def limpiar_url_tdt(url):
    """Descarta enlaces no-HLS de TDTChannels y limpia macros SSAI con corchetes."""
    if not url or not url.startswith(("http://", "https://")):
        return ""
    host = (urllib.parse.urlsplit(url).hostname or "").lower()
    if any(h in host for h in ("youtube.com", "youtu.be", "twitch.tv", "dailymotion.com")):
        return ""
    if "[" in url and "]" in url:
        url = re.sub(r"\[(?:LMT|DNT|DNS)\]", "0", url)
        url = re.sub(r"\[[A-Z0-9_]+\]", "", url)
    return url


def cargar_tdtchannels():
    """
    Importa canales oficiales en abierto de TDTChannels (Espana e Internacional).
    Devuelve lista de tuplas (bloque_principal, [urls_alternativas]).
    """
    try:
        raw = http_get(TDTCHANNELS_JSON, timeout=60).decode("utf-8", "replace")
        data = json.loads(raw)
    except (RuntimeError, ValueError) as e:
        warn("no se pudo descargar TDTChannels (%s); se sigue sin ella" % e)
        return []

    ambit_to_cat = {
        "informativos": "News", "deportivos": "Sports", "infantiles": "Kids",
        "musicales": "Music", "documentales": "Documentary", "cine": "Movies",
        "eventuales": "Sports",
    }
    salida = []
    for country in data.get("countries", []):
        cname = (country.get("name") or "").lower()
        es_espana = "spain" in cname or "espa" in cname
        for ambit in country.get("ambits", []):
            aname = (ambit.get("name") or "").strip().lower()
            cat = ambit_to_cat.get(aname, "General")
            for ch in ambit.get("channels", []):
                opts = [
                    limpiar_url_tdt(o.get("url", "").strip())
                    for o in ch.get("options", [])
                    if (o.get("format") or "").lower() == "m3u8"
                ]
                opts = [u for u in opts if u]
                if not opts:
                    continue
                # Prioriza enlaces sin macros '[' (ej. rtvelivestream directo antes que ottera con [IP]).
                opts.sort(key=lambda u: ("[" in u, u.startswith("http://")))
                nombre = (ch.get("name") or "").strip()
                if not nombre:
                    continue
                cc = "es" if es_espana else ""
                epg_id = (ch.get("epg_id") or "").strip()
                logo = (ch.get("logo") or "").strip()
                b = bloque(nombre, opts[0], cat, logo, epg_id, cc)
                salida.append((b, opts[1:]))
    return salida


def cargar_freetv():
    try:
        text = http_get(FREETV_URL, timeout=60).decode("utf-8", "replace")
    except RuntimeError as e:
        warn("no se pudo descargar Free-TV (%s); se sigue sin ella" % e)
        return []
    salida = []
    mapa_pais = {
        "Argentina": "ar", "Chile": "cl", "Colombia": "co", "Costa Rica": "cr",
        "Dominican Republic": "do", "Mexico": "mx", "Paraguay": "py",
        "Peru": "pe", "Spain": "es", "Uruguay": "uy", "Venezuela": "ve",
    }
    for block in parse_blocks(text)[1]:
        grupo = extinf_attr(block[0], "group-title")
        if grupo not in FREETV_GRUPOS:
            continue
        nombre = extinf_nombre(block[0])
        host = urllib.parse.urlsplit(block_url(block)).hostname or ""
        if "Ⓨ" in nombre or re.search(r"(^|\.)(youtube\.com|youtu\.be)$", host):
            continue
        nombre = nombre.replace("Ⓢ", "").replace("Ⓖ", " [Geo-blocked]")
        nombre = re.sub(r"\s+", " ", nombre).strip()
        extinf = con_grupo(con_nombre(block[0], nombre),
                           "News" if grupo.startswith("News") else "General")
        cc = mapa_pais.get(grupo, "")
        if cc and 'tvg-country="' not in extinf:
            extinf = extinf.replace("#EXTINF:-1 ", '#EXTINF:-1 tvg-country="%s" ' % cc.upper(), 1)
        salida.append([extinf] + block[1:])
    return salida


def tvabierta_extra(data):
    if data is None:
        return []
    salida, vistos = [], set()
    for c in data.get("channels", []):
        nombre = (c.get("name") or "").strip()
        stream = (c.get("stream") or "").strip()
        if not nombre or not stream or not c.get("enabled", True):
            continue
        if c.get("category") == TVABIERTA_CATEGORY:
            categoria = NO_DOMINICANOS.get(clave_nombre(nombre))
            if not categoria:
                continue
            cc = ""
        elif c.get("category") in TVABIERTA_EXTRA:
            categoria, cc = TVABIERTA_EXTRA[c["category"]]
        else:
            continue
        nombre = bonito(nombre)
        if clave_canal(nombre) in vistos or clave_enlace(stream) in vistos:
            continue
        vistos.update((clave_canal(nombre), clave_enlace(stream)))
        salida.append(bloque(nombre, stream, categoria, c.get("logo") or "",
                             (c.get("tvg_id") or "").strip(), cc))
    return salida


def leer_mjh(url):
    try:
        return json.loads(gzip.decompress(http_get(url, timeout=60)).decode("utf-8"))
    except (RuntimeError, ValueError, OSError) as e:
        warn("no se pudo leer %s (%s); se sigue sin esos canales" % (url, e))
        return None


def cargar_pluto(proxy):
    """
    Devuelve (pluto_latam_us, pluto_es):
      - pluto_latam_us: mx + ar + cl + canales en espanol de us (/pluto/<reg>/<id>.m3u8)
      - pluto_es: canales exclusivos de Espana que no estan ya en LATAM (/pluto/es/<id>.m3u8)
    """
    if not proxy:
        warn("sin proxy no hay Pluto TV: sus canales necesitan el Worker")
        return [], []
    data = leer_mjh(PLUTO_CHANNELS)
    if not data:
        return [], []

    regiones = data.get("regions", {})
    latam = {}
    canada = set(regiones.get("ca", {}).get("channels", {}))
    for i, region in enumerate(PLUTO_REGIONES_LATAM):
        ids = set(regiones.get(region, {}).get("channels", {}))
        if ids and len(ids & canada) > len(ids) / 2:
            # La fuente rellena "cl" con la parrilla de Canada (en ingles).
            warn("Pluto %s trae la parrilla de Canada; se omite" % region)
            continue
        for cid, c in regiones.get(region, {}).get("channels", {}).items():
            if re.match(r"^[0-9a-f]{24}$", cid) and cid not in latam:
                latam[cid] = (i, c.get("chno") or 9999, region, c)

    # Canales en espanol de la parrilla US que no esten ya en LATAM.
    for cid, c in regiones.get("us", {}).get("channels", {}).items():
        grp = (c.get("group") or "").lower()
        if re.match(r"^[0-9a-f]{24}$", cid) and cid not in latam:
            if any(w in grp for w in ("espanol", "español", "latino", "spanish")):
                latam[cid] = (len(PLUTO_REGIONES_LATAM), c.get("chno") or 9999, "us", c)

    orden_latam = sorted(latam.items(), key=lambda kv: kv[1][:2])
    bloques_latam = [
        bloque(c["name"], "%s/pluto/%s/%s.m3u8" % (proxy, reg, cid),
               PLUTO_GROUP, c.get("logo") or "", cid)
        for cid, (_, _, reg, c) in orden_latam
    ]

    # Canales exclusivos de Pluto TV Espana (sin repetir IDs ni nombres de LATAM).
    nombres_latam = {clave_canal(c["name"]) for _, (_, _, _, c) in orden_latam}
    es_unicos = []
    es_chs = regiones.get("es", {}).get("channels", {})
    for cid, c in sorted(es_chs.items(), key=lambda kv: kv[1].get("chno") or 9999):
        if not re.match(r"^[0-9a-f]{24}$", cid):
            continue
        if cid in latam or clave_canal(c.get("name", "")) in nombres_latam:
            continue
        es_unicos.append(
            bloque(c["name"], "%s/pluto/es/%s.m3u8" % (proxy, cid),
                   PLUTO_ES_GROUP, c.get("logo") or "", cid, "es")
        )

    return bloques_latam, es_unicos


def cargar_samsung():
    """
    Grupo Samsung TV Plus:
      1. Primero los canales del grupo 'Latino' de EE.UU. (mejor CDN desde RD/Caribe,
         incluye WAPA+, ViX Deportes 24/7, beIN Sports XTRA n, Noticias Telemundo, AMC...).
      2. Despues los de Espana que no esten repetidos por nombre ni lleven DRM.
    """
    data = leer_mjh(SAMSUNG_CHANNELS)
    if not data:
        return []
    slug = data.get("slug") or "stvp-{id}"
    regiones = data.get("regions", {})

    salida = []
    vistos_nombres = set()

    # 1. US Latino (sin DRM)
    us_chs = regiones.get("us", {}).get("channels", {})
    for cid, c in sorted(us_chs.items(), key=lambda kv: kv[1].get("chno") or 9999):
        if c.get("license_url"):
            continue
        grp = (c.get("group") or "").lower()
        if "latino" not in grp and "espa" not in grp:
            continue
        cn = clave_canal(c.get("name", ""))
        vistos_nombres.add(cn)
        salida.append(
            bloque(c["name"], "https://jmp2.uk/" + slug.replace("{id}", cid),
                   SAMSUNG_GROUP, c.get("logo") or "", cid, "us")
        )

    # 2. Espana (sin DRM y sin repetir los que ya entraron por US Latino)
    es_chs = regiones.get("es", {}).get("channels", {})
    for cid, c in sorted(es_chs.items(), key=lambda kv: kv[1].get("chno") or 9999):
        if c.get("license_url"):
            continue
        cn = clave_canal(c.get("name", ""))
        if cn in vistos_nombres:
            continue
        vistos_nombres.add(cn)
        salida.append(
            bloque(c["name"], "https://jmp2.uk/" + slug.replace("{id}", cid),
                   SAMSUNG_GROUP, c.get("logo") or "", cid, "es")
        )

    return salida


def cargar_rakuten():
    """Canales FAST en espanol de Rakuten TV."""
    try:
        text = http_get(RAKUTEN_ES_URL, timeout=45).decode("utf-8", "replace")
    except RuntimeError as e:
        warn("no se pudo descargar Rakuten TV (%s); se sigue sin ella" % e)
        return []
    salida = []
    for b in parse_blocks(text)[1]:
        url = block_url(b)
        if not url.startswith(("http://", "https://")):
            continue
        ext = con_grupo(b[0], RAKUTEN_GROUP)
        salida.append([ext] + b[1:])
    return salida


def limpiar_macros_ssai(url):
    """Sustituye placeholders [PLATFORM]/[IFA] por tokens alfanumericos validos."""
    if "[" not in url:
        return url
    url = re.sub(r"\[(?:IS_LAT|LMT|DNT|DNS)\]", "0", url)
    return re.sub(r"\[([A-Za-z0-9_]+)\]", r"\1", url)


def cargar_xumo_hispanos():
    """Canales hispanos sin DRM verificados de Xumo Play (Caso Cerrado, America TeVe...)."""
    return cargar_verificados("Xumo", XUMO_URL, XUMO_VERIFICADOS)


def cargar_verificados(fuente, lista, verificados):
    """Importa de una lista de apsattv solo los canales verificados a mano."""
    try:
        text = http_get(lista, timeout=45).decode("utf-8", "replace")
    except RuntimeError as e:
        warn("no se pudo descargar %s (%s); se sigue sin ella" % (fuente, e))
        return []
    salida = []
    for b in parse_blocks(text)[1]:
        nombre_orig = extinf_nombre(b[0])
        if nombre_orig not in verificados:
            continue
        url = limpiar_macros_ssai(block_url(b))
        if not url.startswith(("http://", "https://")):
            continue
        nombre_limpio, cat = verificados[nombre_orig]
        logo = extinf_attr(b[0], "tvg-logo")
        salida.append(bloque(nombre_limpio, url, cat, logo, "", "us"))
    return salida


def cargar_lg_hispanos():
    """Importa los canales hispanos verificados de LG Channels (MX/ES/US) sin duplicar regiones."""
    try:
        text = http_get(LG_URL, timeout=45).decode("utf-8", "replace")
    except RuntimeError as e:
        warn("no se pudo descargar LG Channels (%s); se sigue sin ella" % e)
        return []
    hispanic_tag = re.compile(r"\((MX|ES|AR|CO|CL|PE|US)\)(?:\s*Geo)?$", re.I)
    pref_cc = {"MX": 1, "US": 2, "CO": 3, "AR": 4, "CL": 5, "PE": 6, "ES": 7}
    candidatos = {}
    for b in parse_blocks(text)[1]:
        raw_name = extinf_nombre(b[0])
        m_cc = hispanic_tag.search(raw_name)
        if not m_cc:
            continue
        cc = m_cc.group(1).upper()
        clean = re.sub(r"\s*\([A-Z]{2}\)(?:\s*Geo)?$", "", raw_name, flags=re.I)
        clean = re.sub(r"\?\s*to\s*id", "", clean, flags=re.I).strip()
        ck = clave_canal(clean)
        if ck not in LG_VERIFICADOS:
            continue
        url = block_url(b)
        if not url.startswith(("http://", "https://")):
            continue
        logo = extinf_attr(b[0], "tvg-logo")
        prio = (1 if "geo" in raw_name.lower() else 0, pref_cc.get(cc, 9))
        if ck not in candidatos or prio < candidatos[ck][0]:
            candidatos[ck] = (prio, cc.lower(), logo, url)

    salida = []
    for ck, (nombre_limpio, cat) in LG_VERIFICADOS.items():
        if ck in candidatos:
            _, cc, logo, url = candidatos[ck]
            salida.append(bloque(nombre_limpio, url, cat, logo, "", cc))
    return salida


# ----------------------------------------------------------------------
# Control de duplicados
# ----------------------------------------------------------------------


class Duplicados:
    def __init__(self, dominicanos):
        self.dom_clave, self.dom_enlace = {}, {}
        for ch in dominicanos:
            for n in (ch["name"], ch.get("api_name")):
                if n:
                    self.dom_clave.setdefault(clave_canal(n), ch)
            for u in [ch["url"]] + ch.get("alternatives", []) + ch.get("enlaces_api", []):
                self.dom_enlace.setdefault(clave_enlace(u), ch)
        self.ids, self.enlaces, self.nombres, self.nombres_pais = set(), set(), set(), set()
        self._nuevos = []

    def dominicano(self, block):
        enlace = clave_enlace(block_url(block))
        if enlace in self.dom_enlace:
            return self.dom_enlace[enlace]
        if pais(block[0]) == "do":
            return self.dom_clave.get(clave_canal(extinf_nombre(block[0])))
        return None

    def repetido(self, block):
        tid = block_tvg_id(block)
        enlace = clave_enlace(block_url(block))
        clave = clave_canal(extinf_nombre(block[0]))
        cc = pais(block[0])
        if (tid and tid in self.ids) or enlace in self.enlaces or (clave and (
                (cc and ((clave, cc) in self.nombres_pais or (clave, "") in self.nombres_pais))
                or (not cc and clave in self.nombres))):
            return True
        self._nuevos.append((tid, enlace, clave, cc))
        return False

    def fin_de_fuente(self):
        for tid, enlace, clave, cc in self._nuevos:
            if tid:
                self.ids.add(tid)
            self.enlaces.add(enlace)
            if clave:
                self.nombres.add(clave)
                self.nombres_pais.add((clave, cc))
        self._nuevos = []


# ----------------------------------------------------------------------
# Categorias y agrupacion
# ----------------------------------------------------------------------


def extinf_nombre(extinf):
    m = re.match(r'^#EXTINF:[^\s,]*(?:\s+[\w-]+="[^"]*")*\s*,(.*)$', extinf)
    return (m.group(1) if m else extinf.rsplit(",", 1)[-1]).strip()


def clasificar(extinf):
    candidatos = {CATEGORIAS.get(c.strip().lower(), GENERALES)
                  for c in extinf_attr(extinf, "group-title").split(";")}
    nombre = extinf_nombre(extinf)
    candidatos.update(g for g, rx in PALABRAS if rx.search(nombre))
    return min(candidatos, key=PRIORIDAD.index)


def pais(extinf):
    m = re.search(r"\.([a-z]{2})$", normalize_id(extinf_attr(extinf, "tvg-id")) or "")
    if m:
        return m.group(1)
    cc = extinf_attr(extinf, "tvg-country").lower()
    return cc if re.match(r"^[a-z]{2}$", cc) else ""


def con_grupo(extinf, grupo):
    if 'group-title="' in extinf:
        return re.sub(r'group-title="[^"]*"', lambda _: 'group-title="%s"' % grupo,
                      extinf, count=1)
    return re.sub(r"^(#EXTINF:\S*)", lambda m: '%s group-title="%s"' % (m.group(1), grupo),
                  extinf, count=1)


PROPIOS_PRIMERO = set()  # clave_enlace de CANALES_EXTRA, van primero en su grupo


def agrupar(blocks):
    """
    Agrupa los bloques internacionales en espanol. Los canales .do que no estaban
    en DOMINICANOS se separan a GROUP_RD_REGIONAL para colocarlos justo detras
    de DOMINICANOS en vez de esconderlos a mitad de lista.
    """
    rd_regionales = []
    clasificados = []
    por_pais = {}

    for block in blocks:
        cc_orig = pais(block[0])
        if cc_orig == "do":
            rd_regionales.append([con_grupo(block[0], GROUP_RD_REGIONAL)] + block[1:])
            continue
        grupo = clasificar(block[0])
        cc = cc_orig if grupo == GENERALES else ""
        if grupo == GENERALES:
            por_pais[cc] = por_pais.get(cc, 0) + 1
        clasificados.append((grupo, cc, block))

    rd_regionales.sort(key=lambda b: extinf_nombre(b[0]).lower())

    def nombre_pais(cc):
        if cc in PAISES and por_pais.get(cc, 0) >= MIN_POR_PAIS:
            return PAISES[cc]
        return OTROS_PAISES

    paises = sorted({nombre_pais(cc) for g, cc, _ in clasificados if g == GENERALES},
                    key=lambda p: (p == OTROS_PAISES, p == PAISES["es"], p))
    orden = ORDEN_GRUPOS + ["%s - %s" % (GENERALES, p) for p in paises]

    salida = {g: [] for g in orden}
    for grupo, cc, block in clasificados:
        if grupo == GENERALES:
            grupo = "%s - %s" % (GENERALES, nombre_pais(cc))
        salida.setdefault(grupo, []).append([con_grupo(block[0], grupo)] + block[1:])

    # Dentro de cada grupo: primero los canales propios, luego America y al final
    # Espana, cada parte por orden alfabetico.
    def orden_canal(b):
        propio = clave_enlace(block_url(b)) in PROPIOS_PRIMERO
        return (not propio, not propio and pais(b[0]) == "es",
                "" if propio else clave_nombre(extinf_nombre(b[0])))
    for lista in salida.values():
        lista.sort(key=orden_canal)

    bloques = [b for g in salida for b in salida[g]]
    conteo = {}
    if rd_regionales:
        conteo[GROUP_RD_REGIONAL] = len(rd_regionales)
    conteo.update({g: len(v) for g, v in salida.items() if v})
    return rd_regionales, bloques, conteo


# ----------------------------------------------------------------------
# Firma de cabeceras (/h/<token>/...)
# ----------------------------------------------------------------------


def b64url(data):
    return base64.urlsafe_b64encode(data).decode("ascii").rstrip("=")


def token_cabeceras(key, origen, referer, ua):
    campos = [origen, referer or ""] + ([ua] if ua else [])
    payload = b64url(json.dumps(campos, separators=(",", ":")).encode("utf-8"))
    firma = hmac.new(key.encode("utf-8"), payload.encode("ascii"), hashlib.sha256)
    return payload + "." + b64url(firma.digest()[:HDR_SIG_BYTES])


def extinf_attr(extinf, nombre):
    m = re.search(r'\s%s="([^"]*)"' % re.escape(nombre), extinf)
    return m.group(1).strip() if m else ""


def proxificar_bloque(block, proxy, key):
    extinf = block[0]
    referer = extinf_attr(extinf, "http-referrer")
    ua = extinf_attr(extinf, "http-user-agent")

    resto, enlace, despues = [], None, []
    for line in block[1:]:
        if enlace is not None:
            despues.append(line)
            continue
        m = re.match(r"^#EXTVLCOPT:http-(referrer|user-agent)=(.*)$", line, re.I)
        if m:
            if m.group(1).lower() == "referrer":
                referer = referer or m.group(2).strip()
            else:
                ua = ua or m.group(2).strip()
        elif line.strip() and not line.startswith("#"):
            enlace = line.strip()
        else:
            resto.append(line)

    if enlace is None:
        return block, False

    destino = enlace
    if "|" in enlace:
        destino, opciones = enlace.split("|", 1)
        for kv in opciones.split("&"):
            k, sep, v = kv.partition("=")
            if not sep:
                continue
            v = urllib.parse.unquote(v)
            if k.lower() in ("referer", "referrer"):
                referer = referer or v
            elif k.lower() == "user-agent":
                ua = ua or v

    partes = urllib.parse.urlsplit(destino)
    if (not referer and not ua) or partes.scheme.lower() not in ("http", "https") \
            or not partes.netloc:
        return block, False

    origen = "%s://%s" % (partes.scheme.lower(), partes.netloc)
    ruta = (partes.path or "/") + ("?" + partes.query if partes.query else "")
    limpio = re.sub(r'\s+http-(?:referrer|user-agent)="[^"]*"', "", extinf)
    nuevo = "%s/h/%s%s" % (proxy, token_cabeceras(key, origen, referer, ua), ruta)
    return [limpio] + resto + [nuevo] + despues, True


# ----------------------------------------------------------------------
# Verificacion HLS mejorada (--check)
# ----------------------------------------------------------------------

TOPE_PLAYLIST = 2 * 1024 * 1024
TOPE_SEGMENTO = 8 * 1024 * 1024
PLAZO_CHECK = 20
SLATE_RX = re.compile(r"(?:^|[/_-])(regionblock|offline|slate|black)(?:[._/-]|$)", re.I)


def parece_contenedor_media(data, cifrado=False):
    """Comprueba que el segmento descargado sea video/audio real y no HTML de error."""
    if cifrado:
        return len(data) >= 10000
    if len(data) < 10000:
        return False
    # MPEG-TS: byte de sincronia 0x47 cada 188 bytes.
    if data[0] == 0x47 and (len(data) < 189 or data[188] == 0x47):
        return True
    # fMP4 / CMAF (ftyp, styp, moof, sidx) o audio ID3 / ADTS (0xFF 0xF1/0xF9).
    if data[4:8] in (b"ftyp", b"styp", b"moof", b"sidx") or data[:3] == b"ID3":
        return True
    if data[0] == 0xFF and (data[1] & 0xF0) == 0xF0:
        return True
    # Si empieza por '<' es casi seguro una pagina HTML de error/bloqueo.
    if data.lstrip()[:1] == b"<":
        return False
    return True


def extraer_variante_master(master_text):
    """Si es un Master Playlist (#EXT-X-STREAM-INF), devuelve la primera variante."""
    lineas = [l.strip() for l in master_text.splitlines() if l.strip()]
    for i, l in enumerate(lineas):
        if l.startswith("#EXT-X-STREAM-INF"):
            for sig in lineas[i + 1:]:
                if not sig.startswith("#"):
                    return sig
    return None


def check_stream(channel):
    """Master playlist -> media playlist -> ultimo segmento real. Devuelve (ok, mensaje)."""
    try:
        crudo, base, tipo = http_pedir(channel["url"], timeout=15, retries=2,
                                       tope=TOPE_PLAYLIST, plazo=PLAZO_CHECK)
        master = crudo.decode("utf-8", "replace")
    except RuntimeError as e:
        return False, "playlist: %s" % e

    if "#EXTM3U" not in master:
        tipo = tipo.split(";")[0].strip().lower()
        if tipo.startswith(("audio/", "video/")) and "mpegurl" not in tipo:
            if len(crudo) < 10000:
                return False, "flujo directo %s pequeno (%d bytes)" % (tipo, len(crudo))
            return True, "flujo directo %s, %.1f KB" % (tipo, len(crudo) / 1024.0)
        return False, "la respuesta no es un M3U8"

    variante = extraer_variante_master(master)
    media = master
    if variante is not None:
        target_var = urllib.parse.urljoin(base, variante)
        try:
            crudo_m, base, _ = http_pedir(target_var, timeout=15, retries=2,
                                          tope=TOPE_PLAYLIST, plazo=PLAZO_CHECK)
            media = crudo_m.decode("utf-8", "replace")
        except RuntimeError as e:
            return False, "variante: %s" % e

    segs = [l.strip() for l in media.splitlines() if l.strip() and not l.startswith("#")]
    if not segs:
        return False, "sin segmentos (canal fuera del aire?)"

    ultimo = segs[-1]
    if SLATE_RX.search(ultimo):
        return False, "segmento de bloqueo/fuera del aire (%s)" % ultimo[:40]

    cifrado = "#EXT-X-KEY" in media and "METHOD=NONE" not in media
    target = urllib.parse.urljoin(base, ultimo)

    try:
        data, _, _ = http_pedir(target, timeout=25, retries=2,
                                tope=TOPE_SEGMENTO, plazo=PLAZO_CHECK)
    except RuntimeError as e:
        return False, "segmento: %s" % e

    if not parece_contenedor_media(data, cifrado=cifrado):
        return False, "segmento invalido o pequeno (%d bytes)" % len(data)

    return True, "%.1f KB de video" % (len(data) / 1024.0)


def enriquecer_y_alternativa(ch, block, proxy, key):
    """
    Rescata metadatos (tvg-id y logo) de un duplicado de otra fuente para el
    canal dominicano ch, y guarda su enlace como alternativa si aplica.
    """
    tid = extinf_attr(block[0], "tvg-id")
    if tid and not ch.get("tvg_id"):
        ch["tvg_id"] = tid.split("@", 1)[0]
    logo = extinf_attr(block[0], "tvg-logo")
    if logo and not ch.get("logo"):
        ch["logo"] = logo

    if ch.get("proxy_path") or ch.get("sin_alternativas"):
        return
    if necesita_cabeceras(block):
        if not key:
            return
        block, _ = proxificar_bloque(block, proxy, key)
    url = block_url(block)
    url = tva_bridge_url(url, proxy) or url
    actuales = [ch["url"]] + ch.get("alternatives", [])
    if url and clave_enlace(url) not in {clave_enlace(u) for u in actuales}:
        ch["alternatives"] = ch.get("alternatives", []) + [url]


def check_with_alternatives(channel):
    if channel.get("candidato"):
        ok, msg = check_stream({"name": channel["name"], "url": channel["candidato"]})
        if ok:
            warn("%s: tvabierta lo publica de nuevo; se usa %s"
                 % (channel["name"], channel["candidato"]))
            channel["url"] = channel["candidato"]
            return True, msg + " desde tvabierta"
    if channel.get("sin_alternativas"):
        # Enlace fijo: se publica siempre, asi que probarlo solo encenderia el TV.
        return True, "enlace fijo, no se prueba"
    ok, msg = check_stream(channel)
    if ok:
        return ok, msg
    if channel.get("ignorar_403") and "HTTP 403" in msg:
        return True, "sin verificar (%s: bloqueo a GitHub, se publica igual)" % msg
    for alt in channel.get("alternatives", []):
        ok_alt, msg_alt = check_stream({"name": channel["name"], "url": alt})
        if ok_alt:
            warn("%s: el enlace principal fallo (%s); se publica la alternativa %s"
                 % (channel["name"], msg, alt))
            channel["url"] = alt
            return True, "%s con la alternativa (principal: %s)" % (msg_alt, msg)
    return ok, msg


def run_checks(canales):
    log("Verificando %d enlaces..." % len(canales))
    with ThreadPoolExecutor(max_workers=12) as pool:
        resultados = list(pool.map(check_with_alternatives, canales))

    ok, filas = [], []
    for ch, (bien, msg) in zip(canales, resultados):
        log("  [%s] %-24s %s" % ("OK  " if bien else "FALLA", ch["name"][:24], msg))
        filas.append("| %s | %s | %s |" % ("OK" if bien else "FALLA", ch["name"], msg))
        if bien:
            ok.append(ch)

    fallos = len(canales) - len(ok)
    log("  -> %d OK, %d con fallos\n" % (len(ok), fallos))
    return ok, filas, fallos


# ----------------------------------------------------------------------
# Enlaces muertos (memoria entre ejecuciones)
# ----------------------------------------------------------------------
#
# estado_enlaces.json guarda:
#   caidos:       enlace -> revisiones seguidas sin existir (404/410, dominio
#                 inexistente o conexion rechazada). Con FALLOS_PARA_QUITAR se
#                 omite; se sigue revisando y vuelve solo cuando responde.
#   bloqueados_rd: enlaces que dan 403 desde RD (comprobado a mano dos veces).
#                 Solo se quitan de lista_limpia.m3u.
# Un 403, un 5xx o una espera agotada NO cuentan como caido: GitHub esta en
# EE.UU. y muchos canales solo se abren en su pais.

ESTADO_FILE = "estado_enlaces.json"
FALLOS_PARA_QUITAR = 2
REVISION_HILOS = 48
REVISION_PLAZO = 240


def clave_estado(url):
    return clave_enlace(url).split("?", 1)[0]


def leer_estado(ruta):
    try:
        with open(ruta, encoding="utf-8") as f:
            d = json.load(f)
        return dict(d.get("caidos") or {}), set(d.get("bloqueados_rd") or [])
    except (OSError, ValueError, AttributeError):
        return {}, set()


def sondear(url):
    """'ok', 'caido' (seguro que no existe) o 'duda'. Mira el playlist y su variante."""
    try:
        for _ in range(2):
            req = peticion(url)
            with urllib.request.urlopen(req, timeout=8) as r:
                texto = leer(r, 65536, 8).decode("utf-8", "replace")
                base = r.geturl()
            variante = extraer_variante_master(texto)
            if variante is None:
                return "ok"
            url = urllib.parse.urljoin(base, variante)
        return "ok"
    except urllib.error.HTTPError as e:
        return "caido" if e.code in (404, 410) else "duda"
    except urllib.error.URLError as e:
        r = e.reason
        no_existe = isinstance(r, socket.gaierror) and r.errno in (socket.EAI_NONAME, 11001)
        return "caido" if no_existe or isinstance(r, ConnectionRefusedError) else "duda"
    except Exception:  # noqa: BLE001
        return "duda"


def revisar_caidos(urls, caidos):
    """Actualiza el recuento de fallos seguidos. Devuelve el nuevo dict 'caidos'."""
    unicos = {clave_estado(u): u for u in urls}
    fin = time.monotonic() + REVISION_PLAZO

    def uno(par):
        return par[0], (sondear(par[1]) if time.monotonic() < fin else "duda")

    with ThreadPoolExecutor(max_workers=REVISION_HILOS) as pool:
        res = dict(pool.map(uno, unicos.items()))
    malos = [k for k, v in res.items() if v == "caido"]
    log("Revision de enlaces: %d revisados, %d no existen, %d sin confirmar"
        % (len(res), len(malos), sum(v == "duda" for v in res.values())))
    if len(malos) > len(res) * 0.25:
        warn("demasiados enlaces caidos a la vez: parece un fallo de red, no se toca el estado")
        return caidos
    nuevo = {}
    for k, v in res.items():
        if v == "caido":
            nuevo[k] = min(FALLOS_PARA_QUITAR, caidos.get(k, 0) + 1)
        elif v == "duda" and k in caidos:
            nuevo[k] = caidos[k]
    return nuevo


# ----------------------------------------------------------------------
# Escritura de listas y variantes
# ----------------------------------------------------------------------


def es_bloque_limpio(block):
    """Filtra bloques [Geo-blocked], [Not 24/7] y HTTP sin TLS para lista_limpia.m3u."""
    ext = block[0]
    if "[Geo-blocked]" in ext or "[Not 24/7]" in ext:
        return False
    url = block_url(block)
    if url.startswith("http://"):
        return False
    return True


def escribir_m3u(ruta, bloques_lineas, epg_urls=None, proxy=""):
    cabecera = '#EXTM3U x-tvg-url="%s"' % ",".join(epg_urls) if epg_urls else "#EXTM3U"
    lineas = [cabecera] + bloques_lineas
    if proxy:
        lineas = [tva_bridge_url(line, proxy) or line for line in lineas]
    destino = os.path.abspath(ruta)
    carpeta = os.path.dirname(destino)
    if carpeta:
        os.makedirs(carpeta, exist_ok=True)
    with open(destino, "w", encoding="utf-8", newline="\n") as f:
        f.write("\n".join(lineas) + "\n")
    return destino


def main():
    ap = argparse.ArgumentParser(description="Genera listas M3U optimizadas con canales de RD, Latam, Espana y FAST.")
    ap.add_argument("-o", "--output", default=DEFAULT_OUTPUT, help="archivo principal de salida (default: lista.m3u)")
    ap.add_argument("--no-editions", action="store_true",
                    help="escribe solo el archivo -o sin generar rd.m3u, lista_limpia.m3u ni radios_rd.m3u")
    ap.add_argument("--check", action="store_true", help="verifica cada enlace de RD y canales propios")
    ap.add_argument("--drop-broken", action="store_true",
                    help="con --check, omite de la lista los que fallen")
    ap.add_argument("--strict", action="store_true",
                    help="con --check, sale con codigo 2 si algo falla")
    ap.add_argument("--proxy", default=PROXY_BASE, help="base del Worker (o env PROXY_BASE)")
    ap.add_argument("--no-base", action="store_true",
                    help="genera solo los canales de RD, sin fuentes internacionales")
    args = ap.parse_args()

    proxy = effective_proxy(args.proxy, CLIENT_KEY)
    if proxy:
        n = sum(1 for ch in CHANNELS + CANALES_EXTRA if ch.get("proxy_path"))
        for ch in CHANNELS + CANALES_EXTRA:
            if ch.get("proxy_path"):
                ch["url"] = proxy + ch["proxy_path"]
        log("Usando Worker para %d canal(es) directos + puentes: %s" % (n, proxy))
    else:
        warn("sin proxy: Telemicro, Pluto TV y los canales de tvabierta (/tva/) no funcionaran en Smarters")

    data = leer_tvabierta()
    canales, radios_rd = cargar_canales(data, proxy)

    key = PROXY_KEY
    if key and not proxy:
        warn("hay PROXY_KEY pero no proxy: los canales con Referer van sin Worker")
        key = ""
    elif not key:
        warn("sin PROXY_KEY: los canales que piden Referer/User-Agent se publican sin Worker")

    rd_regionales, base = [], []
    pluto_latam, pluto_es, samsung, rakuten = [], [], [], []
    fuentes = []
    proxificados = 0
    grupos = {}
    filas, fallos = [], 0
    extras_bloques = []

    if not args.no_base:
        log("Descargando listas base de iptv-org (espanol + paises do/pr)...")
        try:
            text_spa = http_get(SOURCE_URL, timeout=60).decode("utf-8", "replace")
        except RuntimeError as e:
            error("no se pudo descargar la lista base de iptv-org: %s" % e)
            return 1

        iptv_paises = cargar_iptvorg_paises()
        pluto_latam, pluto_es = cargar_pluto(proxy)

        extras = cargar_extra()
        if args.check and extras:
            ok_ex, filas, fallos = run_checks(extras)
            if args.drop_broken:
                extras = ok_ex
        extras_bloques = [bloque_extra(c) for c in extras]
        PROPIOS_PRIMERO.update(clave_enlace(block_url(b)) for b in extras_bloques)

        tdt_items = cargar_tdtchannels()
        tdt_bloques = [b for b, _ in tdt_items]

        dup = Duplicados(canales + radios_rd)
        fuentes_crudas = [
            ("Extra", extras_bloques),
            ("Xumo (hispanos)", cargar_xumo_hispanos()),
            ("LG Channels (hispanos)", cargar_lg_hispanos()),
            ("Vizio (hispanos)", cargar_verificados("Vizio", VIZIO_URL, VIZIO_VERIFICADOS)),
            ("TCL (hispanos)", cargar_verificados("TCL", TCL_URL, TCL_VERIFICADOS)),
            ("iptv-org (spa)", parse_blocks(text_spa)[1]),
            ("iptv-org (do/pr)", iptv_paises),
            ("TDTChannels", tdt_bloques),
            ("Free-TV", cargar_freetv()),
            ("tvabierta (extra)", tvabierta_extra(data)),
        ]

        for nombre, blocks in fuentes_crudas:
            n = {"total": len(blocks), "nuevos": 0, "rd": 0, "repetidos": 0, "pluto": 0}
            for block in blocks:
                u_blk = block_url(block)
                if (pluto_latam or pluto_es) and "jmp2.uk/plu-" in u_blk:
                    n["pluto"] += 1
                    continue
                if "jmp2.uk/stvp-" in u_blk:
                    # Samsung TV Plus se carga limpio al final con mejor orden (US Latino + ES)
                    continue
                ch = dup.dominicano(block)
                if ch:
                    n["rd"] += 1
                    enriquecer_y_alternativa(ch, block, proxy, key)
                    continue
                if dup.repetido(block):
                    n["repetidos"] += 1
                    continue
                if key:
                    block, cambiado = proxificar_bloque(block, proxy, key)
                    proxificados += cambiado
                base.append(block)
                n["nuevos"] += 1
            dup.fin_de_fuente()
            fuentes.append((nombre, n))
            log("%s: %d entradas -> %d nuevos, %d ya en %s, %d repetidos%s"
                % (nombre, n["total"], n["nuevos"], n["rd"], GROUP, n["repetidos"],
                   ", %d Pluto omitidos" % n["pluto"] if n["pluto"] else ""))

        samsung = [b for b in cargar_samsung() if not dup.repetido(b)]
        dup.fin_de_fuente()
        rakuten = [b for b in cargar_rakuten() if not dup.repetido(b)]
        dup.fin_de_fuente()

        rd_regionales, base, grupos = agrupar(base)
        for grupo, lista in (
            (PLUTO_GROUP, pluto_latam),
            (PLUTO_ES_GROUP, pluto_es),
            (SAMSUNG_GROUP, samsung),
            (RAKUTEN_GROUP, rakuten),
        ):
            if lista:
                grupos[grupo] = len(lista)

        log("Con cabeceras firmadas por el Worker (/h/): %d" % proxificados)
        for grupo, cuantos in grupos.items():
            log("  %5d  %s" % (cuantos, grupo))

    if args.check:
        ok_rd, filas_rd, fallos_rd = run_checks(canales)
        filas, fallos = filas_rd + filas, fallos_rd + fallos
        if args.drop_broken:
            canales = ok_rd

    ruta_estado = os.path.join(os.path.dirname(os.path.abspath(args.output)), ESTADO_FILE)
    caidos, bloqueados_rd = leer_estado(ruta_estado)
    fijos = {clave_estado(ch["url"]) for ch in canales if ch.get("proxy_path")}
    if args.check and not args.no_base:
        caidos = revisar_caidos(
            [ch["url"] for ch in canales if not ch.get("proxy_path")]
            + [block_url(b) for b in rd_regionales + base], caidos)
        try:
            with open(ruta_estado, "w", encoding="utf-8", newline="\n") as f:
                json.dump({"caidos": dict(sorted(caidos.items())),
                           "bloqueados_rd": sorted(bloqueados_rd)}, f, indent=0, ensure_ascii=False)
                f.write("\n")
        except OSError as e:
            warn("no se pudo guardar %s: %s" % (ESTADO_FILE, e))
    fuera = {k for k, n in caidos.items() if n >= FALLOS_PARA_QUITAR} - fijos

    def vivos(bloques):
        return [b for b in bloques if clave_estado(block_url(b)) not in fuera]

    antes = len(canales) + len(rd_regionales) + len(base)
    canales = [ch for ch in canales if clave_estado(ch["url"]) not in fuera]
    rd_regionales, base = vivos(rd_regionales), vivos(base)
    log("Omitidos por no existir: %d" % (antes - len(canales) - len(rd_regionales) - len(base)))

    bloques_dom = [build_block(ch, GROUP) for ch in canales]
    bloques_rad = [build_block(ch, GROUP_RADIOS_RD) for ch in radios_rd]
    bloques_fast = pluto_latam + pluto_es + samsung + rakuten

    todos_bloques = bloques_dom + rd_regionales + bloques_rad + base + bloques_fast
    lineas_completas = [l for b in todos_bloques for l in b]

    epg_principal = EPG_URLS if not args.no_base else EPG_RD_ONLY

    try:
        destino = escribir_m3u(args.output, lineas_completas, epg_principal, proxy)
        ediciones_generadas = [(os.path.basename(destino), len(todos_bloques))]

        if not args.no_editions and not args.no_base:
            base_dir = os.path.dirname(destino)

            # 1. lista_limpia.m3u: conserva DOMINICANOS y Radios RD integros, limpia el resto
            def limpios(bloques):
                return [b for b in bloques if es_bloque_limpio(b)
                        and clave_estado(block_url(b)) not in bloqueados_rd]

            bloques_limpios = (bloques_dom + limpios(rd_regionales) + bloques_rad
                               + limpios(base) + limpios(bloques_fast))
            ruta_limpia = os.path.join(base_dir, CLEAN_OUTPUT)
            escribir_m3u(ruta_limpia, [l for b in bloques_limpios for l in b], epg_principal, proxy)
            ediciones_generadas.append((CLEAN_OUTPUT, len(bloques_limpios)))

            # 2. rd.m3u: edicion rapida dominicana + Hispanos clave EE.UU./PR (Univision 41/23, TUDN, Galavision, Telemundo, Caso Cerrado)
            extras_rd_src = [bloque_extra(c) for c in extras if c.get("en_rd")] + cargar_xumo_hispanos()[:3]
            extras_rd = [[con_grupo(b[0], "Hispanos EE.UU. / PR")] + b[1:] for b in extras_rd_src]
            bloques_solo_rd = bloques_dom + rd_regionales + extras_rd + bloques_rad
            ruta_rd = os.path.join(base_dir, RD_OUTPUT)
            escribir_m3u(ruta_rd, [l for b in bloques_solo_rd for l in b], EPG_RD_ONLY, proxy)
            ediciones_generadas.append((RD_OUTPUT, len(bloques_solo_rd)))

            # 3. radios_rd.m3u: solo emisoras dominicanas
            ruta_radios = os.path.join(base_dir, RADIOS_OUTPUT)
            escribir_m3u(ruta_radios, [l for b in bloques_rad for l in b], None, proxy)
            ediciones_generadas.append((RADIOS_OUTPUT, len(bloques_rad)))
    except OSError as e:
        error("no se pudo escribir las listas: %s" % e)
        return 1

    con_tvgid_rd = sum(1 for ch in canales if ch.get("tvg_id"))
    log("Grupo %s: %d canales (%d con tvg-id para EPG)" % (GROUP, len(canales), con_tvgid_rd))
    if rd_regionales:
        log("Grupo %s: %d canales" % (GROUP_RD_REGIONAL, len(rd_regionales)))
    if radios_rd:
        log("Grupo %s: %d emisoras" % (GROUP_RADIOS_RD, len(radios_rd)))
    for arch, cant in ediciones_generadas:
        log("Generada %-18s -> %d canales" % (arch, cant))

    resumen = [
        "## Resumen de Listas IPTV",
        "",
        "| Archivo | Canales | Uso recomendado |",
        "| --- | --- | --- |",
    ]
    descripciones = {
        os.path.basename(destino): "Lista completa (RD + Latam + España + FAST)",
        CLEAN_OUTPUT: "Sin `[Geo-blocked]`, `[Not 24/7]` ni `http://` inseguros externos",
        RD_OUTPUT: "Carga rápida: solo RD (Nacionales + Regionales + Radios) y Telemundo NY/PR/FL/CA",
        RADIOS_OUTPUT: "Solo emisoras dominicanas",
    }
    for arch, cant in ediciones_generadas:
        resumen.append("| `%s` | **%d** | %s |" % (arch, cant, descripciones.get(arch, "")))

    resumen += [
        "",
        "### Detalle de fuentes",
        "- `%s`: **%d** canales (**%d** con `tvg-id`)" % (GROUP, len(canales), con_tvgid_rd),
        "- `%s`: **%d** canales" % (GROUP_RD_REGIONAL, len(rd_regionales)),
        "- `%s`: **%d** emisoras" % (GROUP_RADIOS_RD, len(radios_rd)),
    ]
    resumen += [
        "- %s: **%d** nuevos de %d (%d enriquecieron RD, %d repetidos%s)"
        % (nombre, n["nuevos"], n["total"], n["rd"], n["repetidos"],
           ", %d Pluto omitidos" % n["pluto"] if n["pluto"] else "")
        for nombre, n in fuentes
    ]
    resumen += [
        "- %s: **%d** | %s: **%d** | %s: **%d** | %s: **%d**"
        % (PLUTO_GROUP, len(pluto_latam), PLUTO_ES_GROUP, len(pluto_es),
           SAMSUNG_GROUP, len(samsung), RAKUTEN_GROUP, len(rakuten)),
        "- Con `Referer`/`User-Agent` firmados por el Worker (`/h/`): **%d**" % proxificados,
    ]
    if grupos:
        resumen += ["", "### Grupos", "", "| Grupo | Canales |", "| --- | --- |"] + \
                   ["| %s | %d |" % (g, n) for g, n in grupos.items()]
    if filas:
        resumen += ["", "### Verificación (`--check`)", "",
                    "| Estado | Canal | Detalle |", "| --- | --- | --- |"] + filas
    summary(resumen)

    if fallos and args.strict:
        error("%d enlace(s) fallaron" % fallos)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
