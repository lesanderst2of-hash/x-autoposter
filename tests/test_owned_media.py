"""Explicit attachment intents and offline owner registration; never contact providers."""

import copy
import json
import os
import tempfile
from datetime import timedelta
from pathlib import Path
from unittest.mock import patch

from test_media_publishing import accepted, rejected, source_news, source_post
from test_system import Base, NOW, StubHTTP
from xautoposter.buffer import AmbiguousDelivery, AttachmentUnavailable, Buffer, DefinitiveRejection
from xautoposter.media import (media_fingerprint, prepare_media_evidence,
                               validate_attachment_intent, validate_source_media_permissions)
from xautoposter.media_registry import main, prepare_registration
from xautoposter.publication import pin_publication, publication_for
from xautoposter.util import digest, iso

SOURCE = "https://x.com/example/status/1234567890123456789"
ASSET = "https://cdn.example.com/owned.png"


def declaration(**updates):
    return {"source_url": SOURCE, "media_url": ASSET, "scope": "x_attachment",
            "basis": "owned", "reference": "Owner checked demo screenshot",
            "presentation": "attachment",
            "asset": {"type": "image", "size_bytes": 1000, "content_sha256": "a" * 64,
                      "alt_text": "Product documentation screenshot"},
            **updates}


def owned_news():
    news = source_news()
    news.update(url=SOURCE, id=digest(SOURCE))
    news.pop("media")
    return news


def prepared_post(cfg):
    item = owned_news()
    prepared = prepare_media_evidence([item], cfg, NOW)
    return {"id": "owned-fixture", "text": "A sourced observation.\n" + SOURCE,
            "evidence_json": json.dumps({**prepared, "claims": [
                {"source_id": item["id"], "quote": item["summary"], "statement": item["summary"]}]})}


