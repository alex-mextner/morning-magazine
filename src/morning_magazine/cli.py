import argparse
import fcntl
import json
import os
import re
import sys
import tempfile
from contextlib import contextmanager
from datetime import date, datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from . import collectors, editor, ipp, layout, state, live_sources, visual_quality
from .content import (
    IssueError,
    digest,
    load_json,
    rejected_item,
    select_items,
    validate_item,
    validate_russian,
)
from .runlog import RunLog

SOURCE_SNAPSHOT_MAX_BYTES = 20_000_000
EDITORIAL_REQUEST_MAX_BYTES = 20_000_000


def emit(value):
    print(json.dumps(value, ensure_ascii=False, indent=2))


def profile_at(path):
    profile = load_json(path)
    if not re.fullmatch(r"[a-z][a-z0-9_-]{0,39}", profile.get("id", "")):
        raise IssueError("Profile id must be a short lowercase identifier")
    ZoneInfo(profile.get("timezone", "Europe/Belgrade"))
    return profile


def required_sources(payload, profile):
    failures = [
        x for x in payload.get("collection_failures", []) if not x.get("optional")
    ]
    if failures and not profile.get("allow_partial_sources", False):
        raise IssueError(
            "Required source collection failed: "
            + json.dumps(failures, ensure_ascii=False)
        )


def validate_payload(payload, args, profile, now=None):
    from .telegram_intake import validate_payload_freshness

    if not isinstance(payload, dict) or not isinstance(payload.get("items"), list):
        raise IssueError("Collector document must be an object with an items array")
    if payload.get("demo") and not args.demo:
        raise IssueError("Demo input requires --demo and cannot become ready")
    if now is not None:
        validate_payload_freshness(
            payload, now, profile.get("timezone", "Europe/Belgrade")
        )
    required_sources(payload, profile)


def build_payload(args, profile, now, assets, input_payload=None):
    if args.input:
        payload = (
            input_payload
            if input_payload is not None
            else collectors.json_payload(args.input)
        )
    else:
        payload = collectors.collect(
            profile, Path(args.profile).parent, assets_root=assets, now=now
        )
    validate_payload(payload, args, profile, now)
    if args.live:
        live = live_sources.collect_live(profile, now, assets)
        payload["items"].extend(live["items"])
        payload.setdefault("collection_failures", []).extend(
            live["collection_failures"]
        )
        payload["research_usage"], payload["research_cached"] = (
            live["usage"],
            live["research_cached"],
        )
    validate_payload(payload, args, profile, now)
    payload.setdefault("research_usage", payload.get("usage"))
    return payload


def cache_bytes(value, max_bytes=None, description="Source snapshot"):
    data = json.dumps(value, ensure_ascii=False).encode("utf-8")
    if max_bytes is not None and len(data) > max_bytes:
        raise IssueError(
            f"{description} exceeds {max_bytes / 1_000_000:g} MB; reduce source intake"
        )
    return data


def cache_json(path, value, max_bytes=None, description="Source snapshot"):
    data = cache_bytes(value, max_bytes, description)
    descriptor, filename = tempfile.mkstemp(prefix=path.name + ".", dir=path.parent)
    temporary = Path(filename)
    try:
        with os.fdopen(descriptor, "wb") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        temporary.replace(path)
    finally:
        temporary.unlink(missing_ok=True)


