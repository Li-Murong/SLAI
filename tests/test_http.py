"""Real HTTP integration tests against an isolated loopback server and SQLite DB."""
import http.client
import json
import threading
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from storage.sqlite.database import Database
from storage.passwords import PBKDF2Passwords
from web.server import Handler, make_server


class QuietHandler(Handler):
    def log_message(self, *_args):
        pass


class HTTPTests(unittest.TestCase):
    password = "http-test-password-2026"

    @classmethod
    def setUpClass(cls):
        cls.temp = TemporaryDirectory()
        cls.db = Database(Path(cls.temp.name) / "http.sqlite3")
        cls.server = make_server(cls.db, port=0)
        cls.server.RequestHandlerClass = QuietHandler
        password_hash = PBKDF2Passwords().hash(cls.password)
        for username, role, unit, technician in (("resident302", "resident", "302", None), ("resident401", "resident", "401", None),
                                                 ("admin", "admin", None, None), ("techa", "technician", None, "A"), ("techb", "technician", None, "B")):
            cls.server.auth.accounts.add_account({"id": username, "username": username, "name": username,
                                                  "role": role, "unit_id": unit, "technician_id": technician, "password_hash": password_hash})
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.thread.join(timeout=5)
        cls.server.server_close()
        cls.temp.cleanup()

    def setUp(self):
        self.server.auth.failures.clear()
        with self.db.connection(write=True) as conn:
            for table in ("login_sessions", "web_conversations", "events", "assignments", "tickets"):
                conn.execute(f"DELETE FROM {table}")

    def request(self, path, data=None, session=None, extra_headers=None):
        headers = {"Content-Type": "application/json"}
        if session:
            headers.update({"Cookie": session["cookie"], "X-CSRF-Token": session["csrf"]})
        headers.update(extra_headers or {})
        conn = http.client.HTTPConnection("127.0.0.1", self.server.server_port, timeout=10)
        conn.request("POST" if data is not None else "GET", path, body=json.dumps(data) if data is not None else None, headers=headers)
        response = conn.getresponse()
        status, received, body = response.status, dict(response.getheaders()), response.read()
        conn.close()
        parsed = json.loads(body) if "application/json" in received.get("Content-Type", "") else body.decode()
        return status, received, parsed

    def login(self, username):
        portal = "resident" if username.startswith("resident") else "staff"
        status, headers, result = self.request(f"/{portal}/api/login", {"username": username, "password": self.password})
        self.assertEqual(status, 200, result)
        return {"cookie": headers["Set-Cookie"].split(";")[0], "csrf": result["csrf"], "user": result["user"], "portal": portal}

    def create_ticket(self, resident):
        path = "/resident/api/chat"
        status, _, conversation = self.request(path, {"message": "空调不制冷，没有异响和焦味"}, resident)
        self.assertEqual(status, 200, conversation)
        status, _, result = self.request(path, {"message": "确认派单", "conversation_id": conversation["conversation_id"]}, resident)
        self.assertEqual(status, 200, result)
        return self.request("/resident/api/snapshot", session=resident)[2]["tickets"][0]

    def test_separate_login_pages_and_unauthenticated_routes(self):
        for portal in ("resident", "staff"):
            self.assertEqual(self.request(f"/{portal}/login")[0], 200)
            self.assertEqual(self.request(f"/{portal}/api/snapshot")[0], 401)
        status, headers, _ = self.request("/staff/admin")
        self.assertEqual((status, headers["Location"]), (303, "/staff/login"))
        self.assertEqual(self.request("/api/snapshot")[0], 404)

    def test_cookie_flags_and_portal_roles(self):
        status, headers, result = self.request("/resident/api/login", {"username": "resident302", "password": self.password, "role": "admin"})
        self.assertEqual(status, 200)
        self.assertEqual(result["user"]["role"], "resident")
        self.assertIn("HttpOnly", headers["Set-Cookie"])
        self.assertIn("SameSite=Strict", headers["Set-Cookie"])
        self.assertIn("Path=/resident", headers["Set-Cookie"])
        self.assertEqual(self.request("/staff/api/login", {"username": "resident302", "password": self.password})[0], 401)
        self.assertEqual(self.request("/resident/api/login", {"username": "admin", "password": self.password})[0], 401)

    def test_snapshot_scope_is_enforced_server_side(self):
        resident, other = self.login("resident302"), self.login("resident401")
        ticket = self.create_ticket(resident)
        self.create_ticket(other)
        resident_data = self.request("/resident/api/snapshot", session=resident)[2]
        self.assertEqual([t["unit_id"] for t in resident_data["tickets"]], ["302"])
        self.assertEqual([u["id"] for u in resident_data["units"]], ["302"])
        self.assertTrue(all(e["ticket_id"] == ticket["id"] for e in resident_data["events"]))
        self.assertEqual(len(self.request("/staff/api/snapshot", session=self.login("admin"))[2]["tickets"]), 2)
        self.assertEqual(len(self.request("/staff/api/snapshot", session=self.login("techa"))[2]["tickets"]), 1)
        self.assertEqual(self.request("/staff/api/snapshot", session=self.login("techb"))[2]["tickets"], [])

    def test_forged_identity_and_role_actions_are_rejected(self):
        resident, other, worker = self.login("resident302"), self.login("resident401"), self.login("techb")
        ticket = self.create_ticket(resident)
        self.assertEqual(self.request("/resident/api/chat", {"message": "空调不制冷", "unit_id": "401"}, resident)[0], 403)
        self.assertEqual(self.request("/resident/api/action", {"ticket_id": ticket["id"], "action": "cancel"}, other)[0], 403)
        self.assertEqual(self.request("/resident/api/action", {"ticket_id": ticket["id"], "action": "accept"}, resident)[0], 403)
        self.assertEqual(self.request("/staff/api/action", {"ticket_id": ticket["id"], "action": "accept", "technician_id": "A"}, worker)[0], 403)
        self.assertEqual(self.request("/staff/api/action", {"ticket_id": ticket["id"], "action": "accept"}, self.login("admin"))[0], 403)
        self.assertEqual(self.request("/staff/admin", session=worker)[0], 403)
        self.assertEqual(self.request("/staff/api/snapshot", session=resident)[0], 401)

    def test_authenticated_lifecycle_and_log_ownership(self):
        resident, worker = self.login("resident302"), self.login("techa")
        ticket = self.create_ticket(resident)
        for action in ("accept", "start", "note", "resolve"):
            status, _, result = self.request("/staff/api/action", {"ticket_id": ticket["id"], "action": action, "note": "检查并清洁滤网，恢复正常"}, worker)
            self.assertEqual(status, 200, result)
        snapshot = self.request("/resident/api/snapshot", session=resident)[2]
        self.assertEqual(snapshot["tickets"][0]["status"], "RESOLVED")
        self.assertEqual(snapshot["events"][-1]["detail"]["actor_id"], "techa")

    def test_csrf_origin_and_content_type_checks(self):
        resident = self.login("resident302")
        for extra in ({"X-CSRF-Token": ""}, {"X-CSRF-Token": "forged"}, {"Origin": "https://other.example"}, {"Host": "other.example"}):
            self.assertEqual(self.request("/resident/api/chat", {"message": "空调不制冷"}, resident, extra)[0], 403)
        self.assertEqual(self.request("/resident/api/chat", {"message": "空调不制冷"}, resident, {"Content-Type": "text/plain"})[0], 400)

    def test_conversation_ownership_and_legacy_endpoints(self):
        resident, other = self.login("resident302"), self.login("resident401")
        status, _, conversation = self.request("/resident/api/chat", {"message": "空调不制冷"}, resident)
        self.assertEqual(status, 200)
        query = f"/resident/api/conversation?id={conversation['conversation_id']}"
        self.assertEqual(self.request(query, session=other)[0], 403)
        self.assertEqual(self.request(query, session=resident)[0], 200)
        self.assertEqual(self.request("/api/chat", {"message": "空调不制冷"}, resident)[0], 404)

    def test_logout_revokes_token_but_preserves_other_portal(self):
        resident, admin = self.login("resident302"), self.login("admin")
        status, headers, _ = self.request("/resident/api/logout", {}, resident)
        self.assertEqual(status, 200)
        self.assertIn("Max-Age=0", headers["Set-Cookie"])
        self.assertEqual(self.request("/resident/api/session", session=resident)[0], 401)
        self.assertEqual(self.request("/staff/api/session", session=admin)[0], 200)

    def test_static_assets_have_no_file_traversal(self):
        for name in ("app", "core", "resident", "technician", "admin", "login"):
            status, headers, _ = self.request(f"/assets/js/{name}.js")
            self.assertEqual(status, 200)
            self.assertIn("text/javascript", headers["Content-Type"])
        self.assertEqual(self.request("/assets/../config.py")[0], 404)
        self.assertEqual(self.request("/APIs/OPENAI%20API%20key.txt")[0], 404)


if __name__ == "__main__":
    unittest.main()
