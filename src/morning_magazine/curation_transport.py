"""Bounded JSON RPC through the existing tg-cli consumer, never Bot API polling."""

import json
import os
import selectors
import subprocess
import time
from types import SimpleNamespace

from .content import IssueError


def _read_ready_streams(selector, remaining, output, errors):
    for key, _ in selector.select(remaining):
        chunk = os.read(key.fileobj.fileno(), 8192)
        if not chunk:
            selector.unregister(key.fileobj)
            continue
        key.data.extend(chunk)
        if len(output) > 2_000_000 or len(errors) > 64_000:
            raise IssueError("Native hook response exceeds its budget")
        if b"\n" in output:
            return True
    return False


def _read_native_line(process, command, timeout):
    deadline, output, errors = time.monotonic() + timeout, bytearray(), bytearray()
    with selectors.DefaultSelector() as selector:
        selector.register(process.stdout, selectors.EVENT_READ, output)
        selector.register(process.stderr, selectors.EVENT_READ, errors)
        complete = False
        while selector.get_map() and not complete:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise subprocess.TimeoutExpired(command, timeout)
            complete = _read_ready_streams(selector, remaining, output, errors)
    return bytes(output).split(b"\n", 1)[0]


def native_hook(command, data, timeout=45):
    """The enrolled native hook cancels on stdin EOF: keep it open for its reply."""
    process = subprocess.Popen(
        command, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE
    )
    try:
        process.stdin.write(data + b"\n")
        process.stdin.flush()
        output = _read_native_line(process, command, timeout)
        process.stdin.close()
        process.wait(timeout=5)
        return SimpleNamespace(
            returncode=process.returncode, stdout=output
        )
    finally:
        if process.poll() is None:
            process.kill()
            process.wait()
        for stream in (process.stdin, process.stdout, process.stderr):
            if stream and not stream.closed:
                stream.close()


def _transport_result(profile, command, data):
    try:
        mode = profile.get("curation", {}).get("transport", "ctl")
        if mode == "native-hook":
            return native_hook(command, data)
        elif mode == "ctl":
            return subprocess.run(
                command, input=data, capture_output=True, timeout=45, check=False
            )
        else:
            raise IssueError("Unknown curation transport mode")
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise IssueError(
            f"Native curation transport unavailable: {type(exc).__name__}"
        ) from exc


def _decode_receipt(result):
    if len(result.stdout) > 2_000_000:
        raise IssueError("Native curation response exceeds its budget")
    try:
        receipt = json.loads(result.stdout)
    except (ValueError, UnicodeError) as exc:
        raise IssueError("Native curation transport did not return JSON") from exc
    uncertain = (
        isinstance(receipt, dict)
        and result.returncode == 75
        and (
            receipt.get("status") == "uncertain"
            or receipt.get("edit_status") == "uncertain"
        )
    )
    terminal = (
        isinstance(receipt, dict)
        and result.returncode == 1
        and (
            receipt.get("status") in ("failed", "expired")
            or receipt.get("edit_status") == "failed"
        )
    )
    if (
        (result.returncode and not uncertain and not terminal)
        or not isinstance(receipt, dict)
        or receipt.get("kind") != "curation"
    ):
        raise IssueError("Native curation request failed; inspect the native outbox")
    return receipt


def request(profile, envelope):
    command = profile.get("curation", {}).get("command")
    if (
        not isinstance(command, list)
        or not command
        or not all(isinstance(arg, str) and arg for arg in command)
    ):
        raise IssueError("curation.command must be an explicit native tg-ctl argv")
    data = json.dumps(envelope, ensure_ascii=False).encode()
    if len(data) > 60_000:
        raise IssueError("Curation request exceeds the native transport budget")
    return _decode_receipt(_transport_result(profile, command, data))


def deliver_pending(store, profile, now, transport=request):
    from .curation import scope

    receipts = []
    for envelope in store.pending_deliveries(profile["id"]):
        state = store.db.execute(
            "SELECT state FROM deliveries WHERE request_id=?", (envelope["request_id"],)
        ).fetchone()[0]
        operation = (
            envelope
            if state == "prepared"
            else {
                **scope(profile),
                "op": "status",
                "request_id": envelope["request_id"],
            }
        )
        receipt = transport(profile, operation)
        store.record_delivery(profile["id"], envelope["request_id"], receipt, now)
        receipts.append({"request_id": envelope["request_id"], **receipt})
    return receipts


