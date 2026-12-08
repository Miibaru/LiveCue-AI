"""Real stdlib HTTP to synthetic 127.0.0.1 only; no credentials or audio files."""
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import replace
from email import policy
from email.parser import BytesParser
from http.server import BaseHTTPRequestHandler,ThreadingHTTPServer
import io,json,socket,threading,time,unittest,wave
from unittest.mock import patch

from backend.livecue.application.groq_audio import GroqAudioBatch,GroqAudioQueue
from backend.livecue.application.groq_usage import AudioLimits,GroqUsage,UsageLimitReached
from backend.livecue.domain.engines import EngineSettings,STTEngine
from backend.livecue.providers.contracts import AudioSegment,Cancellation,Identity,STTNoSpeech,valid_stt_reply
from backend.livecue.providers.groq_http import GroqError,GroqHTTP,HTTPReply,MAX_RESPONSE_BYTES
from backend.livecue.providers.groq_stt import GROQ_STT,GroqSTTProvider

IDENTITY=Identity('synthetic-groq',1,1,1,'request-1')
TEXT='합성 문장의 처리 순서를 확인합니다'


def response(text=TEXT,prob=.1,score=-.2):
    return json.dumps(dict(text=text,segments=[dict(text=text,no_speech_prob=prob,avg_logprob=score)]),ensure_ascii=False).encode()


@contextmanager
def fake_server(plans):
    rows=deque(plans);requests=[]
    class Handler(BaseHTTPRequestHandler):
        def log_message(self,*args):pass
        def do_POST(self):
            requests.append((self.path,self.headers['Content-Type'],self.rfile.read(int(self.headers['Content-Length']))))
            status,headers,body,delay=rows.popleft() if rows else (500,{},b'',0)
            delay,drip=delay if type(delay) is tuple else (delay,0)
            if delay:threading.Event().wait(delay)
            try:
                self.send_response(status)
                for key,value in headers.items():self.send_header(key,value)
                self.send_header('Content-Length',str(len(body)));self.end_headers()
                if drip:
                    for byte in body:
                        self.wfile.write(bytes((byte,)));self.wfile.flush();threading.Event().wait(drip)
                else:self.wfile.write(body)
            except (OSError,ConnectionError):pass
    server=ThreadingHTTPServer(('127.0.0.1',0),Handler);server.daemon_threads=False
    thread=threading.Thread(target=lambda:server.serve_forever(poll_interval=.01),name='SyntheticGroqHTTP')
    thread.start()
    try:yield 'http://127.0.0.1:'+str(server.server_port),requests
    finally:server.shutdown();server.server_close();thread.join(2)


