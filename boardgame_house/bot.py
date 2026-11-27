import asyncio
import json
import logging
import re
import time
from pathlib import Path

from aiogram import Bot, F, Router
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ChatType, ParseMode
from aiogram.exceptions import (TelegramAPIError, TelegramBadRequest, TelegramForbiddenError,
                                TelegramRetryAfter)
from aiogram.filters import Command, CommandObject, CommandStart
from aiogram.types import (BotCommand, CallbackQuery, FSInputFile, InlineKeyboardButton,
                           InlineKeyboardMarkup, KeyboardButton, Message, ReplyKeyboardMarkup)

from . import services as S
from . import texts as T
from .fa import en_digits, short_fa

log = logging.getLogger(__name__)
CAPTION_LIMIT = 1024
MAX_RECEIPT_BYTES = 10 * 1024 * 1024


def menu():
    return ReplyKeyboardMarkup(resize_keyboard=True, is_persistent=True, keyboard=[
        [KeyboardButton(text=T.BTN_EVENTS)],
        [KeyboardButton(text=T.BTN_MINE), KeyboardButton(text=T.BTN_BOARD)],
        [KeyboardButton(text=T.BTN_PROFILE), KeyboardButton(text=T.BTN_HELP)]])


def form_keyboard(phone=False):
    rows = [[KeyboardButton(text=T.BTN_SEND_PHONE, request_contact=True)]] if phone else []
    return ReplyKeyboardMarkup(resize_keyboard=True, keyboard=rows + [[KeyboardButton(text=T.BTN_CANCEL_FORM)]])


def inline(rows):
    return InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(**b) for b in row] for row in rows])


def btn(text, data):
    return {'text': text, 'callback_data': data}


PROFILE_STEPS = {
    'full_name': (T.ASK_NAME_EDIT, False),
    'phone': (T.ASK_PHONE, True),
    'nickname': (T.ASK_NICKNAME, False),
}


