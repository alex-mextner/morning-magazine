"""Regressions for historical message metadata and matching article headings."""

import json
import unittest
from datetime import datetime, timezone
from unittest.mock import patch

from morning_magazine import content, live_sources, state


NOW = datetime(2026, 12, 8, 12, tzinfo=timezone.utc)
PUBLISHED = "2026-12-08T10:00:00Z"
PROFILE = {"id": "reader", "sections": {"ai": {"max_items": 2}}}


def telegram_story(messages):
    return {
        "id": "story",
        "event_id": "tg:peer:7",
        "category": "ai",
        "audience": "public",
        "title": "Completed source update",
        "body": "The source reported a completed update.",
        "source": {
            "url": "https://example.org/announcement",
            "author": "Source",
            "text": "The source reported a completed update.",
            "published_at": PUBLISHED,
            "evidence_kind": "telegram_report",
            "messages": messages,
        },
    }


class HistoricalMessageMetadataTests(unittest.TestCase):
    def test_non_list_legacy_metadata_preserves_submitted_history(self):
        for messages in (None, False, 7, "legacy", {"id": "tg:peer:8"}):
            for explicit_event in (False, True):
                with self.subTest(messages=messages, explicit_event=explicit_event):
                    story = telegram_story(messages)
                    if not explicit_event:
                        del story["event_id"]
                    primary = story.get("event_id") or story["source"]["url"]
                    connection = state.connect(":memory:")
                    try:
                        connection.execute(
                            "INSERT INTO editions(profile, day, status, receipt) "
                            "VALUES (?, ?, ?, ?)",
                            (
                                "reader",
                                "2026-12-07",
                                "submitted",
                                json.dumps({"items": [story]}),
                            ),
                        )
                        seen = state.seen_events(connection, "reader", "2026-12-08")
                        self.assertEqual(seen, {primary})
                        selected, rejected = content.select_items(
                            [story], PROFILE, NOW, seen
                        )
                        self.assertEqual(selected, [])
                        self.assertEqual(rejected[0]["reason"], "duplicate")
                    finally:
                        connection.close()

    def test_optional_legacy_metadata_does_not_reject_fresh_story(self):
        for messages in (None, False, 7, "legacy", {"id": "tg:peer:8"}):
            with self.subTest(messages=messages):
                selected, rejected = content.select_items(
                    [telegram_story(messages)], PROFILE, NOW
                )
                self.assertEqual([story["id"] for story in selected], ["story"])
                self.assertEqual(rejected, [])

    def test_valid_contributing_ids_survive_mixed_historical_message_list(self):
        story = telegram_story(
            [None, "legacy", {"id": 12}, {"id": "tg:peer:7"}, {"id": "tg:peer:8"}]
        )
        story["source_event_ids"] = ["tg:peer:9"]
        self.assertEqual(
            content.event_keys(story), {"tg:peer:7", "tg:peer:8", "tg:peer:9"}
        )

    def test_legacy_contributing_ids_keep_only_nonblank_strings_from_lists(self):
        cases = (
            (None, set()),
            (False, set()),
            (7, set()),
            ("tg:peer:8", set()),
            ({"tg:peer:8": True}, set()),
            ([], set()),
            (["tg:peer:8", None, 7, {}, [], "", "  "], {"tg:peer:8"}),
        )
        for identities, expected in cases:
            with self.subTest(identities=identities):
                story = telegram_story([])
                story["source"]["published_at"] = "2026-12-07T10:00:00Z"
                story["source_event_ids"] = identities
                connection = state.connect(":memory:")
                try:
                    connection.execute(
                        "INSERT INTO editions(profile, day, status, receipt) "
                        "VALUES (?, ?, ?, ?)",
                        (
                            "reader",
                            "2026-12-07",
                            "submitted",
                            json.dumps({"items": [story]}),
                        ),
                    )
                    seen = state.seen_events(connection, "reader", "2026-12-08")
                    self.assertEqual(seen, {"tg:peer:7"} | expected)
                finally:
                    connection.close()
                # Current input remains strict even though old optional metadata
                # cannot be allowed to break every later history replay.
                selected, rejected = content.select_items([story], PROFILE, NOW)
                self.assertEqual(selected, [])
                self.assertTrue(rejected[0]["reason"].startswith("invalid item:"))

    def test_blank_message_ids_do_not_deduplicate_unrelated_stories(self):
        for blank in ("", "  ", "\t\n"):
            with self.subTest(blank=blank):
                old = telegram_story([{"id": blank}, {"id": "tg:old:8"}])
                old["source"]["published_at"] = "2026-12-07T10:00:00Z"
                connection = state.connect(":memory:")
                try:
                    connection.execute(
                        "INSERT INTO editions(profile, day, status, receipt) "
                        "VALUES (?, ?, ?, ?)",
                        (
                            "reader",
                            "2026-12-07",
                            "submitted",
                            json.dumps({"items": [old]}),
                        ),
                    )
                    seen = state.seen_events(connection, "reader", "2026-12-08")
                finally:
                    connection.close()
                self.assertEqual(seen, {"tg:peer:7", "tg:old:8"})
                current = telegram_story([{"id": blank}, {"id": "tg:new:9"}])
                current["id"] = "unrelated"
                current["event_id"] = "tg:new:999"
                current["source"]["url"] = "https://example.org/unrelated"
                selected, rejected = content.select_items([current], PROFILE, NOW, seen)
                self.assertEqual([story["id"] for story in selected], ["unrelated"])
                self.assertEqual(rejected, [])
                current["source"]["messages"].append({"id": "tg:old:8"})
                selected, rejected = content.select_items([current], PROFILE, NOW, seen)
                self.assertEqual(selected, [])
                self.assertEqual(rejected[0]["reason"], "duplicate")


