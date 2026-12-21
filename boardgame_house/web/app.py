import csv
import io
import secrets
import time
from collections import defaultdict
from html import escape
from pathlib import Path
from urllib.parse import urlencode

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from starlette.middleware.sessions import SessionMiddleware

from .. import fa
from .. import services as S
from .. import texts as T

HERE = Path(__file__).parent
MAX_IMAGE = 5 * 1024 * 1024
EVENT_STATUS = {'draft': 'پیش‌نویس', 'published': 'ثبت‌نام باز', 'closed': 'ثبت‌نام بسته', 'cancelled': 'لغو شده'}
ENROLL_STATUS = {'awaiting_payment': 'در انتظار پرداخت', 'pending': 'رسید در انتظار بررسی',
                 'confirmed': 'قطعی', 'declined': 'رسید رد شده', 'cancelled': 'لغو شده'}
RECEIPT_STATUS = {'pending': 'در انتظار', 'approved': 'تأیید شد', 'declined': 'رد شد', 'withdrawn': 'لغو شد'}


class Redirect(Exception):
    def __init__(self, url):
        self.url = url


def image_ext(data):
    if data.startswith(b'\xff\xd8\xff'):
        return '.jpg'
    if data.startswith(b'\x89PNG\r\n\x1a\n'):
        return '.png'
    return None


def to_int(value, field, minimum=0, allow_blank=False):
    value = fa.en_digits((value or '').replace(',', '').replace('٬', '')).strip()
    if not value and allow_blank:
        return None
    if not value.isdigit() or int(value) < minimum:
        raise S.DomainError(f'«{field}» باید عددی صحیح و دست‌کم {fa.fa_digits(minimum)} باشد.')
    return int(value)


def parse_score(value):
    value = fa.en_digits(value or '').replace('٫', '.').strip()
    if not value:
        return None
    try:
        return float(value)
    except ValueError:
        raise S.DomainError(f'امتیاز «{value}» عدد نیست.') from None


def csv_safe(value):
    value = '' if value is None else str(value)
    return "'" + value if value[:1] in ('=', '+', '-', '@', '\t', '\r') else value


