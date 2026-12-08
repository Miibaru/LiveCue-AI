from datetime import datetime,timezone,timedelta
from pathlib import Path
import sys
import unittest

sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'scripts'))
from windows_process_identity import guardian_matches_status


class GuardianIdentityTests(unittest.TestCase):
    def setUp(self):
        self.now=datetime(2026,10,17,13,0,tzinfo=timezone.utc)
        self.status=dict(pid=123,process_created_100ns=123456,process_image='C:/synthetic/python.exe',active=True,
            released=False,display_required=True,state='active',requested_flags=0x80000003,last_native_refresh_utc=self.now.isoformat())
        self.identity=dict(pid=123,process_created_100ns=123456,process_image='C:/synthetic/python.exe',running=True)
    def check(self,status=None,identity=None):
        return guardian_matches_status(self.status if status is None else status,now=self.now,
            reader=lambda pid:self.identity if identity is None else identity)
    def test_current_exact_process_is_verified(self):self.assertTrue(self.check())
    def test_reused_pid_with_another_image_is_not_verified(self):
        self.assertFalse(self.check(identity={**self.identity,'process_created_100ns':999999,'process_image':'C:/Windows/backgroundTaskHost.exe'}))
    def test_reused_pid_same_python_image_new_creation_is_not_verified(self):
        self.assertFalse(self.check(identity={**self.identity,'process_created_100ns':999999}))
    def test_exited_process_and_incorrect_pid_are_not_verified(self):
        self.assertFalse(self.check(identity={**self.identity,'running':False}));self.assertFalse(self.check(identity={**self.identity,'pid':456}))
    def test_stale_and_future_refreshes_are_not_verified(self):
        for age in (46,-1):
            self.assertFalse(self.check(status={**self.status,'last_native_refresh_utc':(self.now-timedelta(seconds=age)).isoformat()}))
    def test_missing_identity_legacy_status_is_not_verified(self):
        status=dict(self.status);del status['process_created_100ns'];self.assertFalse(self.check(status=status))
    def test_inactive_released_or_incomplete_request_is_not_verified(self):
        for changes in ({'active':False},{'released':True},{'display_required':False},{'requested_flags':0x80000001},{'pid':True}):
            self.assertFalse(self.check(status={**self.status,**changes}))
    def test_unavailable_process_query_is_not_verified(self):
        def failed(pid):raise OSError('synthetic inaccessible process')
        self.assertFalse(guardian_matches_status(self.status,now=self.now,reader=failed))
    def test_malformed_refresh_timezone_and_fields_are_not_verified(self):
        for changes in ({'last_native_refresh_utc':'bad'},{'last_native_refresh_utc':'2026-10-17T13:00:00'},
                        {'process_created_100ns':True},{'process_image':''}):
            self.assertFalse(self.check(status={**self.status,**changes}))


if __name__=='__main__':unittest.main()
