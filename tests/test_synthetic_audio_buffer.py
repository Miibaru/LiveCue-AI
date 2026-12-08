from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
import time
import unittest
from unittest.mock import patch

from backend.livecue.application.synthetic_audio_buffer import SyntheticAudioBuffer,SyntheticAudioDenied
from backend.livecue.security.device_audio import DeviceAudioFrame,PCM_BYTES
from backend.livecue.providers.contracts import Cancellation


class SyntheticAudioBufferTests(unittest.TestCase):
    def setUp(self):
        self.buffer=SyntheticAudioBuffer('synthetic-session');self.addCleanup(self.buffer.close);self.network=[]
        def deny(*args,**kwargs):self.network.append(True);raise AssertionError('Network forbidden')
        for name in ('socket.socket','socket.create_connection','socket.getaddrinfo'):
            p=patch(name,side_effect=deny);p.start();self.addCleanup(p.stop)
    def tearDown(self):self.assertEqual(self.network,[])
    def frame(self,index=0,**changes):
        return replace(DeviceAudioFrame('a'*32,'synthetic-session',f'frame-{index}','stream-1',index+1,index*1600,1,1,1,b'\0'*PCM_BYTES),**changes)
    def token(self):return Cancellation(time.monotonic()+20,time.monotonic)
    def start(self,frame=None):return self.buffer.start_synthetic(frame or self.frame(),user_confirmed=True)
    def push(self,lease,frame=None,token=None):return self.buffer.push_synthetic(lease,frame or self.frame(),token or self.token())
    def assert_stopped_empty(self,reason):
        status=self.buffer.status();self.assertFalse(status.active);self.assertEqual(status.queued_frames,0)
        self.assertEqual(status.reason,reason);self.assertIsNone(status.next_sample)

    def test_default_inactive_requires_explicit_synthetic_start(self):
        self.assert_stopped_empty('not_started')
        with self.assertRaises(SyntheticAudioDenied):self.buffer.start_synthetic(self.frame())
        with self.assertRaises(SyntheticAudioDenied):self.push(None)
        lease=self.start();self.assertEqual(self.buffer.status().queued_frames,0);self.push(lease)
        self.assertEqual(self.buffer.status().queued_samples,1600)

    def test_foreign_or_copied_lease_does_not_disrupt_current_stream(self):
        lease=self.start();self.push(lease)
        with self.assertRaises(SyntheticAudioDenied):self.push(replace(lease))
        self.assertTrue(self.buffer.status().active);self.assertEqual(self.buffer.status().queued_frames,1)

    def test_fifo_and_empty_pop(self):
        lease=self.start();frames=[self.frame(i) for i in range(3)]
        for frame in frames:self.push(lease,frame)
        self.assertEqual([self.buffer.pop_synthetic(lease,self.token()) for _ in range(3)],frames)
        self.assertIsNone(self.buffer.pop_synthetic(lease,self.token()));self.assertEqual(self.buffer.status().queued_frames,0)

    def test_fifty_frames_are_five_seconds_and_overflow_discards_all(self):
        lease=self.start()
        for i in range(50):self.push(lease,self.frame(i))
        self.assertEqual(self.buffer.status().queued_samples,80000)
        with self.assertRaises(SyntheticAudioDenied):self.push(lease,self.frame(50))
        self.assert_stopped_empty('overflow')
        with self.assertRaises(SyntheticAudioDenied):self.buffer.pop_synthetic(lease,self.token())

    def test_pop_allows_bounded_streaming_without_growing_queue(self):
        lease=self.start()
        for i in range(100):
            frame=self.frame(i);self.push(lease,frame);self.assertEqual(self.buffer.pop_synthetic(lease,self.token()),frame)
        self.assertEqual(self.buffer.status().queued_frames,0);self.assertEqual(self.buffer.status().next_sample,160000)

    def test_same_last_frame_retry_never_requeues_even_after_pop(self):
        lease=self.start();frame=self.frame();receipt=self.push(lease,frame)
        self.assertIs(self.push(lease,replace(frame)),receipt);self.buffer.pop_synthetic(lease,self.token())
        self.assertIs(self.push(lease,frame),receipt);self.assertEqual(self.buffer.status().queued_frames,0)

    def test_changed_pcm_same_position_stops_and_discards(self):
        lease=self.start();self.push(lease)
        with self.assertRaises(SyntheticAudioDenied):self.push(lease,self.frame(pcm16=b'\1'*PCM_BYTES))
        self.assert_stopped_empty('gap_or_replay')

    def test_missing_sample_stops_and_requires_new_stream_id(self):
        lease=self.start();self.push(lease)
        with self.assertRaises(SyntheticAudioDenied):self.push(lease,self.frame(2))
        self.assert_stopped_empty('gap_or_replay')
        with self.assertRaises(SyntheticAudioDenied):self.start()
        fresh=self.frame(stream_id='stream-2');new=self.start(fresh);self.push(new,fresh)
        with self.assertRaises(SyntheticAudioDenied):self.push(lease,self.frame(1))
        self.assertTrue(self.buffer.status().active)

    def test_old_frame_outside_last_receipt_is_denied_and_discards(self):
        lease=self.start();self.push(lease);self.push(lease,self.frame(1))
        with self.assertRaises(SyntheticAudioDenied):self.push(lease)
        self.assert_stopped_empty('gap_or_replay')

    def test_interleaved_control_sequence_gap_is_allowed_when_samples_contiguous(self):
        lease=self.start();self.push(lease);self.push(lease,self.frame(1,sequence=7))
        self.assertEqual(self.buffer.status().queued_frames,2)

    def test_reused_request_id_with_new_sample_is_replay(self):
        lease=self.start();self.push(lease)
        with self.assertRaises(SyntheticAudioDenied):self.push(lease,self.frame(1,request_id='frame-0'))
        self.assert_stopped_empty('gap_or_replay')

    def test_reversed_sequence_with_contiguous_samples_is_denied(self):
        lease=self.start();self.push(lease,self.frame(sequence=3))
        with self.assertRaises(SyntheticAudioDenied):self.push(lease,self.frame(1,sequence=2))
        self.assert_stopped_empty('gap_or_replay')

    def test_binding_change_discards_pending_frames(self):
        for change in ({'connection_id':'b'*32},{'session_id':'other-session'},{'stream_id':'other-stream'},
                       {'config_revision':2},{'context_revision':2},{'epoch':2}):
            buffer=SyntheticAudioBuffer('synthetic-session');self.addCleanup(buffer.close)
            lease=buffer.start_synthetic(self.frame(),user_confirmed=True);buffer.push_synthetic(lease,self.frame(),self.token())
            with self.assertRaises(SyntheticAudioDenied):buffer.push_synthetic(lease,self.frame(1,**change),self.token())
            self.assertEqual(buffer.status().queued_frames,0);self.assertFalse(buffer.status().active)

    def test_cancelled_push_discards_previously_queued_pcm(self):
        lease=self.start();self.push(lease);token=self.token();token.cancel()
        with self.assertRaises(SyntheticAudioDenied):self.push(lease,self.frame(1),token)
        self.assert_stopped_empty('cancelled')

    def test_cancelled_pop_discards_instead_of_delivering_pcm(self):
        lease=self.start();self.push(lease);token=self.token();token.cancel()
        with self.assertRaises(SyntheticAudioDenied):self.buffer.pop_synthetic(lease,token)
        self.assert_stopped_empty('cancelled')

    def test_expired_or_broken_cancellation_clock_fails_closed(self):
        for clock in (lambda:2,lambda:(_ for _ in ()).throw(OSError('private detail'))):
            buffer=SyntheticAudioBuffer('synthetic-session');self.addCleanup(buffer.close)
            lease=buffer.start_synthetic(self.frame(),user_confirmed=True)
            with self.assertRaises(SyntheticAudioDenied):buffer.push_synthetic(lease,self.frame(),Cancellation(1,clock))
            self.assertEqual(buffer.status().reason,'cancelled');self.assertEqual(buffer.status().queued_frames,0)

    def test_stop_discards_and_old_lease_stays_invalid_after_restart(self):
        lease=self.start();self.push(lease);self.buffer.stop_synthetic(lease);self.assert_stopped_empty('stopped')
        fresh=self.frame(stream_id='stream-2');new=self.start(fresh)
        with self.assertRaises(SyntheticAudioDenied):self.buffer.stop_synthetic(lease)
        self.push(new,fresh);self.assertEqual(self.buffer.status().queued_frames,1)

    def test_close_is_terminal_and_discards(self):
        lease=self.start();self.push(lease);self.buffer.close();self.buffer.close();self.assert_stopped_empty('closed')
        with self.assertRaises(SyntheticAudioDenied):self.start(self.frame(stream_id='new-stream'))

    def test_active_restart_does_not_silently_replace_stream(self):
        lease=self.start();self.push(lease)
        with self.assertRaises(SyntheticAudioDenied):self.start(self.frame(stream_id='new-stream'))
        self.assertEqual(self.buffer.status().queued_frames,1)

    def test_stream_start_and_frame_history_limits_are_bounded(self):
        self.buffer.MAX_STREAM_STARTS=2;self.buffer.MAX_STREAM_FRAMES=2
        lease=self.start()
        for i in range(2):self.push(lease,self.frame(i));self.buffer.pop_synthetic(lease,self.token())
        with self.assertRaises(SyntheticAudioDenied):self.push(lease,self.frame(2))
        self.assert_stopped_empty('stream_limit')
        new=self.start(self.frame(stream_id='new-stream'));self.buffer.stop_synthetic(new)
        with self.assertRaises(SyntheticAudioDenied):self.start(self.frame(stream_id='third-stream'))

    def test_parallel_identical_frame_retry_has_one_queued_copy(self):
        lease=self.start();frame=self.frame()
        with ThreadPoolExecutor(max_workers=8) as executor:results=list(executor.map(lambda _:self.push(lease,frame),range(8)))
        self.assertTrue(all(result is results[0] for result in results));self.assertEqual(self.buffer.status().queued_frames,1)

    def test_invalid_owned_frame_discards_without_copying_payload_in_error(self):
        lease=self.start();self.push(lease)
        with self.assertRaises(SyntheticAudioDenied) as caught:self.buffer.push_synthetic(lease,{'pcm16':'private'},self.token())
        self.assert_stopped_empty('invalid_frame');self.assertNotIn('private',str(caught.exception))
        self.assertNotIn('synthetic',repr(self.buffer.status()));self.assertNotIn('stream-1',repr(lease))

    def test_foreign_session_cannot_start_buffer(self):
        with self.assertRaises(SyntheticAudioDenied):self.start(self.frame(session_id='other-session'))
        self.assert_stopped_empty('not_started')


if __name__=='__main__':unittest.main()
