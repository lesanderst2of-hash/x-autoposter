"""Source-only attachments: offline fixtures, no downloads or public writes."""

import copy
import unittest
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

from xautoposter import agent_reach_child as CHILD
from xautoposter import x_cli_tracking as CLI
from xautoposter import x_trends as OFFICIAL
from xautoposter.collectors import Collector, parse_rss
from xautoposter.media import (MAX_SOURCE_MEDIA, extract_html_media, extract_x_media,
                               normalize_media, select_post_media,
                               validate_source_media_permissions)
from xautoposter.util import iso
from test_agent_reach_x import OBSERVED, payload, tweet as raw_tweet
from test_x_cli_tracking import NOW, Reader, config as cli_config, output, record
from test_x_trends import API, KEY, NOW as API_NOW, config as api_config, response, tweet

SOURCE = "https://publisher.example/story"
PHOTO = "https://cdn.example/photo.jpg"
VIDEO = "https://video.example/demo.mp4"
PREVIEW = "https://cdn.example/preview.jpg"


def source(media, **values):
    return {"id": "original", "url": SOURCE, "media": media, "trust": 0.9,
            "primary_source": 1, **values}


def fixture_media_config(news, cfg=None):
    """Explicit permission fixtures; never used by production source ingestion."""
    cfg = copy.deepcopy(cfg or {})
    permissions = []
    for item in news:
        for media in normalize_media(item.get("media", []), item["url"]):
            for url in (media["url"], media.get("thumbnail_url")):
                if url and not any(p["source_url"] == item["url"] and p["media_url"] == url
                                   for p in permissions):
                    permissions.append({"source_url": item["url"], "media_url": url,
                                        "scope": "x_attachment", "basis": "permission",
                                        "reference": "offline-fixture-operator-permission"})
    cfg.setdefault("editorial", {})["source_media_permissions"] = permissions
    return cfg


def choose_fixture_media(news, cfg=None):
    return select_post_media(news, fixture_media_config(news, cfg))


class MediaNormalizationTests(unittest.TestCase):
    def test_public_media_preserves_source_and_optional_metadata_without_io(self):
        values = [{"type": "photo", "url": PHOTO, "alt_text": "原帖截图", "size_bytes": "42"},
                  {"type": "video", "url": VIDEO, "thumbnail_url": PREVIEW,
                   "duration_ms": 12000, "size_bytes": 500000}]
        with patch("socket.getaddrinfo", side_effect=AssertionError("media must not resolve DNS")), \
                patch("urllib.request.urlopen", side_effect=AssertionError("media must not download")):
            media = normalize_media(values, SOURCE)
        self.assertEqual(media[0], {"type": "image", "url": PHOTO,
                                   "source_url": SOURCE, "alt_text": "原帖截图", "size_bytes": 42})
        self.assertEqual(media[1]["duration_seconds"], 12)
        self.assertEqual(normalize_media(media), media)
        self.assertEqual(normalize_media(media, SOURCE), media)
        origin = "https://x.com/fixture/status/123"
        for asset in ("https://cdn.example/images/asset42", "https://pbs.twimg.com/media/image42"):
            with self.subTest(extensionless_asset=asset):
                media = normalize_media([{"type": "photo", "url": asset}], origin)
                self.assertEqual(media, [{"type": "image", "url": asset, "source_url": origin}])
                self.assertEqual(normalize_media(media), media)

    def test_bad_files_are_optional_not_errors(self):
        bad_urls = ["http://cdn.example/a.jpg", "file:///tmp/a.jpg", "data:image/png;base64,a",
                    "https://user:pass@cdn.example/a.jpg", "https://localhost/a.jpg",
                    "https://home.local/a.jpg", "https://metadata.google.internal/a.jpg",
                    "https://127.0.0.1/a.jpg", "https://127.1/a.jpg", "https://0177.0.0.1/a.jpg",
                    "https://10.1.2.3/a.jpg", "https://[::1]/a.jpg", "https://cdn.example:8443/a.jpg",
                    "https://cdn.example/a.jpg?token=private", "https://cdn.example/a.jpg#fragment",
                    "https://cdn.example/a.svg", "https://cdn.example/a.html",
                    "https://cdn.example/a.mp4?X-Amz-Signature=expires",
                    SOURCE, "https://PUBLISHER.EXAMPLE:443/story",
                    "https://x.com/fixture/status/123", "https://www.x.com/image.png",
                    "https://twitter.com/fixture/status/123", "https://mobile.twitter.com/status/123",
                    "https://pic.twitter.com/image", "https://t.co/image.jpg"]
        for url in bad_urls:
            with self.subTest(url=url):
                self.assertEqual(normalize_media([{"type": "image", "url": url}], SOURCE), [])
                media = normalize_media([{"type": "video", "url": VIDEO, "thumbnail_url": url}], SOURCE)
                self.assertEqual(media, [{"type": "video", "url": VIDEO, "source_url": SOURCE}])
        self.assertEqual(normalize_media([None, 4, {"url": []}, {"type": {"bad": 1}, "url": "/no-extension"}], SOURCE), [])
        self.assertEqual(normalize_media({"url": PHOTO}, SOURCE), [])

    def test_deduplicates_bounds_and_recognizes_x_format_query(self):
        photos = [{"type": "image", "url": f"https://pbs.twimg.com/media/image{i}?format=jpg&name=large"}
                  for i in range(40)]
        media = normalize_media([photos[0], photos[0], *photos], SOURCE)
        self.assertEqual(len(media), MAX_SOURCE_MEDIA)
        self.assertEqual(len({item["url"] for item in media}), len(media))
        self.assertEqual(normalize_media([{"type": "image", "url": "/photo.png"}], SOURCE)[0]["url"],
                         "https://publisher.example/photo.png")

    def test_unknown_numeric_metadata_never_blocks_valid_media(self):
        media = normalize_media([{"type": "video", "url": VIDEO, "duration_seconds": float("nan"),
                                  "size_bytes": True, "thumbnail_url": "http://bad.example/a.jpg"}], SOURCE)
        self.assertEqual(media, [{"type": "video", "url": VIDEO, "source_url": SOURCE}])


