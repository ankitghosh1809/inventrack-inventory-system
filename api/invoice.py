"""Printable GST tax invoice. Prices in this app include GST, so tax is split out of them."""
from datetime import timedelta
from decimal import Decimal, ROUND_HALF_UP
from html import escape


def _q(x):
    return Decimal(x).quantize(Decimal("0.01"), ROUND_HALF_UP)


def _m(x):
    return f"{_q(x):,.2f}"


COMPACT_CSS = ('@page{size:80mm auto;margin:3mm}body{max-width:72mm;font-size:12px;margin:0 auto}'
               'table:not(.tot) :is(th,td):is(:nth-child(2),:nth-child(5)){display:none}'
               '.top{display:block}.top .r{text-align:left}.tot{width:100%}')


def render_invoice(sale, biz, compact=False):
    shop_state = biz["business_gstin"][:2]
    cust = sale.get("customer_gstin") or ""
    interstate = bool(cust and shop_state and cust[:2] != shop_state)  # other state: IGST
    total = sale["total_amount"]
    keep = (total - sale["discount"]) / total if total else Decimal(1)  # discount is spread over the lines
    rows, taxable, tax = [], Decimal(0), Decimal(0)
    for i in sale["items"]:
        paid = _q(i["total_price"] * keep)
        base = _q(paid / (1 + i["gst_rate"] / 100))
        taxable, tax = taxable + base, tax + paid - base
        rows.append(
            f"<tr><td>{escape(i['product_name'])}</td><td>{escape(i['hsn_code'] or '')}</td>"
            f"<td class=r>{i['quantity']}</td><td class=r>{_m(i['unit_price'])}</td>"
            f"<td class=r>{_m(base)}</td><td class=r>{i['gst_rate'].normalize():f}%</td></tr>"
        )
    half = _q(tax / 2)
    split = (f"<tr><td>IGST</td><td class=r>{_m(tax)}</td></tr>" if interstate else
             f"<tr><td>CGST</td><td class=r>{_m(half)}</td></tr><tr><td>SGST</td><td class=r>{_m(tax - half)}</td></tr>")
    round_off = sale["final_amount"] - (taxable + tax)
    when = (sale["created_at"] + timedelta(hours=5, minutes=30)).strftime("%d %b %Y, %I:%M %p")
    void = "" if sale["status"] == "completed" else f"<p class=void>{escape(sale['status']).upper()}</p>"
    gstin = f"GSTIN: {escape(biz['business_gstin'])}" if biz["business_gstin"] else ""
    return f"""<!doctype html><meta charset=utf-8><title>{escape(sale['invoice_number'])}</title>
<style>body{{font:14px system-ui,sans-serif;max-width:760px;margin:24px auto;padding:0 16px;color:#111}}
table{{width:100%;border-collapse:collapse;margin:14px 0}}th,td{{padding:6px 8px;border-bottom:1px solid #ddd;text-align:left}}
.r{{text-align:right}}.tot{{width:260px;margin-left:auto}}.void{{color:#b00;font-size:28px;font-weight:700;margin:0}}
h1{{margin:0;font-size:22px}}.top{{display:flex;justify-content:space-between;gap:16px}}small{{color:#555}}
{COMPACT_CSS if compact else ''}@media print{{button{{display:none}}}}</style>
<button onclick="window.print()">Print / Save as PDF</button>
<div class=top><div><h1>{escape(biz['business_name'] or 'Your Business')}</h1>
<small>{escape(biz['business_address'])}<br>{escape(biz['business_phone'])}<br>{gstin}</small></div>
<div class=r><h1>{'TAX INVOICE' if biz['business_gstin'] else 'INVOICE'}</h1>{void}
<small>No: <b>{escape(sale['invoice_number'])}</b><br>{when}</small></div></div>
<p><b>Bill to:</b> {escape(sale['customer_name'] or 'Walk-in Customer')}
{('<br><small>GSTIN: ' + escape(cust) + '</small>') if cust else ''}</p>
<table><tr><th>Item</th><th>HSN</th><th class=r>Qty</th><th class=r>Price (incl. GST)</th><th class=r>Taxable value</th><th class=r>GST</th></tr>{''.join(rows)}</table>
<table class=tot><tr><td>Taxable value</td><td class=r>{_m(taxable)}</td></tr>{split}
{f"<tr><td>Round off</td><td class=r>{_m(round_off)}</td></tr>" if abs(round_off) >= Decimal('0.01') else ''}
<tr><td><b>Total</b></td><td class=r><b>₹{_m(sale['final_amount'])}</b></td></tr></table>
{f"<small>Discount of ₹{_m(sale['discount'])} is already deducted from the taxable value.</small>" if sale['discount'] else ''}
{f"<p><small>₹{_m(sale['returned_amount'])} refunded for returned items.</small></p>" if sale['returned_amount'] else ''}
<p><small>Payment: {escape(sale['payment_method'])}. Prices include GST.</small></p>"""


