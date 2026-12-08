"""Synthetic onset retention properties; no SDK, microphone or user audio."""
import unittest,sys
from vad_synthetic import wave
from array import array
from backend.livecue.workers.local_vad import LocalVAD

def sequence(weak_blocks=8):
    return [(0.,20),(1e-4,weak_blocks),(.01,20),(0.,20)]

class CandidateVAD(LocalVAD):
    """Rejected experiment retained for synthetic evidence, not product default."""
    PREROLL_BLOCKS=12

def run_sequence(parts):
    v=CandidateVAD();segments=[]
    for level,count in parts:
        for _ in range(count):
            _,segment=v.feed(wave(level,index=v.cursor//800) if level>=.001 else [level]*800)
            if segment:segments.append(segment)
    return v,segments

class OnsetRetentionTests(unittest.TestCase):
    def test_candidate_quiet_400ms_onset_is_retained_before_stronger_voice(self):
        _,segments=run_sequence(sequence())
        self.assertEqual(len(segments),1)
        start,pcm=segments[0];onset=20*800
        self.assertLessEqual(start,onset,'Quiet onset was cropped before transcription')
        self.assertGreater(len(pcm)//2,onset-start)
    def test_retained_quiet_prefix_contains_samples_not_just_padding(self):
        for weak in (2,5,8):
            with self.subTest(weak_ms=weak*50):
                _,segments=run_sequence(sequence(weak));start,pcm=segments[0]
                values=array('h');values.frombytes(pcm)
                if sys.byteorder!='little':values.byteswap()
                offset=20*800-start;prefix=values[offset:offset+weak*800]
                self.assertGreaterEqual(offset,0);self.assertEqual(len(prefix),weak*800)
                self.assertTrue(all(value>0 for value in prefix))
    def test_history_does_not_delay_end_of_utterance(self):
        for weak in (0,2,5,8):
            v,segments=run_sequence(sequence(weak));start,pcm=segments[0]
            self.assertEqual(start+len(pcm)//2,(20+weak+20+18)*800)
            self.assertAlmostEqual(v.last_end_delay,.9)
            self.assertLessEqual(len(pcm),12*32000)
    def test_clear_discards_weak_prefix_and_history_stays_bounded(self):
        v=CandidateVAD()
        for _ in range(100):v.feed([1e-4]*800)
        self.assertLessEqual(len(v.pre),12)
        v.clear();self.assertFalse(v.pre);self.assertFalse(v.active)
        segments=[]
        for level,count in ((.01,8),(0.,20)):
            for _ in range(count):
                _,segment=v.feed(wave(level,index=v.cursor//800) if level>=.001 else [level]*800)
                if segment:segments.append(segment)
        self.assertEqual(len(segments),1);self.assertEqual(segments[0][0],0)
