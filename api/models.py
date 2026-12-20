"""
models.py — All database interactions for the Inventory Management System.

Each section maps to a feature area: products, suppliers, sales, alerts, analytics.
Functions return plain dicts/lists so the Flask routes stay thin.

Functions that need to change more than one row together (create_sale,
adjust_stock, cancel_or_refund_sale, create_product) manage their own
connection/cursor directly and commit once at the end, instead of going
through execute_query() (which opens a new connection and commits on
every single call). Doing several separate execute_query() calls for
what's logically one operation is how the previous version of
create_sale could end up with a sale recorded but its stock movements
missing, or two concurrent sales both reading the same "stock available"
number and overselling — see create_sale's docstring below.
"""

import psycopg2.extras
from datetime import datetime, timedelta, timezone
from decimal import Decimal, ROUND_HALF_UP
from database import execute_query, get_connection


# ─────────────────────────────────────────────
# HELPERS
# ─────────────────────────────────────────────

def _next_number(cur, counters, prefix):
    """INV/26-27/000001: consecutive within the financial year (April to March) and
    16 characters, as GST requires. Taken inside the sale's own transaction, so a
    failed sale leaves no gap."""
    now = datetime.now(timezone(timedelta(hours=5, minutes=30)))
    start = now.year if now.month >= 4 else now.year - 1
    fy = f"{start % 100:02d}-{(start + 1) % 100:02d}"
    cur.execute(
        f"INSERT INTO {counters} (fy, last_no) VALUES (%s, 1) "
        f"ON CONFLICT (fy) DO UPDATE SET last_no = {counters}.last_no + 1 RETURNING last_no",
        (fy,),
    )
    return f"{prefix}/{fy}/{cur.fetchone()['last_no']:06d}"


def next_invoice_number(cur):
    return _next_number(cur, "invoice_counters", "INV")


SETTING_KEYS = ("business_name", "business_address", "business_gstin", "business_phone")


def get_settings():
    rows = {r["key"]: r["value"] for r in execute_query("SELECT key, value FROM settings", fetch=True)}
    return {k: rows.get(k, "") for k in SETTING_KEYS}


def save_settings(data):
    for key in SETTING_KEYS:
        if key in data:
            execute_query(
                "INSERT INTO settings (key, value) VALUES (%s, %s) "
                "ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value",
                (key, str(data[key]).strip()),
            )


# ─────────────────────────────────────────────
# CATEGORIES
# ─────────────────────────────────────────────

def get_all_categories(active_only=True):
    return execute_query(
        f"""SELECT c.*, (SELECT COUNT(*) FROM products p WHERE p.category_id = c.id AND p.is_active) AS product_count
            FROM categories c {"WHERE c.is_active" if active_only else ""} ORDER BY c.name""",
        fetch=True,
    )


def get_category_by_id(category_id):
    rows = execute_query(
        "SELECT * FROM categories WHERE id = %s", (category_id,), fetch=True
    )
    return rows[0] if rows else None


def create_category(name, description=None):
    return execute_query(
        "INSERT INTO categories (name, description) VALUES (%s, %s) RETURNING id",
        (name, description),
    )


def update_category(category_id, name, description=None, is_active=True):
    return execute_query(
        "UPDATE categories SET name=%s, description=%s, is_active=%s WHERE id=%s",
        (name, description, is_active, category_id),
    )


def delete_category(category_id):
    # Soft delete, same pattern as products/suppliers — products
    # referencing this category keep their history (FK is ON DELETE
    # SET NULL, but we never hard-delete the row at all here).
    return execute_query(
        "UPDATE categories SET is_active = FALSE WHERE id = %s", (category_id,)
    )


# ─────────────────────────────────────────────
# SUPPLIERS
# ─────────────────────────────────────────────

def get_all_suppliers(active_only=True):
    if active_only:
        return execute_query(
            "SELECT * FROM suppliers WHERE is_active = TRUE ORDER BY name", fetch=True
        )
    return execute_query("SELECT * FROM suppliers ORDER BY name", fetch=True)


def get_supplier_by_id(supplier_id):
    rows = execute_query(
        "SELECT * FROM suppliers WHERE id = %s", (supplier_id,), fetch=True
    )
    return rows[0] if rows else None


