import json
import sqlite3
from pathlib import Path

SCHEMA = [
    # v1
    '''
    CREATE TABLE users (
      id INTEGER PRIMARY KEY,               -- Telegram user id
      username TEXT, tg_name TEXT,
      full_name TEXT, phone TEXT, nickname TEXT,
      blocked INTEGER NOT NULL DEFAULT 0,   -- user blocked the bot
      created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ','now')),
      last_seen TEXT);
    CREATE UNIQUE INDEX users_nickname ON users(nickname COLLATE NOCASE) WHERE nickname IS NOT NULL;

    CREATE TABLE admins (
      id INTEGER PRIMARY KEY, username TEXT NOT NULL UNIQUE COLLATE NOCASE,
      display_name TEXT NOT NULL, password_hash TEXT NOT NULL,
      active INTEGER NOT NULL DEFAULT 1,
      created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ','now')));

    CREATE TABLE games (
      id INTEGER PRIMARY KEY, name TEXT NOT NULL UNIQUE COLLATE NOCASE,
      description TEXT NOT NULL DEFAULT '');

    CREATE TABLE events (
      id INTEGER PRIMARY KEY, title TEXT NOT NULL,
      description TEXT NOT NULL DEFAULT '',
      starts_at TEXT NOT NULL,              -- UTC ISO
      location TEXT NOT NULL DEFAULT '',
      fee INTEGER NOT NULL DEFAULT 0,       -- toman per seat, 0 = free
      capacity INTEGER,                     -- seats, NULL = unlimited
      max_seats INTEGER NOT NULL DEFAULT 1, -- seats one person may book
      card_number TEXT NOT NULL DEFAULT '', card_holder TEXT NOT NULL DEFAULT '',
      payment_note TEXT NOT NULL DEFAULT '',
      poster TEXT, poster_file_id TEXT,
      status TEXT NOT NULL DEFAULT 'draft'
        CHECK(status IN ('draft','published','closed','cancelled')),
      attendance_sent INTEGER NOT NULL DEFAULT 0,
      created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ','now')),
      updated_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ','now')));

    CREATE TABLE event_games (
      event_id INTEGER NOT NULL REFERENCES events(id) ON DELETE CASCADE,
      game_id INTEGER NOT NULL REFERENCES games(id) ON DELETE CASCADE,
      PRIMARY KEY(event_id, game_id));

    CREATE TABLE enrollments (
      id INTEGER PRIMARY KEY,
      event_id INTEGER NOT NULL REFERENCES events(id) ON DELETE CASCADE,
      user_id INTEGER NOT NULL REFERENCES users(id),
      seats INTEGER NOT NULL DEFAULT 1 CHECK(seats > 0),
      amount INTEGER NOT NULL DEFAULT 0,
      status TEXT NOT NULL CHECK(status IN
        ('awaiting_payment','pending','confirmed','declined','cancelled')),
      attendance TEXT CHECK(attendance IN ('yes','no')),
      refund TEXT CHECK(refund IN ('needed','done')),
      cancelled_by TEXT,
      created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ','now')),
      updated_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ','now')),
      UNIQUE(event_id, user_id));

    CREATE TABLE receipts (
      id INTEGER PRIMARY KEY,
      enrollment_id INTEGER NOT NULL REFERENCES enrollments(id) ON DELETE CASCADE,
      kind TEXT NOT NULL CHECK(kind IN ('photo','document','text')),
      file_path TEXT, text TEXT,
      status TEXT NOT NULL DEFAULT 'pending' CHECK(status IN ('pending','approved','declined','withdrawn')),
      reason TEXT, reviewed_by INTEGER REFERENCES admins(id), reviewed_at TEXT,
      created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ','now')));
    CREATE INDEX receipts_status ON receipts(status);

    CREATE TABLE scores (
      event_id INTEGER NOT NULL REFERENCES events(id) ON DELETE CASCADE,
      game_id INTEGER NOT NULL REFERENCES games(id) ON DELETE CASCADE,
      user_id INTEGER NOT NULL REFERENCES users(id),
      score REAL NOT NULL,
      PRIMARY KEY(event_id, game_id, user_id));

    CREATE TABLE broadcasts (
      id INTEGER PRIMARY KEY, admin_id INTEGER REFERENCES admins(id),
      audience TEXT NOT NULL, text TEXT NOT NULL, photo TEXT,
      created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ','now')));

    -- Every bot message the web side wants sent goes through here; the bot drains it.
    CREATE TABLE outbox (
      id INTEGER PRIMARY KEY, user_id INTEGER NOT NULL,
      text TEXT NOT NULL, photo TEXT, buttons TEXT,
      broadcast_id INTEGER REFERENCES broadcasts(id) ON DELETE SET NULL,
      status TEXT NOT NULL DEFAULT 'queued' CHECK(status IN ('queued','sent','failed')),
      error TEXT, attempts INTEGER NOT NULL DEFAULT 0,
      created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ','now')));
    CREATE INDEX outbox_queued ON outbox(status, id);

    CREATE TABLE states (user_id INTEGER PRIMARY KEY, step TEXT NOT NULL, data TEXT NOT NULL);
    CREATE TABLE settings (key TEXT PRIMARY KEY, value TEXT NOT NULL);

    CREATE TABLE audit (
      id INTEGER PRIMARY KEY, admin_id INTEGER REFERENCES admins(id),
      action TEXT NOT NULL,
      created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ','now')));
    ''',
    # v2: actual attendance is recorded separately from the bot's pre-event reply.
    '''
    ALTER TABLE enrollments ADD COLUMN attended INTEGER CHECK(attended IN (0,1));
    ''',
]

