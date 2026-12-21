import json
import sqlite3
import tempfile
import unittest
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace

from boardgame_house import fa
from boardgame_house import services as S
from boardgame_house.db import DB, SCHEMA
from boardgame_house.legacy import import_legacy


def tg(uid, first='کاربر'):
    return SimpleNamespace(id=uid, first_name=first, last_name=None, username=f'u{uid}')


class Base(unittest.TestCase):
    def setUp(self):
        self.db = DB(':memory:')
        self.admin = S.create_admin(self.db, 'admin', 'ادمین', 'long-enough-password')
        self.db.set_setting('card_number', '5041721047946778')
        for uid in (1, 2, 3, 4):
            S.touch_user(self.db, tg(uid))
            for field, value in (('full_name', f'نام {uid}'), ('phone', f'0912000000{uid}'), ('nickname', f'n{uid}')):
                S.save_profile(self.db, uid, field, value)

    def tearDown(self):
        self.db.close()

    def event(self, **over):
        data = {'title': 'شب بازی', 'description': '', 'location': 'کافه', 'fee': 100000, 'capacity': 4,
                'max_seats': 3, 'card_number': '', 'card_holder': '', 'payment_note': '', 'status': 'published',
                'starts_at': fa.to_iso(fa.now_utc() + timedelta(days=3))}
        data.update(over)
        return S.save_event(self.db, self.admin, data, [])[0]

    def pay(self, eid, uid, seats=1):
        e = S.enroll(self.db, eid, uid, seats)
        return S.submit_receipt(self.db, e['id'], uid, 'text', text='واریز ۱۰۰۰۰۰ پیگیری 123456')

    def outbox(self, uid):
        return [r['text'] for r in self.db.rows('SELECT text FROM outbox WHERE user_id=? ORDER BY id', (uid,))]


class EnrollmentTests(Base):
    def test_free_event_confirms_immediately(self):
        eid = self.event(fee=0)
        e = S.enroll(self.db, eid, 1, 2)
        self.assertEqual((e['status'], e['amount']), ('confirmed', 0))
        self.assertEqual(S.confirmed_seats(self.db, eid), 2)

    def test_paid_enrollment_amount_is_fee_times_seats(self):
        eid = self.event()
        e = S.enroll(self.db, eid, 1, 3)
        self.assertEqual((e['status'], e['amount']), ('awaiting_payment', 300000))

    def test_only_confirmed_seats_count_toward_capacity(self):
        eid = self.event(capacity=2)
        r1, r2 = self.pay(eid, 1, 2), self.pay(eid, 2, 2)   # both may pay while nothing is confirmed
        S.approve_receipt(self.db, self.admin, r1)
        with self.assertRaises(S.CapacityError):
            S.approve_receipt(self.db, self.admin, r2)
        with self.assertRaises(S.DomainError):                # full: new enrollments refused
            S.enroll(self.db, eid, 3, 1)
        S.approve_receipt(self.db, self.admin, r2, force=True)  # admin can deliberately overbook
        self.assertEqual(S.confirmed_seats(self.db, eid), 4)

    def test_seat_request_beyond_remaining_is_refused(self):
        eid = self.event(capacity=3, fee=0)
        S.enroll(self.db, eid, 1, 2)
        with self.assertRaisesRegex(S.DomainError, '۱'):
            S.enroll(self.db, eid, 2, 2)

    def test_cannot_exceed_max_seats_or_enroll_twice(self):
        eid = self.event(max_seats=2)
        with self.assertRaises(S.DomainError):
            S.enroll(self.db, eid, 1, 3)
        S.enroll(self.db, eid, 1, 1)
        with self.assertRaises(S.DomainError):
            S.enroll(self.db, eid, 1, 1)

    def test_draft_closed_and_past_events_refuse_enrollment(self):
        for over in ({'status': 'draft'}, {'status': 'closed'}):
            with self.assertRaises(S.DomainError):
                S.enroll(self.db, self.event(**over), 1, 1)
        past = self.event()
        self.db.run('UPDATE events SET starts_at=? WHERE id=?', (fa.to_iso(fa.now_utc() - timedelta(hours=1)), past))
        with self.assertRaises(S.DomainError):
            S.enroll(self.db, past, 1, 1)

    def test_decline_then_resubmit_then_approve(self):
        eid = self.event()
        rid = self.pay(eid, 1)
        S.decline_receipt(self.db, self.admin, rid, 'مبلغ کم است')
        enr = S.find_enrollment(self.db, eid, 1)
        self.assertEqual(enr['status'], 'declined')
        msg = self.db.one('SELECT * FROM outbox WHERE user_id=1 ORDER BY id DESC LIMIT 1')
        self.assertIn('مبلغ کم است', msg['text'])
        self.assertEqual(json.loads(msg['buttons'])[0][0]['callback_data'], f'pay:{enr["id"]}')
        rid2 = S.submit_receipt(self.db, enr['id'], 1, 'photo', file_path='receipts/x.jpg')
        S.approve_receipt(self.db, self.admin, rid2)
        self.assertEqual(S.find_enrollment(self.db, eid, 1)['status'], 'confirmed')
        with self.assertRaises(S.DomainError):  # double review is refused
            S.approve_receipt(self.db, self.admin, rid2)

    def test_receipt_not_accepted_when_not_expected(self):
        eid = self.event(fee=0)
        e = S.enroll(self.db, eid, 1, 1)
        with self.assertRaises(S.DomainError):
            S.submit_receipt(self.db, e['id'], 1, 'text', text='123456')
        with self.assertRaises(S.DomainError):  # someone else's enrollment
            S.submit_receipt(self.db, S.enroll(self.db, self.event(), 2, 1)['id'], 1, 'text', text='123456')


