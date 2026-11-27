"""Shared rule settings for the domain and the report extractor."""
import json

from maintenance.config import RULES


def read_rule(name):
    return json.loads((RULES / f"{name}.json").read_text(encoding="utf-8"))


SAFETY = read_rule("safety")
HAZARDS = {row["signal"] for row in SAFETY["signals"]}
