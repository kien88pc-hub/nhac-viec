import os
import secrets
import time

os.environ.setdefault("TZ", "Asia/Ho_Chi_Minh")
if hasattr(time, "tzset"):
    time.tzset()

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
IS_VERCEL = bool(os.environ.get("VERCEL"))


def _load_env(path):
    if not os.path.exists(path):
        return
    with open(path, encoding="utf-8-sig") as fh:
        for line in fh:
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, value = line.split("=", 1)
            os.environ.setdefault(key.strip(), value.strip().strip('"').strip("'"))


_load_env(os.path.join(BASE_DIR, ".env"))


def _int(name, default):
    try:
        return int(os.environ.get(name, default))
    except ValueError:
        return default


HOST = os.environ.get("HOST", "127.0.0.1")
PORT = _int("PORT", 5000)

_prod_url = os.environ.get("VERCEL_PROJECT_PRODUCTION_URL", "").strip()
_vercel_url = os.environ.get("VERCEL_URL", "").strip()
_default_base = (
    f"https://{_prod_url}" if _prod_url
    else (f"https://{_vercel_url}" if _vercel_url else f"http://localhost:{PORT}")
)
BASE_URL = os.environ.get("BASE_URL", _default_base).rstrip("/")


def public_base_url():
    if os.environ.get("BASE_URL") or _prod_url:
        return BASE_URL
    try:
        from flask import has_request_context, request
        if has_request_context():
            return request.url_root.rstrip("/")
    except Exception:  # noqa: BLE001
        pass
    return BASE_URL

SECRET_KEY = os.environ.get("SECRET_KEY") or secrets.token_hex(32)
CRON_SECRET = os.environ.get("CRON_SECRET", "").strip()
ADMIN_PASSWORD = os.environ.get("ADMIN_PASSWORD", "admin")
ADMIN_EMAIL = os.environ.get("ADMIN_EMAIL", "").strip()

_default_db = "/tmp/data.db" if IS_VERCEL else os.path.join(BASE_DIR, "data.db")
DB_PATH = os.environ.get("DB_PATH", _default_db)
BLOB_ENABLED = IS_VERCEL and bool(
    os.environ.get("BLOB_READ_WRITE_TOKEN")
    or os.environ.get("BLOB_STORE_ID")
    or os.environ.get("VERCEL_OIDC_TOKEN")
)

GCAL_WEBHOOK_URL_DEFAULT = os.environ.get("GCAL_WEBHOOK_URL", "").strip()
GCAL_SECRET_DEFAULT = os.environ.get("GCAL_SECRET", "").strip()

SMTP_HOST = os.environ.get("SMTP_HOST", "smtp.gmail.com")
SMTP_PORT = _int("SMTP_PORT", 465)
SMTP_USER = os.environ.get("SMTP_USER", "").strip()
SMTP_PASSWORD = os.environ.get("SMTP_PASSWORD", "").replace(" ", "")
MAIL_FROM_NAME = os.environ.get("MAIL_FROM_NAME", "Nhắc việc")

# Scheduler
CHECK_INTERVAL_SECONDS = _int("CHECK_INTERVAL_SECONDS", 30)
OVERDUE_REPEAT_HOURS = _int("OVERDUE_REPEAT_HOURS", 24)

SMTP_ENABLED = bool(SMTP_USER and SMTP_PASSWORD)
