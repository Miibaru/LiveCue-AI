"""Synthetic block envelopes only; no device, SDK, audio files or model."""
from array import array
from vad_synthetic import wave
from concurrent.futures import ThreadPoolExecutor
import time,unittest
from backend.livecue.application.local_pcm_collector import PCMCollector,CollectorError
from backend.livecue.providers.contracts import Cancellation
from backend.livecue.workers.local_vad import LocalVAD

class PCMCollectorTests(unittest.TestCase):
    def feed(self,c,levels):
        for level in levels:c.feed(array('f',wave(level,index=c._vad.cursor//800) if level>=.001 else [level]*800))
    def complete(self,c):self.feed(c,[0.]*20+[.01]*10+[0.]*18)
    def take(self,c):
        with ThreadPoolExecutor(1) as p:return p.submit(c.take_comparison).result(2)
    def test_same_baseline_bounds_and_common_overlap(self):
        c=PCMCollector();v=LocalVAD();expected=None
        for level in [0.]*20+[.0001]*8+[.01]*10+[0.]*18:
            block=array('f',wave(level,index=c._vad.cursor//800) if level>=.001 else [level]*800);c.feed(block);_,segment=v.feed(block)
            if segment:expected=(segment[0],len(segment[1])//2)
        self.assertEqual(c.state,'ready');self.assertEqual(c.bounds['baseline_start'],expected[0])
        self.assertEqual(c.bounds['end']-expected[0],expected[1]);self.assertEqual(c.bounds['trim_samples'],4800)
        seen={};pair=self.take(c)
        with ThreadPoolExecutor(1) as p:
            result=p.submit(pair.run,lambda label,pcm,*a,**k:seen.setdefault(label,bytes(pcm)) and '',Cancellation(time.monotonic()+10,time.monotonic)).result(2)
        self.assertEqual(seen['candidate'][9600:],seen['baseline'])
        self.assertTrue(any(seen['candidate'][:9600]));self.assertTrue(any(seen['baseline'][:4800]))
        self.assertFalse(result.metadata['engine_verified']);self.assertEqual(c.state,'consumed')
    def test_short_history_is_terminal_without_padding(self):
        c=PCMCollector();self.feed(c,[.01]*3)
        self.assertEqual((c.state,c.reason),('failed','insufficient_history'))
        self.assertFalse(c._raw);self.assertFalse(c._ring)
    def test_short_noise_is_rejected_before_one_valid_segment(self):
        for burst in (3,6,7):
            c=PCMCollector();self.feed(c,[0.]*20+[.01]*burst+[0.]*18)
            self.assertEqual(c.state,'collecting');self.assertFalse(c._raw)
            self.complete(c);self.assertEqual(c.state,'ready');self.take(c).stop()
    def test_overflow_erases_and_disallows_late_handoff(self):
        c=PCMCollector();self.feed(c,[0.]*20+[.01]*5);refs=[c._raw,*c._ring,*c._vad.active]
        c.feed(array('f',[.01]*800),overflow=True)
        self.assertEqual(c.reason,'capture_overflow');self.assertTrue(all(not any(x) for x in refs))
        with self.assertRaises(CollectorError):self.take(c)
    def test_stop_ready_erases_without_handoff(self):
        c=PCMCollector();self.complete(c);refs=[c._raw,*c._ring,*c._vad.pre]
        c.stop();c.stop();self.assertEqual(c.state,'stopped');self.assertTrue(all(not any(x) for x in refs))
        with self.assertRaises(CollectorError):self.take(c)
    def test_segment_cap_is_not_a_completed_utterance(self):
        c=PCMCollector();self.feed(c,[0.]*20+[.01]*230)
        self.assertEqual((c.state,c.reason),('failed','segment_limit'));self.assertFalse(c._raw)
    def test_waiting_has_fixed_budget(self):
        c=PCMCollector();self.feed(c,[0.]*600)
        self.assertEqual((c.state,c.reason),('failed','capture_limit'));self.assertFalse(c._ring)
    def test_invalid_block_is_terminal_and_contains_no_payload(self):
        for block in ([.1]*799,[float('nan')]*800,[1.1]*800,['private']*800):
            c=PCMCollector();c.feed(block);self.assertEqual(c.reason,'invalid_audio_block');self.assertFalse(c._raw)
    def test_only_one_segment_and_one_handoff(self):
        c=PCMCollector();self.complete(c);bounds=dict(c.bounds);self.complete(c)
        self.assertEqual(c.bounds,bounds);pair=self.take(c);pair.stop()
        with self.assertRaises(CollectorError):self.take(c)
        self.complete(c);self.assertEqual(c.state,'consumed')
    def test_handoff_requires_worker(self):
        c=PCMCollector();self.complete(c)
        with self.assertRaisesRegex(CollectorError,'worker_required'):c.take_comparison()
        self.assertEqual(c.state,'ready');c.stop()
    def test_unconnected_collector_needs_no_socket_or_process(self):
        from unittest.mock import patch
        with patch('socket.socket',side_effect=AssertionError('socket')),patch('subprocess.Popen',side_effect=AssertionError('process')):
            c=PCMCollector();self.complete(c);self.take(c).stop()
    def test_production_preroll_stays_300ms(self):self.assertEqual(LocalVAD.PREROLL_BLOCKS,6)
    def test_longest_non_cap_segment_is_bounded_and_keeps_same_end(self):
        c=PCMCollector();self.feed(c,[0.]*20+[.01]*208+[0.]*18)
        self.assertEqual(c.state,'ready');self.assertEqual(c.bounds['end']-c.bounds['root_start'],235*800)
        pair=self.take(c);self.assertEqual(len(pair._data['candidate']),235*1600);pair.stop()
    def test_async_worker_cannot_build_pcm_on_event_loop(self):
        import asyncio
        c=PCMCollector();self.complete(c)
        async def task():
            with self.assertRaisesRegex(CollectorError,'worker_required'):c.take_comparison()
        with ThreadPoolExecutor(1) as p:p.submit(asyncio.run,task()).result(2)
        self.assertEqual(c.state,'ready');c.stop()
    def test_stop_while_waiting_erases_ring_and_ignores_future_input(self):
        c=PCMCollector();self.feed(c,[.0001]*20);refs=list(c._ring);c.stop()
        self.complete(c);self.assertEqual(c.state,'stopped');self.assertTrue(all(not any(x) for x in refs))
    def test_failed_comparison_creation_erases_without_private_error(self):
        from unittest.mock import patch
        c=PCMCollector();self.complete(c);raw=c._raw
        with patch('backend.livecue.application.local_pcm_collector.PCMComparison',side_effect=RuntimeError('private')):
            with self.assertRaisesRegex(CollectorError,'^comparison_failed$'):self.take(c)
        self.assertEqual(c.state,'failed');self.assertFalse(any(raw))
    def test_handoff_erases_owned_float_storage_but_not_caller_input(self):
        c=PCMCollector();block=array('f',[.0001]*800)
        for _ in range(20):c.feed(block)
        self.feed(c,[.01]*10+[0.]*18);refs=[c._raw,*c._ring,*c._vad.pre]
        pair=self.take(c);self.assertTrue(all(not any(x) for x in refs));self.assertTrue(any(block))
        c.stop();self.assertFalse(pair.erased)  # ownership transferred; caller must stop pair.
        pair.stop();self.assertTrue(pair.erased)
