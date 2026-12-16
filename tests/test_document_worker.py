import base64
import copy
import hashlib
import io
import json
import subprocess
import sys
import tempfile
import time
import unittest
import os
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from morning_magazine.content import IssueError
from morning_magazine import document_worker as worker

DATA = b"%PDF-1.4\nunit fixture\n"
JOB = {
    "schema": "morning-document@1",
    "status": "claimed",
    "job_id": "a" * 24,
    "request_id": "12345678-1234-1234-1234-123456789abc",
    "claim_new": True,
    "sha256": hashlib.sha256(DATA).hexdigest(),
    "pdf_base64": base64.b64encode(DATA).decode(),
    "profile_id": "reader",
    "owner_id": 42,
    "chat_id": 42,
    "bot_id": "100",
    "topic_id": 5,
}
CONFIG = {
    "profile_id": "reader",
    "owner_id": 42,
    "chat_id": 42,
    "bot_id": "100",
    "topic_id": 5,
    "tg_command": ["tg"],
    "claim_command": ["claim"],
    "settle_command": ["settle"],
}


class DocumentWorkerTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.db = worker.connect(Path(self.temporary.name) / "documents.sqlite3")
        self.calls = []
        self.claimed = False
        self.settled = None
        self.drop_settlement = False

    def tearDown(self):
        self.db.close()
        self.temporary.cleanup()

    def transport(self, command, receipt=None, maximum=None):
        if command == ["claim"]:
            if self.settled == "delivered":
                return {"schema": "morning-document@1", "status": "empty"}
            job = {**JOB, "claim_new": not self.claimed}
            self.claimed = True
            return job
        if self.drop_settlement:
            raise IssueError("settlement connection dropped")
        self.settled = receipt["status"]
        return {
            "schema": "morning-document-settlement@1",
            "status": receipt["status"],
            "job_id": receipt["job_id"],
        }

    def sender(self, config, path):
        self.calls.append(str(path))
        self.assertEqual(path.read_bytes(), DATA)
        self.assertTrue(path.is_relative_to(Path(self.temporary.name)))
        return {"status": "delivered", "message_id": 123}

    def run_worker(self, sender=None):
        return worker.run_once(
            CONFIG,
            self.db,
            Path(self.temporary.name) / "spool",
            self.transport,
            sender or self.sender,
        )

    def test_delivery_has_one_native_invocation_and_exact_receipt(self):
        self.assertEqual(self.run_worker()["message_id"], 123)
        self.assertEqual(self.run_worker()["status"], "empty")
        self.assertEqual(len(self.calls), 1)

    def test_settlement_disconnect_replays_receipt_without_resending_pdf(self):
        self.drop_settlement = True
        with self.assertRaises(IssueError):
            self.run_worker()
        self.drop_settlement = False
        self.assertEqual(self.run_worker()["status"], "empty")
        self.assertEqual(len(self.calls), 1)

    def test_prior_claim_without_journal_is_held_not_sent(self):
        self.claimed = True
        self.assertEqual(self.run_worker()["status"], "uncertain")
        self.assertEqual(self.calls, [])

    def test_native_outbox_admission_is_not_delivery_or_resend_permission(self):
        def queued(config, path):
            self.calls.append(str(path))
            return {"status": "queued"}

        self.assertEqual(self.run_worker(queued)["status"], "queued")
        self.assertTrue(self.run_worker(queued)["held"])
        self.assertEqual(len(self.calls), 1)

    def test_exact_native_success_parser_and_queued_result(self):
        def reply(code, text):
            return lambda *args, **kwargs: SimpleNamespace(
                returncode=code, stdout=text.encode()
            )

        self.assertEqual(
            worker.send_native(
                CONFIG, Path("fixture.pdf"), reply(0, "OK tg#123\n"), environment={}
            )["message_id"],
            123,
        )
        self.assertEqual(
            worker.send_native(
                CONFIG, Path("fixture.pdf"), reply(75, "queued"), environment={}
            )["status"],
            "queued",
        )
        self.assertEqual(
            worker.send_native(
                CONFIG, Path("fixture.pdf"), reply(0, "not a receipt"), environment={}
            )["status"],
            "uncertain",
        )

    def test_invalid_pdf_hash_is_rejected(self):
        with self.assertRaises(IssueError):
            worker.validate_job(
                {**JOB, "sha256": "0" * 64},
                worker.destination({"id": "reader", "curation": CONFIG}),
            )

    def test_canonical_destination_mismatch_is_rejected_before_send(self):
        for field, changed in (
            ("profile_id", "another-reader"),
            ("bot_id", "200"),
            ("owner_id", 99),
            ("chat_id", 99),
            ("topic_id", 6),
        ):

            def wrong_profile(command, receipt=None, maximum=None):
                return {**JOB, field: changed}

            with self.assertRaisesRegex(IssueError, "canonical reader destination"):
                worker.run_once(
                    CONFIG,
                    self.db,
                    Path(self.temporary.name) / "spool",
                    wrong_profile,
                    self.sender,
                )
        self.assertEqual(self.calls, [])
        self.assertEqual(
            self.db.execute("SELECT COUNT(*) FROM documents").fetchone()[0], 0
        )

    def test_native_owner_is_checked_before_claim_and_pinned_for_send(self):
        root = Path(self.temporary.name)
        config = {
            **CONFIG,
            "native_source_root": str(root),
            "native_config_dir": str(root / "config"),
        }
        credentials = {"TG_BOT_TOKEN": "100:public-test-fixture", "TG_CHAT_ID": "42"}
        modules = {
            "tgcli.config.env": SimpleNamespace(
                __file__=str(root / "tgcli/config/env.py"),
                load_env=lambda directory: dict(credentials),
            ),
            "tgcli.tg_ctl.lock": SimpleNamespace(
                __file__=str(root / "tgcli/tg_ctl/lock.py"),
                bot_id_from_token=lambda token: token.partition(":")[0],
            ),
        }
        with patch.object(
            worker.importlib, "import_module", side_effect=modules.__getitem__
        ), patch.dict(os.environ, {}, clear=True):
            pinned = worker.native_environment(config)
            credentials["TG_CHAT_ID"] = "99"

            def runner(command, **kwargs):
                self.assertEqual(kwargs["env"]["TG_CHAT_ID"], "42")
                self.assertEqual(
                    kwargs["env"]["TG_BOT_TOKEN"], "100:public-test-fixture"
                )
                return SimpleNamespace(returncode=0, stdout=b"OK tg#123\n")

            self.assertEqual(
                worker.send_native(config, root / "fixture.pdf", runner, pinned)[
                    "status"
                ],
                "delivered",
            )
            with self.assertRaisesRegex(IssueError, "verified newspaper owner"):
                worker.run_once(config, self.db, root / "spool", self.transport)
            self.assertFalse(self.claimed)
            self.assertEqual(
                self.db.execute("SELECT COUNT(*) FROM documents").fetchone()[0], 0
            )
            credentials.update(TG_CHAT_ID="42", TG_BOT_TOKEN="200:another-test-bot")
            with self.assertRaisesRegex(IssueError, "verified newspaper owner"):
                worker.native_environment(config)

    def test_only_a_down_ssh_route_or_stall_is_a_transient_handoff_failure(self):
        def ssh_error(message):
            code = f"import sys; sys.stderr.write({message!r}); sys.exit(255)"
            return [sys.executable, "-c", code]

        for message in (
            "ssh: connect to host h port 22: No route to host\n",
            "ssh: connect to host h port 22: Connection timed out\n",
            "ssh: Could not resolve hostname h: Name or service not known\n",
            "Connection to h closed by remote host.\n",
            "client_loop: send disconnect: Broken pipe\n",
            "Timeout, server h not responding.\n",
        ):
            with self.assertRaises(worker.HandoffUnreachable):
                worker.rpc(ssh_error(message))
        for command, error in (
            (ssh_error("Host key verification failed.\n"), "Host key"),
            (
                ssh_error("WARNING: REMOTE HOST IDENTIFICATION HAS CHANGED!\n"),
                "CHANGED",
            ),
            (ssh_error("Too many authentication failures\n"), "Too many"),
            (ssh_error("ultra@h: Permission denied (publickey).\n"), "denied"),
            (
                ssh_error(
                    "ultra@jump: Permission denied (publickey).\n"
                    "Connection closed by UNKNOWN port 65535\n"
                ),
                "denied",
            ),
            ([sys.executable, "-c", "import sys; sys.exit(2)"], "bounded"),
        ):
            with self.assertRaisesRegex(IssueError, error) as raised:
                worker.rpc(command)
            self.assertNotIsInstance(raised.exception, worker.HandoffUnreachable)
        with (
            patch.object(
                worker.subprocess,
                "run",
                side_effect=subprocess.TimeoutExpired("ssh", 60),
            ),
            self.assertRaises(worker.HandoffUnreachable),
        ):
            worker.rpc(["ssh"])
        with (
            patch.object(worker.subprocess, "run", side_effect=FileNotFoundError()),
            self.assertRaises(IssueError) as missing,
        ):
            worker.rpc(["ssh"])
        self.assertNotIsInstance(missing.exception, worker.HandoffUnreachable)

    def test_only_a_short_route_outage_exits_with_the_retry_status(self):
        self.addCleanup(os.umask, os.umask(0o077))
        root = Path(self.temporary.name)
        config = root / "config.json"
        config.write_text(json.dumps(CONFIG))
        arguments = [
            "--config",
            str(config),
            "--state",
            str(root / "main.sqlite3"),
            "--spool",
            str(root / "spool"),
        ]
        outage = root / "main.sqlite3.config.outage"
        down = worker.HandoffUnreachable("route down")

        def run(result):
            with (
                patch.object(worker, "run_once", side_effect=[result]),
                redirect_stdout(io.StringIO()),
                redirect_stderr(io.StringIO()),
            ):
                return worker.main(arguments)

        def mark(started_ago, last_failure_ago):
            now = time.time()
            outage.write_text(repr(now - started_ago))
            os.utime(outage, (now - last_failure_ago, now - last_failure_ago))
            return float(outage.read_text())

        self.assertEqual(run(down), worker.TRANSIENT_EXIT)
        self.assertAlmostEqual(float(outage.read_text()), time.time(), delta=60)
        started = mark(540, 60)
        self.assertEqual(run(down), worker.TRANSIENT_EXIT)
        self.assertEqual(float(outage.read_text()), started)
        self.assertEqual(run(IssueError("claim identity is invalid")), 2)
        self.assertTrue(outage.exists())
        mark(worker.OUTAGE_GRACE_SECONDS + 60, 60)
        self.assertEqual(run(down), 2)
        # A marker left by an outage long ago (pause, reboot) starts a new outage.
        mark(3600, 3600)
        self.assertEqual(run(down), worker.TRANSIENT_EXIT)
        self.assertAlmostEqual(float(outage.read_text()), time.time(), delta=60)
        self.assertEqual(run({"status": "empty"}), 0)
        self.assertFalse(outage.exists())


if __name__ == "__main__":
    unittest.main()
