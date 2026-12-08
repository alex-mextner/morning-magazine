import copy
import json
import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from morning_magazine import cli, collectors, editor, layout, state
from morning_magazine.content import IssueError, select_items
from test_core import NOW, item


class FinalReviewTests(unittest.TestCase):
    def args(self, root, source=None, editing=True):
        return SimpleNamespace(
            edit=editing,
            live=False,
            demo=False,
            draft=False,
            date=None,
            input=str(source) if source else None,
            assets=None,
            profile=str(root / "profile.json"),
            output=str(root / "output"),
            state=str(root / "state.db"),
        )

    def profile(self):
        return {
            "id": "reader",
            "timezone": "Europe/Belgrade",
            "max_items": 1,
            "sections": {"ai": {"max_items": 1}},
        }

    def test_layout_backfills_after_oversized_first_story(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            oversized = item(body="Подробности " * 1200)
            short = item(
                id="b", source={**item()["source"], "url": "https://example.org/short"}
            )
            source = root / "events.json"
            source.write_text(json.dumps({"items": [oversized, short]}))
            args = self.args(root, source, editing=False)
            args.demo = True
            with patch("morning_magazine.cli.datetime", wraps=datetime) as clock:
                clock.now.return_value = NOW
                result = cli.build(args, self.profile())
            receipt = json.loads(Path(result["receipt"]).read_text())
            self.assertEqual([row["id"] for row in receipt["items"]], ["b"])
            self.assertIn("layout space budget", receipt["rejected"][0]["reason"])
            self.assertEqual(receipt["items"][0]["body"], short["body"])

    def test_non_overflow_layout_failure_is_never_deferred(self):
        with patch.object(
            layout, "plan", side_effect=IssueError("Required font missing")
        ):
            with self.assertRaisesRegex(IssueError, "Required font"):
                layout.fit_items([item()], self.profile(), ".")

    def test_invalid_audience_does_not_invalidate_existing_ready_edition(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            connection = state.connect(root / "state.db")
            self.addCleanup(connection.close)
            pdf = root / "saved.pdf"
            pdf.write_bytes(b"validated earlier output")
            state.save(
                connection,
                "reader",
                "2026-12-06",
                "old",
                pdf,
                {"items": [item()]},
                "ready",
            )
            bad = item()
            bad.pop("audience")
            source = root / "input.json"
            source.write_text(json.dumps({"items": [bad]}))
            with patch("morning_magazine.cli.datetime", wraps=datetime) as clock:
                clock.now.return_value = NOW
                with self.assertRaises(IssueError):
                    cli.build(self.args(root, source, editing=False), self.profile())
            self.assertEqual(
                connection.execute("SELECT status FROM editions").fetchone()[0], "ready"
            )

    def test_same_input_rebuild_never_overwrites_ready_artifacts(self):
        def partial_booklet(reader, booklet):
            booklet.write_bytes(b"interrupted booklet")
            raise OSError("interrupted write")

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "input.json"
            source.write_text(json.dumps({"items": [item()]}))
            args, profile = self.args(root, source, editing=False), self.profile()
            connection = state.connect(root / "state.db")
            self.addCleanup(connection.close)
            with (
                patch("morning_magazine.cli.datetime", wraps=datetime) as clock,
                patch.object(editor, "lint", return_value={"complete": True}) as lint,
                patch(
                    "morning_magazine.cli.visual_quality.inspect_pdf",
                    return_value={"complete": True, "verdict": "pass"},
                ),
            ):
                clock.now.return_value = NOW
                first = cli.build(args, profile)
                original = {
                    path: path.read_bytes()
                    for path in Path(first["reader_pdf"]).parent.iterdir()
                }
                with patch.object(layout, "impose", side_effect=partial_booklet):
                    with self.assertRaisesRegex(OSError, "interrupted write"):
                        cli.build(args, profile)
                row, pdf = state.ready_pdf(connection, profile, "2026-12-06")
                self.assertEqual(row["pdf"], first["booklet_pdf"])
                self.assertEqual(pdf, original[Path(first["booklet_pdf"])])
                for path, contents in original.items():
                    self.assertEqual(path.read_bytes(), contents)

                second = cli.build(args, profile)
                self.assertEqual(first["content_hash"], second["content_hash"])
                self.assertNotEqual(first["booklet_pdf"], second["booklet_pdf"])
                row, pdf = state.ready_pdf(connection, profile, "2026-12-06")
                self.assertEqual(row["pdf"], second["booklet_pdf"])
                self.assertEqual(pdf, Path(second["booklet_pdf"]).read_bytes())
                self.assertEqual(lint.call_count, 3)
                for path, contents in original.items():
                    self.assertEqual(path.read_bytes(), contents)

    def test_every_group_message_is_deduplicated_with_legacy_receipts(self):
        for modern in (False, True):
            with (
                self.subTest(modern=modern),
                tempfile.TemporaryDirectory() as directory,
            ):
                first = item(
                    event_id="tg:peer:7",
                    source={
                        **item()["source"],
                        "evidence_kind": "telegram_report",
                        "messages": [{"id": "tg:peer:7"}, {"id": "tg:peer:8"}],
                    },
                )
                if modern:
                    first["source_event_ids"] = ["tg:peer:7", "tg:peer:8"]
                overlapping = item(id="next", event_id="tg:peer:8")
                selected, rejected = select_items(
                    [first, overlapping], self.profile(), NOW, apply_budget=False
                )
                self.assertEqual(len(selected), 1)
                self.assertEqual(rejected[0]["reason"], "duplicate")
                connection = state.connect(Path(directory) / "state.db")
                self.addCleanup(connection.close)
                pdf = Path(directory) / "issue.pdf"
                pdf.write_bytes(b"fixture")
                state.save(
                    connection,
                    "reader",
                    "2026-12-06",
                    "old",
                    pdf,
                    {"items": [first]},
                    "submitted",
                )
                seen = state.seen_events(connection, "reader", "2026-12-07")
                self.assertIn("tg:peer:8", seen)
                selected, rejected = select_items(
                    [overlapping], self.profile(), NOW + timedelta(days=1), seen
                )
                self.assertEqual(selected, [])
                self.assertEqual(rejected[0]["reason"], "duplicate")

    def test_malformed_contributing_id_lists_are_invalid(self):
        for identities in ([], "x", [None], [""], ["same", "same"]):
            with self.subTest(identities=identities):
                selected, rejected = select_items(
                    [item(source_event_ids=identities)], self.profile(), NOW
                )
                self.assertEqual(selected, [])
                self.assertTrue(rejected[0]["reason"].startswith("invalid item:"))

    def test_collect_to_build_checks_retained_telegram_collection_time(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            receipt = {
                "schema": 1,
                "status": "success",
                "collected_at": NOW.isoformat(),
            }
            source = root / "telegram.json"
            source.write_text(
                json.dumps({"items": [item()], "telegram_intake": receipt})
            )
            profile = {
                **self.profile(),
                "sources": [{"type": "json", "path": source.name}],
            }
            collected = collectors.collect(profile, root, now=NOW)
            aggregate = root / "collected.json"
            aggregate.write_text(json.dumps(collected))
            nested = collectors.collect(
                {**profile, "sources": [{"type": "json", "path": aggregate.name}]},
                root,
                now=NOW,
            )
            self.assertEqual(
                nested["collector_receipts"], collected["collector_receipts"]
            )
            for payload in (
                {"items": [item()], "telegram_intake": receipt},
                collected,
                nested,
            ):
                aggregate.write_text(json.dumps(payload))
                with self.assertRaisesRegex(IssueError, "not fresh"):
                    cli.build_payload(
                        self.args(root, aggregate),
                        profile,
                        NOW + timedelta(days=1),
                        root,
                    )

    def test_empty_degraded_intake_can_retry_but_nonempty_partial_is_frozen(self):
        failure = [{"source": "optional", "optional": True, "error": "unavailable"}]
        for initial_items, expected_calls in (([], 2), ([item()], 1)):
            with (
                self.subTest(empty=not initial_items),
                tempfile.TemporaryDirectory() as directory,
            ):
                root = Path(directory)
                args = self.args(root)
                initial = {"items": initial_items, "collection_failures": failure}
                recovered = {"items": [item(id="new")], "collection_failures": []}
                with patch.object(
                    cli, "build_payload", side_effect=[initial, recovered]
                ) as collect:
                    first, _ = cli.frozen_payload(
                        args, self.profile(), NOW, root, "2026-12-06"
                    )
                    second, _ = cli.frozen_payload(
                        args, self.profile(), NOW, root, "2026-12-06"
                    )
                self.assertEqual(collect.call_count, expected_calls)
                self.assertEqual(second, initial if initial_items else recovered)
                self.assertEqual(first, initial)

    def test_source_snapshot_above_input_limit_roundtrips_with_same_bound(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            payload = {"items": [item()], "retained_evidence": "x" * 5_000_000}
            with patch.object(cli, "build_payload", return_value=payload) as collect:
                first, _ = cli.frozen_payload(
                    self.args(root), self.profile(), NOW, root, "2026-12-06"
                )
                second, _ = cli.frozen_payload(
                    self.args(root), self.profile(), NOW, root, "2026-12-06"
                )
            self.assertEqual(collect.call_count, 1)
            self.assertEqual(second, first)
            snapshot = next((root / "output/.source-cache").glob("*.json"))
            self.assertGreater(snapshot.stat().st_size, 5_000_000)
            self.assertEqual(snapshot.stat().st_mode & 0o777, 0o600)

    def test_oversized_snapshot_is_not_written_before_editing(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            with (
                patch.object(cli, "SOURCE_SNAPSHOT_MAX_BYTES", 1024),
                patch.object(
                    cli,
                    "build_payload",
                    return_value={"items": [item()], "evidence": "x" * 2048},
                ),
            ):
                with self.assertRaisesRegex(IssueError, "snapshot exceeds"):
                    cli.frozen_payload(
                        self.args(root), self.profile(), NOW, root, "2026-12-06"
                    )
            self.assertFalse(list((root / "output/.source-cache").glob("*.json")))

    def test_explicit_input_identity_and_payload_use_one_read(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "input.json"
            original = {"items": [item()]}
            source.write_text(json.dumps(original))
            real_loader = collectors.json_payload

            def load_then_change(path):
                value = real_loader(path)
                source.write_text(json.dumps({"items": [item(id="changed")]}))
                return value

            with patch.object(
                collectors, "json_payload", side_effect=load_then_change
            ) as load:
                payload, _ = cli.frozen_payload(
                    self.args(root, source), self.profile(), NOW, root, "2026-12-06"
                )
            self.assertEqual(load.call_count, 1)
            self.assertEqual(payload["items"], original["items"])

    def test_editor_prompt_budget_keeps_already_paid_copy_as_layout_reserves(self):
        locked = item(id="locked", copy_locked=True)
        originals = [locked] + [item(id=f"candidate-{index}") for index in range(3)]
        profile = {"max_items": 2}
        self.assertIn(
            "Полных заметок не больше 1", editor.request_prompt(originals, profile)
        )
        answer = {
            "content": [
                {
                    "type": "text",
                    "text": json.dumps(
                        [
                            {
                                "id": row["id"],
                                "title": "Заметка",
                                "body": "Проверенные сведения.",
                            }
                            for row in originals[1:]
                        ]
                    ),
                }
            ]
        }
        rejected = []
        selected, _ = editor.edit(
            originals, profile, response=answer, rejected=rejected
        )
        self.assertEqual(
            [row["id"] for row in selected],
            ["locked", "candidate-0", "candidate-1", "candidate-2"],
        )
        self.assertEqual(selected[0], locked)
        self.assertEqual(rejected, [])
        wrong = copy.deepcopy(answer)
        proposals = json.loads(wrong["content"][0]["text"])
        proposals.append({"id": "unknown", "omit": True, "reason": "No."})
        wrong["content"][0]["text"] = json.dumps(proposals)
        with self.assertRaises(IssueError):
            editor.edit(originals, profile, response=wrong, rejected=[])

    def test_fully_locked_issue_does_not_make_an_unusable_editorial_call(self):
        with tempfile.TemporaryDirectory() as directory:
            rejected = []
            locked = item(copy_locked=True)
            with patch.object(editor, "anthropic") as provider:
                selected, usage = cli.edit_cached(
                    SimpleNamespace(edit=True, output=directory),
                    {"max_items": 1},
                    [locked, item(id="extra")],
                    "2026-12-06",
                    NOW,
                    rejected,
                )
            provider.assert_not_called()
            self.assertEqual(selected, [locked])
            self.assertEqual(usage, {})
            self.assertEqual(len(rejected), 1)

    def test_collect_command_writes_private_atomic_output(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            args = self.args(root)
            args.command = "collect"
            args.output = str(root / "collected.json")
            payload = {"items": [item()], "collection_failures": []}
            with (
                patch.object(collectors, "collect", return_value=payload),
                patch.object(cli, "emit"),
            ):
                cli.dispatch(args, self.profile())
            output = Path(args.output)
            self.assertEqual(json.loads(output.read_text()), payload)
            self.assertEqual(output.stat().st_mode & 0o777, 0o600)


if __name__ == "__main__":
    unittest.main()
