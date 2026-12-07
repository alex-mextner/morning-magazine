import copy
import json
import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import Mock, patch
from zoneinfo import ZoneInfo

from morning_magazine import telegram_intake as telegram, weather_intake as weather
from morning_magazine.content import IssueError


NOW = datetime(2026, 12, 7, 11, tzinfo=ZoneInfo("Europe/Belgrade"))
CONFIG = {
    "profile_id": "test-reader",
    "expected_account_id": 12345,
    "timezone": "Europe/Belgrade",
    "source_timezone": "Europe/Belgrade",
    "peers": [{"id": -10012345, "name": "Test source", "category": "ai"}],
}
SPEC = {
    "latitude": 44.8,
    "longitude": 20.4,
    "timezone": "Europe/Belgrade",
    "audience": "test-reader",
}


class FixedDatetime(datetime):
    @classmethod
    def now(cls, tz=None):
        return NOW.astimezone(tz) if tz else NOW


def history(identity):
    return json.dumps(
        {
            "id": identity,
            "chat_id": -10012345,
            "from_id": 12,
            "date": "2026-12-07T08:30:00",
            "outgoing": False,
            "text": f"Опубликован открытый инструмент с рабочим примером {identity}.",
            "reply_to_message_id": None,
            "link": None,
        }
    ).encode()


def response(empty=False):
    choices = (
        []
        if empty
        else [
            {
                "message_ids": ["tg:-10012345:7"],
                "category": "ai",
                "importance": 70,
                "reason": "Рабочий открытый инструмент",
            }
        ]
    )
    return {
        "stop_reason": "end_turn",
        "content": [{"type": "text", "text": json.dumps({"selections": choices})}],
        "usage": {"input_tokens": 10},
    }


def forecast(code=95):
    return {
        "timezone": "Europe/Belgrade",
        "daily_units": {
            "temperature_2m_max": "°C",
            "temperature_2m_min": "°C",
            "precipitation_sum": "mm",
            "weather_code": "wmo code",
        },
        "daily": {
            "time": ["2026-12-06", "2026-12-07"],
            "temperature_2m_max": [10, 10],
            "temperature_2m_min": [0, 1],
            "precipitation_sum": [0, 2],
            "weather_code": [3, code],
        },
    }


