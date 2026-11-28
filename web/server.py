"""HTTP adapter: routes, sessions, CSRF checks, and application composition."""
import argparse
import json
import sqlite3
from http.cookies import CookieError, SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse
from threading import Event, Thread

from maintenance.services.auth import AuthService
from maintenance.services.maintenance import MaintenanceService
from maintenance.config import DEFAULT_DB
from maintenance_agent.config import DEFAULT_TEXT_PROVIDER, PROVIDERS, load_provider
from maintenance.domain.errors import AccessDenied, AuthenticationRequired, InvalidCredentials, LoginThrottled, StorageError
from storage.sqlite.accounts import SQLiteAccounts
from storage.bootstrap import initialize_demo_accounts
from storage.sqlite.conversations import SQLiteConversations
from storage.sqlite.database import Database
from storage.passwords import PBKDF2Passwords
from maintenance_agent.providers.demo import DemoAgent
from maintenance_agent.providers.model import Agent
from maintenance_agent.providers.vision import Vision

STATIC = Path(__file__).with_name("static")
APP_PORTALS = {"resident", "technician", "admin"}
PORTALS = APP_PORTALS | {"staff"}


class Handler(BaseHTTPRequestHandler):
    def respond(self, status, data=b"", content_type="application/json; charset=utf-8", headers=None):
        body = json.dumps(data, ensure_ascii=False).encode() if content_type.startswith("application/json") else data
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "same-origin")
        self.send_header("Content-Security-Policy", "default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; img-src 'self' data:; connect-src 'self'; frame-ancestors 'none'; form-action 'self'; base-uri 'self'")
        for key, value in (headers or {}).items():
            self.send_header(key, value)
        self.end_headers()
        self.wfile.write(body)

    def redirect(self, location):
        self.respond(303, b"", "text/plain", {"Location": location})

    def validate_host(self):
        if self.headers.get("Host") not in {f"127.0.0.1:{self.server.server_port}", f"localhost:{self.server.server_port}"}:
            raise AccessDenied("请求地址无效")

    @staticmethod
    def cookie_name(portal):
        return f"slai_{portal}_session"

    def token(self, portal):
        cookies = SimpleCookie()
        try:
            cookies.load(self.headers.get("Cookie", ""))
        except CookieError:
            return None
        value = cookies.get(self.cookie_name(portal))
        return value.value if value else None

    def cookie(self, portal, token="", age=0):
        value = f"{self.cookie_name(portal)}={token}; Path=/{portal}; HttpOnly; SameSite=Strict; Max-Age={age}"
        return value + ("; Secure" if self.server.secure_cookies else "")

    def session(self, portal):
        return self.server.auth.authenticate(self.token(portal), portal)

    def serve_asset(self, path):
        # A manifest avoids exposing arbitrary files or secrets through path traversal.
        files = {"/assets/style.css": ("style.css", "text/css"),
                 "/assets/login.css": ("login.css", "text/css")}
        for module in ("app", "core", "resident", "technician", "admin", "login", "v2"):
            files[f"/assets/js/{module}.js"] = (f"js/{module}.js", "text/javascript")
        if path not in files:
            return self.respond(404, {"error": "文件不存在"})
        filename, mime = files[path]
        self.respond(200, (STATIC / filename).read_bytes(), mime + "; charset=utf-8")

    def do_GET(self):
        try:
            self.validate_host()
            url = urlparse(self.path)
            if url.path.startswith("/assets/"):
                return self.serve_asset(url.path)
            if url.path == "/":
                return self.respond(200, (STATIC / "entry.html").read_bytes(), "text/html; charset=utf-8")
            parts = url.path.strip("/").split("/")
            portal = parts[0]
            if portal not in PORTALS:
                return self.respond(404, {"error": "页面不存在"})
            if portal == "staff":
                if parts in (["staff"], ["staff", "login"]):
                    return self.redirect("/")
                if parts in (["staff", "admin"], ["staff", "technician"]):
                    return self.redirect(f"/{parts[1]}/app")
            if parts == [portal]:
                return self.redirect(f"/{portal}/login")
            if parts == [portal, "login"]:
                try:
                    return self.redirect(self.session(portal).user.home)
                except AuthenticationRequired:
                    return self.respond(200, (STATIC / "login.html").read_bytes(), "text/html; charset=utf-8")
            is_page = portal in APP_PORTALS and parts == [portal, "app"]
            try:
                session = self.session(portal)
            except AuthenticationRequired:
                if is_page:
                    return self.redirect(f"/{portal}/login")
                raise
            if is_page:
                if url.path != session.user.home:
                    raise AccessDenied("当前账号无权访问此工作台")
                return self.respond(200, (STATIC / "index.html").read_bytes(), "text/html; charset=utf-8")
            if url.path == f"/{portal}/api/session":
                return self.respond(200, {"user": session.user.public(), "csrf": session.csrf, "expires_at": session.expires_at})
            if url.path == f"/{portal}/api/snapshot":
                return self.respond(200, self.server.application.snapshot(session.user))
            if url.path == f"/{portal}/api/conversation":
                query = parse_qs(url.query)
                return self.respond(200, self.server.application.conversation(query.get("id", [""])[0], session.user))
            if url.path == f"/{portal}/api/audit":
                ticket_id = parse_qs(url.query).get("ticket_id", [""])[0]
                return self.respond(200, self.server.application.db.audit(ticket_id, session.user))
            if len(parts) == 5 and parts[1:3] == ["api","evidence"]:
                image = self.server.application.db.read_image(parts[3],parts[4],session.user)
                return self.respond(200,image["content"],image["mime_type"])
            self.respond(404, {"error": "接口不存在"})
        except AuthenticationRequired as exc:
            self.respond(401, {"error": str(exc)})
        except AccessDenied as exc:
            self.respond(403, {"error": str(exc)})
        except ValueError as exc:
            self.respond(400, {"error": str(exc)})
        except (OSError, sqlite3.Error, StorageError):
            self.respond(500, {"error": "暂时无法读取本地数据，请重试"})

    def do_POST(self):
        try:
            self.validate_host()
            if self.headers.get("Origin") not in (None, f"http://{self.headers.get('Host')}"):
                raise AccessDenied("不允许跨站操作")
            if self.headers.get_content_type() != "application/json":
                raise ValueError("请使用 JSON 请求")
            length = int(self.headers.get("Content-Length", "0"))
            limit = 4210000 if urlparse(self.path).path in {f"/{p}/api/upload" for p in PORTALS} else 16384
            if not 1 <= length <= limit:
                raise ValueError("请求大小无效")
            data = json.loads(self.rfile.read(length))
            if not isinstance(data, dict):
                raise ValueError("请求必须为 JSON 对象")
            path = urlparse(self.path).path
            parts = path.strip("/").split("/")
            if len(parts) != 3 or parts[0] not in PORTALS or parts[1] != "api":
                return self.respond(404, {"error": "接口不存在"})
            portal, _, route = parts
            if route == "login":
                token, session = self.server.auth.login(portal, data.get("username"), data.get("password"),
                                                       source=self.client_address[0], previous_token=self.token(portal))
                return self.respond(200, {"user": session.user.public(), "csrf": session.csrf},
                                    headers={"Set-Cookie": self.cookie(portal, token, self.server.auth.session_seconds)})
            session = self.session(portal)
            self.server.auth.check_csrf(session, self.headers.get("X-CSRF-Token"))
            if route == "logout":
                self.server.auth.logout(self.token(portal))
                return self.respond(200, {"ok": True}, headers={"Set-Cookie": self.cookie(portal)})
            if route == "chat":
                result = self.server.application.chat(data, session.user)
            elif route == "upload":
                result = self.server.application.upload(data, session.user)
            elif route == "action":
                result = self.server.application.action(data, session.user)
            else:
                return self.respond(404, {"error": "接口不存在"})
            self.respond(200, result)
        except LoginThrottled as exc:
            self.respond(429, {"error": str(exc)})
        except (AuthenticationRequired, InvalidCredentials) as exc:
            self.respond(401, {"error": str(exc)})
        except AccessDenied as exc:
            self.respond(403, {"error": str(exc)})
        except (ValueError, UnicodeError) as exc:
            self.respond(400, {"error": "请求格式无效" if isinstance(exc, (json.JSONDecodeError, UnicodeError)) else str(exc)})
        except (sqlite3.Error, StorageError):
            self.respond(500, {"error": "数据操作失败，请刷新后重试"})


