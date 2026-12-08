"""At-most-once reservation. An uncertain submission is never auto-retried."""

import hashlib
import json
import os
import re
import sqlite3
import subprocess
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

from .content import IssueError, event_keys
from . import ipp


def file_hash(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def connect(path):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    connection = sqlite3.connect(path, timeout=20)
    connection.row_factory = sqlite3.Row
    connection.execute("PRAGMA journal_mode=WAL")
    connection.execute(
        "CREATE TABLE IF NOT EXISTS editions (profile TEXT, day TEXT, status TEXT, content_hash TEXT, pdf_hash TEXT, pdf TEXT, receipt TEXT, job_id TEXT, reserved_at TEXT, PRIMARY KEY(profile,day))"
    )
    connection.commit()
    return connection


def seen_events(connection, profile, day):
    since = (datetime.fromisoformat(day) - timedelta(days=30)).date().isoformat()
    rows = connection.execute(
        "SELECT receipt FROM editions WHERE profile=? AND day>=? AND day<? AND status IN ('submitted','reserved','uncertain')",
        (profile, since, day),
    )
    return {
        event
        for row in rows
        for item in json.loads(row["receipt"])["items"]
        for event in event_keys(item)
    }


def save(connection, profile, day, content_hash, pdf, receipt, status):
    connection.execute("BEGIN IMMEDIATE")
    old = connection.execute(
        "SELECT status FROM editions WHERE profile=? AND day=?", (profile, day)
    ).fetchone()
    if old and old["status"] in ("reserved", "submitted", "uncertain"):
        connection.rollback()
        raise IssueError("Edition crossed the print boundary and is immutable")
    if old and old["status"] == "ready" and status == "draft":
        connection.rollback()
        raise IssueError("A draft cannot replace a ready edition")
    connection.execute(
        "INSERT INTO editions(profile,day,status,content_hash,pdf_hash,pdf,receipt) VALUES(?,?,?,?,?,?,?) ON CONFLICT(profile,day) DO UPDATE SET status=excluded.status,content_hash=excluded.content_hash,pdf_hash=excluded.pdf_hash,pdf=excluded.pdf,receipt=excluded.receipt",
        (
            profile,
            day,
            status,
            content_hash,
            file_hash(pdf),
            str(Path(pdf).resolve()),
            json.dumps(receipt, ensure_ascii=False),
        ),
    )
    connection.commit()


def print_command(profile, row):
    printer = profile.get("printer", "")
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}", printer):
        raise IssueError("A CUPS printer queue must be configured")
    return [
        "lp",
        "-d",
        printer,
        "-o",
        "media=A4",
        "-o",
        "sides=two-sided-short-edge",
        "-o",
        "print-color-mode=color",
        "-o",
        "print-quality=4",
        "-o",
        "print-scaling=none",
        "-t",
        f"morning-{profile['id']}-{row['day']}-{row['content_hash'][:10]}",
        "-",
    ]


def skip_unsubmitted(connection, profile, day, receipt):
    connection.execute("BEGIN IMMEDIATE")
    prior = connection.execute(
        "SELECT status,content_hash,pdf FROM editions WHERE profile=? AND day=?",
        (profile, day),
    ).fetchone()
    if prior and prior["status"] in ("reserved", "submitted", "uncertain"):
        connection.rollback()
        raise IssueError("Edition crossed the print boundary and is immutable")
    if prior:
        replacement = {**receipt, "superseded_edition": dict(prior)}
        connection.execute(
            "UPDATE editions SET status='skipped',receipt=? WHERE profile=? AND day=?",
            (json.dumps(replacement, ensure_ascii=False), profile, day),
        )
    connection.commit()


def print_window(profile, day, now):
    zone = ZoneInfo(profile.get("timezone", "Europe/Belgrade"))
    now = (now or datetime.now(zone)).astimezone(zone)
    if day != now.date().isoformat():
        raise IssueError("Only today's edition may be submitted")
    hour, minute = map(int, profile.get("print_time", "11:00").split(":"))
    starts = now.replace(hour=hour, minute=minute, second=0, microsecond=0)
    window_open = (
        starts
        <= now
        < starts + timedelta(minutes=profile.get("print_window_minutes", 20))
    )
    return now, window_open


