"""Lance l'interface web de DebatBot.

    python run_web.py                 # http://127.0.0.1:8787
    python run_web.py --port 9000 --no-browser
    pythonw run_web.py --no-browser   # service sans fenêtre (démarrage de Windows) : logs dans logs/debatbot.log
"""
from __future__ import annotations

import argparse
import logging
import os
import socket
import sys
import threading
import webbrowser
from pathlib import Path

import httpx
import uvicorn

from debatbot.config import ROOT, load_config

LOG_FILE = ROOT / "logs" / "debatbot.log"


def setup_output() -> bool:
    """Console : UTF-8. pythonw (pas de console) : tout part dans logs/debatbot.log. Renvoie True en mode service."""
    if sys.stdout is not None and sys.stderr is not None:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")  # console Windows en cp1252
        return False
    LOG_FILE.parent.mkdir(exist_ok=True)
    if LOG_FILE.exists() and LOG_FILE.stat().st_size > 2_000_000:
        LOG_FILE.replace(LOG_FILE.with_suffix(".log.1"))
    stream = open(LOG_FILE, "a", encoding="utf-8", buffering=1)
    sys.stdout = sys.stderr = stream
    logging.basicConfig(stream=stream, level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)   # une ligne par appel à Ollama sinon
    return True


def port_in_use(host: str, port: int) -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.settimeout(1)
        return sock.connect_ex((host, port)) == 0


def main() -> None:
    service = setup_output()
    parser = argparse.ArgumentParser(description="Interface web de DebatBot")
    parser.add_argument("--config", help="chemin d'un config.yaml alternatif")
    parser.add_argument("--host")
    parser.add_argument("--port", type=int)
    parser.add_argument("--no-browser", action="store_true")
    args = parser.parse_args()

    if args.config:
        os.environ["DEBATBOT_CONFIG"] = args.config
    web = load_config(args.config).get("web", {})
    host = args.host or web.get("host", "127.0.0.1")
    port = args.port or int(web.get("port", 8787))
    url = f"http://{host}:{port}"

    if port_in_use(host, port):
        try:
            already = httpx.get(f"{url}/api/config", timeout=3).status_code == 200
        except httpx.HTTPError:
            already = False
        print(f"DebatBot tourne déjà sur {url}." if already else f"Port {port} déjà utilisé par une autre application.")
        sys.exit(0 if already else 1)

    public = web.get("public_url")
    print(f"\n  DebatBot → {url}" + (f"\n  Tailnet  → {public}" if public else "") + "\n  (Ctrl+C pour arrêter)\n", flush=True)
    if web.get("open_browser", True) and not args.no_browser and not service:
        threading.Timer(1.5, lambda: webbrowser.open(url)).start()
    uvicorn.run("debatbot.web:app", host=host, port=port, log_level="warning")


if __name__ == "__main__":
    main()
