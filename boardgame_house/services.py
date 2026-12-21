"""Domain rules shared by the bot and the web admin.

Capacity rule: only *confirmed* enrollments occupy seats. A paid enrollment is confirmed when an admin
approves its receipt; a free one is confirmed immediately. Approval is refused if it would overfill
the event unless the admin explicitly forces it.
"""
import hashlib
import hmac
import json
import re
import secrets
from datetime import timedelta

from . import texts as T
from .fa import en_digits, from_iso, now_utc, to_iso

ACTIVE = ('awaiting_payment', 'pending', 'confirmed', 'declined')


class DomainError(Exception):
    """A rule violation with a Persian message safe to show to the user/admin."""


class CapacityError(DomainError):
    pass


def audit(db, admin_id, action):
    db.run('INSERT INTO audit(admin_id, action) VALUES (?,?)', (admin_id, action))


# ---------------------------------------------------------------- outbox
def queue(db, user_id, text, photo=None, buttons=None, broadcast_id=None):
    db.run('INSERT INTO outbox(user_id,text,photo,buttons,broadcast_id) VALUES (?,?,?,?,?)',
           (user_id, text, photo, json.dumps(buttons) if buttons else None, broadcast_id))


def notify_admins(db, admin_ids, text):
    for aid in admin_ids:
        queue(db, aid, text)


def resend_button(enrollment_id):
    return [[{'text': T.BTN_RESEND, 'callback_data': f'pay:{enrollment_id}'}]]


AUDIENCES = {
    'confirmed': ('confirmed',),
    'unconfirmed': ('awaiting_payment', 'pending', 'declined'),
    'active': ACTIVE,
}


def audience_users(db, audience):
    """audience: 'all' or 'event:<id>:<confirmed|unconfirmed|active>'."""
    if audience == 'all':
        return [r[0] for r in db.rows('SELECT id FROM users WHERE blocked=0')]
    m = re.fullmatch(r'event:(\d+):(\w+)', audience)
    if not m or m[2] not in AUDIENCES:
        raise DomainError('مخاطبان پیام نامعتبر است.')
    statuses = AUDIENCES[m[2]]
    marks = ','.join('?' * len(statuses))
    return [r[0] for r in db.rows(
        f'SELECT user_id FROM enrollments WHERE event_id=? AND status IN ({marks})', (int(m[1]), *statuses))]


def broadcast(db, admin_id, audience, text, photo=None, buttons=None):
    users = audience_users(db, audience)
    if not users:
        raise DomainError('هیچ کاربری در این گروه مخاطب نیست.')
    with db.tx():
        bid = db.run('INSERT INTO broadcasts(admin_id,audience,text,photo) VALUES (?,?,?,?)',
                     (admin_id, audience, text, photo)).lastrowid
        for uid in users:
            queue(db, uid, text, photo, buttons, bid)
        audit(db, admin_id, f'broadcast #{bid} to {audience} ({len(users)} users)')
    return bid, len(users)


# ---------------------------------------------------------------- users
def touch_user(db, tg_user):
    name = ' '.join(filter(None, [tg_user.first_name, tg_user.last_name]))
    db.run('''INSERT INTO users(id, username, tg_name, last_seen) VALUES (?,?,?,?)
              ON CONFLICT(id) DO UPDATE SET username=excluded.username, tg_name=excluded.tg_name,
              last_seen=excluded.last_seen, blocked=0''',
           (tg_user.id, tg_user.username, name, to_iso(now_utc())))
    return get_user(db, tg_user.id)


def get_user(db, uid):
    return db.one('SELECT * FROM users WHERE id=?', (uid,))


def profile_complete(user):
    return bool(user and user['full_name'] and user['phone'] and user['nickname'])


def clean_line(value, limit):
    value = ' '.join((value or '').split())
    if not value or len(value) > limit:
        return None
    return value


