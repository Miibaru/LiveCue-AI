"""Synthetic RMS blocks only: soft speech continuity and low-density boundaries."""
import random
from vad_synthetic import wave
import unittest

from backend.livecue.workers.local_vad import LocalVAD
from test_vad_raw_floor import run


def continuation_probe(factory=LocalVAD, *, seed=7, amplitude=.006, jitter=.1,
                       pause=0, modulation=1, noise=False,loud_ratio=.2,period=8,loud_jitter=.3):
    rng = random.Random(seed)
    vad = factory()
    run(vad, [(.001, 40)])
    segments = []

    def feed(level,voice=True):
        _, segment = vad.feed(wave(level,voice,index=vad.cursor//800))
        if segment:
            segments.append((segment[0] / 16000,
                             (segment[0] + len(segment[1]) // 2) / 16000))

    for i in range(40):
        feed(.02 * (1 if i % 8 < 4 else loud_ratio) * (1 + rng.uniform(-loud_jitter, loud_jitter)))
    for _ in range(round(pause * 20)):
        feed(.001,False)
    start = vad.cursor / 16000
    initial_threshold = vad.threshold
    above = 0
    expected_above = 0
    recovered = None
    for i in range(800 if noise else 300):
        level = amplitude * (1 + rng.uniform(-jitter, jitter))
        if i % period >= max(1,period//2):
            level *= modulation
        feed(level,not noise)
        above += level > vad.threshold
        expected_above += level > initial_threshold
        if recovered is None and vad.threshold > amplitude * (1 + jitter):
            recovered = (i + 1) * .05
    held = vad._held
    threshold = vad.threshold
    end = vad.cursor / 16000
    for _ in range(40):
        feed(.001,False)
    return dict(above=above, held=held, threshold=threshold, segments=segments,
                start=start, end=end, recovery=recovered,expected_above=expected_above,
                initial_threshold=initial_threshold)


class SoftContinuationTests(unittest.TestCase):
    def test_speech_evidence_is_cleared_by_silence_rebase_and_explicit_clear(self):
        for ending in ('silence','rebase','clear'):
            with self.subTest(ending=ending):
                v=LocalVAD();run(v,[(.001,40)])
                run(v,[(.02,4),(.0045,4)]*5)
                self.assertTrue(v._speech_modulated)
                if ending=='clear':v.clear()
                else:
                    for i in range(650):v.feed(wave(.001 if ending=='silence' else .006,False,index=i))
                self.assertFalse(v._speech_modulated)

    def test_loud_then_soft_for_fifteen_seconds_across_seeds_and_short_pauses(self):
        for seed in (7, 19, 37, 2026, 20261023):
            for amplitude in (.005, .006, .008, .01, .012):
                for jitter in (.1, .45):
                    for pause in (0, .5):
                        for modulation in (1, .5):
                            with self.subTest(seed=seed, amplitude=amplitude, jitter=jitter,
                                              pause=pause, modulation=modulation):
                                result = continuation_probe(seed=seed, amplitude=amplitude,
                                    jitter=jitter, pause=pause, modulation=modulation)
                                self.assertTrue(result['held'])
                                # Tail remains voiced, even where low syllables fall below threshold.
                                self.assertEqual(result['above'],result['expected_above'])
                                self.assertLessEqual(result['threshold'],result['initial_threshold'])
                                self.assertGreaterEqual(result['segments'][-1][1],result['end'])
                                for left,right in zip(result['segments'],result['segments'][1:]):
                                    self.assertLessEqual(right[0],left[1])

    def test_noise_after_modulated_speech_still_recovers_within_thirty_seconds(self):
        for seed in (7, 19, 37, 2026, 20261023):
            for amplitude in (.001, .006, .015):
                for jitter in (.1, .3):
                    with self.subTest(seed=seed, amplitude=amplitude, jitter=jitter):
                        result=continuation_probe(seed=seed, amplitude=amplitude,
                                                  jitter=jitter, noise=True)
                        self.assertIsNotNone(result['recovery'])
                        self.assertLessEqual(result['recovery'],30)
                        self.assertTrue(all(end-result['start']<=31 for _,end in result['segments']))

    def test_short_answer_and_stuttering_are_preserved_but_ultra_sparse_is_dropped(self):
        answer=run(LocalVAD(),[(.001,40),(.02,8),(.001,40)])
        self.assertEqual(len(answer),1)
        stutter=run(LocalVAD(),[(.001,40)]+[(.02,8),(.001,16)]*6+[(.001,40)])
        self.assertEqual(len(stutter),1)
        self.assertGreaterEqual(stutter[0][1],8.4)
        sparse=run(LocalVAD(),[(.001,40)]+[(.02,3),(.001,17)]*15+[(.001,40)])
        self.assertEqual(sparse,[])


if __name__ == '__main__':
    unittest.main()
