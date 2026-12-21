#!/data/data/com.termux/files/usr/bin/bash
# Arranque del puente Dailymotion en el Android TV (Termux:Boot).
# Va en ~/.termux/boot/start-dm-bridge.sh; el servidor en ~/dm-bridge/server.py
# (copia de dm-bridge/tv_server.py del repo). Necesita: python, curl, ffmpeg y
# cloudflared (pkg install python curl ffmpeg cloudflared).
export PREFIX=/data/data/com.termux/files/usr
export HOME=/data/data/com.termux/files/home
export PATH="$PREFIX/bin:$PATH"
export LD_LIBRARY_PATH="$PREFIX/lib"
export TMPDIR="$PREFIX/tmp"

LOGDIR="$HOME/dm-bridge/logs"
mkdir -p "$LOGDIR"
LOCKFILE="$HOME/dm-bridge/runner.pid"

if [ -f "$LOCKFILE" ] && kill -0 "$(cat "$LOCKFILE")" 2>/dev/null; then
  exit 0
fi
echo $$ > "$LOCKFILE"

termux-wake-lock 2>/dev/null || true

export BRIDGE_KEY="$(cat "$HOME/dm-bridge/bridge.key" 2>/dev/null | tr -d '\r\n')"
WORKER_REG="https://tc13.johanecruzpolanco.workers.dev/dm/register"
CF_BIN="$PREFIX/bin/cloudflared"

# Esperar a que haya red despues de encender el TV.
for i in $(seq 1 30); do
  curl -fsS --max-time 3 https://1.1.1.1/cdn-cgi/trace >/dev/null 2>&1 && break
  sleep 2
done

# Servidor (remux a MPEG-TS bajo demanda). Si se cae, vuelve a los 3 s.
(
  while true; do
    if [ -f "$LOGDIR/server.log" ] && [ "$(stat -c %s "$LOGDIR/server.log")" -gt 1048576 ]; then
      mv -f "$LOGDIR/server.log" "$LOGDIR/server.log.1"
    fi
    python "$HOME/dm-bridge/server.py" >> "$LOGDIR/server.log" 2>&1
    sleep 3
  done
) </dev/null >/dev/null 2>&1 &

# Tunel rapido de Cloudflare; cada URL nueva se registra en el Worker (1 escritura KV).
(
  while true; do
    rm -f "$LOGDIR/tunnel.log"
    "$CF_BIN" tunnel --no-autoupdate --protocol http2 --url http://127.0.0.1:8787 > "$LOGDIR/tunnel.log" 2>&1 &
    CF_PID=$!
    REG_URL=""
    for i in $(seq 1 40); do
      sleep 2
      if ! kill -0 "$CF_PID" 2>/dev/null; then
        break
      fi
      URL=$(grep -oE 'https://[a-z0-9-]+\.trycloudflare\.com' "$LOGDIR/tunnel.log" | head -n 1)
      if [ -n "$URL" ]; then
        REG_URL="$URL"
        for try in 1 2 3 4 5; do
          curl -fsS --max-time 10 -X POST "$WORKER_REG" \
            -H "Content-Type: application/json" \
            -H "X-Bridge-Key: $BRIDGE_KEY" \
            -d "{\"url\":\"$REG_URL\"}" >> "$LOGDIR/register.log" 2>&1 && break
          sleep 5
        done
        echo "$(date) Registered $REG_URL" >> "$LOGDIR/register.log"
        break
      fi
    done
    # Si el tunel deja de responder, se reinicia (y se registra la URL nueva).
    FAILS=0
    while kill -0 "$CF_PID" 2>/dev/null; do
      sleep 60
      if [ -n "$REG_URL" ]; then
        if curl -fsS --max-time 8 "$REG_URL/health" >/dev/null 2>&1; then
          FAILS=0
        else
          FAILS=$((FAILS + 1))
          if [ "$FAILS" -ge 2 ]; then
            echo "$(date) Tunnel health failed, restarting" >> "$LOGDIR/register.log"
            kill "$CF_PID" 2>/dev/null || true
            break
          fi
        fi
      fi
    done
    sleep 5
  done
) </dev/null >/dev/null 2>&1 &

wait
