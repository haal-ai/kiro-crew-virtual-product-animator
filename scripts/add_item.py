#!/usr/bin/env python3
"""Register published (or publishable) content into the VPA catalog.

Usage:
    python3 scripts/add_item.py item.json [item2.json ...]
    cat item.json | python3 scripts/add_item.py -

Each file is either a catalog item object or {"items": [...]}. Re-importing an
existing slug updates its descriptive fields but keeps status, package and link.

Typical item:
    {"id": "weekly-ai-magazine-2026-01-15", "stream": "market-news",
     "kind": "other", "title": "Weekly AI magazine — 2026-01-15",
     "summary": "...", "url": "https://example.com/news/weekly",
     "date": "2026-01-15"}
"""

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from backend import catalog, db  # noqa: E402


def load_items(path: str) -> list[dict]:
    text = sys.stdin.read() if path == "-" else Path(path).expanduser().read_text()
    data = json.loads(text)
    if isinstance(data, dict) and isinstance(data.get("items"), list):
        return data["items"]
    if isinstance(data, dict):
        return [data]
    if isinstance(data, list):
        return data
    raise ValueError(f"{path}: expected an item object or {{\"items\": [...]}}")


def main(argv: list[str]) -> int:
    if not argv:
        print(__doc__)
        return 2
    db.init_db()
    conn = db.get_db()
    try:
        items: list[dict] = []
        for path in argv:
            items += load_items(path)
        result = catalog.import_items(conn, items)
        conn.commit()
        print(json.dumps(result, indent=2))
        return 0 if result["ok"] else 1
    finally:
        conn.close()


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
