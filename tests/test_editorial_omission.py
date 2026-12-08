import json
import os
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from morning_magazine import cli, editor, state


def story(index):
    return {
        "id": f"story-{index}",
        "audience": "public",
        "category": "ai",
        "title": "Первоначальная заметка",
        "body": "Проверенный материал из первоисточника.",
        "source": {
            "url": f"https://example.org/news/{index}",
            "author": "Издатель",
            "published_at": datetime.now(timezone.utc).isoformat(),
            "text": "Original source evidence.",
        },
    }


def proposal(identity, omit=False):
    if omit:
        return {
            "id": identity,
            "omit": True,
            "reason": "Тема исключена читательским заданием.",
        }
    return {
        "id": identity,
        "title": "Полезная перемена",
        "body": "Вышла полезная функция, которая пригодится читателю в работе.",
    }


def response(proposals):
    return {
        "content": [{"type": "text", "text": json.dumps(proposals)}],
        "usage": {"output_tokens": 100},
    }


class EditorialOmissionTests(unittest.TestCase):
    def test_omission_keeps_exact_locked_copy_and_records_source_reason(self):
        dropped, locked, kept = story(0), story(1), story(2)
        locked["copy_locked"] = True
        rejected = []
        result, _ = editor.edit(
            [dropped, locked, kept],
            {},
            response([proposal(dropped["id"], True), proposal(kept["id"])]),
            rejected,
        )
        self.assertEqual([item["id"] for item in result], [locked["id"], kept["id"]])
        self.assertEqual(result[0], locked)
        self.assertEqual(rejected[0]["url"], dropped["source"]["url"])
        self.assertTrue(rejected[0]["reason"].startswith("editorial omission:"))

    def test_invalid_omit_does_not_count_as_a_valid_editorial_decision(self):
        for malformed in (
            {"omit": "true", "reason": "No"},
            {"omit": True},
            {"omit": True, "reason": " "},
        ):
            rejected = []
            result, _ = editor.edit(
                [story(0)],
                {},
                response([{"id": "story-0", **malformed}]),
                rejected,
            )
            self.assertEqual(result, [])
            self.assertTrue(rejected[0]["reason"].startswith("invalid item:"))

    def _build(self, directory, omit_all=False):
        root = Path(directory)
        items = [story(index) for index in range(6)]
        published = items[0]["source"]["published_at"]
        for item in items:
            item["source"]["published_at"] = published
        source = root / "input.json"
        source.write_text(json.dumps({"items": items}))
        args = SimpleNamespace(
            edit=True,
            live=False,
            draft=False,
            demo=False,
            date=None,
            assets=None,
            input=str(source),
            profile=str(root / "profile.json"),
            state=str(root / "state.sqlite3"),
            output=str(root / "output"),
        )
        profile = {
            "id": "reader",
            "timezone": "Europe/Belgrade",
            "max_items": 8,
            "sections": {"ai": {"priority": 1, "max_items": 4}},
        }
        answer = response(
            [
                proposal(item["id"], omit_all or index < 4)
                for index, item in enumerate(items)
            ]
        )
        with patch.dict(os.environ, {"ANTHROPIC_API_KEY": "test"}), patch(
            "morning_magazine.editor.anthropic", return_value=answer
        ) as provider, patch(
            "morning_magazine.editor.lint", return_value={"complete": True}
        ), patch(
            "morning_magazine.cli.visual_quality.inspect_pdf",
            return_value={"complete": True, "verdict": "pass"},
        ):
            result = cli.build(args, profile)
        self.assertEqual(provider.call_count, 1)
        return result, args

    def test_editor_can_reach_relevant_stories_beyond_the_first_section_budget(self):
        with tempfile.TemporaryDirectory() as directory:
            result, _ = self._build(directory)
            self.assertEqual(result["status"], "ready")
            receipt = json.loads(Path(result["receipt"]).read_text())
            self.assertEqual(
                [item["id"] for item in receipt["items"]], ["story-4", "story-5"]
            )
            self.assertEqual(len(receipt["rejected"]), 4)

    def test_all_editorial_omissions_skip_without_a_ready_edition(self):
        with tempfile.TemporaryDirectory() as directory:
            result, args = self._build(directory, omit_all=True)
            self.assertEqual(result["status"], "skipped")
            self.assertEqual(len(result["rejected"]), 6)
            connection = state.connect(args.state)
            self.addCleanup(connection.close)
            self.assertEqual(
                connection.execute("SELECT COUNT(*) FROM editions").fetchone()[0], 0
            )


if __name__ == "__main__":
    unittest.main()
