"""CSV export and import (products and sales)."""
import csv
import io
import re

from database import execute_query

HEADERS = ["sku", "name", "barcode", "category", "supplier", "unit_price", "selling_price", "quantity_in_stock",
           "reorder_level", "reorder_quantity", "unit", "hsn_code", "gst_rate"]

# The column names people really use, mapped to ours (our own names work too).
ALIASES = {
    "sku": ("sku", "code", "item code"), "name": ("name", "product", "product name", "item"),
    "barcode": ("barcode", "ean", "upc"), "category": ("category",), "supplier": ("supplier", "vendor"),
    "unit_price": ("unit price", "cost", "cost price", "purchase price"),
    "selling_price": ("selling price", "price", "mrp", "sale price"),
    "quantity_in_stock": ("quantity in stock", "stock", "quantity", "qty", "opening stock"),
    "reorder_level": ("reorder level", "min stock"), "reorder_quantity": ("reorder quantity", "reorder qty"),
    "unit": ("unit", "uom"), "hsn_code": ("hsn code", "hsn"), "gst_rate": ("gst rate", "gst", "gst %", "tax %"),
}
LOOKUP = {alias: field for field, names in ALIASES.items() for alias in names}
MAX_ROWS = 2000


def _safe(value):
    """Stops a spreadsheet from running a cell like =HYPERLINK(...) typed into a product name."""
    if value is None:
        return ""
    if isinstance(value, str) and value[:1] in ("=", "+", "-", "@", "\t", "\r"):
        return "'" + value
    return value


def to_csv(header, rows):
    out = io.StringIO()
    writer = csv.writer(out)
    writer.writerow(header)
    for row in rows:
        writer.writerow([_safe(v) for v in row])
    return "\ufeff" + out.getvalue()  # the BOM lets Excel read ₹ and accents correctly


def products_csv():
    rows = execute_query(
        """SELECT p.sku, p.name, p.barcode, c.name AS category, s.name AS supplier, p.unit_price, p.selling_price,
                  p.quantity_in_stock, p.reorder_level, p.reorder_quantity, p.unit, p.hsn_code, p.gst_rate
           FROM products p LEFT JOIN categories c ON c.id = p.category_id
           LEFT JOIN suppliers s ON s.id = p.supplier_id
           WHERE p.is_active ORDER BY p.name""", fetch=True)
    return to_csv(HEADERS, ([r[h] for h in HEADERS] for r in rows))


def sales_csv(date_from=None, date_to=None):
    """One row per sold item. Dates are Indian dates; sale_discount and sale_total repeat on every line of a sale."""
    day = "DATE(s.created_at + INTERVAL '330 minutes')"
    rows = execute_query(
        f"""SELECT s.invoice_number, TO_CHAR(s.created_at + INTERVAL '330 minutes', 'YYYY-MM-DD HH24:MI') AS date,
                   s.customer_name, s.customer_gstin, s.status, s.payment_method, s.created_by AS sold_by,
                   p.sku, p.name AS product, si.quantity, si.unit_price AS price_incl_gst, si.hsn_code,
                   si.gst_rate, si.cost_price, si.returned_qty, s.discount AS sale_discount, s.final_amount AS sale_total,
                   s.returned_amount AS sale_returned
            FROM sales s JOIN sale_items si ON si.sale_id = s.id JOIN products p ON p.id = si.product_id
            WHERE (%s::date IS NULL OR {day} >= %s::date) AND (%s::date IS NULL OR {day} <= %s::date)
            ORDER BY s.created_at, s.id, si.id""",
        (date_from, date_from, date_to, date_to), fetch=True)
    header = list(rows[0]) if rows else ["invoice_number", "date", "customer_name"]
    return to_csv(header, (list(r.values()) for r in rows))


def _number(text, label, line, problems, whole=False, hi=None):
    cleaned = re.sub(r"(?i)rs\.?|[₹,%\s]", "", text)  # "₹1,299" and "18%" are fine
    try:
        n = float(cleaned)
    except ValueError:
        problems.append(f"Row {line}: {label} must be a number (got '{text}')")
        return None
    if n < 0 or (hi is not None and n > hi) or (whole and not n.is_integer()):
        problems.append(f"Row {line}: {label} must be a {'whole ' if whole else ''}number"
                        f" from 0{f' to {hi}' if hi else ' up'}")
        return None
    return int(n) if whole else n


def parse_products(text):
    """Returns (rows, problems). Only columns present in the file are used, so a
    file with just sku, name and price changes nothing else."""
    text = text.lstrip("\ufeff")
    try:
        dialect = csv.Sniffer().sniff(text[:2000], delimiters=",;\t")
    except csv.Error:
        dialect = csv.excel
    reader = csv.reader(io.StringIO(text), dialect)
    lines = [(reader.line_num, r) for r in reader if any(c.strip() for c in r)]
    if not lines:
        return [], ["The file is empty"]
    cols = {}
    for i, h in enumerate(lines[0][1]):
        field = LOOKUP.get(re.sub(r"[\s_]+", " ", h.strip().lower()))
        if field and field not in cols:
            cols[field] = i
    if "sku" not in cols or "name" not in cols:
        return [], ["The first row must have 'sku' and 'name' columns (export your products to see the format)"]
    if len(lines) - 1 > MAX_ROWS:
        return [], [f"Import at most {MAX_ROWS} products at a time"]

    rows, problems, seen = [], [], set()
    for line, cells in lines[1:]:
        get = lambda f: cells[cols[f]].strip() if f in cols and cols[f] < len(cells) else ""
        row = {"line": line, "sku": get("sku"), "name": get("name")}
        if not row["sku"] or not row["name"]:
            problems.append(f"Row {line}: sku and name are required")
            continue
        if len(row["sku"]) > 80 or len(row["name"]) > 200:
            problems.append(f"Row {line}: sku or name is too long")
        if row["sku"].lower() in seen:
            problems.append(f"Row {line}: SKU {row['sku']} appears twice in the file")
        seen.add(row["sku"].lower())
        for field, label, whole, hi in (("unit_price", "cost", False, None), ("selling_price", "selling price", False, None),
                                        ("quantity_in_stock", "stock", True, None), ("reorder_level", "reorder level", True, None),
                                        ("reorder_quantity", "reorder quantity", True, None), ("gst_rate", "GST rate", False, 50)):
            if get(field):
                value = _number(get(field), label, line, problems, whole, hi)
                if value is not None:
                    row[field] = value
        if get("hsn_code"):
            if re.fullmatch(r"\d{4,8}", get("hsn_code")):
                row["hsn_code"] = get("hsn_code")
            else:
                problems.append(f"Row {line}: HSN code must be 4 to 8 digits")
        for field, longest in (("unit", 30), ("barcode", 40), ("category", 100), ("supplier", 200)):
            if get(field):
                if len(get(field)) > longest:
                    problems.append(f"Row {line}: {field} is too long")
                row[field] = get(field)
        rows.append(row)
    return rows, problems