def frozen_payload(args, profile, now, assets, day):
    if not args.edit:
        return build_payload(args, profile, now, assets), now
    explicit_input = Path(args.input).resolve() if args.input else None
    input_payload = collectors.json_payload(explicit_input) if explicit_input else None
    identity = {
        "date": day,
        "profile": profile,
        "input": str(explicit_input) if explicit_input else None,
        "input_content": digest(input_payload) if explicit_input else None,
        "live": bool(args.live),
        "demo": bool(args.demo),
        "assets": str(assets),
    }
    key = digest(identity)
    folder = Path(args.output).resolve() / ".source-cache"
    folder.mkdir(parents=True, exist_ok=True, mode=0o700)
    path = folder / (key + ".json")
    if path.exists():
        snapshot = load_json(path, max_bytes=SOURCE_SNAPSHOT_MAX_BYTES)
        if snapshot.get("identity") != identity:
            raise IssueError("Frozen source identity does not match this build")
        payload = snapshot["payload"]
        validate_payload(payload, args, profile, now)
        return payload, datetime.fromisoformat(snapshot["collected_at"])
    payload = build_payload(args, profile, now, assets, input_payload=input_payload)
    # No editor can have received an empty input. Retry only this degraded case;
    # preserve nonempty partial intake once a billed attempt may have begun.
    if payload["items"] or not payload.get("collection_failures"):
        cache_json(
            path,
            {"identity": identity, "collected_at": now.isoformat(), "payload": payload},
            max_bytes=SOURCE_SNAPSHOT_MAX_BYTES,
        )
    return payload, now


def prepare_editorial_request(cache, key, selected, profile, now, context=None):
    prompt = editor.request_prompt(
        context if context is not None else selected, profile
    )
    request = {
        "schema": "morning-magazine/editorial-request@1",
        "cache_key": key,
        "model": profile.get("model", "claude-sonnet-5-5"),
        "max_tokens": 12000,
        "prompt": prompt,
        "items": selected,
        "selection": context if context is not None else selected,
        "profile_id": profile.get("id"),
        "edition_date": now.astimezone(
            ZoneInfo(profile.get("timezone", "Europe/Belgrade"))
        )
        .date()
        .isoformat(),
        "created_at": now.isoformat(),
    }
    request["request_digest"] = digest(request)
    path = cache / (key + ".request.json")
    if path.exists():
        saved = load_json(path, max_bytes=EDITORIAL_REQUEST_MAX_BYTES)
        stored_digest = saved.pop("request_digest", None)
        if stored_digest != digest(saved):
            raise IssueError("Saved editorial request digest does not match")
        if any(
            saved.get(field) != request[field]
            for field in ("cache_key", "model", "prompt", "max_tokens")
        ):
            raise IssueError(
                "Saved editorial request does not match its cache identity"
            )
    return prompt, path, request


@contextmanager
def editorial_admission(cache):
    descriptor = os.open(
        cache / ".admission.lock", os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600
    )
    with os.fdopen(descriptor, "a+") as lock:
        os.fchmod(lock.fileno(), 0o600)
        fcntl.flock(lock, fcntl.LOCK_EX)
        yield


def _attempt_request(attempted):
    path = attempted.with_suffix(".request.json")
    if not path.exists():
        return {}
    request = load_json(path, max_bytes=EDITORIAL_REQUEST_MAX_BYTES)
    if not isinstance(request, dict):
        raise IssueError(f"Uncertain editorial request is invalid; inspect {path}")
    stored_digest = request.pop("request_digest", None)
    if stored_digest != digest(request) or request.get("cache_key") != attempted.stem:
        raise IssueError(
            f"Uncertain editorial request digest does not match; inspect {path}"
        )
    return request


def _attempt_reader(request):
    reader = request.get("profile_id")
    if reader is not None:
        if not isinstance(reader, str) or not re.fullmatch(
            r"[a-z][a-z0-9_-]{0,39}", reader
        ):
            raise IssueError("Uncertain editorial request has invalid reader metadata")
        return reader
    selection = request.get("selection", request.get("items", []))
    if not isinstance(selection, list) or not selection:
        return None
    audiences = [
        item.get("audience") if isinstance(item, dict) else None for item in selection
    ]
    if any(not isinstance(value, str) or not value for value in audiences):
        return None
    readers = set(audiences) - {"public"}
    return next(iter(readers)) if len(readers) == 1 else None


