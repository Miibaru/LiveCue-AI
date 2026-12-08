"""File-only limits; synthetic replies and fake socket objects only."""
import json,time,unittest
from unittest.mock import patch
from tempfile import TemporaryDirectory
from backend.livecue.providers.groq_http import GroqHTTP,GroqError
from backend.livecue.providers.groq_stt import transcript
from backend.livecue.providers.contracts import Cancellation
import test_audio_file_pc as files

def body(count,text='가'):
    return json.dumps({'text':text,'segments':[{'text':text,'no_speech_prob':0.,'avg_logprob':-.1} for _ in range(count)]},ensure_ascii=False).encode()

class FileResponseTests(unittest.TestCase):
    def wire(self,size,*,file,declared=False):
        seen={};payload=b'x'*size
        class Channel:
            def __init__(self,*args):pass
            def settimeout(self,*args):pass
            def connect(self,*args):pass
            def shutdown(self,*args):pass
            def close(self):seen['closed']=True
        class Response:
            status=200
            def getheader(self,name):return str(size) if declared else None
            def read(self,n):seen['read_limit']=n;return payload[:n]
            def getheaders(self):return []
            def close(self):seen['response_closed']=True
        class Connection:
            def __init__(self,*args,**kwargs):self.sock=None
            def request(self,*args):pass
            def getresponse(self):return Response()
            def close(self):
                if self.sock:self.sock.close()
        limit=1048576 if file else 65536
        client=GroqHTTP('http://127.0.0.1');token=Cancellation(time.monotonic()+5,time.monotonic)
        with patch('socket.socket',Channel),patch('socket.getaddrinfo',side_effect=AssertionError('no DNS')),patch('http.client.HTTPConnection',Connection):
            def call():return client.post_file(b'fake','x',token,seconds=360) if file else client.post('/openai/v1/audio/transcriptions',b'fake','x',token)
            if size>limit:
                with self.assertRaisesRegex(GroqError,'^response_too_large$'):call()
            else:self.assertEqual(len(call().body),size)
        self.assertTrue(seen['closed']);self.assertTrue(seen['response_closed']);self.assertIsNone(client._connection)
        if declared and size>limit:self.assertNotIn('read_limit',seen)
        else:self.assertEqual(seen['read_limit'],limit+1)
    def test_file_wire_boundary_and_oversized_read_closes_connection(self):
        for declared in (False,True):
            for n in (1048575,1048576,1048577):self.wire(n,file=True,declared=declared)
    def test_live_wire_limits_remain_64k(self):
        for declared in (False,True):
            for n in (65535,65536,65537):self.wire(n,file=False,declared=declared)
    def test_file_segment_limit_512_and_live_128(self):
        for n in (511,512):self.assertEqual(len(transcript(body(n),maximum=32000,max_segments=512).split()),n)
        with self.assertRaisesRegex(GroqError,'invalid_stt_response'):transcript(body(513),maximum=32000,max_segments=512)
        self.assertEqual(len(transcript(body(128)).split()),128)
        with self.assertRaisesRegex(GroqError,'invalid_stt_response'):transcript(body(129))
    def test_file_text_json_and_probability_validation_retained(self):
        self.assertEqual(len(transcript(body(1,'가'*32000),maximum=32000,max_segments=512)),32000)
        for raw in (body(1,'가'*32001),body(2,'가'*16000),b'{',b'{"text":"","text":"","segments":[]}',
                    b'{"text":"x","segments":[{"text":"x","no_speech_prob":NaN,"avg_logprob":0}]}',
                    b'{"text":"x","segments":[{"text":"x","no_speech_prob":1.1,"avg_logprob":0}]}'):
            with self.assertRaises(GroqError):transcript(raw,maximum=32000,max_segments=512)
    def test_file_provider_selects_larger_parser_budget(self):
        fixture=files.AudioFileTests();fixture.setUp()
        try:
            with TemporaryDirectory() as folder:
                http=files.MemoryHTTP();http.plans.append(body(512))
                d,access,http=fixture.run_file(folder,http);files.until(lambda:d.read().finished)
                self.assertEqual(len(d.read().rows[0].text.split()),512)
        finally:fixture.doCleanups()
