"""Grounded response/quote adapter for an explicitly supplied completion port.

No model discovery, launcher, executable, SDK or default transport.
"""
import asyncio,json,re,threading,time
from collections import deque
from .local import LocalProvider
from ..domain.audited_settings import LOCAL_LLM
from .contracts import ProviderInfo,LLMReply,Cancellation,Identity,bounded_text
from .synthetic_grounded import SyntheticGroundedProvider
from .question_prompt import build_grounded,parse_grounded,trivial_utterance,unwrap_grounded
from . import interview_prompt
from .question_prompt import parse_grounded_with_conflict
from ..domain.engines import LLMEngine,LLMSettings
from ..domain.number_guard import grounded as numbers_grounded
from ..domain.number_guard import bounded_quote
from ..workers.local_engine_wire import LocalEngineError
DIFFICULTY_CUES={
    'easy':('무엇','뜻','의미','어떤','개념','정의'),
    'medium':('왜','어떻게','이유','방법','원리'),
    'hard':('만약','한계','다른 방법','비교','반대','가정','위험','대신'),
}
class GroundedTextProvider(LocalProvider):
    engine=LLMEngine.LLAMA_CPP_GEMMA
    def __init__(self,server,*,policy_conflict=False):
        if any(not callable(getattr(server,name,None)) for name in ('prepare','chat','close')):raise ValueError('completion_port_required')
        if type(policy_conflict) is not bool:raise ValueError('invalid_policy_conflict_flag')
        self.policy_conflict=policy_conflict
        self.server=server;self.settings=None;self.hold_request=None;self.last_ms=None
        self._fact_order_requests=deque(maxlen=8)
        self._interview_stats=dict(calls=0,ignored_ids=0,holds=0,json_fallbacks=0,timeout_fallbacks=0)
        self._presentation_stats=dict(model_hold=0,parse_fallback=0,number_guard_hold=0,difficulty_cue_missing=0)
        if policy_conflict:self._presentation_stats.update(policy_conflict_flagged=0,policy_conflict_dropped=0)
    def interview_diagnostics(self):return dict(self._interview_stats)
    def presentation_diagnostics(self):return dict(self._presentation_stats)
    def interview_order_selected(self,request_id):return request_id in self._fact_order_requests
    def _interview(self,data,identity,cancellation):
        rows=interview_prompt.catalog(data);response=json.loads(SyntheticGroundedProvider._render(data))
        chosen=()
        if rows:
            self._interview_stats['calls']+=1
            started=time.perf_counter()
            try:
                text=self.server.chat(interview_prompt.build(data['instruction'],rows,data.get('required_tags',())),cancellation=cancellation,max_tokens=256)
                if cancellation.cancelled:raise LocalEngineError('cancelled')
                self.last_ms=self.server.last_ms
                chosen,ignored=interview_prompt.parse(text,rows);self._interview_stats['ignored_ids']+=ignored
            except (ValueError,TypeError,RecursionError) as error:
                if cancellation.cancelled:raise LocalEngineError('cancelled')
                if isinstance(error,LocalEngineError):
                    if error.code!='local_llm_timeout':raise
                    self._interview_stats['timeout_fallbacks']+=1
                else:self._interview_stats['json_fallbacks']+=1
                self.last_ms=round((time.perf_counter()-started)*1000,2)
                return json.dumps(response,ensure_ascii=False,separators=(',',':'))
            except TimeoutError:
                if cancellation.cancelled:raise LocalEngineError('cancelled')
                self._interview_stats['timeout_fallbacks']+=1
                self.last_ms=round((time.perf_counter()-started)*1000,2)
                return json.dumps(response,ensure_ascii=False,separators=(',',':'))
        selected=interview_prompt.groups(data,chosen) if chosen else None
        if selected is None:
            self._interview_stats['holds']+=1;self.hold_request=identity.request_id
            response.update(decision='clarify',difficulty='none',text='',star=[],limitations=['missing_experience_facts'])
        else:response['star']=selected;self._fact_order_requests.append(identity.request_id)
        return json.dumps(response,ensure_ascii=False,separators=(',',':'))
    def prepare(self,settings=LOCAL_LLM):
        if threading.current_thread() is threading.main_thread():raise LocalEngineError('worker_required')
        self.server.prepare(settings);self.settings=settings
    def generate(self,settings,identity,payload,cancellation):
        if (type(settings) is not LLMSettings or settings!=self.settings or type(identity) is not Identity or type(cancellation) is not Cancellation
                or cancellation.cancelled or not bounded_text(payload,32768)):raise LocalEngineError('llm_unavailable')
        if threading.current_thread() is threading.main_thread():raise LocalEngineError('worker_required')
        self.hold_request=None;data=json.loads(payload)
        if data['mode']=='interview':
            self.last_ms=0.0;raw=self._interview(data,identity,cancellation)
        else:
            speech=[s for s in data['sources'] if s['kind']=='transcript'];refs=[s for s in data['sources'] if s['kind']=='reference']
            if not speech:raise LocalEngineError('insufficient_grounding')
            speech=speech[-3:];refs=refs[:4]
            quotes=[bounded_quote(source['text'],300) for source in speech]
            reference_quotes=[bounded_quote(ref['text'],400) for ref in refs]
            prompt=(build_grounded(data['difficulty'],quotes,reference_quotes,conflict=True) if self.policy_conflict
                    else build_grounded(data['difficulty'],quotes,reference_quotes))
            trivial=all(trivial_utterance(q) for q in quotes)
            text='HOLD' if trivial else self.server.chat(prompt,cancellation=cancellation,max_tokens=256)
            if cancellation.cancelled:raise LocalEngineError('cancelled')
            self.last_ms=0.0 if text=='HOLD' else self.server.last_ms
            response=json.loads(SyntheticGroundedProvider._render(data))
            conflict=None
            try:
                if self.policy_conflict:
                    parsed=parse_grounded_with_conflict(text,len(speech),len(refs))
                    chosen=parsed[:3] if parsed is not None else None
                    conflict=parsed[3] if parsed is not None else None
                    if chosen is not None and conflict is None and 'conflict' in json.loads(unwrap_grounded(text)):
                        self._presentation_stats['policy_conflict_dropped']+=1
                else:chosen=parse_grounded(unwrap_grounded(text),len(speech),len(refs))
            except (ValueError,TypeError,RecursionError):
                chosen=None;self._presentation_stats['parse_fallback']+=1
            else:
                if chosen is None and not trivial:self._presentation_stats['model_hold']+=1
            if chosen is not None and not any(cue in chosen[0] for cue in DIFFICULTY_CUES[data['difficulty']]):
                self._presentation_stats['difficulty_cue_missing']+=1
            if chosen is not None and not numbers_grounded(chosen[0],
                    [quotes[n-1] for n in chosen[1]]+[reference_quotes[n-1] for n in chosen[2]]):
                chosen=None;self._presentation_stats['number_guard_hold']+=1
            if chosen is None:
                self.hold_request=identity.request_id
                response.update(decision='hold',difficulty='none',text='',transcript_evidence=[],reference_evidence=[],star=[],limitations=['insufficient_grounding'])
            else:
                question,tids,sids=chosen
                def evidence(source,limit):return {k:source[k] for k in ('source_id','revision','locator')}|{'quote':bounded_quote(source['text'],limit)}
                response.update(text=question,transcript_evidence=[evidence(speech[n-1],300) for n in tids],
                    reference_evidence=[evidence(refs[n-1],400) for n in sids],limitations=[] if sids else ['related_reference_missing'])
                if conflict is not None:
                    response.update(contract_version=3,possible_policy_conflict=True)
                    self._presentation_stats['policy_conflict_flagged']+=1
            raw=json.dumps(response,ensure_ascii=False,separators=(',',':'))
        return LLMReply(ProviderInfo(settings.provider,settings.model,settings.revision,settings.device,actual_device=settings.device,simulated=False),raw)
    def close(self):self.settings=None;self._fact_order_requests.clear();return self.server.close()