DEFAULT_SETTINGS = {
    'card_number': '', 'card_holder': '', 'payment_note': '',
    'attendance_hours': '24', 'support': '',
}


class DB:
    def __init__(self, path):
        if str(path) != ':memory:':
            Path(path).parent.mkdir(parents=True, exist_ok=True)
        # Bot and web run on one event loop thread; check_same_thread off only for test clients.
        self.conn = sqlite3.connect(path, check_same_thread=False, isolation_level=None)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute('PRAGMA foreign_keys=ON')
        self.conn.execute('PRAGMA journal_mode=WAL')
        self.conn.execute('PRAGMA busy_timeout=5000')
        self._migrate()

    def _migrate(self):
        version = self.conn.execute('PRAGMA user_version').fetchone()[0]
        for i, script in enumerate(SCHEMA[version:], start=version + 1):
            self.conn.executescript(f'BEGIN; {script}; PRAGMA user_version={i}; COMMIT;')
        for key, value in DEFAULT_SETTINGS.items():
            self.run('INSERT OR IGNORE INTO settings VALUES (?,?)', (key, value))

    def run(self, sql, args=()):
        return self.conn.execute(sql, args)

    def rows(self, sql, args=()):
        return self.conn.execute(sql, args).fetchall()

    def one(self, sql, args=()):
        return self.conn.execute(sql, args).fetchone()

    def value(self, sql, args=()):
        row = self.conn.execute(sql, args).fetchone()
        return row[0] if row else None

    def tx(self):
        return _Tx(self.conn)

    def close(self):
        self.conn.close()

    # --- small key/value helpers
    def setting(self, key):
        return self.value('SELECT value FROM settings WHERE key=?', (key,)) or ''

    def settings(self):
        return {r['key']: r['value'] for r in self.rows('SELECT * FROM settings')}

    def set_setting(self, key, value):
        self.run('INSERT OR REPLACE INTO settings VALUES (?,?)', (key, value))

    def get_state(self, uid):
        row = self.one('SELECT * FROM states WHERE user_id=?', (uid,))
        return (row['step'], json.loads(row['data'])) if row else (None, {})

    def set_state(self, uid, step, data=None):
        self.run('INSERT OR REPLACE INTO states VALUES (?,?,?)', (uid, step, json.dumps(data or {})))

    def clear_state(self, uid):
        self.run('DELETE FROM states WHERE user_id=?', (uid,))


class _Tx:
    """BEGIN IMMEDIATE ... COMMIT/ROLLBACK, so capacity checks and writes are atomic."""

    def __init__(self, conn):
        self.conn = conn

    def __enter__(self):
        self.conn.execute('BEGIN IMMEDIATE')
        return self.conn

    def __exit__(self, exc_type, *_):
        self.conn.execute('ROLLBACK' if exc_type else 'COMMIT')
