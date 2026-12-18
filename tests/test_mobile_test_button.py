"""End-to-end UI check: device test button raises a marked, temporary phone alert."""
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')
from PySide6.QtCore import QSettings
from PySide6.QtWidgets import QApplication

from modules import event_store
from ui.mobile_dialog import MobileDialog

APP = Path(os.environ.get('EMS_APP_DIR', 'F:/TMP/EMS-app'))


class TestButtonFlow(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def test_preview_expires_and_is_per_service(self):
        from modules.mobile_alert_test import PhoneAlertTest
        preview = PhoneAlertTest()
        with patch('modules.mobile_alert_test.monotonic', return_value=1):
            preview.publish()
            self.assertTrue(preview.snapshot()['testOnly'])
            self.assertIsNone(PhoneAlertTest().snapshot())
        with patch('modules.mobile_alert_test.monotonic', return_value=17):
            self.assertIsNone(preview.snapshot())

    def test_device_button_creates_marked_temporary_alert(self):
        try:
            from playwright.sync_api import sync_playwright, expect
        except ImportError:
            self.skipTest('Playwright unavailable')
        edge = Path('C:/Program Files (x86)/Microsoft/Edge/Application/msedge.exe')
        if not edge.is_file():
            self.skipTest('Microsoft Edge unavailable')
        with tempfile.TemporaryDirectory() as temp:
            log = str(Path(temp) / 'events.jsonl')
            patcher = patch.object(event_store, 'events_path', return_value=log)
            patcher.start()
            before = event_store.read_events(path=log)
            settings = QSettings(str(Path(temp)/'ui.ini'), QSettings.Format.IniFormat)
            with patch('ui.mobile_dialog.QSettings', return_value=settings):
                dialog = MobileDialog()
            try:
                dialog.address.setCurrentIndex(dialog.address.findData('127.0.0.1'))
                self.assertFalse(dialog.test_alert_button.isEnabled())
                dialog.folder.setText(str(APP))
                dialog.port.setMinimum(0)
                dialog.port.setValue(0)
                with patch.object(Path, 'home', return_value=Path(temp)):
                    dialog.toggle_button.click()
                self.assertIsNotNone(dialog.server)
                with sync_playwright() as pw:
                    browser = pw.chromium.launch(executable_path=str(edge), headless=True)
                    page = browser.new_page(viewport={'width': 390, 'height': 844})
                    page.set_default_timeout(7000)
                    page.add_init_script("""const originalPlay = HTMLMediaElement.prototype.play;
                        HTMLMediaElement.prototype.play = function() {
                          window.audio = this; return originalPlay.call(this);
                        };""")
                    errors = []
                    page.on('pageerror', lambda error: errors.append(str(error)))
                    page.goto(dialog.server.url)
                    page.locator('#pair-code').fill(dialog.pairings.current_code())
                    page.locator('#pair-form button').click()
                    expect(page.locator('#pair-state')).to_have_text('已连接')
                    expect(page.locator('.fall-alert-panel p')).to_contain_text('点此开启声音')
                    page.locator('.fall-alert-panel button').click()
                    expect(page.locator('.fall-alert-panel button')).to_have_text('关闭报警声音')
                    dialog.test_alert_button.click()
                    expect(page.locator('#ems-fall-alert')).to_be_visible(timeout=5000)
                    expect(page.locator('#ems-fall-alert')).to_have_class('ems-alarm-card is-test-alert')
                    expect(page.locator('#ems-fall-title')).to_have_text('测试报警 · 跌倒提示')
                    expect(page.locator('[data-fall-meta]')).to_contain_text('测试报警')
                    expect(page.locator('[data-fall-detail]')).to_contain_text('测试')
                    self.assertIn('不会触发设备声光报警或邮件', page.locator('[data-fall-detail]').inner_text())
                    expect(page.locator('[data-fall-audio]')).to_contain_text('测试报警声音正在循环播放')
                    self.assertEqual(event_store.read_events(path=log), before)
                    page.wait_for_function('() => audio.loop && !audio.paused && audio.currentTime > 0')
                    self.assertTrue(page.evaluate("audio.currentSrc.endsWith('/assets/fall-alert.mp3')"))
                    self.assertFalse(Path(log).exists())
                    page.locator('[data-fall-confirm]').click()
                    self.assertTrue(page.evaluate('audio.paused'))
                    expect(page.locator('#ems-fall-alert')).not_to_be_visible()
                    with page.expect_response(lambda r: r.url.endswith('/api/events')) as response:
                        pass
                    self.assertEqual(response.value.json()['events'], [])
                    expect(page.locator('#ems-fall-alert')).not_to_be_visible()
                    self.assertEqual(event_store.read_events(path=log), before)
                    dialog.test_alert_button.click()
                    expect(page.locator('#ems-fall-title')).to_be_visible(timeout=6000)
                    event_store.record_event('alert', 'fall_suspected', '跌倒风险提示', '独立的真实事件通道')
                    expect(page.locator('#ems-fall-title')).to_have_text('跌倒风险提示', timeout=6000)
                    expect(page.locator('[data-fall-confirm]')).not_to_be_visible()
                    page.locator('[data-fall-stop]').click()
                    self.assertEqual(len(event_store.read_events(path=log)), 1)
                    self.assertEqual(errors, [])
                    browser.close()
            finally:
                dialog.stop()
                dialog.close()
                patcher.stop()


if __name__ == '__main__':
    unittest.main()
