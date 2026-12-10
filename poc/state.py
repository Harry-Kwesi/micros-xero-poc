"""Tiny run ledger so a location/day is never posted twice (Xero's
Idempotency-Key header is the second line of defence)."""
import json
from pathlib import Path


class State:
    def __init__(self, path):
        self.path = Path(path)
        self.data = json.loads(self.path.read_text()) if self.path.exists() else {}

    def posted(self, key):
        return self.data.get(key)

    def mark(self, key, info):
        self.data[key] = info
        self.path.write_text(json.dumps(self.data, indent=2))
