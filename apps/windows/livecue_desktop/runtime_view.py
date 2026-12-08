"""Plain runtime registration text from immutable provenance and UI status cache."""
from backend.livecue.application.runtime_catalog import RuntimeMode,RuntimeProvenance
from backend.livecue.application.desktop_status import SessionPhase
from backend.livecue.application.desktop_controller import WorkerPhase

def validate_provenance(values):
    if values is None:return
    if type(values) is not tuple or len(values)!=2:raise ValueError('Bounded runtime display required')
    for kind,value in zip(('stt','llm'),values):
        if value is not None and (type(value) is not RuntimeProvenance or value.kind!=kind
                or value.mode is not RuntimeMode.SIMULATION or value.simulated is not True or value.actual_device!='simulated'):
            raise ValueError('Only explicit simulation display metadata is supported')

def runtime_text(values,view,*,closing=False):
    validate_provenance(values)
    if values is None:return ''
    status=view.status
    if closing or status.stop_requested or status.phase is SessionPhase.CLOSED or view.worker_phase is WorkerPhase.EXITED:
        return '실행 구성 종료 · 실제 AI 미연결'
    if not status.fresh or view.worker_phase is not WorkerPhase.RUNNING or view.error_code:
        return '실행 구성 확인 전 · 실제 AI 미연결'
    labels=[]
    for kind,value in zip(('stt','llm'),values):
        setting=getattr(status,'configured_'+kind)
        if value is None:state='미연결'
        elif (value.session_id,value.provider,value.model,value.revision,value.configured_device)!=(
                status.stop_expected.session_id,setting.provider.value,setting.model,setting.revision,setting.device):state='설정과 등록 불일치'
        else:state='합성 등록'
        labels.append(kind.upper()+': '+state)
    return ' · '.join(labels)+' · 실제 AI 아님'
