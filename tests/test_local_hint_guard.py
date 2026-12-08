"""Section 14: a hinted Whisper decode that is too long for its audio is decoded once more without the hint."""
import base64,sys,time,types,unittest
from unittest.mock import patch
from backend.livecue.providers.contracts import AudioSegment,Cancellation,Identity
from backend.livecue.domain.audited_settings import LOCAL_STT
from backend.livecue.providers.audited_transcript import AuditedTranscriptProvider as LocalWhisperProvider
from test_local_whisper import FakeEngine,worker


class _Array:
    """Just enough of numpy for Child.transcribe (the app venv has no numpy)."""
    def __init__(self,data):self.data=data
    def astype(self,_):return self
    def __truediv__(self,_):return self
    def tolist(self):return [0.0]*(len(self.data)//2)


class Result:
    def __init__(self,text):self.texts=[text]


class Pipeline:
    def __init__(self,*outputs):self.outputs=list(outputs);self.calls=[]
    def generate(self,values,**kw):self.calls.append(kw);return Result(self.outputs.pop(0))




class FlagEngine(FakeEngine):
    def __init__(self,flags):super().__init__();self.flags=list(flags)
    def request(self,command,**kw):
        row=super().request(command,**kw)
        if command=='transcribe':
            flag=self.flags.pop(0)
            if flag is not None:row['hint_retry']=flag
        return row


class ProviderCounterTests(unittest.TestCase):
    def test_provider_counts_only_true_retry_flags(self):
        for flags,expected in (([True,False,True],2),([None,False],0)):
            engine=FlagEngine(flags);p=LocalWhisperProvider(lambda:engine);worker(p.prepare);self.addCleanup(p.close)
            for _ in flags:
                worker(lambda:p.transcribe(LOCAL_STT,Identity('s',1,1,1,'r'),AudioSegment('a',0,b'\0\1'*16000),
                    Cancellation(time.monotonic()+5,time.monotonic)))
            self.assertEqual(p.hint_retries,expected)

if __name__=='__main__':
    unittest.main()
