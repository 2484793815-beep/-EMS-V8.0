"""Serve the mobile prototype and its read-only health check on loopback."""

import argparse
import json
from datetime import datetime, timezone
from functools import partial
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlsplit


ROOT = Path(__file__).resolve().parents[1]


class MobileHandler(SimpleHTTPRequestHandler):
    def do_GET(self):
        if urlsplit(self.path).path != "/api/health":
            return super().do_GET()

        payload = json.dumps({
            "status": "ok",
            "serverTime": datetime.now(timezone.utc).isoformat(),
            "service": "ems-mobile-dev",
        }).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port", type=int, default=8000)
    parser.add_argument("--host", choices=("127.0.0.1", "localhost"), default="127.0.0.1",
                        help="loopback only (localhost is an alias for 127.0.0.1)")
    args = parser.parse_args()
    handler = partial(MobileHandler, directory=str(ROOT))
    host = "127.0.0.1" if args.host == "localhost" else args.host
    with ThreadingHTTPServer((host, args.port), handler) as server:
        print(f"Open http://{host}:{server.server_port}/mobile/ (Ctrl+C to stop)", flush=True)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass


if __name__ == "__main__":
    main()
