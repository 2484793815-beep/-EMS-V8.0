"""Step 07: device-owned reminder plans, independent scheduler, HTTP API and App flow."""
import json
import os
import tempfile
import threading
import time
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from modules import event_store
from modules.audio_player import PlaybackError, PlaybackInterrupted, VoicePriority
from modules.reminder_scheduler import ReminderScheduler
from modules.reminder_store import AUDIO_FILES, Conflict, NotFound, ReminderStore
from tools.mobile_app_server import start_app_server, stop_app_server

APP = Path(os.environ.get('EMS_APP_DIR', 'F:/TMP/EMS-app'))
EDGE = Path('C:/Program Files (x86)/Microsoft/Edge/Application/msedge.exe')
AUDIO = Path(__file__).resolve().parent.parent / 'assets' / 'audio'
TZ = timezone(timedelta(hours=8))


class Clock:
    def __init__(self, value):
        self.value = value

    def __call__(self):
        return self.value

    def set(self, day=19, hour=0, minute=0, second=0):
        self.value = datetime(2026, 12, day, hour, minute, second, tzinfo=TZ)
        return self.value


class FakePlayer:
    """Never opens an audio device; records calls and can simulate failures."""

    def __init__(self, *, gate=None, emergency_on_play=False, fail_paths=(), result=True):
        self.calls = []
        self.gate = gate
        self.emergency_on_play = emergency_on_play
        self.fail_paths = tuple(fail_paths)
        self.result = result
        self.lock = threading.Lock()

    def play(self, path, stop_check=None):
        with self.lock:
            self.calls.append(str(path))
        if any(self.calls[-1].endswith(name) for name in self.fail_paths):
            raise PlaybackError('模拟播放器失败')
        if self.emergency_on_play and self.gate is not None:
            self.gate.begin_emergency()
        if stop_check:
            reason = stop_check()
            if reason:
                raise PlaybackInterrupted(reason)
        return self.result


