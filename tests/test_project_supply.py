"""Offline local dossiers reach existing ranking/audit gates; never create truth."""

import copy
import json
import os
import tempfile
import unittest
from datetime import timedelta
from pathlib import Path
from unittest.mock import patch

from test_system import Base, NOW, NoNetwork
from xautoposter.collectors import Collector
from xautoposter.ai import BudgetExceeded
from xautoposter.config import load, validate
from xautoposter.project_supply import ProjectSourceError, load_project_bundle, prepare_snapshot_digests
from xautoposter.util import digest, iso


def project_entry(now=NOW):
    text = ("PaperDock 桌面版已公开发布。项目把本地文档导入可搜索的目录，并保留文件原位置。"
            "当前版本只支持单人本地使用，不支持多人共享。以上是虚构的离线测试官方资料，"
            "不是已联网核验的真实产品，也不表示本账号亲自使用。")
    return {"project_name": "PaperDock", "url": "https://example.org/docs/1",
            "title": "PaperDock 桌面版使用说明", "summary": text,
            "published_at": iso(now - timedelta(hours=1)), "observed_at": iso(now),
            "reviewed_at": iso(now), "snapshot_sha256": digest(text),
            "capability_quote": "项目把本地文档导入可搜索的目录，并保留文件原位置",
            "limitation_quote": "当前版本只支持单人本地使用，不支持多人共享",
            "release_status": "shipped", "status_quote": "PaperDock 桌面版已公开发布",
            "relationship": "none_declared"}


def project_source(path, *, enabled=True):
    return {"id": "local-project-docs", "kind": "local_project", "url": "https://example.org/",
            "allowed_domains": ["example.org"], "file": str(path), "publisher": "Fixture project docs",
            "trust": .95, "primary": True, "enabled": enabled}


class ProjectSourceTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.path = Path(self.temp.name) / "projects.json"
        self.cfg = load()
        self.src = project_source(self.path)

    def tearDown(self):
        self.temp.cleanup()

    def write(self, entries):
        self.path.write_text(json.dumps({"version": 1, "entries": entries}, ensure_ascii=False))

    def load(self):
        return load_project_bundle(self.src, NOW, self.cfg["collection"])

    def test_opt_in_source_validates_and_reads_without_network(self):
        self.write([project_entry()])
        self.cfg["sources"] = [self.src]
        with patch("socket.getaddrinfo", side_effect=AssertionError("No DNS")):
            validate(self.cfg)
            collector = Collector(NoNetwork(), self.cfg)
            news = collector.collect(NOW)
        self.assertEqual(len(news), 1)
        self.assertEqual(news[0]["project_context"]["editorial_purpose"], "project_intro")
        self.assertEqual(news[0]["published_at"], project_entry()["published_at"])
        self.assertEqual(news[0]["summary"], project_entry()["summary"])
        self.assertEqual(collector.diagnostics[0]["project_supply"]["valid_snapshots"], 1)

    def test_default_configuration_has_no_enabled_project_intake(self):
        self.assertFalse(any(src.get("kind") == "local_project" and src.get("enabled")
                             for src in self.cfg["sources"]))
        self.cfg["sources"] = [{**self.src, "enabled": False}]
        with patch("xautoposter.project_supply._read", side_effect=AssertionError("Disabled intake")):
            self.assertEqual(Collector(NoNetwork(), self.cfg).collect(NOW), [])

    def test_missing_quotes_false_digest_unknown_claims_and_private_url_rejected(self):
        cases = [
            ({"capability_quote": "这项功能根本没有出现在所提供的原始文档里面"}, "project_quote_not_in_snapshot"),
            ({"snapshot_sha256": "0" * 64}, "project_snapshot_mismatch"),
            ({"release_status": "unknown"}, "project_release_status_missing"),
            ({"url": "https://127.0.0.1/docs/1"}, "project_official_domain_mismatch"),
            ({"url": "https://unrelated.example/docs/1"}, "project_official_domain_mismatch"),
            ({"url": "https://example.org/docs/1?token=secret"}, "project_official_domain_mismatch"),
            ({"relationship": "unknown"}, "project_relationship_missing"),
            ({"unexpected": "override review"}, "project_fields_missing_or_unknown"),
            ({"reviewed_at": iso(NOW + timedelta(minutes=1))}, "project_dates_invalid"),
            ({"summary": "too short"}, "project_text_incomplete_or_oversize"),
        ]
        for changed, reason in cases:
            with self.subTest(reason=reason):
                self.write([{**project_entry(), **changed}])
                rows, diagnostic = self.load()
                self.assertEqual(rows, [])
                self.assertEqual(diagnostic["rejection_counts"], {reason: 1})

    def test_reading_old_docs_does_not_make_publication_fresh(self):
        entry = project_entry(NOW - timedelta(days=10))
        entry.update(observed_at=iso(NOW), reviewed_at=iso(NOW))
        self.write([entry])
        rows, diagnostic = self.load()
        self.assertEqual(rows, [])
        self.assertEqual(diagnostic["rejection_counts"], {"project_evidence_expired": 1})

    def test_duplicate_and_oversize_do_not_truncate_into_claimed_complete_evidence(self):
        self.write([project_entry(), project_entry()])
        rows, diagnostic = self.load()
        self.assertEqual(len(rows), 1)
        self.assertEqual(diagnostic["rejection_counts"], {"project_duplicate_source": 1})
        entry = project_entry()
        entry["summary"] += "资料" * 6000
        entry["snapshot_sha256"] = digest(entry["summary"])
        self.write([entry])
        self.assertEqual(self.load()[1]["rejection_counts"], {"project_text_incomplete_or_oversize": 1})

    def test_unreadable_bundle_is_fixed_safe_diagnostic(self):
        self.cfg["sources"] = [self.src]
        collector = Collector(NoNetwork(), self.cfg)
        self.assertEqual(collector.collect(NOW), [])
        row = collector.diagnostics[0]
        self.assertEqual(row["reason"], "project_bundle_unreadable")
        self.assertNotIn(self.temp.name, json.dumps(row))
        self.path.write_text("x" * 262145)
        with self.assertRaises(ProjectSourceError) as raised:
            self.load()
        self.assertEqual(raised.exception.code, "project_bundle_size")

    def test_malformed_field_types_reject_only_that_entry(self):
        for key in ("url", "summary", "snapshot_sha256", "published_at", "reviewed_at",
                    "observed_at", "project_name", "capability_quote"):
            for invalid in (None, [], {}, 123):
                with self.subTest(key=key, value=invalid):
                    self.write([{**project_entry(), key: invalid}, project_entry()])
                    rows, diagnostic = self.load()
                    self.assertEqual(len(rows), 1)
                    self.assertEqual(sum(diagnostic["rejection_counts"].values()), 1)

    def test_prepare_creates_private_copy_without_changing_dates_or_overwriting(self):
        original = {**project_entry(), "snapshot_sha256": ""}
        self.write([original])
        before = self.path.read_bytes()
        destination = self.path.parent / "reviewed.json"
        source = {**self.src, "enabled": False}
        with (patch("socket.getaddrinfo", side_effect=AssertionError("No network")),
              patch("xautoposter.project_supply.os.open", wraps=os.open) as opened):
            diagnostic = prepare_snapshot_digests(source, destination, NOW, self.cfg["collection"])
        opened.assert_any_call(destination, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0), 0o600)
        prepared = json.loads(destination.read_text())["entries"][0]
        self.assertEqual(diagnostic["valid_snapshots"], 1)
        self.assertEqual(self.path.read_bytes(), before)
        self.assertEqual(prepared, {**original, "snapshot_sha256": digest(original["summary"])})
        if os.name == "posix":
            self.assertEqual(destination.stat().st_mode & 0o777, 0o600)
        with self.assertRaises(ProjectSourceError) as raised:
            prepare_snapshot_digests(source, destination, NOW, self.cfg["collection"])
        self.assertEqual(raised.exception.code, "project_prepare_destination_exists_or_unwritable")
        with self.assertRaises(ProjectSourceError) as raised:
            prepare_snapshot_digests(self.src, destination, NOW, self.cfg["collection"])
        self.assertEqual(raised.exception.code, "project_prepare_requires_disabled_source")