def make_server(db, provider=DEFAULT_TEXT_PROVIDER, port=8000, *, secure_cookies=False):
    agent = DemoAgent() if provider == "demo" else Agent(load_provider(provider))
    vision = Vision.configured(allow_shared_key=provider != "demo")
    application = MaintenanceService(db, SQLiteConversations(db), agent, provider, vision)
    auth = AuthService(SQLiteAccounts(db), PBKDF2Passwords())
    server = ThreadingHTTPServer(("127.0.0.1", port), Handler)
    server.application, server.auth, server.secure_cookies = application, auth, secure_cookies
    return server


def main():
    parser = argparse.ArgumentParser(description="SLAI 住户、维修工、管理员独立登录工作台")
    parser.add_argument("--db", type=Path, default=DEFAULT_DB)
    parser.add_argument("--port", type=int, default=8000)
    parser.add_argument("--provider", choices=["demo", *PROVIDERS], default=DEFAULT_TEXT_PROVIDER,
                        help="文字模型，默认 deepseek")
    parser.add_argument("--init-demo-accounts", action="store_true", help="创建缺失的演示账号，并将随机密码写入数据库旁的私有文件")
    parser.add_argument("--secure-cookies", action="store_true", help="仅在 HTTPS 环境发送会话 Cookie")
    args = parser.parse_args()
    try:
        db = Database(args.db)
        server = make_server(db, args.provider, args.port, secure_cookies=args.secure_cookies)
        if args.init_demo_accounts:
            credentials = initialize_demo_accounts(server.auth, db)
            print(f"新建演示账号文件：{credentials}" if credentials else "演示账号已存在，未修改密码。", flush=True)
    except (ValueError, OSError, sqlite3.Error, StorageError) as exc:
        parser.exit(1, f"启动失败：{exc}\n")
    base = f"http://127.0.0.1:{server.server_port}"
    text_provider = server.application.agent
    text_model = "离线 Demo" if args.provider == "demo" else f"{text_provider.provider.name} / {text_provider.provider.model}"
    vision = server.application.vision
    vision_model = f"OpenAI / {vision.model}" if vision else "未配置"
    print(f"文字模型：{text_model}\n图片识别：{vision_model}", flush=True)
    print(f"住户登录：{base}/resident/login\n维修工登录：{base}/technician/login\n管理员登录：{base}/admin/login", flush=True)
    stopped = Event()

    def maintenance():
        while not stopped.wait(60):
            try:
                db.archive_self_service()
            except StorageError:
                print("周期归档暂时失败，下一周期重试", flush=True)

    worker = Thread(target=maintenance, daemon=True)
    worker.start()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        stopped.set()
        server.server_close()


if __name__ == "__main__":
    main()
