import copy
import json
import os
import tempfile
import unittest
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from morning_magazine import cli
from morning_magazine.content import IssueError
from test_core import NOW, item


class InputSnapshotTests(unittest.TestCase):
    def args(self, directory, source=None):
        return SimpleNamespace(
            edit=True,
            input=source,
            live=True,
            demo=False,
            profile=str(Path(directory) / "profile.json"),
            output=directory,
        )

    def test_retry_reuses_source_text_and_selection_time_without_refetch(self):
        with tempfile.TemporaryDirectory() as directory:
            args = self.args(directory)
            original = {"items": [item()], "collection_failures": []}
            with patch(
                "morning_magazine.cli.build_payload", return_value=original
            ) as collect:
                first, first_time = cli.frozen_payload(
                    args, {"id": "reader"}, NOW, Path(directory), "2026-12-06"
                )
                second, second_time = cli.frozen_payload(
                    args,
                    {"id": "reader"},
                    NOW + timedelta(hours=2),
                    Path(directory),
                    "2026-12-06",
                )
            self.assertEqual(collect.call_count, 1)
            self.assertEqual(second, first)
            self.assertEqual(second_time, first_time)
            snapshot = next(Path(directory).glob(".source-cache/*.json"))
            self.assertEqual(snapshot.stat().st_mode & 0o777, 0o600)
            self.assertEqual(
                json.loads(snapshot.read_text())["payload"]["items"], [item()]
            )

    def test_explicit_input_change_gets_a_distinct_snapshot(self):
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / "input.json"
            args = self.args(directory, str(source))
            args.live = False
            source.write_text(json.dumps({"items": [item()]}))
            first, _ = cli.frozen_payload(
                args, {"id": "reader"}, NOW, Path(directory), "2026-12-06"
            )
            source.write_text(json.dumps({"items": [item(id="new")]}))
            second, _ = cli.frozen_payload(
                args, {"id": "reader"}, NOW, Path(directory), "2026-12-06"
            )
            self.assertEqual(first["items"][0]["id"], "a")
            self.assertEqual(second["items"][0]["id"], "new")
            self.assertEqual(len(list(Path(directory).glob(".source-cache/*.json"))), 2)

    def test_failed_collection_does_not_freeze_an_incomplete_input(self):
        with tempfile.TemporaryDirectory() as directory:
            args = self.args(directory)
            with patch(
                "morning_magazine.cli.build_payload",
                side_effect=IssueError("source unavailable"),
            ):
                with self.assertRaisesRegex(IssueError, "source unavailable"):
                    cli.frozen_payload(
                        args, {"id": "reader"}, NOW, Path(directory), "2026-12-06"
                    )
            self.assertFalse(list(Path(directory).glob(".source-cache/*.json")))

    def test_exact_private_request_exists_before_the_paid_call(self):
        with tempfile.TemporaryDirectory() as directory:
            args = self.args(directory)
            original = item()
            locked = item(id="locked", copy_locked=True)

            def provider(prompt, profile, **kwargs):
                request_file = next(Path(directory).glob(".edit-cache/*.request.json"))
                request = json.loads(request_file.read_text())
                self.assertEqual(request["prompt"], prompt)
                self.assertEqual(request["items"], [original])
                self.assertEqual(request["selection"], [original, locked])
                self.assertEqual(request["model"], "claude-sonnet-5-5")
                self.assertEqual(request["max_tokens"], kwargs["max_tokens"])
                self.assertEqual(request_file.stat().st_mode & 0o777, 0o600)
                return {
                    "content": [
                        {
                            "type": "text",
                            "text": json.dumps(
                                [
                                    {
                                        "id": "a",
                                        "title": "Заметка",
                                        "body": "Проверенный текст.",
                                    }
                                ]
                            ),
                        }
                    ]
                }

            with (
                patch.dict(os.environ, {"ANTHROPIC_API_KEY": "test"}),
                patch(
                    "morning_magazine.editor.anthropic", side_effect=provider
                ) as paid,
            ):
                cli.edit_cached(args, {}, [original, locked], "2026-12-06", NOW)
                changed = copy.deepcopy(original)
                changed["page"] = 3
                cli.edit_cached(args, {}, [changed, locked], "2026-12-06", NOW)
            self.assertEqual(paid.call_count, 1)
            request_file = next(Path(directory).glob(".edit-cache/*.request.json"))
            self.assertEqual(json.loads(request_file.read_text())["items"], [original])
            request = json.loads(request_file.read_text())
            request["items"][0]["source"]["text"] = "A changed source."
            request_file.write_text(json.dumps(request))
            with self.assertRaisesRegex(IssueError, "request digest"):
                cli.edit_cached(args, {}, [original, locked], "2026-12-06", NOW)

    def test_legacy_response_does_not_gain_a_fabricated_original_request(self):
        with tempfile.TemporaryDirectory() as directory:
            cache = Path(directory)
            response = {"content": [{"type": "text", "text": "[]"}]}
            (cache / "old.response.json").write_text(json.dumps(response))
            result, _ = cli.editorial_response(cache, "old", [item()], {}, NOW)
            self.assertEqual(result, response)
            self.assertFalse((cache / "old.request.json").exists())


if __name__ == "__main__":
    unittest.main()
