"""Cheap structural checks without network; useful in CI and before upload."""

import json
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from xautoposter.config import load  # noqa: E402

root = Path(__file__).resolve().parents[1]
settings = load(root / "config/settings.json")
workflow = (root / ".github/workflows/autopost.yml").read_text(encoding="utf-8")
if re.search(r"^  schedule:", workflow, re.M):
    if "    - cron: '" + settings["schedule"]["cron_utc"] + "'" not in workflow:
        raise SystemExit("Cron mismatch: run python scripts/sync_schedule.py")
else:
    # Production moved to the checked-in server timer; Actions remain manual.
    # Do not advise restoring an Actions cron and creating a second publisher.
    timer = root / "deploy/x-autoposter.timer"
    if ("Scheduled production runs are owned by the DigitalOcean systemd timer." not in workflow
            or not re.search(r"^  workflow_dispatch:", workflow, re.M)
            or not timer.is_file()
            or "OnCalendar=" not in timer.read_text(encoding="utf-8")):
        raise SystemExit("No declared production scheduler or manual Actions trigger")
core = (root / "xautoposter/schema.sql").read_text(encoding="utf-8")
postgres = (root / "sql/supabase.sql").read_text(encoding="utf-8")
if core.replace("CREATE VIEW IF NOT EXISTS", "CREATE OR REPLACE VIEW") not in postgres:
    raise SystemExit("Bundled and Supabase schema differ")
# A deployed checkout also contains third-party/runtime files. Only inspect
# project sources, as CI does before a virtual environment is installed here.
def project_files(pattern):
    excluded = {".venv", "venv", "node_modules", ".git", "__pycache__", "reports"}
    return (p for p in root.rglob(pattern)
            if not p.name.startswith("._") and not excluded.intersection(p.relative_to(root).parts))


for path in project_files("*.json"):
    json.loads(path.read_text(encoding="utf-8"))
for path in (root / "xautoposter").glob("*.py"):
    if path.name.startswith("._"):  # macOS archive metadata, not Python source
        continue
    compile(path.read_text(encoding="utf-8"), str(path), "exec")
if re.search(
    r"sk-(?:proj-)?[A-Za-z0-9_-]{24,}",
    "\n".join(p.read_text(encoding="utf-8") for p in project_files("*.py")),
):
    raise SystemExit("Potential API key in project")
print("Structure, configuration, schedule, schema and source checks passed")
