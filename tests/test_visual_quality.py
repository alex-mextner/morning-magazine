import hashlib
import io
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from PIL import Image, ImageDraw

from morning_magazine import visual_quality
from morning_magazine.content import IssueError


BASELINE_SHA = "18475f6b832e2d6496602f9db96fa184663cae1c982cccf4ba636c409f041c11"


def newspaper(right_fraction=1.0, left_fraction=1.0, rule=False):
    image = Image.new("RGB", (700, 993), "white")
    draw = ImageDraw.Draw(image)
    draw.line((47, 166, 653, 166), fill="#0055e8", width=3)
    for (x0, x1), fraction in zip(((47, 338), (362, 653)), (left_fraction, right_fraction)):
        bottom = 190 + round((927 - 190) * fraction)
        if rule:
            draw.line((x0 + 4, 192, x0 + 4, 922), fill="black", width=2)
        else:
            for y in range(194, bottom - 10, 18):
                draw.rectangle((x0 + 3, y, x1 - 15, y + 7), fill="#18232c")
    stream = io.BytesIO()
    image.save(stream, "PNG")
    return stream.getvalue()


class DensityTests(unittest.TestCase):
    def test_normal_margins_gutter_and_line_spacing_are_excluded(self):
        result = visual_quality.inspect_image(newspaper())
        self.assertEqual(result["verdict"], "pass")
        self.assertTrue(all(column["occupancy"] > 0.9 for column in result["pages"][0]["columns"]))

    def test_dense_left_column_cannot_hide_the_observed_right_column_void(self):
        result = visual_quality.inspect_image(newspaper(right_fraction=0.35))
        page = result["pages"][0]
        self.assertEqual(result["verdict"], "block")
        self.assertGreater(page["columns"][0]["occupancy"], 0.9)
        self.assertGreater(page["columns"][1]["largest_empty_height_fraction"], 0.6)

    def test_empty_one_column_and_empty_both_columns_block(self):
        for left in (0.0, 1.0):
            with self.subTest(left=left):
                result = visual_quality.inspect_image(newspaper(right_fraction=0.0, left_fraction=left))
                self.assertEqual(result["verdict"], "block")
                self.assertEqual(result["pages"][0]["columns"][1]["occupancy"], 0)

    def test_vertical_rule_does_not_count_as_content(self):
        self.assertEqual(visual_quality.inspect_image(newspaper(rule=True))["verdict"], "block")

    def test_evidence_contains_metrics_and_private_unannotated_raster(self):
        with tempfile.TemporaryDirectory() as folder:
            result = visual_quality.inspect_image(newspaper(right_fraction=0.35), folder)
            saved = json.loads((Path(folder) / "density.json").read_text())
            self.assertEqual(saved, result)
            for name in ("density.json", "page-1.png", "page-1-density.png"):
                self.assertEqual((Path(folder) / name).stat().st_mode & 0o777, 0o600)
            replay = visual_quality.inspect_image((Path(folder) / "page-1.png").read_bytes())
            self.assertEqual(replay["pages"][0]["columns"], result["pages"][0]["columns"])

    def test_missing_dependency_and_incomplete_page_never_pass(self):
        with patch("morning_magazine.visual_quality._libraries", side_effect=IssueError("OpenCV missing")):
            with self.assertRaises(IssueError):
                visual_quality.inspect_image(newspaper())
        stream = io.BytesIO()
        Image.new("RGB", (700, 993), "white").save(stream, "PNG")
        with self.assertRaisesRegex(IssueError, "header"):
            visual_quality.inspect_image(stream.getvalue())

    def test_malformed_pdf_blocks_with_an_explicit_error(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "broken.pdf"
            path.write_bytes(b"not a PDF")
            with self.assertRaisesRegex(IssueError, "rasterization"):
                visual_quality.inspect_pdf(path)

    @unittest.skipUnless(os.environ.get("MORNING_VISUAL_BASELINE_PDF"), "private original PDF is supplied separately")
    def test_exact_reported_december_8_pdf_is_a_negative_control(self):
        path = Path(os.environ["MORNING_VISUAL_BASELINE_PDF"])
        self.assertEqual(hashlib.sha256(path.read_bytes()).hexdigest(), BASELINE_SHA)
        result = visual_quality.inspect_pdf(path)
        right = result["pages"][0]["columns"][1]
        self.assertEqual(result["verdict"], "block")
        self.assertLess(right["occupancy"], 0.4)
        self.assertGreater(right["largest_empty_height_fraction"], 0.6)


if __name__ == "__main__":
    unittest.main()
