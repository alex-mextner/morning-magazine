import copy
import json
import struct
import subprocess
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from zoneinfo import ZoneInfo

from pypdf import PdfReader

from morning_magazine import editor, ipp, layout, state
from morning_magazine.content import IssueError, load_json, select_items, validate_item

ROOT = Path(__file__).resolve().parents[1]
NOW = datetime(2026, 12, 6, 11, 0, tzinfo=ZoneInfo("Europe/Belgrade"))


def item(**changes):
    original = {
        "id": "a",
        "category": "ai",
        "audience": "public",
        "title": "Новая заметка",
        "body": "Проверенные сведения из первоисточника. Подробности сохранены для читателя.",
        "source": {
            "url": "https://example.org/article",
            "author": "Автор",
            "published_at": "2026-12-06T09:00:00+01:00",
            "text": "Точная цитата и проверенные сведения.",
        },
    }
    original.update(changes)
    return original


class EditorialTests(unittest.TestCase):
    def setUp(self):
        self.profile = load_json(ROOT / "profiles/ultra.json")

    def test_missing_quote_evidence_rejected(self):
        with self.assertRaisesRegex(IssueError, "exact source"):
            validate_item(item(quote="Несуществующая цитата"), ".")

    def test_real_quote_preserved(self):
        result, _ = select_items([item(quote="Точная цитата")], self.profile, NOW)
        self.assertEqual(result[0]["quote"], "Точная цитата")

    def test_policy_omits_unfinished_unimportant_and_unverified(self):
        examples = [
            item(id="agent", category="agents"),
            item(id="politics", category="politics", occurred=True, material=True),
            item(id="weather", category="weather", temperature_delta_c=2),
            item(id="tesla", category="tesla", material=True, occurred=False),
        ]
        selected, dropped = select_items(examples, self.profile, NOW)
        self.assertEqual(selected, [])
        self.assertEqual(len(dropped), 4)

    def test_stale_and_duplicate_suppression(self):
        old = item(
            id="old",
            source={**item()["source"], "published_at": "2026-11-01T09:00:00+01:00"},
        )
        selected, dropped = select_items(
            [old, item(), item(id="second")], self.profile, NOW
        )
        self.assertEqual([x["id"] for x in selected], ["a"])
        self.assertEqual({x["reason"] for x in dropped}, {"stale", "duplicate"})

    def test_no_cross_profile_audience(self):
        selected, _ = select_items([item(audience="lena")], self.profile, NOW)
        self.assertFalse(selected)

    def test_linter_uses_stdin_and_never_shell(self):
        with patch(
            "morning_magazine.editor.subprocess.run",
            return_value=SimpleNamespace(
                returncode=0,
                stdout=json.dumps(
                    {
                        "schema": "text-lint/report@1",
                        "verdict": "pass",
                        "engines": {
                            name: {"status": "ok", "truncated": False}
                            for name in ("native", "vale", "aiw-ru", "laya")
                        },
                    }
                ),
            ),
        ) as run:
            editor.lint([item(quote="Точная цитата")], self.profile)
            self.assertNotIn("shell", run.call_args.kwargs)
            self.assertIn("Проверенные сведения", run.call_args.kwargs["input"])
            self.assertNotIn("Точная цитата", run.call_args.kwargs["input"])

    def test_default_lint_blocks_only_on_errors(self):
        # The prose profile itself fails on warnings, so without `--fail-on error` a
        # warn-severity dictionary rule (owner relaxation tg#35032) returns exit 1 with a
        # block verdict and the digest loses the card. The default command must pin the
        # blocking threshold to real errors.
        profile = copy.deepcopy(self.profile)
        profile.pop("textlint_command", None)
        with patch(
            "morning_magazine.editor.subprocess.run",
            return_value=SimpleNamespace(
                returncode=0,
                stdout=json.dumps(
                    {
                        "schema": "text-lint/report@1",
                        "verdict": "warn",
                        "engines": {
                            name: {"status": "ok", "truncated": False}
                            for name in ("native", "vale", "aiw-ru", "laya")
                        },
                    }
                ),
            ),
        ) as run:
            editor.lint([item()], profile)
            argv = run.call_args.args[0]
            self.assertEqual(argv[argv.index("--fail-on") + 1], "error")

    def test_lint_invalid_json_never_passes(self):
        with patch(
            "morning_magazine.editor.subprocess.run",
            return_value=SimpleNamespace(returncode=0, stdout="looks good"),
        ):
            with self.assertRaises(IssueError):
                editor.lint([item()], self.profile)


class PrintStateTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name)
        self.path = root / "state.sqlite3"
        self.db = state.connect(self.path)
        self.addCleanup(self.db.close)
        self.pdf = root / "test.pdf"
        self.pdf.write_bytes(b"fixture-pdf")
        self.profile = {
            "id": "ultra",
            "timezone": "Europe/Belgrade",
            "printer": "printer",
            "print_time": "11:00",
        }
        state.save(
            self.db,
            "ultra",
            "2026-12-06",
            "hash",
            self.pdf,
            {"items": [item()]},
            "ready",
        )

    def test_dry_run_does_not_reserve(self):
        result = state.submit(
            self.db, self.profile, "2026-12-06", dry_run=True, now=NOW
        )
        self.assertTrue(result["window_open"])
        self.assertEqual(
            self.db.execute("SELECT status FROM editions").fetchone()[0], "ready"
        )

    def test_cups_receives_validated_bytes_even_if_path_changes(self):
        def runner(argv, **kwargs):
            self.pdf.write_bytes(b"changed-after-reservation")
            self.assertEqual(argv[-1], "-")
            self.assertEqual(kwargs["input"], b"fixture-pdf")
            self.assertEqual(kwargs["env"]["LC_ALL"], "C")
            return SimpleNamespace(returncode=0, stdout=b"request id is printer-42")

        result = state.submit(
            self.db, self.profile, "2026-12-06", now=NOW, runner=runner
        )
        self.assertEqual(result["job_id"], "printer-42")

    def test_submission_once_across_connections(self):
        calls = []

        def runner(*args, **kwargs):
            calls.append(args)
            return SimpleNamespace(
                returncode=0, stdout="request id is printer-42 (1 file(s))"
            )

        self.assertEqual(
            state.submit(self.db, self.profile, "2026-12-06", now=NOW, runner=runner)[
                "status"
            ],
            "submitted",
        )
        other = state.connect(self.path)
        self.addCleanup(other.close)
        repeated = state.submit(
            other, self.profile, "2026-12-06", now=NOW, runner=runner
        )
        self.assertEqual(repeated["reason"], "already_submitted")
        self.assertEqual(len(calls), 1)

    def test_uncertain_timeout_cannot_retry_or_rebuild(self):
        def fail(*args, **kwargs):
            raise subprocess.TimeoutExpired("lp", 45)

        with self.assertRaisesRegex(IssueError, "no automatic retry"):
            state.submit(self.db, self.profile, "2026-12-06", now=NOW, runner=fail)
        self.assertEqual(
            self.db.execute("SELECT status FROM editions").fetchone()[0], "uncertain"
        )
        with self.assertRaises(IssueError):
            state.save(
                self.db,
                "ultra",
                "2026-12-06",
                "newhash",
                self.pdf,
                {"items": []},
                "ready",
            )

    def test_late_reboot_and_changed_pdf_blocked(self):
        with self.assertRaisesRegex(IssueError, "Outside"):
            state.submit(self.db, self.profile, "2026-12-06", now=NOW.replace(hour=15))
        self.pdf.write_bytes(b"changed")
        with self.assertRaisesRegex(IssueError, "changed"):
            state.submit(self.db, self.profile, "2026-12-06", now=NOW)

    def test_direct_ipp_reservation_precedes_network_print(self):
        self.profile.update(
            printer_uri="ipp://example/ipp/print", printer_uuid="fixture"
        )

        def send(*args):
            self.assertEqual(
                self.db.execute("SELECT status FROM editions").fetchone()[0], "reserved"
            )
            return "123"

        with patch(
            "morning_magazine.state.ipp.validate", return_value={"ok": True}
        ), patch("morning_magazine.state.ipp.send", side_effect=send):
            self.assertEqual(
                state.submit(self.db, self.profile, "2026-12-06", now=NOW)["job_id"],
                "123",
            )


class LayoutAndProtocolTests(unittest.TestCase):
    def test_exact_pages_order_and_cyrillic(self):
        with tempfile.TemporaryDirectory() as folder:
            folder = Path(folder)
            profile = load_json(ROOT / "profiles/ultra.json")
            items = load_json(ROOT / "examples/reference-issue.json")["items"]
            reader, booklet = folder / "reader.pdf", folder / "booklet.pdf"
            layout.render(
                items, profile, "2026-12-06", reader, ROOT / "examples", draft=True
            )
            layout.impose(reader, booklet)
            a, b = PdfReader(reader), PdfReader(booklet)
            self.assertEqual(len(a.pages), 4)
            self.assertEqual(len(b.pages), 2)
            text = b.pages[0].extract_text()
            self.assertLess(
                text.index("Архив помогает"), text.index("Газета с памятью")
            )
            self.assertAlmostEqual(float(b.pages[0].mediabox.width), 841.8898, places=3)
            self.assertIn("Газета с памятью", a.pages[0].extract_text())

    def test_overflow_fails_instead_of_shrinking(self):
        with tempfile.TemporaryDirectory() as folder:
            with self.assertRaisesRegex(IssueError, "overflow"):
                layout.render(
                    [item(body="Длинная строка. " * 5000)],
                    load_json(ROOT / "profiles/ultra.json"),
                    "2026-12-06",
                    Path(folder) / "out.pdf",
                    folder,
                )

    def test_six_short_stories_form_a_compact_reader_preview(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "six.pdf"
            items = [
                {**item(), "id": str(index), "title": f"Заметка номер {index}"}
                for index in range(6)
            ]
            receipt = layout.render_preview(
                items,
                load_json(ROOT / "profiles/ultra.json"),
                "2026-12-06",
                path,
                folder,
            )
            self.assertEqual(receipt["pages"], 1)
            self.assertFalse(receipt["print_ready"])
            text = PdfReader(path).pages[0].extract_text()
            for index in range(6):
                self.assertIn(f"Заметка номер {index}", text)

    def test_ipp_decodes_job_and_refuses_error(self):
        packet = (
            struct.pack(">BBHI", 2, 0, 0, 1)
            + b"\x02"
            + ipp.attribute(0x21, "job-id", 42)
            + b"\x03"
        )
        self.assertEqual(ipp.decode(packet)["attributes"]["job-id"], [42])
        with self.assertRaises(IssueError):
            ipp.decode(struct.pack(">BBHI", 2, 0, 0x040B, 1))


if __name__ == "__main__":
    unittest.main()
