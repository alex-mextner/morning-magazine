"""Official-source discovery: search prose never becomes source evidence."""

import hashlib
import json
import re
import urllib.parse
import urllib.request
from datetime import timedelta
from html.parser import HTMLParser
from pathlib import Path

from . import editor
from .collectors import CheckedRedirect, public_url
from .content import IssueError, balanced_items, digest, timestamp

DEFAULT_DOMAINS = (
    "anthropic.com",
    "openai.com",
    "deepmind.google",
    "ai.google",
)


def allowed(url, domains):
    host = urllib.parse.urlsplit(url).hostname or ""
    return any(host == domain or host.endswith("." + domain) for domain in domains)


def block_urls(block):
    if block.get("type") == "web_search_tool_result" and isinstance(
        block.get("content"), list
    ):
        rows, kind = block["content"], "web_search_result"
    elif block.get("type") == "text":
        rows, kind = block.get("citations") or [], "web_search_result_location"
    else:
        return []
    return [row["url"] for row in rows if row.get("type") == kind and row.get("url")]


def result_urls(response):
    return list(
        dict.fromkeys(
            url for block in response.get("content", []) for url in block_urls(block)
        )
    )


class Article(HTMLParser):
    VOID = {"meta", "img", "br", "hr", "link", "input", "source", "wbr"}
    SKIPPED = {"script", "style", "nav", "footer", "aside"}

    def __init__(self):
        super().__init__()
        self.depth = 0
        self.article_depth = None
        self.ignored_article_depth = None
        self.capture_kind = None
        self.finished = False
        self.skip = 0
        self.text, self.dates, self.title = [], [], []
        self.primary_dates, self.structured_dates = [], []
        self.image = None
        self.h1 = False
        self.title_finished = False
        self.body_started = False
        self.inherited_title = False
        self.inherited_date_count = 0
        self.pending_outer_title = None
        self.ld = False
        self.ld_text = []

    def _start_capture(self, tag):
        if self.finished or self.skip or self.ignored_article_depth is not None:
            return
        if tag == "article":
            if self.article_depth is not None and (
                self.capture_kind == "article" or self.h1 or self.body_started
            ):
                self.ignored_article_depth = self.depth
                return
            self.inherited_title = self.capture_kind == "main" and self.title_finished
            self.inherited_date_count = len(self.dates) if self.inherited_title else 0
            self.text = []
            if not self.title_finished:
                self.dates = []
            self.article_depth, self.capture_kind = self.depth, "article"
        elif tag == "main" and self.article_depth is None:
            self.article_depth, self.capture_kind = self.depth, "main"

    def _metadata(self, tag, attrs):
        if self.finished or self.skip:
            return
        if tag == "meta":
            key = attrs.get("property", attrs.get("name", attrs.get("itemprop", "")))
            if key in (
                "article:published_time",
                "datePublished",
                "pubdate",
            ) and attrs.get("content"):
                self.primary_dates.append(attrs["content"])
            if key == "og:image":
                self.image = attrs.get("content")
        if tag == "time" and self.article_depth is not None and not self.skip:
            label = str(attrs).lower()
            if attrs.get("datetime") and "modif" not in label and "updat" not in label:
                self.dates.append(attrs["datetime"])

    def _start_heading(self, tag):
        if tag != "h1" or self.article_depth is None or self.skip or self.body_started:
            return
        if self.inherited_title:
            self.pending_outer_title = self.title
            self.title = []
            self.title_finished = False
            self.inherited_title = False
        if not self.title_finished:
            self.h1 = True

    def _finish_heading(self):
        if self.pending_outer_title is not None:
            heading = " ".join("".join(self.title).split()).casefold()
            inherited = " ".join("".join(self.pending_outer_title).split()).casefold()
            if not heading:
                self.title = self.pending_outer_title
            elif heading != inherited:
                self.dates = self.dates[self.inherited_date_count :]
            self.pending_outer_title = None
        self.h1 = False
        self.title_finished = True

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if tag in ("article", "main"):
            self.depth += 1
        self._start_capture(tag)
        if self.ignored_article_depth is not None:
            return
        if (
            tag in ("p", "ul", "ol", "blockquote", "table")
            and self.title_finished
            and not self.skip
        ):
            self.body_started = True
        self._start_heading(tag)
        if tag in self.SKIPPED:
            self.skip += 1
        if tag == "script" and attrs.get("type") == "application/ld+json":
            self.ld = True
            self.ld_text = []
        self._metadata(tag, attrs)

    def _end_ignored_article(self, tag):
        if self.ignored_article_depth is None:
            return False
        if tag in ("article", "main"):
            if tag == "article" and self.depth == self.ignored_article_depth:
                self.ignored_article_depth = None
            self.depth = max(0, self.depth - 1)
        return True

    def handle_endtag(self, tag):
        if self._end_ignored_article(tag):
            return
        if tag == "script" and self.ld:
            try:
                if not self.finished and self.skip == 1:
                    self._dates(json.loads("".join(self.ld_text)))
            except (ValueError, TypeError):
                pass
            self.ld = False
        if tag == "h1" and self.h1:
            self._finish_heading()
        if tag in self.SKIPPED:
            self.skip = max(0, self.skip - 1)
        if self.article_depth == self.depth and tag in ("main", "article"):
            self.article_depth = None
            self.finished = True
        if tag in ("article", "main"):
            self.depth = max(0, self.depth - 1)

    def _dates(self, value):
        if self.structured_dates:
            return
        if isinstance(value, dict):
            if isinstance(value.get("datePublished"), str):
                self.structured_dates.append(value["datePublished"])
                return
            for child in value.values():
                self._dates(child)
        elif isinstance(value, list):
            for child in value:
                self._dates(child)

    def handle_data(self, data):
        if self.ignored_article_depth is not None:
            return
        if self.ld:
            self.ld_text.append(data)
        if self.skip:
            return
        if self.h1:
            self.title.append(data)
        if self.article_depth is not None:
            self.text.append(data)


