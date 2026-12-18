import logging
import os
import platform
import subprocess
import sys
import threading
import time
from queue import Empty, SimpleQueue

import cv2
import numpy as np
from PySide6.QtCore import Qt, QTimer, QSettings
from PySide6.QtGui import QIcon, QPixmap
from PySide6.QtWidgets import QApplication, QFileDialog, QMainWindow

from modules._resource import ensure_runtime_dirs, resource_path
from modules.ai_engine import VideoWorker
from modules.email_notifier import EmailNotifier
from modules.family_contacts import Directory, Conflict, recipients
import sqlite3
from modules.event_store import record_event, advance_incident
from modules.hardware_ctrl import HardwareManager
from modules.logger import Logger
from ui.dashboard import MainDashboard
from ui.setup_dialog import SetupDialog

try:
    from dotenv import load_dotenv
except ImportError:
    def load_dotenv(*_args, **_kwargs):
        return False


if sys.stdout is None:
    sys.stdout = open(os.devnull, "w")
if sys.stderr is None:
    sys.stderr = open(os.devnull, "w")

os.environ["OPENCV_LOG_LEVEL"] = "FATAL"
os.environ["OPENCV_FFMPEG_LOGLEVEL"] = "-8"
os.environ["OPENCV_VIDEOIO_DEBUG"] = "0"

np.set_printoptions(suppress=True)

for logger_name in ("ultralytics", "faster_whisper", "PIL", "matplotlib"):
    logging.getLogger(logger_name).setLevel(logging.ERROR)

load_dotenv(resource_path(".env"))


