import json, re, sys, os
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

"""
app.py — Flask REST API for the Inventory Management System

Run:
    python app.py

All routes return JSON. The frontend (../frontend) consumes this API.
When run directly (local dev), this also serves the frontend/ folder
as static files so relative fetch("/api/...") calls in main.js resolve
correctly without a separate static server — see FRONTEND_DIR below.
On Vercel, vercel.json serves frontend/ separately and this app only
ever handles /api/*, so the static config below is simply unused there.
"""

from flask import Flask, Response, jsonify, request, session, g, send_from_directory
import psycopg2

import models
from config import Config
from invoice import render_invoice, render_credit_notes
import csv_io
from auth import auth_bp, users_bp, OPEN_PATHS, staff_allowed
from database import get_connection, ensure_schema, execute_query

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
FRONTEND_DIR = os.path.join(BASE_DIR, "..", "frontend")

app = Flask(__name__, static_folder=FRONTEND_DIR, static_url_path="")
app.config.from_object(Config)

@app.teardown_appcontext
def close_db(_):
    db = g.pop("db", None)
    if db:
        db.close()


app.register_blueprint(auth_bp)
app.register_blueprint(users_bp)


# ─────────────────────────────────────────────
# AUTH GATE
# ─────────────────────────────────────────────
# Fails CLOSED by default: every /api/* route requires a logged-in
# session unless its path is explicitly listed in auth.OPEN_PATHS.
# A new route added later is automatically protected without anyone
# having to remember to decorate it — the previous version of this
# app relied on remembering to add checks to each route individually,
# and predictably some (the PUT routes) never got them.
@app.before_request
def require_login():
    if request.path.startswith("/api/") and request.path not in OPEN_PATHS:
        if not session.get("logged_in"):
            return error("Login required", 401)
        uid = session.get("uid")
        if uid and not execute_query("SELECT 1 FROM users WHERE id = %s AND is_active", (uid,), fetch=True):
            session.clear()  # account switched off: out straight away
            return error("Login required", 401)
        if session.get("role", "owner") != "owner" and not staff_allowed(request.method, request.path):
            return error("This needs an owner account", 403)


# ─────────────────────────────────────────────
# UTILITY
# ─────────────────────────────────────────────

def success(data=None, message="OK", status=200):
    return jsonify({"success": True, "message": message, "data": data}), status


def error(message="Something went wrong", status=400):
    return jsonify({"success": False, "message": message, "data": None}), status


def safe_int(value, default, min_val=None, max_val=None):
    """int(request.args.get(...)) blows up with an unhandled 500 on
    anything non-numeric. This clamps to [min_val, max_val] and falls
    back to `default` instead of raising."""
    try:
        result = int(value)
    except (TypeError, ValueError):
        result = default
    if min_val is not None:
        result = max(result, min_val)
    if max_val is not None:
        result = min(result, max_val)
    return result


def to_number(value, field_name):
    """Coerce a request field to float, raising a ValueError with a
    clean message (caught by the route) instead of letting a bad type
    fall through to a raw Postgres error."""
    try:
        return float(value)
    except (TypeError, ValueError):
        raise ValueError(f"'{field_name}' must be a number")


def whole(value, field_name):
    """int() alone would silently turn 1.9 into 1."""
    number = to_number(value, field_name)
    if not number.is_integer():
        raise ValueError(f"'{field_name}' must be a whole number")
    return int(number)


def check_whole_fields(data):
    for key in ("quantity_in_stock", "reorder_level", "reorder_quantity"):
        if data.get(key) not in (None, ""):
            data[key] = whole(data[key], key)


GSTIN = re.compile(r"\d{2}[A-Z0-9]{13}")


def check_tax_fields(data):
    rate = to_number(data.get("gst_rate") or 0, "gst_rate")
    if not 0 <= rate <= 50:
        raise ValueError("GST rate must be between 0 and 50")
    hsn = str(data.get("hsn_code") or "").strip()
    if hsn and not re.fullmatch(r"\d{4,8}", hsn):
        raise ValueError("HSN code must be 4 to 8 digits")
    data["gst_rate"], data["hsn_code"] = rate, hsn or None


def db_error_message(e):
    """Map common Postgres error codes to a message that's safe to
    show the caller, instead of leaking str(e) (which can include raw
    SQL / column names / internal detail)."""
    pgcode = getattr(e, "pgcode", None)
    return {
        "23505": "A record with that value already exists.",
        "23503": "That refers to a category, supplier, or product that doesn't exist.",
        "23514": "One of the submitted values isn't allowed (check payment method, status, or quantity).",
        "23502": "A required field is missing.",
    }.get(pgcode, "Something went wrong processing your request.")