def create_supplier(data):
    old = execute_query(
        "SELECT id FROM suppliers WHERE email = %s AND NOT is_active", (data["email"],), fetch=True
    )
    if old:  # adding a removed supplier again brings it back
        update_supplier(old[0]["id"], {**data, "is_active": True})
        return old[0]["id"]
    return execute_query(
        """INSERT INTO suppliers (name, contact_person, email, phone, address, city, country)
           VALUES (%s, %s, %s, %s, %s, %s, %s) RETURNING id""",
        (
            data["name"],
            data.get("contact_person"),
            data["email"],
            data.get("phone"),
            data.get("address"),
            data.get("city"),
            data.get("country", "India"),
        ),
    )


def update_supplier(supplier_id, data):
    return execute_query(
        """UPDATE suppliers SET name=%s, contact_person=%s, email=%s,
           phone=%s, address=%s, city=%s, country=%s, is_active=%s
           WHERE id=%s""",
        (
            data["name"],
            data.get("contact_person"),
            data["email"],
            data.get("phone"),
            data.get("address"),
            data.get("city"),
            data.get("country", "India"),
            data.get("is_active", True),
            supplier_id,
        ),
    )


def delete_supplier(supplier_id):
    # Soft delete so historical records remain intact
    return execute_query(
        "UPDATE suppliers SET is_active = FALSE WHERE id = %s", (supplier_id,)
    )


# ─────────────────────────────────────────────
# PRODUCTS
# ─────────────────────────────────────────────

def get_all_products(page=1, per_page=10, search=None, category_id=None, low_stock_only=False):
    conditions = ["p.is_active = TRUE"]
    params = []

    if search:
        conditions.append("(p.name ILIKE %s OR p.sku ILIKE %s OR p.barcode ILIKE %s)")
        params += [f"%{search}%", f"%{search}%", f"%{search}%"]

    if category_id:
        conditions.append("p.category_id = %s")
        params.append(category_id)

    if low_stock_only:
        conditions.append("p.quantity_in_stock <= p.reorder_level")

    where = "WHERE " + " AND ".join(conditions)
    offset = (page - 1) * per_page

    query = f"""
        SELECT p.*, c.name AS category_name, s.name AS supplier_name
        FROM products p
        LEFT JOIN categories c ON p.category_id = c.id
        LEFT JOIN suppliers s ON p.supplier_id = s.id
        {where}
        ORDER BY p.name
        LIMIT %s OFFSET %s
    """
    params += [per_page, offset]
    products = execute_query(query, params, fetch=True)

    count_query = f"SELECT COUNT(*) AS total FROM products p {where}"
    total = execute_query(count_query, params[:-2], fetch=True)[0]["total"]

    return {"products": products, "total": total, "page": page, "per_page": per_page}


def get_product_by_id(product_id):
    rows = execute_query(
        """SELECT p.*, c.name AS category_name, s.name AS supplier_name
           FROM products p
           LEFT JOIN categories c ON p.category_id = c.id
           LEFT JOIN suppliers s ON p.supplier_id = s.id
           WHERE p.id = %s""",
        (product_id,),
        fetch=True,
    )
    return rows[0] if rows else None


def create_product(data, created_by="system"):
    """Insert the product and (if it has opening stock) log that as a
    stock movement, in one transaction — so a failure logging the
    movement can't leave a product row with no matching audit entry."""
    conn = get_connection()
    cur = conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor)
    try:
        cur.execute(
            """INSERT INTO products
               (name, sku, description, category_id, supplier_id, unit_price,
                selling_price, quantity_in_stock, reorder_level, reorder_quantity, unit, hsn_code, gst_rate, barcode)
               VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s) RETURNING id""",
            (
                data["name"],
                data["sku"],
                data.get("description"),
                data.get("category_id"),
                data.get("supplier_id"),
                data["unit_price"],
                data["selling_price"],
                data.get("quantity_in_stock", 0),
                data.get("reorder_level", 10),
                data.get("reorder_quantity", 50),
                data.get("unit", "pcs"),
                data.get("hsn_code"),
                data.get("gst_rate", 0),
                data.get("barcode"),
            ),
        )
        product_id = cur.fetchone()["id"]

        opening_stock = data.get("quantity_in_stock", 0) or 0
        if opening_stock > 0:
            _log_stock_movement_tx(
                cur,
                product_id=product_id,
                movement_type="adjustment",
                quantity_change=opening_stock,
                quantity_after=opening_stock,
                notes="Opening stock entry",
                created_by=created_by,
            )

        conn.commit()
        return product_id
    except Exception:
        conn.rollback()
        raise
    finally:
        cur.close()
        conn.close()


