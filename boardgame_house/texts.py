"""All user-facing Persian text for the bot. HTML parse mode: escape user/admin input with esc()."""
from html import escape as esc

from .fa import card, date_fa, datetime_fa, fa_digits, fee_label, money, time_fa

# --- main menu (reply keyboard)
BTN_EVENTS = '🎲 رویدادهای پیش رو'
BTN_MINE = '🎟 ثبت‌نام‌های من'
BTN_BOARD = '🏆 جدول امتیازات'
BTN_PROFILE = '👤 پروفایل من'
BTN_HELP = '❓ راهنما'
BTN_SEND_PHONE = '📱 ارسال شماره‌ام'
BTN_CANCEL_FORM = 'انصراف'

STATUS = {
    'awaiting_payment': '⏳ در انتظار پرداخت',
    'pending': '🔎 در حال بررسی رسید',
    'confirmed': '✅ قطعی',
    'declined': '⚠️ رسید تأیید نشد',
    'cancelled': '✖️ لغو شده',
}

WELCOME = (
    'سلام! به بوردگیم هاوس خوش آمدید 🎲\n\n'
    'از اینجا می‌توانید رویدادهای پیش رو را ببینید، ثبت‌نام کنید و امتیازهایتان را دنبال کنید. '
    'از دکمه‌های پایین صفحه شروع کنید.'
)


def help_text(support):
    text = (
        '<b>راهنمای ربات</b>\n\n'
        f'{BTN_EVENTS}: فهرست رویدادها و ثبت‌نام\n'
        f'{BTN_MINE}: وضعیت ثبت‌نام‌ها، ارسال رسید و لغو ثبت‌نام\n'
        f'{BTN_BOARD}: رتبه‌بندی بازیکنان هر بازی\n'
        f'{BTN_PROFILE}: سوابق، امتیازها و ویرایش اطلاعات شما\n\n'
        '<b>پرداخت چطور انجام می‌شود؟</b>\n'
        'بعد از ثبت‌نام، شماره کارت و مبلغ را برایتان می‌فرستیم. پس از واریز، عکس رسید یا متن پیامک بانک را '
        'همین‌جا بفرستید. ثبت‌نام بعد از تأیید رسید توسط ادمین قطعی می‌شود.\n\n'
        'اطلاعات تماس شما فقط در اختیار ادمین‌هاست و در جدول امتیازات فقط نام مستعارتان دیده می‌شود.'
    )
    if support:
        text += f'\n\nسؤالی دارید؟ با {esc(support)} در تماس باشید.'
    return text


# --- events
NO_EVENTS = 'فعلاً رویدادی برای ثبت‌نام نداریم. به‌محض تعریف رویداد جدید خبرتان می‌کنیم 🙂'
EVENTS_HEADER = 'رویدادهای پیش رو 👇\nبرای دیدن جزئیات و ثبت‌نام، یکی را انتخاب کنید.'
EVENT_GONE = 'این رویداد دیگر در دسترس نیست.'
BTN_ENROLL = '📝 ثبت‌نام'
BTN_BACK_EVENTS = '« بازگشت به رویدادها'


def capacity_line(event, remaining):
    if event['capacity'] is None:
        return ''
    if remaining <= 0:
        return '👥 ظرفیت: تکمیل شده'
    return f'👥 ظرفیت: {fa_digits(remaining)} جای خالی از {fa_digits(event["capacity"])} نفر'


def event_card(event, remaining, games):
    lines = [f'<b>🎲 {esc(event["title"])}</b>', '',
             f'📅 {date_fa(event["starts_at"])}', f'🕰 ساعت {time_fa(event["starts_at"])}']
    if event['location']:
        lines.append(f'📍 {esc(event["location"])}')
    fee = fee_label(event['fee'])
    lines.append(f'💳 ورودی: {fee}{" برای هر نفر" if event["fee"] and event["max_seats"] > 1 else ""}')
    cap = capacity_line(event, remaining)
    if cap:
        lines.append(cap)
    if games:
        lines.append('🎯 بازی‌ها: ' + '، '.join(esc(g) for g in games))
    if event['status'] == 'closed':
        lines += ['', '🔒 ثبت‌نام این رویداد بسته شده است.']
    if event['description']:
        lines += ['', esc(event['description'])]
    return '\n'.join(lines)


