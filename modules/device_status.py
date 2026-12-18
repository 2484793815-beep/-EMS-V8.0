"""Read-only diagnostics. HTTP threads never access Qt widgets or media streams."""
import json
import platform
import shutil
import sqlite3
import threading
import time
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path

from modules._resource import resource_path


def _now():
    return datetime.now(timezone.utc).isoformat(timespec='seconds')


def _item(key, state, detail):
    return {'id': key, 'state': state, 'detail': detail}


def audio_devices():
    """Called on the Qt thread. Only query the default endpoints, never open them."""
    try:
        from PySide6.QtMultimedia import QMediaDevices
    except (ImportError, OSError, RuntimeError):
        return None, None
    results = []
    for accessor in (QMediaDevices.defaultAudioInput, QMediaDevices.defaultAudioOutput):
        try:
            device = accessor()
            results.append(False if device.isNull() else device.description() or '系统默认设备')
        except (RuntimeError, OSError):
            results.append(None)
    return tuple(results)


def _audio_check(key, endpoint):
    direction = '输入' if key == 'mic' else '输出'
    if endpoint is None:
        return _item(key, 'unknown', '无法读取终端音频设备列表')
    if endpoint is False:
        return _item(key, 'fail', f'系统未检测到默认音频{direction}设备')
    return _item(key, 'detected', f'默认{direction}：{endpoint}（未验证实际声音）')


def _disk_check():
    try:
        folder = Path(resource_path('records'))
        usage = shutil.disk_usage(folder if folder.exists() else folder.parent)
        if usage.total <= 0:
            raise ValueError
        state = 'pass' if usage.free > 0 else 'fail'
        return _item('disk', state, f'记录盘剩余 {usage.free / 2**30:.2f} GiB，共 {usage.total / 2**30:.2f} GiB')
    except (OSError, ValueError):
        return _item('disk', 'unknown', '无法读取记录盘容量')


def monitor_snapshot(worker, scanned, alert_state):
    """Only pass scalar facts to the network thread, never video or file paths."""
    if worker is None:
        return None
    return dict(running=worker.isRunning() and worker.running, scanned=scanned,
                source=worker.active_source, frame=worker.last_capture_at,
                loaded=worker.model is not None, inference=worker.inference_ok,
                alert=alert_state, talking=worker.is_interacting)


def _monitor(sample, now):
    camera = _item('camera', 'unknown', '没有实时采集数据')
    model = _item('model', 'unknown', '没有推理结果')
    if sample is None:
        return 'unknown', '未取得监护程序状态', '未知', camera, model
    if not sample['running']:
        return 'stopped', '监护线程已停止，连接服务仍在线', '未采集', camera, model
    if not sample['scanned']:
        return 'starting', '正在初始化模型或扫描摄像头', '检测中', camera, model
    source = sample['source']
    test = source == 'video'
    recent = sample['frame'] is not None and 0 <= now - sample['frame'] < 3
    if test:
        camera = _item('camera', 'unknown', '当前使用测试视频，未检查现场摄像头')
    elif source is None:
        camera = _item('camera', 'fail', '未打开摄像头，请检查连接并在终端刷新设备')
    elif not recent:
        camera = _item('camera', 'fail', '未收到实时画面，请检查摄像头及采集程序')
    else:
        camera = _item('camera', 'pass', '最近 3 秒内收到摄像头画面')
    if not sample['loaded']:
        model = _item('model', 'fail', '跌倒检测模型未加载')
    elif sample['inference'] is False:
        model = _item('model', 'fail', '最近一次模型推理失败')
    elif recent and sample['inference'] is True:
        model = _item('model', 'pass', '最近一次推理成功' + ('（测试视频）' if test else ''))
    else:
        model = _item('model', 'unknown', '模型已加载，暂无近期推理结果')
    label = '本地测试视频' if test else ('未连接' if source is None else f'摄像头 {source + 1}')
    if test:
        state, detail = 'test', '测试视频模式，未监护现场' if recent else '测试视频无画面，未监护现场'
    elif camera['state'] != 'pass':
        state, detail = 'no_signal', camera['detail']
    elif model['state'] != 'pass':
        state, detail = 'preview', '仅预览 · ' + model['detail']
    else:
        state, detail = 'monitoring', '正在采集画面并进行跌倒检测'
    return state, detail, label, camera, model


class DeviceStatus:
    def __init__(self, device_id, db, location=''):
        self.device_id = device_id
        self.location = location.strip() or '未设置'
        self.db = db
        self.started = time.monotonic()
        self._lock = threading.Lock()
        self._check_lock = threading.Lock()
        self._sample = (None, None, (None, None))
        with closing(sqlite3.connect(db)) as conn, conn:
            conn.execute('CREATE TABLE IF NOT EXISTS last_check (device_id TEXT PRIMARY KEY, report TEXT NOT NULL)')
            row = conn.execute('SELECT report FROM last_check WHERE device_id=?', (device_id,)).fetchone()
            try:
                self._last = json.loads(row[0]) if row else None
            except ValueError:
                self._last = None

    def publish(self, sample, audio):
        with self._lock:
            self._sample = (time.monotonic(), sample, audio)

    def status(self, *, check=False):
        with self._lock:
            timestamp, sample, audio = self._sample
            last = self._last
        now = time.monotonic()
        if timestamp is None or now - timestamp > 5:
            sample, audio = None, (None, None)
        state, detail, source, camera, model = _monitor(sample, now)
        alert = (sample or {}).get('alert')
        data = {'status': 'ok', 'serverTime': _now(), 'uptimeSec': int(now - self.started),
                'device': {'id': self.device_id, 'type': 'EMS 监护终端 · ' + platform.system(),
                           'location': self.location, 'source': source},
                'monitor': {'state': state, 'detail': detail, 'camera': camera, 'model': model,
                            'alert': alert if sample else 'unknown',
                            'talking': sample['talking'] if sample else None}}
        data['sampledAt'] = (datetime.fromtimestamp(time.time() - (now - timestamp), timezone.utc).isoformat()
                             if timestamp is not None else None)
        if check:
            # Never hold the GUI snapshot lock during disk or SQLite I/O.
            with self._check_lock:
                report = {'checkedAt': _now(), 'source': source, 'location': self.location,
                          'checks': [_item('server', 'pass', '手机连接服务已响应'), camera, model,
                                     _audio_check('mic', audio[0]), _audio_check('speaker', audio[1]), _disk_check()]}
                with closing(sqlite3.connect(self.db, timeout=2)) as conn, conn:
                    conn.execute('INSERT OR REPLACE INTO last_check VALUES (?, ?)',
                                 (self.device_id, json.dumps(report, ensure_ascii=False)))
                with self._lock:
                    self._last = report
            data.update(report)
        else:
            data['lastCheck'] = last
        return data
