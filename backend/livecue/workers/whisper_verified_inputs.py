"""Read-only bounded input verification for a future owned CPU loader host.

Trusted frozen descriptors only, never wire/model paths. Does not import the SDK,
activate a model, authorize execution or prove atomic protection against concurrent
file replacement. Native process/deadline/source binding is a separate step.
"""
import base64,csv,hashlib,io,os,sys,threading
from dataclasses import dataclass,field,replace
from pathlib import Path,PurePosixPath
from .whisper_sdk_loader import WhisperLoadPlan
MAX_FILE=256*1024*1024
MAX_TOTAL=768*1024*1024
MAX_ROWS=5000
MAX_RECORD=1024*1024
class WhisperInputsDenied(ValueError):
    def __init__(self):super().__init__('whisper_inputs_unverified')

@dataclass(frozen=True)
class InputPin:
    name:str
    size:int
    sha256:str
    def __post_init__(self):
        if (type(self.name) is not str or not self.name or len(self.name)>512 or '\\' in self.name
                or PurePosixPath(self.name).is_absolute() or '..' in PurePosixPath(self.name).parts or ':' in self.name
                or str(PurePosixPath(self.name))!=self.name or self.name=='.'
                or any(p.endswith(('.', ' ')) for p in PurePosixPath(self.name).parts)
                or any(ord(c)<32 or ord(c)==127 for c in self.name) or type(self.size) is not int or not 0<=self.size<=MAX_FILE or type(self.sha256) is not str
                or len(self.sha256)!=64 or any(c not in '0123456789abcdef' for c in self.sha256)):
            raise WhisperInputsDenied()

@dataclass(frozen=True)
class PinnedWhisperInputs:
    plan:WhisperLoadPlan=field(repr=False)
    venv_root:str=field(repr=False)
    model_files:tuple[InputPin,...]=field(repr=False)
    runtime_records:tuple[InputPin,...]=field(repr=False)
    def __post_init__(self):
        if (type(self.plan) is not WhisperLoadPlan or type(self.venv_root) is not str or not Path(self.venv_root).is_absolute()
                or len(self.venv_root)>1024 or self.venv_root.startswith(('\\\\','//')) or any(ord(c)<32 for c in self.venv_root)
                or '..' in Path(self.venv_root).parts or type(self.model_files) is not tuple or not 1<=len(self.model_files)<=32
                or type(self.runtime_records) is not tuple or not 1<=len(self.runtime_records)<=8):raise WhisperInputsDenied()
        self.plan.__post_init__()
        for pins in (self.model_files,self.runtime_records):
            if len({p.name for p in pins if type(p) is InputPin})!=len(pins):raise WhisperInputsDenied()
            for p in pins:
                if type(p) is not InputPin:raise WhisperInputsDenied()
                p.__post_init__()
        if any('/' in p.name for p in self.model_files):raise WhisperInputsDenied()
        if any(not p.name.endswith('.dist-info/RECORD') for p in self.runtime_records):raise WhisperInputsDenied()

