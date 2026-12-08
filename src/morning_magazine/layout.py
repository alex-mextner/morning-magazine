"""Continuous A5 newspaper columns and separately gated A4 imposition."""

from datetime import date as calendar_date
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
MONTHS = ("января", "февраля", "марта", "апреля", "мая", "июня", "июля",
          "августа", "сентября", "октября", "ноября", "декабря")


class LayoutOverflow(IssueError):
    pass


def human_date(value):
    try:
        parsed = calendar_date.fromisoformat(str(value)[:10])
    except ValueError as exc:
        raise IssueError("Issue date must be a valid calendar date") from exc
    return f"{parsed.day} {MONTHS[parsed.month - 1]} {parsed.year}"


def source_link(source):
    value = source.get("permalink", source["url"])
    if not isinstance(value, str) or len(value) > 4096:
        raise IssueError("Source link must be an absolute HTTP(S) or tg link")
    try:
        parsed = urlsplit(value)
        if (
            parsed.scheme not in ("https", "http", "tg")
            or not parsed.hostname
            or parsed.username
            or parsed.password
        ):
            raise ValueError("Invalid source link")
        _ = parsed.port
    except ValueError as exc:
        raise IssueError("Source link must be an absolute HTTP(S) or tg link") from exc
    return value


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
        picture_credit = text(spec["credit"], "credit")
        picture_credit.is_image_credit = True
        result.extend([picture, Spacer(1, 2 * mm), picture_credit])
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
    attribution = f"{source['author']} · {urlsplit(source_link(source)).netloc}"
    if source.get("show_date"):
        attribution += " · " + human_date(source.get("published_at") or source.get("observed_at"))
    credit = text(attribution, "credit")
    credit.is_attribution = True
    credit.source_author = source["author"]
    result.extend([credit, Spacer(1, 4 * mm)])
    return result