# --- profile form
ASK_NAME = 'برای ثبت‌نام، یک بار اطلاعاتتان را می‌گیریم و برای دفعه‌های بعد نگه می‌داریم.\n\nلطفاً نام و نام خانوادگی‌تان را بنویسید:'
ASK_NAME_EDIT = 'نام و نام خانوادگی‌تان را بنویسید:'
ASK_PHONE = 'شماره موبایلتان را بفرستید. می‌توانید دکمهٔ زیر را بزنید یا شماره را تایپ کنید:'
ASK_NICKNAME = 'در جدول امتیازات با چه نامی نمایش داده شوید؟ (نام مستعار)'
BAD_NAME = 'لطفاً نام و نام خانوادگی را در یک خط و حداکثر ۶۰ حرف بنویسید.'
BAD_NICKNAME = 'نام مستعار باید یک خط و حداکثر ۳۰ حرف باشد.'
BAD_PHONE = 'این شماره درست به نظر نمی‌رسد. شماره را مثل ۰۹۱۲۳۴۵۶۷۸۹ بنویسید یا دکمهٔ ارسال شماره را بزنید.'
FOREIGN_CONTACT = 'لطفاً شمارهٔ خودتان را بفرستید، نه مخاطب دیگری را.'
NICK_TAKEN = 'این نام مستعار را شخص دیگری انتخاب کرده است؛ لطفاً نام دیگری بنویسید.'
PROFILE_SAVED = 'اطلاعاتتان ذخیره شد ✅'
FORM_CANCELLED = 'باشد، لغو شد.'

# --- enrollment
ASK_SEATS = 'چند نفر هستید؟ (با احتساب خودتان)'
BTN_CONFIRM = '✅ تأیید و ادامه'
BTN_EDIT_INFO = '✏️ ویرایش اطلاعاتم'
BTN_ABORT = 'انصراف'
ALREADY_ENROLLED = 'شما قبلاً در این رویداد ثبت‌نام کرده‌اید. وضعیتش را در «ثبت‌نام‌های من» ببینید.'
REG_CLOSED = 'ثبت‌نام این رویداد بسته شده است.'
FULL = 'متأسفانه ظرفیت این رویداد تکمیل شده است.'
ABORTED = 'ثبت‌نام انجام نشد. هر وقت خواستید می‌توانید دوباره اقدام کنید.'
STALE = 'این دکمه دیگر معتبر نیست.'


def seats_left(n):
    return f'متأسفانه فقط {fa_digits(n)} جای خالی باقی مانده است.'


def seats_label(n):
    return f'{fa_digits(n)} نفر'


def summary(event, user, seats):
    lines = ['لطفاً اطلاعات ثبت‌نام را بررسی کنید:', '',
             f'🎲 <b>{esc(event["title"])}</b>', f'📅 {datetime_fa(event["starts_at"])}']
    if event['location']:
        lines.append(f'📍 {esc(event["location"])}')
    lines.append(f'👥 تعداد: {seats_label(seats)}')
    lines.append(f'💳 مبلغ: {fee_label(event["fee"] * seats)}')
    lines += ['', f'👤 {esc(user["full_name"])}', f'📱 {fa_digits(user["phone"])}',
              f'🏷 نام مستعار: {esc(user["nickname"])}']
    return '\n'.join(lines)


def free_confirmed(event):
    return (f'ثبت‌نام شما در «{esc(event["title"])}» قطعی شد 🎉\n\n'
            f'📅 {datetime_fa(event["starts_at"])}\n📍 {esc(event["location"])}\n\nمنتظرتان هستیم!')


def payment_instructions(event, amount, card_number, holder, note):
    text = (f'برای قطعی شدن ثبت‌نام، لطفاً مبلغ <b>{money(amount)}</b> را به این کارت واریز کنید:\n\n'
            f'<code>{esc(card(card_number))}</code>\n')
    if holder:
        text += f'به نام {esc(holder)}\n'
    if note:
        text += f'\n{esc(note)}\n'
    text += ('\nبعد از واریز، <b>عکس رسید</b> (اسکرین‌شات) یا <b>متن پیامک بانک</b> را همین‌جا بفرستید.\n\n'
             'ℹ️ جای شما بعد از تأیید رسید قطعی می‌شود؛ پس بهتر است رسید را زودتر بفرستید.')
    return text


