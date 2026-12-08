"""Native owned process-tree watchdog. Prepared for a future approved metadata runner.

Only a trusted Python host that waits for GO on stdin may be passed here.
This is lifecycle containment, not a security sandbox or execution authorization.
"""
import ctypes,hashlib,os,subprocess,sys,threading,time
from ctypes import wintypes as W
from pathlib import Path
ROOT=Path(__file__).resolve().parents[1]
class OwnedJobError(RuntimeError):pass
class BasicLimit(ctypes.Structure):
 _fields_=[('process_time',ctypes.c_longlong),('job_time',ctypes.c_longlong),('flags',W.DWORD),('min_ws',ctypes.c_size_t),('max_ws',ctypes.c_size_t),('active_limit',W.DWORD),('affinity',ctypes.c_size_t),('priority',W.DWORD),('scheduling',W.DWORD)]
class IOCounters(ctypes.Structure):
 _fields_=[(n,ctypes.c_ulonglong) for n in ('read_ops','write_ops','other_ops','read_bytes','write_bytes','other_bytes')]
class ExtendedLimit(ctypes.Structure):
 _fields_=[('basic',BasicLimit),('io',IOCounters),('process_memory',ctypes.c_size_t),('job_memory',ctypes.c_size_t),('peak_process',ctypes.c_size_t),('peak_job',ctypes.c_size_t)]
class ThreadEntry(ctypes.Structure):
 _fields_=[('size',W.DWORD),('usage',W.DWORD),('tid',W.DWORD),('owner',W.DWORD),('base_priority',W.LONG),('delta_priority',W.LONG),('flags',W.DWORD)]
class Accounting(ctypes.Structure):
 _fields_=[(n,ctypes.c_longlong) for n in ('user','kernel','period_user','period_kernel')]+[(n,W.DWORD) for n in ('page_faults','total','active','terminated')]
def workspace_path(path):
 p=Path(path).resolve();work=(ROOT/'.work').resolve()
 if not work.is_relative_to(ROOT.resolve()) or not p.is_relative_to(work) or p==work:raise OwnedJobError('isolated_workspace_required')
 return p
class WorkspaceLease:
 """Real OS lock, held by one supervisor for the entire ledger/mirror session."""
 def __init__(self,folder):self.folder=workspace_path(folder);self.file=None
 def __enter__(self):
  import msvcrt
  self.folder.mkdir(parents=True,exist_ok=True);path=self.folder/'metadata-owner.lock'
  if not path.resolve().is_relative_to(self.folder):raise OwnedJobError('lease_path_escape')
  f=path.open('a+b')
  try:
   if f.seek(0,2)==0:f.write(b'0');f.flush()
   f.seek(0);msvcrt.locking(f.fileno(),msvcrt.LK_NBLCK,1)
  except Exception:
   f.close();raise OwnedJobError('metadata_workspace_already_owned') from None
  self.file=f;return self
 def __exit__(self,*args):
  import msvcrt
  f=self.file;self.file=None
  if f is not None:
   try:f.seek(0);msvcrt.locking(f.fileno(),msvcrt.LK_UNLCK,1)
   finally:f.close()
