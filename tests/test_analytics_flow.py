"""Offline contract from real-shaped evidence to a reviewed isolated trial.

All counts, provider responses and IDs below are synthetic fixtures.
"""

import contextlib
import io
import json
from datetime import timedelta
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from xautoposter.analytics import AnalyticsError, Store, analyse, dated, import_csv
from xautoposter.analytics_cli import main
from xautoposter.analytics_learning import decide, propose, save_report, trial_config
from xautoposter.config import load
from xautoposter.content_categories import BASELINE_MIX

ACCOUNT = "1234567890123456789"
NOW = dated("2026-10-18T00:00:00Z")


class FeedbackFlowTests(unittest.TestCase):
    def test_evidence_to_weekly_to_isolated_trial_and_restore(self):
        store = Store.local(":memory:")
        self.addCleanup(store.conn.close)
        store.install_local()
        for number in range(12):
            post = f"p{number}"
            xid = str(2111000000000000000 + number)
            store.register(
                local_id=post,
                account_id=ACCOUNT,
                x_id=xid,
                identity_basis="owner_csv",
                text="来源明确的一个具体变化。",
                content_type="tool_share",
                published_at=NOW - timedelta(hours=30),
                now=NOW,
            )
            store.checkpoints(post, "csv")
            csv = (
                "post_id,account_id,x_id,source_updated_at,observed_at,impressions,likes,replies,reposts,quotes\n"
                f"{post},{ACCOUNT},{xid},2026-10-17T19:00:00Z,2026-10-18T00:00:00Z,1000,{number},2,1,0\n"
            )
            import_csv(store, csv.encode(), "posts", ACCOUNT, NOW, apply=True)
        rid, report = save_report(store, ACCOUNT, NOW, provider="csv")
        self.assertEqual(report["conclusion"], "descriptive_only")
        self.assertEqual(report["content_types"][0]["per_1000"]["likes"], 5.5)
        self.assertFalse(store.rows("SELECT * FROM analytics_operations"))
        proposal = {
            "hypothesis": "观察到的关系仍需隔离测试，可能与具体开头有关。",
            "writing_focus": "concise_detail",
            "content_mix": dict(BASELINE_MIX),
            "posting_hours": [9, 20],
            "exploration_percent": 30,
            "evidence_post_ids": ["p11"],
        }
        sid = propose(store, rid, proposal, NOW)
        cfg = load(Path(__file__).resolve().parents[1] / "config/settings.json")
        with self.assertRaises(AnalyticsError):
            trial_config(store, sid, ACCOUNT, cfg, NOW)
        decide(
            store, sid, "approve", "owner-review-fixture", NOW, expires_at=NOW + timedelta(days=7)
        )
        isolated, brief = trial_config(store, sid, ACCOUNT, cfg, NOW)
        self.assertNotEqual(isolated["editorial"]["style"], cfg["editorial"]["style"])
        self.assertEqual(isolated["schedule"], cfg["schedule"])
        self.assertFalse(brief["production_changed"])
        store.register(
            local_id="trial",
            account_id=ACCOUNT,
            x_id="2111000000000000019",
            identity_basis="owner_csv",
            text="独立审核后才可能发布的试验夹具。",
            published_at=NOW + timedelta(hours=1),
            now=NOW + timedelta(hours=2),
            strategy_id=sid,
            copy_version="reviewed-trial-fixture",
        )
        store.snapshot(
            "trial",
            "csv",
            NOW + timedelta(hours=27),
            NOW + timedelta(hours=26),
            {"impressions": 1000, "likes": 20},
            x_id="2111000000000000019",
        )
        compared = analyse(store, ACCOUNT, NOW + timedelta(hours=28), provider="csv")
        self.assertEqual({r["label"] for r in compared["strategies"]}, {"baseline", sid})
        self.assertEqual(
            next(g for g in compared["strategies"] if g["label"] == sid)["confidence"],
            "insufficient",
        )
        decide(store, sid, "revoke", "owner-restored", NOW + timedelta(hours=28))
        with self.assertRaises(AnalyticsError):
            trial_config(store, sid, ACCOUNT, cfg, NOW + timedelta(hours=29))
        self.assertEqual(len(store.rows("SELECT * FROM analytics_snapshots")), 13)

    def test_cli_local_only_has_no_credential_reads_or_network(self):
        with tempfile.TemporaryDirectory() as tmp, patch.dict("os.environ", {}, clear=True):
            db = str(Path(tmp) / "feedback.db")
            for command in (["init-local"], ["weekly", "--provider", "csv"]):
                output = io.StringIO()
                with contextlib.redirect_stdout(output):
                    self.assertEqual(main(["--db", db, "--account", ACCOUNT, *command]), 0)
                value = json.loads(output.getvalue())
                if command[0] == "weekly":
                    self.assertEqual(value["ai_calls"], 0)
                    self.assertEqual(value["report"]["conclusion"], "insufficient")

    def test_cli_never_installs_cloud_schema(self):
        with (
            patch(
                "xautoposter.analytics_cli.cloud_store",
                side_effect=AssertionError("production connection"),
            ),
            contextlib.redirect_stdout(io.StringIO()) as output,
        ):
            self.assertEqual(main(["--cloud", "--account", ACCOUNT, "init-local"]), 1)
        self.assertEqual(
            json.loads(output.getvalue())["error"], "production_migration_never_implicit"
        )
