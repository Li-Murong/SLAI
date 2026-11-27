from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
CATALOG = ROOT / "catalog"
RULES = ROOT / "rules"
DEFAULT_DB = ROOT / "data" / "maintenance.sqlite3"