class OwnedAttachmentTests(Base):
    def setUp(self):
        super().setUp()
        self.cfg["editorial"]["source_media_permissions"] = [declaration()]

    def client(self, responses=()):
        self.http = StubHTTP(list(responses))
        return Buffer("fixture-key", "org", "chan", self.http, self.db, self.cfg)

    def inputs(self):
        return [call[1]["payload"]["variables"]["input"] for call in self.http.calls]

    def test_explicit_owner_asset_enters_source_evidence_and_exact_plain_intent(self):
        original = owned_news()
        before = copy.deepcopy(original)
        with patch("socket.getaddrinfo", side_effect=AssertionError("no DNS")), \
                patch("urllib.request.urlopen", side_effect=AssertionError("no network")):
            prepared = prepare_media_evidence([original], self.cfg, NOW)
        self.assertEqual(original, before)
        self.assertEqual(prepared["news"][0]["media"][0]["url"], ASSET)
        self.assertEqual(prepared["media_selection"], {
            "version": 1, "format": "attachment", "reason": "authorized_attachment",
            "rights_status": "owned", "media_count": 1})
        self.assertEqual(prepared["attachment_intent"]["asset_fingerprints"],
                         [media_fingerprint(prepared["media"][0])])
        post = prepared_post(self.cfg)
        self.assertIsNone(publication_for(post)["quote_id"])
        self.assertEqual(publication_for(post)["text"], post["text"])
        self.assertEqual(publication_for(pin_publication(post)), publication_for(post))

    def test_explicit_permission_uses_assets_not_quote_and_retains_source(self):
        self.cfg["editorial"]["source_media_permissions"][0]["basis"] = "permission"
        post = prepared_post(self.cfg)
        result = self.client([accepted(post)]).create(pin_publication(post), NOW, NOW)
        [sent] = self.inputs()
        self.assertEqual(sent["text"], post["text"])
        self.assertNotIn("metadata", sent)
        self.assertEqual(sent["assets"], [{"image": {"url": ASSET,
                                                   "metadata": {"altText": "Product documentation screenshot"}}}])
        self.assertEqual(result["_media_delivery"], "attached")

    def test_fixed_owned_video_and_gif_use_existing_buffer_asset_variants(self):
        for kind, extension, variant in (("video", ".mp4", "video"), ("gif", ".gif", "image")):
            with self.subTest(kind=kind):
                url = "https://cdn.example.com/owned" + extension
                metadata = {"type": kind, "size_bytes": 1024, "content_sha256": "b" * 64}
                if kind == "video":
                    metadata["duration_seconds"] = 12
                self.cfg["editorial"]["source_media_permissions"] = [declaration(
                    media_url=url, asset=metadata)]
                post = prepared_post(self.cfg)
                self.client([accepted(post)]).create(post, NOW, NOW)
                self.assertEqual(self.inputs()[0]["assets"], [{variant: {"url": url}}])
                self.assertNotIn("metadata", self.inputs()[0])

    def test_new_registry_does_not_change_legacy_or_pinned_quote(self):
        post = source_post({**owned_news(), "media": [{"type": "image", "url": ASSET, "source_url": SOURCE}]})
        pinned = pin_publication(post)
        self.assertEqual(publication_for(post)["quote_id"], "1234567890123456789")
        self.assertEqual(publication_for(pinned), publication_for(post))
        self.assertIsNone(publication_for(post, legacy_if_unpinned=True)["quote_id"])
        wire = publication_for(pinned)
        success = accepted({**post, "text": wire["text"]})
        success["data"]["createPost"]["post"]["metadata"] = {
            "__typename": "TwitterPostMetadata", "retweet": {"id": wire["quote_id"], "url": SOURCE}}
        self.client([success]).create(pinned, NOW, NOW)
        [sent] = self.inputs()
        self.assertEqual(sent["assets"], [])
        self.assertEqual(sent["metadata"]["twitter"]["retweet"]["id"], wire["quote_id"])

    def test_changed_or_removed_permission_stops_before_any_buffer_request(self):
        post = prepared_post(self.cfg)
        original = copy.deepcopy(self.cfg)
        for mode in ("revoked", "expired", "basis", "reference", "file", "disabled"):
            with self.subTest(mode=mode):
                self.cfg = copy.deepcopy(original)
                permission = self.cfg["editorial"]["source_media_permissions"][0]
                if mode == "revoked":
                    self.cfg["editorial"]["source_media_permissions"] = []
                elif mode == "expired":
                    permission["expires_at"] = iso(NOW)
                elif mode == "basis":
                    permission["basis"] = "permission"
                elif mode == "reference":
                    permission["reference"] = "Changed review record"
                elif mode == "file":
                    permission["asset"]["content_sha256"] = "b" * 64
                else:
                    self.cfg["editorial"]["include_source_media"] = False
                with self.assertRaises(AttachmentUnavailable):
                    self.client().create(post, NOW, NOW)
                self.assertEqual(self.http.calls, [])

    def test_expiration_boundary_and_untrusted_remote_rights_never_authorize_assets(self):
        permission = declaration(expires_at=iso(NOW))
        self.cfg["editorial"]["source_media_permissions"] = [permission]
        result = prepare_media_evidence([owned_news()], self.cfg, NOW)
        self.assertNotIn("attachment_intent", result)
        self.assertEqual(result["media"], [])
        self.assertEqual(result["media_selection"]["reason"], "permission_expired")
        self.assertEqual(result["media_selection"]["format"], "native_quote")
        item = owned_news()
        item["media"] = [{"type": "image", "url": ASSET, "rights": declaration()}]
        self.cfg["editorial"]["source_media_permissions"] = []
        result = prepare_media_evidence([item], self.cfg, NOW)
        self.assertNotIn("attachment_intent", result)
        self.assertEqual(result["media"], [])

    def test_permission_must_survive_scheduled_publication_not_only_submission_time(self):
        self.cfg["editorial"]["source_media_permissions"] = [declaration(
            expires_at=iso(NOW + timedelta(minutes=30)))]
        post = prepared_post(self.cfg)
        self.assertIn("attachment_intent", json.loads(post["evidence_json"]))
        with self.assertRaises(AttachmentUnavailable):
            self.client().create(post, NOW + timedelta(hours=1), NOW)
        self.assertEqual(self.http.calls, [])

    def test_pipeline_reviews_same_prepared_media_and_saves_without_extra_model_stage(self):
        item = source_news()
        item.pop("media")
        self.cfg["editorial"]["source_media_permissions"] = [declaration(source_url=item["url"])]
        self.collector.collect = lambda now: [item]
        audit = self.ai.audit
        seen = []

        def capture(posts, recent, now):
            seen.extend(copy.deepcopy(posts))
            return audit(posts, recent, now)

        self.ai.audit = capture
        outcome = self.pipeline.run(NOW)
        self.assertEqual(outcome["submitted"], 1)
        self.assertEqual(self.ai.calls, 3)
        [post] = self.db.posts(["queued"])
        evidence = json.loads(post["evidence_json"])
        self.assertEqual(evidence["media"], seen[0]["_media_evidence"]["media"])
        self.assertEqual(evidence["attachment_intent"], seen[0]["_media_evidence"]["attachment_intent"])
        self.assertEqual(evidence["news"], seen[0]["cluster"]["news"])
        self.assertIsNone(publication_for(post)["quote_id"])

    def test_good_owned_asset_does_not_rescue_rejected_text(self):
        item = source_news()
        item.pop("media")
        self.cfg["editorial"]["source_media_permissions"] = [declaration(source_url=item["url"])]
        self.collector.collect = lambda now: [item]
        audit = self.ai.audit
        self.ai.audit = lambda *args: [{**row, "all_facts_supported": False} for row in audit(*args)]
        result = self.pipeline.run(NOW)
        self.assertEqual(result["generated"], 0)
        self.assertEqual(result["submitted"], 0)
        self.assertEqual(self.db.posts(["ready", "queued"]), [])

    def test_changed_stored_media_or_attribution_cannot_reuse_approval(self):
        post = prepared_post(self.cfg)
        original = json.loads(post["evidence_json"])
        for mode in ("source_link", "claims", "asset", "fingerprint", "extra_asset", "mixed_quote"):
            with self.subTest(mode=mode):
                evidence = copy.deepcopy(original)
                text = post["text"]
                if mode == "source_link":
                    text = "No source"
                elif mode == "claims":
                    evidence["claims"] = []
                elif mode == "asset":
                    evidence["media"][0]["alt_text"] = "Unreviewed public caption"
                elif mode == "fingerprint":
                    evidence["attachment_intent"]["asset_fingerprints"][0] = "b" * 64
                elif mode == "extra_asset":
                    evidence["media"].append(copy.deepcopy(evidence["media"][0]))
                else:
                    legacy = {**post, "evidence_json": json.dumps({k: v for k, v in evidence.items()
                                                                 if k != "attachment_intent"})}
                    evidence["publication"] = publication_for(legacy)
                changed = {**post, "text": text, "evidence_json": json.dumps(evidence)}
                with self.assertRaises(ValueError):
                    publication_for(changed)

    def test_definite_media_error_falls_back_once_but_unknown_result_never_retries(self):
        post = pin_publication(prepared_post(self.cfg))
        result = self.client([rejected(), accepted(post)]).create(post, NOW, NOW)
        first, fallback = self.inputs()
        self.assertEqual({**first, "assets": []}, fallback)
        self.assertEqual(result["_media_delivery"], "text_fallback")
        for result in (rejected("UnexpectedError", "media unknown"),
                       {"errors": [{"message": "network failed"}]},
                       {"data": {"createPost": None}}):
            with self.subTest(result=result):
                with self.assertRaises(AmbiguousDelivery):
                    self.client([result]).create(post, NOW, NOW)
                self.assertEqual(len(self.inputs()), 1)

    def test_quote_failure_never_changes_to_asset_reupload(self):
        post = source_post({**owned_news(), "media": [{"type": "image", "url": ASSET, "source_url": SOURCE}]})
        with self.assertRaises(DefinitiveRejection):
            self.client([rejected(message="Unable to find quoted post image")]).create(post, NOW, NOW)
        self.assertEqual(len(self.inputs()), 1)
        self.assertEqual(self.inputs()[0]["assets"], [])

    def test_database_claim_preserves_fixed_attachment_and_cannot_claim_twice(self):
        seeded = self.seed("owned")
        post = prepared_post(self.cfg)
        self.db.execute("UPDATE posts SET text=?,evidence_json=? WHERE id=?",
                        (post["text"], post["evidence_json"], seeded["id"]))
        publication = publication_for(post)
        self.assertTrue(self.db.claim(seeded["id"], NOW, NOW, publication=publication))
        self.assertFalse(self.db.claim(seeded["id"], NOW, NOW, publication=publication))
        [stored] = self.db.posts(["sending"])
        self.assertEqual(publication_for(stored), publication)
        evidence = json.loads(stored["evidence_json"])
        self.assertEqual(validate_attachment_intent(evidence, stored["text"]), evidence["media"])


