"""/records never sends the customer portal password to a browser, and DELETE is limited."""

import base64
import json
import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

_tmp = tempfile.mkdtemp()
os.environ["DATABASE_PATH"] = os.path.join(_tmp, "t-records.db")
os.environ["SYNC_USERNAME"] = "tester"
os.environ["SYNC_PASSWORD"] = "tester-pass"

import app as app_module  # noqa: E402

AUTH = {"Authorization": "Basic " + base64.b64encode(b"tester:tester-pass").decode()}


def put(table, rid, data):
    conn = app_module.get_db()
    conn.execute(
        "INSERT OR REPLACE INTO aljex_records (table_name, record_id, action, data_json, received_at) VALUES (?, ?, 'add', ?, '2026-12-08T00:00:00+00:00')",
        (table, rid, json.dumps(data)),
    )
    conn.commit()
    conn.close()


class RecordsSecurityTest(unittest.TestCase):
    def setUp(self):
        self.c = app_module.app.test_client()
        put("customers", "990001", {"id": "990001", "name": "Test Co", "passwd": "x1", "nested": {"Password": "x2", "ok": 1}})
        put("spots", "880001", {"id": "880001", "status": "OPEN"})

    def test_list_strips_passwd(self):
        rows = self.c.get("/records/customers?limit=all", headers=AUTH).get_json()
        row = [r for r in rows if r["record_id"] == "990001"][0]["data"]
        self.assertNotIn("passwd", row)
        self.assertNotIn("Password", row["nested"])
        self.assertEqual(row["name"], "Test Co")
        self.assertEqual(row["nested"]["ok"], 1)

    def test_single_strips_passwd(self):
        data = self.c.get("/records/customers/990001", headers=AUTH).get_json()["data"]
        self.assertNotIn("passwd", data)

    def test_passwd_still_stored(self):
        conn = app_module.get_db()
        raw = conn.execute("SELECT data_json FROM aljex_records WHERE record_id='990001'").fetchone()[0]
        conn.close()
        self.assertIn("passwd", json.loads(raw))

    def test_delete_customers_refused(self):
        r = self.c.delete("/records/customers/990001", headers=AUTH)
        self.assertEqual(r.status_code, 403)
        self.assertEqual(self.c.get("/records/customers/990001", headers=AUTH).status_code, 200)

    def test_delete_spot_still_works(self):
        r = self.c.delete("/records/spots/880001", headers=AUTH)
        self.assertEqual(r.status_code, 200)

    def test_delete_needs_login(self):
        self.assertEqual(self.c.delete("/records/spots/880001").status_code, 401)


if __name__ == "__main__":
    unittest.main()
