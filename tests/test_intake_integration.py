import json
import os
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from morning_magazine import cli, collectors, editor, state
from morning_magazine.content import IssueError, select_items, validate_item


def weather_item(now):
    return {
        "id": "weather",
        "category": "weather",
        "audience": "public",
        "title": "В прогнозе появилась гроза",
        "body": "В суточном прогнозе появилась гроза. Это прогноз, а не официальное предупреждение.",
        "event_at": now.isoformat(),
        "forecast_change": True,
        "temperature_delta_c": 0,
        "copy_locked": True,
        "source": {
            "url": "https://example.org/forecast",
            "author": "Прогноз",
            "text": "Original forecast JSON",
        },
    }


def news_item():
    return {
        "id": "news",
        "category": "ai",
        "audience": "public",
        "title": "Новость",
        "body": "Первоначальный текст.",
        "source": {
            "url": "https://example.org/news",
            "author": "Издатель",
            "text": "Original announcement.",
        },
    }


def response(body="Выпущена полезная функция."):
    return {
        "content": [
            {
                "type": "text",
                "text": json.dumps(
                    [{"id": "news", "title": "Вышла новая функция", "body": body}]
                ),
            }
        ],
        "usage": {"output_tokens": 20},
    }


class IntakeIntegrationTests(unittest.TestCase):
    def setUp(self):
        self.now = datetime.now(timezone.utc)

    def test_enriched_feed_receipt_and_asset_context_survive_collection(self):
        spec = {
            "type": "rss",
            "enrich": True,
            "url": "https://example.org/feed",
            "article_domains": ["example.org"],
        }
        profile = {"sources": [spec]}
        payload = {
            "items": [news_item()],
            "collection_failures": [],
            "rss_intake": {"items": 1},
        }
        with tempfile.TemporaryDirectory() as directory, patch(
            "morning_magazine.rss_enrichment.collect", return_value=payload
        ) as intake:
            result = collectors.collect(
                profile, directory, assets_root=directory, now=self.now
            )
            intake.assert_called_once_with(spec, profile, self.now, Path(directory))
            self.assertEqual(result["items"], payload["items"])
            self.assertEqual(
                result["collector_receipts"][0]["rss_intake"], {"items": 1}
            )

    def test_weather_dispatch_preserves_no_change_receipt(self):
        payload = {
            "items": [],
            "collection_failures": [],
            "weather_check": {"status": "no_material_change"},
        }
        with patch("morning_magazine.weather_intake.collect", return_value=payload):
            result = collectors.collect(
                {"sources": [{"type": "weather"}]}, ".", now=self.now
            )
        self.assertEqual(result["items"], [])
        self.assertEqual(
            result["collector_receipts"][0]["weather_check"]["status"],
            "no_material_change",
        )

    def test_new_forecast_condition_is_eligible_without_temperature_delta(self):
        item = weather_item(self.now)
        selected, rejected = select_items(
            [item], {"id": "reader", "sections": {"weather": {}}}, self.now
        )
        self.assertEqual(selected, [item])
        self.assertEqual(rejected, [])
        item["copy_locked"] = "false"
        with self.assertRaises(IssueError):
            validate_item(item, ".")

    def test_locked_copy_needs_no_model_or_key(self):
        item = weather_item(self.now)
        with tempfile.TemporaryDirectory() as directory, patch.dict(
            os.environ, {}, clear=True
        ), patch("morning_magazine.editor.anthropic") as provider:
            result, usage = cli.edit_cached(
                SimpleNamespace(edit=True, output=directory),
                {},
                [item],
                self.now.date().isoformat(),
                self.now,
            )
            self.assertEqual(result, [item])
            self.assertEqual(usage, {})
            provider.assert_not_called()

    def test_cached_edit_merges_current_locked_copy_without_rebilling(self):
        weather = weather_item(self.now)
        with tempfile.TemporaryDirectory() as directory, patch.dict(
            os.environ, {"ANTHROPIC_API_KEY": "test-value"}
        ), patch(
            "morning_magazine.editor.anthropic", return_value=response()
        ) as provider:
            args = SimpleNamespace(edit=True, output=directory)
            first, _ = cli.edit_cached(
                args, {}, [news_item(), weather], "2026-12-06", self.now
            )
            updated = {**weather, "body": "Прогноз уточнили, исходные числа сохранены."}
            second, _ = cli.edit_cached(
                args, {}, [news_item(), updated], "2026-12-06", self.now
            )
            self.assertEqual(provider.call_count, 1)
            self.assertEqual(first[1]["body"], weather["body"])
            self.assertEqual(second[1]["body"], updated["body"])

    def test_telegram_body_must_keep_reporter_attribution(self):
        item = news_item()
        item["source"].update(
            evidence_kind="telegram_report",
            primary_source_verified=False,
            author="Лента ИИ",
        )
        with self.assertRaises(IssueError):
            editor.edit([item], {}, response=response())
        result, _ = editor.edit(
            [item], {}, response=response("Лента ИИ сообщила о выпуске новой функции.")
        )
        self.assertIs(result[0]["source"]["primary_source_verified"], False)

    def test_locked_copy_cannot_skip_textlint_or_become_ready_on_failure(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            input_path = root / "events.json"
            input_path.write_text(json.dumps({"items": [weather_item(self.now)]}))
            args = SimpleNamespace(
                date=None,
                demo=False,
                draft=False,
                edit=True,
                live=False,
                input=str(input_path),
                profile=str(root / "profile.json"),
                assets=str(root),
                output=str(root / "output"),
                state=str(root / "state.sqlite3"),
            )
            profile = {"id": "reader", "timezone": "UTC", "sections": {"weather": {}}}
            with patch(
                "morning_magazine.editor.lint", side_effect=IssueError("style rejected")
            ) as lint, patch("morning_magazine.editor.anthropic") as provider:
                with self.assertRaisesRegex(IssueError, "style rejected"):
                    cli.build(args, profile)
                lint.assert_called_once()
                provider.assert_not_called()
            self.assertEqual(
                state.connect(args.state)
                .execute("SELECT count(*) FROM editions")
                .fetchone()[0],
                0,
            )


if __name__ == "__main__":
    unittest.main()
