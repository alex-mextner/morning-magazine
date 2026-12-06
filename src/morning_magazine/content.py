"""Pure editorial rules and bounded source collection."""

import hashlib
import json
import math
from datetime import datetime, timedelta
from pathlib import Path
from urllib.parse import urlsplit


class IssueError(ValueError):
    pass


def canonical(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def digest(value):
    return hashlib.sha256(canonical(value).encode()).hexdigest()


def timestamp(value):
    try:
        result = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except (ValueError, TypeError) as exc:
        raise IssueError("Timestamp must be ISO 8601 with a timezone") from exc
    if result.tzinfo is None:
        raise IssueError("Naive timestamps are not accepted")
    return result


def load_json(path):
    path = Path(path)
    if path.stat().st_size > 5_000_000:
        raise IssueError("JSON input exceeds 5 MB")
    return json.loads(path.read_text(encoding="utf-8"))


def _validate_text(item):
    if not isinstance(item, dict):
        raise IssueError("Each item must be an object")
    for key in ("id", "category", "title", "body"):
        if not isinstance(item.get(key), str) or not item[key].strip():
            raise IssueError(f"Item requires nonempty {key}")
    if len(item["body"]) > 20_000 or len(item["title"]) > 300:
        raise IssueError("Item exceeds the editorial length budget")


def _validate_source_fields(source, identity):
    if not isinstance(source, dict) or not all(
        isinstance(source.get(k), str) and source[k].strip()
        for k in ("url", "author", "text")
    ):
        raise IssueError(f"{identity}: source requires url, author and original text")


def _validate_quote(item, source):
    quote = item.get("quote")
    if "quote" in item and not isinstance(quote, str):
        raise IssueError("Quote must be a string")
    if quote and quote not in source["text"]:
        raise IssueError(f"{item['id']}: quote is not an exact source span")


def _validate_source(item):
    source = item.get("source", {})
    _validate_source_fields(source, item["id"])
    try:
        url = urlsplit(source["url"])
    except ValueError as exc:
        raise IssueError("Source URL is malformed") from exc
    if url.scheme not in ("https", "http", "tg") or not url.netloc:
        raise IssueError("Source URL must be an absolute HTTP(S) or tg link")
    if url.username or url.password:
        raise IssueError("Source URLs must not contain credentials")
    _validate_quote(item, source)


def _validate_image(image, assets_root):
    if not isinstance(image, dict) or not all(
        isinstance(image.get(k), str) and image[k].strip()
        for k in ("path", "credit", "rights")
    ):
        raise IssueError("Images require path, credit and rights")
    root = Path(assets_root).resolve()
    path = (root / image["path"]).resolve()
    if not path.is_relative_to(root) or not path.is_file():
        raise IssueError("Image must exist inside the assets directory")
    if path.stat().st_size > 10_000_000:
        raise IssueError("Image exceeds 10 MB")
    _verify_image(path)


def _verify_image(path):
    from PIL import Image

    try:
        with Image.open(path) as image:
            if image.width * image.height > 25_000_000:
                raise IssueError("Image exceeds the pixel limit")
            image.verify()
        with Image.open(path) as image:
            image.load()
    except IssueError:
        raise
    except Exception as exc:
        raise IssueError("Image is not a decodable raster file") from exc


def _validate_chart_point(point):
    if not isinstance(point, dict) or not _finite_number(point.get("value")):
        raise IssueError("Chart values must be numbers")
    if not point.get("label") or point["value"] < 0:
        raise IssueError("Chart requires labels and nonnegative values")


def _validate_chart(chart):
    if not isinstance(chart, dict):
        raise IssueError("Chart must be an object")
    if not isinstance(chart.get("values"), list) or not 1 <= len(chart["values"]) <= 6:
        raise IssueError("Charts require 1–6 values")
    if (
        not isinstance(chart.get("unit"), str)
        or not chart["unit"].strip()
        or not chart.get("source")
    ):
        raise IssueError("Chart requires unit and source")
    for point in chart["values"]:
        _validate_chart_point(point)


def _finite_number(value):
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return False
    try:
        return math.isfinite(value)
    except OverflowError:
        return False


def _validate_selection_fields(item):
    for name in ("importance", "temperature_delta_c"):
        if name in item and not _finite_number(item[name]):
            raise IssueError(f"{name} must be a finite number")
    event_id = item.get("event_id")
    if event_id is not None and (not isinstance(event_id, str) or not event_id.strip()):
        raise IssueError("event_id must be a nonempty string")
    if "page" in item and (type(item["page"]) is not int or not 1 <= item["page"] <= 4):
        raise IssueError("page must be an integer from 1 through 4")


def _validate_timestamps(item):
    for fields, names in (
        (item, ("event_at", "due_at")),
        (item["source"], ("published_at", "observed_at")),
    ):
        for name in names:
            if name in fields:
                if not isinstance(fields[name], str):
                    raise IssueError(f"{name} must be a timestamp string")
                timestamp(fields[name])


def validate_item(item, assets_root):
    _validate_text(item)
    _validate_source(item)
    _validate_selection_fields(item)
    _validate_timestamps(item)
    if item.get("image"):
        _validate_image(item["image"], assets_root)
    if item.get("chart"):
        _validate_chart(item["chart"])
    return item


def _common_rejection(item, profile, enabled, ids, events):
    event_key = item.get("event_id") or item["source"]["url"]
    if item["id"] in ids or event_key in events:
        return "duplicate"
    category = item["category"]
    if category not in enabled or not enabled[category].get("enabled", True):
        return "section disabled"
    if item.get("audience", "personal") not in ("public", profile["id"], "personal"):
        return "different audience"
    return None


def _time_rejection(item, now, max_age):
    when = item.get("event_at") or item["source"].get("published_at")
    if not when:
        return "no event or publication timestamp"
    if timestamp(when) > now + timedelta(minutes=5):
        return "future event"
    if now - timestamp(when) > max_age and item["category"] not in ("pets", "reading"):
        return "stale"
    return None


def _exceptional_rejection(item):
    if not (item.get("material") is True and item.get("occurred") is True):
        return "no material completed event"
    if (
        item["category"] == "politics"
        and not item.get("direct_relevance")
        and item.get("importance", 0) < 95
    ):
        return "politics is not personally relevant or exceptional"
    return None


def _weather_rejection(item, profile):
    if not item.get("weather_alert") and abs(
        item.get("temperature_delta_c", 0)
    ) < profile.get("weather_delta_c", 6):
        return "weather has not changed materially"
    return None


def _pet_rejection(item, now):
    if not item.get("due_at") or timestamp(item["due_at"]) > now + timedelta(hours=36):
        return "pet reminder is not due"
    return None


def _category_rejection(item, profile, now):
    category = item["category"]
    if category == "agents" and not (
        item.get("verified") is True and item.get("result_url")
    ):
        return "agent result lacks verification/link"
    if category in ("politics", "science", "spacex", "tesla"):
        return _exceptional_rejection(item)
    if category == "weather":
        return _weather_rejection(item, profile)
    if category == "pets":
        return _pet_rejection(item, now)
    return None


def _rejection(item, profile, now, enabled, ids, events, max_age, demo):
    reason = _common_rejection(item, profile, enabled, ids, events)
    if not reason and not demo:
        reason = _time_rejection(item, now, max_age)
    if not reason:
        reason = _category_rejection(item, profile, now)
    return reason


def _rank(item, enabled):
    value = item.get("event_at") or item["source"].get("published_at")
    recency = timestamp(value).timestamp() if value else 0
    return (
        -enabled[item["category"]].get("priority", 0),
        -item.get("importance", 0),
        -recency,
        item["id"],
    )


def _apply_budget(selected, profile):
    result, rejected, counts = [], [], {}
    enabled = profile.get("sections", {})
    for item in selected:
        category = item["category"]
        counts[category] = counts.get(category, 0) + 1
        cap = 1 if category == "meme" else enabled[category].get("max_items", 4)
        if counts[category] > cap or len(result) >= profile.get("max_items", 12):
            rejected.append({"id": item["id"], "reason": "edition space budget"})
        else:
            result.append(item)
    return result, rejected


def rejected_item(item, reason):
    data = item if isinstance(item, dict) else {}
    source = data.get("source")
    source = source if isinstance(source, dict) else {}
    values = {
        "id": data.get("id"),
        "title": data.get("title"),
        "url": source.get("url"),
    }
    result = {
        key: value if isinstance(value, str) else None for key, value in values.items()
    }
    return {**result, "reason": reason}


def select_items(items, profile, now, seen=(), demo=False, assets_root="."):
    selected, rejected = [], []
    ids, events = set(), set(seen)
    enabled = profile.get("sections", {})
    max_age = timedelta(hours=profile.get("max_age_hours", 48))
    for original in items:
        try:
            item = validate_item(original, assets_root)
            reason = _rejection(item, profile, now, enabled, ids, events, max_age, demo)
            if not reason:
                _rank(item, enabled)
        except (IssueError, TypeError) as exc:
            rejected.append(rejected_item(original, f"invalid item: {exc}"))
            continue
        event_key = item.get("event_id") or item["source"]["url"]
        if reason:
            rejected.append(rejected_item(item, reason))
            continue
        ids.add(item["id"])
        events.add(event_key)
        selected.append(item)
    selected.sort(key=lambda item: _rank(item, enabled))
    result, budget_rejections = _apply_budget(selected, profile)
    rejected.extend(budget_rejections)
    return result, rejected
