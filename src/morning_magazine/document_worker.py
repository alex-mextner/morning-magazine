"""Ubuntu PDF pull worker. A durable reservation precedes native tg --file.

Interrupted/queued sends are held, never invoked twice. The native outbox has
its own at-least-once policy; this worker does not replace it.
"""

import argparse
import base64
import fcntl
import hashlib
import importlib
import json
import os
import re
import sqlite3
import subprocess
import sys
import time
from pathlib import Path

from .content import IssueError, load_json
from .curation import destination
from .curation_documents import MAX_PDF

# EX_TEMPFAIL; the unit restarts only on this status (RestartForceExitStatus=75).
TRANSIENT_EXIT = 75
# Exit status of tg when its native outbox admitted the send without a receipt.
NATIVE_QUEUED_EXIT = 75
# The ssh client exits 255 on any error of its own, including a host key or login failure.
SSH_ERROR_EXIT = 255
# ssh errors about the host key or login; they win over a route message printed with them.
SSH_REJECTED = re.compile(
    r"Permission denied|Host key verification failed"
    r"|REMOTE HOST IDENTIFICATION HAS CHANGED|Too many authentication failures"
)
# ssh errors that mean the route is down or dropped mid-session.
SSH_ROUTE_DOWN = re.compile(
    r"Connection timed out|Connection refused|No route to host|Network is unreachable"
    r"|Could not resolve hostname|Temporary failure in name resolution"
    r"|Connection closed by|Connection reset by|Operation timed out"
    r"|closed by remote host|Broken pipe|not responding"
)
# A route outage that lasts longer than this is reported as a failure.
OUTAGE_GRACE_SECONDS = 600
# Failures further apart than this belong to separate outages. It exceeds the longest
# gap inside one outage: the restart delay (up to 5 minutes where a manager-wide
# RestartMaxDelaySec= backoff applies) plus one poll (TimeoutStartSec=4min).
OUTAGE_GAP_SECONDS = 600


class HandoffUnreachable(IssueError):
    """The newspaper host is unreachable, stalled or busy; a later poll retries."""


def argv(value):
    if (
        not isinstance(value, list)
        or not value
        or not all(isinstance(arg, str) and arg for arg in value)
    ):
        raise IssueError("Document worker commands must be trusted argument vectors")
    return value


def rpc(command, payload=None, maximum=14_000_000):
    data = json.dumps(payload).encode() if payload is not None else None
    try:
        result = subprocess.run(
            argv(command), input=data, capture_output=True, timeout=60, check=False
        )
    except subprocess.TimeoutExpired as exc:
        raise HandoffUnreachable("Document handoff timed out") from exc
    except OSError as exc:
        raise IssueError(f"Document handoff unavailable: {type(exc).__name__}") from exc
    if result.returncode == SSH_ERROR_EXIT:
        detail = " ".join(result.stderr.decode("utf-8", "replace").split())
        route_down = SSH_ROUTE_DOWN.search(detail) and not SSH_REJECTED.search(detail)
        error = HandoffUnreachable if route_down else IssueError
        raise error(f"Document handoff ssh error (exit 255): {detail[-300:]}")
    if result.returncode or len(result.stdout) > maximum:
        raise IssueError("Document handoff did not return a bounded successful receipt")
    return json.loads(result.stdout)


def native_environment(config):
    """Validate the native owner and pin that same credential snapshot for tg."""
    source = Path(config.get("native_source_root", ""))
    directory = Path(config.get("native_config_dir", ""))
    if not source.is_absolute() or not source.is_dir() or not directory.is_absolute():
        raise IssueError(
            "Document delivery needs trusted absolute native source and config paths"
        )
    source = source.resolve()
    sys.path.insert(0, str(source))
    try:
        native_config = importlib.import_module("tgcli.config.env")
        native_lock = importlib.import_module("tgcli.tg_ctl.lock")
        if any(
            not Path(module.__file__).resolve().is_relative_to(source)
            for module in (native_config, native_lock)
        ):
            raise IssueError(
                "Native Telegram helpers are outside the configured installation"
            )
        environment = {**native_config.load_env(directory), **os.environ}
        token, chat = environment.get("TG_BOT_TOKEN", ""), environment.get(
            "TG_CHAT_ID", ""
        )
        try:
            actual_chat = int(chat)
        except (TypeError, ValueError):
            actual_chat = None
        if (
            native_lock.bot_id_from_token(token) != config["bot_id"]
            or actual_chat != config["chat_id"]
        ):
            raise IssueError(
                "Native Telegram authentication does not match the verified newspaper owner"
            )
        environment.update(
            TG_BOT_TOKEN=token, TG_CHAT_ID=chat, TG_CTL_CONFIG_DIR=str(directory)
        )
        return environment
    except ImportError as exc:
        raise IssueError(
            "Native Telegram authentication helpers are unavailable"
        ) from exc
    finally:
        sys.path.pop(0)


