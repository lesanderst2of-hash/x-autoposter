"""Offline supply contracts stop at prepared material, never enabled production.

All project text, file bytes, rights declarations and URLs are synthetic. These
tests do not verify an official source, legal permission, remote bytes or X UI.
"""

import base64
import contextlib
import hashlib
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import test_project_supply as project_fixtures
from test_system import NOW, NoNetwork
from xautoposter import project_supply
from xautoposter.collectors import Collector
from xautoposter.config import load
from xautoposter.media_registry import prepare_registration
from xautoposter.util import iso


# A tiny synthetic PNG, not a screenshot or a statement of real usage rights.
PNG = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII="
)


class SupplyReadinessContractTests(unittest.TestCase):
    def test_project_cli_prepares_and_checks_disabled_private_material_without_activation(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            bundle, prepared, settings = root / "draft.json", root / "reviewed.json", root / "settings.json"
            item = {**project_fixtures.project_entry(), "snapshot_sha256": ""}
            bundle.write_text(json.dumps({"version": 1, "entries": [item]}, ensure_ascii=False))
            cfg = load()
            cfg["sources"] = [project_fixtures.project_source(bundle, enabled=False)]
            settings.write_text(json.dumps(cfg, ensure_ascii=False))
            original_settings, original_bundle = settings.read_bytes(), bundle.read_bytes()
            output = io.StringIO()
            with (patch("socket.getaddrinfo", side_effect=AssertionError("DNS")),
                  patch("urllib.request.urlopen", side_effect=AssertionError("HTTP")),
                  contextlib.redirect_stdout(output)):
                code = project_supply.main([
                    "--config", str(settings), "--source-id", "local-project-docs",
                    "--now", iso(NOW), "--prepare-output", str(prepared),
                ])
            self.assertEqual(code, 0)
            result = json.loads(output.getvalue())
            self.assertEqual(result["status"], "prepared_local_snapshots")
            self.assertFalse(result["enabled"])
            self.assertFalse(result["live_source_verified"])
            for name in ("network_calls", "ai_calls", "database_writes"):
                self.assertEqual(result[name], 0)
            self.assertEqual(settings.read_bytes(), original_settings)
            self.assertEqual(bundle.read_bytes(), original_bundle)
            saved = json.loads(prepared.read_text())["entries"][0]
            for key in ("published_at", "observed_at", "reviewed_at", "summary"):
                self.assertEqual(saved[key], item[key])
            cfg["sources"][0]["file"] = str(prepared)
            settings.write_text(json.dumps(cfg, ensure_ascii=False))
            checked_settings = settings.read_bytes()
            output = io.StringIO()
            with (patch("socket.getaddrinfo", side_effect=AssertionError("DNS")),
                  contextlib.redirect_stdout(output)):
                code = project_supply.main([
                    "--config", str(settings), "--source-id", "local-project-docs", "--now", iso(NOW),
                ])
            self.assertEqual(code, 0)
            self.assertEqual(json.loads(output.getvalue())["status"], "valid_local_snapshots")
            self.assertEqual(settings.read_bytes(), checked_settings)
            # Passing preparation does not activate even a readable valid file.
            with patch.object(project_supply, "_read", side_effect=AssertionError("disabled intake")):
                self.assertEqual(Collector(NoNetwork(), cfg).collect(NOW), [])

    def test_media_contract_keeps_missing_hosting_unusable_and_remote_checks_unknown(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "synthetic.png").write_bytes(PNG)
            recipe = {"version": 1, "asset_file": "synthetic.png",
                      "source_url": "https://fixture.example/documentation",
                      "basis": "owned", "reference": "Synthetic rights fixture, not a real license",
                      "attested_for_x_attachment": True}
            with (patch("socket.getaddrinfo", side_effect=AssertionError("DNS")),
                  patch("urllib.request.urlopen", side_effect=AssertionError("HTTP"))):
                pending = prepare_registration(recipe, base_dir=root)
                ready = prepare_registration(
                    {**recipe, "media_url": "https://cdn.fixture.example/synthetic.png"}, base_dir=root)
            self.assertEqual(pending["status"], "awaiting_hosted_url")
            self.assertEqual(pending["config_patch"]["editorial"]["source_media_permissions"], [])
            self.assertEqual(ready["status"], "ready_for_config_review")
            [entry] = ready["config_patch"]["editorial"]["source_media_permissions"]
            self.assertEqual(entry["source_url"], recipe["source_url"])
            self.assertEqual(entry["asset"]["content_sha256"], hashlib.sha256(PNG).hexdigest())
            self.assertEqual(entry["asset"]["size_bytes"], len(PNG))
            for result in (pending, ready):
                self.assertFalse(result["checks"]["hosted_bytes_verified"])
                self.assertFalse(result["checks"]["legal_rights_verified_by_system"])
                self.assertFalse(result["checks"]["upload_performed"])
                self.assertFalse(result["checks"]["production_config_modified"])
                self.assertNotIn(str(root), json.dumps(result))

    def test_video_duration_and_poster_contract_does_not_infer_unsupported_fields(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            # A signature fixture exercises declared metadata, not playback.
            (root / "synthetic.mp4").write_bytes(b"\x00\x00\x00\x18ftypmp42" + b"\x00" * 32)
            recipe = {"version": 1, "asset_file": "synthetic.mp4",
                      "source_url": "https://fixture.example/documentation",
                      "media_url": "https://cdn.fixture.example/synthetic.mp4",
                      "basis": "permission", "reference": "Synthetic permission fixture only",
                      "attested_for_x_attachment": True}
            for extra in ({}, {"duration_seconds": 0.1}, {"duration_seconds": 141},
                          {"duration_seconds": 12, "poster": "https://cdn.fixture.example/poster.png"},
                          {"duration_seconds": 12, "mime_type": "video/mp4"}):
                with self.subTest(extra=extra), self.assertRaises(ValueError):
                    prepare_registration({**recipe, **extra}, base_dir=root)
            prepared = prepare_registration({**recipe, "duration_seconds": 12}, base_dir=root)
            [entry] = prepared["config_patch"]["editorial"]["source_media_permissions"]
            self.assertEqual(entry["asset"]["duration_seconds"], 12)
            self.assertEqual(entry["asset"]["type"], "video")
            self.assertNotIn("poster", entry["asset"])


if __name__ == "__main__":
    unittest.main()
