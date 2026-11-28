import ast
import time
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from maintenance.services.auth import AuthService
from maintenance.domain.errors import AccessDenied, AuthenticationRequired, InvalidCredentials, LoginThrottled
from storage.sqlite.accounts import SQLiteAccounts
from storage.bootstrap import initialize_demo_accounts
from storage.sqlite.conversations import SQLiteConversations
from storage.sqlite.database import Database
from storage.passwords import PBKDF2Passwords


class AuthTests(unittest.TestCase):
    password = "test-only-password-2026"

    @classmethod
    def setUpClass(cls):
        cls.password_hash = PBKDF2Passwords().hash(cls.password)

    def setUp(self):
        self.temp = TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.db = Database(Path(self.temp.name) / "auth.sqlite3")
        self.repo = SQLiteAccounts(self.db)
        self.auth = AuthService(self.repo, PBKDF2Passwords())
        for username, role, unit, technician in (("resident302", "resident", "302", None),
                                                 ("admin", "admin", None, None), ("techa", "technician", None, "A")):
            self.repo.add_account({"id": username, "username": username, "name": username,
                                   "role": role, "unit_id": unit, "technician_id": technician,
                                   "password_hash": self.password_hash})

    def test_login_uses_stored_role_and_correct_portal(self):
        for portal, username, home in (("resident", "resident302", "/resident/app"),
                                       ("admin", "admin", "/admin/app"), ("technician", "techa", "/technician/app")):
            token, session = self.auth.login(portal, username, self.password)
            self.assertEqual(session.user.home, home)
            self.assertEqual(self.auth.authenticate(token, portal).user.username, username)

    def test_wrong_password_unknown_user_and_wrong_portal_are_rejected(self):
        for portal, user, password in (("resident", "admin", self.password), ("staff", "resident302", self.password),
                                       ("staff", "techa", "wrong"), ("staff", "unknown", self.password)):
            with self.subTest(user=user, portal=portal), self.assertRaises(InvalidCredentials):
                self.auth.login(portal, user, password)

    def test_password_and_session_secrets_are_not_stored_plaintext(self):
        token, session = self.auth.login("resident", "resident302", self.password)
        with self.db.connection() as conn:
            stored = dict(conn.execute("SELECT * FROM login_sessions").fetchone())
        self.assertEqual(stored["token_hash"], self.auth.token_hash(token))
        self.assertNotIn(token, str(stored))
        self.assertNotEqual(self.repo.find_account("resident302")["password_hash"], self.password)
        self.assertNotIn("password_hash", session.user.public())
        self.assertNotIn("csrf", session.user.public())

    def test_logout_relogin_and_portal_separation(self):
        first, _ = self.auth.login("staff", "admin", self.password)
        second, _ = self.auth.login("staff", "admin", self.password, previous_token=first)
        with self.assertRaises(AuthenticationRequired):
            self.auth.authenticate(first, "staff")
        with self.assertRaises(AuthenticationRequired):
            self.auth.authenticate(second, "resident")
        self.auth.logout(second)
        with self.assertRaises(AuthenticationRequired):
            self.auth.authenticate(second, "staff")

    def test_expired_and_disabled_sessions_fail(self):
        token, _ = self.auth.login("staff", "admin", self.password)
        with self.db.connection(write=True) as conn:
            conn.execute("UPDATE login_sessions SET expires_at=0")
        with self.assertRaises(AuthenticationRequired):
            self.auth.authenticate(token, "staff")
        token, _ = self.auth.login("staff", "admin", self.password)
        with self.db.connection(write=True) as conn:
            conn.execute("UPDATE accounts SET enabled=0 WHERE username='admin'")
        with self.assertRaises(AuthenticationRequired):
            self.auth.authenticate(token, "staff")

    def test_csrf_is_required_and_validated(self):
        _, session = self.auth.login("staff", "admin", self.password)
        for value in (None, "", "wrong", "é", session.csrf + "x"):
            with self.subTest(token=value), self.assertRaises(AccessDenied):
                self.auth.check_csrf(session, value)
        self.auth.check_csrf(session, session.csrf)

    def test_login_throttling_and_expiration(self):
        for i in range(10):
            with self.assertRaises(InvalidCredentials):
                self.auth.login("staff", f"unknown{i}", "bad", source="source1")
        with self.assertRaises(LoginThrottled):
            self.auth.login("staff", "admin", self.password, source="source1")
        # Another source remains usable, and the first is unlocked after the window.
        self.auth.login("staff", "admin", self.password, source="source2")
        with patch("maintenance.services.auth.time.time", return_value=time.time() + 901):
            self.auth.login("staff", "admin", self.password, source="source1")

    def test_bootstrap_is_idempotent_and_credential_file_is_private(self):
        path = initialize_demo_accounts(self.auth, self.db)
        self.assertEqual(path.stat().st_mode & 0o777, 0o600)
        self.assertNotIn("账号：admin", path.read_text())
        self.assertIsNone(initialize_demo_accounts(self.auth, self.db))
        self.auth.login("staff", "admin", self.password)

    def test_legacy_conversation_cannot_be_claimed_by_new_login(self):
        with self.db.connection(write=True) as conn:
            conn.execute("CREATE TABLE web_conversations(id TEXT PRIMARY KEY, unit_id TEXT NOT NULL, payload TEXT NOT NULL)")
            conn.execute("INSERT INTO web_conversations VALUES ('legacy', '302', '{}')")
        conversations = SQLiteConversations(self.db)
        self.assertIsNone(conversations.get("legacy", "resident302"))
        with self.assertRaises(ValueError):
            conversations.save("legacy", "302", "resident302", {})

    def test_application_dependencies_use_domain_contracts(self):
        root = Path(__file__).resolve().parents[1]
        services = list((root / "maintenance" / "services").glob("*.py"))
        self.assertTrue(services)
        for file in [*services, root / "maintenance_agent/workflow.py", root / "maintenance_agent/tools.py"]:
            for node in ast.walk(ast.parse(file.read_text())):
                if isinstance(node, ast.ImportFrom):
                    self.assertFalse((node.module or "").startswith(("storage", "maintenance_agent.providers", "sqlite3")), file)
                elif isinstance(node, ast.Import):
                    self.assertFalse(any(alias.name == "sqlite3" for alias in node.names), file)
                elif isinstance(node, ast.Attribute):
                    self.assertNotEqual(node.attr, "connection", file)


if __name__ == "__main__":
    unittest.main()
