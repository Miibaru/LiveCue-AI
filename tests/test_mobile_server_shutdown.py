"""48: fake transports, clocks and providers only; no certificate or socket IO."""
import asyncio
from collections import deque
import json
from threading import Event
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock,Mock,patch

from optional_dependency import require_dependencies
require_dependencies('fastapi','websockets')
import memory_asgi as memory
from backend.livecue.api.mobile_link_server import MobileLinkServer,ROOT
from backend.livecue.api.tls_control_transport import TLSControlTransport,TLSControlDenied
from backend.livecue.application.mobile_probe_pipeline import MobileProbePipeline
from backend.livecue.application.api_control_worker import APIControlWorker
from backend.livecue.application.remote_control import OfflineControlDispatcher
from backend.livecue.security.pairing import PairingRegistry,DeviceScope
from backend.livecue.security.device_messages import OfflineMessageGate
from backend.livecue.security.network_pairing import PairingInbox,PairingExchange


class FakeEndpoint:
    def __init__(self,worker):
        self.worker=worker;self.state='http';self.events=deque();self.wire=deque()
        self.sent=[];self.prepared=[];self.close=Mock()
    def feed_ciphertext(self,data):
        if self.state=='http':self.state='ready';self.events.append({'type':'websocket.connect'})
        else:self.events.append({'type':'websocket.receive','bytes':data})
    def step(self):pass
    def take_binding(self):return SimpleNamespace(worker=self.worker)
    def pop_asgi(self,binding):return self.events.popleft() if self.events else None
    def asgi_scope(self,binding):return memory.websocket_scope(self.worker.capability)
    def send_asgi(self,binding,message):
        self.sent.append(message)
        if message['type']=='websocket.accept':self.state='open'
        if message['type']=='websocket.close':self.prepare_close(message['code'])
    def heartbeat(self):pass
    def drain_ciphertext(self):return self.wire.popleft() if self.wire else b''
    def prepare_close(self,code):
        # Mirrors TLSControlTransport.prepare_close: an app close already on the wire is
        # not replaced, so no new frame is prepared.
        if getattr(getattr(self,'_protocol',None),'close_sent',None) is not None:return True
        if not self.prepared:self.prepared.append(code);self.wire.append(b'close:'+str(code).encode())
        return True


class FakeListener:
    """Listener whose wait_closed only ends when the test releases it."""
    def __init__(self,server):
        self.server=server;self.close_called=False;self.wait_started=False
        self.results_at_wait=None;self.release=asyncio.Event()
    def close(self):self.close_called=True
    async def wait_closed(self):
        self.wait_started=True;self.results_at_wait=list(self.server.close_results)
        await self.release.wait()


