import json
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from morning_magazine import cli, editor, layout
from morning_magazine.content import IssueError, digest
from test_core import NOW, item


def answer(items):
    return {
        "content": [
            {
                "type": "text",
                "text": json.dumps(
                    [
                        {"id": row["id"], "title": row["title"], "body": row["body"]}
                        for row in items
                    ]
                ),
            }
        ]
    }


class EditorialCapacityTests(unittest.TestCase):
    def setUp(self):
        layout.register_fonts({})

    def test_locked_candidates_above_section_cap_do_not_take_editor_slots(self):
        locked = [
            item(id=f"weather-{i}", category="weather", copy_locked=True)
            for i in range(2)
        ]
        profile = {
            "max_items": 2,
            "sections": {"weather": {"max_items": 1}, "ai": {"max_items": 1}},
        }
        self.assertEqual(editor.full_copy_limit(locked + [item()], profile), 1)
        rejected = []
        selected = cli.preflight_locked_copy(
            locked + [item()], rejected, profile, ".", False
        )
        self.assertEqual([row["id"] for row in selected], ["weather-0", "a"])
        self.assertEqual(rejected[0]["reason"], "edition space budget")
        self.assertIn('"ai": 1', editor.request_prompt(selected, profile))
        self.assertIn('"category": "ai"', editor.request_prompt(selected, profile))

    def test_unusable_locked_copy_is_removed_before_editor_allowance(self):
        for body in (
            "A wholly English sentence for an unusable story.",
            "Подробности " * 1200,
        ):
            with self.subTest(body=body[:25]):
                rejected = []
                selected = cli.preflight_locked_copy(
                    [item(id="locked", copy_locked=True, body=body), item()],
                    rejected,
                    {"max_items": 1},
                    ".",
                    False,
                )
                self.assertEqual([row["id"] for row in selected], ["a"])
                self.assertEqual(editor.full_copy_limit(selected, {"max_items": 1}), 1)
                self.assertEqual(len(rejected), 1)

    def test_paid_reserve_backfills_an_oversized_edited_story(self):
        rows = [
            item(
                id="large", body="сверхподробныехарактеристикипроизводительности " * 220
            ),
            item(id="replacement"),
        ]
        profile = {"max_items": 1, "sections": {"ai": {"max_items": 1}}}
        edited, _ = editor.edit(rows, profile, response=answer(rows), rejected=[])
        self.assertEqual(len(edited), 2)
        fitted, deferred = layout.fit_items(edited, profile, ".")
        self.assertEqual([row["id"] for row in fitted], ["replacement"])
        self.assertIn("layout space budget", deferred[0]["reason"])

    def test_remaining_section_limits_count_only_accepted_locked_copy(self):
        rows = [item(id=f"locked-{i}", copy_locked=True) for i in range(3)] + [
            item(id="editable")
        ]
        profile = {"max_items": 8, "sections": {"ai": {"max_items": 2}}}
        self.assertEqual(editor.full_copy_limit(rows, profile), 6)
        self.assertEqual(editor.remaining_section_slots(rows, profile), {"ai": 0})


