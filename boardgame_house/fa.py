"""Persian formatting: digits, money, Jalali dates in Asia/Tehran."""
import re
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

import jdatetime

TEHRAN = ZoneInfo('Asia/Tehran')
_TO_FA = str.maketrans('0123456789', '۰۱۲۳۴۵۶۷۸۹')
_TO_EN = str.maketrans('۰۱۲۳۴۵۶۷۸۹٠١٢٣٤٥٦٧٨٩', '01234567890123456789')

MONTHS = ['فروردین', 'اردیبهشت', 'خرداد', 'تیر', 'مرداد', 'شهریور',
          'مهر', 'آبان', 'آذر', 'دی', 'بهمن', 'اسفند']
# jdatetime weekday(): 0 = Saturday
WEEKDAYS = ['شنبه', 'یکشنبه', 'دوشنبه', 'سه‌شنبه', 'چهارشنبه', 'پنجشنبه', 'جمعه']


def fa_digits(value):
    return str(value).translate(_TO_FA)


def en_digits(value):
    return str(value).translate(_TO_EN)


def money(amount):
    """400000 -> «۴۰۰٬۰۰۰ تومان»"""
    return fa_digits(f'{int(amount):,}'.replace(',', '٬')) + ' تومان'


def fee_label(amount):
    return 'رایگان' if not amount else money(amount)


def card(number):
    """Group a card number in fours, keeping Latin digits so it copies cleanly into banking apps."""
    digits = re.sub(r'\D', '', en_digits(number or ''))
    return '-'.join(digits[i:i + 4] for i in range(0, len(digits), 4)) if len(digits) == 16 else (number or '')


def now_utc():
    return datetime.now(timezone.utc)


def to_iso(dt):
    return dt.astimezone(timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')


def from_iso(value):
    if not value:
        return None
    return datetime.strptime(value, '%Y-%m-%dT%H:%M:%SZ').replace(tzinfo=timezone.utc)


def _local(value):
    dt = from_iso(value) if isinstance(value, str) else value
    return jdatetime.datetime.fromgregorian(datetime=dt.astimezone(TEHRAN))


def date_fa(value):
    """«پنجشنبه ۱۵ آذر ۱۴۰۵»"""
    j = _local(value)
    return f'{WEEKDAYS[j.weekday()]} {fa_digits(j.day)} {MONTHS[j.month - 1]} {fa_digits(j.year)}'


def time_fa(value):
    j = _local(value)
    return fa_digits(f'{j.hour:02d}:{j.minute:02d}')


def datetime_fa(value):
    return f'{date_fa(value)}، ساعت {time_fa(value)}'


def short_fa(value):
    """«۱۴۰۵/۰۹/۱۵ ۱۸:۳۰» for tables."""
    j = _local(value)
    return fa_digits(f'{j.year}/{j.month:02d}/{j.day:02d} {j.hour:02d}:{j.minute:02d}')


def form_date(value):
    j = _local(value)
    return f'{j.year}/{j.month:02d}/{j.day:02d}'


def form_time(value):
    j = _local(value)
    return f'{j.hour:02d}:{j.minute:02d}'


def parse_jalali(date_text, time_text):
    """Parse «۱۴۰۵/۹/۱۵» and «18:30» (Tehran time) into UTC ISO. Raises ValueError in Persian."""
    d = re.fullmatch(r'\s*(\d{4})[/\-.](\d{1,2})[/\-.](\d{1,2})\s*', en_digits(date_text or ''))
    t = re.fullmatch(r'\s*(\d{1,2}):(\d{2})\s*', en_digits(time_text or ''))
    if not d:
        raise ValueError('تاریخ را به شکل ۱۴۰۵/۰۹/۱۵ وارد کنید.')
    if not t:
        raise ValueError('ساعت را به شکل ۱۸:۳۰ وارد کنید.')
    try:
        j = jdatetime.datetime(int(d[1]), int(d[2]), int(d[3]), int(t[1]), int(t[2]))
    except ValueError:
        raise ValueError('این تاریخ یا ساعت معتبر نیست.') from None
    return to_iso(j.togregorian().replace(tzinfo=TEHRAN))
