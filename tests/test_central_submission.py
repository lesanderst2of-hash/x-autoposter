"""The central stop covers every Buffer mutation, including a media fallback."""

import os
import json
import unittest
from unittest.mock import patch

from test_system import Base, NOW, StubHTTP
from test_media_publishing import accepted, rejected, source_news, source_post
from test_source_media import fixture_media_config
from xautoposter.buffer import AttachmentUnavailable, Buffer
from xautoposter.central_control import Store
from xautoposter.central_runtime import CentralSubmissionBlocked, require_new_submission


class CentralSubmissionTests(Base):
    def setUp(self):
        super().setUp()
        self.central = Store(self.db)
        self.central.initialize_local()
        self.env = patch.dict(os.environ, {"CENTRAL_CONTROL_ENABLED": "true"})
        self.env.start()
        self.addCleanup(self.env.stop)

    def resume(self):
        import uuid
        self.central.apply_config(version=1, now=NOW)
        global_state = next(s for s in self.central.switches(NOW) if s['module'] == 'global')
        if global_state['desired_paused']:
            self.central.set_switch(module='global', paused=False, expected_revision=global_state['revision'],
                                    operation_id=str(uuid.uuid4()), now=NOW)
        revision = self.central.state(NOW)["publication"]["revision"]
        self.central.set_publication(paused=False, expected_revision=revision,
                                     operation_id=str(uuid.uuid4()), now=NOW)
        self.central.enqueue_task(kind='publish_inventory', payload={}, config_version=1,
                                  operation_id=str(uuid.uuid4()), now=NOW)
        task = self.central.claim(now=NOW, lease_seconds=300)
        self.context = {'task_id': task['id'], 'lease_token': task['lease_token']}

    def test_disabled_gate_never_touches_database(self):
        require_new_submission(None, NOW, environ={})
        require_new_submission(None, NOW, environ={"CENTRAL_CONTROL_ENABLED": "false"})

    def test_invalid_runtime_flag_fails_closed(self):
        with self.assertRaises(CentralSubmissionBlocked):
            require_new_submission(self.db, NOW, environ={"CENTRAL_CONTROL_ENABLED": "TRUE"})

    def test_new_install_is_paused_and_does_not_spend_buffer_request(self):
        http = StubHTTP([])
        api = Buffer("unissued-fixture", "org", "chan", http, self.db, self.cfg)
        before = self.db.api_total("buffer", NOW)["calls"]
        with self.assertRaises(CentralSubmissionBlocked):
            api.query("mutation { fixture }", {}, NOW, mutation=True)
        self.assertEqual(http.calls, [])
        self.assertEqual(self.db.api_total("buffer", NOW)["calls"], before)

    def test_reconciliation_reads_work_while_central_paused(self):
        http = StubHTTP([{"data": {"fixture": "read"}}])
        api = Buffer("unissued-fixture", "org", "chan", http, self.db, self.cfg)
        self.assertEqual(api.query("query { fixture }", {}, NOW), {"fixture": "read"})
        self.assertEqual(len(http.calls), 1)

    def test_missing_central_schema_blocks_local_only_manual_ledgers(self):
        from xautoposter.database import Database
        db = Database("sqlite:///:memory:", initialize=True)
        self.addCleanup(db.close)
        with self.assertRaises(CentralSubmissionBlocked) as caught:
            require_new_submission(db, NOW)
        self.assertEqual(caught.exception.reason, "central_control_unavailable")
        self.assertNotIn("central_control", str(caught.exception))

    def test_confirmed_resume_allows_one_mutation(self):
        self.resume()
        post = source_post(source_news())
        http = StubHTTP([accepted(post)])
        api = Buffer("unissued-fixture", "org", "chan", http, self.db, self.cfg)
        api.central_submission_context = self.context
        self.assertEqual(api.create(post, NOW, NOW)["id"], "buffer-fixture")
        self.assertEqual(len(http.calls), 1)
        state = self.central.state(NOW)["publication"]
        self.assertEqual(state["observed_revision"], state["revision"])

    def test_pause_after_definite_media_rejection_blocks_fallback(self):
        import uuid
        self.resume()
        news = source_news()
        self.cfg["editorial"]["source_media_permissions"] = fixture_media_config([news])[
            "editorial"]["source_media_permissions"]
        calls = []

        class PauseAfterFirstResponse:
            def json(inner, *args, **kwargs):
                calls.append((args, kwargs))
                revision = self.central.state(NOW)["publication"]["revision"]
                self.central.set_publication(paused=True, expected_revision=revision,
                                             operation_id=str(uuid.uuid4()), now=NOW)
                return rejected(), {}

        api = Buffer("unissued-fixture", "org", "chan", PauseAfterFirstResponse(),
                     self.db, self.cfg)
        api.central_submission_context = self.context
        with self.assertRaises(CentralSubmissionBlocked):
            api.create(source_post(news), NOW, NOW)
        self.assertEqual(len(calls), 1)

    def test_pipeline_does_not_claim_ready_inventory_when_central_stopped(self):
        self.seed(1)
        result = self.pipeline.run(NOW, inventory_only=True)
        self.assertEqual(result["status"], "central_control_blocked")
        self.assertEqual(result["submitted"], 0)
        self.assertEqual(len(self.db.posts(["sending", "uncertain"])), 0)

    def test_postbox_buffer_payload_keeps_approved_images_and_never_retries_as_text(self):
        self.resume()
        post = {'text': '用户原样图文。\n#原样\n', 'review_mode': 'github_postbox',
                'evidence_json': json.dumps({'github_postbox': {'images': [{'path': 'images/a.png'}]}})}
        media = [{'type': 'image', 'url': 'https://media.example/central-media/approved.png',
                  'alt_text': '用户指定说明'}]
        http = StubHTTP([rejected()])
        api = Buffer('unissued-fixture', 'org', 'chan', http, self.db, self.cfg)
        api.central_submission_context = self.context
        # Owner-proof completion is exercised by the workflow integration test;
        # this case isolates the final provider mutation/fallback contract.
        with patch('xautoposter.github_postbox.approval_reason', return_value=None), \
                patch('xautoposter.github_postbox.delivery_assets', return_value=media) as delivery:
            with self.assertRaises(AttachmentUnavailable):
                api.create(post, NOW, NOW)
        delivery.assert_called_once_with(self.db, post, NOW, NOW)
        self.assertEqual(len(http.calls), 1)
        payload = http.calls[0][1]['payload']['variables']['input']
        self.assertEqual(payload['text'], post['text'])
        self.assertEqual(payload['assets'], [{'image': {'url': media[0]['url'],
                                                      'metadata': {'altText': '用户指定说明'}}}])
        self.assertEqual(self.db.rows("SELECT * FROM events WHERE event_type='source_media_fallback'"), [])

    def test_postbox_unavailable_delivery_fails_before_any_buffer_request(self):
        self.resume()
        post = {'text': '用户指定配图不可丢弃', 'review_mode': 'github_postbox',
                'evidence_json': json.dumps({'github_postbox': {'images': [{'path': 'images/a.png'}]}})}
        http = StubHTTP([])
        api = Buffer('unissued-fixture', 'org', 'chan', http, self.db, self.cfg)
        api.central_submission_context = self.context
        with patch('xautoposter.github_postbox.approval_reason', return_value=None), \
                patch('xautoposter.github_postbox.delivery_assets', side_effect=ValueError('expired capability')):
            with self.assertRaises(AttachmentUnavailable):
                api.create(post, NOW, NOW)
        self.assertEqual(http.calls, [])


if __name__ == "__main__":
    unittest.main()