def paginate_args():
    page = safe_int(request.args.get("page"), default=1, min_val=1)
    per_page = safe_int(request.args.get("per_page"), default=Config.DEFAULT_PAGE_SIZE, min_val=1, max_val=100)
    return page, per_page


# ─────────────────────────────────────────────
# STATIC FRONTEND (local dev only — see module docstring)
# ─────────────────────────────────────────────

@app.route("/")
def serve_app():
    # frontend/index.html *is* the dashboard — there's no separate
    # marketing landing page. The login screen embedded in it is what
    # actually gates access (see auth.py), not the routing here.
    return send_from_directory(FRONTEND_DIR, "index.html")


# ─────────────────────────────────────────────
# DASHBOARD
# ─────────────────────────────────────────────

@app.before_request
def upgrade_schema():
    if request.path.startswith("/api/") and request.path != "/api/health":
        ensure_schema()


@app.route("/api/dashboard", methods=["GET"])
def dashboard():
    summary = models.get_dashboard_summary()
    chart_days = safe_int(request.args.get("days"), default=7, min_val=1, max_val=90)
    summary["sales_chart"] = models.get_sales_chart_data(chart_days)
    summary["top_products"] = models.get_top_selling_products(5)
    summary["category_stock"] = models.get_category_stock_value()
    if session.get("role", "owner") != "owner":
        summary.pop("month_profit", None)  # profit and stock value at cost are for owners
        summary["category_stock"] = []
    return success(summary)


# ─────────────────────────────────────────────
# CATEGORIES
# ─────────────────────────────────────────────

@app.route("/api/categories", methods=["GET"])
def list_categories():
    active_only = request.args.get("active_only", "true").lower() != "false"
    return success(models.get_all_categories(active_only))


@app.route("/api/categories", methods=["POST"])
def add_category():
    data = request.get_json(silent=True) or {}
    if not data.get("name"):
        return error("Category name is required")
    try:
        cat_id = models.create_category(data["name"], data.get("description"))
        return success({"id": cat_id}, "Category created", 201)
    except Exception as e:
        if getattr(e, "pgcode", None) == "23505":
            return error("A category with this name already exists")
        return error(db_error_message(e))


@app.route("/api/categories/<int:category_id>", methods=["PUT"])
def update_category(category_id):
    data = request.get_json(silent=True) or {}
    if not data.get("name"):
        return error("Category name is required")
    if not models.get_category_by_id(category_id):
        return error("Category not found", 404)
    try:
        models.update_category(category_id, data["name"], data.get("description"), data.get("is_active", True))
        return success(message="Category updated successfully")
    except Exception as e:
        if getattr(e, "pgcode", None) == "23505":
            return error("A category with this name already exists")
        return error(db_error_message(e))


@app.route("/api/categories/<int:category_id>", methods=["DELETE"])
def remove_category(category_id):
    if not models.get_category_by_id(category_id):
        return error("Category not found", 404)
    in_use = execute_query("SELECT COUNT(*) FROM products WHERE category_id = %s AND is_active", (category_id,))
    if in_use:
        return error(f"{in_use} products still use this category. Move them to another category first.")
    models.delete_category(category_id)
    return success(message="Category deactivated")


# ─────────────────────────────────────────────
# SUPPLIERS
# ─────────────────────────────────────────────

@app.route("/api/suppliers", methods=["GET"])
def list_suppliers():
    active_only = request.args.get("active_only", "true").lower() != "false"
    return success(models.get_all_suppliers(active_only))


@app.route("/api/suppliers/<int:supplier_id>", methods=["GET"])
def get_supplier(supplier_id):
    supplier = models.get_supplier_by_id(supplier_id)
    if not supplier:
        return error("Supplier not found", 404)
    return success(supplier)


@app.route("/api/suppliers", methods=["POST"])
def add_supplier():
    data = request.get_json(silent=True) or {}
    if not data:
        return error("Request body is required")
    if not data.get("name"):
        return error("Supplier name is required")
    if not data.get("email"):
        return error("Supplier email is required")
    try:
        supplier_id = models.create_supplier(data)
        return success({"id": supplier_id}, "Supplier added successfully", 201)
    except Exception as e:
        if getattr(e, "pgcode", None) == "23505":  # unique_violation
            return error("A supplier with this email already exists")
        return error(db_error_message(e))