class ArticleHeadingEvidenceTests(unittest.TestCase):
    BODY = "Completed source evidence with documented details. " * 8
    URL = "https://openai.com/index/announcement"

    def candidate(self, contents):
        html = contents.encode()
        with patch.object(
            live_sources, "fetch", return_value=(html, self.URL, "text/html")
        ):
            story, _ = live_sources.candidate(self.URL, ("openai.com",), {}, NOW)
        return story

    def test_repeated_matching_heading_keeps_only_outer_publication_evidence(self):
        for outer, inner in (
            ("Announcement", "Announcement"),
            ("Announcement <span>for readers</span>", "Announcement for readers"),
            ("  ANNOUNCEMENT \n for readers", "Announcement for readers"),
        ):
            with self.subTest(outer=outer, inner=inner):
                story = self.candidate(
                    "<main><header><h1>" + outer + "</h1>"
                    '<time datetime="' + PUBLISHED + '">Published</time></header>'
                    "<article><h1>"
                    + inner
                    + "</h1><p>"
                    + self.BODY
                    + "</p></article></main>"
                )
                self.assertEqual(story["title"], inner)
                self.assertEqual(
                    story["source"]["published_at"], "2026-12-08T10:00:00+00:00"
                )

    def test_late_heading_cannot_replace_inherited_article_headline(self):
        story = self.candidate(
            "<main><h1>Announcement</h1>"
            '<time datetime="' + PUBLISHED + '">Published</time>'
            "<article><p>" + self.BODY + "</p><h1>Subscribe</h1></article></main>"
        )
        self.assertEqual(story["title"], "Announcement")
        self.assertEqual(story["source"]["published_at"], "2026-12-08T10:00:00+00:00")

    def test_unrelated_outer_date_is_removed_before_or_after_inner_date(self):
        article_date = '<time datetime="' + PUBLISHED + '">Published</time>'
        heading = "<h1>Actual announcement</h1>"
        for inner in (article_date + heading, heading + article_date):
            with self.subTest(inner=inner):
                story = self.candidate(
                    "<main><h1>Latest news</h1>"
                    '<time datetime="2020-01-01T00:00:00Z">Page date</time>'
                    "<article>" + inner + "<p>" + self.BODY + "</p></article></main>"
                )
                self.assertEqual(story["title"], "Actual announcement")
                self.assertEqual(
                    story["source"]["published_at"], "2026-12-08T10:00:00+00:00"
                )

    def test_unrelated_heading_cannot_borrow_outer_publication_date(self):
        with self.assertRaisesRegex(content.IssueError, "No actual publication date"):
            self.candidate(
                "<main><h1>Latest news</h1>"
                '<time datetime="' + PUBLISHED + '">Page date</time>'
                "<article><h1>Actual announcement</h1><p>"
                + self.BODY
                + "</p></article></main>"
            )

    def test_absent_or_empty_inner_heading_keeps_outer_article_evidence(self):
        for heading in ("", "<h1> </h1>"):
            with self.subTest(heading=heading):
                story = self.candidate(
                    "<main><h1>Announcement</h1>"
                    '<time datetime="' + PUBLISHED + '">Published</time>'
                    "<article>" + heading + "<p>" + self.BODY + "</p></article></main>"
                )
                self.assertEqual(story["title"], "Announcement")
                self.assertEqual(
                    story["source"]["published_at"], "2026-12-08T10:00:00+00:00"
                )


if __name__ == "__main__":
    unittest.main()