def _attempt_day(attempted, request, zone):
    days = []
    try:
        if "edition_date" in request:
            value = request["edition_date"]
            parsed = date.fromisoformat(value)
            if parsed.isoformat() != value:
                raise ValueError("invalid edition date")
            days.append(parsed)
        for value in (
            request.get("created_at"),
            attempted.read_text(encoding="utf-8").strip(),
        ):
            if value is None:
                continue
            stamp = datetime.fromisoformat(value)
            if stamp.tzinfo is None:
                raise ValueError("missing timezone")
            days.append(stamp.astimezone(zone).date())
    except (TypeError, ValueError, OverflowError) as exc:
        raise IssueError(
            f"Editorial outcome is uncertain; inspect {attempted} before another billed call"
        ) from exc
    if not days or len(set(days)) != 1:
        raise IssueError(
            f"Editorial outcome is uncertain; inspect {attempted} before another billed call"
        )
    return days[0]


def check_editorial_attempts(cache, profile, now):
    zone = ZoneInfo(profile.get("timezone", "Europe/Belgrade"))
    today = now.astimezone(zone).date()
    for attempted in sorted(cache.glob("*.attempt")):
        if attempted.with_suffix(".response.json").exists():
            continue
        request = _attempt_request(attempted)
        reader = _attempt_reader(request)
        if (
            reader is not None
            and profile.get("id") is not None
            and reader != profile["id"]
        ):
            continue
        if _attempt_day(attempted, request, zone) < today:
            continue
        raise IssueError(
            f"Editorial outcome is uncertain; inspect {attempted} before another billed call"
        )


def write_editorial_request(path, request):
    if path.exists():
        previous = load_json(path, max_bytes=EDITORIAL_REQUEST_MAX_BYTES)
        if previous != request:
            history = path.parent / ".request-history"
            history.mkdir(mode=0o700, exist_ok=True)
            prior = history / f"{path.stem}-{digest(previous)}.json"
            if prior.exists():
                if load_json(prior, max_bytes=EDITORIAL_REQUEST_MAX_BYTES) != previous:
                    raise IssueError("Saved editorial request history does not match")
            else:
                cache_json(
                    prior, previous, EDITORIAL_REQUEST_MAX_BYTES, "Editorial request"
                )
    cache_json(path, request, EDITORIAL_REQUEST_MAX_BYTES, "Editorial request")