def clean_phone(value):
    value = re.sub(r'[\s()\-]', '', en_digits(value or ''))
    if value.startswith('00'):
        value = '+' + value[2:]
    if re.fullmatch(r'\+?98\d{10}', value):
        value = '0' + value[-10:]
    return value if re.fullmatch(r'\+?\d{8,15}', value) else None


def save_profile(db, uid, field, value):
    if field not in ('full_name', 'phone', 'nickname'):
        raise ValueError(field)
    if field == 'nickname' and db.one('SELECT 1 FROM users WHERE nickname=? COLLATE NOCASE AND id<>?', (value, uid)):
        raise DomainError(T.NICK_TAKEN)
    db.run(f'UPDATE users SET {field}=? WHERE id=?', (value, uid))


# ---------------------------------------------------------------- events
def get_event(db, eid):
    return db.one('SELECT * FROM events WHERE id=?', (eid,))


def confirmed_seats(db, eid):
    return db.value("SELECT COALESCE(SUM(seats),0) FROM enrollments WHERE event_id=? AND status='confirmed'", (eid,))


def remaining(db, event):
    """Free seats, or None for unlimited."""
    if event['capacity'] is None:
        return None
    return max(0, event['capacity'] - confirmed_seats(db, event['id']))


def event_game_names(db, eid):
    return [r[0] for r in db.rows('''SELECT g.name FROM games g JOIN event_games eg ON eg.game_id=g.id
                                     WHERE eg.event_id=? ORDER BY g.name''', (eid,))]


def upcoming_events(db):
    return db.rows("""SELECT * FROM events WHERE status IN ('published','closed') AND starts_at > ?
                      ORDER BY starts_at""", (to_iso(now_utc()),))


def is_open(event):
    return event['status'] == 'published' and from_iso(event['starts_at']) > now_utc()


def payment_info(db, event):
    s = db.settings()
    return (event['card_number'] or s['card_number'], event['card_holder'] or s['card_holder'],
            event['payment_note'] or s['payment_note'])


EVENT_FIELDS = ('title', 'description', 'starts_at', 'location', 'fee', 'capacity', 'max_seats',
                'card_number', 'card_holder', 'payment_note', 'status')


def save_event(db, admin_id, data, game_ids, eid=None):
    """Create or update an event. Returns (event_id, changed_fields)."""
    if data['capacity'] is not None and eid:
        taken = confirmed_seats(db, eid)
        if data['capacity'] < taken:
            raise DomainError(f'ظرفیت نمی‌تواند از تعداد ثبت‌نام‌های قطعی ({taken} نفر) کمتر باشد.')
    with db.tx():
        if eid:
            old = get_event(db, eid)
            changes = {k for k in EVENT_FIELDS if old[k] != data[k]}
            db.run(f'UPDATE events SET {", ".join(f"{k}=?" for k in EVENT_FIELDS)}, '
                   "updated_at=strftime('%Y-%m-%dT%H:%M:%SZ','now') WHERE id=?",
                   (*[data[k] for k in EVENT_FIELDS], eid))
            audit(db, admin_id, f'update event #{eid}: {", ".join(sorted(changes)) or "no field changes"}')
        else:
            eid = db.run(f'INSERT INTO events({", ".join(EVENT_FIELDS)}) VALUES ({",".join("?" * len(EVENT_FIELDS))})',
                         [data[k] for k in EVENT_FIELDS]).lastrowid
            changes = set(EVENT_FIELDS)
            audit(db, admin_id, f'create event #{eid} «{data["title"]}»')
        db.run('DELETE FROM event_games WHERE event_id=?', (eid,))
        for gid in game_ids:
            db.run('INSERT INTO event_games VALUES (?,?)', (eid, gid))
        if 'starts_at' in changes:
            db.run('UPDATE events SET attendance_sent=0 WHERE id=?', (eid,))
    return eid, changes


def set_poster(db, eid, path):
    db.run('UPDATE events SET poster=?, poster_file_id=NULL WHERE id=?', (path, eid))


