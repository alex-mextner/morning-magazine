import json
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch
from zoneinfo import ZoneInfo

from morning_magazine import cli, state
from morning_magazine.content import IssueError


class CurationPublicationTests(unittest.TestCase):
    def test_real_sparse_pdf_cannot_become_ready(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            now = datetime.now(ZoneInfo("Europe/Belgrade"))
            item = {
                "id": "one",
                "category": "home",
                "audience": "public",
                "title": "Обновление приложения",
                "body": "Приложение получило новую настройку для управления освещением дома.",
                "source": {
                    "url": "https://example.org/update",
                    "author": "Example",
                    "text": "The application adds a lighting control setting.",
                    "published_at": now.isoformat(),
                },
            }
            source = root / "source.json"
            source.write_text(json.dumps({"items": [item]}))
            args = SimpleNamespace(
                input=str(source),
                assets=str(root),
                profile=str(root / "profile.json"),
                output=str(root / "output"),
                state=str(root / "state.db"),
                date=None,
                edit=False,
                live=False,
                demo=False,
                draft=False,
            )
            profile = {
                "id": "reader",
                "timezone": "Europe/Belgrade",
                "sections": {"home": {}},
            }
            with patch("morning_magazine.editor.lint", return_value={"complete": True}):
                with self.assertRaisesRegex(IssueError, "Layout density blocks"):
                    cli.build(args, profile)
            db = state.connect(args.state)
            self.assertEqual(
                db.execute(
                    "SELECT COUNT(*) FROM editions WHERE status='ready'"
                ).fetchone()[0],
                0,
            )
            db.close()
            reports = list((root / "output").rglob("receipt.json"))
            self.assertEqual(
                json.loads(reports[0].read_text())["visual"]["verdict"], "block"
            )

    def test_curated_profile_cannot_use_old_automatic_build_or_print(self):
        profile = {
            "id": "reader",
            "curation": {"enabled": True, "printing_enabled": False},
        }
        with patch("morning_magazine.cli.collectors.collect") as collector:
            with self.assertRaisesRegex(IssueError, "Telegram selections"):
                cli.build(SimpleNamespace(demo=False, draft=False), profile)
            collector.assert_not_called()
        runner = Mock()
        self.assertEqual(
            state.submit(None, profile, "2026-12-08", runner=runner)["status"], "paused"
        )
        runner.assert_not_called()


if __name__ == "__main__":
    unittest.main()
