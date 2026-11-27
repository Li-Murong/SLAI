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
