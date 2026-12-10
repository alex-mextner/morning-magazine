"""Pure editorial rules and bounded source collection."""

import hashlib
import json
import math
from datetime import datetime, timedelta
from pathlib import Path
from urllib.parse import urlsplit


class IssueError(ValueError):
    pass


# Failures a command reports as a JSON error with exit 2 instead of a traceback.
EXPECTED_FAILURES = (IssueError, OSError, ValueError, KeyError, TypeError)


def validate_russian(body):
    letters = [x for x in body if x.isalpha()]
    cyrillic = sum("А" <= x <= "я" or x in "Ёё" for x in letters)
    if cyrillic < max(5, len(letters) * 0.35):
        raise IssueError("Production copy must be predominantly Russian")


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


def load_json(path, max_bytes=5_000_000):
    path = Path(path)
    if path.stat().st_size > max_bytes:
        raise IssueError(f"JSON input exceeds {max_bytes / 1_000_000:g} MB")
    return json.loads(path.read_text(encoding="utf-8"))


def _validate_text(item):
    if not isinstance(item, dict):
        raise IssueError("Each item must be an object")
    for key in ("id", "category", "title", "body", "audience"):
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
    path = _image_path(image["path"], assets_root)
    _verify_image(path)


def _image_path(filename, assets_root):
    try:
        root = Path(assets_root).resolve()
        path = (root / filename).resolve()
        present = path.is_relative_to(root) and path.is_file()
        size = path.stat().st_size if present else 0
    except (ValueError, OSError) as exc:
        raise IssueError("Image asset path is invalid or unavailable") from exc
    if not present:
        raise IssueError("Image must exist inside the assets directory")
    if size > 10_000_000:
        raise IssueError("Image exceeds 10 MB")
    return path


def _verify_image(path):
    from PIL import Image

    try:
        with Image.open(path, formats=("JPEG", "PNG", "WEBP")) as image:
            if image.width * image.height > 25_000_000:
                raise IssueError("Image exceeds the pixel limit")
            image.verify()
        with Image.open(path, formats=("JPEG", "PNG", "WEBP")) as image:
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


def validate_cover_meme(item):
    if item["category"] != "meme":
        return
    image = item.get("image") or {}
    if (
        image.get("provenance") != "existing_published_meme"
        or image.get("generated") is not False
    ):
        raise IssueError(
            "Cover requires an existing published meme, never generated humor"
        )
    if (
        image.get("rights_verified") is not True
        or not isinstance(image.get("context"), str)
        or not image["context"].strip()
        or not item["source"].get("published_at")
    ):
        raise IssueError(
            "Cover meme requires verified reuse rights, publication date and context"
        )
    source_url = image.get("source_url")
    if not isinstance(source_url, str):
        raise IssueError("Cover meme image source URL must be a string")
    try:
        source = urlsplit(source_url)
    except ValueError as exc:
        raise IssueError("Cover meme image source URL is malformed") from exc
    if (
        source.scheme not in ("http", "https")
        or not source.netloc
        or source.username
        or source.password
    ):
        raise IssueError("Cover meme requires its original public image source URL")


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
    _validate_source_event_ids(item)


def _validate_source_event_ids(item):
    if "source_event_ids" not in item:
        return
    identities = item["source_event_ids"]
    if not isinstance(identities, list) or not 1 <= len(identities) <= 100:
        raise IssueError("source_event_ids must contain 1–100 contributing event IDs")
    if any(not isinstance(value, str) or not value.strip() for value in identities):
        raise IssueError("source_event_ids must contain nonempty strings")
    if len(set(identities)) != len(identities):
        raise IssueError("source_event_ids must be unique")


def _nonblank_identity(value):
    return isinstance(value, str) and bool(value.strip())


