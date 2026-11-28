import hashlib
import hmac
import re
import secrets
import threading
import time
from dataclasses import dataclass
from uuid import uuid4

from maintenance.domain.errors import AccessDenied, AuthenticationRequired, InvalidCredentials, LoginThrottled
from maintenance.domain.identity import Principal
from maintenance.ports import AccountRepository, PasswordHasher


@dataclass(frozen=True)
class LoginSession:
    user: Principal
    csrf: str
    expires_at: int


class AuthService:
    session_seconds = 12 * 60 * 60

    def __init__(self, accounts: AccountRepository, passwords: PasswordHasher):
        self.accounts, self.passwords = accounts, passwords
        self.dummy_hash = passwords.hash(secrets.token_urlsafe(32))
        self.failures = {}
        self.lock = threading.Lock()

    @staticmethod
    def token_hash(token):
        return hashlib.sha256(token.encode()).hexdigest()

    def create_account(self, username, password, name, role, unit_id=None, technician_id=None):
        if not re.fullmatch(r"[a-z0-9_.-]{3,64}", username) or not 12 <= len(password) <= 256:
            raise ValueError("用户名需为 3–64 位小写字母、数字或 ._-，密码需为 12–256 字符")
        valid = ((role == "resident" and unit_id and not technician_id)
                 or (role == "technician" and technician_id and not unit_id)
                 or (role == "admin" and not unit_id and not technician_id))
        if not valid:
            raise ValueError("账号角色与绑定信息不匹配")
        self.accounts.add_account({"id": uuid4().hex, "username": username, "name": name,
                                   "role": role, "unit_id": unit_id, "technician_id": technician_id,
                                   "password_hash": self.passwords.hash(password)})

    @staticmethod
    def matches_portal(role, portal):
        return role == portal or portal == "staff" and role in {"admin", "technician"}

    def login(self, portal, username, password, source="local", previous_token=None):
        if portal not in {"staff", "resident", "technician", "admin"}:
            raise InvalidCredentials("账号或密码错误，或账号不属于此入口")
        if not isinstance(username, str) or not isinstance(password, str) or len(username) > 64 or len(password) > 256:
            raise InvalidCredentials("账号或密码错误，或账号不属于此入口")
        username = username.strip().lower()
        now = time.time()
        # One source cannot evade the limit by cycling usernames or portals.
        with self.lock:
            self.failures = {key: value for key, value in self.failures.items() if value[1] > now - 900}
            count, since = self.failures.get(source, (0, now))
            if count >= 10:
                raise LoginThrottled("登录尝试过多，请 15 分钟后重试")
            # Reserve an attempt before password verification to cover concurrent requests.
            self.failures[source] = (count + 1, since)
        account = self.accounts.find_account(username)
        verified = self.passwords.verify(password, account["password_hash"] if account else self.dummy_hash)
        if not account or not verified or not account["enabled"] or not self.matches_portal(account["role"], portal):
            raise InvalidCredentials("账号或密码错误，或账号不属于此入口")
        with self.lock:
            self.failures.pop(source, None)
        token, csrf = secrets.token_urlsafe(32), secrets.token_urlsafe(32)
        expires_at = int(now) + self.session_seconds
        self.accounts.save_session(self.token_hash(token), account["id"], portal, csrf, expires_at)
        if previous_token:
            try:
                self.authenticate(previous_token, portal)
            except AuthenticationRequired:
                pass
            else:
                self.logout(previous_token)
        return token, LoginSession(self.principal(account), csrf, expires_at)

    @staticmethod
    def principal(account):
        return Principal(account.get("account_id", account.get("id")), account["username"], account["name"],
                         account["role"], account["unit_id"], account["technician_id"])

    def authenticate(self, token, portal):
        if not token or len(token) > 128:
            raise AuthenticationRequired("请先登录")
        saved = self.accounts.get_session(self.token_hash(token))
        if not saved or saved["portal"] != portal or not saved["enabled"] or saved["expires_at"] <= time.time():
            raise AuthenticationRequired("登录已失效，请重新登录")
        user = self.principal(saved)
        if not self.matches_portal(user.role, portal):
            raise AuthenticationRequired("账号入口已变更，请重新登录")
        return LoginSession(user, saved["csrf"], saved["expires_at"])

    @staticmethod
    def check_csrf(session, token):
        if not isinstance(token, str) or not re.fullmatch(r"[A-Za-z0-9_-]{43}", token) or not hmac.compare_digest(session.csrf, token):
            raise AccessDenied("操作校验失败，请刷新后重试")

    def logout(self, token):
        if token:
            self.accounts.delete_session(self.token_hash(token))
