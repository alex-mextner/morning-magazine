import re
import tempfile
import unittest
from pathlib import Path

from PIL import Image
from pypdf import PdfReader
from reportlab.platypus import Paragraph

from morning_magazine import layout, visual_quality
from morning_magazine.content import load_json


ROOT = Path(__file__).resolve().parents[1]


def article(identity, body, **extra):
    return {
        "id": identity, "category": "ai", "audience": "public",
        "title": "Проверенный материал " + identity, "body": body,
        "source": {"author": "Редакция", "url": "https://example.org/" + identity,
                   "published_at": "2026-12-07T12:00:00Z"},
        **extra,
    }


class ContinuousLayoutTests(unittest.TestCase):
    def setUp(self):
        self.profile = load_json(ROOT / "profiles/ultra.json")

    def test_text_crosses_page_boundaries_and_date_is_only_on_cover(self):
        body = " ".join(f"В сообщении {n} проверены сведения об изменении маршрута."
                        for n in range(95))
        item = article("long", body)
        with tempfile.TemporaryDirectory() as folder:
            output = Path(folder) / "reader.pdf"
            receipt = layout.render_preview([item], self.profile, "2026-12-08", output, folder)
            pages = PdfReader(output).pages
            text = "\n".join(page.extract_text() for page in pages)
            body_text = re.sub(r"(?m)^(?:Morning Magazine|0[1-9])\s*$", "", text)
            compact = "".join(body_text.split())
            self.assertGreater(len(pages), 1)
            self.assertEqual(receipt["body_pt"], 9.7)
            self.assertEqual(text.count("8 декабря 2026"), 1)
            for n in range(95):
                self.assertIn(f"Всообщении{n}проверены", compact)
            for junk in ("2026-12-08", "2026-12-07", "ПЕРСОНАЛЬНАЯ ГАЗЕТА",
                         "один лист", "четыре полосы", "Источники указаны"):
                self.assertNotIn(junk, text)
            self.assertTrue(all(page.extract_text().count("В сообщении") for page in pages))

    def test_preview_ignores_page_hints_without_blank_padding(self):
        item = article("short", "Заметка содержит проверенные сведения.", page=4)
        with tempfile.TemporaryDirectory() as folder:
            output = Path(folder) / "reader.pdf"
            receipt = layout.render_preview([item], self.profile, "2026-12-08", output, folder)
            self.assertEqual(receipt["pages"], 1)
            self.assertFalse(receipt["print_ready"])
            self.assertEqual(visual_quality.inspect_pdf(output, expected_pages=None)["verdict"], "block")

    def test_unchecked_draft_has_a_visible_warning_but_validated_preview_does_not(self):
        item = article("short", "Заметка содержит сведения для проверки.")
        warning = "Черновик — текст не проверен"
        with tempfile.TemporaryDirectory() as folder:
            output = Path(folder) / "reader.pdf"
            layout.render([item], self.profile, "2026-12-08", output, folder, draft=True)
            for page in PdfReader(output).pages:
                self.assertIn(warning, page.extract_text())
            receipt = layout.render_preview([item], self.profile, "2026-12-08", output, folder)
            self.assertFalse(receipt["print_ready"])
            for page in PdfReader(output).pages:
                self.assertNotIn(warning, page.extract_text())

    def test_pdf_source_annotations_and_attribution_prefer_the_article_permalink(self):
        item = article("permalink", "Заметка с отдельной ссылкой на материал.")
        item["source"].update(
            url="https://directory.example.org/2026/",
            permalink="https://publisher.example.net/2026/#app",
        )
        fallback = article("fallback", "Заметка с обычной ссылкой на источник.")
        with tempfile.TemporaryDirectory() as folder:
            output = Path(folder) / "reader.pdf"
            layout.render_preview([item, fallback], self.profile, "2026-12-08", output, folder)
            pages = PdfReader(output).pages
            text = "\n".join(page.extract_text() for page in pages)
            links = {
                str(annotation.get_object()["/A"]["/URI"])
                for page in pages for annotation in page.get("/Annots", [])
            }
            self.assertEqual(links, {item["source"]["permalink"], fallback["source"]["url"]})
            self.assertIn("publisher.example.net", text)
            self.assertNotIn("directory.example.org", text)

    def test_invalid_optional_permalink_cannot_enter_pdf_annotations(self):
        item = article("bad-link", "Заметка для проверки ссылки.")
        item["source"]["permalink"] = "/relative/article"
        with tempfile.TemporaryDirectory() as folder:
            with self.assertRaisesRegex(layout.IssueError, "Source link"):
                layout.render_preview([item], self.profile, "2026-12-08", Path(folder) / "reader.pdf", folder)

    def test_print_format_does_not_hide_insufficient_content(self):
        with tempfile.TemporaryDirectory() as folder:
            output = Path(folder) / "reader.pdf"
            layout.render([article("short", "Короткая заметка.")], self.profile,
                          "2026-12-08", output, folder)
            self.assertEqual(len(PdfReader(output).pages), 4)
            result = visual_quality.inspect_pdf(output)
            self.assertEqual(result["verdict"], "block")
            self.assertEqual(result["pages"][-1]["columns"][0]["occupancy"], 0)

    def test_image_can_follow_copy_and_identical_adjacent_credit_is_combined(self):
        with tempfile.TemporaryDirectory() as folder:
            Image.new("RGB", (200, 200), "gray").save(Path(folder) / "image.png")
            item = article("image", "Подтверждённые сведения. " * 12, image={
                "path": "image.png", "credit": "Редакция", "rights": "Own test asset",
            })
            layout.register_fonts(self.profile)
            flow = layout.blocks(item, 174, folder, self.profile)
            arranged = layout.compact_flow(flow, 174, 110)
            self.assertLess(layout.minimum_start(arranged, 174), layout.minimum_start(flow, 174))
            credits = [block.getPlainText() for block in arranged
                       if isinstance(block, Paragraph) and block.style.name == "credit"]
            self.assertEqual(credits, ["Редакция · example.org"])
            copy = "".join(block.getPlainText() for block in arranged
                           if isinstance(block, Paragraph) and block.style.name == "body")
            self.assertEqual(copy.strip(), item["body"].strip())

    def test_short_lead_cannot_leave_its_headline_alone_at_column_end(self):
        layout.register_fonts(self.profile)
        flow = layout.blocks(article("short", "Проверенная короткая заметка."),
                             174, ".", self.profile)
        required = layout.measure(flow, 174)
        pieces = layout.flow_slots(flow, 174, [(0, required - 15), (1, 490)])
        self.assertEqual([slot for slot, _flow, _height in pieces], [1])

    def test_column_end_does_not_reserve_a_separator_after_the_source(self):
        layout.register_fonts(self.profile)
        flow = layout.blocks(article("short", "Проверенная короткая заметка."),
                             174, ".", self.profile)
        capacity = layout.measure(flow[:-1], 174)
        pieces = layout.flow_slots(flow, 174, [(0, capacity), (1, 490)])
        self.assertEqual([slot for slot, _flow, _height in pieces], [0])

    def test_all_occupied_pages_balance_without_changing_copy_or_font_size(self):
        # Public geometry regression: uneven headlines and source lengths used to
        # leave a 25% middle-page hole and underfill the final page.
        line_counts = [(3, 18, 2), (3, 17, 1), (3, 18, 1), (4, 17, 2),
                       (4, 19, 2), (3, 16, 1), (4, 14, 1), (3, 16, 1)]
        items = []
        for index, (headline, body, source) in enumerate(line_counts):
            item = article(str(index), "\n".join(["Проверенные сведения."] * body),
                           title="\n".join([f"Заметка {index}"] * headline))
            item["source"]["author"] = "\n".join(["Редакция"] * source)
            items.append(item)
        with tempfile.TemporaryDirectory() as folder:
            output = Path(folder) / "reader.pdf"
            receipt = layout.render_preview(items, self.profile, "2026-12-08", output, folder)
            self.assertEqual(receipt["pages"], 3)
            self.assertEqual(receipt["body_pt"], 9.7)
            self.assertFalse(receipt["print_ready"])
            self.assertEqual(visual_quality.inspect_pdf(output, expected_pages=None)["verdict"], "pass")


if __name__ == "__main__":
    unittest.main()
