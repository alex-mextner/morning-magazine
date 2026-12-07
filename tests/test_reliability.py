import json
import os
import struct
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from zoneinfo import ZoneInfo

from morning_magazine import cli, editor, ipp, live_sources, state
from morning_magazine.content import IssueError

NOW = datetime(2026, 12, 6, 11, 5, tzinfo=ZoneInfo("Europe/Belgrade"))


class ReliabilityTests(unittest.TestCase):
    def test_missing_key_never_spends_attempt_marker(self):
        with tempfile.TemporaryDirectory() as directory, patch.dict(
            os.environ, {}, clear=True
        ):
            with self.assertRaisesRegex(IssueError, "No configured API key"):
                live_sources.cached_search({}, NOW, Path(directory))
            self.assertEqual(list(Path(directory).rglob("*.attempt")), [])

    def test_empty_discovery_is_optional_but_provider_failure_is_not(self):
        with tempfile.TemporaryDirectory() as directory:
            with patch(
                "morning_magazine.live_sources.cached_search",
                return_value=({"content": []}, True),
            ):
                empty = live_sources.collect_live({}, NOW, directory)
            self.assertTrue(empty["collection_failures"][0]["optional"])
            with patch(
                "morning_magazine.live_sources.cached_search",
                side_effect=IssueError("Provider HTTP error 529"),
            ):
                failed = live_sources.collect_live({}, NOW, directory)
            self.assertFalse(failed["collection_failures"][0]["optional"])

    def test_demo_fails_before_paid_search(self):
        args = SimpleNamespace(
            input=None, profile="profile.json", demo=False, live=True
        )
        with patch(
            "morning_magazine.cli.collectors.collect",
            return_value={"demo": True, "items": []},
        ), patch("morning_magazine.cli.live_sources.collect_live") as live:
            with self.assertRaisesRegex(IssueError, "Demo input"):
                cli.build_payload(args, {}, NOW, ".")
            live.assert_not_called()

    def test_empty_build_is_an_explicit_skip(self):
        with tempfile.TemporaryDirectory() as directory:
            args = SimpleNamespace(
                input=None,
                profile="profile.json",
                demo=False,
                draft=False,
                live=False,
                edit=False,
                date=None,
                assets=None,
                output=directory,
                state=str(Path(directory) / "state.db"),
            )
            with patch(
                "morning_magazine.cli.collectors.collect",
                return_value={"items": [], "collection_failures": []},
            ):
                result = cli.build(
                    args,
                    {"id": "reader", "sections": {}},
                )
            self.assertEqual(result["status"], "skipped")
            self.assertEqual(result["reason"], "no_eligible_stories")

    def test_preview_cannot_overwrite_ready_and_missing_print_skips(self):
        with tempfile.TemporaryDirectory() as directory:
            db = state.connect(Path(directory) / "state.db")
            self.addCleanup(db.close)
            profile = {"id": "reader"}
            self.assertEqual(
                state.submit(db, profile, "2026-12-06", now=NOW)["reason"], "no_edition"
            )
            pdf = Path(directory) / "issue.pdf"
            pdf.write_bytes(b"validated")
            state.save(db, "reader", "2026-12-06", "one", pdf, {"items": []}, "ready")
            with self.assertRaisesRegex(IssueError, "draft cannot replace"):
                state.save(
                    db, "reader", "2026-12-06", "two", pdf, {"items": []}, "draft"
                )
            self.assertEqual(
                db.execute("SELECT status FROM editions").fetchone()[0], "ready"
            )

    def test_article_ignores_related_text_and_old_dates(self):
        html = (
            '<meta property="article:published_time" content="2026-12-06T07:00:00+00:00">'
            "<main><article><h1>Actual release</h1><p>"
            + "The actual announcement explains this completed result. " * 6
            + '</p></article><article><time datetime="2020-01-01T00:00:00Z">old</time><p>Unrelated story</p></article></main>'
        )
        with patch(
            "morning_magazine.live_sources.fetch",
            return_value=(
                html.encode(),
                "https://anthropic.com/news/example",
                "text/html",
            ),
        ):
            item, _ = live_sources.candidate(
                "https://anthropic.com/news/example", ["anthropic.com"], {}, NOW
            )
        self.assertNotIn("Unrelated", item["source"]["text"])
        self.assertEqual(item["title"], "Actual release")
        self.assertTrue(item["source"]["published_at"].startswith("2026-12-06"))

    def test_incomplete_model_fence_is_a_contract_error(self):
        with patch(
            "morning_magazine.editor.anthropic",
            return_value={"content": [{"type": "text", "text": "```json"}]},
        ):
            with self.assertRaisesRegex(IssueError, "editorial contract"):
                editor.edit(
                    [
                        {
                            "id": "one",
                            "title": "Тест",
                            "body": "Пример",
                            "source": {"text": "Original"},
                        }
                    ],
                    {},
                )

    def test_ipp_requires_exact_attributes_and_no_scaling(self):
        with patch("morning_magazine.ipp.http.client.HTTPConnection") as transport:
            response = transport.return_value.getresponse.return_value
            response.status = 200
            response.read.return_value = struct.pack(">BBHI", 2, 0, 1, 1) + b"\x03"
            with self.assertRaisesRegex(IssueError, "exactly"):
                ipp.request("ipp://printer.example/ipp/print", 4)
            packet = transport.return_value.request.call_args.kwargs["body"]
            self.assertIn(ipp.attribute(0x44, "print-scaling", "none"), packet)
            response.read.return_value = struct.pack(">BBHI", 2, 0, 0, 1) + b"\x03"
            self.assertEqual(
                ipp.request("ipp://printer.example/ipp/print", 4)["status"], 0
            )


if __name__ == "__main__":
    unittest.main()