def send_native(config, path, runner=subprocess.run, environment=None):
    environment = native_environment(config) if environment is None else environment
    command = argv(config.get("tg_command")) + [
        "--automated",
        "--topic",
        str(config["topic_id"]),
        "--file",
        str(path),
        "Morning Magazine — выпуск из выбранных материалов",
    ]
    try:
        result = runner(
            command, capture_output=True, timeout=120, check=False, env=environment
        )
    except (OSError, subprocess.TimeoutExpired):
        return {"status": "uncertain", "reason": "native_transport_outcome_unknown"}
    output = result.stdout or b""
    if isinstance(output, bytes):
        output = output.decode("utf-8", errors="replace")
    match = re.fullmatch(r"OK tg#([1-9][0-9]*)", output.strip())
    if result.returncode == 0 and match:
        return {"status": "delivered", "message_id": int(match.group(1))}
    if result.returncode == NATIVE_QUEUED_EXIT:
        return {"status": "queued", "reason": "native_outbox_receipt_pending"}
    return {
        "status": "uncertain",
        "reason": "native_receipt_not_confirmed",
        "native_exit": result.returncode,
    }


def connect(path):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    db = sqlite3.connect(path, timeout=30)
    path.chmod(0o600)
    db.row_factory = sqlite3.Row
    db.execute("PRAGMA journal_mode=WAL")
    db.execute("PRAGMA synchronous=FULL")
    db.execute(
        "CREATE TABLE IF NOT EXISTS documents (request_id TEXT PRIMARY KEY,job_id TEXT NOT NULL,sha256 TEXT NOT NULL,state TEXT NOT NULL,receipt TEXT)"
    )
    db.commit()
    return db


def validate_job(job, expected):
    if not isinstance(job, dict) or job.get("schema") != "morning-document@1":
        raise IssueError("Unknown document claim contract")
    if job.get("status") == "empty":
        return None
    if any(job.get(key) != value for key, value in expected.items()):
        raise IssueError(
            "Document claim does not match the canonical reader destination"
        )
    if (
        job.get("status") != "claimed"
        or not re.fullmatch(r"[a-f0-9]{24}", job.get("job_id", ""))
        or not re.fullmatch(r"[a-f0-9-]{36}", job.get("request_id", ""))
    ):
        raise IssueError("Document claim identity is invalid")
    if (
        not isinstance(job.get("pdf_base64"), str)
        or len(job["pdf_base64"]) > 13_333_336
    ):
        raise IssueError("Document claim exceeds the bounded PDF budget")
    try:
        data = base64.b64decode(job["pdf_base64"], validate=True)
    except ValueError as exc:
        raise IssueError("Document claim has invalid encoded bytes") from exc
    if (
        len(data) > MAX_PDF
        or not data.startswith(b"%PDF-")
        or hashlib.sha256(data).hexdigest() != job.get("sha256")
    ):
        raise IssueError("Document claim hash or content type is invalid")
    return data


def finish_settlement(config, db, receipt, transport):
    settled = transport(config["settle_command"], receipt, maximum=64_000)
    if (
        settled.get("schema") != "morning-document-settlement@1"
        or settled.get("job_id") != receipt["job_id"]
        or settled.get("status") != receipt["status"]
    ):
        raise IssueError("Canonical document settlement was not confirmed")
    with db:
        db.execute(
            "UPDATE documents SET state=? WHERE request_id=?",
            (receipt["status"], receipt["request_id"]),
        )