class EditorialAdmissionTests(unittest.TestCase):
    def setUp(self):
        self.profile = {"id": "reader", "timezone": "Europe/Belgrade"}
        self.originals = [item()]
        key = patch.object(editor, "require_api_key", return_value="fixture")
        key.start()
        self.addCleanup(key.stop)

    def failed_attempt(self, cache, key="first", profile=None, now=NOW):
        with patch.object(
            editor, "anthropic", side_effect=IssueError("uncertain transport")
        ) as provider:
            with self.assertRaisesRegex(IssueError, "uncertain transport"):
                cli.editorial_response(
                    cache, key, self.originals, profile or self.profile, now
                )
        self.assertEqual(provider.call_count, 1)

    def test_changed_prompt_cannot_bypass_an_uncertain_same_day_attempt(self):
        with tempfile.TemporaryDirectory() as directory:
            cache = Path(directory)
            self.failed_attempt(cache)
            with patch.object(editor, "anthropic") as provider:
                with self.assertRaisesRegex(IssueError, "outcome is uncertain"):
                    cli.editorial_response(
                        cache,
                        "different",
                        self.originals,
                        {**self.profile, "editorial_brief": "Changed brief"},
                        NOW,
                    )
            provider.assert_not_called()
            self.assertTrue((cache / "first.attempt").exists())
            self.assertFalse((cache / "different.attempt").exists())

    def test_proven_previous_day_and_different_reader_do_not_block_new_calls(self):
        for changed_profile, changed_now in (
            (self.profile, NOW + timedelta(days=1)),
            ({**self.profile, "id": "another"}, NOW),
        ):
            with (
                self.subTest(profile=changed_profile, now=changed_now),
                tempfile.TemporaryDirectory() as directory,
            ):
                cache = Path(directory)
                self.failed_attempt(cache)
                with patch.object(
                    editor, "anthropic", return_value=answer(self.originals)
                ) as provider:
                    cli.editorial_response(
                        cache, "different", self.originals, changed_profile, changed_now
                    )
                self.assertEqual(provider.call_count, 1)

    def test_future_and_unproven_attempt_dates_block_new_calls(self):
        for marker in (
            (NOW + timedelta(days=1)).isoformat(),
            "unknown",
            "2026-12-01T00:00:00",
        ):
            with (
                self.subTest(marker=marker),
                tempfile.TemporaryDirectory() as directory,
            ):
                cache = Path(directory)
                (cache / "legacy.attempt").write_text(marker)
                with patch.object(editor, "anthropic") as provider:
                    with self.assertRaisesRegex(IssueError, "outcome is uncertain"):
                        cli.editorial_response(
                            cache, "different", self.originals, self.profile, NOW
                        )
                provider.assert_not_called()

    def test_request_digest_is_checked_before_trusting_another_reader(self):
        with tempfile.TemporaryDirectory() as directory:
            cache = Path(directory)
            self.failed_attempt(cache)
            path = cache / "first.request.json"
            request = json.loads(path.read_text())
            request["profile_id"] = "another"
            cli.cache_json(path, request)
            with patch.object(editor, "anthropic") as provider:
                with self.assertRaisesRegex(IssueError, "digest does not match"):
                    cli.editorial_response(
                        cache, "different", self.originals, self.profile, NOW
                    )
            provider.assert_not_called()

    def test_malformed_or_disagreeing_signed_dates_fail_closed(self):
        for edition_date in (
            "not-a-date",
            (NOW.date() + timedelta(days=1)).isoformat(),
        ):
            with (
                self.subTest(edition_date=edition_date),
                tempfile.TemporaryDirectory() as directory,
            ):
                cache = Path(directory)
                self.failed_attempt(cache)
                path = cache / "first.request.json"
                request = json.loads(path.read_text())
                request.pop("request_digest")
                request["edition_date"] = edition_date
                request["request_digest"] = digest(request)
                cli.cache_json(path, request)
                with patch.object(editor, "anthropic") as provider:
                    with self.assertRaisesRegex(IssueError, "outcome is uncertain"):
                        cli.editorial_response(
                            cache, "different", self.originals, self.profile, NOW
                        )
                provider.assert_not_called()

    def test_legacy_public_scope_remains_unknown_until_its_day_has_passed(self):
        with tempfile.TemporaryDirectory() as directory:
            cache = Path(directory)
            self.failed_attempt(cache)
            path = cache / "first.request.json"
            request = json.loads(path.read_text())
            for field in ("request_digest", "profile_id", "edition_date"):
                request.pop(field)
            request["request_digest"] = digest(request)
            cli.cache_json(path, request)
            with patch.object(editor, "anthropic") as provider:
                with self.assertRaisesRegex(IssueError, "outcome is uncertain"):
                    cli.editorial_response(
                        cache,
                        "different",
                        self.originals,
                        {**self.profile, "id": "another"},
                        NOW,
                    )
            provider.assert_not_called()

    def test_identical_prompt_key_keeps_existing_shared_uncertainty(self):
        with tempfile.TemporaryDirectory() as directory:
            args = SimpleNamespace(edit=True, output=directory)
            original_request = None
            with patch.object(
                editor, "anthropic", side_effect=IssueError("uncertain transport")
            ) as provider:
                for reader in ("reader", "another"):
                    with self.assertRaises(IssueError):
                        cli.edit_cached(
                            args,
                            {**self.profile, "id": reader},
                            self.originals,
                            NOW.date().isoformat(),
                            NOW,
                            [],
                        )
                    request = next(
                        Path(directory).glob(".edit-cache/*.request.json")
                    ).read_bytes()
                    if original_request is None:
                        original_request = request
                    else:
                        self.assertEqual(request, original_request)
                self.assertEqual(provider.call_count, 1)
            self.assertEqual(
                len(list(Path(directory).glob(".edit-cache/*.attempt"))), 1
            )

    def test_large_uncertain_request_replays_and_scopes_with_one_size_bound(self):
        self.originals[0]["source"]["text"] = "x" * 1_800_000
        for profile, now in (
            (self.profile, NOW + timedelta(days=1)),
            ({**self.profile, "id": "another"}, NOW),
        ):
            with (
                self.subTest(profile=profile, now=now),
                tempfile.TemporaryDirectory() as directory,
            ):
                cache = Path(directory)
                self.failed_attempt(cache)
                self.assertGreater(
                    (cache / "first.request.json").stat().st_size, 5_000_000
                )
                with patch.object(editor, "anthropic") as provider:
                    with self.assertRaisesRegex(IssueError, "outcome is uncertain"):
                        cli.editorial_response(
                            cache, "first", self.originals, self.profile, NOW
                        )
                provider.assert_not_called()
                with patch.object(
                    editor, "anthropic", return_value=answer([item()])
                ) as provider:
                    cli.editorial_response(cache, "new", [item()], profile, now)
                self.assertEqual(provider.call_count, 1)

    def test_request_above_bound_is_rejected_before_reservation_or_provider(self):
        with tempfile.TemporaryDirectory() as directory:
            cache = Path(directory)
            with (
                patch.object(cli, "EDITORIAL_REQUEST_MAX_BYTES", 1024),
                patch.object(editor, "anthropic") as provider,
            ):
                with self.assertRaisesRegex(IssueError, "Editorial request exceeds"):
                    cli.editorial_response(
                        cache, "large", self.originals, self.profile, NOW
                    )
            provider.assert_not_called()
            self.assertFalse(list(cache.glob("*.attempt")))
            self.assertFalse(list(cache.glob("*.request.json")))

    def test_new_owner_after_http_rejection_gets_new_receipt_and_keeps_history(self):
        with tempfile.TemporaryDirectory() as directory:
            cache = Path(directory)
            with patch.object(
                editor, "anthropic", side_effect=editor.ProviderRejected(401)
            ):
                with self.assertRaises(editor.ProviderRejected):
                    cli.editorial_response(
                        cache, "shared", self.originals, self.profile, NOW
                    )
            original = (cache / "shared.request.json").read_bytes()
            self.assertFalse((cache / "shared.attempt").exists())
            another = {**self.profile, "id": "another"}
            self.failed_attempt(cache, key="shared", profile=another)
            current = json.loads((cache / "shared.request.json").read_text())
            self.assertEqual(current["profile_id"], "another")
            history = list((cache / ".request-history").glob("*.json"))
            self.assertEqual(len(history), 1)
            self.assertEqual(history[0].read_bytes(), original)
            self.assertEqual(history[0].stat().st_mode & 0o777, 0o600)
            with patch.object(editor, "anthropic") as provider:
                with self.assertRaisesRegex(IssueError, "outcome is uncertain"):
                    cli.editorial_response(
                        cache, "changed", self.originals, another, NOW
                    )
            provider.assert_not_called()

    def test_failed_pre_dispatch_persistence_releases_only_its_new_reservation(self):
        with tempfile.TemporaryDirectory() as directory:
            cache = Path(directory)
            self.failed_attempt(
                cache, key="other", profile={**self.profile, "id": "other"}
            )
            unrelated = {path.name: path.read_bytes() for path in cache.glob("other.*")}
            with patch.object(
                editor, "anthropic", side_effect=editor.ProviderRejected(401)
            ):
                with self.assertRaises(editor.ProviderRejected):
                    cli.editorial_response(
                        cache, "new", self.originals, self.profile, NOW
                    )
            original = (cache / "new.request.json").read_bytes()
            with (
                patch.object(cli, "cache_json", side_effect=OSError("disk full")),
                patch.object(editor, "anthropic") as provider,
            ):
                with self.assertRaisesRegex(OSError, "disk full"):
                    cli.editorial_response(
                        cache,
                        "new",
                        self.originals,
                        self.profile,
                        NOW + timedelta(seconds=1),
                    )
            provider.assert_not_called()
            self.assertFalse((cache / "new.attempt").exists())
            self.assertEqual((cache / "new.request.json").read_bytes(), original)
            for name, contents in unrelated.items():
                self.assertEqual((cache / name).read_bytes(), contents)

    def test_two_prompt_keys_cannot_both_reserve_during_the_scan_gap(self):
        scanned, release_scan, second_scanned = (threading.Event() for _ in range(3))
        provider_entered, release_provider = threading.Event(), threading.Event()
        real_check = cli.check_editorial_attempts

        def check(cache, profile, now):
            real_check(cache, profile, now)
            if threading.current_thread().name.endswith("_0"):
                scanned.set()
                if not release_scan.wait(5):
                    raise AssertionError("test scan was not released")
            else:
                second_scanned.set()

        def provider(*args, **kwargs):
            provider_entered.set()
            if not release_provider.wait(5):
                raise AssertionError("test provider was not released")
            return answer(self.originals)

        with (
            tempfile.TemporaryDirectory() as directory,
            ThreadPoolExecutor(max_workers=2) as pool,
        ):
            cache = Path(directory)
            with (
                patch.object(cli, "check_editorial_attempts", side_effect=check),
                patch.object(editor, "anthropic", side_effect=provider) as paid,
            ):
                first = pool.submit(
                    cli.editorial_response,
                    cache,
                    "first",
                    self.originals,
                    self.profile,
                    NOW,
                )
                try:
                    self.assertTrue(scanned.wait(5))
                    second = pool.submit(
                        cli.editorial_response,
                        cache,
                        "second",
                        self.originals,
                        self.profile,
                        NOW,
                    )
                    self.assertFalse(second_scanned.wait(0.2))
                    release_scan.set()
                    self.assertTrue(provider_entered.wait(5))
                    with self.assertRaisesRegex(IssueError, "outcome is uncertain"):
                        second.result(timeout=5)
                    self.assertEqual(paid.call_count, 1)
                finally:
                    release_scan.set()
                    release_provider.set()
                first.result(timeout=5)
            self.assertEqual((cache / ".admission.lock").stat().st_mode & 0o777, 0o600)
            self.assertEqual((cache / "first.attempt").stat().st_mode & 0o777, 0o600)
            self.assertFalse((cache / "second.attempt").exists())


if __name__ == "__main__":
    unittest.main()