class ServerShutdownTests(unittest.TestCase):
    def setUp(self):
        for name in ('socket.socket','socket.create_connection','subprocess.Popen','subprocess.run'):
            guard=patch(name,side_effect=AssertionError('native_io_forbidden'));mock=guard.start()
            self.addCleanup(guard.stop);self.addCleanup(mock.assert_not_called)
        self.clock=[100.];self.registry=PairingRegistry(clock=lambda:self.clock[0]);self.addCleanup(self.registry.close)
        self.registry.set_lan_permission(True,user_confirmed=True)
        offer=self.registry.open_window('a'*64,frozenset(DeviceScope),user_confirmed=True)
        pending=self.registry.request_pairing(offer.offer_id,offer.challenge,'synthetic',frozenset(DeviceScope),'a'*64)
        self.credential=self.registry.approve(pending,user_confirmed=True,token_ttl=60)
        self.lease=self.registry.open_connection(self.credential.token_id,self.credential.token,'synthetic','a'*64)
        self.pipeline=MobileProbePipeline(enabled=True,user_confirmed=True);self.addCleanup(self.pipeline.close)
        self.gate=OfflineMessageGate(self.registry,self.lease,self.pipeline.session.snapshot().session_id);self.addCleanup(self.gate.close)
        self.dispatcher=OfflineControlDispatcher(self.pipeline.session,self.registry)
        self.worker=APIControlWorker(self.dispatcher,self.gate);self.addCleanup(self.cleanup)
        self.server=MobileLinkServer(self.registry,self.pipeline,certificate=ROOT/'.work/mobile-link/fake.pem',
            private_key=ROOT/'.work/mobile-link/fake.key',enabled=True,user_confirmed=True)
        self.endpoint=FakeEndpoint(self.worker)

    def cleanup(self):
        self.worker.close();self.assertTrue(self.worker.wait_stopped(3))

    async def until(self,predicate):
        for _ in range(500):
            if predicate():return
            await asyncio.sleep(.002)
        self.fail('fake transport timeout')

    async def connect(self):
        incoming=asyncio.Queue();await incoming.put(b'handshake')
        writer=SimpleNamespace(write=Mock(),drain=AsyncMock(),close=Mock(),wait_closed=AsyncMock())
        async def read(n):return await incoming.get()
        with patch('backend.livecue.api.mobile_link_server.TLSControlTransport',return_value=self.endpoint):
            self.server._connected(SimpleNamespace(read=read),writer)
            await self.until(lambda:self.endpoint.state=='open')
        return incoming,writer,next(iter(self.server._tasks))

    async def shutdown_with_open_connection(self,start):
        _,writer,_=await self.connect()
        listener=FakeListener(self.server);self.server._server=listener
        task=asyncio.create_task(start())
        try:
            await self.until(lambda:listener.wait_started)
            self.assertTrue(listener.close_called)
            self.assertEqual(listener.results_at_wait,[dict(requested=1008,sent=1008,prepared=True,flushed=True)])
            self.assertEqual(self.endpoint.prepared,[1008])
            writer.write.assert_called_with(b'close:1008')
            listener.release.set()
            await asyncio.wait_for(task,1)
            self.assertTrue(self.server.closed.is_set())
        finally:
            listener.release.set()
            if not task.done():task.cancel()
            await asyncio.gather(task,return_exceptions=True)
            pending=list(self.server._tasks)
            for item in pending:item.cancel()
            await asyncio.gather(*pending,return_exceptions=True)
            self.server._active=None;self.server._writer=None

    def test_close_flushes_open_connection_before_listener_wait(self):
        async def scenario():
            await self.shutdown_with_open_connection(lambda:self.server.close(code=1008))
        memory.run(scenario())

    def test_expiry_flushes_open_connection_before_listener_wait(self):
        async def scenario():
            self.server._deadline=asyncio.get_running_loop().time()-1
            await self.shutdown_with_open_connection(self.server._expire)
        memory.run(scenario())

    def test_idle_revoke_closes_4401_without_next_message(self):
        async def scenario():
            incoming,writer,owner=await self.connect()
            self.registry.revoke_device('synthetic',user_confirmed=True)
            await asyncio.wait_for(owner,2)
            self.assertTrue(incoming.empty());self.assertEqual(self.endpoint.prepared,[4401])
            writer.write.assert_called_with(b'close:4401');self.assertTrue(writer.close.called)
            self.assertTrue(self.worker.metadata()['permission_lost']);self.assertFalse(self.registry._access_listeners)
        memory.run(scenario())

    def test_idle_lan_permission_off_closes_4401(self):
        async def scenario():
            _,writer,owner=await self.connect()
            self.registry.set_lan_permission(False,user_confirmed=True)
            await asyncio.wait_for(owner,2)
            self.assertEqual(self.endpoint.prepared,[4401]);self.assertTrue(writer.close.called)
        memory.run(scenario())

    def test_revoke_from_windows_thread_wakes_idle_connection(self):
        async def scenario():
            _,writer,owner=await self.connect()
            await asyncio.to_thread(self.registry.revoke_device,'synthetic',user_confirmed=True)
            await asyncio.wait_for(owner,2)
            self.assertEqual(self.endpoint.prepared,[4401]);self.assertTrue(writer.close.called)
        memory.run(scenario())

    def test_revoke_cancels_inflight_request_and_drops_late_outcome(self):
        entered=Event();release=Event();tokens=[];dispatch=self.dispatcher.dispatch
        def blocked(gate,wire,token):
            tokens.append(token);entered.set()
            if not release.wait(2):raise RuntimeError('fake deadline')
            return dispatch(gate,wire,token)
        async def scenario():
            incoming,writer,owner=await self.connect();s=self.pipeline.session.snapshot()
            wire=json.dumps(dict(protocol_version=1,type='control.command',connection_id=self.lease.connection_id,
                session_id=s.session_id,request_id='resume',sequence=1,payload=dict(action='session.resume',
                expected={k:getattr(s,k) for k in ('config_revision','context_revision','epoch')}))).encode()
            with patch.object(self.dispatcher,'dispatch',side_effect=blocked):
                try:
                    await incoming.put(wire);await self.until(entered.is_set)
                    self.registry.revoke_device('synthetic',user_confirmed=True)
                    await self.until(lambda:tokens[0].cancelled)
                finally:release.set()
                await asyncio.wait_for(owner,2)
            self.assertTrue(self.pipeline.session.snapshot().paused)
            messages=[json.loads(m['text']) for m in self.endpoint.sent if 'text' in m]
            self.assertFalse(any(m['type']=='control.outcome' for m in messages))
            self.assertFalse(any('bytes' in m for m in self.endpoint.sent));self.assertEqual(self.endpoint.prepared,[4401])
        memory.run(scenario())

    def test_outcome_waiting_behind_tcp_drain_is_checked_before_encoding(self):
        async def scenario():
            _,writer,owner=await self.connect();release=asyncio.Event();entered=asyncio.Event()
            async def drain():entered.set();await release.wait()
            writer.drain.side_effect=drain
            flush=asyncio.create_task(self.server._connections[owner][1]())
            await entered.wait();taken=Event();original=self.worker.drain_results
            def outcomes():
                result=original()
                if result:taken.set()
                return result
            with patch.object(self.worker,'drain_results',side_effect=outcomes):
                self.worker.authorize();await self.until(taken.is_set)
                # The outcome is waiting for the physical send lock.
                await asyncio.sleep(.01)
                self.assertFalse(any(m['type']=='websocket.send' for m in self.endpoint.sent))
                self.registry.revoke_device('synthetic',user_confirmed=True);release.set()
                await flush;await asyncio.wait_for(owner,2)
            self.assertFalse(any(m['type']=='websocket.send' for m in self.endpoint.sent))
        memory.run(scenario())

    def test_listener_close_flushes_1008_and_reports_send_failure(self):
        async def scenario():
            _,writer,_=await self.connect();writer.drain.side_effect=OSError('fake write failure')
            await self.server.close()
            self.assertEqual(list(self.server.close_results),[dict(requested=1008,sent=1008,prepared=True,flushed=False)])
            self.assertTrue(writer.close.called);self.assertTrue(self.server.closed.is_set())
        memory.run(scenario())

    def test_expiry_flushes_policy_close(self):
        async def scenario():
            _,writer,_=await self.connect()
            self.server._deadline=asyncio.get_running_loop().time()-1
            await self.server._expire()
            self.assertEqual(self.endpoint.prepared,[1008]);writer.write.assert_called_with(b'close:1008')
        memory.run(scenario())

    def test_heartbeat_failure_flushes_policy_close(self):
        async def scenario():
            _,writer,owner=await self.connect()
            self.endpoint.heartbeat=Mock(side_effect=ValueError('fake heartbeat failure'))
            await asyncio.wait_for(owner,2)
            self.assertEqual(self.endpoint.prepared,[1008]);writer.write.assert_called_with(b'close:1008')
        memory.run(scenario())

    def test_lan_profile_change_and_expiry_keep_policy_code_after_revocation(self):
        from backend.livecue.api.mobile_lan_server import MobileLANServer
        from test_mobile_lan import config,interface
        async def scenario():
            server=MobileLANServer(self.registry,self.pipeline,config=config(),
                certificate=ROOT/'.work/mobile-link/lan-fake/server.pem',
                private_key=ROOT/'.work/mobile-link/lan-fake/server.key',interfaces=lambda:(interface('Public'),))
            owner=object();flush=AsyncMock()
            server._connections[owner]=(self.endpoint,flush,Mock())
            self.assertFalse(await server._recheck_profile())
            self.assertFalse(self.registry.lan_permission);self.assertEqual(self.endpoint.prepared,[1008])
            self.assertTrue(server.close_results[0]['flushed'])
        memory.run(scenario())

    def test_writer_closes_even_if_endpoint_and_disconnected_raise(self):
        async def scenario():
            _,writer,owner=await self.connect()
            self.endpoint.close.side_effect=RuntimeError('endpoint cleanup')
            self.pipeline.disconnected=Mock(side_effect=RuntimeError('pipeline cleanup'))
            owner.cancel();await asyncio.wait_for(owner,2)
            self.assertFalse(self.server.cleanup_confirmed);self.assertTrue(writer.close.called)
            self.pipeline.disconnected.assert_called_once();self.assertFalse(self.server._connections)
        memory.run(scenario())

    def test_q18_close_sets_closed_when_cleanup_unconfirmed(self):
        # QM-01: the closed signal must arrive even when cleanup is unconfirmed.
        async def scenario():
            await self.connect()
            self.endpoint.close.side_effect=RuntimeError('endpoint cleanup')
            with self.assertRaises(RuntimeError) as raised:await self.server.close()
            self.assertEqual(str(raised.exception),'worker_cleanup_unconfirmed')
            self.assertTrue(self.server.closed.is_set())
            rows=list(self.server.close_results)
            self.assertEqual([row['requested'] for row in rows],[1008])
            # A second call does not repeat cleanup or append another row.
            with self.assertRaises(RuntimeError):await self.server.close(code=4401)
            self.assertEqual(list(self.server.close_results),rows)
            self.assertEqual(self.server._shutdown_code,1008)
        memory.run(scenario())

    def test_q18_expiry_cleanup_failure_reaches_owner_without_values(self):
        # QM-01: _expire() itself starts the shutdown; its failure must not stay in the task.
        async def scenario():
            await self.connect()
            self.endpoint.close.side_effect=RuntimeError('endpoint cleanup')
            self.server._deadline=asyncio.get_running_loop().time()-1
            await self.server._expire()
            self.assertTrue(self.server.closed.is_set())
            self.assertEqual(self.server.error,'mobile_cleanup_unconfirmed')
        memory.run(scenario())

    def test_q18_cancelled_before_first_step_closes_owned_writer(self):
        # QM-02: a task cancelled before its first step never runs _serve's finally.
        async def scenario():
            task=asyncio.create_task(asyncio.sleep(10));task.cancel()
            writer=SimpleNamespace(close=Mock(),wait_closed=AsyncMock())
            self.server._tasks.add(task);self.server._writers.append(writer)
            self.server._active=task;self.server._writer=writer
            self.server._preauth.add(asyncio.current_task())
            await self.server.close()
            self.assertTrue(writer.close.called);writer.wait_closed.assert_awaited()
            self.assertIsNone(self.server._active);self.assertIsNone(self.server._writer)
            self.assertFalse(self.server._preauth);self.assertFalse(self.server._writers)
            self.assertTrue(self.server.closed.is_set())
        memory.run(scenario())

    def test_q18_close_results_separate_requested_from_sent_app_close(self):
        # QM-03: the app already sent 1000, so 1008 is only the request.
        async def scenario():
            await self.connect()
            self.endpoint._protocol=SimpleNamespace(close_sent=SimpleNamespace(code=1000))
            await self.server.close(code=1008)
            self.assertEqual(self.endpoint.prepared,[])
            self.assertEqual(list(self.server.close_results),
                [dict(requested=1008,sent=1000,prepared=True,flushed=True)])
            self.assertEqual([row['sent'] for row in self.server.close_results],[1000])
        memory.run(scenario())

    def test_lan_shutdown_reason_wins_when_app_close_reaches_transport_first(self):
        from backend.livecue.api.mobile_lan_server import MobileLANServer
        from test_mobile_lan import config
        self.server=MobileLANServer(self.registry,self.pipeline,config=config(),
            certificate=ROOT/'.work/mobile-link/lan-fake/server.pem',
            private_key=ROOT/'.work/mobile-link/lan-fake/server.key')
        async def scenario():
            _,writer,_=await self.connect()
            app_closed=asyncio.Event();send_asgi=self.endpoint.send_asgi
            original_flush=self.server._flush_close
            def app_send(binding,message):
                send_asgi(binding,message)
                if message['type']=='websocket.close':app_closed.set()
            async def flush_after_app(owner,code):
                # Force the ASGI permission-lost close to win the scheduling race.
                await asyncio.wait_for(app_closed.wait(),1)
                return await original_flush(owner,code)
            with patch.object(self.endpoint,'send_asgi',side_effect=app_send),patch.object(
                    self.server,'_flush_close',side_effect=flush_after_app):
                await asyncio.wait_for(self.server.close(code=1008),3)
            self.assertTrue(app_closed.is_set())
            self.assertEqual(self.server._shutdown_code,1008)
            self.assertFalse(self.registry.lan_permission)
            self.assertEqual(self.endpoint.prepared,[1008])
            closes=[m['code'] for m in self.endpoint.sent if m['type']=='websocket.close']
            self.assertEqual(closes,[1008])
            writer.write.assert_any_call(b'close:1008')
            self.assertTrue(self.server.closed.is_set())
        memory.run(scenario())

    def test_q18_concurrent_close_keeps_first_reason_and_runs_once(self):
        # QM-04: the first close decides the reason; the second waits and does not overwrite it.
        async def scenario():
            await self.connect()
            listener=FakeListener(self.server);self.server._server=listener
            second=None;first=asyncio.create_task(self.server.close(code=4401))
            try:
                await self.until(lambda:listener.wait_started)
                second=asyncio.create_task(self.server.close(code=1008))
                await asyncio.sleep(.01)
                self.assertFalse(second.done())
                listener.release.set()
                await asyncio.wait_for(asyncio.gather(first,second),1)
            finally:
                listener.release.set()
                for task in (first,second):
                    if task is not None and not task.done():task.cancel()
                await asyncio.gather(*(t for t in (first,second) if t is not None),
                    return_exceptions=True)
            self.assertEqual(self.server._shutdown_code,4401)
            self.assertEqual(self.endpoint.prepared,[4401])
            self.assertEqual([row['requested'] for row in self.server.close_results],[4401])
            self.assertTrue(self.server.closed.is_set())
        memory.run(scenario())

    def test_q18_restart_waits_for_previous_thread_to_end(self):
        # QM-01: a failed cleanup keeps view.cleanup False but no longer blocks restart
        # once the previous thread has actually ended.
        from backend.livecue.application.mobile_mode import MobileMode,MobileModeView
        from test_mobile_lan import config
        mode=MobileMode(runtime=Mock(),interview=Mock())
        mode._view=MobileModeView('error',cleanup=False)
        mode._thread=SimpleNamespace(is_alive=lambda:True)
        with self.assertRaises(ValueError) as blocked:mode.start(config())
        self.assertEqual(str(blocked.exception),'mobile_cleanup_unconfirmed')
        started=[]
        class _Thread:
            def __init__(self,target,name,daemon):started.append(self)
            def start(self):pass
            def is_alive(self):return False
        mode._thread=SimpleNamespace(is_alive=lambda:False)
        with patch('backend.livecue.application.mobile_mode.threading.Thread',_Thread):
            mode.start(config())
        self.assertEqual(len(started),1)
        self.assertEqual(mode.view().phase,'preparing')

    def test_old_finally_after_replacement_cannot_disconnect_new_pipeline(self):
        async def scenario():
            _,previous,old=await self.connect();self.pipeline.disconnected=Mock()
            owner=asyncio.current_task();current=SimpleNamespace(close=Mock())
            await self.server._promote_control(owner,current)
            await asyncio.wait_for(old,2)
            self.pipeline.disconnected.assert_called_once();self.assertIs(self.server._active,owner)
            current.close.assert_not_called();self.assertTrue(previous.close.called)
            self.server._active=None;self.server._writer=None
        memory.run(scenario())

    def test_replacement_waits_for_old_worker_cleanup_before_starting_new_app(self):
        entered=Event();release=Event();original=self.worker.wait_stopped
        def wait(timeout):
            entered.set()
            if not release.wait(2):raise RuntimeError('fake cleanup deadline')
            return original(timeout)
        async def scenario():
            _,_,old=await self.connect();self.pipeline.disconnected=Mock()
            owner=asyncio.current_task();current=SimpleNamespace(close=Mock())
            with patch.object(self.worker,'wait_stopped',side_effect=wait):
                promotion=asyncio.create_task(self.server._promote_control(owner,current))
                try:
                    await self.until(entered.is_set)
                    self.assertFalse(promotion.done())
                finally:release.set()
                await asyncio.wait_for(promotion,2)
            self.assertTrue(old.done());self.pipeline.disconnected.assert_called_once()
            self.server._active=None;self.server._writer=None
        memory.run(scenario())

    def test_permission_fence_covers_expiry_replacement_and_normal_gate_close(self):
        self.assertTrue(self.worker.access_current())
        self.gate.close()  # Terminal STOP receipts still have current device permission.
        self.assertTrue(self.worker.access_current())
        self.registry.open_connection(self.credential.token_id,self.credential.token,'synthetic','a'*64)
        self.assertFalse(self.worker.access_current())

    def test_replacement_timeout_marks_cleanup_unconfirmed(self):
        async def scenario():
            old=asyncio.create_task(asyncio.Event().wait());await asyncio.sleep(0)
            self.server._active=old;self.server._writer=SimpleNamespace(close=Mock())
            owner=asyncio.current_task()
            async def timed_out(future,timeout):raise TimeoutError('fake cleanup deadline')
            with patch('backend.livecue.api.mobile_link_server.asyncio.wait_for',side_effect=timed_out):
                with self.assertRaises(TimeoutError):await self.server._promote_control(owner,Mock())
            await asyncio.gather(old,return_exceptions=True)
            self.assertFalse(self.server.cleanup_confirmed)
            self.server._active=None;self.server._writer=None
        memory.run(scenario())

    def test_expired_permission_fence_cancels_worker(self):
        self.clock[0]=161.
        self.assertFalse(self.worker.access_current());self.assertTrue(self.worker.metadata()['permission_lost'])

    def test_repairing_same_device_cannot_restore_old_terminal_receipt(self):
        self.gate.close();self.registry.revoke_device('synthetic',user_confirmed=True)
        offer=self.registry.open_window('a'*64,frozenset(DeviceScope),user_confirmed=True)
        pending=self.registry.request_pairing(offer.offer_id,offer.challenge,'synthetic',frozenset(DeviceScope),'a'*64)
        self.registry.approve(pending,user_confirmed=True,token_ttl=60)
        self.assertFalse(self.worker.access_current())


