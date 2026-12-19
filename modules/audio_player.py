"""Device-local reminder audio playback and emergency voice priority.

The scheduler runs on a background thread. Playback never touches Qt widgets or
the video threads; it only uses the host's default audio output.
"""
import os
import secrets
import shutil
import subprocess
import threading
import time
from contextlib import contextmanager
from pathlib import Path


class PlaybackError(Exception):
    """The audio file or output failed. Never report this as played."""


class PlaybackInterrupted(Exception):
    """Playback stopped because a higher-priority voice task took over."""


class VoicePriority:
    """Shared gate between emergency voice interaction and reminder playback."""

    def __init__(self):
        self._lock = threading.Lock()
        self._emergency = 0

    @property
    def emergency_active(self):
        with self._lock:
            return self._emergency > 0

    def begin_emergency(self):
        with self._lock:
            self._emergency += 1

    def end_emergency(self):
        with self._lock:
            self._emergency = max(0, self._emergency - 1)

    @contextmanager
    def hold(self):
        self.begin_emergency()
        try:
            yield
        finally:
            self.end_emergency()


VOICE_PRIORITY = VoicePriority()


class SystemAudioPlayer:
    """Blocking MP3 playback on the device speaker with cooperative interruption.

    ``stop_check`` returns a non-empty reason string when playback must stop
    (for example emergency voice interaction started). Raises ``PlaybackError``
    on missing output or file errors and ``PlaybackInterrupted`` on preemption.
    """

    def __init__(self, poll=0.05):
        self.poll = poll
        self._lock = threading.Lock()

    def play(self, path, stop_check=None):
        target = Path(path)
        if not target.is_file():
            raise PlaybackError('录音文件缺失：' + target.name)
        if os.name == 'nt':
            return self._play_windows(target, stop_check)
        return self._play_external(target, stop_check)

    def _play_windows(self, target, stop_check):
        import ctypes

        winmm = ctypes.WinDLL('winmm')
        buffer = ctypes.create_unicode_buffer(512)

        def mci(command):
            code = winmm.mciSendStringW(command, buffer, len(buffer) - 1, None)
            return code, buffer.value

        def describe(code):
            text = ctypes.create_unicode_buffer(256)
            try:
                winmm.mciGetErrorStringW(code, text, len(text) - 1)
            except Exception:
                return f'错误码 {code}'
            return text.value or f'错误码 {code}'

        with self._lock:
            alias = 'ems_rem_' + secrets.token_hex(6)
            code, _ = mci(f'open "{target}" type mpegvideo alias {alias}')
            if code:
                raise PlaybackError('无法打开录音：' + describe(code))
            try:
                code, _ = mci(f'play {alias}')
                if code:
                    raise PlaybackError('音频输出不可用：' + describe(code))
                while True:
                    if stop_check:
                        reason = stop_check()
                        if reason:
                            mci(f'stop {alias}')
                            raise PlaybackInterrupted(reason)
                    code, mode = mci(f'status {alias} mode')
                    if code:
                        raise PlaybackError('无法读取播放状态：' + describe(code))
                    if mode.strip().lower() == 'stopped':
                        return True
                    time.sleep(self.poll)
            finally:
                mci(f'close {alias}')

    def _play_external(self, target, stop_check):
        if shutil.which('ffplay'):
            command = ['ffplay', '-nodisp', '-autoexit', '-loglevel', 'quiet', str(target)]
        elif shutil.which('mpv'):
            command = ['mpv', '--no-video', '--really-quiet', str(target)]
        else:
            raise PlaybackError('未找到可用的音频播放器（ffplay/mpv）')
        process = subprocess.Popen(
            command, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        try:
            while process.poll() is None:
                if stop_check:
                    reason = stop_check()
                    if reason:
                        process.terminate()
                        try:
                            process.wait(timeout=2)
                        except subprocess.TimeoutExpired:
                            process.kill()
                        raise PlaybackInterrupted(reason)
                time.sleep(self.poll)
            if process.returncode != 0:
                raise PlaybackError(f'播放器异常退出（代码 {process.returncode}）')
            return True
        finally:
            if process.poll() is None:
                process.kill()
