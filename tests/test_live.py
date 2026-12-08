import json
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from unittest.mock import patch
from zoneinfo import ZoneInfo

from morning_magazine import editor, live_sources
from morning_magazine.content import IssueError


class EvidenceTests(unittest.TestCase):
    def setUp(self):
        environment = patch.dict(
            "os.environ", {"ANTHROPIC_API_KEY": "unit-test-not-a-credential"}
        )
        environment.start()
        self.addCleanup(environment.stop)

    def test_image_copy_has_a_smaller_enforced_budget(self):
        item = {
            "id": "image",
            "image": {"path": "photo.jpg"},
            "source": {"text": "source"},
        }
        with self.assertRaisesRegex(ValueError, "layout budget"):
            editor._edited_item(item, {"title": "Заголовок", "body": "слово " * 161}, 0)
        edited, _ = editor._edited_item(
            item, {"title": "Заголовок", "body": "слово " * 160}, 0
        )
        self.assertEqual(len(edited["body"].split()), 160)

    def test_modified_date_never_becomes_publication(self):
        parser = live_sources.Article()
        parser.feed(
            '<script type="application/ld+json">{"dateModified":"2026-12-06"}</script><main><h1>Title</h1><p>Body</p></main>'
        )
        self.assertEqual(parser.dates, [])
        self.assertEqual(parser.title, ["Title"])

    def test_search_prose_urls_are_not_evidence(self):
        response = {
            "content": [
                {"type": "text", "text": "https://invented.example/article"},
                {
                    "type": "web_search_tool_result",
                    "content": [
                        {
                            "type": "web_search_result",
                            "url": "https://openai.com/index/real",
                        }
                    ],
                },
            ]
        }
        self.assertEqual(
            live_sources.result_urls(response), ["https://openai.com/index/real"]
        )

    def test_daily_research_cache_prevents_duplicate_charge(self):
        with tempfile.TemporaryDirectory() as directory:
            now = datetime(2026, 12, 6, tzinfo=ZoneInfo("Europe/Belgrade"))
            with patch(
                "morning_magazine.live_sources.editor.anthropic",
                return_value={"content": []},
            ) as api:
                _, first = live_sources.cached_search({}, now, Path(directory))
                _, second = live_sources.cached_search({}, now, Path(directory))
            self.assertFalse(first)
            self.assertTrue(second)
            self.assertEqual(api.call_count, 1)
            prompt = api.call_args.args[0]
            self.assertIn(now.isoformat(), prompt)
            self.assertIn("Earliest accepted original publication", prompt)

    def test_editor_accepts_only_short_exact_quotes(self):
        item = {
            "id": "one",
            "title": "A",
            "body": "B",
            "source": {
                "text": "This is the original source sentence.",
                "url": "https://example.org/",
                "author": "Publisher",
            },
        }
        for quote, valid in (
            ("the original source sentence.", True),
            ("This sentence never occurred.", False),
        ):
            result = {
                "content": [
                    {
                        "type": "text",
                        "text": json.dumps(
                            [
                                {
                                    "id": "one",
                                    "title": "Заголовок",
                                    "body": "Русский текст",
                                    "quote": quote,
                                }
                            ]
                        ),
                    }
                ]
            }
            with patch("morning_magazine.editor.anthropic", return_value=result):
                if valid:
                    output, _ = editor.edit([item], {})
                    self.assertEqual(output[0]["quote"], quote)
                else:
                    with self.assertRaises(IssueError):
                        editor.edit([item], {})

    def test_uncertain_charge_not_automatically_retried(self):
        with tempfile.TemporaryDirectory() as directory:
            now = datetime(2026, 12, 6, tzinfo=ZoneInfo("Europe/Belgrade"))
            with patch(
                "morning_magazine.live_sources.editor.anthropic",
                side_effect=IssueError("timeout"),
            ) as api:
                for _ in range(2):
                    with self.assertRaises(IssueError):
                        live_sources.cached_search({}, now, Path(directory))
            self.assertEqual(api.call_count, 1)

    def test_truncated_laya_and_unknown_report_block(self):
        for report in (
            {},
            {
                "schema": "text-lint/report@1",
                "verdict": "pass",
                "engines": {
                    name: {"status": "ok", "truncated": True}
                    for name in ("native", "vale", "aiw-ru", "laya")
                },
            },
        ):
            with patch("morning_magazine.editor.subprocess.run") as run:
                run.return_value.returncode = 0
                run.return_value.stdout = json.dumps(report)
                with self.assertRaises(IssueError):
                    editor.lint(
                        [{"id": "one", "title": "Заголовок", "body": "Текст"}], {}
                    )


if __name__ == "__main__":
    unittest.main()
