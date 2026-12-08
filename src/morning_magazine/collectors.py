"""Explicit JSON and public RSS inputs. No browser session or social scraping."""

import hashlib
import json
import ipaddress
import socket
import urllib.parse
import urllib.error
import urllib.request
import xml.etree.ElementTree as ET
from email.utils import parsedate_to_datetime
from html.parser import HTMLParser
from pathlib import Path
from datetime import datetime
from zoneinfo import ZoneInfo

from .content import IssueError, load_json, timestamp


def public_url(url):
    parsed = urllib.parse.urlsplit(url)
    if (
        parsed.scheme != "https"
        or not parsed.hostname
        or parsed.username
        or parsed.password
    ):
        raise IssueError("Feed must use public HTTPS without credentials")
    if parsed.port not in (None, 443):
        raise IssueError("Feed must use HTTPS port 443")
    addresses = socket.getaddrinfo(parsed.hostname, 443, type=socket.SOCK_STREAM)
    if not addresses or any(
        not ipaddress.ip_address(x[4][0]).is_global for x in addresses
    ):
        raise IssueError("Feed resolves to a non-public address")


class CheckedRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        public_url(newurl)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


class Plain(HTMLParser):
    def __init__(self):
        super().__init__()
        self.parts = []

    def handle_data(self, text):
        self.parts.append(text)


def feed_nodes(spec):
    public_url(spec["url"])
    request = urllib.request.Request(
        spec["url"], headers={"User-Agent": "MorningMagazine/0.1"}
    )
    with urllib.request.build_opener(CheckedRedirect()).open(
        request, timeout=25
    ) as response:
        data = response.read(2_000_001)
    if (
        len(data) > 2_000_000
        or b"\x00" in data
        or b"<!DOCTYPE" in data.upper()
        or b"<!ENTITY" in data.upper()
    ):
        raise IssueError(
            "Feed exceeds limits, uses unsupported encoding, or declares a DTD/entity"
        )
    root, atom = ET.fromstring(data), "{http://www.w3.org/2005/Atom}"
    return root.findall("./channel/item") or root.findall(f"{atom}entry")


def feed_timestamp(date):
    try:
        return timestamp(date)
    except IssueError:
        published = parsedate_to_datetime(date)
        if published.tzinfo is None:
            raise IssueError("Feed timestamp has no timezone")
        return published


def feed_link(node, spec):
    atom = "{http://www.w3.org/2005/Atom}"
    link = node.findtext("link")
    if not link:
        alt = next(
            (
                x
                for x in node.findall(f"{atom}link")
                if x.get("rel", "alternate") == "alternate"
            ),
            None,
        )
        link = alt.get("href") if alt is not None else None
    if not link or not link.strip():
        return None
    return urllib.parse.urljoin(spec["url"], link.strip())


def feed_item(node, spec):
    atom = "{http://www.w3.org/2005/Atom}"
    title = (node.findtext("title") or node.findtext(f"{atom}title") or "").strip()
    link = feed_link(node, spec)
    raw = (
        node.findtext("description")
        or node.findtext(f"{atom}summary")
        or node.findtext(f"{atom}content")
    )
    date = node.findtext("pubDate") or node.findtext(f"{atom}published")
    if not all((title, link, raw, date)):
        return None
    try:
        published = feed_timestamp(date)
    except (IssueError, ValueError, TypeError):
        return None
    parser = Plain()
    parser.feed(raw)
    parser.close()
    original = " ".join(" ".join(parser.parts).split())
    if not original:
        return None
    excerpt = (
        original if len(original) <= 600 else original[:600].rsplit(" ", 1)[0] + "…"
    )
    return {
        "id": hashlib.sha256(link.encode()).hexdigest()[:20],
        "category": spec.get("category", "ai"),
        "title": title[:300],
        "body": excerpt,
        "source": {
            "url": link,
            "author": spec.get("name", "RSS"),
            "published_at": published.isoformat(),
            "text": original,
        },
        "audience": "public",
        "editorial_state": "publisher_excerpt",
    }