class BotApp:
    def __init__(self, config, db):
        self.config = config
        self.db = db
        self.bot = Bot(config.bot_token, default=DefaultBotProperties(parse_mode=ParseMode.HTML))
        self.router = Router()
        self.photo_cache = {}  # local path -> Telegram file_id, so broadcasts upload once
        self._register()

    # ------------------------------------------------------------ helpers
    def admin_url(self, path):
        return f'{self.config.public_url}{path}' if self.config.public_url else ''

    def poster_path(self, rel):
        return self.config.uploads / rel if rel else None

    async def send_event(self, chat_id, event, uid):
        db = self.db
        left = S.remaining(db, event)
        text = T.event_card(event, left if left is not None else 1, S.event_game_names(db, event['id']))
        mine = S.find_enrollment(db, event['id'], uid)
        rows = []
        if mine and mine['status'] in S.ACTIVE:
            text += f'\n\nثبت‌نام شما: {T.STATUS[mine["status"]]}'
            if mine['status'] in ('awaiting_payment', 'declined'):
                rows.append([btn(T.BTN_PAY, f'pay:{mine["id"]}')])
        elif S.is_open(event) and (left is None or left > 0):
            rows.append([btn(T.BTN_ENROLL, f'en:{event["id"]}')])
        rows.append([btn(T.BTN_BACK_EVENTS, 'evs')])
        markup = inline(rows)
        if event['poster'] and self.poster_path(event['poster']).exists():
            photo = event['poster_file_id'] or FSInputFile(self.poster_path(event['poster']))
            fits = len(text) <= CAPTION_LIMIT
            msg = await self.bot.send_photo(chat_id, photo, caption=text if fits else None,
                                            reply_markup=markup if fits else None)
            if not event['poster_file_id']:
                db.run('UPDATE events SET poster_file_id=? WHERE id=?', (msg.photo[-1].file_id, event['id']))
            if fits:
                return
        await self.bot.send_message(chat_id, text, reply_markup=markup)

    async def ask_profile_field(self, message, uid, field, then):
        self.db.set_state(uid, field, {'then': then})
        prompt, phone = PROFILE_STEPS[field]
        if field == 'full_name' and then.startswith('en:'):
            prompt = T.ASK_NAME
        await message.answer(prompt, reply_markup=form_keyboard(phone))

    async def continue_enrollment(self, message, uid, eid):
        """Profile is complete: pick seats (if allowed) then show the summary."""
        db = self.db
        event = S.get_event(db, eid)
        try:
            left = S.check_can_enroll(db, event, uid)
        except S.DomainError as e:
            await message.answer(str(e), reply_markup=menu())
            return
        most = event['max_seats'] if left is None else min(event['max_seats'], left)
        if most > 1:
            rows = [[btn(T.seats_label(n), f'st:{eid}:{n}') for n in range(i, min(i + 4, most + 1))]
                    for i in range(1, most + 1, 4)]
            await message.answer(T.ASK_SEATS, reply_markup=inline(rows + [[btn(T.BTN_ABORT, 'ab')]]))
        else:
            await self.show_summary(message, uid, eid, 1)

    async def show_summary(self, message, uid, eid, seats):
        event = S.get_event(self.db, eid)
        user = S.get_user(self.db, uid)
        await message.answer(T.summary(event, user, seats), reply_markup=inline([
            [btn(T.BTN_CONFIRM, f'cf:{eid}:{seats}')],
            [btn(T.BTN_EDIT_INFO, f'ed:{eid}'), btn(T.BTN_ABORT, 'ab')]]))

    async def ask_payment(self, message, uid, enrollment):
        db = self.db
        event = S.get_event(db, enrollment['event_id'])
        card_number, holder, note = S.payment_info(db, event)
        if not card_number:
            await message.answer(T.NO_PAYMENT_INFO, reply_markup=menu())
            return
        db.set_state(uid, 'receipt', {'enr': enrollment['id']})
        await message.answer(T.payment_instructions(event, enrollment['amount'], card_number, holder, note),
                             reply_markup=menu())

    async def save_receipt(self, message, uid, enr_id):
        db = self.db
        kind, rel, text = None, None, None
        if message.photo:
            kind, file = 'photo', message.photo[-1]
            ext = '.jpg'
        elif message.document:
            doc = message.document
            mime = doc.mime_type or ''
            if not (mime.startswith('image/') or mime == 'application/pdf'):
                await message.answer(T.RECEIPT_BAD)
                return
            kind, file = 'document', doc
            ext = '.pdf' if mime == 'application/pdf' else Path(doc.file_name or 'x.jpg').suffix.lower()[:6] or '.jpg'
        elif message.text:
            text = message.text.strip()
            # A real receipt carries an amount or a tracking number; this stops stray chat being filed as one.
            if len(re.findall(r'\d', en_digits(text))) < 4:
                await message.answer(T.RECEIPT_BAD)
                return
            if len(text) > 2000:
                await message.answer(T.RECEIPT_TOO_LONG)
                return
            kind = 'text'
        else:
            await message.answer(T.RECEIPT_BAD)
            return
        if kind != 'text':
            if (file.file_size or 0) > MAX_RECEIPT_BYTES:
                await message.answer(T.RECEIPT_TOO_BIG)
                return
            rel = f'receipts/{enr_id}-{int(time.time())}{ext}'
            dest = self.config.uploads / rel
            dest.parent.mkdir(parents=True, exist_ok=True)
            await self.bot.download(file, destination=dest)
        try:
            S.submit_receipt(db, enr_id, uid, kind, rel, text)
        except S.DomainError as e:
            db.clear_state(uid)
            await message.answer(str(e), reply_markup=menu())
            return
        db.clear_state(uid)
        await message.answer(T.RECEIPT_RECEIVED, reply_markup=menu())
        row = S.get_enrollment(db, enr_id)
        S.notify_admins(db, self.config.admin_ids, T.admin_new_receipt(row, self.admin_url('/receipts')))

    # ------------------------------------------------------------ handlers
    def _register(self):
        r = self.router
        r.message.filter(F.chat.type == ChatType.PRIVATE)
        db = self.db

        @r.message.outer_middleware()
        @r.callback_query.outer_middleware()
        async def touch(handler, event, data):
            if event.from_user:
                S.touch_user(db, event.from_user)
            return await handler(event, data)

        @r.message(CommandStart())
        async def start(m: Message, command: CommandObject):
            db.clear_state(m.from_user.id)
            await m.answer(T.WELCOME, reply_markup=menu())
            arg = command.args or ''
            if arg.startswith('ev_') and arg[3:].isdigit():
                event = S.get_event(db, int(arg[3:]))
                if event and event['status'] in ('published', 'closed'):
                    await self.send_event(m.chat.id, event, m.from_user.id)

        @r.message(Command('help'))
        @r.message(F.text == T.BTN_HELP)
        async def help_(m: Message):
            db.clear_state(m.from_user.id)
            await m.answer(T.help_text(db.setting('support')), reply_markup=menu())

        @r.message(Command('cancel'))
        @r.message(F.text == T.BTN_CANCEL_FORM)
        async def cancel(m: Message):
            db.clear_state(m.from_user.id)
            await m.answer(T.FORM_CANCELLED, reply_markup=menu())

        @r.message(Command('whoami'))
        async def whoami(m: Message):
            await m.answer(f'شناسه عددی تلگرام شما: <code>{m.from_user.id}</code>')

        @r.message(Command('events'))
        @r.message(F.text == T.BTN_EVENTS)
        async def events(m: Message):
            db.clear_state(m.from_user.id)
            await list_events(m)

        async def list_events(m):
            rows = S.upcoming_events(db)
            if not rows:
                await m.answer(T.NO_EVENTS, reply_markup=menu())
                return
            await m.answer(T.EVENTS_HEADER, reply_markup=inline(
                [[btn(f'{e["title"]} · {short_fa(e["starts_at"]).split()[0]}', f'ev:{e["id"]}')] for e in rows]))

        @r.callback_query(F.data == 'evs')
        async def cb_events(c: CallbackQuery):
            await c.answer()
            await list_events(c.message)

        @r.callback_query(F.data.startswith('ev:'))
        async def cb_event(c: CallbackQuery):
            event = S.get_event(db, int(c.data[3:]))
            if not event or event['status'] not in ('published', 'closed'):
                await c.answer(T.EVENT_GONE, show_alert=True)
                return
            await c.answer()
            await self.send_event(c.message.chat.id, event, c.from_user.id)

        @r.callback_query(F.data.startswith('en:'))
        async def cb_enroll(c: CallbackQuery):
            eid, uid = int(c.data[3:]), c.from_user.id
            try:
                S.check_can_enroll(db, S.get_event(db, eid), uid)
            except S.DomainError as e:
                await c.answer(str(e), show_alert=True)
                return
            await c.answer()
            user = S.get_user(db, uid)
            if S.profile_complete(user):
                await self.continue_enrollment(c.message, uid, eid)
            else:
                missing = next(f for f in PROFILE_STEPS if not user[f])
                await self.ask_profile_field(c.message, uid, missing, f'en:{eid}')

        @r.callback_query(F.data.startswith('st:'))
        async def cb_seats(c: CallbackQuery):
            _, eid, seats = c.data.split(':')
            await c.answer()
            await c.message.edit_reply_markup(reply_markup=None)
            await self.show_summary(c.message, c.from_user.id, int(eid), int(seats))

        @r.callback_query(F.data.startswith('ed:'))
        async def cb_edit_then_enroll(c: CallbackQuery):
            await c.answer()
            await c.message.edit_reply_markup(reply_markup=None)
            await self.ask_profile_field(c.message, c.from_user.id, 'full_name', f'en:{c.data[3:]}:all')

        @r.callback_query(F.data == 'ab')
        async def cb_abort(c: CallbackQuery):
            await c.answer()
            await c.message.edit_reply_markup(reply_markup=None)
            await c.message.answer(T.ABORTED, reply_markup=menu())

        @r.callback_query(F.data.startswith('cf:'))
        async def cb_confirm(c: CallbackQuery):
            _, eid, seats = c.data.split(':')
            uid = c.from_user.id
            try:
                enrollment = S.enroll(db, int(eid), uid, int(seats))
            except S.DomainError as e:
                await c.answer(str(e), show_alert=True)
                return
            await c.answer()
            await c.message.edit_reply_markup(reply_markup=None)
            if enrollment['status'] == 'confirmed':
                await c.message.answer(T.free_confirmed(S.get_event(db, int(eid))), reply_markup=menu())
            else:
                await self.ask_payment(c.message, uid, enrollment)

        @r.callback_query(F.data.startswith('pay:'))
        async def cb_pay(c: CallbackQuery):
            uid = c.from_user.id
            e = db.one('SELECT * FROM enrollments WHERE id=? AND user_id=?', (int(c.data[4:]), uid))
            if not e or e['status'] not in ('awaiting_payment', 'declined') or not S.is_open(S.get_event(db, e['event_id'])):
                await c.answer(T.RECEIPT_NOT_EXPECTED, show_alert=True)
                return
            await c.answer()
            await self.ask_payment(c.message, uid, e)

        @r.message(Command('my'))
        @r.message(F.text == T.BTN_MINE)
        async def mine(m: Message):
            uid = m.from_user.id
            db.clear_state(uid)
            rows = S.active_enrollments(db, uid)
            if not rows:
                await m.answer(T.NO_ENROLLMENTS, reply_markup=menu())
                return
            await m.answer(T.MINE_HEADER, reply_markup=menu())
            for e in rows:
                buttons = []
                if e['status'] in ('awaiting_payment', 'declined'):
                    buttons.append([btn(T.BTN_PAY, f'pay:{e["id"]}')])
                buttons.append([btn(T.BTN_CANCEL_ENROLL, f'cx:{e["id"]}')])
                await m.answer(T.enrollment_line(e), reply_markup=inline(buttons))

        @r.callback_query(F.data.startswith('cx:'))
        async def cb_cancel_ask(c: CallbackQuery):
            e = next((x for x in S.active_enrollments(db, c.from_user.id) if x['id'] == int(c.data[3:])), None)
            if not e:
                await c.answer(T.STALE, show_alert=True)
                return
            await c.answer()
            await c.message.answer(T.cancel_question(e), reply_markup=inline([
                [btn(T.BTN_YES_CANCEL, f'cxy:{e["id"]}'), btn(T.BTN_NO_KEEP, 'keep')]]))

        @r.callback_query(F.data == 'keep')
        async def cb_keep(c: CallbackQuery):
            await c.answer()
            await c.message.edit_text(T.KEPT)

        @r.callback_query(F.data.startswith('cxy:'))
        async def cb_cancel(c: CallbackQuery):
            enr_id, uid = int(c.data[4:]), c.from_user.id
            try:
                refund = S.cancel_by_user(db, enr_id, uid)
            except S.DomainError as e:
                await c.answer(str(e), show_alert=True)
                return
            await c.answer()
            db.clear_state(uid)
            await c.message.edit_text(T.cancelled_by_user(refund))
            if refund:
                S.notify_admins(db, self.config.admin_ids,
                                T.admin_user_cancelled(S.get_enrollment(db, enr_id), self.admin_url('/refunds')))

        @r.callback_query(F.data.startswith('att:'))
        async def cb_attendance(c: CallbackQuery):
            _, enr_id, coming = c.data.split(':')
            enr_id = int(enr_id)
            try:
                if coming == '1':
                    S.set_attendance(db, enr_id, c.from_user.id, True)
                else:
                    S.set_attendance(db, enr_id, c.from_user.id, False)
            except S.DomainError as e:
                await c.answer(str(e), show_alert=True)
                return
            await c.answer()
            await c.message.edit_reply_markup(reply_markup=None)
            if coming == '1':
                await c.message.answer(T.COMING)
            else:
                await c.message.answer(T.NOT_COMING_CONFIRM, reply_markup=inline([
                    [btn(T.BTN_YES_CANCEL, f'cxy:{enr_id}'), btn(T.BTN_COMING, f'att:{enr_id}:1')]]))

        @r.message(Command('leaderboard'))
        @r.message(F.text == T.BTN_BOARD)
        async def board(m: Message):
            db.clear_state(m.from_user.id)
            games = S.games_with_scores(db)
            if not games:
                await m.answer(T.NO_GAMES, reply_markup=menu())
            elif len(games) == 1:
                await show_board(m, games[0], m.from_user.id)
            else:
                await m.answer(T.PICK_GAME, reply_markup=inline(
                    [[btn(g['name'], f'lb:{g["id"]}')] for g in games]))

        async def show_board(m, game, uid):
            rows = S.leaderboard(db, game['id'])
            await m.answer(T.leaderboard(game, rows, S.user_rank(db, game['id'], uid)), reply_markup=menu())

        @r.callback_query(F.data.startswith('lb:'))
        async def cb_board(c: CallbackQuery):
            game = db.one('SELECT * FROM games WHERE id=?', (int(c.data[3:]),))
            await c.answer()
            if game:
                await show_board(c.message, game, c.from_user.id)

        @r.message(Command('profile'))
        @r.message(F.text == T.BTN_PROFILE)
        async def profile(m: Message):
            uid = m.from_user.id
            db.clear_state(uid)
            user = S.get_user(db, uid)
            stats, history = S.profile_stats(db, uid)
            await m.answer(T.profile(user, stats, history), reply_markup=inline([
                [btn('✏️ نام', 'pf:full_name'), btn('✏️ شماره', 'pf:phone'), btn('✏️ نام مستعار', 'pf:nickname')]]))

        @r.callback_query(F.data.startswith('pf:'))
        async def cb_profile_edit(c: CallbackQuery):
            field = c.data[3:]
            await c.answer()
            if field in PROFILE_STEPS:
                await self.ask_profile_field(c.message, c.from_user.id, field, 'profile')

        @r.callback_query()
        async def cb_unknown(c: CallbackQuery):
            await c.answer(T.STALE, show_alert=True)

        @r.message()
        async def fallback(m: Message):
            uid = m.from_user.id
            step, data = db.get_state(uid)
            if step in PROFILE_STEPS:
                await profile_input(m, uid, step, data)
            elif step == 'receipt':
                await self.save_receipt(m, uid, data['enr'])
            elif m.photo or m.document:
                # Receipt sent without pressing a button: accept it if the target is unambiguous.
                waiting = [e for e in S.active_enrollments(db, uid) if e['status'] in ('awaiting_payment', 'declined')]
                if len(waiting) == 1:
                    await self.save_receipt(m, uid, waiting[0]['id'])
                else:
                    await mine(m)
            else:
                await m.answer(T.WELCOME, reply_markup=menu())

        async def profile_input(m, uid, step, data):
            if step == 'phone' and m.contact:
                if m.contact.user_id != uid:
                    await m.answer(T.FOREIGN_CONTACT)
                    return
                value = S.clean_phone(m.contact.phone_number)
            elif step == 'phone':
                value = S.clean_phone(m.text)
            else:
                value = S.clean_line(m.text, 60 if step == 'full_name' else 30)
            if not value:
                await m.answer({'phone': T.BAD_PHONE, 'full_name': T.BAD_NAME}.get(step, T.BAD_NICKNAME))
                return
            try:
                S.save_profile(db, uid, step, value)
            except S.DomainError as e:
                await m.answer(str(e))
                return
            then = data.get('then', 'profile')
            user = S.get_user(db, uid)
            order = list(PROFILE_STEPS)
            # 'en:<id>:all' walks every field (edit before enrolling); otherwise only the missing ones.
            walk_all = then.endswith(':all')
            rest = order[order.index(step) + 1:] if walk_all else [f for f in order if not user[f]]
            if rest:
                await self.ask_profile_field(m, uid, rest[0], then)
                return
            db.clear_state(uid)
            if then.startswith('en:'):
                await m.answer(T.PROFILE_SAVED, reply_markup=menu())
                await self.continue_enrollment(m, uid, int(then.split(':')[1]))
            else:
                await m.answer(T.PROFILE_SAVED, reply_markup=menu())

    # ------------------------------------------------------------ background loops
    async def outbox_loop(self):
        while True:
            rows = self.db.rows("SELECT * FROM outbox WHERE status='queued' ORDER BY id LIMIT 25")
            if not rows:
                await asyncio.sleep(1)
                continue
            for row in rows:
                try:
                    await self._deliver(row)
                except Exception as e:
                    log.exception('outbox delivery %s failed', row['id'])
                    self.db.run("UPDATE outbox SET status='failed', error=? WHERE id=?", (str(e)[:200], row['id']))
                await asyncio.sleep(0.05)  # stay under Telegram's ~30 msg/s global limit

    async def _deliver(self, row):
        db = self.db
        markup = inline(json.loads(row['buttons'])) if row['buttons'] else None
        try:
            if row['photo'] and (self.config.uploads / row['photo']).exists():
                photo = self.photo_cache.get(row['photo']) or FSInputFile(self.config.uploads / row['photo'])
                if len(row['text']) <= CAPTION_LIMIT:
                    msg = await self.bot.send_photo(row['user_id'], photo, caption=row['text'], reply_markup=markup)
                else:
                    msg = await self.bot.send_photo(row['user_id'], photo)
                    await self.bot.send_message(row['user_id'], row['text'], reply_markup=markup)
                self.photo_cache[row['photo']] = msg.photo[-1].file_id
            else:
                await self.bot.send_message(row['user_id'], row['text'], reply_markup=markup)
            db.run("UPDATE outbox SET status='sent', attempts=attempts+1 WHERE id=?", (row['id'],))
        except TelegramRetryAfter as e:
            await asyncio.sleep(e.retry_after + 1)
        except TelegramForbiddenError as e:
            db.run("UPDATE outbox SET status='failed', error=?, attempts=attempts+1 WHERE id=?", (str(e)[:200], row['id']))
            db.run('UPDATE users SET blocked=1 WHERE id=?', (row['user_id'],))
        except TelegramBadRequest as e:
            db.run("UPDATE outbox SET status='failed', error=?, attempts=attempts+1 WHERE id=?", (str(e)[:200], row['id']))
        except (TelegramAPIError, OSError) as e:  # network trouble: retry a few times, then give up
            status = 'failed' if row['attempts'] >= 4 else 'queued'
            db.run('UPDATE outbox SET status=?, error=?, attempts=attempts+1 WHERE id=?', (status, str(e)[:200], row['id']))
            await asyncio.sleep(5)

    async def scheduler_loop(self):
        while True:
            try:
                S.due_attendance_checks(self.db)
            except Exception:
                log.exception('attendance check failed')
            await asyncio.sleep(60)

    async def set_commands(self):
        await self.bot.set_my_commands([BotCommand(command=c, description=d) for c, d in [
            ('start', 'شروع و منوی اصلی'), ('events', 'رویدادهای پیش رو'), ('my', 'ثبت‌نام‌های من'),
            ('leaderboard', 'جدول امتیازات'), ('profile', 'پروفایل من'), ('help', 'راهنما')]])
