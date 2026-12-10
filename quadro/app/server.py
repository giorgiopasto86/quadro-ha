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
from urllib.parse import urlsplit

ADDON = bool(os.environ.get("PGE_ADDON"))          # componente aggiuntivo di Home Assistant
INGRESS_IP = os.environ.get("PGE_INGRESS_IP", "172.30.32.2")
ONLINE = bool(os.environ.get("PORT")) and not os.environ.get("PGE_LOCAL") and not ADDON
PORT = int(os.environ.get("PGE_PORT") or os.environ.get("PORT") or "8765")
HOST = os.environ.get("HOST") or ("0.0.0.0" if (ONLINE or ADDON) else "127.0.0.1")
FIC_BASE = os.environ.get("FIC_BASE", "https://api-v2.fattureincloud.it").rstrip("/")
APP_DIR = os.path.dirname(os.path.abspath(__file__))
CONF_DIR = os.environ.get("PGE_CONF_DIR") or ("/data" if ADDON else os.path.join(os.path.expanduser("~"), ".pge-acquisti"))
CONF_FILE = os.path.join(CONF_DIR, "config.json")
VERSION = 69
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
        if not self.authed():
            return self.send_json(401, {"error": "login", "login": True})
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
        if path == "/api/inbox":
            return self.send_json(200, {"log": load_conf().get("inbox_log") or []})
        if path == "/api/dico-firma":
            return self.send_json(200, read_json(os.path.join(CONF_DIR, "dico_firma.json"), {}, dict))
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
        if path == "/api/notify-test":
            if not self.trusted():
                return self.send_json(403, {"error": "solo dal Mac"})
            try:
                msgs = daily_messages(load_conf())
            except Exception as e:
                return self.send_json(200, {"ok": False, "error": str(e)})
            if not msgs:
                msgs = [("Quadro", "Prova", "Le notifiche funzionano. Oggi non c'è niente in scadenza.")]
            for m in msgs:
                notify(*m)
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
                  "inbox_on"):
            if k in data:
                if k in ("token", "mail_pass"):
                    v = (data[k] or "").strip()
                    if v:
                        conf[k] = v
                else:
                    conf[k] = data[k]
        if "mail_user" in data and data.get("mail_user") != load_conf().get("mail_user"):
            conf.pop("mail_last_uid", None)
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


def notify(title, subtitle, body):
    sys.stderr.write(f"  [notifica] {title} | {subtitle} | {body}\n")
    if ADDON:
        try:
            for svc in ha_notify_targets():
                ha_call("POST", f"/services/notify/{svc}", {"title": title, "message": f"{subtitle}: {body}" if subtitle else body})
        except Exception as e:
            sys.stderr.write(f"  [notifiche] Home Assistant: {e}\n")
        return
    if sys.platform != "darwin":
        return
    q = lambda t: '"' + str(t).replace("\\", "\\\\").replace('"', '\\"') + '"'
    script = f"display notification {q(body)} with title {q(title)} subtitle {q(subtitle)} sound name \"Glass\""
    try:
        subprocess.run(["/usr/bin/osascript", "-e", script], timeout=10, check=False)
    except Exception:
        pass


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


def inbox_client(conf, d):
    cid = conf["company_id"]
    name = str(d.get("cliente") or "").strip()
    if not name:
        raise ValueError("manca il cliente")
    found = next((c for c in fic_list(conf, f"/c/{cid}/entities/clients", {"fields": "id,name"})
                  if (c.get("name") or "").strip().lower() == name.lower()), None)
    created = False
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
    want = d.get("modello") or ("contab" if typ == "order" else "")
    if not want:
        return None
    rx = re.compile(re.escape(str(want)), re.I)
    return next((t for t in fic_templates(conf, typ) if rx.search(str(t.get("name") or ""))), None)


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