class PinnedWhisperVerifier:
    def __init__(self,spec,*,cancelled):
        if type(spec) is not PinnedWhisperInputs or not callable(cancelled):raise WhisperInputsDenied()
        spec.__post_init__();self._spec=replace(spec,plan=replace(spec.plan),model_files=tuple(replace(p) for p in spec.model_files),runtime_records=tuple(replace(p) for p in spec.runtime_records))
        self._binding=spec.plan.binding_sha256;self._cancelled=cancelled;self._bytes=0;self._stats=None;self._call_lock=threading.Lock()
    def _check(self):
        try:value=self._cancelled()
        except Exception:raise WhisperInputsDenied() from None
        if type(value) is not bool or value:raise WhisperInputsDenied()
    def _file(self,path,root,expected_size,expected_hash,*,capture=False):
        self._check()
        if (type(expected_size) is not int or not 0<=expected_size<=MAX_FILE
                or self._bytes+expected_size>MAX_TOTAL or capture and expected_size>MAX_RECORD):raise WhisperInputsDenied()
        if path.is_symlink():raise WhisperInputsDenied()
        resolved=path.resolve(strict=True)
        if not resolved.is_relative_to(root) or not resolved.is_file():raise WhisperInputsDenied()
        if resolved.stat().st_size!=expected_size:raise WhisperInputsDenied()
        count=0;digest=hashlib.sha256();chunks=[]
        with resolved.open('rb') as stream:
            before=os.fstat(stream.fileno())
            if before.st_size!=expected_size:raise WhisperInputsDenied()
            # At most one extra byte detects growth; never read a whole excess block.
            while block:=stream.read(min(1024*1024,expected_size-count+1,MAX_TOTAL-self._bytes+1)):
                self._check();count+=len(block);self._bytes+=len(block)
                if count>expected_size or self._bytes>MAX_TOTAL:raise WhisperInputsDenied()
                digest.update(block)
                if capture:chunks.append(block)
            after=os.fstat(stream.fileno())
            if (before.st_dev,before.st_ino,before.st_size,before.st_mtime_ns,before.st_ctime_ns)!=(after.st_dev,after.st_ino,after.st_size,after.st_mtime_ns,after.st_ctime_ns):raise WhisperInputsDenied()
        self._check()
        if count!=expected_size or digest.hexdigest()!=expected_hash:raise WhisperInputsDenied()
        return b''.join(chunks) if capture else count
    def __call__(self,plan):
        if not self._call_lock.acquire(blocking=False):raise WhisperInputsDenied()
        try:return self._verify(plan)
        finally:self._call_lock.release()
    def _verify(self,plan):
        self._stats=None
        if threading.current_thread() is threading.main_thread() or type(plan) is not WhisperLoadPlan:raise WhisperInputsDenied()
        try:
            import asyncio
            try:asyncio.get_running_loop()
            except RuntimeError:pass
            else:raise WhisperInputsDenied()
            self._spec.__post_init__();plan.__post_init__()
            if plan.binding_sha256!=self._binding or self._spec.plan.binding_sha256!=self._binding:raise WhisperInputsDenied()
            self._bytes=0;self._stats=None;self._check();model=Path(plan.model_directory).resolve(strict=True);venv=Path(self._spec.venv_root).resolve(strict=True);site=venv/'Lib/site-packages'
            for pin in self._spec.model_files:self._file(model/pin.name,model,pin.size,pin.sha256)
            rows=verified=unhashed=0;seen=set()
            for pin in self._spec.runtime_records:
                raw=self._file(site/pin.name,venv,pin.size,pin.sha256,capture=True)
                for row in csv.reader(io.StringIO(raw.decode('utf-8',errors='strict')),strict=True):
                    self._check();rows+=1
                    if rows>MAX_ROWS or len(row)!=3 or not row[0] or len(row[0])>1024:raise WhisperInputsDenied()
                    name,hash_value,size=row
                    member=site.joinpath(*PurePosixPath(name).parts)
                    if ('\\' in name or ':' in name or PurePosixPath(name).is_absolute()
                            or any(ord(c)<32 or ord(c)==127 for c in name)) :raise WhisperInputsDenied()
                    canonical=member.resolve(strict=False)
                    if not canonical.is_relative_to(venv):raise WhisperInputsDenied()
                    if canonical in seen:raise WhisperInputsDenied()
                    seen.add(canonical)
                    if not hash_value:
                        if size:raise WhisperInputsDenied()
                        unhashed+=1;continue
                    if not hash_value.startswith('sha256=') or not size.isascii() or not size.isdecimal() or len(size)>12:raise WhisperInputsDenied()
                    encoded=hash_value[7:]
                    if len(encoded)!=43 or any(c not in 'ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-_' for c in encoded):raise WhisperInputsDenied()
                    decoded=base64.urlsafe_b64decode(encoded+'=')
                    if base64.urlsafe_b64encode(decoded).rstrip(b'=').decode('ascii')!=encoded:raise WhisperInputsDenied()
                    expected=decoded.hex()
                    self._file(member,venv,int(size),expected);verified+=1
            self._stats=dict(model_files=len(self._spec.model_files),runtime_hashed_files=verified,runtime_unhashed_not_verified=unhashed,record_rows=rows,bytes_read=self._bytes)
            return True
        except Exception:raise WhisperInputsDenied() from None
    @property
    def stats(self):return None if self._stats is None else dict(self._stats)
