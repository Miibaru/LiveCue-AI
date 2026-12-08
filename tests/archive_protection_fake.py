"""Test-only memory mapping, NOT cryptography; never imported by the backend."""

from uuid import uuid4

from backend.livecue.security.windows_protection import ProtectionUnavailable


def fake_protection_type():
    mapping={}
    class FakeProtection:
        def protect(self,value,*,purpose=b'backup-default'):
            key=b'SYNTHETIC-NOT-CRYPTO-'+uuid4().hex.encode()
            mapping[(purpose,key)]=value
            return key
        def unprotect(self,value,*,purpose=b'backup-default'):
            try:return mapping[(purpose,value)]
            except KeyError:raise ProtectionUnavailable('synthetic-protection-denied') from None
    return FakeProtection