def update_product(product_id, data):
    return execute_query(
        """UPDATE products SET name=%s, description=%s, category_id=%s, supplier_id=%s,
           unit_price=%s, selling_price=%s, reorder_level=%s, reorder_quantity=%s,
           unit=%s, hsn_code=%s, gst_rate=%s, barcode=%s, is_active=%s WHERE id=%s""",
        (
            data["name"],
            data.get("description"),
            data.get("category_id"),
            data.get("supplier_id"),
            data["unit_price"],
            data["selling_price"],
            data.get("reorder_level", 10),
            data.get("reorder_quantity", 50),
            data.get("unit", "pcs"),
            data.get("hsn_code"),
            data.get("gst_rate", 0),
            data.get("barcode"),
            data.get("is_active", True),
            product_id,
        ),
    )


def adjust_stock(product_id, quantity_change, movement_type="adjustment", notes=None, created_by="system", unit_cost=None):
    """Manually increase or decrease stock (quantity_change can be
    negative). Row-locks the product for the read-modify-write so two
    concurrent adjustments on the same product can't race each other
    the same way create_sale's could — see create_sale's docstring."""
    if quantity_change == 0:
        raise ValueError("Quantity must not be zero")
    if movement_type != "purchase":
        unit_cost = None
    signs = {"purchase": 1, "return": 1, "damage": -1, "adjustment": 0}
    if movement_type not in signs:
        raise ValueError("Unknown movement type")
    if signs[movement_type]:  # "damage 5" removes 5, whatever sign was typed
        quantity_change = signs[movement_type] * abs(quantity_change)
    conn = get_connection()
    cur = conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor)
    try:
        cur.execute("SELECT * FROM products WHERE id = %s FOR UPDATE", (product_id,))
        product = cur.fetchone()
        if not product:
            raise ValueError("Product not found")

        new_stock = product["quantity_in_stock"] + quantity_change
        if new_stock < 0:
            raise ValueError("Adjustment would result in negative stock")

        new_cost = product["unit_price"]
        if unit_cost is not None:  # average cost of what is on the shelf plus what just arrived
            unit_cost = Decimal(str(unit_cost))
            if unit_cost < 0:
                raise ValueError("Cost must not be negative")
            held = max(product["quantity_in_stock"], 0)
            new_cost = ((held * new_cost + quantity_change * unit_cost) / (held + quantity_change)).quantize(Decimal("0.01"))

        cur.execute(
            "UPDATE products SET quantity_in_stock = %s, unit_price = %s WHERE id = %s",
            (new_stock, new_cost, product_id),
        )
        _log_stock_movement_tx(
            cur, product_id=product_id, movement_type=movement_type,
            quantity_change=quantity_change, quantity_after=new_stock,
            notes=notes, created_by=created_by, unit_cost=unit_cost,
        )

        conn.commit()
        return new_stock
    except Exception:
        conn.rollback()
        raise
    finally:
        cur.close()
        conn.close()


def delete_product(product_id):
    return execute_query(
        "UPDATE products SET is_active = FALSE WHERE id = %s", (product_id,)
    )


def get_stock_movements(product_id=None, limit=50):
    if product_id:
        return execute_query(
            """SELECT sm.*, p.name AS product_name, p.sku
               FROM stock_movements sm
               JOIN products p ON sm.product_id = p.id
               WHERE sm.product_id = %s
               ORDER BY sm.created_at DESC LIMIT %s""",
            (product_id, limit),
            fetch=True,
        )
    return execute_query(
        """SELECT sm.*, p.name AS product_name, p.sku
           FROM stock_movements sm
           JOIN products p ON sm.product_id = p.id
           ORDER BY sm.created_at DESC LIMIT %s""",
        (limit,),
        fetch=True,
    )


# ─────────────────────────────────────────────
# SALES
# ─────────────────────────────────────────────

