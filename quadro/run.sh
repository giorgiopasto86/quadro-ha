#!/usr/bin/with-contenv bashio
export PGE_ADDON=1 PGE_PORT=8765 PYTHONUNBUFFERED=1 TZ=Europe/Rome
ver() { sed -n 's/^VERSION = \([0-9]*\)$/\1/p' "$1" 2>/dev/null | head -n1; }
BASE=$(ver /app/server.py)
if [ -f /data/app/server.py ]; then
  NEW=$(ver /data/app/server.py)
  if [ -n "$NEW" ] && [ "${NEW:-0}" -gt "${BASE:-0}" ]; then
    bashio::log.info "Avvio Quadro versione ${NEW} (aggiornata da GitHub)"
    START=$(date +%s)
    python3 -u /data/app/server.py
    if [ $(( $(date +%s) - START )) -lt 60 ]; then
      bashio::log.warning "La versione ${NEW} non parte: la metto da parte"
      rm -rf /data/app.bad; mv /data/app /data/app.bad
      OLD=$(ver /data/app.old/server.py)
      if [ -n "$OLD" ] && [ "${OLD:-0}" -gt "${BASE:-0}" ]; then
        bashio::log.warning "Torno alla versione precedente ${OLD}"
        mv /data/app.old /data/app
      fi
    else
      sleep 5
    fi
    exec /run.sh
  fi
fi
bashio::log.info "Avvio Quadro"
exec python3 -u /app/server.py