class WindowsJob:
 def __init__(self):
  if sys.platform!='win32' or sys.implementation.name!='cpython':raise OwnedJobError('native_cpython_windows_required')
  k=self.k=ctypes.WinDLL('kernel32',use_last_error=True)
  signatures={
   'CreateJobObjectW':([ctypes.c_void_p,W.LPCWSTR],W.HANDLE),
   'SetInformationJobObject':([W.HANDLE,ctypes.c_int,ctypes.c_void_p,W.DWORD],W.BOOL),
   'QueryInformationJobObject':([W.HANDLE,ctypes.c_int,ctypes.c_void_p,W.DWORD,ctypes.c_void_p],W.BOOL),
   'AssignProcessToJobObject':([W.HANDLE,W.HANDLE],W.BOOL),
   'TerminateJobObject':([W.HANDLE,W.UINT],W.BOOL),
   'IsProcessInJob':([W.HANDLE,W.HANDLE,ctypes.POINTER(W.BOOL)],W.BOOL),
   'GetProcessTimes':([W.HANDLE]+[ctypes.POINTER(W.FILETIME)]*4,W.BOOL),
   'QueryFullProcessImageNameW':([W.HANDLE,W.DWORD,W.LPWSTR,ctypes.POINTER(W.DWORD)],W.BOOL),
   'CloseHandle':([W.HANDLE],W.BOOL),
   'CreateToolhelp32Snapshot':([W.DWORD,W.DWORD],W.HANDLE),
   'Thread32First':([W.HANDLE,ctypes.POINTER(ThreadEntry)],W.BOOL),
   'Thread32Next':([W.HANDLE,ctypes.POINTER(ThreadEntry)],W.BOOL),
   'OpenThread':([W.DWORD,W.BOOL,W.DWORD],W.HANDLE),
   'GetProcessIdOfThread':([W.HANDLE],W.DWORD),
   'ResumeThread':([W.HANDLE],W.DWORD)}
  for name,(args,result) in signatures.items():getattr(k,name).argtypes=args;getattr(k,name).restype=result
  self.handle=k.CreateJobObjectW(None,None)
  if not self.handle:raise ctypes.WinError(ctypes.get_last_error())
  try:
   limits=ExtendedLimit();limits.basic.flags=0x2000|0x8;limits.basic.active_limit=8
   self._ok(k.SetInformationJobObject(self.handle,9,ctypes.byref(limits),ctypes.sizeof(limits)))
   observed=ExtendedLimit();self._ok(k.QueryInformationJobObject(self.handle,9,ctypes.byref(observed),ctypes.sizeof(observed),None))
   if observed.basic.flags!=0x2008 or observed.basic.active_limit!=8:raise OwnedJobError('job_limit_mismatch')
  except BaseException:self.close();raise
 def _ok(self,value):
  if not value:raise ctypes.WinError(ctypes.get_last_error())
 def attach(self,process):
  # Retain CPython's actual Popen process HANDLE; never reopen or terminate by PID.
  handle=int(process._handle)
  self._ok(self.k.AssignProcessToJobObject(self.handle,handle));inside=W.BOOL()
  self._ok(self.k.IsProcessInJob(handle,self.handle,ctypes.byref(inside)))
  if not inside.value:raise OwnedJobError('job_assignment_unverified')
  return self.identity(handle,process.pid)
 def resume_primary(self,process):
  # Popen closes the initial thread handle. Reacquire only the unique thread of
  # our still-live suspended root, verify its native owner, then resume it once.
  if process.poll() is not None:raise OwnedJobError('suspended_root_exited')
  snapshot=self.k.CreateToolhelp32Snapshot(4,0)
  if snapshot==ctypes.c_void_p(-1).value:raise ctypes.WinError(ctypes.get_last_error())
  tids=[];entries=0
  try:
   entry=ThreadEntry();entry.size=ctypes.sizeof(entry);ok=self.k.Thread32First(snapshot,ctypes.byref(entry))
   while ok:
    entries+=1
    if entries>100000 or entry.size<16:raise OwnedJobError('thread_snapshot_invalid')
    if entry.owner==process.pid:tids.append(entry.tid)
    entry.size=ctypes.sizeof(entry);ok=self.k.Thread32Next(snapshot,ctypes.byref(entry))
   if ctypes.get_last_error()!=18:raise ctypes.WinError(ctypes.get_last_error())
  finally:self._ok(self.k.CloseHandle(snapshot))
  if len(tids)!=1 or process.poll() is not None:raise OwnedJobError('unique_suspended_primary_thread_required')
  thread=self.k.OpenThread(0x2|0x800,False,tids[0])
  if not thread:raise ctypes.WinError(ctypes.get_last_error())
  try:
   if self.k.GetProcessIdOfThread(thread)!=process.pid or process.poll() is not None:raise OwnedJobError('native_thread_owner_mismatch')
   previous=self.k.ResumeThread(thread)
   if previous!=1:raise OwnedJobError('unexpected_primary_suspend_count')
   return {'thread_id':tids[0],'native_owner_pid':process.pid,'previous_suspend_count':previous}
  finally:self._ok(self.k.CloseHandle(thread))
 def identity(self,handle,pid):
  created,exited,kernel,user=(W.FILETIME() for _ in range(4));image=ctypes.create_unicode_buffer(32768);size=W.DWORD(len(image))
  self._ok(self.k.GetProcessTimes(handle,ctypes.byref(created),ctypes.byref(exited),ctypes.byref(kernel),ctypes.byref(user)))
  self._ok(self.k.QueryFullProcessImageNameW(handle,0,image,ctypes.byref(size)))
  return {'pid':pid,'process_created_100ns':(created.dwHighDateTime<<32)|created.dwLowDateTime,'process_image':image.value}
 def accounting(self):
  row=Accounting();self._ok(self.k.QueryInformationJobObject(self.handle,1,ctypes.byref(row),ctypes.sizeof(row),None))
  return {'total':row.total,'active':row.active,'terminated':row.terminated}
 def terminate(self):self._ok(self.k.TerminateJobObject(self.handle,73))
 def close(self):
  if self.handle:
   handle=self.handle;self.handle=None;self._ok(self.k.CloseHandle(handle))
class Capture:
 def __init__(self,pipe,cap,overflow):
  self.pipe=pipe;self.cap=cap;self.overflow=overflow;self.data=bytearray();self.count=0;self.hash=hashlib.sha256();self.error=None
  self.thread=threading.Thread(target=self._read,name='owned-watchdog-capture',daemon=True)
 def _read(self):
  try:
   while True:
    block=self.pipe.read1(4096)
    if not block:break
    self.count+=len(block);self.hash.update(block);remaining=self.cap-len(self.data)
    if remaining>0:self.data.extend(block[:remaining])
    if self.count>self.cap:self.overflow.set()
  except Exception as e:self.error=type(e).__name__;self.overflow.set()
 def snapshot(self):return {'bytes':self.count,'captured_bytes':len(self.data),'sha256':self.hash.hexdigest(),'text':bytes(self.data).decode('utf-8','replace'),'error':self.error}
