"""Legacy grounded-card contract with worker/outbox/session fences; no model runtime."""
from threading import Lock
from .synthetic_generation import SyntheticGeneration,GenerationResult,SyntheticGenerationDenied
from .material_presentation import MaterialPresentation
from .experience_interview import ExperienceInterview
from .presentation_contract import encode as pe,validate as pv
from .interview_contract import encode as ie,validate as iv
from ..providers.grounded_text import GroundedTextProvider
from ..domain.engines import LLMEngine
class LocalGeneration(SyntheticGeneration):
    def __init__(self,presentation,interview,provider):
        if (type(presentation) is not MaterialPresentation or type(interview) is not ExperienceInterview or presentation._session is not interview._session
                or type(provider) is not GroundedTextProvider or presentation._session._registry.resolve('llm',LLMEngine.LLAMA_CPP_GEMMA) is not provider
                or not presentation._session._registry.is_local(provider) or presentation._encode is not pe or presentation._validate is not pv
                or interview._encode is not ie or interview._validate is not iv):raise SyntheticGenerationDenied()
        self._presentation=presentation;self._interview=interview;self._session=presentation._session;self._provider=provider
        interview._local_fact_selection=provider.interview_order_selected
        self._busy=Lock();self._owned_results={}
    def run(self,*args,**kwargs):
        result=super().run(*args,**kwargs)
        if result.status=='completed':
            converted=GenerationResult(result.mode,result.status,'local_review_draft_ready',result.request_id)
            with self._busy:self._owned_results[result.mode]=converted
            return converted
        if result.status=='rejected' and self._provider.hold_request==result.request_id:return GenerationResult(result.mode,'held','insufficient_grounding',result.request_id)
        return result
