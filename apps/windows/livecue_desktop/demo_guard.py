"""One fixed simulation child admission; no general subprocess permission."""
import os
from pathlib import Path
import re
import subprocess
import sys
from threading import current_thread


def command_text(command):
    # Windows audits the command line string. POSIX (cloud tests only) audits the
    # argument list; join it only when every part is unambiguous without quoting.
    if (os.name!='nt' and type(command) is list and command
            and all(type(part) is str and part and not any(c.isspace() or c=='"' for c in part) for part in command)):
        return subprocess.list2cmdline(command)
    return command


class DemoGuard:
    def __init__(self,*,process_mode=False,stt_mode=False):
        self.process_mode=process_mode is True;self.stt_mode=stt_mode is True;self.launches=0;self.stt_launches=0;self.attempts=[]
        self.root=Path(__file__).resolve().parents[3]
        self.executable=str(Path(sys._base_executable).resolve())
        self.environment={'SystemRoot':os.environ.get('SystemRoot',r'C:\Windows'),'PATH':str(Path(self.executable).parent)}
        self.prefix=[self.executable,'-I','-B','-S','-X','utf8',str(self.root/'backend/livecue/workers/synthetic_child.py'),'--instance']

    def __call__(self,event,args):
        if not (event.startswith('socket.') or event in ('subprocess.Popen','os.system','os.startfile')):return
        if event=='subprocess.Popen' and self.process_mode and self.launches==0 and current_thread().name=='LiveCueSyntheticProcess':
            executable,command,cwd,environment=args;command=command_text(command)
            pattern=re.escape(subprocess.list2cmdline(self.prefix))+r' [0-9a-f]{32} --fault none --operation grounded'
            if (executable==self.executable and type(command) is str and re.fullmatch(pattern,command)
                    and cwd==str(self.root) and type(environment) is dict and environment==self.environment):
                self.launches+=1;return
        if event=='subprocess.Popen' and self.stt_mode and self.stt_launches==0 and current_thread().name=='persistent-stt-owner':
            executable,command,cwd,environment=args;command=command_text(command)
            folder=Path(cwd).resolve();work=(self.root/'.work').resolve()
            fixed=[self.executable,'-I','-S','-B','-u',str(self.root/'scripts/stt_persistent_child.py'),'transcribe']
            expected={'SystemRoot':os.environ.get('SystemRoot',r'C:\Windows'),'TMP':str(folder),'TEMP':str(folder)}
            if (executable==self.executable and command==subprocess.list2cmdline(fixed)
                    and folder.parent==work and folder.name.startswith('stt-stream-owned-') and folder.is_dir()
                    and type(environment) is dict and environment==expected):
                self.stt_launches+=1;return
        self.attempts.append(event)
        raise RuntimeError('synthetic_demo_access_denied')