class RegistrationTests(Base):
    def recipe(self):
        return {"version": 1, "asset_file": "photo.png", "source_url": SOURCE,
                "media_url": ASSET, "basis": "owned", "reference": "My owned screenshot record",
                "attested_for_x_attachment": True, "alt_text": "Document illustration"}

    def test_offline_registration_generates_review_patch_not_applied_settings(self):
        with tempfile.TemporaryDirectory() as tmp, \
                patch("socket.getaddrinfo", side_effect=AssertionError("no network")), \
                patch("urllib.request.urlopen", side_effect=AssertionError("no upload")):
            folder = Path(tmp)
            (folder / "photo.png").write_bytes(b"\x89PNG\r\n\x1a\n" + b"\x00" * 32)
            result = prepare_registration(self.recipe(), base_dir=folder)
            self.assertEqual(result["status"], "ready_for_config_review")
            [entry] = result["config_patch"]["editorial"]["source_media_permissions"]
            self.assertEqual(entry["presentation"], "attachment")
            self.assertEqual(entry["basis"], "owned")
            self.assertFalse(result["checks"]["hosted_bytes_verified"])
            self.assertFalse(result["checks"]["legal_rights_verified_by_system"])
            source = folder / "input.json"
            source.write_text(json.dumps(self.recipe()))
            output = folder / "review.json"
            with patch("xautoposter.media_registry.os.open", wraps=os.open) as opened:
                self.assertEqual(main(["--input", str(source), "--output", str(output)]), 0)
            opened.assert_any_call(str(output), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            if os.name == "posix":
                self.assertEqual(output.stat().st_mode & 0o777, 0o600)
            before = output.read_bytes()
            with self.assertRaises(SystemExit):
                main(["--input", str(source), "--output", str(output)])
            self.assertEqual(output.read_bytes(), before)

    def test_missing_hosting_is_pending_not_a_ready_media_permission(self):
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            (folder / "photo.png").write_bytes(b"\x89PNG\r\n\x1a\n" + b"\x00" * 32)
            recipe = self.recipe()
            recipe.pop("media_url")
            result = prepare_registration(recipe, base_dir=folder)
            self.assertEqual(result["status"], "awaiting_hosted_url")
            self.assertEqual(result["config_patch"]["editorial"]["source_media_permissions"], [])
            self.assertNotIn("example.invalid", json.dumps(result))

    def test_attestation_file_type_host_and_basis_are_not_inferred(self):
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            (folder / "photo.png").write_bytes(b"\x89PNG\r\n\x1a\n" + b"\x00" * 32)
            original = self.recipe()
            for changes in ({"attested_for_x_attachment": False}, {"basis": "public_domain"},
                            {"media_url": "http://cdn.example.com/file.png"},
                            {"media_url": "https://127.0.0.1/file.png"},
                            {"media_url": "https://cdn.example.com/file.png?X-Amz-Signature=secret"},
                            {"expires_at": "not-a-date"}, {"reference": ""}):
                with self.subTest(changes=changes), self.assertRaises(ValueError):
                    prepare_registration({**original, **changes}, base_dir=folder)
            (folder / "photo.png").write_text("not an image or an authorization")
            with self.assertRaises(ValueError):
                prepare_registration(original, base_dir=folder)

    def test_explicit_attachment_rejects_unapproved_license_basis_and_bad_metadata(self):
        for value in (declaration(basis="license", evidence_url="https://example.com/license"),
                      declaration(asset={**declaration()["asset"], "size_bytes": -1}),
                      declaration(asset={**declaration()["asset"], "alt_text": "\x00hidden"}),
                      declaration(expires_at="2026-10-22"),
                      declaration(presentation="native_quote")):
            with self.subTest(value=value), self.assertRaises(ValueError):
                validate_source_media_permissions([value])
        self.assertEqual(validate_source_media_permissions([
            declaration(expires_at=iso(NOW + timedelta(days=1)))])[0]["basis"], "owned")