def create_sale(sale_data, items, created_by="system"):
    """
    Create a sale with multiple line items, atomically.

    Two things the original version got wrong:

    1. It made 2 + (3 × item count) separate execute_query() calls,
       each its own connection and its own commit. If any call after
       the first failed — a bad product_id on item 3 of 4, say — the
       sale header and the first two items were already permanently
       committed, with no items/stock movements for the rest and no
       way to roll any of it back. Everything below runs on one
       connection and commits exactly once at the end; any failure
       rolls the whole sale back.

    2. It checked "is there enough stock" by re-reading each product
       with a plain SELECT, once per line item, before writing
       anything. That's a classic check-then-act race: two concurrent
       sales for the same product can both read the same "stock
       available" number and both pass validation, oversell the
       product, and drive quantity_in_stock negative. The same thing
       happens with no concurrency at all if a single sale lists the
       same product twice — each line's individual check passes
       against the not-yet-decremented total even though the combined
       quantity exceeds what's in stock (reproduced this locally: one
       request for 70+70 units against a stock of 120 left stock at
       -20). Below, quantities for repeated product_ids are combined
       first, and every product involved is locked with
       SELECT ... FOR UPDATE (in a consistent id order, so two
       concurrent multi-item sales can't deadlock against each other)
       before the combined quantity is checked against real, locked
       stock.
    """
    if not items:
        raise ValueError("At least one item is required")

    qty_by_product = {}
    for item in items:
        qty_by_product[item["product_id"]] = qty_by_product.get(item["product_id"], 0) + item["quantity"]

    conn = get_connection()
    cur = conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor)
    try:
        products = {}
        for product_id in sorted(qty_by_product):
            cur.execute("SELECT * FROM products WHERE id = %s FOR UPDATE", (product_id,))
            product = cur.fetchone()
            if not product or not product["is_active"]:
                raise ValueError(f"Product {product_id} not found")
            needed = qty_by_product[product_id]
            if product["quantity_in_stock"] < needed:
                raise ValueError(
                    f"Insufficient stock for '{product['name']}'. "
                    f"Available: {product['quantity_in_stock']}, Requested: {needed}"
                )
            products[product_id] = product

        invoice = next_invoice_number(cur)
        for item in items:  # never trust a price sent by the browser
            item["unit_price"] = products[item["product_id"]]["selling_price"]
        total_amount = sum(i["quantity"] * i["unit_price"] for i in items)
        discount = Decimal(str(sale_data.get("discount") or 0))
        if not 0 <= discount <= total_amount:
            raise ValueError("Discount must be between 0 and the sale total")
        final_amount = total_amount - discount

        cur.execute(
            """INSERT INTO sales
               (invoice_number, customer_name, customer_email, customer_gstin, total_amount,
                discount, final_amount, payment_method, status, notes, created_by)
               VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s) RETURNING id""",
            (
                invoice,
                sale_data.get("customer_name"),
                sale_data.get("customer_email"),
                sale_data.get("customer_gstin") or None,
                total_amount,
                discount,
                final_amount,
                sale_data.get("payment_method", "cash"),
                "completed",
                sale_data.get("notes"),
                created_by,
            ),
        )
        sale_id = cur.fetchone()["id"]

        for item in items:
            item_total = item["quantity"] * item["unit_price"]
            cur.execute(
                """INSERT INTO sale_items (sale_id, product_id, quantity, unit_price, total_price, cost_price, hsn_code, gst_rate)
                   VALUES (%s, %s, %s, %s, %s, %s, %s, %s)""",
                (sale_id, item["product_id"], item["quantity"], item["unit_price"], item_total,
                 products[item["product_id"]]["unit_price"],  # cost at the time of sale
                 products[item["product_id"]]["hsn_code"], products[item["product_id"]]["gst_rate"]),
            )

        for product_id, needed in qty_by_product.items():
            product = products[product_id]
            new_stock = product["quantity_in_stock"] - needed
            cur.execute(
                "UPDATE products SET quantity_in_stock = %s WHERE id = %s",
                (new_stock, product_id),
            )
            _log_stock_movement_tx(
                cur, product_id=product_id, movement_type="sale",
                quantity_change=-needed, quantity_after=new_stock,
                reference_id=sale_id, created_by=created_by,
            )

        conn.commit()
        return {"sale_id": sale_id, "invoice_number": invoice, "final_amount": final_amount}
    except Exception:
        conn.rollback()
        raise
    finally:
        cur.close()
        conn.close()


