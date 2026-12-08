import asyncio
import importlib.util
import json
from threading import Event,current_thread
import unittest
from unittest.mock import patch
import memory_asgi as memory
import review_api_fixture as fixture
import test_asgi_control_app as serving_fixture
from backend.livecue.application.api_control_worker import APIControlWorker
from backend.livecue.security.device_json import ResultTopic as T
from backend.livecue.domain.materials import TextFormat
AVAILABLE=importlib.util.find_spec('fastapi') is not None
if AVAILABLE:from starlette.websockets import WebSocket

@unittest.skipUnless(AVAILABLE,'Requires authorized FastAPI app environment')
class ASGIReviewPublicationTests(fixture.ReviewAPIFixture,unittest.TestCase):
    app=serving_fixture.ASGIControlAppTests.app
    serving=serving_fixture.ASGIControlAppTests.serving
    open=serving_fixture.ASGIControlAppTests.open
    def allow(self):self.pub.allow_bodies(frozenset({T.QUESTION,T.INTERVIEW}),user_confirmed=True)
    async def async_until(self,predicate):
        for _ in range(500):
            if value:=predicate():return value
            await asyncio.sleep(.002)
        self.fail('synthetic memory-ASGI review timeout')
    async def collect_close(self,channel):
        frames=[]
        for _ in range(8):
            msg=await channel.get();frames.append(msg)
            if msg['type']=='websocket.close':await channel.finished();return frames
        self.fail('bounded ASGI close not observed')
    async def card(self,channel,sequence=1,topic='question.result'):
        await channel.put({'type':'websocket.receive','bytes':self.wire(sequence,topic)})
        frames=[await channel.get() for _ in range(3)]
        self.assertTrue(all(v['type']=='websocket.send' for v in frames))
        rows=[json.loads(v.get('text') or v['bytes']) for v in frames]
        self.assertEqual({r['type'] for r in rows},{'control.queued','control.outcome','review.delivery'})
        row=next(r for r in rows if r['type']=='review.delivery')
        self.assertEqual(row['request_sequence'],sequence);self.assertEqual(row['request_id'],'review-'+str(sequence))
        self.assertEqual(row['topic'],topic);return row,frames
    async def stop(self,channel,wire):
        await channel.put({'type':'websocket.receive','bytes':wire});frames=await self.collect_close(channel)
        self.assertEqual(frames[-1]['code'],1000)
        rows=[json.loads(f['text']) for f in frames[:-1]]
        self.assertEqual({r['type'] for r in rows},{'control.queued','control.outcome'})
        self.assertEqual(next(r for r in rows if r['type']=='control.outcome')['status'],'completed')
    def test_explicit_app_still_requires_separate_body_opt_in(self):
        async def scenario():
            app=self.app()
            async with self.serving(app):
                channel,_=await self.open(app);await channel.put({'type':'websocket.receive','bytes':self.wire()})
                frames=await self.collect_close(channel);self.assertEqual(frames[-1]['code'],1008)
                self.assertFalse(any('bytes' in f for f in frames))
        memory.run(scenario());self.assertTrue(self.worker.metadata()['cleanup_confirmed'])
    def test_actual_original_presentation_body_and_stop_on_memory_connection(self):
        self.allow();stop=self.control_wire()
        async def scenario():
            app=self.app()
            async with self.serving(app):
                channel,_=await self.open(app);row,frames=await self.card(channel)
                body=row['payload']['card'];ref=body['reference_evidence'][0]
                self.assertEqual(ref['quote'],self.doc.text);self.assertEqual(ref['content_sha256'],self.doc.content_sha256)
                self.assertEqual(body['transcript_evidence'][0]['origin'],'manual_confirmed')
                self.assertEqual(row['payload']['identity']['request_id'],self.draft.identity.request_id)
                self.assertEqual(body['render_mode'],'plain_text');self.assertIs(body['review_required'],True)
                self.assertEqual(row['connection_id'],self.connection.connection_id);self.assertNotIn(self.dev.credential.token,json.dumps(row))
                raw=next(f['bytes'] for f in frames if 'bytes' in f);self.assertGreater(len(raw),1024);self.assertLessEqual(len(raw),65536)
                await self.stop(channel,stop)
        memory.run(scenario());self.assertTrue(self.fx.session.snapshot().closed);self.assertTrue(self.worker.metadata()['cleanup_confirmed'])
    def test_actual_interview_body_contains_registered_action_not_notes(self):
        d=self.interview();self.allow();stop=self.control_wire()
        async def scenario():
            app=self.app()
            async with self.serving(app):
                channel,_=await self.open(app);row,_=await self.card(channel,topic='interview.suggestion')
                self.assertEqual(row['payload']['identity']['request_id'],d.identity.request_id)
                self.assertEqual(row['payload']['card']['experiences'][0]['facts'][0]['section'],'action')
                self.assertNotIn('미등록 메모',json.dumps(row,ensure_ascii=False));await self.stop(channel,stop)
        memory.run(scenario())
    def test_event_loop_does_not_read_workflow_session_or_registry(self):
        self.allow();calls=[]
        def guarded(name,fn):
            def run(*a,**k):
                self.assertIs(current_thread(),self.worker._thread);calls.append(name);return fn(*a,**k)
            return run
        async def scenario():
            app=self.app()
            async with self.serving(app):
                channel,_=await self.open(app)
                with patch.object(self.fx.p,'drafts',side_effect=guarded('drafts',self.fx.p.drafts)),                     patch.object(self.fx.p,'with_current_review',side_effect=guarded('review',self.fx.p.with_current_review)),                     patch.object(self.fx.session,'snapshot',side_effect=guarded('snapshot',self.fx.session.snapshot)),                     patch.object(self.dev.registry,'with_connection_access',side_effect=guarded('authority',self.dev.registry.with_connection_access)):
                    await self.card(channel)
                await channel.put({'type':'websocket.disconnect','code':1000});await channel.finished()
        memory.run(scenario());self.assertIn('drafts',calls);self.assertGreaterEqual(calls.count('review'),2)
    def test_source_edit_while_waiting_send_lock_prevents_final_body_handoff(self):
        self.allow();entered=asyncio.Event();go=asyncio.Event();original=WebSocket.send_json
        async def held(socket,value,*a,**k):
            if value.get('type')=='control.queued':entered.set();await go.wait()
            return await original(socket,value,*a,**k)
        async def scenario():
            app=self.app()
            async with self.serving(app):
                channel,_=await self.open(app);await channel.put({'type':'websocket.receive','bytes':self.wire()})
                await asyncio.wait_for(entered.wait(),1);await self.async_until(lambda:self.pub.metadata()['pending'])
                self.assertEqual(release.call_count,0)
                await asyncio.to_thread(self.fx.p.put_material,'ref',TextFormat.DIRECT,'바뀐 합성 배터리 조건',expected_revision=1)
                go.set();frames=await self.collect_close(channel)
                self.assertEqual(frames[-1]['code'],1008);self.assertFalse(any('bytes' in f for f in frames))
        with patch.object(WebSocket,'send_json',held),patch.object(self.pub,'release',wraps=self.pub.release) as release:memory.run(scenario())
        self.assertEqual(release.call_count,1);self.assertTrue(self.worker.metadata()['cleanup_confirmed'])
    def test_stop_while_final_release_delayed_purges_body_and_closes_normally(self):
        self.allow();entered=Event();go=Event();release=self.pub.release;stop=self.control_wire()
        def held(*a,**k):entered.set();go.wait(2);return release(*a,**k)
        async def scenario():
            app=self.app()
            async with self.serving(app):
                channel,_=await self.open(app);await channel.put({'type':'websocket.receive','bytes':self.wire()})
                await self.async_until(entered.is_set)
                await channel.put({'type':'websocket.receive','bytes':stop})
                await self.async_until(lambda:self.worker.metadata()['stop_pending']);go.set()
                frames=await self.collect_close(channel);self.assertEqual(frames[-1]['code'],1000)
                self.assertFalse(any('bytes' in f for f in frames))
                outcomes=[json.loads(f['text']) for f in frames[:-1] if 'text' in f]
                self.assertTrue(any(r.get('type')=='control.outcome' and r['status']=='completed' for r in outcomes))
        try:
            with patch.object(self.pub,'release',side_effect=held):memory.run(scenario())
        finally:go.set()
        self.assertTrue(self.fx.session.snapshot().closed);self.assertFalse(self.worker.metadata()['review_failed'])
    def test_idle_policy_withdrawal_after_delivery_closes_connection_not_session(self):
        self.allow()
        async def scenario():
            app=self.app()
            async with self.serving(app):
                channel,_=await self.open(app);await self.card(channel);self.pub.disable()
                frames=await self.collect_close(channel);self.assertEqual(frames[-1]['code'],1008)
                self.assertFalse(any('bytes' in f for f in frames))
        memory.run(scenario());self.assertFalse(self.fx.session.snapshot().closed)
    def test_idle_credential_revocation_after_delivery_closes(self):
        self.allow()
        async def scenario():
            app=self.app()
            async with self.serving(app):
                channel,_=await self.open(app);await self.card(channel)
                self.dev.registry.revoke_device(self.dev.credential.device_id,user_confirmed=True)
                frames=await self.collect_close(channel);self.assertEqual(frames[-1]['code'],4401)
        memory.run(scenario());self.assertTrue(self.worker.metadata()['permission_lost'])
    def test_stalled_actual_byte_send_times_out_and_discards_worker_slot(self):
        self.allow();original=WebSocket.send_bytes
        async def held(socket,data):await asyncio.Event().wait()
        async def scenario():
            app=self.app()
            async with self.serving(app):
                channel,_=await self.open(app);await channel.put({'type':'websocket.receive','bytes':self.wire()})
                frames=await self.collect_close(channel);self.assertEqual(frames[-1]['code'],1011)
                self.assertFalse(any('bytes' in f for f in frames))
        with patch.object(WebSocket,'send_bytes',held):memory.run(scenario())
        self.assertTrue(self.worker.metadata()['cleanup_confirmed']);self.assertIsNone(self.worker._review_wire)
        self.assertFalse(self.fx.session.snapshot().closed)
    def test_CONTROL_scope_alone_cannot_deliver_body(self):
        from backend.livecue.security.device_messages import OfflineMessageGate
        from backend.livecue.security.pairing import DeviceScope
        self.gate.close();self.dev.registry.revoke_device(self.dev.credential.device_id,user_confirmed=True)
        scopes=frozenset({DeviceScope.CONTROL});offer=self.dev.registry.open_window(self.dev.fingerprint,scopes,user_confirmed=True)
        pending=self.dev.registry.request_pairing(offer.offer_id,offer.challenge,'synthetic-only-control',scopes,self.dev.fingerprint)
        c=self.dev.registry.approve(pending,user_confirmed=True)
        self.connection=self.dev.registry.open_connection(c.token_id,c.token,c.device_id,self.dev.fingerprint)
        self.gate=OfflineMessageGate(self.dev.registry,self.connection,self.session_id);self.addCleanup(self.gate.close)
        self.worker=APIControlWorker(self.dispatcher,self.gate,review_publication=self.pub);self.allow()
        async def scenario():
            app=self.app()
            async with self.serving(app):
                channel,_=await self.open(app);await channel.put({'type':'websocket.receive','bytes':self.wire()})
                frames=await self.collect_close(channel);self.assertEqual(frames[-1]['code'],1008)
                self.assertFalse(any('bytes' in f for f in frames))
        with patch.object(self.fx.p,'drafts',wraps=self.fx.p.drafts) as drafts:memory.run(scenario())
        self.assertEqual(drafts.call_count,0)  # RESULTS fence precedes private lookup.
    def test_existing_state_then_body_share_same_authenticated_connection(self):
        self.allow();self.state_pub.allow(user_confirmed=True);stop=self.control_wire(sequence=3)
        async def scenario():
            app=self.app()
            async with self.serving(app):
                channel,_=await self.open(app);await channel.put({'type':'websocket.receive','bytes':self.wire(1,topic='session.state')})
                frames=[await channel.get() for _ in range(3)];rows=[json.loads(f.get('text') or f['bytes']) for f in frames]
                state=next(r for r in rows if r['type']=='session.state');self.assertLessEqual(len(json.dumps(state).encode()),1024)
                row,_=await self.card(channel,sequence=2);self.assertEqual(row['session_id'],state['session_id']);await self.stop(channel,stop)
        memory.run(scenario())
