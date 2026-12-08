"""Dead Customers endpoints (crm.py): manual move, list, restore."""

import base64
import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

_tmp = tempfile.mkdtemp()
os.environ["DATABASE_PATH"] = os.path.join(_tmp, "t.db")
os.environ["SYNC_USERNAME"] = "tester"
os.environ["SYNC_PASSWORD"] = "tester-pass"

import app as app_module  # noqa: E402

AUTH = {"Authorization": "Basic " + base64.b64encode(b"tester:tester-pass").decode()}


class DeadCustomersTest(unittest.TestCase):
    def setUp(self):
        self.client = app_module.app.test_client()

    def test_starts_empty_and_requires_auth(self):
        self.assertEqual(self.client.get("/dead-customers").status_code, 401)
        r = self.client.get("/dead-customers", headers=AUTH)
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.get_json(), [])

    def test_move_list_restore(self):
        r = self.client.post("/dead-customers/999001", headers=AUTH,
                             json={"moved_by": "Mitchell Tucker", "reason": "Out of business"})
        self.assertEqual(r.status_code, 200)
        rows = self.client.get("/dead-customers", headers=AUTH).get_json()
        row = [x for x in rows if x["customer_id"] == "999001"][0]
        self.assertEqual(row["moved_by"], "Mitchell Tucker")
        self.assertEqual(row["reason"], "Out of business")
        self.assertTrue(row["moved_at"])
        r = self.client.post("/dead-customers/999001/restore", headers=AUTH)
        self.assertEqual(r.status_code, 200)
        rows = self.client.get("/dead-customers", headers=AUTH).get_json()
        self.assertFalse([x for x in rows if x["customer_id"] == "999001"])

    def test_reason_optional(self):
        self.client.post("/dead-customers/999002", headers=AUTH, json={"moved_by": "Gene"})
        rows = self.client.get("/dead-customers", headers=AUTH).get_json()
        row = [x for x in rows if x["customer_id"] == "999002"][0]
        self.assertEqual(row["reason"], "")
        self.client.post("/dead-customers/999002/restore", headers=AUTH)


if __name__ == "__main__":
    unittest.main()
