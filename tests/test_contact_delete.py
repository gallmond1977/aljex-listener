"""Delete a contact (Gene, 12/10 12:35 PM: "I also need a way to delete contacts
if needed"). Deleting a CRM contact removes only that contact and logs who/when
in contact_deletions; the bulk import doesn't bring a deleted contact back; the
read-only "From Aljex" contact can be hidden with the same log."""
import base64
import os
import sys
import tempfile
import unittest

_tmp = tempfile.mkdtemp()
os.environ["DATABASE_PATH"] = os.path.join(_tmp, "t-contact-delete.db")
os.environ.setdefault("SYNC_USERNAME", "tester")
os.environ.setdefault("SYNC_PASSWORD", "tester-pass")
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import app as app_module  # noqa: E402

AUTH = {"Authorization": "Basic " + base64.b64encode(b"tester:tester-pass").decode()}


class ContactDeleteTest(unittest.TestCase):
    def setUp(self):
        self.c = app_module.app.test_client()

    def add(self, cid, name, phone="", email=""):
        r = self.c.post(f"/customer-contacts/{cid}", json={"action": "add", "name": name, "phone": phone, "email": email}, headers=AUTH)
        self.assertEqual(r.status_code, 200)
        return r.get_json()["id"]

    def contacts(self, cid):
        return [x for x in self.c.get("/customer-contacts", headers=AUTH).get_json() if str(x["customer_id"]) == cid]

    def deletions(self, cid):
        return [x for x in self.c.get("/contact-deletions", headers=AUTH).get_json() if str(x["customer_id"]) == cid]

    def test_delete_one_contact_logs_who_and_when(self):
        a = self.add("7001", "KEEP ME", "864-111-1111")
        b = self.add("7001", "DELETE ME", "(864) 222-2222", "d@example.com")
        r = self.c.post("/customer-contacts/7001", json={"action": "delete", "contact_id": b, "deleted_by": "Gene"}, headers=AUTH)
        self.assertEqual(r.status_code, 200)
        names = [x["name"] for x in self.contacts("7001")]
        self.assertEqual(names, ["KEEP ME"])
        logs = self.deletions("7001")
        self.assertEqual(len(logs), 1)
        self.assertEqual(logs[0]["name"], "DELETE ME")
        self.assertEqual(logs[0]["deleted_by"], "Gene")
        self.assertTrue(logs[0]["deleted_at"])
        self.assertEqual(logs[0]["source"], "crm")

    def test_bulk_import_does_not_readd_deleted_contact(self):
        b = self.add("7002", "GONE PERSON", "864-333-3333")
        self.c.post("/customer-contacts/7002", json={"action": "delete", "contact_id": b, "deleted_by": "Gene"}, headers=AUTH)
        self.assertEqual(self.contacts("7002"), [])
        r = self.c.post("/bulk-import-service-data", json=[
            {"customer_id": "7002", "contacts": [{"name": "GONE PERSON", "phone": "8643333333"}]}
        ], headers=AUTH)
        self.assertIn(r.status_code, (200, 201))
        self.assertEqual(self.contacts("7002"), [])

    def test_aljex_fallback_contact_can_be_hidden(self):
        r = self.c.post("/contact-deletions", json={"customer_id": "7003", "name": "ALJEX PERSON", "phone": "864-444-4444", "deleted_by": "Gene"}, headers=AUTH)
        self.assertEqual(r.status_code, 200)
        logs = self.deletions("7003")
        self.assertEqual(logs[0]["source"], "aljex")


if __name__ == "__main__":
    unittest.main()