def notify_event_change(db, admin_id, eid, changes):
    event = get_event(db, eid)
    users = audience_users(db, f'event:{eid}:active')
    for uid in users:
        queue(db, uid, T.event_changed(event, changes))
    audit(db, admin_id, f'notify {len(users)} enrolled users about change to event #{eid}')
    return len(users)


def announce_event(db, admin_id, eid):
    event = get_event(db, eid)
    return broadcast(db, admin_id, 'all', T.new_event_announcement(event), event['poster'],
                     [[{'text': T.BTN_VIEW_EVENT, 'callback_data': f'ev:{eid}'}]])


def needs_refund(enrollment):
    return enrollment['amount'] > 0 and enrollment['status'] in ('confirmed', 'pending')


def cancel_event(db, admin_id, eid):
    event = get_event(db, eid)
    with db.tx():
        for e in db.rows(f"SELECT * FROM enrollments WHERE event_id=? AND status IN {ACTIVE}", (eid,)):
            refund = needs_refund(e)
            _cancel(db, e, 'admin', refund)
            queue(db, e['user_id'], T.event_cancelled(event, refund))
        db.run("UPDATE events SET status='cancelled' WHERE id=?", (eid,))
        audit(db, admin_id, f'cancel event #{eid} «{event["title"]}»')


def delete_event(db, admin_id, eid):
    event = get_event(db, eid)
    if db.value('SELECT COUNT(*) FROM enrollments WHERE event_id=? AND (status IN %s OR refund=?)' % (ACTIVE,),
                (eid, 'needed')):
        raise DomainError('این رویداد ثبت‌نام فعال یا بازگشت وجه انجام‌نشده دارد. به جای حذف، آن را لغو کنید.')
    if db.value('SELECT COUNT(*) FROM scores WHERE event_id=?', (eid,)):
        raise DomainError('برای این رویداد امتیاز ثبت شده است و حذفش جدول امتیازات را تغییر می‌دهد. '
                          'ابتدا امتیازها را پاک کنید.')
    with db.tx():
        db.run('DELETE FROM events WHERE id=?', (eid,))
        audit(db, admin_id, f'delete event #{eid} «{event["title"]}»')
    return event['poster']


# ---------------------------------------------------------------- enrollment
def get_enrollment(db, enr_id):
    return db.one('''SELECT n.*, e.title, e.starts_at, e.location, e.fee, e.status event_status,
                            u.full_name, u.phone, u.nickname, u.username
                     FROM enrollments n JOIN events e ON e.id=n.event_id JOIN users u ON u.id=n.user_id
                     WHERE n.id=?''', (enr_id,))


def find_enrollment(db, eid, uid):
    return db.one('SELECT * FROM enrollments WHERE event_id=? AND user_id=?', (eid, uid))


def check_can_enroll(db, event, uid, seats=1):
    if not event or event['status'] not in ('published', 'closed') or from_iso(event['starts_at']) <= now_utc():
        raise DomainError(T.EVENT_GONE)
    if event['status'] != 'published':
        raise DomainError(T.REG_CLOSED)
    existing = find_enrollment(db, event['id'], uid)
    if existing and existing['status'] in ACTIVE:
        raise DomainError(T.ALREADY_ENROLLED)
    left = remaining(db, event)
    if left is not None and left < seats:
        raise DomainError(T.FULL if left == 0 else T.seats_left(left))
    return left


def enroll(db, eid, uid, seats):
    with db.tx():
        event = get_event(db, eid)
        check_can_enroll(db, event, uid, seats)
        if not 1 <= seats <= event['max_seats']:
            raise DomainError(T.STALE)
        status = 'awaiting_payment' if event['fee'] else 'confirmed'
        db.run('''INSERT INTO enrollments(event_id,user_id,seats,amount,status) VALUES (?,?,?,?,?)
                  ON CONFLICT(event_id,user_id) DO UPDATE SET seats=excluded.seats, amount=excluded.amount,
                  status=excluded.status, attendance=NULL, attended=NULL, refund=NULL, cancelled_by=NULL,
                  updated_at=strftime('%Y-%m-%dT%H:%M:%SZ','now')''',
               (eid, uid, seats, event['fee'] * seats, status))
    return find_enrollment(db, eid, uid)


