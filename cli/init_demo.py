"""Initialize or explicitly reset an isolated, local demonstration database."""

import argparse
import shutil
from pathlib import Path

from maintenance.services.auth import AuthService
from storage.bootstrap import initialize_demo_accounts
from storage.passwords import PBKDF2Passwords
from storage.sqlite.accounts import SQLiteAccounts
from storage.sqlite.database import Database


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", type=Path, default=Path("data/demo.sqlite3"))
    parser.add_argument(
        "--reset-demo",
        action="store_true",
        help="删除指定 *.demo.sqlite3 或 demo.sqlite3 及其演示审计文件；请先关闭服务器",
    )
    args = parser.parse_args()
    path = args.db
    if args.reset_demo:
        if not (path.name == "demo.sqlite3" or path.name.endswith(".demo.sqlite3")):
            parser.error("重置只允许 demo.sqlite3 或 *.demo.sqlite3")
        for suffix in ("", "-wal", "-shm", "-journal"):
            path.with_name(path.name + suffix).unlink(missing_ok=True)
        audit = path.with_name(path.stem + ".tickets")
        if audit.exists():
            shutil.rmtree(audit)
        for credentials in path.parent.glob(path.stem + ".accounts-*.txt"):
            credentials.unlink()
    db = Database(path)
    creds = initialize_demo_accounts(AuthService(SQLiteAccounts(db), PBKDF2Passwords()), db)
    snapshot = db.snapshot()
    print(f"{len(snapshot['units'])} 户，{len(snapshot['technicians'])} 位维修工。数据库 {path}")
    print(f"新建演示账号文件 {creds}" if creds else "演示账号已存在。")


if __name__ == "__main__":
    main()
