"""Known oversized-stock-feed migration; no keys, DNS, AI or publishing."""

import copy
import json
import unittest
from unittest.mock import patch

import test_local_update as BASE
from xautoposter.config import load
from xautoposter.source_migrations import (
    CLOUDFLARE_NOTE, CLOUDFLARE_RSS, OLD_CLOUDFLARE_NOTE, OLD_CLOUDFLARE_RSS,
    migrate_stock_cloudflare,
)


class CloudflareMigrationTests(unittest.TestCase):
    def setUp(self):
        self.fixture = BASE.UpdateTests("test_same_folder_is_noop")
        self.fixture.setUp()
        self.addCleanup(self.fixture.tearDown)
        self.source, self.target = self.fixture.source, self.fixture.target
        self.cfg = load()
        # Replace the installed product feed with one legacy fixture, rather
        # than appending a duplicate ID to an already expanded configuration.
        self.cfg["sources"] = [
            source for source in self.cfg["sources"] if source["id"] != "cloudflare-changelog"
        ]
        self.stock = {
            "id": "cloudflare-changelog", "kind": "rss", "enabled": True,
            "url": OLD_CLOUDFLARE_RSS, "allowed_domains": ["developers.cloudflare.com"],
            "publisher": "Cloudflare", "trust": 0.9, "primary": True,
            "note": OLD_CLOUDFLARE_NOTE,
        }
        self.cfg["sources"].append(copy.deepcopy(self.stock))

    def write_cfg(self, cfg=None):
        (self.target / "config/settings.json").write_text(json.dumps(cfg or self.cfg, ensure_ascii=False), encoding="utf-8")

    def update(self):
        with patch("socket.getaddrinfo", side_effect=AssertionError("offline migration must not resolve")):
            return BASE.updater.update(self.source, self.target)

    def test_default_global_url_migrates_without_changing_budget_or_history(self):
        self.write_cfg()
        before = (self.target / "config/settings.json").read_bytes()
        private = self.target / "reports/ai-cost-tests.db"
        private.parent.mkdir()
        private.write_bytes(b"unissued fixture history preserve bytes")
        result = self.update()
        current = load(self.target / "config/settings.json")
        expected = copy.deepcopy(self.cfg)
        expected["sources"][-1].update(url=CLOUDFLARE_RSS, note=CLOUDFLARE_NOTE)
        self.assertEqual(current, expected)
        self.assertEqual(private.read_bytes(), b"unissued fixture history preserve bytes")
        self.assertEqual(result["stock_rss_urls_migrated"], ["cloudflare-changelog"])
        self.assertFalse(result["credentials_read"])
        self.assertEqual(result["api_calls"], 0)
        self.assertEqual((BASE.Path(result["backup_folder"]) / "config/settings.json").read_bytes(), before)

    def test_disabled_flag_custom_trust_and_note_remain_intact(self):
        self.cfg["sources"][-1].update(enabled=False, trust=0.82, note="用户自己的来源说明")
        self.write_cfg()
        self.update()
        expected = copy.deepcopy(self.cfg)
        expected["sources"][-1]["url"] = CLOUDFLARE_RSS
        self.assertEqual(load(self.target / "config/settings.json"), expected)

    def test_custom_cloudflare_url_is_not_overwritten(self):
        self.cfg["sources"][-1]["url"] = "https://developers.cloudflare.com/changelog/rss/ai-gateway.xml"
        self.write_cfg()
        result = self.update()
        self.assertEqual(load(self.target / "config/settings.json"), self.cfg)
        self.assertEqual(result["stock_rss_urls_migrated"], [])

    def test_changed_identity_allowlist_or_auth_is_never_treated_as_stock(self):
        for fields in ({"id": "custom-changelog"}, {"kind": "json"}, {"allowed_domains": ["developers.cloudflare.com", "example.org"]}, {"publisher": "Custom Publisher"}, {"primary": False}, {"token_env": "SOURCE_FIXTURE_TOKEN"}):
            with self.subTest(fields=fields):
                source = {**self.stock, **fields}
                original = copy.deepcopy(source)
                self.assertFalse(migrate_stock_cloudflare(source))
                self.assertEqual(source, original)

    def test_absent_cloudflare_source_is_not_added_by_update(self):
        cfg = load()
        cfg["sources"] = [
            source for source in cfg["sources"] if source["id"] != "cloudflare-changelog"
        ]
        self.write_cfg(cfg)
        result = self.update()
        self.assertEqual(load(self.target / "config/settings.json"), cfg)
        self.assertEqual(result["stock_rss_urls_migrated"], [])

    def test_second_update_is_idempotent_for_source_repair(self):
        self.write_cfg()
        self.update()
        current = load(self.target / "config/settings.json")
        result = self.update()
        self.assertEqual(load(self.target / "config/settings.json"), current)
        self.assertEqual(result["stock_rss_urls_migrated"], [])
        self.assertEqual(len(current["sources"]), len(self.cfg["sources"]))

    def test_write_failure_restores_global_url_and_original_source_choices(self):
        self.write_cfg()
        before = (self.target / "config/settings.json").read_bytes()
        original_write = BASE.updater.write_bytes
        calls = 0
        def fail_once(path, data, mode):
            nonlocal calls
            calls += 1
            if calls == 2:
                raise OSError("fixture write failure")
            return original_write(path, data, mode)
        with patch.object(BASE.updater, "write_bytes", side_effect=fail_once), self.assertRaises(OSError):
            self.update()
        self.assertEqual((self.target / "config/settings.json").read_bytes(), before)

    def test_new_catalog_uses_the_same_official_product_feed(self):
        catalog = json.loads((BASE.Path(__file__).resolve().parents[1] / "config/sources.expansion.json").read_text())
        source = next(s for s in catalog["sources"] if s["id"] == "cloudflare-changelog")
        self.assertEqual(source["url"], CLOUDFLARE_RSS)
        self.assertEqual(source["note"], CLOUDFLARE_NOTE)
        self.assertEqual(source["allowed_domains"], ["developers.cloudflare.com"])
        self.assertEqual(source["publisher"], "Cloudflare")


if __name__ == "__main__":
    unittest.main()
