"""Real image pixels, immutable references and safe optional/required behavior."""

import copy
import io
import json
import os
import tempfile
import unittest
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import patch

from PIL import Image

from xautoposter.content_media import (LocalMediaStore, MediaError, bind_media, inspect_image,
                                      prepare_media)


NOW = datetime(2026, 10, 26, 12, 0, tzinfo=UTC)
EVIDENCE_HASH = "a" * 64


def image_bytes(fmt="PNG", *, size=(40, 30), color=(34, 56, 78)):
    image = Image.new("RGB", size, color)
    target = io.BytesIO()
    image.save(target, format=fmt)
    return target.getvalue()


class MediaTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve() / "media"
        self.store = LocalMediaStore(self.root, "https://media.example.com/private-approved")
        self.data = image_bytes()
        self.asset = self.store.put(self.data, source="gemini_generated", rights_basis="generated illustration",
                                    now=NOW, expires_at=NOW + timedelta(days=7))
        self.binding = bind_media(self.asset, draft_id="draft-1", draft_version=3,
                                  evidence_hash=EVIDENCE_HASH, reviewed_by="owner", semantic_approved=True,
                                  now=NOW)

    def assert_code(self, code, call):
        with self.assertRaises(MediaError) as caught:
            call()
        self.assertEqual(caught.exception.code, code)

    def prepare(self, policy="required", **kwargs):
        return prepare_media(self.store, policy, kwargs.pop("body", "这是一条不依赖图片也能理解的稿件。"),
                             asset=kwargs.pop("asset", self.asset), binding=kwargs.pop("binding", self.binding),
                             draft_id=kwargs.pop("draft_id", "draft-1"), draft_version=kwargs.pop("draft_version", 3),
                             evidence_hash=kwargs.pop("evidence_hash", EVIDENCE_HASH), now=kwargs.pop("now", NOW),
                             **kwargs)

    def test_actual_png_jpeg_webp_decode_and_pixel_hash(self):
        hashes = []
        for fmt, mime in (("PNG", "image/png"), ("JPEG", "image/jpeg"), ("WEBP", "image/webp")):
            with self.subTest(format=fmt):
                info = inspect_image(image_bytes(fmt), mime)
                self.assertEqual((info["width"], info["height"]), (40, 30))
                self.assertEqual(info["format"], fmt)
                self.assertTrue(info["pixels_verified"])
                self.assertEqual(len(info["pixel_sha256"]), 64)
                hashes.append(info["sha256"])
        self.assertEqual(len(set(hashes)), 3)

    def test_fake_mime_corrupt_pixels_truncation_and_nonimage_rejected(self):
        self.assert_code("image_mime_mismatch", lambda: inspect_image(self.data, "image/jpeg"))
        for data in (b"<svg><script>alert(1)</script></svg>", self.data[:40], b"not an image"):
            with self.subTest(data=data[:10]):
                self.assert_code("image_decode_failed", lambda: inspect_image(data))
        damaged = bytearray(self.data)
        damaged[len(damaged) // 2] ^= 0xF0
        self.assert_code("image_decode_failed", lambda: inspect_image(bytes(damaged)))

    def test_limits_checked_before_large_decoded_allocation(self):
        self.assert_code("image_size_limit", lambda: inspect_image(self.data, max_bytes=5))
        self.assert_code("image_dimensions_limit", lambda: inspect_image(self.data, max_pixels=100))
        self.assert_code("image_dimensions_limit", lambda: inspect_image(self.data, max_dimension=20))

    def test_animated_images_not_silently_reduced_to_first_frame(self):
        target = io.BytesIO()
        first, second = Image.new("RGB", (30, 30), "red"), Image.new("RGB", (30, 30), "blue")
        first.save(target, format="PNG", save_all=True, append_images=[second], duration=100)
        self.assert_code("unsupported_image", lambda: inspect_image(target.getvalue()))

    def test_asset_is_immutable_and_metadata_contains_no_bytes_or_local_path(self):
        again = self.store.put(self.data, source="gemini_generated", rights_basis="generated illustration", now=NOW)
        self.assertEqual(again["id"], self.asset["id"])
        self.assertEqual(self.store.read(self.asset, now=NOW), self.data)
        encoded = json.dumps(self.asset)
        self.assertNotIn(str(self.root), encoded)
        self.assertNotIn("base64", encoded)
        self.assertTrue(self.asset["illustration"])
        if os.name != "nt":
            self.assertEqual((self.root / self.asset["storage_key"]).stat().st_mode & 0o777, 0o600)

    def test_storage_and_public_urls_reject_traversal_symlinks_and_secrets(self):
        self.assert_code("invalid_asset", lambda: self.store._read_key("../../secret.png"))
        for url in ("http://media.example.com", "https://127.0.0.1/private", "https://a:b@example.com/a",
                    "https://example.com/a?token=secret", "https://example.com/a#fragment"):
            with self.subTest(url=url):
                self.assert_code("invalid_public_storage_url", lambda: LocalMediaStore(self.root, url))
        self.assert_code("unsafe_storage_path", lambda: LocalMediaStore("relative/media"))
        if os.name != "nt":
            link = self.root.parent / "link"
            link.symlink_to(self.root, target_is_directory=True)
            self.assert_code("unsafe_storage_path", lambda: LocalMediaStore(link))

    def test_no_network_for_media_validation(self):
        with patch("socket.getaddrinfo", side_effect=AssertionError("no network")):
            self.store.verify(self.asset, now=NOW, require_public_url=True)

    def test_read_returns_the_same_single_validated_file_read(self):
        with patch.object(self.store, "_read_key", wraps=self.store._read_key) as read:
            self.assertEqual(self.store.read(self.asset, now=NOW), self.data)
            read.assert_called_once_with(self.asset["storage_key"])

    def test_content_address_and_approval_fields_cannot_be_forged(self):
        other_key = "f" * 64 + ".png"
        (self.root / other_key).write_bytes(self.data)
        self.assert_code("invalid_asset", lambda: self.store.verify(
            {**self.asset, "storage_key": other_key}, now=NOW))
        for key in ("id", "pixel_sha256", "sha256"):
            asset = dict(self.asset)
            asset.pop(key)
            self.assert_code("invalid_binding", lambda: bind_media(
                asset, draft_id="d", draft_version=1, evidence_hash=EVIDENCE_HASH,
                reviewed_by="owner", semantic_approved=True))

    def test_required_media_readiness_requires_matching_owner_review(self):
        result = self.prepare()
        self.assertTrue(result["ready"])
        self.assertEqual(result["asset_ids"], [self.asset["id"]])
        self.assertEqual(result["public_url"], self.asset["public_url"])
        for change in ({"binding": None}, {"draft_version": 4}, {"draft_id": "other"},
                       {"evidence_hash": "b" * 64},
                       {"binding": {**self.binding, "semantic_approved": False}}):
            with self.subTest(change=change):
                result = self.prepare(**change)
                self.assertFalse(result["ready"])
                self.assertEqual(result["reason"], "image_review_required")

    def test_replacement_image_and_mismatched_pixel_hash_invalidate_binding(self):
        other = self.store.put(image_bytes(color=(100, 200, 30)), source="owner_upload", rights_basis="owned", now=NOW)
        self.assertEqual(self.prepare(asset=other)["reason"], "image_review_required")
        self.assertEqual(self.prepare(binding={**self.binding, "pixel_sha256": "f" * 64})["reason"],
                         "image_review_required")

    def test_missing_expired_or_corrupt_file_never_ready(self):
        self.assertFalse(self.prepare(now=NOW + timedelta(days=8))["ready"])
        path = self.root / self.asset["storage_key"]
        path.write_bytes(image_bytes(color=(200, 30, 20)))
        self.assertEqual(self.prepare()["reason"], "asset_hash_mismatch")
        path.unlink()
        self.assertEqual(self.prepare()["reason"], "asset_unreadable")

    def test_no_public_host_does_not_pretend_buffer_can_fetch_file(self):
        store = LocalMediaStore(self.root)
        local = store.put(self.data, source="owner_upload", rights_basis="owned", now=NOW)
        self.assertIsNone(local["public_url"])
        self.assert_code("asset_not_hosted", lambda: store.verify(local, now=NOW, require_public_url=True))

    def test_required_failure_waits_and_optional_fallback_needs_new_approved_revision(self):
        self.assertEqual(self.prepare(asset=None)["reason"], "image_missing")
        result = self.prepare("optional", asset=None, binding=None)
        self.assertFalse(result["ready"])
        self.assertTrue(result["requires_new_revision"])
        self.assertTrue(result["requires_owner_approval"])
        result = self.prepare("optional", asset=None, binding=None, fallback_approved=True)
        self.assertTrue(result["ready"])
        self.assertEqual(result["asset_ids"], [])
        self.assertTrue(result["requires_new_revision"])

    def test_text_referencing_image_blocks_optional_fallback_and_none(self):
        for body in ("如图，功能已经开放。", "图中包含具体数字。", "see the image for details"):
            with self.subTest(body=body):
                self.assertFalse(self.prepare("optional", body=body, asset=None,
                                               binding=None, fallback_approved=True)["ready"])
                self.assertFalse(self.prepare("none", body=body, asset=None, binding=None)["ready"])
        self.assertTrue(self.prepare("none", asset=None, binding=None)["ready"])

    def test_delete_requires_explicit_no_references(self):
        for check in (None, lambda _identity: None, lambda _identity: True):
            with self.subTest(check=check):
                self.assert_code("asset_in_use", lambda: self.store.delete(self.asset, is_referenced=check))
        self.store.delete({**self.asset, "expires_at": None}, is_referenced=lambda _identity: False)
        self.assertFalse((self.root / self.asset["storage_key"]).exists())

    def test_use_rights_expiry_and_approval_types_are_explicit(self):
        for change in ({"rights_basis": ""}, {"source": "arbitrary_web_image"},
                       {"expires_at": NOW - timedelta(seconds=1)}):
            with self.subTest(change=change):
                with self.assertRaises(MediaError):
                    self.store.put(self.data, **{"source": "owner_upload", "rights_basis": "owned", "now": NOW,
                                                 **change})
        bad = copy.deepcopy(self.asset)
        bad["pixels_verified"] = False
        self.assert_code("invalid_binding", lambda: bind_media(
            bad, draft_id="d", draft_version=1, evidence_hash=EVIDENCE_HASH, reviewed_by="o", semantic_approved=True))


if __name__ == "__main__":
    unittest.main()
