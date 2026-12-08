import sys
from pathlib import Path
import unittest

try:
    import numpy as np
except ModuleNotFoundError as error:
    if error.name!='numpy':raise
    raise unittest.SkipTest('NumPy is required for synthetic audio segment arrays') from None

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
from audio_segments import FRAME, RATE, SegmentConfig, StreamingSegments, SegmentCommitLedger, review_reasons


class FakeDetector:
    def __init__(self, scores):
        self.scores = list(scores)
        self.reset()

    def reset(self):
        self.index = 0

    def predict(self, frame):
        score = self.scores[self.index] if self.index < len(self.scores) else 0
        self.index += 1
        return score


def run(scores, samples, chunk=1600, config=None):
    stream = StreamingSegments(FakeDetector(scores), config)
    output = []
    for i in range(0, len(samples), chunk):
        output.extend(stream.push(samples[i:i + chunk]))
    output.extend(stream.finish())
    return output, stream


class StreamingSegmentTests(unittest.TestCase):
    def test_silence_and_short_click_do_not_emit(self):
        samples = np.zeros(FRAME * 40, np.float32)
        for scores in [[0] * 40, [0] * 5 + [1] * 2 + [0] * 33]:
            self.assertEqual(run(scores, samples)[0], [])

    def test_arbitrary_transport_chunks_give_identical_intervals(self):
        scores = [0] * 12 + [1] * 15 + [0] * 30 + [1] * 20 + [0] * 25
        samples = np.zeros(FRAME * len(scores) + 17, np.float32)
        expected = run(scores, samples, FRAME)[0]
        self.assertEqual(len(expected), 2)
        for chunk in [17, 319, 1600, RATE]:
            self.assertEqual(run(scores, samples, chunk)[0], expected)

    def test_preroll_tail_and_wait_are_distinct(self):
        scores = [0] * 12 + [1] * 10 + [0] * 22
        segment = run(scores, np.zeros(FRAME * len(scores), np.float32))[0][0]
        self.assertEqual(segment["start_sample"], 2 * FRAME)
        self.assertEqual(segment["end_sample"], 27 * FRAME)
        self.assertEqual(segment["finalized_at_sample"], 42 * FRAME)

    def test_max_duration_bounds_audio_and_preserves_continuation(self):
        config = SegmentConfig(pre_roll_frames=2, tail_frames=1, end_silence_frames=3, max_segment_frames=12)
        samples = np.zeros(31 * FRAME, np.float32)
        output, _ = run([1] * 31, samples, config=config)
        self.assertEqual([s["reason"] for s in output], ["max_duration", "max_duration", "end_of_stream"])
        self.assertEqual(output[0]["start_sample"], 0)
        self.assertEqual(output[-1]["end_sample"], len(samples))
        self.assertTrue(all(s["end_sample"] - s["start_sample"] <= 12 * FRAME for s in output))
        self.assertTrue(all(a["end_sample"] == b["start_sample"] for a, b in zip(output, output[1:])))

    def test_partial_final_frame_does_not_fabricate_time(self):
        samples = np.zeros(7 * FRAME + 17, np.float32)
        output, stream = run([1] * 8, samples)
        self.assertEqual(output[-1]["end_sample"], len(samples))
        self.assertEqual(stream.cursor, len(samples))
        self.assertEqual(stream.finish(), [])

    def test_cancel_discards_pending_candidate_and_rejects_more_audio(self):
        stream = StreamingSegments(FakeDetector([1] * 20))
        stream.push(np.zeros(7 * FRAME + 17, np.float32))
        stream.cancel()
        self.assertEqual(stream.finish(), [])
        self.assertEqual(len(stream.pending), 0)
        with self.assertRaisesRegex(ValueError, "closed"):
            stream.push(np.zeros(1, np.float32))

    def test_replay_and_overlap_rejected_but_repeated_text_kept(self):
        ledger = SegmentCommitLedger()
        first = {"sequence": 1, "start_sample": 0, "end_sample": 100, "text": "왜요"}
        self.assertTrue(ledger.accept(first))
        self.assertFalse(ledger.accept(first))
        self.assertFalse(ledger.accept({"sequence": 2, "start_sample": 90, "end_sample": 200}))
        self.assertTrue(ledger.accept({"sequence": 2, "start_sample": 100, "end_sample": 200, "text": "왜요"}))

    def test_bad_scores_audio_or_oversized_chunks_fail_closed(self):
        with self.assertRaises(ValueError):
            StreamingSegments(FakeDetector([float("nan")])).push(np.zeros(FRAME, np.float32))
        stream = StreamingSegments(FakeDetector([0]))
        for samples in [np.array([np.nan]), np.array([2]), np.zeros(RATE + 1), np.zeros((2, 2))]:
            with self.assertRaises(ValueError):
                stream.push(samples)

    def test_short_and_forced_chunks_require_review(self):
        self.assertEqual(review_reasons({"start_sample": 0, "end_sample": RATE // 2, "reason": "silence"}), ["short_audio_under_1.2s"])
        config = SegmentConfig(pre_roll_frames=2, tail_frames=1, end_silence_frames=3, max_segment_frames=80)
        output, _ = run([1] * 100, np.zeros(100 * FRAME, np.float32), config=config)
        self.assertEqual(len(output), 2)
        self.assertTrue(all("forced_split_or_continuation" in review_reasons(s) for s in output))


if __name__ == "__main__":
    unittest.main()
