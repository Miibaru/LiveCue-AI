"""Actual FastAPI + memory asyncio + real worker/logical auth; no native IO."""
import asyncio
from contextlib import asynccontextmanager
import importlib.util
import json
import time
from threading import current_thread, Event
import unittest
from unittest.mock import patch

import memory_asgi as memory
import test_remote_control as fixtures
from backend.livecue.application.api_control_worker import APIControlWorker, APIControlDenied

AVAILABLE=importlib.util.find_spec('fastapi') is not None
if AVAILABLE:
    from backend.livecue.api.control_app import create_control_app,CAPABILITY_EXTENSION


@unittest.skipUnless(AVAILABLE,'Requires authorized .venv-app FastAPI')
class ASGIControlAppTests(unittest.TestCase):
    def setUp(self):
        self.fx=fixtures.RemoteControlTests();self.fx.setUp();self.addCleanup(self.fx.doCleanups)
        self.worker=APIControlWorker(self.fx.dispatcher,self.fx.fx.gate)
        self.addCleanup(self.cleanup)

    def tearDown(self):self.fx.tearDown()

    def cleanup(self):
        self.worker.close();self.assertTrue(self.worker.wait_stopped(3))

    def app(self):return create_control_app(self.worker,enabled=True,user_confirmed=True)

    @asynccontextmanager
    async def serving(self,app):
        life=await memory.startup(app)
        try:yield
        finally:self.assertEqual((await memory.shutdown(life))['type'],'lifespan.shutdown.complete')

    async def open(self,app,scope=None,accepted=True):
        channel=memory.ASGISession(app,scope or memory.websocket_scope(self.worker.capability))
        await channel.put({'type':'websocket.connect'})
        first=await channel.get()
        self.assertEqual(first['type'],'websocket.accept' if accepted else 'websocket.close')
        return channel,first

    async def command(self,channel,wire):
        await channel.put({'type':'websocket.receive','bytes':wire})
        queued=json.loads((await channel.get())['text'])
        outcome=json.loads((await channel.get())['text'])
        self.assertEqual(queued['type'],'control.queued')
        self.assertEqual(queued['disposition'],'queued_only')
        self.assertEqual(outcome['type'],'control.outcome')
        self.assertEqual(queued['receipt_sequence'],outcome['receipt_sequence'])
        return queued,outcome

    def test_default_app_denies_even_synthetic_wss_and_starts_no_worker(self):
        async def scenario():
            app=create_control_app()
            async with self.serving(app):
                channel,close=await self.open(app,memory.websocket_scope(),accepted=False)
                self.assertEqual(close['code'],1008);await channel.finished()
                self.assertFalse(self.worker.metadata()['started'])
        memory.run(scenario())

    def test_enable_requires_explicit_local_confirmation_and_owned_worker(self):
        for kwargs in ({'worker':self.worker},{'worker':self.worker,'enabled':True},
                {'worker':object(),'enabled':True,'user_confirmed':True}):
            with self.assertRaises(APIControlDenied):create_control_app(**kwargs)

    def test_missing_copied_or_header_capability_cannot_authenticate(self):
        async def scenario():
            app=self.app()
            async with self.serving(app):
                for scope in (memory.websocket_scope(),memory.websocket_scope(object()),
                        memory.websocket_scope(headers=[(b'x-livecue-capability',b'synthetic-claim')])):
                    channel,close=await self.open(app,scope,accepted=False)
                    self.assertEqual(close['code'],1008);await channel.finished()
                self.assertEqual(self.fx.fx.gate.metadata()['recorded_count'],0)
        memory.run(scenario())

    def test_plain_ws_and_forwarded_proto_are_not_tls_proof(self):
        async def scenario():
            app=self.app()
            async with self.serving(app):
                scope=memory.websocket_scope(self.worker.capability,scheme='ws',headers=[(b'x-forwarded-proto',b'wss')])
                channel,close=await self.open(app,scope,accepted=False)
                self.assertEqual(close['code'],1008);await channel.finished()
        memory.run(scenario())

    def test_query_credentials_and_browser_origin_are_rejected(self):
        async def scenario():
            app=self.app()
            async with self.serving(app):
                for changes in ({'query_string':b'token=synthetic'}, {'headers':[(b'origin',b'https://synthetic.invalid')]}):
                    channel,close=await self.open(app,memory.websocket_scope(self.worker.capability,**changes),accepted=False)
                    self.assertEqual(close['code'],1008);await channel.finished()
        memory.run(scenario())

    def test_real_resume_outcome_is_historical_metadata_not_snapshot(self):
        wire=self.fx.wire()
        async def scenario():
            app=self.app()
            async with self.serving(app):
                channel,_=await self.open(app)
                queued,outcome=await self.command(channel,wire)
                self.assertEqual(outcome['status'],'completed')
                self.assertTrue(outcome['historical']);self.assertNotIn('snapshot',outcome)
                self.assertNotIn(self.fx.fx.credential.token,json.dumps(outcome))
                await channel.put({'type':'websocket.disconnect','code':1000});await channel.finished()
        memory.run(scenario())
        self.assertFalse(self.fx.session.snapshot().paused)
        self.assertTrue(self.worker.metadata()['cleanup_confirmed'])

    def test_stop_outcome_closes_session_transport_and_actual_worker(self):
        wire=self.fx.wire('session.stop')
        async def scenario():
            app=self.app()
            async with self.serving(app):
                channel,_=await self.open(app)
                _,outcome=await self.command(channel,wire)
                self.assertEqual(outcome['status'],'completed')
                self.assertEqual((await channel.get())['code'],1000)
                await channel.finished()
        memory.run(scenario())
        self.assertTrue(self.fx.session.snapshot().closed)
        self.assertFalse(self.worker.metadata()['running'])

    def test_duplicate_control_replays_without_second_session_mutation(self):
        wire=self.fx.wire()
        async def scenario():
            app=self.app()
            async with self.serving(app):
                channel,_=await self.open(app)
                for _ in range(2):self.assertEqual((await self.command(channel,wire))[1]['status'],'completed')
                await channel.put({'type':'websocket.disconnect','code':1000});await channel.finished()
        with patch.object(self.fx.session,'apply_control',wraps=self.fx.session.apply_control) as apply:
            memory.run(scenario());self.assertEqual(apply.call_count,1)

    def test_backend_and_authorization_never_run_on_asgi_thread(self):
        wire=self.fx.wire();owner=current_thread();snapshot=self.fx.session.snapshot
        access=self.fx.fx.gate.with_current_access
        def checked_snapshot():
            if current_thread() is owner:raise AssertionError('ASGI queried backend')
            return snapshot()
        def checked_access(*args):
            if current_thread() is owner:raise AssertionError('ASGI checked registry')
            return access(*args)
        async def scenario():
            app=self.app()
            async with self.serving(app):
                channel,_=await self.open(app)
                self.assertEqual((await self.command(channel,wire))[1]['status'],'completed')
                await channel.put({'type':'websocket.disconnect','code':1000});await channel.finished()
        with patch.object(self.fx.session,'snapshot',side_effect=checked_snapshot), \
                patch.object(self.fx.fx.gate,'with_current_access',side_effect=checked_access):
            memory.run(scenario())

    def test_revocation_closes_idle_connection_without_a_new_command(self):
        async def scenario():
            app=self.app()
            async with self.serving(app):
                channel,_=await self.open(app)
                self.fx.fx.registry.revoke_device('synthetic-android',user_confirmed=True)
                self.assertEqual((await channel.get())['code'],4401)
                await channel.finished()
        memory.run(scenario())
        self.assertTrue(self.fx.session.snapshot().paused)

    def test_expiry_before_handshake_does_not_accept(self):
        self.fx.fx.clock[0]=111
        async def scenario():
            app=self.app()
            async with self.serving(app):
                channel,close=await self.open(app,accepted=False)
                self.assertEqual(close['code'],1008);await channel.finished()
        memory.run(scenario())

    def test_expiry_before_accept_with_permission_lost_already_true(self):
        authorize=self.worker.authorize;before=self.fx.session.snapshot()
        def expire_before_authorize():
            # Transport ownership was claimed while valid. Expire exactly at
            # authorization, and publish the real worker flag before denying.
            self.fx.fx.clock[0]=111
            self.assertFalse(self.worker.access_current())
            self.assertTrue(self.worker.metadata()['permission_lost'])
            return authorize()
        async def scenario():
            app=self.app()
            async with self.serving(app):
                channel,close=await self.open(app,accepted=False)
                self.assertEqual(close['code'],1008)
                await channel.finished()
        with patch.object(self.worker,'authorize',side_effect=expire_before_authorize):memory.run(scenario())
        self.assertEqual(self.fx.session.snapshot(),before)

    def test_permission_denial_after_accept_keeps_4401(self):
        metadata=self.worker.metadata;lost=Event()
        def status():return {**metadata(),'permission_lost':lost.is_set()}
        def deny_state():lost.set();raise APIControlDenied()
        async def scenario():
            app=self.app()
            async with self.serving(app):
                channel,_=await self.open(app)
                close=await channel.get()
                self.assertEqual((close['type'],close['code']),('websocket.close',4401))
                await channel.finished()
        with patch.object(self.worker,'metadata',side_effect=status),patch.object(
                self.worker,'request_state_delivery',side_effect=deny_state):
            memory.run(scenario())
        self.assertTrue(lost.is_set())

    def test_second_transport_cannot_reuse_the_owned_capability(self):
        async def scenario():
            app=self.app()
            async with self.serving(app):
                first,_=await self.open(app)
                second,close=await self.open(app,accepted=False)
                self.assertEqual(close['code'],1008);await second.finished()
                await first.put({'type':'websocket.disconnect','code':1000});await first.finished()
        memory.run(scenario())

    def test_malformed_wire_closes_without_executing_or_echoing_body(self):
        async def scenario():
            app=self.app()
            async with self.serving(app):
                channel,_=await self.open(app)
                await channel.put({'type':'websocket.receive','bytes':b'synthetic-private-not-json'})
                close=await channel.get();self.assertEqual(close['code'],1008)
                self.assertNotIn('synthetic-private',str(close));await channel.finished()
        memory.run(scenario())
        self.assertTrue(self.fx.session.snapshot().paused)

    def test_oversized_multibyte_text_is_rejected_before_queue(self):
        async def scenario():
            app=self.app()
            async with self.serving(app):
                channel,_=await self.open(app)
                await channel.put({'type':'websocket.receive','text':'가'*9000})
                self.assertEqual((await channel.get())['code'],1009);await channel.finished()
        memory.run(scenario())
        self.assertEqual(self.fx.fx.gate.metadata()['recorded_count'],0)

    def test_http_docs_and_control_routes_are_not_exposed(self):
        async def scenario():
            app=create_control_app()
            async with self.serving(app):
                for path in ('/docs','/openapi.json','/v1/control'):
                    scope={'type':'http','asgi':{'version':'3.0','spec_version':'2.4'},'http_version':'1.1',
                        'method':'GET','scheme':'http','path':path,'raw_path':path.encode(),'root_path':'',
                        'query_string':b'','headers':[],'client':None,'server':None}
                    channel=memory.ASGISession(app,scope)
                    await channel.put({'type':'http.request','body':b'','more_body':False})
                    self.assertEqual((await channel.get())['status'],404);await channel.get();await channel.finished()
        memory.run(scenario())

    def test_burst_queue_can_receive_reserved_stop_while_backend_is_blocked(self):
        state=self.fx.session.snapshot()
        wires=[self.fx.wire(sequence=i,request_id=f'r{i}',expected=state) for i in range(1,10)]
        wires.append(self.fx.wire('session.stop',sequence=10,request_id='stop',expected=state))
        entered=Event();release=Event();dispatch=self.fx.dispatcher.dispatch
        def blocked(*args):
            entered.set()
            if not release.wait(3):raise RuntimeError('synthetic timeout')
            return dispatch(*args)
        async def scenario():
            app=self.app()
            async with self.serving(app):
                channel,_=await self.open(app)
                try:
                    await channel.put({'type':'websocket.receive','bytes':wires[0]})
                    self.assertEqual(json.loads((await channel.get())['text'])['type'],'control.queued')
                    while not entered.is_set():await asyncio.sleep(.001)
                    for wire in wires[1:]:
                        await channel.put({'type':'websocket.receive','bytes':wire})
                        self.assertEqual(json.loads((await channel.get())['text'])['type'],'control.queued')
                    self.assertTrue(self.worker.metadata()['stop_pending'])
                finally:release.set()
                outcomes=[]
                while True:
                    message=await channel.get()
                    if message['type']=='websocket.close':
                        self.assertEqual(message['code'],1000);break
                    outcomes.append(json.loads(message['text']))
                self.assertEqual(len(outcomes),10)
                self.assertEqual(outcomes[-1]['status'],'completed')
                await channel.finished()
        with patch.object(self.fx.dispatcher,'dispatch',side_effect=blocked):memory.run(scenario())
        self.assertTrue(self.fx.session.snapshot().closed)

    def test_disconnect_cancels_active_command_without_blocking_loop(self):
        wire=self.fx.wire();entered=Event();release=Event();dispatch=self.fx.dispatcher.dispatch
        def blocked(*args):
            entered.set()
            if not release.wait(3):raise RuntimeError('synthetic timeout')
            return dispatch(*args)
        async def scenario():
            app=self.app()
            async with self.serving(app):
                channel,_=await self.open(app)
                try:
                    await channel.put({'type':'websocket.receive','bytes':wire});await channel.get()
                    while not entered.is_set():await asyncio.sleep(.001)
                    await channel.put({'type':'websocket.disconnect','code':1000})
                    await asyncio.sleep(.02)
                    self.assertTrue(self.worker.metadata()['closing'])
                    self.assertFalse(channel.task.done())
                finally:release.set()
                await channel.finished()
        with patch.object(self.fx.dispatcher,'dispatch',side_effect=blocked):memory.run(scenario())
        self.assertTrue(self.fx.session.snapshot().paused)
        self.assertFalse(self.fx.session.snapshot().closed)

    def test_expired_request_deadline_cannot_commit_or_retry(self):
        wire=self.fx.wire();entered=Event();release=Event();dispatch=self.fx.dispatcher.dispatch
        def blocked(*args):
            entered.set()
            if not release.wait(3):raise RuntimeError('synthetic timeout')
            return dispatch(*args)
        async def scenario():
            app=self.app()
            async with self.serving(app):
                channel,_=await self.open(app)
                try:
                    await channel.put({'type':'websocket.receive','bytes':wire});await channel.get()
                    while not entered.is_set():await asyncio.sleep(.001)
                    await asyncio.sleep(.05)
                finally:release.set()
                outcome=json.loads((await channel.get())['text'])
                self.assertEqual(outcome['status'],'denied')
                await channel.put({'type':'websocket.disconnect','code':1000});await channel.finished()
        with patch.object(self.worker,'TIMEOUT',.02), patch.object(self.fx.dispatcher,'dispatch',side_effect=blocked) as method:
            memory.run(scenario());self.assertEqual(method.call_count,1)
        self.assertTrue(self.fx.session.snapshot().paused)

    def test_cleanup_failure_emits_failed_lifespan_not_success(self):
        async def scenario():
            app=self.app();life=await memory.startup(app)
            channel,_=await self.open(app)
            with patch.object(self.fx.fx.gate,'close',side_effect=RuntimeError('synthetic-private')):
                await channel.put({'type':'websocket.disconnect','code':1000})
                with self.assertRaisesRegex(RuntimeError,'api_worker_shutdown_unconfirmed'):await channel.finished()
            await life.put({'type':'lifespan.shutdown'})
            failure=await life.get()
            self.assertEqual(failure['type'],'lifespan.shutdown.failed')
            self.assertNotIn('synthetic-private',failure['message'])
            with self.assertRaisesRegex(RuntimeError,'api_worker_shutdown_unconfirmed'):await life.finished()
        memory.run(scenario())

    def test_stalled_ack_and_concurrent_outcome_still_emit_terminal_close(self):
        wire=self.fx.wire()
        async def scenario():
            app=self.app()
            async with self.serving(app):
                incoming=asyncio.Queue();outgoing=asyncio.Queue()
                stalled=asyncio.Event();outcome_taken=asyncio.Event();release=asyncio.Event()
                original=self.worker.drain_results;first_send_at=None
                def drain():
                    # Let a real worker outcome start a second stalled send late
                    # in the ACK budget. No fake authorization/outcome is issued.
                    if first_send_at is None or time.monotonic()-first_send_at<.15:return ()
                    values=original()
                    if values:outcome_taken.set()
                    return values
                async def send(message):
                    nonlocal first_send_at
                    if message['type']=='websocket.send':
                        if first_send_at is None:first_send_at=time.monotonic()
                        stalled.set();await release.wait()
                    elif message['type']=='websocket.close':
                        # A bounded slow close should have its own send budget,
                        # without first waiting for a failed sibling's lock.
                        await asyncio.sleep(.15)
                    await outgoing.put(message)
                with patch.object(self.worker,'drain_results',side_effect=drain):
                    task=asyncio.create_task(app(memory.websocket_scope(self.worker.capability),incoming.get,send))
                    try:
                        await incoming.put({'type':'websocket.connect'})
                        self.assertEqual((await asyncio.wait_for(outgoing.get(),1))['type'],'websocket.accept')
                        await incoming.put({'type':'websocket.receive','bytes':wire})
                        await asyncio.wait_for(stalled.wait(),1)
                        await asyncio.wait_for(outcome_taken.wait(),1)
                        message=await asyncio.wait_for(outgoing.get(),1)
                        self.assertEqual((message['type'],message['code']),('websocket.close',1011))
                        await asyncio.wait_for(task,1)
                    finally:
                        release.set()
                        if not task.done():task.cancel();await asyncio.gather(task,return_exceptions=True)
        with patch('backend.livecue.api.control_app.SEND_TIMEOUT',.25):memory.run(scenario())
        self.assertFalse(self.worker.metadata()['running'])

    def test_stalled_send_has_a_deadline_and_does_not_keep_worker_alive(self):
        wire=self.fx.wire()
        async def scenario():
            app=self.app()
            async with self.serving(app):
                incoming=asyncio.Queue();outgoing=asyncio.Queue();blocked=asyncio.Event()
                async def send(message):
                    if message['type']=='websocket.send':await blocked.wait()
                    await outgoing.put(message)
                task=asyncio.create_task(app(memory.websocket_scope(self.worker.capability),incoming.get,send))
                try:
                    await incoming.put({'type':'websocket.connect'})
                    self.assertEqual((await outgoing.get())['type'],'websocket.accept')
                    await incoming.put({'type':'websocket.receive','bytes':wire})
                    message=await asyncio.wait_for(outgoing.get(),1)
                    self.assertEqual(message['type'],'websocket.close')
                    await asyncio.wait_for(task,1)
                finally:
                    blocked.set()
                    if not task.done():task.cancel();await asyncio.gather(task,return_exceptions=True)
        with patch('backend.livecue.api.control_app.SEND_TIMEOUT',.02):memory.run(scenario())
        self.assertFalse(self.worker.metadata()['running'])