class PairingReopenTests(unittest.TestCase):
    def test_old_exchange_close_cannot_erase_new_offer(self):
        registry=PairingRegistry(clock=lambda:100.);self.addCleanup(registry.close)
        registry.set_lan_permission(True,user_confirmed=True);inbox=PairingInbox(registry,clock=lambda:100.)
        async def scenario():
            inbox.open('10.200.0.10',48765,'a'*64);offer=inbox._offer
            old=PairingExchange(inbox,'a'*64)
            old.submit(json.dumps(dict(type='pairing.request',offer_id=offer.offer_id,challenge=offer.challenge,
                device_id='synthetic',device_name='Synthetic',scopes=['control'])).encode())
            self.assertFalse(inbox.has_window())
            inbox.open('10.200.0.10',48765,'a'*64);new=inbox._offer
            self.assertTrue(inbox.has_window());old.close()
            self.assertIs(inbox._offer,new);self.assertTrue(inbox.has_window())
        with patch('socket.socket',side_effect=AssertionError('no_socket')):memory.run(scenario())


class CloseFrameTests(unittest.TestCase):
    def test_denial_retains_real_websocket_close_bytes_after_tls_cleanup(self):
        # Identity/TLS are fake; the WebSocket frame encoder is the production one.
        from websockets.server import ServerProtocol
        from websockets.protocol import OPEN
        transport=object.__new__(TLSControlTransport)
        transport._state='open';transport._close_wire=None;transport.close_frame_prepared=False
        transport._protocol=ServerProtocol(state=OPEN);data=bytearray()
        transport._outgoing=SimpleNamespace(pending=0,read=lambda n:bytes(data))
        transport._native=SimpleNamespace(write=lambda chunk:(data.extend(chunk) or len(chunk)))
        transport._clear=Mock()
        with patch('socket.socket',side_effect=AssertionError('no_socket')):
            with self.assertRaises(TLSControlDenied):transport._deny()
            self.assertEqual(transport.drain_ciphertext(),b'\x88\x02\x03\xf0')  # 1008
            self.assertEqual(transport.drain_ciphertext(),b'')
        transport._clear.assert_called_once_with('failed')

    def test_parser_size_denial_keeps_1009_instead_of_replacing_with_1008(self):
        from websockets.server import ServerProtocol
        from websockets.protocol import OPEN
        from websockets.frames import Frame,OP_BINARY
        transport=object.__new__(TLSControlTransport)
        transport._state='open';transport._close_wire=None;transport.close_frame_prepared=False
        transport._protocol=ServerProtocol(state=OPEN,max_size=16384);data=bytearray()
        transport._outgoing=SimpleNamespace(pending=0,read=lambda n:bytes(data))
        transport._native=SimpleNamespace(write=lambda chunk:(data.extend(chunk) or len(chunk)))
        transport._clear=Mock()
        with patch('socket.socket',side_effect=AssertionError('no_socket')):
            transport._protocol.receive_data(Frame(OP_BINARY,b'x'*16385).serialize(mask=True))
            with self.assertRaises(TLSControlDenied):transport._deny()
            wire=transport.drain_ciphertext()
        self.assertEqual(wire[:2],b'\x88'+bytes([len(wire)-2]));self.assertEqual(wire[2:4],b'\x03\xf1')


