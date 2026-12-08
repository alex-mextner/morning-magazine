import copy
import json
import unittest
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from morning_magazine import telegram_intake as intake
from morning_magazine.content import IssueError


NOW = datetime(2026, 12, 7, 3, 30, tzinfo=ZoneInfo("Europe/Belgrade"))
CONFIG = {
    "profile_id": "test-reader",
    "expected_account_id": 12345,
    "timezone": "Europe/Belgrade",
    "source_timezone": "Europe/Belgrade",
    "peers": [{"id": -10012345, "name": "Test source", "category": "ai"}],
}


def collected(when=NOW):
    return {
        "items": [],
        "telegram_intake": {
            "schema": 1,
            "status": "success",
            "collected_at": when.isoformat(),
        },
    }


def candidates():
    rows = [
        {
            "id": identity,
            "chat_id": -10012345,
            "from_id": 123,
            "date": f"2026-12-06T21:{identity:02d}:00",
            "outgoing": False,
            "text": f"Опубликован открытый инструмент с рабочим примером {identity}.",
            "reply_to_message_id": None if identity == 7 else 7,
            "link": None,
        }
        for identity in (7, 8, 9)
    ]
    raw = "\n".join(json.dumps(row) for row in rows).encode()
    parsed = intake.parse_history(raw, CONFIG, CONFIG["peers"][0])
    return intake.candidate_groups(parsed, CONFIG["peers"][0], CONFIG, NOW)[0]


def selected(ids, groups):
    choices = intake.validate_selections(
        {
            "selections": [
                {
                    "message_ids": ids,
                    "category": "ai",
                    "importance": 70,
                    "reason": "Выпущенный инструмент с рабочим примером",
                }
            ]
        },
        groups,
    )
    return intake.events_from_choices(choices, groups, CONFIG)[0]


class TelegramProvenanceTests(unittest.TestCase):
    def test_grouped_selection_tracks_every_selected_message_without_extra_context(
        self,
    ):
        groups = candidates()
        item = selected(["tg:-10012345:8", "tg:-10012345:7"], groups)
        self.assertEqual(item["id"], "tg:-10012345:7")
        self.assertEqual(item["event_id"], item["id"])
        self.assertEqual(item["source_event_ids"], ["tg:-10012345:7", "tg:-10012345:8"])
        self.assertEqual(
            [message["id"] for message in item["source"]["messages"]],
            item["source_event_ids"],
        )
        self.assertEqual(item["source"]["published_at"], "2026-12-06T21:07:00+01:00")
        self.assertEqual(
            item["source"]["text"],
            "\n\n".join(message["text"] for message in item["source"]["messages"]),
        )
        later = selected(["tg:-10012345:8"], groups)
        self.assertEqual(later["source_event_ids"], ["tg:-10012345:8"])
        self.assertIn(later["event_id"], item["source_event_ids"])

    def test_prior_day_collection_cannot_be_hidden_in_aggregated_receipts(self):
        old = collected(NOW - timedelta(days=1))
        # Publication time remains eligible under the 48-hour message window.
        old["items"] = [
            {"source": {"published_at": (NOW - timedelta(hours=7)).isoformat()}}
        ]
        for payload in (
            old,
            {"items": old["items"], "collector_receipts": [old]},
            {
                "items": old["items"],
                "collector_receipts": [
                    {"source": "nested", "collector_receipts": [old]}
                ],
            },
            {"items": old["items"], "collection_inputs": [old]},
            {
                "items": old["items"],
                "collection_inputs": [{"collector_receipts": [old]}],
            },
        ):
            with (
                self.subTest(payload=payload),
                self.assertRaisesRegex(IssueError, "not fresh"),
            ):
                intake.validate_payload_freshness(payload, NOW)

    def test_fresh_top_level_receipt_does_not_mask_stale_nested_receipt(self):
        payload = collected()
        payload["collector_receipts"] = [collected(NOW - timedelta(days=1))]
        with self.assertRaisesRegex(IssueError, "not fresh"):
            intake.validate_payload_freshness(payload, NOW)

    def test_fresh_nested_collection_accepts_legitimately_old_message_dates(self):
        payload = {
            "items": [
                {
                    "source": {
                        "published_at": (NOW - timedelta(hours=30)).isoformat(),
                        "messages": [
                            {"published_at": (NOW - timedelta(hours=30)).isoformat()}
                        ],
                    }
                }
            ],
            "collection_inputs": [{"collector_receipts": [collected()]}],
        }
        intake.validate_payload_freshness(payload, NOW.astimezone(ZoneInfo("UTC")))

    def test_failed_or_malformed_nested_receipts_are_rejected(self):
        for changes in (
            {"status": "failed"},
            {"status": "uncertain"},
            {"schema": True},
            {"collected_at": "2026-12-07T03:00:00"},
            {"collected_at": (NOW + timedelta(minutes=6)).isoformat()},
        ):
            nested = collected()
            nested["telegram_intake"].update(changes)
            with self.subTest(changes=changes), self.assertRaises(IssueError):
                intake.validate_payload_freshness({"collector_receipts": [nested]}, NOW)
        for name in ("collector_receipts", "collection_inputs"):
            for value in (None, {}, "invalid", [None], ["invalid"]):
                with (
                    self.subTest(name=name, value=value),
                    self.assertRaises(IssueError),
                ):
                    intake.validate_payload_freshness({name: value}, NOW)

    def test_plain_inputs_and_raw_source_metadata_are_not_collection_receipts(self):
        payload = {
            "items": [
                {
                    "source": {
                        "published_at": (NOW - timedelta(hours=30)).isoformat(),
                        "telegram_intake": {
                            "collected_at": "source text, not a receipt"
                        },
                    }
                }
            ]
        }
        before = copy.deepcopy(payload)
        intake.validate_payload_freshness(payload, NOW)
        self.assertEqual(payload, before)
        intake.validate_payload_freshness({"items": [], "collector_receipts": []}, NOW)


if __name__ == "__main__":
    unittest.main()
