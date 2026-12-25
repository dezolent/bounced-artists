"""Select one reviewed source at build time, before any network fetch."""
import json
import os
from pathlib import Path

from contract import ENVIRONMENT, revision

root = Path(__file__).parent
key = os.environ.get("SCRAPER_PROVIDER")
rows = json.loads((root / "sources.json").read_text())
if key not in ENVIRONMENT or sorted(row["platform"] for row in rows) != sorted(ENVIRONMENT):
    raise SystemExit("Expected one exact manifest key in SCRAPER_PROVIDER")
row = next(row for row in rows if row["platform"] == key)
if (row["repository"] != f"omkarcloud/{key.replace('_', '-')}-scraper"
        or revision(row["revision"]) == "unknown"):
    raise SystemExit("Invalid repository or source pin")
(root / "selected.json").write_text(json.dumps([row]))
