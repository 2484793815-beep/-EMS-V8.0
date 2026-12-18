"""TEST ONLY: short-lived phone alert preview. No device actions or event-log writes."""
from datetime import datetime, timezone
from secrets import token_hex
from threading import Lock
from time import monotonic


class PhoneAlertTest:
    """Only the local desktop can publish. Each browser handles its own dismissal."""
    def __init__(self):
        self._lock = Lock()
        self._event = None
        self._until = 0

    def publish(self):
        with self._lock:
            self._event = {
                'id': 'test-' + token_hex(8), 'type': 'phone_alarm_test', 'testOnly': True,
                'time': datetime.now(timezone.utc).isoformat(), 'location': '监护终端',
                'detail': '这是手机报警测试，不代表实际跌倒。不会触发设备声光报警或邮件。',
            }
            self._until = monotonic() + 15

    def snapshot(self):
        with self._lock:
            if monotonic() >= self._until:
                self._event = None
            return self._event