def reserve_editorial_request(attempted, request_path, request, now):
    # Reject oversized input before reserving a call or changing its audit record.
    cache_bytes(request, EDITORIAL_REQUEST_MAX_BYTES, "Editorial request")
    try:
        descriptor = os.open(attempted, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    except FileExistsError as exc:
        raise IssueError(
            f"Editorial outcome is uncertain; inspect {attempted} before another billed call"
        ) from exc
    try:
        with os.fdopen(descriptor, "w") as stream:
            stream.write(now.isoformat())
            stream.flush()
            os.fsync(stream.fileno())
        write_editorial_request(request_path, request)
    except Exception:
        # This process owns the new marker and has not dispatched the provider.
        attempted.unlink(missing_ok=True)
        raise


def editorial_response(cache, key, selected, profile, now, context=None):
    raw, attempted = cache / (key + ".response.json"), cache / (key + ".attempt")
    retry_after = cache / (key + ".retry-after")
    with editorial_admission(cache):
        prompt, request_path, request = prepare_editorial_request(
            cache, key, selected, profile, now, context
        )
        if raw.exists():
            return load_json(raw), raw
        editor.check_retry_after(retry_after, now)
        editor.require_api_key(profile)
        check_editorial_attempts(cache, profile, now)
        reserve_editorial_request(attempted, request_path, request, now)
    try:
        response = editor.anthropic(prompt, profile, max_tokens=12000)
    except editor.ProviderRejected as exc:
        editor.record_retry_after(retry_after, exc, now)
        attempted.unlink()
        raise
    cache_json(raw, response)
    return response, raw


# Distinct rejected answers for one input that are re-requested; the next one
# stays cached, so reruns of that input stop billing until it is inspected.
REJECTED_RESPONSE_RETRIES = 3


def quarantine_editorial_response(cache, raw, response):
    """Keep a response that cannot satisfy the digest card contract for audit,
    and remove it from replay so the next request bills again. No parser
    correction can make a well-formed but contract-violating proposal
    acceptable, so the certain outcome releases the attempt marker. Once more
    than REJECTED_RESPONSE_RETRIES rejected responses for the same input are
    kept, the newest one also stays cached and reruns replay it. Returns the
    kept path and whether the next request will bill again."""
    folder = cache / ".response-rejected"
    folder.mkdir(exist_ok=True, mode=0o700)
    stem = raw.name[: -len(".response.json")]
    kept = folder / f"{stem}-{digest(response)}.json"
    cache_json(kept, response)
    if len(list(folder.glob(f"{stem}-*.json"))) > REJECTED_RESPONSE_RETRIES:
        return kept, False
    # Under the admission lock no concurrent run sees a half-removed outcome.
    # The marker goes first: a crash between the two unlinks must leave a
    # replayable response, never an attempt marker without an outcome.
    with editorial_admission(cache):
        (cache / (stem + ".attempt")).unlink(missing_ok=True)
        raw.unlink(missing_ok=True)
    return kept, True


def edit_cached(args, profile, selected, day, now, rejected=None):
    if not args.edit:
        return selected, None
    editable = editor.editable_items(selected)
    if not editable:
        return selected, {}
    if not profile.get("_curation_selected") and not editor.full_copy_limit(
        selected, profile
    ):
        return editor.locked_selection(selected, rejected)
    cache = Path(args.output).resolve() / ".edit-cache"
    cache.mkdir(parents=True, exist_ok=True, mode=0o700)
    key = digest(
        {
            "date": day,
            "prompt": editor.request_prompt(selected, profile),
            "model": profile.get("model", "claude-sonnet-5-5"),
            "locked_quotes": sum(
                bool(item.get("quote"))
                for item in selected
                if editor.copy_is_locked(item)
            ),
        }
    )
    saved = cache / (key + ".json")
    response, raw = editorial_response(cache, key, editable, profile, now, selected)
    try:
        # Reapply cached copy to current immutable metadata, including locked items.
        completed, usage = editor.edit(
            selected, profile, response=response, rejected=rejected
        )
        edited = editor.editable_items(completed)
    except IssueError as exc:
        raise IssueError(
            f"Editorial contract failed; inspect saved response {raw}"
        ) from exc
    cache_json(saved, {"items": edited, "usage": usage})
    return completed, usage


def validate_copy(selected, assets, demo):
    for item in selected:
        validate_item(item, assets)
        if not demo:
            try:
                validate_russian(item["body"])
            except IssueError as exc:
                raise IssueError(
                    f"{item['id']}: production copy is not predominantly Russian; inspect the input and saved editorial cache"
                ) from exc


def check_existing_build(connection, profile, day, preview):
    prior = connection.execute(
        "SELECT status FROM editions WHERE profile=? AND day=?", (profile["id"], day)
    ).fetchone()
    if prior and prior["status"] in ("reserved", "submitted", "uncertain"):
        raise IssueError(
            "Today's edition crossed the print boundary; rebuilding is disabled"
        )
    if prior and prior["status"] == "ready" and preview:
        raise IssueError(
            "A preview cannot replace a ready edition; use a separate preview database"
        )


def no_stories(rejected, profile, day, payload):
    if any(row["reason"].startswith("invalid item:") for row in rejected):
        raise IssueError(
            "No valid stories remain: " + json.dumps(rejected, ensure_ascii=False)
        )
    return {
        "status": "skipped",
        "reason": "no_eligible_stories",
        "profile": profile["id"],
        "date": day,
        "rejected": rejected,
        "collection_failures": payload.get("collection_failures", []),
        "collector_receipts": payload.get("collector_receipts", []),
        "usage": payload.get("editorial_usage"),
    }


def skip_build(connection, rejected, profile, day, payload):
    result = no_stories(rejected, profile, day, payload)
    state.skip_unsubmitted(connection, profile["id"], day, result)
    return result


def printable_items(selected, rejected, profile, editing):
    if not selected:
        return []
    layout.register_fonts(profile)
    printable = []
    for item in selected:
        try:
            layout.check_glyphs(
                [item],
                profile,
                include_copy=not editing or editor.copy_is_locked(item),
            )
        except IssueError as exc:
            rejected.append(rejected_item(item, f"invalid item: {exc}"))
        else:
            printable.append(item)
    return printable


def production_items(selected, rejected, profile, assets, demo):
    result = []
    for item in selected:
        try:
            validate_copy([item], assets, demo)
            layout.check_glyphs([item], profile, include_copy=True)
        except IssueError as exc:
            rejected.append(rejected_item(item, f"invalid item: {exc}"))
        else:
            result.append(item)
    return result


def preflight_locked_copy(selected, rejected, profile, assets, demo):
    locked = [item for item in selected if editor.copy_is_locked(item)]
    if not locked:
        return selected
    valid = production_items(locked, rejected, profile, assets, demo)
    fitted, deferred = layout.fit_items(valid, profile, assets)
    rejected.extend(deferred)
    accepted = {item["id"] for item in fitted}
    return [
        item
        for item in selected
        if not editor.copy_is_locked(item) or item["id"] in accepted
    ]


def publication_lint(args, selected, rejected, profile, day):
    if args.draft or args.demo:
        return {"skipped": "explicit draft"}
    try:
        return editor.lint(selected, profile)
    except editor.LintFailure as exc:
        folder = Path(args.output).resolve() / profile["id"] / "failed"
        folder.mkdir(parents=True, exist_ok=True, mode=0o700)
        path = folder / f"{day}-{digest(selected)[:12]}-lint.json"
        cache_json(
            path,
            {
                "status": "failed",
                "stage": "textlint",
                "items": selected,
                "rejected": rejected,
                "lint": {"complete": False, "articles": exc.articles},
                "error": str(exc),
            },
        )
        raise IssueError(
            f"TextLint blocked publication; private diagnostics: {path}"
        ) from exc


def selection_receipt(items):
    return [
        {
            "id": item["id"],
            "category": item["category"],
            "reason": "eligible source; topic-balanced selection; complete copy fits",
            "exceptional_override": item["category"]
            in ("politics", "science", "spacex", "tesla")
            and item.get("importance", 0) >= 95,
        }
        for item in items
    ]


def fit_for_publication(args, selected, rejected, profile, day, assets):
    fitted, deferred = layout.fit_items(selected, profile, assets)
    rejected.extend(deferred)
    if fitted:
        return fitted
    folder = Path(args.output).resolve() / profile["id"] / "failed"
    folder.mkdir(parents=True, exist_ok=True, mode=0o700)
    path = folder / f"{day}-{digest(selected)[:12]}-layout.json"
    cache_json(
        path,
        {
            "status": "failed",
            "stage": "layout",
            "items": selected,
            "rejected": rejected,
        },
    )
    raise IssueError(
        f"No complete stories fit the edition; private diagnostics: {path}"
    )


def require_publication_density(receipt, destination, draft):
    if not draft and (
        receipt["visual"].get("complete") is not True
        or receipt["visual"].get("verdict") != "pass"
    ):
        cache_json(
            destination / "receipt.json",
            {**receipt, "status": "blocked", "stage": "visual"},
        )
        raise IssueError(
            f"Layout density blocks publication; inspect {destination / 'visual'}"
        )


def require_automatic_build_allowed(args, profile):
    if profile.get("curation", {}).get("enabled") and not (args.demo or args.draft):
        raise IssueError(
            "This reader uses Telegram selections; assemble the approved queue through curation"
        )


def build(args, profile):
    require_automatic_build_allowed(args, profile)
    now = datetime.now(ZoneInfo(profile.get("timezone", "Europe/Belgrade")))
    day = args.date or now.date().isoformat()
    datetime.fromisoformat(day)
    if day != now.date().isoformat() and not args.demo:
        raise IssueError("Production builds must target today's local date")
    connection = state.connect(args.state)
    check_existing_build(connection, profile, day, args.draft or args.demo)
    default_assets = (
        Path(args.input).parent
        if args.input
        else Path(args.output) / "sources" / profile["id"]
    )
    assets = Path(args.assets or default_assets).resolve()
    payload, collected_at = frozen_payload(args, profile, now, assets, day)
    seen = state.seen_events(connection, profile["id"], day)
    selected, rejected = select_items(
        payload.get("items", []),
        profile,
        collected_at,
        seen,
        demo=args.demo,
        assets_root=assets,
        candidate_limit=(
            profile.get("editorial_candidate_limit", 16) if args.edit else None
        ),
        apply_budget=False,
    )
    selected = printable_items(selected, rejected, profile, args.edit)
    if args.edit:
        selected = preflight_locked_copy(selected, rejected, profile, assets, args.demo)
    if not selected:
        return skip_build(connection, rejected, profile, day, payload)
    selected, usage = edit_cached(args, profile, selected, day, now, rejected)
    payload["editorial_usage"] = usage
    selected = production_items(selected, rejected, profile, assets, args.demo)
    if not selected:
        return skip_build(connection, rejected, profile, day, payload)
    selected = fit_for_publication(args, selected, rejected, profile, day, assets)
    lint = publication_lint(args, selected, rejected, profile, day)
    draft = bool(args.draft or args.demo)
    receipt = {
        "profile": profile["id"],
        "date": day,
        "demo": bool(args.demo),
        "draft": draft,
        "items": selected,
        "rejected": rejected,
        "collection_failures": payload.get("collection_failures", []),
        "collector_receipts": payload.get("collector_receipts", []),
        "lint": lint,
        "usage": usage,
        "research_usage": payload.get("research_usage"),
        "research_cached": payload.get("research_cached"),
        "prepared_at": now.isoformat(),
        "selection": selection_receipt(selected),
    }
    content_hash = digest(
        {"profile": profile, "date": day, "items": selected, "draft": draft}
    )
    edition_root = Path(args.output).resolve() / profile["id"]
    edition_root.mkdir(parents=True, exist_ok=True, mode=0o700)
    # Only state.save publishes these new files; an older ready row stays intact.
    destination = Path(
        tempfile.mkdtemp(prefix=day + "-" + content_hash[:12] + "-", dir=edition_root)
    )
    reader, booklet = destination / "reader-a5.pdf", destination / "booklet-a4.pdf"
    receipt["layout"] = layout.render(
        selected, profile, day, reader, assets, draft=draft
    )
    receipt["visual"] = visual_quality.inspect_pdf(
        reader, output_dir=destination / "visual", expected_pages=4
    )
    require_publication_density(receipt, destination, draft)
    layout.impose(reader, booklet)
    receipt["content_hash"] = content_hash
    (destination / "receipt.json").write_text(
        json.dumps(receipt, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    (destination / "copy.txt").write_text(
        "\n\n".join(x["title"] + "\n" + x["body"] for x in selected), encoding="utf-8"
    )
    state.save(
        connection,
        profile["id"],
        day,
        content_hash,
        booklet,
        receipt,
        "draft" if draft else "ready",
    )
    return {
        "status": "draft" if draft else "ready",
        "items": len(selected),
        "rejected": rejected,
        "reader_pdf": str(reader),
        "booklet_pdf": str(booklet),
        "receipt": str(destination / "receipt.json"),
        "content_hash": content_hash,
    }


def parser():
    root = argparse.ArgumentParser(
        description="Source-backed Russian personal newspaper"
    )
    sub = root.add_subparsers(dest="command", required=True)
    for command in ("build", "collect", "print", "status", "printer-check", "research"):
        p = sub.add_parser(command)
        p.add_argument("--profile", required=True)
        if command in ("build", "print", "status"):
            p.add_argument("--state", default="state/morning.sqlite3")
        if command in ("build", "print"):
            p.add_argument("--date")
        if command == "build":
            p.add_argument("--input")
            p.add_argument("--assets")
            p.add_argument("--output", default="output")
            p.add_argument(
                "--edit",
                action="store_true",
                help="Explicit billed Anthropic copy edit",
            )
            p.add_argument(
                "--live",
                action="store_true",
                help="Explicit billed primary-source discovery",
            )
            p.add_argument(
                "--draft",
                action="store_true",
                help="Skip TextLint for an unprintable draft",
            )
            p.add_argument(
                "--demo", action="store_true", help="Reference fixtures; never ready"
            )
        elif command == "print":
            p.add_argument(
                "--dry-run",
                action="store_true",
                help="Validate without reserving or printing",
            )
        elif command in ("collect", "research"):
            p.add_argument("--output", required=True)
            if command == "collect":
                p.add_argument(
                    "--live",
                    action="store_true",
                    help="Explicit billed web discovery with primary-source extraction",
                )
                p.add_argument("--assets")
            if command == "research":
                p.add_argument("--query", required=True)
    return root


def dispatch(args, profile):
    if args.command == "build":
        emit(build(args, profile))
    elif args.command == "collect":
        now = datetime.now(ZoneInfo(profile.get("timezone", "Europe/Belgrade")))
        assets = args.assets or Path(args.output).parent
        result = collectors.collect(
            profile, Path(args.profile).parent, assets_root=assets, now=now
        )
        if args.live:
            live = live_sources.collect_live(
                profile,
                now,
                assets,
            )
            result["items"].extend(live["items"])
            result["collection_failures"].extend(live["collection_failures"])
            result["research_usage"], result["research_cached"] = (
                live["usage"],
                live["research_cached"],
            )
        Path(args.output).parent.mkdir(parents=True, exist_ok=True)
        cache_json(Path(args.output), result)
        required_sources(result, profile)
        emit(
            {
                "items": len(result["items"]),
                "collection_failures": result["collection_failures"],
                "output": args.output,
            }
        )
    elif args.command == "print":
        day = (
            args.date
            or datetime.now(ZoneInfo(profile.get("timezone", "Europe/Belgrade")))
            .date()
            .isoformat()
        )
        emit(
            state.submit(state.connect(args.state), profile, day, dry_run=args.dry_run)
        )
    elif args.command == "status":
        rows = state.connect(args.state).execute(
            "SELECT profile,day,status,content_hash,job_id,reserved_at FROM editions WHERE profile=? ORDER BY day DESC LIMIT 30",
            (profile["id"],),
        )
        emit([dict(row) for row in rows])
    elif args.command == "printer-check":
        emit(ipp.validate(profile))
    elif args.command == "research":
        result = editor.anthropic(
            "Find primary sources for this newspaper assignment. Preserve source URLs, dates, citations and uncertainty. Do not turn promises into completed events. Assignment: "
            + args.query,
            profile,
            search=True,
        )
        Path(args.output).parent.mkdir(parents=True, exist_ok=True)
        Path(args.output).write_text(
            json.dumps(
                {"provider_response": result, "requires_editorial_normalization": True},
                ensure_ascii=False,
                indent=2,
            ),
            encoding="utf-8",
        )
        emit(
            {
                "output": args.output,
                "requires_editorial_normalization": True,
                "usage": result.get("usage", {}),
            }
        )


def main(argv=None):
    os.umask(0o077)
    args = parser().parse_args(argv)
    log = RunLog(args.command)
    code = 0
    try:
        profile = profile_at(args.profile)
        log.write("profile_loaded", profile=profile["id"])
        dispatch(args, profile)
    except (IssueError, OSError, json.JSONDecodeError, KeyError, ValueError) as exc:
        print(
            json.dumps(
                {"error": str(exc), "type": type(exc).__name__}, ensure_ascii=False
            ),
            file=sys.stderr,
        )
        log.write("error", error_type=type(exc).__name__)
        code = 2
    except BaseException as exc:
        code = 130 if isinstance(exc, KeyboardInterrupt) else 1
        log.write("unexpected_failure", error_type=type(exc).__name__)
        raise
    finally:
        log.finish(code)
    return code


if __name__ == "__main__":
    sys.exit(main())
