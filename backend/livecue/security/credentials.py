"""User-triggered Windows Credential Manager operations; no plaintext fallback."""
import ctypes,os,re
from ctypes import wintypes as w

TARGET='LiveCueAI/groq/v1'


class CredentialError(ValueError):pass


class Secret:
    __slots__=('_value',)
    def __init__(self,value):
        if type(value) is not str or not re.fullmatch(r'[A-Za-z0-9_-]{12,512}',value):
            raise CredentialError('invalid_credential')
        self._value=value
    def __repr__(self):return 'Secret(<redacted>)'
    __str__=__repr__
    @property
    def masked(self):return '••••'+self._value[-4:]


class _Credential(ctypes.Structure):
    _fields_=[('Flags',w.DWORD),('Type',w.DWORD),('TargetName',w.LPWSTR),('Comment',w.LPWSTR),
              ('LastWritten',w.FILETIME),('CredentialBlobSize',w.DWORD),('CredentialBlob',ctypes.POINTER(ctypes.c_ubyte)),
              ('Persist',w.DWORD),('AttributeCount',w.DWORD),('Attributes',ctypes.c_void_p),
              ('TargetAlias',w.LPWSTR),('UserName',w.LPWSTR)]


class WindowsCredentialStore:
    """Construction does not read a key. All native errors become fixed codes."""
    def __repr__(self):return 'WindowsCredentialStore()'
    def _api(self):
        try:
            if os.name!='nt':raise ValueError()
            api=ctypes.WinDLL('advapi32',use_last_error=True)
            api.CredWriteW.argtypes=[ctypes.POINTER(_Credential),w.DWORD];api.CredWriteW.restype=w.BOOL
            api.CredReadW.argtypes=[w.LPCWSTR,w.DWORD,w.DWORD,ctypes.POINTER(ctypes.POINTER(_Credential))];api.CredReadW.restype=w.BOOL
            api.CredDeleteW.argtypes=[w.LPCWSTR,w.DWORD,w.DWORD];api.CredDeleteW.restype=w.BOOL
            api.CredFree.argtypes=[ctypes.c_void_p];api.CredFree.restype=None
            return api
        except Exception:raise CredentialError('credential_store_unavailable') from None
    def save(self,secret):
        if type(secret) is not Secret:raise CredentialError('invalid_credential')
        data=ctypes.create_string_buffer(secret._value.encode('ascii'))
        try:
            row=_Credential(Type=1,TargetName=TARGET,CredentialBlobSize=len(secret._value),
                            CredentialBlob=ctypes.cast(data,ctypes.POINTER(ctypes.c_ubyte)),Persist=2,UserName='LiveCueAI')
            if not self._api().CredWriteW(ctypes.byref(row),0):raise ValueError()
        except Exception:raise CredentialError('credential_write_failed') from None
        finally:ctypes.memset(data,0,ctypes.sizeof(data))
    def load(self):
        pointer=ctypes.POINTER(_Credential)();api=self._api()
        try:
            if not api.CredReadW(TARGET,1,0,ctypes.byref(pointer)):
                if ctypes.get_last_error()==1168:return None
                raise ValueError()
            row=pointer.contents
            if not 12<=row.CredentialBlobSize<=512 or not row.CredentialBlob:raise ValueError()
            return Secret(ctypes.string_at(row.CredentialBlob,row.CredentialBlobSize).decode('ascii'))
        except Exception:raise CredentialError('credential_read_failed') from None
        finally:
            if pointer:
                if pointer.contents.CredentialBlob and pointer.contents.CredentialBlobSize<=512:
                    ctypes.memset(pointer.contents.CredentialBlob,0,pointer.contents.CredentialBlobSize)
                api.CredFree(pointer)
    def delete(self):
        try:
            if not self._api().CredDeleteW(TARGET,1,0) and ctypes.get_last_error()!=1168:raise ValueError()
        except Exception:raise CredentialError('credential_delete_failed') from None
