"""RSS data may mention declarations; actual XML declarations remain prohibited."""

import unittest
import xml.etree.ElementTree as ET
from unittest.mock import patch

from xautoposter.collectors import XMLPolicyError, parse_rss, safe_xml_root


class RSSXMLTests(unittest.TestCase):
    def test_cdata_html_doctype_is_text_not_a_declaration(self):
        body = b'<rss><channel><item><title>Fictional update</title><description><![CDATA[<!DOCTYPE html><html><p>A fictional document format update.</p></html>]]></description></item></channel></rss>'
        rows = parse_rss(body)
        self.assertEqual(len(rows), 1)
        self.assertIn("<!DOCTYPE html>", rows[0]["summary"])

    def test_entity_text_in_cdata_is_not_evaluated(self):
        body = b'<rss><channel><item><description><![CDATA[<!ENTITY x SYSTEM "file:///private/fixture"> &x;]]></description></item></channel></rss>'
        with patch("builtins.open", side_effect=AssertionError("file read")), patch("socket.getaddrinfo", side_effect=AssertionError("network")):
            rows = parse_rss(body)
        self.assertIn("&x;", rows[0]["summary"])

    def test_marker_in_xml_comment_does_not_reject_siblings(self):
        body = b'<rss><!-- <!DOCTYPE rss> <!ENTITY x "fixture"> --><channel><item><title>Fixture</title></item></channel></rss>'
        self.assertEqual(parse_rss(body)[0]["title"], "Fixture")

    def test_real_doctype_always_rejected_even_without_entities(self):
        with self.assertRaises(XMLPolicyError) as caught:
            parse_rss(b'<!DOCTYPE rss><rss><channel/></rss>')
        self.assertEqual(caught.exception.code, "xml_declarations_blocked")

    def test_external_dtd_is_rejected_before_tree_construction_and_no_io(self):
        body = b'<!DOCTYPE rss SYSTEM "https://private.example.invalid/fixture.dtd"><rss/>'
        with patch("xml.etree.ElementTree.fromstring", side_effect=AssertionError("unsafe tree parse")), patch("socket.getaddrinfo", side_effect=AssertionError("network")), patch("builtins.open", side_effect=AssertionError("file read")):
            with self.assertRaises(XMLPolicyError):
                safe_xml_root(body)

    def test_internal_and_parameter_entities_cannot_expand(self):
        for body in (b'<!DOCTYPE rss [<!ENTITY a "fixture">]><rss>&a;</rss>', b'<!DOCTYPE rss [<!ENTITY % a SYSTEM "file:///private/fixture"> %a;]><rss/>'):
            with self.subTest(body=body), self.assertRaises(XMLPolicyError):
                safe_xml_root(body)

    def test_entity_expansion_payload_rejected_at_doctype(self):
        body = b'<!DOCTYPE rss [<!ENTITY a "0123456789"><!ENTITY b "&a;&a;&a;&a;&a;&a;&a;&a;">]><rss>&b;</rss>'
        with self.assertRaises(XMLPolicyError):
            safe_xml_root(body)

    def test_escaped_ampersands_and_predefined_entities_work(self):
        rows = parse_rss(b'<rss><channel><item><title>A &amp; B</title><description>&lt;div&gt;fixture&lt;/div&gt;</description></item></channel></rss>')
        self.assertEqual(rows[0]["title"], "A & B")

    def test_html_and_sitemap_are_not_empty_successful_feeds(self):
        for body, expected in ((b'<html><body/></html>', "html_instead_of_rss"), (b'<urlset><url/></urlset>', "unexpected_xml_document")):
            with self.subTest(expected=expected), self.assertRaises(XMLPolicyError) as caught:
                parse_rss(body)
            self.assertEqual(caught.exception.code, expected)

    def test_malformed_xml_is_fixed_parse_error_not_raw_feed_data(self):
        with self.assertRaises(ET.ParseError) as caught:
            parse_rss(b'<rss><fixture-private-marker-1234>')
        self.assertNotIn("fixture-private-marker", str(caught.exception))

    def test_depth_and_size_have_bounds(self):
        for body, expected in ((b'<rss>' * 129 + b'</rss>' * 129, "xml_structure_limit"), (b' ' * 2_000_001, "xml_size_limit")):
            with self.subTest(expected=expected), self.assertRaises(XMLPolicyError) as caught:
                safe_xml_root(body)
            self.assertEqual(caught.exception.code, expected)

    def test_element_count_has_a_bound(self):
        with self.assertRaises(XMLPolicyError) as caught:
            safe_xml_root(b'<rss>' + b'<item/>' * 25000 + b'</rss>')
        self.assertEqual(caught.exception.code, "xml_structure_limit")

    def test_sample_limits_are_validated(self):
        for limit in (0, 101, True, "25"):
            with self.subTest(limit=limit), self.assertRaises(ValueError):
                parse_rss(b'<rss/>', limit)


if __name__ == "__main__":
    unittest.main()