class Controller(QMainWindow):
    def __init__(self):
        super().__init__()
        self.os_type = platform.system()
        self.available_cams = []
        self.contacts = []
        self.is_fall_ongoing = False
        self.fall_start_time = None

        self.setWindowTitle("EMS 居家守护")
        self.resize(1200, 730)
        self.setMinimumSize(900, 560)
        self._apply_window_icon()

        self.ui = MainDashboard()
        self.setCentralWidget(self.ui)
        self.mobile_dialog = None
        self.ui.mobile_link_button.clicked.connect(self.show_mobile_dialog)

        self.log = Logger()
        self.log.signal.message.connect(self.ui.append_log_html)
        self.log.capture_stdout()

        self.hw = HardwareManager()
        self.worker = VideoWorker(debug=False)
        self.worker.cameras_found.connect(self.update_camera_list, Qt.QueuedConnection)
        self.worker.emergency_call_signal.connect(self.process_emergency_alert, Qt.QueuedConnection)
        self.worker.pre_alarm_signal.connect(self.trigger_local_alarm, Qt.QueuedConnection)
        self.worker.cancel_alarm_signal.connect(self.voice_cleared, Qt.QueuedConnection)

        self._bind_ui()
        self._setup_email_contacts()
        self._family_test_batch = None

        self.sync_params()
        self.last_frame_time = 0.0
        self.alert_state = None
        self.incident_id = None
        self.email_results = SimpleQueue()
        self.email_batches = {}
        self.camera_scan_complete = False
        self.preview_timer = QTimer(self)
        self.preview_timer.setInterval(66)
        self.preview_timer.timeout.connect(self.update_preview)
        self.preview_timer.start()
        self.worker.start()
        for issue in SetupDialog.missing_items():
            if issue != "No setup issues detected.":
                self.log.warn(issue)
        self.log.info("EMS controller started.")
        self._safe_record('device', 'startup', '监护终端已启动', '桌面端 EMS 程序启动')

    def _device_location(self):
        saved = QSettings('EMS', 'FamilyLink').value('location', os.getenv('EMS_DEVICE_LOCATION', ''), type=str)
        return (saved or '').strip()[:32] or '未设置'

    def _safe_record(self, *args, **kwargs):
        try:
            kwargs.setdefault('location', self._device_location())
            return record_event(*args, **kwargs)
        except Exception as exc:
            self.log.warn(f"Event record failed: {exc}")
            return None

    def _advance_incident(self, stage, detail):
        if not self.incident_id:
            return False
        try:
            return bool(advance_incident(self.incident_id, stage, detail))
        except Exception as exc:
            self.log.warn(f'Event update failed: {exc}')
            return False

    def _apply_window_icon(self):
        for candidate in ("assets/ems-logo.ico", "assets/ems-logo.png"):
            icon_path = resource_path(candidate)
            if os.path.exists(icon_path):
                self.setWindowIcon(QIcon(icon_path))
                return

    def _bind_ui(self):
        self.ui.ref_btn.clicked.connect(self.refresh_cameras)
        self.ui.import_video_btn.clicked.connect(self.import_test_video)
        self.ui.cam_selector.currentIndexChanged.connect(self.change_camera)
        self.ui.t_slider.valueChanged.connect(self.sync_params)
        self.ui.c_slider.valueChanged.connect(self.sync_params)
        self.ui.reset_btn.clicked.connect(self.reset_system)
        self.ui.snap_btn.clicked.connect(lambda: self.save_snapshot("MANUAL"))
        self.ui.open_btn.clicked.connect(self.open_folder)
        self.ui.call_btn.clicked.connect(self.call_for_help)
        self.ui.save_phone_btn.clicked.connect(self.save_phone_number)
        self.ui.test_email_btn.clicked.connect(self.send_test_email)

    def _setup_email_contacts(self):
        self.email_notifier = EmailNotifier.configured()
        self.directory = None
        try:
            self.directory = Directory()
            self._load_contacts()
        except (OSError, ValueError, sqlite3.Error):
            self.log.error('无法读取家属资料，请检查设备数据文件。')

    def _load_contacts(self):
        data = self.directory.snapshot()
        self.contact_revision = data['revision']
        self.contacts = data['contacts']
        self.ui.phone_edit.setText(', '.join(recipients(self.contacts)))

    def _replace_contacts_from_text(self, email_text):
        addresses = [a.strip() for a in email_text.split(',') if a.strip()]
        if not self.directory:
            raise ValueError('家属资料暂不可用')
        self.directory.change('desktop', dict(revision=self.contact_revision, addresses=addresses))
        self._load_contacts()

    def sync_params(self):
        slider_val = self.ui.t_slider.value()
        self.worker.threshold = 2.0 - (slider_val / 100.0)
        self.worker.angle_threshold = 95 - slider_val
        self.worker.conf_val = self.ui.c_slider.value() / 100.0

    def update_preview(self):
        self.poll_notification_results()
        frame = self.worker.latest_frame
        now = time.monotonic()
        self.ui.call_btn.setEnabled(self.worker.assistant is not None and not self.worker.is_interacting)
        if frame and now - frame[3] < 3:
            image, is_fall, fps, timestamp, is_test = frame
            if timestamp != self.last_frame_time:
                self.last_frame_time = timestamp
                self.ui.video_label.setPixmap(QPixmap.fromImage(image))
                self.ui.fps_label.setText(f"帧率 {fps:.0f}")
                self.ui.source_label.setText("本地测试视频" if is_test else "摄像头画面")
                self.ui.snap_btn.setEnabled(True)
            if not self.alert_state:
                if not self.worker.model:
                    self.ui.set_status("仅预览 · 检测不可用", "warn")
                elif is_fall:
                    self.ui.set_status("疑似跌倒", "warn")
                else:
                    self.ui.set_status("监护中", "ok")
        elif self.camera_scan_complete:
            if self.ui.snap_btn.isEnabled() or self.ui.video_label.text() != "等待视频信号":
                self.ui.video_label.setText("等待视频信号")
                self.ui.fps_label.setText("帧率 —")
                self.ui.source_label.setText("请在设备与设置中检查视频源")
                self.ui.snap_btn.setEnabled(False)
            if not self.alert_state:
                self.ui.set_status("暂无视频信号", "idle")

    def process_emergency_alert(self, frame):
        if self.alert_state == "alarm":
            return
        self.worker.is_alarming = True
        self.alert_state = "alarm"
        self.ui.set_status("已确认险情", "alarm")
        self.log.alert("Voice confirmation marked this event as an emergency.")
        detail = '语音未确认平安，设备已升级告警'
        if not self._advance_incident('emergency_confirmed', detail):
            event = self._safe_record('alert', 'fall_suspected', '已确认险情', detail)
            self.incident_id = event['id'] if event else None
        self.send_alert_email(frame)

    def trigger_local_alarm(self):
        if self.alert_state in {"confirming", "alarm"}:
            return
        self.alert_state = "confirming"
        event = self._safe_record('alert', 'fall_suspected', '跌倒风险提示', '疑似跌倒，正在语音核实')
        self.incident_id = event['id'] if event else None
        self.ui.set_status("疑似跌倒 · 正在确认", "warn")
        self.hw.alert_with_voice(active=True)
        self.log.alert("Visual fall detection triggered local alarm.")

    def call_for_help(self):
        if self.worker.is_interacting or self.worker.assistant is None:
            return
        self.log.info("Manual help check started.")
        self.worker.assistant.speak("We detected something unusual. Do you need help?")

    def voice_cleared(self):
        self._advance_incident('voice_safe', '现场语音回应平安')
        self.reset_system()

    def reset_system(self):
        self.worker.is_alarming = False
        self.is_fall_ongoing = False
        self.fall_start_time = None
        self.worker.fall_history.clear()
        self.alert_state = None
        self.update_preview()
        self.hw.alert_with_voice(active=False)
        self.log.success("System reset complete.")
        if not self._advance_incident('reset', '现场告警已复位，非家属平安确认'):
            self._safe_record('activity', 'reset', '提示已解除', '系统复位，恢复监护')
        self.incident_id = None

    def send_alert_email(self, fall_frame):
        self.email_batches.pop("alert", None)
        self.start_email_batch('alert', fall_frame)

    def start_email_batch(self, kind, frame):
        directory = self.directory
        test_email = kind == "test"
        widget = self.ui.test_email_results if test_email else self.ui.notification_results
        widget.show()
        notifier = self.email_notifier
        try:
            if not directory:
                raise ValueError('家属资料暂不可用')
            contacts = recipients(directory.snapshot()['contacts'])
            batch = directory.begin(kind, contacts, notifier.configuration_error)
        except (OSError, ValueError, sqlite3.Error):
            widget.setPlainText('未发送：无法读取或记录家属通知。')
            return
        if not contacts:
            widget.setPlainText("未发送：未配置收件人。")
            self.log.warn("No email recipients are configured.")
            return

        if notifier.configuration_error:
            widget.setPlainText(f"未发送：{notifier.configuration_error}")
            self.log.warn(notifier.configuration_error)
            return

        statuses = dict.fromkeys(contacts, "等待发送")
        self.email_batches[kind] = statuses
        self.show_email_results(kind, statuses)
        if test_email:
            self.ui.test_email_btn.setEnabled(False)
            self._family_test_batch = batch

        results = self.email_results
        logger = self.log
        occurred_at = time.strftime("%Y-%m-%d %H:%M:%S")
        location = self._device_location()

        def send():
            for email in contacts:
                results.put((kind, statuses, email, "发送中"))
                accepted = notifier.deliver(directory, batch, email, frame, location=location,
                                            test=test_email, occurred_at=occurred_at)
                results.put((kind, statuses, email, "邮件服务器已接收" if accepted else "发送失败"))

        try:
            threading.Thread(target=send, name=f"ems-email-{kind}", daemon=True).start()
        except RuntimeError as exc:
            logger.error(f"Could not start email worker: {exc}")
            for email in contacts:
                results.put((kind, statuses, email, "发送失败"))

    def update_email_results(self):
        while True:
            try:
                kind, statuses, email, result = self.email_results.get_nowait()
            except Empty:
                return
            if self.email_batches.get(kind) is statuses:
                statuses[email] = result
                self.show_email_results(kind, statuses)
                if all(
                    status not in {"等待发送", "发送中"} for status in statuses.values()
                ):
                    del self.email_batches[kind]
                    if kind == "test":
                        self.ui.test_email_btn.setEnabled(True)
                        self._family_test_batch = None

    def show_email_results(self, kind, statuses):
        widget = self.ui.notification_results if kind == "alert" else self.ui.test_email_results
        widget.setPlainText("\n".join(f"{email}  ·  {status}" for email, status in statuses.items()))

    def save_phone_number(self):
        email_text = self.ui.phone_edit.text().strip()
        try:
            if email_text != ', '.join(recipients(self.contacts)) and "test" in self.email_batches:
                raise ValueError('测试邮件正在发送，请稍后保存')
            self._replace_contacts_from_text(email_text)
            message = '联系人邮箱已更新。'
        except Conflict:
            message = '家属资料已变更，请核对最新邮箱再保存。'
            self._load_contacts()
        except ValueError as error:
            message = str(error)
        except (OSError, sqlite3.Error):
            message = '家属资料保存未确认。'
        self.ui.contact_feedback.setText(message)
        self.ui.contact_feedback.show()

    def poll_notification_results(self):
        if self.directory and self._family_test_batch:
            rows = self.directory.results(self._family_test_batch)
            self.ui.test_email_results.setPlainText("\n".join(
                f"{row['email'] or '无收件人'} · " +
                ({'pending': '等待发送', 'accepted': '邮件服务器已接收', 'failed': '失败 · ' + row['reason']}.get(row['state'], row['state']))
                for row in rows))
            if rows and not any(row['state'] == 'pending' for row in rows):
                self._family_test_batch = None
        self.update_email_results()

    def send_test_email(self):
        if "test" in self.email_batches:
            return
        if self._family_test_batch:
            self.ui.test_email_results.setPlainText('测试结果仍在设备端处理中。')
            return
        if self.ui.phone_edit.text().strip() != ', '.join(recipients(self.contacts)):
            self.ui.test_email_results.setPlainText('请先保存邮箱更改，再测试已启用的收件人。')
            self.ui.test_email_results.show()
            return
        if self.directory:
            self._load_contacts()

        frame = np.zeros((480, 640, 3), dtype=np.uint8)
        cv2.putText(frame, "EMS Test Email", (120, 240), cv2.FONT_HERSHEY_SIMPLEX,
                    1.2, (255, 255, 255), 3)
        self.start_email_batch("test", frame)

    def refresh_cameras(self):
        self.ui.ref_btn.setEnabled(False)
        self.worker.scan_requested = True

    def update_camera_list(self, available, selected):
        selector = self.ui.cam_selector
        selector.blockSignals(True)
        selector.clear()
        self.available_cams = available
        self.camera_scan_complete = True
        selector.setPlaceholderText("选择摄像头" if available else "未发现摄像头")
        selector.addItems([f"摄像头 {index + 1}" for index in available])
        selector.setCurrentIndex(available.index(selected) if selected in available else -1)
        selector.blockSignals(False)
        self.ui.ref_btn.setEnabled(True)

    def change_camera(self, index):
        if 0 <= index < len(self.available_cams):
            self.worker.request_camera_switch(self.available_cams[index])

    def import_test_video(self):
        file_path, _ = QFileDialog.getOpenFileName(
            self,
            "选择测试视频",
            "",
            "Video Files (*.mp4 *.avi *.mov *.mkv *.flv *.wmv)",
        )
        if file_path:
            self.ui.cam_selector.setCurrentIndex(-1)
            self.worker.request_video_file(file_path)
            self.ui.navigation.button(0).click()
            self.log.info(f"Switched to local video: {os.path.basename(file_path)}")

    def save_snapshot(self, prefix):
        folder = resource_path("records")
        os.makedirs(folder, exist_ok=True)
        file_path = os.path.join(folder, f"{prefix}_{time.strftime('%H%M%S')}.jpg")
        if not self.ui.video_label.pixmap().isNull():
            self.ui.video_label.pixmap().save(file_path)
            self.log.info(f"Snapshot saved: {os.path.basename(file_path)}")
            self._safe_record("device", "snapshot", "已保存截图", os.path.basename(file_path))

    def open_folder(self):
        folder = resource_path("records")
        os.makedirs(folder, exist_ok=True)
        if self.os_type == "Windows":
            os.startfile(folder)
        elif self.os_type == "Darwin":
            subprocess.run(["open", folder], check=False)
        else:
            subprocess.run(["xdg-open", folder], check=False)

    def show_mobile_dialog(self):
        if self.mobile_dialog is None:
            from ui.mobile_dialog import MobileDialog
            from modules.device_status import monitor_snapshot
            self.mobile_dialog = MobileDialog(
                self, snapshot=lambda: monitor_snapshot(self.worker, self.camera_scan_complete, self.alert_state)
            )
        self.mobile_dialog.showNormal()
        self.mobile_dialog.raise_()
        self.mobile_dialog.activateWindow()

    def closeEvent(self, event):
        if self.mobile_dialog is not None:
            self.mobile_dialog.stop()
            self.mobile_dialog.close()
        self.preview_timer.stop()
        self.worker.stop()
        self.hw.close()
        event.accept()


if __name__ == "__main__":
    ensure_runtime_dirs("records", "temp", "models")
    app = QApplication(sys.argv)
    app.setStyle("Fusion")

    window = Controller()
    window.show()
    sys.exit(app.exec())
