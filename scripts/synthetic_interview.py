"""In-memory fixed response fixture. Not a model or interview quality evaluator."""

import json
from backend.livecue.domain.engines import LLMEngine
from backend.livecue.providers.fakes import FakeLLMProvider


class SyntheticInterviewProvider(FakeLLMProvider):
    def __init__(self,engine=LLMEngine.LLAMA_CPP_GEMMA):
        super().__init__(engine);self.payloads=[];self.mutate=None

    def generate(self,settings,identity,payload,cancellation):
        data=json.loads(payload);self.payloads.append(data)
        response={k:data[k] for k in ['contract_version','request_id','session_id','config_revision','context_revision','mode']}
        response.update(decision='direction',difficulty='none',text='',transcript_evidence=[],reference_evidence=[],limitations=[],
            star=[{'experience_id':s['source_id'],'revision':s['revision'],
                   'items':[{'section':f['section'],'fact_id':f['fact_id']} for f in s['facts'][:8]]} for s in data['sources']])
        if self.mutate:self.mutate(response)
        self.raw_json=json.dumps(response,ensure_ascii=False)
        return super().generate(settings,identity,payload,cancellation)
