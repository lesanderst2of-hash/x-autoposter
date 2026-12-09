"""Pure native-quote intent and reconciliation checks; no remote services."""

import copy
import json
import unittest

from xautoposter.publication import (
    matches_publication,
    pin_publication,
    publication_for,
    remote_quote_id,
    x_status_id,
)


FIRST = "https://x.com/i/web/status/1234567890123456789"
SECOND = "https://twitter.com/other/status/2234567890123456789"
ALIAS = "https://x.com/source/status/1234567890123456789?s=20"
ARTICLE = "https://example.com/reports/one"
BODY = "原帖把恢复步骤列出来了，异常情况的说明也需要一起看。"


def approved_post(urls=(FIRST,), *, text=None, cited=None):
    news = [{"id": "source-" + str(index), "url": url,
             "primary_source": 1, "trust": 0.9,
             "summary": "Complete original source evidence " + str(index)}
            for index, url in enumerate(urls)]
    claims = [{"source_id": item["id"], "statement": item["summary"],
               "quote": item["summary"]}
              for index, item in enumerate(news) if cited is None or index in cited]
    evidence = {"news": news, "claims": claims,
                "policy_hash": "unchanged-policy", "private_receipt": {"approved": True}}
    return {"id": "local-post", "text": text if text is not None else BODY + "\n" + "\n".join(urls),
            "evidence_json": json.dumps(evidence, ensure_ascii=False)}


def remote(text=BODY, identity="1234567890123456789"):
    return {"text": text, "metadata": {"__typename": "TwitterPostMetadata",
                                       "retweet": {"id": identity, "url": FIRST}}}


class StatusIdentityTests(unittest.TestCase):
    def test_supported_exact_hosts_paths_and_copied_link_parameters(self):
        for url in (FIRST, ALIAS, "https://www.x.com/source/status/1234567890123456789/",
                    "https://www.twitter.com/source/status/1234567890123456789#conversation",
                    "https://X.COM:443/source/status/1234567890123456789"):
            with self.subTest(url=url):
                self.assertEqual(x_status_id(url), "1234567890123456789")

    def test_profiles_untrusted_hosts_credentials_ports_and_bad_ids_are_not_quotes(self):
        for url in (None, 123, "https://x.com/source", "https://x.com/search?q=123",
                    "https://x.com.attacker.example/source/status/123", "https://attacker.example/x.com/source/status/123",
                    "https://x.com@attacker.example/source/status/123", "https://user@x.com/source/status/123",
                    "https://x.com:444/source/status/123", "https://x.com:bad/source/status/123",
                    "http://x.com/source/status/123", "//x.com/source/status/123",
                    "https://x.com/source/status/0", "https://x.com/source/status/0123",
                    "https://x.com/source/status/-123", "https://x.com/source/status/123x",
                    "https://x.com/source/status/" + "1" * 26,
                    "https://x.com/source/status/123/photo/1", "https://x.com/source/status/%31%32%33",
                    "https://x.com/source/status/123\n", "https://x.com./source/status/123"):
            with self.subTest(url=url):
                self.assertIsNone(x_status_id(url))


