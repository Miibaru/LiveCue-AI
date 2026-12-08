"""In-memory response fixture for the 5D.2 probe/tests, never a real model."""

import json

from backend.livecue.domain.engines import LLMEngine
from backend.livecue.providers.fakes import FakeLLMProvider


class SyntheticPresentationProvider(FakeLLMProvider):
    def __init__(self,engine=LLMEngine.LLAMA_CPP_GEMMA):
        super().__init__(engine);self.payloads=[];self.mutate=None

    def generate(self,settings,identity,payload,cancellation):
        data=json.loads(payload);self.payloads.append(data)
        speech=[s for s in data['sources'] if s['kind']=='transcript'];refs=[s for s in data['sources'] if s['kind']=='reference']
        def evidence(source):return {k:source[k] for k in ['source_id','revision','locator']}|{'quote':source['text']}
        response={k:data[k] for k in ['contract_version','request_id','session_id','config_revision','context_revision','mode','difficulty']}
        response.update(decision='question',text='합성 발표에서 이 조건의 한계는 무엇인가요?',
                        transcript_evidence=[evidence(speech[0])],reference_evidence=[evidence(refs[0])] if refs else [],
                        star=[],limitations=[] if refs else ['related_reference_missing'])
        if self.mutate:self.mutate(response)
        self.raw_json=json.dumps(response,ensure_ascii=False)
        return super().generate(settings,identity,payload,cancellation)
