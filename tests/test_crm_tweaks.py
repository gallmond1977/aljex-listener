"""CRM tweaks (server side): who moved a customer, and the possible-duplicates warning."""

import base64
import json
import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

_tmp = tempfile.mkdtemp()
os.environ["DATABASE_PATH"] = os.path.join(_tmp, "t-tweaks.db")
os.environ["SYNC_USERNAME"] = "tester"
os.environ["SYNC_PASSWORD"] = "tester-pass"

import app as app_module  # noqa: E402
import crm  # noqa: E402

AUTH = {"Authorization": "Basic " + base64.b64encode(b"tester:tester-pass").decode()}


def put_customer(cid, name, address1="", city="", state=""):
    conn = app_module.get_db()
    conn.execute(
        """INSERT OR REPLACE INTO aljex_records (table_name, record_id, action, data_json, received_at)
           VALUES ('customers', ?, 'update', ?, '2026-12-01T00:00:00+00:00')""",
        (cid, json.dumps({"id": cid, "name": name, "address1": address1, "city": city, "state": state})),
    )
    conn.commit()
    conn.close()


class MovedByTest(unittest.TestCase):
    def setUp(self):
        self.client = app_module.app.test_client()

    def row(self, path, cid):
        return [x for x in self.client.get(path, headers=AUTH).get_json() if x["customer_id"] == cid][0]

    def test_dead_move_records_a_confirmed_mover(self):
        r = self.client.post("/dead-customers/997001", headers=AUTH,
                             json={"moved_by": "Melissa Herfendal", "mover_confirmed": True, "reason": "x"})
        self.assertEqual(r.get_json()["mover_confirmed"], 1)
        row = self.row("/dead-customers", "997001")
        self.assertEqual(row["moved_by"], "Melissa Herfendal")
        self.assertEqual(row["mover_confirmed"], 1)

    def test_rarely_ships_move_records_a_confirmed_mover(self):
        self.client.post("/rarely-ships/997002", headers=AUTH,
                         json={"moved_by": "Cody Davlin", "mover_confirmed": True})
        row = self.row("/rarely-ships", "997002")
        self.assertEqual(row["moved_by"], "Cody Davlin")
        self.assertEqual(row["mover_confirmed"], 1)

    def test_old_style_move_is_not_confirmed(self):
        # A page from before the fix filled in Bud Mealor and never said it was confirmed.
        self.client.post("/rarely-ships/997003", headers=AUTH, json={"moved_by": "Bud Mealor"})
        self.assertEqual(self.row("/rarely-ships", "997003")["mover_confirmed"], 0)

    def test_confirmed_move_needs_a_name(self):
        r = self.client.post("/dead-customers/997004", headers=AUTH, json={"mover_confirmed": True})
        self.assertEqual(r.status_code, 400)
        r = self.client.post("/rarely-ships/997004", headers=AUTH, json={"mover_confirmed": True, "moved_by": " "})
        self.assertEqual(r.status_code, 400)

    def test_rows_saved_before_the_column_existed_read_as_not_confirmed(self):
        conn = app_module.get_db()
        conn.execute("DROP TABLE IF EXISTS dead_customers")
        conn.execute("CREATE TABLE dead_customers (customer_id TEXT PRIMARY KEY, moved_by TEXT, moved_at TEXT, reason TEXT)")
        conn.execute("INSERT INTO dead_customers VALUES ('997005', 'BUD MEALOR', '2026-12-01T00:00:00+00:00', '')")
        conn.commit()
        conn.close()
        self.assertEqual(self.row("/dead-customers", "997005")["mover_confirmed"], 0)


