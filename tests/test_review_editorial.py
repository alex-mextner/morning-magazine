import copy
import json
import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from morning_magazine import cli, editor, layout, state
from morning_magazine.content import IssueError
from test_core import NOW, item


class ReviewedEditorialTests(unittest.TestCase):
    def test_cached_copy_reapplies_current_metadata_without_another_paid_call(self):
        original = item(event_id="old", page=1, chart={"unit": "old"})
        response = {
            "content": [
                {
                    "type": "text",
                    "text": json.dumps(
                        [
                            {
                                "id": "a",
                                "title": "Короткая заметка",
                                "body": "Проверенные сведения.",
                                "quote": "Точная цитата",
                            }
                        ]
                    ),
                }
            ],
            "usage": {"input_tokens": 1},
        }
        current = copy.deepcopy(original)
        current.update(
            event_id="corrected", page=3, audience="reader", quote="сведения"
        )
        current["chart"]["unit"] = "new"
        with tempfile.TemporaryDirectory() as directory:
            args = SimpleNamespace(edit=True, output=directory)
            with (
                patch.dict(os.environ, {"ANTHROPIC_API_KEY": "test"}),
                patch(
                    "morning_magazine.editor.anthropic", return_value=response
                ) as provider,
            ):
                cli.edit_cached(args, {}, [original], "2026-12-06", NOW)
                result, _ = cli.edit_cached(args, {}, [current], "2026-12-06", NOW)
            self.assertEqual(provider.call_count, 1)
        self.assertEqual(result[0]["event_id"], "corrected")
        self.assertEqual(result[0]["page"], 3)
        self.assertEqual(result[0]["audience"], "reader")
        self.assertEqual(result[0]["chart"]["unit"], "new")
        self.assertEqual(result[0]["quote"], "сведения")

    def test_fabricated_quote_rejects_only_that_story_and_keeps_receipt(self):
        stories = [item(), item(id="good")]
        proposals = [
            {
                "id": "a",
                "title": "Заметка",
                "body": "Проверенный текст.",
                "quote": "Fabricated quote",
            },
            {"id": "good", "title": "Заметка", "body": "Проверенный текст."},
        ]
        rejected = []
        result, _ = editor.edit(
            stories,
            {},
            {"content": [{"type": "text", "text": json.dumps(proposals)}]},
            rejected,
        )
        self.assertEqual([entry["id"] for entry in result], ["good"])
        self.assertEqual(rejected[0]["id"], "a")
        self.assertIn("exact source span", rejected[0]["reason"])

    def test_invalid_edited_language_and_glyphs_do_not_remove_valid_neighbor(self):
        layout.register_fonts({})
        stories = [
            item(id="english", body="This is entirely English source text."),
            item(id="glyph", body="Проверенные сведения. \U0010ffff"),
            item(id="good"),
        ]
        rejected = []
        result = cli.production_items(stories, rejected, {}, ".", False)
        self.assertEqual([entry["id"] for entry in result], ["good"])
        self.assertEqual({entry["id"] for entry in rejected}, {"english", "glyph"})

    def test_partial_response_preserves_valid_copy_and_records_missing_candidates(self):
        stories = [
            item(id="missing"),
            item(id="good"),
            item(id="locked", copy_locked=True),
        ]
        proposals = [{"id": "good", "title": "Заметка", "body": "Проверенный текст."}]
        response = {"content": [{"type": "text", "text": json.dumps(proposals)}]}
        rejected = []
        result, _ = editor.edit(stories, {}, response, rejected)
        self.assertEqual([entry["id"] for entry in result], ["good", "locked"])
        self.assertEqual(result[0]["source"], stories[1]["source"])
        self.assertEqual(result[1], stories[2])
        self.assertEqual(len(rejected), 1)
        self.assertEqual(rejected[0]["id"], "missing")
        self.assertEqual(rejected[0]["reason"], "invalid item: no editorial response")
        with self.assertRaisesRegex(IssueError, "editorial contract"):
            editor.edit(stories, {}, response)

    def test_unknown_or_duplicate_response_ids_fail_without_partial_acceptance(self):
        good = {"id": "a", "title": "Заметка", "body": "Проверенный текст."}
        for proposals in (
            [good, good],
            [good, {**good, "id": "unknown"}],
            [good, {**good, "id": None}],
            [good, "invalid row"],
        ):
            with self.subTest(proposals=proposals):
                rejected = []
                response = {
                    "content": [{"type": "text", "text": json.dumps(proposals)}]
                }
                with self.assertRaisesRegex(IssueError, "editorial contract"):
                    editor.edit([item()], {}, response, rejected)
                self.assertEqual(rejected, [])

    def test_empty_editorial_response_blocks_instead_of_claiming_no_news(self):
        rejected = []
        result, _ = editor.edit(
            [item()], {}, {"content": [{"type": "text", "text": "[]"}]}, rejected
        )
        self.assertEqual(result, [])
        with self.assertRaisesRegex(IssueError, "No valid stories remain"):
            cli.no_stories(rejected, {"id": "reader"}, "2026-12-06", {})

    def test_partial_paid_response_replays_without_another_call(self):
        proposals = [{"id": "a", "title": "Заметка", "body": "Проверенный текст."}]
        response = {"content": [{"type": "text", "text": json.dumps(proposals)}]}
        with tempfile.TemporaryDirectory() as directory:
            args = SimpleNamespace(edit=True, output=directory)
            with (
                patch.dict(os.environ, {"ANTHROPIC_API_KEY": "test"}),
                patch(
                    "morning_magazine.editor.anthropic", return_value=response
                ) as provider,
            ):
                for _ in range(2):
                    rejected = []
                    result, _ = cli.edit_cached(
                        args,
                        {},
                        [item(), item(id="missing")],
                        "2026-12-06",
                        NOW,
                        rejected,
                    )
                    self.assertEqual([entry["id"] for entry in result], ["a"])
                    self.assertEqual(rejected[0]["id"], "missing")
                self.assertEqual(provider.call_count, 1)

    def test_textlint_failure_saves_private_copy_and_report_but_still_blocks(self):
        report = {
            "schema": "text-lint/report@1",
            "verdict": "fail",
            "findings": [{"rule": "example"}],
        }
        with tempfile.TemporaryDirectory() as directory:
            args = SimpleNamespace(output=directory, demo=False, draft=False)
            with patch(
                "morning_magazine.editor.subprocess.run",
                return_value=SimpleNamespace(returncode=1, stdout=json.dumps(report)),
            ):
                with self.assertRaisesRegex(IssueError, "TextLint blocked"):
                    cli.publication_lint(
                        args, [item()], [], {"id": "reader"}, "2026-12-06"
                    )
            path = next(Path(directory).rglob("*-lint.json"))
            receipt = json.loads(path.read_text())
            self.assertEqual(path.stat().st_mode & 0o777, 0o600)
            self.assertEqual(receipt["status"], "failed")
            self.assertEqual(receipt["items"][0]["body"], item()["body"])
            self.assertEqual(receipt["lint"]["articles"][0]["report"], report)

    def test_uncertain_print_cause_is_retained_without_permitting_retry(self):
        with tempfile.TemporaryDirectory() as directory:
            pdf = Path(directory) / "issue.pdf"
            pdf.write_bytes(b"test PDF")
            connection = state.connect(Path(directory) / "state.sqlite3")
            self.addCleanup(connection.close)
            state.save(
                connection, "reader", "2026-12-06", "hash", pdf, {"items": []}, "ready"
            )
            profile = {"id": "reader", "printer": "test", "timezone": "Europe/Belgrade"}
            runner = lambda *a, **k: SimpleNamespace(
                returncode=1, stdout=b"", stderr=b"printer unavailable"
            )
            with self.assertRaisesRegex(IssueError, "printer unavailable"):
                state.submit(connection, profile, "2026-12-06", now=NOW, runner=runner)
            row = connection.execute("SELECT status,receipt FROM editions").fetchone()
            self.assertEqual(row["status"], "uncertain")
            self.assertIn(
                "printer unavailable",
                json.loads(row["receipt"])["print_failure"]["detail"],
            )
            with self.assertRaises(IssueError):
                state.submit(connection, profile, "2026-12-06", now=NOW, runner=runner)


if __name__ == "__main__":
    unittest.main()
