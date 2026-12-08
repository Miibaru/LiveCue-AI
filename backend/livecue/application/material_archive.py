"""Opt-in protected storage for currently issued material presentation drafts.

Trusted composition only. Lock order: workflow -> this wrapper -> archive ->
session -> store. No DB callback is added to the memory outbox's session fence.
"""

from dataclasses import asdict
import json
from threading import RLock,get_ident

from .engine_session import EngineSession
from .material_presentation import MaterialPresentation,PresentationDenied,transcript_source_id
from .private_workspace import PrivateArchiveWorkspace
from .session_archive import ArchiveDenied,StorageChoice,ValidatedDraft
from ..providers.contracts import Cancellation
from ..storage.session_content import EvidenceRef
from .pptx_reference import current_reference_origins
from .pdf_reference import current_material_origins


class MaterialArchiveDenied(Exception):pass


class MaterialDraftArchive:
    MAX_ATTEMPTS=1024

    def __init__(self,flow,session):
        self._flow=flow;self._session=session;self._workspace=None;self._lock=RLock()
        self._pending=None;self._attempted=set();self._closed=False

    @classmethod
    def create(cls,flow,session,parent,name,*,user_confirmed=False):
        if type(flow) is not MaterialPresentation or type(session) is not EngineSession or not flow.uses_session(session):
            raise MaterialArchiveDenied('archive_session_mismatch')
        result=cls(flow,session)
        try:
            result._workspace=PrivateArchiveWorkspace.create(session,parent,name,user_confirmed=user_confirmed,
                                                            generation_validator=result._validate_pending)
            if not flow.uses_session(session):raise ValueError()
            return result
        except Exception:
            result.close();raise MaterialArchiveDenied('private_archive_create_failed') from None

    def _ready(self):
        if self._closed or self._workspace is None:raise MaterialArchiveDenied('material_archive_unavailable')

    @property
    def choice(self):
        with self._lock:
            self._ready();return self._workspace.archive.choice

    def set_choice(self,choice,*,user_confirmed=False):
        with self._lock:
            self._ready()
            return self._workspace.archive.set_choice(choice,user_confirmed=user_confirmed)

    def _validate_pending(self,identity,raw):
        with self._lock:
            pending=self._pending
            if (pending is None or pending[0]!=get_ident() or pending[1]!=identity
                    or type(raw) is not str or raw!=pending[2].body):
                raise ArchiveDenied('issued_review_required')
            return pending[2]

    @staticmethod
    def _payload(ticket,draft,library):
        # The card is already v2-validated and object-bound by the workflow.
        # Persist exact source positions without duplicating quote text again.
        positions=[];references={}
        for source_id,citation in draft.reference_spans:
            data=asdict(citation);data.pop('quote')
            title=library.get(citation.document_id).title
            if title is not None:data['title']=title
            origin,pptx,pdf=current_material_origins(library,citation)
            if origin is not None:data['docx_origin']=asdict(origin)
            if pptx is not None:data['pptx_origin']=asdict(pptx)
            if pdf is not None:data['pdf_origin']=asdict(pdf)
            positions.append({'source_id':source_id,**data})
            references[source_id]=EvidenceRef(source_id,citation.revision,'reference')
        speech={transcript_source_id(e.segment_id):e for e in ticket.transcripts}
        for source_id in draft.transcript_ids:
            references[source_id]=EvidenceRef(source_id,speech[source_id].revision,'transcript')
        origins={(segment,revision):origin for segment,revision,origin in ticket.transcript_origins}
        if (len(origins)!=len(ticket.transcripts) or any(v not in ('manual_confirmed','transcript','simulated_stt') for v in origins.values())):raise MaterialArchiveDenied('transcript_origin_required')
        speech_origins=[dict(source_id=source_id,segment_id=speech[source_id].segment_id,revision=speech[source_id].revision,
            origin=origins[(speech[source_id].segment_id,speech[source_id].revision)]) for source_id in draft.transcript_ids]
        simulated=any(item['origin']=='simulated_stt' for item in speech_origins)
        version=('livecue.review-draft.v6' if simulated else
            'livecue.review-draft.v5' if any('pdf_origin' in p for p in positions) else
            'livecue.review-draft.v4' if any('pptx_origin' in p for p in positions) else
            'livecue.review-draft.v3' if any('title' in p for p in positions) else
            'livecue.review-draft.v2' if any('docx_origin' in p for p in positions) else 'livecue.review-draft.v1')
        body=json.dumps({'format':version,'card':json.loads(draft.body),
                         'reference_spans':positions,**({'transcript_origins':speech_origins} if simulated else {})},ensure_ascii=False,allow_nan=False,separators=(',',':'))
        return ValidatedDraft(body,tuple(references[k] for k in sorted(references)))

    def save(self,draft,cancellation,*,user_confirmed=False):
        if user_confirmed is not True or type(cancellation) is not Cancellation:
            raise MaterialArchiveDenied('review_save_requires_user_action')
        def consume(ticket,current):
            with self._lock:
                self._ready();identity=current.identity
                if identity in self._attempted:raise MaterialArchiveDenied('review_save_already_attempted')
                if len(self._attempted)>=self.MAX_ATTEMPTS:raise MaterialArchiveDenied('review_save_limit')
                if any(self._flow.transcript_origin(e)!=dict(((a,b),c) for a,b,c in ticket.transcript_origins).get((e.segment_id,e.revision)) for e in ticket.transcripts):
                    raise MaterialArchiveDenied('transcript_origin_changed')
                payload=self._payload(ticket,current,self._flow._library)
                archive=self._workspace.archive
                save_ticket=archive.reserve('review_draft',identity) # Purpose opt-in, not key/engine selection.
                self._attempted.add(identity)
                self._pending=(get_ident(),identity,payload)
                try:return archive.save_generation(save_ticket,payload.body,cancellation)
                finally:self._pending=None
        try:return self._flow.with_current_review(draft,cancellation,consume)
        except Exception:raise MaterialArchiveDenied('review_not_saved') from None

    def read_saved(self,*,user_confirmed=False):
        with self._lock:
            self._ready();return self._workspace.archive.read_saved(user_confirmed=user_confirmed)

    def delete_saved(self,*,user_confirmed=False):
        with self._lock:
            self._ready()
            return self._workspace.archive.delete_saved(frozenset({'review_draft'}),user_confirmed=user_confirmed)

    def close(self):
        with self._lock:
            self._closed=True;self._pending=None
            if self._workspace is not None:self._workspace.close()
