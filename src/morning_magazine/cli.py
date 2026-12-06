import argparse
import json
import os
import re
import sys
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from . import collectors, editor, ipp, layout, state, live_sources
from .content import (
    IssueError,
    digest,
    load_json,
    rejected_item,
    select_items,
    validate_item,
)
from .runlog import RunLog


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


def validate_payload(payload, args, profile):
    if not isinstance(payload, dict) or not isinstance(payload.get("items"), list):
        raise IssueError("Collector document must be an object with an items array")
    if payload.get("demo") and not args.demo:
        raise IssueError("Demo input requires --demo and cannot become ready")
    required_sources(payload, profile)


def build_payload(args, profile, now, assets):
    payload = (
        collectors.json_payload(args.input)
        if args.input
        else collectors.collect(profile, Path(args.profile).parent)
    )
    validate_payload(payload, args, profile)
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
    validate_payload(payload, args, profile)
    payload.setdefault("research_usage", payload.get("usage"))
    return payload


def cache_json(path, value):
    temporary = path.with_suffix(path.suffix + ".tmp")
    descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
        json.dump(value, stream, ensure_ascii=False)
    temporary.replace(path)


def editorial_response(cache, key, selected, profile, now):
    raw, attempted = cache / (key + ".response.json"), cache / (key + ".attempt")
    retry_after = cache / (key + ".retry-after")
    if raw.exists():
        return load_json(raw), raw
    editor.check_retry_after(retry_after, now)
    editor.require_api_key(profile)
    try:
        with attempted.open("x") as stream:
            stream.write(now.isoformat())
    except FileExistsError as exc:
        raise IssueError(
            f"Editorial outcome is uncertain; inspect {attempted} before another billed call"
        ) from exc
    try:
        response = editor.anthropic(
            editor._editorial_prompt(selected, profile), profile
        )
    except editor.ProviderRejected as exc:
        editor.record_retry_after(retry_after, exc, now)
        attempted.unlink()
        raise
    cache_json(raw, response)
    return response, raw


def edit_cached(args, profile, selected, day, now):
    if not args.edit:
        return selected, None
    cache = Path(args.output).resolve() / ".edit-cache"
    cache.mkdir(parents=True, exist_ok=True, mode=0o700)
    key = digest(
        {
            "date": day,
            "prompt": editor._editorial_prompt(selected, profile),
            "model": profile.get("model"),
        }
    )
    saved = cache / (key + ".json")
    if saved.exists():
        prior = load_json(saved)
        return prior["items"], prior["usage"]
    response, raw = editorial_response(cache, key, selected, profile, now)
    try:
        selected, usage = editor.edit(selected, profile, response=response)
    except IssueError as exc:
        raise IssueError(
            f"Editorial contract failed; inspect saved response {raw}"
        ) from exc
    cache_json(saved, {"items": selected, "usage": usage})
    return selected, usage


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


def validate_russian(body):
    letters = [x for x in body if x.isalpha()]
    cyrillic = sum("А" <= x <= "я" or x in "Ёё" for x in letters)
    if cyrillic < max(5, len(letters) * 0.35):
        raise IssueError("Production copy must be predominantly Russian")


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
    }


def printable_items(selected, rejected, profile, editing):
    if not selected:
        return []
    layout.register_fonts(profile)
    printable = []
    for item in selected:
        try:
            layout.check_glyphs([item], profile, include_copy=not editing)
        except IssueError as exc:
            rejected.append(rejected_item(item, f"invalid item: {exc}"))
        else:
            printable.append(item)
    return printable


def build(args, profile):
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
    payload = build_payload(args, profile, now, assets)
    seen = state.seen_events(connection, profile["id"], day)
    selected, rejected = select_items(
        payload.get("items", []), profile, now, seen, demo=args.demo, assets_root=assets
    )
    selected = printable_items(selected, rejected, profile, args.edit)
    if not selected:
        return no_stories(rejected, profile, day, payload)
    selected, usage = edit_cached(args, profile, selected, day, now)
    validate_copy(selected, assets, args.demo)
    lint = (
        {"skipped": "explicit draft"}
        if args.draft or args.demo
        else editor.lint(selected, profile)
    )
    draft = bool(args.draft or args.demo)
    receipt = {
        "profile": profile["id"],
        "date": day,
        "demo": bool(args.demo),
        "draft": draft,
        "items": selected,
        "rejected": rejected,
        "collection_failures": payload.get("collection_failures", []),
        "lint": lint,
        "usage": usage,
        "research_usage": payload.get("research_usage"),
        "research_cached": payload.get("research_cached"),
        "prepared_at": now.isoformat(),
    }
    content_hash = digest(
        {"profile": profile, "date": day, "items": selected, "draft": draft}
    )
    destination = (
        Path(args.output).resolve() / profile["id"] / (day + "-" + content_hash[:12])
    )
    destination.mkdir(parents=True, exist_ok=True)
    reader, booklet = destination / "reader-a5.pdf", destination / "booklet-a4.pdf"
    receipt["layout"] = layout.render(
        selected, profile, day, reader, assets, draft=draft
    )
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
        result = collectors.collect(profile, Path(args.profile).parent)
        if args.live:
            live = live_sources.collect_live(
                profile,
                datetime.now(ZoneInfo(profile.get("timezone", "Europe/Belgrade"))),
                args.assets or Path(args.output).parent,
            )
            result["items"].extend(live["items"])
            result["collection_failures"].extend(live["collection_failures"])
            result["research_usage"], result["research_cached"] = (
                live["usage"],
                live["research_cached"],
            )
        Path(args.output).parent.mkdir(parents=True, exist_ok=True)
        Path(args.output).write_text(
            json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8"
        )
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