@app.route("/api/suppliers/<int:supplier_id>", methods=["PUT"])
def update_supplier(supplier_id):
    data = request.get_json(silent=True) or {}
    if not data:
        return error("Request body is required")
    if not data.get("name"):
        return error("Supplier name is required")
    if not data.get("email"):
        return error("Supplier email is required")
    if not models.get_supplier_by_id(supplier_id):
        return error("Supplier not found", 404)
    try:
        models.update_supplier(supplier_id, data)
        return success(message="Supplier updated successfully")
    except Exception as e:
        if getattr(e, "pgcode", None) == "23505":
            return error("A supplier with this email already exists")
        return error(db_error_message(e))


@app.route("/api/suppliers/<int:supplier_id>", methods=["DELETE"])
def remove_supplier(supplier_id):
    if not models.get_supplier_by_id(supplier_id):
        return error("Supplier not found", 404)
    models.delete_supplier(supplier_id)
    return success(message="Supplier deactivated")


# ─────────────────────────────────────────────
# PRODUCTS
# ─────────────────────────────────────────────

@app.route("/api/products", methods=["GET"])
def list_products():
    page, per_page = paginate_args()
    search = request.args.get("search")
    category_id = request.args.get("category_id", type=int)
    low_stock = request.args.get("low_stock", "false").lower() == "true"
    result = models.get_all_products(page, per_page, search, category_id, low_stock)
    return success(result)


@app.route("/api/products/<int:product_id>", methods=["GET"])
def get_product(product_id):
    product = models.get_product_by_id(product_id)
    if not product:
        return error("Product not found", 404)
    return success(product)


@app.route("/api/products", methods=["POST"])
def add_product():
    data = request.get_json(silent=True) or {}
    if not data:
        return error("Request body is required")

    required = ["name", "sku", "unit_price", "selling_price"]
    missing = [f for f in required if not data.get(f) and data.get(f) != 0]
    if missing:
        return error(f"Missing required fields: {', '.join(missing)}")

    try:
        data["unit_price"] = to_number(data["unit_price"], "unit_price")
        data["selling_price"] = to_number(data["selling_price"], "selling_price")
        check_whole_fields(data)
        check_tax_fields(data)
        data["barcode"] = str(data.get("barcode") or "").strip() or None
    except ValueError as e:
        return error(str(e))

    try:
        product_id = models.create_product(data, created_by=session.get("username", "system"))
        return success({"id": product_id}, "Product created", 201)
    except Exception as e:
        if getattr(e, "pgcode", None) == "23505":  # unique_violation
            return error("A product with this SKU already exists")
        return error(db_error_message(e))


@app.route("/api/products/<int:product_id>", methods=["PUT"])
def update_product(product_id):
    data = request.get_json(silent=True) or {}
    if not data:
        return error("Request body is required")

    required = ["name", "unit_price", "selling_price"]
    missing = [f for f in required if not data.get(f) and data.get(f) != 0]
    if missing:
        return error(f"Missing required fields: {', '.join(missing)}")

    if not models.get_product_by_id(product_id):
        return error("Product not found", 404)

    try:
        data["unit_price"] = to_number(data["unit_price"], "unit_price")
        data["selling_price"] = to_number(data["selling_price"], "selling_price")
        check_whole_fields(data)
        check_tax_fields(data)
        data["barcode"] = str(data.get("barcode") or "").strip() or None
    except ValueError as e:
        return error(str(e))

    try:
        models.update_product(product_id, data)
        return success(message="Product updated successfully")
    except Exception as e:
        return error(db_error_message(e))


@app.route("/api/products/<int:product_id>/stock", methods=["PATCH"])
def adjust_stock(product_id):
    """Manually adjust stock (positive to add, negative to remove)."""
    data = request.get_json(silent=True) or {}
    if "quantity_change" not in data:
        return error("quantity_change is required")

    try:
        quantity_change = whole(data["quantity_change"], "quantity_change")
        cost = data.get("unit_cost")
        unit_cost = None if cost in (None, "") else to_number(cost, "unit_cost")
    except ValueError as e:
        return error(str(e))

    try:
        new_stock = models.adjust_stock(
            product_id,
            quantity_change,
            data.get("movement_type", "adjustment"),
            data.get("notes"),
            created_by=session.get("username", "system"),
            unit_cost=unit_cost,
        )
        return success({"new_stock": new_stock}, "Stock adjusted")
    except ValueError as e:
        return error(str(e))


