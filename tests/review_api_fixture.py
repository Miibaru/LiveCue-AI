"""Synthetic original-workflow API fixture; no actual network/user content."""
import json,time
import test_synthetic_generation as generation
import test_device_messages as devices
from backend.livecue.application.synthetic_review_publication import SyntheticReviewPublisher
from backend.livecue.application.synthetic_session_publication import SyntheticSessionStatePublisher
from backend.livecue.application.api_control_worker import APIControlWorker
from backend.livecue.application.remote_control import OfflineControlDispatcher
from backend.livecue.application.synthetic_generation import GenerationCommand as C,GenerationMode as M
from backend.livecue.security.device_messages import OfflineMessageGate
from backend.livecue.security.device_json import ResultTopic as T
from backend.livecue.domain.materials import TextFormat

class ReviewAPIFixture:
    def setUp(self):
        self.fx=generation.SyntheticGenerationTests();self.fx.setUp();self.addCleanup(self.fx.doCleanups)
        self.dev=devices.DeviceMessageTests();self.dev.setUp();self.addCleanup(self.dev.doCleanups)
        self.dev.gate.close();self.connection=self.dev.open_connection();self.session_id=self.fx.session.snapshot().session_id
        self.gate=OfflineMessageGate(self.dev.registry,self.connection,self.session_id);self.addCleanup(self.gate.close)
        self.clock=[100.];self.pub=SyntheticReviewPublisher(self.fx.p,self.fx.i,self.dev.registry,synthetic_mode=True,clock=lambda:self.clock[0])
        self.state_pub=SyntheticSessionStatePublisher(self.fx.session,self.dev.registry,synthetic_mode=True,clock=lambda:self.clock[0])
        self.dispatcher=OfflineControlDispatcher(self.fx.session,self.dev.registry)
        self.worker=APIControlWorker(self.dispatcher,self.gate,publication=self.state_pub,review_publication=self.pub)
        self.addCleanup(self.cleanup)
        self.doc=self.fx.p.put_material('ref',TextFormat.DIRECT,'합성 배터리😀 충전 조건은 30분이다.')
        self.fx.p.select_materials(((self.doc.document_id,self.doc.revision),),user_confirmed=True)
        self.fx.speech('합성 배터리😀 충전 조건을 설명합니다.');self.generate()
    def cleanup(self):
        self.worker.close();self.assertTrue(self.worker.wait_stopped(3));self.pub.close();self.state_pub.close();self.dev.tearDown()
    def until(self,predicate):
        end=time.monotonic()+3
        while time.monotonic()<end:
            if value:=predicate():return value
            time.sleep(.002)
        self.fail('synthetic review API timeout')
    def outcome(self,ticket):return self.until(lambda:self.worker.take(ticket))
    def generate(self,difficulty='hard'):
        self.assertEqual(self.fx.run_command(C(M.PRESENTATION,'배터리',difficulty)).status,'completed');self.draft=self.fx.p.drafts()[-1]
    def interview(self):
        self.fx.seed_interview();self.assertEqual(self.fx.run_command(C(M.INTERVIEW)).status,'completed');return self.fx.i.drafts()[-1]
    def wire(self,sequence=1,topic='question.result',nonce=None):
        return json.dumps(dict(protocol_version=1,type='results.subscribe',connection_id=self.connection.connection_id,session_id=self.session_id,
            request_id=nonce or 'review-'+str(sequence),sequence=sequence,payload=dict(events=[topic]))).encode()
    def control_wire(self,action='session.stop',sequence=2):
        s=self.fx.session.snapshot()
        return json.dumps(dict(protocol_version=1,type='control.command',connection_id=self.connection.connection_id,session_id=self.session_id,
            request_id='control-'+str(sequence),sequence=sequence,payload=dict(action=action,
            expected={k:getattr(s,k) for k in ('config_revision','context_revision','epoch')}))).encode()
    def start(self,*,allow=True):
        if allow:self.pub.allow_bodies(frozenset({T.QUESTION,T.INTERVIEW}),user_confirmed=True)
        self.worker.start();self.assertEqual(self.outcome(self.worker.authorize()).status,'authorized')
    def prepared(self,topic='question.result'):
        self.start();ticket=self.worker.submit(self.wire(topic=topic));self.assertEqual(self.outcome(ticket).status,'completed');return ticket
    def deliver(self):
        self.assertTrue(self.worker.request_review_delivery());self.until(lambda:self.worker.metadata()['review_ready'])
        return self.worker.take_review_delivery()
