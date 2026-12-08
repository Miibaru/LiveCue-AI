"""Synthetic PCM and clock only; no VAD inference or devices."""
from dataclasses import replace
import time,unittest
from backend.livecue.application.groq_audio import GroqAudioBatch,GroqAudioQueue
from backend.livecue.application.groq_usage import AudioLimits,GroqUsage,UsageLimitReached
from backend.livecue.providers.contracts import AudioSegment,Cancellation,Identity
from backend.livecue.providers.groq_stt import GROQ_STT

IDENTITY=Identity('synthetic-groq',1,1,1,'request-1')
def segment(name,start=0,seconds=1):return AudioSegment(name,start,b'\x00\x01'*round(seconds*16000))


class GroqAudioTests(unittest.TestCase):
    def setUp(self):
        self.now=[0.];self.queue=GroqAudioQueue(clock=lambda:self.now[0]);self.queue.start(IDENTITY)

    def test_149_waits_but_150_is_ready(self):
        self.queue.put(segment('a',seconds=1.49),IDENTITY);self.assertIsNone(self.queue.take_ready())
        self.queue.start(IDENTITY);self.queue.put(segment('b',seconds=1.5),IDENTITY)
        self.assertEqual(self.queue.take_ready()[0].segment_id,'b')

    def test_wait_limit_exactly_two_seconds(self):
        self.queue.put(segment('a'),IDENTITY);self.now[0]=1.999;self.assertIsNone(self.queue.take_ready())
        self.now[0]=2.;self.assertEqual(self.queue.take_ready()[0].segment_id,'a')

    def test_merge_keeps_source_ids_and_pcm_with_silence_gap(self):
        a=segment('a',seconds=.8);b=segment('b',start=16000,seconds=.8)
        self.queue.put(a,IDENTITY);self.queue.put(b,IDENTITY);batch,_=self.queue.take_ready()
        self.assertEqual(batch.segments,(a,b));self.assertEqual(batch.pcm16,a.pcm16+bytes(6400)+b.pcm16)
        self.assertNotEqual(batch.segment_id,a.segment_id)
        self.assertEqual(batch.segment_id,GroqAudioBatch((a,b)).segment_id)
        self.assertEqual((batch.start_sample,batch.end_sample),(0,28800))
        self.assertNotIn(repr(a.pcm16),repr(batch))

    def test_question_silence_boundary(self):
        for silence,ready in ((.699,False),(.7,True)):
            self.queue.start(IDENTITY);self.queue.put(segment('a'),IDENTITY,trailing_silence_seconds=silence)
            self.assertEqual(self.queue.take_ready() is not None,ready)

    def test_thirty_second_batch_limit_preserves_twelve_second_port(self):
        a=segment('a');b=segment('b',start=18*16000,seconds=12)
        self.queue.put(a,IDENTITY);self.queue.put(b,IDENTITY);batch,_=self.queue.take_ready()
        self.assertEqual(len(batch.pcm16),30*32000)
        with self.assertRaises(ValueError):AudioSegment('old-port',0,b'\0'*(30*32000))
        self.queue.start(IDENTITY);self.queue.put(a,IDENTITY);self.queue.put(segment('c',start=18*16000+1,seconds=12),IDENTITY)
        self.assertEqual(self.queue.take_ready()[0].segments,(a,));self.assertEqual(self.queue.pending,1)

    def test_queue_discards_oldest_on_overflow(self):
        for i in range(9):self.queue.put(segment('s'+str(i),start=i*32000,seconds=2),IDENTITY)
        self.assertEqual((self.queue.pending,self.queue.dropped),(8,1));self.assertEqual(self.queue.take_ready()[0].segment_id,'s1')

    def test_pause_stop_and_session_changes_discard_pending(self):
        for action in (self.queue.pause,self.queue.stop,lambda:self.queue.start(replace(IDENTITY,epoch=2))):
            self.queue.start(IDENTITY);self.queue.put(segment('a'),IDENTITY);action()
            self.assertEqual(self.queue.pending,0);self.assertFalse(self.queue.put(segment('late'),IDENTITY))

    def test_context_revision_fence_and_bad_identity(self):
        self.assertFalse(self.queue.put(segment('late'),replace(IDENTITY,context_revision=2)))
        with self.assertRaises(ValueError):self.queue.start(replace(IDENTITY,epoch=True))

    def test_overlap_is_rejected_and_batch_is_bounded(self):
        self.queue.put(segment('a'),IDENTITY)
        with self.assertRaises(ValueError):self.queue.put(segment('b'),IDENTITY)
        for rows in ((),tuple(segment('s'+str(i),i*16000) for i in range(9))):
            with self.assertRaises(ValueError):GroqAudioBatch(rows)

    def test_limit_discards_all_pending_and_rejects_new_audio(self):
        class Provider:
            usage=GroqUsage({GROQ_STT.model:AudioLimits(rpd=1)})
            def transcribe(self,*args):self.usage.reserve(GROQ_STT.model,2);return 'synthetic-reply'
        for i in range(3):self.queue.put(segment('s'+str(i),i*32000,2),IDENTITY)
        reply=self.queue.process_next(Provider(),GROQ_STT,Cancellation(time.monotonic()+2,time.monotonic))
        self.assertEqual(reply,'synthetic-reply');self.assertEqual(self.queue.pending,0)
        self.assertIn('오늘 무료 한도 소진',self.queue.limit_notice)
        self.assertFalse(self.queue.put(segment('late'),IDENTITY))

    def test_stop_during_call_cancels_original_token_and_drops_late_reply(self):
        queue=self.queue
        class Provider:
            usage=GroqUsage()
            def transcribe(self,settings,identity,batch,token):queue.stop();return 'late'
        self.queue.put(segment('a',seconds=2),IDENTITY);token=Cancellation(time.monotonic()+2,time.monotonic)
        with self.assertRaises(ValueError):self.queue.process_next(Provider(),GROQ_STT,token)
        self.assertTrue(token.cancelled);self.assertEqual(self.queue.pending,0)

    def test_old_session_limit_error_cannot_clear_new_session_audio(self):
        queue=self.queue;new=replace(IDENTITY,epoch=2)
        class Provider:
            usage=GroqUsage()
            def transcribe(self,*args):
                queue.start(new);queue.put(segment('new',seconds=2),new)
                raise UsageLimitReached('rpd',time.time()+60)
        self.queue.put(segment('old',seconds=2),IDENTITY)
        with self.assertRaises(UsageLimitReached):
            queue.process_next(Provider(),GROQ_STT,Cancellation(time.monotonic()+2,time.monotonic))
        self.assertEqual(queue.pending,1);self.assertIsNone(queue.limit_notice)
        self.assertEqual(queue.take_ready()[0].segment_id,'new')


if __name__=='__main__':unittest.main()