def run_once(config, db, spool, transport=rpc, sender=send_native):
    recipient = destination({"id": config.get("profile_id"), "curation": config})
    if type(config.get("topic_id")) is not int or config["topic_id"] <= 0:
        raise IssueError("Documents require the verified dedicated newspaper topic")
    for pending in db.execute(
        "SELECT * FROM documents WHERE state='settling'"
    ).fetchall():
        finish_settlement(config, db, json.loads(pending["receipt"]), transport)
    # Resolve and bind before a remote claim or local reservation can be orphaned.
    environment = native_environment(config) if sender is send_native else None
    job = transport(config["claim_command"])
    data = validate_job(job, recipient)
    if data is None:
        return {"status": "empty"}
    saved = db.execute(
        "SELECT * FROM documents WHERE request_id=?", (job["request_id"],)
    ).fetchone()
    if saved and (saved["job_id"] != job["job_id"] or saved["sha256"] != job["sha256"]):
        raise IssueError("Document request identity changed after reservation")
    if saved and saved["state"] in ("delivered", "queued", "uncertain", "failed"):
        return {
            "status": saved["state"],
            "job_id": job["job_id"],
            "held": saved["state"] != "delivered",
        }
    receipt = {
        "schema": "morning-document-receipt@1",
        "job_id": job["job_id"],
        "request_id": job["request_id"],
        "sha256": job["sha256"],
        **recipient,
    }
    if saved or job.get("claim_new") is not True:
        native = {
            "status": "uncertain",
            "reason": "prior_claim_has_no_confirmed_local_receipt",
        }
    else:
        spool = Path(spool).resolve()
        spool.mkdir(parents=True, exist_ok=True, mode=0o700)
        path = spool / (job["request_id"] + ".pdf")
        with path.open("xb") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        with db:
            db.execute(
                "INSERT INTO documents VALUES (?,?,?,?,?)",
                (job["request_id"], job["job_id"], job["sha256"], "reserved", None),
            )
        native = (
            sender(config, path, environment=environment)
            if sender is send_native
            else sender(config, path)
        )
    receipt.update(native)
    with db:
        db.execute(
            "INSERT INTO documents VALUES (?,?,?,?,?) ON CONFLICT(request_id) DO UPDATE SET state=excluded.state,receipt=excluded.receipt",
            (
                job["request_id"],
                job["job_id"],
                job["sha256"],
                "settling",
                json.dumps(receipt),
            ),
        )
    finish_settlement(config, db, receipt, transport)
    return {
        "status": receipt["status"],
        "job_id": job["job_id"],
        "message_id": receipt.get("message_id"),
    }


def record_route_failure(marker, now):
    """Record a route failure and return how long the current outage has lasted.

    The marker holds the outage start; its modification time is the latest failure,
    so a marker left behind by an earlier outage (pause, reboot) starts a new one.
    """
    try:
        last = marker.stat().st_mtime
        started = float(marker.read_text())
    except (FileNotFoundError, ValueError):
        last = started = None
    if last is None or now - last > OUTAGE_GAP_SECONDS:
        started = now
    marker.write_text(repr(started))
    return now - started


def main(argv=None):
    os.umask(0o077)
    parser = argparse.ArgumentParser(
        description="Deliver approved PDFs through the native owner Telegram CLI"
    )
    parser.add_argument("--config", required=True)
    parser.add_argument("--state", required=True)
    parser.add_argument("--spool", required=True)
    args = parser.parse_args(argv)
    db = None
    # One marker per instance: instances share the state path but not their route.
    outage = Path(f"{args.state}.{Path(args.config).stem}.outage")
    try:
        config = load_json(args.config)
        lock = Path(args.state + ".lock")
        lock.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        with lock.open("a+") as stream:
            fcntl.flock(stream, fcntl.LOCK_EX)
            db = connect(args.state)
            print(json.dumps(run_once(config, db, args.spool), ensure_ascii=False))
            outage.unlink(missing_ok=True)
        return 0
    except (IssueError, OSError, ValueError, KeyError, TypeError) as exc:
        print(
            json.dumps(
                {"error": str(exc), "type": type(exc).__name__}, ensure_ascii=False
            ),
            file=sys.stderr,
        )
        if (
            isinstance(exc, HandoffUnreachable)
            and record_route_failure(outage, time.time()) < OUTAGE_GRACE_SECONDS
        ):
            return TRANSIENT_EXIT
        return 2
    finally:
        if db:
            db.close()


if __name__ == "__main__":
    sys.exit(main())
