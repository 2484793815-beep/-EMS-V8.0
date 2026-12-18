import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')

from PySide6.QtCore import QSettings
from PySide6.QtWidgets import QApplication

from ui.mobile_dialog import MobileDialog
from ui.dashboard import MainDashboard


class MobileDialogTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def test_app_directory_network_address_and_service_lifecycle(self):
        with tempfile.TemporaryDirectory() as temporary:
            settings = QSettings(str(Path(temporary) / 'settings.ini'), QSettings.Format.IniFormat)
            with patch('ui.mobile_dialog.QSettings', return_value=settings):
                dialog = MobileDialog()
            self.assertEqual(Path(dialog.folder.text()), Path('F:/TMP/EMS-app'))
            self.assertFalse(dialog.address.currentData().startswith('127.'))
            dialog.address.setCurrentIndex(dialog.address.findData('127.0.0.1'))
            dialog.port.setMinimum(0)
            dialog.port.setValue(0)
            with patch.object(Path, 'home', return_value=Path(temporary)):
                dialog.toggle_button.click()
            self.addCleanup(dialog.stop)
            self.assertIsNotNone(dialog.server)
            self.assertEqual(dialog.server.app_dir, Path('F:/TMP/EMS-app').resolve())
            self.assertTrue(dialog.thread.is_alive())
            code = dialog.pairings.current_code()
            self.assertRegex(code, r'^[0-9]{6}$')
            dialog.hide()
            self.assertTrue(dialog.thread.is_alive())
            worker = dialog.thread
            dialog.stop()
            self.assertFalse(worker.is_alive())
            self.assertIsNone(dialog.server)
            dashboard = MainDashboard()
            self.assertTrue(hasattr(dashboard, 'mobile_link_button'))
            dashboard.close()
            dialog.close()


if __name__ == '__main__':
    unittest.main()