def event_keys(item):
    keys = {item.get("event_id") or item["source"]["url"]}
    # Historical receipts can contain unvalidated optional identity metadata.
    identities = item.get("source_event_ids")
    if isinstance(identities, list):
        keys.update(identity for identity in identities if _nonblank_identity(identity))
    messages = item["source"].get("messages")
    if item["source"].get("evidence_kind") == "telegram_report" and isinstance(
        messages, list
    ):
        keys.update(
            message["id"]
            for message in messages
            if isinstance(message, dict) and _nonblank_identity(message.get("id"))
        )
    return keys


def _validate_flags(item):
    for name in (
        "copy_locked",
        "forecast_change",
        "official_alert",
        "material",
        "occurred",
        "direct_relevance",
        "verified",
    ):
        if name in item and not isinstance(item[name], bool):
            raise IssueError(f"{name} must be boolean")
    alert = item.get("weather_alert", False)
    if not isinstance(alert, bool) and not (isinstance(alert, str) and alert.strip()):
        raise IssueError("weather_alert must be boolean or a nonempty string")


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
    _validate_flags(item)
    _validate_timestamps(item)
    _validate_curation_metadata(item)
    if item.get("image"):
        _validate_image(item["image"], assets_root)
    if item.get("chart"):
        _validate_chart(item["chart"])
    validate_cover_meme(item)
    return item


def _validate_curation_metadata(item):
    source = item["source"]
    if "topics" in source:
        topics = source["topics"]
        if (
            not isinstance(topics, list)
            or len(topics) > 16
            or any(
                not isinstance(topic, str) or not topic.strip() or len(topic) > 80
                for topic in topics
            )
        ):
            raise IssueError(
                "Source topics must be a bounded array of nonempty strings"
            )
    if "schedule" in item:
        schedule = item["schedule"]
        if not isinstance(schedule, dict) or not isinstance(
            schedule.get("starts_at"), str
        ):
            raise IssueError("Schedule requires a timezone-aware starts_at timestamp")
        starts = timestamp(schedule["starts_at"])
        if "ends_at" in schedule and (
            not isinstance(schedule["ends_at"], str)
            or timestamp(schedule["ends_at"]) < starts
        ):
            raise IssueError("Schedule end must be at or after its start")


def _common_rejection(item, profile, enabled, ids, events):
    if item["id"] in ids or event_keys(item) & events:
        return "duplicate"
    category = item["category"]
    if category not in enabled or not enabled[category].get("enabled", True):
        return "section disabled"
    if item.get("audience") not in ("public", profile["id"]):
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
    if item.get("forecast_change") is True:
        return None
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


POOL_TARGETS = {
    "personal": 30,
    "technology": 25,
    "local_culture": 20,
    "work": 15,
    "home": 10,
}
POOL_CATEGORIES = {
    "friends": "personal",
    "family": "personal",
    "personal": "personal",
    "ai": "technology",
    "technology": "technology",
    "local": "local_culture",
    "culture": "local_culture",
    "design": "local_culture",
    "maker": "local_culture",
    "reading": "local_culture",
    "agents": "work",
    "work": "work",
    "home": "home",
    "pets": "home",
    "weather": "home",
    "politics": "local_culture",
    "science": "technology",
    "spacex": "technology",
    "tesla": "technology",
}


def item_pool(item, profile):
    return (
        profile.get("sections", {})
        .get(item["category"], {})
        .get("pool", POOL_CATEGORIES.get(item["category"], "local_culture"))
    )


def _pool_targets(profile):
    configured = profile.get("editorial_targets", {})
    if not isinstance(configured, dict):
        raise IssueError("Editorial targets must be an object")
    targets = {**POOL_TARGETS, **configured}
    if any(not _finite_number(weight) or weight <= 0 for weight in targets.values()):
        raise IssueError("Editorial targets must be finite positive numbers")
    return targets


def _topic_pools(items, profile):
    pools, cover, exceptional = {}, [], []
    for item in items:
        if item["category"] == "meme":
            cover.append(item)
        elif (
            item["category"] in ("politics", "science", "spacex", "tesla")
            and item.get("importance", 0) >= 95
        ):
            exceptional.append(item)
        else:
            pool = item_pool(item, profile)
            if not isinstance(pool, str) or not pool:
                raise IssueError("Editorial pool must be a nonempty name")
            pools.setdefault(pool, []).append(item)
    return pools, cover, exceptional


