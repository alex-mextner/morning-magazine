"""Deterministic 4-page A5 layout and single-sheet A4 imposition."""

from pathlib import Path
from urllib.parse import urlsplit
from xml.sax.saxutils import escape

from pypdf import PdfReader, PdfWriter, Transformation
from reportlab.lib import colors
from reportlab.lib.pagesizes import A4, A5, landscape
from reportlab.lib.styles import ParagraphStyle
from reportlab.lib.units import mm
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.ttfonts import TTFont
from reportlab.pdfgen import canvas
from reportlab.platypus import Flowable, Image, Paragraph, Spacer

from .content import (
    IssueError,
    balanced_items,
    budget_rejection,
    item_pool,
    rejected_item,
    validate_cover_meme,
)

INK = colors.HexColor("#18232c")
BLUE = colors.HexColor("#0055e8")
ORANGE = colors.HexColor("#ed4615")


class LayoutOverflow(IssueError):
    pass


def register_fonts(profile):
    directory = Path(profile.get("font_dir", "/usr/share/fonts/truetype/dejavu"))
    variants = {
        "Body": "DejaVuSerif.ttf",
        "Head": "DejaVuSerif-Bold.ttf",
        "Quote": "DejaVuSerif-Italic.ttf",
        "Label": "DejaVuSans.ttf",
        "LabelBold": "DejaVuSans-Bold.ttf",
    }
    for name, filename in variants.items():
        path = directory / filename
        if not path.is_file():
            raise IssueError(f"Required Cyrillic font is missing: {path}")
        pdfmetrics.registerFont(TTFont(name, str(path)))
    pdfmetrics.registerFontFamily(
        "Body", normal="Body", bold="Head", italic="Quote", boldItalic="Head"
    )


class Bars(Flowable):
    def __init__(self, chart, width):
        super().__init__()
        self.chart, self.width = chart, width
        self.height = (len(chart["values"]) * 11 + 7) * mm

    def draw(self):
        c, maximum = self.canv, max(x["value"] for x in self.chart["values"]) or 1
        y = self.height - 3 * mm
        c.setFont("Label", 7.3)
        c.setFillColor(INK)
        c.drawString(0, y, self.chart["unit"])
        for entry in self.chart["values"]:
            y -= 10 * mm
            c.setFont("Label", 8)
            c.drawString(0, y + 4 * mm, str(entry["label"])[:35])
            c.drawRightString(self.width, y + 4 * mm, f"{entry['value']:g}")
            c.setFillColor(BLUE)
            c.rect(
                0, y, self.width * (entry["value"] / maximum), 2 * mm, fill=1, stroke=0
            )
            c.setFillColor(INK)


