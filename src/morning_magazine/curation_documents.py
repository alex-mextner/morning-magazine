"""Bounded PDF handoff; selection is consumed only by a confirmed owner receipt."""

import base64
import hashlib
import json
from pathlib import Path

from .content import IssueError, digest
from .curation import scope, destination

MAX_PDF = 10_000_000


def approved_destination(snapshot, profile):
    expected = destination(profile)
    if not snapshot or any(row.get("destination") != expected for row in snapshot):
        raise IssueError(
            "Document destination differs from the immutable reader approval"
        )
    return expected


def claim(store, profile, output, now):
    scope(profile)
    row = store.db.execute(
        "SELECT * FROM jobs WHERE profile=? AND status IN ('built','delivering') ORDER BY created_at LIMIT 1",
        (profile["id"],),
    ).fetchone()
    if not row:
        return {"schema": "morning-document@1", "status": "empty"}
    result = json.loads(row["result"])
    visual = result.get("visual", {})
    if (
        result.get("status") != "preview"
        or result.get("print_ready") is not False
        or visual.get("complete") is not True
        or visual.get("verdict") != "pass"
        or result.get("lint", {}).get("complete") is not True
    ):
        raise IssueError("Document handoff requires the complete text and visual gates")
    snapshot = json.loads(row["snapshot"])
    recipient = approved_destination(snapshot, profile)
    if digest(snapshot) != result.get("selection_digest"):
        raise IssueError("Document selection identity changed")
    expected = (
        Path(output).resolve()
        / profile["id"]
        / ("selected-" + row["id"])
        / "Morning-Magazine.pdf"
    )
    path = Path(result["reader_pdf"]).resolve()
    if path != expected or not path.is_file() or path.stat().st_size > MAX_PDF:
        raise IssueError("Document is outside the owned bounded edition artifact")
    data = path.read_bytes()
    actual_hash = hashlib.sha256(data).hexdigest()
    if not data.startswith(b"%PDF-") or actual_hash != result.get("pdf_hash"):
        raise IssueError("Document bytes differ from their validated receipt")
    result.setdefault("document_claimed_at", now.isoformat())
    store.update_job(row["id"], "delivering", result)
    return {
        "schema": "morning-document@1",
        **recipient,
        "status": "claimed",
        "job_id": row["id"],
        "claim_new": row["status"] == "built",
        "previous_receipt": result.get("document_receipt"),
        "request_id": row["delivery_id"],
        "selection_digest": result["selection_digest"],
        "sha256": actual_hash,
        "filename": "Morning-Magazine-" + row["id"] + ".pdf",
        "pdf_base64": base64.b64encode(data).decode(),
    }


def settle(store, profile, receipt):
    expected = scope(profile)
    if (
        not isinstance(receipt, dict)
        or receipt.get("schema") != "morning-document-receipt@1"
    ):
        raise IssueError("Unknown document receipt contract")
    row = store.db.execute(
        "SELECT * FROM jobs WHERE id=? AND profile=?",
        (receipt.get("job_id"), profile["id"]),
    ).fetchone()
    if not row or row["status"] not in ("delivering", "delivered", "failed"):
        raise IssueError("Document receipt has no claimed selected edition")
    recipient = approved_destination(json.loads(row["snapshot"]), profile)
    result = json.loads(row["result"])
    for key, value in (
        ("request_id", row["delivery_id"]),
        ("sha256", result["pdf_hash"]),
        ("bot_id", expected["bot_id"]),
        ("chat_id", expected["chat_id"]),
        ("topic_id", profile["curation"].get("topic_id")),
        ("profile_id", recipient["profile_id"]),
        ("owner_id", recipient["owner_id"]),
    ):
        if receipt.get(key) != value:
            raise IssueError(
                "Document receipt does not match the claimed owner artifact"
            )
    status = receipt.get("status")
    if status not in ("delivered", "uncertain", "failed", "queued"):
        raise IssueError("Unknown document delivery status")
    if status == "delivered" and (
        type(receipt.get("message_id")) is not int or receipt["message_id"] <= 0
    ):
        raise IssueError("Document delivery lacks a confirmed native message ID")
    prior = result.get("document_receipt")
    if row["status"] in ("delivered", "failed"):
        if prior != receipt:
            raise IssueError("A confirmed document receipt is immutable")
        return {
            "schema": "morning-document-settlement@1",
            "status": row["status"],
            "job_id": row["id"],
        }
    result["document_receipt"] = receipt
    store.update_job(
        row["id"], status if status in ("delivered", "failed") else "delivering", result
    )
    return {
        "schema": "morning-document-settlement@1",
        "status": status,
        "job_id": row["id"],
    }
