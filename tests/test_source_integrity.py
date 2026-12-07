import copy
import json
import tempfile
import unittest
import xml.etree.ElementTree as ET
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from zoneinfo import ZoneInfo

from morning_magazine import cli, collectors
from morning_magazine.content import IssueError, select_items

NOW = datetime(2026, 12, 6, 11, tzinfo=ZoneInfo("Europe/Belgrade"))
PROFILE = {"id": "ultra", "sections": {"ai": {"max_items": 8}}}


def story(**changes):
    result = {
        "id": "valid",
        "category": "ai",
        "audience": "public",
        "title": "Проверенная заметка",
        "body": "Текст из проверенного источника.",
        "source": {
            "url": "https://example.org/article",
            "author": "Автор",
            "text": "Текст из проверенного источника.",
            "published_at": "2026-12-06T08:00:00+01:00",
        },
    }
    result.update(changes)
    return result


class SourceIntegrityTests(unittest.TestCase):
    def test_json_demo_cannot_become_production_through_collector(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            (root / "demo.json").write_text(
                json.dumps({"items": [story()], "demo": True})
            )
            profile = {**PROFILE, "sources": [{"type": "json", "path": "demo.json"}]}
            collected = collectors.collect(profile, root)
            self.assertIs(collected["demo"], True)
            args = SimpleNamespace(
                input=None, profile=str(root / "profile.json"), live=False, demo=False
            )
            with self.assertRaisesRegex(IssueError, "Demo input"):
                cli.build_payload(args, profile, NOW, root)

    def test_embedded_collection_failure_preserves_publication_gate(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            failure = {
                "source": "Required feed",
                "url": "https://example.org/feed",
                "error": "incomplete",
            }
            (root / "inbox.json").write_text(
                json.dumps({"items": [story()], "collection_failures": [failure]})
            )
            profile = {**PROFILE, "sources": [{"type": "json", "path": "inbox.json"}]}
            self.assertEqual(
                collectors.collect(profile, root)["collection_failures"], [failure]
            )
            args = SimpleNamespace(
                input=None, profile=str(root / "profile.json"), live=False, demo=False
            )
            with self.assertRaisesRegex(IssueError, "source collection failed"):
                cli.build_payload(args, profile, NOW, root)

    def test_invalid_items_are_isolated_and_keep_review_metadata(self):
        cases = [
            {"importance": "urgent"},
            {"event_id": ["unhashable"]},
            {"temperature_delta_c": "6"},
            {"importance": float("nan")},
            {"image": "not-an-object"},
            {"source": {"url": ["bad"]}},
        ]
        for changes in cases:
            with self.subTest(changes=changes):
                invalid = story(id="invalid", **copy.deepcopy(changes))
                selected, rejected = select_items([invalid, story()], PROFILE, NOW)
                self.assertEqual([item["id"] for item in selected], ["valid"])
                self.assertEqual(rejected[0]["id"], "invalid")
                self.assertEqual(rejected[0]["title"], "Проверенная заметка")
                self.assertIn("url", rejected[0])
                self.assertTrue(rejected[0]["reason"].startswith("invalid item:"))

    def test_bad_timestamp_in_demo_is_isolated_before_sorting(self):
        invalid = story(id="invalid")
        invalid["source"]["published_at"] = "not-a-date"
        selected, rejected = select_items([invalid, story()], PROFILE, NOW, demo=True)
        self.assertEqual([item["id"] for item in selected], ["valid"])
        self.assertEqual(rejected[0]["id"], "invalid")

    def test_feed_normalizes_title_and_relative_link(self):
        node = ET.fromstring(
            "<item><title>  Заметка  </title><link>../article</link><description><![CDATA[<p>Полезный текст.</p>]]></description><pubDate>Sun, 06 Dec 2026 09:00:00 GMT</pubDate></item>"
        )
        item = collectors.feed_item(node, {"url": "https://example.org/news/rss.xml"})
        self.assertEqual(item["title"], "Заметка")
        self.assertEqual(item["source"]["url"], "https://example.org/article")
        self.assertEqual(item["body"], "Полезный текст.")
        node.find("title").text = "Д" * 301
        self.assertEqual(
            len(
                collectors.feed_item(node, {"url": "https://example.org/feed"})["title"]
            ),
            300,
        )

    def test_feed_skips_empty_visible_body(self):
        node = ET.fromstring(
            "<item><title>Заметка</title><link>/article</link><description><![CDATA[<p> &nbsp; </p>]]></description><pubDate>Sun, 06 Dec 2026 09:00:00 GMT</pubDate></item>"
        )
        self.assertIsNone(
            collectors.feed_item(node, {"url": "https://example.org/feed"})
        )

    def test_collection_failure_keeps_url_and_actionable_reason(self):
        spec = {"type": "rss", "name": "Feed", "url": "https://example.org/rss.xml"}
        with patch(
            "morning_magazine.collectors.rss",
            side_effect=IssueError("Feed exceeds limits"),
        ):
            failure = collectors.collect({"sources": [spec]}, ".")[
                "collection_failures"
            ][0]
        self.assertEqual(failure["url"], spec["url"])
        self.assertEqual(failure["error"], "Feed exceeds limits")
        self.assertFalse(failure["optional"])


if __name__ == "__main__":
    unittest.main()