def cancel_or_refund_sale(sale_id, new_status, created_by="system"):
    """Mark a sale cancelled/refunded and restock its items, atomically.
    The 'cancelled'/'refunded' statuses already existed in the sales
    table's CHECK constraint, but nothing in the app ever set them or
    reversed the stock — this was write-only schema."""
    conn = get_connection()
    cur = conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor)
    try:
        cur.execute("SELECT * FROM sales WHERE id = %s FOR UPDATE", (sale_id,))
        sale = cur.fetchone()
        if not sale:
            raise ValueError("Sale not found")
        if sale["status"] in ("cancelled", "refunded"):
            raise ValueError(f"Sale is already {sale['status']}")

        cur.execute("SELECT * FROM sale_items WHERE sale_id = %s ORDER BY product_id", (sale_id,))
        sale_items = cur.fetchall()

        for item in sale_items:
            back = item["quantity"] - item["returned_qty"]  # units already returned are already restocked
            if back <= 0:
                continue
            cur.execute("SELECT * FROM products WHERE id = %s FOR UPDATE", (item["product_id"],))
            product = cur.fetchone()
            if not product:
                continue  # product no longer exists — nothing to restock
            new_stock = product["quantity_in_stock"] + back
            cur.execute(
                "UPDATE products SET quantity_in_stock = %s WHERE id = %s",
                (new_stock, item["product_id"]),
            )
            _log_stock_movement_tx(
                cur, product_id=item["product_id"], movement_type="return",
                quantity_change=back, quantity_after=new_stock,
                reference_id=sale_id, notes=f"Sale #{sale_id} {new_status}",
                created_by=created_by,
            )

        cur.execute("UPDATE sales SET status = %s WHERE id = %s", (new_status, sale_id))
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        cur.close()
        conn.close()


def get_all_sales(page=1, per_page=10, search=None):
    conditions = []
    params = []

    if search:
        conditions.append("(s.invoice_number ILIKE %s OR s.customer_name ILIKE %s)")
        params += [f"%{search}%", f"%{search}%"]

    where = ("WHERE " + " AND ".join(conditions)) if conditions else ""
    offset = (page - 1) * per_page

    sales = execute_query(
        f"""SELECT * FROM sales {where}
            ORDER BY created_at DESC LIMIT %s OFFSET %s""",
        params + [per_page, offset],
        fetch=True,
    )
    total = execute_query(
        f"SELECT COUNT(*) AS total FROM sales {where}", params, fetch=True
    )[0]["total"]

    return {"sales": sales, "total": total, "page": page, "per_page": per_page}


def get_sale_by_id(sale_id):
    sale = execute_query(
        "SELECT * FROM sales WHERE id = %s", (sale_id,), fetch=True
    )
    if not sale:
        return None
    sale = sale[0]
    sale["items"] = execute_query(
        """SELECT si.*, p.name AS product_name, p.sku
           FROM sale_items si
           JOIN products p ON si.product_id = p.id
           WHERE si.sale_id = %s""",
        (sale_id,),
        fetch=True,
    )
    return sale


# ─────────────────────────────────────────────
# ALERTS
# ─────────────────────────────────────────────

def get_active_alerts():
    """Computed live, so it can't go stale or miss a product."""
    return execute_query(
        """SELECT p.id, p.name AS product_name, p.sku, p.quantity_in_stock AS current_stock,
                  p.reorder_level, p.reorder_quantity, s.name AS supplier_name, s.email AS supplier_email
           FROM products p LEFT JOIN suppliers s ON p.supplier_id = s.id
           WHERE p.is_active AND p.quantity_in_stock <= p.reorder_level
           ORDER BY p.quantity_in_stock, p.name""",
        fetch=True,
    )


# ─────────────────────────────────────────────
# ANALYTICS / DASHBOARD
# ─────────────────────────────────────────────

