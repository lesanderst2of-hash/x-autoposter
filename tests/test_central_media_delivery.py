"""Hosted image delivery contracts through injected, bounded transports."""

import hashlib
import hmac
import io
import json
import tempfile
import unittest
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit
from urllib.request import Request

from PIL import Image

from xautoposter.central_media_delivery import (DeliveryError, HostedMediaClient, MediaHTTP,
                                               media_fingerprint, private_canonical, read_canonical)
from xautoposter.content_media import LocalMediaStore


NOW = datetime(2026, 10, 26, 12, tzinfo=UTC)
ORIGIN = "https://media.example.com"
SECRET = "test-secret-with-at-least-32-characters"


class Transport:
    def __init__(self, data):
        self.calls, self.data, self.status, self.bad_receipt = [], data, 200, False

    def send(self, method, url, data=None, headers=None):
        self.calls.append((method, url, data, headers))
        if self.status != 200:
            return self.status, b"private server message", {}
        if method == "GET":
            return 200, self.data, {"Content-Type": "image/png"}
        key = urlsplit(url).path.rsplit("/", 1)[-1]
        result = {"code": "media_stored" if method == "PUT" else "media_deleted", "key": key,
                  "sha256": hashlib.sha256(data).hexdigest(), "size_bytes": len(data),
                  "retain_until": int(headers.get("X-Media-Retain-Until") or 0)}
        return 201 if method == "PUT" else 200, b"invalid" if self.bad_receipt else json.dumps(result).encode(), {}


class HostedMediaTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.store = LocalMediaStore(Path(temp.name).resolve() / "media")
        target = io.BytesIO()
        Image.new("RGB", (40, 30), "blue").save(target, format="PNG")
        self.data = target.getvalue()
        self.asset = self.store.put(self.data, source="gemini_generated", rights_basis="generated illustration",
                                    now=NOW, expires_at=NOW + timedelta(days=8))
        self.transport = Transport(self.data)
        self.client = HostedMediaClient(ORIGIN, SECRET, enabled=True, transport=self.transport,
                                        nonce=lambda: "f" * 32)

    def upload(self):
        return self.client.upload(self.store, self.asset, expires_at=NOW + timedelta(days=7), now=NOW)

    def assert_code(self, code, call):
        with self.assertRaises(DeliveryError) as caught:
            call()
        self.assertEqual(caught.exception.code, code)
        self.assertNotIn(SECRET, str(caught.exception))
        return caught.exception

    def test_disabled_never_writes_or_reads_provider(self):
        client = HostedMediaClient(ORIGIN, SECRET, transport=self.transport)
        self.assert_code("media_disabled", lambda: client.upload(self.store, self.asset,
                          expires_at=NOW + timedelta(days=1), now=NOW))
        self.assertEqual(self.transport.calls, [])

    def test_upload_sends_raw_image_with_bound_signature_then_reads_actual_remote_pixels(self):
        hosted = self.upload()
        self.assertEqual(hosted["hosting_status"], "verified")
        self.assertTrue(hosted["delivery_receipt"]["remote_pixels_verified"])
        self.assertEqual([call[0] for call in self.transport.calls], ["PUT", "GET"])
        method, url, data, headers = self.transport.calls[0]
        expected = hmac.new(SECRET.encode(), private_canonical(
            method, urlsplit(url).path, int(NOW.timestamp()), "f" * 32,
            hashlib.sha256(self.data).hexdigest(), "image/png", int((NOW+timedelta(days=7)).timestamp())
        ).encode(), hashlib.sha256).hexdigest()
        self.assertEqual(headers["X-Media-Signature"], expected)
        self.assertEqual(data, self.data)
        self.assertNotIn(SECRET, hosted["public_url"])
        self.assertEqual(hosted["delivery_receipt"]["fingerprint"], media_fingerprint(self.asset))

    def test_real_urllib_requests_keep_put_get_delete_bytes_methods_and_hmac_with_product_agent(self):
        wire = MediaHTTP(timeout=7)
        requests = []
        parent = self
        class Response:
            def __init__(self, status, data, headers):
                self.status, self.data, self.headers = status, data, headers
            def __enter__(self):
                return self
            def __exit__(self, *_args):
                return False
            def read(self, limit):
                parent.assertEqual(limit, 8_000_001)
                return self.data
        def opened(request, *, timeout):
            self.assertIsInstance(request, Request)
            self.assertEqual(timeout, 7)
            requests.append(request)
            return Response(*self.transport.send(request.get_method(), request.full_url,
                request.data, {key.title():value for key,value in request.header_items()}))
        with patch("xautoposter.central_media_delivery.public_url"), patch.object(
                wire.http.opener, "open", side_effect=opened):
            client = HostedMediaClient(ORIGIN, SECRET, enabled=True, transport=wire,
                                       nonce=lambda: "f" * 32)
            hosted = client.upload(self.store, self.asset, expires_at=NOW+timedelta(days=7), now=NOW)
            self.assertTrue(client.delete(hosted, is_referenced=lambda _:False, now=NOW)["deleted"])
        self.assertEqual([r.get_method() for r in requests], ["PUT", "GET", "DELETE"])
        self.assertEqual([r.data for r in requests], [self.data, None, b""])
        for request in requests:
            headers = {key.lower():value for key,value in request.header_items()}
            self.assertEqual(headers["user-agent"], "XAutoposterMedia/1.0")
            if request.get_method() == "GET":
                values = parse_qs(urlsplit(request.full_url).query)
                expected = hmac.new(SECRET.encode(), read_canonical(self.asset["storage_key"],
                    int(values["expires"][0])).encode(), hashlib.sha256).hexdigest()
                self.assertEqual(values["signature"], [expected])
                self.assertEqual(headers["cache-control"], "no-cache")
            else:
                body_hash = hashlib.sha256(request.data).hexdigest()
                expected = hmac.new(SECRET.encode(), private_canonical(request.get_method(),
                    urlsplit(request.full_url).path, int(NOW.timestamp()), "f"*32, body_hash,
                    "image/png" if request.get_method()=="PUT" else "",
                    int((NOW+timedelta(days=7)).timestamp()) if request.get_method()=="PUT" else ""
                ).encode(), hashlib.sha256).hexdigest()
                self.assertEqual(headers["x-media-signature"], expected)
                self.assertEqual(headers["x-media-sha256"], body_hash)
                self.assertEqual(headers["x-media-timestamp"], str(int(NOW.timestamp())))
                self.assertEqual(headers["x-media-nonce"], "f"*32)
        self.assertTrue(hosted["delivery_receipt"]["remote_pixels_verified"])

    def test_media_product_agent_overrides_caller_agent_without_changing_other_headers(self):
        wire = MediaHTTP()
        response = unittest.mock.MagicMock()
        response.__enter__.return_value = response
        response.status, response.headers = 200, {}
        response.read.return_value = b"image-fixture"
        for spelling in ("User-Agent", "user-agent", "USER-AGENT"):
            headers = {spelling:"Python-urllib/fixture", "X-Media-Signature":"fixture-signature"}
            with self.subTest(spelling=spelling), patch("xautoposter.central_media_delivery.public_url"), patch.object(
                    wire.http.opener,"open",return_value=response) as opened:
                self.assertEqual(wire.send("GET",ORIGIN+"/central-media/fixture",headers=headers)[1],b"image-fixture")
            request = opened.call_args.args[0]
            actual = {key.lower():value for key,value in request.header_items()}
            self.assertEqual(actual["user-agent"], "XAutoposterMedia/1.0")
            self.assertEqual(actual["x-media-signature"], "fixture-signature")
            self.assertEqual(headers[spelling], "Python-urllib/fixture")

    def test_verify_covers_scheduled_time_and_returns_buffer_native_asset(self):
        hosted = self.upload()
        result = self.client.verify(self.store, hosted, scheduled_for=NOW+timedelta(days=6), now=NOW)
        self.assertEqual(result["buffer_asset"], {"image": {"url": hosted["public_url"]}})
        self.assert_code("media_url_expiry_invalid", lambda: self.client.verify(
            self.store, hosted, scheduled_for=NOW+timedelta(days=7), now=NOW))

    def test_local_and_remote_pixels_must_both_match_frozen_asset(self):
        hosted = self.upload()
        other = io.BytesIO()
        Image.new("RGB", (40,30), "red").save(other, format="PNG")
        self.transport.data = other.getvalue()
        self.assert_code("remote_media_hash_mismatch", lambda: self.client.verify(
            self.store, hosted, scheduled_for=NOW+timedelta(hours=2), now=NOW))
        self.transport.data = b"not an image"
        self.assert_code("remote_media_invalid", lambda: self.client.verify(
            self.store, hosted, scheduled_for=NOW+timedelta(hours=2), now=NOW))

    def test_bad_mutation_receipt_and_server_failure_remain_unknown_and_single_attempt(self):
        self.transport.bad_receipt = True
        error = self.assert_code("media_result_unknown", self.upload)
        self.assertTrue(error.unknown)
        self.assertEqual(len(self.transport.calls), 1)
        self.transport.bad_receipt, self.transport.status = False, 503
        error = self.assert_code("media_result_unknown", self.upload)
        self.assertTrue(error.unknown)
        self.assertEqual(len(self.transport.calls), 2)

    def test_readback_failure_does_not_claim_upload_verified(self):
        self.transport.data = b"not an image"
        self.assert_code("remote_media_invalid", self.upload)
        self.assertEqual([call[0] for call in self.transport.calls], ["PUT", "GET"])

    def test_arbitrary_public_url_redirect_target_extra_query_and_forged_signature_rejected(self):
        hosted = self.upload()
        original = hosted["public_url"]
        self.transport.calls.clear()
        for bad in (original.replace(ORIGIN,"https://127.0.0.1"), original+'&token=secret',
                    original.replace('/central-media/','/elsewhere/'), original.replace('signature=','signature=ff'),
                    original.replace('signature=','signature=%E4%B8%AD')):
            with self.subTest(url=bad):
                with self.assertRaises(DeliveryError):
                    self.client.verify(self.store,{**hosted,"public_url":bad},scheduled_for=NOW,now=NOW)
        self.assertEqual(self.transport.calls, [])

    def test_unsafe_origin_key_and_missing_credentials_rejected_without_network(self):
        for origin in ('http://media.example.com','https://127.0.0.1','https://a:b@example.com',
                       ORIGIN+'/path', ORIGIN+'?token=secret'):
            self.assert_code("invalid_media_origin", lambda: HostedMediaClient(origin,SECRET,enabled=True))
        self.assert_code("media_credential_missing", lambda: HostedMediaClient(ORIGIN,'short'))
        self.assert_code("invalid_asset", lambda: media_fingerprint({**self.asset,"storage_key":"../private"}))

    def test_deletion_requires_explicit_no_references_before_signed_mutation(self):
        hosted = self.upload()
        self.transport.calls.clear()
        for check in (None, lambda _:True, lambda _:None):
            self.assert_code("asset_in_use", lambda: self.client.delete(hosted,is_referenced=check,now=NOW))
        self.assertEqual(self.transport.calls, [])
        self.assertTrue(self.client.delete(hosted,is_referenced=lambda _:False,now=NOW)["deleted"])
        self.assertEqual(self.transport.calls[0][0], 'DELETE')

    def test_canonical_fingerprint_survives_url_refresh_and_readback_timestamp_changes(self):
        hosted = self.upload()
        renewed = {**hosted,"public_url":"new capability","delivery_receipt":{"verified_at":"later"}}
        self.assertEqual(media_fingerprint(hosted),media_fingerprint(renewed))
        self.assertNotEqual(media_fingerprint(hosted),media_fingerprint({**hosted,"width":41}))


if __name__ == "__main__":
    unittest.main()