def render_credit_notes(sale, notes, biz):
    """One printable page holding every credit note issued against a sale."""
    shop_state, cust = biz["business_gstin"][:2], sale.get("customer_gstin") or ""
    interstate = bool(cust and shop_state and cust[:2] != shop_state)
    keep = (sale["total_amount"] - sale["discount"]) / sale["total_amount"] if sale["total_amount"] else Decimal(1)
    lines = {i["id"]: i for i in sale["items"]}
    ist = timedelta(hours=5, minutes=30)
    sections = []
    for note in notes:
        rows, taxable, tax = [], Decimal(0), Decimal(0)
        for part in note["items"]:
            item = lines[part["item_id"]]
            paid = _q(part["quantity"] * item["unit_price"] * keep)
            base = _q(paid / (1 + item["gst_rate"] / 100))
            taxable, tax = taxable + base, tax + paid - base
            rows.append(f"<tr><td>{escape(item['product_name'])}</td><td>{escape(item['hsn_code'] or '')}</td>"
                        f"<td class=r>{part['quantity']}</td><td class=r>{_m(base)}</td>"
                        f"<td class=r>{item['gst_rate'].normalize():f}%</td></tr>")
        half = _q(tax / 2)
        split = (f"<tr><td>IGST</td><td class=r>{_m(tax)}</td></tr>" if interstate else
                 f"<tr><td>CGST</td><td class=r>{_m(half)}</td></tr><tr><td>SGST</td><td class=r>{_m(tax - half)}</td></tr>")
        round_off = note["refund_amount"] - (taxable + tax)
        sections.append(f"""<section><div class=top><div><h1>{escape(biz['business_name'] or 'Your Business')}</h1>
<small>{escape(biz['business_address'])}<br>{escape(biz['business_phone'])}<br>{('GSTIN: ' + escape(biz['business_gstin'])) if biz['business_gstin'] else ''}</small></div>
<div class=r><h1>CREDIT NOTE</h1><small>No: <b>{escape(note['note_number'])}</b><br>{(note['created_at'] + ist).strftime('%d %b %Y')}</small></div></div>
<p><b>Customer:</b> {escape(sale['customer_name'] or 'Walk-in Customer')}{(' (GSTIN ' + escape(cust) + ')') if cust else ''}<br>
<small>Against invoice {escape(sale['invoice_number'])} dated {(sale['created_at'] + ist).strftime('%d %b %Y')}</small></p>
<table><tr><th>Item returned</th><th>HSN</th><th class=r>Qty</th><th class=r>Taxable value</th><th class=r>GST</th></tr>{''.join(rows)}</table>
<table class=tot><tr><td>Taxable value</td><td class=r>{_m(taxable)}</td></tr>{split}
{f"<tr><td>Round off</td><td class=r>{_m(round_off)}</td></tr>" if abs(round_off) >= Decimal('0.01') else ''}
<tr><td><b>Total refunded</b></td><td class=r><b>₹{_m(note['refund_amount'])}</b></td></tr></table></section>""")
    return f"""<!doctype html><meta charset=utf-8><title>Credit note {escape(sale['invoice_number'])}</title>
<style>body{{font:14px system-ui,sans-serif;max-width:760px;margin:24px auto;padding:0 16px;color:#111}}
table{{width:100%;border-collapse:collapse;margin:14px 0}}th,td{{padding:6px 8px;border-bottom:1px solid #ddd;text-align:left}}
.r{{text-align:right}}.tot{{width:260px;margin-left:auto}}h1{{margin:0;font-size:22px}}small{{color:#555}}
.top{{display:flex;justify-content:space-between;gap:16px}}section{{page-break-after:always}}@media print{{button{{display:none}}}}</style>
<button onclick="window.print()">Print / Save as PDF</button>{''.join(sections)}"""
