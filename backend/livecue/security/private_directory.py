"""New Windows directory with protected DACL; no existing-directory repair.

Only current user, LocalSystem and Builtin Administrators receive full access.
No SID/account is returned in diagnostics. This does not defend against those
trusted principals, offline disk access, or a malicious same-user process.
"""

import ctypes
import os
from pathlib import Path
import re
import stat


class PrivateDirectoryUnavailable(Exception):pass


class _SecurityAttributes(ctypes.Structure):
    _fields_=[('size',ctypes.c_uint32),('descriptor',ctypes.c_void_p),('inherit',ctypes.c_int)]


class _SidAttributes(ctypes.Structure):
    _fields_=[('sid',ctypes.c_void_p),('attributes',ctypes.c_uint32)]


class _FileInfo(ctypes.Structure):
    _fields_=[('attributes',ctypes.c_uint32),('times',ctypes.c_uint32*6),('volume',ctypes.c_uint32),
              ('size_high',ctypes.c_uint32),('size_low',ctypes.c_uint32),('links',ctypes.c_uint32),
              ('index_high',ctypes.c_uint32),('index_low',ctypes.c_uint32)]


class _AclSize(ctypes.Structure):
    _fields_=[('count',ctypes.c_uint32),('used',ctypes.c_uint32),('free',ctypes.c_uint32)]


