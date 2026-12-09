"""Parent accounts and locations (crm.py): manual link / unlink rules.
"""

import base64
import json
import os
import sqlite3
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

_tmp = tempfile.mkdtemp()
os.environ.setdefault("DATABASE_PATH", os.path.join(_tmp, "t-parent.db"))
os.environ.setdefault("SYNC_USERNAME", "tester")
os.environ.setdefault("SYNC_PASSWORD", "tester-pass")

import app as app_module  # noqa: E402

AUTH = {"Authorization": "Basic " + base64.b64encode(b"tester:tester-pass").decode()}
DB = os.environ["DATABASE_PATH"]


def db():
    conn = sqlite3.connect(DB)
    conn.row_factory = sqlite3.Row
    return conn


def add_customer(cid, name, city, state="GA"):
    conn = db()
    conn.execute(
        "INSERT OR REPLACE INTO aljex_records (table_name, record_id, action, data_json, received_at) VALUES ('customers', ?, 'upsert', ?, '2026-01-01T00:00:00+00:00')",
        (cid, json.dumps({"id": cid, "name": name, "city": city, "state": state})),
    )
    conn.commit()
    conn.close()


class ParentLinksTest(unittest.TestCase):
    def setUp(self):
        self.c = app_module.app.test_client()
        # make sure every table exists
        self.c.get("/customer-contacts", headers=AUTH)
        self.c.get("/parent-links", headers=AUTH)

    def links(self):
        return {r["customer_id"]: r for r in self.c.get("/parent-links", headers=AUTH).get_json()}

    def test_requires_auth(self):
        self.assertEqual(self.c.get("/parent-links").status_code, 401)
        self.assertEqual(self.c.post("/parent-links", json={}).status_code, 401)

    def test_manual_link_rules(self):
        c = self.c
        ok = c.post("/parent-links", headers=AUTH, json={"customer_id": "7101", "parent_id": "7100",
                                                         "location_label": "Atlanta", "linked_by": "Bud Mealor"})
        self.assertEqual(ok.status_code, 200, ok.get_json())
        row = self.links()["7101"]
        self.assertEqual((row["parent_id"], row["location_label"], row["linked_by"], row["source"]),
                         ("7100", "Atlanta", "Bud Mealor", "manual"))
        # own parent
        self.assertEqual(c.post("/parent-links", headers=AUTH, json={"customer_id": "7102", "parent_id": "7102"}).status_code, 400)
        # a location can't be a parent
        r = c.post("/parent-links", headers=AUTH, json={"customer_id": "7102", "parent_id": "7101"})
        self.assertEqual(r.status_code, 409)
        # one parent only
        self.assertEqual(c.post("/parent-links", headers=AUTH, json={"customer_id": "7101", "parent_id": "7200"}).status_code, 409)
        # a parent with locations can't become a location
        self.assertEqual(c.post("/parent-links", headers=AUTH, json={"customer_id": "7100", "parent_id": "7200"}).status_code, 409)
        # relinking to the same parent is fine (label update)
        self.assertEqual(c.post("/parent-links", headers=AUTH, json={"customer_id": "7101", "parent_id": "7100", "location_label": "ATL"}).status_code, 200)
        self.assertEqual(self.links()["7101"]["location_label"], "ATL")
        # unlink, then it can go elsewhere
        self.assertEqual(c.post("/parent-links/7101/unlink", headers=AUTH).status_code, 200)
        self.assertNotIn("7101", self.links())
        self.assertEqual(c.post("/parent-links", headers=AUTH, json={"customer_id": "7101", "parent_id": "7200"}).status_code, 200)
        c.post("/parent-links/7101/unlink", headers=AUTH)

    def test_link_never_touches_rep_assignment(self):
        c = self.c
        c.post("/service-assignments/7301", headers=AUTH, json={"service_rep": "CODY DAVLIN", "assigned_by": "Gene"})
        before = [a for a in c.get("/service-assignments", headers=AUTH).get_json() if a["customer_id"] == "7301"]
        c.post("/parent-links", headers=AUTH, json={"customer_id": "7301", "parent_id": "7300"})
        c.post("/parent-links/7301/unlink", headers=AUTH)
        after = [a for a in c.get("/service-assignments", headers=AUTH).get_json() if a["customer_id"] == "7301"]
        self.assertEqual(before, after)

    def test_move_location_to_another_parent(self):
        c = self.c
        c.post("/parent-links", headers=AUTH, json={"customer_id": "7401", "parent_id": "7400", "location_label": "Leesburg"})
        r = c.post("/parent-links/7401/move", headers=AUTH, json={"parent_id": "7500", "linked_by": "Gene"})
        self.assertEqual(r.status_code, 200, r.get_json())
        self.assertEqual((self.links()["7401"]["parent_id"], self.links()["7401"]["location_label"]), ("7500", "Leesburg"))
        # same parent again, a location as parent, and an unlinked customer are refused; nothing changes
        self.assertEqual(c.post("/parent-links/7401/move", headers=AUTH, json={"parent_id": "7500"}).status_code, 409)
        c.post("/parent-links", headers=AUTH, json={"customer_id": "7402", "parent_id": "7400"})
        self.assertEqual(c.post("/parent-links/7401/move", headers=AUTH, json={"parent_id": "7402"}).status_code, 409)
        self.assertEqual(self.links()["7401"]["parent_id"], "7500")
        self.assertEqual(c.post("/parent-links/7999/move", headers=AUTH, json={"parent_id": "7400"}).status_code, 404)
        for x in ("7401", "7402"):
            c.post(f"/parent-links/{x}/unlink", headers=AUTH)

    def test_promote_location_to_parent(self):
        c = self.c
        for loc in ("7601", "7602", "7603"):
            c.post("/parent-links", headers=AUTH, json={"customer_id": loc, "parent_id": "7600"})
        c.post("/service-assignments/7601", headers=AUTH, json={"service_rep": "CODY DAVLIN", "assigned_by": "Gene"})
        before = [a for a in c.get("/service-assignments", headers=AUTH).get_json() if a["customer_id"] == "7601"]
        r = c.post("/parent-links/7601/promote", headers=AUTH, json={"old_parent_label": "Columbus", "linked_by": "Gene"})
        self.assertEqual(r.status_code, 200, r.get_json())
        links = self.links()
        self.assertNotIn("7601", links)
        self.assertEqual({k: v["parent_id"] for k, v in links.items() if k in ("7600", "7602", "7603")},
                         {"7600": "7601", "7602": "7601", "7603": "7601"})
        self.assertEqual(links["7600"]["location_label"], "Columbus")
        after = [a for a in c.get("/service-assignments", headers=AUTH).get_json() if a["customer_id"] == "7601"]
        self.assertEqual(before, after)
        self.assertEqual(c.post("/parent-links/7601/promote", headers=AUTH, json={}).status_code, 404)
        for x in ("7600", "7602", "7603"):
            c.post(f"/parent-links/{x}/unlink", headers=AUTH)


if __name__ == "__main__":
    unittest.main()
