import csv
import io
import re
import tempfile
import unittest
from datetime import timedelta
from pathlib import Path

from fastapi.testclient import TestClient

from boardgame_house import fa
from boardgame_house import services as S
from boardgame_house.config import Config
from boardgame_house.db import DB
from boardgame_house.web.app import create_app
from tests.test_services import tg

PNG = b'\x89PNG\r\n\x1a\n' + b'0' * 64


class WebTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.config = Config(data_dir=Path(self.tmp.name), secret_key='test', bot_enabled=False)
        self.db = DB(':memory:')
        S.create_admin(self.db, 'admin', 'ادمین', 'long-enough-password')
        self.client = TestClient(create_app(self.config, self.db))

    def tearDown(self):
        self.db.close()
        self.tmp.cleanup()

    def csrf(self, path='/'):
        return re.search(r'name="csrf" value="([^"]+)"', self.client.get(path).text)[1]

    def login(self):
        r = self.client.post('/login', data={'csrf': self.csrf('/login'), 'username': 'admin',
                                             'password': 'long-enough-password'}, follow_redirects=False)
        self.assertEqual(r.status_code, 303)

    def future_jalali(self, days=3):
        iso = fa.to_iso(fa.now_utc() + timedelta(days=days))
        return fa.form_date(iso)

    def create_event(self, **over):
        data = {'csrf': self.csrf('/events/new'), 'title': 'شب کاتان', 'date': self.future_jalali(), 'time': '۱۸:۳۰',
                'location': 'کافه', 'fee': '۲۵۰٬۰۰۰', 'capacity': '10', 'max_seats': '2', 'status': 'published'}
        data.update(over)
        r = self.client.post('/events/new', data=data, files={'poster': ('p.png', PNG, 'image/png')},
                             follow_redirects=False)
        self.assertEqual(r.status_code, 303, r.text[:500])
        return int(r.headers['location'].rsplit('/', 1)[1])

    def test_pages_require_login(self):
        for path in ('/', '/events', '/receipts', '/files/posters/x.png', '/settings', '/users', '/users/export.csv'):
            r = self.client.get(path, follow_redirects=False)
            self.assertEqual((r.status_code, r.headers['location']), (303, '/login'), path)

    def test_wrong_password_and_missing_csrf(self):
        r = self.client.post('/login', data={'csrf': self.csrf('/login'), 'username': 'admin', 'password': 'nope'})
        self.assertEqual(r.status_code, 401)
        self.assertIn('درست نیست', r.text)
        self.login()
        r = self.client.post('/events/new', data={'title': 'x'})
        self.assertEqual(r.status_code, 400)

    def test_create_event_parses_persian_input_and_stores_poster(self):
        self.login()
        eid = self.create_event()
        e = S.get_event(self.db, eid)
        self.assertEqual((e['fee'], e['capacity'], e['max_seats'], e['status']), (250000, 10, 2, 'published'))
        self.assertTrue(e['starts_at'].endswith('15:00:00Z'))  # 18:30 Tehran
        self.assertTrue((self.config.uploads / e['poster']).exists())
        page = self.client.get(f'/events/{eid}').text
        self.assertIn('شب کاتان', page)
        self.assertEqual(self.client.get(f'/files/{e["poster"]}').content, PNG)

    def test_invalid_event_input_rerenders_with_error(self):
        self.login()
        r = self.client.post('/events/new', data={'csrf': self.csrf('/events/new'), 'title': 'x',
                                                  'date': '1405/13/40', 'time': '10:00'})
        self.assertEqual(r.status_code, 200)
        self.assertIn('معتبر نیست', r.text)
        self.assertEqual(self.db.value('SELECT COUNT(*) FROM events'), 0)

    def test_non_image_poster_rejected(self):
        self.login()
        r = self.client.post('/events/new', data={'csrf': self.csrf('/events/new'), 'title': 'x',
                                                  'date': self.future_jalali(), 'time': '10:00'},
                             files={'poster': ('p.png', b'<html>', 'image/png')})
        self.assertIn('JPG یا PNG', r.text)

    def test_receipt_review_flow(self):
        self.login()
        eid = self.create_event()
        S.touch_user(self.db, tg(7))
        e = S.enroll(self.db, eid, 7, 2)
        rid = S.submit_receipt(self.db, e['id'], 7, 'text', text='مبلغ ۵۰۰۰۰۰ پیگیری ۱۲۳۴۵۶')
        page = self.client.get('/receipts').text
        self.assertIn('پیگیری', page)
        self.assertIn('۵۰۰٬۰۰۰ تومان', page)
        r = self.client.post(f'/receipts/{rid}/approve', data={'csrf': self.csrf()}, follow_redirects=False)
        self.assertEqual(r.status_code, 303)
        self.assertEqual(S.find_enrollment(self.db, eid, 7)['status'], 'confirmed')
        self.assertIn('تأیید شد', self.db.value('SELECT text FROM outbox WHERE user_id=7'))
        self.assertIn('تأیید شد', self.client.get('/receipts/history').text)

    def test_files_cannot_escape_uploads(self):
        self.login()
        secret = Path(self.tmp.name) / 'bgh.sqlite3'
        secret.write_text('secret')
        for path in ('/files/../bgh.sqlite3', '/files/%2e%2e/bgh.sqlite3'):
            self.assertNotEqual(self.client.get(path).text, 'secret')

    def test_broadcast_escapes_html(self):
        self.login()
        S.touch_user(self.db, tg(5))
        self.client.post('/notify', data={'csrf': self.csrf(), 'audience': 'all', 'text': 'سلام <b>همه</b>'})
        self.assertEqual(self.db.value('SELECT text FROM outbox WHERE user_id=5'), 'سلام &lt;b&gt;همه&lt;/b&gt;')

    def test_scores_form(self):
        self.login()
        gid = self.db.run("INSERT INTO games(name) VALUES ('کاتان')").lastrowid
        eid = self.create_event(fee='0', games=str(gid))
        S.touch_user(self.db, tg(9))
        S.save_profile(self.db, 9, 'nickname', 'nine')
        S.enroll(self.db, eid, 9, 1)
        self.assertIn('name="u_9"', self.client.get(f'/events/{eid}').text)
        self.client.post(f'/events/{eid}/scores/{gid}', data={'csrf': self.csrf(), 'u_9': '۱۲٫۵'})
        self.assertEqual(S.leaderboard(self.db, gid)[0]['best'], 12.5)

    def test_all_pages_render(self):
        self.login()
        eid = self.create_event()
        self.db.run("INSERT INTO games(name) VALUES ('ریدرز')")
        for path in ('/', '/events', '/events?tab=past', f'/events/{eid}', f'/events/{eid}/edit', '/receipts',
                     '/receipts/history', '/refunds', '/games', '/games/1', '/users', '/notify',
                     f'/notify?audience=event:{eid}:active', '/settings', '/audit', f'/events/{eid}/export.csv'):
            self.assertEqual(self.client.get(path).status_code, 200, path)

    def test_user_filters_and_csv_use_the_same_results(self):
        self.login()
        eid = self.create_event()
        for uid in (7, 8):
            S.touch_user(self.db, tg(uid))
            S.save_profile(self.db, uid, 'full_name', f'نام {uid}')
            e = S.enroll(self.db, eid, uid, 1)
            rid = S.submit_receipt(self.db, e['id'], uid, 'text', text='پیگیری ۱۲۳۴۵۶')
            if uid == 7:
                S.approve_receipt(self.db, 1, rid)
        self.db.run('UPDATE events SET starts_at=? WHERE id=?',
                    (fa.to_iso(fa.now_utc() - timedelta(days=1)), eid))
        enrollment = S.find_enrollment(self.db, eid, 7)
        self.assertIn(f'/enrollments/{enrollment["id"]}/attendance', self.client.get(f'/events/{eid}').text)
        marked = self.client.post(f'/enrollments/{enrollment["id"]}/attendance',
                                  data={'csrf': self.csrf(), 'attended': 'yes'}, follow_redirects=False)
        self.assertEqual(marked.status_code, 303)
        self.assertEqual(S.find_enrollment(self.db, eid, 7)['attended'], 1)
        params = {'event_id': eid, 'participated': '1', 'paid': '1'}
        page = self.client.get('/users', params=params)
        self.assertEqual(page.status_code, 200)
        self.assertIn('/users/7', page.text)
        self.assertNotIn('/users/8', page.text)
        result = self.client.get('/users/export.csv', params=params)
        self.assertEqual(result.status_code, 200)
        self.assertTrue(result.content.startswith(b'\xef\xbb\xbf'))
        self.assertIn('attachment', result.headers['content-disposition'])
        rows = list(csv.reader(io.StringIO(result.text.lstrip('\ufeff'))))
        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[1][0], '7')
        self.assertEqual(rows[1][5:8], ['1', '1', '1'])
        self.assertEqual(len(list(csv.reader(io.StringIO(
            self.client.get('/users/export.csv', params={**params, 'q': 'missing'}).text.lstrip('\ufeff'))))), 1)

    def test_user_export_includes_all_pages(self):
        self.login()
        for uid in range(100, 155):
            self.db.run('INSERT INTO users(id, full_name) VALUES (?,?)', (uid, f'User {uid}'))
        page = self.client.get('/users?page=2')
        self.assertEqual(page.status_code, 200)
        self.assertIn('صفحهٔ قبل', page.text)
        result = self.client.get('/users/export.csv')
        rows = list(csv.reader(io.StringIO(result.text.lstrip('\ufeff'))))
        self.assertEqual(len(rows), 56)


if __name__ == '__main__':
    unittest.main()
