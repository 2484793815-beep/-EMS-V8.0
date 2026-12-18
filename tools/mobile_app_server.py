"""Serve the standalone EMS family app from a LAN-bound device service."""
import ipaddress
import json
import mimetypes
import re
import sqlite3
import threading
from datetime import datetime, timezone
from http.cookies import CookieError, SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from modules.device_status import DeviceStatus
from modules.event_store import family_action, read_events
from modules.mobile_alert_test import PhoneAlertTest
from modules.mobile_pairing import COOKIE_NAME, PAIR_LIFETIME, PairingStore

APP_FILES = frozenset('''index.html devices.html events.html care.html reminder.html
styles.css reminder.css device-api.js network.js store.js app.js selfcheck.js photos.js reminder.js fall-alert.js
assets/ems-logo.png assets/living-room.svg assets/fall-alert.mp3'''.split())
ALARM_ASSET = 'assets/fall-alert.mp3'
PRIVATE_NETWORKS = tuple(ipaddress.ip_network(value) for value in (
    '10.0.0.0/8', '172.16.0.0/12', '192.168.0.0/16'))


def is_private_lan(address):
    try:
        ip = ipaddress.ip_address(address)
        return ip.version == 4 and any(ip in network for network in PRIVATE_NETWORKS)
    except ValueError:
        return False


