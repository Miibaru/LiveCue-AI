import base64,queue,socket,unittest
from unittest.mock import patch
from backend.livecue.application.audio_source import PCMicSource,FakeAudioSource
from backend.livecue.providers.contracts import AudioSegment
class FakeEngine:
    def __init__(self):self.segments=queue.Queue(maxsize=2);self._capture_id='a'*32;self.calls=[];self.dropped_segments=0
    def request(self,command,**data):self.calls.append((command,data));return {'state':'on' if command=='capture_start' else 'off'}
    def clear_segments(self):
        while not self.segments.empty():self.segments.get_nowait()
    def mic_status(self):return {'state':'on','level':.01}
    def abort(self):self.calls.append(('abort',{}))
    def segment(self,request=None,sequence=1):return {'request_id':request or self._capture_id,'sequence':sequence,'start_sample':0,'pcm':base64.b64encode(b'\0\1'*16000).decode()}
class PCAudioSourceTests(unittest.TestCase):
    def test_construction_and_no_confirmation_open_nothing(self):
        e=FakeEngine();s=PCMicSource(lambda:e)
        with self.assertRaises(ValueError):s.start()
        self.assertFalse(e.calls);self.assertEqual(s.status().state,'off')
    def test_only_explicit_start_admits_bounded_pcm(self):
        e=FakeEngine();s=PCMicSource(lambda:e);s.start(user_started=True);e.segments.put(e.segment());audio=s.read(0)
        self.assertIsInstance(audio,AudioSegment);self.assertEqual(len(audio.pcm16),32000);self.assertEqual(s.source_kind,'pc_mic');self.assertEqual(s.status().state,'on')
        s.stop();self.assertEqual(s.status().state,'off');self.assertEqual(e.calls[-1][0],'capture_stop')
    def test_stop_discards_waiting_and_late_segments(self):
        e=FakeEngine();s=PCMicSource(lambda:e);s.start(user_started=True);e.segments.put(e.segment());s.stop();self.assertTrue(e.segments.empty())
        e.segments.put(e.segment());self.assertIsNone(s.read(0))
    def test_wrong_capture_generation_is_discarded(self):
        e=FakeEngine();s=PCMicSource(lambda:e);s.start(user_started=True);e.segments.put(e.segment(request='old'));self.assertIsNone(s.read(0));s.stop()
    def test_invalid_audio_shape_is_rejected(self):
        e=FakeEngine();s=PCMicSource(lambda:e);s.start(user_started=True);row=e.segment();row['pcm']='invalid';e.segments.put(row)
        with self.assertRaises(ValueError):s.read(0)
        s.stop()
    def test_fake_source_is_latest_two_and_stop_clears(self):
        s=FakeAudioSource();s.start(user_started=True)
        for n in range(3):s.feed(AudioSegment('s'+str(n),0,b'\0\1'*100))
        self.assertEqual(s.dropped,1);self.assertEqual(s.read(0).segment_id,'s1');s.stop();self.assertIsNone(s.read(0))
    def test_pc_source_has_no_listener_or_socket(self):
        e=FakeEngine();s=PCMicSource(lambda:e)
        with patch('socket.socket',side_effect=AssertionError('No PC-source socket')):
            s.start(user_started=True);e.segments.put(e.segment());self.assertIsNotNone(s.read(0));s.stop()
