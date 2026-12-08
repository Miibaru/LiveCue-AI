"""Synthetic final STT, no model/microphone/socket or persistent evidence."""
import base64,threading,time,unittest
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import patch
from backend.livecue.application.live_question_candidates import LiveQuestionCandidates
from backend.livecue.application.engine_session import EngineSession,SimulationRegistry
from backend.livecue.providers.contracts import TranscriptEvent


class LiveCandidateTests(unittest.TestCase):
    def setUp(self):
        self.session=EngineSession('synthetic-candidates',SimulationRegistry());self.addCleanup(self.session.stop)
        self.state=LiveQuestionCandidates(self.session);self.state.set_mode(True)
        self.pool=ThreadPoolExecutor(1);self.addCleanup(self.pool.shutdown)
        guard=patch('socket.socket',side_effect=AssertionError('no_socket'));guard.start();self.addCleanup(guard.stop)
    def observe(self,*events):self.pool.submit(self.state.observe,events,self.session.snapshot()).result(2)
    def event(self,text,segment='synthetic'):return TranscriptEvent(segment,1,text)
    def test_question_and_request_but_not_statement_or_short_acknowledgement(self):
        for index,text in enumerate(('어떤 방법을 사용했나요?','프로젝트 경험을 설명해 주세요.')):
            self.observe(self.event(text,'question-'+str(index)));self.assertEqual(self.state.read().candidate.text,text)
        self.state.set_mode(False);self.state.set_mode(True)
        for index,text in enumerate(('합성 프로젝트를 진행했습니다.','네','알겠습니다.')):
            self.observe(self.event(text,'statement-'+str(index)));self.assertIsNone(self.state.read())
    def test_latest_replaces_and_ignored_text_is_not_proposed_again_in_same_session(self):
        first=self.event('프로젝트의 목적은 무엇인가요?','one');second=self.event('어떤 방법을 사용했나요?','two')
        self.observe(first);old=self.state.read();self.observe(first,second)
        self.assertEqual(self.state.read().candidate.segment_id,'two')
        with self.assertRaises(ValueError):self.state.take(old)
        self.state.take(self.state.read(),ignore=True);self.state.set_mode(False);self.state.set_mode(True)
        self.observe(self.event(second.text,'three'));self.assertIsNone(self.state.read())
        self.assertEqual(len(self.state._ignored),1);self.assertTrue(all(type(d) is bytes and len(d)==32 for d in self.state._ignored))
    def test_mode_change_and_stop_discard_candidate_and_presentation_never_calls_detector(self):
        self.observe(self.event('어떤 방법을 사용했나요?'));self.assertIsNotNone(self.state.read())
        self.state.set_mode(False);self.assertIsNone(self.state.read())
        with patch('backend.livecue.application.live_question_candidates.detect_final_question') as detector:
            self.observe(self.event('어떤 결과가 있었나요?','other'));detector.assert_not_called()
        self.state.set_mode(True);self.observe(self.event('무엇을 배웠나요?','third'));self.session.stop()
        self.assertIsNone(self.state.read());self.assertFalse(self.state._ignored)
    def test_stale_snapshot_and_removed_source_cannot_be_adopted(self):
        e=self.event('어떤 방법을 사용했나요?');self.observe(e);old=self.state.read()
        self.session.update_context(expected_revision=self.session.snapshot().context_revision)
        with self.assertRaises(ValueError):self.state.take(old)
        self.observe(e);self.assertIsNotNone(self.state.read());self.observe();self.assertIsNone(self.state.read())
    def test_detection_requires_worker_and_ignored_capacity_fails_closed(self):
        with self.assertRaises(ValueError):self.state.observe((),self.session.snapshot())
        self.state.MAX_IGNORED=1;self.observe(self.event('어떤 방법을 사용했나요?'))
        self.state.take(self.state.read(),ignore=True);self.observe(self.event('다른 결과는 무엇인가요?','next'))
        self.assertIsNone(self.state.read())