def blocks(item, width, assets_root, profile):
    body_size = max(9.5, float(profile.get("body_pt", 9.7)))
    styles = {
        "label": ParagraphStyle(
            "label",
            fontName="LabelBold",
            fontSize=7.3,
            leading=9.3,
            textColor=BLUE,
            spaceAfter=3,
        ),
        "head": ParagraphStyle(
            "head",
            fontName="Head",
            fontSize=14.2,
            leading=16.3,
            textColor=INK,
            spaceAfter=5,
        ),
        "body": ParagraphStyle(
            "body",
            fontName="Body",
            fontSize=body_size,
            leading=body_size * 1.3,
            textColor=INK,
            spaceAfter=5,
            allowWidows=0,
            allowOrphans=0,
        ),
        "quote": ParagraphStyle(
            "quote",
            fontName="Quote",
            fontSize=body_size,
            leading=body_size * 1.3,
            textColor=BLUE,
            spaceBefore=4,
            spaceAfter=6,
            leftIndent=4,
        ),
        "credit": ParagraphStyle(
            "credit",
            fontName="Label",
            fontSize=7,
            leading=9,
            textColor=colors.HexColor("#454c55"),
            spaceAfter=4,
        ),
    }
    text = lambda value, style: Paragraph(
        escape(str(value)).replace("\n", "<br/>"), styles[style]
    )
    label = (
        profile.get("sections", {})
        .get(item["category"], {})
        .get("label", item["category"])
    )
    result = [] if item["category"] == "meme" else [text(label.upper(), "label")]
    result.append(text(item["title"], "head"))
    if item.get("image"):
        spec = item["image"]
        picture = Image(str((Path(assets_root) / spec["path"]).resolve()))
        scale = min(width / picture.imageWidth, 48 * mm / picture.imageHeight)
        picture.drawWidth, picture.drawHeight = (
            picture.imageWidth * scale,
            picture.imageHeight * scale,
        )
        picture.hAlign = "LEFT"
        result.extend([picture, Spacer(1, 2 * mm), text(spec["credit"], "credit")])
    result.extend(
        text(paragraph, "body")
        for paragraph in item["body"].split("\n\n")
        if paragraph.strip()
    )
    if item.get("quote"):
        result.append(text("«" + item["quote"] + "»", "quote"))
    if item.get("chart"):
        result.extend(
            [Bars(item["chart"], width), text(item["chart"]["source"], "credit")]
        )
    source = item["source"]
    date = (source.get("published_at") or source.get("observed_at") or "")[:10]
    attribution = (
        f"{source['author']} · {urlsplit(source['url']).netloc} {date}".strip()
    )
    result.extend([text(attribution, "credit"), Spacer(1, 5 * mm)])
    return result


def measure(flowables, width):
    return sum(
        f.wrap(width, 10000)[1]
        + getattr(f, "spaceBefore", 0)
        + getattr(f, "spaceAfter", 0)
        for f in flowables
    )


def text_glyphs(value, font, field):
    glyphs = pdfmetrics.getFont(font).face.charToGlyph
    missing = sorted(
        {char for char in str(value) if not char.isspace() and ord(char) not in glyphs}
    )
    if missing:
        raise IssueError(
            f"Unsupported print characters in {field}: "
            + " ".join(f"U+{ord(c):04X}" for c in missing)
        )


def item_text_fields(item, profile, include_copy):
    if include_copy:
        yield "title", "Head", item["title"]
        yield "body", "Body", item["body"]
    yield "quote", "Quote", item.get("quote", "")
    yield "source.author", "Label", item["source"]["author"]
    yield "source.host", "Label", urlsplit(item["source"]["url"]).netloc
    label = (
        profile.get("sections", {})
        .get(item["category"], {})
        .get("label", item["category"])
    )
    yield "section", "LabelBold", str(label).upper()
    if item.get("image"):
        yield "image.credit", "Label", item["image"]["credit"]
    if item.get("chart"):
        for name in ("unit", "source"):
            yield "chart." + name, "Label", item["chart"][name]
        for index, entry in enumerate(item["chart"]["values"]):
            yield f"chart.values[{index}].label", "Label", str(entry["label"])[:35]


def check_glyphs(items, profile=None, include_copy=True):
    profile = profile or {}
    text_glyphs(profile.get("title", "Morning Magazine"), "Head", "profile.title")
    for item in items:
        for field, font, value in item_text_fields(item, profile, include_copy):
            text_glyphs(value, font, f"{item['id']}:{field}")


def check_pdf(output, items):
    reader = PdfReader(output)
    if len(reader.pages) != 4:
        raise IssueError("Reader PDF must contain exactly four A5 pages")
    extracted = " ".join((p.extract_text() or "") for p in reader.pages)
    for item in items:
        for key in ("title", "body", "quote"):
            original = item.get(key, "")
            if "".join(original.split()) not in "".join(extracted.split()):
                raise IssueError(f"PDF lost text from {item['id']}:{key}")