class RacingStore(ReminderStore):
    """Disables a plan right after the scheduler claims its run."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.raced = False

    def claim_run(self, reminder_id, scheduled_at, now=None):
        run_id = super().claim_run(reminder_id, scheduled_at, now)
        if run_id and not self.raced:
            self.raced = True
            plan = self.get_plan(reminder_id, now)
            self.change(reminder_id, {'enabled': False, 'revision': plan['revision']})
        return run_id


class ReminderStoreTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / 'reminders.sqlite3'
        self.clock = Clock(datetime(2026, 12, 19, 10, 0, tzinfo=TZ))
        self.store = ReminderStore(self.path, now_fn=self.clock)

    def test_defaults_persistence_and_next_run(self):
        plans = self.store.list_plans()
        self.assertEqual([p['id'] for p in plans], ['morning', 'noon', 'evening'])
        expected = {'morning': ('08:00', '晨间服药'), 'noon': ('12:00', '午间用药提醒'),
                    'evening': ('18:30', '晚间问候')}
        for plan in plans:
            clock, title = expected[plan['id']]
            self.assertEqual(
                (plan['time'], plan['title'], plan['audioKey'], plan['weekdays'],
                 plan['enabled'], plan['revision'], plan['nextRunAt'], plan['lastRun']),
                (clock, title, plan['id'], [0, 1, 2, 3, 4, 5, 6], False, 1, None, None))
        noon = self.store.change('noon', {'enabled': True, 'revision': 1})
        self.assertEqual((noon['enabled'], noon['revision'], noon['nextRunAt']),
                         (True, 2, '2026-12-19T12:00:00+08:00'))
        self.assertEqual(self.store.get_plan('noon'), noon)
        reopened = ReminderStore(self.path, now_fn=self.clock)
        self.assertEqual(reopened.get_plan('noon'), noon)
        # Before the slot the next run is today; after the slot it moves to tomorrow.
        self.clock.set(hour=7, minute=30)
        changed = reopened.change('morning', {'enabled': True, 'revision': 1})
        self.assertEqual(changed['nextRunAt'], '2026-12-19T08:00:00+08:00')
        self.clock.set(hour=12, minute=5)
        late = reopened.change('evening', {'enabled': True, 'revision': 1})
        self.assertEqual(late['nextRunAt'], '2026-12-19T18:30:00+08:00')
        off = reopened.change('noon', {'enabled': False, 'revision': 2})
        self.assertIsNone(off['nextRunAt'])
        on = reopened.change('noon', {'enabled': True, 'revision': 3})
        self.assertEqual((on['enabled'], on['revision'], on['nextRunAt']),
                         (True, 4, '2026-12-20T12:00:00+08:00'))

    def test_change_validation_and_conflict(self):
        bad_bodies = (
            {'enabled': True}, {'enabled': 1, 'revision': 1}, {'enabled': 'yes', 'revision': 1},
            {'enabled': True, 'revision': True}, {'enabled': True, 'revision': 0},
            {'revision': 1},
            {'enabled': True, 'revision': 1, 'time': '25:00'},
            {'enabled': True, 'revision': 1, 'time': '9:00'},
            {'enabled': True, 'revision': 1, 'time': 1200},
            {'enabled': True, 'revision': 1, 'weekdays': []},
            {'enabled': True, 'revision': 1, 'weekdays': [0, 7]},
            {'enabled': True, 'revision': 1, 'weekdays': [1, 1]},
            {'enabled': True, 'revision': 1, 'weekdays': ['1']},
            {'enabled': True, 'revision': 1, 'weekdays': '1'},
            {'enabled': True, 'revision': 1, 'audioKey': 'morning'},
            {'enabled': True, 'revision': 1, 'title': '改标题'},
            {'enabled': True, 'revision': 1, 'extra': 1},
        )
        for body in bad_bodies:
            with self.subTest(body=body):
                with self.assertRaises(ValueError):
                    self.store.change('noon', body)
        with self.assertRaises(NotFound):
            self.store.change('lunch', {'enabled': True, 'revision': 1})
        with self.assertRaises(ValueError):
            self.store.change('noon', [])
        first = self.store.change('noon', {'enabled': True, 'revision': 1})
        with self.assertRaises(Conflict):
            self.store.change('noon', {'enabled': False, 'revision': 1})
        self.assertEqual(self.store.get_plan('noon'), first)
        self.assertEqual(self.store.get_plan('noon')['time'], '12:00')
        self.assertTrue(self.store.armed_before('noon', datetime(2026, 12, 19, 12, 0, tzinfo=TZ)))

    def test_time_and_weekdays_update_keep_fixed_audio_mapping(self):
        # 2026-12-19 is Saturday; weekdays Monday-Friday move noon to Monday.
        moved = self.store.change('noon', {'enabled': True, 'revision': 1, 'time': '12:30',
                                           'weekdays': [5, 4, 3, 2, 1]})
        self.assertEqual((moved['time'], moved['weekdays'], moved['audioKey'], moved['revision']),
                         ('12:30', [1, 2, 3, 4, 5], 'noon', 2))
        self.assertEqual(moved['nextRunAt'], '2026-12-21T12:30:00+08:00')
        with self.assertRaises(Conflict):
            self.store.change('noon', {'time': '13:00', 'revision': 1})
        self.assertEqual(self.store.get_plan('noon')['time'], '12:30')
        self.assertEqual(self.store.get_plan('noon')['audioKey'], 'noon')
        self.assertEqual(ReminderStore(self.path, now_fn=self.clock).get_plan('noon'), moved)

    def test_runs_claim_dedupe_and_recovery(self):
        self.store.change('morning', {'enabled': True, 'revision': 1})
        self.store.change('noon', {'enabled': True, 'revision': 1})
        self.clock.set(hour=12, minute=0, second=2)
        run_id = self.store.claim_run('noon', '2026-12-19T12:00:00+08:00')
        self.assertIsNotNone(run_id)
        self.assertIsNone(self.store.claim_run('noon', '2026-12-19T12:00:00+08:00'))
        self.assertEqual(self.store.runs('noon')[0]['status'], 'unknown')
        self.assertEqual(self.store.runs('noon')[0]['reason'], '播放中')
        self.store.finish_run(run_id, 'played')
        rows = self.store.runs('noon')
        self.assertEqual([row['status'] for row in rows], ['played'])
        self.assertEqual(rows[0]['scheduledAt'], '2026-12-19T12:00:00+08:00')
        self.assertEqual(self.store.get_plan('noon')['lastRun']['status'], 'played')
        self.assertEqual(self.store.get_plan('noon')['nextRunAt'], '2026-12-20T12:00:00+08:00')
        with self.assertRaises(ValueError):
            self.store.finish_run(run_id, 'playing')
        # A run left mid-playback by a crash becomes unknown and is not replayed.
        stale = self.store.claim_run('morning', '2026-12-20T08:00:00+08:00')
        self.assertIsNotNone(stale)
        self.assertEqual(self.store.recover_interrupted(), 1)
        recovered = self.store.runs('morning')[0]
        self.assertEqual(recovered['status'], 'unknown')
        self.assertIn('待核实', recovered['reason'])
        self.assertIsNone(self.store.claim_run('morning', '2026-12-20T08:00:00+08:00'))
        with self.assertRaises(NotFound):
            self.store.runs('lunch')


class ReminderSchedulerTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / 'reminders.sqlite3'
        self.clock = Clock(datetime(2026, 12, 19, 10, 0, tzinfo=TZ))
        self.gate = VoicePriority()
        self.player = FakePlayer(gate=self.gate)
        self.store = ReminderStore(self.path, now_fn=self.clock)
        self.resolver = lambda key: str(AUDIO / f'{key}.mp3')
        self.scheduler = self.make_scheduler()

    def make_scheduler(self, store=None, player=None, resolver=None):
        return ReminderScheduler(store or self.store, player=player or self.player,
                                 clock=self.clock, gate=self.gate,
                                 audio_path=resolver or self.resolver)

    def enable(self, reminder_id, store=None):
        store = store or self.store
        plan = store.get_plan(reminder_id)
        return store.change(reminder_id, {'enabled': True, 'revision': plan['revision']})

    def test_plays_only_enabled_plans_at_due_slot_once(self):
        self.enable('noon')
        self.clock.set(hour=11, minute=59, second=50)
        self.assertEqual(self.scheduler.tick(), [])
        self.clock.set(hour=12, minute=0, second=1)
        self.assertEqual(self.scheduler.tick(), [('noon', 'played')])
        self.assertEqual([Path(path).name for path in self.player.calls], ['noon.mp3'])
        self.assertTrue(Path(self.player.calls[0]).is_file())
        self.assertTrue(self.player.calls[0].replace('\\', '/').endswith(AUDIO_FILES['noon']))
        run = self.store.runs('noon')[0]
        self.assertEqual(
            (run['status'], run['scheduledAt'], run['startedAt'], run['endedAt'], run['reason']),
            ('played', '2026-12-19T12:00:00+08:00', '2026-12-19T12:00:01+08:00',
             '2026-12-19T12:00:01+08:00', ''))
        # Repeated ticks in the same minute and later never replay.
        self.clock.set(hour=12, minute=0, second=2)
        self.assertEqual(self.scheduler.tick(), [])
        self.clock.set(hour=12, minute=0, second=30)
        self.assertEqual(self.scheduler.tick(), [])
        self.assertEqual(len(self.player.calls), 1)
        # Disabled plans never play.
        self.clock.set(hour=18, minute=30, second=1)
        self.assertEqual(self.scheduler.tick(), [])
        self.assertEqual(len(self.player.calls), 1)
        # The next day's enabled slot plays once more.
        self.clock.set(day=20, hour=8, minute=0, second=1)
        self.assertEqual(self.scheduler.tick(), [])
        self.clock.set(day=20, hour=12, minute=0, second=0)
        self.assertEqual(self.scheduler.tick(), [('noon', 'played')])
        self.assertEqual(len(self.player.calls), 2)
        self.clock.set(day=20, hour=12, minute=0, second=20)
        self.assertEqual(self.scheduler.tick(), [])
        self.assertEqual(self.store.get_plan('noon')['nextRunAt'], '2026-12-21T12:00:00+08:00')
        # Cancelling before the slot blocks playback.
        revision = self.store.get_plan('noon')['revision']
        self.store.change('noon', {'enabled': False, 'revision': revision})
        self.clock.set(day=21, hour=12, minute=0, second=1)
        self.assertEqual(self.scheduler.tick(), [])
        self.assertEqual(len(self.player.calls), 2)

    def test_missed_slot_is_skipped_and_restart_never_replays(self):
        self.enable('noon')
        self.enable('morning')
        self.clock.set(hour=12, minute=5)
        self.assertEqual(self.scheduler.tick(), [('noon', 'skipped')])
        self.assertEqual(self.player.calls, [])
        run = self.store.runs('noon')[0]
        self.assertEqual(run['status'], 'skipped')
        self.assertIn('不补播', run['reason'])
        self.clock.set(hour=12, minute=6)
        self.assertEqual(self.scheduler.tick(), [])
        self.assertEqual(len(self.store.runs('noon')), 1)
        # Enabling a plan after today's slot schedules tomorrow and creates no fake run.
        late = ReminderStore(Path(self.tmp_path()) / 'late.sqlite3', now_fn=self.clock)
        self.clock.set(hour=12, minute=10)
        self.enable('noon', late)
        self.clock.set(hour=12, minute=11)
        late_scheduler = self.make_scheduler(store=late)
        self.assertEqual(late_scheduler.tick(), [])
        self.assertEqual(late.runs('noon'), [])
        self.assertEqual(late.get_plan('noon')['nextRunAt'], '2026-12-20T12:00:00+08:00')
        # Morning plays once at 08:00; a restarted scheduler does not replay it.
        self.clock.set(day=20, hour=8, minute=0, second=2)
        self.assertEqual(self.scheduler.tick(), [('morning', 'played')])
        self.assertEqual([Path(path).name for path in self.player.calls], ['morning.mp3'])
        restarted = self.make_scheduler()
        restarted.recover()
        self.player.calls.clear()
        self.clock.set(day=20, hour=8, minute=0, second=20)
        self.assertEqual(restarted.tick(), [])
        self.assertEqual(self.player.calls, [])
        self.assertEqual(len(self.store.runs('morning')), 1)
        # A slot that was claimed but never finished becomes unknown, not replayed.
        self.clock.set(day=20, hour=12, minute=0, second=5)
        claimed = self.store.claim_run('noon', '2026-12-20T12:00:00+08:00')
        self.assertIsNotNone(claimed)
        restarted.recover()
        run = self.store.runs('noon')[0]
        self.assertEqual(run['status'], 'unknown')
        self.assertIn('待核实', run['reason'])
        self.clock.set(day=20, hour=12, minute=0, second=10)
        self.assertEqual(restarted.tick(), [])
        self.assertEqual(self.player.calls, [])

    def tmp_path(self):
        return Path(self.path).parent

    def test_missing_audio_and_player_failure_do_not_report_played(self):
        self.enable('morning')
        self.enable('noon')
        self.enable('evening')
        player = FakePlayer(fail_paths=('noon.mp3',))
        scheduler = self.make_scheduler(player=player)
        missing = str(Path(self.path).parent / 'missing-morning.mp3')

        def resolver(key):
            return missing if key == 'morning' else str(AUDIO / f'{key}.mp3')

        scheduler.audio_path = resolver
        self.clock.set(hour=8, minute=0, second=1)
        self.assertEqual(scheduler.tick(), [('morning', 'failed')])
        self.clock.set(hour=12, minute=0, second=1)
        self.assertEqual(scheduler.tick(), [('noon', 'failed')])
        self.clock.set(hour=18, minute=30, second=1)
        self.assertEqual(scheduler.tick(), [('evening', 'played')])
        self.assertEqual([Path(path).name for path in player.calls], ['noon.mp3', 'evening.mp3'])
        morning_run = self.store.runs('morning')[0]
        self.assertEqual(morning_run['status'], 'failed')
        self.assertIn('录音文件缺失', morning_run['reason'])
        noon_run = self.store.runs('noon')[0]
        self.assertEqual(noon_run['status'], 'failed')
        self.assertIn('模拟播放器失败', noon_run['reason'])
        self.assertEqual(self.store.runs('evening')[0]['status'], 'played')

    def test_emergency_priority_skips_and_interrupts(self):
        self.enable('noon')
        # Emergency voice interaction holds priority at the due time: no speaker use.
        with self.gate.hold():
            self.clock.set(hour=12, minute=0, second=1)
            self.assertEqual(self.scheduler.tick(), [('noon', 'skipped')])
        self.assertEqual(self.player.calls, [])
        run = self.store.runs('noon')[0]
        self.assertEqual(run['status'], 'skipped')
        self.assertIn('紧急语音', run['reason'])
        # Emergency starts mid-playback: the player stops and records interrupted.
        self.clock.set(day=20, hour=12, minute=0, second=1)
        interrupting = self.make_scheduler(player=FakePlayer(gate=self.gate, emergency_on_play=True))
        try:
            self.assertEqual(interrupting.tick(), [('noon', 'interrupted')])
        finally:
            self.gate.end_emergency()
        run = self.store.runs('noon')[0]
        self.assertEqual(run['status'], 'interrupted')
        self.assertIn('紧急语音', run['reason'])
        self.assertNotIn('played', [row['status'] for row in self.store.runs('noon')])

    def test_emergency_interaction_holds_voice_priority_gate(self):
        import numpy as np
        from unittest.mock import Mock
        from modules.ai_engine import VideoWorker
        from modules.audio_player import VOICE_PRIORITY
        worker = VideoWorker()
        worker.is_interacting = True
        worker.fall_history.append(1.0)
        seen = []
        assistant = Mock()

        def speak(text):
            seen.append(('speak', VOICE_PRIORITY.emergency_active))
            return True

        def record(duration=3):
            seen.append(('record', VOICE_PRIORITY.emergency_active))
            return '我没事。'

        assistant.speak.side_effect = speak
        assistant.record_and_transcribe.side_effect = record
        worker.assistant = assistant
        try:
            worker.handle_emergency(np.zeros((2, 2, 3), dtype=np.uint8))
            self.assertEqual(seen, [('speak', True), ('record', True), ('speak', True)])
            self.assertFalse(VOICE_PRIORITY.emergency_active)
        finally:
            worker.deleteLater()

    def test_disable_between_claim_and_play_is_rechecked(self):
        racing = RacingStore(self.path, now_fn=self.clock)
        self.enable('noon', racing)
        scheduler = self.make_scheduler(store=racing)
        self.clock.set(hour=12, minute=0, second=1)
        self.assertEqual(scheduler.tick(), [('noon', 'skipped')])
        self.assertEqual(self.player.calls, [])
        run = racing.runs('noon')[0]
        self.assertEqual(run['status'], 'skipped')
        self.assertIn('播放前复核', run['reason'])
        self.assertFalse(racing.get_plan('noon')['enabled'])


class ReminderHttpTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.clock = Clock(datetime(2026, 12, 19, 11, 59, 30, tzinfo=TZ))
        self.player = FakePlayer()
        self.log = Path(tmp.name) / 'events.jsonl'
        patcher = patch.object(event_store, 'events_path', return_value=str(self.log))
        patcher.start()
        self.addCleanup(patcher.stop)
        self.server, self.thread = start_app_server(
            '127.0.0.1', 0, APP, Path(tmp.name) / 'phones.sqlite3',
            reminder_player=self.player, reminder_clock=self.clock)
        self.addCleanup(stop_app_server, self.server, self.thread)
        self.base = self.server.url

    def bind(self):
        _, token = self.server.pairings.bind(self.server.pairings.issue())
        return token

    def req(self, path, method='GET', data=None, token=None, client=True, origin=True):
        headers = {}
        if client:
            headers['X-EMS-Client'] = 'mobile'
        headers['Origin'] = self.base[:-1] if origin else 'http://attacker.invalid'
        if token:
            headers['Cookie'] = 'ems_pair_v1=' + token
        body = None
        if data is not None:
            headers['Content-Type'] = 'application/json'
            body = json.dumps(data).encode()
        try:
            with urlopen(Request(self.base + 'api/' + path, method=method, headers=headers,
                                 data=body), timeout=5) as response:
                return response.status, json.load(response)
        except HTTPError as error:
            return error.code, json.loads(error.read().decode())

    def test_auth_origin_contract_and_conflict(self):
        self.assertEqual(self.req('reminders')[0], 401)
        status, health = self.req('health')
        self.assertEqual(status, 200)
        self.assertIn('reminders', health['capabilities'])
        self.assertTrue(health['scheduler']['running'])
        token = self.bind()
        status, data = self.req('reminders', token=token)
        self.assertEqual(status, 200)
        self.assertEqual(data['serverTime'], '2026-12-19T11:59:30+08:00')
        self.assertIn('+08:00', data['timezone'])
        self.assertIsNotNone(data['reminders'])
        self.assertEqual([p['id'] for p in data['reminders']], ['morning', 'noon', 'evening'])
        for plan in data['reminders']:
            self.assertEqual(set(plan), {'id', 'title', 'audioKey', 'time', 'weekdays',
                                         'enabled', 'revision', 'nextRunAt', 'lastRun'})
            self.assertEqual((plan['enabled'], plan['revision'], plan['nextRunAt'], plan['lastRun']),
                             (False, 1, None, None))
        # PATCH requires a paired cookie, mobile marker and same-origin header.
        self.assertEqual(self.req('reminders/noon', 'PATCH', {'enabled': True, 'revision': 1})[0], 401)
        self.assertEqual(self.req('reminders/noon', 'PATCH', {'enabled': True, 'revision': 1},
                                  token=token, client=False)[0], 403)
        self.assertEqual(self.req('reminders/noon', 'PATCH', {'enabled': True, 'revision': 1},
                                  token=token, origin=False)[0], 403)
        status, changed = self.req('reminders/noon', 'PATCH', {'enabled': True, 'revision': 1},
                                   token=token)
        self.assertEqual(status, 200)
        reminder = changed['reminder']
        self.assertEqual((changed['id'], changed['enabled'], changed['revision']),
                         ('noon', True, 2))
        self.assertEqual((reminder['enabled'], reminder['revision'], reminder['nextRunAt'],
                          reminder['time'], reminder['audioKey']),
                         (True, 2, '2026-12-19T12:00:00+08:00', '12:00', 'noon'))
        # Stale revision returns 409 and leaves the device value untouched.
        status, error = self.req('reminders/noon', 'PATCH', {'enabled': False, 'revision': 1},
                                 token=token)
        self.assertEqual(status, 409)
        self.assertIn('error', error)
        self.assertTrue(self.req('reminders', token=token)[1]['reminders'][1]['enabled'])
        # Time/weekday fields are validated; audio mapping and unknown plans are rejected.
        self.assertEqual(self.req('reminders/noon', 'PATCH',
                                  {'enabled': False, 'revision': 2, 'time': '25:00'}, token=token)[0], 400)
        self.assertEqual(self.req('reminders/noon', 'PATCH',
                                  {'enabled': False, 'revision': 2, 'weekdays': [0, 9]}, token=token)[0], 400)
        self.assertEqual(self.req('reminders/noon', 'PATCH',
                                  {'enabled': False, 'revision': 2, 'audioKey': 'morning'}, token=token)[0], 400)
        self.assertEqual(self.req('reminders/noon', 'PATCH',
                                  {'enabled': 'yes', 'revision': 2}, token=token)[0], 400)
        self.assertEqual(self.req('reminders/noon', 'PATCH',
                                  {'enabled': True, 'revision': 2, 'extra': 1}, token=token)[0], 400)
        status, moved = self.req('reminders/evening', 'PATCH',
                                 {'enabled': True, 'revision': 1, 'time': '19:00',
                                  'weekdays': [1, 2, 3, 4, 5]}, token=token)
        self.assertEqual(status, 200)
        self.assertEqual((moved['time'], moved['weekdays'], moved['audioKey'], moved['revision'],
                          moved['nextRunAt']),
                         ('19:00', [1, 2, 3, 4, 5], 'evening', 2, '2026-12-21T19:00:00+08:00'))
        self.assertEqual(self.req('reminders/lunch', 'PATCH',
                                  {'enabled': True, 'revision': 1}, token=token)[0], 404)
        self.assertEqual(self.req('reminders/lunch/runs', token=token)[0], 404)
        status, runs = self.req('reminders/noon/runs', token=token)
        self.assertEqual((status, runs['runs']), (200, []))
        # Revocation immediately removes read and write access.
        self.server.pairings.revoke_all()
        self.assertEqual(self.req('reminders', token=token)[0], 401)
        self.assertEqual(self.req('reminders/noon', 'PATCH', {'enabled': False, 'revision': 2},
                                  token=token)[0], 401)
        self.assertEqual(self.req('reminders/noon/runs', token=token)[0], 401)

    def test_background_scheduler_plays_and_reports_runs(self):
        token = self.bind()
        status, changed = self.req('reminders/noon', 'PATCH', {'enabled': True, 'revision': 1},
                                   token=token)
        self.assertEqual(status, 200)
        self.assertEqual(changed['reminder']['nextRunAt'], '2026-12-19T12:00:00+08:00')
        time.sleep(.7)
        self.assertEqual(self.player.calls, [])
        self.clock.value = datetime(2026, 12, 19, 12, 0, 2, tzinfo=TZ)
        deadline = time.time() + 4
        runs = []
        while time.time() < deadline:
            runs = self.req('reminders/noon/runs', token=token)[1]['runs']
            if runs:
                break
            time.sleep(.1)
        self.assertEqual([run['status'] for run in runs], ['played'])
        self.assertEqual(runs[0]['scheduledAt'], '2026-12-19T12:00:00+08:00')
        self.assertEqual([Path(path).name for path in self.player.calls], ['noon.mp3'])
        plan = self.req('reminders', token=token)[1]['reminders'][1]
        self.assertEqual(plan['lastRun']['status'], 'played')
        self.assertEqual(plan['nextRunAt'], '2026-12-20T12:00:00+08:00')
        # No duplicate run on further ticks.
        time.sleep(1.2)
        self.assertEqual(len(self.player.calls), 1)
        self.assertEqual(len(self.req('reminders/noon/runs', token=token)[1]['runs']), 1)
        # Cancel before the next day; nothing plays and nextRunAt is empty.
        status, changed = self.req('reminders/noon', 'PATCH', {'enabled': False, 'revision': 2},
                                   token=token)
        self.assertEqual(status, 200)
        self.assertFalse(changed['reminder']['enabled'])
        self.assertIsNone(changed['reminder']['nextRunAt'])
        self.clock.value = datetime(2026, 12, 20, 12, 0, 2, tzinfo=TZ)
        time.sleep(1.2)
        self.assertEqual(len(self.player.calls), 1)
        plan = self.req('reminders', token=token)[1]['reminders'][1]
        self.assertFalse(plan['enabled'])
        self.assertIsNone(plan['nextRunAt'])


@unittest.skipUnless(EDGE.is_file(), 'Microsoft Edge unavailable')
class ReminderBrowserTests(unittest.TestCase):
    def setUp(self):
        from playwright.sync_api import sync_playwright
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.clock = Clock(datetime(2026, 12, 19, 11, 50, tzinfo=TZ))
        self.player = FakePlayer()
        self.log = Path(tmp.name) / 'events.jsonl'
        patcher = patch.object(event_store, 'events_path', return_value=str(self.log))
        patcher.start()
        self.addCleanup(patcher.stop)
        self.server, self.thread = start_app_server(
            '127.0.0.1', 0, APP, Path(tmp.name) / 'phones.sqlite3',
            reminder_player=self.player, reminder_clock=self.clock)
        self.addCleanup(stop_app_server, self.server, self.thread)
        self.pw = sync_playwright().start()
        self.browser = self.pw.chromium.launch(executable_path=str(EDGE), headless=True)
        self.addCleanup(self._close)

    def _close(self):
        self.browser.close()
        self.pw.stop()

    def context(self, paired=True):
        context = self.browser.new_context(viewport={'width': 390, 'height': 844})
        if paired:
            _, token = self.server.pairings.bind(self.server.pairings.issue())
            context.add_cookies([{'name': 'ems_pair_v1', 'value': token, 'url': self.server.url}])
        return context

    @staticmethod
    def attach(page, errors):
        page.set_default_timeout(7000)
        page.on('pageerror', lambda error: errors.append(str(error)))

    def test_device_plans_shared_and_no_phone_ring(self):
        from playwright.sync_api import expect
        context = self.context()
        page = context.new_page()
        errors = []
        self.attach(page, errors)
        page.add_init_script(
            "window.__speechCalls = 0; window.__audioCtx = 0; window.__intervals = [];"
            "const _si = window.setInterval.bind(window);"
            "window.setInterval = function(fn, ms, ...rest){ window.__intervals.push(ms); return _si(fn, ms, ...rest); };"
            "if (window.speechSynthesis) { window.speechSynthesis.speak = function(){ window.__speechCalls += 1; };"
            "window.speechSynthesis.cancel = function(){}; }"
            "const AC = window.AudioContext;"
            "if (AC) { window.AudioContext = function(...args){ window.__audioCtx += 1; return new AC(...args); };"
            "window.AudioContext.prototype = AC.prototype; }")
        page.goto(self.server.url + 'care.html')
        expect(page.locator('#care-plan-title')).to_have_text('设备定时播报')
        expect(page.locator('#fall-alert-state')).to_be_visible()
        expect(page.locator('#care-total')).to_have_text('设备计划 3 项')
        expect(page.locator('#care-progress')).to_have_text('0 / 3')
        expect(page.locator('#care-items .device-row')).to_have_count(3)
        noon = page.locator('#care-items .device-row[data-id="noon"]')
        expect(noon).to_contain_text('午间用药提醒')
        expect(noon).to_contain_text('已停用 · 下次播报已取消')
        expect(noon).to_contain_text('最近结果：暂未执行')
        noon.locator('input.mini-check').check()
        expect(page.locator('#care-reminder-status')).to_contain_text('设备已确认启用')
        expect(page.locator('#care-progress')).to_have_text('1 / 3')
        expect(noon).to_contain_text('已启用 · 下次 12:00')
        plan = self.server.reminder_store.get_plan('noon')
        self.assertEqual((plan['enabled'], plan['revision'], plan['nextRunAt']),
                         (True, 2, '2026-12-19T12:00:00+08:00'))
        # Enabling is not a "completed" event and does not mutate local reminders.
        events = page.evaluate("JSON.parse(localStorage.getItem('ems.reminders.events.v1') || '[]')")
        self.assertFalse([event for event in events if event.get('type') == 'reminder_done'])
        local = page.evaluate("JSON.parse(localStorage.getItem('ems.reminders.v1') || '{}')")
        self.assertFalse(local.get('completed'))
        self.assertFalse(self.log.exists())

        # The reminder editor displays the same device plan.
        page.goto(self.server.url + 'reminder.html')
        expect(page.locator('#reminder-pill')).to_have_text('设备定时播报')
        expect(page.locator('#reminder-eyebrow')).to_have_text('日常提醒 · 设备播报')
        expect(page.locator('#reminder-list .device-row')).to_have_count(3)
        expect(page.locator('[data-summary-meta]')).to_contain_text('已启用 1 / 3 项')
        expect(page.locator('[data-summary-meta]')).to_contain_text('下次播报 12:00 午间用药提醒')
        expect(page.locator('#new-open')).to_be_hidden()
        expect(page.locator('#tts-card')).to_be_hidden()
        expect(page.locator('#reminder-list button')).to_have_count(0)
        expect(page.locator('#ring-overlay')).to_be_hidden()
        morning = page.locator('#reminder-list .device-row[data-id="morning"]')
        expect(morning).to_contain_text('已停用')
        morning.locator('.switch-wrap').click()
        expect(page.locator('#reminder-feedback')).to_contain_text('设备已确认启用')
        expect(page.locator('#reminder-count')).to_contain_text('已启用 2')
        morning_plan = self.server.reminder_store.get_plan('morning')
        self.assertEqual((morning_plan['enabled'], morning_plan['revision'], morning_plan['nextRunAt']),
                         (True, 2, '2026-12-20T08:00:00+08:00'))
        expect(morning).to_contain_text('下次 12-20 08:00')
        # Phone timers, audio contexts and speech are never started in device mode.
        self.assertEqual(page.evaluate('window.__intervals'), [])
        self.assertEqual(page.evaluate('window.__speechCalls'), 0)
        self.assertEqual(page.evaluate('window.__audioCtx'), 0)

        # Wait for the background scheduler to play noon on the fake speaker.
        self.clock.value = datetime(2026, 12, 19, 12, 0, 2, tzinfo=TZ)
        deadline = time.time() + 4
        runs = []
        while time.time() < deadline:
            runs = self.server.reminder_store.runs('noon')
            if runs:
                break
            time.sleep(.1)
        self.assertEqual([run['status'] for run in runs], ['played'])
        self.assertEqual([Path(path).name for path in self.player.calls], ['noon.mp3'])
        page.reload()
        expect(page.locator('#reminder-list .device-row[data-id="noon"]')).to_contain_text('最近结果：已播报 12:00')
        expect(page.locator('[data-summary-meta]')).to_contain_text('最近结果 已播报 12:00')
        expect(page.locator('[data-summary-meta]')).to_contain_text('下次播报 12-20 08:00 晨间服药')

        # Disable noon from the reminder page; care page reads the same plan.
        page.locator('#reminder-list .device-row[data-id="noon"] .switch-wrap').click()
        expect(page.locator('#reminder-feedback')).to_contain_text('设备已确认停用')
        noon_plan = self.server.reminder_store.get_plan('noon')
        self.assertEqual((noon_plan['enabled'], noon_plan['nextRunAt'], noon_plan['revision']),
                         (False, None, 3))
        page.goto(self.server.url + 'care.html')
        expect(page.locator('#care-progress')).to_have_text('1 / 3')
        expect(page.locator('#care-items .device-row[data-id="morning"]')).to_contain_text('下次 12-20 08:00')
        expect(page.locator('#care-items .device-row[data-id="noon"]')).to_contain_text('下次播报已取消')
        expect(page.locator('#care-items .device-row[data-id="noon"]')).to_contain_text('最近结果：已播报 12:00')
        self.assertEqual(errors, [])

    def test_conflict_offline_and_save_failure(self):
        from playwright.sync_api import expect
        context = self.context()
        a = context.new_page()
        b = context.new_page()
        errors = []
        self.attach(a, errors)
        self.attach(b, errors)
        a.goto(self.server.url + 'care.html')
        b.goto(self.server.url + 'care.html')
        expect(a.locator('#care-items .device-row')).to_have_count(3)
        expect(b.locator('#care-items .device-row')).to_have_count(3)
        # Two phones edit the same plan: the stale revision gets 409 and re-reads.
        a.locator('#care-items .device-row[data-id="noon"] input').check()
        expect(a.locator('#care-reminder-status')).to_contain_text('设备已确认启用')
        b.locator('#care-items .device-row[data-id="noon"] input').check()
        expect(b.locator('#care-reminder-status')).to_contain_text('其他家属')
        expect(b.locator('#care-reminder-status')).to_contain_text('重新读取')
        expect(b.locator('#care-items .device-row[data-id="noon"] input')).to_be_checked()
        expect(b.locator('#care-progress')).to_have_text('1 / 3')
        plan = self.server.reminder_store.get_plan('noon')
        self.assertEqual((plan['enabled'], plan['revision']), (True, 2))
        # b now has the latest revision and disables noon; stale phone a must not win.
        b.locator('#care-items .device-row[data-id="noon"] input').uncheck()
        expect(b.locator('#care-reminder-status')).to_contain_text('设备已确认停用')
        expect(b.locator('#care-progress')).to_have_text('0 / 3')
        plan = self.server.reminder_store.get_plan('noon')
        self.assertEqual((plan['enabled'], plan['revision']), (False, 3))
        a.locator('#care-items .device-row[data-id="noon"] input').uncheck()
        expect(a.locator('#care-reminder-status')).to_contain_text('重新读取')
        expect(a.locator('#care-items .device-row[data-id="noon"] input')).not_to_be_checked()
        plan = self.server.reminder_store.get_plan('noon')
        self.assertEqual((plan['enabled'], plan['revision']), (False, 3))
        # Aborted PATCH: never shows success, re-read shows the unchanged device value.
        a.route('**/api/reminders/morning',
                lambda route: route.abort() if route.request.method == 'PATCH' else route.continue_())
        a.locator('#care-items .device-row[data-id="morning"] input').click()
        expect(a.locator('#care-reminder-status')).to_contain_text('未确认')
        expect(a.locator('#care-items .device-row[data-id="morning"] input')).not_to_be_checked()
        expect(a.locator('#care-items .device-row[data-id="morning"]')).to_contain_text('已停用')
        self.assertFalse(self.server.reminder_store.get_plan('morning')['enabled'])
        a.unroute('**/api/reminders/morning')
        # Server error: shows failure reason, not success.
        a.route('**/api/reminders/evening',
                lambda route: route.fulfill(status=503, content_type='application/json',
                                            body=json.dumps({'status': 'error', 'error': '设备提醒计划暂不可用。'}))
                if route.request.method == 'PATCH' else route.continue_())
        a.locator('#care-items .device-row[data-id="evening"] input').click()
        expect(a.locator('#care-reminder-status')).to_contain_text('保存失败')
        expect(a.locator('#care-reminder-status')).to_contain_text('设备提醒计划暂不可用')
        expect(a.locator('#care-items .device-row[data-id="evening"] input')).not_to_be_checked()
        self.assertFalse(self.server.reminder_store.get_plan('evening')['enabled'])
        a.unroute('**/api/reminders/evening')
        # Offline keeps stale device plans read-only, never falls back to phone playback.
        context.set_offline(True)
        a.evaluate('window.EMSDevice.check()')
        expect(a.locator('#care-pill')).to_have_text('设备离线')
        expect(a.locator('#care-items .device-row')).to_have_count(3)
        expect(a.locator('#care-items .device-row[data-id="noon"] input')).to_be_disabled()
        expect(a.locator('#care-items .device-row[data-id="noon"]')).to_contain_text('待核实')
        expect(a.locator('#care-reminder-status')).to_contain_text('设备离线')
        context.set_offline(False)
        a.evaluate('window.EMSDevice.check()')
        expect(a.locator('#care-pill')).to_have_text('设备已连接', timeout=12000)
        expect(a.locator('#care-items .device-row[data-id="noon"] input')).to_be_enabled()
        expect(a.locator('#care-items .device-row[data-id="noon"] input')).not_to_be_checked()
        plan = self.server.reminder_store.get_plan('noon')
        self.assertEqual((plan['enabled'], plan['revision']), (False, 3))
        # Reconnected page writes again once the device confirms.
        a.locator('#care-items .device-row[data-id="noon"] input').check()
        expect(a.locator('#care-reminder-status')).to_contain_text('设备已确认启用')
        self.assertTrue(self.server.reminder_store.get_plan('noon')['enabled'])
        self.assertEqual(errors, [])

    def test_unpaired_and_file_preview_are_labeled_local_demo(self):
        from playwright.sync_api import expect
        context = self.context(paired=False)
        page = context.new_page()
        errors = []
        self.attach(page, errors)
        page.add_init_script(
            "window.__intervals = []; const _si = window.setInterval.bind(window);"
            "window.setInterval = function(fn, ms, ...rest){ window.__intervals.push(ms); return _si(fn, ms, ...rest); };")
        page.goto(self.server.url + 'reminder.html')
        expect(page.locator('#reminder-pill')).to_contain_text('本地演示')
        expect(page.locator('#reminder-eyebrow')).to_contain_text('本机演示')
        expect(page.locator('#reminder-list .reminder-row')).to_have_count(3)
        expect(page.locator('#new-open')).to_be_visible()
        expect(page.locator('#tts-card')).to_be_visible()
        expect(page.locator('#reminder-notice')).to_contain_text('本机浏览器')
        self.assertIn(15000, page.evaluate('window.__intervals'))
        first = page.locator('#reminder-list .reminder-row').first
        first.locator('.switch-wrap').click()
        expect(first).to_contain_text('已关闭')
        self.assertFalse(self.server.reminder_store.get_plan('morning')['enabled'])

        file_page = context.new_page()
        file_errors = []
        self.attach(file_page, file_errors)
        file_page.goto('file:///F:/TMP/EMS-app/reminder.html')
        expect(file_page.locator('#reminder-pill')).to_contain_text('本地演示')
        expect(file_page.locator('#reminder-list .reminder-row')).to_have_count(3)
        expect(file_page.locator('#new-open')).to_be_visible()
        expect(file_page.locator('#fall-alert-state')).to_have_count(1)

        care_file = context.new_page()
        care_errors = []
        self.attach(care_file, care_errors)
        care_file.goto('file:///F:/TMP/EMS-app/care.html')
        expect(care_file.locator('#care-pill')).to_contain_text('本地演示')
        expect(care_file.locator('#care-plan-title')).to_contain_text('本地演示')
        expect(care_file.locator('#care-items .plan-row')).to_have_count(3)
        self.assertEqual(errors + file_errors + care_errors, [])


if __name__ == '__main__':
    unittest.main()
