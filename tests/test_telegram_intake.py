import copy
import json
import os
import sys
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from unittest.mock import patch
from zoneinfo import ZoneInfo

from morning_magazine import telegram_intake as intake
from morning_magazine.content import IssueError, validate_item

# Synthetic identities only. No real account, person or conversation data.
CONFIG = {
    "tg_command": ["tg"],
    "expected_account_id": 123456789,
    "source_timezone": "Europe/Belgrade",
    "timezone": "Europe/Belgrade",
    "profile_id": "demo-reader",
    "model": "configured-provider-model",
    "peers": [{"id": -1001234567890, "name": "Example channel", "category": "ai"}],
}
NOW = datetime(2026, 12, 6, 11, tzinfo=ZoneInfo("Europe/Belgrade"))


def message(
    identity=7,
    text="Выпущен открытый инструмент для подготовки иллюстраций.",
    **changes,
):
    return {
        "id": identity,
        "chat_id": CONFIG["peers"][0]["id"],
        "from_id": 111111,
        "date": "2026-12-06T08:30:00",
        "outgoing": False,
        "text": text,
        "reply_to_message_id": None,
        "link": None,
        **changes,
    }


def groups(rows=None):
    raw = "\n".join(
        json.dumps(x, ensure_ascii=False) for x in (rows or [message()])
    ).encode()
    parsed = intake.parse_history(raw, CONFIG, CONFIG["peers"][0])
    return intake.candidate_groups(parsed, CONFIG["peers"][0], CONFIG, NOW)[0]


def selection(group):
    return {
        "message_ids": [m["id"] for m in group["messages"]],
        "category": group["category"],
        "importance": 70,
        "reason": "Полезный выпущенный инструмент",
    }


