"""Entry point: python run.py [--port 8730] [--no-window] [--host 127.0.0.1]"""
import argparse

from ps99.server import serve

if __name__ == "__main__":
    ap = argparse.ArgumentParser(description="PS99 Helper - supervisor + data tool")
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=8730)
    ap.add_argument("--no-window", action="store_true",
                    help="serve only; do not open the desktop window")
    ap.add_argument("--no-tail", action="store_true", help="do not start the log supervisor")
    a = ap.parse_args()
    serve(a.host, a.port, autostart=not a.no_tail, open_window=not a.no_window)
