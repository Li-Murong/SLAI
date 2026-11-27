"""Explicit local account initialization; never uses shared/default passwords."""
import os
import secrets

from storage.catalog import employees


def initialize_demo_accounts(auth, db):
    snapshot = db.snapshot()
    specs = [(person["employee_id"], person["name"], "admin", None, None)
             for person in employees() if person["role"] == "admin"]
    specs += [(f"resident{unit['id'].lower()}", f"{unit['id']} 房住户", "resident", unit["id"], None)
              for unit in snapshot["units"]]
    specs += [(f"tech{person['id'].lower()}", person["name"], "technician", None, person["id"])
              for person in snapshot["technicians"]]
    missing = [spec for spec in specs if not auth.accounts.find_account(spec[0])]
    if not missing:
        return None
    # The file is private and ignored together with the database directory.
    credential_path = db.path.with_name(f"{db.path.stem}.accounts-{secrets.token_hex(3)}.txt")
    fd = os.open(credential_path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as stream:
        stream.write("SLAI 本地演示账号（请妥善保管；再次初始化不会重置已有密码）\n\n")
        for username, name, role, unit_id, technician_id in missing:
            password = secrets.token_urlsafe(15)
            auth.create_account(username, password, name, role, unit_id, technician_id)
            portal = "/resident/login" if role == "resident" else "/staff/login"
            stream.write(f"{name} | {portal} | 账号：{username} | 密码：{password}\n")
            stream.flush()
    return credential_path
