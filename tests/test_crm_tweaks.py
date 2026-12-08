"""CRM tweaks (server side): who moved a customer is recorded (mover_confirmed)."""

import base64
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

    def test_duplicates_endpoint_is_gone(self):
        self.assertEqual(self.client.get("/customer-duplicates", headers=AUTH).status_code, 404)
        self.assertFalse(hasattr(crm, "find_duplicate_groups"))


if __name__ == "__main__":
    unittest.main()