class PublicationFenceTests(unittest.TestCase):
    def check_final_fence(self,kind):
        import test_asgi_session_state as state_tests
        import test_asgi_review_publication as review_tests
        fx=(state_tests.ASGISessionStateTests() if kind=='state' else review_tests.ASGIReviewPublicationTests())
        fx.setUp();self.addCleanup(fx.doCleanups)
        registry=fx.fx.fx.registry if kind=='state' else fx.dev.registry
        credential=fx.fx.fx.credential if kind=='state' else fx.dev.credential
        if kind=='state':fx.pub.allow(user_confirmed=True)
        else:fx.allow()
        original=fx.worker.access_current;seen=[]
        def final_fence(scope=DeviceScope.CONTROL):
            if scope is DeviceScope.RESULTS:
                seen.append(scope);registry.revoke_device(credential.device_id,user_confirmed=True)
            return original(scope)
        async def scenario():
            app=fx.app()
            async with fx.serving(app):
                channel,_=await fx.open(app)
                with patch.object(fx.worker,'access_current',side_effect=final_fence):
                    await channel.put({'type':'websocket.receive','bytes':fx.wire(1)})
                    frames=[]
                    for _ in range(5):
                        message=await channel.get();frames.append(message)
                        if message['type']=='websocket.close':break
                    await channel.finished()
                self.assertTrue(seen);self.assertFalse(any('bytes' in f for f in frames))
                self.assertEqual(frames[-1]['code'],4401)
        memory.run(scenario())

    def test_state_is_not_sent_when_revoked_at_final_handoff(self):self.check_final_fence('state')
    def test_review_is_not_sent_when_revoked_at_final_handoff(self):self.check_final_fence('review')
