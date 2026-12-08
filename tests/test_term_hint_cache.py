"""Owned hint worker: synthetic data, bounded pending work, no inference or network."""
import threading
import time
from types import SimpleNamespace as NS
import unittest

from backend.livecue.application.material_hint_worker import MaterialHintWorker
from backend.livecue.application.local_session_runtime import LocalSessionRuntime


class HintCacheTests(unittest.TestCase):
    def make(self, extractor=None):
        r=object.__new__(LocalSessionRuntime)
        r._hint_lock=threading.Lock();r._manual_terms=[]
        r.flow=NS(_selection=(('old',1),))
        def load(selection):
            if selection[0][0]=='bad':raise ValueError('synthetic_stale_revision')
            return ['이전격자' if selection[0][0]=='old' else '새로운격자']
        options=dict(extractor=extractor) if extractor else {}
        r._hint_cache=MaterialHintWorker(load,lambda:r.flow._selection,**options)
        self.addCleanup(lambda:(r._hint_cache.close(),self.assertTrue(r._hint_cache.wait_closed(3))))
        return r

    def until(self,predicate):
        end=time.monotonic()+3
        while time.monotonic()<end:
            if predicate():return
            time.sleep(.005)
        self.fail('synthetic_hint_deadline')

    def test_selection_change_during_extraction_never_publishes_old_result(self):
        entered=threading.Event();release=threading.Event();calls=[]
        def extract(texts,*,cancelled):
            calls.append(texts[0])
            if texts==['이전격자']:
                entered.set()
                if not release.wait(2):raise AssertionError('synthetic_release_timeout')
                self.assertTrue(cancelled())
            return texts[0]
        r=self.make(extract)
        try:
            self.assertIsNone(r._term_hint());self.assertTrue(entered.wait(1))
            for i in range(100):
                r.flow._selection=((str(i),1),);self.assertIsNone(r._term_hint())
        finally:release.set()
        self.until(lambda:r._term_hint()=='새로운격자')
        self.assertEqual(calls,['이전격자','새로운격자'])

    def test_concurrent_reads_extract_once_and_pending_reads_keep_manual_terms(self):
        calls=[];entered=threading.Event();release=threading.Event()
        def extract(texts,*,cancelled):
            calls.append(threading.get_ident());entered.set();release.wait(2);return texts[0]
        r=self.make(extract);self.assertEqual(r.set_manual_terms('API, api'),1)
        try:
            self.assertEqual(r._term_hint(),'API');self.assertTrue(entered.wait(1))
            for _ in range(20):self.assertEqual(r._term_hint(),'API')
        finally:release.set()
        self.until(lambda:r._term_hint()=='API, 이전격자')
        self.assertEqual(len(calls),1);self.assertNotEqual(calls[0],threading.get_ident())
        r.flow._selection=();self.assertEqual(r._term_hint(),'API')

    def test_failed_library_selection_does_not_reuse_previous_hint_or_retry_forever(self):
        r=self.make();r._term_hint();self.until(lambda:r._term_hint()=='이전격자')
        r.flow._selection=(('bad',2),)
        self.assertIsNone(r._term_hint())
        self.until(lambda:r._hint_cache._result[0]==r.flow._selection)
        self.assertIsNone(r._term_hint())

    def test_stop_during_extraction_cancels_discards_and_joins_worker(self):
        entered=threading.Event();exited=threading.Event()
        def extract(texts,*,cancelled):
            entered.set()
            while not cancelled():time.sleep(.001)
            exited.set();return '폐기할격자'
        r=self.make(extract);r._term_hint();self.assertTrue(entered.wait(1))
        r._hint_cache.close();self.assertTrue(r._hint_cache.wait_closed(2))
        self.assertTrue(exited.is_set());self.assertIsNone(r._term_hint())
        self.assertEqual(r._hint_cache._result,(None,None))

    def test_observed_round_trip_cancellation_is_sticky_even_at_publication(self):
        for reply in (None,'취소된격자'):
            entered=threading.Event();check=threading.Event();observed=threading.Event();release=threading.Event();calls=[]
            def extract(texts,*,cancelled):
                calls.append(1)
                if len(calls)==1:
                    entered.set();check.wait(2)
                    self.assertTrue(cancelled());observed.set();release.wait(2)
                    self.assertTrue(cancelled())
                    return reply
                return '새로운격자'
            r=self.make(extract)
            try:
                r._term_hint();self.assertTrue(entered.wait(1))
                r.flow._selection=(('new',1),);check.set();self.assertTrue(observed.wait(1))
                r.flow._selection=(('old',1),);release.set()
                self.until(lambda:r._hint_cache._requested is None)
                self.assertEqual(r._hint_cache._result,(None,None))
                r._term_hint();self.until(lambda:r._term_hint()=='새로운격자')
                self.assertEqual(len(calls),2)
            finally:check.set();release.set()

    def test_explicit_invalidate_retries_once_without_polling_retries(self):
        calls=[];failed=threading.Event()
        def extract(texts,*,cancelled):
            calls.append(1)
            if len(calls)==1:failed.set();raise ValueError('synthetic_failure')
            return '새로운격자'
        r=self.make(extract);r._term_hint();self.assertTrue(failed.wait(1))
        self.until(lambda:r._hint_cache._result[0]==r.flow._selection)
        for _ in range(20):self.assertIsNone(r._term_hint())
        self.assertEqual(len(calls),1)
        r._hint_cache.invalidate();r._term_hint()
        self.until(lambda:r._term_hint()=='새로운격자');self.assertEqual(len(calls),2)

    def test_close_during_blocking_load_times_out_then_joins_without_publication(self):
        r=self.make();entered=threading.Event();release=threading.Event()
        def load(selection):entered.set();release.wait(3);return ['폐기할격자']
        r._hint_cache._load=load
        try:
            r._term_hint();self.assertTrue(entered.wait(1));r._hint_cache.close()
            self.assertFalse(r._hint_cache.wait_closed(.01))
        finally:release.set()
        self.assertTrue(r._hint_cache.wait_closed(2));self.assertIsNone(r._term_hint())

    def test_wait_closed_does_not_join_an_unstarted_thread(self):
        r=self.make();r._hint_cache._thread=threading.Thread(target=lambda:None)
        r._hint_cache.close();self.assertTrue(r._hint_cache.wait_closed(.01))


if __name__=='__main__':unittest.main()
