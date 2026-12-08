import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

from PIL import Image

from morning_magazine.content import IssueError, select_items, validate_item

NOW = datetime(2026, 12, 6, 12, tzinfo=timezone.utc)
PROFILE = {"id": "ultra", "sections": {"ai": {}}}


def story(**changes):
    return {
        "id": "article",
        "category": "ai",
        "audience": "public",
        "title": "Проверенная заметка",
        "body": "Проверенный материал.",
        "source": {
            "url": "https://example.org/article",
            "author": "Автор",
            "text": "Проверенный материал.",
            "published_at": "2026-12-06T10:00:00Z",
        },
        **changes,
    }


def picture(path):
    return {"path": path, "credit": "Источник", "rights": "Original"}


class ReviewImageAudienceTests(unittest.TestCase):
    def test_bad_path_is_isolated_from_another_valid_item(self):
        bad = story(id="bad", image=picture("bad\0image.png"))
        selected, rejected = select_items([bad, story()], PROFILE, NOW)
        self.assertEqual([item["id"] for item in selected], ["article"])
        self.assertEqual(rejected[0]["id"], "bad")
        self.assertIn("invalid item", rejected[0]["reason"])

    def test_filesystem_errors_become_item_errors(self):
        for method in ("resolve", "is_file", "stat"):
            with self.subTest(method=method), tempfile.TemporaryDirectory() as root:
                target = Path(root) / "image.png"
                Image.new("RGB", (2, 2), "white").save(target)
                with patch.object(Path, method, side_effect=OSError("unavailable")):
                    with self.assertRaises(IssueError):
                        validate_item(story(image=picture(target.name)), root)

    def test_eps_is_rejected_without_invoking_an_external_interpreter(self):
        with tempfile.TemporaryDirectory() as root:
            target = Path(root) / "picture.eps"
            target.write_text(
                "%!PS-Adobe-3.0 EPSF-3.0\n%%BoundingBox: 0 0 2 2\n%%EndComments\nshowpage\n"
            )
            with patch("PIL.EpsImagePlugin.Ghostscript") as ghostscript:
                with self.assertRaises(IssueError):
                    validate_item(story(image=picture(target.name)), root)
                ghostscript.assert_not_called()

    def test_missing_ambiguous_and_other_profile_audiences_are_rejected(self):
        missing = story()
        missing.pop("audience")
        for item in (
            missing,
            story(audience=None),
            story(audience=123),
            story(audience=" "),
        ):
            with self.subTest(audience=item.get("audience")):
                selected, rejected = select_items([item], PROFILE, NOW, demo=True)
                self.assertEqual(selected, [])
                self.assertTrue(rejected[0]["reason"].startswith("invalid item:"))
        for item in (story(audience="personal"), story(audience="lena")):
            with self.subTest(audience=item.get("audience")):
                selected, rejected = select_items([item], PROFILE, NOW, demo=True)
                self.assertEqual(selected, [])
                self.assertEqual(rejected[0]["reason"], "different audience")
        for value in ("public", "ultra"):
            selected, rejected = select_items([story(audience=value)], PROFILE, NOW)
            self.assertEqual(len(selected), 1)
            self.assertEqual(rejected, [])
