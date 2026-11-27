"""python -m boardgame_house                     run bot + web admin
python -m boardgame_house create-admin        add a web admin (interactive)
python -m boardgame_house import-legacy FILE  import the prototype's SQLite data
"""
import argparse
import asyncio
import getpass
import logging
import secrets
import sys

from .config import Config
from .db import DB

log = logging.getLogger('boardgame_house')


async def serve(config, db):
    import uvicorn

    from .web.app import create_app

    if not config.secret_key:
        log.warning('SECRET_KEY is not set: admin sessions will be lost on every restart.')
    app = create_app(config, db)
    server = uvicorn.Server(uvicorn.Config(app, host=config.web_host, port=config.web_port,
                                           proxy_headers=True, forwarded_allow_ips='*', log_level='info'))
    tasks = []
    bot_app = None
    if config.bot_enabled:
        from aiogram import Dispatcher

        from .bot import BotApp
        if not config.bot_token:
            raise SystemExit('BOT_TOKEN is missing. Set it in .env (see README).')
        bot_app = BotApp(config, db)
        dp = Dispatcher()
        dp.include_router(bot_app.router)
        try:
            await bot_app.set_commands()
        except Exception:
            log.exception('Could not set bot commands (is Telegram reachable?)')
        tasks += [asyncio.create_task(dp.start_polling(bot_app.bot, handle_signals=False)),
                  asyncio.create_task(bot_app.outbox_loop()),
                  asyncio.create_task(bot_app.scheduler_loop())]
    else:
        log.warning('BOT_ENABLED=0: only the web admin is running; queued messages wait in the outbox.')
    log.info('Web admin on http://%s:%s', config.web_host, config.web_port)
    try:
        await server.serve()
    finally:
        for t in tasks:
            t.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        if bot_app:
            await bot_app.bot.session.close()
        db.close()


def create_admin(db):
    from . import services as S
    username = input('Username (English letters/digits): ').strip()
    display = input('Display name (e.g. سجاد): ').strip()
    password = getpass.getpass('Password (min 10 chars, empty = generate): ')
    generated = not password
    if generated:
        password = secrets.token_urlsafe(12)
    try:
        S.create_admin(db, username, display, password)
    except S.DomainError as e:
        raise SystemExit(str(e))
    print(f'Admin "{username}" created.' + (f' Password: {password}' if generated else ''))


def main():
    parser = argparse.ArgumentParser(prog='boardgame_house')
    sub = parser.add_subparsers(dest='cmd')
    sub.add_parser('run')
    sub.add_parser('create-admin')
    imp = sub.add_parser('import-legacy')
    imp.add_argument('path')
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format='%(asctime)s %(levelname)s %(name)s: %(message)s')
    config = Config.from_env()
    db = DB(config.db_path)
    if args.cmd == 'create-admin':
        create_admin(db)
    elif args.cmd == 'import-legacy':
        from .legacy import import_legacy
        print(import_legacy(db, args.path))
    else:
        try:
            asyncio.run(serve(config, db))
        except KeyboardInterrupt:
            pass


if __name__ == '__main__':
    sys.exit(main())