def fetch(url, limit=8_000_000):
    public_url(url)
    request = urllib.request.Request(url, headers={"User-Agent": "MorningMagazine/0.1"})
    with urllib.request.build_opener(CheckedRedirect()).open(
        request, timeout=25
    ) as response:
        data = response.read(limit + 1)
        if len(data) > limit:
            raise IssueError("Source exceeds download limit")
        return data, response.geturl(), response.headers.get_content_type()


def cached_search(profile, now, directory):
    query = profile.get(
        "research_query",
        "Find consequential AI releases and completed technical results from the last 48 hours. Prefer official announcements. Omit future promises, sales copy and repeat coverage. Return primary source links with publication dates.",
    )
    cache = directory / ".cache"
    cache.mkdir(parents=True, exist_ok=True)
    key = digest(
        {"date": now.date().isoformat(), "query": query, "model": profile.get("model")}
    )
    path, lock = cache / (key + ".json"), cache / (key + ".attempt")
    retry_after = cache / (key + ".retry-after")
    if path.exists():
        return json.loads(path.read_text(encoding="utf-8")), True
    editor.check_retry_after(retry_after, now)
    editor.require_api_key(profile)
    try:
        with lock.open("x") as stream:
            stream.write(now.isoformat())
    except FileExistsError as exc:
        raise IssueError(
            f"Research already attempted without a saved response; inspect {lock} before another billed call"
        ) from exc
    earliest = now - timedelta(hours=profile.get("max_age_hours", 48))
    dated_query = (
        query
        + "\nCurrent local timestamp: "
        + now.isoformat()
        + ". Earliest accepted original publication timestamp: "
        + earliest.isoformat()
        + ". Return actual dated article pages, not home, product or about pages."
    )
    try:
        response = editor.anthropic(dated_query, profile, search=True)
    except editor.ProviderRejected as exc:
        editor.record_retry_after(retry_after, exc, now)
        lock.unlink()
        raise
    temporary = path.with_suffix(".tmp")
    temporary.write_text(json.dumps(response, ensure_ascii=False), encoding="utf-8")
    temporary.replace(path)
    return response, False


def published_time(values, profile, now):
    dates = []
    for value in values:
        try:
            normalized = (
                value + "T00:00:00+00:00"
                if re.fullmatch(r"\d{4}-\d{2}-\d{2}", value)
                else value
            )
            dates.append(timestamp(normalized))
        except IssueError:
            continue
    if not dates:
        raise IssueError(
            "No actual publication date; modified/search timestamps are not accepted"
        )
    published = dates[0]
    if published > now + timedelta(minutes=5) or now - published > timedelta(
        hours=profile.get("max_age_hours", 48)
    ):
        raise IssueError("Article publication is outside the edition window")
    return published