class TelegramTests(unittest.TestCase):
    def test_reasoning_blocks_are_ignored_and_tool_blocks_refused(self):
        response = {
            "stop_reason": "end_turn",
            "content": [
                {"type": "thinking", "thinking": "Synthetic private provider block."},
                {"type": "redacted_thinking", "data": "synthetic"},
                {"type": "text", "text": '{"selections": []}'},
            ],
        }
        self.assertEqual(intake.response_selection(response, groups()), [])
        response["content"].append({"type": "tool_use", "name": "unexpected"})
        with self.assertRaisesRegex(IssueError, "unexpected content"):
            intake.response_selection(response, groups())

    def test_saved_provider_response_can_be_reparsed_without_another_charge(self):
        response = {
            "stop_reason": "end_turn",
            "content": [{"type": "text", "text": '{"selections": []}'}],
            "usage": {"input_tokens": 12},
        }
        with (
            tempfile.TemporaryDirectory() as directory,
            patch.object(intake.editor, "require_api_key"),
            patch.object(intake.editor, "anthropic", return_value=response) as api,
        ):
            with patch.object(
                intake,
                "selection_subset",
                side_effect=IssueError("Local parser failed"),
            ):
                with self.assertRaises(IssueError):
                    intake.cached_selection(groups(), CONFIG, NOW, directory)
            saved = list(Path(directory).glob("*.provider.json"))
            self.assertEqual(len(saved), 1)
            self.assertEqual(saved[0].stat().st_mode & 0o777, 0o600)
            result, usage, cached, rejected = intake.cached_selection(
                groups(), CONFIG, NOW, directory
            )
            self.assertEqual(result, [])
            self.assertTrue(cached)
            self.assertEqual(usage["input_tokens"], 12)
            self.assertEqual(api.call_count, 1)
            self.assertEqual(rejected, [])

    def test_invalid_choice_is_omitted_without_rewriting_valid_choices(self):
        candidates = groups([message(7), message(20), message(30)])
        good = selection(candidates[0])
        bad = selection(candidates[1])
        bad["message_ids"].extend(selection(candidates[2])["message_ids"])
        response = {
            "stop_reason": "end_turn",
            "content": [
                {"type": "text", "text": json.dumps({"selections": [bad, good]})}
            ],
        }
        accepted, rejected = intake.selection_subset(response, candidates)
        self.assertEqual(accepted, [good])
        self.assertEqual(len(rejected), 1)
        self.assertIn("unrelated context", rejected[0]["reason"])

    def test_command_is_read_only_and_identity_pinned(self):
        argv = intake.history_argv(CONFIG, CONFIG["peers"][0])
        self.assertEqual(argv[:3], ["tg", "mtproto", "history"])
        self.assertEqual(argv[argv.index("--expected-id") + 1], "123456789")
        self.assertEqual(argv[argv.index("--limit") + 1], "30")
        self.assertNotIn("--source-session-idle-confirmed", argv)
        config = copy.deepcopy(CONFIG)
        config["limit"] = 31
        with self.assertRaises(IssueError):
            intake.validate_config(config)

    def test_naive_time_requires_explicit_zone_and_dst_is_not_guessed(self):
        with self.assertRaisesRegex(IssueError, "source_timezone"):
            intake.message_time("2026-12-06T08:30:00", None)
        self.assertEqual(
            intake.message_time("2026-12-06T08:30:00", "Europe/Belgrade").isoformat(),
            "2026-12-06T08:30:00+01:00",
        )
        self.assertEqual(
            intake.message_time("2026-12-06T08:30:00+02:00", None).isoformat(),
            "2026-12-06T08:30:00+02:00",
        )
        for when in ("2026-10-25T02:30:00", "2026-03-29T02:30:00"):
            with self.assertRaisesRegex(IssueError, "DST"):
                intake.message_time(when, "Europe/Belgrade")

    def test_unknown_peer_and_unknown_schema_are_refused(self):
        for row in (message(chat_id=-1009999999999), {"ok": False, "error": "failure"}):
            with self.assertRaises(IssueError):
                intake.parse_history(
                    json.dumps(row).encode(), CONFIG, CONFIG["peers"][0]
                )
        with self.assertRaises(IssueError):
            intake.parse_history(b"\xff", CONFIG, CONFIG["peers"][0])

    def test_sensitive_ads_stale_and_incomplete_messages_do_not_reach_model(self):
        rows = [
            message(1, "Мой счёт и реквизиты для очередного перевода."),
            message(2, "Реклама: записывайтесь на вебинар по новым инструментам."),
            message(3, "Этот текст обрывается перед важными подробностями…"),
            message(4, date="2026-12-01T08:30:00"),
            message(5, "Сегодня появился новый инструмент для иллюстраций."),
        ]
        result = groups(rows)
        self.assertEqual([m["message_id"] for g in result for m in g["messages"]], [5])

    def test_adjacent_context_is_exact_and_source_attribution_survives(self):
        source = [
            message(7),
            message(
                8,
                "Код опубликован, есть рабочий пример и инструкция.",
                date="2026-12-06T08:31:00",
                reply_to_message_id=7,
            ),
        ]
        candidates = groups(source)
        self.assertEqual(len(candidates), 1)
        choices = intake.validate_selections(
            {"selections": [selection(candidates[0])]}, candidates
        )
        item = intake.events_from_choices(choices, candidates, CONFIG)[0]
        self.assertEqual(item["source"]["text"], "\n\n".join(x["text"] for x in source))
        self.assertEqual(item["source"]["author"], "Example channel")
        self.assertEqual(item["source"]["evidence_kind"], "telegram_report")
        self.assertFalse(item["source"]["primary_source_verified"])
        self.assertEqual(item["source"]["published_at"], "2026-12-06T08:30:00+01:00")
        self.assertEqual(item["source"]["url"], "https://t.me/c/1234567890/7")
        self.assertIn(item["body"], item["source"]["text"])
        validate_item(item, Path("."))

    def test_selection_cannot_invent_text_ids_or_change_sections(self):
        candidates = groups()
        good = selection(candidates[0])
        for choice in (
            {**good, "title": "Invented"},
            {**good, "message_ids": ["unknown"]},
            {**good, "category": "friends"},
            {**good, "importance": True},
            {**good, "message_ids": good["message_ids"] * 2},
        ):
            with self.assertRaises(IssueError):
                intake.validate_selections({"selections": [choice]}, candidates)

    def test_context_groups_and_two_item_section_quota_are_enforced(self):
        candidates = groups([message(7), message(20), message(30)])
        choices = [selection(g) for g in candidates]
        with self.assertRaisesRegex(IssueError, "section limit"):
            intake.validate_selections({"selections": choices}, candidates)
        merged = {
            **choices[0],
            "message_ids": choices[0]["message_ids"] + choices[1]["message_ids"],
        }
        with self.assertRaisesRegex(IssueError, "unrelated"):
            intake.validate_selections({"selections": [merged]}, candidates)

    def test_cache_paid_attempt_budget_and_file_permissions(self):
        candidates = groups()
        response = {
            "stop_reason": "end_turn",
            "content": [
                {
                    "type": "text",
                    "text": json.dumps({"selections": [selection(candidates[0])]}),
                }
            ],
            "usage": {"input_tokens": 10},
        }
        with (
            tempfile.TemporaryDirectory() as directory,
            patch.object(intake.editor, "require_api_key"),
            patch.object(intake.editor, "anthropic", return_value=response) as api,
        ):
            first = intake.cached_selection(candidates, CONFIG, NOW, directory)
            second = intake.cached_selection(candidates, CONFIG, NOW, directory)
            self.assertFalse(first[2])
            self.assertTrue(second[2])
            self.assertEqual(api.call_count, 1)
            self.assertEqual(api.call_args.kwargs, {"search": False})
            with self.assertRaisesRegex(IssueError, "daily paid-call"):
                intake.cached_selection(groups([message(99)]), CONFIG, NOW, directory)
            self.assertEqual(api.call_count, 1)
            self.assertTrue(
                all(
                    (p.stat().st_mode & 0o777) == 0o600
                    for p in Path(directory).iterdir()
                )
            )

    def test_failed_or_truncated_provider_call_is_not_retried(self):
        for failure in (
            IssueError("Provider failed"),
            {"stop_reason": "max_tokens", "content": []},
        ):
            with (
                tempfile.TemporaryDirectory() as directory,
                patch.object(intake.editor, "require_api_key"),
                patch.object(intake.editor, "anthropic") as api,
            ):
                if isinstance(failure, Exception):
                    api.side_effect = failure
                else:
                    api.return_value = failure
                for _ in range(2):
                    with self.assertRaises(IssueError):
                        intake.cached_selection(groups(), CONFIG, NOW, directory)
                self.assertEqual(api.call_count, 1)

    def test_empty_history_costs_nothing(self):
        with (
            tempfile.TemporaryDirectory() as directory,
            patch.object(intake, "run_history", return_value=b""),
            patch.object(intake.editor, "anthropic") as api,
        ):
            result = intake.collect(CONFIG, NOW, directory)
        self.assertEqual(result["items"], [])
        api.assert_not_called()

    def test_output_budget_stops_the_configured_command(self):
        with patch.object(intake, "MAX_OUTPUT", 1024):
            with self.assertRaisesRegex(IssueError, "output budget"):
                intake.run_history([sys.executable, "-c", "print('x' * 2048)"])

    def test_failure_replaces_stale_output_and_is_private(self):
        with tempfile.TemporaryDirectory() as directory:
            base = Path(directory)
            config, output = base / "config.json", base / "events.json"
            config.write_text(json.dumps(CONFIG))
            output.write_text('{"items":[{"id":"stale"}]}')
            # Even an owner-read-only stale file must be replaced atomically.
            os.chmod(output, 0o400)
            previous_inode = output.stat().st_ino
            with patch.object(
                intake, "collect", side_effect=IssueError("Controlled failure")
            ):
                result = intake.main(
                    [
                        "--config",
                        str(config),
                        "--output",
                        str(output),
                        "--state",
                        str(base / "state"),
                    ]
                )
            self.assertEqual(result, 2)
            self.assertEqual(json.loads(output.read_text())["items"], [])
            self.assertNotEqual(output.stat().st_ino, previous_inode)
            self.assertEqual(output.stat().st_mode & 0o777, 0o600)


if __name__ == "__main__":
    unittest.main()
