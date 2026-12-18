import json
import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from modules import event_store
from tools.mobile_app_server import start_app_server, stop_app_server

APP = Path(os.environ.get('EMS_APP_DIR', 'F:/TMP/EMS-app'))


class FallAlertTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.log = str(Path(tmp.name) / 'events.jsonl')
        mocked_path = patch.object(event_store, 'events_path', return_value=self.log)
        mocked_path.start()
        self.addCleanup(mocked_path.stop)
        self.server, self.thread = start_app_server('127.0.0.1', 0, APP, Path(tmp.name) / 'pair.sqlite3')
        self.addCleanup(stop_app_server, self.server, self.thread)

    def record(self, kind='fall_suspected', detail='模拟跌倒'):
        return event_store.record_event('alert', kind, detail, detail)

    def test_read_only_feed_and_audio_range(self):
        older = self.record()
        self.record('emergency_confirmed')
        newer = self.record()
        url = self.server.url
        with self.assertRaises(HTTPError) as error:
            urlopen(url + 'api/events', timeout=4)
        self.assertEqual(error.exception.code, 401)
        _, token = self.server.pairings.bind(self.server.pairings.issue())
        req = Request(url + 'api/events', headers={'Cookie': 'ems_pair_v1=' + token})
        with urlopen(req, timeout=4) as res:
            self.assertEqual([e['id'] for e in json.load(res)['events']], [newer['id'], older['id']])
        req = Request(url + 'assets/fall-alert.mp3', headers={'Range': 'bytes=0-1'})
        with urlopen(req, timeout=4) as res:
            self.assertEqual(res.status, 206)
            self.assertEqual(res.headers.get_content_type(), 'audio/mpeg')
            self.assertEqual(res.read(), (APP / 'assets/fall-alert.mp3').read_bytes()[:2])
        self.server.pairings.revoke_all()
        req = Request(url + 'api/events', headers={'Cookie': 'ems_pair_v1=' + token})
        with self.assertRaises(HTTPError) as error:
            urlopen(req, timeout=4)
        self.assertEqual(error.exception.code, 401)

    def test_detection_records_before_local_alarm_and_avoids_double_trigger(self):
        from main import Controller
        device = SimpleNamespace(alert_state=None, ui=Mock(), hw=Mock(), log=Mock(),
                                 _safe_record=event_store.record_event)
        def check_log(**_):
            self.assertEqual(len(event_store.read_events(type_='fall_suspected')), 1)
        device.hw.alert_with_voice.side_effect = check_log
        Controller.trigger_local_alarm(device)
        Controller.trigger_local_alarm(device)
        device.hw.alert_with_voice.assert_called_once_with(active=True)
        self.assertEqual(device.alert_state, 'confirming')

    def test_phone_browser_alarm_flow(self):
        try:
            from playwright.sync_api import sync_playwright, expect
        except ImportError:
            self.skipTest('Playwright unavailable')
        edge = Path('C:/Program Files (x86)/Microsoft/Edge/Application/msedge.exe')
        if not edge.is_file():
            self.skipTest('Microsoft Edge unavailable')
        self.record(detail='旧跌倒不补响')
        with sync_playwright() as pw:
            browser = pw.chromium.launch(executable_path=str(edge), headless=True)
            page = browser.new_page(viewport={'width': 390, 'height': 844})
            errors = []
            page.on('pageerror', lambda e: errors.append(str(e)))
            page.add_init_script("""window.playCalls = []; window.blockAudio = false;
              const play = HTMLMediaElement.prototype.play;
              HTMLMediaElement.prototype.play = function () {
                window.playCalls.push(this);
                if (window.blockAudio) return Promise.reject(new DOMException('Blocked', 'NotAllowedError'));
                return play.call(this);
              };""")
            page.goto(self.server.url)
            expect(page.locator('#pair-state')).to_have_text('未绑定')
            page.locator('#pair-code').fill(self.server.pairings.issue())
            page.locator('#pair-form button').click()
            expect(page.locator('#pair-state')).to_have_text('已连接')
            toggle = page.locator('.fall-alert-panel button')
            expect(page.locator('.fall-alert-panel p')).to_contain_text('点此开启声音')
            alarm = page.locator('#ems-fall-alert')
            expect(alarm).not_to_be_visible()
            toggle.click()
            expect(toggle).to_have_text('关闭报警声音')
            self.record(detail='第一条实时跌倒')
            expect(alarm).to_be_visible(timeout=7500)
            expect(alarm).to_have_class('ems-alarm-card')
            expect(alarm).not_to_have_class('is-test-alert')
            expect(alarm.locator('[data-fall-meta]')).not_to_contain_text('测试报警')
            expect(alarm.locator('[data-fall-detail]')).to_have_text('第一条实时跌倒')
            expect(alarm.locator('[data-fall-audio]')).to_have_text('正在播放报警声音。')
            page.wait_for_function("() => playCalls.at(-1).currentTime > 0 && !playCalls.at(-1).paused")
            self.assertTrue(page.evaluate("playCalls.at(-1).currentSrc.endsWith('/assets/fall-alert.mp3')"))
            self.record('emergency_confirmed')
            alarm.locator('[data-fall-stop]').click()
            expect(alarm).not_to_be_visible()
            self.assertTrue(page.evaluate('playCalls.at(-1).paused'))
            # Refresh must not replay the stopped incident or its escalation.
            page.reload()
            expect(page.locator('.fall-alert-panel p')).to_contain_text('点此开启声音')
            expect(alarm).not_to_be_visible()
            self.assertEqual(page.evaluate('playCalls.length'), 0)
            toggle.click()
            expect(toggle).to_have_text('关闭报警声音')
            page.evaluate('window.blockAudio = true')
            self.record(detail='第二条实时跌倒')
            expect(alarm).to_be_visible(timeout=7500)
            expect(alarm.locator('[data-fall-detail]')).to_have_text('第二条实时跌倒')
            expect(alarm.locator('[data-fall-audio]')).to_contain_text('无法自动播放')
            page.evaluate('window.blockAudio = false')
            alarm.locator('[data-fall-play]').click()
            expect(alarm.locator('[data-fall-audio]')).to_have_text('正在播放报警声音。')
            alarm.locator('[data-fall-stop]').click()
            expect(alarm).not_to_be_visible()
            self.assertEqual(errors, [])
            browser.close()
