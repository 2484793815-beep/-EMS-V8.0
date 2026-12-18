"""One-time code pairing and token persistence for the standalone family app."""
import hashlib
import secrets
import sqlite3
import threading
import time
from contextlib import closing
from pathlib import Path

PAIR_LIFETIME = 90 * 86400
CODE_LIFETIME = 300
COOKIE_NAME = 'ems_pair_v1'


def fingerprint(token):
    return hashlib.sha256(token.encode('utf-8')).hexdigest()


class PairingStore:
    def __init__(self, path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.lock = threading.Lock()
        self.code = None
        self.deadline = 0
        self.tries = 5
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute('CREATE TABLE IF NOT EXISTS device (id TEXT PRIMARY KEY)')
            db.execute('CREATE TABLE IF NOT EXISTS phones (id TEXT PRIMARY KEY, fingerprint TEXT UNIQUE, expires INTEGER)')
            db.execute('INSERT INTO device SELECT ? WHERE NOT EXISTS (SELECT 1 FROM device)',
                       ('EMS-' + secrets.token_hex(5).upper(),))
            self.device_id = db.execute('SELECT id FROM device').fetchone()[0]

    def issue(self):
        with self.lock:
            self.code = f'{secrets.randbelow(1000000):06d}'
            self.deadline = time.monotonic() + CODE_LIFETIME
            self.tries = 5
            return self.code

    def current_code(self):
        with self.lock:
            return self.code if self.code and time.monotonic() < self.deadline else None

    def bind(self, code):
        with self.lock:
            if not self.code or time.monotonic() >= self.deadline:
                raise ValueError('配对码已失效，请在设备上重新生成。')
            if not secrets.compare_digest(self.code, code):
                self.tries -= 1
                if self.tries <= 0:
                    self.code = None
                    raise ValueError('尝试次数已用尽，请在设备上重新生成配对码。')
                raise ValueError('配对码不正确，请核对设备上的数字。')
            token = secrets.token_urlsafe(32)
            phone_id = secrets.token_hex(10)
            with closing(sqlite3.connect(self.path)) as db, db:
                db.execute('DELETE FROM phones WHERE expires <= ?', (int(time.time()),))
                db.execute('INSERT INTO phones VALUES (?, ?, ?)',
                           (phone_id, fingerprint(token), int(time.time()) + PAIR_LIFETIME))
            self.code = None
            return phone_id, token

    def identify(self, token):
        if not token:
            return None
        with closing(sqlite3.connect(self.path)) as db:
            row = db.execute('SELECT id FROM phones WHERE fingerprint=? AND expires>?',
                             (fingerprint(token), int(time.time()))).fetchone()
            return row[0] if row else None

    def revoke(self, phone_id):
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute('DELETE FROM phones WHERE id=?', (phone_id,))

    def revoke_all(self):
        with self.lock, closing(sqlite3.connect(self.path)) as db, db:
            self.code = None
            db.execute('DELETE FROM phones')
