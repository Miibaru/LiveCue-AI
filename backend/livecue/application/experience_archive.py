"""Worker-only opt-in archive for exact current experience objects.

Lock order: workflow -> controller -> session -> store. Reads/deletes are
historical operations. They never activate experience/selection/cloud rights.
"""
from dataclasses import dataclass,field
from threading import RLock
from uuid import uuid4

from .engine_session import EngineSession,Snapshot
from .experience_interview import ExperienceInterview
from ..providers.contracts import Cancellation
from ..domain.engines import identifier
from ..domain.experiences import ExperienceSnapshot
from ..security.private_directory import PrivateDirectory
from ..storage.experience_store import ProtectedExperienceStore
from ..storage.experience_codec import HistoricalExperience
from ..storage.experience_branch import ExperienceBranchPlan,build_branch_plan
from ..storage.experience_branch_codec import encode_branch
from ..storage.sqlite_policy import StorageUnavailable


class ExperienceArchiveDenied(Exception):
    pass


@dataclass(frozen=True)
class ExperienceImportTicket:
    nonce: str
    source_generation: int
    target_snapshot: Snapshot = field(repr=False)
    records: tuple[HistoricalExperience,...] = field(repr=False)


@dataclass(frozen=True)
class ImportedExperience:
    experience_id: str
    source_revision: int
    source_event_sequence: int
    source_generation: int
    source_content_sha256: str
    snapshot: ExperienceSnapshot = field(repr=False)


@dataclass(frozen=True)
class ExperienceBranchTicket:
    nonce: str
    target_snapshot: Snapshot = field(repr=False)
    plan: ExperienceBranchPlan = field(repr=False)
    receipts: tuple[ImportedExperience,...] = field(repr=False)


