import time

from storage.sqlite.database import one


class SQLiteAccounts:
    def __init__(self, db):
        self.db = db
        with db.connection() as conn:
            conn.executescript("""
                CREATE TABLE IF NOT EXISTS accounts (
                    id TEXT PRIMARY KEY, username TEXT UNIQUE NOT NULL,
                    name TEXT NOT NULL, role TEXT NOT NULL CHECK(role IN ('resident','admin','technician')),
                    unit_id TEXT REFERENCES units(id), technician_id TEXT REFERENCES technicians(id),
                    password_hash TEXT NOT NULL, enabled INTEGER NOT NULL DEFAULT 1,
                    CHECK((role='resident' AND unit_id IS NOT NULL AND technician_id IS NULL)
                       OR (role='technician' AND technician_id IS NOT NULL AND unit_id IS NULL)
                       OR (role='admin' AND unit_id IS NULL AND technician_id IS NULL))
                );
                CREATE TABLE IF NOT EXISTS login_sessions (
                    token_hash TEXT PRIMARY KEY, account_id TEXT NOT NULL REFERENCES accounts(id),
                    portal TEXT NOT NULL, csrf TEXT NOT NULL, expires_at INTEGER NOT NULL
                );
                CREATE INDEX IF NOT EXISTS sessions_expiry ON login_sessions(expires_at);
            """)

    def find_account(self, username):
        with self.db.connection() as conn:
            return one(conn, "SELECT * FROM accounts WHERE username = ?", (username,))

    def add_account(self, account):
        with self.db.connection(write=True) as conn:
            conn.execute("""INSERT INTO accounts(id,username,name,role,unit_id,technician_id,password_hash)
                VALUES (:id,:username,:name,:role,:unit_id,:technician_id,:password_hash)""", account)

    def save_session(self, token_hash, account_id, portal, csrf, expires_at):
        with self.db.connection(write=True) as conn:
            conn.execute("DELETE FROM login_sessions WHERE expires_at <= ?", (int(time.time()),))
            conn.execute("INSERT INTO login_sessions VALUES (?, ?, ?, ?, ?)",
                         (token_hash, account_id, portal, csrf, expires_at))

    def get_session(self, token_hash):
        with self.db.connection() as conn:
            return one(conn, """SELECT s.*, a.username, a.name, a.role, a.unit_id, a.technician_id,
                a.enabled FROM login_sessions s JOIN accounts a ON a.id=s.account_id WHERE s.token_hash=?""", (token_hash,))

    def delete_session(self, token_hash):
        with self.db.connection(write=True) as conn:
            conn.execute("DELETE FROM login_sessions WHERE token_hash = ?", (token_hash,))