def source_category(url, profile):
    categories = profile.get("research_categories", {})
    if not isinstance(categories, dict) or any(
        not isinstance(domain, str)
        or not domain
        or not isinstance(category, str)
        or not category
        for domain, category in categories.items()
    ):
        raise IssueError("Research categories must map explicit domains to topic names")
    matched = [
        (len(domain), category)
        for domain, category in categories.items()
        if allowed(url, [domain])
    ]
    if matched:
        return max(matched)[1]
    if profile.get("research_domains") and not allowed(url, DEFAULT_DOMAINS):
        raise IssueError(
            "Non-technical research source requires an explicit research_categories mapping"
        )
    return "ai"


def candidate(url, domains, profile, now):
    data, final_url, content_type = fetch(url)
    if not allowed(final_url, domains) or content_type not in (
        "text/html",
        "application/xhtml+xml",
    ):
        raise IssueError("Source redirected outside official domains or is not HTML")
    parser = Article()
    parser.feed(data.decode("utf-8", errors="replace"))
    parser.close()
    published = published_time(
        parser.primary_dates or parser.structured_dates or parser.dates, profile, now
    )
    original = " ".join(" ".join(parser.text).split())[:20000]
    title = " ".join(" ".join(parser.title).split())
    if len(original) < 200 or not title:
        raise IssueError("Full article extraction incomplete")
    identity = hashlib.sha256(final_url.encode()).hexdigest()[:20]
    item = {
        "id": identity,
        "category": source_category(final_url, profile),
        "title": title[:300],
        "body": original[:800],
        "source": {
            "url": final_url,
            "author": urllib.parse.urlsplit(final_url).hostname,
            "published_at": published.isoformat(),
            "text": original,
        },
        "audience": "public",
        "editorial_state": "needs_russian_edit",
    }
    return item, parser.image


def download_image(item, image_ref, directory):
    from PIL import Image
    import io

    image_url = urllib.parse.urljoin(item["source"]["url"], image_ref)
    picture, _, _ = fetch(image_url, 8_000_000)
    image = Image.open(io.BytesIO(picture))
    image_format = image.format
    if image.width * image.height > 25_000_000 or image_format not in (
        "JPEG",
        "PNG",
        "WEBP",
    ):
        raise IssueError("Image dimensions/format not suitable")
    image.verify()
    suffix = {"JPEG": ".jpg", "PNG": ".png", "WEBP": ".webp"}[image_format]
    relative = Path("images") / (item["id"] + suffix)
    (directory / "images").mkdir(exist_ok=True)
    (directory / relative).write_bytes(picture)
    return {
        "path": str(relative),
        "credit": item["source"]["author"],
        "rights": "publisher image for private reference; not licensed for public redistribution",
        "url": image_url,
    }


def optional_image(item, image_ref, profile, directory, failures):
    if not image_ref or not profile.get("download_source_images", False):
        return
    try:
        item["image"] = download_image(item, image_ref, directory)
    except Exception as exc:
        failures.append(
            {
                "url": item["source"]["url"],
                "stage": "image",
                "error": type(exc).__name__,
                "optional": True,
            }
        )


def collect_live(profile, now, assets_root):
    directory = Path(assets_root).resolve()
    directory.mkdir(parents=True, exist_ok=True)
    try:
        response, cached = cached_search(profile, now, directory)
    except IssueError as exc:
        return {
            "items": [],
            "collection_failures": [
                {"stage": "research", "error": str(exc), "optional": False}
            ],
            "usage": {},
            "research_cached": False,
        }
    domains = profile.get("research_domains", DEFAULT_DOMAINS)
    items, failures, sources = [], [], []
    for url in result_urls(response):
        if not allowed(url, domains):
            continue
        try:
            sources.append({"category": source_category(url, profile), "url": url})
        except IssueError as exc:
            failures.append(
                {"url": url, "stage": "candidate", "error": str(exc), "optional": True}
            )
    for source in balanced_items(sources, profile)[:16]:
        url = source["url"]
        if len(items) >= profile.get("live_max_items", 6):
            break
        try:
            item, image_ref = candidate(url, domains, profile, now)
            optional_image(item, image_ref, profile, directory, failures)
            items.append(item)
        except Exception as exc:
            error = str(exc) if isinstance(exc, IssueError) else type(exc).__name__
            failures.append(
                {"url": url, "stage": "candidate", "error": error, "optional": True}
            )
    if not items:
        failures.append(
            {
                "stage": "coverage",
                "error": "No eligible fresh official articles; no substitute content was generated",
                "optional": True,
            }
        )
    return {
        "items": items,
        "collection_failures": failures,
        "usage": response.get("usage", {}),
        "research_cached": cached,
    }
