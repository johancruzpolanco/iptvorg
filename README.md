# IPTV RD + Hispano + FAST (`iptvorg`)

Generador automático de listas IPTV `.m3u` pensadas para **IPTV Smarters**, **TiviMate**, **Televizo** y **VLC**, acompañadas de un **Cloudflare Worker** (`worker.js`) que resuelve cabeceras `Referer`/`User-Agent`, sesiones con cookies de `tvabierta` (sistemas `canales` y `secure`) y tokens dinámicos multi-región de **Pluto TV**.

## Listas generadas automáticamente (cada 12 h)

Recomendado cargarlas desde el Worker (entrega `Content-Type: audio/x-mpegurl` y caché de 5 min):

| Edición | Ruta en el Worker | Contenido |
| --- | --- | --- |
| **Completa** | `/lista.m3u` | Todos los canales de RD, Latinoamérica, España, TDTChannels y plataformas FAST |
| **Limpia (Smart TV / Fire TV)** | `/lista_limpia.m3u` | Conserva `DOMINICANOS` íntegro, pero filtra `[Geo-blocked]`, `[Not 24/7]` y `http://` sin TLS del resto |
| **Solo RD + Diáspora** | `/rd.m3u` | Carga instantánea: `DOMINICANOS`, `DOMINICANOS - Regionales`, Telemundo (NY/PR/Miami/LA) y `Radios RD` |
| **Radios RD** | `/radios_rd.m3u` | Emisoras dominicanas separadas de los canales de TV |

## Fuentes integradas y Guías EPG

* **República Dominicana:** Señales propias/oficiales (Telemicro 5, Telecentro 13, Digital 15, Antena 7, RTVD 4, TV Quisqueya, Luna TV 53) + API `tvabierta` (`RD`) + canales regionales `.do` de `iptv-org` y `Free-TV`.
* **Hispanos EE.UU. / PR:** Señales oficiales 1080p auto-actualizables de Telemundo 47 (NY), Telemundo PR, Telemundo 51 (Miami) y Telemundo 52 (LA).
* **Internacionales y TDT:** `iptv-org` (`spa` + `do` + `pr`), **TDTChannels** (España e Internacionales legales), `Free-TV` y categorías extra de `tvabierta`.
* **Plataformas FAST (sin DRM):**
  * **Pluto TV:** Latinoamérica (`mx`, `ar`, `cl`), EE.UU. En Español (`us`) y España (`es`) vía `/pluto/<región>/<id>.m3u8`.
  * **Samsung TV Plus:** Grupo `Latino` de EE.UU. (mejor CDN desde el Caribe) + España.
  * **Rakuten TV:** Canales FAST en español.
* **Guías EPG (`x-tvg-url`):** XMLTV integrado para República Dominicana (`epg-do`), Pluto TV (`mx`, `ar`, `cl`, `es`), Samsung TV Plus (`us`, `es`) y TDTChannels (`TV.xml.gz`).

## Secretos de configuración

En **GitHub (`Settings -> Secrets and variables -> Actions`)** y en **Cloudflare Worker (`Settings -> Variables and Secrets`)**:

* `PROXY_KEY` *(recomendado)*: Clave aleatoria compartida entre GitHub Actions y el Worker para firmar con HMAC-SHA256 las rutas `/h/...` de canales que requieren `Referer` o `User-Agent`.
* `CLIENT_KEY` *(opcional)*: Si se define en ambos lados, todas las rutas del Worker pasan a requerir `/k/<CLIENT_KEY>/...` (evita que terceros consuman las 100,000 peticiones/día del plan gratuito de Cloudflare).
* `PROXY_BASE` *(opcional en GitHub)*: URL base personalizada del Worker si cambias de dominio.
* `CLOUDFLARE_API_TOKEN` *(opcional en GitHub)*: Si lo añades, `.github/workflows/deploy-worker.yml` despliega `worker.js` automáticamente al hacer push.

## Uso local

```bash
python build_list.py                  # Genera lista.m3u, lista_limpia.m3u, rd.m3u y radios_rd.m3u
python build_list.py --check          # Verifica video real en los canales propios y de RD
python build_list.py --no-base        # Genera únicamente los canales de RD
```