class CancellationTests(Base):
    def test_user_cancel_unpaid_needs_no_refund_and_allows_reenroll(self):
        eid = self.event()
        e = S.enroll(self.db, eid, 1, 1)
        self.assertFalse(S.cancel_by_user(self.db, e['id'], 1))
        e = S.enroll(self.db, eid, 1, 2)
        self.assertEqual((e['status'], e['seats']), ('awaiting_payment', 2))

    def test_user_cancel_after_paying_flags_refund_and_frees_seat(self):
        eid = self.event(capacity=1)
        S.approve_receipt(self.db, self.admin, self.pay(eid, 1))
        enr = S.find_enrollment(self.db, eid, 1)
        self.assertTrue(S.cancel_by_user(self.db, enr['id'], 1))
        self.assertEqual(S.confirmed_seats(self.db, eid), 0)
        self.assertEqual([r['id'] for r in S.refunds_needed(self.db)], [enr['id']])
        S.mark_refunded(self.db, self.admin, enr['id'])
        self.assertEqual(S.refunds_needed(self.db), [])

    def test_cancel_with_pending_receipt_withdraws_it(self):
        eid = self.event()
        rid = self.pay(eid, 1)
        S.cancel_by_user(self.db, S.find_enrollment(self.db, eid, 1)['id'], 1)
        self.assertEqual(self.db.value('SELECT status FROM receipts WHERE id=?', (rid,)), 'withdrawn')
        self.assertEqual(S.pending_receipts(self.db), [])

    def test_cancel_event_notifies_and_flags_refunds(self):
        eid = self.event()
        S.approve_receipt(self.db, self.admin, self.pay(eid, 1))
        S.enroll(self.db, eid, 2, 1)
        S.cancel_event(self.db, self.admin, eid)
        self.assertEqual(S.get_event(self.db, eid)['status'], 'cancelled')
        self.assertEqual(len(S.refunds_needed(self.db)), 1)
        self.assertIn('لغو شد', self.outbox(1)[-1])
        self.assertIn('لغو شد', self.outbox(2)[-1])

    def test_delete_refused_with_active_enrollments(self):
        eid = self.event()
        S.enroll(self.db, eid, 1, 1)
        with self.assertRaises(S.DomainError):
            S.delete_event(self.db, self.admin, eid)
        empty = self.event()
        S.delete_event(self.db, self.admin, empty)
        self.assertIsNone(S.get_event(self.db, empty))

    def test_capacity_cannot_drop_below_confirmed(self):
        eid = self.event(fee=0, capacity=4)
        S.enroll(self.db, eid, 1, 3)
        data = dict(S.get_event(self.db, eid))
        data['capacity'] = 2
        with self.assertRaises(S.DomainError):
            S.save_event(self.db, self.admin, data, [], eid)