def active_enrollments(db, uid):
    return db.rows(f'''SELECT n.*, e.title, e.starts_at, e.location FROM enrollments n
                       JOIN events e ON e.id=n.event_id
                       WHERE n.user_id=? AND n.status IN {ACTIVE} AND e.status<>'cancelled' AND e.starts_at > ?
                       ORDER BY e.starts_at''', (uid, to_iso(now_utc())))


def submit_receipt(db, enr_id, uid, kind, file_path=None, text=None):
    with db.tx():
        e = db.one('SELECT * FROM enrollments WHERE id=? AND user_id=?', (enr_id, uid))
        if not e or e['status'] not in ('awaiting_payment', 'declined'):
            raise DomainError(T.RECEIPT_NOT_EXPECTED)
        rid = db.run('INSERT INTO receipts(enrollment_id,kind,file_path,text) VALUES (?,?,?,?)',
                     (enr_id, kind, file_path, text)).lastrowid
        db.run("UPDATE enrollments SET status='pending', updated_at=strftime('%Y-%m-%dT%H:%M:%SZ','now') WHERE id=?",
               (enr_id,))
    return rid


def pending_receipts(db):
    return db.rows('''SELECT r.*, n.seats, n.amount, n.user_id, n.event_id, e.title, e.starts_at, e.capacity,
                             u.full_name, u.phone, u.nickname, u.username
                      FROM receipts r JOIN enrollments n ON n.id=r.enrollment_id
                      JOIN events e ON e.id=n.event_id JOIN users u ON u.id=n.user_id
                      WHERE r.status='pending' ORDER BY r.id''')


def _decide_target(db, receipt_id):
    r = db.one('SELECT * FROM receipts WHERE id=?', (receipt_id,))
    if not r or r['status'] != 'pending':
        raise DomainError('این رسید قبلاً بررسی شده یا دیگر معتبر نیست.')
    e = db.one('SELECT * FROM enrollments WHERE id=?', (r['enrollment_id'],))
    return r, e, get_event(db, e['event_id'])


def approve_receipt(db, admin_id, receipt_id, force=False):
    with db.tx():
        r, e, event = _decide_target(db, receipt_id)
        left = remaining(db, event)
        if left is not None and left < e['seats'] and not force:
            raise CapacityError(f'با تأیید این رسید ظرفیت پر می‌شود: {e["seats"]} نفر درخواست شده و '
                                f'{left} جای خالی مانده است.')
        db.run("UPDATE receipts SET status='approved', reviewed_by=?, reviewed_at=? WHERE id=?",
               (admin_id, to_iso(now_utc()), receipt_id))
        db.run("UPDATE enrollments SET status='confirmed', updated_at=strftime('%Y-%m-%dT%H:%M:%SZ','now') WHERE id=?",
               (e['id'],))
        queue(db, e['user_id'], T.approved(event))
        audit(db, admin_id, f'approve receipt #{receipt_id} (enrollment #{e["id"]}, event #{event["id"]})'
                            + (' over capacity' if force and left is not None and left < e['seats'] else ''))


def decline_receipt(db, admin_id, receipt_id, reason):
    with db.tx():
        r, e, event = _decide_target(db, receipt_id)
        db.run("UPDATE receipts SET status='declined', reason=?, reviewed_by=?, reviewed_at=? WHERE id=?",
               (reason, admin_id, to_iso(now_utc()), receipt_id))
        db.run("UPDATE enrollments SET status='declined', updated_at=strftime('%Y-%m-%dT%H:%M:%SZ','now') WHERE id=?",
               (e['id'],))
        buttons = resend_button(e['id']) if is_open(event) else None
        queue(db, e['user_id'], T.declined(event, reason), buttons=buttons)
        audit(db, admin_id, f'decline receipt #{receipt_id} (enrollment #{e["id"]}): {reason}')


