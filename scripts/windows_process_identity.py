"""Read-only native process identity; a PID alone can refer to a reused process."""
import ctypes
from ctypes import wintypes
from datetime import datetime,timezone


def process_identity(pid):
    if type(pid) is not int or not 1<=pid<=2**32-1:raise ValueError('Invalid process identifier')
    kernel=ctypes.WinDLL('kernel32',use_last_error=True)
    kernel.OpenProcess.argtypes=[wintypes.DWORD,wintypes.BOOL,wintypes.DWORD];kernel.OpenProcess.restype=wintypes.HANDLE
    kernel.GetProcessTimes.argtypes=[wintypes.HANDLE]+[ctypes.POINTER(wintypes.FILETIME)]*4
    kernel.GetExitCodeProcess.argtypes=[wintypes.HANDLE,ctypes.POINTER(wintypes.DWORD)]
    kernel.QueryFullProcessImageNameW.argtypes=[wintypes.HANDLE,wintypes.DWORD,wintypes.LPWSTR,ctypes.POINTER(wintypes.DWORD)]
    kernel.CloseHandle.argtypes=[wintypes.HANDLE]
    handle=kernel.OpenProcess(0x1000,False,pid)
    if not handle:raise OSError('Process identity unavailable')
    try:
        created,exited,system,user=(wintypes.FILETIME() for _ in range(4));code=wintypes.DWORD()
        image=ctypes.create_unicode_buffer(32768);size=wintypes.DWORD(len(image))
        if (not kernel.GetProcessTimes(handle,ctypes.byref(created),ctypes.byref(exited),ctypes.byref(system),ctypes.byref(user))
                or not kernel.GetExitCodeProcess(handle,ctypes.byref(code))
                or not kernel.QueryFullProcessImageNameW(handle,0,image,ctypes.byref(size))):
            raise OSError('Process identity unavailable')
        return dict(pid=pid,process_created_100ns=(created.dwHighDateTime<<32)|created.dwLowDateTime,
            process_image=image.value,running=code.value==259)
    finally:kernel.CloseHandle(handle)


def guardian_matches_status(status,*,now=None,reader=process_identity):
    """Fresh request report AND exact live identity. Failure means unverified."""
    try:
        if (type(status) is not dict or status.get('active') is not True or status.get('released') is not False
                or status.get('display_required') is not True or status.get('state')!='active'
                or type(status.get('pid')) is not int or type(status.get('process_created_100ns')) is not int
                or status['process_created_100ns']<=0 or type(status.get('process_image')) is not str
                or not status['process_image'] or type(status.get('requested_flags')) is not int
                or status['requested_flags']!=0x80000003):return False
        refreshed=datetime.fromisoformat(status['last_native_refresh_utc'])
        if refreshed.tzinfo is None:return False
        age=((now or datetime.now(timezone.utc))-refreshed).total_seconds()
        if not 0<=age<=45:return False
        identity=reader(status['pid'])
        return (identity['running'] is True and identity['pid']==status['pid']
            and identity['process_created_100ns']==status['process_created_100ns']
            and identity['process_image'].casefold()==status['process_image'].casefold())
    except Exception:return False
