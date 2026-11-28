"""Real HTTP integration tests against an isolated loopback server and SQLite DB."""
import base64
from io import BytesIO
from PIL import Image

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
        cls.server = make_server(cls.db, provider="demo", port=0)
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
            for table in ("login_sessions","web_chat_requests","web_conversations","incident_reports","group_incidents","fault_reports",
                          "ticket_messages","ticket_images","audit_pending","quotes","assessments","technician_queue",
                          "reviews","events","assignments","tickets"):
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
        content_type = received.get("Content-Type", "")
        parsed = json.loads(body) if "application/json" in content_type else body if content_type.startswith("image/") else body.decode()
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
        for portal in ("resident", "technician", "admin"):
            self.assertEqual(self.request(f"/{portal}/login")[0], 200)
            self.assertEqual(self.request(f"/{portal}/api/snapshot")[0], 401)
            status, headers, _ = self.request(f"/{portal}/app")
            self.assertEqual((status, headers["Location"]), (303, f"/{portal}/login"))
        status, headers, _ = self.request("/staff/login")
        self.assertEqual((status, headers["Location"]), (303, "/"))
        status, headers, _ = self.request("/staff/admin")
        self.assertEqual((status, headers["Location"]), (303, "/admin/app"))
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

    def test_three_role_logins_coexist_and_staff_logouts_are_isolated(self):
        cookies, csrf = {}, {}
        for portal, username in (("resident", "resident302"), ("technician", "techa"), ("admin", "admin")):
            status, headers, result = self.request(f"/{portal}/api/login", {
                "username": username, "password": self.password,
            }, extra_headers={"Cookie": "; ".join(cookies.values())})
            self.assertEqual(status, 200)
            self.assertIn(f"Path=/{portal}", headers["Set-Cookie"])
            self.assertEqual(result["user"]["home"], f"/{portal}/app")
            cookies[portal] = headers["Set-Cookie"].split(";")[0]
            csrf[portal] = result["csrf"]

        self.assertEqual(len(set(cookies.values())), 3)
        cookie_header = {"Cookie": "; ".join(cookies.values())}
        for portal in cookies:
            self.assertEqual(self.request(f"/{portal}/app", extra_headers=cookie_header)[0], 200)
            status, _, session = self.request(f"/{portal}/api/session", extra_headers=cookie_header)
            self.assertEqual((status, session["user"]["role"]), (200, portal))

        self.assertEqual(self.request("/admin/api/login", {"username": "techa", "password": self.password})[0], 401)
        self.assertEqual(self.request("/technician/api/login", {"username": "admin", "password": self.password})[0], 401)
        technician = {"cookie": cookie_header["Cookie"], "csrf": csrf["technician"]}
        status, headers, _ = self.request("/technician/api/logout", {}, technician)
        self.assertEqual(status, 200)
        self.assertIn("slai_technician_session=", headers["Set-Cookie"])
        self.assertEqual(self.request("/technician/api/session", extra_headers=cookie_header)[0], 401)
        for portal in ("resident", "admin"):
            self.assertEqual(self.request(f"/{portal}/api/session", extra_headers=cookie_header)[0], 200)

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
        self.assertEqual([t["unit_id"] for t in self.request("/staff/api/snapshot", session=self.login("techb"))[2]["tickets"]], ["401"])

    def test_forged_identity_and_role_actions_are_rejected(self):
        resident, other, worker = self.login("resident302"), self.login("resident401"), self.login("techb")
        ticket = self.create_ticket(resident)
        self.assertEqual(self.request("/resident/api/chat", {"message": "空调不制冷", "unit_id": "401"}, resident)[0], 403)
        self.assertEqual(self.request("/resident/api/action", {"ticket_id": ticket["id"], "action": "cancel"}, other)[0], 403)
        self.assertEqual(self.request("/resident/api/action", {"ticket_id": ticket["id"], "action": "accept"}, resident)[0], 403)
        self.assertEqual(self.request("/staff/api/action", {"ticket_id": ticket["id"], "action": "accept", "technician_id": "A"}, worker)[0], 403)
        self.assertEqual(self.request("/staff/api/action", {"ticket_id": ticket["id"], "action": "accept"}, self.login("admin"))[0], 403)
        self.assertEqual(self.request("/admin/api/session", session=worker)[0], 401)
        self.assertEqual(self.request("/staff/api/snapshot", session=resident)[0], 401)

    def test_authenticated_lifecycle_and_log_ownership(self):
        resident, worker = self.login("resident302"), self.login("techa")
        ticket = self.create_ticket(resident)
        diagnosis = {"fault_type":"air_conditioner_not_cooling","cause":"滤网积灰","plan":"清洁",
                     "minutes":35,"line_items":{"visit_fee_cents":3000,"labor_fee_cents":8000,"parts_fee_cents":0}}
        for action in ("accept", "start", "diagnose", "start", "note", "resolve"):
            status, _, result = self.request("/staff/api/action", {"ticket_id": ticket["id"], "action": action,
                "note": "检查并清洁滤网，恢复正常", **(diagnosis if action == "diagnose" else {})}, worker)
            self.assertEqual(status, 200, result)
        snapshot = self.request("/resident/api/snapshot", session=resident)[2]
        self.assertEqual(snapshot["tickets"][0]["status"], "RESOLVED")
        self.assertEqual(snapshot["events"][-1]["detail"]["actor_id"], "techa")

    def test_evidence_http_routes_require_work_order_access(self):
        resident,other = self.login("resident302"),self.login("resident401")
        _,_,chat = self.request("/resident/api/chat",{"message":"空调坏了"},resident)
        png = BytesIO()
        Image.new("RGB",(10,10)).save(png,"PNG")
        status,_,uploaded = self.request("/resident/api/upload",{
            "image":base64.b64encode(png.getvalue()).decode(),"conversation_id":chat["conversation_id"]},resident)
        self.assertEqual(status,200,uploaded)
        message = uploaded["messages"][-2]
        path = f"/resident/api/evidence/{message['ticket_id']}/{message['attachment_id']}"
        self.assertEqual(self.request(path,session=resident)[0],200)
        self.assertEqual(self.request(path,session=other)[0],403)
        audit = f"/resident/api/audit?ticket_id={message['ticket_id']}"
        self.assertEqual(self.request(audit,session=other)[0],403)
        self.assertEqual(self.request(audit,session=resident)[0],200)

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