def balanced_items(items, profile):
    """Reserve topic opportunities before any volume-limited candidate cutoff."""
    targets = _pool_targets(profile)
    pools, cover, exceptional = _topic_pools(items, profile)
    counts = {pool: 0 for pool in pools}
    result = cover[:1] + exceptional
    while pools:
        pool = min(
            pools,
            key=lambda name: (
                counts[name] / targets.get(name, 10),
                -targets.get(name, 10),
                name,
            ),
        )
        result.append(pools[pool].pop(0))
        counts[pool] += 1
        if not pools[pool]:
            del pools[pool]
    return result + cover[1:]


def budget_items(selected, profile):
    """Apply edition space limits to already ranked, eligible items."""
    result, rejected = [], []
    for item in balanced_items(selected, profile):
        reason = budget_rejection(item, result, profile)
        if reason:
            rejected.append(rejected_item(item, reason))
        else:
            result.append(item)
    return result, rejected


def budget_rejection(item, accepted, profile):
    category = item["category"]
    section = profile.get("sections", {}).get(category, {})
    cap = 1 if category == "meme" else section.get("max_items", 4)
    count = sum(row["category"] == category for row in accepted)
    if count >= cap or len(accepted) >= profile.get("max_items", 8):
        return "edition space budget"
    return None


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


def _validate_candidate_limit(value):
    if value is not None and (type(value) is not int or not 1 <= value <= 16):
        raise IssueError("Editorial candidate limit must be an integer from 1 to 16")


def _event_aliases(profile):
    aliases = profile.get("event_aliases", {})
    if not isinstance(aliases, dict):
        raise IssueError("Event aliases must map source URLs to event IDs")
    for url, identity in aliases.items():
        if (
            not isinstance(url, str)
            or not isinstance(identity, str)
            or not identity.strip()
        ):
            raise IssueError(
                "Event aliases require source URL strings and nonempty event IDs"
            )
        try:
            parsed = urlsplit(url)
        except ValueError as exc:
            raise IssueError("Event alias source URL is malformed") from exc
        if parsed.scheme not in ("http", "https", "tg") or not parsed.netloc:
            raise IssueError("Event alias requires an absolute source URL")
    return aliases


def select_items(
    items,
    profile,
    now,
    seen=(),
    demo=False,
    assets_root=".",
    candidate_limit=None,
    apply_budget=True,
):
    _validate_candidate_limit(candidate_limit)
    aliases = _event_aliases(profile)
    selected, rejected = [], []
    ids, events = set(), {aliases.get(event, event) for event in seen}
    enabled = profile.get("sections", {})
    max_age = timedelta(hours=profile.get("max_age_hours", 48))
    for original in items:
        try:
            item = validate_item(original, assets_root)
            if item["source"]["url"] in aliases:
                item = {**item, "event_id": aliases[item["source"]["url"]]}
            reason = _rejection(item, profile, now, enabled, ids, events, max_age, demo)
            if not reason:
                _rank(item, enabled)
        except (IssueError, TypeError) as exc:
            rejected.append(rejected_item(original, f"invalid item: {exc}"))
            continue
        if reason:
            rejected.append(rejected_item(item, reason))
            continue
        ids.add(item["id"])
        events.update(event_keys(item))
        selected.append(item)
    selected.sort(key=lambda item: _rank(item, enabled))
    if candidate_limit is not None:
        selected = balanced_items(selected, profile)
        rejected.extend(
            rejected_item(item, "editorial candidate limit")
            for item in selected[candidate_limit:]
        )
        return selected[:candidate_limit], rejected
    if not apply_budget:
        return balanced_items(selected, profile), rejected
    result, budget_rejections = budget_items(selected, profile)
    rejected.extend(budget_rejections)
    return result, rejected