def get_dashboard_summary():
    total_products = execute_query(
        "SELECT COUNT(*) AS cnt FROM products WHERE is_active = TRUE", fetch=True
    )[0]["cnt"]

    low_stock_count = execute_query(
        "SELECT COUNT(*) AS cnt FROM products WHERE is_active = TRUE AND quantity_in_stock <= reorder_level",
        fetch=True,
    )[0]["cnt"]

    out_of_stock = execute_query(
        "SELECT COUNT(*) AS cnt FROM products WHERE is_active = TRUE AND quantity_in_stock = 0",
        fetch=True,
    )[0]["cnt"]

    total_suppliers = execute_query(
        "SELECT COUNT(*) AS cnt FROM suppliers WHERE is_active = TRUE", fetch=True
    )[0]["cnt"]

    # Revenue today
    today_revenue = execute_query(
        """SELECT COALESCE(SUM(final_amount - returned_amount), 0) AS revenue
           FROM sales WHERE DATE(created_at + INTERVAL '330 minutes') = DATE(NOW() AT TIME ZONE 'Asia/Kolkata') AND status = 'completed'""",
        fetch=True,
    )[0]["revenue"]

    # Revenue this month
    month_revenue = execute_query(
        """SELECT COALESCE(SUM(final_amount - returned_amount), 0) AS revenue
           FROM sales
           WHERE DATE_TRUNC('month', created_at + INTERVAL '330 minutes') = DATE_TRUNC('month', NOW() AT TIME ZONE 'Asia/Kolkata')
             AND status = 'completed'""",
        fetch=True,
    )[0]["revenue"]

    # Profit this month = money taken minus what the goods cost when they were sold
    month_profit = execute_query(
        """SELECT COALESCE(SUM(s.final_amount - s.returned_amount), 0) - COALESCE(SUM(c.cost), 0) AS profit
           FROM sales s
           LEFT JOIN (SELECT sale_id, SUM((quantity - returned_qty) * cost_price) AS cost FROM sale_items GROUP BY sale_id) c
                  ON c.sale_id = s.id
           WHERE DATE_TRUNC('month', s.created_at + INTERVAL '330 minutes') = DATE_TRUNC('month', NOW() AT TIME ZONE 'Asia/Kolkata')
             AND s.status = 'completed'""",
        fetch=True,
    )[0]["profit"]

    return {
        "month_profit": float(month_profit),
        "total_products": total_products,
        "low_stock_count": low_stock_count,
        "out_of_stock": out_of_stock,
        "total_suppliers": total_suppliers,
        "today_revenue": float(today_revenue),
        "month_revenue": float(month_revenue),
        "alert_count": low_stock_count,
    }


def get_sales_chart_data(days=7):
    """Daily revenue for the last N days."""
    return execute_query(
        """SELECT DATE(created_at + INTERVAL '330 minutes') AS date,
                  COUNT(*) AS orders,
                  COALESCE(SUM(final_amount - returned_amount), 0) AS revenue
           FROM sales
           WHERE DATE(created_at + INTERVAL '330 minutes') > DATE(NOW() AT TIME ZONE 'Asia/Kolkata') - %s
             AND status = 'completed'
           GROUP BY 1
           ORDER BY date""",
        (days,),
        fetch=True,
    )


def get_top_selling_products(limit=5):
    return execute_query(
        """SELECT p.name, p.sku, SUM(si.quantity - si.returned_qty) AS total_sold,
                  SUM(si.unit_price * (si.quantity - si.returned_qty)) AS total_revenue
           FROM sale_items si
           JOIN products p ON si.product_id = p.id
           JOIN sales sa ON sa.id = si.sale_id AND sa.status = 'completed'
           GROUP BY p.id, p.name, p.sku
           ORDER BY total_sold DESC
           LIMIT %s""",
        (limit,),
        fetch=True,
    )


def get_category_stock_value():
    """Total stock value (cost) per category."""
    return execute_query(
        """SELECT c.name AS category,
                  SUM(p.quantity_in_stock * p.unit_price) AS stock_value,
                  SUM(p.quantity_in_stock) AS total_units
           FROM products p
           JOIN categories c ON p.category_id = c.id
           WHERE p.is_active = TRUE
           GROUP BY p.category_id, c.name
           ORDER BY stock_value DESC""",
        fetch=True,
    )


# ─────────────────────────────────────────────
# INTERNAL HELPERS (transactional — take a cursor, don't commit)
# ─────────────────────────────────────────────

def _log_stock_movement_tx(cur, product_id, movement_type, quantity_change, quantity_after,
                            reference_id=None, notes=None, created_by="system", unit_cost=None):
    cur.execute(
        """INSERT INTO stock_movements
           (product_id, movement_type, quantity_change, quantity_after, reference_id, notes, created_by, unit_cost)
           VALUES (%s, %s, %s, %s, %s, %s, %s, %s)""",
        (product_id, movement_type, quantity_change, quantity_after, reference_id, notes, created_by, unit_cost),
    )