class PublicationProjectionTests(unittest.TestCase):
    def test_single_original_becomes_native_quote_without_changing_approved_evidence(self):
        post = approved_post()
        before = copy.deepcopy(post)
        self.assertEqual(publication_for(post), {"version": 1, "text": BODY,
                                                "quote_id": "1234567890123456789", "quote_url": FIRST})
        self.assertEqual(post, before)
        self.assertIn(FIRST, post["text"])

    def test_selection_uses_approved_url_order_and_preserves_other_sources(self):
        post = approved_post((FIRST, SECOND, ARTICLE), text=BODY + "\n" + ARTICLE + "\n" + SECOND + "\n" + FIRST)
        intent = publication_for(post)
        self.assertEqual(intent["quote_id"], "2234567890123456789")
        self.assertEqual(intent["quote_url"], SECOND)
        self.assertEqual(intent["text"], BODY + "\n" + ARTICLE + "\n" + FIRST)

    def test_only_cited_aliases_of_the_selected_identity_are_coalesced(self):
        post = approved_post((FIRST, ALIAS, SECOND))
        intent = publication_for(post)
        self.assertEqual(intent["text"], BODY + "\n" + SECOND)
        self.assertEqual(intent["quote_url"], FIRST)
        uncited_alias = approved_post((FIRST, ALIAS), cited={0})
        self.assertEqual(publication_for(uncited_alias)["text"], BODY + "\n" + ALIAS)

    def test_uncited_original_cannot_replace_a_cited_source(self):
        post = approved_post((FIRST, SECOND), cited={1})
        intent = publication_for(post)
        self.assertEqual(intent["quote_id"], "2234567890123456789")
        self.assertEqual(intent["text"], BODY + "\n" + FIRST)

    def test_only_complete_exact_url_lines_are_removed(self):
        text = BODY + "\n引用文字里还有 " + FIRST + "\n" + FIRST + "\n" + ARTICLE
        self.assertEqual(publication_for(approved_post((FIRST, ARTICLE), text=text))["text"],
                         BODY + "\n引用文字里还有 " + FIRST + "\n" + ARTICLE)
        for text in (BODY + " " + FIRST, BODY + "\n " + FIRST, BODY + "\n" + FIRST + " "):
            with self.subTest(text=text):
                self.assertEqual(publication_for(approved_post(text=text))["text"], text)
                self.assertIsNone(publication_for(approved_post(text=text))["quote_id"])

    def test_remaining_prose_and_line_endings_are_retained(self):
        text = BODY + "\r\n补充说明。\r\n" + FIRST + "\r\n" + ARTICLE
        intent = publication_for(approved_post((FIRST, ARTICLE), text=text))
        self.assertEqual(intent["text"], BODY + "\r\n补充说明。\r\n" + ARTICLE)

    def test_non_x_articles_and_empty_comments_keep_the_original_representation(self):
        for post in (approved_post((ARTICLE,)), approved_post(text=FIRST), {"text": BODY}):
            with self.subTest(post=post):
                self.assertEqual(publication_for(post), {"version": 1, "text": post["text"],
                                                        "quote_id": None, "quote_url": None})

    def test_invalid_or_ambiguous_evidence_cannot_authorize_url_removal(self):
        normal = json.loads(approved_post()["evidence_json"])
        invalid = ["not json", "[]", "null", json.dumps({"news": normal["news"], "claims": "bad"}),
                   json.dumps({"news": "bad", "claims": normal["claims"]}),
                   json.dumps({"news": normal["news"], "claims": [{}]}),
                   json.dumps({"news": normal["news"], "claims": [{"source_id": "missing"}]}),
                   json.dumps({"news": [normal["news"][0], normal["news"][0]], "claims": normal["claims"]})]
        for evidence in invalid:
            with self.subTest(evidence=evidence):
                post = {**approved_post(), "evidence_json": evidence}
                intent = publication_for(post)
                self.assertEqual(intent["text"], post["text"])
                self.assertIsNone(intent["quote_id"])

    def test_legacy_reconciliation_requires_the_original_unpinned_form(self):
        post = approved_post()
        expected = publication_for(post, legacy_if_unpinned=True)
        self.assertEqual(expected["text"], post["text"])
        self.assertIsNone(expected["quote_id"])
        self.assertFalse(matches_publication(remote(), expected))
        self.assertTrue(matches_publication({"text": post["text"]}, expected))