class AppHandler(BaseHTTPRequestHandler):
    timeout = 6

    def log_message(self, *_args):
        pass

    def send_json(self, status, data, token=None):
        payload = json.dumps(data, ensure_ascii=False).encode('utf-8')
        self.send_response(status)
        self.send_header('Content-Type', 'application/json; charset=utf-8')
        self.send_header('Cache-Control', 'no-store')
        self.send_header('Content-Length', str(len(payload)))
        self.send_header('X-Content-Type-Options', 'nosniff')
        self.send_header('Content-Security-Policy', "default-src 'self'; img-src 'self' data: blob:; style-src 'self' 'unsafe-inline'; frame-ancestors 'none'; base-uri 'none'; form-action 'self'")
        if token is not None:
            age = PAIR_LIFETIME if token else 0
            self.send_header('Set-Cookie', f'{COOKIE_NAME}={token}; HttpOnly; SameSite=Strict; Path=/api; Max-Age={age}')
        self.end_headers()
        if self.command != 'HEAD':
            self.wfile.write(payload)

    def fail(self, status, message):
        self.send_json(status, {'status': 'error', 'error': message})

    def read_body(self, maximum=4096):
        try:
            length = int(self.headers.get('Content-Length') or 0)
        except ValueError:
            raise ValueError('请求长度无效。')
        if not 0 < length <= maximum or self.headers.get_content_type() != 'application/json':
            raise ValueError('请求内容无效。')
        body = json.loads(self.rfile.read(length))
        if not isinstance(body, dict):
            raise ValueError('请求内容必须是 JSON 对象。')
        return body

    def send_asset(self, name, target):
        mime = 'text/javascript' if name.endswith('.js') else mimetypes.guess_type(name)[0]
        payload = target.read_bytes()
        audio = name == ALARM_ASSET
        total = len(payload)
        status, content_range = 200, None
        if audio and self.headers.get('Range'):
            # Mobile Safari probes media with a small byte range before playback.
            match = re.fullmatch(r'bytes=([0-9]{0,12})-([0-9]{0,12})', self.headers['Range'])
            first, last = match.groups() if match else ('', '')
            if first:
                start, end = int(first), min(int(last) if last else total - 1, total - 1)
            else:
                start, end = max(0, total - int(last or 0)), total - 1
            if not 0 <= start <= end < total:
                status, content_range, payload = 416, f'bytes */{total}', b''
            else:
                status, content_range = 206, f'bytes {start}-{end}/{total}'
                payload = payload[start:end + 1]
        self.send_response(status)
        self.send_header('Content-Type', 'audio/mpeg' if audio else (mime or 'application/octet-stream'))
        self.send_header('Content-Length', str(len(payload)))
        if audio:
            self.send_header('Accept-Ranges', 'bytes')
        if content_range:
            self.send_header('Content-Range', content_range)
        self.send_header('Cache-Control', 'no-store')
        self.send_header('X-Content-Type-Options', 'nosniff')
        self.send_header('Content-Security-Policy', "default-src 'self'; img-src 'self' data: blob:; style-src 'self' 'unsafe-inline'; frame-ancestors 'none'; base-uri 'none'; form-action 'self'")
        self.end_headers()
        if self.command != 'HEAD':
            self.wfile.write(payload)

    def dispatch(self):
        path = self.path.partition('?')[0]
        if self.command in {'POST', 'DELETE'}:
            if self.headers.get('X-EMS-Client') != 'mobile':
                return self.fail(403, '请通过家属端操作。')
            origin = self.headers.get('Origin')
            expected = 'http://' + self.server.authority
            if (origin != expected if origin else not self.headers.get('Referer', '').startswith(expected + '/')):
                return self.fail(403, '请求来源与设备地址不符。')
        if self.headers.get('Host') != self.server.authority:
            return self.fail(403, '请使用设备显示的地址访问。')

        cookies = SimpleCookie()
        try:
            cookies.load(self.headers.get('Cookie', ''))
        except CookieError:
            return self.fail(400, '浏览器 Cookie 无效。')
        token = cookies[COOKIE_NAME].value if COOKIE_NAME in cookies else None
        phone = self.server.pairings.identify(token)

        if self.command in {'GET', 'HEAD'} and not path.startswith('/api/'):
            name = 'devices.html' if path == '/' else path.lstrip('/')
            if name not in APP_FILES:
                return self.fail(404, '页面文件不在允许列表中。')
            target = (self.server.app_dir / name).resolve()
            if not target.is_relative_to(self.server.app_dir) or not target.is_file():
                return self.fail(404, '家属端页面文件不存在。')
            return self.send_asset(name, target)

        if self.command == 'GET' and path == '/api/health':
            result = {'status': 'ok', 'service': 'ems-pairing', 'version': 1,
                      'serverTime': datetime.now(timezone.utc).isoformat(),
                      'paired': bool(phone), 'capabilities': ['fall-alerts', 'device-status', 'selfcheck', 'events', 'summary']}
            if phone:
                result.update(deviceId=self.server.pairings.device_id, pairId=phone)
            return self.send_json(200, result)

        if self.command == 'POST' and path == '/api/pair':
            if phone:
                return self.send_json(200, {'status': 'ok', 'deviceId': self.server.pairings.device_id,
                                            'pairId': phone})
            try:
                body = self.read_body(256)
                code = body.get('code')
                if not isinstance(code, str) or len(code) != 6 or not code.isascii() or not code.isdigit():
                    raise ValueError('请输入六位数字配对码。')
                phone, new_token = self.server.pairings.bind(code)
            except ValueError as exc:
                return self.fail(400, str(exc))
            return self.send_json(200, {'status': 'ok', 'deviceId': self.server.pairings.device_id,
                                        'pairId': phone}, token=new_token)

        if not phone:
            return self.fail(401, '请先绑定此浏览器。')
        if self.command == 'DELETE' and path == '/api/pair/' + phone:
            self.server.pairings.revoke(phone)
            return self.send_json(200, {'status': 'ok'}, token='')
        if self.command == 'GET' and path in {'/api/device/status', '/api/selfcheck'}:
            report = self.server.diagnostics.status(check=path == '/api/selfcheck')
            return self.send_json(200, report)
        ack = re.fullmatch(r'/api/events/([a-zA-Z0-9_-]{1,64})/ack', path)
        if self.command == 'POST' and ack:
            event_id = ack.group(1)
            body = self.read_body(4096)
            action = body.get('handling')
            if action not in ('received', 'contacted', 'safe'):
                return self.fail(400, '无效的处理操作')
            try:
                event = family_action(event_id, action, body.get('by', '家属'), body.get('note', ''))
            except ValueError as error:
                return self.fail(400, str(error))
            if event is None:
                return self.fail(404, '未找到事件')
            return self.send_json(200, {'status': 'ok', 'event': event})
        if self.command == 'POST' and path == '/api/notes':
            body = self.read_body(4096)
            event_id, note, by = body.get('eventId'), body.get('note'), body.get('by', '家属')
            if not isinstance(event_id, str) or not isinstance(note, str) or not isinstance(by, str):
                return self.fail(400, '无效的事件备注')
            try:
                event = family_action(event_id, 'note', by, note)
            except ValueError as error:
                return self.fail(400, str(error))
            if event is None:
                return self.fail(404, '未找到事件')
            return self.send_json(200, {'status': 'ok', 'event': event})
        if self.command == 'GET' and path == '/api/summary':
            from modules.mobile_summary import summary
            return self.send_json(200, summary(self.server, parse_qs(urlsplit(self.path).query)))
        if self.command == 'GET' and path == '/api/events':
            query = parse_qs(urlsplit(self.path).query)
            # All bound clients receive the same complete history; filters only narrow it.
            history = 'limit' in query or 'offset' in query or 'category' in query or 'type' in query
            timeline = 'category' in query or 'type' in query
            category = query.get('category', [None])[0] if history else 'alert'
            kind = query.get('type', [None])[0] if history else 'fall_suspected'
            if category not in (None, 'alert', 'activity', 'device'):
                return self.fail(400, '事件分类无效')
            limit = min(200, max(1, int(query.get('limit', ['50'])[0])))
            offset = max(0, int(query.get('offset', ['0'])[0]))
            reader = getattr(self.server, 'event_reader', read_events)
            events = reader(limit=offset+limit+1, category=category, type_=kind)
            return self.send_json(200, {'status': 'ok', 'events': events[offset:offset+limit],
                                        'hasMore': len(events) > offset+limit,
                                        'testAlert': None if timeline else self.server.phone_test.snapshot(),
                                        'serverTime': datetime.now(timezone.utc).isoformat()})
        return self.fail(404, '设备未提供此接口。')

    def handle_request(self):
        try:
            self.dispatch()
        except (ConnectionError, TimeoutError):
            pass
        except ValueError:
            self.fail(400, '请求格式无效。')
        except (OSError, sqlite3.Error):
            self.fail(503, '设备服务暂时不可用，请稍后重试。')

    do_GET = do_HEAD = do_POST = do_DELETE = handle_request


