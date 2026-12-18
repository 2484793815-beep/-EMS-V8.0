"""Step 03: simulated terminal inputs, real HTTP and mobile-width web UI."""
import json
import os
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import Mock, patch
from urllib.error import HTTPError
from urllib.request import Request, urlopen

os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')
from modules.ai_engine import VideoWorker
from modules.device_status import DeviceStatus, monitor_snapshot
from tools.mobile_app_server import start_app_server, stop_app_server

APP = Path(os.getenv('EMS_APP_DIR', 'F:/TMP/EMS-app'))


def sample(**overrides):
    values = dict(running=True, scanned=True, source=1, frame=time.monotonic(), loaded=True,
                  inference=True, alert=None, talking=False)
    return {**values, **overrides}


class DeviceStatusTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.db = Path(tmp.name) / 'phones.sqlite3'
        self.device = DeviceStatus('EMS-example', self.db)

    def test_location_is_used_for_new_events(self):
        from main import Controller
        from PySide6.QtCore import QSettings
        cfg = QSettings(str(self.db.with_suffix('.ini')), QSettings.Format.IniFormat)
        with patch('main.QSettings', return_value=cfg), patch('main.record_event') as record:
            controller = Mock()
            controller._device_location.side_effect = lambda: Controller._device_location(controller)
            cfg.setValue('location', ' 二楼书房 ')
            Controller._safe_record(controller, 'alert', 'fall_suspected', '跌倒风险提示')
            self.assertEqual(record.call_args.kwargs['location'], '二楼书房')
            cfg.setValue('location', '')
            self.assertEqual(controller._device_location(), '未设置')

    def test_monitor_modes_and_snapshot_expiry(self):
        self.assertEqual(self.device.status()['device']['location'], '未设置')
        for mode, changes in [('monitoring', {}), ('starting', dict(scanned=False)),
                              ('stopped', dict(running=False)), ('no_signal', dict(source=None)),
                              ('no_signal', dict(frame=time.monotonic()-4)), ('preview', dict(loaded=False)),
                              ('preview', dict(inference=False)), ('test', dict(source='video'))]:
            with self.subTest(mode=mode):
                self.device.publish(sample(**changes), ('mic', 'speaker'))
                self.assertEqual(self.device.status()['monitor']['state'], mode)
        with patch('modules.device_status.time.monotonic', return_value=time.monotonic()+10):
            self.assertEqual(self.device.status()['monitor']['state'], 'unknown')
            self.assertEqual(self.device.status()['monitor']['alert'], 'unknown')

    def test_audio_disk_and_last_result_are_not_live_claims(self):
        self.device.publish(sample(alert='confirming'), ('USB 话筒', False))
        with patch('modules.device_status.shutil.disk_usage', side_effect=OSError):
            result = self.device.status(check=True)
        items = {r['id']:r for r in result['checks']}
        self.assertEqual(items['mic']['state'], 'detected')
        self.assertIn('USB 话筒', items['mic']['detail'])
        self.assertEqual(items['speaker']['state'], 'fail')
        self.assertEqual(items['disk']['state'], 'unknown')
        self.assertEqual(result['monitor']['alert'], 'confirming')
        other = DeviceStatus('EMS-other', self.db)
        self.assertIsNone(other.status()['lastCheck'])
        restored = DeviceStatus('EMS-example', self.db).status()
        self.assertEqual(restored['lastCheck']['checks'], result['checks'])
        self.assertEqual(restored['monitor']['state'], 'unknown')

    def test_worker_source_switch_and_inference(self):
        worker = VideoWorker()
        cap = Mock()
        cap.isOpened.return_value = True
        worker.model = Mock()
        worker.model.track.return_value = []
        with patch.object(worker, '_open_camera', return_value=cap):
            worker._perform_camera_switch(2)
        worker.last_capture_at = time.monotonic()
        worker._predict(None)
        with patch.object(worker, 'isRunning', return_value=True):
            snap = monitor_snapshot(worker, True, None)
            self.assertEqual(snap['source'], 2)
            self.assertTrue(snap['inference'])
            worker.model.track.side_effect = RuntimeError('test inference failure')
            worker._predict(None)
            self.assertFalse(monitor_snapshot(worker, True, None)['inference'])
        with patch.object(worker, '_open_camera', return_value=cap):
            worker._perform_camera_switch(1)
        self.assertIsNone(worker.last_capture_at)
        self.assertIsNone(worker.inference_ok)

    def start(self):
        self.server, self.thread = start_app_server('127.0.0.1', 0, APP, self.db, location='一楼走廊')
        self.addCleanup(stop_app_server, self.server, self.thread)
        self.server.diagnostics.publish(sample(), ('USB 话筒', 'USB 音箱'))

    def test_paired_only_and_revocation(self):
        self.start()
        phone, token = self.server.pairings.bind(self.server.pairings.issue())
        for route in ['device/status', 'selfcheck']:
            url = self.server.url + 'api/' + route
            with self.assertRaises(HTTPError) as exc:
                urlopen(url, timeout=3)
            self.assertEqual(exc.exception.code, 401)
            req = Request(url, headers={'Cookie': 'ems_pair_v1=' + token})
            with urlopen(req, timeout=3) as response:
                result = json.load(response)
            self.assertEqual(result['device']['id'], self.server.pairings.device_id)
            self.assertEqual(result['device']['source'], '摄像头 2')
            self.assertEqual(result['device']['location'], '一楼走廊')
            if route == 'device/status':
                self.assertIsNone(result['lastCheck'])
            else:
                self.assertEqual(len(result['checks']), 6)
        self.server.pairings.revoke(phone)
        with self.assertRaises(HTTPError) as exc:
            urlopen(req, timeout=3)
        self.assertEqual(exc.exception.code, 401)

    def test_dialog_supplies_live_snapshot_and_persists_location(self):
        from PySide6.QtCore import QSettings
        from PySide6.QtWidgets import QApplication
        from ui.mobile_dialog import MobileDialog
        app = QApplication.instance() or QApplication([])
        settings = QSettings(str(self.db.with_suffix('.ini')), QSettings.Format.IniFormat)
        with patch('ui.mobile_dialog.QSettings', return_value=settings), patch.object(Path,'home',return_value=self.db.parent), patch('ui.mobile_dialog.audio_devices', return_value=(None, False)):
            dialog = MobileDialog(snapshot=lambda: sample(running=False))
            try:
                dialog.port.setMinimum(0)
                dialog.port.setValue(0)
                dialog.address.setCurrentIndex(dialog.address.findData('127.0.0.1'))
                dialog.location.setText('书房')
                dialog.toggle_button.click()
                dialog.hide()
                result = dialog.server.diagnostics.status()
                self.assertEqual(result['device']['location'], '书房')
                self.assertEqual(result['monitor']['state'], 'stopped')
                self.assertTrue(dialog.timer.isActive())
                self.assertEqual(settings.value('location'), '书房')
            finally:
                dialog.stop()
                dialog.close()

    def test_bound_browser_states_and_care_summary(self):
        try:
            from playwright.sync_api import sync_playwright, expect
        except ImportError:
            self.skipTest('Playwright unavailable')
        edge = Path('C:/Program Files (x86)/Microsoft/Edge/Application/msedge.exe')
        if not edge.is_file():
            self.skipTest('Microsoft Edge unavailable')
        self.start()
        with sync_playwright() as pw:
            browser = pw.chromium.launch(executable_path=str(edge), headless=True)
            page = browser.new_page(viewport={'width':360, 'height':780})
            page.set_default_timeout(7000)
            errors = []
            page.on('pageerror', lambda error: errors.append(str(error)))
            page.goto(self.server.url)
            badge = page.locator('#device-status')
            check = page.locator('#selfcheck button')
            expect(badge).to_have_text('未绑定')
            expect(check).to_be_disabled()
            page.locator('#pair-code').fill(self.server.pairings.issue())
            self.server.diagnostics.publish(sample(), ('USB 话筒', 'USB 音箱'))
            page.locator('#pair-form button').click()
            expect(badge).to_have_text('监护中')
            expect(page.locator('[data-device=location]')).to_have_text('一楼走廊')
            expect(page.locator('[data-device=source]')).to_have_text('摄像头 2')
            expect(page.locator('#selfcheck-time')).to_have_text('暂无自检记录')
            check.click()
            expect(page.locator('[data-check=mic]')).to_contain_text('USB 话筒')
            expect(page.locator('[data-check=speaker]')).to_contain_text('已识别')
            self.assertTrue(page.evaluate('document.documentElement.scrollWidth <= innerWidth'))
            self.server.diagnostics.publish(sample(frame=time.monotonic()-8), (False, None))
            expect(badge).to_have_text('视频信号异常', timeout=6500)
            expect(page.locator('[data-check=camera]')).to_contain_text('正常')
            check.click()
            expect(page.locator('[data-check=camera]')).to_contain_text('异常')
            expect(page.locator('[data-check=mic]')).to_contain_text('异常')
            expect(page.locator('[data-check=speaker]')).to_contain_text('未知')
            page.goto(self.server.url+'care.html')
            expect(page.locator('#care-selfcheck')).to_contain_text('一楼走廊')
            expect(page.locator('#care-selfcheck')).to_contain_text('异常：摄像头')
            self.server.diagnostics.publish(sample(running=False), (None, None))
            page.goto(self.server.url+'devices.html')
            expect(badge).to_have_text('监护已停止')
            page.context.set_offline(True)
            expect(badge).to_have_text('服务离线')
            expect(check).to_be_disabled()
            self.server.diagnostics.publish(sample(source='video'), (None, None))
            page.context.set_offline(False)
            expect(badge).to_have_text('测试视频')
            expect(page.locator('#monitor-note')).to_contain_text('未监护现场')
            self.server.pairings.revoke_all()
            page.locator('#pair-retry').click()
            expect(badge).to_have_text('未绑定')
            expect(page.locator('#check-result')).not_to_be_visible()
            expect(page.locator('[data-device=location]')).to_have_text('—')
            self.assertEqual(errors, [])
            browser.close()
