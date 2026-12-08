"""Short source-backed copy with the same real four-engine publication gate."""

from pathlib import Path

from . import editor
from .cli import cache_json, editorial_response, validate_russian
from .content import IssueError, digest


def save(store, profile, candidate_id, title, summary, origin, output):
    validate_russian(summary)
    row = store.candidate(profile["id"], candidate_id)
    item = {**row["item"], "title": title, "body": summary}
    if len(summary.split()) > 80:
        raise IssueError("Digest summary exceeds 80 words")
    if (
        item["source"].get("evidence_kind") == "telegram_report"
        and item["source"]["author"].casefold() not in summary.casefold()
    ):
        raise IssueError("Telegram-only card lost its source attribution")
    try:
        report = editor.lint([item], profile)
    except editor.LintFailure as exc:
        folder = Path(output) / "curation-failed"
        folder.mkdir(parents=True, exist_ok=True, mode=0o700)
        cache_json(
            folder / (candidate_id + "-lint.json"),
            {"candidate_id": candidate_id, "articles": exc.articles, "error": str(exc)},
        )
        raise
    card = {
        "title": title,
        "summary": summary,
        "origin": origin,
        "source_fingerprint": row["fingerprint"],
    }
    if origin == "reviewed_operator_copy":
        validate_russian(row["item"]["body"])
        card["article"] = {
            "title": row["item"]["title"],
            "body": row["item"]["body"],
            "origin": origin,
        }
    store.save_card(profile["id"], candidate_id, card, report)


def from_operator(store, profile, mapping, cards, output):
    if not isinstance(cards, list):
        raise IssueError("Operator cards must be an array")
    by_source = {row["id"]: row["candidate_id"] for row in mapping}
    used = set()
    for card in cards:
        if (
            not isinstance(card, dict)
            or card.get("id") not in by_source
            or card["id"] in used
        ):
            raise IssueError("Operator card must identify one unique imported source")
        used.add(card["id"])
        candidate = by_source[card["id"]]
        existing = store.candidate(profile["id"], candidate)
        if existing["card"]:
            continue
        save(
            store,
            profile,
            candidate,
            card["title"],
            card["summary"],
            "reviewed_operator_copy",
            output,
        )


def prepare(store, profile, now, output, limit=10):
    ranked = store.ranked(profile, now, limit, require_card=False)
    missing = [store.candidate(profile["id"], row["candidate_id"]) for row in ranked]
    missing = [row for row in missing if not row["card"]]
    if not missing:
        return {"prepared": 0, "usage": {}}
    items = [{**row["item"], "id": row["id"], "copy_locked": False} for row in missing]
    mode = {**profile, "_curation_cards": True}
    cache = Path(output).resolve() / ".edit-cache"
    cache.mkdir(parents=True, exist_ok=True, mode=0o700)
    key = digest(
        {
            "purpose": "curation_cards",
            "prompt": editor.request_prompt(items, mode),
            "model": profile.get("model"),
        }
    )
    response, raw = editorial_response(cache, key, items, mode, now, items)
    rejected = []
    edited, usage = editor.edit(items, mode, response=response, rejected=rejected)
    if rejected or len(edited) != len(items):
        raise IssueError(f"Digest editor contract is incomplete; inspect {raw}")
    for item in edited:
        save(
            store,
            profile,
            item["id"],
            item["title"],
            item["body"],
            "provider_response:" + raw.name,
            output,
        )
    return {"prepared": len(edited), "usage": usage}
