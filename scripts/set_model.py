"""Update a verified local model profile without connecting accounts or raising budgets."""

import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from xautoposter.config import load, validate  # noqa: E402
from xautoposter.models import MODEL_PROFILES, select_model  # noqa: E402
from xautoposter.security import atomic_write  # noqa: E402

p = argparse.ArgumentParser(description=__doc__)
p.add_argument("model", choices=MODEL_PROFILES)
p.add_argument("--config", default="config/settings.json")
args = p.parse_args()
cfg = select_model(load(args.config), args.model)
validate(cfg)
atomic_write(args.config, json.dumps(cfg, ensure_ascii=False, indent=2) + "\n")
print("Local model profile updated; budgets preserved; accounts remain unconnected.")
