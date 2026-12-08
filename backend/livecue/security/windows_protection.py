"""Current-user Windows DPAPI for bounded local blobs. No key export or UI.

Mutable native buffers are cleared; Python immutable copies cannot be promised
to be securely erased. Machine-wide protection and plaintext fallback are absent.
"""

import ctypes
import os

MAX_BLOB = 12 * 1024 * 1024
UI_FORBIDDEN = 1
PURPOSE = b'LiveCueAI.session-backup.v1'


class ProtectionUnavailable(Exception):pass


class _Blob(ctypes.Structure):
    _fields_ = [('length', ctypes.c_uint32), ('data', ctypes.POINTER(ctypes.c_ubyte))]


class CurrentUserProtection:
    def __init__(self):
        if os.name != 'nt':raise ProtectionUnavailable('windows_protection_unavailable')
        try:
            api = ctypes.WinDLL('crypt32', use_last_error=True)
            kernel = ctypes.WinDLL('kernel32', use_last_error=True)
            self._protect = api.CryptProtectData;self._unprotect = api.CryptUnprotectData
            self._protect.argtypes = [ctypes.POINTER(_Blob), ctypes.c_wchar_p, ctypes.POINTER(_Blob), ctypes.c_void_p, ctypes.c_void_p, ctypes.c_uint32, ctypes.POINTER(_Blob)]
            self._unprotect.argtypes = [ctypes.POINTER(_Blob), ctypes.c_void_p, ctypes.POINTER(_Blob), ctypes.c_void_p, ctypes.c_void_p, ctypes.c_uint32, ctypes.POINTER(_Blob)]
            self._protect.restype = self._unprotect.restype = ctypes.c_int
            self._free = kernel.LocalFree;self._free.argtypes = [ctypes.c_void_p];self._free.restype = ctypes.c_void_p
        except Exception:raise ProtectionUnavailable('windows_protection_unavailable') from None

    def _apply(self, value, *, decrypt, purpose):
        if type(value) is not bytes or not 0 < len(value) <= MAX_BLOB:
            raise ProtectionUnavailable('invalid_protected_blob')
        if type(purpose) is not bytes or not 0 < len(purpose) <= 128:
            raise ProtectionUnavailable('invalid_protection_purpose')
        data = ctypes.create_string_buffer(value)
        entropy = ctypes.create_string_buffer(purpose)
        source = _Blob(len(value), ctypes.cast(data, ctypes.POINTER(ctypes.c_ubyte)))
        extra = _Blob(len(purpose), ctypes.cast(entropy, ctypes.POINTER(ctypes.c_ubyte)))
        result = _Blob()
        try:
            method = self._unprotect if decrypt else self._protect
            if not method(ctypes.byref(source), None, ctypes.byref(extra), None, None, UI_FORBIDDEN, ctypes.byref(result)):
                raise ProtectionUnavailable('protected_blob_unavailable')
            if not 0 < result.length <= MAX_BLOB or not result.data:
                raise ProtectionUnavailable('protected_blob_unavailable')
            return ctypes.string_at(result.data, result.length)
        except Exception:raise ProtectionUnavailable('protected_blob_unavailable') from None
        finally:
            ctypes.memset(data, 0, ctypes.sizeof(data));ctypes.memset(entropy, 0, ctypes.sizeof(entropy))
            if result.data:
                if result.length <= MAX_BLOB:ctypes.memset(result.data, 0, result.length)
                self._free(result.data)

    def protect(self, plaintext, *, purpose=PURPOSE):
        return self._apply(plaintext, decrypt=False, purpose=purpose)

    def unprotect(self, ciphertext, *, purpose=PURPOSE):
        return self._apply(ciphertext, decrypt=True, purpose=purpose)
