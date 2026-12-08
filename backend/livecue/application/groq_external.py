"""Lazy, PC-owned external transport; policy admission precedes construction."""
from threading import RLock
from ..providers.groq_http import GroqHTTP

class AppGroqTransport:
    def __init__(self,owner,*,factory=GroqHTTP,timeout=2.):
        self.timeout=timeout
        self.owner=owner;self.factory=factory;self._client=None;self._lock=RLock();self._inflight=0
    def __repr__(self):return 'AppGroqTransport(<redacted>)'
    def _get(self):
        self.owner.require_external_running()
        with self._lock:
            if self._client is None:self._client=self.factory(external=True,credential=self.owner.external_credential,timeout=self.timeout)
            return self._client
    @property
    def active(self):
        with self._lock:return self._inflight>0
    def _call(self,method,*args,**kwargs):
        client=self._get()
        with self._lock:self._inflight+=1
        try:return getattr(client,method)(*args,**kwargs)
        finally:
            with self._lock:self._inflight-=1
    def post(self,*args):return self._call('post',*args)
    def post_file(self,*args,**kwargs):return self._call('post_file',*args,**kwargs)
    def close(self):
        with self._lock:client=self._client;self._client=None
        if client is not None:client.close()