class ExperienceArchive:
    MAX_ATTEMPTS = 1024
    MAX_IMPORT_TICKETS = 128
    MAX_BRANCH_TICKETS = 8
    MAX_BRANCH_BYTES = 4*1024*1024

    def __init__(self, flow, session):
        self._flow = flow; self._session = session; self._directory = None
        self._store = None; self._lock = RLock(); self._choice = False
        self._choice_revision = 0; self._closed = False; self._failed = False; self._attempted = {}
        self._historical_only = False
        self._imports = {};self._used_imports = set()
        self._receipts = {};self._branches = {};self._branch_bytes = 0
        self._used_branches=set();self._revoked_branches=set()

    @classmethod
    def create(cls, flow, session, parent, name, *, user_confirmed=False):
        if type(flow) is not ExperienceInterview or type(session) is not EngineSession or not flow.uses_session(session):
            raise ExperienceArchiveDenied('experience_archive_session_mismatch')
        result = cls(flow, session)
        try:
            result._directory = PrivateDirectory.create(parent, name, user_confirmed=user_confirmed)
            if not flow.uses_session(session): raise ValueError()
            return result
        except Exception:
            result.close()
            raise ExperienceArchiveDenied('experience_archive_create_failed') from None

    @classmethod
    def open_existing(cls, flow, session, parent, name, *, user_confirmed=False):
        """History inspection/deletion only until active restore is implemented."""
        if type(flow) is not ExperienceInterview or type(session) is not EngineSession or not flow.uses_session(session):
            raise ExperienceArchiveDenied('experience_archive_session_mismatch')
        result = cls(flow, session); result._historical_only = True
        try:
            result._directory = PrivateDirectory.open_existing(parent, name, user_confirmed=user_confirmed)
            if result._ensure_store(allow_create=False) is None or not flow.uses_session(session): raise ValueError()
            return result
        except Exception:
            result.close()
            raise ExperienceArchiveDenied('experience_archive_open_failed') from None

    def _ready(self):
        if self._closed or self._failed or self._directory is None:
            raise ExperienceArchiveDenied('experience_archive_unavailable')

    def _guard_path(self):
        try:
            self._directory.file_path('experiences.db.owner.lock')
            self._directory.file_path('experiences.db-journal')
            return self._directory.file_path('experiences.db')
        except Exception:
            self._failed = True
            raise ExperienceArchiveDenied('experience_archive_path_unverified') from None

    def _ensure_store(self, *, allow_create):
        if self._store is None:
            path = self._guard_path()
            if not path.exists() and not allow_create: return None
            self._store = ProtectedExperienceStore(path, user_confirmed=True, create=not path.exists(), path_guard=self._guard_path)
        return self._store

    @property
    def choice(self):
        with self._lock:
            self._ready(); return self._choice

    def set_choice(self, enabled, *, user_confirmed=False):
        if type(enabled) is not bool or user_confirmed is not True:
            raise ExperienceArchiveDenied('experience_storage_choice_requires_user_action')
        with self._lock:
            self._ready()
            if enabled and self._historical_only:
                raise ExperienceArchiveDenied('historical_archive_new_saves_disabled')
            if self._choice != enabled:
                self._choice = enabled; self._choice_revision += 1
            return self._choice_revision

    def save(self, snapshot, cancellation, *, user_confirmed=False):
        if user_confirmed is not True or type(cancellation) is not Cancellation:
            raise ExperienceArchiveDenied('experience_save_requires_user_action')
        def consume(current, state):
            with self._lock:
                self._ready()
                if not self._choice: raise ExperienceArchiveDenied('experience_storage_not_selected')
                # Revocation may have the same field values as the original
                # unconfirmed version. Retain bounded object identities so those
                # distinct issued states are not mistaken for a retry.
                key = id(current)
                if self._attempted.get(key) is current or len(self._attempted) >= self.MAX_ATTEMPTS:
                    raise ExperienceArchiveDenied('experience_save_attempted_or_limit')
                choice_revision = self._choice_revision
                self._attempted[key] = current
                generation = []
                def before_commit():
                    self._ready(); self._guard_path()
                    return (self._choice and self._choice_revision == choice_revision and not cancellation.cancelled
                        and self._session.snapshot() == state and not state.closed
                        and self._flow.experience_is_current(current))
                def commit():
                    store = self._ensure_store(allow_create=True)
                    if not before_commit(): raise ExperienceArchiveDenied('cancelled_or_revoked_experience_save')
                    generation.append(store.append(current, expected_generation=store.generation,
                        user_confirmed=True, before_commit=before_commit))
                try:
                    if not self._session.commit_local_if_current(state, cancellation, commit):
                        raise ExperienceArchiveDenied('cancelled_or_stale_experience_save')
                except StorageUnavailable:
                    self._failed = True
                    raise ExperienceArchiveDenied('experience_archive_write_failed') from None
                return generation[0]
        try: return self._flow.with_current_experience(snapshot, cancellation, consume)
        except Exception: raise ExperienceArchiveDenied('experience_not_saved') from None

    def read_saved(self, *, user_confirmed=False):
        if user_confirmed is not True: raise ExperienceArchiveDenied('experience_read_requires_user_action')
        with self._lock:
            self._ready()
            try:
                store = self._ensure_store(allow_create=False)
                return store.read_history() if store is not None else ()
            except Exception:
                self._failed = True
                raise ExperienceArchiveDenied('experience_archive_read_failed') from None

    def prepare_import(self, experience_ids, *, user_confirmed=False):
        """Issue a bounded latest-version selection; this imports/confirms nothing."""
        if (user_confirmed is not True or type(experience_ids) is not tuple or not 1<=len(experience_ids)<=4
                or not all(identifier(x,64) for x in experience_ids) or len(set(experience_ids))!=len(experience_ids)):
            raise ExperienceArchiveDenied('experience_import_selection_requires_user_action')
        state=self._session.snapshot()
        with self._lock:
            self._ready()
            if not self._historical_only or state.closed or len(self._imports)>=self.MAX_IMPORT_TICKETS:
                raise ExperienceArchiveDenied('historical_import_unavailable_or_limit')
            history=self.read_saved(user_confirmed=True)
            latest={h.snapshot.experience_id:h for h in history}
            if any(x not in latest for x in experience_ids):
                raise ExperienceArchiveDenied('experience_not_archived')
            ticket=ExperienceImportTicket(uuid4().hex,self._store.generation,state,tuple(latest[x] for x in experience_ids))
            self._imports[ticket.nonce]=ticket
            return ticket

    def apply_import(self, ticket, cancellation, *, user_confirmed=False):
        if user_confirmed is not True or type(ticket) is not ExperienceImportTicket or type(cancellation) is not Cancellation:
            raise ExperienceArchiveDenied('experience_import_requires_user_action')
        receipts=[]
        def source_fence(commit):
            with self._lock:
                self._ready()
                if (self._imports.get(ticket.nonce) is not ticket or ticket.nonce in self._used_imports
                        or not self._historical_only):
                    raise ExperienceArchiveDenied('unowned_or_consumed_experience_import')
                self._used_imports.add(ticket.nonce)
                history=self.read_saved(user_confirmed=True)
                latest={h.snapshot.experience_id:h for h in history}
                if (cancellation.cancelled or self._store.generation!=ticket.source_generation
                        or any(latest.get(h.snapshot.experience_id)!=h for h in ticket.records)):
                    raise ExperienceArchiveDenied('changed_or_cancelled_experience_import')
                imported=commit()
                if imported is None:return False
                receipts.extend(ImportedExperience(s.experience_id,h.snapshot.revision,h.event_sequence,
                    ticket.source_generation,h.snapshot.content_sha256,s) for h,s in zip(ticket.records,imported))
                for receipt in receipts:self._receipts[id(receipt)]=receipt
                return True
        try:
            self._flow.import_experiences(tuple(h.snapshot for h in ticket.records),cancellation,
                expected_snapshot=ticket.target_snapshot,user_confirmed=True,source_fence=source_fence)
            return tuple(receipts)
        except Exception:
            raise ExperienceArchiveDenied('experience_not_imported') from None

    def prepare_branch(self,receipts,cancellation,*,user_confirmed=False):
        """Memory plan only. Does not create/enable a destination archive."""
        if (user_confirmed is not True or type(cancellation) is not Cancellation or type(receipts) is not tuple
                or not 1<=len(receipts)<=4 or not all(type(r) is ImportedExperience for r in receipts)):
            raise ExperienceArchiveDenied('experience_branch_requires_user_action')
        def consume(current,state):
            with self._lock:
                self._ready()
                if (not self._historical_only or len(self._branches)>=self.MAX_BRANCH_TICKETS
                        or any(self._receipts.get(id(r)) is not r for r in receipts)
                        or any(not self._flow.experience_is_current(r.snapshot) for r in receipts)):
                    raise ExperienceArchiveDenied('unowned_or_stale_branch_origin')
                history=self.read_saved(user_confirmed=True);generation=self._store.generation
                latest={h.snapshot.experience_id:h for h in history}
                if any(r.source_generation!=generation or r.experience_id not in latest
                       or (r.source_revision,r.source_event_sequence,r.source_content_sha256)!=
                          (latest[r.experience_id].snapshot.revision,latest[r.experience_id].event_sequence,latest[r.experience_id].snapshot.content_sha256)
                       for r in receipts):
                    raise ExperienceArchiveDenied('changed_branch_source')
                plan=build_branch_plan(history,tuple(r.snapshot for r in receipts),source_generation=generation,writer_namespace=uuid4().hex)
                if (cancellation.cancelled or self._session.snapshot()!=state or state.closed
                        or self._store.generation!=generation or self._branch_bytes+len(plan.history_payload)>self.MAX_BRANCH_BYTES):
                    raise ExperienceArchiveDenied('cancelled_changed_or_oversize_branch')
                ticket=ExperienceBranchTicket(uuid4().hex,state,plan,receipts)
                self._branches[ticket.nonce]=ticket;self._branch_bytes+=len(plan.history_payload)
                return ticket
        try:return self._flow.with_current_experience(receipts[0].snapshot,cancellation,consume)
        except Exception:raise ExperienceArchiveDenied('experience_branch_not_prepared') from None

    def delete_saved(self, experience_id=None, *, user_confirmed=False):
        if user_confirmed is not True: raise ExperienceArchiveDenied('experience_delete_requires_user_action')
        with self._lock:
            self._ready(); self._choice = False; self._choice_revision += 1
            self._imports.clear();self._used_imports.clear()
            self._receipts.clear();self._branches.clear();self._branch_bytes=0
            self._used_branches.clear();self._revoked_branches.clear()
            try:
                store = self._ensure_store(allow_create=False)
                if store is None: return 0
                count = sum(experience_id is None or h.snapshot.experience_id == experience_id for h in store.read_history())
                if experience_id is None:
                    store.clear(expected_generation=store.generation, user_confirmed=True)
                else:
                    store.delete_experience(experience_id, expected_generation=store.generation, user_confirmed=True)
                return count
            except Exception:
                self._failed = True
                raise ExperienceArchiveDenied('experience_archive_delete_failed') from None

    def revoke_branch_creation(self,ticket,*,user_confirmed=False):
        if user_confirmed is not True or type(ticket) is not ExperienceBranchTicket or type(ticket.nonce) is not str:
            raise ExperienceArchiveDenied('branch_revocation_requires_user_action')
        with self._lock:
            self._ready()
            if self._branches.get(ticket.nonce) is not ticket:
                raise ExperienceArchiveDenied('unowned_branch_plan')
            self._revoked_branches.add(ticket.nonce)

    def consume_branch(self,ticket,cancellation,consumer,*,user_confirmed=False):
        """One creation attempt. Trusted consumer; workflow -> archive -> session.

        consumer(plan, payload, guard) must use guard immediately before its
        durable COMMIT. A later revoke/stop is not retroactive copy deletion.
        """
        if (user_confirmed is not True or type(ticket) is not ExperienceBranchTicket
                or type(cancellation) is not Cancellation or not callable(consumer)):
            raise ExperienceArchiveDenied('branch_copy_requires_user_action')
        def consume(current,state):
            with self._lock:
                self._ready()
                if (self._branches.get(ticket.nonce) is not ticket or ticket.nonce in self._used_branches
                        or ticket.nonce in self._revoked_branches or not self._historical_only):
                    raise ExperienceArchiveDenied('unowned_revoked_or_consumed_branch_plan')
                self._used_branches.add(ticket.nonce)
                def guard():
                    self._ready();self._guard_path()
                    return (self._branches.get(ticket.nonce) is ticket and ticket.nonce not in self._revoked_branches
                        and not cancellation.cancelled and state==ticket.target_snapshot and self._session.snapshot()==state
                        and not state.closed and self._store.generation==ticket.plan.source_generation
                        and all(self._receipts.get(id(r)) is r and self._flow.experience_is_current(r.snapshot) for r in ticket.receipts))
                if not guard():raise ExperienceArchiveDenied('changed_or_cancelled_branch_plan')
                # Full source/plan validation happens before the session IO fence.
                history=self.read_saved(user_confirmed=True)
                rebuilt=build_branch_plan(history,tuple(r.snapshot for r in ticket.receipts),
                    source_generation=self._store.generation,writer_namespace=ticket.plan.writer_namespace)
                if rebuilt!=ticket.plan:raise ExperienceArchiveDenied('changed_branch_source')
                payload=encode_branch(ticket.plan);result=[]
                def commit():
                    if not guard():raise ExperienceArchiveDenied('cancelled_or_revoked_branch_copy')
                    result.append(consumer(ticket.plan,payload,guard))
                if not self._session.commit_local_if_current(ticket.target_snapshot,cancellation,commit):
                    raise ExperienceArchiveDenied('changed_or_cancelled_branch_copy')
                return result[0]
        try:return self._flow.with_current_experience(ticket.receipts[0].snapshot,cancellation,consume)
        except Exception:raise ExperienceArchiveDenied('branch_copy_not_completed') from None

    def close(self):
        with self._lock:
            if not self._closed:
                self._closed = True; self._choice = False; self._attempted.clear()
                self._imports.clear();self._used_imports.clear()
                self._receipts.clear();self._branches.clear();self._branch_bytes=0
                self._used_branches.clear();self._revoked_branches.clear()
                try:
                    if self._store is not None: self._store.close()
                finally:
                    if self._directory is not None: self._directory.close()
