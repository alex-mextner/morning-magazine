import copy
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path

from morning_magazine import curation_identity as identity
from morning_magazine.curation import Store

NOW = datetime(2026, 12, 8, 11, tzinfo=timezone.utc)
PROFILE = {"id": "reader", "sections": {"home": {}, "culture": {}}}


def application(identity_number=1):
    return {
        "id": f"application-{identity_number}",
        "category": "home",
        "audience": "public",
        "title": "Приложение управляет светом из панели Windows",
        "body": "Приложение добавляет управление освещением из панели задач компьютера.",
        "source": {
            "url": f"https://example.org/application/{identity_number}",
            "author": "Разработчик",
            "text": "Версия 1.0 открытого приложения добавляет управление светом домашними датчиками сценами климатом из панели задач Windows через Home Assistant без облачного сервиса.",
            "published_at": "2026-12-07T10:00:00+00:00",
        },
    }


class CrossUrlIdentityRevisionTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.folder = temporary.name
        self.store = Store(Path(self.folder) / "state.sqlite3")
        self.addCleanup(self.store.close)

    def ingest(self, item):
        return self.store.ingest([item], PROFILE, NOW, self.folder)[0]

    def row(self, candidate):
        return self.store.candidate("reader", candidate["candidate_id"])

    def test_later_paraphrase_on_new_url_does_not_create_a_revision(self):
        original = application()
        first = self.ingest(original)
        repost = application(2)
        repost["title"] = "Из панели Windows приложение управляет домашним светом"
        repost["source"].update(
            url="https://news.example.net/reported-application",
            published_at="2026-12-08T10:00:00+00:00",
            text="Управление светом домашними датчиками сценами климатом из панели задач Windows через Home Assistant добавляет версия 1.0 открытого приложения. Облачного сервиса не требуется.",
        )
        self.assertFalse(identity.aliases(original) & identity.aliases(repost))
        self.assertNotEqual(
            identity.source_fingerprint(original), identity.source_fingerprint(repost)
        )
        result = self.ingest(repost)
        self.assertEqual(result["outcome"], "duplicate")
        self.assertEqual(result["candidate_id"], first["candidate_id"])
        self.assertEqual(result["revision"], 1)
        self.assertEqual(
            self.store.db.execute("SELECT COUNT(*) FROM candidates").fetchone()[0], 1
        )

    def test_later_material_release_on_new_url_revises_the_same_story(self):
        original = application()
        first = self.ingest(original)
        update = application(2)
        update["source"].update(
            url="https://releases.example.net/application-2",
            published_at="2026-12-08T10:00:00+00:00",
            text=original["source"]["text"].replace("1.0", "2.0")
            + " Добавлены локальные резервные копии настроек и восстановление после потери соединения.",
        )
        self.assertFalse(identity.aliases(original) & identity.aliases(update))
        result = self.ingest(update)
        self.assertEqual(result["outcome"], "revision")
        self.assertEqual(result["revision"], 2)
        self.assertNotEqual(result["candidate_id"], first["candidate_id"])
        self.assertEqual(self.row(result)["story"], self.row(first)["story"])
        self.assertEqual(self.row(first)["item"], original)
        self.assertEqual(self.row(result)["item"], update)
        self.assertEqual(
            self.store.db.execute("SELECT COUNT(*) FROM candidates").fetchone()[0], 2
        )

    def test_distinct_dated_concerts_with_shared_copy_do_not_merge(self):
        first_event = application()
        first_event.update(
            category="culture",
            title="Камерный концерт в галерее Artget",
            event_id="artget:2026-12-10:flute",
            schedule={"starts_at": "2026-12-10T19:00:00+01:00"},
        )
        first_event["source"].update(
            url="https://example.org/calendar/december",
            identity_scope="event",
            text="Культурный центр Белграда приглашает на камерный концерт в галерее Artget. Вечер флейты состоится 10 декабря в 19:00, в программе классические произведения австралийских композиторов.",
        )
        second_event = copy.deepcopy(first_event)
        second_event.update(
            id="application-2",
            event_id="artget:2026-12-11:piano",
            schedule={"starts_at": "2026-12-11T19:00:00+01:00"},
        )
        second_event["source"]["text"] = (
            first_event["source"]["text"]
            .replace("флейты", "фортепиано")
            .replace("10 декабря", "11 декабря")
        )
        self.assertFalse(identity.aliases(first_event) & identity.aliases(second_event))
        first = self.ingest(first_event)
        second = self.ingest(second_event)
        self.assertEqual(second["outcome"], "new")
        self.assertEqual(second["revision"], 1)
        self.assertNotEqual(self.row(first)["story"], self.row(second)["story"])
        self.assertEqual(
            self.store.db.execute("SELECT COUNT(*) FROM candidates").fetchone()[0], 2
        )

    def test_distinct_annual_index_anchors_keep_their_primary_url_identity(self):
        annual = "https://example.org/2026/"
        app = application()
        app["source"].update(
            url=annual, permalink=annual + "#app", primary_url=annual + "#app"
        )
        concert = application(2)
        concert.update(
            category="culture",
            title="Джазовый квартет исполнит концерт в галерее",
            body="В галерее состоится выступление джазового квартета.",
        )
        concert["source"].update(
            url=annual,
            permalink=annual + "#concert",
            primary_url=annual + "#concert",
            text="В галерее выступит джазовый квартет. Музыканты исполнят акустическую программу из произведений сербских композиторов. Билеты доступны в кассе организатора.",
        )
        self.assertFalse(identity.aliases(app) & identity.aliases(concert))
        self.assertIn("url:https://example.org/2026#app", identity.aliases(app))
        self.assertIn("url:https://example.org/2026#concert", identity.aliases(concert))
        self.assertNotIn("url:https://example.org/2026", identity.aliases(app))
        first = self.ingest(app)
        second = self.ingest(concert)
        self.assertEqual(second["outcome"], "new")
        self.assertEqual(second["revision"], 1)
        self.assertNotEqual(self.row(first)["story"], self.row(second)["story"])
        self.assertEqual(
            self.store.db.execute("SELECT COUNT(*) FROM candidates").fetchone()[0], 2
        )

    def test_shared_index_is_excluded_from_every_alias_path_with_a_permalink(self):
        annual = "https://example.org/2026/"
        app = application()
        app["source"].update(
            url=annual, permalink=annual + "#app", primary_url=annual,
            primary_source_verified=True,
            distribution={"url": annual + "?utm_campaign=feed"},
        )
        app["source_event_ids"] = [annual + "?utm_source=app"]
        concert = application(2)
        concert.update(
            category="culture",
            title="Джазовый квартет выступит в галерее",
            body="Музыканты исполнят акустическую концертную программу.",
            source_event_ids=[annual + "?utm_source=concert"],
        )
        concert["source"].update(
            url=annual,
            permalink=annual + "#concert",
            primary_url=annual,
            primary_source_verified=True,
            distribution={"url": annual + "?utm_campaign=feed"},
            text="Джазовый квартет исполнит акустическую программу в городской галерее. На сцене выступят музыканты из Сербии, билеты продаёт касса организатора.",
        )
        self.assertEqual(
            identity.aliases(app),
            {"item:application-1", "url:https://example.org/2026#app"},
        )
        self.assertFalse(identity.aliases(app) & identity.aliases(concert))
        first = self.ingest(app)
        second = self.ingest(concert)
        self.assertEqual(second["outcome"], "new")
        self.assertNotEqual(self.row(first)["story"], self.row(second)["story"])
        self.assertEqual(
            self.store.db.execute("SELECT COUNT(*) FROM candidates").fetchone()[0], 2
        )
        report = application(3)
        report["source"].update(
            permalink="https://news.example.net/app-report",
            primary_url="https://developer.example.net/releases/app-1.0",
        )
        self.assertIn(
            "url:https://developer.example.net/releases/app-1.0",
            identity.aliases(report),
        )


if __name__ == "__main__":
    unittest.main()
