import json


class SQLiteConversations:
    def __init__(self, db):
        self.db = db
        with db.connection(write=True) as conn:
            conn.execute("""CREATE TABLE IF NOT EXISTS web_conversations (
                id TEXT PRIMARY KEY, unit_id TEXT NOT NULL, payload TEXT NOT NULL,
                owner_id TEXT
            )""")
            columns = {row[1] for row in conn.execute("PRAGMA table_info(web_conversations)")}
            if "owner_id" not in columns:
                conn.execute("ALTER TABLE web_conversations ADD COLUMN owner_id TEXT")
            conn.execute("CREATE INDEX IF NOT EXISTS conversations_owner ON web_conversations(owner_id)")

            conn.execute("""CREATE TABLE IF NOT EXISTS web_chat_requests (
                owner_id TEXT NOT NULL, message_id TEXT NOT NULL, conversation_id TEXT NOT NULL REFERENCES web_conversations(id),
                PRIMARY KEY(owner_id,message_id)
            )""")

    def prior_request(self, owner_id, message_id):
        with self.db.connection() as conn:
            row = conn.execute("SELECT conversation_id FROM web_chat_requests WHERE owner_id=? AND message_id=?",
                               (owner_id,message_id)).fetchone()
            return row[0] if row else None

    def record_request(self, owner_id, message_id, conversation_id):
        with self.db.connection(write=True) as conn:
            conn.execute("INSERT INTO web_chat_requests VALUES (?,?,?)",(owner_id,message_id,conversation_id))

    def active(self, owner_id):
        with self.db.connection() as conn:
            row = conn.execute("""SELECT payload FROM web_conversations WHERE owner_id=? ORDER BY rowid DESC LIMIT 1""",
                               (owner_id,)).fetchone()
            return json.loads(row[0]) if row else None

    def get(self, conversation_id, owner_id):
        with self.db.connection() as conn:
            row = conn.execute("SELECT payload FROM web_conversations WHERE id = ? AND owner_id = ?",
                               (conversation_id, owner_id)).fetchone()
        return json.loads(row["payload"]) if row else None

    def save(self, conversation_id, unit_id, owner_id, payload):
        with self.db.connection(write=True) as conn:
            cursor = conn.execute("""INSERT INTO web_conversations(id, unit_id, owner_id, payload)
                VALUES (?, ?, ?, ?) ON CONFLICT(id) DO UPDATE SET payload=excluded.payload
                WHERE web_conversations.owner_id=excluded.owner_id""",
                (conversation_id, unit_id, owner_id, json.dumps(payload, ensure_ascii=False)))
            if cursor.rowcount != 1:
                raise ValueError("不能更新其他账号的会话")
