"""No real socket/TLS/DNS: explicit external admission using fake channels."""
import ssl,time,unittest
from unittest.mock import patch
from backend.livecue.providers.groq_http import GroqHTTP,GroqError
from backend.livecue.providers.contracts import Cancellation
from backend.livecue.security.credentials import Secret


class ExternalHTTPTests(unittest.TestCase):
    def token(self):return Cancellation(time.monotonic()+5,time.monotonic)
    def test_default_and_sixteen_other_endpoints_never_reach_dns_or_socket(self):
        urls=('http://api.groq.com','https://API.GROQ.COM','https://api.groq.com:444',
            'https://api.groq.com.evil.invalid','https://api.groq.com.','https://localhost',
            'https://0.0.0.0','https://[::1]','https://2130706433','https://0177.0.0.1',
            'https://127.0.0.1.','https://127.0.0.1.evil.invalid','https://user@api.groq.com',
            'https://api.groq.com/prefix','https://api.groq.com?x=1','https://api.groq.com#x')
        with patch('socket.socket',side_effect=AssertionError('no socket')),patch('socket.getaddrinfo',side_effect=AssertionError('no DNS')):
            with self.assertRaisesRegex(GroqError,'external_transport_disabled'):
                GroqHTTP().post('/openai/v1/chat/completions',b'{}','application/json',self.token())
            for url in urls:
                with self.subTest(url=url),self.assertRaises(GroqError):
                    GroqHTTP(url,external=True).post('/openai/v1/chat/completions',b'{}','application/json',self.token())
            with self.assertRaisesRegex(GroqError,'credential_required'):
                GroqHTTP(external=True).post('/openai/v1/chat/completions',b'{}','application/json',self.token())
    def fake_call(self,status=200,*,base='https://api.groq.com',failure=False,headers=None,body=b'{}',repeat=1):
        seen={'connections':[],'channels':[],'requests':[]};key='synthetic-offline-key-Z9X8';context=ssl.create_default_context()
        headers={'Content-Length':str(len(body))} if headers is None else headers
        header_map={k.lower():v for k,v in headers.items()}
        class Channel:
            def __init__(self,*args):seen['channels'].append(self);self.closed=False
            def settimeout(self,value):seen['timeout']=value
            def connect(self,address):seen['connect']=address
            def do_handshake(self):seen['handshake']=True
            def shutdown(self,*args):pass
            def close(self):seen['closed']=self.closed=True
        class Response:
            def __init__(self):self.status=status
            def getheader(self,key):return header_map.get(key.lower())
            def read(self,limit):seen['read']=True;seen['read_limit']=limit;return body[:limit]
            def getheaders(self):return list(headers.items())
            def close(self):pass
        class Connection:
            def __init__(self,*args,**kwargs):seen['connection']=(args,kwargs);seen['connections'].append(self);self.sock=None
            def request(self,method,path,body,headers):
                seen['headers']=dict(headers);seen['path']=path
                seen['requests'].append(dict(headers))
                if failure:raise OSError(key)
            def getresponse(self):return Response()
            def close(self):
                if self.sock is not None:self.sock.close()
        expected_error=('http_redirect_rejected' if 300<=status<400 else 'connection_failed' if failure else
                        'response_too_large' if len(body)>65536 or int(header_map.get('content-length','0'))>65536 else None)
        with patch('socket.getaddrinfo',side_effect=AssertionError('no real DNS')),patch('socket.socket',side_effect=Channel),\
             patch('http.client.HTTPSConnection',Connection),patch('ssl.create_default_context',return_value=context) as create,\
             patch.object(context,'wrap_socket',side_effect=lambda channel,**kwargs:channel) as wrap,\
             patch.dict('os.environ',{'HTTP_PROXY':'http://synthetic.invalid:99','HTTPS_PROXY':'http://synthetic.invalid:99'}):
            transport=GroqHTTP(base,external=True,credential=lambda:Secret(key))
            for _ in range(repeat):
                if expected_error:
                    with self.assertRaises(GroqError) as error:transport.post('/openai/v1/chat/completions',b'{}','application/json',self.token())
                    self.assertNotIn(key,str(error.exception));self.assertEqual(str(error.exception),expected_error)
                else:self.assertEqual(transport.post('/openai/v1/chat/completions',b'{}','application/json',self.token()).status,200)
                self.assertIsNone(transport._connection)
            self.assertEqual(create.call_count,repeat)
            self.assertEqual(context.verify_mode,ssl.CERT_REQUIRED);self.assertTrue(context.check_hostname)
            self.assertEqual(wrap.call_count,repeat)
            for call,channel in zip(wrap.call_args_list,seen['channels']):
                self.assertEqual(call.args,(channel,));self.assertEqual(call.kwargs,dict(server_hostname='api.groq.com',do_handshake_on_connect=False))
            self.assertIsNone(transport._connection);self.assertNotIn(key,repr(transport))
        self.assertEqual(seen['connect'],('api.groq.com',443))
        self.assertEqual(seen['connection'][0],('api.groq.com',443))
        self.assertEqual(seen['headers']['Authorization'],'Bearer '+key)
        self.assertTrue(seen['handshake']);self.assertTrue(seen['closed'])
        return seen
    def test_response_size_boundaries_declared_and_undeclared(self):
        self.assertNotIn('read',self.fake_call(headers={'Content-Length':'65537'}))
        oversized=self.fake_call(headers={},body=b'x'*65537)
        self.assertEqual(oversized['read_limit'],65537)
        for headers in ({'Content-Length':'65536'},{}):
            with self.subTest(headers=headers):self.assertTrue(self.fake_call(headers=headers,body=b'x'*65536)['read'])
    def test_all_requested_redirect_codes_reject_without_reading(self):
        for status in (301,307,308):
            with self.subTest(status=status):self.assertNotIn('read',self.fake_call(status,headers={'Location':'https://synthetic.invalid'}))
    def test_connection_close_and_second_post_uses_new_channel(self):
        seen=self.fake_call(repeat=2)
        self.assertEqual(len(seen['connections']),2);self.assertIsNot(seen['connections'][0],seen['connections'][1])
        self.assertEqual(len(seen['channels']),2);self.assertIsNot(seen['channels'][0],seen['channels'][1])
        self.assertTrue(all(c.closed for c in seen['channels']))
        self.assertTrue(all(c.auto_open==0 for c in seen['connections']))
        self.assertEqual([h['Connection'] for h in seen['requests']],['close','close'])
    def test_verified_tls_exact_target_sni_authorization_and_explicit_port(self):
        self.fake_call();self.fake_call(base='https://api.groq.com:443')
    def test_redirect_is_not_read_or_followed_and_connection_errors_are_redacted(self):
        self.assertNotIn('read',self.fake_call(302));self.fake_call(failure=True)
    def test_app_composition_keeps_external_transport_disabled(self):
        from apps.windows.livecue_desktop.provider_composition import compose
        from test_groq_session import FakeStore
        with patch('socket.socket',side_effect=AssertionError('no socket')):
            controller,access=compose(store=FakeStore())
            try:
                self.assertFalse(access.stt.transport._external);self.assertFalse(access.llm.transport._external)
                self.assertEqual(access.stt.transport.timeout,2);self.assertEqual(access.llm.transport.timeout,2)
            finally:access.close()
    def test_external_opt_in_rejects_other_hosts_even_with_valid_credentials(self):
        # Supplying a key prevents credential_required from masking an overly
        # broad external=True mutation before it reaches the fake socket.
        secret=Secret('synthetic-offline-key-Z9X8')
        urls=('https://api.groq.com.evil.test','http://api.groq.com','https://api.groq.com:8443',
              'https://user@api.groq.com','https://API.GROQ.COM','https://localhost','https://[::1]',
              'https://0.0.0.0','https://api.groq.com/path','https://api.groq.com?key=x')
        with patch('socket.socket',side_effect=AssertionError('no socket')) as socket,\
             patch('socket.getaddrinfo',side_effect=AssertionError('no DNS')) as dns:
            for url in urls:
                with self.subTest(url=url):
                    with self.assertRaises(GroqError) as error:
                        GroqHTTP(url,external=True,credential=lambda:secret).post('/openai/v1/chat/completions',b'{}','application/json',self.token())
                    self.assertIn(str(error.exception),('invalid_endpoint','external_transport_disabled'))
            socket.assert_not_called();dns.assert_not_called()


if __name__=='__main__':unittest.main()
