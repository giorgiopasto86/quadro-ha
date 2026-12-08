# Quadro

Gestionale di PGE Impianti Elettrici collegato a Fatture in Cloud, come add-on di Home Assistant.

- `quadro/` è l'add-on (config, Dockerfile, avvio) e `quadro/app/` l'applicazione.
- Quadro controlla `quadro/app/version.json` ogni 6 ore: quando la versione è più alta compare
  **Impostazioni → Aggiorna adesso**. I file vengono scaricati in `/data/app`, verificati con SHA-256 e avviati.
- Dopo ogni modifica: alzare `VERSION` in `server.py` (e `APP_VERSION` in `index.html`), poi `python3 tools/make_version.py "note"`.

Nessun token, password o dato dei clienti sta in questo repository: restano solo dentro Home Assistant.