class AttendanceTests(Base):
    def test_check_is_sent_once_inside_window_to_confirmed_only(self):
        soon = self.event(fee=0, starts_at=fa.to_iso(fa.now_utc() + timedelta(hours=5)))
        later = self.event(fee=0, starts_at=fa.to_iso(fa.now_utc() + timedelta(days=5)))
        S.enroll(self.db, soon, 1, 1)
        S.enroll(self.db, later, 2, 1)
        paid = self.event(starts_at=fa.to_iso(fa.now_utc() + timedelta(hours=5)))
        S.enroll(self.db, paid, 3, 1)  # unpaid: not asked
        self.assertEqual(S.due_attendance_checks(self.db), 1)
        self.assertEqual(S.due_attendance_checks(self.db), 0)
        self.assertEqual(len(self.outbox(1)), 1)
        self.assertEqual(self.outbox(2), [])
        self.assertEqual(self.outbox(3), [])

    def test_rescheduling_rearms_the_check(self):
        eid = self.event(fee=0, starts_at=fa.to_iso(fa.now_utc() + timedelta(hours=5)))
        S.enroll(self.db, eid, 1, 1)
        S.due_attendance_checks(self.db)
        data = dict(S.get_event(self.db, eid))
        data['starts_at'] = fa.to_iso(fa.now_utc() + timedelta(hours=6))
        S.save_event(self.db, self.admin, data, [], eid)
        self.assertEqual(S.due_attendance_checks(self.db), 1)


