"""Test-only asyncio scheduler for memory ASGI without native wakeup sockets.

Real asyncio tasks/futures/executor threads run. A threading.Event replaces the
selector self-pipe because tests perform no native fd/transport operations.
This does not verify a production network event loop or TLS.
"""
import asyncio
import selectors
from threading import Event


class MemorySelector(selectors.BaseSelector):
    def __init__(self):self.wakeup=Event();self.closed=False
    def register(self,*args,**kwargs):raise RuntimeError('Native fd IO forbidden in memory ASGI tests')
    def unregister(self,*args,**kwargs):raise RuntimeError('No native fd registered')
    def select(self,timeout=None):
        self.wakeup.wait(timeout);self.wakeup.clear();return []
    def get_map(self):return {} if not self.closed else None
    def close(self):self.closed=True;self.wakeup.set()


class MemoryEventLoop(asyncio.SelectorEventLoop):
    def __init__(self):super().__init__(MemorySelector())
    def _make_self_pipe(self):pass
    def _close_self_pipe(self):pass
    def _write_to_self(self):
        if self._selector is not None:self._selector.wakeup.set()


def run(coroutine):
    with asyncio.Runner(loop_factory=MemoryEventLoop) as runner:return runner.run(coroutine)


class ASGISession:
    def __init__(self,app,scope):
        self.incoming=asyncio.Queue();self.outgoing=asyncio.Queue();self.scope=scope
        self.task=asyncio.create_task(app(scope,self.incoming.get,self.outgoing.put))

    async def put(self,message):await self.incoming.put(message)
    async def get(self,timeout=4):return await asyncio.wait_for(self.outgoing.get(),timeout)
    async def finished(self):return await asyncio.wait_for(self.task,4)


async def startup(app):
    session=ASGISession(app,{'type':'lifespan','asgi':{'version':'3.0'},'state':{}})
    await session.put({'type':'lifespan.startup'})
    assert (await session.get())['type']=='lifespan.startup.complete'
    return session


async def shutdown(session):
    await session.put({'type':'lifespan.shutdown'})
    message=await session.get()
    await session.finished()
    return message


def websocket_scope(capability=None,**changes):
    scope={'type':'websocket','asgi':{'version':'3.0'},'scheme':'wss','path':'/v1/control',
        'raw_path':b'/v1/control','query_string':b'','root_path':'','headers':[],
        'client':None,'server':None,'subprotocols':[],'extensions':{}}
    if capability is not None:scope['extensions']['livecue.control_capability']=capability
    scope.update(changes);return scope