def measure(flowables, width):
    return sum(
        f.wrap(width, 10000)[1]
        + f.getSpaceBefore()
        + f.getSpaceAfter()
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


def check_pdf(output, items, top, expected_pages):
    reader = PdfReader(output)
    if len(reader.pages) != expected_pages:
        raise IssueError("Reader PDF has an unexpected page count")
    fragments = []
    for page, content_top in zip(reader.pages, top):
        def visit(text, matrix, text_matrix, _font, _size):
            y = text_matrix[4] * matrix[1] + text_matrix[5] * matrix[3] + matrix[5]
            if 14 * mm <= y <= content_top + 0.1:
                fragments.append(text)
        page.extract_text(visitor_text=visit)
    extracted = "".join("".join(fragments).split())
    for item in items:
        for key in ("title", "body", "quote"):
            original = item.get(key, "")
            if "".join(original.split()) not in extracted:
                raise IssueError(f"PDF lost text from {item['id']}:{key}")


def page_header(c, page, profile, date, draft, width, height, margin):
    c.setFillColor(INK)
    if page == 0:
        c.setFont("Head", 22)
        c.drawString(margin, height - 15 * mm, profile.get("title", "Morning Magazine"))
        c.setFont("Label", 8)
        c.drawString(margin, height - 22 * mm, human_date(date))
        rule_y = height - 26 * mm
    else:
        c.setFont("Head", 12)
        c.drawString(margin, height - 12 * mm, profile.get("title", "Morning Magazine"))
        rule_y = height - 16 * mm
    c.setStrokeColor(BLUE)
    c.setLineWidth(1.6)
    c.line(margin, rule_y, width - margin, rule_y)
    c.setStrokeColor(colors.HexColor("#b9c0c8"))
    c.setLineWidth(0.35)


def draw_column(c, stories, x, y, column):
    for item, flow in stories:
        start_y = y
        for f in flow:
            y -= f.getSpaceBefore()
            _, h = f.wrap(column, y - 14 * mm)
            y -= h
            f.drawOn(c, x, y)
            y -= f.getSpaceAfter()
        c.linkURL(
            source_link(item["source"]),
            (x, max(y, 14 * mm), x + column, start_y),
            relative=0,
        )


def take_column(remaining, width, capacity):
    column, used = [], 0.0
    while remaining:
        block = remaining[0]
        before = block.getSpaceBefore()
        after = block.getSpaceAfter()
        height = block.wrap(width, 10000)[1]
        available = capacity - used - before - after
        trailer = remaining[1:]
        if isinstance(block, Paragraph) and trailer and getattr(trailer[0], "is_attribution", False):
            if height <= available < height + measure(trailer[:1], width):
                available = min(available, height - 2 * getattr(block.style, "leading", 0))
        if height <= available + 0.01:
            column.append(remaining.pop(0))
            used += before + height + after
            continue
        if isinstance(block, Paragraph) and block.style.name in ("body", "quote"):
            parts = block.split(width, max(0, available))
            if len(parts) >= 2:
                parts[0].spaceAfter = 0
                parts[1].spaceBefore = 0
                column.append(parts[0])
                used += measure(parts[:1], width)
                remaining[0:1] = parts[1:]
        break
    return column, used


def minimum_start(flow, width):
    """Keep the headline, any lead image, and two body lines together."""
    height = 0.0
    for index, block in enumerate(flow):
        if isinstance(block, Paragraph) and block.style.name in ("body", "quote"):
            body_height = block.wrap(width, 10000)[1]
            trailing_source = (index + 1 < len(flow)
                               and getattr(flow[index + 1], "is_attribution", False))
            if trailing_source and body_height <= 3 * block.style.leading:
                return height + measure(flow[index:index + 2], width)
            return (height + block.getSpaceBefore() + block.getSpaceAfter()
                    + min(body_height, 2 * block.style.leading))
        height += measure([block], width)
    return height


def flow_slots(flow, width, capacities):
    remaining, pieces = list(flow), []
    for slot, capacity in capacities:
        while remaining and isinstance(remaining[0], Spacer):
            remaining.pop(0)
        if not remaining:
            break
        if minimum_start(remaining, width) > capacity + 0.01:
            continue
        piece, used = take_column(remaining, width, capacity)
        if piece:
            pieces.append((slot, piece, used))
    while remaining and isinstance(remaining[-1], Spacer):
        remaining.pop()
    return None if remaining else pieces


def merge_adjacent_credits(flow):
    result = []
    for block in flow:
        if (result and getattr(result[-1], "is_image_credit", False)
                and getattr(block, "is_attribution", False)
                and result[-1].getPlainText() == block.source_author):
            result[-1] = block
        else:
            result.append(block)
    return result


def compact_flow(flow, width, capacity):
    """Move a lead image after its copy when it would strand a useful column end."""
    if minimum_start(flow, width) <= capacity:
        return flow
    images = [index for index, block in enumerate(flow) if isinstance(block, Image)]
    if not images:
        return flow
    image = images[0]
    text = [block for block in flow[image + 3:]
            if isinstance(block, Paragraph) and block.style.name == "body"]
    if not text:
        return flow
    last_body = max(index for index, block in enumerate(flow) if block is text[-1])
    alternative = (flow[:image] + flow[image + 3:last_body + 1]
                   + flow[image:image + 3] + flow[last_body + 1:])
    return merge_adjacent_credits(alternative) if minimum_start(alternative, width) <= capacity else flow


def place_story(item, flow, start, pages, used, capacity, width):
    stop = 2 if item["category"] == "meme" else len(pages) * 2
    starts = [0] if item["category"] == "meme" else [start]
    if item.get("page") and start:
        starts.append(0)
    for first in starts:
        spaces = [(slot, capacity[slot // 2] - used[slot // 2][slot % 2])
                  for slot in range(first, stop)]
        arrangement = compact_flow(flow, width, spaces[0][1]) if spaces else flow
        pieces = flow_slots(arrangement, width, spaces)
        if pieces is None:
            continue
        for slot, piece, height_used in pieces:
            page, col = divmod(slot, 2)
            pages[page][col].append((item, piece))
            used[page][col] += height_used
        return pieces[-1][0] if pieces else first
    raise LayoutOverflow(
        f"Layout overflow: {item['id']}; edit or defer the story, font size is never reduced"
    )


def balanced_page(groups, width, capacity):
    columns, used, cursor = [[], []], [0.0, 0.0], 0
    for item, flow in groups:
        spaces = [(slot, capacity - used[slot]) for slot in range(cursor, 2)]
        arrangement = compact_flow(flow, width, spaces[0][1]) if spaces else flow
        pieces = flow_slots(arrangement, width, spaces)
        if pieces is None:
            return None
        for slot, piece, height_used in pieces:
            columns[slot].append((item, piece))
            used[slot] += height_used
            cursor = slot
    return columns, used


def balance_last_page(pages, used, capacity, width):
    occupied = [index for index, columns in enumerate(pages) if any(columns)]
    if not occupied:
        raise IssueError("No selected material to lay out")
    last = occupied[-1]
    groups = []
    for item, flow in pages[last][0] + pages[last][1]:
        if groups and groups[-1][0]["id"] == item["id"]:
            groups[-1][1].extend(flow)
        else:
            groups.append((item, list(flow)))
    low, high = 0.0, capacity[last]
    best = (pages[last], used[last])
    for _ in range(16):
        middle = (low + high) / 2
        attempt = balanced_page(groups, width, middle)
        if attempt is None:
            low = middle
        else:
            high, best = middle, attempt
    pages[last], used[last] = best
    return last + 1


def pack_column_limits(flows, limits, width):
    columns, used, cursor = [[] for _ in limits], [0.0 for _ in limits], 0
    for item, flow in flows:
        stop = 2 if item["category"] == "meme" else len(limits)
        spaces = [(slot, limits[slot] - used[slot]) for slot in range(cursor, stop)]
        if not spaces:
            return None
        arrangement = compact_flow(flow, width, spaces[0][1])
        pieces = flow_slots(arrangement, width, spaces)
        if pieces is None:
            return None
        for slot, piece, height in pieces:
            columns[slot].append((item, piece))
            used[slot] += height
            cursor = slot
    return ([columns[i:i + 2] for i in range(0, len(limits), 2)],
            [used[i:i + 2] for i in range(0, len(limits), 2)])


def column_extent(stories, width):
    flow = [block for _item, piece in stories for block in piece]
    while flow and isinstance(flow[-1], Spacer):
        flow.pop()
    return measure(flow, width) - flow[-1].getSpaceAfter() if flow else 0.0


def balance_score(pages, capacity, width):
    extents = [column_extent(stories, width) / capacity[page]
               for page, columns in enumerate(pages) for stories in columns]
    return min(extents), -(max(extents) - min(extents))


def balanced_candidate(flows, limits, capacity, width):
    attempt = pack_column_limits(flows, limits, width)
    if attempt is None:
        return None
    pages, used = attempt
    if not all(any(columns) for columns in pages):
        return None
    for index in range(len(pages)):
        page, heights = [pages[index]], [used[index]]
        balance_last_page(page, heights, [capacity[index]], width)
        pages[index], used[index] = page[0], heights[0]
    return pages, used


def balance_seeds(full, capacity):
    return [[min(height, min(capacity) * ratio) if i < len(full) - 2 else height
             for i, height in enumerate(full)]
            for ratio in (1.0, 0.98, 0.96, 0.94, 0.92, 0.90)]


def balance_sweep(flows, full, state, capacity, width, leading):
    """Try one ordered pass over early-column limits, retaining improvements."""
    best, best_limits, best_score = state
    for slot in range(len(full) - 2):
        for delta in (-leading, leading):
            limits = list(best_limits)
            limits[slot] = min(full[slot], max(leading * 2, limits[slot] + delta))
            attempt = balanced_candidate(flows, limits, capacity, width)
            if attempt is not None and balance_score(attempt[0], capacity, width) > best_score:
                best, best_limits = attempt, limits
                best_score = balance_score(attempt[0], capacity, width)
    return best, best_limits, best_score


def balance_issue(flows, pages, used, capacity, width, leading):
    """Redistribute actual copy over occupied pages, preserving article order."""
    best_score = balance_score(pages, capacity, width)
    if len(pages) < 2 or best_score[0] >= 0.90:
        return pages, used
    full = [height for height in capacity for _ in range(2)]
    best, best_limits = (pages, used), full
    for limits in balance_seeds(full, capacity):
        attempt = balanced_candidate(flows, limits, capacity, width)
        if attempt is not None and balance_score(attempt[0], capacity, width) > best_score:
            best, best_limits = attempt, limits
            best_score = balance_score(attempt[0], capacity, width)
    for _ in range(2):
        best, best_limits, best_score = balance_sweep(
            flows, full, (best, best_limits, best_score), capacity, width, leading,
        )
    return best


def plan(items, profile, assets_root, preview=False):
    register_fonts(profile)
    check_glyphs(items, profile)
    width, height = A5
    margin, gap = 10 * mm, 5 * mm
    column = (width - 2 * margin - gap) / 2
    page_limit = 32 if preview else 4
    top = [height - 31 * mm] + [height - 21 * mm] * (page_limit - 1)
    capacity = [y - 14 * mm for y in top]
    pages = [[[], []] for _ in range(page_limit)]
    used = [[0.0, 0.0] for _ in range(page_limit)]
    ordered = sorted(items, key=lambda item: item["category"] != "meme")
    flows = []
    cursor = 0
    for item in ordered:
        validate_cover_meme(item)
        preferred = int(item.get("page", 1)) - 1
        if not 0 <= preferred < 4:
            raise IssueError("page must be 1 through 4")
        flow = blocks(item, column, assets_root, profile)
        flows.append((item, flow))
        start = preferred * 2 if item.get("page") and not preview else cursor
        cursor = place_story(item, flow, start, pages, used, capacity, column)
    count = balance_last_page(pages, used, capacity, column)
    if preview or not any(item.get("page") for item in ordered):
        pages[:count], used[:count] = balance_issue(
            flows, pages[:count], used[:count], capacity[:count], column,
            max(9.5, float(profile.get("body_pt", 9.7))) * 1.3,
        )
    if preview:
        pages, used, top = pages[:count], used[:count], top[:count]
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


def render(items, profile, date, output, assets_root, draft=False, *, preview=False):
    pages, used, top, column, margin, gap = plan(items, profile, assets_root, preview)
    width, height = A5
    output = Path(output)
    c = canvas.Canvas(str(output), pagesize=A5, invariant=1, pageCompression=1)
    c.setTitle(f"{profile.get('title', 'Morning Magazine')} · {human_date(date)}")
    c.setAuthor("Morning Magazine")
    c.setSubject("Reader preview; not approved for printing" if draft or preview else "Newspaper")
    for page in range(len(pages)):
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
        c.setFillColor(INK)
        if draft:
            c.setFont("Label", 8)
            c.drawString(margin, 8 * mm, "Черновик — текст не проверен")
        c.setFont("LabelBold", 8)
        c.drawRightString(width - margin, 8 * mm, f"{page + 1:02d}")
        c.showPage()
    c.save()
    check_pdf(output, items, top, len(pages))
    placements, coverage = placement_receipt(pages, column, profile)
    return {
        "pages": len(pages),
        "preview": preview,
        "print_ready": False,
        "body_pt": max(9.5, float(profile.get("body_pt", 9.7))),
        "columns": 2,
        "used_points": used,
        "placements": placements,
        "topic_area_percent": coverage,
    }


def render_preview(items, profile, date, output, assets_root):
    """Render caller-validated copy on occupied pages, without authorizing print."""
    return render(items, profile, date, output, assets_root, draft=False, preview=True)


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
