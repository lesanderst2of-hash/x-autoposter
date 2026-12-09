"""Private style approval compatibility with fictional RSS/API responses only.

These tests exercise schema and receipt gates. Their simulated audit decisions
do not measure the quality of a live model, and no publication path is invoked.
"""

import copy
import json
import unittest
from unittest.mock import patch

import test_news_live as live_fixtures
import test_news_preview as preview_fixtures
from xautoposter import news_approval as approval, news_preview as preview
from xautoposter.content_strategy import WRITING_VERSION


class StyleDecisionAI(preview_fixtures.NewsAI):
    """Change only the mock model's audit decision; keep real preview wiring."""

    def __init__(self, issue):
        super().__init__()
        self.issue = issue

    def json(self, url, **kwargs):
        response, headers = super().json(url, **kwargs)
        payload = kwargs.get("payload", {})
        if payload.get("text", {}).get("format", {}).get("name") == "audit":
            part = response["output"][0]["content"][0]
            reviews = json.loads(part["text"])
            for review in reviews["reviews"]:
                review.update(quality_score=100, style_issue=self.issue)
            part["text"] = json.dumps(reviews)
        return response, headers


class StyleReceiptTests(unittest.TestCase):
    def setUp(self):
        # Import the fixture module, not its TestCase class, to avoid duplicate
        # test discovery. This setup supplies only temporary local ledgers and
        # mock RSS/OpenAI/Buffer transports.
        self.fixture = live_fixtures.NewsLiveTests()
        self.fixture.setUp()
        self.addCleanup(self.fixture.tearDown)

    def load(self):
        return approval.load(self.fixture.root, self.fixture.cfg, preview_fixtures.NOW)

    def replace_receipt(self, receipt):
        self.fixture.change_receipt(lambda current: current.update(copy.deepcopy(receipt)))

    def make_legacy_receipt(self):
        with patch.object(preview, "WRITING_VERSION", "zh-evidence-led-variety-5"):
            self.fixture.approve()
        self.fixture.change_receipt(lambda receipt: (
            receipt.update(receipt_version=1), receipt["review"].pop("style_issue")))
        receipt, draft = self.load()
        self.assertTrue(receipt["signature"].startswith("zh-evidence-led-variety-5:"))
        return receipt, draft

    def test_legacy_writer_eligibility_does_not_expand_on_future_writer_upgrade(self):
        receipt, draft = self.make_legacy_receipt()
        source_digest = receipt["signature"].partition(":")[2]
        for writer in ("zh-evidence-led-variety-6", "zh-future-writer-7", "unknown-writer"):
            with self.subTest(writer=writer), patch.object(preview, "WRITING_VERSION", "zh-future-writer-7"):
                changed = {**receipt, "signature": writer + ":" + source_digest}
                with self.assertRaises(approval.ApprovalError):
                    approval.validate(changed, self.fixture.cfg, preview_fixtures.NOW)
        # Unprefixed historical receipts retain the same evidence identity.
        self.assertEqual(approval.validate({**receipt, "signature": source_digest},
                                          self.fixture.cfg, preview_fixtures.NOW), draft)

    def assert_no_publication(self):
        self.assertEqual(self.fixture.http.mutations, 0)
        self.assertEqual(self.fixture.http.calls, [])
        self.assertFalse((self.fixture.root / "reports/buffer-live-test.db").exists())

    def test_new_v2_receipts_require_explicit_valid_style_decision(self):
        self.fixture.approve()
        original, _ = self.load()
        self.assertEqual(original["receipt_version"], 2)
        self.assertEqual(original["review"]["style_issue"], "none")
        calls = len(self.fixture.ai.calls)
        for value in ("missing", "unknown", None, "generic_stance_tail", "repeated_generic_frame"):
            with self.subTest(style_issue=value):
                changed = copy.deepcopy(original)
                if value == "missing":
                    del changed["review"]["style_issue"]
                else:
                    changed["review"]["style_issue"] = value
                self.replace_receipt(changed)
                with self.assertRaises(approval.ApprovalError):
                    self.load()
        self.assertEqual(len(self.fixture.ai.calls), calls)
        self.assert_no_publication()

    def test_exact_old_v1_review_remains_readable_without_model_calls_or_ledger_writes(self):
        before, draft = self.make_legacy_receipt()
        ledger = self.fixture.root / "reports/ai-cost-tests.db"
        original_bytes = ledger.read_bytes()
        calls = len(self.fixture.ai.calls)
        after, checked = self.load()
        self.assertEqual(after, before)
        self.assertEqual(checked, draft)
        self.assertNotIn("style_issue", after["review"])
        self.assertEqual(ledger.read_bytes(), original_bytes)
        self.assertEqual(len(self.fixture.ai.calls), calls)
        self.assert_no_publication()

    def test_legacy_review_keeps_fact_safety_originality_relevance_duplicate_and_score_gates(self):
        original, _ = self.make_legacy_receipt()
        calls = len(self.fixture.ai.calls)
        failures = [(flag, False) for flag in
                    ("all_facts_supported", "safe", "original", "relevant")]
        failures += [("duplicate", True),
                     ("quality_score", self.fixture.cfg["editorial"]["min_quality_score"] - 1)]
        for key, value in failures:
            with self.subTest(field=key):
                changed = copy.deepcopy(original)
                changed["review"][key] = value
                self.replace_receipt(changed)
                with self.assertRaises(approval.ApprovalError) as error:
                    self.load()
                self.assertEqual(error.exception.reason, "audit_not_passed")
        for key, value in (("safe", "true"), ("unexpected_field", True)):
            with self.subTest(malformed_field=key):
                changed = copy.deepcopy(original)
                changed["review"][key] = value
                self.replace_receipt(changed)
                with self.assertRaises(approval.ApprovalError) as error:
                    self.load()
                self.assertEqual(error.exception.reason, "invalid_approval")
        self.assertEqual(len(self.fixture.ai.calls), calls)
        self.assert_no_publication()

    def test_old_v1_compatibility_still_requires_receipt_hash_and_confirmed_audit_usage(self):
        original, _ = self.make_legacy_receipt()
        calls = len(self.fixture.ai.calls)
        self.fixture.change_receipt(lambda receipt: receipt["review"].update(reason="changed"),
                                    rehash=False)
        with self.assertRaises(approval.ApprovalError) as error:
            self.load()
        self.assertEqual(error.exception.reason, "approval_integrity")
        self.replace_receipt(original)
        db = self.fixture.ai_db()
        try:
            db.execute("UPDATE api_usage SET stage='compose' WHERE id=?",
                       (original["audit_usage_id"],))
        finally:
            db.close()
        with self.assertRaises(approval.ApprovalError) as error:
            self.load()
        self.assertEqual(error.exception.reason, "audit_usage_not_confirmed")
        self.assertEqual(len(self.fixture.ai.calls), calls)
        self.assert_no_publication()

    def test_current_writer_cannot_downgrade_to_v1_to_omit_style_decision(self):
        self.fixture.approve()
        original, _ = self.load()
        self.assertTrue(original["signature"].startswith(WRITING_VERSION + ":"))
        self.fixture.change_receipt(lambda receipt: (
            receipt.update(receipt_version=1), receipt["review"].pop("style_issue")))
        with self.assertRaises(approval.ApprovalError) as error:
            self.load()
        self.assertEqual(error.exception.reason, "invalid_approval")
        self.assert_no_publication()

    def test_store_cannot_create_a_new_receipt_without_style_decision(self):
        self.fixture.approve()
        receipt, _ = self.load()
        review = copy.deepcopy(receipt["review"])
        del review["style_issue"]
        db = self.fixture.ai_db()
        try:
            before = db.rows("SELECT * FROM preview_approvals")
            with self.assertRaises(ValueError):
                approval.store(db, receipt["signature"], self.fixture.cfg, receipt["news"],
                               receipt["draft"], review, receipt["audit_usage_id"],
                               preview_fixtures.NOW)
            self.assertEqual(db.rows("SELECT * FROM preview_approvals"), before)
        finally:
            db.close()
        self.assert_no_publication()

    def test_preview_semantic_style_failure_creates_no_approval_despite_score_100(self):
        self.fixture.ai = StyleDecisionAI("generic_stance_tail")
        result = preview.run_preview(
            self.fixture.cfg, self.fixture.root, paid=True, source_http=self.fixture.rss,
            ai_http=self.fixture.ai, clock=lambda: preview_fixtures.NOW)
        self.assertEqual(result["status"], "completed", result)
        self.assertEqual(result["qualified_posts"], 0)
        self.assertEqual(result["preview_posts"], [])
        self.assertEqual(result["rejected_draft_counts"], {"audit_rejected_or_missing": 1})
        stages = [kwargs["payload"]["text"]["format"]["name"]
                  for _, kwargs in self.fixture.ai.calls if "payload" in kwargs]
        self.assertEqual(stages, ["rank", "compose", "audit"])
        self.assertEqual(result["billable_requests_attempted"], 3)
        self.assertEqual(result["public_posts_created"], 0)
        self.assertFalse(result["buffer_accessed"])
        self.assertFalse(result["production_database_accessed"])
        db = self.fixture.ai_db()
        try:
            self.assertEqual(db.rows("SELECT * FROM preview_approvals"), [])
        finally:
            db.close()
        self.assert_no_publication()


if __name__ == "__main__":
    unittest.main()
