"""OpenCV checks for empty newspaper columns, with private raster evidence."""

import argparse
import hashlib
import json
import os
import sys
import tempfile
from pathlib import Path

from .content import IssueError


MAX_INPUT_BYTES = 20_000_000
MAX_PIXELS = 24_000_000
DPI = 120
THRESHOLDS = {
    "minimum_column_occupancy": 0.70,
    "maximum_empty_height_fraction": 0.22,
    "maximum_column_imbalance": 0.25,
}


def _libraries():
    try:
        import cv2
        import numpy
    except ImportError as exc:
        raise IssueError("Visual verification requires OpenCV and NumPy") from exc
    return cv2, numpy


def _private_write(path, data):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as stream:
            temporary = Path(stream.name)
            stream.write(data)
        os.replace(temporary, path)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def _header_end(image, numpy):
    """Find the newspaper's full-width blue rule, not a text-dependent crop."""
    height, width = image.shape[:2]
    b, g, r = [image[:, :, i].astype("int16") for i in range(3)]
    blue = (b > 130) & (b > r * 1.4) & (b > g * 1.25)
    rows = numpy.flatnonzero(blue.sum(axis=1) > width * 0.70)
    rows = rows[(rows > height * 0.03) & (rows < height * 0.25)]
    if not len(rows):
        raise IssueError("Newspaper header rule was not found; use a full page raster")
    first = int(rows[0])
    contiguous = rows[rows <= first + max(3, int(height / 210))]
    return int(contiguous[-1])


def _column(gray, box, cv2, numpy, scale):
    x0, y0, x1, y1 = box
    crop = gray[y0:y1, x0:x1]
    height, width = crop.shape
    ink = crop < 235
    # A narrow rule or column divider is not a line of typeset content.
    active = (ink.sum(axis=1) >= max(3, width * 0.04)).astype("uint8")
    kernel = cv2.getStructuringElement(cv2.MORPH_RECT, (1, max(1, round(4 * scale))))
    active = cv2.morphologyEx(
        active[:, None], cv2.MORPH_CLOSE, kernel, borderType=cv2.BORDER_REPLICATE
    )[:, 0]
    count, _labels, stats, _centres = cv2.connectedComponentsWithStats(
        (1 - active)[:, None], connectivity=8
    )
    empty = sorted(
        [(int(stats[i, cv2.CC_STAT_TOP]), int(stats[i, cv2.CC_STAT_HEIGHT]))
         for i in range(1, count)], key=lambda pair: pair[1], reverse=True
    )
    return {
        "box": list(box),
        "occupancy": round(float(numpy.mean(active)), 4),
        "ink_fraction": round(float(numpy.mean(ink)), 4),
        "largest_empty_height_fraction": round(empty[0][1] / height, 4) if empty else 0,
        "empty_boxes": [[x0, y0 + top, x1, y0 + top + size]
                        for top, size in empty if size >= 5 * scale],
    }


def _page(image, label):
    cv2, numpy = _libraries()
    height, width = image.shape[:2]
    if height < 420 or not 0.68 <= width / height <= 0.73:
        raise IssueError("Density verification expects a full portrait A5 page")
    scale = height / 210
    top = _header_end(image, numpy) + round(5 * scale)
    bottom = height - round(14 * scale)
    margin, gutter = round(10 * scale), round(2.5 * scale)
    middle = width // 2
    gray = cv2.cvtColor(image, cv2.COLOR_BGR2GRAY)
    boxes = [(margin, top, middle - gutter, bottom),
             (middle + gutter, top, width - margin, bottom)]
    columns = [_column(gray, box, cv2, numpy, scale) for box in boxes]
    findings = []
    for index, column in enumerate(columns, 1):
        if column["occupancy"] < THRESHOLDS["minimum_column_occupancy"]:
            findings.append(f"column {index}: only {column['occupancy']:.1%} occupied")
        if column["largest_empty_height_fraction"] > THRESHOLDS["maximum_empty_height_fraction"]:
            findings.append(f"column {index}: empty block spans "
                            f"{column['largest_empty_height_fraction']:.1%} of content height")
    imbalance = abs(columns[0]["occupancy"] - columns[1]["occupancy"])
    if imbalance > THRESHOLDS["maximum_column_imbalance"]:
        findings.append(f"column occupancy differs by {imbalance:.1%}")
    return {"page": label, "verdict": "block" if findings else "pass",
            "pixel_size": [width, height], "columns": columns, "findings": findings}


def _overlay(image, page):
    cv2, _numpy = _libraries()
    result = image.copy()
    for column in page["columns"]:
        x0, y0, x1, y1 = column["box"]
        cv2.rectangle(result, (x0, y0), (x1, y1), (40, 170, 40), 2)
        for a, b, c, d in column["empty_boxes"]:
            cv2.rectangle(result, (a, b), (c, d), (20, 20, 230), 2)
    ok, data = cv2.imencode(".png", result)
    if not ok:
        raise IssueError("Cannot encode visual verification overlay")
    return data.tobytes()


