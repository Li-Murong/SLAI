"""Load the equipment catalog inside the database initialization transaction."""
from datetime import date

from storage.catalog import rows

SCHEMA = """
CREATE TABLE IF NOT EXISTS device_types (
    device_type_id TEXT PRIMARY KEY NOT NULL, display_name TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS device_models (
    model_id TEXT PRIMARY KEY NOT NULL, device_type_id TEXT NOT NULL REFERENCES device_types,
    model_name TEXT NOT NULL, reference_cost_cents INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS unit_devices (
    device_id TEXT PRIMARY KEY NOT NULL, unit_id TEXT NOT NULL REFERENCES units,
    model_id TEXT NOT NULL REFERENCES device_models, location TEXT NOT NULL,
    installed_on TEXT, removed_on TEXT
);
CREATE TABLE IF NOT EXISTS warranties (
    device_id TEXT PRIMARY KEY REFERENCES unit_devices, starts_on TEXT NOT NULL, ends_on TEXT NOT NULL,
    coverage TEXT NOT NULL, exclusions TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS unit_devices_room ON unit_devices(unit_id, removed_on);
"""
ASSET_QUERY = """
    SELECT d.*, m.device_type_id, m.model_name, t.display_name, m.reference_cost_cents, w.starts_on AS warranty_start, w.ends_on AS warranty_end,
           w.coverage AS warranty_coverage, w.exclusions AS warranty_exclusions
    FROM unit_devices d JOIN device_models m USING(model_id)
    JOIN device_types t USING(device_type_id) LEFT JOIN warranties w USING(device_id)
"""


def load_catalog(conn):
    for key, label in rows("equipment/device_types", ["device_type_id", "display_name"]):
        if not label:
            raise ValueError(f"{key} 缺少设备类型名称")
        conn.execute("""INSERT INTO device_types VALUES (?, ?) ON CONFLICT(device_type_id)
                        DO UPDATE SET display_name=excluded.display_name""", (key, label))
    for key, kind, label, cost in rows("equipment/device_models", ["model_id", "device_type_id", "model_name", "reference_cost_cents"]):
        if not label:
            raise ValueError(f"{key} 缺少型号名称")
        cursor = conn.execute("""INSERT INTO device_models VALUES (?, ?, ?, ?) ON CONFLICT(model_id)
            DO UPDATE SET model_name=excluded.model_name, reference_cost_cents=excluded.reference_cost_cents WHERE device_type_id=excluded.device_type_id""",
            (key, kind, label, int(cost)))
        if not cursor.rowcount:
            raise ValueError(f"{key} 型号不能改为其他设备类型")
    for key, unit, model, location, start, end in rows("equipment/unit_devices",
            ["device_id", "unit_id", "model_id", "location", "installed_on", "removed_on"]):
        if not location:
            raise ValueError(f"{key} 缺少安装位置")
        dates = [date.fromisoformat(value) for value in (start, end) if value]
        if len(dates) == 2 and dates[1] < dates[0]:
            raise ValueError(f"{key} 拆除日期早于安装日期")
        cursor = conn.execute("""INSERT INTO unit_devices VALUES (?, ?, ?, ?, ?, ?) ON CONFLICT(device_id)
            DO UPDATE SET device_id=excluded.device_id
            WHERE unit_id=excluded.unit_id AND model_id=excluded.model_id""",
            (key, unit, model, location, start or None, end or None))
        if not cursor.rowcount:
            raise ValueError(f"{key} 不能复用于其他房间或型号")
    conn.executemany("INSERT OR IGNORE INTO warranties VALUES (?, ?, ?, ?, ?)",
                     rows("equipment/warranties", ["device_id", "starts_on", "ends_on", "coverage", "exclusions"]))
