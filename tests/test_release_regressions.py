import io
import json
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from PIL import Image

from morning_magazine import cli, collectors, editor, state
from morning_magazine.content import IssueError, select_items, validate_item
from test_core import NOW, item


class ReleaseRegressionTests(unittest.TestCase):
    def test_previous_day_telegram_output_is_not_used_as_current_source(self):
        with tempfile.TemporaryDirectory() as directory:
            Path(directory, "telegram.json").write_text(
                json.dumps(
                    {
                        "items": [item()],
                        "collection_failures": [],
                        "telegram_intake": {
                            "schema": 1,
                            "status": "success",
                            "collected_at": "2026-12-05T23:59:59+01:00",
                        },
                    }
                )
            )
            for optional in (False, True):
                spec = {"type": "json", "path": "telegram.json", "optional": optional}
                result = collectors.collect({"sources": [spec]}, directory, now=NOW)
                self.assertEqual(result["items"], [])
                self.assertEqual(result["collection_failures"][0]["optional"], optional)
                self.assertIn("not fresh", result["collection_failures"][0]["error"])

    def test_verified_event_aliases_deduplicate_current_and_prior_source_urls(self):
        first = item()
        second = item(
            id="second",
            source={**item()["source"], "url": "https://example.org/another-report"},
        )
        profile = {
            "id": "reader",
            "sections": {"ai": {}},
            "event_aliases": {
                first["source"]["url"]: "one-real-event",
                second["source"]["url"]: "one-real-event",
            },
        }
        selected, rejected = select_items(
            [first, second], profile, NOW, candidate_limit=16
        )
        self.assertEqual([row["id"] for row in selected], ["a"])
        self.assertEqual(selected[0]["event_id"], "one-real-event")
        self.assertNotIn("event_id", first)
        self.assertEqual(rejected[0]["reason"], "duplicate")
        selected, rejected = select_items(
            [first], profile, NOW, seen=[second["source"]["url"]]
        )
        self.assertEqual(selected, [])
        self.assertEqual(rejected[0]["reason"], "duplicate")

    def test_invalid_event_alias_configuration_is_not_silently_ignored(self):
        for aliases in ([], {"relative": "event"}, {"https://example.org/news": None}):
            with (
                self.subTest(aliases=aliases),
                self.assertRaisesRegex(IssueError, "[Ee]vent alias"),
            ):
                select_items([item()], {"id": "reader", "event_aliases": aliases}, NOW)

    def test_optional_source_only_downgrades_its_own_embedded_failures(self):
        with tempfile.TemporaryDirectory() as directory:
            payload = {
                "items": [],
                "collection_failures": [
                    {"source": "intake", "error": "unavailable", "optional": False}
                ],
            }
            Path(directory, "input.json").write_text(json.dumps(payload))
            for optional in (False, True, "false"):
                with self.subTest(optional=optional):
                    spec = {"type": "json", "path": "input.json", "optional": optional}
                    result = collectors.collect({"sources": [spec]}, directory, now=NOW)
                    self.assertEqual(
                        result["collection_failures"][0]["optional"], optional is True
                    )
                    if optional is True:
                        cli.required_sources(result, {})
                    else:
                        with self.assertRaisesRegex(IssueError, "Required source"):
                            cli.required_sources(result, {})

    def test_intentional_skip_replaces_ready_edition_before_print(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            pdf = root / "previous.pdf"
            pdf.write_bytes(b"previous validated PDF")
            connection = state.connect(root / "state.db")
            self.addCleanup(connection.close)
            state.save(
                connection,
                "reader",
                "2026-12-06",
                "old",
                pdf,
                {"items": [item()]},
                "ready",
            )
            source = root / "input.json"
            source.write_text(json.dumps({"items": [item()]}))
            args = SimpleNamespace(
                edit=True,
                live=False,
                draft=False,
                demo=False,
                date=None,
                input=str(source),
                assets=None,
                profile=str(root / "profile.json"),
                output=str(root / "output"),
                state=str(root / "state.db"),
            )
            profile = {
                "id": "reader",
                "timezone": "Europe/Belgrade",
                "sections": {"ai": {}},
            }
            response = {
                "content": [
                    {
                        "type": "text",
                        "text": json.dumps(
                            [
                                {
                                    "id": "a",
                                    "omit": True,
                                    "reason": "Нет полезной перемены.",
                                }
                            ]
                        ),
                    }
                ]
            }
            with (
                patch("morning_magazine.cli.datetime", wraps=datetime) as clock,
                patch("morning_magazine.editor.require_api_key", return_value="test"),
                patch("morning_magazine.editor.anthropic", return_value=response),
                patch("morning_magazine.editor.lint") as lint,
            ):
                clock.now.return_value = NOW
                result = cli.build(args, profile)
            self.assertEqual(result["status"], "skipped")
            lint.assert_not_called()
            self.assertEqual(
                connection.execute("SELECT status FROM editions").fetchone()[0],
                "skipped",
            )
            transport = Mock()
            self.assertEqual(
                state.submit(
                    connection, profile, "2026-12-06", now=NOW, runner=transport
                )["reason"],
                "edition_skipped",
            )
            transport.assert_not_called()

    def test_skip_cannot_replace_an_edition_that_crossed_the_print_boundary(self):
        with tempfile.TemporaryDirectory() as directory:
            connection = state.connect(Path(directory) / "state.db")
            self.addCleanup(connection.close)
            pdf = Path(directory) / "issue.pdf"
            pdf.write_bytes(b"previous validated PDF")
            state.save(
                connection, "reader", "2026-12-06", "old", pdf, {"items": []}, "ready"
            )
            for status in ("reserved", "submitted", "uncertain"):
                connection.execute("UPDATE editions SET status=?", (status,))
                connection.commit()
                with (
                    self.subTest(status=status),
                    self.assertRaisesRegex(IssueError, "immutable"),
                ):
                    state.skip_unsubmitted(
                        connection, "reader", "2026-12-06", {"status": "skipped"}
                    )
                self.assertEqual(
                    connection.execute("SELECT status FROM editions").fetchone()[0],
                    status,
                )

    def test_weather_alert_preserves_the_published_string_contract(self):
        for alert in (True, False, "Orange wind warning"):
            with self.subTest(alert=alert):
                validate_item(item(category="weather", weather_alert=alert), ".")
        for alert in (None, 1, [], {}, " "):
            with (
                self.subTest(alert=alert),
                self.assertRaisesRegex(IssueError, "weather_alert"),
            ):
                validate_item(item(category="weather", weather_alert=alert), ".")

    def test_bad_meme_source_url_rejects_only_that_candidate(self):
        with tempfile.TemporaryDirectory() as directory:
            Image.new("RGB", (4, 4), "white").save(Path(directory) / "image.png")
            for source_url in (123, ["x"], None):
                bad = item(
                    id="bad",
                    category="meme",
                    image={
                        "path": "image.png",
                        "credit": "Creator",
                        "rights": "Permission",
                        "provenance": "existing_published_meme",
                        "generated": False,
                        "rights_verified": True,
                        "context": "Original topical publication",
                        "source_url": source_url,
                    },
                )
                selected, rejected = select_items(
                    [bad, item()],
                    {"id": "reader", "sections": {"ai": {}, "meme": {}}},
                    NOW,
                    assets_root=directory,
                )
                self.assertEqual([row["id"] for row in selected], ["a"])
                self.assertEqual(rejected[0]["id"], "bad")
                self.assertIn("source URL", rejected[0]["reason"])

    def test_truncated_response_is_preserved_but_never_accepted_or_rebilled(self):
        response = {
            "stop_reason": "max_tokens",
            "content": [
                {
                    "type": "text",
                    "text": json.dumps(
                        [{"id": "a", "title": "Заметка", "body": "Проверенный текст."}]
                    ),
                }
            ],
        }
        with tempfile.TemporaryDirectory() as directory:
            args = SimpleNamespace(edit=True, output=directory)
            with (
                patch("morning_magazine.editor.require_api_key", return_value="test"),
                patch(
                    "morning_magazine.editor.anthropic", return_value=response
                ) as provider,
            ):
                for _ in range(2):
                    with self.assertRaisesRegex(IssueError, "saved response"):
                        cli.edit_cached(args, {}, [item()], "2026-12-06", NOW, [])
                self.assertEqual(provider.call_count, 1)
            raw = next(Path(directory).glob(".edit-cache/*.response.json"))
            self.assertEqual(json.loads(raw.read_text()), response)
            self.assertTrue(list(Path(directory).glob(".edit-cache/*.attempt")))

    def test_larger_editorial_request_has_a_bounded_longer_timeout(self):
        for tokens, expected in ((6000, 150), (12000, 300)):
            with (
                patch("morning_magazine.editor.require_api_key", return_value="test"),
                patch(
                    "morning_magazine.editor.urllib.request.urlopen",
                    return_value=io.BytesIO(b"{}"),
                ) as request,
            ):
                editor.anthropic("prompt", {}, max_tokens=tokens)
            self.assertEqual(request.call_args.kwargs["timeout"], expected)


if __name__ == "__main__":
    unittest.main()