def inbox_import(conf, d):
    if isinstance(d, dict) and isinstance(d.get("ha"), dict):
        name = re.sub(r"[^\w.\- ]", "_", str(d.get("risposta") or "risposta"))[:80] or "risposta"
        res = ha_request(d["ha"])
        dbx_upload(conf, f"/risposte/{name}.json", json.dumps(res, ensure_ascii=False, indent=1, default=str).encode("utf-8"))
        return {"type": "ha", "id": None, "number": "", "cliente": "Home Assistant", "net": 0, "client_created": False}
    if isinstance(d, dict) and isinstance(d.get("mail"), dict):
        m = d["mail"]
        body = str(m.get("body") or "")
        if conf.get("mail_sign") and m.get("firma", True):
            body = body.rstrip() + "\n\n" + conf["mail_sign"]
        mail_send(conf, {"to": m.get("to"), "cc": m.get("cc"), "subject": m.get("subject"), "body": body})
        return {"type": "mail", "id": None, "number": "", "cliente": str(m.get("to") or ""), "net": 0, "client_created": False,
                "subject": str(m.get("subject") or "")[:120]}
    if isinstance(d, dict) and (isinstance(d.get("aperta"), dict) or isinstance(d.get("aperte"), list)):
        rows = aperte_add([d["aperta"]] if isinstance(d.get("aperta"), dict) else d["aperte"])
        return {"type": "aperta", "id": None, "number": "", "cliente": ", ".join(sorted({r["cliente"] for r in rows})),
                "net": round(sum(r["importo"] for r in rows), 2), "client_created": False, "n": len(rows)}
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
    typ = d.get("documento") or ("order" if re.search(r"contab|ordin", str(d.get("tipo") or ""), re.I) else "quote")
    if typ not in ("quote", "order"):
        raise ValueError("documento deve essere quote o order")
    vat_id = inbox_vat(conf, d)
    entity, created = inbox_client(conf, d)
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
    return {"type": typ, "id": doc.get("id"), "number": f"{doc.get('number', '')}{doc.get('numeration') or ''}",
            "cliente": entity.get("name"), "net": net, "client_created": created, "template": (tpl or {}).get("name")}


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
                notify("Quadro", "Mail inviata", f"A {r['cliente']}: {r.get('subject', '')}")
            elif r["type"] == "offerta":
                notify("Quadro", "Offerta fornitore salvata", f"{r['cliente']}" + (f" n. {r['number']}" if r["number"] else "") + f" · {r.get('subject', '')}")
            elif r["type"] == "dico_firma":
                notify("Quadro", "Timbro e firma aggiornati", "Da ora compaiono nelle DiCo.")
            elif r["type"] == "aperta":
                notify("Quadro", "Da fatturare", f"{r['cliente']} · {money_it(r['net'])} oltre IVA")
            else:
                label = "Preventivo" if r["type"] == "quote" else "Ordine cliente"
                notify("Quadro", f"{label} n. {r['number']} creato", f"{r['cliente']} · {money_it(r['net'])} oltre IVA" + (" · cliente nuovo in rubrica" if r["client_created"] else ""))
            inbox_log_add({"when": when, "file": f["name"], "ok": True, **r})
            n += 1
        except Exception as e:
            err = str(e)[:300]
            try:
                dbx_call(conf, "files/move_v2", {"from_path": f["path_lower"], "to_path": f"/errori/{f['name']}", "autorename": True})
            except Exception:
                pass
            notify("Quadro", "File da Claude non importato", f"{f['name']}: {err}")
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
    if parts:
        msgs.append(("Quadro · Da pagare", "Scadenze fornitori", cap("; ".join(parts)) + "."))
    i_late = [r for r in inc if r[0] < t]
    i_today = [r for r in inc if r[0] == t]
    parts = []
    if i_today:
        parts.append(f"oggi in scadenza {ns(len(i_today))} per {euro(sum(r[1] for r in i_today))}")
    if i_late:
        names = sorted({r[2] for r in i_late})
        who = ", ".join(names[:3]) + (f" e altri {len(names) - 3}" if len(names) > 3 else "")
        parts.append(f"in ritardo {ns(len(i_late))} per {euro(sum(r[1] for r in i_late))} ({who})")
    if parts:
        msgs.append(("Quadro · Da incassare", "Fatture clienti", cap("; ".join(parts)) + "."))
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
             f"{n} lavor{'o' if n == 1 else 'i'} per {euro(sum(x.get('importo') or 0 for x in op))} oltre IVA ({who}).")]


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
                msgs.append(("Quadro · SdI", "Fattura scartata", f"La fattura n. {n} a {(d.get('entity') or {}).get('name', '')} è stata scartata dallo SdI. Aprila in Documenti per vedere il motivo."))
    return msgs, new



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
                        out.append(("Quadro · Mail", who, hdr(h.get("Subject")) or "(senza oggetto)"))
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
            out.append({k: d.get(k) for k in ("id", "committente", "via", "comune", "unita", "sub", "data", "descrizione", "updated", "client_id")})
        except Exception:
            pass
    out.sort(key=lambda x: (x.get("data") or "", x.get("updated") or ""), reverse=True)
    return out


