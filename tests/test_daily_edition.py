import json
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from PIL import Image
from pypdf import PdfReader

from morning_magazine import cli, editor, layout, live_sources
from morning_magazine.content import IssueError, load_json, select_items, validate_item


ROOT = Path(__file__).resolve().parents[1]
NOW = datetime(2026, 12, 7, 12, tzinfo=timezone.utc)


def story(identity, category="ai", **changes):
    value = {
        "id": identity,
        "category": category,
        "audience": "public",
        "title": "Подтверждённая перемена в городе",
        "body": "В городе изменился маршрут. Подробности проверены по первоисточнику.",
        "source": {
            "url": "https://example.org/" + identity,
            "author": "Редакция",
            "text": "Проверенные сведения о событии. Точная цитата источника.",
            "published_at": "2026-12-07T09:00:00Z",
        },
    }
    value.update(changes)
    return value


class DailyEditionTests(unittest.TestCase):
    def setUp(self):
        self.profile = load_json(ROOT / "profiles/ultra.json")
        for category in ("friends", "local", "culture", "agents", "home", "ai"):
            self.profile["sections"][category] = {"max_items": 8}
        self.profile["sections"]["ai"]["priority"] = 1000

    def test_large_technical_feed_cannot_remove_other_candidate_pools(self):
        items = [story("ai-" + str(n)) for n in range(40)]
        items.extend([
            story("friend", "friends"),
            story("local", "local"),
            story("culture", "culture"),
            story("home", "home"),
            story("work", "agents", verified=True, result_url="https://example.org/proof"),
        ])
        selected, _ = select_items(items, self.profile, NOW, candidate_limit=8)
        self.assertEqual(len(selected), 8)
        self.assertTrue({"friends", "local", "culture", "home", "agents"}.issubset(
            {item["category"] for item in selected}
        ))

    def test_weighted_pools_target_two_technical_stories_out_of_eight(self):
        items = []
        for category in ("friends", "ai", "local", "agents", "home"):
            for n in range(8):
                items.append(story(category + str(n), category,
                                   verified=True, result_url="https://example.org/proof"))
        selected, _ = select_items(items, self.profile, NOW)
        self.assertEqual(sum(item["category"] == "ai" for item in selected), 2)
        self.assertEqual(len(selected), 8)

    def test_local_discovery_keeps_its_explicit_topic(self):
        profile = {"research_domains": ["city.example.org"],
                   "research_categories": {"city.example.org": "local"}}
        self.assertEqual(live_sources.source_category("https://city.example.org/news", profile), "local")
        with self.assertRaisesRegex(IssueError, "explicit"):
            live_sources.source_category("https://city.example.org/news", {"research_domains": ["city.example.org"]})

    def test_live_discovery_reserves_nontechnical_sources_before_fetch_limit(self):
        profile = {"research_domains": ["openai.com", "city.example.org"],
                   "research_categories": {"city.example.org": "local"}, "live_max_items": 6}
        urls = ["https://openai.com/" + str(n) for n in range(20)] + ["https://city.example.org/news"]
        response = {"content": [{"type": "web_search_tool_result", "content": [
            {"type": "web_search_result", "url": url} for url in urls
        ]}]}
        def candidate(url, domains, reader, now):
            return story(url, live_sources.source_category(url, reader)), None
        with tempfile.TemporaryDirectory() as directory, patch(
            "morning_magazine.live_sources.cached_search", return_value=(response, False)
        ), patch("morning_magazine.live_sources.candidate", side_effect=candidate):
            result = live_sources.collect_live(profile, NOW, directory)
        self.assertEqual(len(result["items"]), 6)
        self.assertIn("local", {item["category"] for item in result["items"]})

    def test_generated_or_unverified_cover_memes_are_rejected(self):
        with tempfile.TemporaryDirectory() as directory:
            Image.new("RGB", (80, 60), "white").save(Path(directory) / "asset.png")
            meme = story("meme", "meme", image={
                "path": "asset.png", "credit": "Автор", "rights": "Permission",
                "provenance": "original_editorial_illustration",
            })
            with self.assertRaisesRegex(IssueError, "existing.*meme"):
                validate_item(meme, directory)
            meme["image"]["provenance"] = "existing_published_meme"
            with self.assertRaisesRegex(IssueError, "meme"):
                validate_item(meme, directory)

    def test_cover_caption_is_never_generated_or_rewritten_by_the_editor(self):
        meme = story("meme", "meme")
        result, usage = editor.edit([meme], {})
        self.assertEqual(result, [meme])
        self.assertEqual(usage, {})

    def test_existing_meme_is_on_cover_without_a_separate_rubric(self):
        with tempfile.TemporaryDirectory() as directory:
            directory = Path(directory)
            Image.new("RGB", (120, 80), "white").save(directory / "asset.png")
            meme = story("meme", "meme", title="Опубликованный мем", page=4, image={
                "path": "asset.png", "credit": "Автор оригинала", "rights": "CC BY 4.0",
                "provenance": "existing_published_meme", "generated": False,
                "source_url": "https://example.org/original-image",
                "rights_verified": True, "context": "Реакция автора на событие сегодняшнего дня",
            })
            validate_item(meme, directory)
            output = directory / "reader.pdf"
            layout.render([story("news"), meme], self.profile, "2026-12-07", output, directory)
            pages = [page.extract_text() for page in PdfReader(output).pages]
            self.assertIn("".join(meme["title"].split()), "".join(pages[0].split()))
            self.assertNotIn("НА ПОСЛЕДНЕЙ", " ".join(pages))
            self.assertTrue(all("".join(meme["title"].split()) not in "".join(page.split()) for page in pages[1:]))

    def test_photo_and_substantial_copy_flow_across_columns_without_text_loss(self):
        with tempfile.TemporaryDirectory() as directory:
            directory = Path(directory)
            Image.new("RGB", (80, 80), "white").save(directory / "photo.png")
            article = story("long", body=(
                "Проверенные сведения описывают изменение местного маршрута. " * 12
            ).strip(), quote="Точная цитата источника.", image={
                "path": "photo.png", "credit": "Источник фотографии", "rights": "Own test asset",
            })
            output = directory / "reader.pdf"
            receipt = layout.render([article], self.profile, "2026-12-07", output, directory)
            text = " ".join(page.extract_text() for page in PdfReader(output).pages)
            self.assertIn("".join(article["body"].split()), "".join(text.split()))
            self.assertIn(article["quote"], text)
            self.assertGreaterEqual(receipt["body_pt"], 9.5)
            self.assertEqual(receipt["pages"], 4)

    def test_unfitting_story_is_deferred_without_losing_other_copy(self):
        huge = story("huge", body="Подтверждённые сведения. " * 700)
        good = story("fits")
        selected, rejected = layout.fit_items([huge, good], self.profile, ".")
        self.assertEqual([item["id"] for item in selected], ["fits"])
        self.assertEqual(rejected[0]["id"], "huge")
        self.assertIn("layout space", rejected[0]["reason"])
        self.assertEqual(good["body"], selected[0]["body"])

    def test_all_layout_deferrals_preserve_private_diagnostics(self):
        article = story("too-long", body="Проверенные сведения. " * 700)
        with tempfile.TemporaryDirectory() as directory:
            with self.assertRaisesRegex(IssueError, "private diagnostics"):
                cli.fit_for_publication(SimpleNamespace(output=directory), [article], [],
                                        self.profile, "2026-12-07", directory)
            report = next(Path(directory).rglob("*-layout.json"))
            self.assertEqual(report.stat().st_mode & 0o777, 0o600)
            saved = json.loads(report.read_text())
            self.assertEqual(saved["items"][0]["body"], article["body"])
            self.assertEqual(saved["rejected"][0]["id"], article["id"])

    def test_earlier_free_pages_remain_available_for_soft_page_preferences(self):
        items = [story(str(n), page=4, body="Проверенные сведения о событии. " * 9)
                 for n in range(6)]
        with tempfile.TemporaryDirectory() as directory:
            layout.render(items, self.profile, "2026-12-07", Path(directory) / "reader.pdf", directory)


if __name__ == "__main__":
    unittest.main()
