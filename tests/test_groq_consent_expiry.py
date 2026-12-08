from backend.livecue.application.audio_source import FakeAudioSource
"""Fake wall-clock boundaries and offscreen expiry, no real key/mic/model."""
from concurrent.futures import ThreadPoolExecutor
import os,time,unittest
from unittest.mock import Mock
os.environ['QT_QPA_PLATFORM']='offscreen'
from PySide6.QtWidgets import QApplication
from PySide6.QtCore import QCoreApplication,QEvent
from apps.windows.livecue_desktop.provider_composition import compose
from apps.windows.livecue_desktop.groq_window import GroqWindow
from backend.livecue.application.groq_session import GroqSession,CONSENT_EXPIRED,START_GRANT_SECONDS
from backend.livecue.providers.contracts import Identity,AudioSegment
from backend.livecue.providers.groq_llm import GroqLLMProvider
from backend.livecue.providers.groq_http import GroqHTTP
from backend.livecue.security.policy import PolicyDenied
from test_groq_session import FakeStore,SYNTHETIC_KEY
import test_groq_session as session_fixture
import test_groq_llm as fixture


class ConsentExpiryTests(unittest.TestCase):
    def make(self,**kwargs):
        self.now=[1000.];access=GroqSession(store=FakeStore(),clock=lambda:self.now[0],**kwargs)
        self.addCleanup(access.close);access.register_key(SYNTHETIC_KEY)
        access.enable(user_confirmed=True,free_confirmed=True,zdr_confirmed=True);access.session.resume();return access
    def test_five_minute_and_expiry_boundaries_do_not_extend_consent(self):
        access=self.make();self.now[0]=2499.99
        self.assertEqual(access.view().consent_seconds_remaining,301)
        self.now[0]=2500.;self.assertEqual(access.view().consent_seconds_remaining,300)
        self.now[0]=2799.99;self.assertTrue(access.view().ready)
        cleanup=Mock();access._cleanup.append(cleanup);self.now[0]=2800.
        view=access.view();self.assertFalse(view.ready);self.assertFalse(view.cloud_transfer)
        self.assertTrue(view.consent_expired);self.assertEqual(view.notice,CONSENT_EXPIRED)
        with self.assertRaises(PolicyDenied):access.authorization('llm')
        access.view();cleanup.assert_called_once_with()
        access.enable(user_confirmed=True,free_confirmed=True,zdr_confirmed=True)
        self.assertFalse(access.view().consent_expired);self.assertTrue(access.view().ready)
        self.assertEqual(access.view().consent_seconds_remaining,1800);self.assertTrue(access.session.snapshot().paused)
    def test_expiry_cancels_pending_audio_and_running_request(self):
        with fixture.fixture.fake_server([(200,{},fixture.completion(fixture.QUESTION),.3)]) as (url,requests):
            access=self.make(llm=GroqLLMProvider(transport=GroqHTTP(url)))
            state,payload=session_fixture.GroqSessionTests.payload(self,access)
            identity=Identity(state.session_id,state.config_revision,state.context_revision,state.epoch,'audio-1')
            access.audio.start(identity);access.audio.put(AudioSegment('audio',0,bytes(3200)),identity)
            auth=access.authorization('llm');generation_cancel=Mock();access._cleanup.append(generation_cancel)
            with ThreadPoolExecutor(1) as pool:
                pending=pool.submit(access.session.generate,'request-1',payload,snapshot=state,authorization=auth)
                deadline=time.monotonic()+2
                while not requests and time.monotonic()<deadline:time.sleep(.005)
                self.assertEqual(len(requests),1);self.now[0]=2800.;access.view()
                result=pending.result(3)
            self.assertEqual(result.status,'discarded');self.assertIsNone(result.output)
            self.assertEqual(access.audio.pending,0);generation_cancel.assert_called_once_with()
            self.assertIsNone(access.llm.transport._connection)


class ConsentExpiryQtTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):cls.app=QApplication.instance() or QApplication([])
    def setUp(self):
        self.now=[1000.];self.controller,self.access=compose(store=FakeStore(),clock=lambda:self.now[0])
        self.controller.start();self.window=GroqWindow(self.controller,self.access,dictation_source_factory=FakeAudioSource);self.addCleanup(self.cleanup)
        self.access.register_key(SYNTHETIC_KEY)
    def cleanup(self):
        self.access.close()
        with ThreadPoolExecutor(1) as pool:self.assertTrue(pool.submit(self.controller.wait_stopped,3).result(4))
        self.window._timer.stop();self.window._focus_reveal_timer.stop();self.window.deleteLater()
        QCoreApplication.sendPostedEvents(None,QEvent.Type.DeferredDelete)
    def test_start_is_consent_with_one_long_grant_and_restart_after_expiry(self):
        # 2026-11-05 user decision: no consent panel. Start grants transfer once for 12 hours;
        # it is never renewed mid-session because re-enabling would revoke in-flight requests.
        w=self.window;self.assertFalse(self.access.view().ready);self.assertFalse(hasattr(w,'consent_time_label'))
        until=lambda p:[w.refresh() for _ in range(200) if not p()]
        until(lambda:w.start_button.isEnabled() or w.resume_button.isEnabled())
        (w.start_button if w.start_button.isEnabled() else w.resume_button).click()
        self.assertTrue(self.access.view().ready)
        self.assertEqual(self.access.view().consent_seconds_remaining,START_GRANT_SECONDS)
        self.access.start_by_user(user_started=True)
        self.assertEqual(self.access.view().consent_seconds_remaining,START_GRANT_SECONDS)
        self.now[0]=1000.+START_GRANT_SECONDS;w.refresh();self.assertEqual(w.cloud_label.text(),CONSENT_EXPIRED)
        self.assertFalse(self.access.view().ready)
        with self.assertRaises(Exception):self.access.start_by_user()
        self.access.start_by_user(user_started=True);w.refresh()
        self.assertTrue(self.access.view().ready);self.assertNotIn('끝났어요',w.cloud_label.text())

if __name__=='__main__':unittest.main()
