"""Conservative identities and transparent lexical matching, without an embedding model."""

import hashlib
import re
import unicodedata
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from .content import IssueError, event_keys, timestamp

STOP = frozenset(
    "это этот эта эти как для что или при после уже еще ещё был была были его она они the and with from this that have has for into more new новый новая новые сообщил сообщает вышел вышла через можно будет будут также только чтобы который которая которые".split()
)


def normalized(value):
    return " ".join(unicodedata.normalize("NFKC", value).casefold().split())


def words(value):
    return set(re.findall(r"[^\W_]+(?:[.+-][^\W_]+)*", normalized(value))) - STOP


def terms(value):
    return {word for word in words(value) if len(word) >= 3}


def canonical_query(query):
    return urlencode(
        sorted(
            (key, val)
            for key, val in parse_qsl(query, keep_blank_values=True)
            if not key.lower().startswith("utm_")
            and key.lower()
            not in {"fbclid", "gclid", "igshid", "mc_cid", "mc_eid", "yclid"}
        )
    )


def canonical_url(value, keep_fragment=False):
    if not isinstance(value, str) or len(value) > 4096:
        raise IssueError("Invalid canonical source URL")
    try:
        parsed = urlsplit(value)
        host = (parsed.hostname or "").lower().removeprefix("www.")
        port = parsed.port
    except ValueError as exc:
        raise IssueError("Invalid canonical source URL") from exc
    if (
        parsed.scheme not in ("https", "http", "tg")
        or not host
        or parsed.username
        or parsed.password
    ):
        raise IssueError("Invalid canonical source URL")
    if ":" in host:
        host = "[" + host + "]"
    if port and port not in (80, 443):
        host += ":" + str(port)
    return urlunsplit(
        (
            "tg" if parsed.scheme == "tg" else "https",
            host,
            parsed.path.rstrip("/") or "/",
            canonical_query(parsed.query),
            parsed.fragment if keep_fragment else "",
        )
    )


def source_url_identity(source):
    """Choose the article URL and exclude its shared retrieval/index addresses."""
    permalink = source.get("permalink")
    chosen = canonical_url(
        source.get("permalink", source["url"]), keep_fragment=bool(permalink)
    )
    indexes = set()
    if permalink:
        indexes = {
            canonical_url(source["url"], keep_fragment=True),
            canonical_url(source["url"]),
            canonical_url(permalink),
        } - {chosen}
    return chosen, indexes


def _article_alias(value, indexes, keep_fragment=False):
    alias = canonical_url(value, keep_fragment=keep_fragment)
    return None if alias in indexes else alias


def _event_aliases(item, indexes, keep_fragment, event_scoped):
    result = set()
    for key in event_keys(item):
        if key.lower().startswith(("http://", "https://", "tg://")):
            alias = _article_alias(key, indexes, keep_fragment)
            if event_scoped or alias is None:
                continue
            result.add("url:" + alias)
        result.add("event:" + key)
    return result


def aliases(item):
    source = item["source"]
    event_scoped = source.get("identity_scope") == "event"
    if event_scoped and not item.get("event_id"):
        raise IssueError("A shared index source requires an explicit event identity")
    result = {"item:" + item["id"]}
    chosen, indexes = source_url_identity(source)
    keep_fragment = bool(source.get("permalink"))
    if not event_scoped:
        result.add("url:" + chosen)
    result.update(_event_aliases(item, indexes, keep_fragment, event_scoped))
    primary = source.get("primary_url")
    if primary and not event_scoped:
        alias = _article_alias(primary, indexes, keep_fragment=True)
        if alias is not None:
            result.add("url:" + alias)
    distribution = source.get("distribution", {})
    if (
        not event_scoped
        and source.get("primary_source_verified") is True
        and isinstance(distribution, dict)
        and distribution.get("url")
    ):
        alias = _article_alias(distribution["url"], indexes, keep_fragment)
        if alias is not None:
            result.add("url:" + alias)
    return result


def source_fingerprint(item):
    return hashlib.sha256(normalized(item["source"]["text"]).encode()).hexdigest()


def similarity(first, second):
    return len(first & second) / max(1, len(first | second))


def lexical_duplicate(first, second):
    if (
        first["source"].get("identity_scope") == "event"
        and second["source"].get("identity_scope") == "event"
        and first.get("event_id")
        and second.get("event_id")
        and first["event_id"] != second["event_id"]
    ):
        return False
    a, b = terms(first["source"]["text"]), terms(second["source"]["text"])
    title = similarity(terms(first["title"]), terms(second["title"]))
    if (
        source_fingerprint(first) == source_fingerprint(second)
        and min(len(a), len(b)) >= 8
        and title >= 0.35
    ):
        return True
    return (
        min(len(a), len(b)) >= 8
        and title >= 0.45
        and len(a & b) / min(len(a), len(b)) >= 0.78
    )


def meaningful_revision(old, new):
    """Require later primary-source evidence and a material version or fact change."""
    previous = old["source"].get("published_at")
    current = new["source"].get("published_at")
    if not previous or not current or timestamp(current) <= timestamp(previous):
        return False
    if source_fingerprint(old) == source_fingerprint(new):
        return False
    first, second = terms(old["source"]["text"]), terms(new["source"]["text"])
    versions = lambda text: set(re.findall(r"\b\d+\.\d+(?:\.\d+)?\b", text))
    changed_version = versions(new["source"]["text"]) - versions(old["source"]["text"])
    added = second - first
    return bool(changed_version) or (
        len(added) >= 8 and len(added) / max(1, len(second)) >= 0.25
    )


def features(item):
    result = terms(
        item["title"] + " " + item["source"]["text"][:1200] + " " + item["body"][:1200]
    )
    result.update(
        topic
        for topic in item["source"].get("topics", [])
        if isinstance(topic, str) and len(topic) <= 80
    )
    return sorted(result)[:160]


def advertising_score(item):
    value = normalized(item["title"] + " " + item["source"]["text"])
    markers = (
        "#реклама",
        "erid",
        "партнерская ссылка",
        "партнёрская ссылка",
        "промокод",
        "affiliate",
        "sponsored",
    )
    return min(1.0, 0.5 * sum(marker in value for marker in markers))
