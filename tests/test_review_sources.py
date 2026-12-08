"""Regression checks for complete excerpts and matched primary-source captures."""

import io
import unittest
import xml.etree.ElementTree as ET
from datetime import datetime, timezone
from unittest.mock import Mock, patch

from morning_magazine import collectors, live_sources
from morning_magazine.content import IssueError


class ReviewSourcesTests(unittest.TestCase):
    def feed_nodes(self, data):
        opener = Mock()
        opener.open.return_value = io.BytesIO(data)
        with (
            patch.object(collectors, "public_url"),
            patch.object(
                collectors.urllib.request, "build_opener", return_value=opener
            ),
        ):
            return collectors.feed_nodes({"url": "https://example.test/feed.xml"})

    def article(self, html):
        parser = live_sources.Article()
        parser.feed(html)
        parser.close()
        return parser

    def test_rss_excerpt_flushes_literal_ampersand_and_marks_public_audience(self):
        node = ET.Element("item")
        for key, value in {
            "title": "Network update",
            "link": "https://example.test/news",
            "description": "News from AT&T",
            "pubDate": "2026-12-06T10:00:00+00:00",
        }.items():
            ET.SubElement(node, key).text = value
        item = collectors.feed_item(node, {"url": "https://example.test/feed.xml"})
        self.assertEqual(item["source"]["text"], "News from AT&T")
        self.assertEqual(item["body"], "News from AT&T")
        self.assertEqual(item["audience"], "public")

    def test_benign_utf16_feed_is_rejected_before_xml_parsing(self):
        document = '<?xml version="1.0" encoding="UTF-16"?><rss><channel/></rss>'
        for encoding in ("utf-16", "utf-16-le", "utf-16-be"):
            with (
                self.subTest(encoding=encoding),
                patch.object(collectors.ET, "fromstring") as parse,
            ):
                with self.assertRaisesRegex(IssueError, "unsupported encoding"):
                    self.feed_nodes(document.encode(encoding))
                parse.assert_not_called()

    def test_normal_utf8_feed_preserves_non_ascii_text(self):
        nodes = self.feed_nodes(
            "<rss><channel><item><title>Открытый релиз</title>"
            "</item></channel></rss>".encode()
        )
        self.assertEqual(len(nodes), 1)
        self.assertEqual(nodes[0].findtext("title"), "Открытый релиз")

    def test_main_headline_stays_with_its_body_and_publication_time(self):
        parser = self.article(
            '<time datetime="2020-01-01T00:00:00Z">Outside</time>'
            "<main><nav>"
            '<time datetime="2020-02-01T00:00:00Z">Navigation</time>'
            "</nav><h1>Main result</h1><p>Primary evidence.</p>"
            '<time datetime="2026-12-06T10:00:00Z">Published</time>'
            "<article><h1>Related story</h1><p>Unrelated evidence.</p>"
            '<time datetime="2020-03-01T00:00:00Z">Related date</time>'
            '<script type="application/ld+json">'
            '{"datePublished":"2020-04-01T00:00:00Z"}</script>'
            "<article><p>Nested recommendation.</p></article></article>"
            "<p>Primary conclusion.</p></main>"
        )
        text = " ".join(parser.text)
        self.assertEqual("".join(parser.title), "Main result")
        self.assertIn("Primary evidence.", text)
        self.assertIn("Primary conclusion.", text)
        self.assertNotIn("Related story", text)
        self.assertNotIn("Unrelated evidence.", text)
        self.assertNotIn("Nested recommendation.", text)
        self.assertEqual(parser.dates, ["2026-12-06T10:00:00Z"])
        self.assertEqual(parser.structured_dates, [])

    def test_primary_article_before_main_headline_replaces_only_boilerplate(self):
        parser = self.article(
            "<main><p>Page introduction.</p>"
            '<time datetime="2020-01-01T00:00:00Z">Old page date</time>'
            "<article><h1>Primary article</h1>"
            '<time datetime="2026-12-06T11:00:00Z">Publication</time>'
            "<p>Actual primary evidence.</p></article>"
            "<p>Unrelated page ending.</p></main>"
        )
        text = " ".join(parser.text)
        self.assertEqual("".join(parser.title), "Primary article")
        self.assertIn("Actual primary evidence.", text)
        self.assertNotIn("Page introduction.", text)
        self.assertNotIn("Old page date", text)
        self.assertNotIn("Unrelated page ending.", text)
        self.assertEqual(parser.dates, ["2026-12-06T11:00:00Z"])

    def test_related_article_inside_primary_article_is_omitted(self):
        parser = self.article(
            "<article><h1>Primary title</h1><p>Primary opening.</p>"
            "<article><h1>Related title</h1><p>Related copy.</p></article>"
            "<p>Primary ending.</p></article>"
        )
        text = " ".join(parser.text)
        self.assertEqual("".join(parser.title), "Primary title")
        self.assertIn("Primary opening.", text)
        self.assertIn("Primary ending.", text)
        self.assertNotIn("Related title", text)
        self.assertNotIn("Related copy.", text)

    def test_main_heading_before_primary_article_keeps_its_matching_body(self):
        parser = self.article(
            "<main><h1>Primary title</h1>"
            '<time datetime="2026-12-06T10:00:00Z">Published</time>'
            "<article><p>Primary evidence.</p></article>"
            "<article><h1>Related title</h1><p>Related copy.</p></article></main>"
        )
        self.assertEqual("".join(parser.title), "Primary title")
        self.assertIn("Primary evidence.", " ".join(parser.text))
        self.assertNotIn("Related copy.", " ".join(parser.text))
        self.assertEqual(parser.dates, ["2026-12-06T10:00:00Z"])

    def test_explicit_article_heading_overrides_outer_page_heading(self):
        parser = self.article(
            "<main><h1>Latest news</h1>"
            '<time datetime="2020-01-01T00:00:00Z">Page date</time>'
            "<article>"
            '<time datetime="2026-12-06T10:00:00Z">Article date</time>'
            "<h1>Actual announcement</h1><p>Primary evidence.</p></article></main>"
        )
        self.assertEqual("".join(parser.title), "Actual announcement")
        self.assertNotIn("Latest news", " ".join(parser.text))
        self.assertEqual(parser.dates, ["2026-12-06T10:00:00Z"])

    def test_candidate_flushes_final_literal_ampersand(self):
        body = "Completed source evidence. " * 10 + "AT&T"
        html = (
            '<meta property="article:published_time" '
            'content="2026-12-06T10:00:00+00:00">'
            "<main><h1>Primary title</h1><p>" + body
        ).encode()
        url = "https://example.test/primary"
        with patch.object(live_sources, "fetch", return_value=(html, url, "text/html")):
            item, _ = live_sources.candidate(
                url,
                ("example.test",),
                {},
                datetime(2026, 12, 6, 12, tzinfo=timezone.utc),
            )
        self.assertTrue(item["source"]["text"].endswith("AT&T"))
        self.assertEqual(item["title"], "Primary title")


if __name__ == "__main__":
    unittest.main()
