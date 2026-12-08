import copy
import io
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path

from PIL import Image
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.pdfmetrics import Font
from reportlab.pdfgen.canvas import Canvas

from morning_magazine.content import IssueError, select_items, validate_item
from morning_magazine.layout import Bars


def story():
    return {
        "id": "valid",
        "category": "ai",
        "audience": "public",
        "title": "Проверенная заметка",
        "body": "Заметка с проверенным источником.",
        "source": {
            "url": "https://example.org/article",
            "author": "Источник",
            "text": "Заметка с проверенным источником.",
            "published_at": "2026-12-06T10:00:00Z",
        },
    }


class OptionalFieldValidationTests(unittest.TestCase):
    def test_malformed_pages_rejected_before_rendering(self):
        for value in (None, 0, 5, "first", "1", True, False, 1.0):
            with self.subTest(value=value), self.assertRaises(IssueError):
                validate_item({**story(), "page": value}, ".")
        for value in (1, 4):
            validate_item({**story(), "page": value}, ".")

    def test_present_quote_must_be_string_including_null(self):
        for value in (None, False, [], {}, 1):
            with self.subTest(value=value), self.assertRaises(IssueError):
                validate_item({**story(), "quote": value}, ".")
        validate_item({**story(), "quote": ""}, ".")

    def test_valid_event_does_not_hide_invalid_source_publication(self):
        item = story()
        item["event_at"] = "2026-12-06T11:00:00Z"
        item["source"]["published_at"] = 123
        with self.assertRaises(IssueError):
            validate_item(item, ".")

    def test_chart_unit_must_be_printable_string(self):
        for value in (123, True, [], {}, None, " "):
            item = story()
            item["chart"] = {
                "unit": value,
                "source": "Проверенная выборка",
                "values": [{"label": "Найдено", "value": 1}],
            }
            with self.subTest(value=value), self.assertRaises(IssueError):
                validate_item(item, ".")

    def test_invalid_image_bytes_rejected_before_rendering(self):
        with tempfile.TemporaryDirectory() as root:
            path = Path(root) / "picture.png"
            path.write_bytes(b"This is not an image")
            item = {
                **story(),
                "image": {"path": path.name, "credit": "Source", "rights": "Original"},
            }
            with self.assertRaises(IssueError):
                validate_item(item, root)
            Image.new("RGB", (2, 2), "white").save(path)
            validate_item(item, root)

    def test_unprintable_integer_rejected_and_large_finite_chart_renders(self):
        chart = {
            "unit": "items",
            "source": "Source",
            "values": [{"label": "A", "value": 10**500}],
        }
        with self.assertRaises(IssueError):
            validate_item({**story(), "chart": chart}, ".")
        chart["values"][0]["value"] = 1e308
        validate_item({**story(), "chart": chart}, ".")
        if "Label" not in pdfmetrics.getRegisteredFontNames():
            pdfmetrics.registerFont(Font("Label", "Helvetica", "WinAnsiEncoding"))
        buffer = io.BytesIO()
        canvas = Canvas(buffer)
        Bars(chart, 174).drawOn(canvas, 0, 0)
        canvas.save()
        self.assertTrue(buffer.getvalue().startswith(b"%PDF"))

    def test_every_present_timestamp_is_checked(self):
        for scope, field in (
            ("item", "event_at"),
            ("item", "due_at"),
            ("source", "published_at"),
            ("source", "observed_at"),
        ):
            for value in (None, 123, "not-a-date", "2026-12-06T10:00:00"):
                item = story()
                target = item if scope == "item" else item["source"]
                target[field] = value
                with self.subTest(field=field, value=value), self.assertRaises(
                    IssueError
                ):
                    validate_item(item, ".")

    def test_bad_optional_field_does_not_discard_another_valid_story(self):
        good = story()
        bad = copy.deepcopy(good)
        bad.update(id="bad", page=None)
        selected, rejected = select_items(
            [bad, good],
            {"id": "reader", "sections": {"ai": {}}, "max_age_hours": 48},
            datetime(2026, 12, 6, 12, tzinfo=timezone.utc),
        )
        self.assertEqual([item["id"] for item in selected], ["valid"])
        self.assertEqual(rejected[0]["id"], "bad")
        self.assertIn("invalid item", rejected[0]["reason"])


if __name__ == "__main__":
    unittest.main()
