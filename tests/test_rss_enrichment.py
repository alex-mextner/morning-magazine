import tempfile
import unittest
import xml.etree.ElementTree as ET
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

from morning_magazine import rss_enrichment as rss

NOW = datetime(2026, 12, 6, 15, tzinfo=timezone.utc)


def node(index=1, date="Sat, 05 Dec 2026 12:00:00 +0000", url=None):
    return ET.fromstring(
        f"<item><title>Feed headline</title><link>{url or f'https://example.org/p/{index}'}</link>"
        f"<pubDate>{date}</pubDate></item>"
    )


def article(date=None, title=True):
    meta = f'<meta property="article:published_time" content="{date}">' if date else ""
    h1 = "<h1>Actual article headline</h1>" if title else ""
    return (
        meta
        + '<meta property="og:image" content="/image.png"><article>'
        + h1
        + "<p>Source-backed engineering results and their limitations. " * 20
        + "</p></article>"
    ).encode()


class RssEnrichmentTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.spec = {
            "url": "https://example.org/feed.xml",
            "article_domains": ["example.org"],
        }
        self.profile = {"max_age_hours": 168, "download_source_images": True}

    def run_source(self, nodes, response=None, spec=None):
        response = response or (article(), "https://example.org/p/1", "text/html")
        with (
            patch.object(rss.collectors, "feed_nodes", return_value=nodes),
            patch.object(rss.live_sources, "fetch", return_value=response) as fetch,
            patch.object(rss.live_sources, "optional_image") as image,
        ):
            result = rss.collect(spec or self.spec, self.profile, NOW, self.temp.name)
        return result, fetch, image

    def test_failed_fetch_is_reported_as_an_attempt(self):
        with (
            patch.object(rss.collectors, "feed_nodes", return_value=[node()]),
            patch.object(rss.live_sources, "fetch", side_effect=OSError("unavailable")),
        ):
            result = rss.collect(self.spec, self.profile, NOW, self.temp.name)
        self.assertEqual(result["rss_intake"]["articles_attempted"], 1)
        self.assertEqual(result["rss_intake"]["items"], 0)
        self.assertNotIn("articles_fetched", result["rss_intake"])

    def test_title_link_date_only_feed_gets_real_article_and_original_date(self):
        result, fetch, image = self.run_source([node()])
        self.assertEqual(len(result["items"]), 1)
        item = result["items"][0]
        self.assertEqual(item["title"], "Actual article headline")
        self.assertGreaterEqual(len(item["source"]["text"]), 200)
        self.assertEqual(item["source"]["published_at"], "2026-12-05T12:00:00+00:00")
        evidence = item["source"]["date_evidence"]
        self.assertEqual(evidence["kind"], "feed_original_publication")
        self.assertEqual(evidence["field"], "pubDate")
        self.assertEqual(evidence["feed_url"], self.spec["url"])
        fetch.assert_called_once()
        self.assertEqual(image.call_args.args[1], "/image.png")

    def test_actual_old_html_date_cannot_be_replaced_by_fresh_feed_date(self):
        result, _, _ = self.run_source(
            [node()],
            (article("2025-12-05T12:00:00Z"), "https://example.org/p/1", "text/html"),
        )
        self.assertEqual(result["items"], [])
        self.assertIn(
            "outside the edition window", result["collection_failures"][0]["error"]
        )

    def test_html_publication_date_has_priority(self):
        result, _, _ = self.run_source(
            [node()],
            (article("2026-12-04T10:00:00Z"), "https://example.org/p/1", "text/html"),
        )
        source = result["items"][0]["source"]
        self.assertEqual(source["published_at"], "2026-12-04T10:00:00+00:00")
        self.assertEqual(source["date_evidence"]["kind"], "html_publication")

    def test_unclosed_final_article_text_is_flushed_before_extraction(self):
        body = (
            "<article><h1>Actual article headline</h1><p>"
            + "Completed result and limitations. " * 12
            + "AT&T"
        ).encode()
        result, _, _ = self.run_source(
            [node()], (body, "https://example.org/p/1", "text/html")
        )
        self.assertEqual(len(result["items"]), 1)
        self.assertTrue(result["items"][0]["source"]["text"].endswith("AT&T"))

    def test_generic_html_time_cannot_replace_original_feed_publication(self):
        body = article().replace(
            b"</article>",
            b'<time datetime="2025-12-02T00:00:00Z">Related date</time></article>',
        )
        result, _, _ = self.run_source(
            [node()], (body, "https://example.org/p/1", "text/html")
        )
        source = result["items"][0]["source"]
        self.assertEqual(source["published_at"], "2026-12-05T12:00:00+00:00")
        self.assertEqual(source["date_evidence"]["kind"], "feed_original_publication")
        self.assertEqual(source["date_evidence"]["field"], "pubDate")

    def test_atom_published_works_but_updated_only_does_not(self):
        root = '<entry xmlns="http://www.w3.org/2005/Atom"><title>A</title><link href="/p/1"/>{}</entry>'
        published = ET.fromstring(
            root.format("<published>2026-12-05T12:00:00Z</published>")
        )
        updated = ET.fromstring(root.format("<updated>2026-12-05T12:00:00Z</updated>"))
        result, fetch, _ = self.run_source([published, updated])
        self.assertEqual(len(result["items"]), 1)
        self.assertEqual(
            result["items"][0]["source"]["date_evidence"]["field"], "atom:published"
        )
        fetch.assert_called_once()
        self.assertTrue(result["collection_failures"][0]["optional"])

    def test_domain_allowlist_before_fetch_and_after_redirect(self):
        result, fetch, _ = self.run_source([node(url="https://unapproved.example/p/1")])
        self.assertEqual(result["items"], [])
        fetch.assert_not_called()
        result, fetch, _ = self.run_source(
            [node()], (article(), "https://unapproved.example/p/1", "text/html")
        )
        self.assertEqual(result["items"], [])
        fetch.assert_called_once()

    def test_stale_entries_do_not_fetch_and_total_article_attempts_are_bounded(self):
        nodes = [node(99, "Thu, 01 Jan 2026 12:00:00 +0000")] + [
            node(i) for i in range(10)
        ]
        result, fetch, _ = self.run_source(
            nodes, spec={**self.spec, "article_limit": 8}
        )
        self.assertEqual(fetch.call_count, 8)
        self.assertEqual(result["rss_intake"]["articles_attempted"], 8)
        self.assertEqual(result["rss_intake"]["entries_scanned"], 9)

    def test_incomplete_article_and_bad_configuration_do_not_create_items(self):
        for body in (b"<article><h1>T</h1>Too short.</article>", article(title=False)):
            result, _, _ = self.run_source(
                [node()], (body, "https://example.org/p/1", "text/html")
            )
            self.assertEqual(result["items"], [])
        for change in (
            {"article_domains": []},
            {"article_limit": 9},
            {"article_limit": True},
        ):
            result, fetch, _ = self.run_source([node()], spec={**self.spec, **change})
            self.assertEqual(result["items"], [])
            fetch.assert_not_called()

    def test_feed_network_failure_respects_optional_configuration(self):
        for optional in (False, True):
            with patch.object(
                rss.collectors, "feed_nodes", side_effect=OSError("offline")
            ):
                result = rss.collect(
                    {**self.spec, "optional": optional},
                    self.profile,
                    NOW,
                    self.temp.name,
                )
            self.assertEqual(result["items"], [])
            self.assertEqual(result["collection_failures"][0]["optional"], optional)
            self.assertEqual(result["collection_failures"][0]["url"], self.spec["url"])


if __name__ == "__main__":
    unittest.main()
