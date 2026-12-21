"""One-off import of the prototype database (events/registrations/scores/champions tables).

Mapping:
  * each old registration -> a user (profile from its name/phone/nickname) + an enrollment
  * each old event        -> a past, closed event linked to the game «ریدرز» (old events had no date,
                             so they get the import time minus one day; fix dates in the web UI)
  * old per-round scores  -> the player's best round becomes their score for that event
Only 'paid' registrations become confirmed enrollments; the rest are skipped.
"""
import sqlite3
from datetime import timedelta
from pathlib import Path

from .fa import now_utc, to_iso


def import_legacy(db, path):
    old = sqlite3.connect(Path(path).resolve().as_uri() + '?mode=ro', uri=True)
    old.row_factory = sqlite3.Row
    if db.value('SELECT COUNT(*) FROM events'):
        raise SystemExit('The new database already has events; import into a fresh database only.')
    stats = {'events': 0, 'users': 0, 'enrollments': 0, 'scores': 0}
    with db.tx():
        db.run("INSERT OR IGNORE INTO games(name) VALUES ('ریدرز')")
        game_id = db.value("SELECT id FROM games WHERE name='ریدرز'")
        when = to_iso(now_utc() - timedelta(days=1))
        event_map = {}
        for e in old.execute('SELECT * FROM events ORDER BY id'):
            fee = int(float(e['fee'] or 0)) // (10 if e['currency'] == 'IRR' else 1)
            new_id = db.run('''INSERT INTO events(title, description, starts_at, fee, payment_note, status)
                               VALUES (?,?,?,?,?, 'closed')''',
                            (e['name'], 'منتقل‌شده از نسخهٔ قبلی ربات', when, fee, e['instructions'] or '')).lastrowid
            db.run('INSERT INTO event_games VALUES (?,?)', (new_id, game_id))
            event_map[e['id']] = new_id
            stats['events'] += 1
        for r in old.execute("SELECT * FROM registrations WHERE status='paid' ORDER BY id"):
            if not db.one('SELECT 1 FROM users WHERE id=?', (r['user_id'],)):
                nickname = r['nickname']
                if db.one('SELECT 1 FROM users WHERE nickname=? COLLATE NOCASE', (nickname,)):
                    nickname = f'{nickname}-{r["user_id"] % 1000}'
                db.run('INSERT INTO users(id, full_name, phone, nickname) VALUES (?,?,?,?)',
                       (r['user_id'], f'{r["name"]} {r["surname"]}'.strip(), r['phone'], nickname))
                stats['users'] += 1
            eid = event_map[r['event_id']]
            fee = db.value('SELECT fee FROM events WHERE id=?', (eid,))
            db.run('''INSERT OR IGNORE INTO enrollments(event_id, user_id, seats, amount, status)
                      VALUES (?,?,1,?, 'confirmed')''', (eid, r['user_id'], fee))
            stats['enrollments'] += 1
            best = old.execute('SELECT MAX(score) FROM scores WHERE registration_id=?', (r['id'],)).fetchone()[0]
            if best is not None:
                db.run('INSERT OR REPLACE INTO scores VALUES (?,?,?,?)', (eid, game_id, r['user_id'], best))
                stats['scores'] += 1
        db.run('INSERT INTO audit(admin_id, action) VALUES (NULL, ?)', (f'legacy import: {stats}',))
    old.close()
    return stats