class PublicationMarkerTests(unittest.TestCase):
    def test_pin_preserves_all_source_evidence_and_approved_text(self):
        post = approved_post((FIRST, ARTICLE))
        before = copy.deepcopy(post)
        evidence = json.loads(post["evidence_json"])
        pinned = pin_publication(post)
        saved = json.loads(pinned["evidence_json"])
        self.assertEqual(post, before)
        self.assertIsNot(pinned, post)
        self.assertEqual(pinned["text"], post["text"])
        self.assertEqual(saved.pop("publication"), publication_for(post))
        self.assertEqual(saved, evidence)
        self.assertEqual(publication_for(pinned, legacy_if_unpinned=True), publication_for(post))
        self.assertEqual(pin_publication(pinned), pinned)

    def test_a_valid_persisted_choice_is_not_reselected(self):
        post = approved_post((FIRST, SECOND))
        evidence = json.loads(post["evidence_json"])
        marker = {"version": 1, "text": BODY + "\n" + FIRST,
                  "quote_id": "2234567890123456789", "quote_url": SECOND}
        evidence["publication"] = marker
        pinned = {**post, "evidence_json": json.dumps(evidence)}
        self.assertEqual(publication_for(pinned), marker)
        self.assertEqual(publication_for(pinned, legacy_if_unpinned=True), marker)
        received = publication_for(pinned)
        received["text"] = "caller mutation"
        self.assertEqual(publication_for(pinned), marker)

    def test_a_pinned_plain_post_stays_plain_when_its_source_could_now_be_quoted(self):
        post = approved_post()
        plain = publication_for(post, legacy_if_unpinned=True)
        evidence = json.loads(post["evidence_json"])
        evidence["publication"] = plain
        post["evidence_json"] = json.dumps(evidence)
        self.assertEqual(publication_for(post), plain)
        self.assertEqual(json.loads(pin_publication(post)["evidence_json"])["publication"], plain)

    def test_malformed_or_changed_markers_fail_instead_of_falling_back(self):
        pinned = pin_publication(approved_post((FIRST, ARTICLE)))
        base = json.loads(pinned["evidence_json"])
        original = base["publication"]
        invalid = [None, [], {}, {**original, "version": True}, {**original, "version": 2},
                   {**original, "extra": "unsupported"}, {**original, "text": "Changed comment"},
                   {**original, "quote_id": "2234567890123456789"},
                   {**original, "quote_id": 1234567890123456789},
                   {**original, "quote_url": SECOND}, {**original, "quote_url": ARTICLE},
                   {**original, "quote_id": None, "quote_url": None}]
        for marker in invalid:
            for legacy in (False, True):
                with self.subTest(marker=marker, legacy=legacy):
                    post = {**pinned, "evidence_json": json.dumps({**base, "publication": marker})}
                    with self.assertRaises(ValueError):
                        publication_for(post, legacy_if_unpinned=legacy)
                    with self.assertRaises(ValueError):
                        pin_publication(post)

    def test_changed_approved_body_or_removed_claim_cannot_reuse_a_quote_marker(self):
        pinned = pin_publication(approved_post())
        with self.assertRaises(ValueError):
            publication_for({**pinned, "text": "Changed body\n" + FIRST})
        evidence = json.loads(pinned["evidence_json"])
        evidence["claims"] = []
        with self.assertRaises(ValueError):
            publication_for({**pinned, "evidence_json": json.dumps(evidence)})

    def test_pinning_missing_evidence_is_safe_but_invalid_evidence_is_not_overwritten(self):
        post = {"text": BODY}
        self.assertEqual(publication_for(pin_publication(post)),
                         {"version": 1, "text": BODY, "quote_id": None, "quote_url": None})
        for value in ("not json", "[]", None):
            invalid = {"text": BODY, "evidence_json": value}
            before = copy.deepcopy(invalid)
            with self.assertRaises(ValueError):
                pin_publication(invalid)
            self.assertEqual(invalid, before)


class PublicationMatchingTests(unittest.TestCase):
    def test_matching_uses_comment_and_source_identity_from_output_union(self):
        expected = {"text": BODY, "quote_id": "1234567890123456789"}
        self.assertEqual(remote_quote_id(remote()), "1234567890123456789")
        self.assertTrue(matches_publication(remote(), expected))
        self.assertFalse(matches_publication(remote(text="Changed comment"), expected))
        self.assertFalse(matches_publication(remote(identity="2234567890123456789"), expected))
        self.assertFalse(matches_publication({"text": BODY}, expected))

    def test_plain_posts_require_no_quote_but_allow_absent_optional_metadata(self):
        expected = {"text": BODY, "quote_id": None}
        for post in ({"text": BODY}, {"text": BODY, "metadata": None},
                     {"text": BODY, "metadata": {"__typename": "TwitterPostMetadata", "retweet": None}}):
            with self.subTest(post=post):
                self.assertTrue(matches_publication(post, expected))
                self.assertIsNone(remote_quote_id(post))
        self.assertFalse(matches_publication(remote(), expected))

    def test_malformed_quote_metadata_cannot_masquerade_as_plain_or_matching_post(self):
        metadata_values = [[], "invalid", {"retweet": {}}, {"retweet": []}, {"retweet": "123"},
                           {"retweet": {"id": None}}, {"retweet": {"id": 123}},
                           {"retweet": {"id": "0"}}, {"retweet": {"id": "not-a-status"}},
                           {"twitter": {"retweet": {"id": "1234567890123456789"}}},
                           {"__typename": "FacebookPostMetadata", "retweet": {"id": "1234567890123456789"}}]
        for metadata in metadata_values:
            post = {"text": BODY, "metadata": metadata}
            with self.subTest(metadata=metadata):
                self.assertIsNone(remote_quote_id(post))
                for identity in (None, "1234567890123456789"):
                    self.assertFalse(matches_publication(post, {"text": BODY, "quote_id": identity}))

    def test_malformed_expected_identity_does_not_match_ordinary_posts(self):
        for expected in (None, {}, {"text": BODY}, {"text": BODY, "quote_id": 123},
                         {"text": BODY, "quote_id": ""}, {"text": BODY, "quote_id": False}):
            with self.subTest(expected=expected):
                self.assertFalse(matches_publication({"text": BODY}, expected))


if __name__ == "__main__":
    unittest.main()