NO_PAYMENT_INFO = 'اطلاعات پرداخت این رویداد هنوز آماده نیست. ثبت‌نامتان ذخیره شد؛ به‌محض آماده شدن، از «ثبت‌نام‌های من» می‌توانید پرداخت کنید.'
RECEIPT_RECEIVED = 'رسیدتان دریافت شد ✅\nبعد از بررسی، نتیجه را همین‌جا به شما خبر می‌دهیم.'
RECEIPT_BAD = 'لطفاً عکس رسید یا متن رسید را بفرستید. اگر منصرف شده‌اید، «انصراف» را بزنید.'
RECEIPT_TOO_BIG = 'حجم فایل زیاد است. لطفاً اسکرین‌شات یا فایلی کمتر از ۱۰ مگابایت بفرستید.'
RECEIPT_TOO_LONG = 'متن رسید خیلی طولانی است. فقط متن پیامک یا رسید بانک را بفرستید.'
RECEIPT_NOT_EXPECTED = 'این ثبت‌نام الان منتظر رسید نیست.'
ASK_RECEIPT_AGAIN = 'عکس رسید یا متن پیامک بانک را بفرستید:'


def approved(event):
    return (f'پرداخت شما تأیید شد و ثبت‌نامتان در «{esc(event["title"])}» قطعی است 🎉\n\n'
            f'📅 {datetime_fa(event["starts_at"])}\n📍 {esc(event["location"])}\n\nمنتظرتان هستیم!')


def declined(event, reason):
    text = f'متأسفانه رسید شما برای «{esc(event["title"])}» تأیید نشد.'
    if reason:
        text += f'\n\nتوضیح ادمین: {esc(reason)}'
    return text + '\n\nاگر رسید درست را دارید، از دکمهٔ زیر دوباره بفرستید.'


BTN_RESEND = '📤 ارسال دوبارهٔ رسید'

# --- my enrollments
NO_ENROLLMENTS = 'هنوز در رویدادی ثبت‌نام نکرده‌اید.'
MINE_HEADER = 'ثبت‌نام‌های فعال شما 👇'
BTN_PAY = '💳 پرداخت و ارسال رسید'
BTN_CANCEL_ENROLL = '✖️ لغو ثبت‌نام'
BTN_YES_CANCEL = 'بله، لغو شود'
BTN_NO_KEEP = 'نه، منصرف شدم'
KEPT = 'ثبت‌نامتان سر جایش است 👍'


def enrollment_line(e):
    text = (f'<b>{esc(e["title"])}</b>\n📅 {datetime_fa(e["starts_at"])}\n'
            f'👥 {seats_label(e["seats"])}')
    if e['amount']:
        text += f' · {money(e["amount"])}'
    return text + f'\nوضعیت: {STATUS[e["status"]]}'


def cancel_question(e):
    text = f'مطمئنید می‌خواهید ثبت‌نامتان در «{esc(e["title"])}» را لغو کنید؟'
    if e['status'] in ('confirmed', 'pending'):
        text += '\nاگر پرداخت کرده‌اید، ادمین‌ها برای بازگرداندن وجه با شما هماهنگ می‌کنند.'
    return text


def cancelled_by_user(refund):
    text = 'ثبت‌نام شما لغو شد.'
    if refund:
        text += ' برای بازگرداندن وجه، ادمین‌ها به‌زودی با شما هماهنگ می‌کنند.'
    return text


def cancelled_by_admin(event, refund):
    text = f'ثبت‌نام شما در «{esc(event["title"])}» توسط ادمین لغو شد.'
    if refund:
        text += '\nمبلغ پرداختی‌تان بازگردانده می‌شود.'
    return text


# --- attendance check
def attendance_question(event):
    return (f'یادآوری 🎲\n<b>{esc(event["title"])}</b> نزدیک است:\n\n'
            f'📅 {datetime_fa(event["starts_at"])}\n📍 {esc(event["location"])}\n\n'
            'لطفاً خبر بدهید که می‌آیید یا نه، تا اگر نمی‌توانید، جایتان به دیگران برسد.')