def _cancel(db, e, by, refund):
    db.run('''UPDATE enrollments SET status='cancelled', cancelled_by=?, refund=?,
              updated_at=strftime('%Y-%m-%dT%H:%M:%SZ','now') WHERE id=?''',
           (by, 'needed' if refund else None, e['id']))
    db.run("UPDATE receipts SET status='withdrawn' WHERE enrollment_id=? AND status='pending'", (e['id'],))


def cancel_by_user(db, enr_id, uid):
    """Returns True if the user had paid (or submitted a receipt) and needs a refund."""
    with db.tx():
        e = db.one('SELECT * FROM enrollments WHERE id=? AND user_id=?', (enr_id, uid))
        if not e or e['status'] not in ACTIVE:
            raise DomainError(T.STALE)
        refund = needs_refund(e)
        _cancel(db, e, 'user', refund)
    return refund


def cancel_by_admin(db, admin_id, enr_id):
    with db.tx():
        e = db.one('SELECT * FROM enrollments WHERE id=?', (enr_id,))
        if not e or e['status'] not in ACTIVE:
            raise DomainError('این ثبت‌نام قبلاً لغو شده است.')
        refund = needs_refund(e)
        _cancel(db, e, 'admin', refund)
        queue(db, e['user_id'], T.cancelled_by_admin(get_event(db, e['event_id']), refund))
        audit(db, admin_id, f'cancel enrollment #{enr_id}' + (' (refund needed)' if refund else ''))


def mark_refunded(db, admin_id, enr_id):
    if db.run("UPDATE enrollments SET refund='done' WHERE id=? AND refund='needed'", (enr_id,)).rowcount:
        audit(db, admin_id, f'refund done for enrollment #{enr_id}')


def refunds_needed(db):
    return db.rows('''SELECT n.*, e.title, e.starts_at, u.full_name, u.phone, u.nickname, u.username
                      FROM enrollments n JOIN events e ON e.id=n.event_id JOIN users u ON u.id=n.user_id
                      WHERE n.refund='needed' ORDER BY n.updated_at''')


def set_attendance(db, enr_id, uid, coming):
    e = db.one("SELECT * FROM enrollments WHERE id=? AND user_id=? AND status='confirmed'", (enr_id, uid))
    if not e:
        raise DomainError(T.STALE)
    db.run('UPDATE enrollments SET attendance=? WHERE id=?', ('yes' if coming else 'no', enr_id))


def record_attendance(db, admin_id, enr_id, attended):
    """Record actual attendance for a confirmed registration after the event starts."""
    if attended not in (None, 0, 1):
        raise DomainError('وضعیت حضور نامعتبر است.')
    row = db.one('''SELECT n.status, e.status event_status, e.starts_at FROM enrollments n
                    JOIN events e ON e.id=n.event_id WHERE n.id=?''', (enr_id,))
    if (not row or row['status'] != 'confirmed' or row['event_status'] == 'cancelled'
            or row['starts_at'] > to_iso(now_utc())):
        raise DomainError('ثبت حضور فقط برای ثبت‌نام قطعی رویداد آغازشده ممکن است.')
    db.run('UPDATE enrollments SET attended=? WHERE id=?', (attended, enr_id))
    audit(db, admin_id, f'record attendance for enrollment #{enr_id}: {attended}')


