"""Daily owner digest and shared-consumer callback worker. No print route."""

import argparse
import fcntl
import json
import os
import sys
import time
from collections import Counter
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from zoneinfo import ZoneInfo

from . import (
    collectors,
    curation_cards,
    curation_transport,
    editor,
    layout,
    visual_quality,
)
from .cli import (
    cache_json,
    edit_cached,
    emit,
    profile_at,
    required_sources,
    validate_copy,
)
from .content import EXPECTED_FAILURES, IssueError, digest, load_json, timestamp
from .curation import Store, scope


@contextmanager
def state_lock(path, timeout=None):
    lock = Path(str(path) + ".lock")
    lock.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    descriptor = os.open(lock, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    with os.fdopen(descriptor, "a+") as stream:
        if timeout is None:
            fcntl.flock(stream, fcntl.LOCK_EX)
        else:
            deadline = time.monotonic() + timeout
            while True:
                try:
                    fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except BlockingIOError:
                    if time.monotonic() >= deadline:
                        raise StateBusy("Curation state is busy")
                    time.sleep(0.05)
        yield


class StateBusy(IssueError):
    pass


def clock(profile):
    return datetime.now(ZoneInfo(profile.get("timezone", "Europe/Belgrade")))


def import_payload(
    store, profile, payload, now, assets, output, operator_cards=False, bootstrap=None
):
    if (
        not isinstance(payload, dict)
        or not isinstance(payload.get("items"), list)
        or payload.get("demo")
    ):
        raise IssueError("Curation requires a genuine source payload")
    required_sources(payload, profile)
    if not bootstrap:
        from .telegram_intake import validate_payload_freshness

        validate_payload_freshness(
            payload, now, profile.get("timezone", "Europe/Belgrade")
        )
    mapping = store.ingest(payload["items"], profile, now, assets)
    if bootstrap:
        store.bootstrap_seen(
            profile["id"], [row["candidate_id"] for row in mapping], now, bootstrap
        )
    elif operator_cards:
        curation_cards.from_operator(
            store, profile, mapping, payload.get("cards"), output
        )
    return {"imported": mapping}


def collect(store, args, profile, now):
    assets = Path(
        args.assets or Path(args.output) / "sources" / profile["id"]
    ).resolve()
    payload = (
        load_json(args.input, max_bytes=20_000_000)
        if args.input
        else collectors.collect(
            profile, Path(args.profile).parent, assets_root=assets, now=now
        )
    )
    snapshot = (
        Path(args.output)
        / "curation-sources"
        / (now.strftime("%Y%m%dT%H%M%S") + "-" + digest(payload)[:12] + ".json")
    )
    snapshot.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    cache_json(snapshot, payload)
    result = import_payload(
        store,
        profile,
        payload,
        now,
        assets,
        args.output,
        operator_cards=args.operator_cards,
        bootstrap=args.bootstrap_seen,
    )
    result["snapshot"] = str(snapshot)
    return result


def _selected_items(snapshot):
    selected = []
    for row in snapshot:
        item, card = row["item"], row.get("card") or {}
        article = card.get("article")
        if article and article.get("origin") == "reviewed_operator_copy":
            item = {
                **item,
                "title": article["title"],
                "body": article["body"],
                "copy_locked": True,
            }
        else:
            item = {**item, "copy_locked": False}
        selected.append(item)
    return selected


def _edit_selected_items(selected, snapshot, args, profile, edition_day, now):
    usage, rejected = {}, []
    if editor.editable_items(selected) and profile.get("curation", {}).get(
        "edit_selected", False
    ):
        edit_args = SimpleNamespace(edit=True, output=args.output)
        selected, usage = edit_cached(
            edit_args,
            {**profile, "_curation_selected": True},
            selected,
            edition_day,
            now,
            rejected,
        )
        if rejected or len(selected) != len(snapshot):
            raise IssueError(
                "The selected edition editor omitted approved material; inspect the saved response"
            )
    elif editor.editable_items(selected):
        raise IssueError(
            "Approved raw-source articles need configured guarded article editing before assembly"
        )
    return selected, usage


def build_job(store, job, args, profile, now):
    edition_day = timestamp(job["created_at"]).date().isoformat()
    snapshot = json.loads(job["snapshot"])
    if not snapshot:
        raise IssueError("Selected edition has no approved items")
    folder = Path(args.output).resolve() / profile["id"] / ("selected-" + job["id"])
    folder.mkdir(parents=True, exist_ok=True, mode=0o700)
    receipt_path = folder / "receipt.json"
    if receipt_path.exists():
        receipt = load_json(receipt_path, max_bytes=20_000_000)
        if (
            receipt.get("selection_digest") != digest(snapshot)
            or receipt.get("status") != "preview"
        ):
            raise IssueError(
                "Selected edition receipt differs from its immutable approval snapshot"
            )
        from .state import file_hash

        if file_hash(receipt["reader_pdf"]) != receipt["pdf_hash"]:
            raise IssueError("Selected PDF changed after validation")
        store.update_job(job["id"], "built", receipt)
        return receipt
    store.update_job(job["id"], "building", {"selection_digest": digest(snapshot)})
    assets = Path(
        args.assets or Path(args.output) / "sources" / profile["id"]
    ).resolve()
    selected = _selected_items(snapshot)
    selected, usage = _edit_selected_items(
        selected, snapshot, args, profile, edition_day, now
    )
    validate_copy(selected, assets, False)
    lint = editor.lint(selected, profile)
    reader = folder / "Morning-Magazine.pdf"
    layout_receipt = layout.render_preview(
        selected, profile, edition_day, reader, assets
    )
    visual = visual_quality.inspect_pdf(
        reader, output_dir=folder / "visual", expected_pages=None
    )
    if visual.get("complete") is not True or visual.get("verdict") != "pass":
        cache_json(
            folder / "blocked.json",
            {
                "status": "blocked",
                "stage": "visual",
                "selection_digest": digest(snapshot),
                "visual": visual,
                "lint": lint,
            },
        )
        raise IssueError(
            "The selected material does not pass layout density; add articles or repair layout"
        )
    from .state import file_hash

    receipt = {
        "schema": "morning-selected-edition@1",
        "status": "preview",
        "print_ready": False,
        "job_id": job["id"],
        "selection_digest": digest(snapshot),
        "selection": snapshot,
        "items": selected,
        "lint": lint,
        "visual": visual,
        "layout": layout_receipt,
        "usage": usage,
        "reader_pdf": str(reader),
        "pdf_hash": file_hash(reader),
        "created_at": now.isoformat(),
    }
    cache_json(receipt_path, receipt)
    store.update_job(job["id"], "built", receipt)
    return receipt


def work_once(store, args, profile, wait_seconds=0):
    delivery = curation_transport.deliver_pending(store, profile, clock(profile))
    edits = curation_transport.reconcile_edits(store, profile, clock(profile))
    events = curation_transport.receive(store, profile, clock(profile), wait_seconds)
    built, failed = [], []
    for job in store.jobs(profile["id"]):
        if job["status"] in ("queued", "building"):
            try:
                built.append(build_job(store, job, args, profile, clock(profile)))
            except (IssueError, OSError, ValueError) as exc:
                store.update_job(job["id"], "failed", {"error": str(exc)})
                store.failure_notice(profile, job["id"], clock(profile))
                failed.append({"job_id": job["id"], "status": "failed"})
    if failed:
        delivery.extend(
            curation_transport.deliver_pending(store, profile, clock(profile))
        )
    return {
        "delivery": delivery,
        "edits": edits,
        "events": events,
        "built": built,
        "failed": failed,
    }


def parser():
    root = argparse.ArgumentParser(
        description="Reader-curated newspaper digest; printing stays separate and paused"
    )
    sub = root.add_subparsers(dest="command", required=True)
    for name in (
        "import",
        "digest",
        "worker",
        "status",
        "document-claim",
        "document-settle",
        "retry",
    ):
        p = sub.add_parser(name)
        p.add_argument("--profile", required=True)
        p.add_argument("--state", required=True)
        p.add_argument("--output", required=True)
        p.add_argument("--assets")
        if name in ("import", "digest"):
            p.add_argument("--input")
            p.add_argument(
                "--operator-cards",
                action="store_true",
                help="Use reviewed card copy in this explicit operator input",
            )
            p.add_argument(
                "--bootstrap-seen",
                choices=("previously_delivered_pdf", "previously_ready_edition"),
            )
        if name == "digest":
            p.add_argument("--collect", action="store_true")
            p.add_argument(
                "--edit",
                action="store_true",
                help="Allow a cached billed short-card edit",
            )
            p.add_argument("--limit", type=int, default=10)
        if name == "worker":
            p.add_argument("--once", action="store_true")
        if name == "retry":
            p.add_argument("--job", required=True)
            p.add_argument("--reason", required=True)
    return root


def retry_job(args, profile, store):
    row = store.db.execute(
        "SELECT * FROM jobs WHERE id=? AND profile=?", (args.job, profile["id"])
    ).fetchone()
    if (
        not row
        or row["status"] != "failed"
        or not args.reason.strip()
        or len(args.reason) > 300
    ):
        raise IssueError(
            "Explicit repair requires one failed job and a short reason"
        )
    previous = json.loads(row["result"])
    if previous.get("document_receipt"):
        raise IssueError(
            "Native document failure requires receipt reconciliation before a new delivery"
        )
    if store.jobs(profile["id"]):
        raise IssueError("Another selected edition is already active")
    for selected in json.loads(row["snapshot"]):
        decision = store.db.execute(
            "SELECT choice,event_seq FROM decisions WHERE profile=? AND candidate=?",
            (profile["id"], selected["candidate_id"]),
        ).fetchone()
        if (
            not decision
            or decision["choice"] != "include"
            or decision["event_seq"] != selected["event_seq"]
        ):
            raise IssueError(
                "The failed edition no longer has its exact reader approvals"
            )
    with store.db:
        store.db.execute(
            "UPDATE jobs SET status='queued',result=? WHERE id=?",
            (
                json.dumps(
                    {"repair_reason": args.reason, "previous_failure": previous}
                ),
                args.job,
            ),
        )
    return {"status": "queued", "job_id": args.job, "reason": args.reason}


def digest_once(args, profile, store, now):
    scope(profile)
    gathered = (
        collect(store, args, profile, now) if args.collect or args.input else None
    )
    editing, failure = None, None
    if args.edit:
        try:
            editing = curation_cards.prepare(
                store, profile, now, args.output, args.limit
            )
        except EXPECTED_FAILURES as exc:
            # Stored cards already passed the full gate and delivering them bills
            # nothing, so they go out despite the editing failure; the run fails after.
            failure = exc
    try:
        envelopes = store.prepare_digest(profile, now, args.limit)
        delivery = curation_transport.deliver_pending(store, profile, now)
    except EXPECTED_FAILURES as exc:
        if failure is None:
            raise
        raise IssueError(f"{exc}; card editing had failed before: {failure}") from exc
    if failure is not None:
        statuses = dict(Counter(str(receipt.get("status")) for receipt in delivery))
        raise IssueError(
            f"{failure}; the digest was still prepared ({len(envelopes)} messages)"
            f" and handed to delivery (receipts by status: {statuses})"
        ) from failure
    return {
        "prepared": len(envelopes),
        "collected": gathered,
        "editing": editing,
        "delivery": delivery,
    }


def dispatch(args, profile, store):
    now = clock(profile)
    if args.command == "document-claim":
        from .curation_documents import claim

        return claim(store, profile, args.output, now)
    if args.command == "document-settle":
        from .curation_documents import settle

        data = sys.stdin.buffer.read(64_001)
        if len(data) > 64_000:
            raise IssueError("Document receipt exceeds its bounded contract")
        return settle(store, profile, json.loads(data))
    if args.command == "retry":
        return retry_job(args, profile, store)
    if args.command == "import":
        if args.operator_cards and not args.input:
            raise IssueError(
                "Operator card copy requires an explicit reviewed input file"
            )
        return collect(store, args, profile, now)
    if args.command == "digest":
        return digest_once(args, profile, store, now)
    if args.command == "worker":
        return work_once(store, args, profile, 0 if args.once else 25)
    return {
        "candidates": store.db.execute(
            "SELECT COUNT(*) FROM candidates WHERE profile=?", (profile["id"],)
        ).fetchone()[0],
        "selected": [row["id"] for row in store.selected(profile["id"])],
        "pending_deliveries": len(store.pending_deliveries(profile["id"])),
        "card_edits": dict(
            store.db.execute(
                "SELECT state,COUNT(*) FROM card_edits WHERE profile=? GROUP BY state",
                (profile["id"],),
            ).fetchall()
        ),
        "jobs": store.jobs(profile["id"]),
    }


def main(argv=None):
    os.umask(0o077)
    args = parser().parse_args(argv)
    store = None
    try:
        profile = profile_at(args.profile)
        store = Store(args.state, timeout=5 if args.command == "document-claim" else 30)
        while True:
            with state_lock(
                args.state, timeout=35 if args.command == "document-claim" else None
            ):
                result = dispatch(args, profile, store)
            if args.command != "worker" or args.once:
                emit(result)
                break
            if result["events"] or result["built"]:
                emit(
                    {"callbacks": len(result["events"]), "built": len(result["built"])}
                )
            time.sleep(0.2)
        return 0
    except StateBusy:
        emit({"schema": "morning-document@1", "status": "empty", "busy": True})
        return 0
    except EXPECTED_FAILURES as exc:
        print(
            json.dumps(
                {"error": str(exc), "type": type(exc).__name__}, ensure_ascii=False
            ),
            file=sys.stderr,
        )
        return 2
    finally:
        if store:
            store.close()


if __name__ == "__main__":
    sys.exit(main())
