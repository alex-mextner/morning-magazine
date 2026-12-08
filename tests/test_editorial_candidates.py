import unittest
from datetime import datetime, timezone

from morning_magazine.content import IssueError, budget_items, select_items
from test_editorial_omission import story


class EditorialCandidateTests(unittest.TestCase):
    def setUp(self):
        self.now = datetime.now(timezone.utc)
        self.profile = {
            "id": "reader",
            "max_items": 8,
            "sections": {"ai": {"max_items": 4}},
        }

    def test_candidate_pool_is_bounded_and_retains_source_rejection_metadata(self):
        items = [story(index) for index in range(18)]
        selected, rejected = select_items(
            items, self.profile, self.now, candidate_limit=16
        )
        self.assertEqual(len(selected), 16)
        self.assertEqual(len(rejected), 2)
        self.assertTrue(all(row["url"] and row["title"] for row in rejected))
        self.assertTrue(
            all(row["reason"] == "editorial candidate limit" for row in rejected)
        )
        printed, budget_rejected = budget_items(selected, self.profile)
        self.assertEqual(len(printed), 4)
        self.assertEqual(len(budget_rejected), 12)

    def test_pool_size_cannot_be_unbounded_or_a_boolean(self):
        for value in (0, 17, True, "4", 1.5):
            with self.subTest(value=value), self.assertRaises(IssueError):
                select_items([], self.profile, self.now, candidate_limit=value)

    def test_pool_still_enforces_audience_and_duplicate_boundaries(self):
        valid, wrong, duplicate = story(0), story(1), story(2)
        wrong["audience"] = "another-reader"
        duplicate["source"]["url"] = valid["source"]["url"]
        selected, rejected = select_items(
            [valid, wrong, duplicate], self.profile, self.now, candidate_limit=16
        )
        self.assertEqual([row["id"] for row in selected], [valid["id"]])
        self.assertEqual(
            {row["reason"] for row in rejected}, {"different audience", "duplicate"}
        )


if __name__ == "__main__":
    unittest.main()
