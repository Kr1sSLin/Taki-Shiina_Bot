import json
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "Taki_Shiina_Bot"))
from scripts.evaluate_memory_retrieval import CASES, bank, evaluate, fact
from services.input_budget import CANDIDATE_BYTES, CANDIDATE_COUNT, json_bytes
from services.memory_retrieval import select_candidates, should_skip_extraction, terms


class MemoryRetrievalTests(unittest.TestCase):
    corpus = json.loads(CASES.read_text(encoding="utf-8"))

    def test_user_scenario_reference_without_subject_reaches_coffee(self):
        # 用户：好想喝茶啊 / bot：你以前不是爱喝咖啡吗 / 用户：现在不爱喝了
        core, facts = bank(self.corpus, 1500, 7)
        coffee = core["coffee"]["fact_id"]
        self.assertFalse(should_skip_extraction("现在不爱喝了", [coffee]))
        chosen = select_candidates("现在不爱喝了", facts, used_ids=[coffee])
        self.assertEqual(chosen[0]["fact_id"], coffee)

    def test_single_character_object_matches(self):
        self.assertIn("茶", terms("好想喝茶啊"))
        self.assertIn("茶", terms("用户喜欢茶"))

    def test_skip_rules_only_drop_content_free_messages(self):
        skip = self.corpus["skip"]
        for text in skip["should_skip"]:
            self.assertTrue(should_skip_extraction(text), text)
        for text in skip["must_extract"]:
            self.assertFalse(should_skip_extraction(text), text)
        # A bare confirmation must reach extraction when the previous reply cited a memory.
        for text in skip["confirm_after_memory"]:
            self.assertFalse(should_skip_extraction(text, ["cited-fact"]), text)

    def test_candidates_never_exceed_one_scan_page(self):
        _, facts = bank(self.corpus, 1500, 7)
        for case in self.corpus["cases"]:
            chosen = select_candidates(case["input"], facts)
            self.assertLessEqual(len(chosen), CANDIDATE_COUNT)
            self.assertLessEqual(json_bytes(chosen), CANDIDATE_BYTES)

    def test_recall_matches_full_scan_on_labeled_cases_across_seeds(self):
        for seed in range(1, 6):
            report = evaluate(self.corpus, 1500, seed)
            self.assertGreaterEqual(report["full_scan_pages"], 25)
            self.assertEqual(report["recall"]["new"]["rate"], 1.0, seed)
            self.assertLess(report["recall"]["baseline"]["rate"], 0.5, seed)
            self.assertEqual(report["skip_errors"], [])

    def test_used_ids_always_first_even_without_lexical_overlap(self):
        target = fact("用户有女朋友", 1)
        noise = [fact(f"用户早就去过第{n}个地方", 1) for n in range(200)]
        chosen = select_candidates("早就不是了", noise + [target], used_ids=[target["fact_id"]])
        self.assertEqual(chosen[0]["fact_id"], target["fact_id"])


if __name__ == "__main__":
    unittest.main()