def import_products(rows, created_by="system"):
    """Every row in one transaction: either all of them are imported or none are.
    New SKUs are created (opening stock is logged as a movement). Existing SKUs get their
    details updated, but never their stock, which only changes through logged movements."""
    conn = get_connection()
    cur = conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor)
    try:
        cur.execute("SELECT id, lower(sku) AS k FROM products")
        existing = {r["k"]: r["id"] for r in cur.fetchall()}
        cur.execute("SELECT id, lower(name) AS k FROM categories")
        categories = {r["k"]: r["id"] for r in cur.fetchall()}
        cur.execute("SELECT id, lower(name) AS k FROM suppliers")
        suppliers = {r["k"]: r["id"] for r in cur.fetchall()}
        created = updated = 0
        unmatched = set()
        for row in rows:
            row = dict(row)
            line = row.pop("line")
            category, supplier, stock = row.pop("category", None), row.pop("supplier", None), row.pop("quantity_in_stock", 0)
            if category:
                if category.lower() not in categories:
                    cur.execute("INSERT INTO categories (name) VALUES (%s) RETURNING id", (category,))
                    categories[category.lower()] = cur.fetchone()["id"]
                row["category_id"] = categories[category.lower()]
            if supplier:
                if supplier.lower() in suppliers:
                    row["supplier_id"] = suppliers[supplier.lower()]
                else:
                    unmatched.add(supplier)
            product_id = existing.get(row["sku"].lower())
            if product_id:
                cols = [c for c in row if c != "sku"]  # column names come from the parser, never from the file
                cur.execute(f"UPDATE products SET {', '.join(c + ' = %s' for c in cols)}, is_active = TRUE WHERE id = %s",
                            [row[c] for c in cols] + [product_id])
                updated += 1
                continue
            if "selling_price" not in row:
                raise ValueError(f"Row {line}: a selling price is required for the new product {row['sku']}")
            cols = list(row) + ["quantity_in_stock"]
            cur.execute(f"INSERT INTO products ({', '.join(cols)}) VALUES ({', '.join(['%s'] * len(cols))}) RETURNING id",
                        [row[c] for c in row] + [stock])
            product_id = existing[row["sku"].lower()] = cur.fetchone()["id"]
            if stock:
                _log_stock_movement_tx(cur, product_id=product_id, movement_type="adjustment", quantity_change=stock,
                                       quantity_after=stock, notes="Opening stock (CSV import)", created_by=created_by)
            created += 1
        conn.commit()
        return {"created": created, "updated": updated, "unmatched_suppliers": sorted(unmatched)}
    except Exception:
        conn.rollback()
        raise
    finally:
        cur.close()
        conn.close()


def return_items(sale_id, items, created_by="system"):
    """A customer brings back part of a sale: restock those units and refund their share of
    what was paid (discount included). When every unit is back the sale becomes 'refunded'."""
    conn = get_connection()
    cur = conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor)
    try:
        cur.execute("SELECT * FROM sales WHERE id = %s FOR UPDATE", (sale_id,))
        sale = cur.fetchone()
        if not sale:
            raise ValueError("Sale not found")
        if sale["status"] != "completed":
            raise ValueError(f"This sale is already {sale['status']}")
        cur.execute("SELECT * FROM sale_items WHERE sale_id = %s ORDER BY product_id", (sale_id,))  # same lock order as a sale
        lines = cur.fetchall()
        wanted = {}
        for item in items:
            wanted[item["item_id"]] = wanted.get(item["item_id"], 0) + item["quantity"]
        if not wanted or not set(wanted) <= {line["id"] for line in lines}:
            raise ValueError("Choose items from this sale to return")
        keep = (sale["total_amount"] - sale["discount"]) / sale["total_amount"] if sale["total_amount"] else Decimal(1)
        refund = Decimal(0)
        for line in lines:
            qty = wanted.get(line["id"], 0)
            if not qty:
                continue
            left = line["quantity"] - line["returned_qty"]
            if qty > left:
                raise ValueError(f"Only {left} of this item can still be returned")
            refund += qty * line["unit_price"] * keep
            cur.execute("SELECT * FROM products WHERE id = %s FOR UPDATE", (line["product_id"],))
            product = cur.fetchone()
            if product:
                new_stock = product["quantity_in_stock"] + qty
                cur.execute("UPDATE products SET quantity_in_stock = %s WHERE id = %s", (new_stock, product["id"]))
                _log_stock_movement_tx(cur, product_id=product["id"], movement_type="return", quantity_change=qty,
                                       quantity_after=new_stock, reference_id=sale_id,
                                       notes=f"Part return, sale #{sale_id}", created_by=created_by)
            cur.execute("UPDATE sale_items SET returned_qty = returned_qty + %s WHERE id = %s", (qty, line["id"]))
        refund = refund.quantize(Decimal("0.01"), ROUND_HALF_UP)
        everything_back = all(line["returned_qty"] + wanted.get(line["id"], 0) == line["quantity"] for line in lines)
        status = "refunded" if everything_back else "completed"
        cur.execute("UPDATE sales SET returned_amount = returned_amount + %s, status = %s WHERE id = %s",
                    (refund, status, sale_id))
        note = _next_number(cur, "credit_counters", "CN")  # GST credit note for the returned goods
        cur.execute(
            "INSERT INTO credit_notes (sale_id, note_number, refund_amount, items, created_by) VALUES (%s, %s, %s, %s, %s)",
            (sale_id, note, refund, psycopg2.extras.Json([{"item_id": k, "quantity": v} for k, v in wanted.items()]), created_by),
        )
        conn.commit()
        return {"refund_amount": refund, "status": status, "credit_note": note}
    except Exception:
        conn.rollback()
        raise
    finally:
        cur.close()
        conn.close()


