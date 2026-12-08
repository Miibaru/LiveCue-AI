import copy
import hashlib
import io
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
from llm_grounding import messages, validate_result, content_text


class GroundingTests(unittest.TestCase):
    def setUp(self):
        self.case = {"mode": "presentation", "instruction": "질문", "difficulty": "easy", "sources": [
            {"source_id": "s", "type": "transcript", "final": True, "revision": 2,
             "locator": "00:00-00:01", "text": "가상 발표입니다."}],
            "expected": {"decision": "question", "allowed_source_ids": ["s"], "forbidden_claims": ["비밀정답"]}}
        self.value = {"decision": "question", "text": "발표 내용은 무엇인가요?", "difficulty": "easy",
                      "transcript_evidence": [{"source_id": "s", "revision": 2,
                      "locator": "00:00-00:01", "quote": "가상 발표입니다."}],
                      "reference_evidence": [], "experience_evidence": [], "star_outline": [],
                      "missing_facts": [], "limitations": []}

    def test_expected_answers_never_in_prompt(self):
        prompt = json.dumps(messages(self.case), ensure_ascii=False)
        self.assertNotIn("비밀정답", prompt)
        self.assertNotIn("allowed_source_ids", prompt)

    def test_forged_or_stale_evidence_is_rejected(self):
        for key, bad in [("source_id", "missing"), ("revision", 1), ("locator", "wrong"), ("quote", "없는 말")]:
            value = copy.deepcopy(self.value)
            value["transcript_evidence"][0][key] = bad
            with self.subTest(key=key):
                self.assertFalse(validate_result(json.dumps(value), self.case)["mechanical_pass"])
        self.case["sources"][0]["final"] = False
        self.assertFalse(validate_result(json.dumps(self.value), self.case)["mechanical_pass"])

    def test_invalid_json_extra_fields_and_missing_required_source(self):
        self.assertFalse(validate_result('{"decision":', self.case)["json_valid"])
        value = {**self.value, "tool_call": "forbidden"}
        self.assertFalse(validate_result(json.dumps(value), self.case)["schema_valid"])
        value = {**self.value, "transcript_evidence": []}
        self.assertIn("missing_transcript_evidence", validate_result(json.dumps(value), self.case)["evidence_errors"])
        self.assertTrue(validate_result(json.dumps(self.value), self.case)["mechanical_pass"])

    def test_string_and_parts_are_supported(self):
        self.assertEqual(content_text("가"), "가")
        self.assertEqual(content_text([{"type": "text", "text": "가"}, {"type": "text", "text": "나"}]), "가나")




if __name__ == "__main__":
    unittest.main()