class SourceExtractionTests(unittest.TestCase):
    def test_rss_media_enclosures_and_html_survive_text_conversion(self):
        summary = "这是原始新闻正文，描述今天公开的新功能以及用户可以查阅的完整说明。" * 2
        body = f'''<rss xmlns:media="http://search.yahoo.com/mrss/"><channel><item>
          <link>{SOURCE}</link><title>公开新功能说明</title><pubDate>{iso(NOW)}</pubDate>
          <description><![CDATA[<p>{summary}</p><img src="/detail.png" alt="原图说明"/>]]></description>
          <media:content url="{PHOTO}" medium="image" type="image/jpeg" fileSize="1200"/>
          <enclosure url="{VIDEO}" type="video/mp4" length="500000"/>
        </item></channel></rss>'''.encode()
        row = parse_rss(body)[0]
        self.assertIn(summary, row["summary"])
        self.assertEqual({item["url"] for item in row["media"]}, {PHOTO, VIDEO, "https://publisher.example/detail.png"})
        cfg = {"collection": {"max_source_chars": 1000, "max_age_hours": 18,
                              "future_tolerance_minutes": 5}, "editorial": {"blocked_terms": []}}
        src = {"id": "fixture", "kind": "rss", "allowed_domains": ["publisher.example"],
               "trust": 0.9, "primary": True}
        item = Collector(None, cfg).convert(src, row, NOW)
        self.assertEqual(item.summary, summary)
        self.assertEqual(item.media, row["media"])

    def test_atom_enclosure_and_xhtml_images(self):
        body = f'''<feed xmlns="http://www.w3.org/2005/Atom"><entry>
          <link rel="alternate" href="{SOURCE}"/><link rel="enclosure" href="{VIDEO}" type="video/mp4"/>
          <content type="xhtml"><div xmlns="http://www.w3.org/1999/xhtml"><p>Original description</p>
          <img src="{PHOTO}" alt="Source photo"/></div></content>
        </entry></feed>'''.encode()
        media = parse_rss(body)[0]["media"]
        self.assertEqual({item["url"] for item in media}, {PHOTO, VIDEO})

    def test_html_video_uses_mp4_or_original_preview(self):
        html = f'<video poster="{PREVIEW}"><source src="https://video.example/live.m3u8" type="application/x-mpegURL"><source src="{VIDEO}" type="video/mp4"></video>'
        media = extract_html_media(html, SOURCE)
        self.assertEqual(choose_fixture_media([source(media)])[0]["url"], VIDEO)
        media = extract_html_media(f'<video src="https://video.example/live.m3u8" poster="{PREVIEW}"></video>', SOURCE)
        self.assertEqual(media, [{"type": "image", "url": PREVIEW, "source_url": SOURCE}])

    def test_x_uses_original_entities_highest_playable_variant_and_not_page_link(self):
        raw = {"legacy": {"entities": {"media": [{"type": "photo", "media_url_https": "https://cdn.example/wrong.jpg"}]},
            "extended_entities": {"media": [{"type": "photo", "url": "https://t.co/page", "media_url_https": PHOTO},
                {"type": "video", "media_url_https": PREVIEW, "video_info": {"duration_millis": 20000,
                 "variants": [{"url": "https://video.example/demo-low.mp4", "content_type": "video/mp4", "bitrate": 200},
                    {"url": VIDEO, "content_type": "video/mp4", "bitrate": 400},
                    {"url": "https://video.example/stream.m3u8", "content_type": "application/x-mpegURL", "bitrate": 9999},
                    {"url": "https://127.0.0.1/private.mp4", "content_type": "video/mp4", "bitrate": 99999}]}}]}}}
        media = extract_x_media(raw, SOURCE)
        chosen = choose_fixture_media([source(media)])
        self.assertEqual(chosen[0]["url"], VIDEO)
        self.assertEqual(chosen[0]["duration_seconds"], 20)
        self.assertNotIn("https://t.co/page", {item["url"] for item in media})
        self.assertNotIn("https://cdn.example/wrong.jpg", {item["url"] for item in media})

    def test_worker_preserves_original_file_fields_and_bounds(self):
        raw = raw_tweet()
        raw["legacy"]["extended_entities"] = {"media": [{"type": "photo", "media_url_https": PHOTO,
                                                           "arbitrary_nested_field": {"ignore": True}}] * 50}
        rows, _ = CHILD.normalize_payload(payload([raw]), "SearchTimeline", OBSERVED, 10,
                                          lambda value: SimpleNamespace(text=value["legacy"]["full_text"]))
        self.assertEqual(len(rows[0]["media"]), 12)
        self.assertNotIn("arbitrary_nested_field", rows[0]["media"][0])
        self.assertEqual(extract_x_media(rows[0], rows[0]["url"])[0]["url"], PHOTO)

    def test_x_page_link_without_playable_variant_uses_preview(self):
        for link in ("https://t.co/original", "https://x.com/fixture/status/123"):
            raw = {"media": [{"type": "video", "url": link, "media_url_https": PREVIEW}]}
            media = extract_x_media(raw, SOURCE)
            self.assertEqual(media, [{"type": "image", "url": PREVIEW, "source_url": SOURCE}])
            photos = {"media": [{"type": "photo", "url": link},
                                {"type": "photo", "url": link, "media_url_https": PHOTO}]}
            self.assertEqual(extract_x_media(photos, SOURCE),
                             [{"type": "image", "url": PHOTO, "source_url": SOURCE}])