def ready_pdf(connection, profile, day):
    row = connection.execute(
        "SELECT * FROM editions WHERE profile=? AND day=?", (profile["id"], day)
    ).fetchone()
    if not row or row["status"] != "ready":
        status = row["status"] if row else "missing"
        raise IssueError(
            f"No unsubmitted ready edition (status={status}); drafts and uncertain jobs cannot print"
        )
    pdf_bytes = Path(row["pdf"]).read_bytes()
    if hashlib.sha256(pdf_bytes).hexdigest() != row["pdf_hash"]:
        raise IssueError("Print PDF changed after validation")
    if len(pdf_bytes) > 20_000_000:
        raise IssueError("Print PDF exceeds 20 MB")
    return row, pdf_bytes


def cups_submit(argv, pdf_bytes, runner):
    runner = runner or subprocess.run
    result = runner(
        argv,
        input=pdf_bytes,
        capture_output=True,
        timeout=45,
        check=False,
        env={**os.environ, "LC_ALL": "C"},
    )
    output = result.stdout or b""
    if isinstance(output, bytes):
        output = output.decode("utf-8", errors="replace")
    match = re.search(r"request id is ([\w.-]+-\d+)", output)
    if result.returncode != 0 or not match:
        detail = getattr(result, "stderr", b"") or b""
        if isinstance(detail, bytes):
            detail = detail.decode("utf-8", errors="replace")
        raise IssueError(
            f"CUPS outcome uncertain (exit {result.returncode}): {detail[:1000]}"
        )
    job_id = match.group(1)
    return job_id


def submit(connection, profile, day, dry_run=False, now=None, runner=None):
    if (
        profile.get("curation", {}).get("enabled")
        and profile.get("curation", {}).get("printing_enabled") is not True
    ):
        return {
            "status": "paused",
            "reason": "reader_paused_printing",
            "dry_run": dry_run,
        }
    now, window_open = print_window(profile, day, now)
    prior = connection.execute(
        "SELECT status,job_id FROM editions WHERE profile=? AND day=?",
        (profile["id"], day),
    ).fetchone()
    if not prior:
        return {"status": "skipped", "reason": "no_edition", "dry_run": dry_run}
    if prior["status"] == "submitted":
        return {
            "status": "skipped",
            "reason": "already_submitted",
            "job_id": prior["job_id"],
            "dry_run": dry_run,
        }
    if prior["status"] == "skipped":
        return {"status": "skipped", "reason": "edition_skipped", "dry_run": dry_run}
    row, pdf_bytes = ready_pdf(connection, profile, day)
    if not dry_run and not window_open:
        raise IssueError("Outside today's print window; late catch-up is disabled")
    validation = ipp.validate(profile) if profile.get("printer_uri") else None
    argv = None if validation else print_command(profile, row)
    if dry_run:
        return {
            "dry_run": True,
            "window_open": window_open,
            "command": argv,
            "ipp": validation,
            "status": row["status"],
        }
    connection.execute("BEGIN IMMEDIATE")
    changed = connection.execute(
        "UPDATE editions SET status='reserved',reserved_at=? WHERE profile=? AND day=? AND status='ready' AND content_hash=?",
        (now.isoformat(), profile["id"], day, row["content_hash"]),
    ).rowcount
    connection.commit()
    if changed != 1:
        raise IssueError("Another process reserved this edition")
    try:
        if validation:
            job_id = ipp.send(
                profile,
                pdf_bytes,
                f"morning-{profile['id']}-{day}-{row['content_hash'][:10]}",
            )
        else:
            job_id = cups_submit(argv, pdf_bytes, runner)
        connection.execute(
            "UPDATE editions SET status='submitted',job_id=? WHERE profile=? AND day=?",
            (job_id, profile["id"], day),
        )
        connection.commit()
        return {
            "status": "submitted",
            "job_id": job_id,
            "physical_print_confirmed": False,
        }
    except Exception as exc:
        receipt = json.loads(row["receipt"])
        receipt["print_failure"] = {
            "type": type(exc).__name__,
            "detail": str(exc)[:1500],
            "at": now.isoformat(),
        }
        connection.execute(
            "UPDATE editions SET status='uncertain',receipt=? WHERE profile=? AND day=?",
            (json.dumps(receipt, ensure_ascii=False), profile["id"], day),
        )
        connection.commit()
        raise IssueError(
            f"Print outcome uncertain ({type(exc).__name__}: {str(exc)[:1500]}); no automatic retry; inspect private SQLite receipt print_failure"
        ) from exc