class IntakeReliabilityTests(unittest.TestCase):
    def test_telegram_scope_is_explicit_and_valid_before_reading_or_billing(self):
        for value in (None, "", "personal", "Ultra", "1reader", "a" * 41, []):
            config = {**CONFIG, "profile_id": value}
            if value is None:
                config.pop("profile_id")
            with self.subTest(value=value), tempfile.TemporaryDirectory() as directory:
                with (
                    patch.object(telegram, "run_history") as read,
                    patch.object(telegram.editor, "anthropic") as paid,
                ):
                    with self.assertRaisesRegex(IssueError, "profile_id"):
                        telegram.collect(config, NOW, directory)
                    with self.assertRaisesRegex(IssueError, "profile_id"):
                        telegram.cached_selection([], config, NOW, directory)
                    read.assert_not_called()
                    paid.assert_not_called()
        for value in ("test-reader", "public", "reader_2"):
            self.assertEqual(
                telegram.validate_config({**CONFIG, "profile_id": value})["profile_id"],
                value,
            )

    def test_weather_scope_is_validated_before_fetch(self):
        for value in (None, "", "personal", "Ultra", "1reader", "a" * 41, []):
            spec = {**SPEC, "audience": value}
            if value is None:
                spec.pop("audience")
            fetch = Mock(return_value=forecast())
            with self.subTest(value=value):
                result = weather.collect(spec, NOW, fetch)
                self.assertEqual(result["items"], [])
                self.assertIn("audience", result["collection_failures"][0]["error"])
                fetch.assert_not_called()
        result = weather.collect(
            {**SPEC, "audience": "public"}, NOW, lambda _: forecast()
        )
        self.assertEqual(result["items"][0]["audience"], "public")

    def test_locked_weather_copy_has_no_gender_or_zero_change_error(self):
        for code, name in (
            (71, "снег"),
            (95, "гроза"),
            (66, "ледяной дождь"),
            (56, "ледяная морось"),
        ):
            with self.subTest(code=code):
                item = weather.collect(SPEC, NOW, lambda _: forecast(code))["items"][0]
                self.assertTrue(item["copy_locked"])
                self.assertIn("не изменился", item["body"])
                self.assertNotIn("на 0 °C выше", item["body"])
                self.assertNotIn("указан", item["body"])
                self.assertIn(f"ожидается {name}", item["body"])

    def test_freshness_uses_actual_collection_time_and_local_date(self):
        payload = {"telegram_intake": {"schema": 1, "collected_at": NOW.isoformat()}}
        telegram.validate_payload_freshness(payload, NOW.astimezone(ZoneInfo("UTC")))
        telegram.validate_payload_freshness({"items": []}, NOW)
        for value in (
            None,
            "bad",
            "2026-12-07T03:00:00",
            "2026-12-06T23:59:59+01:00",
            (NOW + timedelta(minutes=6)).isoformat(),
        ):
            stale = copy.deepcopy(payload)
            stale["telegram_intake"]["collected_at"] = value
            stale["items"] = [{"source": {"published_at": NOW.isoformat()}}]
            with self.subTest(value=value), self.assertRaises(IssueError):
                telegram.validate_payload_freshness(stale, NOW)
        for status in ("failed", "uncertain"):
            with self.subTest(status=status), self.assertRaises(IssueError):
                telegram.validate_payload_freshness(
                    {
                        "telegram_intake": {
                            **payload["telegram_intake"],
                            "status": status,
                        }
                    },
                    NOW,
                )

    def _paths(self, directory):
        base = Path(directory)
        config, output = base / "config.json", base / "events.json"
        config.write_text(json.dumps(CONFIG))
        argv = [
            "--config",
            str(config),
            "--output",
            str(output),
            "--state",
            str(base / "state"),
        ]
        return output, argv

    def test_changed_input_at_daily_cap_preserves_successful_same_day_output(self):
        for empty in (False, True):
            with self.subTest(empty=empty), tempfile.TemporaryDirectory() as directory:
                output, argv = self._paths(directory)
                with (
                    patch.object(telegram, "datetime", FixedDatetime),
                    patch.object(
                        telegram, "run_history", side_effect=[history(7), history(8)]
                    ),
                    patch.object(telegram.editor, "require_api_key"),
                    patch.object(
                        telegram.editor, "anthropic", return_value=response(empty)
                    ) as paid,
                ):
                    self.assertEqual(telegram.main(argv), 0)
                    original = output.read_bytes()
                    self.assertEqual(telegram.main(argv), 0)
                self.assertEqual(output.read_bytes(), original)
                self.assertEqual(output.stat().st_mode & 0o777, 0o600)
                self.assertEqual(paid.call_count, 1)

    def test_daily_cap_does_not_preserve_stale_failed_uncertain_or_invalid_output(self):
        for damage in (
            "prior_day",
            "failed",
            "uncertain",
            "required_failure",
            "invalid_item",
            "wrong_audience",
            "stale_item",
            "missing_config_identity",
            "changed_account",
            "changed_allowlist",
        ):
            with (
                self.subTest(damage=damage),
                tempfile.TemporaryDirectory() as directory,
            ):
                output, argv = self._paths(directory)
                with (
                    patch.object(telegram, "datetime", FixedDatetime),
                    patch.object(
                        telegram, "run_history", side_effect=[history(7), history(8)]
                    ),
                    patch.object(telegram.editor, "require_api_key"),
                    patch.object(
                        telegram.editor, "anthropic", return_value=response()
                    ) as paid,
                ):
                    self.assertEqual(telegram.main(argv), 0)
                    data = json.loads(output.read_text())
                    if damage == "prior_day":
                        data["telegram_intake"]["collected_at"] = (
                            NOW - timedelta(days=1)
                        ).isoformat()
                    elif damage in ("failed", "uncertain"):
                        data["telegram_intake"]["status"] = damage
                    elif damage == "required_failure":
                        data["collection_failures"] = [
                            {
                                "source": "Test source",
                                "error": "Failed",
                                "optional": False,
                            }
                        ]
                    elif damage == "missing_config_identity":
                        data["telegram_intake"].pop("config_sha256")
                    elif damage in ("changed_account", "changed_allowlist"):
                        updated = copy.deepcopy(CONFIG)
                        if damage == "changed_account":
                            updated["expected_account_id"] += 1
                        else:
                            updated["peers"][0]["name"] = "Different configured source"
                        (Path(directory) / "config.json").write_text(
                            json.dumps(updated)
                        )
                    elif damage == "invalid_item":
                        data["items"][0].pop("body")
                    elif damage == "wrong_audience":
                        data["items"][0]["audience"] = "another-reader"
                    else:
                        data["items"][0]["source"]["published_at"] = (
                            NOW - timedelta(hours=49)
                        ).isoformat()
                    output.write_text(json.dumps(data))
                    self.assertEqual(telegram.main(argv), 2)
                self.assertEqual(json.loads(output.read_text())["items"], [])
                self.assertEqual(paid.call_count, 1)

    def test_uncertain_failure_does_not_preserve_earlier_success(self):
        with tempfile.TemporaryDirectory() as directory:
            output, argv = self._paths(directory)
            with (
                patch.object(telegram, "datetime", FixedDatetime),
                patch.object(telegram, "run_history", return_value=history(7)),
                patch.object(telegram.editor, "require_api_key"),
                patch.object(telegram.editor, "anthropic", return_value=response()),
            ):
                self.assertEqual(telegram.main(argv), 0)
            with (
                patch.object(telegram, "datetime", FixedDatetime),
                patch.object(
                    telegram,
                    "collect",
                    side_effect=IssueError("Provider outcome uncertain"),
                ),
            ):
                self.assertEqual(telegram.main(argv), 2)
            self.assertEqual(json.loads(output.read_text())["items"], [])


if __name__ == "__main__":
    unittest.main()