def get_reorder_list():
    """Products at or below their reorder level, grouped by supplier, with how much to order."""
    rows = execute_query(
        """SELECT p.sku, p.name, p.quantity_in_stock AS stock, p.reorder_quantity AS to_order, p.unit,
                  s.id AS supplier_id, s.name AS supplier, s.email, s.phone
           FROM products p LEFT JOIN suppliers s ON s.id = p.supplier_id AND s.is_active
           WHERE p.is_active AND p.quantity_in_stock <= p.reorder_level
           ORDER BY s.name NULLS LAST, p.name""",
        fetch=True,
    )
    groups = {}
    for r in rows:
        group = groups.setdefault(r["supplier_id"], {"supplier": r["supplier"], "email": r["email"],
                                                     "phone": r["phone"], "items": []})
        group["items"].append({k: r[k] for k in ("sku", "name", "stock", "to_order", "unit")})
    return list(groups.values())


def get_report(date_from=None, date_to=None):
    """Sales, payment methods, GST and profit between two Indian dates, both included.
    No dates means today; a start date alone runs up to today."""
    today = datetime.now(timezone(timedelta(hours=5, minutes=30))).date().isoformat()
    date_from = date_from or today
    date_to = date_to or max(date_from, today)
    where = "s.status = 'completed' AND DATE(s.created_at + INTERVAL '330 minutes') BETWEEN %s AND %s"
    dates = (date_from, date_to)
    by_payment = execute_query(
        f"""SELECT payment_method AS method, COUNT(*) AS count, SUM(final_amount - returned_amount) AS amount
            FROM sales s WHERE {where} GROUP BY 1 ORDER BY 3 DESC""", dates, fetch=True)
    gst = execute_query(
        f"""SELECT l.gst_rate AS rate, ROUND(SUM(l.net / (1 + l.gst_rate / 100)), 2) AS taxable,
                   ROUND(SUM(l.net - l.net / (1 + l.gst_rate / 100)), 2) AS tax
            FROM (SELECT si.gst_rate, si.unit_price * (si.quantity - si.returned_qty) *
                         CASE WHEN s.total_amount = 0 THEN 1 ELSE (s.total_amount - s.discount) / s.total_amount END AS net
                  FROM sale_items si JOIN sales s ON s.id = si.sale_id WHERE {where}) l
            GROUP BY l.gst_rate ORDER BY l.gst_rate""", dates, fetch=True)
    profit = execute_query(
        f"""SELECT COALESCE(SUM(s.final_amount - s.returned_amount), 0) - COALESCE(SUM(c.cost), 0) AS profit
            FROM sales s LEFT JOIN (SELECT sale_id, SUM((quantity - returned_qty) * cost_price) AS cost
                                    FROM sale_items GROUP BY sale_id) c ON c.sale_id = s.id
            WHERE {where}""", dates, fetch=True)[0]["profit"]
    return {"from": date_from, "to": date_to, "sales_count": sum(r["count"] for r in by_payment),
            "net_sales": float(sum(r["amount"] for r in by_payment)), "profit": float(profit),
            "by_payment": by_payment, "gst": gst}
