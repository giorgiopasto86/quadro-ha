#!/usr/bin/env python3
"""Quadro (PGE) - ponte tra la pagina e Fatture in Cloud.

Funziona in due modi:
- sul Mac: risponde solo al Mac (127.0.0.1), nessuna password richiesta;
- online (es. Render): risponde a tutti, ma serve la password APP_PASSWORD.

Il token di Fatture in Cloud non viene mai mandato al browser.
Solo libreria standard di Python.

Variabili d'ambiente (tutte facoltative in locale):
  FIC_TOKEN        token di Fatture in Cloud (altrimenti si inserisce in Impostazioni)
  FIC_COMPANY_ID   id azienda (altrimenti si sceglie in Impostazioni)
  RIBA_ACCOUNT_ID  conto predefinito per le RiBa
  APP_PASSWORD     password di accesso (obbligatoria online)
  SECRET_KEY       chiave per firmare la sessione (consigliata online)
  PORT             porta (online la imposta il servizio di hosting)
  HOST             0.0.0.0 online; in locale 127.0.0.1
"""
import base64
import zlib
import hashlib
import hmac
import json
import subprocess
from datetime import date, datetime, timedelta
import os
import secrets
import socket
import ssl
import sys
import threading
import time
import urllib.error
import urllib.request
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlsplit, parse_qs

ADDON = bool(os.environ.get("PGE_ADDON"))          # componente aggiuntivo di Home Assistant
INGRESS_IP = os.environ.get("PGE_INGRESS_IP", "172.30.32.2")
ONLINE = bool(os.environ.get("PORT")) and not os.environ.get("PGE_LOCAL") and not ADDON
PORT = int(os.environ.get("PGE_PORT") or os.environ.get("PORT") or "8765")
HOST = os.environ.get("HOST") or ("0.0.0.0" if (ONLINE or ADDON) else "127.0.0.1")
FIC_BASE = os.environ.get("FIC_BASE", "https://api-v2.fattureincloud.it").rstrip("/")
APP_DIR = os.path.dirname(os.path.abspath(__file__))
CONF_DIR = os.environ.get("PGE_CONF_DIR") or ("/data" if ADDON else os.path.join(os.path.expanduser("~"), ".pge-acquisti"))
CONF_FILE = os.path.join(CONF_DIR, "config.json")
VERSION = 133
MAX_BODY = 25 * 1024 * 1024
SESSION_DAYS = 30
STATIC = {"/": ("index.html", "text/html; charset=utf-8"),
          "/index.html": ("index.html", "text/html; charset=utf-8"),
          "/manifest.json": ("manifest.json", "application/manifest+json"),
          "/icon.png": ("icon.png", "image/png"),
          "/logo.png": ("logo.png", "image/png")}


def ssl_context():
    try:
        import certifi
        return ssl.create_default_context(cafile=certifi.where())
    except Exception:
        return ssl.create_default_context()


SSL_CTX = ssl_context()
LOCK = threading.Lock()
CONF_LOCK = threading.RLock()
STATE = {"started": time.time(), "beat": 0.0, "errors": [], "snap": ""}


def log_err(area, msg):
    """Errore registrato: va nel registro dell'add-on e in Impostazioni > Stato di Quadro."""
    line = f"{datetime.now().strftime('%d/%m %H:%M')} [{area}] {str(msg)[:300]}"
    sys.stderr.write("  " + line + "\n")
    STATE["errors"] = (STATE["errors"] + [line])[-60:]


def _fsync_dir(d):
    try:
        fd = os.open(d, os.O_RDONLY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
    except OSError:
        pass


def _parse_ok(path):
    try:
        with open(path, encoding="utf-8") as f:
            json.load(f)
        return True
    except (OSError, ValueError):
        return False


def write_json(path, obj, private=False, indent=None):
    """Scrittura sicura: file temporaneo + fsync + sostituzione, più una copia di riserva in .bak."""
    raw = json.dumps(obj, ensure_ascii=False, indent=indent).encode("utf-8")
    d = os.path.dirname(path)
    os.makedirs(d, exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "wb") as f:
        f.write(raw)
        f.flush()
        os.fsync(f.fileno())
    if private:
        os.chmod(tmp, 0o600)
    os.replace(tmp, path)
    _fsync_dir(d)
    try:  # copia di riserva sempre uguale all'ultima versione buona
        btmp = path + ".bak.tmp"
        with open(btmp, "wb") as f:
            f.write(raw)
            f.flush()
            os.fsync(f.fileno())
        if private:
            os.chmod(btmp, 0o600)
        os.replace(btmp, path + ".bak")
    except OSError:
        pass


def read_json(path, default, kind=None):
    """Lettura sicura: se il file è rovinato usa la copia .bak e mette da parte quello rovinato."""
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
        if kind is None or isinstance(data, kind):
            return data
        raise ValueError("formato inatteso")
    except FileNotFoundError:
        bad = False
    except (OSError, ValueError) as e:
        bad = True
        log_err("dati", f"{os.path.basename(path)} illeggibile ({e}): uso la copia di riserva")
        try:
            os.replace(path, path + ".rovinato-" + datetime.now().strftime("%Y%m%d-%H%M%S"))
        except OSError:
            pass
    try:
        with open(path + ".bak", encoding="utf-8") as f:
            data = json.load(f)
        if kind is None or isinstance(data, kind):
            if bad or not os.path.exists(path):
                try:
                    import shutil
                    shutil.copy2(path + ".bak", path)
                except OSError:
                    pass
            return data
    except (OSError, ValueError):
        pass
    return default


def load_conf():
    conf = read_json(CONF_FILE, {}, dict)
    # le variabili d'ambiente hanno la precedenza
    if os.environ.get("FIC_TOKEN"):
        conf["token"] = os.environ["FIC_TOKEN"].strip()
        conf["token_from_env"] = True
    if os.environ.get("FIC_COMPANY_ID") and not conf.get("company_id"):
        conf["company_id"] = int(os.environ["FIC_COMPANY_ID"])
    if os.environ.get("RIBA_ACCOUNT_ID") and not conf.get("riba_account_id"):
        conf["riba_account_id"] = int(os.environ["RIBA_ACCOUNT_ID"])
    if os.environ.get("HOURLY_RATE") and not conf.get("hourly_rate"):
        conf["hourly_rate"] = float(os.environ["HOURLY_RATE"].replace(",", "."))
    return conf


def save_conf(conf):
    conf = {k: v for k, v in conf.items() if k != "token_from_env"}
    if os.environ.get("FIC_TOKEN"):
        conf.pop("token", None)
    with CONF_LOCK:
        write_json(CONF_FILE, conf, private=True, indent=2)


def conf_set(**kv):
    """Cambia solo alcune voci leggendo la configurazione più recente (niente sovrascritture a vuoto)."""
    with CONF_LOCK:
        conf = load_conf()
        conf.update(kv)
        save_conf(conf)
        return conf


def password():
    return os.environ.get("APP_PASSWORD") or load_conf().get("password") or ""


def secret_key():
    k = os.environ.get("SECRET_KEY")
    if k:
        return k.encode()
    with CONF_LOCK:
        conf = load_conf()
        if not conf.get("secret"):
            conf = conf_set(secret=secrets.token_hex(32))
    return conf["secret"].encode()


def make_session():
    exp = str(int(time.time()) + SESSION_DAYS * 86400)
    # la firma dipende anche dalla password: cambiandola, si esce ovunque
    sig = hmac.new(secret_key(), (exp + password()).encode(), hashlib.sha256).hexdigest()
    return f"{exp}.{sig}"


def check_session(val):
    try:
        exp, sig = val.split(".", 1)
        if int(exp) < time.time():
            return False
        good = hmac.new(secret_key(), (exp + password()).encode(), hashlib.sha256).hexdigest()
        return hmac.compare_digest(sig, good)
    except Exception:
        return False


def public_conf(conf):
    out = {k: v for k, v in conf.items() if k not in ("token", "secret", "password", "mail_pass", "mail_last_uid", "mail_uidvalidity", "inbox_log", "dbx_secret", "dbx_refresh")}
    out["dbx_linked"] = bool(conf.get("dbx_refresh"))
    out["mail_has_pass"] = bool(conf.get("mail_pass"))
    tok = conf.get("token") or ""
    out["has_token"] = bool(tok)
    out["token_hint"] = ("…" + tok[-4:]) if len(tok) > 8 else ""
    out["online"] = ONLINE
    out["has_password"] = bool(password())
    out["lan_url"] = lan_url()
    out["lan_open"] = HOST != "127.0.0.1"
    return out


def lan_url():
    if ONLINE or HOST == "127.0.0.1":
        return ""
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("10.255.255.255", 1))
        ip = s.getsockname()[0]
        s.close()
        return f"http://{ip}:{PORT}/" if not ip.startswith("127.") else ""
    except Exception:
        return ""


FAILS = {}


class Handler(BaseHTTPRequestHandler):
    server_version = "PGE/2.0"
    timeout = 300

    def log_message(self, fmt, *args):
        sys.stderr.write("  " + (fmt % args) + "\n")

    # ---- risposte -------------------------------------------------------
    def common_headers(self):
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "SAMEORIGIN" if ADDON else "DENY")
        self.send_header("Referrer-Policy", "no-referrer")
        if ONLINE:
            self.send_header("Strict-Transport-Security", "max-age=31536000")

    def send_json(self, status, obj, cookie=None):
        body = json.dumps(obj).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        if cookie is not None:
            self.send_header("Set-Cookie", cookie)
        self.common_headers()
        self.end_headers()
        self.wfile.write(body)

    def read_body(self):
        n = int(self.headers.get("Content-Length") or 0)
        if n > MAX_BODY:
            raise ValueError("troppo grande")
        return self.rfile.read(n) if n else b""

    def client_ip(self):
        fwd = self.headers.get("X-Forwarded-For")
        return (fwd.split(",")[0].strip() if fwd and ONLINE else self.client_address[0])

    # ---- sicurezza ------------------------------------------------------
    def cookie(self, name):
        for part in (self.headers.get("Cookie") or "").split(";"):
            k, _, v = part.strip().partition("=")
            if k == name:
                return v
        return None

    def is_loopback(self):
        return not ONLINE and not ADDON and self.client_address[0] in ("127.0.0.1", "::1")

    def from_ingress(self):
        # in Home Assistant si entra solo dal pannello (ingress), già protetto dal login di HA
        return ADDON and self.client_address[0] == INGRESS_IP

    def trusted(self):
        return self.is_loopback() or self.from_ingress()

    def authed(self):
        if ADDON:
            return self.from_ingress()
        # Sul Mac stesso si entra sempre; da altri dispositivi servono password e accesso.
        if self.is_loopback():
            return True
        if not password():
            return False
        return check_session(self.cookie("pge_s") or "")

    def host_ok(self):
        if ADDON:
            return self.from_ingress()
        if ONLINE or self.is_loopback():
            return True
        # dal Wi-Fi: solo se sul Mac è stata impostata una password
        return bool(password())

    def origin_ok(self):
        if ADDON:
            return self.from_ingress()
        origin = self.headers.get("Origin")
        if origin is None:
            return True
        host = self.headers.get("Host") or ""
        return urlsplit(origin).netloc == host

    # ---- routing --------------------------------------------------------
    def do_OPTIONS(self):
        if urlsplit(self.path).path == "/xfer.b64" and self.is_loopback():
            self.send_response(204)
            self.xfer_headers()
            self.end_headers()
            return
        self.send_response(405)
        self.end_headers()

    def xfer_headers(self):
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Methods", "GET")
        self.send_header("Access-Control-Allow-Private-Network", "true")

    def _safe(self, fn):
        try:
            return fn()
        except (BrokenPipeError, ConnectionResetError):
            pass
        except Exception as e:
            log_err("server", f"{self.command} {urlsplit(self.path).path}: {type(e).__name__}: {e}")
            try:
                self.send_json(500, {"error": f"Errore interno di Quadro: {e}"})
            except Exception:
                pass

    def do_GET(self):
        return self._safe(self._do_GET)

    def do_POST(self):
        return self._safe(self._do_POST)

    def do_PUT(self):
        return self._safe(lambda: self.mutate("PUT"))

    def do_DELETE(self):
        return self._safe(lambda: self.mutate("DELETE"))

    def _do_GET(self):
        if urlsplit(self.path).path == "/xfer.b64" and self.is_loopback():
            # passaggio temporaneo di un pacchetto verso Home Assistant (solo dal Mac stesso)
            fp = os.path.join(APP_DIR, "xfer.b64")
            if not os.path.exists(fp):
                return self.send_json(404, {"error": "niente da passare"})
            body = open(fp, "rb").read()
            self.send_response(200)
            self.send_header("Content-Type", "text/plain")
            self.send_header("Content-Length", str(len(body)))
            self.xfer_headers()
            self.end_headers()
            self.wfile.write(body)
            return
        if not self.host_ok():
            return self.send_json(403, {"error": "host non consentito"})
        path = urlsplit(self.path).path
        if path in STATIC:
            return self.serve_file(*STATIC[path])
        if path == "/api/session":
            return self.send_json(200, {"authed": self.authed(), "online": ONLINE, "v": VERSION, "addon": ADDON,
                                        "has_password": bool(password()) and not ADDON, "on_mac": self.is_loopback()})
        if path.startswith("/pub/pdf/"):
            return self.pub_pdf(path)
        if path.startswith("/pub/recv/"):
            return self.pub_recv(path)
        if path == "/sw.js":
            body = SW_JS.encode()
            self.send_response(200)
            self.send_header("Content-Type", "text/javascript; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("Service-Worker-Allowed", "/")
            self.end_headers()
            self.wfile.write(body)
            return
        if path == "/pub/push/inbox":
            ep = parse_qs(urlsplit(self.path).query).get("ep", [""])[0]
            items = push_take(ep) if ep else None
            if items is None:
                return self.send_json(404, {"error": "dispositivo non iscritto"})
            return self.send_json(200, {"items": items})
        if path in ("/pub/push/tap", "/pub/push/go"):
            # tocco su una notifica: sw.js lo segna qui, la pagina lo riprende appena si apre
            # (sull'iPhone il messaggio diretto e l'indirizzo con #go= spesso si perdono)
            q = parse_qs(urlsplit(self.path).query)
            ep = q.get("ep", [""])[0]
            with PUSH_LOCK:
                d = push_data()
                if not ep or not any(x["endpoint"] == ep for x in d["subs"]):
                    return self.send_json(404, {"error": "dispositivo non iscritto"})
                taps = d.setdefault("taps", {})
                if path.endswith("/tap"):
                    u = q.get("u", [""])[0][:200]
                    if u:
                        taps[ep] = {"u": u, "at": int(time.time() * 1000)}
                        write_json(PUSH_FILE, d, private=True)
                    return self.send_json(200, {"ok": True})
                t = taps.pop(ep, None)
                if t is not None:
                    write_json(PUSH_FILE, d, private=True)
            if t and time.time() * 1000 - t.get("at", 0) < 180000:
                return self.send_json(200, t)
            return self.send_json(200, {})
        if path == "/api/push/info":
            if not self.authed():
                return self.send_json(401, {"error": "login", "login": True})
            d = push_data()
            return self.send_json(200, {"key": d["pub"], "devices": [{"ua": x.get("ua", ""), "at": x.get("at", ""), "endpoint": x["endpoint"]} for x in d["subs"]]})
        if not self.authed():
            return self.send_json(401, {"error": "login", "login": True})
        if path == "/api/recvlink":
            q = {k: v[0] for k, v in parse_qs(urlsplit(self.path).query).items()}
            kind = "pending" if q.get("kind") == "pending" else "doc"
            did, exp = int(q["id"]), int(time.time()) + 900
            sig = hmac.new(secret_key(), f"recv|{kind}|{did}|{exp}".encode(), hashlib.sha256).hexdigest()[:32]
            return self.send_json(200, {"url": f"/pub/recv/{kind}/{did}/{exp}/{sig}/fattura.pdf"})
        if path == "/api/recv-file":
            q = {k: v[0] for k, v in parse_qs(urlsplit(self.path).query).items()}
            try:
                return self.send_json(200, recv_file(load_conf(), q.get("kind") or "pending", int(q.get("id") or 0)))
            except Exception as e:
                return self.send_json(200, {"error": str(e)[:300]})
        if path == "/api/pdflink":
            q = {k: v[0] for k, v in parse_qs(urlsplit(self.path).query).items()}
            from urllib.parse import quote
            did, nm = int(q["id"]), re.sub(r'[/\?#%]', "_", (q.get("name") or "documento"))[:120]
            exp = int(time.time()) + 900
            sig = hmac.new(secret_key(), f"pdf|{did}|{exp}|{nm}".encode(), hashlib.sha256).hexdigest()[:32]
            return self.send_json(200, {"url": f"/pub/pdf/{did}/{exp}/{sig}/{quote(nm)}.pdf"})
        if path == "/api/config":
            return self.send_json(200, public_conf(load_conf()))
        if path.startswith("/fic/"):
            return self.proxy("GET")
        if path.startswith("/api/mail/"):
            return self.mail_get_route(path)
        if path == "/api/update":
            return self.send_json(200, update_check(force="force" in (urlsplit(self.path).query or "")))
        if path == "/api/notify-devices":
            try:
                devs = ha_mobile_devices() if ADDON else []
                err = None
            except Exception as e:
                devs, err = [], str(e)
            return self.send_json(200, {"devices": devs, "selected": load_conf().get("notify_targets") or [], "error": err})
        if path == "/api/stato":
            return self.send_json(200, quadro_status())
        if path == "/api/memo":
            return self.send_json(200, {"data": memo_load()})
        if path == "/api/agenda":
            return self.send_json(200, {"data": agenda_load()})
        if path == "/api/aperte":
            return self.send_json(200, {"data": aperte_load()})
        if path == "/api/listino":
            L = listino_load()
            return self.send_json(200, {"items": list(L["items"].values()), "fatture": len(L["docs"]), "updated": L.get("updated"),
                                        "fornitori": L["fornitori"], "state": {k: v for k, v in LISTINO_STATE.items() if k != "last"}})
        if path == "/api/dico":
            return self.send_json(200, {"data": dico_list()})
        if path == "/api/cantieri":
            return self.send_json(200, {"data": cant_load()})
        if path.startswith("/api/cantieri/foto/"):
            parts = path.split("/")
            try:
                fp = cant_foto_path(parts[4], parts[5].rsplit(".", 1)[0])
                with open(fp, "rb") as f:
                    body = f.read()
            except (ValueError, OSError, IndexError):
                return self.send_json(404, {"error": "foto non trovata"})
            self.send_response(200)
            self.send_header("Content-Type", "image/jpeg")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "private, max-age=86400")
            self.common_headers()
            self.end_headers()
            self.wfile.write(body)
            return
        if path == "/api/offerte":
            return self.send_json(200, {"data": off_load()})
        if path == "/api/preventivi":
            return self.send_json(200, {"data": [{k: v for k, v in x.items() if k != "dati"} | {"ha_dati": bool(x.get("dati"))} for x in prev_load()]})
        if path.startswith("/api/preventivi/pdf/"):
            try:
                with open(prev_pdf_path(path.rsplit("/", 1)[1].rsplit(".", 1)[0]), "rb") as f:
                    body = f.read()
            except (ValueError, OSError):
                return self.send_json(404, {"error": "PDF non trovato"})
            self.send_response(200)
            self.send_header("Content-Type", "application/pdf")
            self.send_header("Content-Length", str(len(body)))
            self.common_headers()
            self.end_headers()
            self.wfile.write(body)
            return
        if path.startswith("/api/offerte/pdf/"):
            try:
                with open(off_pdf_path(path.rsplit("/", 1)[1].rsplit(".", 1)[0]), "rb") as f:
                    body = f.read()
            except (ValueError, OSError):
                return self.send_json(404, {"error": "PDF non trovato"})
            self.send_response(200)
            self.send_header("Content-Type", "application/pdf")
            self.send_header("Content-Length", str(len(body)))
            self.common_headers()
            self.end_headers()
            self.wfile.write(body)
            return
        if path.startswith("/api/cap/"):
            return self.send_json(200, {"data": cap_lookup(path.rsplit("/", 1)[1])})
        if path == "/api/inbox":
            return self.send_json(200, {"log": load_conf().get("inbox_log") or []})
        if path == "/api/dico-firma":
            return self.send_json(200, read_json(os.path.join(CONF_DIR, "dico_firma.json"), {}, dict))
        if path.startswith("/api/dico/pdf/"):
            try:
                with open(dico_pdf_path(path.rsplit("/", 1)[1].rsplit(".", 1)[0]), "rb") as f:
                    body = f.read()
            except (ValueError, OSError):
                return self.send_json(404, {"error": "PDF non trovato"})
            self.send_response(200)
            self.send_header("Content-Type", "application/pdf")
            self.send_header("Content-Length", str(len(body)))
            self.common_headers()
            self.end_headers()
            self.wfile.write(body)
            return
        if path.startswith("/api/dico/"):
            try:
                with open(dico_path(path.rsplit("/", 1)[1]), encoding="utf-8") as f:
                    return self.send_json(200, {"data": json.load(f)})
            except (ValueError, OSError):
                return self.send_json(404, {"error": "DiCo non trovata"})
        self.send_json(404, {"error": "non trovato"})

    def _do_POST(self):
        if not self.host_ok() or not self.origin_ok():
            return self.send_json(403, {"error": "origine non consentita"})
        path = urlsplit(self.path).path
        if path == "/api/login":
            return self.login()
        if path == "/api/logout":
            return self.send_json(200, {"ok": True}, cookie="pge_s=; Path=/; Max-Age=0; HttpOnly; SameSite=Strict")
        if not self.authed():
            return self.send_json(401, {"error": "login", "login": True})
        if path == "/api/config":
            return self.set_config()
        if path == "/api/agenda":
            try:
                data = json.loads(self.read_body() or b"{}")
                return self.send_json(200, {"data": agenda_save(data.get("items"), data.get("base_ids"))})
            except ValueError as e:
                return self.send_json(400, {"error": str(e) or "dati non validi"})
        if path == "/api/memo":
            try:
                data = json.loads(self.read_body() or b"{}")
                return self.send_json(200, {"data": memo_save(data.get("items"), data.get("base_ids"))})
            except ValueError as e:
                return self.send_json(400, {"error": str(e) or "dati non validi"})
        if path == "/api/listino/import":
            data = json.loads(self.read_body() or b"{}")
            dal = str(data.get("dal") or "")
            ok = listino_import_bg(load_conf(), fornitore=str(data.get("fornitore") or "I.F.EL")[:60],
                                   dal=dal if re.fullmatch(r"\d{4}-\d{2}-\d{2}", dal) else None, force=bool(data.get("force")))
            return self.send_json(200, {"ok": ok, "state": {k: v for k, v in LISTINO_STATE.items() if k != "last"}})
        if path == "/api/aperte":
            try:
                data = json.loads(self.read_body() or b"{}")
                return self.send_json(200, {"data": aperte_save(data.get("items"), data.get("base_ids"))})
            except ValueError as e:
                return self.send_json(400, {"error": str(e) or "dati non validi"})
        if path == "/api/client-error":
            try:
                data = json.loads(self.read_body() or b"{}")
                log_err("pagina", f"{str(data.get('msg') or '')[:200]} @ {str(data.get('where') or '')[:80]}")
            except Exception:
                pass
            return self.send_json(200, {"ok": True})
        if path == "/api/storico/ripristina":
            try:
                data = json.loads(self.read_body() or b"{}")
                n = snapshot_restore(str(data.get("giorno") or ""), str(data.get("cosa") or ""))
            except ValueError as e:
                return self.send_json(400, {"error": str(e)})
            return self.send_json(200, {"ok": True, "n": n})
        if path == "/api/backup/ora":
            try:
                n = offsite_backup(load_conf(), force=True)
            except Exception as e:
                return self.send_json(200, {"ok": False, "error": str(e)[:200]})
            STATE.pop("offsite_err", None)
            return self.send_json(200, {"ok": True, "kb": round((n or 0) / 1024)})
        if path == "/api/update/rollback":
            try:
                v = update_rollback()
            except Exception as e:
                return self.send_json(200, {"ok": False, "error": str(e)})
            self.send_json(200, {"ok": True, "version": v})
            threading.Timer(1.0, update_restart).start()
            return
        if path == "/api/update":
            try:
                v = update_apply()
            except Exception as e:
                return self.send_json(200, {"ok": False, "error": str(e)})
            self.send_json(200, {"ok": True, "version": v})
            threading.Timer(1.0, update_restart).start()
            return
        if path in ("/api/push/sub", "/api/push/unsub"):
            try:
                data = json.loads(self.read_body() or b"{}")
            except ValueError:
                return self.send_json(400, {"error": "richiesta non valida"})
            ep = str((data.get("sub") or {}).get("endpoint") or data.get("endpoint") or "")
            if not ep.startswith("https://"):
                return self.send_json(400, {"error": "iscrizione non valida"})
            with PUSH_LOCK:
                d = push_data()
                d["subs"] = [x for x in d["subs"] if x["endpoint"] != ep]
                d["queue"].pop(ep, None)
                if path.endswith("/sub"):
                    d["subs"].append({"endpoint": ep, "ua": str(data.get("ua") or "")[:80], "at": datetime.now().isoformat(timespec="minutes")})
                write_json(PUSH_FILE, d, private=True)
            return self.send_json(200, {"ok": True, "n": len(d["subs"])})
        if path == "/api/notify-test":
            if not (self.trusted() or ONLINE):
                return self.send_json(403, {"error": "solo dal Mac"})
            try:
                msgs = daily_messages(load_conf())
            except Exception as e:
                return self.send_json(200, {"ok": False, "error": str(e)})
            if not msgs:
                msgs = [("Quadro", "Prova", "Le notifiche funzionano. Oggi non c'è niente in scadenza. Toccala: si apre lo Scadenzario.", "tab:scad")]
            for m in msgs:
                notify_m(m)
            return self.send_json(200, {"ok": True, "sent": len(msgs)})
        if path.startswith("/fic/"):
            return self.proxy("POST")
        if path.startswith("/api/mail/"):
            return self.mail_post_route(path)
        if path == "/api/dico-firma":
            try:
                data = json.loads(self.read_body() or b"{}")
            except ValueError:
                return self.send_json(400, {"error": "immagine troppo grande"})
            out = {}
            for k in ("timbro", "firma", "unico"):
                v = data.get(k)
                if v and not (isinstance(v, str) and v.startswith("data:image/png;base64,") and len(v) < 2_500_000):
                    return self.send_json(400, {"error": "immagine non valida"})
                if v:
                    out[k] = v
            with LOCK:
                write_json(os.path.join(CONF_DIR, "dico_firma.json"), out)
            return self.send_json(200, {"ok": True})
        if path in ("/api/cantieri", "/api/cantieri/delete", "/api/cantieri/foto", "/api/cantieri/foto/delete"):
            try:
                data = json.loads(self.read_body() or b"{}")
                if path == "/api/cantieri":
                    return self.send_json(200, {"data": cant_save(data)})
                if path == "/api/cantieri/delete":
                    cant_delete(data.get("id"))
                    return self.send_json(200, {"ok": True})
                if path == "/api/cantieri/foto":
                    return self.send_json(200, {"data": cant_foto_add(data.get("id"), data.get("jpg"), data.get("nome"))})
                return self.send_json(200, {"data": cant_foto_del(data.get("id"), data.get("foto"))})
            except ValueError as e:
                return self.send_json(400, {"error": str(e)})
        if path == "/api/preventivi/fic":
            try:
                data = json.loads(self.read_body() or b"{}")
                return self.send_json(200, {"data": prev_fic(load_conf(), str(data.get("id") or ""))})
            except ValueError as e:
                return self.send_json(400, {"error": str(e)})
            except Exception as e:
                return self.send_json(502, {"error": f"Fatture in Cloud: {str(e)[:250]}"})
        if path in ("/api/preventivi", "/api/preventivi/delete"):
            try:
                data = json.loads(self.read_body() or b"{}")
                if path == "/api/preventivi":
                    return self.send_json(200, {"data": prev_save(data)})
                prev_delete(data.get("id"))
                return self.send_json(200, {"ok": True})
            except ValueError as e:
                return self.send_json(400, {"error": str(e)})
        if path in ("/api/offerte", "/api/offerte/delete"):
            try:
                data = json.loads(self.read_body() or b"{}")
                if path == "/api/offerte":
                    return self.send_json(200, {"data": off_save(data)})
                off_delete(data.get("id"))
                return self.send_json(200, {"ok": True})
            except ValueError as e:
                return self.send_json(400, {"error": str(e)})
        if path == "/api/inbox/link":
            try:
                data = json.loads(self.read_body() or b"{}")
            except ValueError:
                return self.send_json(400, {"error": "JSON non valido"})
            key, sec = str(data.get("key") or "").strip(), str(data.get("secret") or "").strip()
            if not re.fullmatch(r"[a-z0-9]{8,40}", key) or not re.fullmatch(r"[a-z0-9]{8,40}", sec):
                return self.send_json(400, {"error": "Controlla App key e App secret: li trovi nella pagina Settings della tua app Dropbox."})
            with CONF_LOCK:
                conf = load_conf()
                conf["dbx_key"], conf["dbx_secret"] = key, sec
                conf.pop("dbx_refresh", None)
                save_conf(conf)
            return self.send_json(200, {"url": f"https://www.dropbox.com/oauth2/authorize?client_id={key}&response_type=code&token_access_type=offline"})
        if path == "/api/inbox/code":
            try:
                code = str(json.loads(self.read_body() or b"{}").get("code") or "").strip()
                dbx_link(code)
            except Exception as e:
                return self.send_json(400, {"error": f"Dropbox non ha accettato il codice: {e}. Rifai «Apri Dropbox» e incolla il codice nuovo."})
            return self.send_json(200, public_conf(load_conf()))
        if path == "/api/inbox/check":
            conf = load_conf()
            if not inbox_ready(conf):
                return self.send_json(400, {"error": "Collega prima Dropbox e Fatture in Cloud."})
            try:
                n = inbox_tick(conf)
            except Exception as e:
                return self.send_json(502, {"error": f"Dropbox: {e}"})
            try:
                tpls = [t.get("name") for t in fic_templates(conf, "order")]
            except Exception:
                tpls = []
            return self.send_json(200, {"imported": n, "log": load_conf().get("inbox_log") or [], "order_templates": tpls})
        if path in ("/api/dico", "/api/dico/delete"):
            try:
                data = json.loads(self.read_body() or b"{}")
                if path == "/api/dico":
                    return self.send_json(200, {"data": dico_save(data)})
                os.remove(dico_path(data.get("id")))
                try:
                    os.remove(dico_pdf_path(data.get("id")))
                except OSError:
                    pass
                return self.send_json(200, {"ok": True})
            except FileNotFoundError:
                return self.send_json(404, {"error": "DiCo non trovata"})
            except ValueError as e:
                return self.send_json(400, {"error": str(e)})
        self.send_json(404, {"error": "non trovato"})

    def mutate(self, method):
        if not self.host_ok() or not self.origin_ok():
            return self.send_json(403, {"error": "origine non consentita"})
        if not self.authed():
            return self.send_json(401, {"error": "login", "login": True})
        if urlsplit(self.path).path.startswith("/fic/"):
            return self.proxy(method)
        self.send_json(404, {"error": "non trovato"})

    def pub_pdf(self, path):
        """PDF di un documento con un link firmato che vale 15 minuti (per il Comando Rapido di WhatsApp sul Mac)."""
        from urllib.parse import unquote, quote
        try:
            _, _, _, did, exp, sig, fname = path.split("/", 6)
            nm = unquote(fname)
            nm = nm[:-4] if nm.endswith(".pdf") else nm
            good = hmac.new(secret_key(), f"pdf|{int(did)}|{int(exp)}|{nm}".encode(), hashlib.sha256).hexdigest()[:32]
            if not hmac.compare_digest(sig, good) or int(exp) < time.time():
                return self.send_json(403, {"error": "link scaduto"})
            files = fic_doc_files(load_conf(), int(did), True, False, nm)
            name, ctype, raw = files[0]
        except Exception as e:
            log_err("pdf whatsapp", e)
            return self.send_json(404, {"error": "documento non trovato"})
        self.send_response(200)
        self.send_header("Content-Type", "application/pdf")
        self.send_header("Content-Length", str(len(raw)))
        self.send_header("Content-Disposition", f"attachment; filename*=UTF-8''{quote(nm + '.pdf')}")
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(raw)

    def pub_recv(self, path):
        """PDF della fattura del fornitore (il PDF allegato all'XML dello SdI) con link firmato di 15 minuti."""
        try:
            _, _, _, kind, did, exp, sig, _n = path.split("/", 7)
            good = hmac.new(secret_key(), f"recv|{kind}|{int(did)}|{int(exp)}".encode(), hashlib.sha256).hexdigest()[:32]
            if not hmac.compare_digest(sig, good) or int(exp) < time.time():
                return self.send_json(403, {"error": "link scaduto"})
            f = recv_file(load_conf(), kind, int(did))
            raw = None
            if f.get("type") == "pdf":
                raw = base64.b64decode(f["b64"])
            elif f.get("type") == "xml":
                for m in re.finditer(r"<(?:\w+:)?Attachment>\s*([A-Za-z0-9+/=\s]+?)\s*</(?:\w+:)?Attachment>", f["xml"]):
                    b = base64.b64decode(re.sub(r"\s", "", m.group(1)))
                    if b[:4] == b"%PDF":
                        raw = b
                        break
            if raw is None:
                return self.send_json(404, {"error": "la fattura non ha un PDF allegato"})
        except Exception as e:
            log_err("pdf fornitore", e)
            return self.send_json(404, {"error": "fattura non trovata"})
        self.send_response(200)
        self.send_header("Content-Type", "application/pdf")
        self.send_header("Content-Length", str(len(raw)))
        self.send_header("Content-Disposition", "inline; filename=fattura.pdf")
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(raw)

    def login(self):
        ip = self.client_ip()
        n, t = FAILS.get(ip, (0, 0))
        if n >= 5 and time.time() - t < 300:
            return self.send_json(429, {"error": "Troppi tentativi: riprova tra 5 minuti."})
        try:
            data = json.loads(self.read_body() or b"{}")
        except ValueError:
            return self.send_json(400, {"error": "richiesta non valida"})
        pw = password()
        given = str(data.get("password") or "")
        if not pw:
            if self.is_loopback():
                return self.send_json(200, {"ok": True})
            return self.send_json(403, {"error": "Prima imposta la password sul Mac, in Impostazioni."})
        if not hmac.compare_digest(given.encode(), pw.encode()):
            FAILS[ip] = (n + 1, time.time())
            time.sleep(1)
            return self.send_json(401, {"error": "Password sbagliata."})
        FAILS.pop(ip, None)
        secure = "; Secure" if ONLINE else ""
        cookie = f"pge_s={make_session()}; Path=/; Max-Age={SESSION_DAYS*86400}; HttpOnly; SameSite=Strict{secure}"
        return self.send_json(200, {"ok": True}, cookie=cookie)

    def set_config(self):
        with CONF_LOCK:
            return self._set_config()

    def _set_config(self):
        try:
            data = json.loads(self.read_body() or b"{}")
        except ValueError:
            return self.send_json(400, {"error": "JSON non valido"})
        conf = load_conf()
        for k in ("token", "company_id", "company_name", "riba_account_id", "hourly_rate",
                  "notify_on", "notify_time", "notify_sdi", "vat_sub", "vat_fin", "vat_v",
                  "mail_user", "mail_pass", "mail_name", "mail_imap_host", "mail_imap_port",
                  "mail_smtp_host", "mail_smtp_port", "mail_notify", "mail_sign",
                  "inbox_on", "notify_kinds", "notify_late_from", "supplier_pay", "recv_pay_method"):
            if k in data:
                if k in ("token", "mail_pass"):
                    v = (data[k] or "").strip()
                    if v:
                        conf[k] = v
                else:
                    conf[k] = data[k]
        if "mail_user" in data and data.get("mail_user") != load_conf().get("mail_user"):
            conf.pop("mail_last_uid", None)
        if "notify_kinds" in data:
            nk = data.get("notify_kinds") if isinstance(data.get("notify_kinds"), dict) else {}
            conf["notify_kinds"] = {k: bool(nk[k]) for k in NOTIFY_KINDS if k in nk}
        if "notify_late_from" in data:
            lf = str(data.get("notify_late_from") or "")
            conf["notify_late_from"] = lf if re.fullmatch(r"\d{4}-\d{2}-\d{2}", lf) else ""
        if "notify_targets" in data:
            nt = data.get("notify_targets") or []
            conf["notify_targets"] = [str(x) for x in nt if isinstance(x, str) and re.fullmatch(r"mobile_app_\w{1,80}", x)][:10] if isinstance(nt, list) else []
        if data.get("forget_mail"):
            for k in ("mail_user", "mail_pass", "mail_last_uid", "mail_uidvalidity"):
                conf.pop(k, None)
        if data.get("forget_token"):
            conf.pop("token", None)
        if data.get("forget_inbox"):
            for k in ("dbx_key", "dbx_secret", "dbx_refresh"):
                conf.pop(k, None)
        if "new_password" in data and not self.is_loopback():
            return self.send_json(403, {"error": "La password si cambia solo dal Mac."})
        if "new_password" in data and not os.environ.get("APP_PASSWORD"):
            np = str(data["new_password"] or "")
            if np and len(np) < 8:
                return self.send_json(400, {"error": "La password deve avere almeno 8 caratteri."})
            if np:
                conf["password"] = np
            else:
                conf.pop("password", None)
        save_conf(conf)
        conf = load_conf()
        cookie = None
        if "new_password" in data and password() and not self.is_loopback():
            secure = "; Secure" if ONLINE else ""
            cookie = f"pge_s={make_session()}; Path=/; Max-Age={SESSION_DAYS*86400}; HttpOnly; SameSite=Strict{secure}"
        return self.send_json(200, public_conf(conf), cookie=cookie)

    # ---- posta ----------------------------------------------------------
    def mail_get_route(self, path):
        from urllib.parse import parse_qs
        qs = {k: v[0] for k, v in parse_qs(urlsplit(self.path).query).items()}
        conf = load_conf()
        try:
            if path == "/api/mail/list":
                before = qs.get("before")
                return self.send_json(200, mail_list(conf, qs.get("folder") or "INBOX",
                                                     int(before) if before and before.isdigit() else None,
                                                     40, qs.get("q") or ""))
            if path == "/api/mail/docpdf":
                files = fic_doc_files(conf, int(qs["id"]), True, False, qs.get("name") or "")
                name, ctype, raw = files[0]
                from urllib.parse import quote
                self.send_response(200)
                self.send_header("Content-Type", "application/pdf")
                self.send_header("Content-Length", str(len(raw)))
                self.send_header("Content-Disposition", f"inline; filename*=UTF-8''{quote(name)}")
                self.common_headers()
                self.end_headers()
                self.wfile.write(raw)
                return
            if path == "/api/mail/unseen":
                return self.send_json(200, {"unseen": mail_unseen(conf)})
            if path == "/api/mail/msg":
                return self.send_json(200, mail_get(conf, qs.get("folder") or "INBOX", int(qs["uid"])))
            if path == "/api/mail/att":
                name, ctype, raw = mail_attachment(conf, qs.get("folder") or "INBOX", int(qs["uid"]), int(qs["i"]))
                from urllib.parse import quote
                safe = re.sub(r'[^\w.\- ]', "_", name) or "allegato"
                self.send_response(200)
                self.send_header("Content-Type", ctype if re.fullmatch(r"[\w.+-]+/[\w.+-]+", ctype) else "application/octet-stream")
                self.send_header("Content-Length", str(len(raw)))
                disp = "inline" if ctype in ("application/pdf", "image/png", "image/jpeg", "image/gif", "text/plain") else "attachment"
                self.send_header("Content-Disposition", f"{disp}; filename=\"{safe}\"; filename*=UTF-8''{quote(name)}")
                self.send_header("Content-Security-Policy", "sandbox")
                self.common_headers()
                self.end_headers()
                self.wfile.write(raw)
                return
        except (KeyError, ValueError):
            return self.send_json(400, {"error": "richiesta non valida"})
        except MailError as e:
            return self.send_json(400, {"error": str(e)})
        except Exception as e:
            return self.send_json(502, {"error": f"Errore posta: {e}"})
        self.send_json(404, {"error": "non trovato"})

    def mail_post_route(self, path):
        try:
            data = json.loads(self.read_body() or b"{}")
        except ValueError:
            return self.send_json(400, {"error": "richiesta non valida o troppo grande"})
        conf = load_conf()
        try:
            if path == "/api/mail/send":
                return self.send_json(200, mail_send(conf, data))
            if path == "/api/mail/flag":
                flag = {"seen": "\\Seen", "flagged": "\\Flagged"}[data["flag"]]
                mail_set_flag(conf, data.get("folder") or "INBOX", int(data["uid"]), flag, bool(data.get("on")))
                return self.send_json(200, {"ok": True})
            if path == "/api/mail/trash":
                mail_trash(conf, data.get("folder") or "INBOX", int(data["uid"]))
                return self.send_json(200, {"ok": True})
            if path == "/api/mail/test":
                return self.send_json(200, mail_test(conf))
        except (KeyError, ValueError, TypeError):
            return self.send_json(400, {"error": "richiesta non valida"})
        except MailError as e:
            return self.send_json(400, {"error": str(e)})
        except Exception as e:
            return self.send_json(502, {"error": f"Errore posta: {e}"})
        self.send_json(404, {"error": "non trovato"})

    def serve_file(self, name, ctype):
        try:
            with open(os.path.join(APP_DIR, name), "rb") as f:
                body = f.read()
        except OSError:
            return self.send_json(404, {"error": "file mancante"})
        ing = self.headers.get("X-Ingress-Path")
        if name == "index.html" and ing and ing.startswith("/") and '"' not in ing and "<" not in ing:
            body = body.replace(b"<head>", b'<head>\n<base href="' + ing.rstrip("/").encode() + b'/">', 1)
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.common_headers()
        self.end_headers()
        self.wfile.write(body)

    # ---- ponte verso Fatture in Cloud ------------------------------------
    def proxy(self, method):
        conf = load_conf()
        token = conf.get("token")
        if not token:
            return self.send_json(401, {"error": "Token mancante: inseriscilo in Impostazioni."})
        rest = self.path[len("/fic"):]
        url = FIC_BASE + rest
        try:
            body = self.read_body() if method in ("POST", "PUT") else None
        except ValueError:
            return self.send_json(413, {"error": "File troppo grande."})
        req = urllib.request.Request(url, data=body, method=method)
        req.add_header("Authorization", "Bearer " + token)
        req.add_header("Accept", "application/json")
        if body is not None:
            req.add_header("Content-Type", self.headers.get("Content-Type") or "application/json")
        try:
            with urllib.request.urlopen(req, timeout=90, context=SSL_CTX) as r:
                status, raw, ctype = r.status, r.read(), r.headers.get("Content-Type")
        except urllib.error.HTTPError as e:
            status, raw, ctype = e.code, e.read(), e.headers.get("Content-Type")
        except urllib.error.URLError as e:
            return self.send_json(502, {"error": f"Fatture in Cloud non raggiungibile: {e.reason}"})
        except Exception as e:
            return self.send_json(502, {"error": f"Errore di rete: {e}"})
        self.send_response(status)
        self.send_header("Content-Type", ctype or "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(raw)))
        self.common_headers()
        self.end_headers()
        self.wfile.write(raw)


# ---------- notifiche sul Mac ----------------------------------------------
def ha_call(method, path, data=None):
    tok = os.environ.get("SUPERVISOR_TOKEN")
    if not tok:
        raise RuntimeError("SUPERVISOR_TOKEN mancante")
    req = urllib.request.Request(os.environ.get("PGE_SUPERVISOR_URL", "http://supervisor") + "/core/api" + path, method=method,
                                 data=json.dumps(data).encode() if data is not None else None)
    req.add_header("Authorization", "Bearer " + tok)
    req.add_header("Content-Type", "application/json")
    with urllib.request.urlopen(req, timeout=20) as r:
        raw = r.read()
        return json.loads(raw) if raw else None


def ha_ws(commands, timeout=30):
    """Comandi WebSocket a Home Assistant (via Supervisor), per backup e stato. Restituisce i risultati in ordine."""
    import socket as _s, struct, base64 as _b64, os as _os
    tok = os.environ.get("SUPERVISOR_TOKEN")
    if not tok:
        raise RuntimeError("SUPERVISOR_TOKEN mancante")
    sock = _s.create_connection(("supervisor", 80), timeout=timeout)
    try:
        key = _b64.b64encode(_os.urandom(16)).decode()
        sock.sendall(("GET /core/websocket HTTP/1.1\r\nHost: supervisor\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n"
                      f"Sec-WebSocket-Key: {key}\r\nSec-WebSocket-Version: 13\r\n\r\n").encode())
        buf = b""
        while b"\r\n\r\n" not in buf:
            ch = sock.recv(4096)
            if not ch:
                raise RuntimeError("websocket chiuso")
            buf += ch
        head, buf = buf.split(b"\r\n\r\n", 1)
        if b" 101 " not in head.split(b"\r\n")[0]:
            raise RuntimeError("websocket rifiutato: " + head.split(b"\r\n")[0].decode(errors="replace"))
        state = {"buf": buf}

        def need(n):
            while len(state["buf"]) < n:
                ch = sock.recv(65536)
                if not ch:
                    raise RuntimeError("websocket chiuso")
                state["buf"] += ch
            out, state["buf"] = state["buf"][:n], state["buf"][n:]
            return out

        def recv():
            msg = b""
            while True:
                b1, b2 = need(2)
                op, ln = b1 & 0x0F, b2 & 0x7F
                if ln == 126:
                    ln = struct.unpack(">H", need(2))[0]
                elif ln == 127:
                    ln = struct.unpack(">Q", need(8))[0]
                mask = need(4) if b2 & 0x80 else None
                data = need(ln)
                if mask:
                    data = bytes(c ^ mask[i % 4] for i, c in enumerate(data))
                if op == 8:
                    raise RuntimeError("websocket chiuso")
                if op == 9:
                    send(data, 10)
                    continue
                if op in (0, 1, 2):
                    msg += data
                    if b1 & 0x80:
                        return json.loads(msg.decode("utf-8"))

        def send(payload, op=1):
            if isinstance(payload, dict):
                payload = json.dumps(payload).encode()
            mask = _os.urandom(4)
            ln = len(payload)
            hdr = bytes([0x80 | op])
            if ln < 126:
                hdr += bytes([0x80 | ln])
            elif ln < 65536:
                hdr += bytes([0x80 | 126]) + struct.pack(">H", ln)
            else:
                hdr += bytes([0x80 | 127]) + struct.pack(">Q", ln)
            sock.sendall(hdr + mask + bytes(c ^ mask[i % 4] for i, c in enumerate(payload)))

        if recv().get("type") != "auth_required":
            raise RuntimeError("risposta inattesa")
        send({"type": "auth", "access_token": tok})
        if recv().get("type") != "auth_ok":
            raise RuntimeError("accesso a Home Assistant negato")
        out = []
        for i, cmd in enumerate(commands, start=1):
            send(dict(cmd, id=i))
            while True:
                r = recv()
                if r.get("id") == i and r.get("type") == "result":
                    out.append({"type": cmd.get("type"), "success": r.get("success"), "result": r.get("result"), "error": r.get("error")})
                    break
        return out
    finally:
        try:
            sock.close()
        except Exception:
            pass


# Comandi che Claude può chiedere a Home Assistant dalla casella: lettura e gestione dei backup, stato generale.
HA_WS_ALLOWED = ("get_config", "backup/info", "backup/config/info", "backup/agents/info", "backup/details",
                 "backup/config/update", "backup/generate_with_automatic_settings", "hassio/addon/info", "supervisor/api",
                 "lovelace/dashboards/list", "get_panels", "frontend/get_user_data", "frontend/get_system_data",
                 "cloud/status")


def ha_request(req):
    cmds = [c for c in (req.get("ws") or []) if isinstance(c, dict)]
    bad = [c.get("type") for c in cmds if c.get("type") not in HA_WS_ALLOWED]
    if bad:
        raise ValueError("comando non consentito: " + ", ".join(map(str, bad)))
    if any(c.get("type") == "supervisor/api" and str(c.get("method", "get")).lower() != "get" for c in cmds):
        raise ValueError("supervisor/api solo in lettura")
    out = {"when": datetime.now().isoformat(timespec="seconds"), "quadro_version": VERSION}

    def hide(o):      # mai password o chiavi nelle risposte che finiscono su Dropbox
        if isinstance(o, dict):
            return {k: ("***" if re.search(r"password|token|secret|key$", str(k), re.I) and v else hide(v)) for k, v in o.items()}
        if isinstance(o, list):
            return [hide(x) for x in o]
        return o
    if cmds:
        out["ws"] = hide(ha_ws(cmds))
    pats = [str(x) for x in (req.get("states") or [])]
    if pats:
        import fnmatch
        allst = ha_call("GET", "/states") or []
        out["states"] = [{"entity_id": x["entity_id"], "state": x.get("state"), "attributes": x.get("attributes"), "last_changed": x.get("last_changed")}
                         for x in allst if any(fnmatch.fnmatch(x["entity_id"], p) for p in pats)][:200]
    return out


def ha_notify_targets():
    opt = {}
    try:
        with open("/data/options.json", encoding="utf-8") as f:
            opt = json.load(f)
    except Exception:
        pass
    wanted = [x.strip().replace("notify.", "") for x in str(opt.get("notify_service") or "").split(",") if x.strip()]
    if wanted:
        return wanted
    out = ha_mobile_devices()
    chosen = [x for x in (load_conf().get("notify_targets") or []) if x in out]
    return chosen or out


def ha_mobile_devices():
    out = []
    for d in ha_call("GET", "/services") or []:
        if d.get("domain") == "notify":
            out += [k for k in (d.get("services") or {}) if k.startswith("mobile_app_")]
    return sorted(out)


NOTIFY_KINDS = ("pagare", "incassare", "aperte", "agenda", "casella", "aggiornamenti", "ricevute", "sdi_invio")


def kind_on(k, conf=None):
    return ((conf or load_conf()).get("notify_kinds") or {}).get(k, True) is not False


def notify(title, subtitle, body, kind=None, link=None):
    if kind and not kind_on(kind):
        return
    sys.stderr.write(f"  [notifica] {title} | {subtitle} | {body}\n")
    if ADDON:
        try:
            for svc in ha_notify_targets():
                ha_call("POST", f"/services/notify/{svc}", {"title": title, "message": f"{subtitle}: {body}" if subtitle else body})
        except Exception as e:
            sys.stderr.write(f"  [notifiche] Home Assistant: {e}\n")
        return
    if ONLINE:
        try:
            push_send(title, subtitle, body, link)
        except Exception as e:
            log_err("notifiche push", e)
        return
    if sys.platform != "darwin":
        return
    q = lambda t: '"' + str(t).replace("\\", "\\\\").replace('"', '\\"') + '"'
    script = f"display notification {q(body)} with title {q(title)} subtitle {q(subtitle)} sound name \"Glass\""
    try:
        subprocess.run(["/usr/bin/osascript", "-e", script], timeout=10, check=False)
    except Exception:
        pass


# ---- notifiche web (Web Push) per l'iPhone/Mac quando Quadro gira sul server ----
# Push senza contenuto: il telefono riceve il "tocco" e la pagina di servizio (sw.js)
# chiede a Quadro le notifiche in coda per quel dispositivo. Firma VAPID ES256 in Python puro.
_P256_P = 0xffffffff00000001000000000000000000000000ffffffffffffffffffffffff
_P256_A = _P256_P - 3
_P256_N = 0xffffffff00000000ffffffffffffffffbce6faada7179e84f3b9cac2fc632551
_P256_G = (0x6b17d1f2e12c4247f8bce6e563a440f277037d812deb33a0f4a13945d898c296,
           0x4fe342e2fe1a7f9b8ee7eb4a7c0f9e162bce33576b315ececbb6406837bf51f5)


def _ec_add(p, q):
    if p is None:
        return q
    if q is None:
        return p
    if p[0] == q[0]:
        if (p[1] + q[1]) % _P256_P == 0:
            return None
        lam = (3 * p[0] * p[0] + _P256_A) * pow(2 * p[1], -1, _P256_P) % _P256_P
    else:
        lam = (q[1] - p[1]) * pow(q[0] - p[0], -1, _P256_P) % _P256_P
    x = (lam * lam - p[0] - q[0]) % _P256_P
    return (x, (lam * (p[0] - x) - p[1]) % _P256_P)


def _ec_mul(k, pt):
    r = None
    while k:
        if k & 1:
            r = _ec_add(r, pt)
        pt = _ec_add(pt, pt)
        k >>= 1
    return r


def _b64u(b):
    return base64.urlsafe_b64encode(b).rstrip(b"=").decode()


PUSH_FILE = os.path.join(CONF_DIR, "push.json")
PUSH_LOCK = threading.Lock()


def push_data():
    d = read_json(PUSH_FILE, None, dict) or {}
    if not d.get("d"):
        k = secrets.randbelow(_P256_N - 1) + 1
        x, y = _ec_mul(k, _P256_G)
        d = {"d": k, "pub": _b64u(b"\x04" + x.to_bytes(32, "big") + y.to_bytes(32, "big")), "subs": [], "queue": {}}
        write_json(PUSH_FILE, d, private=True)
    d.setdefault("subs", [])
    d.setdefault("queue", {})
    return d


def _vapid_jwt(aud):
    d = push_data()
    head = _b64u(json.dumps({"typ": "JWT", "alg": "ES256"}).encode())
    body = _b64u(json.dumps({"aud": aud, "exp": int(time.time()) + 12 * 3600, "sub": "mailto:quadro@pgeimpianti.it"}).encode())
    msg = f"{head}.{body}".encode()
    z = int.from_bytes(hashlib.sha256(msg).digest(), "big")
    while True:
        k = secrets.randbelow(_P256_N - 1) + 1
        r = _ec_mul(k, _P256_G)[0] % _P256_N
        s = pow(k, -1, _P256_N) * (z + r * int(d["d"])) % _P256_N
        if r and s:
            break
    return f"{head}.{body}." + _b64u(r.to_bytes(32, "big") + s.to_bytes(32, "big")), d["pub"]


def notify_m(m, kind=None):
    """Messaggio (titolo, sottotitolo, testo[, link]): il link dice cosa aprire in Quadro toccando la notifica."""
    notify(m[0], m[1], m[2], kind=kind, link=(m[3] if len(m) > 3 else None))


def push_send(title, subtitle, body, link=None):
    """Mette la notifica in coda per ogni dispositivo iscritto e manda il tocco."""
    with PUSH_LOCK:
        d = push_data()
        item = {"t": title, "b": f"{subtitle}: {body}" if subtitle else body, "at": int(time.time())}
        if link:
            item["u"] = str(link)[:200]
        for s in d["subs"]:
            q = d["queue"].setdefault(s["endpoint"], [])
            q.append(item)
            del q[:-20]
        write_json(PUSH_FILE, d, private=True)
        subs = list(d["subs"])
    dead = []
    for s in subs:
        ep = s["endpoint"]
        try:
            u = urlsplit(ep)
            jwt, pub = _vapid_jwt(f"{u.scheme}://{u.netloc}")
            req = urllib.request.Request(ep, data=b"", method="POST", headers={
                "TTL": "86400", "Urgency": "high", "Authorization": f"vapid t={jwt}, k={pub}", "Content-Length": "0"})
            urllib.request.urlopen(req, timeout=20, context=SSL_CTX).read()
        except urllib.error.HTTPError as e:
            if e.code in (404, 410):
                dead.append(ep)
            else:
                log_err("notifiche push", f"{e.code} {e.read()[:150]!r}")
        except Exception as e:
            log_err("notifiche push", e)
    if dead:
        with PUSH_LOCK:
            d = push_data()
            d["subs"] = [s for s in d["subs"] if s["endpoint"] not in dead]
            for ep in dead:
                d["queue"].pop(ep, None)
            write_json(PUSH_FILE, d, private=True)


def push_take(ep):
    with PUSH_LOCK:
        d = push_data()
        if not any(s["endpoint"] == ep for s in d["subs"]):
            return None
        items = d["queue"].pop(ep, [])
        write_json(PUSH_FILE, d, private=True)
        return items


SW_JS = """
self.addEventListener('install', e => self.skipWaiting());
self.addEventListener('activate', e => e.waitUntil(self.clients.claim()));
self.addEventListener('push', e => e.waitUntil((async () => {
  let items = [];
  try {
    const sub = await self.registration.pushManager.getSubscription();
    if (sub) {
      const r = await fetch('pub/push/inbox?ep=' + encodeURIComponent(sub.endpoint), {cache: 'no-store'});
      if (r.ok) items = (await r.json()).items || [];
    }
  } catch (err) {}
  if (!items.length) items = [{t: 'Quadro', b: 'Hai una notifica nuova: apri Quadro.'}];
  for (const it of items.slice(-5)) await self.registration.showNotification(it.t || 'Quadro', {body: it.b || '', icon: 'icon.png', badge: 'icon.png', tag: 'q' + (it.at || Date.now()) + Math.random(), data: {u: it.u || ''}});
})()));
self.addEventListener('notificationclick', e => { e.notification.close(); const u = (e.notification.data || {}).u || ''; e.waitUntil((async () => {
  const at = Date.now();
  if (u) {
    try { const c = await caches.open('quadro-go'); await c.put('go', new Response(JSON.stringify({u, at}))); } catch (err) {}
    try {
      const sub = await self.registration.pushManager.getSubscription();
      if (sub) await Promise.race([fetch('pub/push/tap?ep=' + encodeURIComponent(sub.endpoint) + '&u=' + encodeURIComponent(u), {cache: 'no-store'}), new Promise(r => setTimeout(r, 2500))]);
    } catch (err) {}
  }
  const all = await self.clients.matchAll({type: 'window', includeUncontrolled: true});
  if (all.length) {
    const c = all[0];
    if (u) c.postMessage({go: u, at});
    try { return await c.focus(); } catch (err) {}
    if (u && c.navigate) try { return await c.navigate('./#go=' + encodeURIComponent(u)); } catch (err) {}
    return;
  }
  return self.clients.openWindow('./' + (u ? '#go=' + encodeURIComponent(u) : ''));
})()); });
"""


def fic_get(conf, path, params=None):
    from urllib.parse import urlencode
    url = FIC_BASE + path + ("?" + urlencode(params) if params else "")
    req = urllib.request.Request(url)
    req.add_header("Authorization", "Bearer " + conf["token"])
    req.add_header("Accept", "application/json")
    with urllib.request.urlopen(req, timeout=60, context=SSL_CTX) as r:
        return json.loads(r.read())


def fic_list(conf, path, params):
    out, page = [], 1
    while page <= 50:
        j = fic_get(conf, path, dict(params, page=page, per_page=100))
        out.extend(j.get("data") or [])
        if page >= (j.get("last_page") or 1):
            break
        page += 1
    return out


# ---- CAP -> comune e provincia (dati ISTAT da comuni-json, compressi) ----------------------
_CAP = {}


def cap_lookup(cap):
    cap = re.sub(r"\D", "", str(cap or ""))
    if len(cap) != 5:
        return []
    if not _CAP:
        _CAP.update(json.loads(zlib.decompress(base64.b64decode(CAP_DATA)).decode("utf-8")))
    return [{"city": c, "prov": pr} for c, pr in _CAP.get(cap, [])]


CAP_DATA = "eNqMvcty48qyJfgrsjvZkzxmJPEg2TOJKenotl4lKmltWVYDiEQycQ0EdEFSdk39MzXsQY9q1uPzY+0e/gyKkbUnmSYECQKOQIT78uXL/+9/G43G49m//R///b//20u/q/7t27+9PPzb//gf38Lx+fnjk1Hi+DhxfJI4niWO54njReJ4mTg+TRxP3O8kcb9Z4n6zxP1mifvNEvebJe43S9xvlrjfLHG/WeJ+s8T95on7zRP3myfuN0/cb5643zxxv3nifvPE/eaJ+80T91sk7rdI3G+RuN8icb9F4n6LxP0WifstEvdbJO63SNxvmbjfMnG/ZeJ+y8T9lon7LRP3Wybut0zcb5m43zJxv9PE/U4T9ztN3O80cb/TxP1OE/c7TdzvNHG/08T9ThP3O0vc7yxxv7PE/c4S9ztL3O8scb+zxP3OEvc7S9zvLHG/88T9zhP3O0/c7zxxv/PE/c4T9ztP3O88cb/zxP3Oz93vRPfZh6atuh5GHu50ZJIcyZIjeXKkSI6UyZFpcmSWHJmnRnjnPTeStEGWtEGWtEGWtEGWtEGWtEGWtEGWtEGWtEGetEGetEGetEGetEGetEGetEGetEGetEGetEGetEGRtEGRtEGRtEGRtEGRtEGRtEGRtEGRtEGRtEGRtEGZtEGZtEF53gYzXUMeq/e+bWDk8VJHJsmRLDmSJ0eK5EiZHJkmR2bJkXlqhNeQcyNJG2RJG2RJG2RJG2RJG2RJG2RJG2RJG2RJG+RJG+RJG+RJG+RJG+RJG+RJG+RJG+TnbTDW2fvaD02Y169POjJJjmTJkTw5UiRHyuTINDkyS47MUyM8e8+NJG2QJW2QJW2QJW2QJW2QJW2QJW2QJW2QJW2QJ22QJ22QJ22QJ22QJ22QJ22QJ22QJ22QJ22QJ21QJG1QJG1QJG1QJG1QJG1QJG1QnLfBXN/T56qthx0OPV/q0CQ9lKWH8vRQkR4q00PT9NAsPTRPDvELe3YobY0sbY0sbY0sbY0sbY0sbY0sbY0sbY0sbY08bY08bY08bY08bY08bY08bY08bY08bY08bY08bY0ibY0iYQ1w7vgluq27/gMDwdtrHZkkR7LkSJ4cKZIjZXJkmhyZJUfmqRF+d86NJG2QJW2QJW2QJW2QJW2QJW2QJW2QJW2QJW2QJ22QJ22QJ22QJ22QJ22QJ22QJ22QJ22QJ22QJ21QJG1QJG1QJG1QJG1QJG1QJG1QJG1QJG1QJG1QJG1QJm1QJm1QJm1QJm1QJm1QJm1QJm1QnrdBrq7AVd/22w6Hrp50aJIeytJDeXqoSA+V6aFpemiWHponh3g5OzuUtkaWtkaWtkaWtkaWtkaWtkaWtkaWtkaWtkaetkaesEah0+amGerus4ahmzsdmqSHsvRQnh4q0kNlemiaHpqlh+bJIZ42Z4fS1sjS1sjS1sjS1sjS1sjS1sjS1sjS1sjS1sjT1sjT1sjT1sjT1sjT1sgT1pjaylYNCFJcXerxSeJ4ljieJ44XieNl4vg0cXyWOD4/f1yWry/HE/ebnbvfeSH2WVSHqmvw7V686tAkPZSlh/L0UJEeKtND0/TQLD00Tw6x6c4OJayR6URa1V39GYZW1zo0SQ9l6aE8PVSkh8r00DQ9NEsPzZNDbKizQ2lrZGlrZGlrZGlrZGlrZGlrZGlrZGlrZGlr5Glr5Glr5Glr5Glr5Glr5Glr5Glr5Glr5Glr5GlrFGlrFGlrFGlrFGlrFGlrFGlrFGlrFGlrFGlrFGlrlGlrlGlrlGlrlGlrlGlrlGlrlGlrlGlrlGlrlGlrTNPWmKatMU1bY5q2xjRtjWnaGtOUNaa2zg998HZXLzoySY5kyZE8OVIkR8rkyDQ5MkuOzFMjurx/HUnaIEvaIEvaIEvaIEvaIEvaIEvaIEvaIEvaIE/aIE/aID9vg/lMuR/1ft+EoYdrHZqkh7L0UJ4eKtJDZXpomh6apYfmySEhgZwbSlsjS1sjS1sjS1sjS1sjS1sjS1sjS1sjS1sjT1sjT1sjT1sjT1sjT1sjT1sjT1sjT1sjT1sjT1ujSFujSFujSFujSFujSFujSFujSFujSFujSFujSFujTFujTFujTFujTFujTFujTFujTFujTFujTFgjKyzDuCHA8fm7jkySI1lyJE+OFMmRMjkyTY7MkiPz1IgmFr+OJG2QJW2QJW2QJW2QJW2QJW2QJW2QJW2QJW2QJ22QJ22QJ22QJ2yQK79kaOr9AdGe16UOTdJDWXooTw8V6aEyPTRND83SQ/PkkBBNzg2lrZGlrZGlrZGlrZGlrZGlrZGlrZGlrZGlrZGnrZGnrZGnrZGnrZGnrZGnrZGnrZGnrZGnrZGnrVGkrVEkrDG1l6gaqu4QeCGXOjRJD2Xnhya61l8N9X4dQqqrpQ5N0kNZeihPDxXpoTI9NE0PzdJD8+SQYLDnhtLWyNLWyNLWyNLWyNLWyBLWKObjEa/WQxUe5DMldWZzLRSrt9umv9g0F4uqrd6G8PWXhX5q8rc+lf2tT+V/61PF3/pU+bc+Nf1bn5r9rU/N/86npEztf/Opv2X77G/ZPvtbts/+lu2z/73t87GGv/2mJkfwSUcmyZEsOZInR4rkSHl+JDNXdAj1Gs8vOjBJDWSpgTw1UKQGynMDI2UPPdfDcRuM+XyrQ5P0UJYeytNDRXqoTA9N00Oz9NA8OSSe8rmhtDWytDWytDWytDWyhDXyyckC2NVt+9f1rmlpsl/rpyZ/61PZ3/pU/r/9VKHI5H3z0Q+Bynl/p0OT9FCWHsrTQ0V6qEwPTdNDs/NDuaJmL9VH3YW39uVShybpoSw9lKeHivNDo7llQrdg+JAlXdjY5A9j2R/G8j+MFX8YK/8wNv3D2OwPY/P0mKZEz439wS7ZH+yS/cEuWcouU91FbvotvZg3tzoyOTuST+cyhZpd0+HZXh51ZJIcyZIj+dmRmXrNSySChlm8vNShSXooSw/l6aEiPVSmh6bpoVl6aJ4c4qlxdihtjSxtjSxtjSxtjSxhjVwfyk09DBCX4Ly41qFJeihLD+Xnh0ZT8ZqX1X5P83bJvvZozkMPffcZXI8rAshK/U4zVOvjHseW7ADkMnZfHQg7uye+QWnYGXjudBHP1zo0SQ9l6aE8PVSkh8r00DQ9NEsPzc8P5VN784f2X/8vmn2hI5OzIxN9+Ff1sK0CNfvqVocm6aEsPZSnh4r0UJkemqaHZumh+fmhbGb4V80x+KOOTJIj2fkRnZ2rZl3TxF3RxjwqZOgV3jic6q8vXPsFxAAikjZHXL+7/qLpICLYvTNphkvBMg0ygTv4STWOVz/pBmcy9AjoXpgGj+Sql8q0uezWlF+7fNSRSXIkS47kyZEiOVImR6bJkVlyZJ4a4bX13Mh5G0zUTXluKnlgzwsdmyTGpqVZaENh2xUzmzJ5Ej82TYcY0Q8CWouJDFwO9ecnPrxLDmimhfhK9Z7iLH1TC/GUTkampWPitfXh4C6hHLvFrhoCGvFDRyZnR8ZqiPvqYvnOWfzlsw5O/jSY/Wkw/9Ng8afB8k+D0z8Nzv40OP/DYDb60+CfLJT9yULZnyyU/clC2Z8slP3JQlnSQlOdo/f1eo1z9J457bpNXraQfqpkbl/e6/AkPTzTRSjw/T5pgi1ohSrGipA1+0NPISLN16m+GVdQU7dp9oFRSe9Goavm/XG9Djv6D1k1C60fHOqLTd1e3A71urf1sjA8oAluwvOdHp8kjmeJ43nieJE4XiaOTxPHZ2eOT9Quiz5sWYsnFsuANZA2jGOz6WGPuAAn6VCv67bpTTsjU4vDLvXR7MM2tRLjsczKc//5eYwKjmGTETyoGvYAS+HXaN5M9IyrChBQnDgrxqvHI04zXx3h6V5cDvvmM1zMSgqcRxqD7fvBb2uFTpvbod/v67Cf3r6wGzhiXZBljeddVt3FbQNbXBd2UK7wn2dqkDpc74In5Ngm5L4ewhq5oJk+m444p7uAq6Fd9x8vPU7qYGnyQsfqUF7uD/iDl696WbwuQ0SzB3yhv7iq2j15FqI7MBvl8n7u8AW8gI1/V9srMVf396XakiP7wv6KuhGLod7RjrV4YerxSN/BQ7U7hr2e6cezqU2YPW9YfCfgTnN65b8dq+FwREse/rpuaVNZyKO3GVOh82GPvlBLPKCrjnfJjrr+5nP1QW/1iisd5Inf7frW1TnA9C2Een7cNWsqo+VJm4/lUS6q4b0xyHEElRO8NL0PDOWIc6+XcP/X5X8em/Bjl/+NTKLrx3N/kD38p64gElJDNqdtq92uwpWkuVgeqrdoiuYjjb4lhuH7x4nN1/VrqLZ0p/y1kb0vzaEe3sL7IHv0SGoYaMbxPlwUIyGJQiAf8Ctb8+aZzecWGdX4thz8hLeVFJh4H+ybXj3ydBuN5dSHA7+DPOHGLhL7oPm2XMl8E1JH3/4SR4Pf+ulI2HDNtv7gG+HvFTZh4N6DxV75vZjr5O4PffCR/k+mfJmPtIW3kq//kmEJEEngooqKnySDTfA6iiNRQ0lNLP4BzEpZzdCzhqd7KrEA956LlwW/2tEzZDAET8DPd43xq3u6sIjy9tLveIPlWQxGk6xUA3dIT8F+jCH6qvs11GH9tp8blSOpUoFr3JJF+RnBXQqE362rtqlDwMz159PScuv05rI3iNOcd6l+OMDr5rQlbIM5dnVY9x7lIscCiXQXS5hJYSsX5KgUk1w1+3UNi2ftnM/chTm0Hr4ytUUteVVtf9c0/7jwd6Yz+/ID3kRaEi5pJoHCVyZIS4fLIQzdPeiU1txFs3YTeoblWfyqfFTgHfx18dqAnxAss9Q9iaf29bDuWTRGHu5UVq+nlpYCBiZw82W/A6DXMI34oReZIRO0rC55DsK7PpabG/ZuF4KTKSW8BS9+cKcrbQ/43dRh91n8k+sqZCJcrqFCBxAcK6wY2aLWfDQHgGXX699+akJ8MpUFcYCsDr1/z4LIjebyiA6H5j3AiWawyViMelvBcgmZTucClIU9C3BG9k0rCwLjEbogvPQfzTas+U/y+o45f/jbv7q5vO/LdfWrOrgnhz6KvNXgZlbB+1vBNfW2Y5U2pfbwdJuLZ4zIw7ziLW3kzg9u5zq8GlzplI3kbsD6go+u7KlJ4PzpPS74QVZVW/TwOLdeH2Kaq3lg/wVw6uIG3tMwZTnnP7MHDqF//wb7bHglr/TcnD6VecdnxhVK97Gq7Y79x/llbqQrT9/1PKYFTbrB9ZzA1pKmkSoDwDre/et/2WQbqyEem/Xvuo0EMQp9Uch1u2l6BEvoM2xlPLlITe1xhwQ3LHjw/ANlNprmug7hnraBHagPj/t14IWVHydcDIdDS/hMs+svgkQHual8TZNs7gKfsLNSOD3SyXIDPmjDb8UNx+elbWXwk4E99aAvDGM3jz1sD9XFXfcLVja4U/fWwIUpLwzB1ovvx5NdqtC39nrHD4YtNNYLA3r0GpdGnId80bp8v/AC8XKn7qnOQygy7TE++CRL2L6Y2woPLvWAmbLqAv3NeCGED7IGE5j16H01eAtla2zXvNQ/ixejXhz4kV0fFjb2Yko3MbpmC29t4xAZ9PPmsn8AwBvBuHgxgqFsalnVvuGSAsEhTvpn+D23JJcjzULt+VTPYliZClcN+n444+/Uw2Y8bgCXFt5UQOOej7wUXtneMXPh52XXHWExqA7OQZiUOttgd8K7kPVuJkh/PfAqweh2Vo5KWYBDLMJxbfX+7qDEwr3xu/fmArbhmlcimTYaU93t3nmrvRNJxVkhiU9YYcJE518vJzbRcTaHm3lYMDF1VCjghBMRvMQLjB7DWnPbH8K7KCzWiT5ioMlQ3M5eXDmV88Bm+MkoJjvrsOhquqW7+N53//qf4Zk2sI255Xc6ymXaoR/R+6zBjP2u77ABObvCnGMg5d/rAC/wbJv5YBcuFYM5257LiU7jsJlimf8FfvB3bYaBmSDkzn7HkeTF5q/LwUMRo9LOdDjQbXHU4Tw8eG9V9VNMw+8reFX5XFMlELH3LjQaRTtvcKo37j2dTmT8puL4ltEVvH12KavNpoJn2rgQGU47spBR7uYbevu4+zf0XAWcLuVHluBw9DZZy1LCvRXccG9uzGQyKmUWd4d//X8GcMA0zGUewCrfORwBpojKVw4ne7JMijd8AvcVvI3BMxKJ0VItCEssoQxCXxjJ78HDjcJRWN95fly/0bq81NBHKtt6nIQu8IXJr3n7Nb1DPPdxuxtb/LZtBnr9pF5W12R4juLXsYOczUYqBAxOZK1Jh2/B4d+9NS05N5yIwLBUjNt8RCv6VANzcJqPtPxcSYZBpulDPUQJhpFGEfcVIHTvkec7Us9i0eCC1J34RCytMYQ1dL92TgIs55qK6miNlJ1f1s4blgi60eVrrGA5PugH2lTtXYfpLomv4GF94Gy9gPPDC1y5ua9e5wN4LoezLtPI0irHPiw0jz/0ujNJoe08GDHX4OjyCKDOwaUnJ+rC0Z57pLUi6FVGm/PYHt7vOMorNTy8h1trGKz6p04foQEMlGiXyeNggbalPfzqXkNn1aNoyaHHq/gW1nkEcQ/uwnBzlmUM/bUu7LmnyVaY5hLvbHgWSdl3LsHHLbgEFDLfGiqkQfhHfah9LJSbe4oubohpwgN7oUl/pYHEXIDXvpXF1TweAc6Gz+iFwBdWDNfhK3sIOdFLDbtLQX87WFxbLwdXxNeFftYvdFvIMb3nBLjBC+SxcvobnUchsm2rk8hU1qoeQKmLVb0/ArjWufU2n85E6R4jF1pIXvTl58jmgTzNc3M7G2uEA1+mfcsQ4mI6Umy7h9XFU4wAHZDEw3FNS5+BJcp8AHjxskM/3OENiodd9vRmXEqSUpbMpz1941LvRPREI2QNVwGhaMHV8STVSGmqZbbwJlQwS2gtfbVpotjvvlmfbLPuvd5SBk/22UyXuQprc3oLEQBOlj4FdbepDXfF32JQoN4O8fsFCQ14b/b6+990Tbvq4WjnPvs6kK90sT+28CQ/0M9wX1uB0TZD9I3nBlCbi2tw5o91644/vTMYR39egpe5dWfC2IkwfzkPPMjg1fhLf+k35p3gZR/dWQLDda7A51uPkTlGfmG7XsnzEz8XdgUEg9wCPinVvcVoxLBvfFFZjKXiLDe/pDCZM4/l/sKVH34YIsaDz3vA8qnBxY5eB46vM0gICJYJC2E4QVjdTstSZ7oGXnbbwb20U90TII8BVmRcTKL7sWyg+GoENxJmJoRHR3y9Yblzfie4KhKBHN/eGuepTHODM+HJ/RocfoAeumkwU4aZ/fHCOR67isNTDscAVpXk7pFQmUv1GuWdhLjP5eQQfZk4Y8Nqzcu8hH9TuUrIqDS0AuH9Hng5kHUk09CyGjYBWOA8ZD52kIY9TuVwPjzpjieRNWIq9CqLzKC63JcftHYIS2gum9DTALsYXfnTiwSM4+nXLVoSNxw7wnZU2kYOniamOkPeAGmQLtUBc2WmjqxnWZW6V98E2nfn1jyMAnj7fAtLG6wbBAXJ2xZWH3xRw+573FYeTviGft0AhqYY4MEggSi0gi3qjOeBc1gCgm5zpMDxVdBijdzAxTawGN69PLfw4y24GJW9dPDT4ueDx3CEle3cKsZxjCy+cKIL8Lk+XIz/UIsHJ3GNBVVw+3uK/zVO50zdbG4CBG/Mp1ld6djkD2PZH8byP4wVibGZxS6V5By9BLTsgeC2wrPdVZj8CW/qo0JxmebgIAFwXKukzjcDK0Jk6eV2aPvYAQiHvuTF9YGhfhp6rje0kvLftHFv4QwXgJkGGJigVx4HpA9coH0TfQNCdFgD+osFhIWSd6RByGwCJOkOPOCVrV3UM9N0INyBTGRxchQXW1F2lYFYfr2gBFgKKQD2IW8PNfjgZ372uP6aJh9mCgQS21EunDMFRSZb9zOe/q3vws0xdg+TPpf6IjfnMRdVqLfaRMRnW7og40ePYflDgfuJAPf4lOrOaSJhipZfUchiAx533FtqFl6ySZS8+7q5weRQOK6iVAJ7J+ORLdhQMSEZLnGH8pHW0NX6Tl5pyKrkNEh9uueG2JrkleBt3XAMfKfQoKRWmvC0bWuQ0KYWbM+S+OzqYVZp11hac645pWsimV8/aiTLO24DjJKAlQXk3QHbk5HJQcCd17aNgfPOVdjAmYN1tNkew/2x244PkvPXW2C7QOBqDxKfhtTmMOJz+jTQPLZHPMDmxHVhd7J1aUsNSJXsKNx5Nvc/2oX29ft7rVFAvGionCAsrAIaGOokOwnsGGFaSy6xVFcWskMfRL3lV2Wqm69nW1y8KKxkzn4+884+bNXV3qfNp5nLF2mQeC3Pjnfa5+Ohkff+Sp2lTLeUDabVO+ceZblkBTDcqlp2lTmQnFqCDhbZbROdOB/F+zvfGwK8NYYC9Aiv9ExST1sPbfP56RImmY4tAe+oHRI10TzY9zqQMATEBR/HVQxOo1AppEoD6zOevuXIoDu8T8x1iSdVRWHSVPTr1hblfeMtOWyMQ79uNj59PZccNUyOmpn5C01ZjLX2CqkQ3rkHpE/iq6rdVAQgrTRtpj1k2Cdks+DmJfzh9l1yW0qnEX8X1kzcBOCavzonsMBlEhVT1PmiiWV9TngjF3fwPtFXRVi6EN8Y4PoDU0DvdWeQNGCzJlhLI3+pq/gNGBpdsoshrSR178wzVcbBYx/ABKLBWaJtLLFnF7LBXTwqbe2OlMQ7zTug8ceCYuhrs9KfFukTWOHx67E8Ya5b3U2zETKMomEiG95DxqDxQIPBF8hBPZCXzTzUQrloVzgTIIP00sQZLEj78lNDGJmTCs+C8s2EoYePRUhJ782miSE/kblq4MGuo2g/UzQznGI7HMneK8VY5jPbpdbkYVzcVLwuWI5uIszPpoti3cvBJiF6O2DZ4SRij6N6THbCPAa2jHfJ8Yd9oI35gfiHQtwJC8BwiH7we9UM0TdXiMpBzGzoVojI3xAVC9lRODHkITdHHxI89vsIyYNwN3eUmXB+DnDLfKQ9JpGNB6sXzMGLy7fhSEvgq9TZGYA0KFWJy+twBZcgi+KUywOn2RbXEsUcMGsPQN2RYiMeuD/uFdm8dj7pwMAyH3wNrBR/xrDRUnIq+iSsYfWhtr9vwSVpFBeLOBnfGMk7rt3nbwZ90eQztf/GEoGcDz8csgjRzeLTauv4V97xfercp2gG4Gs7xAaA+Cak3C7qDVArO9sNv9HG0Mgmg6gAvZ8Le0hzR3Kg075YhkdfzZNwBB1f3nmMFfmoWTZxu44ypuU5svrdh2R/Y3F3pgsj5OAIRl1puC/JFKVfPahzKqE2pjHDY7zSTKJsB8eWSZKcSCyUVxACE8x6HTx3WLkYnLVfHt9Ps/bwghRnPIX74zv4cQf3uoyMpgIYXW0weDHR3CIuPR+YN2wc63880tZpsFVuottGzpPqAcJe3/AuwDncqSGRPVw5kyrYs4IcgeQmXP6jwslB/vs/NWmjmuef/DKcdN8rFEeGO2iQSETbyVKftTjQwSL8oOeKil81egEuzTWRtRb6P+zCfCf6Mp5e+H4hdIQYd3c8uEPRo7gVp4UHA+pWRx/GLeVQ/8Kb+2/HZg/c0K6KzwZXiMSH5zaEzDaGq9PQ/wK86f09vgBYza5b4Gm/MRdSv7DDr8SnR694W8N7+3D8r+jePMa4bNbH1p8JAtSD3Rk5Ijxf7z6G2oVuAGRlCsnU3dbxNmeKMD3BdZ6EDZh6VVZkWDzgR+uOct9PrBgkTwlOjevfvg6bBMoGfePdNNCxAyAQwDseWlbBT7UDD0i+5lS+Vx/Cze1YXxCltraDYUcaen9Gs2TgA0AKlOA2IvHwxxBKJsCeDyxAtoCpZnpkCMU3rbuGsODvsW7dfRC8K6gUw/fSnQ8CijfmtLEVENCi9J/aBc4OPIHIVICQDpFFHGSywqLYivBv+RnMIMG6ytbqomsNa3jlL1RNx+9+Kdsu88b/qeG1rWeIELUhmOMQG151FjK7P+5CrqG2Fx2dTreSUfbtwfApqXCbO9YPsK2JLbswfgCL+EBOs3Nfw+2kkGzVtglTSWgbucTZAsWGycMOSKHA4g2uj119UYPfs4Z38yJEJoOnmoE7YsDDuvLJG7gAFZrcuFLTmbKNVn2r2advDBTBSslcAT4KSNC69x+D5/jJFF79YouMe+SuCS2TR8LKht4ATomTOP+b0HCBEngIbyss5vQh9xEAb9bVvnbfOQzxSULKILw3mFR0q0EuS8V3WHDpDbpSRspY2MpIx65izhpD2OAtrZn0caPPVOq3wU3bnzgI/LUWYKxN45D5XNkAsBxVesprTX2I14ForwOmlX7wNLxV4pAIOzLTJZJWujvxI5lePJvarMU1/4PILZbCg30813ShxI4vSkVywcdF4ILtjY8EfojoKIYCZ7psq2DStPOwaQ59lN6UBouBcuRC4SvF1K0kGEkCFSQNhwFWcReKgg83Mxil/whp7YUynzJBG3FaXB6HI9FR2XOcq5ME/CtYEMDxRJTK42+ZAtKAWH5UlKH8DtPEL94vx3jNRMA0VA9d0GYKRQDr2i+NawSYO78YA+UFD9mBVa3ADh8BgInDYUvW8Gf7v9wWUfXRBtGgi3ANGRTCxHkVza3WZJBZz7MQp69I+YHdO+f25KVLD4ecKfwWeuXAC1gegEBGOT5mjqKTdMa/BE/t+Ui/KPg45JBEYhJjXyqCCpz8JqrpLyWtdbfHAuPgLi7lFPlU6ZjIFoCtBfIBx53zdwthe4EPziX3uulskCHw2xsVPgML7Gc9RNsjrlCQbY4+6vmlZIxn9FjX8enMHfq66cHE3vZIN3PPG9L+dbwxYrpeYrqrgZ+afLoP8an//HFAYKY98TKqgLYemPQpYNyZO4HRgLie3ENgCIYMDPB498iFqv27EFYBjN79+4AfveDYlT15f0pGtbuDu5LbIBdHnLyvLgVc2+3RvxqUC/a/t+kHN9+hp7hWWCA3xpWKIoQsHTxw87n4sXsbnLzPxIoeEKkNC/ZSGT0Cn6EdkRfTRyUy1o2wPwfd46smbEiIF6NYspgZbwypqFT7catkDOECrv1CPsoscw9wjEuQIH1A3momjK+UASpyZOA0UCaMiZ8TV6q2ZyqaQimXmltyJgh0Ati7N4Bx7V2BCKKmI60NQJhkK9FxeLJS7M8HnpGnuq3sQHhjyefkIxizB0dKQOmZ0bzgZQJWCM1LFglAHuhIF6Pg0Ve4FIELUW0ibASmzmAcWQEyjhGyg6byWIfgMrDSwosNXnyzP3wFgh5w+/LABtZzBJOd4aaONDJ9gvQbJ16sQFKe/n8eIfIJ5T94KswqOzR0pNkJoBhaZcKLbJ36SnxYrlYRENv4uggcB1qWCtfAcgILtoYtGFtTwyejaSnlBI3zn0cOwR4tC+LYZYTiN+DgvrtkSDF25N/9cbeLtsBX9X1Nsb11E3+UG/JeH06Y9rmACJBsPjg2HlAzc9NcxJlPLuNP3WwyqeGTMhMRlyk16XFE0oSrpEBn3tKJCGPVH67zUDbResm6PYRdhxmMI82kYTtJ8OCaiCOQKXoNNuSUhLBMnAMWpqBbQ8WCUrM6N2QdnpEw/BZKzi1U1g1DUHzL9+hVVMbSZWjrHzd4lY2OcIml5Fh7zOHTen1lSbRci64EXL9Xhrp2U251DvMChRivuRhX8AL9gnoKD11BXKdVP4K5im5boT4QV/lztRbygiSQQorTBQpVV++0Al8p03UshchAEsUqx4hXKmCxElq6U3Lc5dBG+DVmvY8RwW2lGykfuMN8SvSlZ0nOnuSScGgIlaLVmSG/ze+PF3FJ6TeqFECyQcDZsZrdX1Wobmd5Dzufw6FepeDZ8gXrOIHQ/4KcJiS4Lvb9O/x7+oUnLNpwBD0wf+0TEldIywVsJvoe03QYGoBc/adLVY/tUcOK2ejcl0R4oRzMKhKuQZcx06KGasP4PjsVE62BhTmwi4oZJpqzwfDmbK4vg8ovmbvrpnU1ivAqSmIdXViXtJzJchpC4WDTRyWKZY7c90aDnBsslKtA6AYmqpt/nCyhYKNck56cOmP7TA1ih5mzClTyGvi24a49bw6ZLtOIHQuvJGgl8OU8WpJO1cP2vdCAbE2XvhmaeAMMHl/+bQxKC8cfQhzOr/DSDlCPLZi41rSBkNX+9STUj6VEzg6/JoeRY2Y0mYlVeS2PibKlb9HR6Bhqk6dqzPC301CNk6NxRT68oArrXilbW8iFzVvtSaDTkYP14+LGscpAIEy7p+T51aX4GQSA26FLmMu/GvcZ5GkOe/eJ+x7YFsqI4IOvR822hvd+twtlkfVJJpbzQdWOUM8rQzGkmu8Dy0PwW1GX8QCNkhvMf64IWnTj1cW9kKT40PfhKBpVTxz67BhC5AOXQD/RKkkySPCYKsIzbACA1zfYu04LKzHGwJrU+uB/hpbRlqaUnDlgK0A/9Ne8CDEjPWM+BJhBfIlg/6HxVzLgErnroztfsDKFHAHeOgArvb8DNC2KjJx8bPBlKWGNrfaNb+5ejFQvmiMxjs7z0kQVwFXunEcz0nIe4gNTYYBPr7hCSKpYPbMOFiPVhjmDegeuteFiSIJ6rY4UZy3EiVRUArjGznF0FT2YuLjATAT5p1KdqzReRLWZX2fciLkteg/4m+fqbbX4BxnishHH25JSHpbwRn3+6/+xoAUrxywqgdXwQ6pdhNiCcWxDT4oPh0LQPSB8FdKSGxu4OQ5r/+eAdDDE9wP6XtlI8JXA1XAnxTwVk8X/Ka8vLhmBx/o6MMbLY+GdgVx5586JuVDJfvORhtdNOWOF8NtvfyuvR0g/te4AqP20u+geKgJr+e/v6O707cm9WOqyeW84iPqnZi6lBvitOm58GRNgwoXUm+0YVeEXitbFW04+w8R5arHCrAr+0JKlXm51bmoz+nDpPCvB8yxMZOjE9UQ205SRLIeSM2RqKzm4DsaP/aa8WZhe/ugCZsh7lP0qRzF//RfwooaNY2Dnk6iiXtNAIjA8nY1zLafC2fOPu21NxCwf38ECUIrs3PYYlj54x8DUkVZIqcAb1iXyHT1zaIyoAbwWH40qKdBi+B4C2jD9qg839ACY1PGX/ywWroa1fBFqPz8qG4NdUi1PRyCxuXY/f4M3xInpZ8EeTr9DpbEQaXeVvw5mghMcVwtu/uyJDvAWNfVQ+RtDbJ4oJ/iBx36IvsTUNv77CmlwdoSdjxiRgTrczaaKKOal0nn1TgySYlDh5XiwmN/2ZwmWmqEJ65SsckptW5xkyDGBzlvA73rjBlA7RorRgkW9QIeA9gsW6Nib84t3KE2F2k+POyiW8BOxm2cMufaeKm38rgb3v6gKczKb8eB3EBqDL+7pmTNvfaxVM8sQX0NI9FHRLniralpWuQqZRXiCP379ooQqg2/IfR477rPWPpuWxFz4gVoVZQxllaXjUrQrKzibSXUpbKCP9ccXAjm/qkdGJ9kg89LxtNtTrgrckFXrRDzRG855SnJId98w5UGPq3XdHzLF1XDG98OblEXw2rzCYrGdq7zj4z+DLgsTr66BVcLop/sIXoc7gkEfzlh+c5C3L+It7ksMbsAreVOru+aGe0mwU8E9D0F3kk/3yRVozrmffoEUO1zrPcXievBXkOdoPSPaRJEwNAhoCwLz3adLHM4UiSVpVbiX75Be7Lx220Rr4V8RnvQiNJjwkkInBBSISeX1g6caXsHGzQlToyQz5vUctJdCplVYMyJ5Vcj1vWDo6sKl3OhIiBh2Uq2HviwzlEXV8yTM8al07QUvtTayRX0VT5monhIsFMJGMbfRtF7AvW7WLswqVLvixOGbFRrx4U+aVNrIvqHFax07NLJ4akgYHCBXvSKqUYXlEyGTQGo7D6/qBJZfiuOCr9t6ajVUDcqquaaTS6p+qrbglR/c1b/uML6Ol6BClyAfg7tlaGJpufZIOI7UfKjoECjdHXFrAxNcOHLggwYLwouHi9z4ttfT3F0mBbiEulqRoBPAuAnPDUVZmP7nXgGlET+G+pPIo4ZKRk3JSOGi4eywJYq2BA88gHeP2Y3aDl0dYTq9B+6cHQyJJKqHZPHHF/YjtphKqy+C823HgaW9/df/tL+xvATedhav4IPXwxv5/EoB0IwJaJ4MngAwli0sUEofyZfh2QVM4vHYsBXmENvre6Pygozj4voZIhJsbcIh15PYbyK2Bddv4KwNAq9rnvOCsiis9LPaSjbRQHINr5qPQAoQreaxhn2huFviVFvF0DsWVHfTRApwc9kH33Xa8SaZG4CO82Fwe10x8dNKdzNHkmE+Q6HAHJGEyDPHbW/F+Qcivsp6MdeZ3ogIAzv4qFdhr6ph3Yje5I4xAXpH4Kms29pgnMLk0oIP5tAlzIWrCE2P+odNxOGeqqDDqQ5gpjWriPxWqJbTutIpdyPAwXGVEFjoZfx2YCR+SBx8qaWuLsO3D2FniDvvlSZjmh+KM91oubm04MTchFC6TQVFSHptF21zGCEJOXdoYuIIby1XkEmAyPgfD+Ehbr3GUCHvwPX+4LYFTEdNpbxCdM1NbUDvIjjdaxfn4IJngOK27/ySl6tOL5CrGi75Er2GiSz71+QaLVQrTWunPtzyOFKwBbLQSCIgcp6WgGsPdXCCInfkuSeGa1SkFY5/xMoHVDy7PTmAlU0QqQRALpLSxdGGFk7+Ezw3gOdPnSjaoTTfzTG6xgiCmB6lGF/CBxOmJB2cQJ047mUVUqaybyrQcZ3VSmv/5lrA91F7MBHeadijG4fXIOlZS3VrdxbcuPjdQqWn1j2UTGPykOPtLAl9DSFWW7s8NekI4Q7UsiuzkkgUtUqrU7GnkN0wpvg31XpGxjBpCUlKfPD1si4JLkDqyWlBrgsdbJ0Pq2vHB1pU/deT3Z4UlkzGxqfcnUghFs6JAO8Ldo71EK+ypXVV45f+Rguwx3N7l2Rqip6sciirAcnMVF2sdbTaJM8qKKQSr7BiTXh5aXd4sCKcSVyEI/kv2zhnRs3DvgTkNvLCW3jpFuGV3qhWyLjwzAIUDQ/1Mah4snblhEifmrrLYK09WsQfNdNi78MH426Sc8wN6IRS6IpTjNLmQWXHrohMVruCl4lyukgjmKQinfgZ7malYvNROZ/oLc1kgbzbc+0VkiWgGgr0tcMUY4lbCO9VaREs0QR2ObcIwGR1bvWSdJH3wuCYsZTA064m82N4jjOzpppeC9hzLZ+8QSC0/iKckKmezmNPVI2VkixjTyFkQdGPXrt5mCuK8oC8HJHPexLNxtLD3jtOc7BM48hIDQE4urBUj81lIAtLdRL89FZK3EKugvF3IQ8X8hrek6bBmVJLRFTYFxGK4pqEKARVUY3L79XwC+VXkJBtHAAVlxPaA6q0BIbYl/Cy1DrtHwNDFc9K93TxYUzHh+vLtGgGw1YMHE+Zs6VqTRJRDAp9COl/NdUQTgQc8SUEaHDTeFx1pOKCJwRFCd75c6VtvyDi6iq+wKe1JYanhDi1pUBIMK17mo0sd1hOzEUahkYEj/HVChR6QJRYzk7aIyqnoToOSvpmx3KqVrhHPdJPvxPBc1ZpW85KEvcChcbdas9HsVUnbQ4nSrhBPwDqPlp3CpJd2wRn+FkQ0EeFTqC8hDN1fHBV/QfMVPsbpBGO7k8IG/esdSofaFAmvdnbkWtcBuuQ1nKfw4Yjtf8Y6jE2DiOEynMVJOz2kiy603L4XLRPIsLGTDQ6QFvaGAy6nmhitau6Q1yhpdJH4DkdqkgJT53ju/17JM+cq4gO0FI25JVwmAfqP+pq7rFASHfixYuKi0oUdOjf0b91Gum5i64EXuYrhRVUou9m+Nf/Mryel2Y0zkTbR0VCiUhHmMU5/gqxd3Qed+wqy2Kie0Xg60Q8BHDGZqIaCBFcFL9lun9/j4rjRlppvsI0VMfbgggUevbTrjrTNWgylxWSFHgx/q6CQOXGNbQpTWENMewQ5tROk6ac+YfyfkT1N+Ec8HuORCXGHY6kdX9/LWxtkkLiv+9rFOl3B2C9knDt3iiDLFKDiSfXpYRKcOk95r/JX8CazKH25xD2DyiA98fBBqCCst5/+Tkjz0K7hsrGMPWMYpfVuSsJGnikbHUvwiNSfXpvFZh5hPkMUREmmE0ld5yduGAyVw1zIVtLclQD2sCT/NUz2su7DUYVE32hWQyVNzLoEs5zZoEeMoGYd3qxpewhwNJkiM/gt1yYfWfB1YkJFyLb1wObUjWiwilPiFmy83tr8EMmqrWwwxA2JrFyESMHq2ZwGuJZado6rVcfzU3HTmK/a4XJSoNh1ubWrlTm6uTBcX8I9DC4uvtVWdKllsmwFp8SpGejqUpqhsWANaeROiDq+7Bw8nv98GgkM1qi+Qiib6L7+uh5tRhKXWwQ77wcRLCO9yzsLrCpWWHuUaoLd0jYEwae/lwT2HDsdDsaQ24JetyIiMlLtCY1fTmKUsV/ccrC+W0oCoudJewIbqJcMLtSPTCppMXg5rM6eY1ySc698br+ok+SIYaf9YfnN+Y6KSjjAFNm27SNiyjQ1yiEY15FCFYZsdugfNFVIbqUo2rx37MU5VI1KUQgCOh8Qd322XJShc0rABccVAcVRZmCMHsnbYzTdaoEtC2RE1sUlokonVOV4X1FDdCDiD5Kd7KpA9p18iDd4QIrSIeIQzaPSHOgHkJSyz/0YSnb7p2VAe4tNhaByMar985NLh28R9KKcVo+ozh3G3LcD0cowTHiFPTT4LyVHQh5YMfC6k8OXAWxNHeA6vdA76Xzii66fb1i9Nix4/SDizi/HAFRyY5CwZf+PyiI4pGnff/+7j4Zbij67gPLUMBm8xIKgyobe8Vy9e3v4NHJCbDGITifUit9QSrH9pEVptG62p8GNIN6lA4n7oJeNVldL6R9g1eDdCNgYglv5YdW3myinwHnAIg8v1Cjwg6CYEP9Ed1DuEbg1ezjHz5SjoqPAF1Ff4tbSJ2Q/z6rqJQidzWoUHIgEMfSkIbcT+21bObBlIwygHcmtSEs6/ho/RnYe4G1+OCUG+daa4DSJixhbWxHTTcC3/sQM7c014MVN2ANq6DmjHyueD2W3LqE99gYi+EJoLcZTsMG+RaKFjr3J8SkDiMOXg6CiRBFvg+N+xyiBZg62FbuGHiE+5pzN5fOp4IZcQhYCvkWq0uXSPoIZbTu8HeIseyRySzYYliUONFViDOIIbIhEvNKFMZDkbaRmOWmtoP7PraA+CSx721ckHwpRV6BxhGYSSTCIES/lSXcZl8Sj1A/HIlowA5nhCHhRhiC7zN61H3jBao+ei8dO1atrFXDlTrWJqOQVbaLOpCUAsXA1kRpNJPNFOmWjzouaShKryrFxZXE7r2k6fKs+ZBCRF6g6m7jkOqx9ll6rZhKeqfBBk93KiW+P74NcckKejua7YAmpQ3SZL3Tk6mEK2/JsOaoYCRXdBTKGrOqPuNUFOoV3zSoI+KLROZCsL58D9FVuHOg6YUyprBWM5OKUYu5haEoQvBLOrJcK97o0DAp2Mf3jkWQrrQMWBCLGkr+sLoS6Y6+bdBEy91eEKRvN03n0vXTSHYU3mwc7jb9OUXLPLNy5LbVwutnUyNhf3eAtGNE/EYfmSPMY41lznXUUoKn+C1maUP1I3hsVDB1YxNv6vsMQA7xJCZimwqYBfJs/PivrbtHrlU+DGBbyVFmdE8L51j+8756I6Pz31AtX0kimw9ht5Ouc5KhGqyTZ2oDSNyraS0RdVG8pVYwafkNYXKcdhqJajrcBXypIzr9YWTFR31LGCA47WOyoHSFnvd9CNLkSOzq6v0hqnGaF04UGBuDOcF1F5gA7/lAIAw/cxStZlx0h3wul5SaeYlfDGk+XMkZZmHlDdREw1LbxWi5PctbSi8W10gOTX18P98TCHdoBrpbqRPiPRpctCJTgGZfRe6DWzT0IbhWkdLUF4qpJ+bUijCQxK+5NVekjcVy88I4M4e/+pD2HT+VG8SxLcBdEDyL17lUD4NtipTUOLWTW6wP7x9q/Xk60EhBrRVSMjj9p+UcKkYsuJ0E+tbxD0AHirVYHiafmHbPB4ESLtAvjCPFm7a/kZly0l8w1iXQZHVEHa/arDEd+4aNnE8R6cixD0MWzfsgXVNOGqThVMvOPFVOTi3VdXe9A6QMnMg5x/A6/DCu/Mye/ukc4chvrOTMUJoAQchXZvtImTphNv8KfgUllV5FjbsUYI4IAQ8qujXRiRpa6EaJOnvSsLsdHH8KrJ7LxGNhZrY0/NR0rLorYMWnoa1Y/dn0v0XsAZ4oO5uMmI6NwgBScz05Sh0X3SxVW1Z6WIUaKaAku2JZFHU1V5dcLq9Sea+EtXLk9POpLd9z2MJ8PdtG1K6kVo+KTIMXd4X1hJEaXrONZfRu8dMninxxhRz3vA1QxqHmZUSF9rHNsG++I6I+MZfYa/K/ENOWDyOzP/79oEeHtYp+OdFiyH1zUl0YX/0i6OPFPS0nUcHaPgiLuUafxSgSHtujQlgsyTj5qlQRr8WXJtlmXRQDsPkPDCyxkaSDIjNpxsAef8XyTTfavUPTtu0mSCF97d0xNTk0kZZyaAu/A3OFzLBnCzVDW75wMgezSJRYplVZBrTIDdQAaqKMLJWgdjAJDxF3jI5IRxBUFb1i0QA5MYZI7xVRZsOb91zJTOOPgCenyvPc8eE3Kf3qEZE61t/bc2N2E1PLxTHTgrKo3yOzvm4amou7iNOeafAaoYUkZEeaw9+VxmEFPUv9WPMhQd21lpHaCVk+LRgAFtT24HTfx6pHHVz9PSMP3Lwus36IRylYW2pN8zRuPtpQA4Go79ZIOVDQCoelkCwpUmZGhSPJoy+Upkw5rUCfDctBeJ8bc6aR0ivNWEEAGMJvkTZdqLioatqKQPDSuiwVjpkOEQmpvBmReCYkEPhZv79mU/8oLC+xqETQSRBqBfuC0l//i3PjTnDRNZTskKbp2DjhYFDaiUJnG0SQCudJ47/ElFIFZSfaIuwQFOAZu2Fn4htT9mt3wJjmf11zG1/JE5G/9GKx7ORrE4jwMA9eSxtngjTaHuKSjlFUw1pHGz7nytw+lmvx6tOn6Da3fyl54krLPbRnXIc9K/tYKc1KQRivudPbGZ2BGh5E2uVO45AwzZR1eRK5z1V29aWCSvEN+fvMnUQiY+7afAPL2lVIo6NQugLkLee/oSqv0W5JmusZ59rqfeNpCP4+zJivdcVrqRbNYTbr4KvR1vXQNVGlHK8ycKbtcFrFd+qdyXkh6j2SvD0fCb4c5GM6llXg8rZMW2xzc6ZAqqDEo8i7FFbH3HW1wfpzrQCDrhO/nIHzzEuHHvpIQVmJLesT+tVEi1+CSnJYa5g0s5T8aumfDImGYNtIoYDda7HsAfWAEaKSqjUeggl13Lh8LGAxMyuWQ5fuw3U8nRSu/uUdO6tSbkmClUyitUDC2EcoE1KtBCvVHo5cEXgVVI3hFX0fXJ0ggCYbleU9/SRHSXK0PbBSFh+BVmPajE4+A0Byd1y7Q9A3qj/90QAxICs7dBJxHwZKct35X0AJk5DhFRfvSqU4j93pt++r1lokhG+3H1ZAfsvPYtPHv7BvQsr09BeWR65flZPXHyZyGziMAz6303dBTvu7oem0+etub5WXgfHCDFi5oGbPO+EtasV9uVGKrl6CemXtLRX81tOPY7+yk+f+3KuG/63QUt6o3JkP3BGNRQh5pU4wzAKGl1Nluxy5S9FEpA5HUehYJd1rE0vmcjVBCT44pct1aph9nrvtgOXdCCC/1f5Ocy8HQdWXFy8UJkc92syr/Wg+P7/UmAqDjbs1MpUC36yp5JmaGL3NHA0dyk9Y0NXI9hz/9SRrJRXequ4D7mtPLaFE2zCzZQzyIUp15uFc6+oWuNL0vtoCCmG89xYmIMpDVlFNTKEdWLhYoCLW3MU9O5e69yl+EYQv/YaGpBgjV4b3FV5IiFKjSnKtwH8CUU1E2b0Qsd1m6MXE+xDLl5hyEAYeDVaSvzF+puHQZGYth/HkUEEX6kNFdkyYu2aUBnoz1ZEW5FwwDeBxv3M14Q8tfRI/EcLXlqJILWlQKCTIv8Mu1jaeXovc+0xaheBLHAR5GIF+sX40womijbC2GoWJvilPQPjGVeip7TuXW8M2227Kvwc56s6RNrNpTIXgHuOOaunSzyosHPq6HbiO66OPQGyDqTGK8tViynpSncU2RM2Ve24PikOpSDbF4IyIlIovIUbeBPFrcEWILikMmbHql3I29sQquZoNWnwA+QMrDvoopaONjBstVBHBCNVleoE1CJpeeZmSzAhuwy5eAbAZG78LRypueTGN1lI6JPbRpsmMnkJbcjRMphVOT+kksA6BvPLrl/h02sKrkICpZpUJLIF01ZtzLSAGkjz3krECAN/phiRPvtDjVio7wZ/GDYJCO0y4D0gjdrkcXIY5fmp+/eqpXAnFI9nQ8nIUYjDgXwQtBydVlbk25F/1GHktZrbuli9TshjagZPUmKN+qoU1f1mj84SOfC2o/xCLDvM8ZFY4cm0b35oJe9lMNQ/3uwnSQSA51aCGdmNdbeaGCwYMJWqqlHkdL/TkMH+pWI6lDZVgwViOI7kdg9p5TIqDrW+Ijvwg1VVUBsTGtHvPkgN5nMaT5rBQXIDYv4CGUK+j4YHr17DCU6/U2HiYugwJoEpZ2NGZz3DxwCkcuJvxveobCJJ4L9Ukrm7Ocf8CHhkdBRlQSMKdfFSc900Aols3Y8iJ7HrPagxgy8kZAkkztCWyqTZSWBR7jnIYJvmg5iS/9F77/Fa0Ggce86H32S8oOzlNUHXcpvYgPrWlyg4AHDPmLEmxShDOOItlqhJh0le9v+ZAYzz3rcfTfJ2UZZ1+EKt8cON4bd5qJ+fHbu2pbMNMF/JwMRCsRLn7TBsfwire7ITkZIIK4oYSGYFy5RHQexuA3m2stiDbbVC4Og8UIB9dgQKuwbOKAylkBLgb4ck6dmfEIaJu9ezKzExDwWlS8p6XjQyEB7TKUUUnmRVvwZJL74iItFpLOph6BMO96KIyFZo1N5GQZcX56FiqMdK67/BiBuhBW3zcCdVDlESEEYgygJ4hqG1GVmL2Zm+Svj97YlDpIIBqrZDEoFEmUBj2+9o+8DRI5LwSvUDwu/bsNuk1tGvaCIWUCDyUnaswCZMxkHNIoRbbaroxVE5CzeO9r0hRsvw9Bbghe9A60snUGMHURbvxVPN85BFbj/7tiWUmdTYeMN8wH9VqTYqvWFMQgYEXK5BJWB3nHoW3vFzOcyP3/6hsHy5oOu0gPdZCaS4z0hZ6yxU/A8DrbpD9TVNupek1iyyqs8JR6COJHxl3N8m0V8wSaGcisbnSVKj0mxs2Pelwotj+jjBMK+QptD8Jqin63sOFvLO36JRsfDa1EC/56YNUcVkAsHB9SEOY2lQR0UbQ7Peh3sddtrFlL8+VhuF4ydhNLeEGi3rQDmtc71xMdwvpFlxB8OdoLVhYd46O07ELEfGue/+ndO7t0aUyb4HHqeELQjaYT+y29M7z4CW0y/AflsadWB0bwqK9++Eltpw8uE//DJvDuR8NFdIbZmjJrTRUF02PsuG4hAeRi4OUB3dpBkzIxVXa72NxItTNvKiNG7wKPfuiHzl5DVnGWi+v979H9TDSux1pRyKKqeXB9Qf73lwkAzBdafUdFRT3BBeWYToAM1SKXkEm6Wk69mnXXuWWYNcmN5jdw9Lk7IE1quGj66QxnhpaUfl3dapdM+4DwsHeieGAPLcfaxDR8+hOJi0aUXQZXlIMODaVbYCZau8+HCHgrU9rdFkHIJekNVekXKB2CJQs750050zZxvCUNrR8gQ24i9rCJx0ODdW3AjHaCH76NrTSQ8t9lWVDXE0k7lqD5Lx8n13ugBIrfCIBzoCAUlkXxK88IypeSA3bgyFsS5GslaocPkL5h+pLzSP6WkcUZBzcEdDVh3qd34S0nf10d3C/hqAWtPzY16woZDxlOd+RGsed+/VlPUTXiU2f26ZzhwDFfw8Ervrc9x+w6vPsfT1XDRdKyE/12vzs3ornWT78pIgTd3P0KPy1rRC93fM6pHbdVnu3YczHVrsPrU5c4cdcU2w38EIhx0bCxG/eb8IECxckXlru7RfpuwRp8LVIizxrM5mN+/MeV7nBnfs5lBm5TyCsi6o22Eyqt8Omzigr/rCpbfhuL6+0nAY19KJmtAAfFOMvJcFX8HwGSRkxt2+mOCQiBNIL54eWL2RxJIzRw7qK9FSUR4K4M+AIXRUVQFglObxbuOBw7vm8OguoS0xj2Au7ynBwYFI9I5U1qC6+NLLVLtbYjsZ3sQY0/y3cwh1gU2t+NjwoQjvQhxREFf3XwmNn2djTRtwEXYoEvrXWfjAN2VukxA/xhW02BC7xgXtY10ByCHqavNVxV2+EFh11PbMWcvBmb9B9O8eYyrXFy1Ngmr5JfPr0tQSpCRW2RDN7efIBKsanV5abfTInhXpJwWyuBbPkL4KvxH165EiQ6SHOBx9Cafp9qD+vz5wC8VRFg2Tf32mDCz4KdW7wplFtsD9cNW+n3w0+A9EQ9tE5Fqh4Z7DTqDRdzU4ainh9Sy8YrWlYREl66k/wqKLVWjfd1uyTMAJlWzr3XnhYypas3cwl4U3OS9zUSRS0N8OJeNRcTnzPICKr+kM0qFgr7Oa9dZcZme5O+El4y965/7iQUEqZREgA6rc+LIMSxAPgush6ccHhz6OGtyvXHfWD+TQWQsbhm2tP9owa4O06KkILCYBTaCwUsGxp+uLQZ/QDIugdQLmjCmfd2RYTXhtg/hyJCOCvhJwxHwYvQh1EFx/5iNuhFRHWfpqYnZvMR92yrxPgia53kKw13sZwtjr7amdjeyrYqZ6FpFeasKydyh/E75vqjDageU6wPIGUllfdQZWXj751n77Cmjba1gcQMXW/BylZK0KgpC/J6KwIMfOCPPSb6yMBAhxKZYV5geTxxylFU0sWQjTsvgeDzVRfWMr/ciVH01x+tT7WDM5AlkSyYUbGyiKRlHNdNZFVNDqRTn6u9mujFvni5eqLgiB3RPrtiEhzbRf6CtjPjmsLrlVzvfTsPIwXvyivq17887HdR8zkTPd/WJP5flfaxD4fWV+pxvsVsslD25V6x03lnl1dUAtppjr2U4AH3AyxOxL0fqhqTI7gxGHiBbssDYoSn/gxgUEiLaIMrpAwCPcNF+bkY+v2orp7OH2ehcrISZ9R7hpbNFy7EB5XxygOHwi/v2WyPx8LHQHsz4eKFxv++8qB0K/s8QMmRrqx/rShVCskCkBFYL8+HaYmwDsv5qzKXlCYErWNxo6W8QaQn1Q9f4hiaBDKc2oKc+1L8oANCBA9dO0kI4nlEO8PJLliemxaswvnvxpYDONVH4g2Uf9ozv18pmT7B2r64tI6ExUkW1QBuT1pr2XqvFNpbPHh8FcsNXb7810b1GAitho7q8LH5hZFkb86084zuIC8c9aXM+/TkQvJwQDiVpnWsGSkEcGXl+JVu1lEj2hTrS24YM144/Yj/nfSU42ufixUt4Ypqdb2IXfMdizg+dI0EdNR8sK0RGCVXJS2e0fwGgP2/uL/coiXFtxBV26YGJ3DKSaFbUiki+pIUt+0Ui0KgRfhPbO+FaQoeSQvnw9cUuGyBrYwXSLKpW0pKOnauGAxEEODAotULsqlHKWVtnzU0Bm9WrgyrSjT8HWQzL0Gwrv3+FQ/BqLcPMW3BX0dhviae2rU2v9j0Uh+QgPYZojOCbwDCBf9R5BG8SHUe/kUUnYGai0mh4JE/jo697qFEMNH2qE8PMiG+KsbYnsAGr7liI7fM2jgLSEIVl711r8bGbCZVKN9ssO+Uny8GJ1QOs3D5Y4WwOtp2VhPJ35KUElQIF22I3x8jfv8fS8PRZvZTaUZ3TrUYTX94Hs52AsByxFG2whlOk24XIutrqhhN+WJDfURORzgmq/jZWpmquY7elUfVfKTGQq3xLlvE5TVUjV1Lg81db9gkuQ08ynyRtOxlUP5CmtTRkLyg8g4mtbB1GUbblokNtl6BMAA05pe0dNqQxtSxgVQgME0l/dSMqaFOCZHykOWICiEBcvd5vhyZ+NItgCSEgcug2Q8b2p0n6AmSBe9xIrNzkkiZaoyjZmjHnBtBNAceRRg/1zFfKTbsRCeomoGuj6GK7OxFbIfiB1jJHvZ/mxvhYQU+2PPyuqeeKkmjPaXwMI/HBgaWGnRshZ57Ig4dIYVMNN4L+ibDvh4oUHS4J4CtoIQaa8Wgzf0SQHh8/J6WKfF0lu4PkuctLw0LJErK5daKCwNilCgQLDXe+biiUSKNi5FFgYhFC+RWhREOvow2x2Xv3GAM85NUaBj5ODSHsJI0r5W4ykK5wBOCrJJzmrrRUNDrfqb13JHEeZ6/0fx9Rbxso07FOQ4hyrxI2CV/ZGaDKy0cDRYnjIz0fUu6iB06Y+E1ThSMa03x+7MbAto7RYw+C7SRYX39O0IvJtWr4F7yfCsBhw0qKc5vSmVpp5pajv0fhOlGetczL3su5OkuiNJ46Q+QXRoIZGakWoNu99g60ipzLwF7nOtg9RxqchF+hdE89b1P0JnyIGgOWFeZeKxEoiABgRYoHVv3tyVRWKv7QPXA4nS7cRxIQX16gDWeeC+ky/KgMrGJwwodHCPJ1Kg2MOLG/oeolgDq7IBZdnvkHX0vdrFQYPtilSc476I3Bf0hbEhWOMiDxKogI66tI6+KjdeiirhbeAixmfjqeVeCYAK26qIdMhv2A/woTaxAoX6SiLU0Oxba5wavJOGp40IQtSbU4oeqZ7U2PoUVm9kYcXiD9XQRedcQt+rITqiX7/rfn39OjYD7/xV/nsdPDMsQ3yKTyTyvFgrsY8EK4BxUQmnWu5tG9hd1C7npI5cBTmoh9/J7d73n14SBfN6bl8dInkrSEXNHam1DcvVk1Kcx4ZArISBFfLwbtnmoOlTOhksWSDJhkFofRt01nURu9AOHUtpOt9QpLzU+H3H74N8Ap0h9zd2MyBXkg+8aKG1fKI+RB8AIccm2nAkr8B/XiLm5n4BekHRs9Zf7DigDpKArooLeZzZmRTrPRYFOk7nyIo/rHCftTS05wXwyX4TyHb3YB1u3+gR86Fl/caggWluiOoo9ps+hJXHtwt0VwhP4Q0/RPzNd1/SPZ66gLMJ6Ix/Z5YqUs1ReWCbNJwPpdCcpQFgV2W/6BHDDnzsv7Qh6uUr3xjGLhdLdop40y3Uc8ckOrb5gY5WG6lLFZmDwKWE9t7NobaRW6DfIqqhuNWNwawVC65pW4zZdGK9R33NBW9B85FJVwH07DxV9MO1+0PonyzFBnPFM9DRiiVJJ6qlctfBJvuFSDzTOOdKGE3OnHPLeXHKjFtvI+V3Zj4Ko8C3GuILwRn7e3zUUeNNQUKt7Jl5wNKasTnEsspO9R8grzWsWU1MzbwyqWQJviBXJflo1nKF6/TSrtxOU1Gt6HDPZa4iA4taJqwlKB/TFAAfQVEXlfV350Ipia4+Ofgr+hyK8WoMz37BXPVGUEdUaicZP7wKrm4MPUqX+kPjE7lhm2ACJmRfOfASqBM90v847h0yyfXIRMPoIhzzqO0OdF0K4drFdXAPo3wvZZBxbY2wUNCUjk5K6nP/8+J7fGZRB2qo1/1t3aaT0zcoZeHfEpSyF88AVtbBzWaMcoU+tcOeNDSjb1S7lz2ae62Xef2611BBYEicgYZZbR+6x8rz6GuXCE8yB8yBy0Dratwh9OTIm3g1WFnTxf6Lu3rf+4M31dZrsMvH3qv4MgjrQcQj6uaimAEAuSCf50RZIX/HgHNwDsEtI6XnpapFSRKviRuABmD9Ta78SbcAl4Cj/JdCAC/WKVo8tkPNDRz47bjGdOahj1+PmVUhY4DtxGFATaJQB3brlSRUQDd0NbYyoVIzjmTlSrtNc1EU1mxJNTSldW6v5QFvO/f3D1b7ZQrUtIjAyj1hgXunbg/rK+Mu98iab6L1tZg6PW1Ws73SXisMySyOsCN3vuFbbnAKTxeRk8xF33cZy+KgPLycjZAq1hzOC9OexyzUa08r6ot1bmFTH9cUC12aYjO9aT8gEDigunXLwhFXUjZUaFGAZN4ftcmRgico5hno6Au9h/noa/3bs2Vkl7JeUV3Gsm6InNqcuo5YWg7QnBBKl7ZkevHxW6xMraNOLrMTKcAgT3jSDlswsKlBJe0mWm5mhm2hLAzXhlyqq5Mb2AzQGXLNZSULOWHi8vCfD1hdwr+8EIB3X7sPVNROiOkBB/dB1+gs3PCKBSribwKiCPpv79E3vakg4NPdmId/HqWAfaHwck2+NR+APhFMZFFi1XaohGjtru8KE83BzD/a9uScAT9jXMhfHKiv1/5qMd/bNm6hyG32YrlcJHsM05OdDiBxHkXFjCdoYUqwkP5Zs1TZ0lJHU5Gnrz39d6KKEMdQbLvAxAgpQyxMgDtuwCWTU1S4tSXNshbc+15Xc9WKI7Wi0/akpfVdwB6KyFCivKdKprLn/ALQSlxRrTKClyjmHnUTwdq+qfP1qPTH6sKkGh8woU9AlbEM01cQE8h5hTG4r+wlcBS3WofkUejZuo+9BP0TV+aLSnpSmSrFw1ExNRbKHnzdLxBs631cMA2zmt9+6lWJq2gXlyNz2wctZ6ZuXSfII015Xyy+BF84qjLn+4Rsiv+B57qJyrxB7cvbDLvf+L8xHo/PSV1mg/3WFbnfcgUwJ9r3KjYqUND9NUN/PHPn6QKikvebpnMxtftiE58X1ROBS9ZET/aWANXICk/cE1euEZYBINSyWJh8pPZPDZsD9duo0B2KTjR5xUdOysWfgN2CZRhAjLi4bA+uE3ChYc5KYnXWc5xNfL2D8AupxKrrVNeIYeTG/gwNZQJpzmkfTbQZEhBHW6GSG6ouheGQi5IUGaN7E+VAo+vaU/j3bPyAEQfhyODTOlBhFsNr914P7ugVr9wuY42vP8cbA5PxrSyt2ceK9JdtyIa48jJ0DN65FYQUuNUfcdVaXHbXBlUiV+n2TsXX7ghCAPEPP/TkmxHl6eghUlx4CxYXCY2SvvTD4rpxwSuo7d3CBJ71OXfSCAi1X7ll7qV6gieKrFJHrOUlt6Y+I4Drx8AFVi9K0+FnHXp/BPr5SYi20FJkyUgHWWhMMMg05yRD6RplG+ZVUUXUGzd1f1UjjbUdVt2d66d6g1qjX2psKXqrt1wvDb8DQWsE4d/IViUpgr1naD0N+6jnGdQqQda/3fkTIHe9q6JeZw0nOs7nLRDcOe48zUoL/tltOZNTAgBiJtUE64pocK9IPvtsnORpJi8qdusD3GTr98OxcgqFI9UgIvFVF2CUmRrskcoqb7R+LfOM4zO1a3MDUKETU+eUX1GCtvSTAjMd8bpVjqz6qYVM3hAFNLAvl57L0AaFrPq9Odma+s5vcyivjQhSJIeyreKl+yPaKrDZVyVLknxGijIp2x1U9932HgmDvNbtNt77KkxuhSUYuw8HKZrGy3psO6kesd26ImBaXYCtv4drLMyugb3cRAIhC8yHDdEuuGc9okDPcNfk8mOmixLy7EvYaffu+E+ULnh7i9yN+pwiDXeSg/RM6Ozj7hCAGVIbiChD/K0qaOriywJ1pNWOi4/0Rg/DyQ4ZGnHHzw+7Yy+Uvm87exd9EXfxfu9vDX7xk5hMICvn3YkXpIXH3wZVRCquPnMP1M+wFraA78Wtk24gQuxrPXxGZwXnL/YHl8gL6kK5/300rwCt3sc3NJx4KUHXzeq75WZCg7WwNvop7R7KC1eC6kwIcpXRvUfO1VVoUtLFPuOnvw+uLphrE8XfjWRmT/Qt5gajs8jjiyYAStFEpf0XWBDgJHpZOoxPZE8KnWeHLi5HQERCmod5NR1u4zhi7wQ571+KJmkpiLAibOKLPgjeC3tjr09f4sqv53nB99D+fB1M2oIWl23lf0ZJ7l/WZ3G/BymRdd8I4mVY1wD7VO3Pz01Evp7Ku4dfR2/QWSWH1t1khRgu1he489fx1aPIy6e/e5iAlC17NX4QIuHb3+5TC2hKzt6xHNGOJXrrIEo2RLjRLCbuXTDKvHcBXa41dSiuLNsxOyKFIvWRJB4uHhv4dHBZBR9yRamEoXBlyYsmtiTgrNgp4FzWTPtHg3p8jB4g4xkSjahvdoIfyIMJfSlqD4xc9eh0hmkYIRtt/x6W+SY++BFBCiuqrQl4+ZczB9YXEI+tnaqk/mB9ZTqqYBjtceN/aEDhzui3Q5b0Qx1kd2uYaf/y88TxEeguiKZAS2r4v/dcn2JiNNiPQeIBEQwqBeX6DggIJRputd2kUISIe/6oq8/0i7o/scI6110Ni61E5hgq2Xx/GOyVw/U8AK1HbcDJTcKGlb6HtxW/BhLuIGUOL6Jt+0vy5i/WJ0/JgHwQnIiGvPyVirKGljjSmhwTsEjz37u2nOhCKd1ij4LY4KG2ICU5nN3dIxW5+6OwBi1hlhtQHKj5ng07F0AXeq9px0Eu2swnniKFu6ZrAfiiwmKCXweGdmg4YJpiqGmemVAoiQFjA/OBZpTpm0vRd5AFDrEDZ1aZ01SWrkEXcr+2A+vB/lPbazJxGpxNk6NGyV/pGC0FkyTjUnkRK9RvEq2pribkVzvwvCqdZiIMXkifHlyEODW5zcDudR49aEyJaDxGPby7XSppmM8Zghps1hDY93ELZSylz6SHQlT4n5mOYwOwWxN6fO5dTjTXFO1SJP3P8vtz1VJD5XOIjWE18hQg7AGaCWqJJ/nSAg1LMUS3KNQlNP94rP6r3zsB8NlMnnIdANOL0JM3oNCWGAAINHPKpcSHIWrCneqNzaw8esfsRZ60WIA9kladW67tkU6TsJB9uL/h5yE0arauyeQVKEk2rlwb26jxvOi5KXws0GzVMexG/YT9HU1UhTpHF2+DgaKWK7DwBupcgyXGrm4FWfjWJZnT3y8KlyrK89HEzZdx2ZD8P8YTodOid6XQDRMhPZWz00yatFbBBcQTKOZOChv307dj7yuuxq7N+2B8Qu2QNraUSkg8YgiAdJknWrak7K2iPBP/+dJXXeVLxYbBDy/6bS/ESVgGt77+DCPJ9/e4Wq2mgPBEA+Wm9xVvoCbx6fVQ+n3jL+G+orojDqDHuhqFa6GtW9AZa0eLMj9blyYbaYuQJUYyDDzeqyDezC2l73H+iBOTWgH3gWTMWtXm+6iveqaq+NJilukcuBqOrQlxWApFbrf5siiOrANeTYw/cegLAfTv9rVXAVb2730/ND5DYcQrGODmNU6ttB5Owyss0PRx4g9Io6DT3IaWUV+C52Udf/w7FhD5A0HWMP67+/TBb7s9Vl6OtItx+R3TPvuhi2PG10q7dRgKcUAdRcgueu3QJ4CkMFyEyrzdWx9FwKEoI4LzseTDimMMoOhipPqAnWfdJ45RvuGhb0iFTAFkEaWFxMQp6N1xWxiNLrEPsD8Zmr3d9F7XlPVxIBLd+O9iM4vKH3ga4qcb+F8fsUzsvolBd65m9PFs6+zBxZ4iKIrCtt5dwGLSkdNgB/u2bR8JLaBEbiSoAH7HTwQuH6uPJi5BgTsd4pIc0jaqo8oSV0KHKxNkFitfP/ICJItNHV3FK+ZDkOp7TptiJeLDUs2D3F2VE5HikiDM9OXr7DQUbru5hzz6l0JWlm1hF22gffZ55SsTqUPJcyTcIm/5q6QSllosIlscuMvV2mMAuW6QDiTjNUOkApXSspKdXvuRANq8d0ROJVNzJbm8lI/WEVsFw6xnNW+Cmhvf1dxCY6HSUlo6sA1xlGhmquD8sg9M18oiyol6Z6Ch03OdqLYgFv0MrOKL9XKmhtQH9VXpjPWq4qeTr2rjTcC1rDeT3RTjucchuqPcus5r0QT1BltqyPegvfdUVXTYNpFvMVVZTymFIWw3qhoZGzWkjx4i12BeQ0Hz3kTZES0X0SolGzFIDjfEUctdh3DZ1vsq1vQGfmjwqaxc5/Itqnn4QqOxdU+HKoD+Hw/gLvOc4XtEv9LJ3VQUA/QdFP9SFv6HxqhaTWshKswQ6bcbHmVvE2Q2lzYhzwzUrFZamCveO0b0X3TEAroEHurad6SZqmlg4/cFjFgZKkUj7Lxz7fdMOyVhkMpMi58qvaz9r49752ePM9fw4vC7oVZ82qpeG8wCatT4/rEjLSiAMWQwXFzL8m8ZikkR1WmeyVHACl6I0BcK+KDj3ZzoAvUfxLdFRkLtR3A7iQsBMW5FxOAYHYR0JFI8QhcJXK94N+VKQa+f89g4UTStNlDxcZH/gdv1NZdPWJDs/v4Z7TjQNC+AAbrgR6NwE+/xb973+0hLaGGqjqYShDToezSrV3DzU9t49yTTQNs+c8MK7W7rJTavcD/Hh+BkubEwMOpQFYB7UuPjNX+qXTKuERmpebUI4EXI019ox1IbAlg2oCi89VvtozRgbCtt2MtVfoVqxJL2x1VorNJFYlkjXQAI1jywkBUHn9JTLJvxnKdiBSnJwhwHK4Cp8EDuFkQqdwWOFjZbcbFckflf5c6BkJoi8vXSuhLNTgo7l9VH1JBopMXJiyBT7ZtQ6crL9907ibCpMINQoa7BbrwOyMNwZHpa/b9owJeKmycKD39A2UHfuBpClqlKuLWCrYCnIT0gjavDU6UFSrBmQ7jzyNhwl7emj5q/sTfxRL0UBdKZaYAF6toi1cuIE6ThJQrGmgNOMzwqwDvRWNVQUC4HFYcimOFUnpdWfhG4hKezt7V/ZKn7d1Fj0K4ZDGbcSF/wZ1MZlUK8Zr9vYmkUfKG2vSpvq5Zof6oOg9QzWWOcdgsjl0GgIO5HHvSFID8+uGOP2CAH673P5LTxNfeTE9ialJBmNTJ+1Uv1M25q37r0hz4xXzXle6TdKj5r3T2xpYIpEzEsWpjQST+w8BTzbwvVeXgxjEs7v3J9RK5EYFem5prqCMSSzXipuYWFpok612eqPvQdM04Xl9ghhHYt7uEE356qZr0S7+XrUynIe9SWRAav5TIbjnHh4Mg0OojPCrV1QZGVn5N2Q/RdGVzowAplE4Z5sU1YY/WD+Tjq1ow9xMQVU9GFfBaJOiE3/eLfq4NDgSB5w4+f0pioDOR4JLlWDAeUXGjcjIrkip298nbe0LeZCzw3zadtMziywlh7TTyfSQwytUlzQX2gRoocx7PWMnOciJ2P38VuXM2M2G2kII/coCpMWwZwi3GkAY9xKC6Ez4CtcAgpGZFpJAxC6Tlsco2tikzeFGXRRQCgCns/66CDd2rhXHscXJcFbFkkdcqhZaUjQyMcar2ABi3V/Q7L0acHOrFTDwv6xS7M9zhkfcaMxRApCYYapUgCoZK+ljhR+0i3wutmi5P061dbee2FSxLfPlHBeMZivr6J/bcPIVOffDjMVcDxMQmEiIu2a5WfaH81quqpKhDUbvHMx7Hj8t4LOzZtLPKwwNy7v03Elb3kg85x1nWtop5LE18/e8AVtHO9lzKVUHDKJOBGtFz+w4vIWJ3y+2Pn+P7wmogCQwgzLVnMBFyG7ZEhcxGKEl3kh410lQK24UjM8Z0kqArBpIAkonUz8U2P6wsSrIPLboxdPM6duqEU9TJaaxV088IVbh5ob2DAz4T+AAfApJwXK2y9SFXpqpgDHPasCETuenyewUhGimsiLscEAlt7Z7rL36LIFNIfGIu5VDVZJ4wXBP6b/lwLaddaB2WcvLKZJqiesSkxzHpEiX/Xh4OXUMsF3g0go1GJuFll5jbyH+JFPmi0V2joLDUDq4XW37KS90KnWvYlTDiNJXKjIlqfIC71AUqAUMaPVhv4otCAW1VBiA6LfLW60GnRj6yBjKcUsJbJFTozH0rmVa6JXnp7DEWjvskTheU8H1awBH8JyoEDqgUhloXjmdUjg9aF3pi5tr54VAIMjLBjG3qrvWhjFHY5IB6mEv57bQPMG6fQ9vmhimc9sQY2Qh0TLEsbp4TOekMgbkJSiDsOcN4qH8WSjUxCbjTPa1bjaPznCVJ/i2UVJ8yz29+wkRKXxHqFhT5WHvcH0sPeE5qAUhW3OyOBzkMgWT3HHLpwu/GFmM6mZgY+om8gCnGOSf+AJSrbKIl+ch2B/BaxvBa4BoeGSR7lbs4S9YGG28U/QBy8ZyTSYpWHz9djWyTpv6LRnBRl564XCqQrBkxvohMBjJJ312weuuJw0nfF3RJAEgHXXno57nTSeqVqykHKtLUOQ5hpr0jRZ6Gupkhi9m9cGi+OZua6FzVRmIoBOKNTWCNHAeJKddrkLTlq3C2biKoGsgoLvOtVQ0RCI1JQxzNH0NCKQOoqP/T7iJiB6zgBWsznCMobWOrzUXfuc6s6SPMwMULOHXReah88CJ+D+4YE4m8V4iBHKYGsHSHwQx9da0hQrhAdqPd1TEEhlcRAjGYd6ZWaU9ZPwMZDDz/VW7SQgFdRPHdb6XRdqiCJzKZ3Enpz7T+Y2qftM7DWOOppr1pDUsJ0Y7idOOV7XJGdXpIKED0S+eDyVvsScGBd73cu9MHSIw3ZwJyhMZkxJxnsn+WudTj2yMFsyEM1nKROdbdZV5TG4tAfyScz54F0TZ3QBC61A6lvqooEQKdjDi5RYRVc7maQaZlZXrb78si5JoRDHWzgWFnRx+XwTu0V+G/0oakbFR+4IdzMVYQU2rgK945t3EUQ2QKmja+0hja0HN941VyIPGZzEWJwYhq5hT7Ew8CamCbqE8Z0ukfylpSeiIU7redrDij1PDBhiw+CAZhk7GiQkLQIEtJhg+rqIToNzDdeS+W8QePRn2L9hc8Ip4l/5ga1Jxk3sisGxPD4Xn3hWPZBmb/2tXRhcWm5o6/8CKKDLcsNyhlqzFnGP+SgG0zJ39e7+H4g7Du9Mmo7j1HQDYQcrb8zrFAXBWahdFZrJ6kYMOfh7C08nZiA6KwXKHLFHbieVDApunNyleQZYnfbrb+FkM7ZY4B8Yna4WpWuk0MoljH4eUL8/C8XAZnPz7gTXWhB3qE+Jqsm8sF7QC8GUTewX24bfwtD2Bj4zx8Q91XH//LPqP2szk9ABLdixUrU1RClmiAMj5knSjo42U0r+kTM6IJEluiiGC1E7zwXLdq9A+kWCg6YFwcgJCcBl9oVh3HPB0LUpI8NgFXiXWLpXG/eAcheC9ek/w8ui73SfK0ARkQFY9kCwfGlHkqRlbA8AMlpTTzd22vXdwsIWPvaDoIFaa3QDyFpLTr00jNVwB98IC4g/4XVgRDiMYWDD74GKu7BldQHFumvJtDe3ZeD4p3ReTBZJdgV4QMBmPRhcClpvBeUfT64LrMLZXQKCRHJ/F870XIQyf66auxfr9uobylKEk+lWvYoQZOA8VmURqBInL9YanEWFHIcW1a1+OEyWdB0KtDPVR/ZDy4wBdtFNb1j7S6KWgi1K3dTdjAialJLwMz5G91SOCH5g/pkX4pMhnmP1dYAmlcrM1bh7oO2oXZXCuIdXKvOR639oAQQz8oTnHnKqQhiQ5aL7/NRtDo5tg+EVCzbrVv261i0c+JYA1ZecKKFM9KI+Tt0BNxhGNa5DuUIw8iteV4flcl30QEGalzrelHJCoxgSBC9R1JcuH25VHfYGPfHPbtt8qEjhnGis+fOukTldv9J0mvASuG9P3wlco1ywpYr0J2uWA39k96jk2EVV6NCsGwr7E4hIDo3aPcstdPmM7O5tY0D7YI1eSGSjS415wMwAgjCcO11Q/yjZ6NGen4Dc4wtmkZxYCGUxK9W4eoecfVGwQK4CmXD4x6inZJEAHtQwZtXXSAm5htW4lwygunyZVHRsHSgAOO8ND6HkWvZLuNAXhlLC+CG7kwD7Yc+otc9VO8xC+0S1CY7Tt1e4WsIXWrruPBrHzP0pBL9tPP28BFXjAV9oCjKxkOb5oTz9nbKn0MqV3xmcq+1Ui2uJXurOx/cQz+VJq4sfMDOA9F1LLFOPkIaPk/K9t+bk4pw6IHVR7WBQZQLuqZUUT0+FYpGBg7UP/9EoFMihCERz48IvqEx1OkZb45NeJ3ODXPjapGmUMoFpztQo1rETA9YAtNJxx/uKgJ8BKrX4GNUIyoEGVazRmEvod7x9rV85jiXomND1J45dGGVu2cuREJPgXYOJBSEuQs1M01ln7mqQxWd+xbKD1fYiiH6yUACJ6+Sjywov1u1gcvZK9VPvoAdBoIeSOjBMLjfFMC1+jr0rNsjH/jZbBkw0p8F2TB3bZwV06KBXcO+JCfFJsiWl0RQkAHEksE+uL2rK100lLC1ibmRI3MYcQ0ZHBCTaTogZDWoVlao0UZh1tBu12zqCwwv4BJYPelRP2X0ARNSeXa3MdN9DbeNZi2si5qYNq5J2Wu127Gk1rU0ucEXofHdzGCvPogS1sI3zdVGjyhAUvkGZztrGConGUKvu8prI+MGwBoF7/T63OLb0QqgSp1AVMLuSUt+Qravp9Z4C+2s0zksltcHrHy5g1OKaqkO7cOujaKYQTfWf++q4Um0cBV5+AIdRZHnya0iXoWTB2BioOoUnx9zO7z9yg8cscq6D9I4/nxwlZv+pG2U0HQ7rpUaqLDsSfJdXfX1CxiEbYfg9uspsOVKdJfgT8c2QVHvTfSR+2OzjyyBYo70vshJoF0KrkTu3mrkq2AFHd77TZgG/jEhyrvtSfmSSwSfVMyj7yqLa3acZZFbANYd2sdPhE09xHYy7hRsA3Xnkfm54XKV9iUTbLVU8THMNHkaIXisxewcVE/0DdffJjM3GQXtsDHKRsbDQ/+Pyv56qDi+479fse8MNgfd27EXMBTtInwAZtrOfQfinpCQHNbRqbBqzoSpMZesiR4+gNpO0YGb0BkVXuXuFH876UoEAnVVdEn4ppNQTtx+XU7cYmOrzpmpyCK+Z2OsFeZlYdWqMKNRv/I3O36cpJoZ47Vtfrm+idBKqlAqBlb6M+OWiuPCviZSPT+F2cLe3w2ldkmQdecYLpiGLazpSFt3Pu+Hv5hzyVBHqgc/Jb2TKQS8tcYA7CMyPHgcPCG7yI20DHX9qNjTuD5bppuOxPpAovnSoZQXVIEJgG1UeQZvqamH+yDee3H5Dn4Fx20qb65SpbBdM8NJyP3AypC8s2S9TGV7VjqR+RXyIUkZ7EFzpPx0mGYQMRJuVcVemF4oe1MLxs3ueqn5ChbEFpH1R8FbMpVCoe2Hp87j5ZfmUdwK2Y2G8h/Qg+366DuoDEsb0uOlfx000SKH143SFx6dsOU+OrT68qHX468mOo+KaVyhJhHJbeoJwypOai6P8XX2O2SW+DOh8Prg+ifjQ2IPsdKyD27M8xMw203P0DqKnbsxRKolOOZDKKDtqON0ae+nRzDf3rpvrXSj5QNXx7e3+EsYzvpPPMEqPkQnbUM9JW13kqvStAi2wHWNyCeSaiGXgaFPfh2Q8zMWwcIdLbzM+hlnlvEbWD2PMT98EQV1gNwAlfuf9hYmTzCbuQrdeu2p2FgslrnsmsvWlFrZt8T9wGkdK/uKI2tCVasLX6nglGrmcvOonINV6rBsNK4QAHiVnK68rzEkVAyK6ZWFJhIAeqGFhFWQAfEIgd+NMR9vQ6GFy0fNrAI2qJc2UYtbTUo+E0hSc9maNuZhNhZqOnFQq1KlKmnQks6tYL7Q4UFNSm619DSeqthdt6EuKktV6OKLDAqtBB68KJ4muzlxG1ciwnojtWrMQbz5ooKDywvU+dFMvpGyLVjMBB+8ubWXxp+TxEACM03Ois9/TRWF7pssE3S3Q01tigNvRNCELpfQP9aVUrmf+nhoDBCcKINi2cC+1/t5CO+A8nYi1Du3+AebspIKpVJvbkwoNXO875Dr+veer+dBS3OlKwZm5kOrOGFxs1w+B0gPgjcPoZkL/wkeP/BwwQCosoV+SPB4HxSN3lhjOlnfP06PLrCITr/HWdGc9+4NawDCdkRSlJIgnRlMjzU7XNchxWgt0Xy51ANXIZlJQmw1r/zo3WvwlgM9nzoWOLcbUYHI0UXYODoT8hkjVx1rPDbDyc8B5BeYe3/dicaySMGMtBD9CHRw3ydjrnR1KIyGJ3kMqxFzHnCZyxgal6n8okwjeR+D4rB34gqTr8Htr3J57MnIFWAF5aEzcmF81RA8qnpmJ6r+2r43N2+QxUBWWsYmC8K2HmwbZUatiUA0ottgwmyTSGVLuqBcizpFW3E+T9XthtBba3AfW6g+0KuWK+RzW4YI6Vg23N5Nsh2arO9D51vxje61VwmzGZ9a/qa0PMptF4Q3APrdvzcbT2ZSqjmpj7TYW+N03t/JoqhyBVSvf6NyRBHJGxvUVb4JJfYyOZHZa7g7TGggbKEYJrByC6MguoxSTgtMfpF6rxV+y3oUskAPWGvD3ecE1dHaKKSDSYZqqTqJVoDX9b63E1QDcoNNFM+ALMeB9qkXLWyIUWHYRLEVWHeIJPdRzs96XrWuuWeuVWAkgcVQ+yvFldIGRp2RZQ9YjUjy3uvFi7/fNjvSXbhXkRCpggl1Vr5eA0Ek2dxDkKn18t/IhycWlDvoXENutLkM5IbafQ93yrDGKqT27aSQEqOw76wzJuMwkbFuStQrH4Xu16El6Xk8qE6vCmHLDS01vii528AAzC/RKfCCpvzEhFFKNC/sDPvBlFaVG5/4h4ItJySTwGHhPLfmr0ETCHTLGseQR62+sbVQi5T6YNNjaC74WxfEFTtQSok3Jazsxn7kEN7846YSuFg2QZB5cn/a+xRcwTb6LNTTN9HWJm3f4NTctJC3tLGyob/jCzdI/Y4q1VfUE3xx5C7iCkY6ii55q4MDItHJFtccfQW2462VyapeETt61m+T2aBL6svk+21CsCmyVBpRXCn3uWR04J2TCaynrIWNr9zC4KdkhVA4DnSgKBvBhwF74D2YD7AutfsE3I/WfcnufxhUzFTLsfTz2JXMfTpMVKwLfCSCmJ5EhU6AioJFkgSD6fDAqTY98NHzWnr6k1zRJERC/UKAn6kMj/uEPv9Ut83JO39x2sivgHlGFbAPyiOUedX40Iw+7SNNfgXnUrVFUMBXratZaUgAe5/Mg4CwRpDtYytJbM12Rc0ZF6ZwJsqfnHO7MRbul8bop4RmJpdJ8zhkTPkyoVnmMPuoZ+nMtryawx+28kS7qQTm+4f1u6T1gfccWDSht0B4t2tX3DjTTleAIFExnXNwsW/sh1DJBHkPi9SHNumUw4GvIBVlAv8jbMmJsMW1m0WEyzJezasLatg3FtZB3Y54EuALopRRYyU7WODFHWDbrXCSpUJrbLou2LbItcfjGy4lJxP4xz6WRLqkdvb75D3LCaZo++RDTQXHrlzlOi7sVbUcEAlGmVPfmxXTdlElC6Rgt9GXgVfdxbUpTKM+LX++xIZxFm5by9TPuDOY1PmYVOfSkaB7zNJt3RUu6kN/errvtS+DfhLYTduXLpXu01O7Q6jeA8ctLtBZ1B/RX4OrciZJl/7EinEf1s9I06NbHzdNBHho48sgQOw5Ms9azaUFjWcoH0wtwG4cjSttnJUWAaAjebKQYPCZW6ABjAdQXpGaJt/PfCqOxTNsEszr/kohnasHDAXZ28Z1r5mbUtMRc3muk1OhPZuDBhAJXcm8WFr9pOhF61r6ov6j1iDv98zLeVGeuRSWtKTJqZWdvI0irWmknNlPr8N01YdCqy+Vqd9Ui/vMCLKDmtNKWaqC2J/9AlZ8ATz6QWkSlYAKEi9c6WMnQe3x1h37iWaC5ID/LpbEHaMr4J5oSt9v67WITHLDs2Lq06kraIrBQNa9NZ3XlmpbJpg+ay6Cny0AwrAd0UxfWDRIXCReqXAmTKKV/U5Su9aAdiqYnahpiabX2LJXaCCn11JaUxr4yrvWQlstSyFtp6oP2iYb67q71H7BIqUHDNkK1QoQNuTmpwuBPWTC4CIpXqdDPzACQdp/Q9w+PhxoDV2gd+qRTrYd8VQGFGhVohGr7PPoJaaoO3fG8CSpG5X7+Z/VVjQd5YKC1jLeMHcy5uPwbFQATy4JZteAWL8dgnhGKlPlMjGr708PeDxTcvacteYrBge+dacK+fEDt6hr/UWTKf2PAkF5c9xXhiBl2l+ew0RhQoraoPZvws5ioWOt7S5PUoaWuTK0LaUxrQ4NGPAqYoIFK/b9R+cDYAHcUBvXPdeON1TMggvx4aTHga7X4Ht1VBokXQ7UyXtyzQuU/1e64mQIO2l9Yu4fAshaTQbz5Rdkaf4B8Wi9Pzgcea6Fyvc4p2EJhNTmZuMW54nSDLHxsYkwkTd5hVms/b6xS8YXlOUu+9a3cZlasTiVMK60gV3mm2l3rmZhNHLS/WttuPbywGsZ0q2l7vye1xYeJKop9AKoqU0qH/ahw4uUnNkYCj/2Ic25wCCdifF6ygE5fLUdeSb/zf1kKGc7d+JbVPoPxSwVOYltdXKxv7Dmyn0Ls0PvTslgpEUeoeMh1GfTav+iVYdl6cRvcZ3gTDPPcJD7EU3PhpUBWe9nogI96PH2TmOMIB59MawTBd4jpbkZ6sFUr0A9g3Up/KktwE3gojM6DbeHtE6dXUVC519kPGeqIvkEEm0iF4olW3EtWmaZE7IDsrUG3CycOmlm5J/Pz6Porp+m9Z+xazpezA/2x4w+cKh1E+WDt5h2dNQESH4cWLlXiQChy84+xAmiRyvUh9DrG37tcti7wy9H/6FX7PyFL5w/FrxYoDj8J1R/Ug8d/bmBFTbkdvrhnXdnPYIyo1VEZPCcpfuelHXkagDA+N3sPUUjJDdAg/LYUVmT3A4WDzakCi8XOjSi8xrMuXcfB+ITXkj0eeVUYA6fNQglzV7OGIL+ie/xFQh/gnM7sLo9w73TidMlAEQNcDenCoY4tSheHKqgZhx16uUStrDKgUCD0zSYCxaK3JKBCS7CLVD1zaDC/4VuD28go6xUehD2xYFCn9VKHIQ31lOWI6iKElYLPnAVSlegZbR/g0fCGn8BdUYwZHg7nGCg1CZPteFj3wk2c7Mwfif1ZbGDIeKrvI+Duny+fIt2SV7+saGkqq4qUdO6L7o6M5d2n7i2cJ2U7GreZcbP8Sr0D+KUoqBZM+18KPjw/rjlehvtraeMQ0y0tQ6cy7STF6lIUtPs3qmn5VY0wGThdhckX60slm9qyTe1VKU/68uC6Z3KpjdnI0RDCLhGTZSN8I7IXlRjKlHxqLxXij1T9WcaQh5l656Jdku49tC8guaR2k7Vj2qnGpRpM0JaDkIlIZOd71UjSJtD9kgkEmdopZtR8f8T9i5LrWvpuuCrzF521owAX8A0gTkhyeTiDSzixOwJW3gpw7bYskVk8jQV1amzK6p1ojqnvV6s/u+/D5ms3QNJ1l1j/Jfv4iQM9/W8cAtFTTduUTFEVXYOYb8tgILAJWV9qePkptxV+jIbo8MbIfjcPOi/cNlat06mwKLdp7t24oHFw04AEef3Si/bcx6opc7zHNtxysWDN1ES0m9gGl/5TlSedlpMVUVEIKn1aTYKl4a2FaFdbP7SKuP3LgM5SjxPIt0r616zf0BzZ17IQ1c85KvHpyGaTq+4iS89usfTUaixfA6snVTauMu+n3QGtUak1z8PvRHRRTIxdSM6dc2rovWuf3qX2OjV9B6sUkR/4hK/QWl9aTLMA4jEE1cvbAQcnR0VMIybgggVXHakLEeg/VXS5J65esfc+6/zX9kwm7MWsxb3mvHa7M/nlst8pnLz+atBEaJejRuC6PHbfa8R/i9HDv3banixV+qJ8nfU5Yq79Vb2EhNEZR7uE803U9ZPFXWOmQ00lmvgm9rJIL8Cm7UJMo+dcWcARtulUFLwDcOFKJ8fS01t071SRe+R8cNBEE/VmrE3nxDN5+IRErixDXOf1auZCzw4lMZS/0a8OysUALtcW3BDW36h0MDhOJO15yS9dFmr46C8mJbDiw8qZ2fRCnYV2lS6eXIbeDP3NhBGMn8/srHpSfJYdzaBf+g+yKVqG1s46pIS/Helv/GMlfVWHciD/AWNXn0eHvdOvA7yWYBO8bGY/chrv4tvZBoEIxpt8KBFBpBaNdqS0zIcqpRTczlf6Qfwu8U9yul+hiREimXmbCYnw8iLa9qY8A458ybHBMQPhlISwE+EEGeZflSa1OEhm0en8vrPvEpKA3MdkBoFhVkFh/XLv+yYoDCYngkLtn4lUofm3shVs2AfI7wmqZ9dP2T3uXK5YAlCwZ7ZTnXgCRC5qHYrXLuaFPBMQvFV/fOskemqgDMHU3h/7trNe09it+9ij3bl4qre5eFpm27tvyvUTU5Dvg1lpIVHCd+4dKJuTk9SJLDQ8igsgIn9VGWQzWyapUIF0q1WBzqyoI43CeUADTqS0MLM6JL0ElcmxGD9NLfDJNug/+zJnxA2nnE99Arrzu9pyNoLjEBf4lvE7LyxvsI0D1segLreSsoEyWDa9GNZBLFSRbnfIlCrYxH4jK5CZPxz6A6h0aPs2CatI+u5z8/0++vKJqtHR3PYly6iCllJ8ix7MNfrzsbZXwq3h+X1Lha8VAIQ1n8fuvQPDRFm0vrLUtVNvf3/B52jIVp9fieocPVRHIiQJX2xN56e1PBym7a8rRoHmjPrrDhhdIZ4vP/vzoKfhOlN2Fy9LDZJs+uFN7wNrWtnA1nR9BPSrPnzf/53x6ZBkrCiQjV4Z8wMp3uqbRcXgk/wv9nVOTuVfOQzIuEWdXDXJZArzvdIxMauWVi3SpB9h3Y9CLJrb0KKQv1N/xHhtEHSri/elUPnddC81ULAUwV0s2p+/u6lWh2AfxhP8cFHn1NHaXFHazjoTF2y/TYM7U1n98ymlR/tpt9BOCfNcmeOKSYQAuQZNK4+9xLVxLpIynzSBBQ6jQ4v4iheOYvgoTtoimtMkbicTQMgSqGr1O2f/SaduU2qOpNI7pm1qINRoxPro1dXSGO7iy2OXcOXsVGdqWBetIUC7djNyc53Ou6G3LV2f9DXEhEh8m4uSoSAFtnY3CXfQx1R7FLfG/MF9B4FMxYbGbD0PcPkbHZGi/qLfuNpSTWGRMu61MXVIg+irLE3/8BNSWHV6XFwIVhXbp/Aw79o5jMXlKvw1FyLHZlQ8ntzglMCcIsRqsAqB+aNlen37QDZvK7shK+uHVZWCSJr0XYfxTrZP0r0RATs1wlaOHYRU81EWR7eRnbr8QWSg15udmSKewGFBo271dLo/MUVPE8sFW201veHFhH1C5j4R8f85HVS7j+eWo+C610fTPx9WqASyOnyrUuB2lY7Kfg9om+5TSqgCKSimncpOIYvYqaTk6g/QekNYAlpT/3VRwHDTnbr9k1VYizWHbk0SPAuzk1BC7Yj7kLzm+nSa3P9Rakyuu65Ui6+b7oPi61HnSx1ETkvup3SeRIJY95Xk2oho0jhCbPEgVcbHZnwT70noHhTRP2uyJW5aSo9OfUkZcnyyehSpYjwLDnmYQCR78QEsia268tGJEqH1HaFZybBlWXzRiOlITRFyFXyr9voXLKhPVutgS+XNhbmIDNwYyH6Gdu0C3Ij6/cGMb21UjWe57uEYnYojKsiB2ib4cbrhKSLKAuRaE//Z7uTD4yj8zUrPsQqeJFTMNJI8UgBqFTdHIegFbeXk3zDmWEnUiLhgDKLPd2MDWUKOmbXZpUNg/k4Rlo8sdF+Zqttyh0EP3DljhgTp/VspcNgjfITe9jcjgW/rYqPB7LGOTzPAk4sr/zeMW8bLIqsKDWn6j74118YpAJ5TriM7quVlyKdl4WMqGlcf9ZDr9On+hWlJ56aqsJa1AaBVSH0xdClQkUKQVF5PfQ9dz1y3Q+BcbuSUvS2XEProyrlls5LvzF7rfrh2aGhyKphh9cunJDl16ay7Wep7qSOIRwMt10xsk9PQlSUKgtbef3nzgqzT5vBzMELA8J35A6LjdanxHr+d/f0mCVmiir3/PBx1BBB7yyqe+6coZGFGaDQfzM8aMxmk3H4InYmhV7ivYE2PLUvqpSVJgyd9kGAoQO27I4wYFIISmLn0wDkwjWe2jTNKvekE08Spbw9dB7QCNk2w6LwqxhGxOLcQrtXYUNbpWnvX9hqLu2KnvauyjuR8g5aOd0+LQ57NdSpaaSpi+O6zHcsRYqZ69tGtziXUc+Wqm3F+X2mTn2xR9Vl1zAcL36TJdlHp0Hp0y5OIBk0sbzuG1Z6zgB4oqkrocYv/7PaKCv6zm73R1fi7a8r9v1SW/Qb2IIJOMV+wT6GXZX3QcOBeoUZtp6EPBx1cB+6LaLVSFinph38ftN2eeOmf61Xw2N0Vu83kPepXT7VLaTkoVqav5qNFipccxPAuWLRXFBgaQkXUBSPpjqhFJp8qAi2OcHSXFNhshp4wdaiU3jdFzqjLXh15iG5TRYABDSZugPnTrtYijKZhPMfhuoSGHAV0NWZ4uwa7lHFfAMauBdlP/ttgVYIy11ExQMO56MDrgxUSPV1Dyx+eaXjNAph2tkz5spxziJM+vorC9LxuDQaUKJGhf4qmVy0GRpAUx+ULHbfhd+dmtaoUFqORBi8hVKYFo1aEHssf+JuEwt+gSOGP/NIAuxvhkBRMe2WXt5djsnGs7Oz+AgLGDE65zOTW1NJWIhQcCD0oV3wW7fetDoVDwYoobofBcebheHuLMmrLhIPQOeZaUQVaynKslzXiibZzgRe+MXmtkso2f30RMKq0/RC43X4Iouw8gBRMWj8KNqtNKGNRwe64PgKqu7NzYdvo+SdLXlU7uIpEvvSfTipVF4G6c8aS/Wy2YQqK9XAQn34N6+ONlLJTAsxr3AQpcto2qcr2jk/9rEE9ZuRXtoJRjate/t+NxgkkUESVrvJ5wFwMJcjl2khmzIR/KBL+7ji7PQPdY+2X7Pu0xXgVnmnhrenQa/O57xQ28c403Wt081qcHMAXlOKa4Svpg8BnUSWPTIe03pg8Bba/PHdPvVoNvea9ZluHLVVOJnSZegYyrenC0Qc773ff6ZfEkq0kfFVF/DjgEpJpaRX2xAPaNnEAtIZXlTpeFfrHtYKqd2WfskDMiGDOmH15WPt3um82nyi181rPiEkU8QQLS4F9S+6ZxKkpHPq/9ns4l/S86jT4aips6z+2fR5C3o8oLPEEhg9IXCOJc9I4WiI2w1OnJqWvZrW2wFEJTe3ns7sO0R2LeFEQAiS+KGVZZ722c79zFvIkFisNE5QKk2COB67nMqPRrjaitm9uVNxGCw1aYzh8qI9VKw5j1RBkdQzR99I27/0tQ/SJ9sHK0HlyaKCVzRX0yKa8WnCc68ovvvtlmXb01bX7GrbpCNx/koDwC4t8x6ujmTONNLA8p4JL9/OO4Ny6LoHwq1TTWDXFpuvGh29i2uj1w4YLxILo286raUQuxZlWzvBRgpvl+al8k7lZNMxejIs5OQ0t7hImnSvs9ONTaTjEC5AYu13RmdTCGgeDzx0cPJdim9GPo7fcn3VLEWNPb/T/sjTQxYUbL4V/qOy8VsvwGhdguJRl7a4ANxRldos1YREFCu6rfeOfX0yYa2POv88hFuYoaJRn658NkMp53DFuif7sp487/1oknMq2aBMp27ezfCOdX1gg0IZmd5twh60BW3yKHkqLkCy+J0Y01UyOTlzelhTdFzke0kK6JjfCn3005AzonmiLjxnoKbjGkmq9/CVuu3oNABelIT04hMYWYsHAiX6Gj8z+h3cZ7TV4Lw2HVCu6+3nl/gO9exK8u6kndqsjMnPw3aYd9E90tdQtBNh77UtWm10d2AWIS8M6iH7os5ORYYmt3goEi+6eIS6anPvDmWO19c6d/52/fY7d5N2cAtIjSgq9hQttivSoS57hGslxtJnnFdwtbdoDxpe+VfOaE1IlJ0Q8q/ZtACKVGiiNql/BSh7bnj57bQ2HXWAi4YXUqImXrvTcbIf3BrXz/KGUbZyrfYFgGXqVm70OGjOaPq3N+XS66Q09p9bB4/eyM27abjcui/qJJmzSOEc8EVtAibag/EDKB+oWN39208AIOvEfjg6jc12SQFicjKMZBPKyrQUHctWEsoofq+1mGocUNfVJt+syoxFLh8d34wDkEq4K/FpNFjJ9Hqw4gdbwsb/NFK5zKGGl807JxP627QtQ/EVtK2L2N6qOCeG92j11+JVwc5Ggyvtr/7iHPHyf9TFLuUsm3w2N5/Facto5XujVBH43mK/j2j1rQ5+g6crnhhpTYeKEEkfRsci1mxMXMtuAlqqnGHVy2+/b5XL8xikSa5OgVCdV5BwTLkb6HMuvjw71FyWxbZACpllxOC5sSBKWv4ABV+d++2+02P9LG8fq6NpJBZn+F6JA8vhu2BHu+7dmStnWZQBHtw4ofKEQttlVEK0vdwvWlPD4y9K4wWqnwf9UlsNf3Whc3NvpEhuURv+xIibrrk6R0QFsF8q1J4Wpq4hb1wVE563GUIIOeO0Lhz8dGJeXFqF++nCXWcHOo5fSXcdB2vJxZWe3LXdki5XW5uHabSKZeoSQn2yTdB7+HK+aEMHJoOJApys368x3ZRvcO6Afai5zrypYg0F/b3DG18MUbLGqAtwmM4fc4PzbK2gr0suWPzRcIy+zJj8cXI8GDWMlqbKDGELtTpk18t43o90Ypfte3mTLvDyvjPCXJf8wpCU93KHFmxX3C7Wfc4XR+dgtVlbJM1XaKCQ0HTaHTtf0OtSawpdFwe7FqWl/NQe2WnxsPNIab46G7/oKLEGKrdLl5v443PUm+q818E7QOIHopibnv0vFsFn263innHuMtihaFFzP7R9bda5Ieq6+E7KSzVJIvoZ4PFdqicX9ykVN9wZ4Y4aq/pcuNu9ZwvvIhCoulI/+/dmnfWpKHGCEeNAQrft3qpSPne70ut9Qk93oM+7Fo7Jz+41KWHN+92BkC/gvVWXha7mIB107/mUgE0yNrmJ57ZWrTLpWsA70vmRRnBxEZdVuYPH2oTTL13c01hqlOAm8zHlCienWBLz3bWFGvO1Msv36myUVB1E/hqTqihRR09Uy36pBCXSW5qUPDZ5mFHxreNk3AQYGAQ9hikPOmvaIhPFOB2rT0NJqe3M5YwCCgrdJLrVOJLKiLPhMe7QDfxgAbdLJ68YZ6YWXq11TGicaAYAnkk4qUtKbnXjmWtIU2IIkIbTDUyVnnRU5LO/+xmftA5Vd1nkYv2X39392UTmKu6QQY6403kilHcUAIOOU78VhqauPF8z4ZSGAhgtJkWeVtQB9F+AHZXXkvbq8xpL7jam1XY31ONAzpjl8dy2gRpjrnfgK4vLeqwbhRDYeu5D0JVQTC8qw3cuCI7JJWvkHTueiqBHigVR0sPodODMywnOE9hvG2V+6Th1NKhQ7LSDoeH7kfcK5hxwrrNvBBX6lT7Rrz2C0sr+2bgES18aDUfMlLRaaPCF5MOsVsVPtajkhTHGzIWCbyGiWUsRxRD/TtQgBJkX0SyRPnZ2FrcTK+5HUEa20ZToxTli0bmAVVKXSWIzN7B+DCfyS79NGfhvPSK9UdNAZ5D/lla1NVebupDoj2ZhHT1V4TudZh3gqitkG0dhDF2yxWC7lD969Ie553Rpnmnh1p0U9OVabx0N4szuRpuALmNTCSpb8hXDJF3Gi2dgHXR7lBjiqHub9bg+WBPSYpvN7WE3NHbmoMSuyWcoN1dcOtxhS2OPK0HTAn4F8zLZhq0UZW2Vk7OZeT/SKVIt5C0zA44jd6brXGdvn3FIKXYlpPnEXcrRNEVTHS1Qanam4HsUF09ze5fccU5dvOhgAJ/4eyXUQ1PVSy/3sesJqxEBSohAr1mo4v5h3CzsBniarnANG1i3wfZil7kj0NovTdl2BQblgT+MJsNeHj7rwgQNQrQFUmYOqzu/o2F/RjNwtsS77Vktmd90vyR0QApLN5TqwyDrEAF0eF8QxnZt1xR+byTZuVgUJn2qlmdObjuXbn4+VL2/b1bdwLsvBB0pFRjYzV2ya0/a1zNML1ADW2fTPTSwOkmA41jZug1Ak8Pru4RSk5KxstMewUEynGj9rjr/7gTINNjyfSDawr54TKhN7Nxb89k0T0t3O8ZIoKL7aF4pXrB+71iOoy1eqscGkMriCd5QydwhUlo9c36BzPgW8pzG9wu1ieRdzJazxYI11W+SlfEoGv2uNaisSGgNHjnBl0qjbjmLm0fvRtfG/zLFyQz30xAb7KSqN8p+Z7LxvhFKNCTnJWyhnwZB0QBPHntIUev6e2SAXZMPVsN+Nf6HJ95aqY+qjUjsER2NtH9KSubS21AGycwdlAlFVSeSy8h5cARr4db/0O1rNEkiTEZnuPYGuokifLhRZDD0EZxUBUV/3rGGaemb0BkMZFcVFgtXFTXCd4WYQVdaLJyDb1XIC7TUEC2OKA1sZEXURXpvhxoMXAevIcSwLM/9vS2uhsEZ2VmCSkTbQgbho7SVIMx0XSxg3k1xaj8oXlafU4PeH1mhhUIb8p9MeOup08fgosutgRQwHbs3N/BtzNqOpqRZe48sCpDpWAXGbr2noj2XakCbIcxqv0ukjlEyZt8Z1Eur2Ufu7TDHgCNdFFbdgCWq4nLnDtuLmrnboRK9b6MwNTOMdBrGLajR+2Q7NArQIU+opdS+qZGMslSsFv1+bhRFYyc+s2IadWf6gl1/fJLkZvACRWB+7MqYc5g4KRQhEjFnSH9IUz0hcE3ddbuv8r+dFFou713BibFRQ8CIvLlgnO3TkgW4VW8N50K67Ce1d4sdUmoRFjn3mpO7+H+ok2J06lR4/UlEIapt2mTOH5XWauJ0lzyjW8rZuDaE7bi3mlhcMTCSCELnaXEkuDQsVVk4VSpHqdyYDy+32epRdqbpsfCo0q/TWsibWfVXz5o6ME36/wK8vvKsUbHbtXnJgzvcuCqAjA+XDuc7jpehAYDqwCQb5ScB+/Anc63q7wbpqxjAmfF6rGwt3ByajhYZycedPaoDfbEjSkaT2zj7fDb/xrIbxTNLDqpVhvhB5rOUwku6WEmKUxs+82BUG8NZwjpOYS5dXUI5QbcKZVB6Ks1epoVKkVy8ikbUnFkrmVTRcRmJOjlyB7frVgg9K6tK82tGRMvPMHvRaC1tcYcCm3wtuuRSr+gytUDUmk1DPFvFTqOaY1+avt5rFUXxidMcrkSM78Mgy4aEQpuB3825d5WETcRi0dwPTANlqMOz1YsGuYokgfqXc4O102DKX65rSIXsVU8RijmPPRuWbjo+gMId4OkolhgbFx+yTN+EFvhskERXOZmaT8V6Y8VtnQDRxlQqX/XRZrE3zk/fq0LgLkHBTYOOhW/2ack1AE8DRb2yhMHfNhMD23IbAlFRwRHsKfowVfHpcMsbULTBqTxYw19N35V7pQFtt6/zVUDJD5y+WKLVcQqJCBylMvumgdetrJT5K8WT+4RhnTlh6eEdNA4vsyXaI0RwtBAEAzDkUrm0pDrGZvton+FJmJOWAginzhfy8JYRSRRwRSxPyBirQsB5IUAqCTsC5V/7IpLyr0B8TH+cOKDq3uJlfw1mzq2OvzWxLNukCYLFeTQHjAnICIjyeJfsRLJuYsl/9IA1SuFfFxFAyaVqzi0tEUgGIwgExqHvgO8GUhuLtGPtxST/IVvBCOvirJ9pZ8PLMCDnwWVo0ckk3Csj+CWJabeDLhyCrkkw4gu/qTPXWbjES6j6WCoMOBkH8oYbjitVYzPxVLeDE+NTCXys3jxNnFhCG3l79dn1bWauvmCtRZO4GTv0oacMlONe5AVV6CSDyhjSMAbWDirjOJlNbxpLZM6DDHfsFk85f9DA25R3MCSHH2ioWyk9qhMqXda3ogDR7bbfm2g2HCXxu3eIv6+ToAh6yk7QacQXPgPQJvZpM704pWuwAdFmk/gFDhtB52s4kCUhvWg0rdT9LgwkBaNiv1TQEsyp1Tvd97kbFF6jcsZy8EnX7yTSclj9MK4Ju3xGnJvNPhB7GuPhOdoP8i2iMN53Vd6choN21SPVjqXnaEmGZYjsAhdhejvPP1MX1LxJtmkPkmsnGGbowc3ckW7eFqIS0xBQpmkRYAaFYVXZvfbI0VtPjA1uMrqXgrkuYXDn9LFAFLdJMFj0zMzYJBkCq4pd0sR42NRdkrGb+ft4J5bsOoyDElv5wKcMDRvLl5T4Sh3vxTto+oBJYTDb10CeRA++Ry+8S5TkkUu1vKCzZl6XvwTlfueoBt31DZDMTcIyOEMRCbA56b24XLQVoiFloBXvC8yymr1e+lOz9siyz48NguhuYWO0+aFEFzB3SRyblCa7OiXOR6ktokh6/aJP3Q7zGWFxXUDHIsHVYenRXzEj0gAWXQTEowizBaXLySJlr1I6j+60YwATOTSv7XkCv/D5f2YWP2ozevPk1QmnGa+rUpVfoW+op1j4bT2LUdBKowXgGkbj8CwiubmNNhcegx8VHFlhKA1JeeAkGhJVCIffgEdcE25eXQ6VvoGqu7b3mTOWHNDIFuPUBtu2FHIg6E7CmrLyJCqo+4I+fnIScuIMM9F6ehBkdf/IRbZJ/haKD1rx0WamToZwBBgbak7cws0O4Nh4V7SzVfPn/45PYJIcgHgk603Sy02aHYEq9Inv9B32eZ4FOcLlWqlp/keIG0FxURtm1JTaZq7/kSeDIlKAsLKRm//sZrB680GFYmGWeWhTWc8d5kPCPsoAH2nkqbKgsASU8aetPPRp5P7e7N5zmwYjmNOmaICPHrUOYyBFufqd9WpvfaCwgjV5uLwlDUe6SaY61nPdP2nHQYDpJKQjF3BhqgrhyJGl1OzIsEqg42NHLoerN7ftiWZKse0+1b1P3ZOXBqBdshSB0LJ5jeKbHxCFtSnrck00hKYv+cj1x55b8cqJUW/ij0+kyXTAOw5X2qTloATxl1DrV8oY1BKGWv1qweCmXdZ/qXYqK0yAOuYbx/pHgvaQKGnly7S6aTS4RR6TZyFBvFCavalRjZKw1Hu9EmTo40/nDE89xmoLpnAIYQaB6GaNNn0BNh8FSHb7mQ1lj2JmRXoq1FNl0p56vfOmM1XTZ/e7P0sN+vtm+5ZUu5GgnaTyMQHE5MHrPAMFFXMZocTpTaDdZo4yyvADRxIyxPpaT/DCJZ1dNp+e9g60vFb0w/WOnxzHzqg+AdESNHfPycBCQYfWYfXa6rO09pttUkFAqKj1arTRshRvQJTrD5MyvLanbRVZ1JqJX2G8UJ/vXBuIC2VdiCowPXYLLXQ+SV1EoVGdd3LRCWiQ4hYamyXu9f1v2vzDMMLTRVegQVmjKk7KPHS4zNeoikUcXhT+v1hH3lACdYzgxoT+2AIsN4H8ZhZvre/xwpmmU+NlfJTSrRMDqgq1prXGoum3Omn3xdwGFRRBTQlTF4YsmSnGCimAjPXqWECnDclnGvy+na9cpUVXgmyzRca91fSbRnVJvvM+BQSAQAE7yD9XxL/tOf2GDfBop4fHpIqivf23/go9wzf+q60xhQmr83CdMhNQdVlqEBbKJpDpOjwtZ0AmGqdxARxrS6yyjZon6nx45i7acys6haeKPok7cED7RX6Zzrdtk17Vp8Z1UXTJdfP2pkL3l1bUIB7ofvCBCe1NrpRsA5jDZT/Qo+ZlPG/sq8E+KPZo35viM6C4dtkWLO9RhB2dgmE9sEUrXFq8OmzRrD2KmaqWokcovlo1u1ozwUpZuaQG1mQtweOEcFYhJs1rkffMct6THGsFtDXK4KpnJnFjaF1LHvvkLlYa+N1x2l+oUI5OkyI2xF2ZMF19NAmxM3JvWLVgpgotVFk0xvvN2mjPxnvTpcQ0guSA5h+68FaquvcmacJjV5c2ICVjHg0SDfL+IYvADw/DUREMHRbFtvy0cjXq3hFcx2761ynkEtn/q0CylAyoWX06C11xCzKOHsxph2zPkqiEt73S+/R/ACkWh2RFruqmg141AvdLdEYbxptvP3cFK/MO0NXh/qA+v5eSIB0tnRBDCt9ajHT1kC/pJe2B+duAGcX4x22TGZOPLegOMIAfsD7fWgf3xY7CmCVcufLe+ANYBNFUU+uY9ov2DYmOOxaMSAgiAmKC42eWBP1cZWXBqddXSB8AYylXbO6ePNgZmTd1V0C7jn34Q8PL0tGQzR1NMkWUa0pVtqxAlcKAI5BFGfq5HoDOh2tfRMjkG2ulolPfxLofXb0L43YtAx6ZFRINY1YLfnk24P+uqEPo8pcqJJR1EedeUNePRZeHO6T7Xyu/xneFhupgI0bKumJUrLmqzHPcN+1eHaM/OGmKHZ/RMy8Oh2haxnutjEzdFPSWWw70bt+johEPGxqTY8eR7hQfoPqRI/85TxwYwxgTH048ml0dO87xjz//zz3X0xB1P4S65b/0f1XPM1LPjs/pspVAKQQQzZ2aVS+b7I/HE/drXWVjOSCe/ygM4KhsWJWWcPhdU3jALbXUbz8Bcv4zmcYJ7BVQLVamMUl9c5hrSoc5xl3sY48KWNdWXQ3mfVaCAqIo9N+p3VGvowY1QNBdsjVWXlkrwfOiX7PochXrztdvVbkjqjSv1VbEl6G/mT0Nkmlb0l7TBvAsfCGF7fygDniXXqJIQNYdQRrF8ejR0nYzK6sIxbeSmbXRmqdXo8LieqVlIk31aPfjs5D21WBEdz4bhzUGAc27pKRIQcmZ5VKUGbyyAMWD73OUiFf1RuhIulNYNBqTuc4PlIZab2Xo2/XinOuJmTB1Ek3OnWPh0KIPb6JZxf7ICyHEltBu8L0LsMzcMQdjHttgqv3JudNWdTy9oNZ9Y2gi7WQejbM1eCfpPsXju0WSAtHCf1IWCe0PG8EYkJpESgDMhd74qpJKlC4/95r0o9HP1tm96CsRFUhI1G+FQAuQGhJEmAAKUw+0/XDlb1UijHBOsq36bVblBqRbqxaukKR1hqPwr+4HFvFeA/zVivyaaRKdWe2AzXeWiTQ/SW7YnaXMrmumj+B8FS6ArvqFqq3gjUxTrFEenEueQU1wX4nefbbNeHvTI+n7Mp4WA4o0ZcnHXJ0F5z9Md8wMDdQ3qAUlZA66aRNLDQ87D5MimqxUH/RHeoQ/8agEbSaL2S+zGvyUF6b9XcN1uc5nhVuzbLbOh1bYxw8XN04HBhP2oziICsNpNukL6ZPq8kUxr/KzSoVuvxYiIshHRj293T6tgsBru01Ke5BkTIQCiYpz4ZkmQxfBEROlcwMaU2n3O6VwxdLzf21YopLLarrsGqj1Zfz/2OL5pBm1+/O/vsvufpCGQt3FKsCIGRWQDnGD/l3a3Y+2z0eTHT3+8ed/bf71vd5+J2z8Lq8//xBjiGJz0SfJW9ElNOkcL2h+rD7j/4d/VYu6OM8VfBG3QguwC/3jz/97U+/02q5ruFvuih/t2OSk/NUDPYGNQPkG+yGrqa7+/qPa1BF+UEfBCjm9+VKaVq2bOVz0mg9r7njiVPu7JqH68TslPFNMVClIRJcW5Ngv1sahQ8dolTe5YntA0BjJlfsb41zSMTE8cUHE+Ky2p2qRt7uGQOh7ZXKtf7WgACkuiy3s03IKtyuVGiAm6TYfrnpv8lEwyCxQNzDUlh3Oxny54PSL83xWVAtg56e0fo46ZF6Qcy63YyINo+I2RqebDHioVU7SviCJLtN+3H1kqQzRv5rf55YuysTC0k1Aon5wxxB2LgFBVo2Dv3rTwWlDe8FiWav4OJFwvjE3VirVWqA9cRPUG8Ybq23e9pt6of/lxjh2zx4sjBNQYyNQjGSC5FYC0skZKGfBneWVmY4hdGXSEy4mRUNmapZT+5My1ayqVaMduq2yIhW5iu6y1BUdJvfbSXSHIFdIyCl2KfZFkTXirt2B9BajxmANmFZdka94PjXWxqiKQ1MVkHQhy92pnVCbt4Ih60BSLB/pAuYg63wJvXY7CxkwQl+1xZ06VBJ7gPMBCSOnndPXKCOHH2y9zqpkLv305/9CjawrnoaOSL+bK1C/Dckz7dUdWc3OYmjPJhZNsYQQ+Nv07wXUZ5oqLehXAM8FDuA3xhQqFiV2WzFoR0pptmuQ4PLvXqRexZ23Jh0CfBPqoG/Kc6XP9UPVY2wJ5GU0Hz+3Z6So0lhgGGNd8qjFd/33tv9oyrOiutGqLnZySWGiiqjqkhsKaD+L29Rvy8MwfBeon9twsot7uqq2xe1ibjYBhKryZl92jOgrlYiMP3IW8HslGWvehVq0JlawVDKwiNaj0TPQnnwDjEKvWvhRGvFW97Yod2inM1h07FCPoAsFGU4dB2wu6Lp/ybUC9DcvKIll9O6D2F9w8NpXPNdNsfBqoHvNsKHDw10pmt/37s7tfnh2gf1K4fmlIlHuL/bJ4pEDZenA1n9Fn2PQQKZ6pZ0NaHOo11JDpiSBISYqmG6Cgzw8ZZKPPGSkIaFqMtuOyXO7zGwTmOO+z1sRMaQgmDl/QVtAnyXJjZ5bdPtl6e/0oEsKIK52wU3rTFukEb+kIm5y5HxkKS/fY9acL6gbBio5mYWFcygkmc6Ycq5Hbs0HLtEu2TDOHEoJi1QtrZgXGVUNToZWjFVUDpBUmrKTjluaUxJf5UTbRkKTagouixPm0PjIfIkLcKsVHWjsDRNhtwWgbKpZuPFSKAeHtEAWKKDvAsWXj4JUQu7x1TLTPK4r9cq7NN7druB7EAesWM/CB39kRscjxvttVZzfGqS7kl8Dzd3MeBHrvLb7zGdDgGwAk7qqsAhV7R1Yh78bHJr9WFB1yKAP2vbsJHTaqCTBM0wgricnB8T/BqXMLcKCXTz3SZJtFykDEh7JAB8UBrycZByToXDxyHn+kFzctC4gqE71E2uS7QpVsVmygtMG5qNTHIwTUBsfjIncCtqwMoMXmeB6pgm+RwUWNbaYI9rvDMHbxZyrvi3Z6gtF91Xzpb79zL0yGRxX2Vytl0LfxyTUCxGy4zNJpRcgDxyg0Vkb1ACUZFvnEPnS4MtrctR36syuwXqH48KfRp+zIU977fxqXRBYjfyFK/b7wPTmZFRy7LtILO4ugzsg2uJ3AcdxW569ki2fXKZkapPq+sPAIxyRLtYcl98GitQKpgm9LuX80eEA2QB4QdG1abV7rdI8Tel5t1+40U4ce30HNfi1/v7Kdb71UlRF8rn2KUifNdQBApsmgqL3HrQUcLm/iIp0VrSami4N+aU1iQVDzk8natNb4gXxNZ9mEQ0ozzC9qgp23YV1anWUvmbiwm6RgHhAH7lQ5UcWegDa36aMoEkZ3H8aniCILVe5MjzOFpbvko9GPhCQOCUMGF4C8iYBFzd03JEh8m5BeP12rrxPM16ka4vb4PVTAQVsKnXX1Zd4OhsOa4CY64Vdu46ZduhvCXVjbR2LV6UmZ2lZ6vkchUwpNHTS/Axs6YlDL7vXErd1bFXtDmpgVYFs1+qLTBXUM6+6qlQdqljnvyr0hsJQVgIQLyOjIp7L1mg5blOl+2nVm21mCGW3bAIHN9S0r6t+U/zyfNHv02oeUb/6nViw24uUKu4Yl/5Rq5dNFuV+1xzCDsxsiqJCTVPe7MzREInmd3wc2HSUz2jmh45cVL5GjmJ7tmDtyYvbE/voSGC/TtKcR+4QSwIB0EFLcjhHAdiGsCDVbw5A3XBxNGo9YSUkrHlxuTJUD7o0zI/c0pRBnMAjcJd1myYrwksZyp5QPQVQ6izspAgMYyPa+bXKC1UuNnFubziBk9jKZb9PW14QkzD/Um0blyoVTR/3ozYHzq+jxPQho5Xto1d2bdqk4gZqWsgWL0y4WFfFWXHsICQnWfa3Fm4bLejZNOb/0/cslX+DadOk03epWD1ylZZrTjHjiR+55hpjVjp1wHT+hCJdr/+gZ9R9pgB45n6ld4YMIVfsLBU9dpQlabv0rP5Qib9APrNTe4jXMKhdcwaJ5kfSphm5+oyLK4DTcGmEZLdAGZl9YaHRh9ynWlAh5UDpSRwfN6W84HUnvp1MKdm4/HMI/i0a60wOVPhudF4tdP++2AdGA+LL5tOYVwpidsk9+v666utzAP0VlaGkuCfdCbq/lJo7HihLN6qmJPK4wx0G6x99p+LmfOQdLSBXvJNIx/Udq1WxK4BM41+zYf/6uJcs2boqBAX3e/HFCv1II1TrEpTFuuK0KJmstuWNZ8hUITnJVJjhOQhs3kN1gtvIx5F0JJKUOSMfpEeaTJ4C1NYk6hGFNad5whXI2wVat8vsnTGzL+yHD+EqaZGyG1AVnHe3EyWOktFlBL0T60CK8E1wi1VpARa4JsvHCRUmK+o/gqVZh1PtKNyiBhyg6amnEUzOQcWIWoJMf7u9Mby6IdljzlOc+pHj7xnkWbfq+PbkGhO+dwVmP3oAY1kTtRt2ReBCN9HwFYADSQ5tieH46Gx6IK2qgzfRVhvS4Fwvk9/hzMF913DHFEyF8Y7Rew7IoC/FzLwqGdTz7HnnAiB7rUTpkisGT9Fseb5VNetEcFaMp7Gmy5V3FQN0/+LUsMtf7m05OCyFZW9rxWJe/gq1CB60U7XSNoeeXfXFtpmQrbZACTNrvOpNwRrnJlmmjSuYaGSp+jeMF69KGQg5nFmiunTQR0KYvIhP1+22XY9ty1EH2kOuIK0JO77RwDc2DMCxD5VbXf8wKfG5w44UZvpzKTdesT1Plm5qsH/kfDgplDVdFOFPgkgHMIyPkr+7ap7xBOrPz6hsPDXrxLqBWOapTXymjGtKmYHP5zKTpDbXP00+tIn/5pDKDkqtia5EsWFjLnKqBzMNWiKkrACF/J21n2Uc9jzo1FyByVn5BdqWVYmS8cbW9kNLvpp6jR0o9iCQ2IL2qDChc22UXjka59Qwh2BN1xmy1QEc9u1CddkunjzmTNw3ajVqldmCTB8tSQp9rVWrYFmb9sY/MA2nLE7RaTNXMiUfjWX15ceL38U6TYhPXIS+Tr0iTYen00jGmefV8UO/dTKHVix/l6YMF3GqHAZh9DWo3wdrQoEQgXqyjsLS3n2XcffFk/BUIAuJTzqHUNY6d1i8PtYfTchHG0/syNQvX8gli9GfHKpRuKNJ9IWjwU+Dr5S5jmOfA0iolgUwApKP2qqLb3RcY790bZNRshyilgveOLc1UsAbt5s19NdFhGH7wNBx2ey7DI0DTLA6ROItDKP7ZD0t8WQw1B1963k3t0COF2dQ61ut/9McVAqxONF6m04SdNB2t+pNhvTcLAYXTXF9D+yLkPfU8fyC52iGu4e4QlQMWik96FqWjt/rh+nLKNTYKF/dz0DbIog779KNVZWDo5LWedualgX4VJxn7xO7CiyyTPyNjCLIZJpovkD3QLoowSU784BrJ+21QUHlaJIsiiEap7fk9tn5N7OsGUny/qL7rw41CkF214XZ8ZBKeIsCWlNIvs68XMSK9Ysgxhsj8MwiFLI6ka/S0Ik+/D9QfK5CSfc+ErjDHvCYDpAOXVYbRql47siGJ5d6MEIokUtodtfSvxFgJya37zLdg4rPUSoS02uxVTz8U78rG23iL56UKdGhKbcSXUBCNTJARl7w1GPatoXmpJAj1VPHhEcKg9nSopVG9jq3KftPZGoP/fqfZfMSkWHzxTXQiyaybXH8dqBUeWdM+PKXnEd2eTsQgnNTsamGmpz03aGhRg9kWZ7eD7NhcjVJqrfX+XA//2ngMTtTQj435Qm0zPwKAVGFC1qps4IQmY7F4V+i882uyTgoQEqduburc10KpUbHsjZL7XVqqI6Qzb4xtNi1GKCh2slJ6RVILefaKHAGtPE63wUqitvtvzVqQua4q9Rd17yeWC4LlXIfrFxHtO2KnyOAhyF12kZ0pdz3SYtYZhqlVYTwnULPo8leVFegUK3zMdAaQe6VN+o1FXuyNveqOA7syTTY0yU/tNbop5mP6ax+EvdxX9m0HvZCXXasAmg77+AaOQqoMNm76qLe5MuggXLX5B7XUeqibRUMbDjomcPuwGzbNqn9NfYcTwYWVvsHDE3TlIzqHkeA9pYlX0hcYaLvx14Zz0FbHUWQc1UzE1AaOTa/TLPlDqT7JZ58dAl9Q3JBheFbo3NeUD3/x/+4ubmJkfLIuYC/m41saVfYZcQPpU6f1RBfBICB9HcK8NC+z+CqecOqDusEi2r5a8ggqGa5/HLnbeEaOCdZP7Lq6/DWpM1x/tBQ3OaLIF58PguyBynOijwKYNROv9wVNECN7hhOIq7s+CCJCymdTPOyYiBPVTb3TKlir7+7MR+bc3e1HRVtDrKeoWleZErWqiyq8zc97JEpXrN5ukgX6Oxtj9x5tQQ+h6N2Fu9pmKm3TeYO9wok0n+vaPhB+HVbdfmHz1qftP1QjazwfqB50MNqGyiY5Dzc0Q+cwS7LBInPCWqRWzbSyY4RhYkFKmK74giFENFcxZr1X5KPec3iQ6NgYlpF9rzLtfmj8KlhdE8DNdCYPuDTdpJaPKuqeNRnx+Et/OrjukaJ0G0yNs1OQaCq2TQbpZDTBxDqEPbvmsg7tEEz1fuh0eIdFF7qA3mXGm4Gqpq2FXU6Xc2qMQd7c3MBR9ZeGM7hvRIYtanBjG08vO/lUZ675vp09kV/j3KB12w/EaYpmYwtmaB2bP6jt/Ky5ntork4V4CwSVk2ya9cc7TQeElfNs84+RFmt9OHlsHvvNWjFjRqC1bpsNozD3pfrVBLJvWqtz2unE6vZiVrSrWNuojAkLJfDKJ+2OnHthFVXuDBPXEv2RcsubAHQeYlNHZaF1EBdy1aKib64MF4euRcqx3pLtAyyu9eD3yrFMtQfSf9UO++ZsfzUimLqlXtGWy0Ao6jRLC2x8EdwyXrz3+56AYbri3XmROqr6sNFEizVmloPHR5++9I1ehIWGm32i9cbOC5afU26H0eGtHqsFWOprxJ8nafRM6exGWljk1ARBGJ0lAWG934van/mFOv6JvRK9BrUaTXjHDX5TEzW5dLVgP9JHQsRAwPsVWypjPQ1LG7YaFUVXC/dd7lihJ1o6+pisjNA5LtMZ0IfUysguRcXltBw2xZ0gg23H9DnIenNy2V4CwwWNIdnpQmgS1XTGm2JGSlYX74jF8O5rbfqpvjslSgFIfQqqCeZLkE0lklcdRTgjjpNdkoCttfz89MtCKTxb2p9PcUMqe9/7AJgmvbNa5WEt5+G2jPi4lQgMz0LVCp2hegDJQmGmn9/T9oO55RviwdI6Ep4ZYi9pyisZb1A26D9EDx9UvQGJkuHSjYKMjXwR1eqiVGaupyGxNTrHftdfgbjatsWOmb6fVJosqu3ia4LkSALdWBPLVmcdtJHLv5L39IS+rA/IEHRusGenrRBgpOciYoDy1HPJeiwFtNxKn741Elx2Uu1TGQF+sQVM3PnBlP6jZ95tYKb4nTedUagjE6Smw2luT2wgwduiDISeIkU73yV0cxHThDl7upSJf4trPBojYXn0iTOYQaqd9uqnKitI3QLDyjFmdjMDppq4UPGoqQvdTndXzad8S1tMwZJH0z9UK7cDqpxHkTQ40PqvyqiFAQ++YyuWqNR4ku9YifrtBfyTcon5scj1NVrlQ8nYv6s21DGLYGm+iLSuQbsa9+ZnTcDMj6Ei2CxjI9JoPXX++FNUIVSswY3ys23n/tCmQ1pmIGDMOipoNSDw/YM3fLe6v0JhaVxqOCoOE962FHYfq655ZnvVtWYlJvfbYHv7tKd4z6wGtbroh/9SkVYLcRDQVsGNXshkluduYi0X5xDKAmWLxRhF/fFOweRF5M48neTGKy7ZviQRddc0tTn6tUsCexqFuyO0i/zdc+FoDo8BUyv5ObQDj4qeoX+kZ4vBgjN4XvJDFIUMIshgHhVklFcR63TnQG3yTZgdlYobf7s39DuZ1O4985LcTq6Ae/nArc6qZlSWsjvnVkHnBxV6gLT7aoWAFrDhqnL4CjvTBE5ft9loMDkJCbJpSJBPWCa2Ki4LsrVPkIDE5AOM3Jlr2eLKr+jv5i78IhxR6bwWkS4tMYY/MipXh3WKCLse5vDdfOzaczhJkyjX+GZQxPuZb41PKxjHuBBH0RFRZ6deFFa2ZuSCgX6DDVFdSsm1L/bqjFnuIl/nptwTGaueWOqCk8m5EDi9tJ236XtYH2ZtpqTReAb2PJpXxdAa6f/L0k6od6InYFtQol8v8wLiHspaY5BFY6trn/dN2ZR7kikaJ+K+/I8mcthAjeuIFOY923MfqDc2APZC4b9wQ26Tg2tah3rFy976Lh33fG4gMkMRWQziS6c+S5VcOnCGoazM+0yYACsCV/27QZtP4u7bjyjPzJO7LLfMfzIbjJFrX38e0vcE6KOYnrikuO80grmU1iRxr/XLSo056gG5cdfr/NGNJ936Qjn6z//Dy4MPmlV0I7ctyFeYttSBNnv8v8ESSC3oniUY4eyZYsHuTUzl7RedVosvBDgwC+SktDm5I2DDm14g0grOtI/iZ2xrqsA6QGGb+CY/d6gqvpZE7NzMi7mT9DQm0TuJzSLj1CUfqCbct59qqvsYfkBaDAGRW+U3TL3ooN+g0SvXOm6c/Od3fUml2joMsKg1Fmw/crkv3dJZv2KQ74syM464FUptC5NvWafDylNHW0hsWoTnW+zKH7FDTt7SUzMHlhkRWy+GP+ShXoHBeOwlq4BKJGsn3KvLqvd05jwVqrffxrMkx1vBLrj10Zt8W8/WDpusefmuq6xd7A4ewirVcOTgQZkW+xV8zepaxY7aLqCAXDmBg9zWjO0/ozaOdU9k9W0ygEWfqPc/+6abLYpJiWd+pLp4t8XXTb6JAzje/oR6LWLbMNJedzEshSgT4aifNqyn4VaXKm7fGLVReoRLFJ8MU5Adm6B1YGaUwUQyHLVm02d+D8+IF9pUDCQMdPpbpq5jm6X+dPhJ8bGWLXrZoD613ztqvVq5YsbItnPOhmvUhcXmvjaUag5qi5E8Y+SxATmiS6LZE/dPgpxPIsyu6LvD1cqMapM1pMdJzM4KcR0KWNFImjsYSpuSJI4/z0+aAzsn3kpv3A3gCULidw2BltXLF9FN8lMPHQ98zTVM+b3gNcpy+D1FSLbxeZ0nTW7m8VCKfHMRVHCsFUnScFvkSE2Sgo5dureHI5E+mHpII7K6KkjKO0VuPBRcxJE20WTOg+nHvr84KRRaAHXXrH+CljwhY39zHleCv9ZfwxGAyXGTS36qy0P0Hf9yJWQfrJjS9bKcbUjTkhY5DNeF/oAvujMYEQmiEqY/GrEUNiUKCrORYIVHoAmNcxrVHFcfdCuqCbzjcmsT7zfLlZlk/nzvSdH6ubSFDLw6CMqNhcCsVnvaJRE8licv6WX6VCs7MgpKEhj6yGNV8qWYQPcsrrQz/WuiqrlcUhOIjWS5Ep9FKk/vQIMOZag5ixxUfZXHPtQDpWpvWEM05iGvs/K6k62vF3HY+eIaFnn/292Un15NnIpVZj0bX62pHRjkEJd8lxv8y7u2xW3jmPJZeWgKN9m06STYi/JXTruI+qh34EiFIEHP1LHLm/56JeNcmuejZ/aQSrCH5u+31NHjjHlXv37DB83tq+XAsaaDRGdDXzpSvpnoVxYqS5LjOXHrp6Arsl+qHdz+QdVdKl1kXVnqKa4K3R57vtdVtnZbrNAzuUfoOYS4iYp8eBj/wdxp9Lhrv78L7llrp43ENYht1XKvgoFoXyYF9zifxX6PcSjWw6vB3AAbhzr0r/++f/mfV6wQ1txmL/ReW7//L/y9dIloZu81IzvnJSg1pu6WL95X9YkVpKEgGAh8C//xZKkjP7tDmn6o48rVlMVBs4J6QlUr/+K/24bfk3ztVOZed2mg3MAS/WsTZs1mGBge3De0HfMykr8tOlN/df324rgl1AAzaf+k76qP/9nFkrCYEtQlPxwIVORzpfhpRRp1oVcE47e+iug9ROrnSVeolZQAKlUibF96pz/ZnAHYW3YGGw/nv+KkuV7tSoWAhy28NB1bnhwsMD3aTOz+9G5XH/bf7RRekrLUbRL/1tRMfX5HQGrvltDk064Bhj0bWdO8U9eGAlh0S0aqg5xz2UPOLFNYyZc9GZ8dev2myoM0BMi7985b4KWMQ2MN/nOZX22uTt0HxWyx/No7iuJkP53Y0T1pyPO82ArFbHZFQu5lL5pu3JLYCKWteICHkOEFu7wKPBCR0EJvI+G3AAjaV+lPbMhHyjm/Neukf5SY44luplpEeZfdkwP8IHXjgHa3z6d0gW61evB5ShnlgUs8nGecVtXeVNqi4Qt6r04a6Y6CumZGra7JS0AmQxVzvQsUCJk2ia4B+0vnPjsQjQTVv6fR/h/lIBrbFGySxj0y6pQEUVonUVFadCo1ZPGlENL4VAaEoRU6b+g6InRaqj1P5lSjMmMCmhrgH9XkJbpljK/Hx3yepeh+Tz2vhXn+t4afd8kS0+d2MRlHKIBEdinDZIPlaM05SG3vmDo/5ZVrrgEESBeY3tyEr9I7vL0uU1Pos/N1YuqQG5Nsg6No63wtXVtgVou9VGfWYN8WyCyH9u3rkBbS70Edg4H+qqP/b4QY30ShbGD7WIXcGzrxP3A10mD1/7FtLzhoL1Eka9VU1Uy9+SE4vSVa1fA+AtBlToXF5XfQyFjmxY9sc1WGq2OvHFCERUJoUlR/Hf/Iqzh2KTPgQqLJ85woc9I2VoXLgGhuS1LFmeSz1F0jc3JcIjywCDrGCCVM527w9oo+SCtMvRoEgLtYW4muqKrrFswceV6FrnbJS7ZcbJ24wS41Ztfs8gNTwTPgWBWIU53jfM5GKtS7jbxFuq8i7EJpB6PMe/CAkjnl7pfi8Oi4uOmp5FyIKPW2oxR6xw+eydyTas2CD1wJh2V9xzj9yDDPDtK/oHooK43qb+KdrZhJNd8gal5fxrWhO8QEi4UwUep5q0I7bkiWxXtchquaJAD+FDMOJuoFBYq+tzuUcr+MgE9co7eBWm9usk0x7j6Yen/N6CPtvH/bbv/pOky/QKubERViQW/M2QxbXFdyShj67tPahU0eZ+qL2rbU0VOSbK6hKLE/ANowuSTfFBs9X1gLcszIH3w3BKDmKzeon5TSP+NzsLnTBXMFMYBRIDm/tT4ZZkR7ZmdjGeKpyMo93apOgh3Xo7QX3XcT/32pPK7BlJzv3OeJz6gr1gHkWw8MQkL1gPYCUlaIDLXhptecn382mNc4/GA+9TkCJdEcBQWeF9/6Pu9YrTqsm+yDM7YcVV3oA0qoDq9xVP7hpys8dPtoU7M3GWVs3RYm0XE+P2wVnB0HGotNKIQzKTJSmrh9k63iKZ08qPdZmPro9PAXG1h5lP4VehwReKH2rmyhvepBapcNifqNfqSCNnC1kBKDDqewnFGZcW8nqoVjC9XHX2xKkOrCq1lDu/ptUs5fbvhuW7Z52LErQDpn+9d/qzKpY3HfpPLFMB/5hoXlwpSLQHhTbNJFbBT12B5JDoObLtXVqKygpynSkyh0mnypxHat/l/VgGFlsW7icTOf4ZsJkccKiZ1/grvDmaSefNMt73sMck0sUDRyPlAKuSqIty6kCHWFJvxaJ9+nwXPEC7vKPpoqljP+dxOeD2SCMx/pp69ySbpJb8CHmKMebs6iQfnqalgvXdmNVqKad6g8J/K8fKJGf49YWaW4VuRiydhwkZCvpa96Px0HM6eVZdYrcppOg0bAqFYwjyrtx6Tvu9HTj174NLggbXDnUrTm5nCWvID/feGdc7CvTn5ONT/KPYDNOOu3DOXyIfHw1we+rLu89CZVfyzMYaW8pbY4UwePWJe+D30u0VhD4HIpauzNwTg+19ZWjyUJhK31b648PMOYrdfXfgzRHW36ddSiTuZOBDbn/Hvrpp1kkL2rcYCKpB17PZsPJRwY49h6x+CyHh2KaBjC37bxoSKJXm4tM4TLUfgZrLKP1VBgbo0Qi75aQWJJjT3f5MZzTSLf+auHDf7skC/blzoJOuX06yLzQbc071m2dkB93zVNcoCuvQRpsk7uebi+PDXlzSirAvTgJn7ZhKplNsRhYDhqVs5tNsksTB1/o1HiXinINLI9+/a9Q2VlXjfgKe1ze587kbKU52CuNv3rDhDT05nWROofiuej5l1nxunwiHV2t47DyaFduKPve1H580qY9qJJ72Xz6KJg2DnREvqaGWs6/DUUlz16VdygE9md64D1aSQbqZq047tsZLQH4UkPq8vtZerQchoFuI52o5UCNJ0FMYni/BTdwCIAqiumL19GGlAFy5seMu+0KmmFaKESap9nWaqxcRNNJJ6V0yx/SpNoEgRHH8HdzNuymiz3zLD04BlmYeiZl5HLtcDInPUKTXvQxXzyF0SivjOp2U2hFHMnzAlhWTBRSga3vrFHwkVWIixMhD4D1IxbmOtfNhsvFBLuvNoNBd2r44F0qBba9zpPxeU96OLvkysm9zrqGfSEaR66LD6fZ0/Glpl8aFn5ib05kQN8o9Sb+HzKI0cORgWyagUTwNMohhuTN99Fhl+qlySxPSyHHoJjGEiOaGOeeYHab5Uljk7ClHpbQgX4GbttBqcieVIcELPSldRGV+iV/2f+n8aM5xHBPQO5PBrWkoViU29zbtByLXh96rMDuemAW3a8Lag3bxzsFDutNn2u7zVun8rTw6eQ21eQlKL1TacUvVTOE1AbjWs0zgTrAUTmG3F2v1LKP/YKt4/CFO0zZDD01DnQi2bi44VWPsJpTQbZRMb5ndya5lGynaf0blTS24ee1lhigtnUaPuoGu/i64r7c7dpn9lkw0Ew98vQdjOmz+t+6WSSWxJDa/ItMlz/9qldvD1Wnzbi0Ma9kJ7vSMns19Iq42qbC2jl7dJGIpEo2vgWec2Xs6dSKVywvdQ8V7XSTWCZpWJmzVKkejvYSwTNUclmqNv7aYhzwlnuyxbp4/tpujGPnOzSv+h4kmXUAkm+VTu4dyoU8+O6vosdkl4ZQUnzdG2KfMzPgTMGYvzJDBptcoqU5BvXufE6+2Nelff72orA+Qubu7NPr1RqpPwNU4ilwEsU/lGUa5D3TeU+JQdEZib2xpw7qUI88KuUDKaixCUtQR5B1INbdNJ1m/yDiepsvVGiajKPs7dhyFlD2bY3mxdyjwZ5qoklwIkwlJ4nOUj3mmQa5KrMJJxndbxw1e1/rx0HdbZcfblkQ4L+98lo76xFUwo4qTqPVlVaGXDX9gcVr2i6iqQRX1tkXfFLX1kgHe1FjBmBDbjUdZgokH0V7vO1EGAoTwJ07AmSg5G0AF8oC7cGgkACPbkEk2HXvWdDROKW6KQvOSBKOKUn0zAuFSLY9sdQ9Uganfow3i5LqwjYxbSBT+Q+BSelHfVunSHZLARlTCa0s6yTC3P2fc1SzIdJS8teJYzwUkaQc59N41vJtalmrwkh8KzAJGIwA3Eb+2a3OsYe6XoXNhkX0HnwA01DR7h+56LBJvpjB+FOCPkJqmD86PtUmJ1FkhTbnEr1k9ntDMvMMJsBu4jEt7nThlKgykgeKOHpQ0tQ0hCuqMi3Z99QmFKHoXaMF31AuIjxLte77uEgeTpfVHgJ58pzhXvJ9sNVzGW9Vu/G+JN8f5VxXnUePAHkMoyYgSIrtllJOltJYlJse/E0HXCDNDNQUJ3Ocjb+hsEk9cZNvurh11ak/egVnAHpwcT0cGlkd3YPkf7ThyGCBx9iFUgB2duFgE0mgcMjy7CZ7oyqHR0SdcDL9aRq3rXWQ9eeyX6EWntzlJIchsshemp9Ja4rhEXihV7+cJKp67Zpa2lhGE97Pt4BGuicn8TxmPSmMe3vKabWx3smGQFmsFZaLKttcgaWugUxnZdU4jxbwuy7m8GyWY2/1Y6tboCxWht7dqmUBzdfhba+PdcMSvY25aPbap1od+/XBaneIVbY91tv12oND43Nu/nG/FRaSerOEsRAhHYIU6E39K0R35pQ58yZPn78jaUEMaDy9kVBgHQ9BFx63K7y2aXzAa06zO2GveikdQhoW+Pve12xzI3UvB9MqQ2HJ+ECPgSmQR/WkLqePG8+9SkmBbJT4B1hqrIwWcOsLzWRGOb7RTPLKoXByDapM8KF24FhczEpPq5T7EG/6pJvd1xcqyOGt8NktJwX5TgR3s07JdW05M1NowhWpz3Q5EjFw4oZF1UUSR5rpICtYFdZwaXg8b6h1npXGgE+sl2VH95GOjFg4liTRIE48LefPE+iXaMhdn7TYwdFLv4EMjD5FiibU+NIJuEMhi51gM5onwmSWDw0A3+3GQZsJmr68NwnqaNbqAS8tuBXjqojm0eptWIGjHmAUJfCkH75ot5q2K2KrTJM9Sf2liUfVqlMe1FJDy/YiKoOEx5zqjAaBf5PL3k3xTcJV2DdIGufgF9VjEaSQdXtYsvLo8m7IMbBnXitZr/vZjA5CuodbRh1qwYhwXsKpslwixCv4n/ZCXoRZ30EvdMPeOepCF43bH5sv+oE0nGTH7NHtOMk7gOQ3KIVwQyMAK9uy9tsysV7bDYG4CxOlJnN6vPXpX1zN+pw0uzzs5YgEZSPvUd4ItOqpJV6Tsl4J1F/9GUv9t+5lN46AoLLoLaFN5aEFRW6wxdBEFHODEwD7jTUsJ5QSA5PKwxHuhtexXhseKWfpb/i00YorRNWv6jz/UkahwrVp3hHyqMf+c00GkSImaVDh2xFE1/PLM864GA6kt+B/CF39y5EYvJee9Cg4J92DCHK6j8zsHM797qujuYDCsh4N15Y1O9XbXif/NRtBefqoREVrhBGvCZCFajWEwsgGaduaqeOl4SjQ5uy6n8gq7XZABceQTmNzW/Rl5apNGTxQLp4uURXLoKqju00IXBg2ZXcFFmZ4m/we5N8rE9XpqcV/H/Y1P8y4r3jFnXBaLutwnNA+FiWtHaljAFZF11qq1M8azWyXUDAh0skJClvTAOno1T0kJgddZt/l/zX/tRZa1g2wDnxs0AO2FRShLYWdozqkrRBfhtMOWiT5zvjHawbHLu9HLv3OLJbEXw/RUol5lXWZ9bsXeJKps1JQgvlyobYJImyVf+nJPZ8EngL5Q2wcpOuTwWSr4EAGS84HOjgNd5tGwmVqNs1zok6ugM3+KT4NvTt/XtF+sutdHNOJslXBJ6AonqNXO61uCWXql+2rO7X5k9fKvt6zXS4XUftlfqC584MKtK9LlfbiILwDKdUVWNF4nLSLEhzUdduEi5qOgaZOpSHnxkccd/9PA5e2EIfSKoTbyR0dMH6WQEC+Ai1nsHwlzc1W8d82EcvRZ1bZ0fDlOn95Q3XWN2qJiN8tH2XcoC6OOKSDSlCgcpxrOZUdnidpDJzJu28BmDUmS9K7IV4EvtSyszpeHeMxLhSrxsyjyucDC7EPOhIq+7YAtPAMXJPkaigHujMCz7bZkBgqGcD38BTucSnM5hwvNkve9hAnp4DYDIDR4PS9ezeEy2Vft2sJiaqx/mt6CLborHpHoW5tTS6Kf3+OD1vGOXtV9KuvL3xwGqlEMeekJ8Z//uQoeTbK1EavZ7qBakShL1jtT0gwu9qm6iH8zUfcIp/iKZ1k1q3mOoshIocMeLNNiA3uW+XVsoSyLCvNmprKQNSd7+p1gi+SQ/2Jm53f1On6ee1uSo8CNBY3rns425u0zDZCn5/uVW0GV4NblZW8CtpYyp3Vl5sDcbJsutE2pq5oU8VtD2z+Eilf0bbixVsfiOwH88dDpWIf3moXMv5AvVfdEu90WaknrDbiYJFj8oYBlJdftCWypvVT6J62atw7/9Dl2nd9ifrKvh4QJYcq207zgYinrvXWGpRVGfvnfXDPRnEOw2YQZHLt4H7SFoNBRB46lBX8mUnnr/OfpB1dJgnVsuHNSlFvCHkTXdRnK3K9R+zyE5sh0CSYqQ7iE8GzYtZKn3xQp2yIWIU324kznQuMXW558Dt0tmen/lCAo2bG0GZCZW3HfF2d+iHx5CWr9hUkKV9MDdE62B7cB91WAMh4c24skXVqmNWfcM1zwwjPBg8YVCYc1VFFnP4KIA29yo6ro5tfYHd6mT8caFohnBhIISWv1t1jXmFLX+4lzMPuvgcqXu8IUPbSu50eEahNL/5kaAmVbtv3hzHluTT/Lb3JWOrcQfHLyetIRuhEY7ruS8qcq7AxQKcWWcrumoj0kJuhnSghH5j+PL1IrYo5vJhbQylGcN9qhucsDWWeqCvKYQ9Q/l1c4anabo6NAFEkSQa71yf6iR+0NtFFOpOyQAfmGpKDL0P4DtaLXC/mzfc+/4mGcDFmkydqfFNemq3PbarPs5bOPcAHpUB8Zo6v7p8JEX7oraIdOQr6gnYqfj2fHvbp4SBpIRcgEEu3nyQNDl2D9TEHjk2iJz8PSXWa1sZp2eH/UC6A717DJXxYmBmLPJI3SPpKHiSEYdHXQB2bTG/4o70YdHME/WxkDnaZs5sSeOWgFUKtqERydJKWDRFCrOJn5/SWAc6WloYEJVVisPqoh3u2gHIKdZOG80COkqVXvUOQZ8H1sNX6t9qpkiRTbp2d27DEeaG9PUpDMP5UFIgNKsBOaESzvrd3odbAL52d9qwvYXGvvGE2MpKHUSLaV1pUqppYpfjY2G7uu1rhVJOXdZEWqVyDsyd0bUbmGBshln0UN8NWTySwZKf7tAxJO9v7SwQ6/Gql2VRmHZi0uEODBFrraFUVkuF37h0pU6ZX/hAUC8de3HvTZ1HYWxK2+BfuKodOwPTNMueNhvvrl+Z9V9ccWEKq9snp5be44+9/I4mtSYjVu1YRBsaTemLg2HLmBup6Bv1ToL6R4FXpmJpEbnieK1SSM10K0wLyy+tdSaEIWaWxe3ndpnveqdXXRrSKzZqQbXm36rwrYKwYL24VgLZs06QToRrs+Szw0YuykWPwti8AI62Fsw0oQTdOmZ6sxQjBL8ZDnf2cQsxVYFom3qMi3yZhVl9QRonNhmSN8gaBGD09mpRXxi9YTskN5QgehdG/YPBjTyIB9dV31mFYdNT1lfMs2Yhmtuj9Lj1oy9VbIB8A4d7FBWLbhlYxcnv8XLxBoUGrCbpspxwJqpErBMxkUnriygfoDEvQKMRdqic5d9M3AJwYles26/IH7CyiDNssChHke33gSu7lxgeHbkMjGmLOm5Pgla103ZvzM002HKXTi+v1QH/Vdp3jZf/JLQV30nNqNFS/FwS9SCB7UQOyqXp3dtlBBU0OT0wMGNpjFpXFu4MTk6yabArtNqmkJH9opzWZiq56phFSEQkLfeZKNscFUVlvSKnUvWIdpoPzw5inhWUte16MurtkQj3/TaSNDC4MlJSmcJbIGX1oDI5npxGvMlBmMmmGRFuZkJzBCpuski0WSBNU5SKFuC2jeJjCtfK4Xc28TgBbtDPZ/CoZXEQHZJcm4ayic9bE72mRs8toLm014FJ0O2ysislUijFKJVa66lls3f34ZWgXcZrL9p11W5l8rUwypJ7grVKvjsrfOub6207eJX6FYP/JOF5/7J89+qc5UrARV9KO3UdwDtmvUCZ5J3gCqDeNejdLkpJLjArW0Ie9fAeTyf7hX6goJKuUvcgPJGcP3iDfY1+wzT8p4FiRojFUC/ESlF8tuYZh0h7UgwmFCKFtchYXz0FVp+gNETlog0K/T/+2pdQD+ZimUYZkN7QuhvW5UiQHOKdTu1NTHYKSqvaV+PJOtYZaDpOfvy5iUvru2Uoajfi46p/ZhKpEOYawLCqkyP4fLXUONJhe2RE5quqSRUifovq5K7JFdCEe1Qvi5wq9zH7S0sNdjqzOJokX7oIFG/qcVqq+J+sbbKEIybnoG8nn93SZCJzQxMdbSavt3Cj3KBxmBwNCg1IHX9Pb246+bfbP/Uvxfb67B3lo+fVDxgX23Rw/azUAKiEphNu8YRrHYuvmH3fOLwJzQEVB9VtZ1Gs6OC4UHkuE+0pv7y8G7JtnExzsI0GRCrSm+Ie3xNxylrQJrZCREvuGwTn/WpUfZeyfSrJa1xyH+0H3WpUq4NDb6Jq21UQSXvrS3g1UVwgJSRxn9HuAIBwRPYmwLphgFjtgdmO1TFTnfaQBAT5rTmF4i7C5F60jrs2GPaO6GSieg0KOkL67w8KtRyveCa1ctjzia2gsV6q3S3jw6iYhC8KZDo8otOeZQgR2iXWdb8JJcnCex1wZXO3xKFUOZ/oWXLl7BuNN3a7T5dEjQTZ5k+2AFDLE3nALdOjRj6UcBFGa2xTQhUBFaUtXSSnPpCVIPfmn3GsbIE+x9pK5hNATWUkbP0ZMALZg1AS4afojmfgLR4e7ZpPbkvZXN5O4bX+20ztjAwkJ4Jf5AbyfazLPachCojSZh8IdB+6sjPHwK9uVWuakmn9uFOxB/WgVj6mWrZ8f9DZ4aDuuCp74q9PbFsL7eQdQkNFHlYu3Xq6TghrQlIox4LxuoauIy9hhOgAgSOvRj2ZMAdE2tzJRJVB6dCIN3/d+MBKamdabvSNrl+yPWo7gsGPDVUwfHlwYHkWEW33n/2gZT+i1+x2OWOvyFj0qvKhf1bdd5HONxtIOCxY30y16ZYRqDkJRmm46e3QhlIP0RU4ntmxlCm87edDDq+r3XNFzDcVlHmJrO0S7HLiXs2s2zRjqM6m0lNV8npGZROEO4TWoMKhbl/KGw7isLIvd3yNWMYVmkZByfyIt2bmxM1v2Qw0iXn7CfzTdrBr0369Y/mw7sy92Z3iKO2+aiq6PPVCQGo0oRJLv9+UeX/2EL1iwud6yt6b85z792Xx7hrDCpiV6Mz6r1X2jUE0gVwEd6l/+dWF773sj26YgcXqIUenWGPp6keqFIM5n7uPUxgFm6bdpsalGOngt6ieZPKMcn2GTahQ2NjavrNTJ6y89bhk5uSWnVgh3djrjInbXjjUI6eqG6YdMUH49BiUNDsgqBnBm5b+AeSfWB21oNOwUe5Sd9lpz0IYhW7b2l061iHvslGg7tsXFjt3lutYjyZnBwN6fnIzDnLNohaoGgyFSE5EGLKPqxDeMOQxjXqf0BC7v09r3y3srL1BqaOhpJC8EuDMqcISj5aYUOL01eVQWxM5seILsCHLGu5t4/OtFF6SpYqxWWgN1MVk9nxJPRHBhJizMNhRHTQlw1m5XPEw84s4S7DqUCLZY0ED1ouplN2PjyFP3A1b+KcKd49c/kl3P2CR6Z4/pOsFLc2LJVPQqYL7BI5DxqM6hkcuUDCM/t2J7X6idU3/wbNtaU6qH60TdJFw211R3CmgHX5Xp6FKNPeKhiXbhiVzM5FZ46RrSaSZsi7YyuwYajYyRTy3Arf0xSTnTl+XTlR8tlKQbpKizeDItDIWeLnTdfnWiUYLadDRst+XzBaRu4eR3HRWnFCl/HmPzVdNtCDdIUgky5t6gMOdJcN+q47UdQZ2oLp4Fo491U8tfxeGPzNNbjRmbhYN8gKMYLipnar7ON31xeGhMC4DfdzaxnRpc+DyjS0kzCHUjtTGj2kwGwLOsiCxP+AfK/yHhhh0ubzgs8VTaObSpm6l+5Z2yjLm7674iwQNG8L28SuqcsFUNb54ibdV+zT+G/u0A+uOfP9LZ6v0Jzr4i04/PVlvytsFYWYkS0hVezG7mVd3myc02M6iPTGRmHOTDxl1Hub1Bw7s6rNXbXZBHpSR6CCT1kMmZYuv3dltqDGAyHFLqBywh7oG6r8RjinqBlwxzC5BzdsGhfSX0aUTmoBLqtIN2hRQqCgNGFT8pphx/HZgpmekT7WRZxb4dTKLmoWouXS02mk/xjtpBD37B6Es0BcdebdYap0rlt/ZeoEuubE5xJ6380qSA84851SzbFfhzGPxjGGztREeg4oSwQ0uANa6Wlg6ZQ4rSi+ySpiG0RtTesneo1cuKNcaMn8+rrg5XqvCcpQfOx2b91H39GpK+pTLpORz6C2G0Fkp0n33HIdJbnj996zqpLOts1rZzb1PIrB9rzfGTjBanngT69yy2oWDpCaN92bqLppwLlM7JXqSz6HDm4o7q9TOQoiXF7JBNO5AAvC4hICrkpfNzym2eZF+2TPFDMktdawv3d570MCGlU81Abc9th+tAWvjtayuHj5O+ApSpQm4HbrQ7onx6FIcasBVa4njEo9gDmicLkfXE5QYQbba3mPQ6TBtRKE9BWisMMzQS2mQc/r8CS9fTQ8K8nTuuKsqLDv4FdFDh8lLMQBzvQZRap9tVsM2Gf0avQZ16qug6FRmu/wCwO08tWgIVk2wajh+F7/qyv4ersSO8sUrXJJu+fB65DOKB3P63LzO62DXCa7sAJhKqLFTFpb18PnRVPZW1MCX7sYOgM2uy42egKu8D0t+Ln+KN5itda4qxb5SbG2ZnPwzhgAzBCxu/K+0ou4abtiQexVCaqmlQKyzzLDZiDu5R44bg9vOnsUAYYDnSns3njYfGSl2nf++l3hkQLh+JeEfiR/Mn1GeofqvDVnRtzStC0slDTZyU55vr6Hdq+9FxeNXOYzoG5ynxUjHz7aZT6FWxFSsbUUEq6zQOTDtnkrNCgf1p/D9fn/56Y4XVKw7IvTpZclXx6dbJPvAOEP4uyUrqVF9H6rGZ47lYVOEIKVRWprIyYxfM26KcQSjg0zcI1eWfZIQkrnoQR9UMAAAk1YyF1jxjC6iS4ClHJfqE3TW8Bo8BfqLMCqJHtQOjTLvBq/pf5uoj4kZBw3ISJJgyDqLADGH03BdwWKyXjWRq907W/9XGW2LRSzSbCeeEFJF5tjGE7UCCTzUehwq+/OX8hlrclS34ZN4LKjvKVxQzqp7nM8zAK3KV3mFT/iPg2Ap6lYqGt/0PBmc5936VXE43yh8+yTi+i4Y+lCZYJMRcddo+dVpiko9cTsVXcyq4QNimealOZ/aOHbnFBcuZ2mWS5Qf+mUJbMuwRfUA/XeECbHWQcENSHWEfmDOW7JHWRmIcojIguvU6Ftp5y1Wj/E6OQFMLJSKJE188beTIM5wj7b3k/jYpXZ8Oj4TFOTWGtDQ28B0ERKmOkFzWbj6yyE49ZtGte0XuM1OVA2FlrhDGFjrWHc7IQZp6RoitYsCO4MQu2CJUaLQ4CjRXVSNqOQkN/024f0Ol8h0O+kbnvrHCkL9lV63xxiIvCm2abdJS7eyJlIxpj6CtdHk4mOTww0z15vJ/79Amq4tVRA4MdV/p+//h006MIq8TdVj35DsrVPGxNAeNk18T8Do0k40jLEvxZyZsbx0sUXqOop0Uc3RFufymfvDk3WFUwI6TR4sPOmmhXJzRSnviv3d1UV/4omBq5BuJh+adwEM85ElXfYOK9h1Q339OpeUV+uXhPvLO6spE1HM7NyWbCPfRIDOvNaFsFeuYUQGSv0t+0LJjKSAvT0VZ2EAjHH+ivUePWszCj98dyNkGYD68TcBr9wbpqx+JoUA6q5qeXdGxOqfww5Iy1yIsKUMuWLCre6hdH41CFnuNvIlUxm1KBLx14up5h6Q54wfReeIidud4PCmLXok92XWFDR8CYNr1hL4P9WVXhUOQlUu6PwzloNckFxdfyoh9K/hcHQls0OAATPGsFP9Hg1KA4rooXO8Ri7bwthq5sNG7Y8p5QNXqXrang+CX6ePY1gLLccGCMlOazgKxcSX91Cq17P92nEejYbq3wLcsXZT6Ur78UVGtRBVuRGcl2KjKGtjMFrRw7u+QQvG7b7HRxZ8ghz/fKbQ18aEIFZD7Ja//m/pW9Ym7bjs5OYjxNX1XSDFO1w4sIyj1VTqPpO0vj/nz2ZdxrTNE1VZ16HYKFGHgfjgz0LPAeLF6A9SXDkBcmVbBP8k5pDVqVGtitIaWsMzZx7FF09mZxcz3Qnnfpnj1dc7Mqb22H68JksHAgrinp0vyiMHQw2ArgUUAFdU7pGKEWBo49tteoGphKkyJaWuHyUNWGK42gv4+md3TOyCwbGhkU12Pi1b/NGsBAR3o0fDM6gXWDvZU9wz9aO+LlboKkYvQST2ik/ckQ1t7EAiix1QFEX8lcJKjNv7Xe8shm6DFH1aaK0HEgTS710YmXJvkuF0lGyasCXKE4md22pGvir7l4TlBLVLCMuLru+IAujimnsEJA5vniJEc0kLKfCzanRY8CIsJI2dd0Nf3qaNYxC8JE+rlWvyZSeHAgO1sVYChzT6A3ke+RgseWB0AusIazoSfo6rXTLdo2+rGYNESodDV7G1JJHzGtcUmZtfxnvTsKbkwNj4H8kKjfyziQ8P4hQ0urEGxSkWYLwPrVvbPT901geLlEVmvf7QHkeiKDNvOclEzklTpJJppRjZu8HOFc83bVdqeE59TxOu5g6AvEQFCj3see5ZMSuLAYT4/Lu2AWqVBZSXTis8EzRSqQl8gxdlXXWnghJCVytohb1E6JQJZAsrYBL7SIfw9BIMyTWAlweqMXrLVXcOztHD2oxZpOI2SgJVz45kzZuM7eFUx5PrfixOyuDx0eZkJoxJb89N+SDc1rEJnBHNVd1cUNuvFmo95Yq/aOTpDypY5PW+uERKZ/ZM7ijblCjTNHCrkZf73MQfZbtohQsHmdoObMmAx975qtJyLv9RyXu9aZblbQM4Lu7S9PRqRNlQdmo12VN3cfGOs+/uNlTfVKr9FFM3ND5ReF6cH4hTKs6n88fzXexlpLnPOQiR673tqw2ZqOlA9XxSSqZA8CD2w+iJFsItT67Mlom/r4lDYZiVaOD7rVhvWRYuDZTYkRcUl5cq8/ttRsLcE54gPKYuQoXkerXGWt/lj0xFOWUemQ+2XMBWLyDPsQzPjpSIyNpdILYuL00pfEmM2BSccsbZii5dEKW03HxaJxvooxXtdZLBON8pS5t/U7lmK6shgNga8UkRii5bLZpJW4N9CP4R2kvnM12LsR6VcAyyTBbNbKznoT9Us1GFZDtJ0FN2ma3SBuy9aZWGvJRgbUbHpKsqlrM/0ihvjpopoDOzcjB9gAu0psGIbrsAqh/BELJw/kqXm/JEvyCiIDf78pzIgIdLKXgxVwdXBkDGN5w6/bJOXc0i7B3k7FNpz7AtObQ/eSMsmhhZbmxQzXPqRMQKXD3UCHg996aXX+o6BPfyWVR7SASkFnXoA5gmbeKLUFX34tH9EC8hy3j0MTcMow0ee3RTIgNdea2R7Uf6bgZTfTU4iKgo3cxNdDvR67bvHnNA8uRK9CSxOq+K6Y1aNnZnLVea1JlufSRV1xNiUPzXAjsZjoaTScrM9zwzrmzzdatdnBVDQjDJvQcsqjRQmJR/Zc9a5kG+VQh0ScTq37dpJFl7LSXu154i4xu6R2DZpVhqhq4qdJaacsWqEXzkurCjThPNioQprM1iqhnw4gkxjnjyU5dM1t9iS+cLahIgAvWl11nxkRVvlRI27wRs3IFrxgnrf8OwMw+GWyOPHCnprCSlayAfxxBC/S59nWsGzs/6Gsvd8b8Fsm6DQLf71iG4qtf/Gr0uxuugPoWRRwqAnnb5xR6zphtFpayTLlF3XEoa2T43SL/vqNSTLMtEgcNZK4aJ/o+OhrZxP+bD14Hps6+VUmyu1CVGtnXvWbgong+ZudUypIN+U7fIYSzkizlyG2mL2keVcTg/cMwEyUQsRYbHdPJnLS0BN1KpkcCpoOctDGfdMeFsjfnargXKvAhzK4zwpQ+lIPt+OwE6JrApY8EHAlgqdgJtPb55J9/GG///hADRJj2jNp9gdhSIoQk/wJc4CHW9o4jtbUIh1QxEcBSxLQXKmJycf8mRjus1gC7+SjL1xOPfxlvv042gSM3+hDdf4WhQi52m/to9EWd2Be15KGfZkfBUG2Kz+vEqbiXqoR0zo1L6eA+e5XkxMLSTqVmhvftCYHCR4kWvkXi2W7zTaGBzvRcus+iPIvQ3geWvdq36/g4dpgGmHyrVX0wZ8o7xj3Dst56m900D3+U3vMv1hJH6cvlwgX+6geUKBwspNF2UX29G/Y5+PoYPziz+Oo6G6gAVP/uarwU1nyzO1KouFs+Tm9PEBc1Nw6WNGFVCb7cFrajQRo3csm33zcBtPHysE6juuxW5DrYUqj+MGlzXYkWlJY4PXVy29E//x8vzqbcycKihXKfNPifTlxcpDek5p23r0am7kH22VXRp565K2nd5DcVw+ux9yVLfBTESnS+7PesNlV3Ax0OrUIlI8QFBE9cgUlN/KI20rniulMeZrmu+s3f1AqyDE1yZJzYMH6n5QoJnbRCRyMWxYfKIk1lQxaaA/m1XNG4ArIRQIuK4LJ563OVkXtZK9A/ilLhw8bhJbZE1bRjV032y3V/1AMnXWkpiTNCsU5RfUem/ALNL3nZ78w8DbRxuafPA/20K6P3PBvClbTUd+nH55aT2BbQHhNdsViIlkO5GbG/8ik8wK51nwzLbbMmZT13zy4EYNYwVZth8+g6Ti1Ud1yci0ecjJIfzJ1TNpRRMYtxtVWpdnMSOsseymDgUQS7bgzH+ZsUrsjPTGM8XfjYsOun1iEfHl2MWLT2dAEZq1DZqqnSEopApJT+4OAFEh2q8m4Gx0d1DG9ovPxp23sqjGmUoUuocEs4sKbPS0gOUXCnugRs+2r/mc7riTr8UcLyI8OFN+3pnCL/wWaS7Y2TIo9JolBcI7qPZhXq/vTwIakV2qbjxMQVLyiHrjXJvDSP8E1Dsr1yzKukkkpPWoYEF15PPseOg7zk2mEWF0x6m2tW2jTVooscPL9XqxKwOiu8+Q5sPjW5mLhLseBUJNUyeb2Jq27WnVSqw8/a/R03797yvSSThn6b/apHzsVEE4X1WQvVGm95oo6T6dT0CRI3a9kWwi8f9a4QtSHWXmWe5y4gI57EJfhZV7JI5bJiZvpQVobQq8xAKc9NkTT0pX1W+fz4Tn1jc+Pi2MU+xc46bIwUMVDwxsnbjqkBMNMgy8FC0adZI3/QKSRfxWqrZJ+5q5ZjD4PTcV4QfeUAjHK/ck+BbZv3docwdNuUekeHt4e4O5v0P0ZJgivXgtjWzsZ0lt8KnOW+ECFAL8dRIvsaET5cH69rMybS/QAkMzK5LTTr38NvQ5tVBgH8aIetNNMrYua+1xufXkKvVUOkl+QGb/X8J7vDLPjUbNMy0lhe79P/z1CVWaRaEWR/DNK/PoS5O/iVQkg800XtYsRSD5MJkymWfzTKFrszAWXiqOiHc3d5IPeEvmRruDj7CVmCG/VWFzE4pDAiTbtDXeQdo/U2HYTKycLKvjOd6XdrXWYr0KKrqUiyfPJg1nElUxN4jp1kUtZNYEEAqe3NaxJoPnINMphK1er+7h59qvzJR/5wNScrXWSXWTfqWdrHvKsGcg4CkMAa5j8nBaoW3S+rt+vn1tJw2yWVB1CWMklOPmiWS/9MJ0U4E9OJVfKtCFwnjRaMjwtYyiZ1F95WX1AVbhl5XZLLeH12uDoK7jeVIVUJ4dq5YUc2oOOGdZqT4CyaxDMXfWaaOJcFHx1Yoj3OGhCZ935deDOhGaOVR2OrA+C2KKjq27w+E5gvxCG6yftjY4qlPjg6amcqebrFfbso2PEWlK+abCN8ZswGiC90vbxGD04DHJvFzk7kakwFfuz2ntXCXUFtBBpb/E5CffIdqAsgCfJqa4dQQpjXgIThe92GMi+66ke5q35PA+WHNavKmQeGppTZbatYi/rIO31QaRGjQlrZMu1Hdz9oodi6T66aVOX+tSEyPlTmHTZECD2XO7M/ezCcvkCGSV51msi4cI+oQpLxijkRPMJnkUbCbKmy7M3TwIiGvmH2BdmmtYQ+F8NnItnTnNGkAxC+VmeQG9NugAqjlKlC/hEYRHNe7dpsXYgPdxTUyPzBnndSa9V/f1Q7Ljfad0pFHfPpRdaltLg5IhQUtwmALZj6cGOYzALItW9z1og3OZoRPWUoux3VpT141trQkYNgLE9POg5KKngeeCWzKVQV5aNjtzm4aJvdruiJ4GaMVTliW22SbcyJB3uFKZxUcgqXBFGK6K3uoItuaRSvv23rRnANsQLKMRalp6WtztD6P8fHhoyyZVoIhMVbnRdTWVVSE1vCKEsOk/fFXjlL4CDTlOHjAtqt6LYMTveCXFZWGZMB+b0Tq7G/cmDEmmqil5b8f6Y2rjDZUgMIL2xtgdm4QA4lycjtAcEHH+lrWneBV1zxL7rIosqDTVvEiUqk/uIgKI/zDSp/RvpRIBVtiz3JkGgnTp+qSfT5j6g930R0pouf8Zi70FLUKeKSBAz2kMRr8/m8Sr1/sAvBV/RZUEDXUGlhq9OTLsm084umOGfMNeVVIHmO/D/2AHNDiQt1Gd7R7vDElDhVpy1jPPti4xVMWTFMDNeJUhjHiocXTzPkarA7ZTGYNfFrszagrzP7tP19CatCyAqpg2MMftNxqOOZMTqNs9RA87FPQ1xjpwrYxwLPmIZeTGb/zt94swyrMf/H7VUo0zQZIDJo4Seijm1CNZ26/MA53ZllZjVOp6W4JWFwzbz01qd5p4srpfbAOMmKUqX5U78xiK45BgrM7yv3JiLTVuuBuWAjan26hGFYiz/S7jABoOw1FIgG5N8ECro3woymVu3YBQ+4t59kk0bO0oHEcjXIdF9qD60sBTu27R8bLRuZubvDpW8AP98VHQFUpM33cl0XwDCavXQqpLpim2kF1PPVd+D6j+btLZuUTQzxNofqzCIjFk+yUKfxf6/9HE36xzArt2H6klLQTbMuDQNB+UrQ7qmbqpCXxjoJkCKSVhnXThPKS2e2jSYH0VNZSn8JWemzQSlKUPJqdW/grDO7QWDJkghaCjhkqMifIUBsLkHRS0XAQGx+OUKrpBihtrH7xQOIw7O/g0ZRR+QkIi9vl6nNhBK+nhmKjntFhWkVH2a9AXtLsHSh1YTWNjRW1IBHaTVCQteyRLEsUj3zmDq2SB2SG6tCgARYy4x07l9NjlljqsksLOhWW82HpG5TBf6O3id9dy9rMa4epnaw0bIGYJeEvAzZOQkEGb6ahca7Vk+Mgq/pMLuHoTcFMR0o2cM53/asCJfBc87OW7YGNaPIOwuBcWHGw2YlK03M0V5NWFAnenfp+r973XTkUAQM5zRo1JKwaWA4Oks433ehq7ShL4L6SDCujJev5RGIHJ65tgA94G1uiTu9Ifqyhh0epJH3ygLQVRcwKfxMC0IjE9JK9pRsJcKovOC2f+3KTeaUnteZq3o0zcKaIB9LlqXdsrldZ263rcjWugn+lAREXdFUIwcVLaXdyqyIEcSfUPIpJhFlS/Y31T9zJf4BtpZSOHxwZRXVkf0BHapV6TypyrsEZ/lXMpeMwYQrPF9pKAkox1C4laXxj7ZnF2viQvRLvP0vVjK3oO/Fizeu4Lyxl+glMGvgrJTVF6PHcb/uy9rLyUk4HSPx7dqCyXUFu4T4NxeNbiBBnnhMz53Lf/xVU8DGJFmD6SSWKukAjZPd/5qCIpF8LWhhmO9RZXnyL1Cz6OmJ0QAz2k6hZCjj1KrDMr9xq3MDV6Lqu04yIICMqmZTW2K60G9IA/OaqalvbdFvoEC2z6549AQsJgGLN9sSTKeF6nXnGPrfnYKnHL5O5RX/6iooJ0MC1xWwJyL0ce/jqgw5ZLfasGoJ1REXGmOG2cRxhpBLUIZskvjWYTbxCKt2+NvJe/HTx89TB043UaVQ/L8JFbm+j4v0GQ7C0cvXXbMqtE+nFhARTcrwcU/KPN9kcPX0yGud6yoH9keOAoM5KHHrVLTETGxPgiDLMgX61G7cwEOLDTIqiYzBgTeFKT7AEwZqpenGzqwsolj/iHD+bmYOFsC5hfmSqTRihpWUAE9mHjV9QNKdT0T46fZiOsASP5YRKFttIA5IV8tfVo4FgFMw0yImdVTfflHMva5TLgHFsNlQ/h2levO8V3l6j/HOSeKVnW36fUz682c3klR/92TEduFCYTqdEuk8KG0WqE08WMZeUao4bKVPXNeFsxtqw8mQfufgTMOc7rMBslb5Zh6cYUztVffu8mcqkCmqgEOGpoq1dG/Qt6Ebs9AvQr+W41maDBNcthQ75roEUe/6RRHdUdyU/mUkIGvdPHcK1TfGNbfDTBJEFwromez11D1NFw9/S7f5U9HfGj2eOJldaLrySml4C6FQI7MQk2aZZC/x6Z0ZTK/L2YzTe24bZSuEQ0t4KDBii10sXjW/Ci1i/ajmpIzA1gPa/foPb445XVRp/o3tpymc5SdnWX1HKWqoNatttw1RYydv8F18qszqGRswKKxftPEvDZR1QnpNnbcOMO1iUQ7wtHOFjz2R9SAxW4KVT339D+0izc2onEtL8/vSc2Qwss5NBUZUQYs9PAsDqBFu5r4QAVhX/WddLCq3Fian6QOM7KZEIkStq1fUbJrCZFxDU+STEZ7Tzv9WEUtrlyzHQdCJ5y94ywO+E4q8Ou8RZ3ydSJHAcWdTvUEjLyDZo4m/PlQz42yp+PCj5NIOUFJT98BRb/VkeTLLNkIVRlBhJhhPj1pgZwcNt7+2DO6+dYXBcbxoJLOtGmIm2Du2Kf+OX/sgv1nTo5Ht3fg8dDuSCKqqH+iMj3IXG7vfh7G7BbSe4CbANR6osZVWytzVagTULCflBMMqsosUkJA2ohbO5+B764T/4md1Yg9Q8CH3PmZokMDf/L4sWHhiRAPinrsL4epybBh0iv7XfR5tYL90mqYyaH81VbZgsjI+FL/kQm/d5k7BwmEh5dx3Vl7spRI+d6H2qfWzNiGoq/P/aHjLlkwq3KXsD0lU5hwmjRbNhwAndQNYMvb+koKBBs5Yj7b7yt1AXzJjM/S7bYnMojzc9PXoo1Q/DCNZOSDoyYKci2vX9KrkI1bl+iPHGNlD43Szp54V2j5u3aT1HVAlJl7mKuSOYAuTBGik7jtwY1H+ncsp7UkhgC5M46tQCHD1gi3EKBLrnzPdbaEa4HgE9QUVjVut3UDa+VjZfuAPSZ1PnyVIbCH7VNxCqhYd23uydMN2LRZNx+kdU1L2jb+pU9PsI18noEqydIhXkgh38ed/JUg/CdeUkH6e/tfVLlHhPZK74xm01TioEE9gLZtlqZGglY4f9N0xNpHdJJZVyfmc5SYvcUHMu9ql7KdmyrQk5CyQdItEOzzx0fiG+YwVeo/RZZpXCzY0iyXnqBzu0yYX/UpjZG+RddQBzD23OUPNc7uLibj7ooe2EXgYZpvURAMvWJkmdjw0INL//M4urM2aGmocfQ+3vlZQxFOziIiH27ew0pFbl5tyGu5aO+49/eScDKM6tAyRqn87fwUHvBk0+zh2OrwGKlXuqrKtSLpa63ZwVZB/TKanp6HQs68ccaQWDPYBC1Fl4JugGGmf2SGxKj1hLWZPTgoz3QVQmvpU78JcKUxGfsBrr/WiANE4tkkxiJI+DR9vmGw8hECfBucn+4Igxnyq+qzohM/S0YGqm14mbVKvWVVWrzM66jhpvy17xdto7QeIDKvr61UG7vvUquDdgVa8jDzGktaaGe7BvJJkWscgUM+sHLU2t5hnD70tV2/a5rC1qyVtG6XgqrxIo8LIOdSq2sWt9abLHk/EbrNL7zy2kEh095+9VM813Dg+izEdF5rAbHNrC+hU9qODrE60AE6Pw/XeiydfqH6ismBVP8K47KqEQaadj1Vrmvp8GXwEMqNxzwhSJh1saxYG3B+3dw8YfQoSpxbcPiwVYPHkM8PI9eCKeQH6QBnI6mrUVkaZmUYQrwejhVlCiRfg7c858EddkYejSHaSoPg8neVC2dQaYXfVOlVpFO4/SRGWeB7t2aUmOSmf2AGcGoYX47H+wpRj7BPk08owmc/h6OFFzmaxSFrmII2eBuxSTceUM3riYl+EQKm7soqms5wEddIcSR2aYytf3CInFJSthRMuEgGsg2AVDTpynMxkV/U/40cIZU60Xkapkdwlo7a6i8QLTfGt8hDvnb8+imdkQvnX4TMxThHSujeVPg1Ijkfh1mct28tQENNLpJcmlKq1oXOsKjjvPoJZO2eUGtOK2xzmcc5SAQWj2i2JELHKtqQkcm7Ji/e97cufusTNvquZg69fJdKTsRdaRdnrO30RsP5ZprFjMg7JG0BZNbYzEL/YOz3aaGxfc2PG1ToWzxyve8uK3vyBZV1+GyLYaPpWyXS3wYCQH5MeWsf2IZfcZk7x9ugknOSWSFe/y8j5g9nhhZwifJOabSH8TzgWDahMyBDlUXxgj7D9Uglx3bphkbt1WnStXZh99f2C4nlU07PwIqDNOOeOfd4KuUYU6Jdp25fWUEeXmQ2/dGk3V2bcClfAN3t/1wrOYZlRkTOq0f7owqjhp2CSk8Y6PnZZxndndNm3PLUX9orAohljox39UzP4Is3Q/1Uw/PQDefgo5FBOQoABVWHu1IZP2k/XezoyCGWbGR1z8B9336jc00oEaLyOPm9FVYB+va5SS+t3vPB9WnANNfmdnLL9Ci/pFtjVpmCl1AH8FCA4Zb3LvHOMLWbU5zyTfD5ysAVkVNM2V3gQTebVIBVPG0hRjaK+ZSKrENaGhsABcSdRV2gsAQIo7ea52W77rji54vdUoaw2+QpbnWITMWcpui4Pbu5tg3ioMRge2V3DqQM9KIhTItNErguo4EyH11XCx8+Z8UjYrX82iVYzcooc5zSvWYhjktzNN+4YfvHglJvTGOZF/DkwjsajGdssiaTcZFDm7lNiqvAqxtylcjnKa1Z4A07+/6vrWpbTWLbsr3h2J/dE8AYNJdlS6x5Z5gisgWclKOO8AZS7eERcRfSH9bh/rPfK3M+CM7MLBEVVVubOtddDDJ/ilDYRyASL0DaCUVpKofz2WtuCjPMeFklrtWzlGJbOpTgbhfIhGPyvmJ76Vdt/va5jqY9LmT+5vK7VaV1sPPxR+OPur/cLtelJurfajmVDGaLfSaLekxN465d3v+YM0eG1V7+VwPpPmkE0V2xRsRVmO2lOgvSlfxDm1Lp80x8g1Ko05E0zVCXZt16dhAvBt2/q9KFQoZ/a4DIkWBq0PuUcxLP1RsasZwxSGzGx0vtNJWNqloYkIXAPmiAaG6jTJSQ5tVeA9VRSBnnY8VRCaRYLppYpXJRVedva/kd5C8favfeJ7lRbJf8GmhAP9v97tPnSvvYfSKezPn1yWmR7kcLCyzwkHwcbdPPyLl7H7n+3+9qf7COnJMjZ0R/TViPL9BYLVUnt3V98ofoPRhTuLeSrWSNJxH2Q8aQ+lQnhM4fELmzicmBtEVl+eKqahjg7J8hcxmEEbh3jDounopMlCC+/xe2W+urodJ+HdlbDvdRnN/P1tE3yUOecxPJELS3vsG89mI2L0KJpemId9GpfhdlZMKZMw/U/T00/QC1sG6l85xLyWnmGzVQZNkZK5Wb5UXyJHvn2fkj+hd9MdnNEs8OBSi/5He6eXfn7OTcy+L8UYHV036ve9ey+5MzdQPKaGcXgZ2IIVShePU9po60X3eMU1pbJ1KeJeMfLsS6R0hCxTGrui+DBFdC5rR0Zcza26vnUKtxpedEjXVip7qulAftfCun4HfzvpvS7a4fkqJvIXcr8fVfS9UfxNxdB0q3I2XlG6qs57efqHLX5dNEGPqRJk3a/Ke/PaHOs5WL+Y0/YChQ0m3lAX1XU7Ly838vIuNWHQ4yEjq6Rzg8HHh32NoLJUJnxPaHqJ+blwLri/sXSZD7c18K4VyU0O+Hfkri4rXw2wLrZOyf9WyTZHpzxfn10r4KVpT77pVEwmDnK1AsnOnK9BITE3dkvYBxnNJEUCT4gaKpM2kIuuSjNhs43cF995DXA0lrGYucJz3KaiFjY+0OWSesNuz79FZNLWEiMBBM7O8vv3tSkJmuLKWMuMzdW7eAb1oyyQ154kU+ZXzK6DBqCX0lyROW+OsQ/kdYilWC/4qvPFe0v3apBlF2/7t1BhL1JXPTLYtOGpZU2MxsWxcvSS2v1Kax1ZSjY6vvhbNfBMhv+HX02zxze+lp5PU/r1rF/nsGA4S6QOjBKNPxp+xGyEIcz6/cmb51v8z+M80vTDd4fqbJ7CNhagOPDwWlgmfo8sECoNYthlVomyQcsm1demfeRlPZ0NhoFc9JtZXs9l3JFssecOkRfxdyEpYYz7hpeKb8pECYmPaddeTRkj34NUruJQtAsJkHljICXrv0aLJ4Yu6o5N+/VmkxaHqq/okCQfeO4rdn8/o+3LFPYOM+snjrP5qq6djcCHIorkjs8FOSPoD5EasMvdWz2CNy7D5pMnXNy0u2R6JAmEm7oa54rTz24umyl+Vvcg7IPWtsUCpJga2Nv9aUMdrPEV9HKgT/l2qvUQ49aJ7i0SV9AtS2Zk/13f586qqHt9Xcu2yzyd5oZCNlDKTfUB0dMrjM4mjsyc/WCvZmoqu8X0s54HD1dzlO4bCAzHZzSkPrp45H3IF4KqMAd9cnUAfgEh+2gBmxIGvcPAhIwfl1LAv7xatiO3KbwACGu81f4P7KTar64crDOuWxqxKdK+b2zoMd0JaZ9yAvyExTxf53y7xXRw0fnuvcADlN9VJ+abITlXiZxnrnmF2yPlcJyoDmITT0feQbTv1on5/RXQr2A2+Xe/+3ht5W9YitKaMbUm3jmSp2mkCeucpm7c1/zZ/P/s92BP3CP1mtVrqzQ8TXI7su+ICFSwN+oaRsee/8rXmkRO/kfcYfw+vCzXN+/BM/XK2dXSDSload4BnISlWK8rX4R2w0rxqRfCTFuVDcjD0c+M3euvyM46OAYYwOFBVFfYHcFu7mtI4SDrzGJF/oKYQOMGGGv74tySzJKrKVJz45gQXPdkHMX7Uc2sVS1PJc2M2dkLPx7IZGOpAMFq/9fDLGZC7qIpCrqtdW8PxHd60Quy7/qbSjVbgQ6cGlgUdlfpkpeiGjWzj0KRAiiJ+wnHyVfLyvimtEgJrEdL718zSaKMtznlWhvIl/m9BpPZpdjE/eVsXltewexzM/amdrAeHAgEjE47vDKImTivrAV7ivzI7hXH9+xkkmrQkrgEXqjTnTPCeKlD8dwmGm1gLM5OjoZuhLTi/KAtQPcPL/nR5Nwc+7jin5As4buwBI91tbWudGsIeTmrhz1F+QhZW4R3uWqZcLHNTNyxzJASSjpqcPahmWTrwzgtUDXYDqXAY7GXqFeRFIyrpJfszc2rIQL6McvUN7W+2mV7MBXdZl+FTpsthv2n/a1uEd/+e+TO0geUD+BvIQTyUKDi/Ojdr5TQrkXyPYxdxBfuFfCx/+FLrB/W7Y59h/5lq2G8f1VPEhwH5vbyGlmdzJ6LpL/SOqhrZK/LgXzufJN7AdcFz9g+abceY0/lFPIlKa1seYQBz2PFMvLpdgrtdiCjTeqcq+NgaI5dogH+ji/Si14rwxFGYe5X9GEzmCPrcMaCX/nth6akk4QC/2tAzr6ZhYLeFuqRm0dyvj+WoAZh06P1Dw475wDjXymYpzHTDJcO2f43sAgadFdXzGsWFYuhNX0wPfiUsaHyRq5jHQHJUvAhT/2qbu1uDDIoMqPfr77rDxc9swb03cdjzqPySmQeulQxW8kmmrnDCpuvPmTAg3iwn/jDX2vOrjWzCbOy+tCpQTXMV6e8iZg69Aa2I9eGJfBbCNXdH7LTpowV5SfiFS975qn7f2RF0ByW9fp+r6lupdMMA7eu81AYpfXEOzkUuimbTRkRJpaaFj6Rhm8v9blsQ69sg7yqD2xkpZoP+M3BAjhC0L/kIj59cr7yGHrH95xl2NE1t407g5N2wzn6Fmu1/p/Xn9vLCD+k7Nkt2V4almKBHjSLcZ282cJXgmZeCwv+EaNU0cegHuR+aVQjM9dneP0Km8kti+97rlTx2UzknAkdyK27OWgjl/gG7Ab9ZuaP9BHiZRZTL/SphGqqlOKn+JXBP8JKO9ohWLLCX0HwbIHYOaHJvouZUXQHDIA7/1GRdGBBfP6a7FK5O5joQaHr4eiwZuTZT+TfbB4anOD+rk5hON5c0UWJqxRyQ+lvygHSXtVv7mqc82wfctxNAin89cObpUnnkm90dSBXSXljmWeMamrbgkEJuO/tftlFGWewlXcnq0SfnPL4MVlwQgcSi1LlKT/+1/MDmoay2whwNLJxzfCfUbsTxXmp73bLtCZZhosSFp99JoulFq0go2Fs66+ZLyEoT4fXogY78rv6JAHEX1xTO7/aPlBOuybsuNxENETqxShhSuHl4BC71vHuYctC9mLKtnkrFarQnP881WTnfdFcv+nwtF9NQI/caDZq4Jmkp1FP+VqwM5AvXVcYF7ZGN8BDJCANm0qOu5TXhQ6yMZSspzPNGlnp5zkCn7KcuX896VK2bmwPvHa5yzTJg4poyxysXAQf7++heqhLAVsTbeD+XiseoPgRxQU65LQpXqec3apEo02H37gxWhukk7LBvBR5PwLJur3Aa0sG+0wk+0B4y0FnwF1RHrlNkFbX9sOLSVzU65b8USC4861y51vnQQk87G3hGCMFD89j+qW9RV8nJRM+5X/Lvr05uIMEPJEm2qxhl2Kh18VDtwWpmuXxtu/MUP6EPejckuLIYVdTcGhHNVBE4eIvYWlfp28Qa3CfphBWfbpLHO1yShhC9lbVMKq+dXM4PhV0lbAsWvda8XJTQXOcY11f6+xtcRxLRE57rNzNHh+OUe98ygV/IaKmwOTE+Q7Qaz276EJt2473zivsOh2PpBXfJNH8bTGeMCRM1YeVYfKFJhjWeR4B0ooUd8mBj4VbRrdeO5Hdmo8OPcz6IZ+1fb/Z3hV7cMbjtlzQYXKAZM0G1naoJ+O3h9C15GQPQNiealcJb1W26Cfc9LutjJuAwbTjYA5desGUk8NSQCJryJTfSyCs4cTldX1JaDLAqO+asa6ppsQ1siUxpPJV4g5TFb2NVVXYtaEwqzGfYafK7pSIgGzX76tUGAdNWdl3zlJvVcmkwU1w/tg4jxoWXinnh3SdPZv3xdjPcYp7xR+YJwe0Ziu3Qp+qbRboclim7k7fX6dD8y+7ObnaivCEzi0DGKva9FV48n1QJzXRq8kbw/xQ7xhwY5lRBbtpy8D/ftU3B7M4Zdb827tZhdivh1THVeITEtsaLpUtpTQrmlueeetCBOO+hPzkMcEWvBa7n331SYDD03qaMTQ4Ro7ln+0n2X4AAD/1LFPfBf+LRXWm8S/qgNVrl+OlTPG0AAgPkB0YCLjp3DsvlLG/Jt4sWJBy+ng3IOVz6MZ8eTeWNLC3hvuGMgHkjiGy17B04YGAdCbCz/ejM4nCo6dKzG+VtUm0di2dbx6Q1M65h3MlabdzHTX5u1CDB+XhcryBTYCZl/f6+2hTParQ9vnuS6qEO0LEYr2/u4N31QB9zcfSffzID5hz93YE3JNbCMdg3upDwD6WlfNjGcdpsY/sKL7aLqhCRz4031ahqnNvIzdpiBT++t0kJ38UjTRZGX/QzGCqFfOAgMsEQZwT+Kmoz5bSlLIdMUwLG7E9kIqWplyT2qF8KTtU32MN1wNvt3yXVgDWKEXVoSZO6fMvk4M8GE8l1WFqaffOEPJPPON3ZMfwVxK46ZGO3y4ajdBcj3THrjwhzUqxoLrsq2nE/Lfa9R7f+xEs3njkrzZFgSA0kfETW+pgI+ljmDTQ0UjU9mYXU26Z7R9YCFFPv2zP7LMvNUqi8R8PUu1wSHWmiTAcgc47mBgXWosSnSmNNgKZ2phPhtyCtSgXycmtkiVMzZ9iNHByFWSIiWPjrODJDC9fCRYPW2jOmrcYcPWZSN++awy2TfHLflWMJwIa//GrxT+VnZj1z6GwsHTLto/zkuYES/kLFq91fiaXVVKDXl3wTAAzrMYkY9nnuj1tnnGrfe199ZEo63jK1mvLESPZxyUo6NLr6C8y/wsOQBckKIa4LFsGM0PrS/4ASffLQXgGQYznWC2JknRP1YkSWbrqO7qaGnVR/eMQkvobPlyc+qQnCQd+e8oEUxCIrXVUJ6hZV0w7VvNAJ75dTq7mhIvIwtem6gfExR/400EwCXm7kA2Ur/Gk+grcZnVlFnyJ8U7z5Jgogq7eaNUBzNoU+3nnnaovj6aiSsA1bZh8E+0FZmlkNF2ndlF6HRNZAbm5VVdbmYjPzgoIfq0X8dcv5HM3kJMfNXwEglKhZb9/oSqrLlam6M3PdQ1B/QcKr5/wVEKBkyuTX0jcnJ0711Sh8JRCEmnRTVp78+SVLSw1mDDuTsFXHoV9Kdw4UdKuSGcr2zQXm3v6xywDkwUl7Vcn5ZvZet99acPfcJ6EhoOI0BD3fXkL3j3WbgT3Stg9kwsGBIjVbRtVo237f/ZOjdVkJ7VLpBnZbMWHqj1e5v+hknzFZoUF0bzT+VxtZt0fY4iGVWcFbPD4fZvazGWI8un4w3ZTiLvKVkP/mzNAKJJHd1k+Q2kJTq/TxjU6/q6C3L2r3Av1Rh8/iwE3rx2hvlbd1S+Mcer+8XznBodfi/5XB+O8WdlRdivOCejXHVeDp+4n1YFo16mXdGiRXV5lT1smPL9ompGlizCjBMuTF1VI4gKktdMRcmxcG2ErDCwXJh9XTkh7CB65S4b5jmHhIf7vCH0Br436pBq5Afze1qovWPYCR7Qpa33bqWhk+bx+QC+7FZlwyK4O9Z2IF+/c+JoQT5YWmow8KbS9+DendsPmevR+IOsoSloyB3Kwb3/TmA9JcfxWPtP+wyX5FSFd6qpHO4J9w/51bLqr06/418gvtZ/qqIxMvdr0T2nR6CFZqbB7xKjQd0ajETBtRaapFKAndcOrF4PPmd2LGSON+wxUX/xcJfO9Uy05fdI0g5113DQcSGytceJx0dSUdA13lSeoKO+Y7k5EGrmiabHM3aaCrXI2V/ptE2J8rRLLbp3HkRYMUcq1uY9rJ63JsodPJYJ6uXMUdd2bLZ5jXk5mQbHP0fCI7hBChjg/RmJYKxhMDBkbFfwi3uh3RGt0If4wkFVLQ4KyW+uWShqtFsZ60cW5b4Fi272TqfdV3uqLDtbO4O1VzYqFVc1atZmbyFxaDM7eMKv22yc7ezWqoP/7+2pLdnb4uWGTFgI2N17CBxO0k6TP8tBEJdfwHOYGvG5mmii3FewB7Qbpq2tiYZv0E45GjtpcprWoxKFyp78V5JCszZj5d77koASbF2KJoHca0AHQbFOPYr+UInVzc+suPe+MrjzGZoW/yhuV8BpiWtFKpXA0oTRHnyaQa4w1AheVDrtritmHZgtlOMrhSpAHZI+1whwUjGL9AVm6jFWU9XzRyYsFn8YgQ5VhcgzWyWJgzo3y1bEzXboJaWubshPz1ve/Ol02LZ5X9jFPF3QR+io69/R7Upb9laXMyIA8B2olT+YIfbCqaUeJwRZVfdlzZKQqZz8hM5pzTudey3FR9OOeR5Tf60W77u0IlrPkUB4dIjII7meb5lHf6eKyJnqq5tzNB4FO3siDm4rZ3UAftBAOD56wZd1gVSkg6sBwwCjUkGjeJoh/mFfEDViVvoIU3B2izyuNLUlvxTYy0eR5t3Jtrhln4vLuFPinSfY5F177QdhmwhyvuSJDqbOSLzs5D1ngKFmZzRGY+BnSO7sK/OGuGB1Gzy2JupUELktWAWw+kfvB+xqzFGblz3tWKiZ+PYjsMoHk2DRQ2ONkI+yVRFPUcWabCv5KEKDR+WeiBkcFUmpzJi85e7NnM8yTY3VNhmnrK8u1YAUtjBfIspCWrtqG4qHEBTyJlIMVzSHA1l2sU0d4v5H2Bsg5rgN6RiIZburjWyhVTT5NZXVISZmNJen+gpl9Lp7cn6bMBfztoCS5BIQY5jU1/7NbfxiAEarqg1/rrmVsh1oUcJenhrqY56SLHcEJlxr98efiSq18r+9jgEqMdHlS+uhZAyBoRRmGxjCHx39F0kBfR1mWctLI6moXg4uNeDN59m8aXpf8MrnxDYv437UxF+WI5V479yiLaTWADLwxuAbjBCvy0wm5syzrfdVSIxyHWbur7Cd1wI38hxn8+on76T4QNGt0wrBiQT6viNH7fKBJbRWe/cOlCnHzur1kNWPsWvKL+c8KOxEynheichJPux32KIU1kA6ho1IDh5aYRHcCU8y7FGwdFWiDlV2tGhUDpLrfMGN5vJvEjGwZe0rsFcurqWsA8i9DaELt4X9w2UZgGjZVbAhyFwNxWX0kOVV0N33NWcUTjBUn+6PEaLhTgGJcz69pdBu7I9s37jV8J2lJth7+nrPuLbnFHi+GGYuK6QEq83rrCtwQ27gY89gtX9EGEJxvL/Spb0Rx+oXPN1rKjJWXocwE/15iXxt95znQ/fpPTCiaFOhqHrRSN3SEOHdqDSeR06CXoYPy0lx+QTV3xd3UBf9MNSWULoMTWMGoghBMcaPLvsE/QI3H9jsGezBOajjkoECFqqEkx9cijBLR8fqcbt3+kkC5SRkIpNvOJXWYXMz5+WuncELf+n79FsaNnIEbJA2+wL5o+nM5e2TUsKlj5YQrFLIYs0xdCeHSoM6cVnPzsgk/Nk1ZVvFR7AeQANAVRzzsPiFRTbmrc+1HSrGIRfvhB8FsZwyuZYP3e7MjKcAXCv6IeWx4mMI1SPFN2nbjm3qHnbmyHz8x4krDfN4pkVQIgvkIEjylT+SLQEP/ifUwVqadl0DzbNDJXVYeWO2kQhgF7hZlw7nVLVJtxh0yuB25GKQCrOloL+P7L4m+/IoUCyzNGQxSff1eTnM6wpfEj54X2RyJT3ou2YYyQmfnOc3zMBnYgZOE1XlTPhBUhBLmm3z3pY791UD56fqoVj8uS8fUjA2J2pLaFdnrOOQZk5ahooDmAQUzcwaAoYS7HouYS4D6zzyHudFBUgD1ZYWJfSdNrHHKi0CzOfYZrTjlIxN2jCe2dvvSaUO6nR2/HBKh6HOuGKpWR+joe9MNpsPeSNem5UrEZyqP54JQzvYMewIt9lE1Hm+Ukoi27Avles5EOXxmVGcP1UsrJ7IRQOD1BXOFBMD4bGsqd/OKWLEGXSPSBjiH4bRiGFZRxYDGlUzAcuq0JuamflgrhxObeubczdO64tegRuRM23ALVapy8sZah93QRqSYhfIDywyBax5C5sGFyhwo/aYJIqvo+e9OFtX7Ov3bBm+uvGg/IkyGVmQ6bFs8AVAtdckLGYbBBXIJWyi1ANLGx787lvvYUdH/YRt7ZUaeMhe647w5JmVevKutLpMSxjJb0cxeAyT1FjXUKwlgSg51VaSb6MoT5JngX7PESDy/vfXf5wr6VDUxhAkZyfPK0rsm55YV38/sM5lfqvkk55406CuqC4WcSM2UuPiXdx/l4x3HyRPvbTvHH0WWZlKuVtaAGNHc1iXQCya+y/LhzrLkQPvwBM7b3MF7/8AgoaPD/MxUW+YL/tG0smMkOsFNL2JzcSHXFJzBfuoklO5C8XzVRwStZPKwP0mqZK5OG9xNUEXj/OSn5SEJ856RFATQeWbOub3h9bzZhKekLFn4unpteRfjcjLH9LTc0OearlSIqHVdLklFAZsSqofP3Ec9BV873jncKe/WUmQPKHyjwKYJe7frUNSMlun7KXu7KFhl4h0Ej7qohB7Hk4MuPH/s0dOdowLRUCZwI+q0s1mab8v/jL5P1Ds6y1X8PaCNKvDcW53u/3BhaSMdxc694XNBaSv0yuMyL9RoKPzIlFytJ0NLriA8U3hRZja6eyx/LHWCiCagQqxkybEs1rUj3z4NPnz7lj8dadW/VOxv09lOJpDXd+36FhTJnj8SNexBBvZrbt8CASWr8WTmTzOoNambxp9Peyyf4Jsju+Hngqobj74XTmlBSb7bJj9vUanDQbB7wl2u8n5Pd1oV2Seh4qypDJAlcVe/D+obeFt6cgTYLapHdc7UfQDlw1EbcVtwabZO9uHySgGeG0dYwb7uL6aYlfsvPCiXF7ZdYvbkjynk95VJx+aZzluWUitg5752+1jBCwYcjpTHOAySYWfJ2KoCxa1SiT3Y2Hyq30xGZLJgDk9gFVdvBSw+uSB1J4yHeCwURfwvPR9jWsiXcqGKO/rCOhteW0XYGzqrB2K4VuqXd/QGqrybcvc80171x2Hr1X5xh9lLv0q7VDN6kpZU++bPYRO9yUqnvb4bRB9BVcKZH9jUWJu/5ua8Ahyst2aeXwpdxheNJ7UaKL+lk1WwfIORScJNeLIzv77WJ8W63iC0Np0Tl2uBeQOe3+0PGIdOaZiu6Vr1vmMtmRnRkIIt9kTSAUepr1rS/nwR4Fcj1WgnWjqG7DuQOiQCerT44nkmu/NPiDMmdpx8QvnmTn3KUdTBu+YAyB/NIvP1QVkDL5rJHZIOF/340uEWmo8kCyqfjIq8oDwCfWLD9fGLp0J+h77Xp0CZyXzAMJ7SJncYQfWrcj2cKVD2nV+hDYRrsfDa9A3q8PY75ccT4ojQevr+YmKxGj3g2RA1wNHkrRwYgk+S84WftxT0nyFNsMJtSaqdqiG85zwpCQUmenKDpPZJ99pCHgmlNBI0LbLzItiuNhWjgxFG72R7YD37O9tUvqBeH1gavEdsknfC3FqkAxY2/ldsU7pkuIqF7jm2VII7KcK229uhGIt16pP2hp1oMhk6hnyNJ6gYvIMCIAQk44OnAxCHeTQ19+2kJrzTrWHk77DBOFKnILawhy9V9zA+ktleRMXlHIKijb4bASr05nuFHfiuaCo5MAKAInrlenXmKjlp+Hq7FfqBcwwzFQJ4+QrVZesiwtx9XgWhJNlOucGxkBpJotmt3P5DGNNayTL0d+tGmtY42Mi8k6Sif7bs6ud43oRZLxvm6PTWhAnyXY6fPChaTmYz6kyaKPs1BhlUn1vkvusv04Ja/01N5THjFm5r7gtqenX3us7K9depz7uMZ6vLvZftufGW7Csa34I5I0gIwkvkJsRQ2NgHOXtBlXPVK3ITgp7cFZXHqseirPPD0ImnKagDJxBTyMyRTXDQB6nvq/LnPtsHVFFXTZ/Q+PsWeIqT+U5GlmsqGzjONYkrd8pPvCa5leUH3Tp6GZKESeP3dDQ/TYLeJ2EbSRleZYsAzOmHUoXbB+qkRL9/nPt4aWJegl8W7W1j7XBwNrV2zpYic0UiFhlZN9wCPxM3SWxQ+5ce9djB+SR3wCbiZqCRTit1bm4jGkTpS/WrUTnOrZhs4BWu3QDQP5ewrKudFv1g7XUpzHooEDC3ZMMA8PZRlKmKa1+qdFzI92ob2tzQq5cBN2bLCNeDjZxdAAaPVkuVyCcxEQRIUqq72duulXS2f+iNHaxoiG4ZOXsh+EFN/FBUjkp4MPfNg3Pxv6g2v6NVHLqg+nR38oaIVITvdfFKcimemfmRnV0rim4IAgK6YMyulRGInWMU0CfZcescA2MQGr/V7SiaEN/KcTg8J5v5FBPPlDwTa5DcDrftzlmr02WISPxp94fXMYF5heeHlLLODnLXtX6PlCNnhZ2+geElbi/MLuXt+wZsVIbMX6D9YTXFJ0mJfXT4oItiq+cM00xqHCZ/EHOcKs6anyb34BYWFAc/uacad1uvuxpObY8lfJ58Z0v7fHjZNUCkpbFc4yYz2KI86KQAlcE1EiibqgRNyTrbmwtHvihEO6xtBzgpYaMDCWDJYoVn9WniJcJPFC6Ef6psD8/RZgwhupUVEVg4Wo49gN4nG5POVA1HfYp5eLfv0jgBEnC094LUyxQAB16KnhZpLxQX1BFTQBE6MxbrKj2jVvocuPunSbdPyiiy+3upzKv/gB5BKC1RZ6zN4V/bg+JU57/1HakJM2cKM3Mp3QM9exvaa/w8eFeQgdIFDfF1PyuLmi/hkvGVNgypyldYvFNeYhTnyGdJC1cErqHOusA8Ch7YMKlfObXUN/j2pMljVXOdmQm2/vKzwsZD97HuUP4M230vdBhShjG2vcopsqipoQPcWEQR1/dnRNqH4N4b7wU2jnLYnG+BP6wM3fw3b5Z1V0h+1TvxxUhO/cAXmpu/xsuyYtaXhWcx+NEZcyZ63g8BrOwibZsfKgBsY2O3lGsp4MkP7ZFFMDxW9+kA/xRFjx5sJfK7bEHEjuhzalAGcKJHPUMHsINawPTS1YBGpu7jlxWltvNJlbn45FpXDNwQVMRWRlqigdjOVN1672FMRLv/NRKfqgs8UOVzW8qvzXsDSyejhRxbmIZ9SNdgglo0jvTHQcgZmeEzaRclYBVkuqzUIfdqXM72YdBA7RxYHUX+tr09CW/NIgt2767vHHVI6iWyF14XKEpqduZxL5dWlutQfMj4FacWfiFu0YeRJkBjwCgG/+OVc2mSCJcnog5KuVZSu38yEtD8S9GJbYKdhhgaYyNTws3n9PPn46igfYJ85zbE8v6nPeBeJfWnB5i8gGd7HOuHcHG5xSUd7CTFl982h0V7ohl34lPZOZ0mUNb97qPnL3XphKDT+1aCXW32ytzCxvVu6u68n+0F6sK/2Z6otTG102YqXsw78XfwyHY2tfS316ar+RH6O1F8S17N/BrYHux9dGt0h1mA1UE0s6zeM5YwTITosC6OvmoIrozImakqTF0qqAeZHA65zMdEUd1/HC2cCSw/X1y7CPtD6B9iTmdSpqW09157uxpUweEjk2OnFpogDRvZhbH5NvAN9q8AU5XRoY8xBrCd/8Lkixt6+QJlDbzf3xm97xbs/DTjO414qw4xVpM6IYyKxS6vcvfnQ1i+6OYHmUucxLzMaawjRWzILcq2JUznicm7/qUFcZlXphLlqrTmU7UbPXrie34pFabCQxVfOd5O/+n5imrs8cxl8o7hpM5VpkwJYaOtHc1ExBexGNvxu6W/aeEVcoCeSOC+AURHbaOtIAFiD/uJNYPS+aWAKHdeoKLZi3Mc2W7XTe+IWoEl3fm2byp+e3QLfq65YJvWBO4smL7a5ZJBJfPcw568vnu/ZHHJqufwesL1g7ukeV4S1M3lR4/3cV/lcCGW2NZauaqNwsDiWh6QSfOJhWlUSMeaVRjs7Pvn6rpFXv/OmCT2IXqFFDrjt+hjFfc4bgylVJOPWhK8jbZ/sP17VgqB+mqzCyMdRPa131Ljcfk7vIpVd1FLJZ38ziedztd8E7wqKlyBu+wkXUhLuaKjEAHN/aARQgAec7nICDFyMkp2xOHYS1VlMd18rfNpuYxa4/AVOn/0rEXmfRQVD1+uobNr+9cTi3uMwuTzFPgfqHjXNIy90dXv4MpqmNyRbNA4wtFuWsz6Zu+cCOJo29ROLZRYXQzNQCcKkepC2QLXZcNy1UXK5qoil+yrLWzkJ68C13tycieXO4vLLVdOr4MZFhmGxmnxkWP07ez2cXMYkLZWuCZLkWpQu7Vr2Uw8XF29JC/M7hlor6BJdUf8pZRRqqGk2JQllBOCdGbinCTeNiN38qjzzhQ1Xnan4vYeqF2CQOj63vcrG8BR0S04KmP/wobBBPDiJiIdwCziSc/lc21J7H3VC1T7ozQ4tTYYeRc1c+cn2ig2GQShaJg6XYavgMVSh9CnwF1iLdmeX+HiK5s13jcjJW2+UAvt2A+ZZ8PMN92ZZkUJHlopMHcqwlwBiTdg46k+3cbJN3YqDkJNQE/Ep/woFPWQO0Ycr7Df/4oZcO/iDITGCJ98eSgDzj4du1XuIeuokp3onnZxar3Um7HQ7wvLSvtKD+YTHNkkSYJlNnk+ulDDVkjWJNWZmRYNweOUxfHg+HMJzBTg5wKHleS2UXQLvun5a9T8nnEmDNcHtU2MUcubTwihl2B/OBOAaHbs++k9HHj2/jodOOpsOx2S9V/rGVc5NmcGMqt+NLmak9i2SYi3WMwtzQ6XBU8sig2en5PbNMj20hVG87Z23iutRGvia+1Ta2ZRlSeijclOMgQETN03hb3dcCDc5e3XWwJqb9WbkDmmysKVmgyslY4WzBZ4Ggd2ew9jp5krN015XreqT02j/MvmXPY6T0PjNKsulZTd08kUKU+SHC8Y4YI9UNkYX9phJahe0kt2h5YLe/aU4pPET/o6qYOZydafHfBcWNESE91v4Td696F56HXE2dZfTPEWoYWGUdtCLYundonvVtTdT6RhVYzosXYhJSjJSGaoIOT5Cfbd/PS9QXgy0cKtbEaBD6CJOl5NoCiRM7Og/POoFXeyreskRZgFXXRQUrTe4FHtxl1Ly6KhWrOL82xkri3vpxWrETgA2/x831Z813IofJZOZokg/X0Td1XH5ssrmj8+9tt/LLS8GZFoB6jEf+BlcAdfEbnxn047HzTT/ZlkI/H5Vz7P0qHcFUo/UDDNdyF8p73/vTpET3UxWcqXAzFv+9LCqX7de6juYzXv6SV6bR3b8+hv4fkVyva/9qqrq2MCs9MJdWREAPHLl/hzHMxYy0YLAoc192xMSc+gbsJvMrqZ63Yus21DLS/yGRR5onc0Q0SC/OvBsSO/MpO0O3J8Wg401E4HOsQKzrTKPoFZNxH78WpxeQbCKwcV/q81G2PszexNmzeljGfGPYqu9o3aV9UocAH5jl/AyYnByyTyX3Sg6jHtjrFdR31xXfpL+NlUZCt15pJh+oLRF10WhCYS/y5fE+GN50xam55+aQx18dKn56Yvv0Xu64VWT/0NgVKcC8+CnG3e0o0MJu2+w2NpIdcfK1ss7Nj+iFdvRo56Djru66eCtJzDqsUL8snRPOu8yxDcAqQALo3h3jlgiVq2amkcIJt9ZtvdTg5FgPxwEyWefSkURvM35xLzsyTkkp7SiNPIQxII22o9txxtqI6BYxUL3/A4ocLCSP7AtI8KIFdNIT5gsAR4uDgQydhVHfJ5DQB2p/uT694vnvtNH+KJEq2ta/lgSYMtcneWac4QaHkhnq7JWt+bbO9Bzj4nMrNEwc082yPcsqEB0v1fK59xCfZQbXu/y8NQMHNKYPfTLdHGTuLaeq5Ue+uJqhd4kl7hro+8ucASAlFl7ZKdVREiHhkARdcul/R67snWz7ZvC2UPmIAVNN+eExrYHzyXR23JBhtGpV94v2OsbMHvfhDr2SwwID6gtttLk2ZoBgjW2hSP6eQvWKTSHzzS31gkI8P3B5WZTMrgTMw7EuVD2KhaeziXOagn6UrL+ST3HDeqaiC6CNqIW3LszcU6VZhizZsFmPcHQmHamHUGYzcUx36XJDYB5Se9nmEmgaTTuTqMda7dIFMBayJRIx7pPgE8L5gidn1rEJaRRD5OOJoWZBkWl3GaZNmtFXU2JT+60ftf9m13oXwp7rH4ekbiR9NRDD7U8tjlH79QsJIpN8k27WhUD5zAmTHMJDrGZbYCT7sWkk+nfqC5YV6meP9gEqtXDTaQJ+WRyBvPm9soBs2mM/CFp0oYDCkcZZbkoiqjpqPbZFNQHrYvRpjs2/T+JFMLwctPWzvB7qvpomPuAlc4giRl/ZaE4ut7k76Gm8J7uUm+q5a15uGwzvWgzwET5GLTFDFLkVjjc/gwqziVqWniqxD7NNNFHbKzAuCM/zOrW+xt8CAD2UhFVhPbSEzJys/lnXhJc1tZVSjxNLun2uZKbjSHoW1t8Gm/sNE958p5HJJ56+wINgij6cBGO5MZJHiPqZywgZid3bmbYgEcA+FhAUn2UbiFec6VkYjF8+dthf0h08l26KNMl2+aG91bPf2FVAsfuhwhyxtwsh266n7E1eUND8hwJoemBdMsda8Zfsq38/FDixPMczT5sMFCFkX/3TLP9XITChUm1XyXOSh+JeSzul4dNACtU+6du0zsUSi1QrbaI+GoOLywDiHy+/BpPDZCUl2jdY4nw6NJsBdYAUxhkKnWpn5Vtn6bfmBUJTITOmQob3zCIplQOXmfEyinLmmTindbrFTqPZVwAhkW9SKBfp1nisIOMpgLQHGB0e+IarIwFASvByaB/9ki+aVekOaPevQuD9VicOIhEQWG/ws5i9yf3VOfsbysHK59JibBOgD/kIG1B8B1kCPxDM50clvuDQxbePAVu0cQQWApIpzCPFxHPyMFv3ZO21NO5lCMK3avYewCBXFlxhVGwjMnMwFafln8GlVx9ojs3Ku3bK+ahS+0N0/vRfn3NBT/vaf2oPDWl1/K54xto4S0/CAW+eFRjOhhlCTHByZ7LpT515yVIlygZMYJVIHwPw8sZWWd5zRxJ0X1Ht7J58tDFOWRZjW+El1lurXe66MVzVR6m6Ej+F86rlMRPsZm3CQejmYw3MpImlsqn25l1ysO02LGFoYZPMz+Ym6p+ADLMz33isZA3zYVSLqQ/CX9mv8FLSWEERrMF2JDqFUbsKbg5yub8LSa8qvopja49FFhERYgydKNdhVweyvZ1wCsMXxpHS1mrSLGNw4Y7MSpkaFQ9vpcPSvFFndbDF6uAX0zF5jmSyYs3yqAlu5fn+55z+yCa4LF1Dxmc3/zJwDHWVfqcuHzRfylEIzGyYKPASuu4eEnTDVmDsJmg7hKR5qfjcou2VWFLTKrC0zP+aKFRHuunOzo4JRKAd2pW504QBpkSHpopkSrH9qez8C9ujWPzG37FmvDRcmyxadGwJJE2aqMFkOzZCy+e15ukPpOCx2GQmJG10ZFPUqSayVTovqUdhu/Pp435YK+fq8ODRuVua57SsfMwKL29j0nliJlCEl4HgeHMFgk4hGdKa+5h5Yind/4vqTeKYkDcfG4UT8YLdNCWAyMHwm1mY7uIB5MBO4/6gr4aIm7woJm1F3y8zgrFyXFovqRoc+AQG/3++OvhQTbP7fi7RXF8aPkIX032xPZ11xaTKxxeeuJA7blbuZxUfqd9tZX8XUJqypiMOdSZIJTOH2LhG3r242aJRUF6oohk3f1Al97VVSTYHA9dVtEFRJaLMG5Gy3yf2f6IM74S7J31T2dVyoD329jVjuKqirxTKeupbIXzk4JvVMOibwq+Kl1wYZG6rdckK7u4jaVU7NVZNcPL8z7r4yIG4Pre2d0EzedJRYs6CQJ/RlHTxpMPaFTYIJddX5cHkNtnS8TX6zmU8Iku9u4pNc6WN48yRwZt9ZRfj4hW95Ft/v3XWeaLggiSs1jWOuV4w/DBL1Y3AfZnZ6dienTQMRg7k6ELtjahVXgM6r0HLgWew2r3wguxaGtf7W2XTaeYyvhBToqJ8L9mBe7gNF2WrXAeGn+5paJwdtoeIER6lUzVayaff/t4RcmE2Ajk+axY++otZM6cVJzsEarjdjC1eL41P92h8bieTg+/ZQ8TC1mp0bx09US1abzhLLe4vbU1t1OH19SX/obLFwYyZS6qyan401g/7n/wFHd06I"


# ---- casella da Claude: cartella app su Dropbox (Apps/<nome app>/inbox) ---------------------
# Claude mette i file .json in inbox/; Quadro li legge, crea il documento su Fatture in Cloud,
# manda la notifica e sposta il file in fatti/ (se c'è un errore in errori/).
DBX_TOKEN = {"v": "", "exp": 0.0}


def inbox_ready(conf):
    return bool(conf.get("dbx_refresh") and conf.get("dbx_key") and conf.get("dbx_secret") and conf.get("token") and conf.get("company_id"))


def dbx_oauth(params):
    from urllib.parse import urlencode
    req = urllib.request.Request("https://api.dropboxapi.com/oauth2/token", data=urlencode(params).encode(), method="POST",
                                 headers={"Content-Type": "application/x-www-form-urlencoded", "User-Agent": "Quadro"})
    try:
        with urllib.request.urlopen(req, timeout=30, context=ssl_context()) as r:
            return json.loads(r.read())
    except urllib.error.HTTPError as e:
        try:
            j = json.loads(e.read())
            raise RuntimeError(j.get("error_description") or j.get("error") or f"errore {e.code}")
        except ValueError:
            raise RuntimeError(f"errore {e.code}")


def dbx_link(code):
    conf = load_conf()
    if not code or not conf.get("dbx_key"):
        raise RuntimeError("manca il codice")
    j = dbx_oauth({"code": code, "grant_type": "authorization_code", "client_id": conf["dbx_key"], "client_secret": conf["dbx_secret"]})
    if not j.get("refresh_token"):
        raise RuntimeError("Dropbox non ha dato l'accesso permanente")
    conf_set(dbx_refresh=j["refresh_token"])
    DBX_TOKEN["v"], DBX_TOKEN["exp"] = j.get("access_token", ""), time.time() + int(j.get("expires_in") or 0) - 120


def dbx_token(conf):
    if DBX_TOKEN["v"] and time.time() < DBX_TOKEN["exp"]:
        return DBX_TOKEN["v"]
    j = dbx_oauth({"grant_type": "refresh_token", "refresh_token": conf["dbx_refresh"], "client_id": conf["dbx_key"], "client_secret": conf["dbx_secret"]})
    DBX_TOKEN["v"], DBX_TOKEN["exp"] = j["access_token"], time.time() + int(j.get("expires_in") or 3600) - 120
    return DBX_TOKEN["v"]


def dbx_call(conf, endpoint, args, download=False):
    host = "content" if download else "api"
    hdr = {"Authorization": "Bearer " + dbx_token(conf), "User-Agent": "Quadro"}
    if download:
        hdr["Dropbox-API-Arg"] = json.dumps(args, ensure_ascii=True)
        hdr["Content-Type"] = "application/octet-stream"
        body = None
    else:
        hdr["Content-Type"] = "application/json"
        body = json.dumps(args).encode()
    req = urllib.request.Request(f"https://{host}.dropboxapi.com/2/{endpoint}", data=body if body is not None else b"", method="POST", headers=hdr)
    try:
        with urllib.request.urlopen(req, timeout=60, context=ssl_context()) as r:
            raw = r.read()
    except urllib.error.HTTPError as e:
        txt = e.read().decode("utf-8", "replace")[:300]
        if e.code == 401:
            DBX_TOKEN["v"] = ""
        ex = RuntimeError(f"{endpoint} {e.code}: {txt}")
        ex.code, ex.body = e.code, txt
        raise ex
    return raw if download else (json.loads(raw) if raw else {})


def fic_send(conf, method, path, data):
    req = urllib.request.Request(FIC_BASE + path, data=json.dumps({"data": data}).encode(), method=method)
    req.add_header("Authorization", "Bearer " + conf["token"])
    req.add_header("Accept", "application/json")
    req.add_header("Content-Type", "application/json")
    try:
        with urllib.request.urlopen(req, timeout=60, context=SSL_CTX) as r:
            return json.loads(r.read())
    except urllib.error.HTTPError as e:
        try:
            j = json.loads(e.read())
            err = j.get("error") or {}
            msg = err.get("message") if isinstance(err, dict) else str(err)
            val = err.get("validation_result") if isinstance(err, dict) else None
            if val:
                msg = (msg or "") + " " + " ".join(str(x) for v in val.values() for x in (v if isinstance(v, list) else [v]))
        except Exception:
            msg = ""
        ex = RuntimeError(f"Fatture in Cloud {e.code}: {msg or 'errore'}")
        ex.code = e.code
        raise ex


def money_it(n):
    s = f"{n:,.2f}"
    return "€ " + s.replace(",", "X").replace(".", ",").replace("X", ".")


def inbox_items(d, vat_id):
    out = []
    line = lambda name: {"name": name, "qty": 0, "net_price": 0, "vat": {"id": vat_id}}

    def voci(lst):
        sub = 0.0
        for v in lst or []:
            if not isinstance(v, dict) or not v.get("titolo"):
                continue
            qty, price = float(v.get("qta", 1)), float(v["prezzo"])
            it = {"name": str(v["titolo"])[:500], "qty": qty, "net_price": round(price, 2), "vat": {"id": vat_id}}
            if v.get("descrizione"):
                it["description"] = str(v["descrizione"])
            out.append(it)
            sub += round(qty * price, 2)
        return sub

    for sez in d.get("sezioni") or []:
        sotto = [g for g in (sez.get("sotto") or []) if g.get("voci")]
        if not sez.get("voci") and not sotto:
            continue
        nome = sez.get("nome")
        if nome:
            out.append(line(str(nome).upper()))
        tot = voci(sez.get("voci"))
        count = len(sez.get("voci") or [])
        for g in sotto:
            if g.get("nome"):
                out.append(line(str(g["nome"]).upper()))
            st = voci(g.get("voci"))
            tot += st
            count += len(g["voci"])
            if g.get("nome") and len(g["voci"]) > 1:      # subtotale solo se è un elenco di voci
                out.append(line(f"Totale {g['nome']}: {money_it(st)}"))
        if nome and count > 1:
            out.append(line(f"Totale {nome}: {money_it(tot)}"))
    if not any(i["qty"] for i in out):
        raise ValueError("nel file non ci sono voci")
    return out


def inbox_vat(conf, d):
    cid = conf["company_id"]
    iva = str(d.get("iva", 22)).strip().lower()
    if iva in ("sub", "subappalto"):
        if conf.get("vat_sub"):
            return int(conf["vat_sub"])
        raise ValueError("aliquota subappalto non impostata in Quadro")
    if iva in ("fin", "cliente finale", "finale"):
        if conf.get("vat_fin"):
            return int(conf["vat_fin"])
        raise ValueError("aliquota cliente finale non impostata in Quadro")
    val = float(iva.replace("%", "").replace(",", "."))
    vats = (fic_get(conf, f"/c/{cid}/info/vat_types") or {}).get("data") or []
    same = [v for v in vats if float(v.get("value") or 0) == val]
    pick = next((v for v in same if not v.get("description")), None) or next((v for v in same if v.get("default")), None) or (same[0] if same else None)
    if not pick:
        raise ValueError(f"aliquota IVA {val:g}% non trovata in Fatture in Cloud")
    return pick["id"]


def fic_docs_list(conf, typ, q, n=5, ent_id=None):
    """Elenco documenti emessi, più recenti prima. FiC vuole per_page tra 5 e 100: se una richiesta dà 422 riprova più semplice."""
    cid = conf["company_id"]
    tries = [{"type": typ, "q": q, "sort": "-date", "per_page": max(5, min(int(n), 100)), "fieldset": "detailed"},
             {"type": typ, "q": q, "per_page": 100, "fieldset": "detailed"}]
    if ent_id and "entity.id" in q:
        q2 = " and ".join(x for x in q.split(" and ") if "entity.id" not in x)
        tries.append(dict({"type": typ, "sort": "-date", "per_page": 100, "fieldset": "detailed"}, **({"q": q2} if q2 else {})))
    last = None
    for p in tries:
        try:
            lst = (fic_get(conf, f"/c/{cid}/issued_documents", p) or {}).get("data") or []
        except Exception as e:
            last = e
            if "422" not in str(e) and "400" not in str(e):
                raise
            continue
        if ent_id:
            lst = [d for d in lst if not (d.get("entity") or {}).get("id") or int(d["entity"]["id"]) == int(ent_id)]
        lst.sort(key=lambda d: (str(d.get("date") or ""), int(d.get("id") or 0)), reverse=True)
        return lst[:max(1, int(n))]
    raise last or RuntimeError("Fatture in Cloud: elenco documenti non disponibile")


def fic_last_vat(conf, client_id, invoice_first=False):
    """IVA dell'ultimo documento emesso a quel cliente (fattura, ordine, preventivo, rapportino…), o None.
    invoice_first (v132): per le fatture conta l'ultima fattura/nota di credito, se c'è."""
    cid = conf["company_id"]
    docs = []
    for t in ("invoice", "order", "quote", "work_report", "proforma", "credit_note"):
        try:
            lst = fic_docs_list(conf, t, f"entity.id = {int(client_id)}", 5, ent_id=client_id)
        except Exception:
            continue
        for d in lst:
            ent = d.get("entity") or {}
            if ent.get("id") and int(ent["id"]) != int(client_id):
                continue
            if any((i.get("vat") or {}).get("id") is not None and (i.get("qty") or i.get("net_price")) for i in d.get("items_list") or []):
                docs.append(dict(d, _t=t))
    if not docs:
        return None
    docs.sort(key=lambda d: (str(d.get("date") or ""), int(d.get("id") or 0)), reverse=True)
    if invoice_first:
        docs = [d for d in docs if d.get("_t") in ("invoice", "credit_note")] or docs
    cnt, info = {}, {}
    for i in docs[0].get("items_list") or []:
        v = (i.get("vat") or {}).get("id")
        if v is not None and (i.get("qty") or i.get("net_price")):
            cnt[v] = cnt.get(v, 0) + abs(float(i.get("qty") or 1) * float(i.get("net_price") or 0)) + 0.001
            info[v] = i.get("vat") or {}
    if not cnt:
        return None
    best = int(max(cnt, key=cnt.get))
    return vat_canon(conf, best, info.get(best) or {})


def vat_canon(conf, vid, vat):
    """v133: aliquota 0% fatta a mano (es. "per clienti finali iva 0") → quella ufficiale delle Impostazioni (vat_fin / vat_sub)."""
    fin, sub = int(conf.get("vat_fin") or 0), int(conf.get("vat_sub") or 0)
    if float(vat.get("value") or 0) != 0 or vid in (fin, sub):
        return vid
    t = str(vat.get("description") or "").lower()
    if fin and re.search(r"client[ei] final|a-ter|a ter", t):
        return fin
    if sub and "subappalt" in t:
        return sub
    return vid


def inbox_client(conf, d, create=True):
    cid = conf["company_id"]
    name = str(d.get("cliente") or "").strip()
    if not name:
        raise ValueError("manca il cliente")
    allc = fic_list(conf, f"/c/{cid}/entities/clients", {"fields": "id,name"})
    found = next((c for c in allc if (c.get("name") or "").strip().lower() == name.lower()), None)
    created = False
    if not found and not create:
        # nome dettato a voce: cerco un cliente che contenga tutte le parole (es. "Nerozzi compressori" → "Nerozzi Compressori S.r.l.")
        norm = lambda t: re.sub(r"[^a-z0-9 ]", " ", t.lower())
        words = [w for w in norm(name).split() if len(w) > 1]
        simili = [c for c in allc if words and all(w in norm(c.get("name") or "").split() or w in norm(c.get("name") or "") for w in words)]
        if len(simili) == 1:
            found = simili[0]
        else:
            first = [c for c in allc if words and words[0] in norm(c.get("name") or "")][:5]
            raise ValueError(f"cliente «{name}» non trovato in modo sicuro" +
                             (": simili " + ", ".join(c["name"] for c in (simili or first)[:5]) if (simili or first) else ""))
    if not found:
        luogo = str(d.get("luogo") or "")
        data = {"name": name, "type": "person", "country": "Italia"}
        city = re.split(r"\s+-\s+", luogo)[-1].strip() if luogo else ""
        if city:
            data["address_city"] = city
        found = (fic_send(conf, "POST", f"/c/{cid}/entities/clients", data) or {}).get("data") or {}
        created = True
    full = (fic_get(conf, f"/c/{cid}/entities/clients/{int(found['id'])}") or {}).get("data") or {"id": found["id"], "name": name}
    keep = ("id", "name", "vat_number", "tax_code", "address_street", "address_postal_code", "address_city", "address_province",
            "address_extra", "country", "email", "certified_email", "ei_code", "type")
    return {k: full.get(k) for k in keep if full.get(k) not in (None, "")}, created


CLIENT_FIELDS = {"indirizzo": "address_street", "cap": "address_postal_code", "citta": "address_city",
                 "provincia": "address_province", "email": "email", "pec": "certified_email", "sdi": "ei_code",
                 "telefono": "phone"}


def inbox_client_update(conf, m):
    """Aggiorna i dati anagrafici di un cliente esistente (indirizzo, CAP, città, provincia, mail, PEC, SDI, telefono).
    Codice fiscale e partita IVA NON si cambiano da qui: li scrive Giorgio a mano."""
    ent, _ = inbox_client(conf, m, create=False)
    data = {}
    for k, f in CLIENT_FIELDS.items():
        v = str(m.get(k) or "").strip()
        if not v:
            continue
        if k == "provincia":
            v = v.upper()[:2]
        elif k == "cap" and not re.fullmatch(r"\d{5}", v):
            raise ValueError("CAP non valido: " + v)
        data[f] = v[:200]
    if not data:
        raise ValueError("nessun dato da aggiornare")
    cid = conf["company_id"]
    if "address_street" in data or "address_city" in data:
        data.setdefault("country", "Italia")
    fic_send(conf, "PUT", f"/c/{cid}/entities/clients/{int(ent['id'])}", data)
    return {"cliente": ent.get("name"), "id": ent.get("id"), "aggiornati": sorted(k for k, f in CLIENT_FIELDS.items() if f in data)}


def fic_templates(conf, typ):
    """Modelli grafici (anche personalizzati) disponibili per quel tipo di documento."""
    cid = conf["company_id"]
    out = []
    try:
        info = (fic_get(conf, f"/c/{cid}/issued_documents/info", {"type": typ}) or {}).get("data") or {}
        out = list(info.get("templates_list") or [])
    except Exception:
        pass
    if not out:
        try:
            out = list((fic_get(conf, "/info/templates", {"type": typ}) or {}).get("data") or [])
        except Exception:
            pass
    return out


def inbox_template(conf, typ, d):
    """Modello di stampa di Fatture in Cloud: per gli ordini dalla contabilità usa quello che si chiama «Contabilità»."""
    wants = [d["modello"]] if d.get("modello") else (["PGE Contabilit", "contab"] if typ == "order" else
                                                    ["PGE Preventivi"] if typ in ("quote", "work_report") else [])
    tpls = fic_templates(conf, typ) if wants else []
    for want in wants:
        rx = re.compile(re.escape(str(want)), re.I)
        t = next((t for t in tpls if rx.search(str(t.get("name") or ""))), None)
        if t:
            return t
    return None


def dico_firma_save(data):
    out = {}
    for k in ("timbro", "firma", "unico"):
        v = data.get(k)
        if v and not (isinstance(v, str) and v.startswith("data:image/png;base64,") and len(v) < 2_500_000):
            raise ValueError("immagine non valida")
        if v:
            out[k] = v
    if not out:
        raise ValueError("nessuna immagine")
    with LOCK:
        write_json(os.path.join(CONF_DIR, "dico_firma.json"), out)


DOC_TYPES_ALL = ("invoice", "order", "quote", "work_report", "proforma", "credit_note", "delivery_note")
ITEM_KEEP = ("id", "product_id", "code", "name", "description", "qty", "measure", "net_price", "discount", "apply_withholding_taxes", "not_taxable", "ei_raw")


def fic_find_docs(conf, m, many=1):
    """Documenti emessi: per id, oppure per cliente (nome anche parziale) + tipo + numero/anno. I più recenti prima."""
    cid = conf["company_id"]
    if m.get("id"):
        d = (fic_get(conf, f"/c/{cid}/issued_documents/{int(m['id'])}", {"fieldset": "detailed"}) or {}).get("data")
        return [d] if d else []
    tipi = m.get("documento") or m.get("tipo") or DOC_TYPES_ALL
    tipi = [tipi] if isinstance(tipi, str) else list(tipi)
    if any(t not in DOC_TYPES_ALL for t in tipi):
        raise ValueError("documento deve essere uno di " + ", ".join(DOC_TYPES_ALL))
    q, ent_id = [], None
    if m.get("cliente"):
        ent, _ = inbox_client(conf, {"cliente": m["cliente"]}, create=False)
        ent_id = int(ent["id"])
        q.append(f"entity.id = {ent_id}")
    if m.get("numero") not in (None, ""):
        q.append(f"number = {int(re.sub(r'[^0-9]', '', str(m['numero'])) or 0)}")
    if m.get("anno"):
        y = int(m["anno"])
        q.append(f"date >= '{y}-01-01' and date <= '{y}-12-31'")
    if not q:
        raise ValueError("indica id, oppure cliente e/o numero del documento")
    out = []
    for t in tipi:
        out += fic_docs_list(conf, t, " and ".join(q), many, ent_id=ent_id)
    out.sort(key=lambda d: (str(d.get("date") or ""), int(d.get("id") or 0)), reverse=True)
    return out[:max(1, int(many))]


def doc_summary(d):
    vat = lambda v: {k: v.get(k) for k in ("id", "value", "description", "ei_type") if v.get(k) not in (None, "")}
    return {"id": d.get("id"), "tipo": d.get("type"), "numero": f"{d.get('number', '')}{d.get('numeration') or ''}", "data": d.get("date"),
            "cliente": (d.get("entity") or {}).get("name"), "oggetto": d.get("visible_subject"), "note": d.get("notes"),
            "imponibile": d.get("amount_net"), "iva": d.get("amount_vat"), "totale": d.get("amount_gross"),
            "elettronica": d.get("e_invoice"), "stato_sdi": d.get("ei_status"),
            "righe": [{"titolo": i.get("name"), "descrizione": i.get("description"), "qta": i.get("qty"), "prezzo": i.get("net_price"),
                       "iva": vat(i.get("vat") or {})} for i in d.get("items_list") or []]}


def recv_summary(d, pending=False):
    ent = d.get("entity") or {}
    ex = d.get("extracted_data") or {}
    ex = ex if isinstance(ex, dict) else {}
    exe = ex.get("entity") if isinstance(ex.get("entity"), dict) else {}
    out = {"id": d.get("id"), "stato": "da registrare (arrivata dallo SdI)" if pending else "registrata",
            "fornitore": (ent.get("name") if isinstance(ent, dict) else None) or d.get("supplier_name") or exe.get("name") or d.get("entity_name") or d.get("sender_name"),
            "piva": (ent.get("vat_number") if isinstance(ent, dict) else None) or d.get("entity_vat_number") or d.get("sender_vat_number"),
            "numero": d.get("invoice_number") or d.get("number") or ex.get("invoice_number") or ex.get("number"),
            "data": d.get("emssion_date") or d.get("emission_date") or d.get("date"), "arrivata": d.get("created_at") or d.get("date_received") or (d.get("date") if pending else None),
            "imponibile": d.get("amount_net"), "iva": d.get("amount_vat"), "totale": d.get("amount_gross"),
            "descrizione": d.get("description") or d.get("subject"), "categoria": d.get("category"), "elettronica": d.get("e_invoice"),
            "scadenze": [{"data": p.get("due_date"), "importo": p.get("amount"), "stato": p.get("status")} for p in d.get("payments_list") or []],
            "righe": [{"titolo": i.get("name"), "descrizione": i.get("description"), "qta": i.get("qty"), "prezzo": i.get("net_price"),
                       "iva": (i.get("vat") or {}).get("value")} for i in d.get("items_list") or []]}
    if pending:
        out["file"] = d.get("filename")
        if d.get("import_error"):
            out["errore_importazione"] = d.get("import_error")
        if not out["fornitore"]:      # chiavi grezze per capire dove FiC mette i dati
            out["grezzo"] = {k: v for k, v in d.items() if k not in ("attachment_url",) and not isinstance(v, (list, dict))}
            out["grezzo_estratti"] = ex
    return out


def recv_file(conf, kind, doc_id):
    """File della fattura del fornitore (XML dello SdI, anche firmato .p7m, oppure PDF) per vederla in Quadro."""
    cid = conf["company_id"]
    if not doc_id:
        raise ValueError("documento mancante")
    p = f"/c/{cid}/received_documents/pending/{doc_id}" if kind == "pending" else f"/c/{cid}/received_documents/{doc_id}"
    d = (fic_get(conf, p, {"fieldset": "detailed"}) or {}).get("data") or {}
    url = d.get("attachment_url")
    if not url:
        raise ValueError("Fatture in Cloud non ha il file di questa fattura")
    with urllib.request.urlopen(urllib.request.Request(url), timeout=60, context=SSL_CTX) as r:
        raw = r.read(8_000_000)
        mime = (r.headers.get("Content-Type") or "").split(";")[0]
    name = d.get("filename") or ""
    if raw[:4] == b"%PDF":
        return {"type": "pdf", "name": name or "fattura.pdf", "b64": base64.b64encode(raw).decode()}
    txt = None
    if raw.lstrip()[:1] == b"<":
        txt = raw
    else:                      # .p7m (firmato): l'XML è dentro così com'è
        a = raw.find(b"<?xml")
        if a < 0:
            hits = [i for i in (raw.find(b"<p:FatturaElettronica"), raw.find(b"<FatturaElettronica"), raw.find(b"<ns")) if i >= 0]
            a = min(hits) if hits else -1
        m = list(re.finditer(rb"</[\w:]*FatturaElettronica>", raw))
        if a >= 0 and m:
            txt = raw[a:m[-1].end()]
    if txt is not None:
        return {"type": "xml", "name": name, "xml": txt.decode("utf-8", "replace")}
    return {"type": "file", "name": name or "fattura", "mime": mime, "b64": base64.b64encode(raw).decode()}


# ---------- listino materiali (dalle fatture elettroniche dei fornitori) ----------
LISTINO_FILE = os.path.join(CONF_DIR, "listino.json")
LISTINO_LOCK = threading.Lock()
LISTINO_SKIP = r"spese\s*(di\s*)?(incasso|trasporto|bancarie)|contributo\s*spese|trasporto|riga ausiliaria|bollo|arrotondament"


def listino_load():
    return read_json(LISTINO_FILE, {"items": {}, "docs": {}, "fornitori": []})


def _xt(el, name):
    for e in el.iter():
        if e.tag.split("}")[-1] == name:
            return (e.text or "").strip()
    return ""


def _xall(el, name):
    return [e for e in el.iter() if e.tag.split("}")[-1] == name]


def invoice_lines(xml_text):
    """Righe di una fattura elettronica: codice, descrizione, unità, quantità, prezzo netto pagato (dopo gli sconti)."""
    import xml.etree.ElementTree as ET
    root = ET.fromstring(xml_text.encode("utf-8") if isinstance(xml_text, str) else xml_text)
    out = []
    for l in _xall(root, "DettaglioLinee"):
        desc = _xt(l, "Descrizione")
        try:
            qty = float(_xt(l, "Quantita") or 0)
            tot = float(_xt(l, "PrezzoTotale") or 0)
            unit = float(_xt(l, "PrezzoUnitario") or 0)
        except ValueError:
            continue
        if qty <= 0 or tot <= 0 or re.search(LISTINO_SKIP, desc or "", re.I):
            continue
        codes = {}
        for c in _xall(l, "CodiceArticolo"):
            t, v = _xt(c, "CodiceTipo"), _xt(c, "CodiceValore")
            if v:
                codes[t or "COD"] = v
        sc = []
        for sm in _xall(l, "ScontoMaggiorazione"):
            pc = _xt(sm, "Percentuale")
            if pc:
                sc.append(("-" if _xt(sm, "Tipo") == "SC" else "+") + pc.rstrip("0").rstrip(".") + "%")
        code = next((codes[k] for k in codes if k.upper() not in ("EAN", "EAN13")), "") or next(iter(codes.values()), "")
        out.append({"codice": code, "ean": codes.get("EAN") or codes.get("EAN13") or "", "descrizione": desc, "um": _xt(l, "UnitaMisura"),
                    "qta": qty, "listino": round(unit, 4), "sconti": " ".join(sc), "netto": round(tot / qty, 4), "iva": _xt(l, "AliquotaIVA")})
    return out


LISTINO_STATE = {"running": False, "msg": "", "done": 0, "tot": 0}


def listino_import(conf, fornitore="I.F.EL", dal=None, force=False):
    """Legge le fatture registrate del fornitore dal giorno indicato e aggiorna il listino (ultimo prezzo + storico)."""
    cid = conf["company_id"]
    dal = dal or (date.today() - timedelta(days=365)).isoformat()
    key = re.sub(r"[^a-z0-9]", "", fornitore.lower())
    docs = fic_list(conf, f"/c/{cid}/received_documents", {"type": "expense", "fieldset": "detailed", "q": f"date >= '{dal}'"})
    docs = [d for d in docs if key in re.sub(r"[^a-z0-9]", "", str((d.get("entity") or {}).get("name") or "").lower())]
    docs.sort(key=lambda d: (str(d.get("date") or ""), int(d.get("id") or 0)))
    LISTINO_STATE.update(tot=len(docs), done=0)
    with LISTINO_LOCK:
        L = listino_load()
    added, read, errors = 0, 0, []
    for d in docs:
        LISTINO_STATE["done"] += 1
        did = str(d["id"])
        if did in L["docs"] and not force:
            continue
        try:
            f = recv_file(conf, "doc", int(did))
        except Exception as e:
            errors.append(f"{d.get('invoice_number')}: {e}")
            continue
        if f.get("type") != "xml":
            errors.append(f"{d.get('invoice_number')}: file non XML")
            continue
        try:
            lines = invoice_lines(f["xml"])
        except Exception as e:
            errors.append(f"{d.get('invoice_number')}: {e}")
            continue
        read += 1
        ent = (d.get("entity") or {}).get("name") or fornitore
        ref = {"data": d.get("date"), "fattura": d.get("invoice_number"), "doc_id": d["id"]}
        for ln in lines:
            k = (re.sub(r"[^a-z0-9]", "", ent.lower())[:20] + "|" + (ln["codice"] or ln["descrizione"].lower()))[:200]
            it = L["items"].get(k) or {"fornitore": ent, "codice": ln["codice"], "ean": ln["ean"], "descrizione": ln["descrizione"],
                                         "um": ln["um"], "storico": []}
            if not it.get("ean") and ln["ean"]:
                it["ean"] = ln["ean"]
            h = [x for x in it["storico"] if not (x.get("doc_id") == d["id"] and x.get("netto") == ln["netto"])]
            h.append(dict(ref, netto=ln["netto"], listino=ln["listino"], sconti=ln["sconti"], qta=ln["qta"]))
            h.sort(key=lambda x: str(x.get("data") or ""))
            it["storico"] = h[-30:]
            last = it["storico"][-1]
            it.update(descrizione=ln["descrizione"] if last.get("doc_id") == d["id"] else it["descrizione"], netto=last["netto"],
                      listino=last.get("listino"), sconti=last.get("sconti", ""), data=last.get("data"), fattura=last.get("fattura"),
                      iva=ln["iva"] or it.get("iva"), acquisti=len(it["storico"]),
                      min=min(x["netto"] for x in it["storico"]), max=max(x["netto"] for x in it["storico"]))
            if k not in L["items"]:
                added += 1
            L["items"][k] = it
        L["docs"][did] = {"data": d.get("date"), "numero": d.get("invoice_number"), "righe": len(lines)}
    if fornitore not in L["fornitori"]:
        L["fornitori"].append(fornitore)
    L["updated"] = datetime.now().isoformat(timespec="minutes")
    with LISTINO_LOCK:
        cur = listino_load()          # tengo eventuali modifiche fatte nel frattempo
        cur["items"].update(L["items"]); cur["docs"].update(L["docs"]); cur["fornitori"] = L["fornitori"]; cur["updated"] = L["updated"]
        write_json(LISTINO_FILE, cur)
    return {"fatture": len(docs), "lette": read, "articoli_nuovi": added, "articoli": len(cur["items"]), "errori": errors[:10]}


def listino_import_bg(conf, **kw):
    if LISTINO_STATE["running"]:
        return False
    def run():
        LISTINO_STATE.update(running=True, msg="Leggo le fatture…")
        try:
            r = listino_import(conf, **kw)
            LISTINO_STATE["msg"] = f"Lette {r['lette']} fatture: {r['articoli']} articoli ({r['articoli_nuovi']} nuovi)." + (f" Problemi: {len(r['errori'])}." if r["errori"] else "")
            LISTINO_STATE["last"] = r
        except Exception as e:
            LISTINO_STATE["msg"] = f"Errore: {e}"
            log_err("listino", e)
        finally:
            LISTINO_STATE["running"] = False
    threading.Thread(target=run, daemon=True).start()
    return True


def recv_read(conf, m):
    """Fatture ricevute dai fornitori: quelle arrivate dallo SdI ancora da registrare e le ultime registrate."""
    cid = conf["company_id"]
    n = max(5, min(int(m.get("quanti") or 20), 100))
    forn = str(m.get("fornitore") or "").strip().lower()
    out = []
    try:
        try:
            plist = fic_get(conf, f"/c/{cid}/received_documents/pending", {"per_page": 50, "fieldset": "detailed", "type": "expense"}).get("data") or []
        except Exception:
            plist = fic_get(conf, f"/c/{cid}/received_documents/pending", {"per_page": 50}).get("data") or []
        for d in plist:
            if not d.get("supplier_name") and d.get("id"):
                try:
                    d = (fic_get(conf, f"/c/{cid}/received_documents/pending/{int(d['id'])}", {"fieldset": "detailed"}) or {}).get("data") or d
                except Exception:
                    pass
            out.append(recv_summary(d, True))
    except Exception as e:
        out.append({"errore": f"fatture da registrare non lette: {e}"})
    if not m.get("solo_da_registrare"):
        p = {"type": "expense", "fieldset": "detailed", "sort": "-date", "per_page": n}
        if m.get("dal"):
            p["q"] = f"date >= '{m['dal']}'"
        try:
            lst = fic_get(conf, f"/c/{cid}/received_documents", p).get("data") or []
        except Exception:
            p.pop("sort", None)
            lst = fic_get(conf, f"/c/{cid}/received_documents", p).get("data") or []
        out += [recv_summary(d) for d in lst]
    if forn:
        out = [x for x in out if "errore" in x or forn in str(x.get("fornitore") or "").lower()]
    return out


def inbox_modify(conf, m):
    """Modifica un documento esistente: sostituzioni di testo nelle righe/oggetto/note, oppure righe nuove (sezioni)."""
    cid = conf["company_id"]
    docs = fic_find_docs(conf, m, 1)
    if not docs:
        raise ValueError("documento non trovato")
    d = docs[0]
    if d.get("type") in ("invoice", "credit_note") and d.get("e_invoice") and d.get("ei_status") not in (None, "", "not_sent", "missing"):
        raise ValueError("documento già inviato allo SdI: non si può modificare")
    items = [{k: i[k] for k in ITEM_KEEP if i.get(k) is not None} | {"vat": {"id": (i.get("vat") or {}).get("id")}} for i in d.get("items_list") or []]
    data, changed = {}, 0
    subject, notes = d.get("visible_subject") or "", d.get("notes") or ""
    for r in m.get("sostituisci") or []:
        da, a = str(r.get("da") or ""), str(r.get("a") if r.get("a") is not None else "")
        if not da:
            continue
        for it in items:
            for k in ("name", "description"):
                if isinstance(it.get(k), str) and da in it[k]:
                    it[k] = re.sub(r"\s{2,}", " ", it[k].replace(da, a)).strip()
                    changed += 1
        if da in subject:
            subject = subject.replace(da, a); changed += 1
        if da in notes:
            notes = notes.replace(da, a); changed += 1
    if m.get("sezioni"):
        vats = [i["vat"]["id"] for i in items if i["vat"].get("id") is not None and (i.get("qty") or i.get("net_price"))]
        vat_id = inbox_vat(conf, m) if str(m.get("iva") or "").strip() else (max(set(vats), key=vats.count) if vats else inbox_vat(conf, m))
        items = inbox_items(m, vat_id)
        changed += 1
    if m.get("titolo") is not None:
        subject = str(m["titolo"]); changed += 1
    if m.get("modello"):
        tpl = inbox_template(conf, d.get("type"), {"modello": m["modello"]})
        if not tpl:
            raise ValueError(f"modello di stampa «{m['modello']}» non trovato in Fatture in Cloud")
        data["template"] = {"id": tpl["id"]}
        changed += 1
    if m.get("note") is not None:
        notes = "<br>".join(html_escape("- " + n if n else "") for n in (m["note"] if isinstance(m["note"], list) else [m["note"]])); changed += 1
    if not changed:
        raise ValueError("nessuna modifica: il testo da sostituire non c'è nel documento")
    data["items_list"] = items
    if subject != (d.get("visible_subject") or ""):
        data["visible_subject"] = subject[:250]
    if notes != (d.get("notes") or ""):
        data["notes"] = notes
    net = round(sum(float(i.get("qty") or 0) * float(i.get("net_price") or 0) for i in items), 2)
    pl = d.get("payments_list") or []
    if m.get("sezioni") and pl:
        due = None
        try:
            due = ((fic_send(conf, "POST", f"/c/{cid}/issued_documents/totals",
                             {"type": d["type"], "entity": {"id": (d.get("entity") or {}).get("id")}, "date": d.get("date"), "items_list": items}) or {}).get("data") or {}).get("amount_due")
        except Exception:
            pass
        if len(pl) == 1 and due is not None:
            p0 = {k: pl[0][k] for k in ("id", "due_date", "status", "payment_account", "paid_date") if pl[0].get(k) is not None}
            data["payments_list"] = [p0 | {"amount": round(float(due), 2)}]
    res = (fic_send(conf, "PUT", f"/c/{cid}/issued_documents/{int(d['id'])}", data) or {}).get("data") or {}
    num = f"{res.get('number', d.get('number', ''))}{res.get('numeration') or d.get('numeration') or ''}"
    return {"type": "modifica", "doc_type": d.get("type"), "id": d.get("id"), "number": num,
            "cliente": (d.get("entity") or {}).get("name"), "net": net, "client_created": False, "n": changed}


def inbox_import(conf, d):
    if isinstance(d, dict) and isinstance(d.get("ha"), dict):
        name = re.sub(r"[^\w.\- ]", "_", str(d.get("risposta") or "risposta"))[:80] or "risposta"
        res = ha_request(d["ha"])
        dbx_upload(conf, f"/risposte/{name}.json", json.dumps(res, ensure_ascii=False, indent=1, default=str).encode("utf-8"))
        return {"type": "ha", "id": None, "number": "", "cliente": "Home Assistant", "net": 0, "client_created": False}
    if isinstance(d, dict) and isinstance(d.get("leggi"), dict):
        name = re.sub(r"[^\w.\- ]", "_", str(d.get("risposta") or "documenti"))[:80] or "documenti"
        docs = fic_find_docs(conf, d["leggi"], d["leggi"].get("quanti") or 3)
        dbx_upload(conf, f"/risposte/{name}.json", json.dumps([doc_summary(x) for x in docs], ensure_ascii=False, indent=1, default=str).encode("utf-8"))
        return {"type": "ha", "id": None, "number": "", "cliente": "lettura documenti", "net": 0, "client_created": False}
    if isinstance(d, dict) and isinstance(d.get("collega_fornitore"), dict):
        m = d["collega_fornitore"]
        cid = conf["company_id"]
        did = int(m["id"])
        vat = re.sub(r"\D", "", str(m.get("piva") or ""))
        sups = fic_list(conf, f"/c/{cid}/entities/suppliers", {"fields": "id,name,vat_number"})
        sup = next((x for x in sups if vat and re.sub(r"\D", "", str(x.get("vat_number") or "")) == vat), None)
        if not sup and m.get("nome"):
            n = re.sub(r"[^a-z0-9]", "", str(m["nome"]).lower())
            sup = next((x for x in sups if re.sub(r"[^a-z0-9]", "", str(x.get("name") or "").lower()) == n), None)
        if not sup:
            raise ValueError("fornitore non trovato in rubrica")
        fic_send(conf, "PUT", f"/c/{cid}/received_documents/{did}", {"entity": {"id": int(sup["id"])}})
        return {"type": "ha", "id": did, "number": "", "cliente": f"fattura collegata a {sup['name']}", "net": 0, "client_created": False}
    if isinstance(d, dict) and isinstance(d.get("listino_leggi"), dict):
        m = d["listino_leggi"]
        L = listino_load()
        if not L["items"]:
            listino_import(conf, fornitore=str(m.get("fornitore") or "I.F.EL"))
            L = listino_load()
        rows = []
        for it in L["items"].values():
            st = it.get("storico") or []
            q = round(sum(float(h.get("qta") or 0) for h in st), 2)
            sp = round(sum(float(h.get("qta") or 0) * float(h.get("netto") or 0) for h in st), 2)
            rows.append({"codice": it.get("codice"), "descrizione": it.get("descrizione"), "um": it.get("um"), "quantita": q, "spesa": sp,
                         "acquisti": len(st), "ultimo_netto": it.get("netto"), "ultima_data": it.get("data"), "min": it.get("min"), "max": it.get("max")})
        key = {"spesa": "spesa", "acquisti": "acquisti"}.get(str(m.get("ordina") or ""), "quantita")
        rows.sort(key=lambda r: r[key], reverse=True)
        out = {"articoli": len(rows), "fatture": len(L["docs"]), "per_quantita": sorted(rows, key=lambda r: r["quantita"], reverse=True)[:int(m.get("quanti") or 20)],
               "per_spesa": sorted(rows, key=lambda r: r["spesa"], reverse=True)[:int(m.get("quanti") or 20)],
               "per_acquisti": sorted(rows, key=lambda r: r["acquisti"], reverse=True)[:int(m.get("quanti") or 20)],
               "spesa_totale": round(sum(r["spesa"] for r in rows), 2)}
        nm = re.sub(r"[^\w.\- ]", "_", str(d.get("risposta") or "listino"))[:80] or "listino"
        dbx_upload(conf, f"/risposte/{nm}.json", json.dumps(out, ensure_ascii=False, indent=1).encode("utf-8"))
        return {"type": "ha", "id": None, "number": "", "cliente": "lettura listino", "net": 0, "client_created": False}
    if isinstance(d, dict) and isinstance(d.get("listino"), dict):
        m = d["listino"]
        r = listino_import(conf, fornitore=str(m.get("fornitore") or "I.F.EL"), dal=m.get("dal"), force=bool(m.get("force")))
        if d.get("risposta"):
            nm = re.sub(r"[^\w.\- ]", "_", str(d["risposta"]))[:80] or "listino"
            dbx_upload(conf, f"/risposte/{nm}.json", json.dumps(r, ensure_ascii=False, indent=1).encode("utf-8"))
        return {"type": "ha", "id": None, "number": "", "cliente": f"listino: {r['articoli']} articoli", "net": 0, "client_created": False}
    if isinstance(d, dict) and isinstance(d.get("ricevute"), dict):
        name = re.sub(r"[^\w.\- ]", "_", str(d.get("risposta") or "ricevute"))[:80] or "ricevute"
        dbx_upload(conf, f"/risposte/{name}.json", json.dumps(recv_read(conf, d["ricevute"]), ensure_ascii=False, indent=1, default=str).encode("utf-8"))
        return {"type": "ha", "id": None, "number": "", "cliente": "lettura fatture ricevute", "net": 0, "client_created": False}
    if isinstance(d, dict) and isinstance(d.get("dico_pdf"), dict):
        m = dict(d["dico_pdf"])
        if not m.get("pdf_b64"):
            raise ValueError("manca il PDF della DiCo")
        if not str(m.get("committente") or m.get("proprietario") or "").strip():
            raise ValueError("manca il committente o il proprietario")
        m.pop("id", None)
        m["data"] = _iso_day(m.get("data")) or date.today().isoformat()
        m.setdefault("committente", m.get("proprietario"))
        m.setdefault("proprietario", m.get("committente"))
        o = dico_save(m)
        if d.get("risposta"):
            name = re.sub(r"[^\w.\- ]", "_", str(d["risposta"]))[:80] or "dico"
            try:
                dbx_upload(conf, f"/risposte/{name}.json", json.dumps({"esito": {k: o.get(k) for k in ("id", "proprietario", "committente", "via", "data", "pdf")}}, ensure_ascii=False, indent=1).encode("utf-8"))
            except Exception:
                pass
        return {"type": "dico", "id": o["id"], "number": "", "cliente": o.get("proprietario") or o.get("committente"), "net": 0, "client_created": False}
    if isinstance(d, dict) and isinstance(d.get("preventivo_pdf"), dict):
        o = prev_save(d["preventivo_pdf"])
        if d.get("risposta"):
            name = re.sub(r"[^\w.\- ]", "_", str(d["risposta"]))[:80] or "preventivo"
            try:
                dbx_upload(conf, f"/risposte/{name}.json", json.dumps({"esito": o}, ensure_ascii=False, indent=1).encode("utf-8"))
            except Exception:
                pass
        return {"type": "preventivo_pdf", "id": o["id"], "cliente": o["cliente"], "net": o.get("importo") or 0, "client_created": False}
    if isinstance(d, dict) and isinstance(d.get("modifica"), dict):
        r = inbox_modify(conf, d["modifica"])
        if d.get("risposta"):
            name = re.sub(r"[^\w.\- ]", "_", str(d["risposta"]))[:80] or "modifica"
            try:
                docs = fic_find_docs(conf, {"id": r["id"]})
                dbx_upload(conf, f"/risposte/{name}.json", json.dumps({"esito": r, "documento": doc_summary(docs[0]) if docs else None},
                                                                     ensure_ascii=False, indent=1, default=str).encode("utf-8"))
            except Exception:
                pass
        return r
    if isinstance(d, dict) and isinstance(d.get("mail"), dict):
        m = d["mail"]
        body = str(m.get("body") or "")
        if conf.get("mail_sign") and m.get("firma", True):
            body = body.rstrip() + "\n\n" + conf["mail_sign"]
        mail_send(conf, {"to": m.get("to"), "cc": m.get("cc"), "subject": m.get("subject"), "body": body})
        return {"type": "mail", "id": None, "number": "", "cliente": str(m.get("to") or ""), "net": 0, "client_created": False,
                "subject": str(m.get("subject") or "")[:120]}
    if isinstance(d, dict) and isinstance(d.get("fattura"), dict):
        r = inbox_invoice(conf, d["fattura"])
        if d.get("risposta"):
            nm = re.sub(r"[^\w.\- ]", "_", str(d["risposta"]))[:80] or "fattura"
            dbx_upload(conf, f"/risposte/{nm}.json", json.dumps(r, ensure_ascii=False, indent=1, default=str).encode("utf-8"))
        return r
    if isinstance(d, dict) and isinstance(d.get("cliente_dati"), dict):
        r = inbox_client_update(conf, d["cliente_dati"])
        if d.get("risposta"):
            nm = re.sub(r"[^\w.\- ]", "_", str(d["risposta"]))[:80] or "cliente"
            dbx_upload(conf, f"/risposte/{nm}.json", json.dumps(r, ensure_ascii=False, indent=1).encode("utf-8"))
        return {"type": "ha", "id": None, "number": "", "cliente": f"dati cliente aggiornati: {r['cliente']}", "net": 0, "client_created": False}
    if isinstance(d, dict) and (isinstance(d.get("aperta"), dict) or isinstance(d.get("aperte"), list)):
        rows = aperte_add([d["aperta"]] if isinstance(d.get("aperta"), dict) else d["aperte"])
        return {"type": "aperta", "id": None, "number": "", "cliente": ", ".join(sorted({r["cliente"] for r in rows})),
                "net": round(sum(r["importo"] for r in rows), 2), "client_created": False, "n": len(rows)}
    if isinstance(d, dict) and (isinstance(d.get("memo"), dict) or isinstance(d.get("memo"), list)):
        new = [d["memo"]] if isinstance(d["memo"], dict) else d["memo"]
        cur = memo_load()
        now = datetime.now().isoformat(timespec="seconds")
        add = [{"text": str(m.get("text") or ""), "group": m.get("group") or "ufficio", "cat": m.get("cat") or "",
                "date": str(m.get("date") or ""), "done": False, "created": now} for m in new if isinstance(m, dict)]
        if not [m for m in add if m["text"].strip()]:
            raise ValueError("promemoria senza testo")
        memo_save(cur + add, [x.get("id") for x in cur])
        return {"type": "memo", "id": None, "number": "", "cliente": "; ".join(m["text"][:60] for m in add), "net": 0, "client_created": False}
    if isinstance(d, dict) and isinstance(d.get("offerta"), dict):
        o = off_save(d["offerta"])
        return {"type": "offerta", "id": None, "number": o["numero"], "cliente": o["fornitore"], "net": o["importo"] or 0,
                "client_created": False, "subject": o["oggetto"] + (" – " + o["per"] if o["per"] else "")}
    if isinstance(d, dict) and isinstance(d.get("dico_firma"), dict):
        dico_firma_save(d["dico_firma"])
        return {"type": "dico_firma", "id": None, "number": "", "cliente": "Timbro e firma DiCo", "net": 0, "client_created": False}
    cid = conf["company_id"]
    if not isinstance(d, dict) or not d.get("sezioni"):
        raise ValueError("file non valido")
    tipo = str(d.get("tipo") or "")
    typ = d.get("documento") or ("work_report" if re.search(r"rapport", tipo, re.I) else
                                 "order" if re.search(r"contab|ordin", tipo, re.I) else "quote")
    if typ not in ("quote", "order", "work_report"):
        raise ValueError("documento deve essere quote, order o work_report")
    entity, created = inbox_client(conf, d, create=(typ != "work_report"))
    vat_id = None
    if str(d.get("iva") or "").strip() == "" and not created and entity.get("id"):
        try:
            vat_id = fic_last_vat(conf, entity["id"])      # senza "iva" nel file: come l'ultimo documento del cliente
        except Exception:
            vat_id = None
    if vat_id is None:
        vat_id = inbox_vat(conf, d)
    m = re.fullmatch(r"(\d{1,2})/(\d{1,2})/(\d{4})", str(d.get("data") or "").strip())
    day = f"{m[3]}-{int(m[2]):02d}-{int(m[1]):02d}" if m else date.today().isoformat()
    items = inbox_items(d, vat_id)
    data = {"type": typ, "entity": entity, "date": day, "items_list": items,
            "visible_subject": (" ".join(x for x in (d.get("tipo"), d.get("titolo")) if x).strip() + (" – " + d["luogo"] if d.get("luogo") else ""))[:250]}
    notes = list(d.get("note") or [])
    if d.get("pagamento"):
        notes += ["", "Pagamento: " + str(d["pagamento"])]
    if notes:
        data["notes"] = "<br>".join(html_escape("- " + n if n else "") for n in notes)
    net = round(sum(i["qty"] * i["net_price"] for i in items), 2)
    tpl = inbox_template(conf, typ, d)
    if tpl:
        data["template"] = {"id": tpl["id"]}
    if typ == "order":
        due = None
        try:
            due = ((fic_send(conf, "POST", f"/c/{cid}/issued_documents/totals", data) or {}).get("data") or {}).get("amount_due")
        except Exception:
            pass
        data["payments_list"] = [{"amount": round(float(due), 2) if due is not None else net, "due_date": day, "status": "not_paid"}]
    try:
        res = fic_send(conf, "POST", f"/c/{cid}/issued_documents", data)
    except RuntimeError as e:
        if getattr(e, "code", 0) not in (400, 422):
            raise
        data["items_list"] = [dict(i, qty=1) if not i["qty"] and not i["net_price"] else i for i in items]
        res = fic_send(conf, "POST", f"/c/{cid}/issued_documents", data)
    doc = (res or {}).get("data") or {}
    number = f"{doc.get('number', '')}{doc.get('numeration') or ''}"
    out = {"type": typ, "id": doc.get("id"), "number": number,
           "cliente": entity.get("name"), "net": net, "client_created": created, "template": (tpl or {}).get("name")}
    if d.get("da_fatturare") and doc.get("id"):
        aperte_add([{"cliente": entity.get("name"), "client_id": entity.get("id"), "lavoro": str(d.get("titolo") or "")[:400],
                     "importo": net, "iva": str(d.get("iva") or ("sub" if conf.get("vat_sub") and int(conf["vat_sub"]) == vat_id else
                                                               "fin" if conf.get("vat_fin") and int(conf["vat_fin"]) == vat_id else "22")), "data": d.get("data") or "",
                     "doc_id": doc["id"], "doc_type": typ, "doc_num": number}])
        out["da_fatturare"] = True
    return out


def inbox_invoice(conf, m):
    """Fattura elettronica dalla casella: cliente esistente, voci, IVA. Pagamento come l'ultima fattura elettronica emessa.
    NON la invia allo SdI (lo fa Giorgio da Quadro). Se c'è la voce in Da fatturare dello stesso cliente e importo la segna fatturata."""
    cid = conf["company_id"]
    entity, _ = inbox_client(conf, m, create=False)
    miss = [n for n, k in (("indirizzo", "address_street"), ("CAP", "address_postal_code"), ("città", "address_city")) if not entity.get(k)]
    if not (entity.get("tax_code") or entity.get("vat_number")):
        miss.append("codice fiscale o P.IVA")
    if miss:
        raise ValueError(f"al cliente {entity.get('name')} mancano: " + ", ".join(miss))
    entity.setdefault("ei_code", "0000000")
    entity.setdefault("country", "Italia")
    d = dict(m)
    if not d.get("sezioni"):
        d["sezioni"] = [{"voci": m.get("voci") or []}]
    vat_id = inbox_vat(conf, d) if str(d.get("iva") or "").strip() else (fic_last_vat(conf, entity["id"], invoice_first=True) or inbox_vat(conf, d))
    items = inbox_items(d, vat_id)
    mm = re.fullmatch(r"(\d{1,2})/(\d{1,2})/(\d{4})", str(d.get("data") or "").strip())
    day = f"{mm[3]}-{int(mm[2]):02d}-{int(mm[1]):02d}" if mm else date.today().isoformat()
    data = {"type": "invoice", "entity": entity, "date": day, "items_list": items, "e_invoice": True,
            "visible_subject": str(d.get("titolo") or "")[:250]}
    if d.get("note"):
        data["notes"] = "<br>".join(html_escape(str(n)) for n in (d["note"] if isinstance(d["note"], list) else [d["note"]]))
    # pagamento e banca come l'ultima fattura elettronica emessa
    try:
        last = (fic_get(conf, f"/c/{cid}/issued_documents", {"type": "invoice", "sort": "-date", "per_page": 10, "fieldset": "detailed"}) or {}).get("data") or []
    except Exception:
        last = []
    ref = next((x for x in last if x.get("e_invoice") and x.get("payment_method")), None)
    ei = {"payment_method": "MP05"}
    if ref:
        data["payment_method"] = {"id": ref["payment_method"]["id"]}
        data["show_payment_method"] = True
        rei = ref.get("ei_data") or {}
        ei = {k: rei[k] for k in ("payment_method", "bank_iban", "bank_name", "bank_beneficiary") if rei.get(k)} or ei
    data["ei_data"] = ei
    net = round(sum(i["qty"] * i["net_price"] for i in items), 2)
    due = None
    try:
        due = ((fic_send(conf, "POST", f"/c/{cid}/issued_documents/totals", data) or {}).get("data") or {}).get("amount_due")
    except Exception:
        pass
    sc = re.fullmatch(r"(\d{1,2})/(\d{1,2})/(\d{4})", str(d.get("scadenza") or "").strip())
    if sc:
        due_day = f"{sc[3]}-{int(sc[2]):02d}-{int(sc[1]):02d}"
    else:
        t = date.today() + timedelta(days=30)
        due_day = (date(t.year + (t.month == 12), t.month % 12 + 1, 1) - timedelta(days=1)).isoformat()
    data["payments_list"] = [{"amount": round(float(due), 2) if due is not None else net, "due_date": due_day, "status": "not_paid"}]
    doc = ((fic_send(conf, "POST", f"/c/{cid}/issued_documents", data) or {}).get("data")) or {}
    number = f"{doc.get('number', '')}{doc.get('numeration') or ''}"
    out = {"type": "fattura", "id": doc.get("id"), "number": number, "cliente": entity.get("name"), "net": net,
           "client_created": False, "totale": due, "scadenza": due_day}
    # voce in Da fatturare dello stesso cliente e importo → fatturata
    try:
        with LOCK:
            items_ap = aperte_load()
            nm = (entity.get("name") or "").strip().lower()
            hit = next((x for x in items_ap if not x.get("fatturata") and abs(float(x.get("importo") or 0) - net) < 0.01 and
                        (x.get("client_id") == entity.get("id") or str(x.get("cliente") or "").strip().lower() == nm)), None)
            if hit:
                hit.update(fatturata=True, fattura=number, fatt_at=datetime.now().isoformat(timespec="seconds"))
                write_json(APERTE_FILE, items_ap)
                out["da_fatturare"] = True
    except Exception:
        pass
    return out


def inbox_log_add(entry):
    with CONF_LOCK:
        conf = load_conf()
        conf_set(inbox_log=([entry] + list(conf.get("inbox_log") or []))[:30])


def dbx_upload(conf, path, raw):
    hdr = {"Authorization": "Bearer " + dbx_token(conf), "User-Agent": "Quadro", "Content-Type": "application/octet-stream",
           "Dropbox-API-Arg": json.dumps({"path": path, "mode": "overwrite", "mute": True}, ensure_ascii=True)}
    req = urllib.request.Request("https://content.dropboxapi.com/2/files/upload", data=raw, method="POST", headers=hdr)
    with urllib.request.urlopen(req, timeout=60, context=ssl_context()) as r:
        return json.loads(r.read() or b"{}")


def inbox_tick(conf):
    try:
        res = dbx_call(conf, "files/list_folder", {"path": "/inbox"})
    except RuntimeError as e:
        if getattr(e, "code", 0) == 409 and "not_found" in getattr(e, "body", ""):
            dbx_call(conf, "files/create_folder_v2", {"path": "/inbox", "autorename": False})
            return 0
        raise
    entries = list(res.get("entries") or [])
    while res.get("has_more"):
        res = dbx_call(conf, "files/list_folder/continue", {"cursor": res["cursor"]})
        entries += res.get("entries") or []
    n = 0
    for f in sorted(entries, key=lambda x: x.get("name", "")):
        if f.get(".tag") != "file" or not f.get("name", "").lower().endswith((".json", ".quadro")):
            continue
        when = datetime.now().isoformat(timespec="seconds")
        try:
            raw = dbx_call(conf, "files/download", {"path": f["path_lower"]}, download=True)
            r = inbox_import(conf, json.loads(raw.decode("utf-8")))
            try:
                dbx_call(conf, "files/move_v2", {"from_path": f["path_lower"], "to_path": f"/fatti/{f['name']}", "autorename": True})
            except Exception:
                dbx_call(conf, "files/delete_v2", {"path": f["path_lower"]})
            if r["type"] == "ha":
                pass      # richiesta di Claude a Home Assistant: nessuna notifica
            elif r["type"] == "mail":
                notify("Quadro", "Mail inviata", f"A {r['cliente']}: {r.get('subject', '')}", kind="casella", link="tab:mail")
            elif r["type"] == "preventivo_pdf":
                notify("Quadro", "Preventivo salvato", f"{r['cliente']} · {money_it(r['net'])} oltre IVA", kind="casella", link="tab:prev")
            elif r["type"] == "offerta":
                notify("Quadro", "Offerta fornitore salvata", f"{r['cliente']}" + (f" n. {r['number']}" if r["number"] else "") + f" · {r.get('subject', '')}", kind="casella", link="tab:off")
            elif r["type"] == "dico":
                notify("Quadro", "DiCo aggiunta all'archivio", r["cliente"], kind="casella", link="tab:dico")
            elif r["type"] == "dico_firma":
                notify("Quadro", "Timbro e firma aggiornati", "Da ora compaiono nelle DiCo.", kind="casella")
            elif r["type"] == "memo":
                notify("Quadro", "Promemoria aggiunto", r["cliente"], kind="casella", link="tab:memo")
            elif r["type"] == "modifica":
                label = {"quote": "Preventivo", "order": "Ordine cliente", "work_report": "Rapportino", "invoice": "Fattura",
                         "proforma": "Proforma", "credit_note": "Nota di credito", "delivery_note": "DDT"}.get(r.get("doc_type"), "Documento")
                notify("Quadro", f"{label} n. {r['number']} modificato", f"{r['cliente']} · {money_it(r['net'])} oltre IVA", kind="casella", link=f"doc:{r['id']}")
            elif r["type"] == "fattura":
                notify("Quadro", f"Fattura n. {r['number']} pronta", f"{r['cliente']} · {money_it(r['net'])} oltre IVA · da inviare allo SdI", kind="casella", link=f"doc:{r['id']}" if r.get("id") else None)
            elif r["type"] == "aperta":
                notify("Quadro", "Da fatturare", f"{r['cliente']} · {money_it(r['net'])} oltre IVA", kind="casella", link="tab:apr")
            else:
                label = {"quote": "Preventivo", "order": "Ordine cliente", "work_report": "Rapportino"}.get(r["type"], "Documento")
                notify("Quadro", f"{label} n. {r['number']} creato", f"{r['cliente']} · {money_it(r['net'])} oltre IVA" + (" · cliente nuovo in rubrica" if r["client_created"] else "") + (" · in Da fatturare" if r.get("da_fatturare") else ""), kind="casella", link=f"doc:{r['id']}" if r.get("id") else None)
            inbox_log_add({"when": when, "file": f["name"], "ok": True, **r})
            n += 1
        except Exception as e:
            err = str(e)[:300]
            try:
                dbx_call(conf, "files/move_v2", {"from_path": f["path_lower"], "to_path": f"/errori/{f['name']}", "autorename": True})
            except Exception:
                pass
            notify("Quadro", "File da Claude non importato", f"{f['name']}: {err}", kind="casella", link="casella")
            inbox_log_add({"when": when, "file": f["name"], "ok": False, "error": err})
    return n


def open_installments(docs):
    rows = []
    for d in docs:
        for p in d.get("payments_list") or []:
            if p.get("status") not in ("paid", "reversed") and p.get("due_date"):
                rows.append((p["due_date"], float(p.get("amount") or 0), (d.get("entity") or {}).get("name") or ""))
    return rows


def ns(n):
    return "1 scadenza" if n == 1 else f"{n} scadenze"


def cap(t):
    return t[:1].upper() + t[1:]


def euro(n):
    s = f"{n:,.2f}".replace(",", "X").replace(".", ",").replace("X", ".")
    return s + " €"


def daily_messages(conf):
    if not conf.get("token") or not conf.get("company_id"):
        return []
    cid = conf["company_id"]
    today = date.today()
    t = today.isoformat()
    week_end = (today + timedelta(days=6 - today.weekday())).isoformat()
    q = {"fieldset": "detailed", "q": "next_due_date is not null"}
    pay = open_installments(fic_list(conf, f"/c/{cid}/received_documents", dict(q, type="expense")))
    inc = open_installments(fic_list(conf, f"/c/{cid}/issued_documents", dict(q, type="invoice")))
    msgs = []
    late_from = conf.get("notify_late_from") or ""
    p_today = [r for r in pay if r[0] == t]
    p_week = [r for r in pay if t < r[0] <= week_end]
    p_late = [r for r in pay if r[0] < t]
    parts = []
    if p_today:
        parts.append(f"oggi {ns(len(p_today))} per {euro(sum(r[1] for r in p_today))}")
    if p_week:
        parts.append(f"in settimana {ns(len(p_week))} per {euro(sum(r[1] for r in p_week))}")
    if p_late:
        parts.append(f"in arretrato {ns(len(p_late))} per {euro(sum(r[1] for r in p_late))}")
    if parts and kind_on("pagare", conf):
        msgs.append(("Quadro · Da pagare", "Scadenze fornitori", cap("; ".join(parts)) + ".", "tab:scad"))
    i_late = [r for r in inc if r[0] < t and r[0] >= late_from]
    i_today = [r for r in inc if r[0] == t]
    parts = []
    if i_today:
        parts.append(f"oggi in scadenza {ns(len(i_today))} per {euro(sum(r[1] for r in i_today))}")
    if i_late:
        names = sorted({r[2] for r in i_late})
        who = ", ".join(names[:3]) + (f" e altri {len(names) - 3}" if len(names) > 3 else "")
        parts.append(f"in ritardo {ns(len(i_late))} per {euro(sum(r[1] for r in i_late))} ({who})")
    if parts and kind_on("incassare", conf):
        msgs.append(("Quadro · Da incassare", "Fatture clienti", cap("; ".join(parts)) + ".", "tab:scad"))
    if kind_on("aperte", conf):
        msgs += aperte_messages(today)
    return msgs


def aperte_messages(today):
    """Il lunedì ricorda i lavori ancora da fatturare."""
    if today.weekday() != 0:
        return []
    op = [x for x in aperte_load() if not x.get("fatturata")]
    if not op:
        return []
    names = []
    for x in sorted(op, key=lambda x: x.get("data") or ""):
        if x["cliente"] not in names:
            names.append(x["cliente"])
    who = ", ".join(names[:3]) + (f" e altri {len(names) - 3}" if len(names) > 3 else "")
    n = len(op)
    return [("Quadro · Da fatturare", "Contabilità aperte",
             f"{n} lavor{'o' if n == 1 else 'i'} per {euro(sum(x.get('importo') or 0 for x in op))} oltre IVA ({who}).", "tab:apr")]


SDI_BAD = ("error", "discarded", "rejected", "manual_rejected")


def sdi_messages(conf):
    if not conf.get("token") or not conf.get("company_id"):
        return [], []
    cid = conf["company_id"]
    since = (date.today() - timedelta(days=60)).isoformat()
    seen = set(conf.get("sdi_notified") or [])
    msgs, new = [], []
    for typ in ("invoice", "credit_note"):
        for d in fic_list(conf, f"/c/{cid}/issued_documents", {"type": typ, "fieldset": "detailed", "q": f"date >= '{since}'"}):
            if d.get("e_invoice") and d.get("ei_status") in SDI_BAD and d["id"] not in seen:
                new.append(d["id"])
                n = f"{d.get('number') or ''}{d.get('numeration') or ''}"
                msgs.append(("Quadro · SdI", "Fattura scartata", f"La fattura n. {n} a {(d.get('entity') or {}).get('name', '')} è stata scartata dallo SdI. Aprila in Documenti per vedere il motivo.", f"doc:{d['id']}"))
    return msgs, new



SDI_TODO = ("not_sent", "missing", None, "")


def sdi_unsent_messages(conf):
    """Fatture elettroniche emesse ma non ancora inviate allo SdI: primo avviso dopo 2 ore, poi una volta al giorno dopo l'ora del riepilogo."""
    if not conf.get("token") or not conf.get("company_id"):
        return []
    cid = conf["company_id"]
    since = (date.today() - timedelta(days=90)).isoformat()
    todo = []
    for typ in ("invoice", "credit_note"):
        for d in fic_list(conf, f"/c/{cid}/issued_documents", {"type": typ, "fieldset": "detailed", "q": f"date >= '{since}'"}):
            if d.get("e_invoice") and d.get("ei_status") in SDI_TODO:
                todo.append(d)
    now = time.time()
    today = date.today().isoformat()
    first = {str(k): v for k, v in (conf.get("sdi_unsent_first") or {}).items()}
    rem = {str(k): v for k, v in (conf.get("sdi_unsent_rem") or {}).items()}
    ids = [str(d["id"]) for d in todo]
    first = {k: first.get(k, now) for k in ids}
    rem = {k: rem[k] for k in ids if k in rem}
    after_hour = datetime.now().strftime("%H:%M") >= (conf.get("notify_time") or "08:30")
    due = [d for d in todo if now - first[str(d["id"])] >= 7200 and rem.get(str(d["id"])) != today
           and (str(d["id"]) not in rem or after_hour)]
    msgs = []
    if due:
        for d in due:
            rem[str(d["id"])] = today
        nums = ", ".join(f"n. {d.get('number') or ''}{d.get('numeration') or ''} ({(d.get('entity') or {}).get('name', '')})" for d in todo[:4])
        n = len(todo)
        msgs.append(("Quadro · SdI", "Da inviare allo SdI",
                     f"{n} fattur{'a' if n == 1 else 'e'} non ancora inviat{'a' if n == 1 else 'e'}: {nums}{' e altre' if n > 4 else ''}. Aprile in Quadro e premi «Invia allo SdI».",
                     f"doc:{todo[0]['id']}" if n == 1 else "tab:doc"))
    conf_set(sdi_unsent_first=first, sdi_unsent_rem=rem)
    return msgs


def einv_messages(conf):
    """Fatture elettroniche dei fornitori arrivate in Fatture in Cloud (da registrare o già registrate da sole)."""
    if not conf.get("token") or not conf.get("company_id"):
        return [], None
    cid = conf["company_id"]
    found = {}
    try:
        try:
            plist = fic_get(conf, f"/c/{cid}/received_documents/pending", {"per_page": 50, "fieldset": "detailed", "type": "expense"}).get("data") or []
        except Exception:
            plist = fic_get(conf, f"/c/{cid}/received_documents/pending", {"per_page": 50}).get("data") or []
        for d in plist:
            found[f"p{d.get('id')}"] = d
    except Exception as e:
        log_err("fatture ricevute (da registrare)", e)
    for d in fic_get(conf, f"/c/{cid}/received_documents", {"type": "expense", "fieldset": "detailed", "sort": "-id", "per_page": 30}).get("data") or []:
        if d.get("e_invoice"):
            found[f"r{d.get('id')}"] = d
    first = "einv_seen" not in conf
    seen = set(conf.get("einv_seen") or [])
    msgs, sigs = [], set()
    for k, d in found.items():
        ent = d.get("entity") or {}
        name = ent.get("name") if isinstance(ent, dict) else ""
        name = name or d.get("supplier_name") or d.get("entity_name") or d.get("sender_name") or "un fornitore"
        amt = d.get("amount_gross") or d.get("amount_net")
        sig = f"s{name.lower()}|{amt}"
        # stessa fattura vista prima "da registrare" e poi registrata (anche da Quadro): stesso importo e stessa data della fattura
        day = str(d.get("emssion_date") or d.get("emission_date") or "") if k.startswith("p") else str(d.get("date") or "")
        sig2 = f"a{round(float(amt or 0), 2)}|{day[:10]}"
        sigs.update((sig, sig2))
        if k in seen or sig in seen or (day and sig2 in seen):
            continue
        seen.update((sig, sig2))
        num = d.get("invoice_number") or d.get("number") or ""
        body = f"{name}" + (f" · n. {num}" if num else "") + (f" · {euro(amt)}" if amt else "")
        msgs.append(("Quadro · Fattura ricevuta", "Nuova fattura elettronica", body + ("" if k.startswith("r") else " · da registrare"), "tab:acq"))
    allk = sorted(seen | set(found) | sigs)[-800:]
    return ([] if first else msgs[:8]), allk


# ---------- posta (IMAP / SMTP) ---------------------------------------------
import email
import email.policy
import email.utils
import imaplib
import re
import smtplib
from email.header import decode_header, make_header
from email.message import EmailMessage
from html import escape as html_escape

MAIL_DEFAULTS = {"mail_imap_host": "mail.webador.com", "mail_imap_port": 993,
                 "mail_smtp_host": "mail.webador.com", "mail_smtp_port": 587}
MAIL_LOCK = threading.Lock()


class MailError(Exception):
    pass


def mail_conf(conf):
    c = dict(MAIL_DEFAULTS)
    for k in ("mail_user", "mail_pass", "mail_name", "mail_imap_host", "mail_imap_port",
              "mail_smtp_host", "mail_smtp_port", "mail_sign"):
        if conf.get(k) not in (None, ""):
            c[k] = conf[k]
    return c


def mail_ready(conf):
    return bool(conf.get("mail_user") and conf.get("mail_pass"))


def hdr(v):
    if not v:
        return ""
    try:
        return str(make_header(decode_header(str(v)))).replace("\r", "").replace("\n", " ").strip()
    except Exception:
        return str(v)


def imap_open(conf):
    c = mail_conf(conf)
    if not mail_ready(conf):
        raise MailError("Mail non configurata: inserisci indirizzo e password in Impostazioni.")
    try:
        M = imaplib.IMAP4_SSL(c["mail_imap_host"], int(c["mail_imap_port"]), ssl_context=SSL_CTX, timeout=25)
    except Exception as e:
        raise MailError(f"Server posta non raggiungibile ({c['mail_imap_host']}): {e}")
    try:
        M.login(c["mail_user"], c["mail_pass"])
    except imaplib.IMAP4.error:
        try:
            M.logout()
        except Exception:
            pass
        raise MailError("Accesso alla posta rifiutato: controlla indirizzo e password in Impostazioni.")
    return M


def q(name):
    return '"' + name.replace("\\", "\\\\").replace('"', '\\"') + '"'


LIST_RE = re.compile(r'\((?P<flags>[^)]*)\) (?P<sep>"[^"]*"|NIL) (?P<name>.+)')


def imap_folders(M):
    typ, data = M.list()
    out = []
    for raw in data or []:
        if not raw:
            continue
        line = raw.decode("utf-8", "replace") if isinstance(raw, bytes) else str(raw)
        m = LIST_RE.match(line)
        if not m:
            continue
        name = m.group("name").strip()
        if name.startswith('"') and name.endswith('"'):
            name = name[1:-1].replace('\\"', '"').replace("\\\\", "\\")
        flags = m.group("flags").lower()
        if "\\noselect" in flags:
            continue
        out.append((name, flags))
    return out


def find_folder(M, kind):
    names = {"sent": ["sent", "inviata", "posta inviata", "sent items", "sent messages", "inviati", "elementi inviati"],
             "trash": ["trash", "cestino", "deleted", "deleted items", "deleted messages", "posta eliminata", "elementi eliminati"]}[kind]
    folders = imap_folders(M)
    for name, flags in folders:
        if "\\" + kind in flags:
            return name
    for want in names:
        for name, flags in folders:
            base = re.split(r"[./]", name)[-1].lower()
            if base == want:
                return name
    return None


def resolve_folder(M, folder):
    if folder in ("", "INBOX", None):
        return "INBOX"
    if folder in ("sent", "trash"):
        f = find_folder(M, folder)
        if not f:
            raise MailError("Cartella non trovata sul server.")
        return f
    raise MailError("Cartella non valida.")


def addr_list(v):
    return [{"name": hdr(n), "email": a} for n, a in email.utils.getaddresses([str(v or "")]) if a]


def mail_list(conf, folder="INBOX", before=None, limit=40, search=""):
    with MAIL_LOCK:
        M = imap_open(conf)
        try:
            name = resolve_folder(M, folder)
            typ, _ = M.select(q(name), readonly=True)
            if typ != "OK":
                raise MailError("Impossibile aprire la cartella.")
            crit = ["ALL"]
            if search:
                s = search.replace('"', "").strip()[:80]
                crit = ["OR", "OR", "FROM", q(s), "SUBJECT", q(s), "TO", q(s)]
                try:
                    s.encode("ascii")
                except UnicodeEncodeError:
                    crit = ["ALL"]
            typ, data = M.uid("SEARCH", *crit)
            uids = [int(x) for x in (data[0] or b"").split()] if data else []
            uids.sort()
            if before:
                uids = [u for u in uids if u < int(before)]
            page = uids[-limit:]
            typ, d2 = M.uid("SEARCH", "UNSEEN")
            unseen = len((d2[0] or b"").split()) if d2 and folder in ("", "INBOX", None) else 0
            rows = []
            if page:
                typ, data = M.uid("FETCH", ",".join(map(str, page)),
                                  "(UID FLAGS RFC822.SIZE BODYSTRUCTURE BODY.PEEK[HEADER.FIELDS (FROM TO SUBJECT DATE)])")
                cur = {}
                for part in data or []:
                    if isinstance(part, tuple):
                        meta = part[0].decode("utf-8", "replace")
                        h = email.message_from_bytes(part[1], policy=email.policy.compat32)
                        um = re.search(r"UID (\d+)", meta)
                        fl = re.search(r"FLAGS \(([^)]*)\)", meta)
                        sz = re.search(r"RFC822\.SIZE (\d+)", meta)
                        try:
                            dt = email.utils.parsedate_to_datetime(h.get("Date")).astimezone().isoformat()
                        except Exception:
                            dt = ""
                        cur = {"uid": int(um.group(1)) if um else 0,
                               "seen": bool(fl and "\\Seen" in fl.group(1)),
                               "flagged": bool(fl and "\\Flagged" in fl.group(1)),
                               "answered": bool(fl and "\\Answered" in fl.group(1)),
                               "size": int(sz.group(1)) if sz else 0,
                               "attach": bool(re.search(r'"attachment\b', meta, re.I)),
                               "from": addr_list(h.get("From"))[:1],
                               "to": addr_list(h.get("To"))[:3],
                               "subject": hdr(h.get("Subject")) or "(senza oggetto)",
                               "date": dt}
                        rows.append(cur)
            rows.sort(key=lambda r: r["uid"], reverse=True)
            return {"folder": folder or "INBOX", "rows": rows, "unseen": unseen,
                    "more": bool(uids) and bool(page) and uids[0] < page[0], "total": len(uids)}
        finally:
            try:
                M.logout()
            except Exception:
                pass


def fetch_raw(M, uid):
    typ, data = M.uid("FETCH", str(int(uid)), "(BODY.PEEK[])")
    for part in data or []:
        if isinstance(part, tuple):
            return part[1]
    raise MailError("Messaggio non trovato (forse è stato spostato o eliminato).")


def walk_parts(msg):
    text, html, atts = None, None, []
    for part in msg.walk():
        if part.is_multipart():
            continue
        ctype = part.get_content_type()
        disp = (part.get_content_disposition() or "").lower()
        fname = part.get_filename()
        if fname or disp == "attachment" or (disp == "inline" and not ctype.startswith("text/")):
            payload = part.get_payload(decode=True) or b""
            atts.append({"name": hdr(fname) or "allegato", "ctype": ctype, "size": len(payload),
                         "cid": (part.get("Content-ID") or "").strip("<>"), "part": part})
            continue
        if ctype == "text/plain" and text is None:
            try:
                text = part.get_content()
            except Exception:
                text = (part.get_payload(decode=True) or b"").decode("latin-1", "replace")
        elif ctype == "text/html" and html is None:
            try:
                html = part.get_content()
            except Exception:
                html = (part.get_payload(decode=True) or b"").decode("latin-1", "replace")
    return text, html, atts


def inline_cids(html, atts):
    for a in atts:
        if a["cid"] and a["ctype"].startswith("image/") and a["size"] < 3_000_000:
            data = base64.b64encode(a["part"].get_payload(decode=True) or b"").decode()
            html = html.replace("cid:" + a["cid"], f"data:{a['ctype']};base64,{data}")
    return html


def mail_get(conf, folder, uid, mark_seen=True):
    with MAIL_LOCK:
        M = imap_open(conf)
        try:
            name = resolve_folder(M, folder)
            M.select(q(name), readonly=not mark_seen)
            raw = fetch_raw(M, uid)
            if mark_seen:
                try:
                    M.uid("STORE", str(int(uid)), "+FLAGS", "(\\Seen)")
                except Exception:
                    pass
        finally:
            try:
                M.logout()
            except Exception:
                pass
    msg = email.message_from_bytes(raw, policy=email.policy.default)
    text, html, atts = walk_parts(msg)
    if html:
        html = inline_cids(html, atts)
    try:
        dt = email.utils.parsedate_to_datetime(msg.get("Date")).astimezone().isoformat()
    except Exception:
        dt = ""
    return {"uid": int(uid), "folder": folder, "subject": hdr(msg.get("Subject")) or "(senza oggetto)",
            "from": addr_list(msg.get("From")), "to": addr_list(msg.get("To")), "cc": addr_list(msg.get("Cc")),
            "reply_to": addr_list(msg.get("Reply-To")), "date": dt,
            "message_id": (msg.get("Message-ID") or "").strip(), "references": (msg.get("References") or "").strip(),
            "text": text or "", "html": html or "",
            "attachments": [{"i": i, "name": a["name"], "ctype": a["ctype"], "size": a["size"]}
                            for i, a in enumerate(atts) if not (a["cid"] and html and ("cid:" + a["cid"]) not in (html or ""))]}


def mail_attachment(conf, folder, uid, i):
    with MAIL_LOCK:
        M = imap_open(conf)
        try:
            M.select(q(resolve_folder(M, folder)), readonly=True)
            raw = fetch_raw(M, uid)
        finally:
            try:
                M.logout()
            except Exception:
                pass
    msg = email.message_from_bytes(raw, policy=email.policy.default)
    _, _, atts = walk_parts(msg)
    if not 0 <= int(i) < len(atts):
        raise MailError("Allegato non trovato.")
    a = atts[int(i)]
    return a["name"], a["ctype"], a["part"].get_payload(decode=True) or b""


def mail_set_flag(conf, folder, uid, flag, on):
    with MAIL_LOCK:
        M = imap_open(conf)
        try:
            M.select(q(resolve_folder(M, folder)))
            M.uid("STORE", str(int(uid)), "+FLAGS" if on else "-FLAGS", f"({flag})")
        finally:
            try:
                M.logout()
            except Exception:
                pass


def mail_trash(conf, folder, uid):
    with MAIL_LOCK:
        M = imap_open(conf)
        try:
            src = resolve_folder(M, folder)
            trash = find_folder(M, "trash")
            if not trash:
                raise MailError("Non trovo la cartella Cestino sul server.")
            if trash == src:
                raise MailError("Il messaggio è già nel cestino.")
            M.select(q(src))
            u = str(int(uid))
            caps = [c.decode() if isinstance(c, bytes) else c for c in (M.capabilities or ())]
            if "MOVE" in caps:
                typ, _ = M.uid("MOVE", u, q(trash))
                if typ != "OK":
                    raise MailError("Spostamento nel cestino non riuscito.")
            else:
                typ, _ = M.uid("COPY", u, q(trash))
                if typ != "OK":
                    raise MailError("Spostamento nel cestino non riuscito.")
                M.uid("STORE", u, "+FLAGS", "(\\Deleted)")
                if "UIDPLUS" in caps:
                    M.uid("EXPUNGE", u)
                else:
                    M.expunge()
        finally:
            try:
                M.logout()
            except Exception:
                pass


def clean_addrs(v):
    out = []
    for n, a in email.utils.getaddresses([str(v or "")]):
        a = a.strip()
        if not a:
            continue
        if not re.fullmatch(r"[^@\s<>,;\"]+@[^@\s<>,;\"]+\.[^@\s<>,;\"]+", a):
            raise MailError(f"Indirizzo non valido: {a}")
        out.append(email.utils.formataddr((n, a)) if n else a)
    return out


def smtp_open(host, port, timeout):
    # 587/25: si parte in chiaro e si passa a TLS; le altre porte (465) sono già cifrate
    if port in (25, 587, 2525):
        S = smtplib.SMTP(host, port, timeout=timeout)
        S.starttls(context=SSL_CTX)
        return S
    return smtplib.SMTP_SSL(host, port, context=SSL_CTX, timeout=timeout)


def http_bytes(url, limit=20 * 1024 * 1024):
    if not str(url).startswith("https://"):
        raise MailError("Indirizzo del PDF non valido.")
    req = urllib.request.Request(url, headers={"User-Agent": "Quadro"})
    with urllib.request.urlopen(req, timeout=60, context=SSL_CTX) as r:
        raw = r.read(limit + 1)
    if len(raw) > limit:
        raise MailError("File troppo grande.")
    return raw


def fic_doc_files(conf, doc_id, pdf=True, att=False, name=""):
    """PDF (e allegato) di un documento di Fatture in Cloud, scaricati dal server."""
    if not conf.get("token") or not conf.get("company_id"):
        raise MailError("Fatture in Cloud non collegato.")
    d = (fic_get(conf, f"/c/{conf['company_id']}/issued_documents/{int(doc_id)}", {"fieldset": "detailed"}) or {}).get("data") or {}
    base = re.sub(r"[^\w.\- ]", "_", str(name or "").strip())[:80] or f"Documento_{d.get('number', '')}{d.get('numeration') or ''}"
    out = []
    if pdf:
        if not d.get("url"):
            raise MailError("Fatture in Cloud non ha ancora il PDF di questo documento.")
        out.append((base + ".pdf", "application/pdf", http_bytes(d["url"])))
    if att and d.get("attachment_url"):
        raw = http_bytes(d["attachment_url"])
        ext = "pdf" if raw[:4] == b"%PDF" else ("png" if raw[:4] == b"\x89PNG" else "jpg")
        out.append((base + "_allegato." + ext, {"pdf": "application/pdf", "png": "image/png"}.get(ext, "image/jpeg"), raw))
    return out


def mail_send(conf, data):
    c = mail_conf(conf)
    if not mail_ready(conf):
        raise MailError("Mail non configurata: inserisci indirizzo e password in Impostazioni.")
    to = clean_addrs(data.get("to"))
    cc = clean_addrs(data.get("cc"))
    if not to:
        raise MailError("Manca il destinatario.")
    subj = str(data.get("subject") or "").replace("\r", " ").replace("\n", " ").strip()
    body = str(data.get("body") or "")
    msg = EmailMessage()
    msg["From"] = email.utils.formataddr((c.get("mail_name") or "", c["mail_user"]))
    msg["To"] = ", ".join(to)
    if cc:
        msg["Cc"] = ", ".join(cc)
    msg["Subject"] = subj
    msg["Date"] = email.utils.formatdate(localtime=True)
    msg["Message-ID"] = email.utils.make_msgid(domain=c["mail_user"].split("@")[-1])
    irt = str(data.get("in_reply_to") or "").strip()
    if irt and re.fullmatch(r"<[^<>\s]+>", irt):
        msg["In-Reply-To"] = irt
        refs = " ".join(x for x in str(data.get("references") or "").split() if re.fullmatch(r"<[^<>\s]+>", x))
        msg["References"] = (refs + " " + irt).strip()
    msg.set_content(body)
    # allegati caricati dalla pagina
    for a in data.get("attachments") or []:
        try:
            raw = base64.b64decode(a.get("data") or "")
        except Exception:
            raise MailError("Allegato non leggibile.")
        ctype = str(a.get("ctype") or "application/octet-stream")
        mt, _, st = ctype.partition("/")
        msg.add_attachment(raw, maintype=mt or "application", subtype=st or "octet-stream",
                           filename=str(a.get("name") or "allegato"))
    # documenti di Fatture in Cloud (PDF scaricato qui, non dal telefono)
    for fd in data.get("fic_docs") or []:
        for name, ctype, raw in fic_doc_files(conf, fd.get("id"), bool(fd.get("pdf", True)), bool(fd.get("att")), fd.get("name")):
            mt, _, st = ctype.partition("/")
            msg.add_attachment(raw, maintype=mt, subtype=st, filename=name)
    # allegati del messaggio inoltrato
    fwd = data.get("forward")
    if fwd and fwd.get("uid"):
        for i in fwd.get("att") or []:
            name, ctype, raw = mail_attachment(conf, fwd.get("folder") or "INBOX", fwd["uid"], i)
            mt, _, st = ctype.partition("/")
            msg.add_attachment(raw, maintype=mt, subtype=st, filename=name)
    rcpts = [a for _, a in email.utils.getaddresses(to + cc)]
    host, port = c["mail_smtp_host"], int(c["mail_smtp_port"])
    try:
        S = smtp_open(host, port, 40)
        with S:
            S.login(c["mail_user"], c["mail_pass"])
            S.send_message(msg, from_addr=c["mail_user"], to_addrs=rcpts)
    except smtplib.SMTPAuthenticationError:
        raise MailError("Invio rifiutato: controlla indirizzo e password in Impostazioni.")
    except smtplib.SMTPRecipientsRefused:
        raise MailError("Il server ha rifiutato il destinatario.")
    except (OSError, smtplib.SMTPException) as e:
        raise MailError(f"Invio non riuscito ({host}): {e}")
    saved = False
    try:
        with MAIL_LOCK:
            M = imap_open(conf)
            try:
                sent = find_folder(M, "sent")
                if sent:
                    M.append(q(sent), "(\\Seen)", imaplib.Time2Internaldate(time.time()), msg.as_bytes())
                    saved = True
                reply = data.get("reply")
                if reply and reply.get("uid"):
                    M.select(q(resolve_folder(M, reply.get("folder") or "INBOX")))
                    M.uid("STORE", str(int(reply["uid"])), "+FLAGS", "(\\Answered)")
            finally:
                try:
                    M.logout()
                except Exception:
                    pass
    except Exception as e:
        sys.stderr.write(f"  [posta] copia in Inviata non riuscita: {e}\n")
    return {"ok": True, "saved": saved}


def mail_unseen(conf):
    with MAIL_LOCK:
        M = imap_open(conf)
        try:
            M.select("INBOX", readonly=True)
            typ, d = M.uid("SEARCH", "UNSEEN")
            return len((d[0] or b"").split()) if d else 0
        finally:
            try:
                M.logout()
            except Exception:
                pass


def mail_test(conf):
    with MAIL_LOCK:
        M = imap_open(conf)
        try:
            M.select("INBOX", readonly=True)
            typ, d = M.uid("SEARCH", "UNSEEN")
            unseen = len((d[0] or b"").split()) if d else 0
            sent, trash = find_folder(M, "sent"), find_folder(M, "trash")
        finally:
            try:
                M.logout()
            except Exception:
                pass
    c = mail_conf(conf)
    try:
        S = smtp_open(c["mail_smtp_host"], int(c["mail_smtp_port"]), 25)
        with S:
            S.login(c["mail_user"], c["mail_pass"])
        smtp_ok, smtp_err = True, ""
    except Exception as e:
        smtp_ok, smtp_err = False, str(e)
    return {"ok": True, "unseen": unseen, "sent_folder": sent or "", "trash_folder": trash or "",
            "smtp_ok": smtp_ok, "smtp_error": smtp_err}


def mail_new_messages(conf):
    """Mail nuove non lette arrivate dall'ultimo controllo (per le notifiche)."""
    with MAIL_LOCK:
        M = imap_open(conf)
        try:
            typ, d = M.select("INBOX", readonly=True)
            typ, uv = M.response("UIDVALIDITY")
            uidv = (uv[0].decode() if uv and uv[0] else "")
            typ, d = M.uid("SEARCH", "UNSEEN")
            uids = sorted(int(x) for x in (d[0] or b"").split()) if d else []
            last, last_v = int(conf.get("mail_last_uid") or 0), str(conf.get("mail_uidvalidity") or "")
            typ, alld = M.uid("SEARCH", "ALL")
            allu = [int(x) for x in (alld[0] or b"").split()] if alld else []
            top = max(allu) if allu else 0
            if not last or last_v != uidv:
                return [], top, uidv          # prima volta: non notifico la posta vecchia
            new = [u for u in uids if u > last][-5:]
            out = []
            if new:
                typ, data = M.uid("FETCH", ",".join(map(str, new)), "(BODY.PEEK[HEADER.FIELDS (FROM SUBJECT)])")
                for part in data or []:
                    if isinstance(part, tuple):
                        h = email.message_from_bytes(part[1], policy=email.policy.compat32)
                        fr = addr_list(h.get("From"))
                        who = (fr[0]["name"] or fr[0]["email"]) if fr else "?"
                        mu = re.search(rb"UID (\d+)", part[0] or b"")
                        out.append(("Quadro · Mail", who, hdr(h.get("Subject")) or "(senza oggetto)", f"mail:{int(mu.group(1))}" if mu else "tab:mail"))
            return out, max(top, last), uidv
        finally:
            try:
                M.logout()
            except Exception:
                pass


# ---------- dichiarazioni di conformità (salvate sul server) ---------------
DICO_DIR = os.path.join(CONF_DIR, "dico")


def dico_path(did):
    if not re.fullmatch(r"[a-z0-9]{6,40}", str(did or "")):
        raise ValueError("id non valido")
    return os.path.join(DICO_DIR, did + ".json")


DICO_PDF = os.path.join(CONF_DIR, "dico_pdf")


def dico_pdf_path(did):
    dico_path(did)      # controlla l'id
    return os.path.join(DICO_PDF, did + ".pdf")


def dico_list():
    out = []
    try:
        names = os.listdir(DICO_DIR)
    except OSError:
        return out
    for n in names:
        if not n.endswith(".json"):
            continue
        try:
            with open(os.path.join(DICO_DIR, n), encoding="utf-8") as f:
                d = json.load(f)
            out.append({k: d.get(k) for k in ("id", "committente", "proprietario", "via", "comune", "unita", "sub", "data", "descrizione", "updated", "client_id", "pdf")})
        except Exception:
            pass
    out.sort(key=lambda x: (x.get("data") or "", x.get("updated") or ""), reverse=True)
    return out


def dico_save(d):
    """Salva una DiCo. Con "pdf_b64" (v130) salva anche il PDF già fatto (firmato, fatto fuori da Quadro):
    da quel momento PDF, mail e WhatsApp usano quel file invece di rifarlo dai dati."""
    if not isinstance(d, dict):
        raise ValueError("dati non validi")
    did = d.get("id") or secrets.token_hex(8)
    d["id"] = did
    b64 = d.pop("pdf_b64", None)
    if b64:
        raw = off_pdf_bytes(b64)
        fp = dico_pdf_path(did)
        os.makedirs(DICO_PDF, exist_ok=True)
        tmp = fp + ".tmp"
        with open(tmp, "wb") as f:
            f.write(raw)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, fp)
        d["pdf"] = re.sub(r"[^\w.\- ]", "_", str(d.get("pdf_nome") or d.get("file") or "DiCo.pdf"))[:100] or "DiCo.pdf"
        if not d["pdf"].lower().endswith(".pdf"):
            d["pdf"] += ".pdf"
    elif d.get("pdf") and not os.path.exists(dico_pdf_path(did)):
        d["pdf"] = ""
    d.pop("pdf_nome", None)
    d["updated"] = datetime.now().isoformat(timespec="seconds")
    raw = json.dumps(d, ensure_ascii=False)
    if len(raw) > 400_000:
        raise ValueError("troppo grande")
    with LOCK:
        write_json(dico_path(did), d)
    return d


# ---- vecchio archivio "Preventivi PDF" (tolto nella v26): si ripulisce all'avvio ----
def prev_cleanup():
    import shutil
    shutil.rmtree(os.path.join(CONF_DIR, "preventivi"), ignore_errors=True)


# ---- cantieri (schede lavoro: documenti, ore, foto, materiale, note) --------
CANT_FILE = os.path.join(CONF_DIR, "cantieri.json")
CANT_FOTO = os.path.join(CONF_DIR, "cantieri_foto")
_ID = re.compile(r"[a-z0-9]{6,40}")


def cant_load():
    return read_json(CANT_FILE, [], list)


def cant_write(items):
    write_json(CANT_FILE, items)


def _clean_list(v, keys, limit=500):
    out = []
    for x in (v if isinstance(v, list) else [])[:limit]:
        if isinstance(x, dict):
            y = {k: x.get(k) for k in keys if k in x}
            y["id"] = x.get("id") if _ID.fullmatch(str(x.get("id") or "")) else secrets.token_hex(6)
            out.append(y)
    return out


def cant_save(d):
    if not isinstance(d, dict) or not str(d.get("nome") or "").strip():
        raise ValueError("manca il nome del cantiere")
    raw = json.dumps(d, ensure_ascii=False)
    if len(raw) > 500_000:
        raise ValueError("scheda troppo grande")
    with LOCK:
        items = cant_load()
        cid = d.get("id") if _ID.fullmatch(str(d.get("id") or "")) else secrets.token_hex(8)
        old = next((x for x in items if x.get("id") == cid), {})
        c = {"id": cid, "nome": str(d.get("nome")).strip()[:120], "cliente": str(d.get("cliente") or "")[:120],
             "client_id": d.get("client_id") if isinstance(d.get("client_id"), int) else None,
             "luogo": str(d.get("luogo") or "")[:160], "stato": d.get("stato") if d.get("stato") in ("in_corso", "attesa", "finito") else "in_corso",
             "inizio": str(d.get("inizio") or "")[:10], "dico_id": str(d.get("dico_id") or "")[:40],
             "docs": [int(x) for x in (d.get("docs") or []) if isinstance(x, int)][:200],
             "ore": _clean_list(d.get("ore"), ("data", "persone", "ore", "cosa")),
             "note": _clean_list(d.get("note"), ("data", "testo")),
             "materiale": _clean_list(d.get("materiale"), ("testo", "fatto")),
             "foto": old.get("foto", []),
             "updated": datetime.now().isoformat(timespec="seconds")}
        items = [x for x in items if x.get("id") != cid] + [c]
        cant_write(items)
    return c


def cant_delete(cid):
    import shutil
    with LOCK:
        cant_write([x for x in cant_load() if x.get("id") != cid])
    if _ID.fullmatch(str(cid or "")):
        shutil.rmtree(os.path.join(CANT_FOTO, cid), ignore_errors=True)


def cant_foto_path(cid, fid):
    if not _ID.fullmatch(str(cid or "")) or not _ID.fullmatch(str(fid or "")):
        raise ValueError("id non valido")
    return os.path.join(CANT_FOTO, cid, fid + ".jpg")


def cant_foto_add(cid, b64, nome):
    try:
        raw = base64.b64decode(str(b64 or ""), validate=True)
    except Exception:
        raise ValueError("foto non valida")
    if raw[:3] != b"\xff\xd8\xff" or len(raw) > 6_000_000:
        raise ValueError("foto non valida o troppo grande")
    with LOCK:
        items = cant_load()
        c = next((x for x in items if x.get("id") == cid), None)
        if not c:
            raise ValueError("cantiere non trovato")
        fid = secrets.token_hex(8)
        fp = cant_foto_path(cid, fid)
        os.makedirs(os.path.dirname(fp), exist_ok=True)
        with open(fp, "wb") as f:
            f.write(raw)
        c.setdefault("foto", []).append({"id": fid, "nome": str(nome or "")[:80], "data": date.today().isoformat()})
        cant_write(items)
    return c


def cant_foto_del(cid, fid):
    with LOCK:
        items = cant_load()
        c = next((x for x in items if x.get("id") == cid), None)
        if not c:
            raise ValueError("cantiere non trovato")
        c["foto"] = [x for x in c.get("foto", []) if x.get("id") != fid]
        cant_write(items)
    try:
        os.remove(cant_foto_path(cid, fid))
    except (OSError, ValueError):
        pass
    return c


# ---- offerte fornitori (archivio delle offerte ricevute, con il PDF) -------
OFF_FILE = os.path.join(CONF_DIR, "offerte.json")
OFF_PDF = os.path.join(CONF_DIR, "offerte_pdf")
OFF_STATI = ("attesa", "accettata", "scartata")


def off_load():
    return read_json(OFF_FILE, [], list)


def off_pdf_path(oid):
    if not _ID.fullmatch(str(oid or "")):
        raise ValueError("id non valido")
    return os.path.join(OFF_PDF, oid + ".pdf")


def off_pdf_bytes(b64):
    s = str(b64 or "")
    if s.startswith("data:"):
        s = s.split(",", 1)[-1]
    try:
        raw = base64.b64decode(s, validate=True)
    except Exception:
        raise ValueError("PDF non valido")
    if raw[:5] != b"%PDF-" or len(raw) > 15_000_000:
        raise ValueError("il file non è un PDF o è troppo grande (max 15 MB)")
    return raw


def _iso_day(v):
    v = str(v or "").strip()
    m = re.fullmatch(r"(\d{1,2})/(\d{1,2})/(\d{2}|\d{4})", v)
    if m:
        y = int(m[3]) + (2000 if len(m[3]) == 2 else 0)
        return f"{y}-{int(m[2]):02d}-{int(m[1]):02d}"
    return v[:10] if re.fullmatch(r"\d{4}-\d{2}-\d{2}", v[:10]) else ""


def off_save(d):
    """Crea o aggiorna un'offerta. Se c'è "pdf_b64" salva anche il file ("pdf" è solo il nome del file salvato)."""
    if not isinstance(d, dict) or not str(d.get("fornitore") or "").strip():
        raise ValueError("manca il fornitore")
    raw = off_pdf_bytes(d["pdf_b64"]) if d.get("pdf_b64") else None
    with LOCK:
        items = off_load()
        oid = d.get("id") if _ID.fullmatch(str(d.get("id") or "")) else secrets.token_hex(8)
        old = next((x for x in items if x.get("id") == oid), {})
        righe = []
        for r in (d.get("righe") if isinstance(d.get("righe"), list) else [])[:200]:
            if isinstance(r, dict):
                righe.append({"codice": str(r.get("codice") or "")[:40], "descrizione": str(r.get("descrizione") or "")[:200],
                              "qta": _num(r.get("qta")), "importo": _num(r.get("importo"))})
        o = {"id": oid, "fornitore": str(d.get("fornitore")).strip()[:120], "numero": str(d.get("numero") or "")[:40],
             "data": _iso_day(d.get("data")) or date.today().isoformat(), "validita": _iso_day(d.get("validita")),
             "oggetto": str(d.get("oggetto") or "")[:200], "per": str(d.get("per") or "")[:120],
             "importo": _num(d.get("importo")), "stato": d.get("stato") if d.get("stato") in OFF_STATI else (old.get("stato") or "attesa"),
             "pagamento": str(d.get("pagamento") or "")[:120], "note": str(d.get("note") or "")[:1000],
             "righe": righe if "righe" in d else old.get("righe", []),
             "pdf": old.get("pdf", ""), "creata": old.get("creata") or datetime.now().isoformat(timespec="seconds"),
             "updated": datetime.now().isoformat(timespec="seconds")}
        if raw:
            fp = off_pdf_path(oid)
            os.makedirs(OFF_PDF, exist_ok=True)
            tmp = fp + ".tmp"
            with open(tmp, "wb") as f:
                f.write(raw)
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp, fp)
            o["pdf"] = re.sub(r"[^\w.\- ]", "_", str(d.get("pdf_nome") or "offerta.pdf"))[:100] or "offerta.pdf"
        write_json(OFF_FILE, [x for x in items if x.get("id") != oid] + [o])
    return o


def off_delete(oid):
    with LOCK:
        write_json(OFF_FILE, [x for x in off_load() if x.get("id") != oid])
    try:
        os.remove(off_pdf_path(oid))
    except (OSError, ValueError):
        pass


# ---- preventivi PGE (PDF nel formato classico, fuori da Fatture in Cloud) ---
PREV_FILE = os.path.join(CONF_DIR, "preventivi_pge.json")
PREV_PDF = os.path.join(CONF_DIR, "preventivi_pdf")
PREV_STATI = ("attesa", "accettato", "rifiutato")


def prev_load():
    return read_json(PREV_FILE, [], list)


def prev_pdf_path(pid):
    if not _ID.fullmatch(str(pid or "")):
        raise ValueError("id non valido")
    return os.path.join(PREV_PDF, pid + ".pdf")


def prev_save(d):
    """Crea o aggiorna un preventivo PGE. Con "pdf_b64" salva il PDF; "dati" = file di origine (per rifarlo uguale).
    Senza id, se c'è già un preventivo con stesso cliente e titolo lo sostituisce (nuova versione)."""
    if not isinstance(d, dict) or not str(d.get("cliente") or "").strip():
        raise ValueError("manca il cliente")
    raw = off_pdf_bytes(d["pdf_b64"]) if d.get("pdf_b64") else None
    with LOCK:
        items = prev_load()
        cli, tit = str(d.get("cliente")).strip()[:120], str(d.get("titolo") or "").strip()[:200]
        pid = d.get("id") if _ID.fullmatch(str(d.get("id") or "")) else None
        if not pid and not d.get("nuovo"):
            same = [x for x in items if x.get("cliente", "").lower() == cli.lower() and x.get("titolo", "").lower() == tit.lower()]
            pid = same[0]["id"] if same else None
        pid = pid or secrets.token_hex(8)
        old = next((x for x in items if x.get("id") == pid), {})
        if not raw and not old.get("pdf"):
            raise ValueError("manca il PDF")
        now = datetime.now().isoformat(timespec="seconds")
        o = {"id": pid, "cliente": cli, "titolo": tit, "luogo": str(d.get("luogo") or old.get("luogo") or "")[:120],
             "data": _iso_day(d.get("data")) or old.get("data") or date.today().isoformat(),
             "importo": _num(d.get("importo")) if d.get("importo") not in (None, "") else old.get("importo", 0),
             "stato": d.get("stato") if d.get("stato") in PREV_STATI else (old.get("stato") or "attesa"),
             "note": str(d.get("note") if d.get("note") is not None else old.get("note", ""))[:1000],
             "pdf": old.get("pdf", ""), "dati": d.get("dati") if isinstance(d.get("dati"), dict) else old.get("dati"),
             "versione": (old.get("versione") or 0) + (1 if raw else 0) or 1,
             "fic_id": old.get("fic_id"), "fic_num": old.get("fic_num"), "fic_ver": old.get("fic_ver"),
             "creato": old.get("creato") or now, "updated": now}
        if raw:
            fp = prev_pdf_path(pid)
            os.makedirs(PREV_PDF, exist_ok=True)
            tmp = fp + ".tmp"
            with open(tmp, "wb") as f:
                f.write(raw)
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp, fp)
            o["pdf"] = re.sub(r"[^\w.\- ]", "_", str(d.get("pdf_nome") or f"Preventivo {cli}.pdf"))[:100] or "preventivo.pdf"
        write_json(PREV_FILE, [x for x in items if x.get("id") != pid] + [o])
    return {k: v for k, v in o.items() if k != "dati"}


def prev_fic(conf, pid):
    """Crea (o aggiorna, se già fatto) il preventivo in Fatture in Cloud dai dati del preventivo PGE."""
    o = next((x for x in prev_load() if x.get("id") == pid), None)
    if not o:
        raise ValueError("preventivo non trovato")
    d = o.get("dati")
    if not isinstance(d, dict) or not d.get("sezioni"):
        raise ValueError("questo preventivo non ha le voci (è un PDF caricato a mano): in Fatture in Cloud va fatto a mano")
    note = list(d.get("note") or [])
    for v in d.get("opzioni") or []:
        um = f"/{v['um']}" if v.get("um") else ""
        note.append(f"Opzione (non compresa nel totale): {v.get('titolo', '')} {money_it(float(v.get('prezzo') or 0))}{um}")
    if o.get("fic_id"):
        try:
            r = inbox_modify(conf, {"id": o["fic_id"], "sezioni": d["sezioni"], "note": note, "modello": "PGE Preventivi"})
        except Exception as e:      # documento cancellato in FiC: lo rifaccio nuovo
            if "non trovato" not in str(e) and getattr(e, "code", 0) != 404:
                raise
            r = None
        if r:
            with LOCK:
                items = prev_load()
                for x in items:
                    if x.get("id") == pid:
                        x["fic_ver"] = o.get("versione")
                write_json(PREV_FILE, items)
            return {"fic_id": r["id"], "fic_num": r["number"], "nuovo": False}
    src = dict(d, tipo="Preventivo", documento="quote", cliente=o["cliente"], note=note)
    src.pop("da_fatturare", None)
    r = inbox_import(conf, src)
    with LOCK:
        items = prev_load()
        for x in items:
            if x.get("id") == pid:
                x.update(fic_id=r["id"], fic_num=r["number"], fic_ver=o.get("versione"))
        write_json(PREV_FILE, items)
    return {"fic_id": r["id"], "fic_num": r["number"], "nuovo": True, "client_created": r.get("client_created")}


def prev_delete(pid):
    with LOCK:
        write_json(PREV_FILE, [x for x in prev_load() if x.get("id") != pid])
    try:
        os.remove(prev_pdf_path(pid))
    except (OSError, ValueError):
        pass


# ---- promemoria ----------------------------------------------------------
MEMO_FILE = os.path.join(CONF_DIR, "promemoria.json")
MEMO_GROUPS = ("cantiere", "ufficio")
MEMO_CATS = ("", "contabilita", "fatture", "preventivi", "dico", "altro")


def memo_load():
    return read_json(MEMO_FILE, [], list)


def merge_list(current, items, base_ids):
    """Unisce le modifiche di un dispositivo con quelle fatte nel frattempo da un altro.
    base_ids = voci che il dispositivo aveva quando ha caricato l'elenco (None = vecchia app: vince l'elenco mandato)."""
    if not isinstance(base_ids, list):
        return items
    base = {str(x) for x in base_ids}
    sent = {str(it.get("id")) for it in items if isinstance(it, dict) and it.get("id")}
    extra = [x for x in current if str(x.get("id")) not in sent and str(x.get("id")) not in base]
    return list(items) + extra


def memo_save(items, base_ids=None):
    if not isinstance(items, list) or len(items) > 3000:
        raise ValueError("elenco non valido")
    out = []
    for it in items:
        if not isinstance(it, dict):
            raise ValueError("voce non valida")
        text = str(it.get("text") or "").strip()[:400]
        if not text:
            continue
        iid = str(it.get("id") or "")
        if not re.fullmatch(r"[a-z0-9]{6,40}", iid):
            iid = secrets.token_hex(6)
        date_s = str(it.get("date") or "")
        if date_s and not re.fullmatch(r"\d{4}-\d{2}-\d{2}", date_s):
            date_s = ""
        out.append({"id": iid, "text": text,
                    "group": it.get("group") if it.get("group") in MEMO_GROUPS else "cantiere",
                    "cat": it.get("cat") if it.get("cat") in MEMO_CATS else "",
                    "date": date_s, "done": bool(it.get("done")),
                    "created": str(it.get("created") or datetime.now().isoformat(timespec="seconds"))[:19],
                    "done_at": str(it.get("done_at") or "")[:19]})
    with LOCK:
        out = merge_list(memo_load(), out, base_ids)
        write_json(MEMO_FILE, out)
    return out


# ---- contabilità aperte (lavori fatti, ancora da fatturare) ------------------
APERTE_FILE = os.path.join(CONF_DIR, "aperte.json")
APERTE_IVA = ("22", "10", "4", "sub", "fin")


def aperte_load():
    return read_json(APERTE_FILE, [], list)


def _num(v):
    if isinstance(v, str):
        v = v.replace("€", "").replace(" ", "")
        if "," in v:
            v = v.replace(".", "").replace(",", ".")
    try:
        return round(float(v), 2)
    except (TypeError, ValueError):
        return 0.0


def aperta_clean(it):
    if not isinstance(it, dict):
        raise ValueError("voce non valida")
    cliente = str(it.get("cliente") or "").strip()[:120]
    if not cliente:
        return None
    iid = str(it.get("id") or "")
    if not re.fullmatch(r"[a-z0-9]{6,40}", iid):
        iid = secrets.token_hex(6)
    d = str(it.get("data") or "")
    m = re.fullmatch(r"(\d{1,2})/(\d{1,2})/(\d{4})", d.strip())
    if m:
        d = f"{m[3]}-{int(m[2]):02d}-{int(m[1]):02d}"
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", d):
        d = date.today().isoformat()
    iva = str(it.get("iva") or "22").strip().lower().replace("%", "")
    if iva not in APERTE_IVA:
        iva = "22"
    cid = it.get("client_id")
    return {"id": iid, "cliente": cliente, "client_id": int(cid) if str(cid or "").isdigit() else None,
            "lavoro": str(it.get("lavoro") or "").strip()[:400], "data": d,
            "importo": _num(it.get("importo")), "iva": iva, "note": str(it.get("note") or "").strip()[:600],
            "doc_id": int(it["doc_id"]) if str(it.get("doc_id") or "").isdigit() else None,
            "doc_type": str(it.get("doc_type") or "")[:20], "doc_num": str(it.get("doc_num") or "")[:40],
            "doc_gone": bool(it.get("doc_gone")),
            "fatturata": bool(it.get("fatturata")), "fattura": str(it.get("fattura") or "")[:60],
            "fatt_at": str(it.get("fatt_at") or "")[:19],
            "created": str(it.get("created") or datetime.now().isoformat(timespec="seconds"))[:19]}


def aperte_save(items, base_ids=None):
    if not isinstance(items, list) or len(items) > 5000:
        raise ValueError("elenco non valido")
    out = [x for x in (aperta_clean(it) for it in items) if x]
    with LOCK:
        out = merge_list(aperte_load(), out, base_ids)
        write_json(APERTE_FILE, out)
    return out


def aperte_add(new):
    """Aggiunge una o più voci (dalla casella di Claude)."""
    rows = [x for x in (aperta_clean(dict(it, id="")) for it in new) if x]
    if not rows:
        raise ValueError("manca il cliente")
    with LOCK:
        write_json(APERTE_FILE, aperte_load() + rows)
    return rows


# ---- agenda appuntamenti -------------------------------------------------
AGENDA_FILE = os.path.join(CONF_DIR, "agenda.json")
AGENDA_LOCK = threading.Lock()


def agenda_load():
    return read_json(AGENDA_FILE, [], list)


def agenda_write(items):
    write_json(AGENDA_FILE, items)


def agenda_save(items, base_ids=None):
    if not isinstance(items, list) or len(items) > 5000:
        raise ValueError("elenco non valido")
    with AGENDA_LOCK:
        old = {x.get("id"): x for x in agenda_load()}
        out = []
        for it in items:
            if not isinstance(it, dict):
                raise ValueError("voce non valida")
            text = str(it.get("text") or "").strip()[:300]
            d = str(it.get("date") or "")
            if not text or not re.fullmatch(r"\d{4}-\d{2}-\d{2}", d):
                continue
            t = str(it.get("time") or "")
            if t and not re.fullmatch(r"\d{2}:\d{2}", t):
                t = ""
            iid = str(it.get("id") or "")
            if not re.fullmatch(r"[a-z0-9]{6,40}", iid):
                iid = secrets.token_hex(6)
            try:
                avv = int(it.get("avviso") or 0)
            except (TypeError, ValueError):
                avv = 0
            prev = old.get(iid) or {}
            out.append({"id": iid, "text": text, "date": d, "time": t,
                        "place": str(it.get("place") or "").strip()[:200],
                        "note": str(it.get("note") or "").strip()[:1000],
                        "avviso": avv if avv in (0, 15, 30, 60, 120, 1440) else 0,
                        "notified": prev.get("notified", "")})
        out = merge_list(list(old.values()), out, base_ids)
        agenda_write(out)
    return out


def agenda_tick(conf):
    """Avvisi prima degli appuntamenti e riepilogo del giorno alle 7."""
    now = datetime.now()
    today = now.date().isoformat()
    with AGENDA_LOCK:
        items = agenda_load()
        changed = False
        for x in items:
            if not x.get("avviso") or not x.get("time"):
                continue
            key = f"{x['date']} {x['time']} {x['avviso']}"
            if x.get("notified") == key:
                continue
            try:
                start = datetime.strptime(f"{x['date']} {x['time']}", "%Y-%m-%d %H:%M")
            except ValueError:
                continue
            if start - timedelta(minutes=x["avviso"]) <= now <= start + timedelta(minutes=5):
                where = f" · {x['place']}" if x.get("place") else ""
                when = "domani" if start.date() != now.date() else "oggi"
                notify("Quadro", "Appuntamento", f"{when} alle {x['time']}: {x['text']}{where}", kind="agenda", link=f"ag:{x.get('id') or ''}")
                x["notified"] = key
                changed = True
        if changed:
            agenda_write(items)
    if now.strftime("%H:%M") >= "07:00" and conf.get("last_agenda_day") != today:
        todays = sorted((x for x in items if x.get("date") == today), key=lambda x: x.get("time") or "99")
        if todays:
            body = "; ".join((f"{x['time']} " if x.get("time") else "") + x["text"] for x in todays[:6])
            notify("Quadro", f"Oggi {len(todays)} appuntament{'o' if len(todays) == 1 else 'i'}", body, kind="agenda",
                   link=f"ag:{todays[0].get('id') or ''}" if len(todays) == 1 else "tab:ag")
        conf_set(last_agenda_day=today)


def notifier_loop():
    if not load_conf().get("notify_late_from"):
        conf_set(notify_late_from="2026-12-12")
    last_inbox = 0.0
    last_sdi = 0.0
    last_mail = 0.0
    while True:
        STATE["beat"] = time.time()
        try:
            snapshot_daily()
        except Exception as e:
            log_err("copie", e)
        try:
            conf = load_conf()
            if mail_ready(conf) and conf.get("mail_notify", True) and time.time() - last_mail > 120:
                last_mail = time.time()
                try:
                    msgs, top, uidv = mail_new_messages(conf)
                    for m in msgs:
                        notify_m(m)
                    if top != conf.get("mail_last_uid") or uidv != conf.get("mail_uidvalidity"):
                        conf_set(mail_last_uid=top, mail_uidvalidity=uidv)
                except Exception as e:
                    log_err("posta", e)
                conf = load_conf()
            try:
                agenda_tick(conf)
            except Exception as e:
                log_err("agenda", e)
            conf = load_conf()
            if inbox_ready(conf) and time.time() - STATE.get("offsite_try", 0) > 3600:
                try:
                    if offsite_backup(conf) is not None:
                        STATE.pop("offsite_err", None)
                except Exception as e:
                    STATE["offsite_try"] = time.time()
                    STATE["offsite_err"] = str(e)[:200]
                    log_err("backup Dropbox", e)
                conf = load_conf()
            if inbox_ready(conf) and conf.get("inbox_on", True) and time.time() - last_inbox > 60:
                last_inbox = time.time()
                try:
                    inbox_tick(conf)
                except Exception as e:
                    log_err("casella", e)
            conf = load_conf()
            if conf.get("token") and conf.get("company_id"):
                now = datetime.now()
                hhmm = (conf.get("notify_time") or "08:30")
                if conf.get("notify_on", True) and now.weekday() < 5 and now.strftime("%H:%M") >= hhmm and conf.get("last_daily") != now.date().isoformat():
                    msgs = daily_messages(conf)
                    for m in msgs:
                        notify_m(m)
                    conf_set(last_daily=now.date().isoformat())
                if kind_on("ricevute", conf) and time.time() - STATE.get("einv_t", 0) > 900:
                    STATE["einv_t"] = time.time()
                    try:
                        emsgs, ekeys = einv_messages(conf)
                        for m in emsgs:
                            notify_m(m)
                        if ekeys is not None:
                            conf_set(einv_seen=ekeys)
                    except Exception as e:
                        log_err("fatture ricevute", e)
                if time.time() - STATE.get("listino_t", 0) > 6 * 3600 and os.path.exists(LISTINO_FILE):
                    STATE["listino_t"] = time.time()      # nuove fatture dei fornitori già nel listino: aggiorno da solo
                    for forn in listino_load().get("fornitori") or []:
                        if not listino_import_bg(conf, fornitore=forn, dal=(date.today() - timedelta(days=60)).isoformat()):
                            break
                if kind_on("sdi_invio", conf) and time.time() - STATE.get("sdi_todo_t", 0) > 1800:
                    STATE["sdi_todo_t"] = time.time()
                    try:
                        for m in sdi_unsent_messages(conf):
                            notify_m(m)
                    except Exception as e:
                        log_err("fatture da inviare", e)
                if conf.get("notify_sdi", True) and time.time() - last_sdi > 1800:
                    last_sdi = time.time()
                    msgs, new = sdi_messages(conf)
                    for m in msgs[:5]:
                        notify_m(m)
                    if new:
                        with CONF_LOCK:
                            old = load_conf().get("sdi_notified") or []
                            conf_set(sdi_notified=(list(old) + new)[-300:])
        except Exception as e:
            log_err("notifiche", e)
        time.sleep(60)


def self_update_watch():
    """Se server.py viene aggiornato, l'app si riavvia da sola con la versione nuova."""
    me = os.path.abspath(__file__)
    try:
        start = os.path.getmtime(me)
    except OSError:
        return
    while True:
        time.sleep(5)
        try:
            if os.path.getmtime(me) != start:
                time.sleep(2)  # lascia finire la copia del file
                compile(open(me, encoding="utf-8").read(), me, "exec")
                sys.stderr.write("  Aggiornamento trovato: riavvio.\n")
                os.execv(sys.executable, [sys.executable, me] + sys.argv[1:])
        except SyntaxError:
            start = os.path.getmtime(me)
        except Exception:
            pass


# ---- aggiornamenti da GitHub ---------------------------------------------
UPDATE_URL = os.environ.get("PGE_UPDATE_URL", "https://raw.githubusercontent.com/giorgiopasto86/quadro-ha/main/quadro")
UPDATE_DIR = os.path.join(CONF_DIR, "app")
UPDATE_FILES = ("server.py", "index.html", "manifest.json", "icon.png", "logo.png")
_upd = {"t": 0, "info": None}


UPDATE_REPO = os.environ.get("PGE_UPDATE_REPO", "giorgiopasto86/quadro-ha")


def update_base():
    """Indirizzo dei file all'ultima modifica (per commit: niente copie vecchie in cache)."""
    if os.environ.get("PGE_UPDATE_URL"):
        return UPDATE_URL
    try:
        req = urllib.request.Request(f"https://api.github.com/repos/{UPDATE_REPO}/commits/main",
                                     headers={"User-Agent": "Quadro", "Accept": "application/vnd.github.sha"})
        with urllib.request.urlopen(req, timeout=20, context=ssl_context()) as r:
            sha = r.read().decode().strip()
        if re.fullmatch(r"[0-9a-f]{40}", sha):
            return f"https://raw.githubusercontent.com/{UPDATE_REPO}/{sha}/quadro"
    except Exception:
        pass
    return UPDATE_URL


def update_fetch(name, base=None):
    req = urllib.request.Request((base or UPDATE_URL) + "/app/" + name,
                                 headers={"User-Agent": "Quadro", "Cache-Control": "no-cache"})
    with urllib.request.urlopen(req, timeout=30, context=ssl_context()) as r:
        return r.read()


def update_check(force=False):
    if not (ADDON or ONLINE):
        return {"available": False, "current": VERSION, "error": "aggiornamenti solo su Home Assistant o sul server"}
    if force or time.time() - _upd["t"] > 6 * 3600 or not _upd["info"]:
        try:
            info = json.loads(update_fetch("version.json", update_base()).decode())
            _upd["info"] = info
            _upd["err"] = None
        except Exception as e:
            _upd["err"] = f"non riesco a controllare: {e}"
        _upd["t"] = time.time()
    info = _upd["info"] or {}
    latest = int(info.get("version") or 0)
    return {"available": latest > VERSION, "current": VERSION, "latest": latest or None,
            "notes": str(info.get("notes") or "")[:500], "error": _upd.get("err")}


def update_apply():
    if not (ADDON or ONLINE):
        raise ValueError("aggiornamenti solo su Home Assistant o sul server")
    base = update_base()
    info = json.loads(update_fetch("version.json", base).decode())
    latest = int(info.get("version") or 0)
    if latest <= VERSION:
        raise ValueError("sei già all'ultima versione")
    hashes = info.get("sha256") or {}
    tmp = UPDATE_DIR + ".new"
    if os.path.isdir(tmp):
        for n in os.listdir(tmp):
            os.remove(os.path.join(tmp, n))
    else:
        os.makedirs(tmp)
    for name in UPDATE_FILES:
        data = update_fetch(name, base)
        if hashlib.sha256(data).hexdigest() != hashes.get(name):
            raise ValueError(f"file {name} non integro, aggiornamento annullato")
        with open(os.path.join(tmp, name), "wb") as f:
            f.write(data)
    src = open(os.path.join(tmp, "server.py"), encoding="utf-8").read()
    compile(src, "server.py", "exec")
    if f"VERSION = {latest}\n" not in src:
        raise ValueError("versione del file non coerente")
    update_preflight(tmp)
    old = UPDATE_DIR + ".old"
    if os.path.isdir(old):
        import shutil
        shutil.rmtree(old, ignore_errors=True)
    if os.path.isdir(UPDATE_DIR):
        os.rename(UPDATE_DIR, old)
    os.rename(tmp, UPDATE_DIR)
    return latest


def update_restart():
    print("Aggiornamento installato, riavvio Quadro")
    sys.stdout.flush()
    os.execv(sys.executable, [sys.executable, "-u", os.path.join(UPDATE_DIR, "server.py")])


def update_watch():
    time.sleep(60)
    notified = 0
    while True:
        try:
            r = update_check(force=True)
            if r.get("available") and r.get("latest") != notified:
                notified = r["latest"]
                notify("Quadro", "Aggiornamento", "C'è una nuova versione di Quadro: aprila e vai in Impostazioni > Aggiorna.", kind="aggiornamenti", link="tab:set")
        except Exception:
            pass
        time.sleep(6 * 3600)


# ---- copie giornaliere dei dati (storico degli ultimi 30 giorni) -----------------
STORICO_DIR = os.path.join(CONF_DIR, "storico")
STORICO_FILES = {"promemoria": "promemoria.json", "agenda": "agenda.json", "cantieri": "cantieri.json", "aperte": "aperte.json", "offerte": "offerte.json", "preventivi": "preventivi_pge.json"}
STORICO_KEEP = 30


def snapshot_now(tag):
    import shutil
    d = os.path.join(STORICO_DIR, tag)
    os.makedirs(d, exist_ok=True)
    for name in ("config.json", "promemoria.json", "agenda.json", "cantieri.json", "aperte.json", "offerte.json", "preventivi_pge.json", "dico_firma.json"):
        src = os.path.join(CONF_DIR, name)
        if os.path.exists(src) and _parse_ok(src):
            shutil.copy2(src, os.path.join(d, name))
    if os.path.isdir(DICO_DIR):
        dd = os.path.join(d, "dico")
        os.makedirs(dd, exist_ok=True)
        for n in os.listdir(DICO_DIR):
            if n.endswith(".json"):
                shutil.copy2(os.path.join(DICO_DIR, n), os.path.join(dd, n))
    try:
        os.chmod(os.path.join(d, "config.json"), 0o600)
    except OSError:
        pass
    return d


def snapshot_list():
    try:
        return sorted((n for n in os.listdir(STORICO_DIR) if re.fullmatch(r"\d{4}-\d{2}-\d{2}(-prima-ripristino-\d{6})?", n)), reverse=True)
    except OSError:
        return []


def snapshot_daily():
    today = date.today().isoformat()
    if STATE.get("snap") == today:
        return
    if not os.path.isdir(os.path.join(STORICO_DIR, today)):
        snapshot_now(today)
    import shutil
    days = [n for n in snapshot_list() if len(n) == 10]
    for old in days[STORICO_KEEP:]:
        shutil.rmtree(os.path.join(STORICO_DIR, old), ignore_errors=True)
    for n in snapshot_list():
        if len(n) > 10 and n[:10] < (date.today() - timedelta(days=STORICO_KEEP)).isoformat():
            shutil.rmtree(os.path.join(STORICO_DIR, n), ignore_errors=True)
    STATE["snap"] = today


BACKUP_KEEP = 30
BACKUP_SKIP = ("app", "app.old", "app.new", "storico")
BACKUP_SECRET_FILES = {"config.json": ("token", "secret", "password", "mail_pass", "dbx_key", "dbx_secret", "dbx_refresh"),
                       "push.json": ("d",), "options.json": ("token", "password", "app_password")}


def offsite_backup(conf, force=False):
    """Copia di tutti i dati di Quadro nella cartella /backup di Dropbox (una al giorno, ultime 30)."""
    import io
    import tarfile
    today = date.today().isoformat()
    if not force and (conf.get("offsite_last") == today or datetime.now().hour < 3):
        return None
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tar:
        for name in sorted(os.listdir(CONF_DIR)):
            if name in BACKUP_SKIP or name.endswith(".bak") or ".rovinato-" in name or name.endswith(".new") or name.startswith("."):
                continue
            full = os.path.join(CONF_DIR, name)
            if name in BACKUP_SECRET_FILES:
                # niente credenziali nel backup: token FiC, password posta, chiavi Dropbox e notifiche
                try:
                    with open(full, encoding="utf-8") as fh:
                        obj = json.load(fh)
                    obj = {k: v for k, v in obj.items() if k not in BACKUP_SECRET_FILES[name]}
                    raw_j = json.dumps(obj, ensure_ascii=False, indent=1).encode()
                    ti = tarfile.TarInfo("data/" + name)
                    ti.size, ti.mtime = len(raw_j), int(time.time())
                    tar.addfile(ti, io.BytesIO(raw_j))
                except Exception as e:
                    log_err("backup", e)
                continue
            tar.add(full, arcname="data/" + name)
    raw = buf.getvalue()
    dbx_upload(conf, f"/backup/quadro-{today}.tar.gz", raw)
    try:
        res = dbx_call(conf, "files/list_folder", {"path": "/backup"})
        names = sorted(e["name"] for e in res.get("entries", []) if e.get("name", "").startswith("quadro-") and e["name"].endswith(".tar.gz"))
        for old in names[:-BACKUP_KEEP]:
            dbx_call(conf, "files/delete_v2", {"path": "/backup/" + old})
    except Exception as e:
        log_err("backup", e)
    conf_set(offsite_last=today, offsite_kb=round(len(raw) / 1024), offsite_at=datetime.now().isoformat(timespec="minutes"))
    return len(raw)


def snapshot_restore(day, what):
    if day not in snapshot_list() or what not in STORICO_FILES:
        raise ValueError("copia non trovata")
    src = os.path.join(STORICO_DIR, day, STORICO_FILES[what])
    data = read_json(src, None, list)
    if data is None:
        raise ValueError("in quella copia non c'è questo elenco")
    snapshot_now(date.today().isoformat() + "-prima-ripristino-" + datetime.now().strftime("%H%M%S"))
    with LOCK, AGENDA_LOCK:
        write_json(os.path.join(CONF_DIR, STORICO_FILES[what]), data)
    return len(data)


def data_status():
    out = []
    for label, name in (("Impostazioni", "config.json"), ("Promemoria", "promemoria.json"), ("Agenda", "agenda.json"),
                        ("Cantieri", "cantieri.json"), ("Da fatturare", "aperte.json"), ("Offerte fornitori", "offerte.json"), ("Preventivi PGE", "preventivi_pge.json"), ("Timbro e firma DiCo", "dico_firma.json")):
        fp = os.path.join(CONF_DIR, name)
        if not os.path.exists(fp):
            out.append({"nome": label, "stato": "vuoto"})
            continue
        out.append({"nome": label, "stato": "ok" if _parse_ok(fp) else "rovinato",
                    "kb": round(os.path.getsize(fp) / 1024, 1),
                    "modificato": datetime.fromtimestamp(os.path.getmtime(fp)).isoformat(timespec="minutes")})
    try:
        n = len([x for x in os.listdir(DICO_DIR) if x.endswith(".json")])
    except OSError:
        n = 0
    out.append({"nome": "DiCo in archivio", "stato": "ok", "n": n})
    return out


def quadro_status():
    try:
        st = os.statvfs(CONF_DIR)
        free_mb = int(st.f_bavail * st.f_frsize / 1024 / 1024)
    except OSError:
        free_mb = None
    prev = None
    try:
        sp = os.path.join(UPDATE_DIR + ".old", "server.py")
        m = re.search(r"^VERSION = (\d+)$", open(sp, encoding="utf-8").read(), re.M)
        prev = int(m.group(1)) if m else None
    except OSError:
        pass
    beat = STATE.get("beat") or 0
    return {"version": VERSION, "started": datetime.fromtimestamp(STATE["started"]).isoformat(timespec="minutes"),
            "uptime_h": round((time.time() - STATE["started"]) / 3600, 1),
            "controlli_ok": bool(beat) and time.time() - beat < 300,
            "ultimo_controllo": datetime.fromtimestamp(beat).isoformat(timespec="minutes") if beat else None,
            "spazio_libero_mb": free_mb, "versione_precedente": prev if prev and prev < VERSION else None,
            "dati": data_status(), "copie": snapshot_list()[:40], "errori": list(reversed(STATE["errors"]))[:30],
            "backup_dropbox": {"ultimo": load_conf().get("offsite_at"), "kb": load_conf().get("offsite_kb"), "errore": STATE.get("offsite_err"), "attivo": inbox_ready(load_conf())}}


def update_rollback():
    """Torna alla versione installata prima dell'ultimo aggiornamento."""
    if not (ADDON or ONLINE):
        raise ValueError("solo su Home Assistant o sul server")
    old = UPDATE_DIR + ".old"
    sp = os.path.join(old, "server.py")
    if not os.path.exists(sp):
        raise ValueError("non c'è una versione precedente salvata")
    compile(open(sp, encoding="utf-8").read(), sp, "exec")
    import shutil
    bad = UPDATE_DIR + ".scartata"
    shutil.rmtree(bad, ignore_errors=True)
    if os.path.isdir(UPDATE_DIR):
        os.rename(UPDATE_DIR, bad)
    os.rename(old, UPDATE_DIR)
    m = re.search(r"^VERSION = (\d+)$", open(os.path.join(UPDATE_DIR, "server.py"), encoding="utf-8").read(), re.M)
    return int(m.group(1)) if m else 0


def update_preflight(folder):
    """Prova la versione nuova su una porta di servizio prima di installarla: se non risponde, non si installa."""
    import shutil
    import tempfile
    with socket.socket() as so:
        so.bind(("127.0.0.1", 0))
        port = so.getsockname()[1]
    work = tempfile.mkdtemp(prefix="quadro-prova-")
    try:
        if os.path.exists(CONF_FILE):
            shutil.copy2(CONF_FILE, os.path.join(work, "config.json"))
        env = dict(os.environ, PGE_PORT=str(port), PGE_CONF_DIR=work, PGE_NO_NOTIFY="1",
                   PGE_NO_BROWSER="1", HOST="127.0.0.1", PGE_PREFLIGHT="1")
        proc = subprocess.Popen([sys.executable, "-u", os.path.join(folder, "server.py")], env=env,
                                stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
        ok = False
        try:
            for _ in range(40):
                time.sleep(0.5)
                if proc.poll() is not None:
                    break
                try:
                    with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/session", timeout=3) as r:
                        ok = r.status == 200
                except urllib.error.HTTPError as e:
                    ok = e.code in (401, 403)
                except Exception:
                    continue
                if ok:
                    break
        finally:
            if proc.poll() is None:
                proc.terminate()
                try:
                    proc.wait(5)
                except Exception:
                    proc.kill()
        if not ok:
            err = ""
            try:
                err = (proc.stderr.read() or b"").decode("utf-8", "replace").strip().splitlines()[-1:]
                err = err[0] if err else ""
            except Exception:
                pass
            raise ValueError("la versione nuova non parte, aggiornamento annullato" + (f" ({err[:200]})" if err else ""))
    finally:
        shutil.rmtree(work, ignore_errors=True)


def main():
    prev_cleanup()
    if ONLINE and not password():
        print("ATTENZIONE: manca APP_PASSWORD. L'app resterà chiusa finché non la imposti.")
    try:
        ThreadingHTTPServer.daemon_threads = True
        srv = ThreadingHTTPServer((HOST, PORT), Handler)
    except OSError:
        print("Quadro è già aperto, apro il browser.")
        webbrowser.open(f"http://127.0.0.1:{PORT}/")
        return
    url = f"http://127.0.0.1:{PORT}/"
    print(f"\n  Quadro attivo su {url if not ONLINE else HOST + ':' + str(PORT)}")
    if not ONLINE:
        print("  Lascia aperta questa finestra mentre lavori. Per chiudere: Ctrl+C\n")
        if not os.environ.get("PGE_NO_BROWSER"):
            threading.Timer(0.6, lambda: webbrowser.open(url)).start()
    if (ADDON or ONLINE) and not os.environ.get("PGE_PREFLIGHT"):
        threading.Thread(target=update_watch, daemon=True).start()
    if not ONLINE and not ADDON:
        threading.Thread(target=self_update_watch, daemon=True).start()
    # sul server (ONLINE) servono anche qui: casella da Claude, copie giornaliere, agenda, posta
    if not os.environ.get("PGE_NO_NOTIFY") and not os.environ.get("PGE_PREFLIGHT"):
        threading.Thread(target=notifier_loop, daemon=True).start()
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        print("\n  Chiusa.")


if __name__ == "__main__":
    main()