def rss(spec):
    result = []
    for node in feed_nodes(spec)[: min(spec.get("limit", 20), 100)]:
        item = feed_item(node, spec)
        if item:
            result.append(item)
    return result


def json_payload(path):
    payload = load_json(path)
    if not isinstance(payload, dict) or not isinstance(payload.get("items"), list):
        raise IssueError("JSON source requires an items array")
    if "demo" in payload and not isinstance(payload["demo"], bool):
        raise IssueError("JSON source demo flag must be boolean")
    failures = payload.get("collection_failures", [])
    if not isinstance(failures, list) or not all(isinstance(x, dict) for x in failures):
        raise IssueError("JSON collection_failures must be an array of objects")
    if any(
        "optional" in failure and not isinstance(failure["optional"], bool)
        for failure in failures
    ):
        raise IssueError("JSON collection failure optional flags must be boolean")
    receipts = payload.get("collector_receipts", [])
    if not isinstance(receipts, list) or not all(
        isinstance(row, dict) for row in receipts
    ):
        raise IssueError("JSON collector_receipts must be an array of objects")
    return payload


def source_payload(spec, base, profile=None, now=None, assets_root=None):
    if "optional" in spec and not isinstance(spec["optional"], bool):
        raise IssueError("Source optional must be boolean")
    if spec["type"] == "json":
        from .telegram_intake import validate_payload_freshness

        payload = json_payload(Path(base) / spec["path"])
        zone = (profile or {}).get("timezone", "Europe/Belgrade")
        validate_payload_freshness(payload, now or datetime.now(ZoneInfo(zone)), zone)
        return payload
    if spec["type"] == "rss":
        if "enrich" in spec and not isinstance(spec["enrich"], bool):
            raise IssueError("RSS enrich must be boolean")
        if spec.get("enrich"):
            from . import rss_enrichment

            return rss_enrichment.collect(spec, profile or {}, now, assets_root)
        return {"items": rss(spec)}
    if spec["type"] == "weather":
        from . import weather_intake

        return weather_intake.collect(spec, now=now)
    raise IssueError("Unsupported collector")


def collection_failure(spec, exc):
    if not isinstance(spec, dict):
        spec = {}
    error = str(exc) if isinstance(exc, IssueError) else type(exc).__name__
    if isinstance(exc, urllib.error.HTTPError):
        error = f"HTTP error {exc.code}"
    elif isinstance(exc, json.JSONDecodeError):
        error = f"Invalid JSON at line {exc.lineno}, column {exc.colno}"
    return {
        "source": spec.get("name", spec.get("type")),
        "url": spec.get("url"),
        "path": spec.get("path"),
        "error": error,
        "optional": spec.get("optional") is True,
    }


def source_failures(payload, spec):
    failures = payload.get("collection_failures", [])
    if spec.get("optional") is True:
        return [{**failure, "optional": True} for failure in failures]
    return failures


def collect(profile, base, assets_root=None, now=None):
    result = {"items": [], "collection_failures": [], "collector_receipts": []}
    now = now or datetime.now(ZoneInfo(profile.get("timezone", "Europe/Belgrade")))
    assets_root = Path(assets_root or Path(base) / "assets").resolve()
    for spec in profile.get("sources", []):
        try:
            payload = source_payload(spec, base, profile, now, assets_root)
        except Exception as exc:
            result["collection_failures"].append(collection_failure(spec, exc))
            continue
        result["items"].extend(payload["items"])
        result["collection_failures"].extend(source_failures(payload, spec))
        result["collector_receipts"].extend(payload.get("collector_receipts", []))
        details = {
            name: payload[name]
            for name in (
                "telegram_intake",
                "rss_intake",
                "weather_check",
                "collection_inputs",
            )
            if name in payload
        }
        if details:
            result["collector_receipts"].append(
                {"source": spec.get("name", spec["type"]), **details}
            )
        if payload.get("demo"):
            result["demo"] = True
    return result
