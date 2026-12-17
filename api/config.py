import os
from dotenv import load_dotenv
load_dotenv()


class Config:
    DATABASE_URL = os.getenv("DATABASE_URL")
    SECRET_KEY = os.environ["SECRET_KEY"]  # no default: fail closed
    DEBUG = os.getenv("FLASK_DEBUG", "false").lower() == "true"
    DEFAULT_PAGE_SIZE = 10

    # ── Auth ──────────────────────────────────────────────
    # Single-admin login (see api/auth.py). Fine for a small business /
    # single-operator tool; swap for a real users table + per-user
    # roles if this ever needs more than one login.
    ADMIN_USERNAME = os.getenv("ADMIN_USERNAME", "admin")
    ADMIN_PASSWORD = os.environ["ADMIN_PASSWORD"]  # no default: fail closed
    SESSION_COOKIE_HTTPONLY = True
    SESSION_COOKIE_SAMESITE = "Lax"
    # Vercel terminates TLS in front of the function, so the app itself
    # sees plain HTTP — only require "Secure" cookies when explicitly
    # told we're behind HTTPS (Vercel sets the VERCEL env var on every
    # deployment; SESSION_COOKIE_SECURE=true works anywhere else).
    SESSION_COOKIE_SECURE = os.getenv("VERCEL") is not None or os.getenv("SESSION_COOKIE_SECURE", "false").lower() == "true"
    PERMANENT_SESSION_LIFETIME = 60 * 60 * 12  # 12 hours
