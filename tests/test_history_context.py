"""Long published history cannot displace current evidence or rewrite stored posts."""

import copy
import json

from test_system import Base, NOW, StubHTTP
from xautoposter.ai import InputLimitExceeded, OpenAI, RANK


def response():
    return {
        "status": "completed",
        "usage": {
            "input_tokens": 1000,
            "output_tokens": 20,
            "input_tokens_details": {"cached_tokens": 0, "cache_write_tokens": 0},
        },
        "output": [{"type": "message", "content": [{"type": "output_text", "text": '{"clusters":[]}'}]}],
    }


def history(count=120):
    return [{
        "topic_id": "fixture-topic-" + str(index),
        "topic_label": "此前已经评论的具体产品变化 " + str(index),
        "text": "开头需要保留。" + "中间详细背景。" * 1000 + "尾段重复对比的信息也要保留。",
    } for index in range(count)]


class HistoryContextTests(Base):
    def setUp(self):
        super().setUp()
        self.cfg["ai"]["budget_limits_enabled"] = False

    def send(self, data):
        http = StubHTTP([response()])
        client = OpenAI("fixture-key", http, self.db, self.cfg)
        self.assertEqual(client.call("history_fixture", "Fixture independent review.", data, RANK, NOW), {"clusters": []})
        self.assertEqual(len(http.calls), 1)
        payload = http.calls[0][1]["payload"]
        self.sent_payload = payload
        measured = len(json.dumps(payload, ensure_ascii=False).encode()) + 1024
        self.assertLessEqual(measured, self.cfg["ai"]["max_input_tokens_bound"])
        self.assertEqual(client.request_budgets[-1]["input_tokens_upper_bound"], measured)
        return json.loads(payload["input"][0]["content"])

    def test_history_within_bound_stays_exactly_unchanged(self):
        data = {"news": [{"summary": "必要的新事实保持原样。"}],
                "recent_posts": [{"topic_id": "previous", "text": "此前的完整帖子"}]}
        original = copy.deepcopy(data)
        sent = self.send(data)
        self.assertEqual(sent, original)
        self.assertEqual(data, original)
        self.assertNotIn("recent_posts_context", sent)
        self.assertNotIn("Missing history text or records", self.sent_payload["instructions"])

    def test_120_long_posts_fit_with_ids_labels_and_beginning_and_end(self):
        data = {"news": [{"summary": "原始新证据。"}], "recent_posts": history()}
        original = copy.deepcopy(data)
        sent = self.send(data)
        self.assertEqual(len(sent["recent_posts"]), 120)
        self.assertEqual(sent["recent_posts_context"]["omitted_records"], 0)
        self.assertIn("never current source evidence", self.sent_payload["instructions"])
        self.assertIn("must not be treated as proof", self.sent_payload["instructions"])
        for prior, compact in zip(original["recent_posts"], sent["recent_posts"]):
            self.assertEqual(compact["topic_id"], prior["topic_id"])
            self.assertEqual(compact["topic_label"], prior["topic_label"])
            self.assertTrue(compact["text_is_excerpt"])
            self.assertTrue(compact["text"].startswith("开头需要保留。"))
            self.assertTrue(compact["text"].endswith("尾段重复对比的信息也要保留。"))
        self.assertEqual(data, original)

    def test_full_current_draft_claims_and_source_text_are_never_compacted(self):
        self.cfg["ai"]["max_input_tokens_bound"] = 50000
        data = {
            "drafts": [{"body": "这段待审核正文必须完整保留。" * 600,
                        "claims": [{"quote": "新来源的确切证据", "source_id": "source"}]}],
            "source_evidence": [{"title": "原始来源", "summary": "原始来源证据。" * 300}],
            "recent_posts": history(),
        }
        original = copy.deepcopy(data)
        sent = self.send(data)
        self.assertEqual(sent["drafts"], original["drafts"])
        self.assertEqual(sent["source_evidence"], original["source_evidence"])
        self.assertGreater(len(sent["recent_posts"]), 0)
        self.assertEqual(data, original)

    def test_core_evidence_above_bound_blocks_without_request_or_reservation(self):
        data = {"source_evidence": "核心新证据" * 20000, "recent_posts": history()}
        original = copy.deepcopy(data)
        http = StubHTTP([])
        with self.assertRaises(InputLimitExceeded):
            OpenAI("fixture-key", http, self.db, self.cfg).call(
                "history_fixture", "Fixture review.", data, RANK, NOW)
        self.assertEqual(http.calls, [])
        self.assertEqual(self.db.api_total("openai", NOW)["calls"], 0)
        self.assertEqual(data, original)

    def test_compaction_does_not_update_database_full_post_text(self):
        post = self.seed("history-fixture")
        text = history(1)[0]["text"]
        self.db.execute("UPDATE posts SET text=?,status='published' WHERE id=?", (text, post["id"]))
        before = self.db.one("SELECT * FROM posts WHERE id=?", (post["id"],))
        self.send({"news": [{"summary": "新证据"}], "recent_posts": history()})
        self.assertEqual(self.db.one("SELECT * FROM posts WHERE id=?", (post["id"],)), before)
