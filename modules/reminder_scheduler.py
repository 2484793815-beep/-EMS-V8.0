"""Independent device-side scheduler for fixed daily reminder playback.

Plans are read from the device SQLite store, so playback continues when the
phone page is closed or offline. Each (plan id, scheduled instant) executes at
most once; missed slots are skipped rather than replayed.
"""
import logging
import threading
from pathlib import Path

from modules._resource import resource_path
from modules.audio_player import (
    PlaybackError, PlaybackInterrupted, SystemAudioPlayer, VOICE_PRIORITY)
from modules.reminder_store import AUDIO_FILES, scheduled_today

log = logging.getLogger(__name__)


class ReminderScheduler:
    def __init__(self, store, player=None, clock=None, gate=None, grace_seconds=90,
                 interval=0.5, audio_path=None):
        self.store = store
        self.player = player or SystemAudioPlayer()
        self.clock = clock or store.now
        self.gate = gate or VOICE_PRIORITY
        self.grace_seconds = grace_seconds
        self.interval = interval
        self.audio_path = audio_path or (lambda key: resource_path(AUDIO_FILES[key]))
        self._stop = threading.Event()
        self._ready = threading.Event()
        self._thread = None
        self.last_error = ''

    @property
    def running(self):
        return bool(self._thread and self._thread.is_alive())

    def start(self):
        if self.running:
            return
        self._stop.clear()
        self._ready.clear()
        self._thread = threading.Thread(target=self._run, name='ems-reminder-scheduler', daemon=True)
        self._thread.start()
        self._ready.wait(timeout=2)

    def stop(self):
        self._stop.set()
        thread = self._thread
        if thread and thread.is_alive() and thread is not threading.current_thread():
            thread.join(timeout=3)
        self._thread = None

    def _run(self):
        try:
            self.recover()
        except Exception as exc:
            self.last_error = f'恢复执行记录失败：{exc}'
            log.warning('reminder recovery failed: %s', exc)
        self._ready.set()
        while not self._stop.is_set():
            try:
                self.tick()
            except Exception as exc:
                self.last_error = f'调度异常：{exc}'
                log.warning('reminder tick failed: %s', exc)
            self._stop.wait(self.interval)

    def recover(self):
        return self.store.recover_interrupted(self.clock())

    def stop_reason(self):
        if self.gate.emergency_active:
            return '紧急语音优先，已中断播报'
        if self._stop.is_set():
            return '设备连接服务停止，播报中断'
        return None

    def tick(self, now=None):
        """Evaluate due plans once. Safe to call directly in tests."""
        now = now if now is not None else self.clock()
        results = []
        for plan in self.store.list_plans(now):
            if not plan['enabled']:
                continue
            occurrence = scheduled_today(plan, now)
            if occurrence is None:
                continue
            scheduled_at = occurrence.isoformat(timespec='seconds')
            age = (now - occurrence).total_seconds()
            if age > self.grace_seconds:
                # Only audit a genuinely missed slot if the plan was already
                # armed before it. Enabling a plan after its time simply
                # schedules the next valid occurrence without a fake result.
                if not self.store.armed_before(plan['id'], occurrence):
                    continue
                run_id = self.store.claim_run(plan['id'], scheduled_at, now)
                if run_id is None:
                    continue
                self.store.finish_run(run_id, 'skipped', '已过计划时刻，不补播', now)
                results.append((plan['id'], 'skipped'))
                continue
            run_id = self.store.claim_run(plan['id'], scheduled_at, now)
            if run_id is None:
                continue
            try:
                # Re-read immediately before playback in case another client
                # disabled the plan while the claim was being processed.
                fresh = self.store.get_plan(plan['id'], now)
                if not fresh['enabled']:
                    self.store.finish_run(run_id, 'skipped', '播放前复核：计划已停用', now)
                    results.append((plan['id'], 'skipped'))
                    continue
                if self.gate.emergency_active:
                    self.store.finish_run(run_id, 'skipped', '紧急语音进行中，未抢占播放', now)
                    results.append((plan['id'], 'skipped'))
                    continue
                path = self.audio_path(fresh['audioKey'])
                if not path or not Path(path).is_file():
                    self.store.finish_run(run_id, 'failed', '录音文件缺失：' + fresh['audioKey'], now)
                    results.append((plan['id'], 'failed'))
                    continue
                try:
                    played = self.player.play(path, stop_check=self.stop_reason)
                    if played is False:
                        raise PlaybackError('播放器未完成播放')
                except PlaybackInterrupted as exc:
                    self.store.finish_run(run_id, 'interrupted',
                                          str(exc) or '紧急语音优先，已中断播报', self.clock())
                    results.append((plan['id'], 'interrupted'))
                except (PlaybackError, OSError, RuntimeError) as exc:
                    self.store.finish_run(run_id, 'failed', str(exc) or '音频播放失败', self.clock())
                    results.append((plan['id'], 'failed'))
                except Exception as exc:
                    self.store.finish_run(run_id, 'failed', f'播放异常：{exc}', self.clock())
                    results.append((plan['id'], 'failed'))
                else:
                    self.store.finish_run(run_id, 'played', '', self.clock())
                    results.append((plan['id'], 'played'))
            except Exception:
                # Never leave a claimed slot hanging as "playing" if journalling failed.
                raise
        return results