class WindowsDirectorySecurity:
    def __init__(self):
        if os.name!='nt':raise PrivateDirectoryUnavailable('windows_private_directory_unavailable')
        try:
            self.k=ctypes.WinDLL('kernel32',use_last_error=True);self.a=ctypes.WinDLL('advapi32',use_last_error=True)
            ptr=ctypes.c_void_p;pp=ctypes.POINTER(ptr);u=ctypes.c_uint32
            bindings=[(self.k.GetCurrentProcess,[],ptr),(self.k.CloseHandle,[ptr],ctypes.c_int),
                (self.k.LocalFree,[ptr],ptr),
                (self.a.OpenProcessToken,[ptr,u,pp],ctypes.c_int),
                (self.a.GetTokenInformation,[ptr,u,ptr,u,ctypes.POINTER(u)],ctypes.c_int),
                (self.a.ConvertSidToStringSidW,[ptr,pp],ctypes.c_int),
                (self.a.ConvertStringSecurityDescriptorToSecurityDescriptorW,[ctypes.c_wchar_p,u,pp,ctypes.POINTER(u)],ctypes.c_int),
                (self.k.CreateDirectoryW,[ctypes.c_wchar_p,ctypes.POINTER(_SecurityAttributes)],ctypes.c_int),
                (self.k.CreateFileW,[ctypes.c_wchar_p,u,u,ptr,u,u,ptr],ptr),
                (self.k.GetFileInformationByHandle,[ptr,ctypes.POINTER(_FileInfo)],ctypes.c_int),
                (self.a.GetSecurityInfo,[ptr,u,u,pp,pp,pp,pp,pp],u),
                (self.a.GetSecurityDescriptorControl,[ptr,ctypes.POINTER(ctypes.c_uint16),ctypes.POINTER(u)],ctypes.c_int),
                (self.a.GetAclInformation,[ptr,ptr,u,u],ctypes.c_int),
                (self.a.GetAce,[ptr,u,pp],ctypes.c_int)]
            for method,args,result in bindings:method.argtypes=args;method.restype=result
            self._user_sid=self._current_sid()
        except Exception:raise PrivateDirectoryUnavailable('windows_private_directory_unavailable') from None

    def _sid_text(self,sid):
        text=ctypes.c_void_p()
        try:
            if not self.a.ConvertSidToStringSidW(sid,ctypes.byref(text)):raise ValueError()
            return ctypes.wstring_at(text)
        finally:
            if text:self.k.LocalFree(text)

    def _current_sid(self):
        token=ctypes.c_void_p();needed=ctypes.c_uint32()
        try:
            if not self.a.OpenProcessToken(self.k.GetCurrentProcess(),8,ctypes.byref(token)):raise ValueError()
            self.a.GetTokenInformation(token,1,None,0,ctypes.byref(needed))
            if not 0<needed.value<=65536:raise ValueError()
            value=ctypes.create_string_buffer(needed.value)
            if not self.a.GetTokenInformation(token,1,value,needed.value,ctypes.byref(needed)):raise ValueError()
            return self._sid_text(ctypes.cast(value,ctypes.POINTER(_SidAttributes)).contents.sid)
        finally:
            if token:self.k.CloseHandle(token)

    def create(self,path):
        descriptor=ctypes.c_void_p()
        try:
            sddl=f'D:P(A;OICI;FA;;;{self._user_sid})(A;OICI;FA;;;SY)(A;OICI;FA;;;BA)'
            if not self.a.ConvertStringSecurityDescriptorToSecurityDescriptorW(sddl,1,ctypes.byref(descriptor),None):raise ValueError()
            attributes=_SecurityAttributes(ctypes.sizeof(_SecurityAttributes),descriptor,0)
            if not self.k.CreateDirectoryW(str(path),ctypes.byref(attributes)):
                if ctypes.get_last_error()==183:raise FileExistsError('Target exists')
                raise OSError('Private directory creation failed')
        finally:
            if descriptor:self.k.LocalFree(descriptor)

    def open(self,path):
        # No DELETE sharing: hold the namespace stable while this workspace lives.
        # Include FILE_READ_DATA / FILE_LIST_DIRECTORY. Metadata-only handles
        # do not reliably enforce the intended delete-sharing constraint.
        handle=self.k.CreateFileW(str(path),0x20081,3,None,3,0x02000000|0x00200000,None)
        if handle in (None,ctypes.c_void_p(-1).value):raise OSError('Private object unavailable')
        return handle

    def inspect(self,handle,*,directory):
        owner=ctypes.c_void_p();acl=ctypes.c_void_p();descriptor=ctypes.c_void_p()
        try:
            info=_FileInfo()
            if not self.k.GetFileInformationByHandle(handle,ctypes.byref(info)) or info.attributes&0x400:raise ValueError()
            if directory != bool(info.attributes&0x10) or not directory and info.links!=1:raise ValueError()
            if self.a.GetSecurityInfo(handle,1,5,ctypes.byref(owner),None,ctypes.byref(acl),None,ctypes.byref(descriptor)) or not acl:raise ValueError()
            control=ctypes.c_uint16();revision=ctypes.c_uint32();size=_AclSize()
            if not self.a.GetSecurityDescriptorControl(descriptor,ctypes.byref(control),ctypes.byref(revision)):raise ValueError()
            if directory and not control.value&0x1000:raise ValueError('Unprotected directory DACL')
            expected={self._user_sid,'S-1-5-18','S-1-5-32-544'}
            if self._sid_text(owner) not in expected:raise ValueError('Unexpected owner')
            if not self.a.GetAclInformation(acl,ctypes.byref(size),ctypes.sizeof(size),2) or size.count!=len(expected):raise ValueError()
            seen=set();roles=[]
            for index in range(size.count):
                ace=ctypes.c_void_p()
                if not self.a.GetAce(acl,index,ctypes.byref(ace)):raise ValueError()
                head=ctypes.string_at(ace,8);kind,flags=head[0],head[1];mask=int.from_bytes(head[4:8],'little')
                if kind!=0 or mask!=0x1F01FF or flags&8:raise ValueError('Unexpected ACE type/mask')
                if directory and (flags&3!=3 or flags&16):raise ValueError('Unexpected root inheritance')
                sid=self._sid_text(ace.value+8)
                if sid not in expected or sid in seen:raise ValueError('Unexpected principal')
                seen.add(sid);roles.append('current_user' if sid==self._user_sid else 'system' if sid=='S-1-5-18' else 'administrators')
            if seen!=expected:raise ValueError()
            return {'verified':True,'roles':sorted(roles),'allow_rules':len(seen),'unexpected_allow_rules':0,
                    'inheritance_blocked':bool(control.value&0x1000),'reparse_point':False,
                    'owner_in_allowed_set':True,'inspection_handle_denies_delete_sharing':True}
        except Exception:raise PrivateDirectoryUnavailable('private_object_acl_unverified') from None
        finally:
            if descriptor:self.k.LocalFree(descriptor)

    def close(self,handle):
        if not self.k.CloseHandle(handle):raise PrivateDirectoryUnavailable('private_directory_handle_close_failed')


