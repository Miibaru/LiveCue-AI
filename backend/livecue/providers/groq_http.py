"""Bounded direct HTTP; external Groq is explicit, verified TLS only."""
from dataclasses import dataclass,field
import http.client,math,socket,ssl,time
from threading import Event,Lock,Thread
from urllib.parse import urlsplit
from ..security.credentials import Secret

MAX_RESPONSE_BYTES=65536
MAX_FILE_RESPONSE_BYTES=1048576


class GroqError(ValueError):
    """Codes only: never attach response bodies, URLs, keys or transcripts."""


@dataclass(frozen=True)
class HTTPReply:
    status:int
    headers:dict=field(repr=False)
    body:bytes=field(repr=False)


class GroqHTTP:
    def __init__(self,base_url='https://api.groq.com',*,timeout=2.,external=False,credential=None):
        if type(base_url) is not str or len(base_url)>512:raise GroqError('invalid_endpoint')
        try:
            url=urlsplit(base_url);port=url.port
            if (url.scheme not in ('https','http') or not url.hostname or url.username is not None
                    or url.password is not None or url.path not in ('','/') or url.query or url.fragment
                    or port is not None and port<1):raise ValueError()
        except ValueError:raise GroqError('invalid_endpoint') from None
        if type(timeout) not in (float,int) or not math.isfinite(timeout) or not 0<timeout<=5:raise GroqError('invalid_timeout')
        if type(external) is not bool:raise GroqError('invalid_external_option')
        self._external=external and base_url in ('https://api.groq.com','https://api.groq.com:443')
        if external and not self._external:raise GroqError('external_transport_disabled')
        if credential is not None and not callable(credential):raise GroqError('invalid_credential_source')
        self._credential=credential
        self._url=url;self.timeout=timeout;self._lock=Lock();self._connection=None;self._channel=None

    def __repr__(self):return f'GroqHTTP(external_disabled={not self._external})'

    def close(self):
        with self._lock:connection=self._connection;channel=self._channel
        if connection is not None:
            try:
                if channel is not None:channel.shutdown(socket.SHUT_RDWR)
            except OSError:pass
            connection.close()

    def post(self,path,body,content_type,cancellation):
        return self._post(path,body,content_type,cancellation,self.timeout,1000000)

    def post_file(self,body,content_type,cancellation,*,seconds):
        if type(seconds) not in (int,float) or not math.isfinite(seconds) or not 0<seconds<=360:raise GroqError('invalid_file_duration')
        return self._post('/openai/v1/audio/transcriptions',body,content_type,cancellation,min(120.,max(15.,seconds/3)),24999999,response_max=MAX_FILE_RESPONSE_BYTES)

    def _post(self,path,body,content_type,cancellation,timeout,maximum,*,response_max=MAX_RESPONSE_BYTES):
        if self._url.hostname!='127.0.0.1' and not self._external:raise GroqError('external_transport_disabled')
        if path not in ('/openai/v1/audio/transcriptions','/openai/v1/chat/completions') or type(body) is not bytes or len(body)>maximum:
            raise GroqError('invalid_http_request')
        if cancellation.cancelled:raise GroqError('cancelled')
        headers={'Content-Type':content_type,'Connection':'close'}
        if self._external:
            try:secret=self._credential() if self._credential is not None else None
            except Exception:raise GroqError('credential_unavailable') from None
            if type(secret) is not Secret:raise GroqError('credential_required')
            headers['Authorization']='Bearer '+secret._value
            del secret
        host='api.groq.com' if self._external else '127.0.0.1'
        cls=http.client.HTTPSConnection if self._url.scheme=='https' else http.client.HTTPConnection
        options={'context':ssl.create_default_context()} if self._url.scheme=='https' else {}
        connection=cls(host,self._url.port or (443 if self._url.scheme=='https' else 80),timeout=timeout,**options)
        connection.auto_open=0  # A deadline close must never cause an implicit reconnect.
        with self._lock:
            if self._connection is not None:raise GroqError('transport_busy')
            self._connection=connection
        done=Event();expired=Event();deadline=time.monotonic()+timeout;response=None
        def watch():
            while not done.wait(.01):
                if cancellation.cancelled or time.monotonic()>=deadline:
                    expired.set();self.close();return
        watcher=Thread(target=watch,name='GroqLoopbackDeadline',daemon=True)
        try:
            watcher.start()
            # Publish the socket BEFORE connect/handshake so cancellation can
            # interrupt those phases too. Numeric IPv4 avoids even DNS lookup.
            channel=socket.socket(socket.AF_INET,socket.SOCK_STREAM)
            channel.settimeout(timeout);connection.sock=channel
            with self._lock:self._channel=channel
            if cancellation.cancelled:raise GroqError('cancelled')
            if expired.is_set():raise GroqError('timeout')
            channel.connect((host,self._url.port or (443 if self._url.scheme=='https' else 80)))
            if self._url.scheme=='https':
                connection.sock=options['context'].wrap_socket(channel,server_hostname=host,do_handshake_on_connect=False)
                with self._lock:self._channel=connection.sock
                if cancellation.cancelled:raise GroqError('cancelled')
                if expired.is_set():raise GroqError('timeout')
                connection.sock.do_handshake()
            if cancellation.cancelled:raise GroqError('cancelled')
            if expired.is_set():raise GroqError('timeout')
            connection.request('POST',path,body,headers)
            headers.clear()
            response=connection.getresponse()
            if 300<=response.status<400:raise GroqError('http_redirect_rejected')
            length=response.getheader('Content-Length')
            if length is not None:
                try:declared=int(length)
                except ValueError:raise GroqError('invalid_content_length') from None
                if not 0<=declared<=response_max:raise GroqError('response_too_large')
            wire=response.read(response_max+1)
            if len(wire)>response_max:raise GroqError('response_too_large')
            if cancellation.cancelled:raise GroqError('cancelled')
            if expired.is_set():raise GroqError('timeout')
            return HTTPReply(response.status,dict(response.getheaders()),wire)
        except TimeoutError:
            raise GroqError('cancelled' if cancellation.cancelled else 'timeout') from None
        except (OSError,http.client.HTTPException):
            raise GroqError('cancelled' if cancellation.cancelled else 'timeout' if expired.is_set()
                            else 'connection_failed') from None
        finally:
            headers.clear()
            done.set();self.close()
            if response is not None:response.close()
            if watcher.ident is not None:watcher.join(.5)
            with self._lock:self._connection=None;self._channel=None