class ProjectPipelineTests(Base):
    def setUp(self):
        super().setUp()
        self.path = Path(self.temp.name) / "projects.json"
        self.path.write_text(json.dumps({"version": 1, "entries": [project_entry()]}))
        self.cfg["sources"] = [project_source(self.path)]
        self.pipeline.collector = Collector(NoNetwork(), self.cfg)
        original_rank = self.ai.rank

        def rank(news, recent, now):
            return [{**row, "content_type": "project_intro"} for row in original_rank(news, recent, now)]

        original_compose = self.ai.compose

        def compose(clusters, now, recent=None):
            result = original_compose(clusters, now, recent)
            for draft in result:
                draft["body"] = "PaperDock 想解决的是本地文档难找的问题：建立搜索目录，但暂时不能多人协作。"
            return result

        self.ai.rank, self.ai.compose = rank, compose

    def test_project_intake_rank_compose_audit_ready_preserves_evidence_and_budget(self):
        original_cfg = copy.deepcopy(self.cfg)
        stats = {"generated": 0}
        self.pipeline.generate(NOW, "project-supply-offline", 1, stats)
        posts = self.db.posts(["ready"])
        self.assertEqual(len(posts), 1)
        evidence = json.loads(posts[0]["evidence_json"])
        self.assertEqual(evidence["content_category"]["content_type"], "project_intro")
        self.assertEqual(evidence["news"][0]["project_context"]["official_url"], project_entry()["url"])
        self.assertEqual(evidence["news"][0]["summary"], project_entry()["summary"])
        self.assertEqual(stats["project_supply"]["rank_input"], 1)
        self.assertEqual(stats["project_supply"]["selected"], 1)
        self.assertEqual(stats["generated_by_content_type"]["project_intro"], 1)
        self.assertEqual(self.ai.calls, 3)
        self.assertEqual(self.buffer.create_calls, 0)
        self.assertEqual(self.cfg, original_cfg)

    def test_low_score_project_does_not_fill_project_mix_or_repeat_same_frame(self):
        original_rank = self.ai.rank
        self.ai.rank = lambda *args: [{**row, "value_score": 1} for row in original_rank(*args)]
        stats = {"generated": 0}
        self.pipeline.generate(NOW, "project-low-offline", 1, stats)
        self.assertEqual(self.db.posts(["ready"]), [])
        self.assertEqual(self.ai.calls, 1)
        self.assertEqual(stats["ranked_by_content_type"]["project_intro"], 1)
        self.assertEqual(stats["eligible_by_content_type"]["project_intro"], 0)
        self.assertEqual(stats["ranking_rejection_reasons"]["value_below_threshold"], 1)

    def test_independent_audit_rejects_unsupported_project_without_ready_post(self):
        original_audit = self.ai.audit
        self.ai.audit = lambda *args: [{**r, "all_facts_supported": False} for r in original_audit(*args)]
        stats = {"generated": 0}
        self.pipeline.generate(NOW, "project-audit-offline", 1, stats)
        self.assertEqual(self.db.posts(["ready"]), [])
        self.assertEqual(stats["editorial_outcome"], "audit_rejected")
        self.assertEqual(self.buffer.create_calls, 0)

    def test_missing_or_changed_current_dossier_never_restores_cached_candidate(self):
        items = self.pipeline.collector.collect(NOW)
        self.db.add_news([{k: v for k, v in row.items() if k != "project_context"} for row in items], NOW)
        self.assertEqual(len(self.pipeline.fresh_candidates(NOW, {}, source_items=items)), 1)
        self.assertEqual(self.pipeline.fresh_candidates(NOW, {}, source_items=[]), [])
        changed = copy.deepcopy(items)
        changed[0]["summary"] += " 新的说明必须作为新证据检查。"
        self.assertEqual(self.pipeline.fresh_candidates(NOW, {}, source_items=changed), [])
        self.cfg["sources"] = []
        self.assertEqual(self.pipeline.fresh_candidates(NOW, {}, source_items=[]), [])

    def test_revoked_drafted_checkpoint_stops_without_new_ai_or_history_deletion(self):
        with patch.object(self.ai, "audit", side_effect=BudgetExceeded()):
            with self.assertRaises(BudgetExceeded):
                self.pipeline.generate(NOW, "project-checkpoint", 1, {"generated": 0})
        old_job = self.db.content_job(self.pipeline.content_config_hash(), NOW)
        self.assertEqual(old_job["status"], "drafted")
        count = self.ai.calls
        self.path.unlink()
        stats = {"generated": 0}
        self.pipeline.generate(NOW, "project-revoked", 1, stats)
        self.assertEqual(self.ai.calls, count)
        self.assertEqual(self.db.posts(["ready"]), [])
        self.assertEqual(stats["editorial_outcome"], "project_snapshot_invalidated")
        retired = self.db.one("SELECT * FROM content_jobs WHERE id=?", (old_job["id"],))
        self.assertEqual(retired["status"], "discarded")
        self.assertIsNotNone(retired["payload_json"])
        self.assertEqual(self.buffer.create_calls, 0)

    def test_ready_post_is_not_submittable_after_local_evidence_withdrawal(self):
        self.pipeline.generate(NOW, "project-ready", 1, {"generated": 0})
        post = self.db.posts(["ready"])[0]
        self.assertIsNone(self.pipeline.post_policy_reason(post, NOW))
        self.path.unlink()
        self.assertEqual(self.pipeline.post_policy_reason(post, NOW), "project_snapshot_unavailable")
        self.assertEqual(self.buffer.create_calls, 0)

    def test_snapshot_change_between_compose_and_audit_stops_at_paid_stage_boundary(self):
        original_compose = self.ai.compose

        def withdraw(*args):
            drafts = original_compose(*args)
            self.path.unlink()
            return drafts

        self.ai.compose = withdraw
        stats = {"generated": 0}
        self.pipeline.generate(NOW, "project-withdraw-between", 1, stats)
        self.assertEqual(self.ai.calls, 2)
        self.assertEqual(self.db.posts(["ready"]), [])
        self.assertEqual(stats["editorial_outcome"], "project_snapshot_invalidated")

    def test_withdrawal_during_first_rank_prevents_existing_fallback_call(self):
        second = {**project_entry(), "url": "https://example.org/docs/2", "title": "PaperDock 的文档搜索入口"}
        self.path.write_text(json.dumps({"version": 1, "entries": [project_entry(), second]}))
        original_rank = self.ai.rank

        def withdraw(*args):
            ranked = original_rank(*args)
            self.path.unlink()
            return [{**ranked[0], "value_score": 1}]

        self.ai.rank = withdraw
        stats = {"generated": 0}
        self.pipeline.generate(NOW, "project-withdraw-rank", 1, stats)
        self.assertEqual(self.ai.calls, 1)
        self.assertEqual(self.db.posts(["ready"]), [])
        self.assertNotIn("fallback_rank_attempted", stats)
        self.assertEqual(stats["editorial_outcome"], "project_snapshot_invalidated")


if __name__ == "__main__":
    unittest.main()
