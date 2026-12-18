"""Device-owned family directory and bounded per-recipient delivery journal."""
import json
import os
import re
import sqlite3
from contextlib import closing, contextmanager
from datetime import datetime, timezone
from pathlib import Path
from uuid import uuid4

LIMITS = {'name': 32, 'role': 32, 'duty': 100, 'phone': 32, 'email': 254}
LABEL = r'[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?'
ADDRESS = re.compile(rf"[A-Za-z0-9!#$%&'*+/=?^_`{{|}}~-]+(?:\.[A-Za-z0-9!#$%&'*+/=?^_`{{|}}~-]+)*@(?:{LABEL}\.)+[a-zA-Z]{{2,63}}")


class Conflict(Exception):
    pass


def valid_email(value):
    return (isinstance(value, str) and len(value) <= 254 and len(value.partition('@')[0]) <= 64
            and bool(ADDRESS.fullmatch(value)))


def contact(fields):
    if set(fields) - LIMITS.keys() - {'enabled'}:
        raise ValueError('家属资料含未知字段')
    item = {}
    for key, maximum in LIMITS.items():
        value = fields.get(key, '')
        if not isinstance(value, str) or len(value) > maximum or not all(c.isprintable() for c in value):
            raise ValueError('请检查家属资料的长度和格式')
        item[key] = value.strip()
    if not item['name']:
        raise ValueError('请填写姓名')
    if item['phone'] and not re.fullmatch(r'[0-9+() -]*[0-9][0-9() -]*', item['phone']):
        raise ValueError('请检查联系电话')
    item['enabled'] = fields.get('enabled', False)
    if type(item['enabled']) is not bool:
        raise ValueError('接收告警必须为开关值')
    if (item['enabled'] or item['email']) and not valid_email(item['email']):
        raise ValueError('请填写有效的告警邮箱')
    return item


def recipients(rows):
    return [r['email'] for r in rows if r.get('enabled') is True and valid_email(r.get('email'))]


def now():
    return datetime.now(timezone.utc).isoformat()


class Directory:
    def __init__(self, path=None):
        self.path = Path(path) if path else Path.home()/'.ems'/'family.sqlite3'
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.connection(write=True) as db:
            db.execute('CREATE TABLE IF NOT EXISTS directory (id INTEGER PRIMARY KEY, revision INTEGER, data TEXT)')
            db.execute('''CREATE TABLE IF NOT EXISTS deliveries (id INTEGER PRIMARY KEY, batch TEXT,
                       kind TEXT, email TEXT, state TEXT, reason TEXT, at TEXT)''')
            if not db.execute('SELECT 1 FROM directory WHERE id=1').fetchone():
                defaults = os.getenv('DEFAULT_ALERT_EMAIL') or os.getenv('SMTP_USER', '')
                addresses = [a.strip() for a in defaults.split(',') if valid_email(a.strip())]
                rows = self.merge([], addresses)
                db.execute('INSERT INTO directory VALUES (1,1,?)', (json.dumps(rows),))

    @contextmanager
    def connection(self, write=False):
        with closing(sqlite3.connect(self.path, timeout=0.5)) as db, db:
            db.row_factory = sqlite3.Row
            db.execute('BEGIN IMMEDIATE' if write else 'BEGIN')
            yield db

    @staticmethod
    def merge(rows, addresses):
        # Desktop edits only the enabled address set. Preserve family profiles.
        wanted = {a.lower(): a for a in addresses}
        if not all(valid_email(a) for a in wanted.values()):
            raise ValueError('请输入有效的联系人邮箱')
        for row in rows:
            row['enabled'] = bool(wanted.pop(row['email'].lower(), None))
        for address in wanted.values():
            rows.append(dict(contact(dict(name='家属', email=address, enabled=True)), id=uuid4().hex))
        return rows

    @staticmethod
    def read(db):
        revision, raw = db.execute('SELECT revision,data FROM directory WHERE id=1').fetchone()
        return revision, json.loads(raw)

    def snapshot(self):
        with self.connection() as db:
            revision, rows = self.read(db)
            return dict(revision=revision, contacts=rows)

    def change(self, method, body, key=None):
        fields = dict(body)
        expected = fields.pop('revision', None)
        if type(expected) is not int:
            raise ValueError('请提交资料版本')
        with self.connection(write=True) as db:
            revision, rows = self.read(db)
            if revision != expected:
                raise Conflict('资料已更新，请刷新后重新编辑')
            if method == 'desktop':
                rows = self.merge(rows, fields['addresses'])
            elif method == 'POST':
                rows.append(dict(contact(fields), id=uuid4().hex))
            else:
                row = next((r for r in rows if r['id'] == key), None)
                if not row:
                    raise LookupError('未找到家属')
                if method == 'DELETE':
                    rows.remove(row)
                else:
                    old = {k: v for k, v in row.items() if k != 'id'}
                    row.update(contact({**old, **fields}))
            addresses = [r['email'].lower() for r in rows if r['email']]
            if len(addresses) != len(set(addresses)):
                raise ValueError('邮箱已存在，请编辑原联系人')
            db.execute('UPDATE directory SET revision=revision+1,data=? WHERE id=1', (json.dumps(rows),))
            return dict(revision=revision+1, contacts=rows)

    def begin(self, kind, addresses, error=''):
        batch = uuid4().hex
        reason = error if addresses else '未配置收件人'
        with self.connection(write=True) as db:
            for address in addresses or ['']:
                db.execute('INSERT INTO deliveries VALUES (NULL,?,?,?,?,?,?)',
                           (batch, kind, address, 'failed' if reason else 'pending', reason, now()))
            db.execute('''DELETE FROM deliveries WHERE batch NOT IN
                        (SELECT batch FROM deliveries GROUP BY batch ORDER BY max(id) DESC LIMIT 50)
                        AND state != 'pending' ''')
        return batch

    def finish(self, batch, address, ok, reason):
        with self.connection(write=True) as db:
            db.execute('UPDATE deliveries SET state=?,reason=?,at=? WHERE batch=? AND email=?',
                       ('accepted' if ok else 'failed', reason, now(), batch, address))

    def results(self, batch=None):
        with self.connection() as db:
            sql = 'SELECT batch,kind,email,state,reason,at FROM deliveries '
            rows = (db.execute(sql+'WHERE batch=? ORDER BY id', (batch,)) if batch else
                    db.execute(sql+'ORDER BY id DESC LIMIT 50'))
            return [dict(row) for row in rows]
