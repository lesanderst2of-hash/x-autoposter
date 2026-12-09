"""Apply a shipped profile locally; never connect accounts or enable publishing."""

import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from xautoposter.config import load, validate  # noqa: E402
from xautoposter.planning import PROFILES  # noqa: E402
from xautoposter.security import atomic_write  # noqa: E402

root = Path(__file__).resolve().parents[1]
parser = argparse.ArgumentParser()
parser.add_argument("profile", choices=PROFILES)
args = parser.parse_args()
path = root / "config/settings.json"
cfg = load(path)
cfg["schedule"].update(PROFILES[args.profile])
validate(cfg)
workflow = root / ".github/workflows/autopost.yml"
text = workflow.read_text(encoding="utf-8")
old_line = next((line for line in text.splitlines() if line.strip().startswith("- cron:")), None)
new_line = "    - cron: '" + cfg["schedule"]["cron_utc"] + "'"
atomic_write(path, json.dumps(cfg, ensure_ascii=False, indent=2) + "\n")
if old_line is not None:
    atomic_write(workflow, text.replace(old_line, new_line))
print(
    "Profile applied locally. Publishing remains controlled by AUTOPOST_ENABLED and database pause."
)