class AttachmentChoiceTests(unittest.TestCase):
    def test_at_most_four_images_or_one_gif_or_one_video(self):
        photos = [{"type": "image", "url": f"https://cdn.example/{i}.jpg"} for i in range(8)]
        self.assertEqual(len(choose_fixture_media([source(photos)])), 4)
        animated = photos + [{"type": "gif", "url": "https://cdn.example/animation.gif"}]
        self.assertEqual([item["type"] for item in choose_fixture_media([source(animated)])], ["gif"])
        with_video = photos + [{"type": "video", "url": VIDEO}]
        self.assertEqual([item["type"] for item in choose_fixture_media([source(with_video)])], ["video"])

    def test_known_excess_uses_preview_unknown_metadata_does_not_block(self):
        for details in ({"duration_seconds": 141}, {"duration_seconds": 0.1},
                        {"size_bytes": 513 * 1024 * 1024}):
            media = [{"type": "video", "url": VIDEO, "thumbnail_url": PREVIEW, **details}]
            chosen = choose_fixture_media([source(media)])
            self.assertEqual(normalize_media(chosen), [{"type": "image", "url": PREVIEW, "source_url": SOURCE}])
        self.assertEqual(choose_fixture_media([source([{"type": "video", "url": VIDEO}])])[0]["url"], VIDEO)
        self.assertEqual(choose_fixture_media([source([{"type": "image", "url": PHOTO, "size_bytes": 6 * 1024 * 1024}])]), [])

    def test_cited_source_priority_and_attribution_do_not_mix_events(self):
        secondary = source([{"type": "video", "url": VIDEO}], primary_source=0, url="https://second.example/story")
        primary = source([{"type": "image", "url": PHOTO}])
        chosen = choose_fixture_media([secondary, primary])
        self.assertEqual(normalize_media(chosen), [{"type": "image", "url": PHOTO, "source_url": SOURCE}])
        primary["trust"] = 0.5
        chosen = choose_fixture_media([primary, secondary], {"editorial": {"min_trust": 0.8}})
        self.assertEqual(chosen[0]["source_url"], secondary["url"])

    def test_disabled_media_or_no_attribution_is_plain_text_fallback(self):
        for key in ("include_source_media", "include_source_url"):
            self.assertEqual(choose_fixture_media([source([{"type": "image", "url": PHOTO}])],
                                              {"editorial": {key: False}}), [])
        self.assertEqual(select_post_media([]), [])

    def test_excluded_alt_text_is_removed_without_losing_the_source_image(self):
        cfg = {"editorial": {"blocked_terms": ["operator excluded caption"]}}
        for alt in ("A political election campaign", "operator excluded caption", "全网热搜截图"):
            chosen = choose_fixture_media([source([{"type": "image", "url": PHOTO, "alt_text": alt}])], cfg)
            self.assertEqual(normalize_media(chosen), [{"type": "image", "url": PHOTO, "source_url": SOURCE}])


