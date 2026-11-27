import os
from dataclasses import dataclass, field
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def load_env(path=ROOT / '.env'):
    """Read KEY=VALUE lines. Real environment variables win over the file."""
    if not path.exists():
        return
    for line in path.read_text(encoding='utf-8').splitlines():
        line = line.strip()
        if line and not line.startswith('#') and '=' in line:
            key, value = line.split('=', 1)
            os.environ.setdefault(key.strip(), value.strip())


def _ids(raw):
    return {int(x) for x in (s.strip() for s in raw.split(',')) if x}


@dataclass
class Config:
    bot_token: str = ''
    admin_ids: set = field(default_factory=set)
    data_dir: Path = ROOT / 'data'
    secret_key: str = ''
    web_host: str = '127.0.0.1'
    web_port: int = 8000
    public_url: str = ''
    bot_enabled: bool = True
    secure_cookies: bool = False

    @property
    def db_path(self):
        return self.data_dir / 'bgh.sqlite3'

    @property
    def uploads(self):
        return self.data_dir / 'uploads'

    @classmethod
    def from_env(cls):
        load_env()
        data_dir = Path(os.getenv('DATA_DIR') or ROOT / 'data')
        if not data_dir.is_absolute():
            data_dir = ROOT / data_dir
        return cls(
            bot_token=os.getenv('BOT_TOKEN', ''),
            admin_ids=_ids(os.getenv('ADMIN_IDS', '')),
            data_dir=data_dir,
            secret_key=os.getenv('SECRET_KEY', ''),
            web_host=os.getenv('WEB_HOST', '127.0.0.1'),
            web_port=int(os.getenv('WEB_PORT', '8000')),
            public_url=os.getenv('PUBLIC_URL', '').rstrip('/'),
            bot_enabled=os.getenv('BOT_ENABLED', '1') not in ('0', 'false', 'no'),
            secure_cookies=os.getenv('SECURE_COOKIES', '0') in ('1', 'true', 'yes'),
        )