def page_header(c, page, profile, date, draft, width, height, margin):
    c.setFillColor(INK)
    if page == 0:
        c.setFont("LabelBold", 8)
        c.drawString(
            margin,
            height - 12 * mm,
            "ПЕРСОНАЛЬНАЯ ГАЗЕТА" if not draft else "ДЕМОНСТРАЦИОННЫЙ МАКЕТ",
        )
        c.setFont("Head", 22)
        c.drawString(margin, height - 24 * mm, profile.get("title", "Morning Magazine"))
        c.setFont("Label", 8)
        c.drawString(margin, height - 31 * mm, date + " · один лист · четыре полосы")
        rule_y = height - 35 * mm
    else:
        c.setFont("Head", 12)
        c.drawString(margin, height - 13 * mm, profile.get("title", "Morning Magazine"))
        c.setFont("Label", 8)
        c.drawRightString(width - margin, height - 13 * mm, date)
        rule_y = height - 18 * mm
    c.setStrokeColor(BLUE)
    c.setLineWidth(1.6)
    c.line(margin, rule_y, width - margin, rule_y)
    c.setStrokeColor(colors.HexColor("#b9c0c8"))
    c.setLineWidth(0.35)


def draw_column(c, stories, x, y, column):
    for item, flow in stories:
        start_y = y
        for f in flow:
            y -= getattr(f, "spaceBefore", 0)
            _, h = f.wrap(column, y - 14 * mm)
            y -= h
            f.drawOn(c, x, y)
            y -= getattr(f, "spaceAfter", 0)
        c.linkURL(
            item["source"]["url"], (x, max(y, 14 * mm), x + column, start_y), relative=0
        )


def take_column(remaining, width, capacity):
    column, used = [], 0.0
    while remaining:
        block = remaining[0]
        before = getattr(block, "spaceBefore", 0)
        after = getattr(block, "spaceAfter", 0)
        height = block.wrap(width, 10000)[1]
        available = capacity - used - before - after
        if height <= available + 0.01:
            column.append(remaining.pop(0))
            used += before + height + after
            continue
        if isinstance(block, Paragraph) and block.style.name in ("body", "quote"):
            parts = block.split(width, max(0, available))
            if len(parts) >= 2:
                column.append(parts[0])
                used += measure(parts[:1], width)
                remaining[0:1] = parts[1:]
        break
    return column, used


def split_columns(flow, width, capacity):
    """Continue complete paragraphs within one page; images and titles stay whole."""
    remaining = list(flow)
    results = [take_column(remaining, width, capacity) for _ in range(2)]
    columns, heights = map(list, zip(*results))
    return (columns, heights) if not remaining and all(columns) else None


def place_story(item, flow, needed, preferred, pages, used, capacity, width):
    order = (
        [0]
        if item["category"] == "meme"
        else list(range(preferred, 4)) + list(range(preferred))
    )
    for page in order:
        col = min(range(2), key=lambda n: used[page][n])
        if used[page][col] + needed <= capacity[page]:
            pages[page][col].append((item, flow))
            used[page][col] += needed
            return
        if not any(used[page]) and item["category"] != "meme":
            divided = split_columns(flow, width, capacity[page])
            if divided:
                columns, heights = divided
                for col in range(2):
                    pages[page][col].append((item, columns[col]))
                    used[page][col] = heights[col]
                return
    raise LayoutOverflow(
        f"Layout overflow: {item['id']}; edit or defer the story, font size is never reduced"
    )


