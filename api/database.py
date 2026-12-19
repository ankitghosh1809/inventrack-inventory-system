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


_upgraded = False


def ensure_schema():
    """Idempotent upgrades, so deploying new code never needs a manual migration."""
    global _upgraded
    if _upgraded:
        return
    if "db" not in g:
        g.db = get_connection()
    with g.db, g.db.cursor() as cur:  # one transaction; the lock makes first requests take turns
        cur.execute("SELECT pg_advisory_xact_lock(727274)")
        cur.execute("ALTER TABLE sale_items ADD COLUMN IF NOT EXISTS cost_price DECIMAL(10,2)")
        cur.execute("ALTER TABLE stock_movements ADD COLUMN IF NOT EXISTS unit_cost DECIMAL(10,2)")
        # sales made before this upgrade get today's cost, the best figure available
        cur.execute(
            "UPDATE sale_items si SET cost_price = p.unit_price FROM products p "
            "WHERE si.product_id = p.id AND si.cost_price IS NULL"
        )
        for statement in (
            'ALTER TABLE products ADD COLUMN IF NOT EXISTS hsn_code VARCHAR(8)',
            'ALTER TABLE products ADD COLUMN IF NOT EXISTS gst_rate DECIMAL(5,2) NOT NULL DEFAULT 0',
            'ALTER TABLE sale_items ADD COLUMN IF NOT EXISTS hsn_code VARCHAR(8)',
            'ALTER TABLE sale_items ADD COLUMN IF NOT EXISTS gst_rate DECIMAL(5,2) NOT NULL DEFAULT 0',
            'ALTER TABLE sales ADD COLUMN IF NOT EXISTS customer_gstin VARCHAR(15)',
            'CREATE TABLE IF NOT EXISTS invoice_counters (fy VARCHAR(5) PRIMARY KEY, last_no INT NOT NULL)',
            "CREATE TABLE IF NOT EXISTS settings (key VARCHAR(40) PRIMARY KEY, value TEXT NOT NULL DEFAULT '')",
            "CREATE TABLE IF NOT EXISTS users (id SERIAL PRIMARY KEY, username VARCHAR(30) NOT NULL, password_hash TEXT NOT NULL, role VARCHAR(10) NOT NULL DEFAULT 'staff' CHECK (role IN ('owner','staff')), is_active BOOLEAN NOT NULL DEFAULT TRUE, created_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP)",
            'CREATE UNIQUE INDEX IF NOT EXISTS users_username_key ON users (lower(username))',
            'ALTER TABLE sale_items ADD COLUMN IF NOT EXISTS returned_qty INT NOT NULL DEFAULT 0',
            'ALTER TABLE sales ADD COLUMN IF NOT EXISTS returned_amount DECIMAL(12,2) NOT NULL DEFAULT 0',
            'CREATE TABLE IF NOT EXISTS credit_counters (fy VARCHAR(5) PRIMARY KEY, last_no INT NOT NULL)',
            'CREATE TABLE IF NOT EXISTS credit_notes (id SERIAL PRIMARY KEY, sale_id INT NOT NULL REFERENCES sales(id), note_number VARCHAR(16) NOT NULL UNIQUE, refund_amount DECIMAL(12,2) NOT NULL, items JSONB NOT NULL, created_by VARCHAR(100), created_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP)',
            'CREATE TABLE IF NOT EXISTS login_attempts (id SERIAL PRIMARY KEY, username VARCHAR(100) NOT NULL, ip VARCHAR(64) NOT NULL, attempted_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP)',
            'ALTER TABLE products ADD COLUMN IF NOT EXISTS barcode VARCHAR(40)',
            'CREATE UNIQUE INDEX IF NOT EXISTS products_barcode_key ON products (barcode) WHERE is_active AND barcode IS NOT NULL',
        ):
            cur.execute(statement)
    _upgraded = True
