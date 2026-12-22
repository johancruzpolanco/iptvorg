# Puente Dailymotion (Teleantillas, Telesistema 11, Coral 39)

> Desde el 21/12/2026 **Color Visión ya no usa el TV**: tvabierta la publica en
> `https://tvabierta.net/dm/x7gy059.m3u8` y el Worker la pasa a MPEG-TS (`/ts/`).
> Si tvabierta vuelve a publicar Teleantillas o Telesistema, `build_list.py --check`
> prueba ese enlace y lo usa en lugar de este puente.

Estos canales solo están 24/7 en Dailymotion, que exige que la resolución
(metadata + cdndirector) salga de una IP residencial de RD y entrega HLS v7
fMP4 con audio y video separados, algo que IjkPlayer (IPTV Smarters) maneja
mal. El Android TV de la casa hace de puente:

```
Smarters/VLC/TiviMate -> Worker /dm/<canal>.m3u8 (master de 3 líneas, 1 petición por apertura)
                      -> túnel trycloudflare -> TV: tv_server.py
                         -> ffmpeg -c copy (bajo demanda, compartido) -> HLS v3 MPEG-TS en RAM
                         <- dmcdn.net (fMP4, trozos bajados en paralelo)
```

- `tv_server.py`: en el TV va como `~/dm-bridge/server.py`. Puerto 8787 público
  (por el túnel) y 8788 interno (solo ffmpeg). ffmpeg arranca cuando alguien
  abre el canal y se apaga tras 120 s sin peticiones.
- `start-dm-bridge.sh`: en el TV va en `~/.termux/boot/`. Arranca servidor y
  túnel, y registra cada URL nueva del túnel en el Worker (`/dm/register`,
  una escritura KV por arranque).
- Paquetes de Termux: `python curl ffmpeg cloudflared`.
- Estado: `https://tc13.johanecruzpolanco.workers.dev/dm/estado`.

Subir cambios al TV (Termux es build debug, `run-as` funciona):

```
adb -s 192.168.1.8:5555 shell "run-as com.termux sh -c 'cat > /data/data/com.termux/files/home/dm-bridge/server.py'" < tv_server.py
```

y matar el proceso `python .../dm-bridge/server.py`: el bucle del arranque lo
levanta de nuevo en 3 s con el mismo túnel.