def due_attendance_checks(db):
    """Queue the 'are you still coming?' question for events starting within the configured window."""
    hours = int(db.setting('attendance_hours') or 0)
    if hours <= 0:
        return 0
    now = now_utc()
    count = 0
    events = db.rows("""SELECT * FROM events WHERE status IN ('published','closed') AND attendance_sent=0
                        AND starts_at > ? AND starts_at <= ?""",
                     (to_iso(now), to_iso(now + timedelta(hours=hours))))
    for event in events:
        with db.tx():
            for e in db.rows("SELECT * FROM enrollments WHERE event_id=? AND status='confirmed'", (event['id'],)):
                queue(db, e['user_id'], T.attendance_question(event), event['poster'], [[
                    {'text': T.BTN_COMING, 'callback_data': f'att:{e["id"]}:1'},
                    {'text': T.BTN_NOT_COMING, 'callback_data': f'att:{e["id"]}:0'}]])
                count += 1
            db.run('UPDATE events SET attendance_sent=1 WHERE id=?', (event['id'],))
    return count


# ---------------------------------------------------------------- scores
def set_scores(db, admin_id, eid, game_id, scores):
    """scores: {user_id: float | None}; None clears. Only confirmed enrollees may be scored."""
    allowed = {r[0] for r in db.rows("SELECT user_id FROM enrollments WHERE event_id=? AND status='confirmed'", (eid,))}
    with db.tx():
        for uid, value in scores.items():
            if value is None:
                db.run('DELETE FROM scores WHERE event_id=? AND game_id=? AND user_id=?', (eid, game_id, uid))
            elif uid in allowed:
                db.run('''INSERT INTO scores VALUES (?,?,?,?) ON CONFLICT(event_id,game_id,user_id)
                          DO UPDATE SET score=excluded.score''', (eid, game_id, uid, value))
        audit(db, admin_id, f'scores for event #{eid}, game #{game_id}: {len(scores)} rows')


_RANKED = '''WITH best AS (SELECT user_id, MAX(score) best, COUNT(*) played FROM scores WHERE game_id=? GROUP BY user_id)
             SELECT b.*, u.nickname, RANK() OVER (ORDER BY b.best DESC) AS rank
             FROM best b JOIN users u ON u.id=b.user_id'''


def leaderboard(db, game_id, limit=20):
    return db.rows(f'{_RANKED} ORDER BY rank, u.nickname LIMIT ?', (game_id, limit))


def user_rank(db, game_id, uid):
    return db.one(f'SELECT * FROM ({_RANKED}) WHERE user_id=?', (game_id, uid))


def games_with_scores(db):
    return db.rows('SELECT * FROM games WHERE id IN (SELECT DISTINCT game_id FROM scores) ORDER BY name')


def profile_stats(db, uid):
    events = db.value('''SELECT COUNT(*) FROM enrollments n JOIN events e ON e.id=n.event_id
                         WHERE n.user_id=? AND n.status='confirmed' AND n.attended=1
                         AND e.status<>'cancelled' AND e.starts_at <= ?''', (uid, to_iso(now_utc())))
    games = []
    for g in db.rows('''SELECT g.id, g.name, MAX(s.score) best, COUNT(*) played FROM scores s
                        JOIN games g ON g.id=s.game_id WHERE s.user_id=? GROUP BY g.id ORDER BY played DESC, g.name''',
                     (uid,)):
        rank = user_rank(db, g['id'], uid)
        games.append({**dict(g), 'rank': rank['rank'] if rank else None})
    history = db.rows('''SELECT e.starts_at, g.name game, s.score FROM scores s JOIN events e ON e.id=s.event_id
                         JOIN games g ON g.id=s.game_id WHERE s.user_id=? ORDER BY e.starts_at DESC LIMIT 10''', (uid,))
    return {'events': events, 'games': games}, history