def _event_identity_error(event):
    if not isinstance(event, dict):
        return "Event is not an object"
    if not isinstance(event.get("token"), str) or not isinstance(event.get("callback_id"), str):
        return "Event identity is malformed"
    return None


def _reconcile_event_delivery(store, profile, event, now, transport):
    from .curation import scope

    delivery = store.db.execute(
        "SELECT request_id,state FROM deliveries WHERE profile=? AND token=?",
        (profile["id"], event.get("token")),
    ).fetchone()
    if delivery and delivery["state"] != "delivered":
        confirmed = transport(
            profile,
            {**scope(profile), "op": "status", "request_id": delivery["request_id"]},
        )
        store.record_delivery(profile["id"], delivery["request_id"], confirmed, now)


def _event_ack(store, profile, event, now):
    try:
        previous = store.db.execute(
            "SELECT reason FROM rejected_callbacks WHERE callback_id=?",
            (event.get("callback_id"),),
        ).fetchone()
        if previous:
            return store.reject_event(profile, event, previous["reason"], now), True
        return store.apply_event(profile, event, now), False
    except IssueError as exc:
        return store.reject_event(profile, event, str(exc), now), True


def _receive_event(store, profile, event, now, transport):
    reason = _event_identity_error(event)
    if reason:
        return {"rejected": True, "acknowledged": False, "reason": reason}
    try:
        _reconcile_event_delivery(store, profile, event, now, transport)
    except IssueError as exc:
        return {
            "callback_id": event.get("callback_id"),
            "acknowledged": False, "reason": str(exc),
        }
    try:
        ack, rejected = _event_ack(store, profile, event, now)
    except IssueError as exc:
        return {
            "callback_id": event.get("callback_id"), "rejected": True,
            "acknowledged": False, "reason": str(exc),
        }
    native_ack = {key: value for key, value in ack.items() if key != "job_id"}
    store.prepare_edit(profile["id"], event, native_ack)
    try:
        accepted = transport(profile, native_ack)
        if (
            accepted.get("status") != "acknowledged"
            or accepted.get("callback_id") != ack["callback_id"]
        ):
            raise IssueError("Native curation acknowledgement is not confirmed")
        store.record_edit(
            profile, event["token"], ack["callback_id"],
            accepted.get("edit_status") or "accepted", now,
        )
    except IssueError as exc:
        return {
            "callback_id": ack["callback_id"], "rejected": rejected,
            "acknowledged": False, "reason": str(exc),
        }
    return {
        "callback_id": ack["callback_id"], "job_id": ack.get("job_id"),
        "acknowledged": True, "rejected": rejected,
    }


def receive(store, profile, now, wait_seconds=0, transport=request):
    from .curation import scope

    receipt = transport(
        profile,
        {**scope(profile), "op": "events", "limit": 50, "wait_seconds": wait_seconds},
    )
    if receipt.get("status") != "events" or not isinstance(receipt.get("events"), list):
        raise IssueError("Native curation events contract is invalid")
    return [
        _receive_event(store, profile, event, now, transport)
        for event in receipt["events"]
    ]


def reconcile_edits(store, profile, now, transport=request):
    """An accepted ack is not proof that Telegram displayed the saved choice."""
    from .curation import scope

    results = []
    rows = store.db.execute(
        "SELECT e.*,d.request_id FROM card_edits e JOIN deliveries d ON d.token=e.token WHERE e.profile=? AND e.state NOT IN ('delivered','failed') ORDER BY e.event_seq LIMIT 50",
        (profile["id"],),
    ).fetchall()
    for row in rows:
        try:
            if row["state"] == "prepared":
                accepted = transport(profile, json.loads(row["ack"]))
                if (
                    accepted.get("status") != "acknowledged"
                    or accepted.get("callback_id") != row["callback_id"]
                ):
                    raise IssueError("Native curation acknowledgement is not confirmed")
                store.record_edit(
                    profile,
                    row["token"],
                    row["callback_id"],
                    accepted.get("edit_status") or "accepted",
                    now,
                )
            receipt = transport(
                profile,
                {**scope(profile), "op": "status", "request_id": row["request_id"]},
            )
            store.record_delivery(profile["id"], row["request_id"], receipt, now)
            state = receipt.get("edit_status")
            if state in (None, "none"):
                state = "uncertain"
            store.record_edit(profile, row["token"], row["callback_id"], state, now)
            results.append({"callback_id": row["callback_id"], "edit_status": state})
        except IssueError as exc:
            results.append(
                {
                    "callback_id": row["callback_id"],
                    "confirmed": False,
                    "reason": str(exc),
                }
            )
    return results