class GroqSTTStatusTests(unittest.TestCase):
    def test_memory_status_codes_retry_wait_and_conservative_audio_accounting(self):
        class UnreadableBody:
            def decode(self,*args):raise AssertionError('error body must not be decoded')
        cases=[('200',[HTTPReply(200,{},response())],None,None,1,0,[]),
            ('413',[HTTPReply(413,{},UnreadableBody())],GroqError,'stt_request_too_large',1,0,[])]
        for status in (408,500,502,503,504):
            cases.append((str(status),[HTTPReply(status,{},UnreadableBody())]*2,GroqError,'stt_retry_exhausted',2,1,[.05]))
        for label,headers,count,waits in (('short',{'Retry-After':'.01'},2,[.01]),('long',{'Retry-After':'6'},1,[]),('missing',{},1,[])):
            cases.append(('429_'+label,[HTTPReply(429,headers,UnreadableBody())]*count,UsageLimitReached,'retry_after',count,count-1,waits))
        for status in (400,401):
            cases.append((str(status),[HTTPReply(status,{},UnreadableBody())],GroqError,'stt_http_rejected',1,0,[]))
        cases.append(('timeout',[GroqError('timeout')]*2,GroqError,'timeout',2,1,[0.]))
        for name,plan,error,code,count,retries,expected_waits in cases:
            with self.subTest(case=name),patch('socket.socket',side_effect=AssertionError('memory only')):
                now=[100.];waits=[];calls=[];replies=iter(plan)
                class MemoryHTTP:
                    def post(self,*args):
                        calls.append(args);reply=next(replies)
                        if isinstance(reply,Exception):raise reply
                        return reply
                    def close(self):pass
                def wait(delay,cancellation):waits.append(delay);now[0]+=delay
                usage=GroqUsage(clock=lambda:now[0]);provider=GroqSTTProvider(transport=MemoryHTTP(),usage=usage,wait=wait)
                before=usage.snapshot(GROQ_STT.model)
                try:
                    with ThreadPoolExecutor(1) as pool:
                        result=pool.submit(provider.transcribe,GROQ_STT,IDENTITY,AudioSegment('status',0,b'\x01\0'*16000),
                            Cancellation(time.monotonic()+3,time.monotonic))
                        if error:
                            with self.assertRaises(error) as caught:result.result(4)
                            self.assertEqual(str(caught.exception),code)
                        else:self.assertEqual(result.result(4).events[0].text,TEXT)
                    after=usage.snapshot(GROQ_STT.model)
                    self.assertEqual((provider.calls,len(calls),provider.retries),(count,count,retries))
                    self.assertEqual(waits,expected_waits)
                    self.assertEqual(after['requests_day']-before['requests_day'],count)
                    self.assertEqual(after['audio_seconds_day']-before['audio_seconds_day'],10*count)
                    self.assertEqual(after['audio_seconds_hour']-before['audio_seconds_hour'],10*count)
                    self.assertEqual(provider.settings,GROQ_STT)
                finally:provider.close()


