import http.cookiejar
import json
import tempfile
import unittest
from pathlib import Path

from urllib.error import HTTPError
from urllib.request import Request, build_opener, HTTPCookieProcessor

from tools.mobile_app_server import APP_FILES, is_private_lan, start_app_server, stop_app_server


APP_DIR = Path('F:/TMP/EMS-app')


class PairingServerTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        db = Path(self.temp.name) / 'phones.sqlite3'
        self.server, self.thread = start_app_server('127.0.0.1', 0, APP_DIR, db)
        self.addCleanup(lambda: stop_app_server(self.server, self.thread))
        self.pairings = self.server.pairings
        self.opener = build_opener(HTTPCookieProcessor(http.cookiejar.CookieJar()))

    def call(self, path, method='GET', body=None, extra=None):
        headers = {'X-EMS-Client': 'mobile', **(extra or {})}
        data = None
        if body is not None:
            data = json.dumps(body).encode()
            headers['Content-Type'] = 'application/json'
        if method in ('POST', 'DELETE'):
            headers['Referer'] = self.server.url + 'devices.html'
        request = Request(self.server.url + path, data=data, headers=headers, method=method)
        try:
            with self.opener.open(request, timeout=3) as response:
                return response.status, json.loads(response.read()) if response.headers.get_content_type() == 'application/json' else response.read()
        except HTTPError as error:
            return error.code, json.loads(error.read())

    def test_public_app_allowlist_and_health(self):
        for name in APP_FILES:
            with self.subTest(name=name):
                request = Request(self.server.url + name)
                with self.opener.open(request, timeout=3) as response:
                    self.assertEqual(response.status, 200)
                    self.assertTrue(response.read())
        self.assertEqual(self.call('../main.py')[0], 404)
        self.assertEqual(self.call('/%2e%2e/main.py')[0], 404)
        status, result = self.call('api/health')
        self.assertEqual(status, 200)
        self.assertEqual(result['service'], 'ems-pairing')
        self.assertFalse(result['paired'])
        self.assertIn('fall-alerts', result['capabilities'])

    def test_one_time_pair_reconnect_and_revocation(self):
        code = self.pairings.issue()
        wrong = '000000' if code != '000000' else '000001'
        self.assertEqual(self.call('api/pair', 'POST', {'code': wrong})[0], 400)
        status, data = self.call('api/pair', 'POST', {'code': code})
        self.assertEqual(status, 200)
        self.assertTrue(data['deviceId'].startswith('EMS-'))
        self.assertEqual(self.pairings.current_code(), None)
        self.assertEqual(self.call('api/pair', 'POST', {'code': code})[0], 200)
        paired_opener = self.opener
        self.opener = build_opener(HTTPCookieProcessor(http.cookiejar.CookieJar()))
        self.assertEqual(self.call('api/pair', 'POST', {'code': code})[0], 400)
        self.opener = paired_opener
        status, health = self.call('api/health')
        self.assertTrue(health['paired'])
        self.assertEqual(health['pairId'], data['pairId'])
        status, _ = self.call(f"api/pair/{data['pairId']}", 'DELETE')
        self.assertEqual(status, 200)
        self.assertEqual(self.call('api/health')[1]['paired'], False)

    def test_write_requires_mobile_marker_and_same_origin_referer(self):
        code = self.pairings.issue()
        self.call('api/pair', 'POST', {'code': code})
        request = Request(self.server.url + 'api/pair/not-a-phone', method='DELETE',
                          headers={'Referer': 'http://127.0.0.1:1/devices.html'})
        with self.assertRaises(HTTPError) as caught:
            self.opener.open(request, timeout=3)
        self.assertEqual(caught.exception.code, 403)

    def test_rejects_virtual_or_public_addresses(self):
        self.assertTrue(is_private_lan('192.168.140.1'))
        self.assertFalse(is_private_lan('8.8.8.8'))
        self.assertFalse(is_private_lan('::1'))
        with self.assertRaises(ValueError):
            start_app_server('8.8.8.8', 0, APP_DIR, Path(self.temp.name)/'bad.sqlite')

    def test_real_family_app_pairing_ui_and_reconnection(self):
        import shutil
        try:
            from playwright.sync_api import sync_playwright, expect
        except ImportError:
            self.skipTest('Playwright is optional')
        edge = shutil.which('msedge') or r'C:\\Program Files (x86)\\Microsoft\\Edge\\Application\\msedge.exe'
        if not Path(edge).is_file():
            self.skipTest('Microsoft Edge not installed')
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(executable_path=edge, headless=True)
            page = browser.new_page(viewport={'width': 390, 'height': 844})
            errors = []
            page.on('pageerror', lambda error: errors.append(str(error)))
            page.goto(self.server.url + 'devices.html', wait_until='networkidle')
            status = page.locator('#pair-state')
            expect(status).to_have_text('未绑定')
            code = self.pairings.current_code() or self.pairings.issue()
            page.locator('#pair-code').fill(code)
            page.locator('#pair-form button').click()
            expect(status).to_have_text('已连接')
            expect(page.locator('#pair-title')).to_have_text(self.pairings.device_id)
            page.goto(self.server.url + 'index.html', wait_until='networkidle')
            expect(page.locator('.home-device .device-info small')).to_contain_text(self.pairings.device_id)
            for route in ('events.html', 'care.html', 'reminder.html', 'devices.html'):
                page.goto(self.server.url + route, wait_until='networkidle')
                page.wait_for_function("window.EMSDevice?.state.mode === 'online'")
            port = self.server.server_port
            device_id = self.pairings.device_id
            stop_app_server(self.server, self.thread)
            page.locator('#pair-retry').click()
            expect(status).to_have_text('离线', timeout=9000)
            self.server, self.thread = start_app_server('127.0.0.1', port, APP_DIR, self.pairings.path)
            self.pairings = self.server.pairings
            expect(status).to_have_text('已连接', timeout=12000)
            expect(page.locator('#pair-title')).to_have_text(device_id)
            page.locator('#pair-unlink').click()
            page.locator('#pair-unlink').click()
            expect(status).to_have_text('未绑定')
            page.reload(wait_until='networkidle')
            expect(status).to_have_text('未绑定')
            page.locator('#pair-code').fill(self.pairings.issue())
            page.locator('#pair-form button').click()
            expect(status).to_have_text('已连接')
            self.pairings.revoke_all()
            page.reload()
            expect(status).to_have_text('未绑定')
            self.assertEqual(errors, [])
            browser.close()


if __name__ == '__main__':
    unittest.main()
