"""Drive the bot with fake Telegram updates; a recording session stands in for the Bot API."""
import asyncio
import itertools
import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path

from aiogram import Dispatcher
from aiogram.client.session.base import BaseSession
from aiogram.methods import AnswerCallbackQuery, SendMessage, SendPhoto, TelegramMethod
from aiogram.types import CallbackQuery, Chat, Contact, Message, PhotoSize, Update, User

from boardgame_house import fa
from boardgame_house import services as S
from boardgame_house import texts as T
from boardgame_house.bot import BotApp
from boardgame_house.config import Config
from boardgame_house.db import DB

ids = itertools.count(1000)


class FakeSession(BaseSession):
    def __init__(self):
        super().__init__()
        self.calls = []

    async def make_request(self, bot, method: TelegramMethod, timeout=None):
        self.calls.append(method)
        if isinstance(method, (SendMessage, SendPhoto)):
            photo = [PhotoSize(file_id='cached-photo', file_unique_id='u', width=1, height=1)] if isinstance(method, SendPhoto) else None
            return Message(message_id=next(ids), date=datetime.now(), chat=Chat(id=method.chat_id, type='private'),
                           text=getattr(method, 'text', None), photo=photo)
        return True

    async def stream_content(self, *a, **k):
        yield b''

    async def close(self):
        pass


class BotFlowTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = DB(':memory:')
        self.config = Config(bot_token='42:TEST', admin_ids={999}, data_dir=Path(self.tmp.name),
                             public_url='https://admin.example')
        self.app = BotApp(self.config, self.db)
        self.session = FakeSession()
        self.app.bot.session = self.session
        self.dp = Dispatcher()
        self.dp.include_router(self.app.router)
        self.admin = S.create_admin(self.db, 'admin', 'ادمین', 'long-enough-password')
        self.db.set_setting('card_number', '5041721047946778')
        self.db.set_setting('card_holder', 'سجاد')
        self.user = User(id=77, is_bot=False, first_name='مریم', username='maryam')

    async def asyncTearDown(self):
        self.db.close()
        self.tmp.cleanup()

    def event(self, **over):
        data = {'title': 'شب کاتان', 'description': 'توضیح', 'location': 'کافه', 'fee': 150000, 'capacity': 6,
                'max_seats': 3, 'card_number': '', 'card_holder': '', 'payment_note': '', 'status': 'published',
                'starts_at': fa.to_iso(fa.now_utc() + timedelta(days=3))}
        data.update(over)
        return S.save_event(self.db, self.admin, data, [])[0]

    async def send(self, text=None, **kw):
        self.session.calls.clear()
        msg = Message(message_id=next(ids), date=datetime.now(), chat=Chat(id=self.user.id, type='private'),
                      from_user=self.user, text=text, **kw)
        await self.dp.feed_update(self.app.bot, Update(update_id=next(ids), message=msg))
        return self.replies()

    async def tap(self, data):
        self.session.calls.clear()
        msg = Message(message_id=next(ids), date=datetime.now(), chat=Chat(id=self.user.id, type='private'), text='x')
        cb = CallbackQuery(id=str(next(ids)), from_user=self.user, chat_instance='c', data=data, message=msg)
        await self.dp.feed_update(self.app.bot, Update(update_id=next(ids), callback_query=cb))
        return self.replies()

    def replies(self):
        return [c for c in self.session.calls if isinstance(c, (SendMessage, SendPhoto))]

    def alerts(self):
        return [c.text for c in self.session.calls if isinstance(c, AnswerCallbackQuery) and c.text]

    @staticmethod
    def buttons(reply):
        markup = reply.reply_markup
        return [b.callback_data for row in markup.inline_keyboard for b in row] if markup and hasattr(markup, 'inline_keyboard') else []

    async def test_full_paid_enrollment_flow(self):
        eid = self.event()
        out = await self.send('/start')
        self.assertIn('خوش آمدید', out[0].text)
        out = await self.send(T.BTN_EVENTS)
        self.assertEqual(self.buttons(out[0]), [f'ev:{eid}'])
        out = await self.tap(f'ev:{eid}')
        self.assertIn('۱۵۰٬۰۰۰ تومان', out[0].text)
        self.assertIn('۶ جای خالی', out[0].text)
        self.assertIn(f'en:{eid}', self.buttons(out[0]))

        # First enrollment collects the profile
        out = await self.tap(f'en:{eid}')
        self.assertIn('نام و نام خانوادگی', out[0].text)
        out = await self.send('مریم احمدی')
        self.assertIn('شماره موبایل', out[0].text)
        out = await self.send('0912')
        self.assertIn('درست به نظر نمی‌رسد', out[0].text)
        out = await self.send(contact=Contact(phone_number='+989121112233', first_name='م', user_id=77))
        self.assertIn('نام مستعار', out[0].text)
        out = await self.send('Maryam')
        self.assertIn('چند نفر', out[-1].text)
        self.assertEqual(S.get_user(self.db, 77)['phone'], '09121112233')

        out = await self.tap(f'st:{eid}:2')
        self.assertIn('۳۰۰٬۰۰۰ تومان', out[0].text)       # summary: 2 × 150k
        self.assertIn(f'cf:{eid}:2', self.buttons(out[0]))
        out = await self.tap(f'cf:{eid}:2')
        self.assertIn('5041-7210-4794-6778', out[0].text)
        self.assertIn('سجاد', out[0].text)

        out = await self.send('سلام')                       # chit-chat isn't filed as a receipt
        self.assertIn('عکس رسید', out[0].text)
        out = await self.send('انتقال وجه ۳۰۰,۰۰۰ تومان شماره پیگیری 884422')
        self.assertIn('دریافت شد', out[0].text)
        enr = S.find_enrollment(self.db, eid, 77)
        self.assertEqual(enr['status'], 'pending')
        admin_ping = self.db.one('SELECT text FROM outbox WHERE user_id=999')['text']
        self.assertIn('https://admin.example/receipts', admin_ping)

        # Approval from the web side reaches the user through the outbox
        rid = self.db.value('SELECT id FROM receipts')
        S.approve_receipt(self.db, self.admin, rid)
        self.session.calls.clear()
        for row in self.db.rows("SELECT * FROM outbox WHERE status='queued'"):
            await self.app._deliver(row)
        sent = {c.chat_id: c.text for c in self.replies()}
        self.assertIn('قطعی است', sent[77])
        self.assertEqual(self.db.value("SELECT COUNT(*) FROM outbox WHERE status='queued'"), 0)

        # Second event reuses the stored profile: straight to seats
        eid2 = self.event(title='شب ریدرز', max_seats=1, fee=0)
        out = await self.tap(f'en:{eid2}')
        self.assertIn('لطفاً اطلاعات ثبت‌نام را بررسی کنید', out[0].text)
        out = await self.tap(f'cf:{eid2}:1')
        self.assertIn('قطعی شد', out[0].text)

    async def test_my_enrollments_cancel_paid_notifies_admins(self):
        eid = self.event()
        for f, v in (('full_name', 'م'), ('phone', '09120000000'), ('nickname', 'm')):
            S.touch_user(self.db, self.user)
            S.save_profile(self.db, 77, f, v)
        e = S.enroll(self.db, eid, 77, 1)
        S.approve_receipt(self.db, self.admin, S.submit_receipt(self.db, e['id'], 77, 'text', text='123456'))
        out = await self.send(T.BTN_MINE)
        self.assertIn('قطعی', out[1].text)
        self.assertEqual(self.buttons(out[1]), [f'cx:{e["id"]}'])
        out = await self.tap(f'cx:{e["id"]}')
        self.assertIn('بازگرداندن وجه', out[0].text)
        await self.tap(f'cxy:{e["id"]}')
        self.assertEqual(S.find_enrollment(self.db, eid, 77)['refund'], 'needed')
        self.assertIn('/refunds', self.db.value('SELECT text FROM outbox WHERE user_id=999 ORDER BY id DESC'))

    async def test_photo_receipt_without_state_goes_to_only_waiting_enrollment(self):
        eid = self.event()
        S.touch_user(self.db, self.user)
        e = S.enroll(self.db, eid, 77, 1)
        photo = [PhotoSize(file_id='f1', file_unique_id='u1', width=10, height=10, file_size=100)]
        self.app.bot.download = lambda file, destination: asyncio.sleep(0, Path(destination).write_bytes(b'img'))
        out = await self.send(photo=photo)
        self.assertIn('دریافت شد', out[0].text)
        r = self.db.one('SELECT * FROM receipts WHERE enrollment_id=?', (e['id'],))
        self.assertEqual(r['kind'], 'photo')
        self.assertTrue((self.config.uploads / r['file_path']).exists())

    async def test_full_event_hides_enroll_and_rejects_stale_button(self):
        eid = self.event(capacity=1, fee=0)
        S.touch_user(self.db, User(id=5, is_bot=False, first_name='x'))
        S.enroll(self.db, eid, 5, 1)
        out = await self.tap(f'ev:{eid}')
        self.assertIn('تکمیل شده', out[0].text)
        self.assertNotIn(f'en:{eid}', self.buttons(out[0]))
        await self.tap(f'en:{eid}')
        self.assertIn(T.FULL, self.alerts())

    async def test_attendance_no_then_confirm_cancels(self):
        eid = self.event(fee=0, starts_at=fa.to_iso(fa.now_utc() + timedelta(hours=3)))
        S.touch_user(self.db, self.user)
        e = S.enroll(self.db, eid, 77, 1)
        S.due_attendance_checks(self.db)
        out = await self.tap(f'att:{e["id"]}:0')
        self.assertEqual(self.buttons(out[0]), [f'cxy:{e["id"]}', f'att:{e["id"]}:1'])
        await self.tap(f'cxy:{e["id"]}')
        self.assertEqual(S.find_enrollment(self.db, eid, 77)['status'], 'cancelled')

    async def test_leaderboard_and_profile(self):
        gid = self.db.run("INSERT INTO games(name) VALUES ('کاتان')").lastrowid
        eid = self.event(fee=0)
        S.touch_user(self.db, self.user)
        S.save_profile(self.db, 77, 'nickname', 'Maryam')
        S.enroll(self.db, eid, 77, 1)
        S.set_scores(self.db, self.admin, eid, gid, {77: 42.5})
        out = await self.send(T.BTN_BOARD)
        self.assertIn('🥇 Maryam — ۴۲٫۵', out[0].text)
        out = await self.send(T.BTN_PROFILE)
        self.assertIn('کاتان: بهترین امتیاز ۴۲٫۵', out[0].text)

    async def test_blocked_user_is_marked(self):
        from aiogram.exceptions import TelegramForbiddenError
        S.touch_user(self.db, self.user)
        S.queue(self.db, 77, 'hi')

        async def blocked(*a, **k):
            raise TelegramForbiddenError(method=None, message='bot was blocked by the user')
        self.app.bot.send_message = blocked
        await self.app._deliver(self.db.one('SELECT * FROM outbox'))
        self.assertEqual(S.get_user(self.db, 77)['blocked'], 1)
        self.assertEqual(self.db.value('SELECT status FROM outbox'), 'failed')


if __name__ == '__main__':
    unittest.main()
