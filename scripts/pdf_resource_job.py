"""Separate PDF job resource profile; no changes to pinned Android runner.

Resource containment only, not filesystem/network security isolation. A future
PDF supervisor must assign a suspended owned root before its first instruction.
"""
import ctypes
if __package__:
    from .windows_owned_job import WindowsJob,ExtendedLimit,OwnedJobError
else:
    from windows_owned_job import WindowsJob,ExtendedLimit,OwnedJobError


class WindowsPdfJob(WindowsJob):
    def __init__(self,*,memory_bytes=512*1024*1024):
        if type(memory_bytes) is not int or memory_bytes not in (128*1024*1024,512*1024*1024):
            raise OwnedJobError('fixed_pdf_memory_profile_required')
        super().__init__()
        try:
            limits=ExtendedLimit();limits.basic.flags=0x2308;limits.basic.active_limit=1
            limits.process_memory=memory_bytes;limits.job_memory=memory_bytes
            self._ok(self.k.SetInformationJobObject(self.handle,9,ctypes.byref(limits),ctypes.sizeof(limits)))
            observed=self.resource_limits()
            if observed!={'flags':0x2308,'active_process_limit':1,'process_memory_bytes':memory_bytes,'job_memory_bytes':memory_bytes}:
                raise OwnedJobError('pdf_resource_limits_unverified')
        except BaseException:self.close();raise

    def resource_limits(self):
        row=ExtendedLimit()
        self._ok(self.k.QueryInformationJobObject(self.handle,9,ctypes.byref(row),ctypes.sizeof(row),None))
        return {'flags':row.basic.flags,'active_process_limit':row.basic.active_limit,
            'process_memory_bytes':row.process_memory,'job_memory_bytes':row.job_memory}
