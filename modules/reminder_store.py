"""Device-owned fixed reminder plans and bounded execution journal.

The device is the source of truth. Plans can only toggle ``enabled``; their
times and audio mapping are fixed so a phone can never pass an arbitrary path.
"""
import json
import re
import sqlite3
from contextlib import closing, contextmanager
from datetime import datetime, timedelta
from pathlib import Path

PLANS = (
    dict(id='morning', title='晨间服药', audioKey='morning', time='08:00'),
    dict(id='noon', title='午间用药提醒', audioKey='noon', time='12:00'),
    dict(id='evening', title='晚间问候', audioKey='evening', time='18:30'),
)
AUDIO_FILES = {
    'morning': 'assets/audio/morning.mp3',
    'noon': 'assets/audio/noon.mp3',
    'evening': 'assets/audio/evening.mp3',
}
# Same numbering as the mobile App: 0=Sunday ... 6=Saturday.
WEEKDAYS = (0, 1, 2, 3, 4, 5, 6)
RUN_STATUSES = ('played', 'failed', 'skipped', 'interrupted', 'unknown')


class Conflict(Exception):
    """The submitted revision is stale."""


class NotFound(LookupError):
    """Unknown reminder plan."""


def local_now():
    return datetime.now().astimezone()


def _aware(value):
    if value is None:
        value = local_now()
    if value.tzinfo is None:
        value = value.astimezone()
    return value


def _iso(value):
    return _aware(value).isoformat(timespec='seconds')


def _js_weekday(value):
    # Python Monday=0..Sunday=6 -> JS Sunday=0..Saturday=6.
    return (value.weekday() + 1) % 7


def next_run_at(plan, now):
    """Next enabled occurrence strictly after ``now`` in the device time zone."""
    if not plan['enabled']:
        return None
    now = _aware(now)
    hour, minute = (int(part) for part in plan['time'].split(':'))
    base = now.replace(hour=hour, minute=minute, second=0, microsecond=0)
    for offset in range(8):
        candidate = base + timedelta(days=offset)
        if _js_weekday(candidate) in plan['weekdays'] and candidate > now:
            return candidate.isoformat(timespec='seconds')
    return None


def scheduled_today(plan, now):
    """Return today's occurrence if it matches the plan and its time has passed."""
    now = _aware(now)
    hour, minute = (int(part) for part in plan['time'].split(':'))
    candidate = now.replace(hour=hour, minute=minute, second=0, microsecond=0)
    if _js_weekday(candidate) in plan['weekdays'] and candidate <= now:
        return candidate
    return None