@app.route("/api/products/<int:product_id>", methods=["DELETE"])
def remove_product(product_id):
    if not models.get_product_by_id(product_id):
        return error("Product not found", 404)
    models.delete_product(product_id)
    return success(message="Product deactivated")


@app.route("/api/products/<int:product_id>/movements", methods=["GET"])
def product_movements(product_id):
    if not models.get_product_by_id(product_id):
        return error("Product not found", 404)
    limit = safe_int(request.args.get("limit"), default=20, min_val=1, max_val=200)
    return success(models.get_stock_movements(product_id, limit))


@app.route("/api/stock-movements", methods=["GET"])
def all_movements():
    limit = safe_int(request.args.get("limit"), default=50, min_val=1, max_val=200)
    return success(models.get_stock_movements(limit=limit))


# ─────────────────────────────────────────────
# SALES
# ─────────────────────────────────────────────

@app.route("/api/sales", methods=["GET"])
def list_sales():
    page, per_page = paginate_args()
    search = request.args.get("search")
    return success(models.get_all_sales(page, per_page, search))


@app.route("/api/sales/<int:sale_id>", methods=["GET"])
def get_sale(sale_id):
    sale = models.get_sale_by_id(sale_id)
    if not sale:
        return error("Sale not found", 404)
    return success(sale)


@app.route("/api/sales", methods=["POST"])
def create_sale():
    data = request.get_json(silent=True) or {}
    if not data:
        return error("Request body is required")
    if not data.get("items") or not isinstance(data["items"], list):
        return error("At least one item is required")

    for item in data["items"]:
        if not isinstance(item, dict) or not item.get("product_id") or not item.get("quantity"):
            return error("Each item needs product_id and quantity")
        try:
            item["product_id"] = whole(item["product_id"], "product_id")
            item["quantity"] = whole(item["quantity"], "quantity")
        except ValueError as e:
            return error(str(e))
        if item["quantity"] <= 0:
            return error("Item quantity must be greater than zero")

    gstin = (data.get("customer_gstin") or "").strip().upper()
    if gstin and not GSTIN.fullmatch(gstin):
        return error("Customer GSTIN must be 15 characters, starting with the 2-digit state code")
    data["customer_gstin"] = gstin

    try:
        result = models.create_sale(data, data["items"], created_by=session.get("username", "system"))
        return success(result, "Sale recorded successfully", 201)
    except ValueError as e:
        return error(str(e))
    except Exception as e:
        return error(f"Failed to record sale: {db_error_message(e)}")


@app.route("/api/sales/<int:sale_id>/status", methods=["PATCH"])
def update_sale_status(sale_id):
    """Cancel or refund a sale. Restocks the items and logs the
    reversal as a stock movement — the schema already supported these
    statuses (see database/schema.sql) but nothing ever wrote them."""
    data = request.get_json(silent=True) or {}
    new_status = data.get("status")
    if new_status not in ("cancelled", "refunded"):
        return error("status must be 'cancelled' or 'refunded'")

    sale = models.get_sale_by_id(sale_id)
    if not sale:
        return error("Sale not found", 404)
    if sale["status"] in ("cancelled", "refunded"):
        return error(f"Sale is already {sale['status']}")

    try:
        user = session.get("username", "system")
        if new_status == "refunded":  # a refund returns everything still out, so it gets a credit note too
            left = [{"item_id": i["id"], "quantity": i["quantity"] - i["returned_qty"]}
                    for i in sale["items"] if i["quantity"] > i["returned_qty"]]
            models.return_items(sale_id, left, created_by=user)
        else:
            models.cancel_or_refund_sale(sale_id, new_status, created_by=user)
        return success(message=f"Sale marked as {new_status} and stock restored")
    except ValueError as e:
        return error(str(e))


# ─────────────────────────────────────────────
# ALERTS
# ─────────────────────────────────────────────

@app.route("/api/alerts", methods=["GET"])
def list_alerts():
    return success(models.get_active_alerts())


# ─────────────────────────────────────────────
# HEALTH CHECK
# ─────────────────────────────────────────────

@app.route("/api/settings", methods=["GET"])
def read_settings():
    return success(models.get_settings())


@app.route("/api/settings", methods=["PUT"])
def write_settings():
    data = request.get_json(silent=True) or {}
    gstin = str(data.get("business_gstin", "")).strip().upper()
    if gstin and not GSTIN.fullmatch(gstin):
        return error("GSTIN must be 15 characters, starting with the 2-digit state code")
    data["business_gstin"] = gstin
    models.save_settings(data)
    return success(models.get_settings(), "Business details saved")