class DuplicatesTest(unittest.TestCase):
    def setUp(self):
        self.client = app_module.app.test_client()
        conn = app_module.get_db()
        conn.execute("DELETE FROM aljex_records WHERE table_name = 'customers'")
        conn.commit()
        conn.close()

    def groups(self):
        return self.client.get("/customer-duplicates", headers=AUTH).get_json()

    def test_requires_auth(self):
        self.assertEqual(self.client.get("/customer-duplicates").status_code, 401)
        self.assertEqual(self.client.post("/customer-duplicates/check", json={}).status_code, 401)

    def test_name_ignores_inc_llc_and_punctuation(self):
        self.assertEqual(crm.normalize_customer_name("Acme Foods, Inc."), crm.normalize_customer_name("ACME  FOODS LLC"))
        self.assertEqual(crm.normalize_customer_name("A&B Co"), crm.normalize_customer_name("A and B"))

    def test_same_name_same_city_is_a_likely_duplicate(self):
        put_customer("1", "ACME FOODS INC", "1 MAIN ST", "COLUMBUS", "GA")
        put_customer("2", "Acme Foods", "9 OTHER RD", "Columbus", "GA")
        put_customer("3", "Totally Different", "5 ELM", "COLUMBUS", "GA")
        data = self.groups()
        self.assertEqual(data["count"], 1)
        g = data["groups"][0]
        self.assertEqual(g["tier"], "likely")
        self.assertEqual([c["id"] for c in g["customers"]], ["1", "2"])
        self.assertIn("name_city", g["reasons"])

    def test_same_street_address_matches_even_with_different_names(self):
        put_customer("1", "ALPHA CO", "100 North Industrial Boulevard", "MACON", "GA")
        put_customer("2", "BETA CO", "100 N INDUSTRIAL BLVD.", "macon", "ga")
        g = self.groups()["groups"]
        self.assertEqual(len(g), 1)
        self.assertEqual(g[0]["reasons"], ["address"])

    def test_same_address_in_a_different_city_is_not_a_match(self):
        put_customer("1", "ALPHA CO", "100 MAIN ST", "MACON", "GA")
        put_customer("2", "BETA CO", "100 MAIN ST", "ATLANTA", "GA")
        self.assertEqual(self.groups()["groups"], [])

    def test_po_boxes_are_ignored(self):
        put_customer("1", "ALPHA CO", "PO BOX 9349", "LOUISVILLE", "KY")
        put_customer("2", "BETA CO", "P.O. BOX 9349", "LOUISVILLE", "KY")
        self.assertEqual(self.groups()["groups"], [])

    def test_same_name_in_different_cities_is_listed_apart_as_branches(self):
        put_customer("1", "JOB SITE", "1 A ST", "COLUMBUS", "GA")
        put_customer("2", "JOB SITE", "2 B ST", "DOTHAN", "AL")
        data = self.groups()
        self.assertEqual(data["count"], 0)
        self.assertEqual(data["branch_name_count"], 1)
        self.assertEqual(data["groups"][0]["tier"], "branches")

    def test_unrelated_groups_are_not_chained_together(self):
        put_customer("1", "ALPHA CO", "1 SHARED WAY", "MACON", "GA")
        put_customer("2", "BETA CO", "1 SHARED WAY", "MACON", "GA")
        put_customer("3", "BETA CO", "7 OTHER WAY", "MACON", "GA")
        put_customer("4", "GAMMA CO", "7 OTHER WAY", "MACON", "GA")
        ids = sorted(sorted(c["id"] for c in g["customers"]) for g in self.groups()["groups"])
        self.assertEqual(ids, [["1", "2"], ["2", "3"], ["3", "4"]])

    def test_rolled_up_branches_are_left_out(self):
        put_customer("1", "ACME", "1 MAIN ST", "MACON", "GA")
        put_customer("2", "ACME", "1 MAIN ST", "MACON", "GA")
        conn = app_module.get_db()
        crm._ensure_hidden_customers_table(conn)
        conn.execute("INSERT OR REPLACE INTO hidden_customers (customer_id, rolled_into) VALUES ('2', '1')")
        conn.commit()
        conn.close()
        self.assertEqual(self.groups()["groups"], [])
        conn = app_module.get_db()
        conn.execute("DELETE FROM hidden_customers WHERE customer_id = '2'")
        conn.commit()
        conn.close()

    def test_check_warns_about_a_new_or_edited_record_and_saves_nothing(self):
        put_customer("1", "ACME FOODS", "1 MAIN ST", "MACON", "GA")
        r = self.client.post("/customer-duplicates/check", headers=AUTH,
                             json={"name": "Acme Foods, LLC", "address1": "55 ELSEWHERE", "city": "Macon", "state": "GA"})
        body = r.get_json()
        self.assertTrue(body["duplicate"])
        self.assertEqual(body["matches"][0]["id"], "1")
        # Editing record 1 itself must not match itself.
        r = self.client.post("/customer-duplicates/check", headers=AUTH,
                             json={"id": "1", "name": "ACME FOODS", "address1": "1 MAIN ST", "city": "MACON", "state": "GA"})
        self.assertFalse(r.get_json()["duplicate"])
        # Same name in another city is only a "similar" note, not a duplicate.
        r = self.client.post("/customer-duplicates/check", headers=AUTH,
                             json={"name": "Acme Foods", "address1": "2 X", "city": "Atlanta", "state": "GA"})
        self.assertFalse(r.get_json()["duplicate"])
        self.assertEqual(len(r.get_json()["matches"]), 1)


if __name__ == "__main__":
    unittest.main()