def user_directory(db, *, q='', event_id=None, participated=False, paid=False, page=None, page_size=50):
    """Return users and counts for the admin directory. A missing page returns all matches.

    Participation requires actual attendance recorded by an admin.
    A paid registration is confirmed and has a positive recorded amount. This also
    includes imported paid registrations, which do not have individual receipts.
    When both filters are set, the same registration must meet both conditions.
    """
    now = to_iso(now_utc())
    args = [now, now]
    event_clause = ''
    if event_id is not None:
        event_clause = ' AND n.event_id=?'
        args.append(event_id)
    sql = '''WITH event_counts AS (
                SELECT n.user_id, COUNT(*) AS events,
                       SUM(CASE WHEN e.starts_at<=? AND n.attended=1
                                THEN 1 ELSE 0 END) AS participated,
                       SUM(CASE WHEN n.amount>0 THEN 1 ELSE 0 END) AS paid,
                       SUM(CASE WHEN e.starts_at<=? AND n.attended=1
                                     AND n.amount>0 THEN 1 ELSE 0 END) AS participated_paid
                FROM enrollments n JOIN events e ON e.id=n.event_id
                WHERE n.status='confirmed' AND n.refund IS NULL AND e.status<>'cancelled' ''' + event_clause + '''
                GROUP BY n.user_id
            )
            SELECT u.*, COALESCE(c.events,0) AS events, COALESCE(c.participated,0) AS participated,
                   COALESCE(c.paid,0) AS paid
            FROM users u LEFT JOIN event_counts c ON c.user_id=u.id WHERE 1=1'''
    q = en_digits(q.strip())
    if q:
        sql += ''' AND (instr(lower(COALESCE(u.full_name,'')),lower(?))>0
                     OR instr(lower(COALESCE(u.tg_name,'')),lower(?))>0
                     OR instr(lower(COALESCE(u.nickname,'')),lower(?))>0
                     OR instr(COALESCE(u.phone,''),?)>0
                     OR instr(lower(COALESCE(u.username,'')),lower(?))>0
                     OR instr(CAST(u.id AS TEXT),?)>0)'''
        args.extend([q] * 6)
    if participated and paid:
        sql += ' AND c.participated_paid>0'
    elif participated:
        sql += ' AND c.participated>0'
    elif paid:
        sql += ' AND c.paid>0'
    elif event_id is not None:
        sql += ' AND c.events>0'

    total = db.value('SELECT COUNT(*) FROM (' + sql + ')', args)
    pages = max(1, (total + page_size - 1) // page_size)
    sql += ' ORDER BY u.created_at DESC, u.id DESC'
    if page is not None:
        page = min(max(page, 1), pages)
        sql += ' LIMIT ? OFFSET ?'
        args.extend((page_size, (page - 1) * page_size))
    return db.rows(sql, args), total, page, pages


# ---------------------------------------------------------------- admins
def hash_password(password):
    salt = secrets.token_bytes(16)
    digest = hashlib.scrypt(password.encode(), salt=salt, n=2 ** 14, r=8, p=1)
    return f'scrypt${salt.hex()}${digest.hex()}'


def verify_password(password, stored):
    try:
        _, salt, digest = stored.split('$')
        candidate = hashlib.scrypt(password.encode(), salt=bytes.fromhex(salt), n=2 ** 14, r=8, p=1)
        return hmac.compare_digest(candidate.hex(), digest)
    except ValueError:
        return False


def create_admin(db, username, display_name, password):
    if len(password) < 10:
        raise DomainError('رمز عبور باید دست‌کم ۱۰ نویسه باشد.')
    if not re.fullmatch(r'[A-Za-z0-9_.\-]{3,32}', username):
        raise DomainError('نام کاربری فقط حروف انگلیسی، عدد و . _ - (۳ تا ۳۲ نویسه)')
    if db.one('SELECT 1 FROM admins WHERE username=?', (username,)):
        raise DomainError('این نام کاربری قبلاً ثبت شده است.')
    return db.run('INSERT INTO admins(username,display_name,password_hash) VALUES (?,?,?)',
                  (username, display_name or username, hash_password(password))).lastrowid


def authenticate(db, username, password):
    admin = db.one('SELECT * FROM admins WHERE username=? AND active=1', (username,))
    # Hash anyway so timing doesn't reveal whether the username exists.
    stored = admin['password_hash'] if admin else 'scrypt$00$00'
    ok = verify_password(password, stored)
    return admin if admin and ok else None
