"""Two browser sessions share one device event and family decision."""
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from playwright.sync_api import sync_playwright, expect

os.environ.setdefault('QT_QPA_PLATFORM','offscreen')
from PySide6.QtCore import QSettings
from PySide6.QtWidgets import QApplication
from modules import event_store
from tools.mobile_app_server import start_app_server, stop_app_server
from ui.mobile_dialog import MobileDialog

APP=Path(os.environ.get('EMS_APP_DIR','F:/TMP/EMS-app'))
EDGE=Path('C:/Program Files (x86)/Microsoft/Edge/Application/msedge.exe')

class MobileEventBrowserTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls): cls.app=QApplication.instance() or QApplication([])

    def test_two_phones_share_handling_and_note(self):
        if not EDGE.is_file(): self.skipTest('Microsoft Edge unavailable')
        with tempfile.TemporaryDirectory() as td:
            tmp=Path(td); log=tmp/'events.jsonl'
            with patch.object(event_store,'events_path',return_value=str(log)), \
                 patch('ui.mobile_dialog.QSettings',return_value=QSettings(str(tmp/'ui.ini'),QSettings.Format.IniFormat)), \
                 patch('ui.mobile_dialog.audio_devices',return_value=(None,None)), \
                 patch.object(Path,'home',return_value=tmp):
                dialog=MobileDialog();dialog.address.setCurrentIndex(dialog.address.findData('127.0.0.1'));dialog.port.setMinimum(0);dialog.port.setValue(0)
                def read_browser_events(**kw): return event_store.read_events(path=str(log),**kw)
                from tools.mobile_app_server import start_app_server
                dialog.server, dialog.thread = start_app_server('127.0.0.1',0,APP,Path(tmp)/'pair.sqlite',location='客厅',event_reader=read_browser_events)
                dialog.pairings=dialog.server.pairings; dialog.update_controls(); dialog.new_code()
                try:
                    server=dialog.server
                    incident=event_store.record_event('alert','emergency_confirmed','已确认险情','设备语音未确认',location='客厅',handling='open',delivery='app_pending',path=str(log))
                    with sync_playwright() as pw:
                        browser=pw.chromium.launch(executable_path=str(EDGE),headless=True)
                        errors=[]
                        def attach():
                            page=browser.new_page(viewport={'width':390,'height':844});page.set_default_timeout(7000);page.on('pageerror',lambda e:errors.append(str(e)))
                            page.goto(server.url+'devices.html');page.locator('#pair-code').fill(dialog.pairings.issue());page.locator('#pair-form button').click();expect(page.locator('#pair-state')).to_have_text('已连接')
                            page.goto(server.url+'events.html');expect(page.locator('#remote-event-controls')).to_be_visible()
                            expect(page.locator(f"[id='{incident['id']}']")).to_have_count(1)
                            expect(page.locator(f"[id='{incident['id']}']")).to_be_visible()
                            return page
                        first=attach();second=attach()
                        first.once('dialog',lambda d:d.accept('已电话联系，正在核实。'))
                        first.locator(f"[id='{incident['id']}'] [data-action='contacted']").click()
                        expect(first.locator(f"[id='{incident['id']}']")).to_contain_text('已联系')
                        second.reload();expect(second.locator(f"[id='{incident['id']}']")).to_contain_text('已联系')
                        second.locator("details summary").click()
                        second.once('dialog',lambda d:d.accept('已确认平安。'))
                        second.locator(f"[id='{incident['id']}'] [data-action='safe']").click()
                        expect(second.locator(f"[id='{incident['id']}']")).to_contain_text('已确认平安')
                        first.reload();expect(first.locator(f"[id='{incident['id']}']")).to_contain_text('已确认平安')
                        first.locator('[data-remote-filter="device"]').click();expect(first.locator('#filter-count')).to_have_text('0 条')
                        first.locator('[data-remote-filter="all"]').click();expect(first.locator(f"[id='{incident['id']}']")).to_be_visible()
                        stored=event_store.read_events(path=str(log))[0]
                        self.assertEqual(stored['ack']['by'],'家属')
                        self.assertEqual(stored['handling'],'safe')
                        expect(first.locator('#events-lead')).to_contain_text('待确认告警 0 条')
                        self.assertEqual(errors,[])
                        browser.close()
                finally: dialog.stop();dialog.close()

if __name__=='__main__': unittest.main()