BTN_COMING = '✅ می‌آیم'
BTN_NOT_COMING = '❌ نمی‌توانم بیایم'
COMING = 'عالی! منتظرتان هستیم 🙌'
NOT_COMING_CONFIRM = 'یعنی ثبت‌نامتان لغو شود؟'

# --- event lifecycle notices
def event_cancelled(event, refund):
    text = f'متأسفانه رویداد «{esc(event["title"])}» لغو شد.'
    if refund:
        text += '\nمبلغ پرداختی‌تان بازگردانده می‌شود و ادمین‌ها برای هماهنگی با شما در تماس خواهند بود.'
    return text


def event_changed(event, changes):
    lines = [f'ℹ️ تغییر در رویداد «{esc(event["title"])}»:', '']
    if 'starts_at' in changes:
        lines.append(f'📅 زمان جدید: {datetime_fa(event["starts_at"])}')
    if 'location' in changes:
        lines.append(f'📍 مکان جدید: {esc(event["location"])}')
    return '\n'.join(lines)


def new_event_announcement(event):
    return f'🎲 رویداد جدید: <b>{esc(event["title"])}</b>\n📅 {datetime_fa(event["starts_at"])}\n\nبرای دیدن جزئیات و ثبت‌نام، دکمهٔ زیر را بزنید.'


BTN_VIEW_EVENT = '👀 جزئیات و ثبت‌نام'

# --- leaderboard & profile
NO_GAMES = 'هنوز امتیازی ثبت نشده است.'
PICK_GAME = 'جدول امتیازات کدام بازی را می‌خواهید ببینید؟'
MEDALS = ['🥇', '🥈', '🥉']


def score(value):
    return fa_digits(f'{value:g}'.replace('.', '٫'))


def leaderboard(game, rows, me):
    lines = [f'🏆 <b>جدول امتیازات {esc(game["name"])}</b>', 'رتبه‌بندی بر اساس بهترین امتیاز هر بازیکن', '']
    for r in rows:
        badge = MEDALS[r['rank'] - 1] if r['rank'] <= 3 else fa_digits(r['rank']) + '.'
        bold = r['user_id'] == (me and me['user_id'])
        name = esc(r['nickname'] or 'بی‌نام')
        line = f'{badge} {name} — {score(r["best"])}'
        lines.append(f'<b>{line}</b>' if bold else line)
    if me and not any(r['user_id'] == me['user_id'] for r in rows):
        lines += ['…', f'<b>رتبهٔ شما: {fa_digits(me["rank"])} — {score(me["best"])}</b>']
    return '\n'.join(lines)


def profile(user, stats, history):
    lines = [f'👤 <b>{esc(user["nickname"] or user["tg_name"] or "")}</b>']
    if user['full_name']:
        lines.append(f'{esc(user["full_name"])} · {fa_digits(user["phone"] or "")}')
    lines += ['', f'🎟 رویدادهای شرکت‌کرده: {fa_digits(stats["events"])}']
    if stats['games']:
        lines += ['', '🎯 <b>بازی‌ها</b>']
        for g in stats['games']:
            rank = f' · رتبهٔ {fa_digits(g["rank"])}' if g['rank'] else ''
            lines.append(f'• {esc(g["name"])}: بهترین امتیاز {score(g["best"])} '
                         f'({fa_digits(g["played"])} بار){rank}')
    if history:
        lines += ['', '📜 <b>آخرین بازی‌ها</b>']
        for h in history:
            lines.append(f'• {date_fa(h["starts_at"])} — {esc(h["game"])}: {score(h["score"])}')
    return '\n'.join(lines)


# --- admin pings (Telegram)
def admin_new_receipt(row, url):
    text = (f'🧾 رسید جدید برای «{esc(row["title"])}»\n'
            f'{esc(row["nickname"] or "")} · {seats_label(row["seats"])} · {money(row["amount"])}')
    return text + (f'\n\nبررسی در پنل: {url}' if url else '')


def admin_user_cancelled(row, url):
    text = (f'↩️ {esc(row["nickname"] or "")} ثبت‌نامش در «{esc(row["title"])}» را لغو کرد '
            f'({seats_label(row["seats"])}). بازگشت وجه لازم است: {money(row["amount"])}')
    return text + (f'\n{url}' if url else '')