@app.route("/api/sales/<int:sale_id>/return", methods=["POST"])
def return_sale_items(sale_id):
    data = request.get_json(silent=True) or {}
    try:
        items = [{"item_id": whole(i["item_id"], "item_id"), "quantity": whole(i["quantity"], "quantity")}
                 for i in data.get("items") or []]
        if any(i["quantity"] <= 0 for i in items):
            raise ValueError("Return quantities must be greater than zero")
        result = models.return_items(sale_id, items, created_by=session.get("username", "system"))
    except KeyError:
        return error("Each item needs item_id and quantity")
    except ValueError as e:
        return error(str(e))
    return success({"refund_amount": float(result["refund_amount"]), "status": result["status"],
                    "credit_note": result["credit_note"]}, "Return recorded")


@app.route("/api/sales/<int:sale_id>/credit-notes")
def sale_credit_notes(sale_id):
    sale = models.get_sale_by_id(sale_id)
    notes = execute_query("SELECT * FROM credit_notes WHERE sale_id = %s ORDER BY id", (sale_id,), fetch=True)
    if not sale or not notes:
        return error("No credit notes for this sale", 404)
    return render_credit_notes(sale, notes, models.get_settings())


@app.route("/api/sales/<int:sale_id>/invoice")
def sale_invoice(sale_id):
    sale = models.get_sale_by_id(sale_id)
    if not sale:
        return error("Sale not found", 404)
    return render_invoice(sale, models.get_settings(), compact=request.args.get("size") == "80")  # 80mm receipt paper


def csv_response(text, filename):
    return Response(text, mimetype="text/csv", headers={"Content-Disposition": f"attachment; filename={filename}"})


@app.route("/api/export/products.csv")
def export_products():
    return csv_response(csv_io.products_csv(), "products.csv")


@app.route("/api/export/sales.csv")
def export_sales():
    def day(key):
        return request.args.get(key) if re.fullmatch(r"\d{4}-\d{2}-\d{2}", request.args.get(key, "")) else None
    return csv_response(csv_io.sales_csv(day("from"), day("to")), "sales.csv")


@app.route("/api/import/products", methods=["POST"])
def import_products():
    rows, problems = csv_io.parse_products((request.get_json(silent=True) or {}).get("csv") or "")
    if problems:
        more = f"\n…and {len(problems) - 10} more" if len(problems) > 10 else ""
        return error("\n".join(problems[:10]) + more + "\nNothing was imported.")
    try:
        return success(models.import_products(rows, created_by=session.get("username", "system")), "Import finished")
    except ValueError as e:
        return error(f"{e}\nNothing was imported.")
    except Exception as e:
        return error(f"Import failed ({db_error_message(e)}). Nothing was imported.")


@app.after_request
def hide_costs_from_staff(response):
    """Staff see what things sell for, not what they cost."""
    if session.get("role", "owner") == "owner" or not response.is_json:
        return response
    drop = {"unit_cost", "cost_price"} | ({"unit_price"} if request.path.startswith("/api/products") else set())

    def clean(x):
        if isinstance(x, dict):
            return {k: clean(v) for k, v in x.items() if k not in drop}
        return [clean(v) for v in x] if isinstance(x, list) else x

    response.set_data(json.dumps(clean(response.get_json())))
    return response


@app.route("/api/reorder")
def reorder_list():
    return success(models.get_reorder_list())


@app.route("/api/reports/summary")
def report_summary():
    def day(key):
        return request.args.get(key) if re.fullmatch(r"\d{4}-\d{2}-\d{2}", request.args.get(key, "")) else None
    return success(models.get_report(day("from"), day("to")))


@app.route("/api/health", methods=["GET"])
def health():
    """Actually checks the database, not just that the process is up —
    the previous version returned "healthy" even with DATABASE_URL
    missing or the DB unreachable, which defeats the point of a health
    check."""
    try:
        conn = get_connection()
        cur = conn.cursor()
        cur.execute("SELECT 1")
        cur.close()
        conn.close()
        return success({"status": "running", "database": "connected"}, "API is healthy")
    except Exception as e:
        return jsonify({
            "success": False,
            "message": "API is running but the database is unreachable",
            "data": {"status": "running", "database": "disconnected"},
        }), 503


# ─────────────────────────────────────────────
# ENTRY POINT
# ─────────────────────────────────────────────

if __name__ == "__main__":
    app.run(host="0.0.0.0", port=5000, debug=Config.DEBUG)