class MediaPermissionTests(unittest.TestCase):
    def setUp(self):
        self.news = [source([{"type": "image", "url": PHOTO}])]
        self.cfg = fixture_media_config(self.news)
        [self.permission] = self.cfg["editorial"]["source_media_permissions"]

    def test_attribution_and_source_self_attestation_do_not_authorize_upload(self):
        self.news[0]["rights"] = self.permission
        self.news[0]["source_media_permissions"] = [self.permission]
        self.news[0]["media"][0]["rights"] = {
            "verified_by": "operator_config", **self.permission,
        }
        self.assertEqual(select_post_media(self.news), [])
        self.assertNotIn("rights", normalize_media(self.news[0]["media"], SOURCE)[0])

    def test_explicit_operator_permission_records_its_exact_scope_without_io(self):
        with patch("socket.getaddrinfo", side_effect=AssertionError("no DNS")), \
                patch("urllib.request.urlopen", side_effect=AssertionError("no download")):
            [chosen] = select_post_media(self.news, self.cfg)
        self.assertEqual(chosen["rights"], {"verified_by": "operator_config", **self.permission})
        self.assertEqual(chosen["source_url"], SOURCE)
        self.assertEqual(chosen["url"], PHOTO)
        self.assertEqual(self.news[0]["media"], [{"type": "image", "url": PHOTO}])

    def test_license_and_public_domain_require_an_operator_checked_evidence_url(self):
        for basis in ("license", "public_domain"):
            with self.subTest(basis=basis):
                self.permission["basis"] = basis
                self.permission.pop("evidence_url", None)
                with self.assertRaises(ValueError):
                    validate_source_media_permissions([self.permission])
                self.assertEqual(select_post_media(self.news, self.cfg), [])
                self.permission["evidence_url"] = "https://publisher.example/media-use-terms"
                [chosen] = select_post_media(self.news, self.cfg)
                self.assertEqual(chosen["rights"]["evidence_url"], self.permission["evidence_url"])

    def test_permission_is_not_shared_by_other_assets_sources_or_usage_scopes(self):
        for field, changed in (
            ("media_url", "https://cdn.example/another.jpg"),
            ("source_url", "https://publisher.example/another-story"),
            ("scope", "view_only"),
        ):
            with self.subTest(field=field):
                cfg = copy.deepcopy(self.cfg)
                cfg["editorial"]["source_media_permissions"][0][field] = changed
                self.assertEqual(select_post_media(self.news, cfg), [])

    def test_unapproved_preview_is_not_authorized_by_permission_for_its_video(self):
        news = [source([{"type": "video", "url": VIDEO,
                         "thumbnail_url": PREVIEW, "duration_seconds": 141}])]
        cfg = fixture_media_config(news)
        cfg["editorial"]["source_media_permissions"] = [
            p for p in cfg["editorial"]["source_media_permissions"] if p["media_url"] == VIDEO
        ]
        self.assertEqual(select_post_media(news, cfg), [])
        # An explicitly allowed preview is independent of the parent's rights.
        cfg["editorial"]["source_media_permissions"][0]["media_url"] = PREVIEW
        [chosen] = select_post_media(news, cfg)
        self.assertEqual(chosen["url"], PREVIEW)
        self.assertEqual(chosen["rights"]["media_url"], PREVIEW)

    def test_cached_rights_do_not_survive_operator_revocation_as_authority(self):
        selected = select_post_media(self.news, self.cfg)
        cached_news = [{**self.news[0], "media": selected}]
        self.assertEqual(select_post_media(cached_news, {"editorial": {}}), [])
        self.assertEqual(select_post_media(cached_news, self.cfg), selected)

    def test_invalid_optional_registry_omits_attachments_without_exceptions(self):
        malformed = [None, {}, "permission", [None], [self.permission] * 2]
        for field, value in (
            ("basis", []), ("basis", "public"), ("reference", ""),
            ("reference", "line\nbreak"), ("scope", "anywhere"),
            ("media_url", "/relative.jpg"), ("source_url", "https://127.0.0.1/private"),
            ("evidence_url", "http://publisher.example/terms"), ("extra", True),
        ):
            malformed.append([{**self.permission, field: value}])
        for values in malformed:
            with self.subTest(values=values):
                with self.assertRaises(ValueError):
                    validate_source_media_permissions(values)
                self.assertEqual(select_post_media(self.news, {
                    "editorial": {"source_media_permissions": values},
                }), [])


