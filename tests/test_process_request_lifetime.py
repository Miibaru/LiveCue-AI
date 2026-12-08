"""Completed/cancelled request objects must not remain in idle IO threads."""
from concurrent.futures import ThreadPoolExecutor
import gc
import hashlib
import time
import unittest
import weakref
from backend.livecue.workers.synthetic_process import SyntheticProcessWorker,SyntheticOperation
from backend.livecue.workers.process_protocol import ProcessContext
from backend.livecue.workers.grounded_operation import encode_request
from backend.livecue.domain.generation_contract import Request,Source


class ProcessRequestLifetimeTests(unittest.TestCase):
    def test_idle_writer_and_supervisor_release_completed_request(self):
        for operation in (SyntheticOperation.HASH,SyntheticOperation.GROUNDED):
            with self.subTest(operation=operation.value):
                request=Request('request','session',1,1,'presentation','synthetic question',(
                    Source('speech',1,'transcript','segment:s','Synthetic confirmed speech.',final=True),),difficulty='easy')
                context=ProcessContext(hashlib.sha256(b'session').hexdigest(),1,1,1)
                worker=SyntheticProcessWorker(context,synthetic_mode=True,operation=operation)
                try:
                    worker.start(user_confirmed=True);end=time.monotonic()+3
                    while not worker.read().ready and time.monotonic()<end:time.sleep(.005)
                    self.assertTrue(worker.read().ready)
                    payload=encode_request(request) if operation is SyntheticOperation.GROUNDED else b'synthetic-only'
                    worker.submit(hashlib.sha256(b'request').hexdigest(),payload,expected=context,
                                  delay_ms=100,user_confirmed=True)
                    end=time.monotonic()+2
                    while worker.read().active_stage!='started' and time.monotonic()<end:time.sleep(.005)
                    self.assertEqual(worker.read().active_stage,'started')
                    reference=weakref.ref(worker._job)
                    while worker.read().busy and time.monotonic()<end:time.sleep(.005)
                    self.assertFalse(worker.read().busy)
                    self.assertEqual(worker.drain_results()[0].status,'completed')
                    end=time.monotonic()+.3
                    while reference() is not None and time.monotonic()<end:
                        gc.collect();time.sleep(.005)
                    self.assertIsNone(reference(),'idle process IO retained completed request object')
                finally:
                    worker.close()
                    with ThreadPoolExecutor(1) as joiner:self.assertTrue(joiner.submit(worker.wait_stopped,3).result(timeout=4))


if __name__=='__main__':unittest.main()