def create_app(config, db):
    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)
    secret = config.secret_key or secrets.token_hex(32)
    app.add_middleware(SessionMiddleware, secret_key=secret, session_cookie='bgh_admin',
                       max_age=14 * 24 * 3600, same_site='strict', https_only=config.secure_cookies)
    app.mount('/static', StaticFiles(directory=HERE / 'static'), name='static')
    tpl = Jinja2Templates(directory=HERE / 'templates')
    env = tpl.env
    env.filters.update(fa=fa.fa_digits, money=fa.money, fee=fa.fee_label, dt=fa.short_fa, date=fa.date_fa,
                       datetime=fa.datetime_fa, card=fa.card, score=T.score)
    env.globals.update(EVENT_STATUS=EVENT_STATUS, ENROLL_STATUS=ENROLL_STATUS, RECEIPT_STATUS=RECEIPT_STATUS)
    failures = defaultdict(list)

    @app.middleware('http')
    async def close_uploads(request, call_next):
        try:
            return await call_next(request)
        finally:
            form = getattr(request.state, 'form', None)
            if form is not None:
                await form.close()

    @app.exception_handler(Redirect)
    async def _redirect(request, exc):
        return RedirectResponse(exc.url, status_code=303)

    # ------------------------------------------------------------ helpers
    def current_admin(request):
        aid = request.session.get('admin_id')
        admin = db.one('SELECT * FROM admins WHERE id=? AND active=1', (aid,)) if aid else None
        if not admin:
            request.session.clear()
            raise Redirect('/login')
        return admin

    def csrf_token(request):
        if 'csrf' not in request.session:
            request.session['csrf'] = secrets.token_urlsafe(32)
        return request.session['csrf']

    async def form_of(request):
        form = await request.form()
        # Starlette keeps multipart uploads in temp files; close them when the response is done.
        request.state.form = form
        if not secrets.compare_digest(form.get('csrf', ''), request.session.get('csrf', '-')):
            raise HTTPException(400, 'نشست شما منقضی شده است؛ صفحه را دوباره بارگذاری کنید.')
        return form

    def flash(request, message, kind='ok'):
        request.session.setdefault('flash', []).append([kind, message])

    def render(request, name, admin, **ctx):
        counts = {'receipts': db.value("SELECT COUNT(*) FROM receipts WHERE status='pending'"),
                  'refunds': db.value("SELECT COUNT(*) FROM enrollments WHERE refund='needed'")}
        return tpl.TemplateResponse(request, name, {
            'admin': admin, 'csrf': csrf_token(request), 'flashes': request.session.pop('flash', []),
            'counts': counts, 'path': request.url.path, **ctx})

    def back(url):
        return RedirectResponse(url, status_code=303)

    def event_or_404(eid):
        event = S.get_event(db, eid)
        if not event:
            raise HTTPException(404)
        return event

    async def save_image(upload, folder):
        if not upload or not getattr(upload, 'filename', ''):
            return None
        data = await upload.read(MAX_IMAGE + 1)
        if len(data) > MAX_IMAGE:
            raise S.DomainError('حجم تصویر باید کمتر از ۵ مگابایت باشد.')
        ext = image_ext(data)
        if not ext:
            raise S.DomainError('فقط تصویر JPG یا PNG پذیرفته می‌شود.')
        rel = f'{folder}/{int(time.time())}-{secrets.token_hex(4)}{ext}'
        dest = config.uploads / rel
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(data)
        return rel

    # ------------------------------------------------------------ auth
    @app.get('/login')
    async def login_page(request: Request):
        return tpl.TemplateResponse(request, 'login.html', {'csrf': csrf_token(request), 'error': None,
                                                            'no_admins': not db.value('SELECT COUNT(*) FROM admins')})

    @app.post('/login')
    async def login(request: Request):
        form = await form_of(request)
        ip = request.client.host if request.client else '-'
        now = time.time()
        failures[ip] = [t for t in failures[ip] if now - t < 900]
        error = None
        if len(failures[ip]) >= 10:
            error = 'تلاش‌های ناموفق زیاد بود. پانزده دقیقه دیگر دوباره امتحان کنید.'
        else:
            admin = S.authenticate(db, form.get('username', '').strip(), form.get('password', ''))
            if admin:
                failures.pop(ip, None)
                request.session.clear()
                request.session['admin_id'] = admin['id']
                return back('/')
            failures[ip].append(now)
            error = 'نام کاربری یا رمز عبور درست نیست.'
        return tpl.TemplateResponse(request, 'login.html', {'csrf': csrf_token(request), 'error': error,
                                                            'no_admins': False}, status_code=401)

    @app.post('/logout')
    async def logout(request: Request):
        await form_of(request)
        request.session.clear()
        return back('/login')

    # ------------------------------------------------------------ dashboard
    @app.get('/')
    async def dashboard(request: Request):
        admin = current_admin(request)
        events = [dict(e, confirmed=S.confirmed_seats(db, e['id']),
                       pending=db.value("SELECT COUNT(*) FROM enrollments WHERE event_id=? AND status='pending'", (e['id'],)))
                  for e in S.upcoming_events(db)]
        stats = {
            'users': db.value('SELECT COUNT(*) FROM users'),
            'drafts': db.value("SELECT COUNT(*) FROM events WHERE status='draft'"),
            'failed': db.value("SELECT COUNT(*) FROM outbox WHERE status='failed' AND created_at > datetime('now','-7 days')"),
            'queued': db.value("SELECT COUNT(*) FROM outbox WHERE status='queued'"),
        }
        return render(request, 'dashboard.html', admin, events=events, stats=stats)

    # ------------------------------------------------------------ events
    @app.get('/events')
    async def events_page(request: Request, tab: str = 'upcoming'):
        admin = current_admin(request)
        now = fa.to_iso(fa.now_utc())
        where = {'upcoming': ("status IN ('published','closed','draft') AND starts_at > ?", 'starts_at'),
                 'past': ("status<>'cancelled' AND starts_at <= ?", 'starts_at DESC'),
                 'cancelled': ("status='cancelled' AND ? IS NOT NULL", 'starts_at DESC')}
        cond, order = where.get(tab, where['upcoming'])
        rows = [dict(e, confirmed=S.confirmed_seats(db, e['id']))
                for e in db.rows(f'SELECT * FROM events WHERE {cond} ORDER BY {order}', (now,))]
        return render(request, 'events.html', admin, events=rows, tab=tab)

    def event_form_data(form, existing=None):
        title = S.clean_line(form.get('title'), 120)
        if not title:
            raise S.DomainError('عنوان رویداد را وارد کنید (حداکثر ۱۲۰ نویسه).')
        starts_at = fa.parse_jalali(form.get('date'), form.get('time'))
        if not existing and fa.from_iso(starts_at) <= fa.now_utc():
            raise S.DomainError('زمان رویداد باید در آینده باشد.')
        description = (form.get('description') or '').strip()
        if len(description) > 3000:
            raise S.DomainError('توضیحات حداکثر ۳۰۰۰ نویسه می‌تواند باشد.')
        status = form.get('status', 'draft')
        if status not in ('draft', 'published', 'closed'):
            status = 'draft'
        if existing and existing['status'] == 'cancelled':
            status = 'cancelled'
        return {
            'title': title, 'description': description, 'starts_at': starts_at,
            'location': (form.get('location') or '').strip()[:300],
            'fee': to_int(form.get('fee') or '0', 'ورودی'),
            'capacity': to_int(form.get('capacity'), 'ظرفیت', 1, allow_blank=True),
            'max_seats': to_int(form.get('max_seats') or '1', 'حداکثر نفرات هر ثبت‌نام', 1),
            'card_number': fa.en_digits((form.get('card_number') or '').strip())[:40],
            'card_holder': (form.get('card_holder') or '').strip()[:100],
            'payment_note': (form.get('payment_note') or '').strip()[:500],
            'status': status,
        }

    def games_all():
        return db.rows('SELECT * FROM games ORDER BY name')

    @app.get('/events/new')
    async def event_new(request: Request):
        admin = current_admin(request)
        return render(request, 'event_form.html', admin, event=None, form={}, games=games_all(), selected=set())

    @app.post('/events/new')
    async def event_create(request: Request):
        admin = current_admin(request)
        form = await form_of(request)
        game_ids = [int(g) for g in form.getlist('games')]
        try:
            data = event_form_data(form)
            poster = await save_image(form.get('poster'), 'posters')
            eid, _ = S.save_event(db, admin['id'], data, game_ids)
            if poster:
                S.set_poster(db, eid, poster)
        except (S.DomainError, ValueError) as e:
            flash(request, str(e), 'error')
            return render(request, 'event_form.html', admin, event=None, form=form, games=games_all(),
                          selected=set(game_ids))
        flash(request, 'رویداد ساخته شد.')
        if data['status'] == 'published' and form.get('announce'):
            _, n = S.announce_event(db, admin['id'], eid)
            flash(request, f'اطلاع‌رسانی برای {fa.fa_digits(n)} کاربر در صف ارسال قرار گرفت.')
        return back(f'/events/{eid}')

    @app.get('/events/{eid}/edit')
    async def event_edit(request: Request, eid: int):
        admin = current_admin(request)
        event = event_or_404(eid)
        form = dict(event, date=fa.form_date(event['starts_at']), time=fa.form_time(event['starts_at']))
        selected = {r[0] for r in db.rows('SELECT game_id FROM event_games WHERE event_id=?', (eid,))}
        return render(request, 'event_form.html', admin, event=event, form=form, games=games_all(), selected=selected)

    @app.post('/events/{eid}/edit')
    async def event_update(request: Request, eid: int):
        admin = current_admin(request)
        event = event_or_404(eid)
        form = await form_of(request)
        game_ids = [int(g) for g in form.getlist('games')]
        try:
            data = event_form_data(form, event)
            poster = await save_image(form.get('poster'), 'posters')
            _, changes = S.save_event(db, admin['id'], data, game_ids, eid)
        except (S.DomainError, ValueError) as e:
            flash(request, str(e), 'error')
            return render(request, 'event_form.html', admin, event=event, form=form, games=games_all(),
                          selected=set(game_ids))
        if poster or form.get('remove_poster'):
            old = event['poster']
            S.set_poster(db, eid, poster)
            if old:
                (config.uploads / old).unlink(missing_ok=True)
        flash(request, 'تغییرات ذخیره شد.')
        important = changes & {'starts_at', 'location'}
        if important and form.get('notify_change'):
            n = S.notify_event_change(db, admin['id'], eid, important)
            if n:
                flash(request, f'تغییر زمان/مکان به {fa.fa_digits(n)} نفر ثبت‌نام‌شده اطلاع داده می‌شود.')
        if event['status'] == 'draft' and data['status'] == 'published' and form.get('announce'):
            _, n = S.announce_event(db, admin['id'], eid)
            flash(request, f'اطلاع‌رسانی برای {fa.fa_digits(n)} کاربر در صف ارسال قرار گرفت.')
        return back(f'/events/{eid}')

    @app.get('/events/{eid}')
    async def event_detail(request: Request, eid: int, show: str = 'active'):
        admin = current_admin(request)
        event = event_or_404(eid)
        statuses = S.ACTIVE if show == 'active' else S.ACTIVE + ('cancelled',)
        enrollments = db.rows(f'''SELECT n.*, u.full_name, u.phone, u.nickname, u.username,
                    (SELECT id FROM receipts r WHERE r.enrollment_id=n.id AND r.status='pending') pending_receipt
                    FROM enrollments n JOIN users u ON u.id=n.user_id
                    WHERE n.event_id=? AND n.status IN {statuses}
                    ORDER BY CASE n.status WHEN 'pending' THEN 0 WHEN 'confirmed' THEN 1 ELSE 2 END, n.created_at''', (eid,))
        confirmed = [e for e in enrollments if e['status'] == 'confirmed']
        games = db.rows('SELECT g.* FROM games g JOIN event_games eg ON eg.game_id=g.id WHERE eg.event_id=? ORDER BY g.name', (eid,))
        scores = defaultdict(dict)
        for s in db.rows('SELECT * FROM scores WHERE event_id=?', (eid,)):
            scores[s['game_id']][s['user_id']] = s['score']
        summary = {
            'confirmed': S.confirmed_seats(db, eid),
            'pending': sum(e['seats'] for e in enrollments if e['status'] == 'pending'),
            'awaiting': sum(e['seats'] for e in enrollments if e['status'] in ('awaiting_payment', 'declined')),
            'revenue': sum(e['amount'] for e in confirmed),
            'coming': sum(e['seats'] for e in confirmed if e['attendance'] == 'yes'),
            'not_coming': sum(1 for e in enrollments if e['attendance'] == 'no'),
        }
        return render(request, 'event_detail.html', admin, event=event, enrollments=enrollments, confirmed=confirmed,
                      games=games, scores=scores, summary=summary, show=show,
                      payment=S.payment_info(db, event), past=fa.from_iso(event['starts_at']) <= fa.now_utc())

    @app.post('/events/{eid}/status')
    async def event_status(request: Request, eid: int):
        admin = current_admin(request)
        event = event_or_404(eid)
        form = await form_of(request)
        status = form.get('status')
        if status in ('draft', 'published', 'closed') and event['status'] != 'cancelled':
            db.run("UPDATE events SET status=?, updated_at=strftime('%Y-%m-%dT%H:%M:%SZ','now') WHERE id=?", (status, eid))
            S.audit(db, admin['id'], f'event #{eid} status -> {status}')
            flash(request, f'وضعیت رویداد: {EVENT_STATUS[status]}')
        return back(f'/events/{eid}')

    @app.post('/events/{eid}/announce')
    async def event_announce(request: Request, eid: int):
        admin = current_admin(request)
        event_or_404(eid)
        await form_of(request)
        try:
            _, n = S.announce_event(db, admin['id'], eid)
            flash(request, f'اطلاع‌رسانی برای {fa.fa_digits(n)} کاربر در صف ارسال قرار گرفت.')
        except S.DomainError as e:
            flash(request, str(e), 'error')
        return back(f'/events/{eid}')

    @app.post('/events/{eid}/cancel')
    async def event_cancel(request: Request, eid: int):
        admin = current_admin(request)
        event_or_404(eid)
        await form_of(request)
        S.cancel_event(db, admin['id'], eid)
        flash(request, 'رویداد لغو شد و به ثبت‌نام‌شده‌ها اطلاع داده می‌شود. بازگشت وجه‌ها در صفحهٔ «بازگشت وجه» آمده است.')
        return back(f'/events/{eid}')

    @app.post('/events/{eid}/delete')
    async def event_delete(request: Request, eid: int):
        admin = current_admin(request)
        event_or_404(eid)
        await form_of(request)
        try:
            poster = S.delete_event(db, admin['id'], eid)
        except S.DomainError as e:
            flash(request, str(e), 'error')
            return back(f'/events/{eid}')
        if poster:
            (config.uploads / poster).unlink(missing_ok=True)
        flash(request, 'رویداد حذف شد.')
        return back('/events')

    @app.post('/events/{eid}/scores/{gid}')
    async def event_scores(request: Request, eid: int, gid: int):
        admin = current_admin(request)
        event_or_404(eid)
        form = await form_of(request)
        try:
            values = {int(k[2:]): parse_score(v) for k, v in form.items() if k.startswith('u_')}
            S.set_scores(db, admin['id'], eid, gid, values)
            flash(request, 'امتیازها ذخیره شد.')
        except S.DomainError as e:
            flash(request, str(e), 'error')
        return back(f'/events/{eid}#game-{gid}')

    @app.get('/events/{eid}/export.csv')
    async def event_export(request: Request, eid: int):
        current_admin(request)
        event = event_or_404(eid)
        out = io.StringIO()
        out.write('﻿')  # BOM so Excel opens Persian text correctly
        w = csv.writer(out)
        w.writerow(['نام', 'شماره تماس', 'نام مستعار', 'تلگرام', 'نفرات', 'مبلغ', 'وضعیت', 'پاسخ پیش از رویداد',
                    'حضور ثبت‌شده', 'تاریخ ثبت‌نام'])
        for e in db.rows('''SELECT n.*, u.full_name, u.phone, u.nickname, u.username FROM enrollments n
                            JOIN users u ON u.id=n.user_id WHERE n.event_id=? ORDER BY n.created_at''', (eid,)):
            w.writerow([csv_safe(x) for x in [
                e['full_name'], e['phone'], e['nickname'], '@' + e['username'] if e['username'] else '',
                e['seats'], e['amount'], ENROLL_STATUS[e['status']],
                {'yes': 'می‌آید', 'no': 'نمی‌آید'}.get(e['attendance'], ''),
                {1: 'حاضر', 0: 'غایب'}.get(e['attended'], ''), fa.short_fa(e['created_at'])]])
        return Response(out.getvalue(), media_type='text/csv; charset=utf-8',
                        headers={'Content-Disposition': f'attachment; filename="event-{event["id"]}.csv"'})

    @app.post('/enrollments/{enr_id}/cancel')
    async def enrollment_cancel(request: Request, enr_id: int):
        admin = current_admin(request)
        await form_of(request)
        e = S.get_enrollment(db, enr_id) or event_or_404(0)
        try:
            S.cancel_by_admin(db, admin['id'], enr_id)
            flash(request, 'ثبت‌نام لغو شد و به کاربر اطلاع داده می‌شود.')
        except S.DomainError as err:
            flash(request, str(err), 'error')
        return back(f'/events/{e["event_id"]}')

    @app.post('/enrollments/{enr_id}/attendance')
    async def enrollment_attendance(request: Request, enr_id: int):
        admin = current_admin(request)
        form = await form_of(request)
        e = S.get_enrollment(db, enr_id)
        if not e:
            raise HTTPException(404)
        choices = {'unknown': None, 'yes': 1, 'no': 0}
        if form.get('attended') not in choices:
            raise HTTPException(400, 'وضعیت حضور نامعتبر است.')
        try:
            S.record_attendance(db, admin['id'], enr_id, choices[form['attended']])
            flash(request, 'حضور ذخیره شد.')
        except S.DomainError as err:
            flash(request, str(err), 'error')
        return back(f'/events/{e["event_id"]}')

    @app.post('/enrollments/{enr_id}/refunded')
    async def enrollment_refunded(request: Request, enr_id: int):
        admin = current_admin(request)
        form = await form_of(request)
        S.mark_refunded(db, admin['id'], enr_id)
        flash(request, 'بازگشت وجه ثبت شد.')
        return back(form.get('next') or '/refunds')

    # ------------------------------------------------------------ receipts
    @app.get('/receipts')
    async def receipts_page(request: Request):
        admin = current_admin(request)
        rows = []
        for r in S.pending_receipts(db):
            event = S.get_event(db, r['event_id'])
            left = S.remaining(db, event)
            previous = db.rows("""SELECT * FROM receipts WHERE enrollment_id=? AND status='declined' ORDER BY id""",
                               (r['enrollment_id'],))
            rows.append(dict(r, left=left, over=left is not None and left < r['seats'], previous=previous))
        return render(request, 'receipts.html', admin, receipts=rows)

    @app.get('/receipts/history')
    async def receipts_history(request: Request, page: int = 1):
        admin = current_admin(request)
        rows = db.rows('''SELECT r.*, n.seats, n.amount, e.title, u.nickname, u.full_name, a.display_name reviewer
                          FROM receipts r JOIN enrollments n ON n.id=r.enrollment_id JOIN events e ON e.id=n.event_id
                          JOIN users u ON u.id=n.user_id LEFT JOIN admins a ON a.id=r.reviewed_by
                          WHERE r.status<>'pending' ORDER BY COALESCE(r.reviewed_at, r.created_at) DESC
                          LIMIT 50 OFFSET ?''', ((max(page, 1) - 1) * 50,))
        return render(request, 'receipts_history.html', admin, receipts=rows, page=page)

    @app.post('/receipts/{rid}/approve')
    async def receipt_approve(request: Request, rid: int):
        admin = current_admin(request)
        form = await form_of(request)
        try:
            S.approve_receipt(db, admin['id'], rid, force=bool(form.get('force')))
            flash(request, 'رسید تأیید شد و ثبت‌نام قطعی شد.')
        except S.DomainError as e:
            flash(request, str(e), 'error')
        return back('/receipts')

    @app.post('/receipts/{rid}/decline')
    async def receipt_decline(request: Request, rid: int):
        admin = current_admin(request)
        form = await form_of(request)
        reason = (form.get('reason') or '').strip()[:300]
        try:
            S.decline_receipt(db, admin['id'], rid, reason)
            flash(request, 'رسید رد شد و به کاربر اطلاع داده می‌شود.')
        except S.DomainError as e:
            flash(request, str(e), 'error')
        return back('/receipts')

    @app.get('/files/{path:path}')
    async def files(request: Request, path: str):
        current_admin(request)
        root = config.uploads.resolve()
        target = (root / path).resolve()
        if not target.is_relative_to(root) or not target.is_file():
            raise HTTPException(404)
        return FileResponse(target, headers={'Cache-Control': 'private, max-age=86400',
                                             'X-Content-Type-Options': 'nosniff'})

    # ------------------------------------------------------------ refunds
    @app.get('/refunds')
    async def refunds_page(request: Request):
        admin = current_admin(request)
        return render(request, 'refunds.html', admin, refunds=S.refunds_needed(db))

    # ------------------------------------------------------------ games
    @app.get('/games')
    async def games_page(request: Request):
        admin = current_admin(request)
        rows = db.rows('''SELECT g.*, (SELECT COUNT(DISTINCT user_id) FROM scores WHERE game_id=g.id) players,
                          (SELECT COUNT(DISTINCT event_id) FROM event_games WHERE game_id=g.id) events
                          FROM games g ORDER BY g.name''')
        return render(request, 'games.html', admin, games=rows)

    @app.get('/games/{gid}')
    async def game_detail(request: Request, gid: int):
        admin = current_admin(request)
        game = db.one('SELECT * FROM games WHERE id=?', (gid,)) or event_or_404(0)
        return render(request, 'game_detail.html', admin, game=game, board=S.leaderboard(db, gid, 100))

    @app.post('/games')
    async def game_save(request: Request):
        admin = current_admin(request)
        form = await form_of(request)
        name = S.clean_line(form.get('name'), 80)
        gid = form.get('id')
        if not name:
            flash(request, 'نام بازی را وارد کنید.', 'error')
        elif db.one('SELECT 1 FROM games WHERE name=? AND id<>?', (name, gid or 0)):
            flash(request, 'بازی‌ای با این نام وجود دارد.', 'error')
        elif gid:
            db.run('UPDATE games SET name=?, description=? WHERE id=?', (name, form.get('description', '').strip(), int(gid)))
            S.audit(db, admin['id'], f'rename game #{gid} -> {name}')
            flash(request, 'بازی ذخیره شد.')
        else:
            db.run('INSERT INTO games(name, description) VALUES (?,?)', (name, form.get('description', '').strip()))
            S.audit(db, admin['id'], f'create game {name}')
            flash(request, 'بازی اضافه شد.')
        return back('/games')

    @app.post('/games/{gid}/delete')
    async def game_delete(request: Request, gid: int):
        admin = current_admin(request)
        await form_of(request)
        if db.value('SELECT COUNT(*) FROM scores WHERE game_id=?', (gid,)):
            flash(request, 'برای این بازی امتیاز ثبت شده است و قابل حذف نیست.', 'error')
        else:
            db.run('DELETE FROM games WHERE id=?', (gid,))
            S.audit(db, admin['id'], f'delete game #{gid}')
            flash(request, 'بازی حذف شد.')
        return back('/games')

    # ------------------------------------------------------------ users
    def directory_filters(q, event_id, participated, paid):
        if event_id < 0 or event_id > 9223372036854775807:
            raise HTTPException(422, 'شناسهٔ رویداد نامعتبر است.')
        return {'q': q.strip(), 'event_id': event_id or None, 'participated': participated, 'paid': paid}

    @app.get('/users')
    async def users_page(request: Request, q: str = '', event_id: int = 0,
                         participated: bool = False, paid: bool = False, page: int = 1):
        admin = current_admin(request)
        filters = directory_filters(q, event_id, participated, paid)
        rows, total, page, pages = S.user_directory(db, **filters, page=page)
        events = db.rows("SELECT id, title, starts_at FROM events WHERE status<>'cancelled' ORDER BY starts_at DESC, id DESC")
        query = urlencode({'q': filters['q'], 'event_id': event_id,
                           'participated': int(participated), 'paid': int(paid)})
        return render(request, 'users.html', admin, users=rows, filters=filters, events=events,
                      total=total, page=page, pages=pages, query=query)

    @app.get('/users/export.csv')
    async def users_export(request: Request, q: str = '', event_id: int = 0,
                           participated: bool = False, paid: bool = False):
        current_admin(request)
        filters = directory_filters(q, event_id, participated, paid)
        rows, _, _, _ = S.user_directory(db, **filters)
        out = io.StringIO()
        out.write('\ufeff')  # UTF-8 BOM for Persian text in spreadsheet applications
        writer = csv.writer(out)
        writer.writerow(['شناسه تلگرام', 'نام', 'نام مستعار', 'شماره تماس', 'نام کاربری تلگرام',
                         'ثبت‌نام قطعی', 'حضور ثبت‌شده', 'رویداد پرداخت‌شده', 'تاریخ عضویت'])
        for u in rows:
            writer.writerow([csv_safe(value) for value in (
                u['id'], u['full_name'] or u['tg_name'], u['nickname'], u['phone'], u['username'],
                u['events'], u['participated'], u['paid'], fa.short_fa(u['created_at']))])
        return Response(out.getvalue(), media_type='text/csv',
                        headers={'Content-Disposition': 'attachment; filename="users.csv"'})

    @app.get('/users/{uid}')
    async def user_detail(request: Request, uid: int):
        admin = current_admin(request)
        user = S.get_user(db, uid) or event_or_404(0)
        enrollments = db.rows('''SELECT n.*, e.title, e.starts_at FROM enrollments n JOIN events e ON e.id=n.event_id
                                 WHERE n.user_id=? ORDER BY e.starts_at DESC''', (uid,))
        stats, history = S.profile_stats(db, uid)
        return render(request, 'user_detail.html', admin, user=user, enrollments=enrollments, stats=stats)

    # ------------------------------------------------------------ notify
    @app.get('/notify')
    async def notify_page(request: Request, audience: str = 'all'):
        admin = current_admin(request)
        events = db.rows("SELECT * FROM events WHERE status<>'draft' ORDER BY starts_at DESC LIMIT 30")
        history = db.rows('''SELECT b.*, a.display_name,
                             (SELECT COUNT(*) FROM outbox o WHERE o.broadcast_id=b.id) total,
                             (SELECT COUNT(*) FROM outbox o WHERE o.broadcast_id=b.id AND o.status='sent') sent,
                             (SELECT COUNT(*) FROM outbox o WHERE o.broadcast_id=b.id AND o.status='failed') failed
                             FROM broadcasts b LEFT JOIN admins a ON a.id=b.admin_id ORDER BY b.id DESC LIMIT 20''')
        titles = {f'event:{e["id"]}': e['title'] for e in db.rows('SELECT id, title FROM events')}
        return render(request, 'notify.html', admin, events=events, history=history, audience=audience, titles=titles,
                      users=db.value('SELECT COUNT(*) FROM users WHERE blocked=0'))

    @app.post('/notify')
    async def notify_send(request: Request):
        admin = current_admin(request)
        form = await form_of(request)
        text = (form.get('text') or '').strip()
        if not text or len(text) > 3500:
            flash(request, 'متن پیام را بنویسید (حداکثر ۳۵۰۰ نویسه).', 'error')
            return back('/notify')
        try:
            photo = await save_image(form.get('photo'), 'broadcasts')
            _, n = S.broadcast(db, admin['id'], form.get('audience', 'all'), escape(text, quote=False), photo)
            flash(request, f'پیام برای {fa.fa_digits(n)} نفر در صف ارسال قرار گرفت.')
        except S.DomainError as e:
            flash(request, str(e), 'error')
        return back('/notify')

    # ------------------------------------------------------------ settings & admins
    @app.get('/settings')
    async def settings_page(request: Request):
        admin = current_admin(request)
        admins = db.rows('SELECT id, username, display_name, active, created_at FROM admins ORDER BY id')
        return render(request, 'settings.html', admin, s=db.settings(), admins=admins)

    @app.post('/settings')
    async def settings_save(request: Request):
        admin = current_admin(request)
        form = await form_of(request)
        try:
            hours = to_int(form.get('attendance_hours') or '0', 'ساعت یادآوری')
        except S.DomainError as e:
            flash(request, str(e), 'error')
            return back('/settings')
        values = {'card_number': fa.en_digits(form.get('card_number', '').strip())[:40],
                  'card_holder': form.get('card_holder', '').strip()[:100],
                  'payment_note': form.get('payment_note', '').strip()[:500],
                  'support': form.get('support', '').strip()[:100],
                  'attendance_hours': str(hours)}
        for k, v in values.items():
            db.set_setting(k, v)
        S.audit(db, admin['id'], 'update settings')
        flash(request, 'تنظیمات ذخیره شد.')
        return back('/settings')

    @app.post('/admins')
    async def admin_create(request: Request):
        admin = current_admin(request)
        form = await form_of(request)
        try:
            S.create_admin(db, form.get('username', '').strip(), form.get('display_name', '').strip(), form.get('password', ''))
            S.audit(db, admin['id'], f'create admin {form.get("username")}')
            flash(request, 'ادمین جدید اضافه شد.')
        except S.DomainError as e:
            flash(request, str(e), 'error')
        return back('/settings#admins')

    @app.post('/admins/{aid}/toggle')
    async def admin_toggle(request: Request, aid: int):
        admin = current_admin(request)
        await form_of(request)
        if aid == admin['id']:
            flash(request, 'نمی‌توانید حساب خودتان را غیرفعال کنید.', 'error')
        else:
            db.run('UPDATE admins SET active=1-active WHERE id=?', (aid,))
            S.audit(db, admin['id'], f'toggle admin #{aid}')
        return back('/settings#admins')

    @app.post('/account/password')
    async def change_password(request: Request):
        admin = current_admin(request)
        form = await form_of(request)
        new = form.get('new', '')
        if not S.verify_password(form.get('current', ''), admin['password_hash']):
            flash(request, 'رمز فعلی درست نیست.', 'error')
        elif len(new) < 10:
            flash(request, 'رمز جدید باید دست‌کم ۱۰ نویسه باشد.', 'error')
        else:
            db.run('UPDATE admins SET password_hash=? WHERE id=?', (S.hash_password(new), admin['id']))
            flash(request, 'رمز عبور تغییر کرد.')
        return back('/settings#account')

    @app.get('/audit')
    async def audit_page(request: Request, page: int = 1):
        admin = current_admin(request)
        rows = db.rows('''SELECT a.*, ad.display_name FROM audit a LEFT JOIN admins ad ON ad.id=a.admin_id
                          ORDER BY a.id DESC LIMIT 100 OFFSET ?''', ((max(page, 1) - 1) * 100,))
        return render(request, 'audit.html', admin, rows=rows, page=page)

    return app
