"""Synthetic owned files, injected failures and a native Windows sharing holder."""
import ctypes
from ctypes import wintypes
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT/'scripts'))
from bounded_replace import replace_bounded, ReplaceUnavailable, DELAYS


def error(number):
    exc=PermissionError('synthetic private path');exc.winerror=number;return exc


class BoundedReplaceTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory(prefix='bounded-replace-test-',dir=ROOT/'.work')
        self.folder=Path(self.tmp.name).resolve()
        self.addCleanup(self.cleanup)
        self.source=self.folder/'stage.tmp';self.target=self.folder/'ledger.json'
        self.source.write_bytes(b'new synthetic');self.target.write_bytes(b'old synthetic')
        self.now=0.0;self.waits=[]

    def cleanup(self):
        assert self.folder.is_relative_to((ROOT/'.work').resolve())
        self.tmp.cleanup()

    def sleep(self,delay):self.waits.append(delay);self.now+=delay

    def replace(self,**kwargs):
        return replace_bounded(self.source,self.target,clock=lambda:self.now,sleep=self.sleep,**kwargs)

    def test_success_moves_exact_payload_without_delete_or_rewrite(self):
        result=self.replace()
        self.assertEqual((result.attempts,result.wait_seconds),(1,0))
        self.assertFalse(self.source.exists());self.assertEqual(self.target.read_bytes(),b'new synthetic')

    def test_transient_windows_errors_retry_same_staged_payload(self):
        original=Path.replace;calls=[]
        def action(source,target):
            calls.append((source,target))
            if len(calls)<3:raise error(5 if len(calls)==1 else 32)
            return original(source,target)
        with patch.object(Path,'replace',new=action):result=self.replace()
        self.assertEqual(result.attempts,3);self.assertEqual(self.waits,[.01,.02])
        self.assertEqual(self.target.read_bytes(),b'new synthetic')
        self.assertEqual(set(calls),{(self.source,self.target)})

    def test_permanent_failure_has_six_attempts_and_preserves_both_files(self):
        with patch.object(Path,'replace',side_effect=error(5)) as operation:
            with self.assertRaises(ReplaceUnavailable) as raised:self.replace()
        self.assertEqual(raised.exception.code,'retry_limit');self.assertEqual(operation.call_count,6)
        self.assertEqual(self.waits,list(DELAYS));self.assertAlmostEqual(sum(self.waits),.25)
        self.assertEqual(self.source.read_bytes(),b'new synthetic');self.assertEqual(self.target.read_bytes(),b'old synthetic')
        self.assertNotIn('private',str(raised.exception))

    def test_other_native_and_non_windows_permission_errors_never_retry(self):
        for failure in [error(2),error(112),PermissionError('synthetic')]:
            with patch.object(Path,'replace',side_effect=failure) as operation:
                with self.assertRaises(ReplaceUnavailable) as raised:self.replace()
            self.assertEqual(raised.exception.code,'io_error');self.assertEqual(operation.call_count,1)
        self.assertEqual(self.waits,[])

    def test_cancellation_before_attempt_and_during_wait(self):
        with patch.object(Path,'replace',side_effect=error(5)) as operation:
            with self.assertRaises(ReplaceUnavailable) as raised:self.replace(cancelled=lambda:True)
            self.assertEqual(raised.exception.code,'cancelled');self.assertEqual(operation.call_count,0)
            with self.assertRaises(ReplaceUnavailable) as raised:self.replace(cancelled=lambda:bool(self.waits))
            self.assertEqual(raised.exception.code,'cancelled');self.assertEqual(operation.call_count,1)
        self.assertEqual(self.target.read_bytes(),b'old synthetic')

    def test_short_deadline_stops_before_wait_or_second_attempt(self):
        with patch.object(Path,'replace',side_effect=error(5)) as operation:
            with self.assertRaises(ReplaceUnavailable) as raised:self.replace(deadline=.005)
        self.assertEqual(raised.exception.code,'expired');self.assertEqual(operation.call_count,1)
        self.assertEqual(self.waits,[])

    def test_expired_or_invalid_deadline_and_invalid_cancel_denied(self):
        with patch.object(Path,'replace') as operation:
            for deadline in [0,-1,float('nan'),float('inf'),True]:
                with self.assertRaises(ReplaceUnavailable):self.replace(deadline=deadline)
            with self.assertRaises(ReplaceUnavailable):self.replace(cancelled=lambda:1)
        self.assertEqual(operation.call_count,0)

    def test_source_mutation_during_wait_is_not_published(self):
        def sleep(delay):self.sleep(delay);self.source.write_bytes(b'changed staged content')
        with patch.object(Path,'replace',side_effect=error(32)) as operation:
            with self.assertRaises(ReplaceUnavailable) as raised:
                replace_bounded(self.source,self.target,clock=lambda:self.now,sleep=sleep)
        self.assertEqual(raised.exception.code,'source_changed');self.assertEqual(operation.call_count,1)
        self.assertEqual(self.target.read_bytes(),b'old synthetic')

    def test_changed_destination_is_not_overwritten_after_wait(self):
        def sleep(delay):self.sleep(delay);self.target.write_bytes(b'other synthetic writer')
        with patch.object(Path,'replace',side_effect=error(5)) as operation:
            with self.assertRaises(ReplaceUnavailable) as raised:
                replace_bounded(self.source,self.target,clock=lambda:self.now,sleep=sleep)
        self.assertEqual(raised.exception.code,'target_changed');self.assertEqual(operation.call_count,1)
        self.assertEqual(self.target.read_bytes(),b'other synthetic writer')

    def test_missing_source_after_ambiguous_commit_does_not_repeat_operation(self):
        original=Path.replace
        def action(source,target):original(source,target);raise error(5)
        with patch.object(Path,'replace',side_effect=action,autospec=True) as operation:
            with self.assertRaises(ReplaceUnavailable) as raised:self.replace()
        self.assertEqual(raised.exception.code,'source_unavailable');self.assertEqual(operation.call_count,1)
        self.assertEqual(self.target.read_bytes(),b'new synthetic')

    def test_absent_target_can_be_created_but_new_foreign_target_is_rejected(self):
        self.target.unlink();self.assertEqual(self.replace().attempts,1)
        self.source.write_bytes(b'newer');self.target.unlink()
        def sleep(delay):self.sleep(delay);self.target.write_bytes(b'new foreign')
        with patch.object(Path,'replace',side_effect=error(5)):
            with self.assertRaises(ReplaceUnavailable) as raised:
                replace_bounded(self.source,self.target,clock=lambda:self.now,sleep=sleep)
        self.assertEqual(raised.exception.code,'target_changed')

    def test_invalid_same_directory_or_regular_file_shape_is_denied(self):
        for source,target in [(self.source,self.source),(self.source,self.folder/'other'/'x'),(self.folder,self.target)]:
            with self.assertRaises(ReplaceUnavailable):replace_bounded(source,target)
        with self.assertRaises(ReplaceUnavailable):replace_bounded(str(self.source),self.target)

    @unittest.skipUnless(sys.platform=='win32','Windows sharing semantics')
    def test_native_held_reader_release_allows_bounded_retry(self):
        kernel=ctypes.WinDLL('kernel32',use_last_error=True)
        kernel.CreateFileW.argtypes=[wintypes.LPCWSTR,wintypes.DWORD,wintypes.DWORD,wintypes.LPVOID,wintypes.DWORD,wintypes.DWORD,wintypes.HANDLE]
        kernel.CreateFileW.restype=wintypes.HANDLE;kernel.CloseHandle.argtypes=[wintypes.HANDLE]
        handle=kernel.CreateFileW(str(self.target),0x80000000,3,None,3,0x80,None)
        self.assertNotEqual(handle,ctypes.c_void_p(-1).value)
        holder=[handle]
        def release(delay):
            self.sleep(delay)
            if holder[0] is not None:kernel.CloseHandle(holder[0]);holder[0]=None
        try:
            result=replace_bounded(self.source,self.target,clock=lambda:self.now,sleep=release)
            self.assertGreaterEqual(result.attempts,2)
            self.assertLessEqual(result.attempts,6)
            self.assertEqual(self.target.read_bytes(),b'new synthetic')
        finally:
            if holder[0] is not None:kernel.CloseHandle(holder[0])


if __name__=='__main__':unittest.main()
