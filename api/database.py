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
    execute_query("ALTER TABLE sale_items ADD COLUMN IF NOT EXISTS cost_price DECIMAL(10,2)")
    execute_query("ALTER TABLE stock_movements ADD COLUMN IF NOT EXISTS unit_cost DECIMAL(10,2)")
    # sales made before this upgrade get today's cost, the best figure available
    execute_query(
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
    ):
        execute_query(statement)
    _upgraded = True