class GroqSTTTests(unittest.TestCase):
    def test_transport_timeout_is_bounded_to_five_seconds(self):
        self.assertEqual(GroqHTTP('http://127.0.0.1:1',timeout=5).timeout,5)
        for value in (0,-1,5.001,60,float('nan'),float('inf'),True,'1'):
            with self.subTest(value=value),self.assertRaisesRegex(GroqError,'invalid_timeout'):
                GroqHTTP('http://127.0.0.1:1',timeout=value)

    def make(self,url,**kwargs):
        provider=GroqSTTProvider(transport=GroqHTTP(url,timeout=kwargs.pop('timeout',.5)),**kwargs)
        self.addCleanup(provider.close);return provider

    def call(self,provider,segment=None,token=None):
        with ThreadPoolExecutor(1) as pool:
            return pool.submit(provider.transcribe,provider.settings,IDENTITY,
                               segment or AudioSegment('a',0,b'\x01\x00'*16000),
                               token or Cancellation(time.monotonic()+3,time.monotonic)).result(4)

    def test_normal_multipart_and_memory_wav_conform_to_port(self):
        with fake_server([(200,{},response(),0)]) as (url,requests):
            provider=self.make(url);provider.term_hint='합성용어';reply=self.call(provider)
            self.assertTrue(valid_stt_reply(reply,GROQ_STT,AudioSegment('a',0,b'\x01\x00'*16000),provider.capabilities))
            self.assertEqual(reply.events[0].text,TEXT);self.assertEqual(provider.calls,1)
            path,content_type,body=requests[0];self.assertEqual(path,'/openai/v1/audio/transcriptions')
            message=BytesParser(policy=policy.default).parsebytes(('Content-Type: '+content_type+'\r\n\r\n').encode()+body)
            fields={part.get_param('name',header='content-disposition'):part.get_payload(decode=True) for part in message.iter_parts()}
            for key,value in (('model',GROQ_STT.model),('language','ko'),('response_format','verbose_json'),('temperature','0'),('prompt','합성용어')):
                self.assertEqual(fields[key].decode(),value)
            with wave.open(io.BytesIO(fields['file']),'rb') as wav:
                self.assertEqual((wav.getframerate(),wav.getnchannels(),wav.getsampwidth(),wav.getnframes()),(16000,1,2,16000))
                self.assertEqual(wav.readframes(16000),b'\x01\x00'*16000)

    def test_hint_is_a_utf8_prefix_with_conservative_token_upper_bound(self):
        from backend.livecue.providers.groq_stt import prompt_prefix
        hint='가나다라마바사 '*100;prefix=prompt_prefix(hint)
        self.assertTrue(hint.startswith(prefix));self.assertLessEqual(len(prefix.encode()),224)
        with self.assertRaises(GroqError):prompt_prefix('\ud800')

    def test_empty_filtered_and_low_confidence_segments_never_use_top_level_text(self):
        for body in (response(''),response(prob=.6),response(score=-1.),
                     b'{"text":"untrusted top-level text","segments":[]}'):
            with self.subTest(body_length=len(body)),fake_server([(200,{},body,0)]) as (url,_):
                self.assertIsInstance(self.call(self.make(url)),STTNoSpeech)

    def test_mixed_segments_return_only_accepted_text(self):
        row=json.loads(response());row['segments'].append(dict(text='합성 잡음',no_speech_prob=.9,avg_logprob=-.1))
        with fake_server([(200,{},json.dumps(row).encode(),0)]) as (url,_):
            self.assertEqual(self.call(self.make(url)).events[0].text,TEXT)

    def test_bad_json_duplicate_fields_nonfinite_and_overlong_text_do_not_retry(self):
        for body in (b'{',b'{"text":"a","text":"b","segments":[]}',
                     b'{"text":"a","segments":[{"text":"a","no_speech_prob":NaN,"avg_logprob":0}]}',
                     response('x'*2001),b'{"text":"x"}'):
            with self.subTest(body_length=len(body)),fake_server([(200,{},body,0)]) as (url,requests):
                with self.assertRaises(GroqError):self.call(self.make(url))
                self.assertEqual(len(requests),1)

    def test_oversized_wire_response_is_rejected_without_retry(self):
        with fake_server([(200,{},b'x'*(MAX_RESPONSE_BYTES+1),0)]) as (url,requests):
            with self.assertRaisesRegex(GroqError,'response_too_large'):self.call(self.make(url))
            self.assertEqual(len(requests),1)

    def test_short_429_retries_once_and_charges_both_attempts(self):
        with fake_server([(429,{'Retry-After':'.02'},b'',0),(200,{},response(),0)]) as (url,requests):
            provider=self.make(url);self.assertEqual(self.call(provider).events[0].text,TEXT)
            self.assertEqual((len(requests),provider.calls,provider.retries),(2,2,1))
            self.assertEqual(provider.usage.snapshot(GROQ_STT.model)['audio_seconds_day'],20)

    def test_long_or_missing_retry_after_and_unauthorized_never_retry(self):
        for status,headers in ((429,{'Retry-After':'6'}),(429,{}),(503,{'Retry-After':'6'}),
                               (401,{}),(302,{'Location':'https://example.invalid'})):
            with self.subTest(status=status),fake_server([(status,headers,b'',0)]) as (url,requests):
                with self.assertRaises(UsageLimitReached if status==429 else GroqError):self.call(self.make(url))
                self.assertEqual(len(requests),1)

    def test_5xx_is_retried_at_most_once(self):
        with fake_server([(503,{},b'',0),(503,{},b'',0)]) as (url,requests):
            provider=self.make(url)
            with self.assertRaises(GroqError):self.call(provider)
            self.assertEqual((len(requests),provider.retries),(2,1))

    def test_timeout_has_one_retry_with_an_absolute_bound(self):
        with fake_server([(200,{},response(),.2),(200,{},response(),.2)]) as (url,requests):
            provider=self.make(url,timeout=.05);started=time.monotonic()
            with self.assertRaises(GroqError):self.call(provider)
            self.assertLess(time.monotonic()-started,1.5);self.assertEqual((len(requests),provider.retries),(2,1))

    def test_cancelled_and_late_responses_are_discarded(self):
        token=Cancellation(time.monotonic()+2,time.monotonic)
        with fake_server([(200,{},response(),.2)]) as (url,_):
            provider=self.make(url);timer=threading.Timer(.05,token.cancel);timer.start()
            try:
                with self.assertRaises(GroqError):self.call(provider,token=token)
            finally:timer.cancel();timer.join()
            self.assertTrue(token.cancelled);self.assertEqual(provider.retries,0)

    def test_external_endpoints_are_blocked_before_dns_or_socket(self):
        for url in ('https://api.groq.com','http://0.0.0.0:1234','http://localhost:1234','https://example.invalid'):
            provider=self.make(url)
            with self.subTest(url=url),patch('socket.getaddrinfo',side_effect=AssertionError('DNS forbidden')):
                with self.assertRaisesRegex(GroqError,'external_transport_disabled'):self.call(provider)

    def test_closed_loopback_port_has_bounded_attempts(self):
        sock=socket.socket();sock.bind(('127.0.0.1',0));port=sock.getsockname()[1];sock.close()
        provider=self.make('http://127.0.0.1:'+str(port),timeout=.05)
        with self.assertRaises(GroqError):self.call(provider)
        self.assertLessEqual(provider.retries,1)

    def test_refused_connection_does_not_retry(self):
        provider=self.make('http://127.0.0.1:1')
        with patch('socket.socket.connect',side_effect=ConnectionRefusedError()):
            with self.assertRaisesRegex(GroqError,'connection_failed'):self.call(provider)
        self.assertEqual(provider.retries,0)

    def test_no_worker_ui_call_no_implicit_network_and_default_unchanged(self):
        provider=GroqSTTProvider()
        with patch('socket.socket',side_effect=AssertionError('socket forbidden')):
            with self.assertRaisesRegex(GroqError,'worker_required'):
                provider.transcribe(GROQ_STT,IDENTITY,AudioSegment('a',0,b'\0\0'),Cancellation(time.monotonic()+2,time.monotonic))
        self.assertEqual(provider.calls,0);self.assertEqual(EngineSettings().stt.provider,STTEngine.OPENVINO_WHISPER)
        self.assertEqual(EngineSettings.from_dict(EngineSettings(stt=GROQ_STT).to_dict()).stt,GROQ_STT)

    def test_30_second_batch_and_limit_pipeline_use_fake_server_only(self):
        with fake_server([(200,{},response(),0)]) as (url,requests):
            provider=self.make(url,usage=GroqUsage({GROQ_STT.model:AudioLimits(rpd=1)}))
            a=AudioSegment('a',0,b'\x01\0'*16000);b=AudioSegment('b',18*16000,b'\x01\0'*(12*16000))
            self.call(provider,GroqAudioBatch((a,b)))
            self.assertEqual(provider.usage.snapshot(GROQ_STT.model)['audio_seconds_day'],30)
            with self.assertRaises(UsageLimitReached):self.call(provider)
            self.assertEqual(len(requests),1)

    def test_private_response_body_never_appears_in_error_or_repr(self):
        marker='SYNTHETIC_PRIVATE_RESPONSE'
        with fake_server([(400,{},marker.encode(),0)]) as (url,_):
            provider=self.make(url)
            with self.assertRaises(GroqError) as error:self.call(provider)
            self.assertNotIn(marker,str(error.exception));self.assertNotIn(marker,repr(provider))
            self.assertNotIn(url,repr(provider.transport))

    def test_long_429_discards_pipeline_audio_immediately(self):
        with fake_server([(429,{'Retry-After':'60'},b'',0)]) as (url,requests):
            provider=self.make(url);queue=GroqAudioQueue();queue.start(IDENTITY)
            for i in range(3):queue.put(AudioSegment('s'+str(i),i*32000,b'\1\0'*32000),IDENTITY)
            token=Cancellation(time.monotonic()+3,time.monotonic)
            with ThreadPoolExecutor(1) as pool:
                with self.assertRaises(UsageLimitReached):pool.submit(queue.process_next,provider,GROQ_STT,token).result(4)
            self.assertEqual((len(requests),queue.pending,provider.retries),(1,0,0))
            self.assertIsNotNone(queue.limit_notice)

    def test_event_loop_thread_cannot_run_synchronous_provider(self):
        import memory_asgi
        provider=GroqSTTProvider()
        async def scenario():
            with self.assertRaisesRegex(GroqError,'worker_required'):
                provider.transcribe(GROQ_STT,IDENTITY,AudioSegment('a',0,b'\0\0'),Cancellation(time.monotonic()+1,time.monotonic))
        with ThreadPoolExecutor(1) as pool:pool.submit(memory_asgi.run,scenario()).result(2)
        self.assertEqual(provider.calls,0)

    def test_retry_cancellation_does_not_send_another_request(self):
        token=Cancellation(time.monotonic()+3,time.monotonic)
        def cancel_wait(delay,cancellation):cancellation.cancel()
        with fake_server([(503,{},b'',0),(200,{},response(),0)]) as (url,requests):
            provider=self.make(url,wait=cancel_wait)
            with self.assertRaisesRegex(GroqError,'cancelled'):self.call(provider,token=token)
            self.assertEqual((len(requests),provider.retries),(1,0))

    def test_https_uses_verified_context_even_for_loopback(self):
        class Channel:
            def settimeout(self,value):pass
            def connect(self,value):pass
            def shutdown(self,value):pass
            def close(self):pass
        class Context:
            def wrap_socket(context,channel,**kwargs):
                self.assertEqual(kwargs,dict(server_hostname='127.0.0.1',do_handshake_on_connect=False))
                raise ConnectionRefusedError()
        provider=self.make('https://127.0.0.1:1')
        with patch('socket.socket',return_value=Channel()),patch('ssl.create_default_context',return_value=Context()) as verified:
            with self.assertRaises(GroqError):self.call(provider)
        verified.assert_called_once_with()

    def test_retry_after_exact_cap_uses_fake_clock_and_one_retry(self):
        now=[86410.];waited=[]
        def advance(delay,token):waited.append(delay);now[0]+=delay
        with fake_server([(429,{'Retry-After':'5'},b'',0),(200,{},response(),0)]) as (url,requests):
            provider=self.make(url,usage=GroqUsage(clock=lambda:now[0]),wait=advance);self.call(provider)
            self.assertEqual((len(requests),provider.retries,waited),(2,1,[5.]))

    def test_drip_body_cannot_extend_absolute_request_deadline(self):
        with fake_server([(200,{},response(),(0,.01)),(200,{},response(),(0,.01))]) as (url,requests):
            provider=self.make(url,timeout=.05);start=time.monotonic()
            with self.assertRaises(GroqError):self.call(provider)
            self.assertLess(time.monotonic()-start,1.5);self.assertEqual((len(requests),provider.retries),(2,1))
        self.assertFalse(any(t.name=='GroqLoopbackDeadline' for t in threading.enumerate()))

    def test_invalid_metadata_is_rejected_before_budget_or_socket(self):
        provider=GroqSTTProvider();audio=AudioSegment('a',0,b'\0\0')
        for settings,identity in (({},IDENTITY),(GROQ_STT,replace(IDENTITY,epoch=True))):
            with self.subTest(identity=identity),patch('socket.socket',side_effect=AssertionError('socket forbidden')):
                with ThreadPoolExecutor(1) as pool:
                    with self.assertRaisesRegex(GroqError,'invalid_stt_call'):
                        pool.submit(provider.transcribe,settings,identity,audio,Cancellation(time.monotonic()+1,time.monotonic)).result(2)
        self.assertEqual(provider.usage.snapshot(GROQ_STT.model)['requests_day'],0)

    def test_exhausted_response_headers_clear_queue_after_last_valid_reply(self):
        headers={'X-RateLimit-Remaining-Requests':'0','X-RateLimit-Reset-Requests':'60s'}
        with fake_server([(200,headers,response(),0)]) as (url,requests):
            provider=self.make(url);queue=GroqAudioQueue();queue.start(IDENTITY)
            for i in range(2):queue.put(AudioSegment('s'+str(i),i*32000,b'\1\0'*32000),IDENTITY)
            token=Cancellation(time.monotonic()+3,time.monotonic)
            with ThreadPoolExecutor(1) as pool:reply=pool.submit(queue.process_next,provider,GROQ_STT,token).result(4)
            self.assertEqual(reply.events[0].text,TEXT);self.assertFalse(token.cancelled)
            self.assertEqual((len(requests),queue.pending),(1,0));self.assertIsNotNone(queue.limit_notice)


if __name__=='__main__':unittest.main()
