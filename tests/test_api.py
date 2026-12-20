"""TEST_DATABASE_URL=<throwaway db with schema.sql loaded> python -m unittest discover tests"""
import os
import sys
import unittest

URL = os.environ.get("TEST_DATABASE_URL")
if URL:
    os.environ.update(DATABASE_URL=URL, SECRET_KEY="test", ADMIN_USERNAME="admin", ADMIN_PASSWORD="test")
    sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "api"))
    from app import app


@unittest.skipUnless(URL, "set TEST_DATABASE_URL")
class ApiTest(unittest.TestCase):
    def setUp(self):
        self.c = app.test_client()
        self.c.post("/api/auth/login", json={"username": "admin", "password": "test"})

    def stock(self, pid):
        return self.c.get(f"/api/products/{pid}").json["data"]["quantity_in_stock"]

    def sell(self, qty, **extra):
        item = {"product_id": 1, "quantity": qty, "unit_price": 1}
        return self.c.post("/api/sales", json={"items": [item], **extra})

    def test_login_required(self):
        self.assertEqual(app.test_client().get("/api/sales").status_code, 401)

    def test_sale_uses_database_price_and_cancel_restocks(self):
        before = self.stock(1)
        sale = self.sell(2).json["data"]
        self.assertEqual(float(sale["final_amount"]), 1198.0)
        self.c.patch(f"/api/sales/{sale['sale_id']}/status", json={"status": "cancelled"})
        self.assertEqual(self.stock(1), before)

    def test_bad_sales_are_rejected(self):
        before = self.stock(1)
        for response in (self.sell(1.9), self.sell(1, discount=-5), self.sell(1, discount=999999)):
            self.assertEqual(response.status_code, 400)
        self.assertEqual(self.stock(1), before)

    def test_fractional_opening_stock_is_rejected(self):
        product = {"name": "X", "sku": "FRAC-1", "unit_price": 1, "selling_price": 2, "quantity_in_stock": 1.9}
        self.assertEqual(self.c.post("/api/products", json=product).status_code, 400)

    def test_receiving_stock_averages_cost_and_profit_uses_it(self):
        product = self.c.get("/api/products/1").json["data"]
        held, cost = product["quantity_in_stock"], float(product["unit_price"])
        self.c.patch("/api/products/1/stock", json={"quantity_change": held, "movement_type": "purchase", "unit_cost": cost + 100})
        self.assertAlmostEqual(float(self.c.get("/api/products/1").json["data"]["unit_price"]), cost + 50, places=1)
        before = self.c.get("/api/dashboard").json["data"]["month_profit"]
        self.sell(1)
        after = self.c.get("/api/dashboard").json["data"]["month_profit"]
        self.assertAlmostEqual(after - before, 599 - (cost + 50), places=1)

    def test_gst_invoice_numbers_and_tax_split(self):
        p = self.c.get("/api/products/1").json["data"]
        self.c.put("/api/products/1", json={"name": p["name"], "unit_price": float(p["unit_price"]),
                                            "selling_price": 599, "gst_rate": 18, "hsn_code": "8471"})
        self.c.put("/api/settings", json={"business_name": "Test Shop", "business_gstin": "27ABCDE1234F1Z5"})
        same = self.sell(1, customer_gstin="27ABCDE1234F1Z5").json["data"]
        other = self.sell(1, customer_gstin="29ABCDE1234F1Z5").json["data"]
        self.assertRegex(same["invoice_number"], r"^INV/\d\d-\d\d/\d{6}$")
        self.assertEqual(len(same["invoice_number"]), 16)
        self.assertEqual(int(other["invoice_number"][-6:]), int(same["invoice_number"][-6:]) + 1)
        page = self.c.get(f"/api/sales/{same['sale_id']}/invoice").get_data(as_text=True)
        self.assertTrue("CGST" in page and "SGST" in page and "507.63" in page and "Test Shop" in page)
        self.assertIn("IGST", self.c.get(f"/api/sales/{other['sale_id']}/invoice").get_data(as_text=True))
        self.assertEqual(self.sell(1, customer_gstin="BAD").status_code, 400)

    def test_staff_can_sell_but_not_manage(self):
        name = f"Riya{os.getpid()}"
        self.c.post("/api/users", json={"username": name, "password": "secret1", "role": "staff"})
        staff = app.test_client()
        self.assertEqual(staff.post("/api/auth/login", json={"username": name.lower(), "password": "secret1"}).status_code, 200)
        self.assertNotIn("month_profit", staff.get("/api/dashboard").json["data"])
        shown = staff.get("/api/products").json["data"]["products"][0]
        self.assertTrue("selling_price" in shown and "unit_price" not in shown)  # price yes, cost no
        self.assertIn("unit_price", self.c.get("/api/products").json["data"]["products"][0])
        sale = staff.post("/api/sales", json={"items": [{"product_id": 1, "quantity": 1}]})
        self.assertEqual(sale.status_code, 201)
        for call in (staff.delete("/api/products/2"), staff.get("/api/users"), staff.get("/api/export/products.csv"), staff.get("/api/reports/summary"), staff.put("/api/settings", json={}),
                     staff.patch("/api/products/2/stock", json={"quantity_change": 1})):
            self.assertEqual(call.status_code, 403)
        self.assertEqual(self.c.get(f"/api/sales/{sale.json['data']['sale_id']}").json["data"]["created_by"], name)
        uid = [u for u in self.c.get("/api/users").json["data"] if u["username"] == name][0]["id"]
        self.c.patch(f"/api/users/{uid}", json={"is_active": False})
        self.assertEqual(staff.get("/api/products").status_code, 401)

    def test_csv_import_and_export(self):
        tag = os.getpid()
        text = f"sku,name,category,Price,cost,qty,gst\nCSV-{tag}-1,=Evil Pen,Cat {tag},\"₹1,299\",800,5,18%\nCSV-{tag}-2,Plain,,50,20,0,0\n"
        done = self.c.post("/api/import/products", json={"csv": text})
        self.assertEqual((done.status_code, done.json["data"]["created"]), (200, 2))
        exported = self.c.get("/api/export/products.csv").get_data(as_text=True)
        self.assertIn(f"CSV-{tag}-1", exported)
        self.assertIn("'=Evil Pen", exported)  # a formula typed as a name is defused
        again = self.c.post("/api/import/products", json={"csv": f"sku,name,selling_price\nCSV-{tag}-1,Renamed,1500\n"})
        self.assertEqual(again.json["data"]["updated"], 1)
        item = self.c.get(f"/api/products?search=CSV-{tag}-1").json["data"]["products"][0]
        self.assertEqual((item["name"], float(item["selling_price"]), item["quantity_in_stock"]), ("Renamed", 1500.0, 5))
        bad = self.c.post("/api/import/products", json={"csv": f"sku,name,selling_price\nOK-{tag},Fine,10\nBAD-{tag},Broken,abc\n"})
        self.assertEqual(bad.status_code, 400)
        self.assertIn("Row 3", bad.json["message"])
        self.assertEqual(self.c.get(f"/api/products?search=OK-{tag}").json["data"]["products"], [])
        self.assertEqual(self.c.get("/api/export/sales.csv?from=2020-01-01").status_code, 200)

    def test_part_return_restocks_and_adjusts_revenue(self):
        month = lambda: self.c.get("/api/dashboard").json["data"]["month_revenue"]
        start, stock = month(), self.stock(1)
        sale = self.c.post("/api/sales", json={"items": [{"product_id": 1, "quantity": 3}]}).json["data"]
        sale_id = sale["sale_id"]
        item_id = self.c.get(f"/api/sales/{sale_id}").json["data"]["items"][0]["id"]
        self.assertAlmostEqual(month() - start, 1797, places=1)
        back = self.c.post(f"/api/sales/{sale_id}/return", json={"items": [{"item_id": item_id, "quantity": 1}]})
        self.assertEqual((back.status_code, back.json["data"]["refund_amount"]), (200, 599.0))
        self.assertEqual(self.stock(1), stock - 2)
        self.assertAlmostEqual(month() - start, 1198, places=1)
        self.assertEqual(self.c.post(f"/api/sales/{sale_id}/return", json={"items": [{"item_id": item_id, "quantity": 3}]}).status_code, 400)
        self.c.patch(f"/api/sales/{sale_id}/status", json={"status": "cancelled"})  # restocks only the 2 still out
        self.assertEqual(self.stock(1), stock)

    def test_categories_show_counts_and_protect_used_ones(self):
        used = next(c for c in self.c.get("/api/categories").json["data"] if c["product_count"] > 0)
        self.assertEqual(self.c.delete(f"/api/categories/{used['id']}").status_code, 400)
        name = f"Temp {os.getpid()}"
        self.c.post("/api/categories", json={"name": name})
        empty = next(c for c in self.c.get("/api/categories").json["data"] if c["name"] == name)
        self.assertEqual(self.c.delete(f"/api/categories/{empty['id']}").status_code, 200)

    def test_credit_notes_for_returns_and_refunds(self):
        sale = self.c.post("/api/sales", json={"items": [{"product_id": 1, "quantity": 2}]}).json["data"]
        sale_id = sale["sale_id"]
        item_id = self.c.get(f"/api/sales/{sale_id}").json["data"]["items"][0]["id"]
        back = self.c.post(f"/api/sales/{sale_id}/return", json={"items": [{"item_id": item_id, "quantity": 1}]}).json["data"]
        self.assertRegex(back["credit_note"], r"^CN/\d\d-\d\d/\d{6}$")
        page = self.c.get(f"/api/sales/{sale_id}/credit-notes").get_data(as_text=True)
        self.assertTrue(back["credit_note"] in page and "CREDIT NOTE" in page)
        self.c.patch(f"/api/sales/{sale_id}/status", json={"status": "refunded"})  # refund = return the rest, new credit note
        done = self.c.get(f"/api/sales/{sale_id}").json["data"]
        self.assertEqual((done["status"], float(done["returned_amount"])), ("refunded", 1198.0))
        self.assertEqual(self.c.get(f"/api/sales/{sale_id}/credit-notes").get_data(as_text=True).count("CREDIT NOTE"), 2)

    def test_login_locks_after_repeated_failures(self):
        ip, bot, ghost = {"X-Forwarded-For": f"203.0.113.{os.getpid() % 250}"}, app.test_client(), f"ghost{os.getpid()}"
        for _ in range(8):
            self.assertEqual(bot.post("/api/auth/login", json={"username": ghost, "password": "x"}, headers=ip).status_code, 401)
        right = bot.post("/api/auth/login", json={"username": "admin", "password": "test"}, headers=ip)
        self.assertEqual(right.status_code, 429)  # locked, even with the right password

    def test_barcodes_are_searchable_and_unique(self):
        code = f"89{os.getpid():011d}"
        base = {"name": f"Scan Me {code}", "unit_price": 1, "selling_price": 2}
        self.assertIn(self.c.post("/api/products", json={**base, "sku": f"BC-{code}", "barcode": code}).status_code, (200, 201))
        found = self.c.get(f"/api/products?search={code}").json["data"]["products"]
        self.assertEqual([p["barcode"] for p in found], [code])
        again = self.c.post("/api/products", json={**base, "sku": f"BC2-{code}", "barcode": code})
        self.assertEqual(again.status_code, 400)

    def test_reorder_list_matches_low_stock(self):
        groups = self.c.get("/api/reorder").json["data"]
        listed = {i["sku"] for g in groups for i in g["items"]}
        self.assertTrue(listed and all(g["items"] for g in groups))
        self.assertEqual(listed, {a["sku"] for a in self.c.get("/api/alerts").json["data"]})

    def test_report_totals_payments_and_gst(self):
        before = self.c.get("/api/reports/summary").json["data"]
        self.sell(2)  # a cash sale
        after = self.c.get("/api/reports/summary").json["data"]
        self.assertEqual(after["sales_count"], before["sales_count"] + 1)
        self.assertAlmostEqual(after["net_sales"] - before["net_sales"], 1198, places=1)
        self.assertTrue(any(p["method"] == "cash" for p in after["by_payment"]) and after["gst"])
        self.assertEqual(app.test_client().get("/api/reports/summary").status_code, 401)

    def test_receipt_is_the_compact_invoice(self):
        sale = self.sell(1).json["data"]["sale_id"]
        self.assertIn("80mm", self.c.get(f"/api/sales/{sale}/invoice?size=80").get_data(as_text=True))
        self.assertNotIn("80mm", self.c.get(f"/api/sales/{sale}/invoice").get_data(as_text=True))

    def test_damage_removes_stock(self):
        before = self.stock(4)
        self.c.patch("/api/products/4/stock", json={"quantity_change": 5, "movement_type": "damage"})
        self.assertEqual(self.stock(4), before - 5)

    def test_dashboard_alerts_and_readding_a_supplier(self):
        data = self.c.get("/api/dashboard").json["data"]
        self.assertGreater(data["alert_count"], 0)
        self.assertEqual(data["alert_count"], len(self.c.get("/api/alerts").json["data"]))
        self.c.delete("/api/suppliers/3")
        supplier = {"name": "FurniturePlus", "email": "amit@furnitureplus.in"}
        self.assertEqual(self.c.post("/api/suppliers", json=supplier).status_code, 201)


if __name__ == "__main__":
    unittest.main()