def run_gated_host(host,args,folder,*,timeout=45,output_cap=65536,release=True,cancel=None,expected_host_sha256):
 """Create the root suspended; assign its job BEFORE native resume and stdin GO.

Host source hash is pinned by the caller. No Gradle/metadata operation is built in.
The caller must hold WorkspaceLease for a shared ledger session. Test children only
are authorized in the current development phase.
"""
 if type(timeout) not in (int,float) or not 0<timeout<=45 or type(output_cap) is not int or not 0<output_cap<=1048576:raise OwnedJobError('bounded_limits_required')
 folder=workspace_path(folder);host=Path(host).resolve()
 if not host.is_relative_to(ROOT/'scripts') or hashlib.sha256(host.read_bytes()).hexdigest()!=expected_host_sha256:raise OwnedJobError('trusted_host_hash_required')
 python=Path(sys._base_executable).resolve() # Use the existing base interpreter, initially suspended.
 folder.mkdir(parents=True,exist_ok=True)
 env={'SystemRoot':os.environ.get('SystemRoot',r'C:\Windows'),'PATH':str(python.parent),'TMP':str(folder),'TEMP':str(folder)}
 row={'reason':'setup_failed','gate_released':False,'job_assigned':False,'identity':None,'cleanup_verified':False,'job_closed':False,'process_handle_closed':False,'flags':0x2008,'process_limit':8}
 process=None;job=None;captures=[];overflow=threading.Event();start=time.monotonic();retired=None
 try:
  job=WindowsJob()
  process=subprocess.Popen([str(python),'-I','-S','-u',str(host),*args],executable=str(python),cwd=folder,env=env,shell=False,close_fds=True,
   creationflags=subprocess.CREATE_NO_WINDOW|0x4,stdin=subprocess.PIPE,stdout=subprocess.PIPE,stderr=subprocess.PIPE)
  for pipe in (process.stdout,process.stderr):
   capture=Capture(pipe,output_cap,overflow);captures.append(capture);capture.thread.start()
  row['identity']=job.attach(process);row['job_assigned']=True
  if Path(row['identity']['process_image']).resolve()!=python:raise OwnedJobError('direct_interpreter_image_mismatch')
  row['pre_gate_accounting']=job.accounting()
  row['primary_resume']=job.resume_primary(process)
  if release:
   process.stdin.write(b'GO\n');process.stdin.flush();row['gate_released']=True
  process.stdin.close()
  while True:
   code=process.poll();stats=job.accounting()
   if overflow.is_set():row['reason']='output_limit';break
   if cancel is not None and cancel.is_set():row['reason']='cancelled';break
   if code is not None and stats['active']==0:row['reason']='completed' if code==0 else 'host_failed';break
   if time.monotonic()-start>=timeout:row['reason']='deadline';break
   if code is not None:
    if retired is None:retired=time.monotonic()
    elif time.monotonic()-retired>=0.3:row['reason']='descendants_outlived_host';break
   time.sleep(0.01)
 except Exception as e:row.update(error_type=type(e).__name__,error=str(e)[:200])
 finally:
  cleanup_errors=[]
  if process is not None:
   if process.stdin and not process.stdin.closed:process.stdin.close()
   try:
    if job is not None and job.accounting()['active']:job.terminate()
    # If assignment failed, only this retained root handle is terminated. Gate stayed closed.
    if process.poll() is None:process.terminate()
    row['host_exit']=process.wait(timeout=3)
   except Exception as e:cleanup_errors.append('root:'+type(e).__name__)
  if job is not None:
   try:
    end=time.monotonic()+3
    while job.accounting()['active'] and time.monotonic()<end:time.sleep(0.01)
    row['final_accounting']=job.accounting()
   except Exception as e:cleanup_errors.append('accounting:'+type(e).__name__)
  for capture in captures:
   capture.thread.join(timeout=2)
   if capture.thread.is_alive():cleanup_errors.append('capture_thread_still_alive')
   else:capture.pipe.close()
  row['stdout']=captures[0].snapshot() if captures else None;row['stderr']=captures[1].snapshot() if len(captures)>1 else None
  if job is not None:
   try:job.close();row['job_closed']=True
   except Exception as e:cleanup_errors.append('job_close:'+type(e).__name__)
  if process is not None and process.returncode is not None:
   process._handle.Close();row['process_handle_closed']=True
  row['cleanup_errors']=cleanup_errors
  row['cleanup_verified']=(not cleanup_errors and row['process_handle_closed'] and row['job_closed'] and row.get('final_accounting',{}).get('active')==0)
  row['seconds']=round(time.monotonic()-start,4)
 return row
