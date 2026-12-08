"""Real Windows synthetic owned children, no pypdf or PDF input."""
import hashlib,json,os
from pathlib import Path
import sys,tempfile,threading,unittest
from unittest.mock import patch
ROOT=Path(__file__).resolve().parents[1];sys.path.insert(0,str(ROOT/'scripts'))
import windows_owned_job as owned
from pdf_resource_job import WindowsPdfJob


@unittest.skipUnless(os.name=='nt','Native Windows resource profile')
class PdfResourceJobTests(unittest.TestCase):
    def run_case(self,mode,*,timeout=3,cancel=None,cap=4096):
        host=ROOT/'scripts/pdf_resource_probe_child.py'
        with tempfile.TemporaryDirectory(prefix='pdf-resource-',dir=ROOT/'.work') as temp:
            self.assertEqual(Path(temp).resolve().parent,(ROOT/'.work').resolve())
            observed=[]
            class Job(WindowsPdfJob):
                def __init__(self):super().__init__(memory_bytes=128*1024*1024);observed.append(self.resource_limits())
            with patch.object(owned,'WindowsJob',Job):
                result=owned.run_gated_host(host,[mode],Path(temp),timeout=timeout,output_cap=cap,cancel=cancel,
                    expected_host_sha256=hashlib.sha256(host.read_bytes()).hexdigest())
        self.assertTrue(result['job_assigned']);self.assertTrue(result['cleanup_verified'],result)
        self.assertEqual(result['final_accounting']['active'],0)
        self.assertEqual(observed,[{'flags':0x2308,'active_process_limit':1,'process_memory_bytes':128*1024*1024,'job_memory_bytes':128*1024*1024}])
        return result
    def test_exact_native_production_512mib_limits_and_strict_profiles(self):
        job=WindowsPdfJob()
        try:self.assertEqual(job.resource_limits()['job_memory_bytes'],512*1024*1024)
        finally:job.close()
        for size in (True,0,127,1024*1024*1024):
            with self.assertRaises(owned.OwnedJobError):WindowsPdfJob(memory_bytes=size)
    def test_small_child_completes_and_native_job_is_empty(self):
        r=self.run_case('small');self.assertEqual(r['reason'],'completed');self.assertEqual(json.loads(r['stdout']['text'])['bytes'],1024*1024)
    def test_oversized_allocation_fails_inside_native_limit(self):
        r=self.run_case('memory');self.assertEqual(r['reason'],'completed');self.assertEqual(json.loads(r['stdout']['text'])['status'],'memory_denied')
    def test_stalled_child_deadline_terminates_owned_process(self):
        r=self.run_case('stall',timeout=.25);self.assertEqual(r['reason'],'deadline');self.assertLess(r['seconds'],3)
    def test_stalled_child_cancellation_terminates_owned_process(self):
        cancel=threading.Event();timer=threading.Timer(.2,cancel.set);timer.start()
        try:r=self.run_case('stall',cancel=cancel);self.assertEqual(r['reason'],'cancelled')
        finally:timer.cancel();timer.join()
    def test_flood_captures_only_bounded_prefix_and_stops(self):
        r=self.run_case('flood');self.assertEqual(r['reason'],'output_limit');self.assertLessEqual(r['stdout']['captured_bytes'],4096)