def dico_save(d):
    if not isinstance(d, dict):
        raise ValueError("dati non validi")
    did = d.get("id") or secrets.token_hex(8)
    d["id"] = did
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
                notify("Quadro", "Appuntamento", f"{when} alle {x['time']}: {x['text']}{where}")
                x["notified"] = key
                changed = True
        if changed:
            agenda_write(items)
    if now.strftime("%H:%M") >= "07:00" and conf.get("last_agenda_day") != today:
        todays = sorted((x for x in items if x.get("date") == today), key=lambda x: x.get("time") or "99")
        if todays:
            body = "; ".join((f"{x['time']} " if x.get("time") else "") + x["text"] for x in todays[:6])
            notify("Quadro", f"Oggi {len(todays)} appuntament{'o' if len(todays) == 1 else 'i'}", body)
        conf_set(last_agenda_day=today)


def notifier_loop():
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
                        notify(*m)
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
            if inbox_ready(conf) and conf.get("inbox_on", True) and time.time() - last_inbox > 60:
                last_inbox = time.time()
                try:
                    inbox_tick(conf)
                except Exception as e:
                    log_err("casella", e)
            conf = load_conf()
            if conf.get("notify_on", True) and conf.get("token") and conf.get("company_id"):
                now = datetime.now()
                hhmm = (conf.get("notify_time") or "08:30")
                if now.weekday() < 5 and now.strftime("%H:%M") >= hhmm and conf.get("last_daily") != now.date().isoformat():
                    msgs = daily_messages(conf)
                    for m in msgs:
                        notify(*m)
                    conf_set(last_daily=now.date().isoformat())
                if conf.get("notify_sdi", True) and time.time() - last_sdi > 1800:
                    last_sdi = time.time()
                    msgs, new = sdi_messages(conf)
                    for m in msgs[:5]:
                        notify(*m)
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
    if not ADDON:
        return {"available": False, "current": VERSION, "error": "aggiornamenti solo su Home Assistant"}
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
    if not ADDON:
        raise ValueError("aggiornamenti solo su Home Assistant")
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
                notify("Quadro", "Aggiornamento", "C'è una nuova versione di Quadro: aprila e vai in Impostazioni > Aggiorna.")
        except Exception:
            pass
        time.sleep(6 * 3600)


# ---- copie giornaliere dei dati (storico degli ultimi 30 giorni) -----------------
STORICO_DIR = os.path.join(CONF_DIR, "storico")
STORICO_FILES = {"promemoria": "promemoria.json", "agenda": "agenda.json", "cantieri": "cantieri.json", "aperte": "aperte.json", "offerte": "offerte.json"}
STORICO_KEEP = 30


def snapshot_now(tag):
    import shutil
    d = os.path.join(STORICO_DIR, tag)
    os.makedirs(d, exist_ok=True)
    for name in ("config.json", "promemoria.json", "agenda.json", "cantieri.json", "aperte.json", "offerte.json", "dico_firma.json"):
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
                        ("Cantieri", "cantieri.json"), ("Da fatturare", "aperte.json"), ("Offerte fornitori", "offerte.json"), ("Timbro e firma DiCo", "dico_firma.json")):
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
            "dati": data_status(), "copie": snapshot_list()[:40], "errori": list(reversed(STATE["errors"]))[:30]}


def update_rollback():
    """Torna alla versione installata prima dell'ultimo aggiornamento."""
    if not ADDON:
        raise ValueError("solo su Home Assistant")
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
    if ADDON and not os.environ.get("PGE_PREFLIGHT"):
        threading.Thread(target=update_watch, daemon=True).start()
    if not ONLINE and not ADDON:
        threading.Thread(target=self_update_watch, daemon=True).start()
    if not ONLINE and not os.environ.get("PGE_NO_NOTIFY"):
        threading.Thread(target=notifier_loop, daemon=True).start()
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        print("\n  Chiusa.")


if __name__ == "__main__":
    main()
