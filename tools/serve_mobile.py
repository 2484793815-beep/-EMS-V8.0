"""Serve the mobile prototype and its read-only diagnostics on loopback."""

import argparse
import json
import platform
import shutil
import time
from datetime import datetime, timezone
from functools import partial
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlsplit


ROOT = Path(__file__).resolve().parents[1]
SERVICE = "ems-mobile-dev"
STARTED = time.monotonic()


def selfcheck(now):
    disk = shutil.disk_usage(ROOT)
    remaining = 100 * disk.free / disk.total
    return {
        "status": "ok", "checkedAt": now,
        "device": {"id": "EMS-01", "type": "本地边缘端", "location": "客厅", "source": "客厅摄像头"},
        "server": {"service": SERVICE, "python": platform.python_version(),
                   "uptimeSec": int(time.monotonic() - STARTED), "serverTime": now},
        "checks": [
            {"id": "server", "state": "pass", "detail": "自检接口已响应"},
            {"id": "disk", "state": "pass" if disk.free else "fail",
             "detail": f"服务端磁盘剩余 {disk.free / 1e9:.2f} GB / 共 {disk.total / 1e9:.2f} GB（{remaining:.1f}%）"},
        ],
    }


class MobileHandler(SimpleHTTPRequestHandler):
    def do_GET(self):
        route = urlsplit(self.path).path
        now = datetime.now(timezone.utc).isoformat()
        if route == "/api/health":
            self.send_json(200, {"status": "ok", "serverTime": now, "service": SERVICE})
        elif route == "/api/selfcheck":
            try:
                result = selfcheck(now)
            except Exception:
                self.send_json(500, {"status": "error", "error": "本机服务无法完成自检"})
            else:
                self.send_json(200, result)
        else:
            super().do_GET()

    def send_json(self, status, data):
        payload = json.dumps(data, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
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
