"""Step 05: isolated HTTP service, local dates, browser navigation and stale states."""
import json
import os
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from playwright.sync_api import expect, sync_playwright
from tools.mobile_app_server import start_app_server, stop_app_server

APP = Path(os.environ.get('EMS_APP_DIR', 'F:/TMP/EMS-app'))
EDGE = Path('C:/Program Files (x86)/Microsoft/Edge/Application/msedge.exe')


class SummaryTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        now = datetime.now().replace(hour=0, minute=1, second=0, microsecond=0)
        stamp = now.astimezone(timezone.utc).isoformat()
        old = (now - timedelta(days=1)).astimezone().isoformat()
        self.rows = [dict(id=f'a{i}', time=stamp, category='activity', title=f'活动{i}') for i in range(205)]
        alert = dict(time=old, category='alert', type='fall_suspected', title='疑似跌倒')
        self.rows.extend([dict(alert, id='1old', handling='contacted'),
                          dict(alert, id='upgrade', type='emergency_confirmed', relatedId='1old', handling='received'),
                          dict(alert, id='legacy', ack={'by': '家属', 'at': old}),
                          dict(alert, id='test', testOnly=True, time=stamp)])
        self.server, thread = start_app_server('127.0.0.1', 0, APP, Path(tmp.name)/'pair.db',
                                               event_reader=lambda limit, **kw: self.rows[:limit])
        self.addCleanup(stop_app_server, self.server, thread)
        self.url = self.server.url

    def test_global_read_only_counts(self):
        url = self.url + 'api/summary'
        with self.assertRaises(HTTPError) as error:
            urlopen(url)
        self.assertEqual(error.exception.code, 401)
        _, token = self.server.pairings.bind(self.server.pairings.issue())
        before = json.dumps(self.rows)
        def get(query=''):
            with urlopen(Request(url+query, headers={'Cookie': 'ems_pair_v1='+token})) as response:
                return json.load(response)
        self.server.diagnostics.publish({'running': False, 'talking': False}, (None, None))
        data = get('?category=alert&limit=100')
        self.assertEqual((data['activity'], data['deviceCount'], data['alert']), (205, 0, 0))
        self.assertEqual(data['dayStart'][:10], data['date'])
        self.assertNotEqual(data['dayEnd'][:10], data['date'])
        self.assertFalse(data['running'])
        self.assertTrue(data['sampledAt'])
        self.assertEqual((data['today'], data['pending'], len(data['recent'])), (205, 1, 4))
        self.assertEqual([e['id'] for e in data['events']], ['1old', 'legacy'])
        self.assertEqual(data['firstPending']['handling'], 'contacted')
        self.assertEqual(json.dumps(self.rows), before)
        self.rows.clear()
        empty = get()
        self.assertEqual((empty['pending'], empty['today'], empty['recent']), (0, 0, []))
        self.server.pairings.revoke_all()
        with self.assertRaises(HTTPError) as error:
            get()
        self.assertEqual(error.exception.code, 401)

    @unittest.skipUnless(EDGE.exists(), 'Edge unavailable')
    def test_home_links_and_unknown(self):
        with sync_playwright() as pw:
            browser = pw.chromium.launch(executable_path=str(EDGE), headless=True)
            page = browser.new_page(viewport={'width': 390, 'height': 844})
            page.add_init_script('Date.now = () => 946684800000')
            errors = []
            page.on('pageerror', lambda err: errors.append(str(err)))
            page.goto(self.url+'index.html')
            expect(page.locator('#home-sub')).to_contain_text('绑定')
            expect(page.locator('#home-meta')).to_be_empty()
            page.goto(self.url+'devices.html')
            page.fill('#pair-code', self.server.pairings.issue())
            page.click('#pair-form button')
            expect(page.locator('#pair-state')).to_have_text('已连接')
            self.server.diagnostics.publish({'running': False, 'talking': False}, (None, None))
            page.goto(self.url+'index.html')
            expect(page.locator('#home-title')).to_have_text('监护已停止')
            expect(page.locator('#home-meta')).to_contain_text('今日事件 205 条')
            expect(page.locator('#home-meta')).to_contain_text('待确认告警 1 条')
            page.click('#home-action')
            expect(page.locator('[id=\"1old\"][open]')).to_be_in_viewport()
            expect(page.locator('#events-lead')).to_contain_text('今日事件 205 条 · 待确认告警 1 条')
            page.click('[data-filter="device"]')
            expect(page.locator('#filter-count')).to_have_text('0 条')
            expect(page.locator('#events-lead')).to_contain_text('今日事件 205 条 · 待确认告警 1 条')
            page.goto(self.url+'index.html')
            page.locator('#home-recent a').first.click()
            expect(page.locator('#a0[open]')).to_be_in_viewport()
            page.goto(self.url+'index.html')
            expect(page.locator('#home-action')).to_be_visible()
            def stale(route):
                response = route.fetch()
                route.fulfill(json=dict(response.json(), serverTime='2000-01-01T00:00:00Z'))
            page.route('**/api/summary', stale)
            page.evaluate('EMS.refreshRemoteEvents()')
            expect(page.locator('#home-title')).to_have_text('状态未知')
            expect(page.locator('#home-meta')).to_be_empty()
            page.unroute('**/api/summary')
            page.evaluate('EMS.refreshRemoteEvents()')
            expect(page.locator('#home-action')).to_be_visible()
            self.server.shutdown()
            expect(page.locator('#home-meta')).to_be_empty(timeout=12000)
            expect(page.locator('#home-title')).to_have_text('状态未知')
            expect(page.locator('#home-action')).to_be_hidden()
            expect(page.locator('body')).not_to_contain_text('一切平稳')
            self.assertEqual(errors, [])
            browser.close()