def _report(pages, source_hash, engine):
    return {"schema": "morning-visual@1", "complete": True,
            "verdict": "pass" if all(p["verdict"] == "pass" for p in pages) else "block",
            "engine": engine, "source_sha256": source_hash,
            "thresholds": dict(THRESHOLDS), "pages": pages}


def inspect_image(data, output_dir=None):
    cv2, numpy = _libraries()
    if not data or len(data) > MAX_INPUT_BYTES:
        raise IssueError("Visual raster must be nonempty and at most 20 MB")
    from PIL import Image
    from io import BytesIO

    with Image.open(BytesIO(data)) as probe:
        if probe.width * probe.height > MAX_PIXELS:
            raise IssueError("Visual raster is too large")
    image = cv2.imdecode(numpy.frombuffer(data, dtype="uint8"), cv2.IMREAD_COLOR)
    if image is None:
        raise IssueError("Cannot decode visual raster")
    height, width = image.shape[:2]
    rasters = [image[:, :width // 2], image[:, width // 2:]] if 1.36 <= width / height <= 1.46 else [image]
    pages = [_page(raster, i) for i, raster in enumerate(rasters, 1)]
    result = _report(pages, hashlib.sha256(data).hexdigest(), "OpenCV " + cv2.__version__)
    _save_evidence(result, rasters, output_dir)
    return result


def _save_evidence(result, rasters, output_dir):
    if output_dir is None:
        return
    destination = Path(output_dir)
    for page, raster in zip(result["pages"], rasters):
        name = f"page-{page['page']}-density.png"
        _private_write(destination / name, _overlay(raster, page))
        page["overlay"] = str(destination / name)
        cv2, _numpy = _libraries()
        ok, data = cv2.imencode(".png", raster)
        if not ok:
            raise IssueError("Cannot encode visual verification raster")
        original = destination / f"page-{page['page']}.png"
        _private_write(original, data.tobytes())
        page["raster"] = str(original)
    _private_write(destination / "density.json", json.dumps(result, indent=2).encode())


def _raster_page(document, index, cv2, numpy):
    page = document[index]
    try:
        width, height = page.get_size()
        if abs(width - 148 / 25.4 * 72) > 1 or abs(height - 210 / 25.4 * 72) > 1:
            raise IssueError("Visual PDF verification requires portrait A5 pages")
        bitmap = page.render(scale=DPI / 72)
        try:
            return cv2.cvtColor(numpy.array(bitmap.to_pil().convert("RGB")), cv2.COLOR_RGB2BGR)
        finally:
            bitmap.close()
    finally:
        page.close()


def inspect_pdf(reader_path, output_dir=None, expected_pages=4):
    cv2, numpy = _libraries()
    try:
        import pypdfium2 as pdfium
    except ImportError as exc:
        raise IssueError("Visual PDF verification requires pypdfium2") from exc
    with Path(reader_path).open("rb") as stream:
        data = stream.read(MAX_INPUT_BYTES + 1)
    if not data or len(data) > MAX_INPUT_BYTES:
        raise IssueError("Visual PDF must be nonempty and at most 20 MB")
    rasters, pages = [], []
    try:
        with pdfium.PdfDocument(data) as document:
            count = len(document)
            if not 1 <= count <= 32 or (expected_pages is not None and count != expected_pages):
                raise IssueError("Unexpected page count for visual verification")
            for index in range(count):
                image = _raster_page(document, index, cv2, numpy)
                rasters.append(image)
                pages.append(_page(image, index + 1))
    except pdfium.PdfiumError as exc:
        raise IssueError("PDF rasterization could not complete") from exc
    result = _report(pages, hashlib.sha256(data).hexdigest(), "OpenCV " + cv2.__version__)
    _save_evidence(result, rasters, output_dir)
    return result


def main(argv=None):
    parser = argparse.ArgumentParser(description="Check newspaper column density with OpenCV")
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument("--stdin", action="store_true")
    source.add_argument("--image")
    source.add_argument("--pdf")
    parser.add_argument("--output-dir")
    parser.add_argument("--preview", action="store_true")
    args = parser.parse_args(argv)
    try:
        if args.pdf:
            result = inspect_pdf(args.pdf, args.output_dir, None if args.preview else 4)
        else:
            if args.stdin:
                data = sys.stdin.buffer.read(MAX_INPUT_BYTES + 1)
            else:
                with Path(args.image).open("rb") as stream:
                    data = stream.read(MAX_INPUT_BYTES + 1)
            result = inspect_image(data, args.output_dir)
        print(json.dumps(result))
        return 0 if result["verdict"] == "pass" else 2
    except (IssueError, OSError, ValueError) as exc:
        print(json.dumps({"schema": "morning-visual@1", "complete": False,
                          "verdict": "block", "error": str(exc)}))
        return 3


if __name__ == "__main__":
    raise SystemExit(main())
