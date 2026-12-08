import copy
import json
import tempfile
import unittest
import sys
from types import SimpleNamespace
from unittest.mock import patch
from datetime import datetime, timedelta, timezone
from pathlib import Path

from morning_magazine.content import IssueError
from morning_magazine.curation import Store
from morning_magazine import curation_identity as identity
from morning_magazine import curation_transport

NOW = datetime(2026, 12, 8, 11, tzinfo=timezone.utc)
PROFILE = {
    "id": "reader",
    "sections": {"home": {}, "ai": {}, "culture": {}, "local": {}},
    "curation": {
        "enabled": True,
        "chat_id": 42,
        "owner_id": 42,
        "bot_id": "100",
        "topic_id": None,
    },
}


def story(number=1, **changes):
    item = {
        "id": f"story-{number}",
        "category": "home",
        "audience": "public",
        "title": "Приложение управляет светом из панели Windows",
        "body": "Приложение позволяет управлять освещением через панель задач компьютера.",
        "source": {
            "url": f"https://example.com/project/{number}",
            "author": f"Source {number}",
            "text": "Открытое приложение добавляет управление светом домашними датчиками сценами климатом из панели задач Windows через Home Assistant без облачного сервиса.",
            "published_at": "2026-12-07T10:00:00+00:00",
        },
    }
    item.update(changes)
    return item


def lint_report(item_id):
    return {
        "schema": "morning-lint@1",
        "complete": True,
        "articles": [
            {
                "id": item_id,
                "report": {
                    "schema": "text-lint/report@1",
                    "verdict": "pass",
                    "engines": {
                        "native": {"status": "ok"},
                        "vale": {"status": "ok"},
                        "aiw-ru": {"status": "ok"},
                        "laya": {"status": "ok", "truncated": False},
                    },
                },
            }
        ],
    }


class CurationTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.store = Store(Path(self.temporary.name) / "state.sqlite3")
        self.profile = copy.deepcopy(PROFILE)

    def tearDown(self):
        self.store.close()
        self.temporary.cleanup()

    def add(self, item, now=NOW):
        candidate = self.store.ingest([item], self.profile, now, self.temporary.name)[
            0
        ]["candidate_id"]
        self.store.save_card(
            "reader",
            candidate,
            {
                "title": item["title"],
                "summary": item["body"],
                "article": {
                    "title": item["title"],
                    "body": item["body"],
                    "origin": "reviewed_operator_copy",
                },
            },
            lint_report(item["id"]),
        )
        return candidate

    def cards(self):
        return self.store.prepare_digest(self.profile, NOW)

    def delivered(self, card, message=7):
        self.store.record_delivery(
            "reader", card["request_id"], self.receipt(card, "delivered", message), NOW
        )

    def receipt(self, card, status, message=None):
        return {
            "kind": "curation",
            "request_id": card["request_id"],
            "token": card["card"]["token"],
            "bot_id": "100",
            "chat_id": 42,
            "status": status,
            "message_id": message,
        }

    def event(self, card, action, seq=1, message=7, **changes):
        value = {
            "bot_id": "100",
            "chat_id": 42,
            "from_id": 42,
            "topic_id": None,
            "message_id": message,
            "token": card["card"]["token"],
            "callback_id": str(seq),
            "event_seq": seq,
            "action": action,
            "received_at": NOW.timestamp(),
        }
        value.update(changes)
        return value

    def test_canonical_tracking_url_repeat_survives_without_printing(self):
        first = story()
        candidate = self.add(first)
        self.store.bootstrap_seen(
            "reader", [candidate], NOW, "previously_ready_edition"
        )
        repeated = copy.deepcopy(first)
        repeated["id"] = "another-channel-tomorrow"
        repeated["source"]["url"] += "?utm_source=telegram"
        repeated["source"]["distribution"] = {"published_at": NOW.isoformat()}
        result = self.store.ingest([repeated], self.profile, NOW, self.temporary.name)[
            0
        ]
        self.assertEqual(result["candidate_id"], candidate)
        self.assertEqual(self.store.ranked(self.profile, NOW), [])
        self.assertEqual(self.store.weights(self.profile, NOW), {})

    def test_lexical_cross_source_paraphrase_not_just_url(self):
        first = story()
        candidate = self.add(first)
        repeated = story(2)
        repeated["title"] = "Из панели Windows приложение управляет домашним светом"
        repeated["source"][
            "text"
        ] = "Через Home Assistant открытое приложение добавляет управление домашними датчиками светом климатом сценами из панели задач Windows. Облачный сервис не нужен."
        self.assertTrue(identity.lexical_duplicate(first, repeated))
        self.assertEqual(
            self.store.ingest([repeated], self.profile, NOW, self.temporary.name)[0][
                "candidate_id"
            ],
            candidate,
        )

    def test_later_repost_not_revision_but_material_version_is(self):
        first = story()
        candidate = self.add(first)
        repeated = copy.deepcopy(first)
        repeated["source"]["published_at"] = NOW.isoformat()
        self.assertEqual(
            self.store.ingest([repeated], self.profile, NOW, self.temporary.name)[0][
                "candidate_id"
            ],
            candidate,
        )
        updated = copy.deepcopy(repeated)
        updated["source"][
            "text"
        ] += " Версия 2.0 добавляет локальные резервные копии и исправляет потерю соединения."
        result = self.store.ingest([updated], self.profile, NOW, self.temporary.name)[0]
        self.assertEqual(result["outcome"], "revision")
        self.assertNotEqual(result["candidate_id"], candidate)

    def test_digest_refreshes_expired_controls_for_a_saved_selection(self):
        self.add(story())
        cards = self.cards()
        for index, card in enumerate(cards):
            self.delivered(card, 10 + index)
        self.store.apply_event(
            self.profile, self.event(cards[0], "include", message=10), NOW
        )
        later = NOW + timedelta(days=15)
        with self.assertRaises(IssueError):
            self.store.apply_event(
                self.profile,
                self.event(cards[0], "undo", 2, message=10, received_at=later.timestamp()),
                later,
            )
        controls = self.store.prepare_digest(self.profile, later)
        self.assertEqual(len(controls), 2)
        self.assertEqual(controls[0]["card"]["buttons"][0][0]["action"], "undo")
        self.assertIn(story()["title"], controls[0]["card"]["text"])
        self.assertIn(story()["source"]["url"], controls[0]["card"]["text"])
        self.assertEqual(controls[-1]["card"]["buttons"][0][0]["action"], "assemble")
        self.assertEqual(self.store.prepare_digest(self.profile, later), [])
        for index, card in enumerate(controls):
            self.store.record_delivery(
                "reader", card["request_id"], self.receipt(card, "delivered", 12 + index), later
            )
        ack = self.store.apply_event(
            self.profile,
            self.event(controls[-1], "assemble", 2, message=13, received_at=later.timestamp()),
            later,
        )
        self.assertIn("job_id", ack)
        self.store.apply_event(
            self.profile,
            self.event(controls[0], "undo", 3, message=12, received_at=later.timestamp()),
            later,
        )
        self.assertEqual(self.store.selected("reader"), [])
        self.assertEqual(self.store.weights(self.profile, later), {})
        self.assertEqual(self.store.jobs("reader"), [])

    def test_renewal_preserves_an_original_card_near_the_message_budget(self):
        item = story()
        fixed = item["title"] + "\n\n" + item["body"] + "\n\n\n" + item["source"]["url"]
        item["source"]["author"] = "A" * (3490 - len(fixed.encode("utf-16-le")) // 2)
        self.add(item)
        original = self.cards()[0]
        self.assertEqual(len(original["card"]["text"].encode("utf-16-le")) // 2, 3490)
        self.delivered(original)
        self.store.apply_event(self.profile, self.event(original, "include"), NOW)
        later = NOW + timedelta(days=15)
        renewed = self.store.prepare_digest(self.profile, later)
        self.assertEqual(len(renewed), 2)
        self.assertEqual(renewed[0]["card"]["text"], original["card"]["text"])
        self.store.record_delivery(
            "reader", renewed[0]["request_id"], self.receipt(renewed[0], "delivered", 12), later
        )
        self.store.apply_event(
            self.profile,
            self.event(renewed[0], "undo", 2, message=12, received_at=later.timestamp()),
            later,
        )
        self.assertEqual(self.store.selected("reader"), [])

    def test_renewed_choices_share_the_digest_budget_with_fresh_candidates(self):
        candidate = self.add(story())
        original = self.cards()[0]
        self.delivered(original)
        self.store.apply_event(self.profile, self.event(original, "include"), NOW)
        later = NOW + timedelta(days=15)
        fresh = story(2, category="culture", title="Камерный концерт в музее")
        fresh["source"].update(
            text="Музей приглашает на концерт: камерный ансамбль исполнит сонаты для скрипки и фортепиано.",
            published_at=later.isoformat(),
        )
        fresh_candidate = self.add(fresh, later)
        renewed = self.store.prepare_digest(self.profile, later, limit=1)
        self.assertEqual(len(renewed), 2)
        self.assertEqual(renewed[0]["card"]["buttons"][0][0]["action"], "undo")
        self.assertEqual(
            self.store.db.execute("SELECT candidate FROM deliveries WHERE token=?", (renewed[0]["card"]["token"],)).fetchone()[0],
            candidate,
        )
        self.assertEqual(
            self.store.ranked(self.profile, later, limit=1)[0]["candidate_id"], fresh_candidate
        )
        fresh_batch = self.store.prepare_digest(self.profile, later, limit=1)
        self.assertEqual(len(fresh_batch), 2)
        self.assertEqual(fresh_batch[0]["card"]["buttons"][0][0]["action"], "include")
        self.assertEqual(self.store.prepare_digest(self.profile, later, limit=1), [])

    def test_new_revision_uses_permalink_without_claiming_prior_exposure(self):
        first = story()
        self.add(first)
        revised = copy.deepcopy(first)
        revised["source"].update(
            published_at=NOW.isoformat(),
            permalink="https://example.com/project/1#release",
        )
        revised["source"][
            "text"
        ] += " Версия 2.0 добавляет расписание управления климатом."
        self.add(revised)
        card = self.cards()[0]
        self.assertIn(revised["source"]["permalink"], card["card"]["text"])
        self.assertIn("Обновлённый материал", card["card"]["text"])
        self.assertNotIn("ранее показанного", card["card"]["text"])

    def test_queued_and_uncertain_send_never_mark_shown_or_spawn_new_request(self):
        candidate = self.add(story())
        cards = self.cards()
        self.assertEqual(len(cards), 2)
        self.assertEqual(self.cards(), [])
        self.store.record_delivery(
            "reader", cards[0]["request_id"], self.receipt(cards[0], "uncertain"), NOW
        )
        self.assertEqual(
            self.store.db.execute("SELECT COUNT(*) FROM exposures").fetchone()[0], 0
        )
        self.assertEqual(
            self.store.pending_deliveries("reader")[0]["request_id"],
            cards[0]["request_id"],
        )
        self.delivered(cards[0])
        self.assertEqual(
            self.store.db.execute("SELECT candidate FROM exposures").fetchone()[0],
            candidate,
        )
        self.assertEqual(self.store.weights(self.profile, NOW), {})

    def test_owner_callback_idempotence_undo_and_skip_are_not_negative(self):
        self.add(story())
        card = self.cards()[0]
        self.delivered(card)
        skip = self.event(card, "skip")
        self.store.apply_event(self.profile, skip, NOW)
        self.assertEqual(self.store.weights(self.profile, NOW), {})
        negative = self.event(card, "dislike", 2)
        result = self.store.apply_event(self.profile, negative, NOW)
        weights = self.store.weights(self.profile, NOW)
        self.assertTrue(weights and min(weights.values()) >= -0.06)
        self.assertIn(card["card"]["text"], result["text"])
        self.assertEqual(result, self.store.apply_event(self.profile, negative, NOW))
        self.assertEqual(weights, self.store.weights(self.profile, NOW))
        self.store.apply_event(self.profile, self.event(card, "undo", 3), NOW)
        self.assertEqual(self.store.weights(self.profile, NOW), {})
        with self.assertRaises(IssueError):
            self.store.apply_event(
                self.profile, self.event(card, "include", 4, from_id=99), NOW
            )

    def test_sequence_fence_is_per_card_and_stale_event_does_not_undo(self):
        first = self.add(story())
        other = story(2, category="culture", title="Новый концерт камерной музыки")
        other["source"][
            "text"
        ] = "В четверг состоится концерт флейты и фортепиано. Музыканты исполнят камерную программу."
        second = self.add(other)
        cards = self.cards()
        for i, card in enumerate(cards):
            self.delivered(card, 10 + i)
        self.store.apply_event(
            self.profile, self.event(cards[0], "include", 20, message=10), NOW
        )
        self.store.apply_event(
            self.profile, self.event(cards[1], "include", 19, message=11), NOW
        )
        self.store.apply_event(
            self.profile, self.event(cards[0], "dislike", 18, message=10), NOW
        )
        self.assertEqual(
            {row["id"] for row in self.store.selected("reader")}, {first, second}
        )

    def test_assemble_snapshots_only_explicit_choices_and_consumes_after_delivery(self):
        candidate = self.add(story())
        cards = self.cards()
        for i, card in enumerate(cards):
            self.delivered(card, 10 + i)
        empty = self.store.apply_event(
            self.profile, self.event(cards[-1], "assemble", 1, message=11), NOW
        )
        self.assertNotIn("job_id", empty)
        self.store.apply_event(
            self.profile, self.event(cards[0], "include", 2, message=10), NOW
        )
        result = self.store.apply_event(
            self.profile, self.event(cards[-1], "assemble", 3, message=11), NOW
        )
        job = self.store.jobs("reader")[0]
        self.assertEqual(json.loads(job["snapshot"])[0]["candidate_id"], candidate)
        self.store.update_job(job["id"], "built", {"reader_pdf": "fixture.pdf"})
        self.assertEqual(len(self.store.selected("reader")), 1)
        self.store.update_job(job["id"], "delivered", {"message_id": 123})
        self.assertEqual(self.store.selected("reader"), [])

    def test_unknown_publication_supported_only_for_observed_dated_schedule(self):
        item = story()
        del item["source"]["published_at"]
        item["source"]["observed_at"] = NOW.isoformat()
        with self.assertRaises(IssueError):
            self.add(item)
        item["schedule"] = {"starts_at": (NOW + timedelta(days=1)).isoformat()}
        self.add(item)
        self.assertEqual(len(self.store.ranked(self.profile, NOW)), 1)

    def test_affiliate_is_not_recommended_and_partial_lint_cannot_publish(self):
        item = story()
        item["source"]["text"] += " Промокод TEST."
        candidate = self.add(item)
        self.assertEqual(self.store.ranked(self.profile, NOW), [])
        report = lint_report(item["id"])
        del report["articles"][0]["report"]["engines"]["laya"]["truncated"]
        with self.assertRaises(IssueError):
            self.store.save_card(
                "reader",
                candidate,
                {"title": item["title"], "summary": item["body"]},
                report,
            )

    def test_receipt_requires_exact_owner_bot_token_and_request(self):
        self.add(story())
        card = self.cards()[0]
        for key in ("request_id", "token", "bot_id", "chat_id"):
            bad = self.receipt(card, "delivered", 7)
            del bad[key]
            with self.assertRaises(IssueError):
                self.store.record_delivery("reader", card["request_id"], bad, NOW)
        self.assertEqual(
            self.store.db.execute("SELECT COUNT(*) FROM exposures").fetchone()[0], 0
        )

    def test_definitive_unsent_failure_is_eligible_again_but_unknown_stays_reserved(
        self,
    ):
        self.add(story())
        card = self.cards()[0]
        for status in ("failed", "expired"):
            self.store.record_delivery(
                "reader", card["request_id"], self.receipt(card, status), NOW
            )
            self.assertEqual(len(self.store.ranked(self.profile, NOW)), 1)
            next_card = self.cards()[0]
            self.assertNotEqual(next_card["request_id"], card["request_id"])
            card = next_card
        self.store.record_delivery(
            "reader", card["request_id"], self.receipt(card, "uncertain"), NOW
        )
        self.assertEqual(self.store.ranked(self.profile, NOW), [])
        self.assertEqual(
            self.store.db.execute("SELECT COUNT(*) FROM exposures").fetchone()[0], 0
        )

    def test_failed_edit_is_reported_separately_from_saved_choice(self):
        self.add(story())
        card = self.cards()[0]
        self.delivered(card)
        event = self.event(card, "include")

        def transport(profile, envelope):
            if envelope["op"] == "events":
                return {"status": "events", "events": [event]}
            if envelope["op"] == "ack":
                return {"status": "acknowledged", "callback_id": event["callback_id"]}
            return {**self.receipt(card, "delivered", 7), "edit_status": "failed"}

        curation_transport.receive(self.store, self.profile, NOW, transport=transport)
        self.assertEqual(
            self.store.db.execute("SELECT state FROM card_edits").fetchone()[0],
            "accepted",
        )
        result = curation_transport.reconcile_edits(
            self.store, self.profile, NOW, transport
        )
        self.assertEqual(result[0]["edit_status"], "failed")
        self.assertEqual(len(self.store.selected("reader")), 1)
        notices = self.store.db.execute(
            "SELECT envelope FROM deliveries WHERE batch LIKE 'edit-attention:%'"
        ).fetchall()
        self.assertEqual(len(notices), 1)
        text = json.loads(notices[0][0])["card"]["text"]
        self.assertIn("Выбрано в номер", text)
        self.assertIn("Её кнопки могут показывать прежнее состояние", text)
        self.assertEqual(
            curation_transport.reconcile_edits(
                self.store, self.profile, NOW, transport
            ),
            [],
        )

    def test_lost_ack_replays_exact_edit_without_changing_preferences(self):
        self.add(story())
        card = self.cards()[0]
        self.delivered(card)
        event = self.event(card, "include")
        sent = []

        def transport(profile, envelope):
            if envelope["op"] == "events":
                return {"status": "events", "events": [event]}
            if envelope["op"] == "ack":
                sent.append(copy.deepcopy(envelope))
                if len(sent) == 1:
                    raise IssueError("ack receipt connection lost")
                return {"status": "acknowledged", "callback_id": event["callback_id"]}
            return {**self.receipt(card, "delivered", 7), "edit_status": "delivered"}

        result = curation_transport.receive(
            self.store, self.profile, NOW, transport=transport
        )
        self.assertFalse(result[0]["acknowledged"])
        weights = self.store.weights(self.profile, NOW)
        result = curation_transport.reconcile_edits(
            self.store, self.profile, NOW, transport
        )
        self.assertEqual(result[0]["edit_status"], "delivered")
        self.assertEqual(sent[0], sent[1])
        self.assertEqual(self.store.weights(self.profile, NOW), weights)

    def test_accepted_pre_expiry_event_can_be_processed_after_restart(self):
        self.add(story())
        card = self.cards()[0]
        self.delivered(card)
        self.store.apply_event(
            self.profile, self.event(card, "include"), NOW + timedelta(days=15)
        )
        self.assertEqual(len(self.store.selected("reader")), 1)
        with self.assertRaises(IssueError):
            self.store.apply_event(
                self.profile,
                self.event(
                    card,
                    "dislike",
                    2,
                    received_at=(NOW + timedelta(days=15)).timestamp(),
                ),
                NOW + timedelta(days=15),
            )

    def chosen_job(self):
        self.add(story())
        cards = self.cards()
        self.delivered(cards[0], 10)
        self.delivered(cards[-1], 11)
        self.store.apply_event(
            self.profile, self.event(cards[0], "include", 1, message=10), NOW
        )
        self.store.apply_event(
            self.profile, self.event(cards[-1], "assemble", 2, message=11), NOW
        )
        return self.store.jobs("reader")[0], cards

    def test_failed_snapshot_is_not_falsely_requeued_and_copy_is_frozen(self):
        job, cards = self.chosen_job()
        saved = json.loads(job["snapshot"])
        with self.store.db:
            self.store.db.execute(
                "UPDATE candidates SET card=?",
                (json.dumps({"title": "Changed", "summary": "Changed"}),),
            )
        self.assertEqual(json.loads(self.store.jobs("reader")[0]["snapshot"]), saved)
        with self.store.db:
            self.store.db.execute(
                "UPDATE candidates SET card=?", (json.dumps(saved[0]["card"]),)
            )
        self.store.update_job(job["id"], "failed", {"stage": "visual"})
        retry = self.store.apply_event(
            self.profile, self.event(cards[-1], "assemble", 3, message=11), NOW
        )
        self.assertIn("пока не прошёл проверку", retry["text"])
        self.assertNotIn("поставлена в очередь", retry["text"])
        self.assertEqual(len(self.store.selected("reader")), 1)

    def test_assembly_reports_held_document_receipt_and_preserved_choices(self):
        job, cards = self.chosen_job()
        for sequence, status, expected in (
            (3, "queued", "принят в очередь Telegram"),
            (4, "uncertain", "Результат отправки PDF неизвестен"),
        ):
            self.store.update_job(
                job["id"], "delivering", {"document_receipt": {"status": status}}
            )
            ack = self.store.apply_event(
                self.profile,
                self.event(cards[-1], "assemble", sequence, message=11),
                NOW,
            )
            self.assertIn(expected, ack["text"])
            self.assertIn("Выбранные статьи сохранены", ack["text"])
            self.assertIn("Оператору нужно сверить", ack["text"])
            self.assertEqual(len(self.store.selected("reader")), 1)

    def test_undo_cancels_unclaimed_pdf_and_describes_delivery_boundary(self):
        job, cards = self.chosen_job()
        self.store.update_job(job["id"], "built", {"reader_pdf": "fixture.pdf"})
        result = self.store.apply_event(
            self.profile, self.event(cards[0], "undo", 3, message=10), NOW
        )
        self.assertIn("Неотправленный выпуск отменён", result["text"])
        self.assertEqual(self.store.jobs("reader"), [])
        self.store.apply_event(
            self.profile, self.event(cards[0], "include", 4, message=10), NOW
        )
        self.store.apply_event(
            self.profile, self.event(cards[-1], "assemble", 5, message=11), NOW
        )
        next_job = self.store.jobs("reader")[0]
        self.assertNotEqual(next_job["id"], job["id"])
        self.store.update_job(
            next_job["id"], "delivering", {"reader_pdf": "fixture.pdf"}
        )
        late = self.store.apply_event(
            self.profile, self.event(cards[0], "undo", 6, message=10), NOW
        )
        self.assertIn("уже передан на доставку", late["text"])
        self.assertEqual(self.store.jobs("reader")[0]["status"], "delivering")

    def test_failed_repair_preserves_guard_and_respects_revoked_selection(self):
        from morning_magazine.curation_cli import dispatch

        job, cards = self.chosen_job()
        self.store.update_job(job["id"], "failed", {"stage": "visual"})
        args = SimpleNamespace(command="retry", job=job["id"], reason="Layout repaired")
        result = dispatch(args, self.profile, self.store)
        self.assertEqual(result["status"], "queued")
        self.store.update_job(job["id"], "failed", {"stage": "visual"})
        self.store.apply_event(
            self.profile, self.event(cards[0], "undo", 3, message=10), NOW
        )
        with self.assertRaises(IssueError):
            dispatch(args, self.profile, self.store)
        self.assertEqual(self.store.jobs("reader"), [])

    def test_assembly_lists_twelve_included_and_remaining_selection(self):
        titles = []
        with self.store.db:
            for number in range(13):
                item = story(number, title=f"Проверочный материал {number}")
                item["source"]["text"] = " ".join(
                    f"topic{number}word{word}" for word in range(25)
                )
                candidate = self.add(item)
                titles.append(item["title"])
                self.store.db.execute(
                    "INSERT INTO decisions VALUES (?,?,?,?,?,NULL)",
                    ("reader", candidate, "include", NOW.isoformat(), number + 1),
                )
            control = self.store._delivery(
                self.profile,
                NOW,
                "selection-fixture",
                "Выбранные материалы\n" * 170,
                [[{"action": "assemble", "label": "Собрать PDF"}]],
            )
        self.delivered(control)
        ack = self.store.apply_event(
            self.profile, self.event(control, "assemble", 20), NOW
        )
        self.assertIn("Материалов в PDF: 12. Остаётся в очереди: 1.", ack["text"])
        self.assertIn("Останутся для следующего выпуска", ack["text"])
        self.assertLessEqual(len(ack["text"].encode("utf-16-le")) // 2, 4000)
        for title in titles:
            self.assertIn(title, ack["text"])
        self.assertEqual(len(json.loads(self.store.jobs("reader")[0]["snapshot"])), 12)
        self.assertEqual(len(self.store.selected("reader")), 13)

    def test_bad_callback_is_quarantined_without_blocking_later_choice(self):
        self.add(story())
        card = self.cards()[0]
        self.delivered(card)
        bad = self.event(card, "include", 1, received_at="not-a-timestamp")
        good = self.event(card, "include", 2)
        acks = []

        def transport(profile, envelope):
            if envelope["op"] == "events":
                return {"kind": "curation", "status": "events", "events": [bad, good]}
            acks.append(envelope)
            return {
                "kind": "curation",
                "status": "acknowledged",
                "callback_id": envelope["callback_id"],
            }

        results = curation_transport.receive(
            self.store, self.profile, NOW, transport=transport
        )
        self.assertTrue(results[0]["rejected"])
        self.assertFalse(results[1]["rejected"])
        self.assertTrue(all(row["acknowledged"] for row in results))
        self.assertIn(card["card"]["text"], acks[0]["text"])
        self.assertIn("Текущий выбор не изменён", acks[0]["text"])
        self.assertEqual(len(self.store.selected("reader")), 1)
        first_acks = copy.deepcopy(acks)
        curation_transport.receive(self.store, self.profile, NOW, transport=transport)
        self.assertEqual(acks[2:], first_acks)
        self.assertEqual(
            self.store.db.execute("SELECT COUNT(*) FROM rejected_callbacks").fetchone()[
                0
            ],
            1,
        )

    def test_malformed_optional_metadata_never_enters_pool(self):
        for target, key, value in (
            ("item", "schedule", None),
            ("source", "topics", None),
            ("source", "topics", "home"),
            (
                "item",
                "schedule",
                {
                    "starts_at": NOW.isoformat(),
                    "ends_at": (NOW - timedelta(hours=1)).isoformat(),
                },
            ),
        ):
            item = story()
            (item if target == "item" else item["source"])[key] = value
            with self.assertRaises(IssueError):
                self.add(item)
        self.assertEqual(
            self.store.db.execute("SELECT COUNT(*) FROM candidates").fetchone()[0], 0
        )
        past = story(schedule={"starts_at": (NOW - timedelta(hours=1)).isoformat()})
        self.add(past)
        self.assertEqual(self.store.ranked(self.profile, NOW), [])

    def test_unhashable_actions_are_quarantined_before_valid_event(self):
        self.add(story())
        card = self.cards()[0]
        self.delivered(card)
        events = [
            self.event(card, {}, 1),
            self.event(card, [], 2),
            self.event(card, "include", 3),
        ]

        def transport(profile, envelope):
            if envelope["op"] == "events":
                return {"status": "events", "events": events}
            return {"status": "acknowledged", "callback_id": envelope["callback_id"]}

        result = curation_transport.receive(
            self.store, self.profile, NOW, transport=transport
        )
        self.assertEqual([row["rejected"] for row in result], [True, True, False])
        self.assertTrue(all(row["acknowledged"] for row in result))
        self.assertEqual(len(self.store.selected("reader")), 1)

    def test_repeated_assembly_deduplicates_oversized_selection_lists(self):
        for number in range(22):
            item = story(number, title="Длинный заголовок " * 9 + str(number))
            item["source"]["text"] = " ".join(
                f"topic{number}word{word}" for word in range(25)
            )
            candidate = self.add(item)
            with self.store.db:
                self.store.db.execute(
                    "INSERT INTO decisions VALUES (?,?,?,?,?,NULL)",
                    ("reader", candidate, "include", NOW.isoformat(), number + 1),
                )
        with self.store.db:
            control = self.store._delivery(
                self.profile,
                NOW,
                "oversized-fixture",
                "Выбранные материалы",
                [[{"action": "assemble", "label": "Собрать PDF"}]],
            )
        self.delivered(control)
        first = self.store.apply_event(
            self.profile, self.event(control, "assemble", 100), NOW
        )
        before = [
            tuple(row)
            for row in self.store.db.execute(
                "SELECT request_id,envelope FROM deliveries WHERE batch LIKE 'selection:%' ORDER BY batch"
            )
        ]
        second = self.store.apply_event(
            self.profile, self.event(control, "assemble", 101), NOW
        )
        after = [
            tuple(row)
            for row in self.store.db.execute(
                "SELECT request_id,envelope FROM deliveries WHERE batch LIKE 'selection:%' ORDER BY batch"
            )
        ]
        self.assertGreater(len(before), 1)
        self.assertEqual(before, after)
        self.assertEqual(first["job_id"], second["job_id"])

    def test_import_rejects_failed_malformed_and_stale_collection_receipts(self):
        from morning_magazine.curation_cli import import_payload

        receipts = [
            None,
            {"schema": 1, "status": "failed", "collected_at": NOW.isoformat()},
            {
                "schema": 1,
                "status": "success",
                "collected_at": (NOW - timedelta(days=1)).isoformat(),
            },
        ]
        for receipt in receipts:
            with self.assertRaises(IssueError):
                import_payload(
                    self.store,
                    self.profile,
                    {"items": [story()], "telegram_intake": receipt},
                    NOW,
                    self.temporary.name,
                    self.temporary.name,
                )
        self.assertEqual(
            self.store.db.execute("SELECT COUNT(*) FROM candidates").fetchone()[0], 0
        )

    def test_selected_retry_uses_current_guard_time_and_frozen_issue_date(self):
        from morning_magazine import curation_cli

        job, _ = self.chosen_job()
        snapshot = json.loads(job["snapshot"])
        del snapshot[0]["card"]["article"]
        job["snapshot"] = json.dumps(snapshot)
        self.profile["curation"]["edit_selected"] = True
        args = SimpleNamespace(output=self.temporary.name, assets=self.temporary.name)
        later = NOW + timedelta(days=1)
        with patch.object(
            curation_cli,
            "edit_cached",
            side_effect=IssueError("fixture stops before API"),
        ) as edit:
            with self.assertRaisesRegex(IssueError, "fixture stops"):
                curation_cli.build_job(self.store, job, args, self.profile, later)
        self.assertEqual(edit.call_args.args[3], NOW.date().isoformat())
        self.assertEqual(edit.call_args.args[4], later)

    def test_busy_claim_lock_expires_before_it_can_mutate_state(self):
        import time
        from morning_magazine.curation_cli import state_lock, StateBusy

        path = Path(self.temporary.name) / "busy-state"
        start = time.monotonic()
        with state_lock(path):
            with self.assertRaises(StateBusy):
                with state_lock(path, timeout=0.05):
                    self.fail("An abandoned caller must never enter the claim")
        self.assertLess(time.monotonic() - start, 1)
        with state_lock(path, timeout=0.05):
            pass

    def test_shared_index_event_ids_do_not_collapse_distinct_articles(self):
        first = story(event_id="devlog:2026-12-04")
        first["source"].update(
            url="https://example.com/devlog/2026/", identity_scope="event"
        )
        second = story(
            2, event_id="devlog:2026-12-08", title="Компилятор сократил время сборки"
        )
        second["source"].update(
            url=first["source"]["url"],
            identity_scope="event",
            text="Компилятор изменил обработку зависимостей и сократил время сборки больших проектов благодаря независимой проверке модулей.",
        )
        self.assertNotEqual(self.add(first), self.add(second))

    def test_visual_block_never_becomes_built_or_deliverable(self):
        from morning_magazine.curation_cli import build_job

        job, _ = self.chosen_job()
        args = SimpleNamespace(output=self.temporary.name, assets=self.temporary.name)
        with patch(
            "morning_magazine.curation_cli.editor.lint",
            return_value=lint_report("story-1"),
        ), patch(
            "morning_magazine.curation_cli.layout.render_preview", return_value={}
        ), patch(
            "morning_magazine.curation_cli.visual_quality.inspect_pdf",
            return_value={"complete": True, "verdict": "block"},
        ):
            with self.assertRaisesRegex(IssueError, "layout density"):
                build_job(self.store, job, args, self.profile, NOW)
        self.assertNotEqual(self.store.jobs("reader")[0]["status"], "built")
        self.assertEqual(len(self.store.selected("reader")), 1)

    def test_native_hook_keeps_stdin_open_until_receipt(self):
        code = "import sys,json,select; json.loads(sys.stdin.readline()); ready=select.select([sys.stdin],[],[],0.1)[0]; print(json.dumps({'kind':'curation','status':'bad-eof' if ready else 'events','events':[]})); sys.stdout.flush()"
        profile = copy.deepcopy(self.profile)
        profile["curation"].update(
            command=[sys.executable, "-c", code], transport="native-hook"
        )
        self.assertEqual(
            curation_transport.request(profile, {"kind": "curation"})["status"],
            "events",
        )

    def test_fresh_explicit_include_can_readd_a_delivered_story(self):
        job, cards = self.chosen_job()
        self.store.update_job(job["id"], "delivered", {"message_id": 99})
        self.assertEqual(self.store.selected("reader"), [])
        self.store.apply_event(
            self.profile, self.event(cards[0], "undo", 3, message=10), NOW
        )
        self.store.apply_event(
            self.profile, self.event(cards[0], "include", 4, message=10), NOW
        )
        self.assertEqual(len(self.store.selected("reader")), 1)

    def test_verified_distribution_alias_folds_a_later_channel_repost(self):
        first = story()
        first["source"].update(
            primary_source_verified=True,
            distribution={"url": "https://t.me/example/123"},
        )
        candidate = self.add(first)
        repost = story(2, title="Автор показал приложение")
        repost["source"].update(
            url="https://t.me/example/123",
            text="Короткий пересказ того же приложения с другой формулировкой.",
        )
        self.assertEqual(
            self.store.ingest([repost], self.profile, NOW, self.temporary.name)[0][
                "candidate_id"
            ],
            candidate,
        )

    def test_document_claim_is_stable_and_settle_consumes_only_exact_receipt(self):
        import hashlib
        from morning_magazine.curation_documents import claim, settle
        from morning_magazine.content import digest

        job, _ = self.chosen_job()
        folder = Path(self.temporary.name) / "reader" / ("selected-" + job["id"])
        folder.mkdir(parents=True)
        pdf = folder / "Morning-Magazine.pdf"
        pdf.write_bytes(b"%PDF-1.4\nunit fixture\n")
        result = {
            "status": "preview",
            "print_ready": False,
            "reader_pdf": str(pdf),
            "pdf_hash": hashlib.sha256(pdf.read_bytes()).hexdigest(),
            "selection_digest": digest(json.loads(job["snapshot"])),
            "visual": {"complete": True, "verdict": "pass"},
            "lint": {"complete": True},
        }
        self.store.update_job(job["id"], "built", result)
        drifted = copy.deepcopy(self.profile)
        drifted["curation"]["topic_id"] = 9
        with self.assertRaisesRegex(IssueError, "immutable reader approval"):
            claim(self.store, drifted, self.temporary.name, NOW)
        self.assertEqual(self.store.jobs("reader")[0]["status"], "built")
        first = claim(self.store, self.profile, self.temporary.name, NOW)
        second = claim(self.store, self.profile, self.temporary.name, NOW)
        self.assertTrue(first["claim_new"])
        self.assertFalse(second["claim_new"])
        self.assertEqual(first["request_id"], second["request_id"])
        self.assertEqual(first["profile_id"], "reader")
        self.assertEqual(first["owner_id"], 42)
        self.assertEqual(len(self.store.selected("reader")), 1)
        receipt = {
            "schema": "morning-document-receipt@1",
            "job_id": job["id"],
            "request_id": first["request_id"],
            "sha256": first["sha256"],
            "bot_id": "100",
            "chat_id": 42,
            "owner_id": 42,
            "profile_id": "reader",
            "status": "delivered",
            "message_id": 99,
        }
        with self.assertRaises(IssueError):
            settle(self.store, self.profile, {**receipt, "chat_id": 98})
        self.assertEqual(
            settle(self.store, self.profile, receipt)["status"], "delivered"
        )
        self.assertEqual(
            settle(self.store, self.profile, receipt)["status"], "delivered"
        )
        self.assertEqual(self.store.selected("reader"), [])
        with self.assertRaises(IssueError):
            settle(self.store, self.profile, {**receipt, "message_id": 100})

    def test_two_chosen_revisions_produce_one_latest_article(self):
        first = story()
        old_id = self.add(first)
        old_cards = self.cards()
        self.delivered(old_cards[0], 10)
        self.delivered(old_cards[-1], 11)
        self.store.apply_event(
            self.profile, self.event(old_cards[0], "include", 1, message=10), NOW
        )
        updated = copy.deepcopy(first)
        updated["source"]["published_at"] = NOW.isoformat()
        updated["source"]["text"] += " Версия 2.0 добавляет резервное копирование."
        new_id = self.add(updated)
        new_cards = self.cards()
        self.delivered(new_cards[0], 12)
        self.store.apply_event(
            self.profile, self.event(new_cards[0], "include", 2, message=12), NOW
        )
        self.assertEqual([row["id"] for row in self.store.selected("reader")], [new_id])
        self.store.apply_event(
            self.profile, self.event(old_cards[-1], "assemble", 3, message=11), NOW
        )
        job = self.store.jobs("reader")[0]
        snapshot = json.loads(job["snapshot"])
        self.assertEqual(len(snapshot), 1)
        self.assertEqual(snapshot[0]["superseded"][0]["candidate_id"], old_id)
        self.store.update_job(job["id"], "delivered", {"message_id": 99})
        self.assertEqual(self.store.selected("reader"), [])


if __name__ == "__main__":
    unittest.main()