def plan(items, profile, assets_root):
    register_fonts(profile)
    check_glyphs(items, profile)
    width, height = A5
    margin, gap = 10 * mm, 5 * mm
    column = (width - 2 * margin - gap) / 2
    top = [height - 42 * mm] + [height - 25 * mm] * 3
    capacity = [y - 14 * mm for y in top]
    pages = [[[], []] for _ in range(4)]
    used = [[0.0, 0.0] for _ in range(4)]
    ordered = sorted(items, key=lambda item: item["category"] != "meme")
    for index, item in enumerate(ordered):
        validate_cover_meme(item)
        preferred = int(item.get("page", index * 4 // max(1, len(items)) + 1)) - 1
        if not 0 <= preferred < 4:
            raise IssueError("page must be 1 through 4")
        flow = blocks(item, column, assets_root, profile)
        needed = measure(flow, column)
        place_story(item, flow, needed, preferred, pages, used, capacity, column)
    return pages, used, top, column, margin, gap


def fit_items(items, profile, assets_root):
    """Defer whole stories before linting, without clipping or rewriting their copy."""
    selected, rejected = [], []
    for item in balanced_items(items, profile):
        reason = budget_rejection(item, selected, profile)
        if reason:
            rejected.append(rejected_item(item, reason))
            continue
        try:
            plan(selected + [item], profile, assets_root)
        except LayoutOverflow:
            rejected.append(
                rejected_item(item, "layout space budget: complete story deferred")
            )
        else:
            selected.append(item)
    return selected, rejected


def placement_receipt(pages, column, profile):
    coverage = {}
    placements = []
    for page, columns in enumerate(pages):
        for col, stories in enumerate(columns):
            for item, flow in stories:
                height_used = measure(flow, column)
                pool = (
                    "cover" if item["category"] == "meme" else item_pool(item, profile)
                )
                coverage[pool] = coverage.get(pool, 0) + height_used
                placements.append(
                    {
                        "id": item["id"],
                        "page": page + 1,
                        "column": col + 1,
                        "height_points": round(height_used, 2),
                    }
                )
    total = sum(coverage.values()) or 1
    return placements, {
        pool: round(points / total * 100, 1) for pool, points in coverage.items()
    }


def render(items, profile, date, output, assets_root, draft=False):
    pages, used, top, column, margin, gap = plan(items, profile, assets_root)
    width, height = A5
    output = Path(output)
    c = canvas.Canvas(str(output), pagesize=A5, invariant=1, pageCompression=1)
    c.setTitle(f"{profile.get('title', 'Morning Magazine')} · {date}")
    c.setAuthor("Morning Magazine")
    for page in range(4):
        page_header(c, page, profile, date, draft, width, height, margin)
        if pages[page][0] and pages[page][1]:
            c.line(
                width / 2,
                top[page],
                width / 2,
                max(14 * mm, top[page] - max(used[page])),
            )
        for col in range(2):
            x, y = margin + col * (column + gap), top[page]
            draw_column(c, pages[page][col], x, y, column)
        c.setFont("Label", 6.8)
        c.setFillColor(INK)
        c.drawString(
            margin,
            8 * mm,
            ("МАКЕТ · НЕ ДЛЯ АВТОПЕЧАТИ" if draft else "Источники указаны у заметок."),
        )
        c.setFont("LabelBold", 8)
        c.drawRightString(width - margin, 8 * mm, f"{page + 1:02d}")
        c.showPage()
    c.save()
    check_pdf(output, items)
    placements, coverage = placement_receipt(pages, column, profile)
    return {
        "pages": 4,
        "body_pt": max(9.5, float(profile.get("body_pt", 9.7))),
        "columns": 2,
        "used_points": used,
        "placements": placements,
        "topic_area_percent": coverage,
    }


def impose(reader_path, output_path):
    reader, writer = PdfReader(reader_path), PdfWriter()
    if len(reader.pages) != 4:
        raise IssueError("Only four-page editions can form a one-sheet booklet")
    width, height = landscape(A4)
    for left, right in ((3, 0), (1, 2)):
        page = writer.add_blank_page(width=width, height=height)
        # A5 is 148 mm; half A4 is 148.5 mm. Centre without scaling.
        for source_index, x in ((left, 0.25 * mm), (right, width / 2 + 0.25 * mm)):
            page.merge_transformed_page(
                reader.pages[source_index], Transformation().translate(tx=x, ty=0)
            )
    writer.add_metadata(
        {
            "/Title": "Morning Magazine · A4 booklet (4|1, 2|3)",
            "/Subject": "Duplex short-edge, A4 landscape, actual size",
        }
    )
    with open(output_path, "wb") as stream:
        writer.write(stream)
