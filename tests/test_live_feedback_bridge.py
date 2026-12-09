"""Offline provider contracts; no real post, credential or metric is used."""

import copy
from datetime import timedelta
import json
import unittest
from unittest.mock import patch

import test_analytics_bootstrap as fixtures
import test_system
from xautoposter.adaptive_runtime import PublisherAnalyticsStore
from xautoposter.analytics import AnalyticsError, x_id_from_url
from xautoposter.analytics_cli import inventory
from xautoposter.analytics_providers import BUFFER_QUERY
from xautoposter.buffer import Buffer
from xautoposter.content_categories import BASELINE_MIX, BASE_PURPOSE_MIX, INITIAL_FLEX_ALLOCATION
from xautoposter.delivery_receipts import make_receipt, read_receipt
from xautoposter.feedback_runtime import feedback_loader
from xautoposter.media import extract_x_media, normalize_media
from xautoposter.pipeline import Pipeline
from xautoposter.transport import RemoteError


class LiveFeedbackBridgeTests(unittest.TestCase):
    def setUp(self):
        fixture = fixtures.BootstrapTests("test_apply_binds_once_and_preserves_every_other_ledger_field")
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        self.db, self.cfg, self.post = fixture.db, fixture.cfg, fixture.post
        self.now, self.account, self.xid = fixtures.NOW, fixtures.ACCOUNT, fixtures.XID
        self.db.set_paused(False, "fixture running account", self.now)
        self.row = self.db.one("SELECT * FROM posts WHERE id='local-post'")
        self.client = Buffer("fixture-key", "organization-fixture", "channel-fixture", None, self.db, self.cfg)
        self.client._x_account_id = self.account
        self.store = PublisherAnalyticsStore(self.db)
        self.options = {"enabled": True, "approval_ref": "fixture-owner", "daily_calls": 2,
                        "max_posts_per_run": 1, "buffer_headroom": 10}

    def receipt(self, post=None, remote=None):
        return make_receipt(post or self.row, remote or self.post,
                            channel_id=self.client.channel, account_id=self.account, now=self.now)

    def test_complete_quote_receipt_is_own_id_not_original_and_does_not_change_content(self):
        before = copy.deepcopy(self.row)
        receipt = self.receipt()
        self.assertEqual(receipt["x_id"], self.xid)
        self.assertNotEqual(receipt["x_id"], receipt["quote_id"])
        self.assertEqual(self.row, before)
        self.assertNotIn("text", receipt)

    def test_numeric_buffer_external_urls_are_valid_with_matching_account(self):
        self.post["externalLink"] = f"https://x.com/{self.account}/status/{self.xid}"
        self.assertEqual(x_id_from_url(self.post["externalLink"]), self.xid)
        self.assertEqual(self.receipt()["x_id"], self.xid)
        self.post["externalLink"] = f"https://x.com/{fixtures.OTHER}/status/{self.xid}"
        self.assertIsNone(self.receipt())

    def test_untrusted_or_incomplete_remote_identity_never_gets_receipt(self):
        original = copy.deepcopy(self.post)
        changes = [{"externalLink": None}, {"externalLink": "https://x.com.evil.invalid/a/status/"+self.xid},
                   {"externalLink": "https://x.com/owner/status/"+fixtures.QUOTE_ID},
                   {"externalLink": "https://x.com/owner/status/"+self.xid+"?token=secret"},
                   {"text": "different approved comment"}, {"status": "sending"},
                   {"channelId": "other"}, {"id": "other"}, {"metadata": None},
                   {"sentAt": (self.now+timedelta(days=1)).isoformat()}, {"sentAt": None}]
        for change in changes:
            with self.subTest(change=change):
                self.assertIsNone(self.receipt(remote={**original, **change}))

    def test_saved_receipt_round_trip_and_each_identity_field_is_rechecked(self):
        receipt = self.receipt()
        row = dict(self.row)
        evidence = json.loads(row["evidence_json"])
        evidence["delivery_receipt"] = receipt
        row["evidence_json"] = json.dumps(evidence)
        self.assertEqual(read_receipt(row, self.account), receipt)
        for key, value in (("x_id", fixtures.QUOTE_ID), ("buffer_id", "other"),
                           ("text_hash", "wrong"), ("account_id", fixtures.OTHER),
                           ("quote_id", None), ("version", True)):
            with self.subTest(key=key):
                changed=copy.deepcopy(evidence)
                changed["delivery_receipt"][key]=value
                self.assertIsNone(read_receipt({**row,"evidence_json":json.dumps(changed)}, self.account))

    def test_receipt_is_append_only_and_inventory_binds_old_registration_without_api(self):
        self.assertTrue(self.db.record_published_receipt("local-post", self.post, self.now,
                        channel_id=self.client.channel, account_id=self.account))
        saved=self.db.one("SELECT * FROM posts WHERE id='local-post'")
        self.assertEqual(saved["text"], self.row["text"])
        self.assertEqual(saved["text_hash"], self.row["text_hash"])
        self.assertEqual(saved["status"], "published")
        inventory(self.store,self.db,self.account,self.now,apply=True,new_only=True)
        self.assertEqual(self.store.post("local-post")["x_id"], self.xid)
        self.assertEqual(self.store.post("local-post")["identity_basis"], "buffer_receipt")
        self.assertEqual(len(self.store.rows("SELECT * FROM analytics_checkpoints")),9)
        inventory(self.store,self.db,self.account,self.now,apply=True,new_only=True)
        changed={**self.post,"externalLink":"https://x.com/owner/status/2111000000000000099"}
        self.assertFalse(self.db.record_published_receipt("local-post",changed,self.now,
                         channel_id=self.client.channel,account_id=self.account))
        self.assertEqual(self.store.post("local-post")["x_id"],self.xid)
        self.assertEqual(self.db.unbound_published_posts(),[])

    def test_reconcile_backfills_from_existing_snapshot_without_another_provider_read(self):
        pipeline=Pipeline(self.cfg,self.db,None,None,self.client,None)
        self.client.get_post=lambda *args: self.fail("extra provider read")
        pipeline.reconcile({"posts":[self.post]},self.now)
        saved=self.db.one("SELECT * FROM posts WHERE id='local-post'")
        self.assertEqual(read_receipt(saved,self.account)["x_id"],self.xid)
        self.assertFalse(self.db.paused()["paused"])

    def run_feedback(self, *, error=None, metrics=True):
        outer=self
        class Transport:
            calls=0
            def json(self,url,**kw):
                self.calls+=1
                outer.assertEqual(url,"https://api.buffer.com")
                outer.assertEqual(kw["payload"]["query"],BUFFER_QUERY)
                outer.assertNotIn("mutation",kw["payload"]["query"].lower())
                if error:
                    raise error
                post={**outer.post,"metricsUpdatedAt":outer.now.isoformat(),
                      "metrics":[{"type":"impressions","value":1000,"unit":"count"},
                                 {"type":"comments","value":3,"unit":"count"}] if metrics else []}
                return {"data":{"post":post}},{}
        http=Transport()
        self.client.http=http
        callback=feedback_loader(self.cfg,self.db,self.client,settings=self.options,
                                 environ={"ANALYTICS_ACCOUNT_ID":self.account})
        return callback,http

    def test_real_shaped_read_saves_only_known_metrics_and_preserves_pause_budget(self):
        before=copy.deepcopy(self.cfg)
        callback,http=self.run_feedback()
        result=callback(self.now)
        self.assertEqual(result["status"],"sampled",result)
        self.assertEqual(http.calls,1)
        saved=json.loads(self.store.rows("SELECT metrics_json FROM analytics_snapshots")[0]["metrics_json"])
        self.assertEqual(saved["impressions"],1000)
        self.assertEqual(saved["replies"],3)
        self.assertIsNone(saved["profile_clicks"])
        self.assertIsNone(saved["attributed_follows"])
        self.assertEqual(self.cfg,before)
        self.assertEqual(result["publications"],0)

    def test_shared_budget_headroom_stops_before_checkpoint_or_http(self):
        callback,http=self.run_feedback()
        with patch.object(self.db,"api_total",return_value={"calls":80,"cost":0}):
            result=callback(self.now)
        self.assertEqual(result["status"],"publishing_headroom_reserved")
        self.assertEqual(http.calls,0)
        self.assertEqual(self.store.rows("SELECT * FROM analytics_operations"),[])

    def test_auth_rate_and_unknown_outcomes_stop_repeated_requests(self):
        for code,expected in ((401,"auth_failed"),(403,"permission_denied"),(429,"rate_limited"),(500,"unknown")):
            with self.subTest(code=code):
                # Isolated fixture operation per provider outcome.
                self.store.execute("DELETE FROM analytics_operations")
                self.store.execute("UPDATE analytics_checkpoints SET status='pending',operation_id=NULL")
                self.db.execute("DELETE FROM cooldowns")
                callback,http=self.run_feedback(error=RemoteError("fixture_error",code))
                result=callback(self.now)
                self.assertEqual(result["status"],expected,result)
                callback(self.now)
                self.assertEqual(http.calls,1)

    def test_missing_metrics_are_unknown_and_no_same_day_checkpoint_retries(self):
        callback,http=self.run_feedback(metrics=False)
        result=callback(self.now)
        self.assertEqual(result["status"],"waiting_metrics")
        callback(self.now)
        self.assertEqual(http.calls,1)
        self.assertEqual(self.store.rows("SELECT * FROM analytics_snapshots"),[])

    def test_disabled_pause_and_unverified_account_make_no_requests(self):
        self.options["enabled"]=False
        callback,http=self.run_feedback()
        self.assertEqual(callback(self.now)["status"],"disabled")
        self.options["enabled"]=True
        callback,http=self.run_feedback()
        self.db.set_paused(True,"fixture",self.now)
        self.assertEqual(callback(self.now)["status"],"posting_paused")
        self.db.set_paused(False,"fixture",self.now)
        self.client._x_account_id=fixtures.OTHER
        self.assertEqual(callback(self.now)["status"],"account_verification_required")
        self.assertEqual(http.calls,0)

    def test_paid_or_unapproved_runtime_configuration_cannot_enable_a_provider(self):
        for changes in ({"approval_ref":""},{"per_call_reserved_usd":.1},
                        {"provider":"x_official","daily_reserved_usd":1,"per_call_reserved_usd":.01}):
            with self.subTest(changes=changes),self.assertRaises((AnalyticsError,TypeError)):
                feedback_loader(self.cfg,self.db,self.client,settings={**self.options,**changes})

    def test_ninety_percent_base_and_ten_flexible_points_share_existing_strategy(self):
        self.assertEqual(sum(BASE_PURPOSE_MIX.values()),90)
        self.assertEqual(sum(INITIAL_FLEX_ALLOCATION.values()),10)
        self.assertEqual(BASE_PURPOSE_MIX["tool_review"],10)
        self.assertEqual(BASE_PURPOSE_MIX["life_discussion"],10)
        self.assertEqual({k:BASE_PURPOSE_MIX[k]+INITIAL_FLEX_ALLOCATION[k] for k in BASE_PURPOSE_MIX},BASELINE_MIX)
        self.assertNotIn("quote",BASELINE_MIX)

    def test_two_day_limits_use_one_budgeted_read_with_the_same_per_day_result(self):
        outer=self
        class Transport:
            calls=0
            def json(self,url,**kw):
                self.calls+=1
                outer.assertEqual(set(kw["payload"]["variables"]),{"d0","d1"})
                return {"data":{key:[{"channelId":outer.client.channel,"isAtLimit":False,
                                      "scheduled":0,"sent":index,"limit":20}]
                                for index,key in enumerate(("d0","d1"))}},{}
        http=Transport()
        self.client.http=http
        result=self.client.daily_limits_batch({"2026-10-18":self.now,
                          "2026-10-19":self.now+timedelta(days=1)},self.now)
        self.assertEqual(http.calls,1)
        self.assertEqual(self.db.api_total("buffer",self.now-timedelta(days=1))["calls"],1)
        self.assertEqual(result["2026-10-19"]["sent"],1)

    def test_missing_day_in_batched_limits_fails_closed_without_read_retry(self):
        class Transport:
            calls=0
            def json(self,*args,**kwargs):
                self.calls+=1
                return {"data":{"d0":[]}},{}
        http=Transport()
        self.client.http=http
        with self.assertRaises(RemoteError):
            self.client.daily_limits_batch({"2026-10-18":self.now,
                          "2026-10-19":self.now+timedelta(days=1)},self.now)
        self.assertEqual(http.calls,1)

    def test_batch_planning_preserves_first_due_for_each_channel_local_day(self):
        fixture = test_system.Base()
        fixture.setUp()
        self.addCleanup(fixture.tearDown)
        now = test_system.NOW
        first = now.replace(hour=15, minute=30)
        second = now.replace(hour=16, minute=30)
        third = (now+timedelta(days=1)).replace(hour=1, minute=0)
        fixture.cfg["schedule"]["timezone"] = "Asia/Shanghai"
        fixture.cfg["buffer"]["batch_snapshot_reads"] = True
        captured = []

        def batch(days, requested_at):
            captured.append((dict(days), requested_at))
            return {day: {"scheduled": 0, "sent": 0, "limit": 20} for day in days}

        fixture.buffer.daily_limits_batch = batch
        with patch("xautoposter.pipeline.slots_between", return_value=[first, second, third]):
            fixture.pipeline.run(now)
        self.assertEqual(len(captured), 1)
        days, requested_at = captured[0]
        self.assertEqual(requested_at, now)
        self.assertEqual(list(days.values()), [first, second])
        self.assertEqual(list(days), [str(first.date()), str(third.date())])

    def test_animated_gif_metadata_round_trip_keeps_mp4_preview_and_dimensions(self):
        raw={"media":[{"type":"animated_gif","media_url_https":"https://pbs.twimg.com/photo.jpg",
                       "original_info":{"width":1280,"height":720},
                       "video_info":{"duration_millis":2000,"variants":[
                           {"content_type":"video/mp4","bitrate":832000,"url":"https://video.twimg.com/a.mp4"}]}}]}
        media=extract_x_media(raw,"https://x.com/source/status/2110000000000000001")
        self.assertEqual(media[0]["type"],"video")
        self.assertTrue(media[0]["animated"])
        self.assertEqual(media[0]["width"],1280)
        self.assertEqual(media[0]["height"],720)
        self.assertEqual(media[0]["duration_seconds"],2)
        self.assertEqual(normalize_media(media),media)
        self.assertEqual(extract_x_media({"media":media},"https://x.com/source/status/2110000000000000001"),media)
