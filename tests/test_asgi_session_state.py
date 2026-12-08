import asyncio
import importlib.util
import json
from threading import current_thread,Event
import unittest
from unittest.mock import patch
import memory_asgi as memory
import test_asgi_control_app as fixtures
import test_remote_control as remote
from backend.livecue.application.api_control_worker import APIControlWorker
from backend.livecue.application.synthetic_session_publication import SyntheticSessionStatePublisher
AVAILABLE=importlib.util.find_spec('fastapi') is not None
if AVAILABLE:from starlette.websockets import WebSocket


@unittest.skipUnless(AVAILABLE,'Requires authorized FastAPI app environment')
class ASGISessionStateTests(unittest.TestCase):
    app=fixtures.ASGIControlAppTests.app
    serving=fixtures.ASGIControlAppTests.serving
    open=fixtures.ASGIControlAppTests.open
    def setUp(self):
        self.fx=remote.RemoteControlTests();self.fx.setUp();self.addCleanup(self.fx.doCleanups)
        self.clock=[100.0];self.pub=SyntheticSessionStatePublisher(self.fx.session,self.fx.fx.registry,synthetic_mode=True,clock=lambda:self.clock[0])
        self.worker=APIControlWorker(self.fx.dispatcher,self.fx.fx.gate,publication=self.pub);self.addCleanup(self.cleanup)
    def cleanup(self):
        self.worker.close();self.assertTrue(self.worker.wait_stopped(3));self.pub.close()
    def tearDown(self):self.fx.tearDown()
    def wire(self,sequence):
        return json.dumps(dict(protocol_version=1,type='results.subscribe',connection_id=self.fx.fx.connection.connection_id,
            session_id='synthetic-session',request_id='state-'+str(sequence),sequence=sequence,payload=dict(events=['session.state']))).encode()
    async def state(self,channel,sequence):
        await channel.put({'type':'websocket.receive','bytes':self.wire(sequence)})
        frames=[await channel.get() for _ in range(3)]
        self.assertTrue(all(v['type']=='websocket.send' for v in frames))
        rows=[json.loads(v.get('text') or v['bytes']) for v in frames]
        self.assertEqual({v['type'] for v in rows},{'control.queued','control.outcome','session.state'})
        state=next(v for v in rows if v['type']=='session.state')
        self.assertEqual(state['request_sequence'],sequence);self.assertEqual(state['request_id'],'state-'+str(sequence))
        self.assertEqual(state['protocol_version'],1);self.assertEqual(len(state),14);return state
    async def control(self,channel,action,sequence):
        await channel.put({'type':'websocket.receive','bytes':self.fx.wire(action,sequence=sequence,request_id='control-'+str(sequence))})
        rows=[json.loads((await channel.get())['text']) for _ in range(2)]
        self.assertEqual({v['type'] for v in rows},{'control.queued','control.outcome'})
        self.assertEqual(next(v for v in rows if v['type']=='control.outcome')['status'],'completed')

    def v2(self,reader):
        self.worker.close();self.pub.close()
        self.pub=SyntheticSessionStatePublisher(self.fx.session,self.fx.fx.registry,synthetic_mode=True,clock=lambda:self.clock[0])
        self.worker=APIControlWorker(self.fx.dispatcher,self.fx.fx.gate,publication=self.pub,session_state_v2=True,cloud_transfer=reader)

    def cancelled_before_gate(self,change,version=2):
        import test_session_state_negotiation as negotiation
        from backend.livecue.providers.contracts import Cancellation
        from backend.livecue.security.pairing import DeviceScope,PairingDenied
        cloud=negotiation.FakeCloud();self.v2(cloud.read);self.pub.allow(user_confirmed=True)
        prepare=self.pub.prepare;access=self.fx.fx.registry.with_connection_access
        cancelled=Cancellation.cancelled.fget;missing_results=[False];gate_entered=[];changes=[]
        def scoped(lease,scope,consume,**kwargs):
            if missing_results[0] and scope is DeviceScope.RESULTS:raise PairingDenied()
            return access(lease,scope,consume,**kwargs)
        def before_gate(gate,wire,token,**kwargs):
            token.cancel();first=[True]
            def checked(item):
                if item is token and first[0]:
                    first[0]=False;changes.append(change)
                    # This read occurs after prepare captured policy revision and before gate.record.
                    if change=='policy':self.pub.allow(user_confirmed=True)
                    if change=='results':missing_results[0]=True
                    if change=='closed':self.fx.session.stop()
                return cancelled(item)
            with patch.object(Cancellation,'cancelled',property(checked)), \
                    patch.object(gate,'with_message_access',side_effect=lambda *a,**k:gate_entered.append(True)):
                return prepare(gate,wire,token,**kwargs)
        async def scenario():
            app=self.app()
            async with self.serving(app):
                channel,_=await self.open(app)
                with patch.object(self.pub,'prepare',side_effect=before_gate), \
                        patch.object(self.fx.fx.registry,'with_connection_access',side_effect=scoped):
                    if change=='none':await self.sync(channel,1,choice=version,discarded=True)
                    else:
                        row=json.loads(self.wire(1));row['payload']['session_state_version']=2
                        await channel.put({'type':'websocket.receive','bytes':json.dumps(row).encode()})
                        while (frame:=await channel.get())['type']!='websocket.close':pass
                        self.assertEqual(frame['code'],1008);await channel.finished()
                self.assertEqual(changes,[change]);self.assertEqual(gate_entered,[])
                self.assertEqual(self.fx.fx.gate.metadata()['last_sequence'],1 if change=='none' else 0)
                self.assertEqual(self.pub.metadata()['issued_requests'],0)
                self.assertEqual(self.pub.metadata()['publication_sequence'],0);self.assertEqual(cloud.calls,0)
                self.assertEqual(self.worker.metadata()['state_failed'],change!='none')
                if change=='none':
                    row=json.loads(self.wire(2));row['request_id']='after-cancel';row['payload']['session_state_version']=version
                    self.assertEqual((await self.sync(channel,2,wire=json.dumps(row).encode()))['protocol_version'],version)
                    await self.control(channel,'session.stop',3)
                    self.assertEqual((await channel.get())['code'],1000);await channel.finished()
        memory.run(scenario())

    def test_cancelled_v1_consumes_sequence_then_sync_and_stop_work(self):self.cancelled_before_gate('none',1)

    def test_cancelled_before_gate_policy_revision_change_remains_fatal(self):self.cancelled_before_gate('policy')
    def test_cancelled_before_gate_results_loss_remains_fatal(self):self.cancelled_before_gate('results')
    def test_cancelled_before_gate_closed_session_remains_fatal(self):self.cancelled_before_gate('closed')
    def test_cancelled_before_gate_current_authority_keeps_link_usable(self):self.cancelled_before_gate('none')

    def replay_at_capacity(self,enabled):
        import test_session_state_negotiation as negotiation
        cloud=negotiation.FakeCloud()
        if enabled:self.v2(cloud.read)
        default=self.pub.MAX_REQUESTS;self.pub.MAX_REQUESTS=1;self.pub.allow(user_confirmed=True)
        async def scenario():
            app=self.app()
            async with self.serving(app):
                channel,_=await self.open(app);row=json.loads(self.wire(1))
                if enabled:row['payload']['session_state_version']=2
                wire=json.dumps(row).encode();await self.sync(channel,1,wire=wire)
                self.assertEqual(self.pub.metadata()['issued_requests'],1)
                await self.sync(channel,1,wire=wire,discarded=True)
                self.assertFalse(self.worker.metadata()['closing'])
                self.assertEqual(self.pub.metadata()['issued_requests'],1)
                self.assertEqual(self.pub.metadata()['publication_sequence'],1)
                self.assertEqual(self.fx.fx.gate.metadata()['last_sequence'],1)
                await channel.put({'type':'websocket.receive','bytes':self.wire(2)})
                while (frame:=await channel.get())['type']!='websocket.close':pass
                self.assertEqual(frame['code'],1008);await channel.finished()
                self.assertTrue(self.fx.fx.gate.metadata()['closed'])
        memory.run(scenario())
        self.assertTrue(self.worker.metadata()['state_failed'])
        self.assertEqual(SyntheticSessionStatePublisher.MAX_REQUESTS,default)

    def test_exact_v1_replay_at_capacity_survives_but_new_request_is_denied(self):self.replay_at_capacity(False)
    def test_exact_v2_replay_at_capacity_survives_but_new_request_is_denied(self):self.replay_at_capacity(True)

    async def sync(self,channel,sequence,*,choice=None,discarded=False,wire=None):
        row=json.loads(self.wire(sequence))
        if choice is not None:row['payload']['session_state_version']=choice
        await channel.put({'type':'websocket.receive','bytes':wire or json.dumps(row).encode()})
        frames=[await channel.get() for _ in range(2 if discarded else 3)]
        self.assertTrue(all(frame['type']=='websocket.send' for frame in frames))
        rows=[json.loads(frame.get('text') or frame['bytes']) for frame in frames]
        outcome=next(row for row in rows if row['type']=='control.outcome')
        self.assertEqual(outcome['status'],'discarded' if discarded else 'completed')
        self.assertEqual({row['type'] for row in rows},{'control.queued','control.outcome'} if discarded else
            {'control.queued','control.outcome','session.state'})
        return next((row for row in rows if row['type']=='session.state'),None)

    def test_v2_prepare_cloud_expiry_discards_sync_and_next_sync_and_stop_survive(self):
        import test_session_state_negotiation as negotiation
        from backend.livecue.providers.contracts import Cancellation
        cloud=negotiation.FakeCloud();calls=[0];cloud_clock=[100.]
        cloud.lifetime=Cancellation(101.,lambda:cloud_clock[0])
        def read(*args):
            calls[0]+=1
            if calls[0]==1:cloud_clock[0]=101.
            return cloud.read(*args)
        self.v2(read);self.pub.allow(user_confirmed=True)
        async def scenario():
            app=self.app()
            async with self.serving(app):
                channel,_=await self.open(app)
                await self.sync(channel,1,choice=2,discarded=True)
                self.assertFalse(self.worker.metadata()['state_failed'])
                self.assertEqual(self.worker._state_negotiation.state,'LOCKED_2')
                self.assertEqual(self.pub.metadata()['publication_sequence'],0)
                cloud.change()
                self.assertEqual((await self.sync(channel,2,choice=1))['protocol_version'],2)
                await self.control(channel,'session.stop',3)
                self.assertEqual((await channel.get())['code'],1000);await channel.finished()
        memory.run(scenario())

    def exact_replay(self,enabled):
        import test_session_state_negotiation as negotiation
        cloud=negotiation.FakeCloud()
        if enabled:self.v2(cloud.read)
        self.pub.allow(user_confirmed=True)
        async def scenario():
            app=self.app()
            async with self.serving(app):
                channel,_=await self.open(app);row=json.loads(self.wire(1))
                if enabled:row['payload']['session_state_version']=2
                wire=json.dumps(row).encode()
                await self.sync(channel,1,wire=wire);before=self.pub.metadata();cloud_calls=cloud.calls
                from contextlib import nullcontext
                choice=self.worker._state_negotiation
                with patch.object(choice,'choose',wraps=choice.choose) if choice is not None else nullcontext() as choose:
                    await self.sync(channel,1,wire=wire,discarded=True)
                    if choice is not None:self.assertEqual(choose.call_count,0)
                self.assertEqual(self.pub.metadata(),before);self.assertEqual(cloud.calls,cloud_calls)
                self.assertFalse(self.worker.metadata()['closing'])
                await self.control(channel,'session.resume',2)
                self.assertEqual((await self.sync(channel,3))['publication_sequence'],2)
                await self.control(channel,'session.stop',4)
                self.assertEqual((await channel.get())['code'],1000);await channel.finished()
        memory.run(scenario())

    def test_exact_v1_sync_replay_is_discarded_without_republishing(self):self.exact_replay(False)
    def test_exact_v2_sync_replay_is_discarded_without_reselecting_or_republishing(self):self.exact_replay(True)

    def test_v2_prepare_policy_denial_still_closes_with_1008(self):
        self.prepare_denial(False)

    def test_v2_prepare_missing_results_scope_still_closes_with_1008(self):
        from backend.livecue.security.pairing import DeviceScope
        from backend.livecue.security.device_messages import OfflineMessageGate
        self.worker.close();self.fx.fx.gate.close();registry=self.fx.fx.registry
        registry.revoke_device(self.fx.fx.credential.device_id,user_confirmed=True)
        scopes=frozenset({DeviceScope.CONTROL})
        offer=registry.open_window(self.fx.fx.fingerprint,scopes,user_confirmed=True)
        pending=registry.request_pairing(offer.offer_id,offer.challenge,'synthetic-control-only',scopes,self.fx.fx.fingerprint)
        self.fx.fx.credential=registry.approve(pending,user_confirmed=True,token_ttl=10)
        self.fx.fx.connection=self.fx.fx.open_connection()
        self.fx.fx.gate=OfflineMessageGate(registry,self.fx.fx.connection,self.fx.session.snapshot().session_id)
        self.prepare_denial(True)

    def prepare_denial(self,allow):
        import test_session_state_negotiation as negotiation
        self.v2(negotiation.FakeCloud().read)
        if allow:self.pub.allow(user_confirmed=True)
        async def scenario():
            app=self.app()
            async with self.serving(app):
                channel,_=await self.open(app)
                row=json.loads(self.wire(1));row['payload']['session_state_version']=2
                await channel.put({'type':'websocket.receive','bytes':json.dumps(row).encode()})
                while (frame:=await channel.get())['type']!='websocket.close':pass
                self.assertEqual(frame['code'],1008);await channel.finished()
        memory.run(scenario());self.assertTrue(self.worker.metadata()['state_failed'])
        self.assertFalse(self.fx.session.snapshot().closed)

    def test_explicit_v2_memory_asgi_locks_version_and_keeps_control_wire_v1(self):
        import test_session_state_negotiation as negotiation
        self.worker.close()
        self.pub=SyntheticSessionStatePublisher(self.fx.session,self.fx.fx.registry,synthetic_mode=True,clock=lambda:self.clock[0])
        cloud=negotiation.FakeCloud()
        def read(*a,**k):
            self.assertIs(current_thread(),self.worker._thread)
            return cloud.read(*a,**k)
        self.worker=APIControlWorker(self.fx.dispatcher,self.fx.fx.gate,publication=self.pub,session_state_v2=True,cloud_transfer=read)
        self.pub.allow(user_confirmed=True)
        async def state(channel,seq,choice):
            row=json.loads(self.wire(seq));row['payload']['session_state_version']=choice
            await channel.put({'type':'websocket.receive','bytes':json.dumps(row).encode()})
            frames=[await channel.get() for _ in range(3)]
            rows=[json.loads(v.get('text') or v['bytes']) for v in frames]
            self.assertEqual({v['type'] for v in rows},{'control.queued','control.outcome','session.state'})
            result=next(v for v in rows if v['type']=='session.state')
            self.assertEqual(result['protocol_version'],2);self.assertEqual(len(result),15)
            self.assertEqual(result['request_sequence'],seq);return result
        async def scenario():
            app=self.app()
            async with self.serving(app):
                channel,_=await self.open(app)
                self.assertIs((await state(channel,1,2))['cloud_transfer'],False)
                await self.control(channel,'session.resume',2)
                self.assertIs((await state(channel,3,1))['cloud_transfer'],True)
                await self.control(channel,'session.stop',4)
                self.assertEqual((await channel.get())['code'],1000);await channel.finished()
        memory.run(scenario());self.assertEqual(self.worker._state_negotiation.state,'CLOSED')
    def test_context_race_discards_one_sync_and_keeps_memory_connection(self):
        self.pub.allow(user_confirmed=True);release=self.pub.release
        def changed(*a,**k):
            self.fx.session.update_context(expected_revision=self.fx.session.snapshot().context_revision)
            return release(*a,**k)
        async def scenario():
            app=self.app()
            async with self.serving(app):
                channel,_=await self.open(app)
                with patch.object(self.pub,'release',side_effect=changed):
                    await channel.put({'type':'websocket.receive','bytes':self.wire(1)})
                    rows=[json.loads((await channel.get())['text']) for _ in range(2)]
                    self.assertEqual(next(r for r in rows if r['type']=='control.outcome')['status'],'discarded')
                self.assertTrue(self.worker.metadata()['accepting']);self.assertFalse(self.worker.metadata()['state_failed'])
                state=await self.state(channel,2);self.assertEqual(state['context_revision'],2)
                await self.control(channel,'session.stop',3);self.assertEqual((await channel.get())['code'],1000)
                await channel.finished()
        memory.run(scenario())
    def test_default_disabled_publication_closes_without_state(self):
        async def scenario():
            app=self.app()
            async with self.serving(app):
                channel,_=await self.open(app);await channel.put({'type':'websocket.receive','bytes':self.wire(1)})
                messages=[]
                while True:
                    msg=await channel.get();messages.append(msg)
                    if msg['type']=='websocket.close':break
                self.assertEqual(messages[-1]['code'],1008)
                self.assertFalse(any('bytes' in v for v in messages));await channel.finished()
        memory.run(scenario());self.assertFalse(self.pub.metadata()['pending'])
    def test_repeated_sync_resume_pause_stop_on_one_memory_connection(self):
        self.pub.allow(user_confirmed=True)
        async def scenario():
            app=self.app()
            async with self.serving(app):
                channel,_=await self.open(app)
                initial=await self.state(channel,1);self.assertTrue(initial['paused'])
                await self.control(channel,'session.resume',2)
                running=await self.state(channel,3);self.assertFalse(running['paused']);self.assertGreater(running['epoch'],initial['epoch'])
                await self.control(channel,'session.pause',4)
                paused=await self.state(channel,5);self.assertTrue(paused['paused']);self.assertGreater(paused['epoch'],running['epoch'])
                self.assertEqual(paused['publication_sequence'],3)
                await self.control(channel,'session.stop',6);self.assertEqual((await channel.get())['code'],1000);await channel.finished()
        memory.run(scenario());self.assertTrue(self.fx.session.snapshot().closed);self.assertTrue(self.worker.metadata()['cleanup_confirmed'])
        self.assertFalse(self.worker.metadata()['state_pending']);self.assertEqual(self.fx.provider.calls,0)
    def test_gate_snapshot_prepare_and_release_never_execute_on_asgi_thread(self):
        self.pub.allow(user_confirmed=True);owner=current_thread();seen=[]
        def wrap(name,fn):
            def call(*a,**k):
                self.assertIsNot(current_thread(),owner);self.assertIs(current_thread(),self.worker._thread);seen.append(name);return fn(*a,**k)
            return call
        async def scenario():
            app=self.app()
            async with self.serving(app):
                channel,_=await self.open(app);await self.state(channel,1)
                await channel.put({'type':'websocket.disconnect','code':1000});await channel.finished()
        with patch.object(self.fx.session,'snapshot',side_effect=wrap('snapshot',self.fx.session.snapshot)),\
                patch.object(self.pub,'prepare',side_effect=wrap('prepare',self.pub.prepare)),\
                patch.object(self.pub,'release',side_effect=wrap('release',self.pub.release)),\
                patch.object(self.fx.fx.gate,'with_current_access',side_effect=wrap('gate',self.fx.fx.gate.with_current_access)):
            memory.run(scenario())
        self.assertIn('prepare',seen);self.assertIn('release',seen)
    def test_policy_withdrawal_after_outcome_before_worker_release_sends_no_state(self):
        self.pub.allow(user_confirmed=True)
        async def scenario():
            app=self.app()
            async with self.serving(app):
                channel,_=await self.open(app)
                await channel.put({'type':'websocket.receive','bytes':self.wire(1)})
                while True:
                    msg=await channel.get();self.assertNotIn('bytes',msg)
                    if msg['type']=='websocket.close':self.assertEqual(msg['code'],1008);break
                await channel.finished()
        original=WebSocket.send_json
        async def send(socket,data,*args,**kwargs):
            if data.get('type')=='control.outcome':self.pub.disable()
            await original(socket,data,*args,**kwargs)
        with patch.object(WebSocket,'send_json',send):memory.run(scenario())
        self.assertTrue(self.worker.metadata()['state_failed']);self.assertFalse(self.fx.session.snapshot().closed)
    def test_slow_state_sender_times_out_and_cleans_actual_worker(self):
        self.pub.allow(user_confirmed=True);original=WebSocket.send_bytes
        async def hold(socket,data):await asyncio.sleep(2);await original(socket,data)
        async def scenario():
            app=self.app()
            async with self.serving(app):
                channel,_=await self.open(app);await channel.put({'type':'websocket.receive','bytes':self.wire(1)})
                while True:
                    msg=await channel.get();self.assertNotIn('bytes',msg)
                    if msg['type']=='websocket.close':self.assertEqual(msg['code'],1011);break
                await channel.finished()
        with patch.object(WebSocket,'send_bytes',hold):memory.run(scenario())
        self.assertTrue(self.worker.metadata()['cleanup_confirmed']);self.assertFalse(self.worker.metadata()['state_pending'])
    def test_control_only_scope_cannot_export_session_state(self):
        from backend.livecue.security.device_messages import OfflineMessageGate
        from backend.livecue.security.pairing import DeviceScope
        fx=self.fx.fx;fx.gate.close();fx.registry.revoke_device(fx.credential.device_id,user_confirmed=True)
        scopes=frozenset({DeviceScope.CONTROL});offer=fx.registry.open_window(fx.fingerprint,scopes,user_confirmed=True)
        pending=fx.registry.request_pairing(offer.offer_id,offer.challenge,'synthetic-control-only',scopes,fx.fingerprint)
        c=fx.registry.approve(pending,user_confirmed=True)
        fx.connection=fx.registry.open_connection(c.token_id,c.token,c.device_id,fx.fingerprint)
        fx.gate=OfflineMessageGate(fx.registry,fx.connection,'synthetic-session');self.addCleanup(fx.gate.close)
        self.worker=APIControlWorker(self.fx.dispatcher,fx.gate,publication=self.pub);self.pub.allow(user_confirmed=True)
        async def scenario():
            app=self.app()
            async with self.serving(app):
                channel,_=await self.open(app);await channel.put({'type':'websocket.receive','bytes':self.wire(1)})
                while True:
                    msg=await channel.get();self.assertNotIn('bytes',msg)
                    if msg['type']=='websocket.close':self.assertEqual(msg['code'],1008);break
                await channel.finished()
        memory.run(scenario());self.assertTrue(self.worker.metadata()['state_failed'])

    def test_stop_while_final_state_handoff_is_delayed_sends_no_state_and_closes_normally(self):
        self.pub.allow(user_confirmed=True);entered=Event();release=Event();handoff=self.pub.release
        def hold(*a,**k):entered.set();release.wait(2);return handoff(*a,**k)
        async def scenario():
            app=self.app()
            async with self.serving(app):
                channel,_=await self.open(app);await channel.put({'type':'websocket.receive','bytes':self.wire(1)})
                state_queued=json.loads((await channel.get())['text'])
                self.assertEqual(state_queued['type'],'control.queued')
                self.assertTrue(await asyncio.to_thread(entered.wait,1))
                await channel.put({'type':'websocket.receive','bytes':self.fx.wire('session.stop',sequence=2,request_id='stop')})
                stop_queued=json.loads((await channel.get())['text']);self.assertEqual(stop_queued['type'],'control.queued');release.set()
                outcomes=[]
                for _ in range(3):
                    row=await channel.get();self.assertNotIn('bytes',row)
                    if row['type']=='websocket.close':self.assertEqual(row['code'],1000);break
                    outcomes.append(json.loads(row['text']))
                self.assertEqual(row['type'],'websocket.close')
                statuses={r['receipt_sequence']:r['status'] for r in outcomes}
                self.assertEqual(statuses[state_queued['receipt_sequence']],'discarded')
                self.assertEqual(statuses[stop_queued['receipt_sequence']],'completed')
                await channel.finished()
        try:
            with patch.object(self.pub,'release',side_effect=hold):memory.run(scenario())
        finally:release.set()
        self.assertTrue(self.fx.session.snapshot().closed);self.assertFalse(self.worker.metadata()['state_failed'])

    def test_idle_policy_withdrawal_after_state_closes_transport(self):
        self.pub.allow(user_confirmed=True)
        async def scenario():
            app=self.app()
            async with self.serving(app):
                channel,_=await self.open(app);await self.state(channel,1);self.pub.disable()
                msg=await channel.get();self.assertEqual(msg['type'],'websocket.close');self.assertEqual(msg['code'],1008)
                await channel.finished()
        memory.run(scenario());self.assertTrue(self.worker.metadata()['state_failed']);self.assertFalse(self.fx.session.snapshot().closed)
