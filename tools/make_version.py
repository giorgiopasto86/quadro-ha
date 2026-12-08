"""Rigenera quadro/app/version.json dopo ogni modifica: python3 tools/make_version.py "note" """
import hashlib, json, os, re, sys
APP = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "quadro", "app")
FILES = ("server.py", "index.html", "manifest.json", "icon.png", "logo.png")
src = open(os.path.join(APP, "server.py"), encoding="utf-8").read()
ver = int(re.search(r"^VERSION = (\d+)$", src, re.M).group(1))
info = {"version": ver, "notes": sys.argv[1] if len(sys.argv) > 1 else "",
        "sha256": {n: hashlib.sha256(open(os.path.join(APP, n), "rb").read()).hexdigest() for n in FILES}}
with open(os.path.join(APP, "version.json"), "w") as f:
    json.dump(info, f, indent=1)
print("version.json ->", ver)
