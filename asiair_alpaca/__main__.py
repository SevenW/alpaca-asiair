"""Run:  python -m asiair_alpaca [--config config.json] [--host ASIAIR_IP]"""
import argparse
import logging

from .config import Config
from .server import create_app, start_discovery


def main() -> None:
    ap = argparse.ArgumentParser(description="ASCOM Alpaca server for a ZWO ASIAIR camera")
    ap.add_argument("--config", default="config.json")
    ap.add_argument("--host", help="ASIAIR IP (overrides/stores into config)")
    ap.add_argument("--port", type=int, help="HTTP port (default 11111)")
    ap.add_argument("-v", "--verbose", action="store_true")
    a = ap.parse_args()
    logging.basicConfig(level=logging.DEBUG if a.verbose else logging.INFO,
                        format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    logging.getLogger("werkzeug").setLevel(logging.WARNING)
    cfg = Config.load(a.config)
    if a.host:
        cfg.asiair_host = a.host
    if a.port:
        cfg.alpaca_port = a.port
    app, _dev = create_app(cfg)
    start_discovery(cfg.alpaca_port)
    logging.getLogger("alpaca").info("Alpaca server on http://%s:%d  (setup: /setup)", cfg.bind, cfg.alpaca_port)
    app.run(host=cfg.bind, port=cfg.alpaca_port, threaded=True, use_reloader=False)


if __name__ == "__main__":
    main()
