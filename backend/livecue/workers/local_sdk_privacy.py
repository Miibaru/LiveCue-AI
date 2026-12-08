"""Use OpenVINO's bundled fallback by denying its optional telemetry import.

Process-local only: never read or change the user's telemetry consent file.
The audit guard allows local hostname metadata, never socket creation or DNS.
"""
import importlib.abc,sys

def no_external_io(event,args):
    # platform.uname(), used by sounddevice on import, queries the local hostname.
    # This OS metadata query does not resolve names or create/connect a socket.
    if event=='socket.gethostname':return
    if event.startswith(('socket.','subprocess.','os.spawn','os.exec')) or event in ('os.system','os.startfile'):
        # OSError-compatible refusal lets libraries use their native OS fallback
        # when optional command-line version probes are denied.
        raise PermissionError('external_io_disabled')

class OptionalTelemetryBlocker(importlib.abc.MetaPathFinder):
    def find_spec(self,fullname,path=None,target=None):
        if fullname=='openvino_telemetry' or fullname.startswith('openvino_telemetry.'):
            raise ModuleNotFoundError('optional_telemetry_disabled',name=fullname)
        return None
def install_private_sdk_imports():
    if any(k=='openvino_telemetry' or k.startswith('openvino_telemetry.') for k in sys.modules):raise RuntimeError('telemetry_already_imported')
    if not any(isinstance(f,OptionalTelemetryBlocker) for f in sys.meta_path):sys.meta_path.insert(0,OptionalTelemetryBlocker())
