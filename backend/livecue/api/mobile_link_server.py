"""A-3a loopback-only TCP pump for existing TLSControlTransport + control_app.

No new TLS/authentication implementation. No sockets until explicit start().
Only the synthetic probe pipeline is supported in this authorized slice.
"""
import asyncio,math,ssl,time
from collections import deque
from pathlib import Path
from .tls_control_transport import TLSControlTransport,TLSControlDenied,load_server_identity
from .control_app import create_control_app
from ..application.mobile_probe_pipeline import MobileProbePipeline
from ..application.remote_control import OfflineControlDispatcher
from ..security.pairing import PairingRegistry

ROOT=Path(__file__).resolve().parents[3]

def decode_certificate(path):
    """Isolate CPython's optional decoder; unavailable/unreadable means denial."""
    try:
        info=ssl._ssl._test_decode_cert(str(path))
        if not isinstance(info,dict):raise TypeError('certificate_metadata_required')
        return info
    except Exception as error:
        raise ValueError('loopback_certificate_unreadable') from error

decode_loopback_certificate=decode_certificate  # A-3a compatibility; one private-API call site.

class MobileLinkServer:
    def __init__(self,registry,pipeline,*,certificate,private_key,host='127.0.0.1',
                 lifetime=1800,enabled=False,user_confirmed=False):
        from ..application.mobile_local_pipeline import MobileLocalPipeline
        if (enabled is not True or user_confirmed is not True or host!='127.0.0.1'
                or type(lifetime) not in (int,float) or not math.isfinite(lifetime) or not 0<lifetime<=1800
                or type(registry) is not PairingRegistry or type(pipeline) not in (MobileProbePipeline,MobileLocalPipeline)):
            raise ValueError('loopback_explicit_scope_required')
        intended=ROOT.resolve()/'.work/mobile-link';directory=intended.resolve()
        if directory!=intended or intended.is_symlink():raise ValueError('local_certificate_path_required')
        paths=tuple(Path(p) for p in (certificate,private_key))
        if any(p.is_symlink() or not p.resolve().is_relative_to(directory) for p in paths):raise ValueError('local_certificate_path_required')
        self.registry=registry;self.pipeline=pipeline;self.certificate,self.private_key=paths
        self.lifetime=lifetime;self.host=host;self.port=None;self._server=None;self._active=None;self._writer=None
        self._timer=None;self._closed=False;self._tasks=set();self.accepted=0;self.rejected=0;self.max_active=0;self.cleanup_confirmed=True
        self._preauth=set();self._pairing_active=None;self._identity=None;self._bind_port=0;self._pairing_inbox=None;self.closed=asyncio.Event();self.on_session_closed=None
        self._connections={};self.close_results=deque(maxlen=16);self._shutdown_code=None
        # QM-02: writers are tracked from accept so a task cancelled before its first
        # step still releases the transport. QM-04: one close owns the reason and the
        # cleanup; later callers wait for it and report the same outcome.
        self._writers=[];self.error=None;self._close_lock=asyncio.Lock()
        self._close_done=False;self._close_error=None

    async def start(self):
        if self._server is not None or self._closed:raise ValueError('listener_already_used')
        await self._check_start()
        self._validate_certificate()
        self._identity=load_server_identity(self.certificate,self.private_key,**self._identity_options())
        self.registry.bind_server_identity(self._identity.fingerprint)
        self._deadline=asyncio.get_running_loop().time()+self.lifetime
        # Port 0 is mandatory. No caller-selectable port or wildcard/DNS bind.
        self._server=await asyncio.start_server(self._connected,host=self.host,port=self._bind_port,
            family=__import__('socket').AF_INET,backlog=1,limit=131072)
        sockets=self._server.sockets
        if len(sockets)!=1 or sockets[0].getsockname()[0]!=self.host or self._bind_port and sockets[0].getsockname()[1]!=self._bind_port:
            await self.close();raise RuntimeError('loopback_bind_unconfirmed')
        self.port=sockets[0].getsockname()[1]
        self._timer=asyncio.create_task(self._expire())
        return self

    def _identity_options(self):return {}

    async def _check_start(self):
        if self.host!='127.0.0.1' or self._bind_port!=0 or type(self.lifetime) not in (int,float) or not math.isfinite(self.lifetime) or not 0<self.lifetime<=1800:
            raise ValueError('loopback_explicit_scope_required')

    def _validate_certificate(self):
        # Provisioning validation only. Native TLS verification/authentication
        # remains entirely in the existing TLSControlTransport/client.
        intended=ROOT.resolve()/'.work/mobile-link'
        for path in (self.certificate,self.private_key):
            if path.is_symlink() or not path.resolve().is_relative_to(intended) or not path.is_file() or path.stat().st_size>65536:
                raise ValueError('local_certificate_path_required')
        raw=self.certificate.read_bytes()
        if raw.count(b'-----BEGIN CERTIFICATE-----')!=1:raise ValueError('single_loopback_certificate_required')
        info=decode_loopback_certificate(self.certificate)
        if info.get('subjectAltName')!=(('IP Address',self.host),):raise ValueError('loopback_certificate_san_required')
        start,end=map(ssl.cert_time_to_seconds,(info['notBefore'],info['notAfter']))
        if not start<=time.time()<end or end-start>30*86400:raise ValueError('loopback_certificate_validity_required')

    def _connected(self,reader,writer):
        if self._closed or (len(self._preauth)>=2 if self._pairing_inbox is not None else self._active is not None):
            self.rejected+=1;writer.close();return
        self.accepted+=1;self.max_active=1
        task=asyncio.create_task(self._serve(reader,writer))
        self._writers.append(writer)
        if self._pairing_inbox is None:self._active=task;self._writer=writer
        else:self._preauth.add(task)
        self._tasks.add(task);task.add_done_callback(self._tasks.discard);task.add_done_callback(self._preauth.discard)

    async def _expire(self):
        await asyncio.sleep(max(0,self._deadline-asyncio.get_running_loop().time()))
        try:
            await self.close(code=1008)
        except Exception:
            # QM-01: closed is already set by close(); surface the value-free reason so
            # MobileMode does not stay 'enabled'. Nothing is re-raised into this task.
            self.error='mobile_cleanup_unconfirmed'

    async def _serve(self,reader,writer):
        endpoint=None;binding=None;app_task=None;input_task=None;created_task=None;heartbeat_task=None;access_task=None;owns_input=False
        unsubscribe=None;owner_task=asyncio.current_task()
        changed=asyncio.Event();app_created=asyncio.Event()
        try:
            endpoint=TLSControlTransport(self.registry,OfflineControlDispatcher(self.pipeline.session,self.registry),
                certificate=self.certificate,private_key=self.private_key,hostname=self.host,port=self.port,
                enabled=True,user_confirmed=True,mobile_pipeline=self.pipeline,pairing_inbox=self._pairing_inbox,server_identity=self._identity)
            send_lock=asyncio.Lock()
            async def drain_unlocked():
                while data:=endpoint.drain_ciphertext():writer.write(data)
                await asyncio.wait_for(writer.drain(),1)
            async def flush():
                async with send_lock:
                    await drain_unlocked()
            async def receive():
                while True:
                    changed.clear();event=endpoint.pop_asgi(binding)
                    if event is not None:return event
                    await changed.wait()
            async def send(message):
                denied=False
                async with send_lock:
                    # Check AFTER waiting for an earlier drain. No private frame
                    # may be encoded while it waits behind another TCP write.
                    if message['type']=='websocket.send' and not binding.worker.access_current():denied=True
                    else:
                        # LAN shutdown invalidates permission before cleanup. Its
                        # chosen reason also owns an ASGI close racing with that
                        # invalidation, not just the direct _flush_close path.
                        if message['type']=='websocket.close' and self._shutdown_code is not None:
                            message={**message,'code':self._shutdown_code}
                        endpoint.send_asgi(binding,message);await drain_unlocked()
                if denied:await terminate(4401);raise TLSControlDenied()
            async def terminate(code):
                await self._flush_close(owner_task,code)
                writer.close()
            self._connections[owner_task]=(endpoint,flush,writer)
            access_changed=asyncio.Event();loop=asyncio.get_running_loop()
            def access_changed_callback():
                # Registry callbacks hold its lock: never take a worker lock here.
                try:
                    if not loop.is_closed():loop.call_soon_threadsafe(access_changed.set)
                except RuntimeError:
                    if not self._closed:self.cleanup_confirmed=False
            unsubscribe=self.registry.subscribe_access_changes(access_changed_callback)
            async def watch_access():
                while True:
                    await access_changed.wait();access_changed.clear()
                    if binding is not None and not binding.worker.access_current():
                        await terminate(4401);return
            async def application():
                app=create_control_app(binding.worker,enabled=True,user_confirmed=True)
                async with app.router.lifespan_context(app):
                    await app(endpoint.asgi_scope(binding),receive,send)
            async def pump():
                nonlocal binding,app_task,heartbeat_task,owns_input
                while True:
                    timeout=self._read_timeout(endpoint,binding)
                    data=await asyncio.wait_for(reader.read(65536),timeout)
                    if not data:return
                    endpoint.feed_ciphertext(data);endpoint.step();await flush();changed.set()
                    if endpoint.state=='closing' and binding is None:return
                    if endpoint.state=='ready' and binding is None:
                        if self._pairing_inbox is not None:
                            await self._promote_control(owner_task,writer)
                        owns_input=True
                        heartbeat_task=asyncio.create_task(heartbeat())
                        binding=endpoint.take_binding();app_task=asyncio.create_task(application())
                        app_created.set();changed.set()
                    elif endpoint.state=='pairing' and app_task is None:
                        app_task=asyncio.create_task(endpoint.finish_pairing(flush));app_created.set()
                    if endpoint.state=='pairing' and endpoint._pairing_exchange.seen:
                        if self._pairing_active not in (None,owner_task):raise TLSControlDenied()
                        self._pairing_active=owner_task;self._preauth.discard(owner_task)
                    if app_task is not None and app_task.done():return
            async def heartbeat():
                while True:
                    await asyncio.sleep(1)
                    if binding is not None and not binding.worker.access_current():
                        await terminate(4401);return
                    try:endpoint.heartbeat();await flush()
                    except Exception:await terminate(1008);return
            access_task=asyncio.create_task(watch_access())
            input_task=asyncio.create_task(pump())
            # Application completion (STOP/revocation) must close TCP even while
            # the client sends nothing. Keep at most one reader and one ASGI task.
            created_task=asyncio.create_task(app_created.wait())
            await asyncio.wait((input_task,created_task),return_when=asyncio.FIRST_COMPLETED)
            if not input_task.done() and app_task is not None:
                await asyncio.wait(tuple(t for t in (input_task,app_task,access_task,heartbeat_task) if t is not None),return_when=asyncio.FIRST_COMPLETED)
            for task in (input_task,app_task):
                if task is not None and task.done():task.result()
        except (Exception,asyncio.CancelledError):
            self.rejected+=1
        finally:
            try:
                if unsubscribe is not None:unsubscribe()
                for task in (input_task,app_task,created_task,heartbeat_task,access_task):
                    if task is not None and not task.done():task.cancel()
                await asyncio.gather(*(t for t in (input_task,app_task,created_task,heartbeat_task,access_task) if t is not None),return_exceptions=True)
                await self._flush_close(owner_task,4401 if binding is not None and binding.worker.metadata()['permission_lost'] else 1008)
                try:
                    if endpoint is not None:endpoint.close()
                except Exception:self.cleanup_confirmed=False
                try:
                    if binding is not None:
                        stopped=await asyncio.to_thread(binding.worker.wait_stopped,3)
                        self.cleanup_confirmed&=stopped and binding.worker.metadata()['cleanup_confirmed'] is True
                except Exception:self.cleanup_confirmed=False
                try:
                    if owns_input and self._active is owner_task:
                        if hasattr(self.pipeline,'disconnected'):self.pipeline.disconnected()
                        else:self.pipeline.link.source.stop()
                except Exception:self.cleanup_confirmed=False
            except asyncio.CancelledError:
                self.cleanup_confirmed=False;raise
            finally:
                self._connections.pop(owner_task,None)
                self._preauth.discard(owner_task)
                self._writers=[item for item in self._writers if item is not writer]
                if self._pairing_active is owner_task:self._pairing_active=None
                if self._active is owner_task:self._active=None;self._writer=None
                writer.close()
                try:await asyncio.wait_for(writer.wait_closed(),1)
                except Exception:pass
            if self.pipeline.session.snapshot().closed and self.on_session_closed is not None:self.on_session_closed()

    async def _flush_close(self,owner,code):
        connection=self._connections.get(owner)
        if connection is None:return False
        if self._shutdown_code is not None:code=self._shutdown_code
        endpoint,flush,writer=connection
        # One attempt per connection, bounded metadata only; no payloads or logs.
        if getattr(endpoint,'_server_close_attempted',False):return False
        endpoint._server_close_attempted=True
        prepared=False;flushed=False
        try:
            prepared=endpoint.prepare_close(code)
            await asyncio.wait_for(flush(),1)
            flushed=prepared
        except Exception:pass
        # QM-03: report the code that is on the wire separately from the request. The app
        # may have already sent its own close (for example 1000 on a normal STOP).
        sent=self._sent_close_code(endpoint)
        if sent is None and prepared:sent=code
        self.close_results.append(dict(requested=code,sent=sent,prepared=prepared,flushed=flushed))
        return flushed

    @staticmethod
    def _sent_close_code(endpoint):
        # Read-only view of the existing transport state; no transport change is needed.
        protocol=getattr(endpoint,'_protocol',None)
        sent=getattr(protocol,'close_sent',None)
        code=getattr(sent,'code',None)
        return code if type(code) is int else None

    def _read_timeout(self,endpoint,binding):
        return 120 if endpoint.state=='pairing' else 3 if binding is None else min(self.lifetime,60)

    async def _promote_control(self,owner,writer):
        # Only called after transport's authenticated same-device lease swap.
        if self._active is not None:
            previous=self._active;previous_writer=self._writer
            # Transfer ownership BEFORE awaiting the old connection's cleanup.
            self._active=owner;self._writer=writer
            await self._flush_close(previous,4401)
            if previous_writer is not None:previous_writer.close()
            previous.cancel()
            # The old worker's finalizer can also stop its audio source. Do not
            # start the replacement app until that owned cleanup has finished.
            try:await asyncio.wait_for(asyncio.gather(previous,return_exceptions=True),4)
            except BaseException:
                self.cleanup_confirmed=False;raise
            if not self.cleanup_confirmed:raise RuntimeError('worker_cleanup_unconfirmed')
            if hasattr(self.pipeline,'disconnected'):self.pipeline.disconnected()
        self._preauth.discard(owner);self._active=owner;self._writer=writer

    def _resolve_close_code(self,code):
        if self._shutdown_code is None:
            self._shutdown_code=code if code is not None else 1008 if self.registry.lan_permission else 4401
        return self._shutdown_code

    async def close(self,*,code=None):
        # QM-04: the first call decides the reason; later calls wait for it here.
        async with self._close_lock:
            self._resolve_close_code(code)
            await self._close_locked()

    async def _close_locked(self):
        if self._close_done:
            if self._close_error is not None:raise RuntimeError(self._close_error)
            return
        try:
            self._closed=True
            if self._server is not None:self._server.close()
            for owner in tuple(self._connections):
                await self._flush_close(owner,self._shutdown_code)
            tasks=list(self._tasks)
            for task in tasks:task.cancel()
            if tasks:await asyncio.gather(*tasks,return_exceptions=True)
            # QM-02: a task cancelled before its first step never runs its own finally.
            for writer in tuple(self._writers):
                try:
                    writer.close()
                    await asyncio.wait_for(writer.wait_closed(),1)
                except Exception:pass
            if self._timer is not None and self._timer is not asyncio.current_task():
                self._timer.cancel();await asyncio.gather(self._timer,return_exceptions=True)
            if self._server is not None:
                try:await asyncio.wait_for(self._server.wait_closed(),2)
                except asyncio.TimeoutError:self.cleanup_confirmed=False
        finally:
            # QM-01: the closed signal is the contract with MobileMode; it must be set
            # even when cleanup is unconfirmed. The failure is raised afterwards.
            self._writers.clear();self._active=None;self._writer=None
            self._preauth.clear();self._pairing_active=None
            self._close_done=True
            self.closed.set()
        if not self.cleanup_confirmed:
            self._close_error='worker_cleanup_unconfirmed'
            raise RuntimeError('worker_cleanup_unconfirmed')
