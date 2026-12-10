"""Short source-backed copy with the same real four-engine publication gate."""

from pathlib import Path

from . import editor
from .cli import cache_json, editorial_response, quarantine_editorial_response
from .content import EXPECTED_FAILURES, IssueError, digest, rejected_item, validate_russian


def save(store, profile, candidate_id, title, summary, origin, output):
    validate_russian(summary)
    row = store.candidate(profile["id"], candidate_id)
    item = {**row["item"], "title": title, "body": summary}
    if len(summary.split()) > editor.CARD_SUMMARY_WORD_LIMIT:
        raise IssueError(
            f"Digest summary exceeds {editor.CARD_SUMMARY_WORD_LIMIT} words"
        )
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


# A provider answer that breaks the card contract is usually a one-off; one
# immediate re-request, for the cards still missing, keeps the daily digest
# from failing on it while bounding the billed calls of a single run.
CARD_ROUNDS = 2


class QuarantinedResponse(IssueError):
    def __init__(self, message, kept, retry, raw):
        if retry:
            where = f"kept at {kept} and the next run re-requests it"
        else:
            where = f"kept at {kept} and still replays from {raw} until it is inspected"
        super().__init__(f"{message}; the response is {where}")
        self.retry = retry


def prepare(store, profile, now, output, limit=10):
    prepared, usages, failure, skipped = 0, [], None, []
    for _ in range(CARD_ROUNDS):
        try:
            count, spent, failure_now = _prepare_round(
                store, profile, now, output, limit, skipped
            )
        except EXPECTED_FAILURES as exc:
            if failure is None:
                raise
            raise IssueError(f"{exc}; before that: {failure}") from exc
        failure = failure_now
        prepared += count
        usages.append(spent)
        if failure is None:
            result = {"prepared": prepared, "usage": _total_usage(usages)}
            if skipped:
                result["locked_skipped"] = skipped
            return result
        if not failure.retry:
            break
    raise failure


def _total_usage(usages):
    if len(usages) == 1:
        return usages[0]
    total = {}
    for usage in usages:
        for name, value in usage.items():
            if type(value) is int:
                total[name] = total.get(name, 0) + value
    return total


def _save_locked(store, profile, items, output, skipped):
    """Locked copy (meme cards) is never rewritten, so its own title and body go
    through the same card gate without a provider call. Copy the gate refuses is
    reported once and skipped; an unavailable check or a TextLint configuration
    error still stops the run."""
    refused = {entry["id"] for entry in skipped}
    items = [item for item in items if item["id"] not in refused]
    if items:
        editor._lint_command(profile)
    saved = 0
    for item in items:
        try:
            save(
                store,
                profile,
                item["id"],
                item["title"],
                item["body"],
                "locked_source_copy",
                output,
            )
        except editor.LintFailure as exc:
            if not isinstance(exc, editor.LintRejection):
                raise
            skipped.append({"id": item["id"], "reason": str(exc)})
            continue
        except IssueError as exc:
            skipped.append({"id": item["id"], "reason": str(exc)})
            continue
        saved += 1
    return saved


def _prepare_round(store, profile, now, output, limit, skipped):
    """Request and save the missing cards once. Returns the saved count, the
    provider usage and a QuarantinedResponse when the answer broke the contract."""
    ranked = store.ranked(profile, now, limit, require_card=False)
    missing = [store.candidate(profile["id"], row["candidate_id"]) for row in ranked]
    missing = [row for row in missing if not row["card"]]
    items, locked = [], []
    for row in missing:
        item = {**row["item"], "id": row["id"], "copy_locked": False}
        (locked if editor.copy_is_locked(item) else items).append(item)
    # Asking the model for locked items would make a compliant answer fail
    # candidate validation, so they keep their own copy instead.
    locked_saved = _save_locked(store, profile, locked, output, skipped)
    if not items:
        return locked_saved, {}, None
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
    try:
        edited, usage = editor.edit(items, mode, response=response, rejected=rejected)
    except editor.EditorialContractError as exc:
        kept, retry = quarantine_editorial_response(cache, raw, response)
        failure = QuarantinedResponse(
            f"Digest editor response is not a usable contract ({exc.__cause__})",
            kept,
            retry,
            raw,
        )
        return locked_saved, response.get("usage", {}), failure
    # The response digest names the answer both in the live cache and, after a
    # quarantine, in .response-rejected/, so the provenance survives the move.
    origin = f"provider_response:{key}-{digest(response)}"
    saved = locked_saved
    # Save the accepted cards before failing on the rejected ones: the next
    # request then asks only for the missing candidates instead of the whole pool.
    # Any other LintFailure (an unavailable or incomplete check) says nothing
    # about the copy: it stops the round at once, bounding a hung checker to one
    # timeout, and leaves the answer cached.
    for item in edited:
        try:
            save(store, profile, item["id"], item["title"], item["body"], origin, output)
        except editor.LintRejection as exc:
            rejected.append(rejected_item(item, f"invalid item: {exc}"))
            continue
        saved += 1
    if not rejected:
        return saved, usage, None
    # A saved response replays forever; a complete but contract-violating one
    # must not wedge the daily digest. Keep it for audit and request the missing
    # cards again.
    kept, retry = quarantine_editorial_response(cache, raw, response)
    reasons = "; ".join(
        dict.fromkeys(f"{entry['title']}: {entry['reason']}" for entry in rejected)
    )
    failure = QuarantinedResponse(
        f"Digest editor contract is incomplete ({reasons})", kept, retry, raw
    )
    return saved, usage, failure
