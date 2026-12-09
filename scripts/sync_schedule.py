"""Synchronize configured UTC cron with checked-in Actions schedule without third-party YAML."""

import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from xautoposter.config import load  # noqa: E402
from xautoposter.security import atomic_write  # noqa: E402

root = Path(__file__).resolve().parents[1]
cfg = load(root / "config/settings.json")
cron = cfg["schedule"]["cron_utc"]
if not re.fullmatch(r"[0-9*,/ -]+", cron) or len(cron.split()) != 5:
    raise ValueError("cron_utc must be a numeric 5-field POSIX cron expression")
p = root / ".github/workflows/autopost.yml"
s, n = re.subn(
    r"(?m)^    - cron: '[^']+'$", "    - cron: '" + cron + "'", p.read_text(encoding="utf-8")
)
if n != 1:
    raise ValueError("Expected exactly one schedule entry")
atomic_write(p, s)
print("Schedule synchronized (UTC):", cron)
