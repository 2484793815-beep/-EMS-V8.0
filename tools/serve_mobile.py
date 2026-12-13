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
import sys
sys.path.insert(0, str(ROOT))
from modules.event_store import CATEGORIES, ack_event, read_events  # noqa: E402
from urllib.parse import parse_qs  # noqa: E402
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
        parts = urlsplit(self.path)
        route = parts.path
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
        elif route == "/api/events":
            query = parse_qs(parts.query)
            try:
                limit = max(1, min(500, int(query.get("limit", ["100"])[0])))
            except ValueError:
                limit = 100
            category = query.get("category", [None])[0]
            if category and category not in CATEGORIES:
                self.send_json(400, {"status": "error", "error": "未知的事件分类"})
                return
            try:
                events = read_events(limit=limit, category=category)
            except Exception:
                self.send_json(500, {"status": "error", "error": "无法读取事件记录"})
            else:
                self.send_json(200, {"status": "ok", "serverTime": now, "events": events})
        else:
            super().do_GET()

    def do_POST(self):
        route = urlsplit(self.path).path
        segs = route.strip("/").split("/")
        if len(segs) != 4 or segs[:2] != ["api", "events"] or segs[3] != "ack":
            self.send_json(404, {"status": "error", "error": "接口不存在"})
            return
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            length = 0
        if length > 4096:
            self.send_json(413, {"status": "error", "error": "请求内容过大"})
            return
        try:
            body = json.loads(self.rfile.read(length) or b"{}") if length else {}
            if not isinstance(body, dict):
                raise ValueError
        except ValueError:
            self.send_json(400, {"status": "error", "error": "请求内容不是有效 JSON"})
            return
        try:
            event = ack_event(segs[2], by=body.get("by") or "家属", note=body.get("note") or "家属已确认平安。")
        except Exception:
            self.send_json(500, {"status": "error", "error": "无法写入确认结果"})
            return
        if not event:
            self.send_json(404, {"status": "error", "error": "未找到该事件"})
        else:
            self.send_json(200, {"status": "ok", "event": event})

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
    parser.add_argument("--app-dir", help="serve an external app folder (e.g. F:/TMP/EMS-app) at /")
    args = parser.parse_args()
    directory = str(Path(args.app_dir).resolve()) if args.app_dir else str(ROOT)
    handler = partial(MobileHandler, directory=directory)
    host = "127.0.0.1" if args.host == "localhost" else args.host
    with ThreadingHTTPServer((host, args.port), handler) as server:
        page = "/" if args.app_dir else "/mobile/"
        print(f"Open http://{host}:{server.server_port}{page} (Ctrl+C to stop)", flush=True)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass


if __name__ == "__main__":
    main()
