import os
import psycopg2
import psycopg2.extras
from dotenv import load_dotenv
from flask import g

load_dotenv()
DATABASE_URL = os.getenv("DATABASE_URL")


def get_connection():
    if not DATABASE_URL:
        raise RuntimeError("DATABASE_URL environment variable is not set.")
    return psycopg2.connect(DATABASE_URL)


def execute_query(query, params=None, fetch=False):
    # One connection per request, shared by every query; app.py closes it.
    if "db" not in g:
        g.db = get_connection()
    with g.db, g.db.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
        cur.execute(query, params or ())
        if fetch:
            return [dict(r) for r in cur.fetchall()]
        if cur.description:
            row = cur.fetchone()
            return list(row.values())[0] if row else cur.rowcount
        return cur.rowcount
