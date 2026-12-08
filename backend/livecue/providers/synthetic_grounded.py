"""Deterministic local simulation only; no model/SDK, IO, history or network."""
import json
from ..domain.engines import LLMEngine,LLMSettings
from .contracts import Cancellation,Identity,LLMReply,ProviderInfo,bounded_text


class SyntheticGroundedProvider:
    simulated=True
    engine=LLMEngine.LLAMA_CPP_GEMMA
    def __init__(self):self.calls=0

    @staticmethod
    def _render(data):
        response={k:data[k] for k in ('contract_version','request_id','session_id','config_revision','context_revision','mode')}
        if data['mode']=='presentation':
            speech=[s for s in data['sources'] if s['kind']=='transcript']
            refs=[s for s in data['sources'] if s['kind']=='reference']
            def evidence(source):
                return {k:source[k] for k in ('source_id','revision','locator')}|{'quote':source['text'].strip()[:400]}
            questions={'easy':'합성 예시: 발언에서 확인할 핵심 개념은 무엇인가요?',
                'medium':'합성 예시: 발언의 조건을 다른 상황에 어떻게 적용할 수 있나요?',
                'hard':'합성 예시: 발언의 가정과 한계 또는 반례는 무엇인가요?'}
            response.update(decision='question',difficulty=data['difficulty'],text=questions[data['difficulty']],
                transcript_evidence=[evidence(speech[0])],reference_evidence=[evidence(refs[0])] if refs else [],
                star=[],limitations=[] if refs else ['related_reference_missing'])
        elif data['mode']=='interview':
            groups=[];order={'situation':0,'task':1,'action':2,'result':3}
            for source in data['sources']:
                # Keep an action even when it was registered after eight other
                # facts. Remaining choices are explicit excerpts, no new facts.
                chosen=sorted(source['facts'],key=lambda f:f['section']!='action')[:8]
                chosen=sorted(chosen,key=lambda f:order[f['section']])
                groups.append({'experience_id':source['source_id'],'revision':source['revision'],
                    'items':[{'section':f['section'],'fact_id':f['fact_id']} for f in chosen]})
            response.update(decision='direction',difficulty='none',text='',transcript_evidence=[],reference_evidence=[],
                star=groups,limitations=[])
        else:raise ValueError('Unsupported synthetic mode')
        return json.dumps(response,ensure_ascii=False,allow_nan=False,separators=(',',':'))

    def generate(self,settings,identity,payload,cancellation):
        try:
            if (type(settings) is not LLMSettings or settings.provider is not self.engine or
                    type(identity) is not Identity or type(cancellation) is not Cancellation or cancellation.cancelled or
                    not bounded_text(payload,32768) or len(payload.encode('utf-8'))>32768):raise ValueError()
            self.calls+=1
            raw=self._render(json.loads(payload))
            if cancellation.cancelled or not bounded_text(raw,16384):raise ValueError()
            return LLMReply(ProviderInfo(settings.provider,settings.model,settings.revision,settings.device,
                actual_device='simulated',simulated=True),raw)
        except Exception:raise ValueError('synthetic_generation_unavailable') from None