class AppServer(ThreadingHTTPServer):
    allow_reuse_address = True
    daemon_threads = True


def start_app_server(host, port, app_dir, pairing_db, *, location='', event_reader=None):
    if host != '127.0.0.1' and not is_private_lan(host):
        raise ValueError('请选择监护主机的家庭局域网 IPv4 地址。')
    root = Path(app_dir).resolve()
    missing = sorted(name for name in APP_FILES if not (root / name).is_file())
    if missing:
        raise ValueError(f'App 目录不完整，缺少 {missing[0]}。请确认选择独立 App 文件夹。')
    pairings = PairingStore(pairing_db)
    diagnostics = DeviceStatus(pairings.device_id, pairing_db, location)
    server = AppServer((host, port), AppHandler)
    server.diagnostics = diagnostics
    server.app_dir = root
    server.pairings = pairings
    server.phone_test = PhoneAlertTest()
    server.event_reader = event_reader or read_events
    server.test_alerts = []
    server.test_alert_lock = threading.Lock()
    server.authority = f'{host}:{server.server_port}'
    server.url = f'http://{server.authority}/'
    thread = threading.Thread(target=server.serve_forever, kwargs={'poll_interval': 0.1}, daemon=True)
    thread.start()
    return server, thread


def stop_app_server(server, thread):
    if server:
        server.shutdown()
        server.server_close()
        thread.join(timeout=3)