class UserDirectoryTests(Base):
    def test_filters_use_confirmed_registrations_and_same_event(self):
        past_free = self.event(fee=0)
        past_paid = self.event()
        future_paid = self.event()
        S.enroll(self.db, past_free, 1, 1)
        S.approve_receipt(self.db, self.admin, self.pay(future_paid, 1))
        S.approve_receipt(self.db, self.admin, self.pay(past_paid, 2))
        self.pay(past_paid, 3)  # pending receipt is not a paid registration
        S.approve_receipt(self.db, self.admin, self.pay(past_paid, 4))
        S.set_attendance(self.db, S.find_enrollment(self.db, past_paid, 4)['id'], 4, False)
        self.db.run('UPDATE events SET starts_at=? WHERE id IN (?,?)',
                    (fa.to_iso(fa.now_utc() - timedelta(days=1)), past_free, past_paid))
        for eid, uid, attended in ((past_free, 1, 1), (past_paid, 2, 1), (past_paid, 4, 0)):
            S.record_attendance(self.db, self.admin, S.find_enrollment(self.db, eid, uid)['id'], attended)

        def ids(**filters):
            return {r['id'] for r in S.user_directory(self.db, **filters)[0]}

        self.assertEqual(ids(participated=True), {1, 2})
        self.assertEqual(ids(paid=True), {1, 2, 4})
        self.assertEqual(ids(participated=True, paid=True), {2})
        self.assertEqual(ids(event_id=past_free), {1})
        self.assertEqual(ids(event_id=past_free, paid=True), set())
        self.assertEqual(ids(q='۰۰۰۰۰۰۲', paid=True), {2})
        S.cancel_by_admin(self.db, self.admin, S.find_enrollment(self.db, past_paid, 2)['id'])
        self.assertEqual(ids(participated=True, paid=True), set())

    def test_imported_paid_and_cancelled_events(self):
        eid = self.event(starts_at=fa.to_iso(fa.now_utc() - timedelta(days=2)))
        # Legacy imports have confirmed amounts without individual receipts.
        self.db.run("INSERT INTO enrollments(event_id,user_id,amount,status) VALUES (?,?,?, 'confirmed')", (eid, 1, 100000))
        rows, total, page, pages = S.user_directory(self.db, paid=True, page=9, page_size=1)
        self.assertEqual(([r['id'] for r in rows], total, page, pages), ([1], 1, 1, 1))
        self.db.run("UPDATE events SET status='cancelled' WHERE id=?", (eid,))
        self.assertEqual(S.user_directory(self.db, paid=True)[1], 0)

    def test_attendance_requires_started_confirmed_event_and_resets_on_reenrollment(self):
        eid = self.event(fee=0)
        e = S.enroll(self.db, eid, 1, 1)
        with self.assertRaises(S.DomainError):
            S.record_attendance(self.db, self.admin, e['id'], 1)
        self.db.run('UPDATE events SET starts_at=? WHERE id=?',
                    (fa.to_iso(fa.now_utc() - timedelta(days=1)), eid))
        S.set_attendance(self.db, e['id'], 1, True)
        self.assertEqual(S.user_directory(self.db, participated=True)[1], 0)
        S.record_attendance(self.db, self.admin, e['id'], 1)
        self.assertEqual(S.profile_stats(self.db, 1)[0]['events'], 1)
        S.record_attendance(self.db, self.admin, e['id'], None)
        self.assertEqual(S.profile_stats(self.db, 1)[0]['events'], 0)
        S.record_attendance(self.db, self.admin, e['id'], 1)
        S.cancel_by_admin(self.db, self.admin, e['id'])
        self.db.run('UPDATE events SET starts_at=? WHERE id=?',
                    (fa.to_iso(fa.now_utc() + timedelta(days=1)), eid))
        S.enroll(self.db, eid, 1, 1)
        self.assertIsNone(S.find_enrollment(self.db, eid, 1)['attended'])

    def test_existing_database_migrates_with_unknown_attendance(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'existing.sqlite3'
            old = sqlite3.connect(path)
            old.executescript(SCHEMA[0] + '; PRAGMA user_version=1;')
            old.execute('INSERT INTO users(id) VALUES (123)')
            old.execute("INSERT INTO events(id,title,starts_at,status) VALUES (1,'Old','2020-01-01T00:00:00Z','closed')")
            old.execute("INSERT INTO enrollments(event_id,user_id,amount,status) VALUES (1,123,100,'confirmed')")
            old.commit()
            old.close()
            upgraded = DB(path)
            try:
                self.assertIsNone(S.find_enrollment(upgraded, 1, 123)['attended'])
                self.assertEqual(S.user_directory(upgraded, paid=True)[1], 1)
                self.assertEqual(S.user_directory(upgraded, participated=True)[1], 0)
            finally:
                upgraded.close()


class ScoreTests(Base):
    def setUp(self):
        super().setUp()
        self.game = self.db.run("INSERT INTO games(name) VALUES ('ریدرز')").lastrowid
        self.other = self.db.run("INSERT INTO games(name) VALUES ('کاتان')").lastrowid
        self.e1, self.e2 = self.event(fee=0), self.event(fee=0)
        for eid in (self.e1, self.e2):
            for uid in (1, 2, 3):
                S.enroll(self.db, eid, uid, 1)

    def test_leaderboard_uses_best_score_per_player_with_ties(self):
        S.set_scores(self.db, self.admin, self.e1, self.game, {1: 50, 2: 80, 3: 70})
        S.set_scores(self.db, self.admin, self.e2, self.game, {1: 90, 2: 60, 3: 80})
        board = S.leaderboard(self.db, self.game)
        self.assertEqual([(r['nickname'], r['best'], r['rank']) for r in board],
                         [('n1', 90, 1), ('n2', 80, 2), ('n3', 80, 2)])
        self.assertEqual(S.user_rank(self.db, self.game, 3)['played'], 2)

    def test_leaderboards_are_per_game(self):
        S.set_scores(self.db, self.admin, self.e1, self.game, {1: 10})
        S.set_scores(self.db, self.admin, self.e1, self.other, {2: 5})
        self.assertEqual([r['user_id'] for r in S.leaderboard(self.db, self.other)], [2])

    def test_unconfirmed_players_are_not_scored_and_blank_clears(self):
        S.enroll(self.db, self.e1, 4, 1)
        S.cancel_by_user(self.db, S.find_enrollment(self.db, self.e1, 4)['id'], 4)
        S.set_scores(self.db, self.admin, self.e1, self.game, {1: 10, 4: 99})
        self.assertEqual([r['user_id'] for r in S.leaderboard(self.db, self.game)], [1])
        S.set_scores(self.db, self.admin, self.e1, self.game, {1: None})
        self.assertEqual(S.leaderboard(self.db, self.game), [])

    def test_profile_counts_past_events_and_games(self):
        S.set_scores(self.db, self.admin, self.e1, self.game, {1: 10})
        self.db.run('UPDATE events SET starts_at=? WHERE id=?', (fa.to_iso(fa.now_utc() - timedelta(days=1)), self.e1))
        S.record_attendance(self.db, self.admin, S.find_enrollment(self.db, self.e1, 1)['id'], 1)
        stats, history = S.profile_stats(self.db, 1)
        self.assertEqual(stats['events'], 1)
        self.assertEqual(stats['games'][0]['rank'], 1)
        self.assertEqual(len(history), 1)


class MiscTests(Base):
    def test_nickname_unique_case_insensitive(self):
        S.save_profile(self.db, 1, 'nickname', 'Alpha')
        with self.assertRaises(S.DomainError):
            S.save_profile(self.db, 2, 'nickname', 'alpha')

    def test_phone_normalisation(self):
        self.assertEqual(S.clean_phone('۰۹۱۲ ۳۴۵ ۶۷۸۹'), '09123456789')
        self.assertEqual(S.clean_phone('+98 912 345 6789'), '09123456789')
        self.assertIsNone(S.clean_phone('salam'))

    def test_password_hashing_and_auth(self):
        self.assertTrue(S.authenticate(self.db, 'ADMIN', 'long-enough-password'))
        self.assertIsNone(S.authenticate(self.db, 'admin', 'wrong'))
        self.assertIsNone(S.authenticate(self.db, 'nobody', 'long-enough-password'))
        with self.assertRaises(S.DomainError):
            S.create_admin(self.db, 'x2', 'x', 'short')

    def test_broadcast_audiences_skip_blocked_users(self):
        self.db.run('UPDATE users SET blocked=1 WHERE id=4')
        _, n = S.broadcast(self.db, self.admin, 'all', 'سلام')
        self.assertEqual(n, 3)
        eid = self.event()
        S.approve_receipt(self.db, self.admin, self.pay(eid, 1))
        S.enroll(self.db, eid, 2, 1)
        self.assertEqual(S.audience_users(self.db, f'event:{eid}:confirmed'), [1])
        self.assertEqual(S.audience_users(self.db, f'event:{eid}:unconfirmed'), [2])
        with self.assertRaises(S.DomainError):
            S.audience_users(self.db, 'event:1:everyone; DROP')

    def test_jalali_parse_and_format(self):
        iso = fa.parse_jalali('۱۴۰۵/۹/۱۵', '۱۸:۳۰')
        self.assertEqual(iso, '2026-12-06T15:00:00Z')
        self.assertEqual(fa.datetime_fa(iso), 'یکشنبه ۱۵ آذر ۱۴۰۵، ساعت ۱۸:۳۰')
        for bad in (('1405/13/01', '10:00'), ('1405/12/31', '10:00'), ('hello', '10:00'), ('1405/01/01', '25:00')):
            with self.assertRaises(ValueError):
                fa.parse_jalali(*bad)


class LegacyImportTests(unittest.TestCase):
    def test_import_prototype_database(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'old.sqlite3'
            old = sqlite3.connect(path)
            old.executescript('''
              CREATE TABLE events (id INTEGER PRIMARY KEY, name TEXT, fee TEXT, currency TEXT, instructions TEXT,
                open INTEGER, series TEXT);
              CREATE TABLE registrations (id INTEGER PRIMARY KEY, user_id INTEGER, event_id INTEGER, name TEXT,
                surname TEXT, phone TEXT, nickname TEXT, status TEXT, receipt TEXT, receipt_kind TEXT);
              CREATE TABLE scores (registration_id INTEGER, round TEXT, score REAL);
              INSERT INTO events VALUES (1,'ریدرز','400000','IRT','card',1,'raiders');
              INSERT INTO registrations VALUES (1,10,1,'علی','رضایی','0912','Ali','paid',NULL,NULL),
                                               (2,20,1,'سارا','احمدی','0935','ali','paid',NULL,NULL),
                                               (3,30,1,'x','y','0','z','pending',NULL,NULL);
              INSERT INTO scores VALUES (1,'r1',40),(1,'r2',55),(2,'r1',60);''')
            old.commit()
            old.close()
            db = DB(':memory:')
            stats = import_legacy(db, path)
            self.assertEqual(stats, {'events': 1, 'users': 2, 'enrollments': 2, 'scores': 2})
            game = db.value("SELECT id FROM games WHERE name='ریدرز'")
            self.assertEqual([(r['user_id'], r['best']) for r in S.leaderboard(db, game)], [(20, 60), (10, 55)])
            self.assertEqual(db.value('SELECT nickname FROM users WHERE id=20'), 'ali-20')
            db.close()


if __name__ == '__main__':
    unittest.main()
