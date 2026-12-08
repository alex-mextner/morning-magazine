"""Bounded article extraction from an explicitly allowed, dated RSS/Atom feed."""

import hashlib
import re
from pathlib import Path
from urllib.parse import urlsplit

from . import collectors, live_sources
from .content import IssueError

ATOM = "{http://www.w3.org/2005/Atom}"


def _integer(value, name, maximum):
    if type(value) is not int or not 1 <= value <= maximum:
        raise IssueError(f"{name} must be an integer from 1 through {maximum}")
    return value


def _options(spec):
    domains = spec.get("article_domains")
    if not isinstance(domains, list) or not 1 <= len(domains) <= 8:
        raise IssueError("RSS enrichment requires 1–8 explicit article_domains")
    pattern = r"[a-z0-9](?:[a-z0-9-]*[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9-]*[a-z0-9])?)+"
    if any(not isinstance(d, str) or not re.fullmatch(pattern, d) for d in domains):
        raise IssueError("article_domains must be lowercase DNS names without paths")
    return (
        domains,
        _integer(spec.get("article_limit", 6), "article_limit", 8),
        _integer(spec.get("limit", 20), "limit", 100),
    )


def _allowed(url, domains):
    parsed = urlsplit(url)
    if (
        parsed.scheme != "https"
        or parsed.username
        or parsed.password
        or parsed.port not in (None, 443)
        or not live_sources.allowed(url, domains)
    ):
        raise IssueError("Article URL is outside the configured HTTPS domain allowlist")


def _feed_evidence(node, spec, domains, profile, now):
    url = collectors.feed_link(node, spec)
    if not url:
        raise IssueError("Feed entry has no article link")
    _allowed(url, domains)
    field = "pubDate" if node.findtext("pubDate") else "atom:published"
    raw = node.findtext("pubDate") or node.findtext(f"{ATOM}published")
    if not raw:
        raise IssueError("Feed entry has no original pubDate/Atom published value")
    try:
        date = collectors.feed_timestamp(raw.strip())
    except (IssueError, ValueError, TypeError) as exc:
        raise IssueError("Feed publication timestamp is invalid") from exc
    live_sources.published_time([date.isoformat()], profile, now)
    return url, {
        "feed_url": spec["url"],
        "feed_field": field,
        "feed_published_at": date.isoformat(),
    }


def _article_date(parser, evidence, final_url, profile, now):
    if parser.primary_dates:
        values, field = parser.primary_dates, "HTML primary publication metadata"
    elif parser.structured_dates:
        values, field = parser.structured_dates, "datePublished"
    else:
        # A generic time element can belong to related content. The feed has
        # already supplied a validated original publication date for this link.
        values, field = [evidence["feed_published_at"]], evidence["feed_field"]
    published = live_sources.published_time(values, profile, now)
    from_feed = field in ("pubDate", "atom:published")
    return published, {
        **evidence,
        "kind": "feed_original_publication" if from_feed else "html_publication",
        "url": evidence["feed_url"] if from_feed else final_url,
        "field": field,
    }


def _extract(url, evidence, spec, domains, profile, now):
    data, final_url, kind = live_sources.fetch(url)
    _allowed(final_url, domains)
    if kind not in ("text/html", "application/xhtml+xml"):
        raise IssueError("Article source is not HTML")
    parser = live_sources.Article()
    parser.feed(data.decode("utf-8", errors="replace"))
    parser.close()
    published, date_evidence = _article_date(parser, evidence, final_url, profile, now)
    original = " ".join(" ".join(parser.text).split())[:20_000]
    title = " ".join(" ".join(parser.title).split())
    if len(original) < 200 or not title:
        raise IssueError(
            "Full article extraction requires an h1 and at least 200 characters"
        )
    item = {
        "id": hashlib.sha256(final_url.encode()).hexdigest()[:20],
        "category": spec.get("category", "ai"),
        "title": title[:300],
        "body": original[:800],
        "audience": "public",
        "editorial_state": "needs_russian_edit",
        "source": {
            "url": final_url,
            "author": spec.get("name") or urlsplit(final_url).hostname,
            "published_at": published.isoformat(),
            "text": original,
            "date_evidence": date_evidence,
        },
    }
    if "importance" in spec:
        item["importance"] = spec["importance"]
    return item, parser.image


def _article_failure(url, exc):
    return {
        "url": url,
        "stage": "rss_article",
        "error": str(exc) if isinstance(exc, IssueError) else type(exc).__name__,
        "optional": True,
    }


def collect(spec, profile, now, assets_root):
    result = {"items": [], "collection_failures": []}
    try:
        domains, article_limit, scan_limit = _options(spec)
        if now.tzinfo is None:
            raise IssueError("RSS enrichment requires an aware current timestamp")
        nodes = collectors.feed_nodes(spec)[:scan_limit]
    except Exception as exc:
        result["collection_failures"].append(collectors.collection_failure(spec, exc))
        return result
    directory = Path(assets_root).resolve()
    directory.mkdir(parents=True, exist_ok=True)
    attempts, scanned, seen = 0, 0, set()
    for node in nodes:
        if attempts >= article_limit:
            break
        scanned += 1
        url = spec["url"]
        try:
            url = collectors.feed_link(node, spec) or spec["url"]
            url, evidence = _feed_evidence(node, spec, domains, profile, now)
            if url in seen:
                continue
            seen.add(url)
            attempts += 1
            item, image = _extract(url, evidence, spec, domains, profile, now)
            live_sources.optional_image(
                item, image, profile, directory, result["collection_failures"]
            )
            result["items"].append(item)
        except Exception as exc:
            result["collection_failures"].append(_article_failure(url, exc))
    result["rss_intake"] = {
        "entries_scanned": scanned,
        "articles_attempted": attempts,
        "items": len(result["items"]),
    }
    return result