def _component(name,*,file=False):
    pattern=r'[A-Za-z0-9][A-Za-z0-9_.-]{0,63}' if file else r'[A-Za-z0-9][A-Za-z0-9_-]{0,63}'
    if (type(name) is not str or not re.fullmatch(pattern,name) or '..' in name or name.endswith('.')
            or name.split('.')[0].upper() in {'CON','PRN','AUX','NUL',*(f'COM{i}' for i in range(1,10)),*(f'LPT{i}' for i in range(1,10))}):
        raise PrivateDirectoryUnavailable('invalid_private_path_component')


def _safe_parent(parent):
    raw=Path(parent)
    if not raw.is_absolute() or '..' in raw.parts or str(raw).startswith('\\\\'):raise PrivateDirectoryUnavailable('explicit_local_parent_required')
    for part in [raw,*raw.parents]:
        info=part.lstat()
        if not stat.S_ISDIR(info.st_mode) or getattr(info,'st_file_attributes',0)&0x400:raise PrivateDirectoryUnavailable('reparse_parent_rejected')
    return raw


class PrivateDirectory:
    def __init__(self,path,api,handle,audit):
        self.path=path;self._api=api;self._handle=handle;self.audit=audit

    @classmethod
    def create(cls,parent,name,*,user_confirmed=False,_api=None):
        if user_confirmed is not True:raise PrivateDirectoryUnavailable('private_directory_requires_user_action')
        _component(name);handle=None
        try:
            parent=_safe_parent(parent);path=parent/name
            if path.exists() or path.is_symlink():raise FileExistsError()
            api=_api if _api is not None else WindowsDirectorySecurity()
            api.create(path) # Atomic create with DACL; no mkdir + later permission repair.
            handle=api.open(path);audit=api.inspect(handle,directory=True)
            if audit.get('verified') is not True or audit.get('unexpected_allow_rules')!=0:
                raise PrivateDirectoryUnavailable('private_directory_unverified')
            return cls(path,api,handle,audit)
        except Exception:
            if handle is not None:api.close(handle)
            # Never remove/repair existing paths. An empty newly-created directory
            # may remain on verification failure; no sensitive content was written.
            raise PrivateDirectoryUnavailable('private_directory_create_or_verify_failed') from None

    @classmethod
    def open_existing(cls,parent,name,*,user_confirmed=False,_api=None):
        """Verify/hold an explicitly selected existing root; never repair ACLs."""
        if user_confirmed is not True:raise PrivateDirectoryUnavailable('private_directory_requires_user_action')
        _component(name);handle=None
        try:
            parent=_safe_parent(parent);path=_safe_parent(parent/name)
            api=_api if _api is not None else WindowsDirectorySecurity()
            handle=api.open(path);audit=api.inspect(handle,directory=True)
            if audit.get('verified') is not True or audit.get('unexpected_allow_rules')!=0:
                raise PrivateDirectoryUnavailable('private_directory_unverified')
            return cls(path,api,handle,audit)
        except Exception:
            if handle is not None:api.close(handle)
            raise PrivateDirectoryUnavailable('private_directory_open_or_verify_failed') from None

    def file_path(self,name):
        if self._handle is None:raise PrivateDirectoryUnavailable('private_directory_closed')
        _component(name,file=True)
        self._api.inspect(self._handle,directory=True)
        path=self.path/name
        if path.exists() or path.is_symlink():
            info=path.lstat()
            if not stat.S_ISREG(info.st_mode) or getattr(info,'st_file_attributes',0)&0x400 or info.st_nlink!=1:
                raise PrivateDirectoryUnavailable('unsafe_private_child')
            self.inspect_file(name)
        return path

    def inspect_file(self,name):
        if self._handle is None:raise PrivateDirectoryUnavailable('private_directory_closed')
        _component(name,file=True);handle=None
        try:
            handle=self._api.open(self.path/name)
            return self._api.inspect(handle,directory=False)
        except Exception:raise PrivateDirectoryUnavailable('private_file_acl_unverified') from None
        finally:
            if handle is not None:self._api.close(handle)

    def close(self):
        if self._handle is not None:
            handle=self._handle;self._handle=None;self._api.close(handle)