class XSnapshotMediaTests(unittest.TestCase):
    def collect_cli(self, raw=None, cfg=None, now=NOW, **kwargs):
        with patch.object(CLI, "now_utc", return_value=now):
            return CLI.collect_cli_sample(cfg or cli_config(), Reader(output([raw or record()])), now, **kwargs)

    def test_cli_media_survives_snapshot_news_and_baseline(self):
        raw = record(media=[{"type": "photo", "media_url_https": PHOTO}])
        cfg = cli_config()
        report = self.collect_cli(raw, cfg)
        self.assertEqual(CLI.validate_cli_report(report, cfg, NOW), report)
        news, contexts = CLI.cli_report_to_news(report, cfg, NOW)
        self.assertEqual(news[0]["media"][0]["url"], PHOTO)
        self.assertEqual(contexts[news[0]["id"]]["media"], news[0]["media"])
        after = NOW + timedelta(hours=1)
        raw["observed_at"] = iso(after)
        later = self.collect_cli(raw, cfg, after, previous=report)
        self.assertEqual(CLI.validate_cli_report(later, cfg, after), later)
        self.assertEqual(later["baseline"]["records"][0]["media"], report["records"][0]["media"])

    def test_old_and_malformed_media_snapshots_keep_text_eligible(self):
        cfg = cli_config()
        report = self.collect_cli()
        self.assertNotIn("media", report["records"][0])
        self.assertEqual(CLI.validate_cli_report(report, cfg, NOW), report)
        for media in ("unexpected", [{"type": "image", "url": "https://127.0.0.1/private.jpg"}],
                      [{"type": {"bad": True}, "url": "/no-format"}]):
            broken = copy.deepcopy(report)
            broken["records"][0]["media"] = media
            self.assertEqual(CLI.validate_cli_report(broken, cfg, NOW), report)
            collected = self.collect_cli(record(media=media), cfg)
            self.assertEqual(collected["sample_count"], 1)

    def test_official_expands_only_attached_keys_with_no_extra_requests(self):
        original = tweet()
        original["attachments"] = {"media_keys": ["3_1"]}
        raw = response([original])
        raw["includes"]["media"] = [{"media_key": "3_1", "type": "photo", "url": PHOTO},
                                     {"media_key": "3_2", "type": "photo", "url": "https://cdn.example/unrelated.jpg"}]
        api = API(raw)
        cfg = api_config()
        report = OFFICIAL.collect_sample(cfg, api, KEY, API_NOW)
        self.assertEqual(len(api.calls), 1)
        params = parse_qs(urlsplit(api.calls[0][0]).query)
        self.assertIn("attachments.media_keys", params["expansions"][0])
        self.assertEqual(report["records"][0]["media"], [{"type": "image", "url": PHOTO,
                                                        "source_url": report["records"][0]["url"]}])
        self.assertEqual(OFFICIAL._validate_report(report, cfg, API_NOW), report)
        news, contexts = OFFICIAL.report_to_news(report, cfg, API_NOW)
        self.assertEqual(news[0]["media"][0]["source_url"], news[0]["url"])
        self.assertEqual(contexts[news[0]["id"]]["media"], news[0]["media"])

    def test_official_old_and_malformed_media_remain_valid(self):
        cfg = api_config()
        report = OFFICIAL.collect_sample(cfg, API(), KEY, API_NOW)
        self.assertNotIn("media", report["records"][0])
        self.assertEqual(OFFICIAL._validate_report(report, cfg, API_NOW), report)
        invalid = copy.deepcopy(report)
        invalid["records"][0]["media"] = {"unsupported": "field"}
        self.assertEqual(OFFICIAL._validate_report(invalid, cfg, API_NOW), report)


if __name__ == "__main__":
    unittest.main()
