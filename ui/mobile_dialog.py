"""Start and control the family-app LAN service from the EMS desktop UI."""
import os
import sqlite3
from pathlib import Path

from PySide6.QtCore import QSettings, Qt, QTimer
from PySide6.QtNetwork import QNetworkInterface
from PySide6.QtWidgets import (QComboBox, QDialog, QFileDialog, QFormLayout,
                               QHBoxLayout, QLabel, QLineEdit, QMessageBox,
                               QPushButton, QSpinBox, QVBoxLayout)

from modules.device_status import audio_devices
from tools.mobile_app_server import is_private_lan, start_app_server, stop_app_server


class MobileDialog(QDialog):
    def __init__(self, parent=None, *, snapshot=None):
        super().__init__(parent)
        self.snapshot = snapshot
        self.setWindowTitle('手机连接 · EMS 家属端')
        self.resize(490, 360)
        self.server = self.thread = None
        self.settings = QSettings('EMS', 'FamilyLink')
        layout = QVBoxLayout(self)
        note = QLabel('手机和监护设备接入同一个可信 Wi-Fi。当前使用局域网 HTTP，请勿开放公网。')
        note.setWordWrap(True)
        layout.addWidget(note)
        form = QFormLayout()
        layout.addLayout(form)

        self.address = QComboBox()
        self.refresh_addresses()
        form.addRow('本机网卡', self.address)
        self.port = QSpinBox()
        self.port.setRange(1024, 65535)
        self.port.setValue(self.settings.value('port', 8000, type=int))
        form.addRow('端口', self.port)
        self.location = QLineEdit()
        self.location.setMaxLength(32)
        self.location.setPlaceholderText('例如：一楼客厅（可留空）')
        self.location.setText(self.settings.value('location', os.getenv('EMS_DEVICE_LOCATION', ''), type=str))
        form.addRow('安装位置', self.location)
        folder = QHBoxLayout()
        self.folder = QLineEdit()
        default_app = Path('F:/TMP/EMS-app')
        self.folder.setText(os.environ.get('EMS_APP_DIR') or str(default_app))
        folder.addWidget(self.folder)
        self.choose = QPushButton('选择目录')
        self.choose.clicked.connect(self.browse)
        folder.addWidget(self.choose)
        form.addRow('家属端网页', folder)

        self.toggle_button = QPushButton('启动连接服务')
        self.toggle_button.clicked.connect(self.toggle_service)
        layout.addWidget(self.toggle_button)
        self.info = QLabel()
        self.info.setTextFormat(Qt.TextFormat.PlainText)
        self.info.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        self.info.setWordWrap(True)
        layout.addWidget(self.info)
        self.pin = QLabel()
        self.pin.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.pin.setStyleSheet('font-size: 19px; font-weight: bold; padding: 5px')
        layout.addWidget(self.pin)

        actions = QHBoxLayout()
        self.generate = QPushButton('生成新配对码')
        self.generate.clicked.connect(self.new_code)
        self.revoke = QPushButton('撤销所有手机授权')
        self.revoke.clicked.connect(self.revoke_all)
        self.test_alert_button = QPushButton('发送测试报警到手机')
        self.test_alert_button.setObjectName('testMobileAlert')
        self.test_alert_button.setAccessibleDescription('向已绑定手机网页发送有明确标记的测试事件；不会触发设备警报或邮件')
        self.test_alert_button.clicked.connect(self.send_test_alert)
        actions.addWidget(self.generate)
        actions.addWidget(self.revoke)
        layout.addLayout(actions)
        self.test_alert_button.setAutoDefault(False)
        layout.addWidget(self.test_alert_button)
        self.test_feedback = QLabel()
        self.test_feedback.setWordWrap(True)
        layout.addWidget(self.test_feedback)
        layout.addWidget(QLabel('关闭本窗口不停止服务；退出 EMS 时自动停止。授权保存在设备端。'))
        self.timer = QTimer(self)
        self.timer.timeout.connect(self.show_code)
        self.timer.timeout.connect(self.publish_status)
        self.update_controls()

    def refresh_addresses(self):
        previous = self.address.currentData() or self.settings.value('host', '')
        self.address.clear()
        for interface in QNetworkInterface.allInterfaces():
            if not interface.flags() & QNetworkInterface.InterfaceFlag.IsUp:
                continue
            name = interface.humanReadableName()
            if any(part in name.casefold() for part in ('vmware', 'virtualbox', 'vbox', 'hyper-v', 'vethernet', 'wsl', 'docker')):
                continue
            for entry in interface.addressEntries():
                address = entry.ip().toString()
                if is_private_lan(address):
                    self.address.addItem(f'{name} · {address}', address)
        if not self.address.count():
            self.address.addItem('未检测到实体局域网网卡', '')
        self.address.addItem('仅本机调试 · 127.0.0.1', '127.0.0.1')
        index = self.address.findData(previous)
        self.address.setCurrentIndex(max(index, 0))

    def showEvent(self, event):
        if not self.server:
            self.refresh_addresses()
        super().showEvent(event)

    def browse(self):
        path = QFileDialog.getExistingDirectory(self, '选择独立的 EMS-app 文件夹', self.folder.text())
        if path:
            self.folder.setText(path)

    def toggle_service(self):
        if self.server:
            self.stop()
            return
        try:
            self.server, self.thread = start_app_server(
                self.address.currentData(), self.port.value(), self.folder.text().strip(),
                Path.home() / '.ems' / 'phones.sqlite3', location=self.location.text())
        except (OSError, ValueError, sqlite3.Error) as exc:
            QMessageBox.warning(self, '无法启动连接服务', str(exc))
            return
        self.pairings = self.server.pairings
        self.settings.setValue('location', self.location.text().strip())
        self.publish_status()
        for key, value in [('host', self.address.currentData()),
                           ('port', self.port.value()), ('folder', self.folder.text().strip())]:
            self.settings.setValue(key, value)
        self.update_controls()
        self.new_code()

    def publish_status(self):
        # The timer continues when the dialog is hidden. Only this Qt thread
        # touches the controller and queries system audio endpoints.
        if self.server:
            self.server.diagnostics.publish(self.snapshot() if self.snapshot else None, audio_devices())

    def update_controls(self):
        running = self.server is not None
        for widget in (self.folder, self.choose, self.address, self.port, self.location):
            widget.setEnabled(not running)
        self.generate.setEnabled(running)
        self.revoke.setEnabled(running)
        self.test_alert_button.setEnabled(running)
        self.test_feedback.setText('仅测试已绑定手机的前台网页，不触发现场告警或邮件。' if running else '')
        self.toggle_button.setText('停止连接服务' if running else '启动连接服务')
        if running:
            self.info.setText(f'设备编号：{self.pairings.device_id}\n手机浏览器打开：{self.server.url}')
            self.timer.start(1000)
        else:
            self.info.setText('选择 F:\\TMP\\EMS-app 独立 App 目录、端口和实体 Wi-Fi 网卡后启动。')
            self.pin.clear()
            self.timer.stop()

    def new_code(self):
        self.pairings.issue()
        self.show_code()

    def show_code(self):
        if self.server:
            code = self.pairings.current_code()
            self.pin.setText(f'配对码  {code}  ·  5 分钟内一次有效' if code else '当前无有效配对码')

    def send_test_alert(self):
        if not self.server:
            return
        self.server.phone_test.publish()
        self.test_feedback.setText('已生成测试报警。请查看已绑定手机的前台网页，通常约 2 秒内弹窗。')

    def revoke_all(self):
        answer = QMessageBox.question(self, '撤销授权', '全部绑定的手机都需要重新配对。确定撤销吗？')
        if answer != QMessageBox.StandardButton.Yes:
            return
        try:
            self.pairings.revoke_all()
            self.pin.setText('已撤销全部手机授权')
        except (OSError, sqlite3.Error):
            QMessageBox.warning(self, '撤销失败', '无法写入设备授权库，请检查设备存储。')

    def stop(self):
        if self.server:
            stop_app_server(self.server, self.thread)
            self.server = self.thread = None
            self.update_controls()
