"""Offline policy churn and notice recovery; synthetic stores/providers only."""
import time,unittest
from concurrent.futures import ThreadPoolExecutor
from threading import Event
from unittest.mock import patch
from backend.livecue.application.groq_session import GroqSession,_Pending,CONSENT_EXPIRED
from backend.livecue.application.groq_usage import UsageLimitReached
from backend.livecue.security.policy import Consent,CostPermission,BillingEvidence,PolicyDenied,CallIntent,ALL_TEXT
from backend.livecue.providers.contracts import Identity,Cancellation
from test_groq_session import FakeStore,SYNTHETIC_KEY


class GroqReapplyTests(unittest.TestCase):
    def setUp(self):
        self.now=[1000.]
        self.access=GroqSession(store=FakeStore(),clock=lambda:self.now[0])
        self.addCleanup(self.access.close)
        self.access.register_key(SYNTHETIC_KEY)
        self.enable()
    def enable(self):
        self.access.enable(user_confirmed=True,free_confirmed=True,zdr_confirmed=True)
    def test_two_thousand_reapplications_remain_bounded_and_all_types_revoked(self):
        access=self.access;old=access.authorization('llm')
        scope=access.policy._records[(Consent,old.consent_id)].scope
        stale=CallIntent(scope,Identity(scope.session_id,scope.config_revision,1,1,'stale'),ALL_TEXT,old)
        with patch('socket.socket',side_effect=AssertionError('no network')):
            for _ in range(2000):
                self.enable()
                self.assertEqual(len(access.policy._records),6)
                self.assertLessEqual(len(access.policy._revoked),access.policy.MAX_RECORDS)
                self.assertLessEqual(len(access.policy._revoked_order),access.policy.MAX_RECORDS)
            self.enable();self.assertTrue(access.view().ready)
            with self.assertRaises(PolicyDenied):
                access.policy.reserve(stale,Cancellation(time.monotonic()+5,time.monotonic))
        current=access.authorization('llm');access.revoke()
        self.assertEqual(len(access.policy._records),0)
        for kind,record_id in ((Consent,current.consent_id),(CostPermission,current.cost_id),(BillingEvidence,current.billing_id)):
            self.assertIn((kind,record_id),access.policy._revoked)
        for kind,record_id in ((Consent,old.consent_id),(CostPermission,old.cost_id),(BillingEvidence,old.billing_id),
                (Consent,current.consent_id),(CostPermission,current.cost_id),(BillingEvidence,current.billing_id)):
            self.assertNotIn((kind,record_id),access.policy._records)
    def test_partial_install_failure_is_reclaimed_and_retry_works(self):
        access=self.access;install=access.policy.install
        for fail_at,after in ((n,after) for n in range(1,7) for after in (False,True)):
            count=[0]
            def failing(record):
                count[0]+=1
                if count[0]==fail_at and not after:raise ValueError('synthetic install failure')
                install(record)
                if count[0]==fail_at:raise ValueError('synthetic install failure')
            with patch.object(access.policy,'install',side_effect=failing):
                with self.assertRaises(ValueError):self.enable()
            self.assertEqual(len(access.policy._records),0)
            self.assertFalse(access.view().ready)
            with self.assertRaises(PolicyDenied):access.authorization('llm')
            self.enable();self.assertTrue(access.view().ready)
    def test_success_clears_only_limit_notices_and_preserves_expiration(self):
        access=self.access
        class Provider:
            last_code=None
            def generate(self):return object()
        provider=Provider()
        def call():return _Pending(access,provider,'generate',()).finish()
        call();self.assertEqual(access.view().notice,'')
        for code in ('tpm','token_limit_hold','request_too_large'):
            provider.last_code=code;call();self.assertTrue(access.view().notice)
            provider.last_code=None;call();self.assertEqual(access.view().notice,'')
        with patch.object(provider,'generate',side_effect=UsageLimitReached('rpd',2000)):
            with self.assertRaises(UsageLimitReached):call()
        self.assertIn('무료 한도',access.view().notice)
        call();self.assertEqual(access.view().notice,'')
        access.notice='별도 오류 안내';call();self.assertEqual(access.notice,'별도 오류 안내')
        # A late success or limit exception must not overwrite expiration.
        def expire():
            self.now[0]=2800.;access.view();return object()
        provider.generate=expire;call();self.assertEqual(access.notice,CONSENT_EXPIRED)
        self.enable()
        def expire_and_limit():
            self.now[0]=4600.;access.view();raise UsageLimitReached('tpm',5000)
        provider.generate=expire_and_limit
        with self.assertRaises(UsageLimitReached):call()
        self.assertEqual(access.notice,CONSENT_EXPIRED)
    def test_success_preserves_notice_replaced_after_limit(self):
        access=self.access
        class Provider:
            last_code='tpm'
            def generate(self):return object()
        provider=Provider()
        with patch('socket.socket',side_effect=AssertionError('no network')):
            _Pending(access,provider,'generate',()).finish()
            self.assertTrue(access.notice);self.assertEqual(access._limit_notice,access.notice)
            replacement='키 설정을 다시 확인해 주세요'
            access.notice=replacement;provider.last_code=None
            _Pending(access,provider,'generate',()).finish()
            self.assertEqual(access.view().notice,replacement)
            self.assertIsNone(access._limit_notice)
    def test_late_limit_result_keeps_expiration_notice(self):
        access=self.access
        for outcome in ('tpm','UsageLimitReached'):
            with self.subTest(outcome=outcome),patch('socket.socket',side_effect=AssertionError('no network')):
                self.enable();entered=Event();release=Event()
                class Provider:
                    last_code=None
                    def generate(self):
                        entered.set()
                        if not release.wait(3):raise AssertionError('synthetic release timeout')
                        if outcome=='UsageLimitReached':raise UsageLimitReached('tpm',5000)
                        self.last_code='tpm';return object()
                with ThreadPoolExecutor(1) as pool:
                    future=pool.submit(_Pending(access,Provider(),'generate',()).finish)
                    try:
                        self.assertTrue(entered.wait(2));self.assertEqual(access._active,1)
                        self.now[0]=access._expires
                        view=access.view()
                        self.assertTrue(view.consent_expired);self.assertFalse(view.ready)
                        self.assertEqual(view.notice,CONSENT_EXPIRED)
                    finally:release.set()
                    if outcome=='UsageLimitReached':
                        with self.assertRaises(UsageLimitReached):future.result(2)
                    else:future.result(2)
                self.assertEqual(access._active,0)
                self.assertEqual(access.view().notice,CONSENT_EXPIRED)


if __name__=='__main__':unittest.main()