class ReminderStore:
    def __init__(self, path=None, now_fn=None):
        self.path = Path(path) if path else Path.home() / '.ems' / 'reminders.sqlite3'
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._now = now_fn or local_now
        with self.connection(write=True) as db:
            db.execute('''CREATE TABLE IF NOT EXISTS reminders (
                id TEXT PRIMARY KEY, title TEXT NOT NULL, audio_key TEXT NOT NULL,
                time TEXT NOT NULL, weekdays TEXT NOT NULL, enabled INTEGER NOT NULL,
                revision INTEGER NOT NULL, updated_at TEXT NOT NULL)''')
            db.execute('''CREATE TABLE IF NOT EXISTS runs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                reminder_id TEXT NOT NULL, scheduled_at TEXT NOT NULL,
                started_at TEXT NOT NULL, ended_at TEXT, status TEXT NOT NULL,
                reason TEXT NOT NULL DEFAULT '', UNIQUE(reminder_id, scheduled_at))''')
            stamp = _iso(self.now())
            for plan in PLANS:
                db.execute('INSERT OR IGNORE INTO reminders VALUES (?,?,?,?,?,0,1,?)',
                           (plan['id'], plan['title'], plan['audioKey'], plan['time'],
                            json.dumps(list(WEEKDAYS), separators=(',', ':')), stamp))

    def now(self):
        return _aware(self._now())

    @contextmanager
    def connection(self, write=False):
        with closing(sqlite3.connect(self.path, timeout=2)) as db, db:
            db.row_factory = sqlite3.Row
            db.execute('BEGIN IMMEDIATE' if write else 'BEGIN')
            yield db

    @staticmethod
    def _run(row):
        if row is None:
            return None
        return dict(id=row['id'], reminderId=row['reminder_id'],
                    scheduledAt=row['scheduled_at'], startedAt=row['started_at'],
                    endedAt=row['ended_at'], status=row['status'], reason=row['reason'])

    @staticmethod
    def _last_run(db, reminder_id):
        row = db.execute('SELECT * FROM runs WHERE reminder_id=? '
                         'ORDER BY scheduled_at DESC, id DESC LIMIT 1', (reminder_id,)).fetchone()
        return ReminderStore._run(row)

    def _plan(self, db, row, now):
        plan = dict(id=row['id'], title=row['title'], audioKey=row['audio_key'],
                    time=row['time'], weekdays=json.loads(row['weekdays']),
                    enabled=bool(row['enabled']), revision=row['revision'])
        plan['nextRunAt'] = next_run_at(plan, now)
        plan['lastRun'] = self._last_run(db, row['id'])
        return plan

    @staticmethod
    def _order():
        return ("CASE id WHEN 'morning' THEN 1 WHEN 'noon' THEN 2 "
                "WHEN 'evening' THEN 3 ELSE 4 END, time, id")

    def list_plans(self, now=None):
        now = _aware(now if now is not None else self.now())
        with self.connection() as db:
            rows = db.execute('SELECT * FROM reminders ORDER BY ' + self._order()).fetchall()
            return [self._plan(db, row, now) for row in rows]

    def get_plan(self, reminder_id, now=None):
        now = _aware(now if now is not None else self.now())
        with self.connection() as db:
            row = db.execute('SELECT * FROM reminders WHERE id=?', (reminder_id,)).fetchone()
            if row is None:
                raise NotFound('未找到提醒计划')
            return self._plan(db, row, now)

    def change(self, reminder_id, body):
        """Update one fixed plan with optimistic revision checking.

        ``enabled`` is always validated. Optional ``time`` (HH:mm) and
        ``weekdays`` (0-6, at least one day) may be adjusted; the plan id and
        audio mapping are fixed so a phone cannot choose another recording.
        """
        if not isinstance(body, dict):
            raise ValueError('请求内容必须是 JSON 对象。')
        expected = body.get('revision')
        if type(expected) is not int or expected < 1:
            raise ValueError('请提交计划版本 revision。')
        allowed = {'enabled', 'revision', 'time', 'weekdays'}
        extra = set(body) - allowed
        if extra:
            raise ValueError('提醒计划只可修改启用状态、时间和重复日，固定音频映射不可修改。')
        if not {'enabled', 'time', 'weekdays'} & set(body):
            raise ValueError('请提交要修改的计划字段。')
        enabled = body.get('enabled')
        if 'enabled' in body and type(enabled) is not bool:
            raise ValueError('enabled 必须为开关值。')
        new_time = body.get('time')
        if 'time' in body:
            if (not isinstance(new_time, str) or
                    not re.fullmatch(r'([01]\d|2[0-3]):[0-5]\d', new_time)):
                raise ValueError('提醒时间须为 HH:mm。')
        new_weekdays = body.get('weekdays')
        if 'weekdays' in body:
            if (not isinstance(new_weekdays, list) or not new_weekdays or
                    any(type(day) is not int or not 0 <= day <= 6 for day in new_weekdays) or
                    len(set(new_weekdays)) != len(new_weekdays)):
                raise ValueError('重复日须为 0–6 的非重复星期列表且至少一天。')
            new_weekdays = sorted(new_weekdays)
        now = self.now()
        with self.connection(write=True) as db:
            row = db.execute('SELECT * FROM reminders WHERE id=?', (reminder_id,)).fetchone()
            if row is None:
                raise NotFound('未找到提醒计划')
            if row['revision'] != expected:
                raise Conflict('提醒计划已被其他家属更新，请刷新后重试。')
            enabled_value = int(enabled) if 'enabled' in body else row['enabled']
            time_value = new_time if 'time' in body else row['time']
            weekdays_value = (json.dumps(new_weekdays, separators=(',', ':'))
                              if 'weekdays' in body else row['weekdays'])
            db.execute('UPDATE reminders SET enabled=?, time=?, weekdays=?, revision=revision+1, '
                       'updated_at=? WHERE id=?',
                       (enabled_value, time_value, weekdays_value, _iso(now), reminder_id))
            row = db.execute('SELECT * FROM reminders WHERE id=?', (reminder_id,)).fetchone()
            return self._plan(db, row, now)

    def armed_before(self, reminder_id, when):
        """True when the plan was enabled at or before ``when`` (missed-slot audit)."""
        when = _aware(when)
        with self.connection() as db:
            row = db.execute('SELECT enabled, updated_at FROM reminders WHERE id=?',
                             (reminder_id,)).fetchone()
            if row is None or not row['enabled']:
                return False
            return _aware(datetime.fromisoformat(row['updated_at'])) <= when

    def claim_run(self, reminder_id, scheduled_at, now=None):
        """Atomically reserve one (plan, scheduled instant) execution slot."""
        now = _aware(now if now is not None else self.now())
        try:
            with self.connection(write=True) as db:
                row = db.execute('SELECT enabled FROM reminders WHERE id=?', (reminder_id,)).fetchone()
                if row is None or not row['enabled']:
                    return None
                exists = db.execute('SELECT 1 FROM runs WHERE reminder_id=? AND scheduled_at=?',
                                    (reminder_id, scheduled_at)).fetchone()
                if exists:
                    return None
                cursor = db.execute(
                    'INSERT INTO runs (reminder_id, scheduled_at, started_at, status, reason) '
                    'VALUES (?,?,?,?,?)', (reminder_id, scheduled_at, _iso(now), 'unknown', '播放中'))
                return cursor.lastrowid
        except sqlite3.IntegrityError:
            return None

    def finish_run(self, run_id, status, reason='', now=None):
        if status not in RUN_STATUSES:
            raise ValueError('无效的执行结果')
        stamp = _iso(now if now is not None else self.now())
        with self.connection(write=True) as db:
            db.execute('UPDATE runs SET status=?, reason=?, ended_at=? WHERE id=?',
                       (status, reason, stamp, run_id))

    def recover_interrupted(self, now=None):
        """Rows left mid-playback by a previous process become 'unknown'."""
        stamp = _iso(now if now is not None else self.now())
        with self.connection(write=True) as db:
            cursor = db.execute(
                "UPDATE runs SET status='unknown', reason=?, ended_at=? "
                "WHERE status='unknown' AND reason='播放中' AND ended_at IS NULL",
                ('设备重启，播放结果待核实', stamp))
            return cursor.rowcount

    def runs(self, reminder_id, limit=50):
        try:
            limit = max(1, min(200, int(limit)))
        except (TypeError, ValueError):
            raise ValueError('limit 无效')
        with self.connection() as db:
            if not db.execute('SELECT 1 FROM reminders WHERE id=?', (reminder_id,)).fetchone():
                raise NotFound('未找到提醒计划')
            rows = db.execute('SELECT * FROM runs WHERE reminder_id=? '
                              'ORDER BY scheduled_at DESC, id DESC LIMIT ?',
                              (reminder_id, limit)).fetchall()
            return [self._run(row) for row in rows]
