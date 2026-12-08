"""Rarely Ships endpoints (crm.py): manual move, list, restore, exclusive with Dead."""

import base64
import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

_tmp = tempfile.mkdtemp()
os.environ.setdefault("DATABASE_PATH", os.path.join(_tmp, "t-rare.db"))
os.environ.setdefault("SYNC_USERNAME", "tester")
os.environ.setdefault("SYNC_PASSWORD", "tester-pass")

import app as app_module  # noqa: E402

AUTH = {"Authorization": "Basic " + base64.b64encode(b"tester:tester-pass").decode()}


def ids(rows):
    return {r["customer_id"] for r in rows}


class RarelyShipsTest(unittest.TestCase):
    def setUp(self):
        self.client = app_module.app.test_client()

    def test_starts_empty_and_requires_auth(self):
        self.assertEqual(self.client.get("/rarely-ships").status_code, 401)
        r = self.client.get("/rarely-ships", headers=AUTH)
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.get_json(), [])

    def test_move_list_restore(self):
        r = self.client.post("/rarely-ships/998001", headers=AUTH,
                             json={"moved_by": "Mitchell Tucker", "note": "Ships twice a year"})
        self.assertEqual(r.status_code, 200)
        row = [x for x in self.client.get("/rarely-ships", headers=AUTH).get_json()
               if x["customer_id"] == "998001"][0]
        self.assertEqual(row["moved_by"], "Mitchell Tucker")
        self.assertEqual(row["note"], "Ships twice a year")
        self.assertTrue(row["moved_at"])
        self.assertEqual(self.client.post("/rarely-ships/998001/restore", headers=AUTH).status_code, 200)
        self.assertNotIn("998001", ids(self.client.get("/rarely-ships", headers=AUTH).get_json()))

    def test_note_optional(self):
        self.client.post("/rarely-ships/998002", headers=AUTH, json={"moved_by": "Gene"})
        row = [x for x in self.client.get("/rarely-ships", headers=AUTH).get_json()
               if x["customer_id"] == "998002"][0]
        self.assertEqual(row["note"], "")
        self.client.post("/rarely-ships/998002/restore", headers=AUTH)

    def test_only_one_list_at_a_time(self):
        c = self.client
        c.post("/dead-customers/998003", headers=AUTH, json={"moved_by": "Gene", "reason": "Bad payer"})
        self.assertIn("998003", ids(c.get("/dead-customers", headers=AUTH).get_json()))
        c.post("/rarely-ships/998003", headers=AUTH, json={"moved_by": "Gene"})
        self.assertNotIn("998003", ids(c.get("/dead-customers", headers=AUTH).get_json()))
        self.assertIn("998003", ids(c.get("/rarely-ships", headers=AUTH).get_json()))
        c.post("/dead-customers/998003", headers=AUTH, json={"moved_by": "Gene"})
        self.assertIn("998003", ids(c.get("/dead-customers", headers=AUTH).get_json()))
        self.assertNotIn("998003", ids(c.get("/rarely-ships", headers=AUTH).get_json()))
        c.post("/dead-customers/998003/restore", headers=AUTH)


if __name__ == "__main__":
    unittest.main()
