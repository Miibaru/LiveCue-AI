"""Explicit new protected copy from an owned current source plan.

Creation consumes one source plan. Future append storage is a separate choice.
Only owned current registrations continue the live branch. Caller worker only.
"""
from dataclasses import replace
from threading import RLock

from .experience_archive import ExperienceArchive,ExperienceBranchTicket
from ..providers.contracts import Cancellation
from ..security.private_directory import PrivateDirectory
from ..storage.protected_branch import ProtectedBranchStore
from ..storage.experience_branch import map_live_revision
from ..storage.experience_branch_codec import encode_branch
from ..storage.experience_codec import encode_experience,encode_experience_history
from ..storage.sqlite_policy import StorageUnavailable


class BranchCreationDenied(Exception):
    def __init__(self,*,residual_possible=False):
        self.residual_possible=residual_possible
        super().__init__('branch_creation_failed_or_unconfirmed' if residual_possible else 'branch_creation_denied')


class BranchArchiveDenied(Exception):pass


class ExperienceBranchArchive:
    MAX_ATTEMPTS=1024

    def __init__(self):
        self._lock=RLock();self._directory=None;self._store=None
        self._closed=False;self._failed=False;self._deleted=False;self._plan=None
        self._flow=None;self._session=None
        self._choice=False;self._choice_revision=0;self._attempted={};self._lineages={}
        self._historical_only=False

    @classmethod
    def open_existing(cls,parent,name,*,user_confirmed=False):
        """Inert history reader/deleter; never binds a current writer/session."""
        node=cls();node._historical_only=True
        try:
            node._directory=PrivateDirectory.open_existing(parent,name,user_confirmed=user_confirmed)
            node._store=ProtectedBranchStore(node._guard_path(),user_confirmed=True,create=False,path_guard=node._guard_path)
            node._deleted=node._store.read() is None
            return node
        except Exception:
            node.close();raise BranchArchiveDenied('branch_archive_open_failed') from None

    @classmethod
    def create(cls,source,ticket,parent,name,cancellation,*,user_confirmed=False):
        if (type(source) is not ExperienceArchive or type(ticket) is not ExperienceBranchTicket
                or type(cancellation) is not Cancellation or user_confirmed is not True):
            raise BranchCreationDenied()
        nodes=[];filesystem_attempted=[False]
        def make(plan,payload,source_guard):
            node=cls();nodes.append(node);node._plan=plan
            node._flow=source._flow;node._session=source._session
            if not source_guard():raise BranchCreationDenied()
            node._lineages={b.experience_id:node._flow.experience_lineage(b.live_base) for b in plan.bindings}
            filesystem_attempted[0]=True
            node._directory=PrivateDirectory.create(parent,name,user_confirmed=True)
            if not source_guard():raise BranchCreationDenied(residual_possible=True)
            def before_commit():
                node._guard_path()
                return source_guard()
            node._store=ProtectedBranchStore(node._guard_path(),user_confirmed=True,create=True,
                initial_payload=payload,path_guard=node._guard_path,before_commit=before_commit)
            return node
        try:
            return source.consume_branch(ticket,cancellation,make,user_confirmed=True)
        except Exception:
            for node in nodes:
                try:node.close()
                except Exception:pass  # Keep sanitized failure/possible residue.
            # Never delete/repair a selected path. A new empty/partial or even
            # committed protected DB may remain if an error followed COMMIT.
            raise BranchCreationDenied(residual_possible=filesystem_attempted[0]) from None

    def _ready(self):
        if self._closed or self._failed or self._directory is None or self._store is None:
            raise BranchArchiveDenied('branch_archive_unavailable')

    def _guard_path(self):
        try:
            self._directory.file_path('branch.db.owner.lock')
            self._directory.file_path('branch.db-journal')
            return self._directory.file_path('branch.db')
        except Exception:
            self._failed=True;raise BranchArchiveDenied('branch_directory_unverified') from None

    @property
    def saving_enabled(self):
        with self._lock:
            self._ready();return self._choice

    def set_choice(self,enabled,*,user_confirmed=False):
        if type(enabled) is not bool or user_confirmed is not True:
            raise BranchArchiveDenied('branch_storage_choice_requires_user_action')
        with self._lock:
            self._ready()
            if enabled and self._historical_only:raise BranchArchiveDenied('historical_branch_new_saves_disabled')
            if enabled and self._deleted:raise BranchArchiveDenied('deleted_branch_new_saves_disabled')
            if self._choice!=enabled:self._choice=enabled;self._choice_revision+=1
            return self._choice_revision

    def save(self,snapshot,cancellation,*,user_confirmed=False):
        if user_confirmed is not True or type(cancellation) is not Cancellation:
            raise BranchArchiveDenied('branch_save_requires_user_action')
        if self._historical_only:raise BranchArchiveDenied('historical_branch_new_saves_disabled')
        def consume(current,state):
            with self._lock:
                self._ready()
                if not self._choice or self._deleted or self._plan is None:
                    raise BranchArchiveDenied('branch_storage_not_selected')
                binding=next((b for b in self._plan.bindings if b.experience_id==current.experience_id),None)
                lineage=self._lineages.get(current.experience_id)
                if binding is None or not self._flow.lineage_is_current(lineage):
                    raise BranchArchiveDenied('experience_not_in_live_branch')
                key=id(current)
                if self._attempted.get(key) is current or len(self._attempted)>=self.MAX_ATTEMPTS:
                    raise BranchArchiveDenied('branch_save_attempted_or_limit')
                self._attempted[key]=current;choice_revision=self._choice_revision
                def before_commit():
                    self._ready();self._guard_path()
                    return (self._choice and self._choice_revision==choice_revision and not self._deleted
                        and not cancellation.cancelled and self._session.snapshot()==state and not state.closed
                        and self._flow.experience_is_current(current) and self._flow.lineage_is_current(lineage))
                generations=[]
                try:
                    data=self._store.read()
                    if data is None:raise BranchArchiveDenied('branch_empty')
                    records=tuple(encode_experience(replace(h.snapshot,confirmed=h.historically_confirmed,
                        confirmation_revision=h.historical_confirmation_revision),event_sequence=h.event_sequence) for h in data.history)
                    mapped=map_live_revision(binding,current)
                    records+=(encode_experience(mapped,event_sequence=len(records)+1),)
                    # Invalid transitions (including a skipped new unconfirmed
                    # revision) fail; never invent an unobserved history state.
                    payload=encode_branch(self._plan,history_payload=encode_experience_history(records))
                    expected_generation=self._store.generation
                    def commit():
                        if not before_commit():raise BranchArchiveDenied('cancelled_or_revoked_branch_save')
                        generations.append(self._store.append_payload(payload,expected_generation=expected_generation,
                            user_confirmed=True,before_commit=before_commit))
                    if not self._session.commit_local_if_current(state,cancellation,commit):
                        raise BranchArchiveDenied('cancelled_or_stale_branch_save')
                    return generations[0]
                except StorageUnavailable:
                    self._failed=True;self._choice=False
                    raise BranchArchiveDenied('branch_write_failed_or_unconfirmed') from None
        try:return self._flow.with_current_experience(snapshot,cancellation,consume)
        except Exception:raise BranchArchiveDenied('branch_not_saved_or_unconfirmed') from None

    def read_saved(self,*,user_confirmed=False):
        if user_confirmed is not True:raise BranchArchiveDenied('branch_read_requires_user_action')
        with self._lock:
            self._ready()
            try:self._guard_path();return self._store.read()
            except Exception:
                self._failed=True;raise BranchArchiveDenied('branch_read_failed') from None

    def delete_saved(self,*,user_confirmed=False):
        if user_confirmed is not True:raise BranchArchiveDenied('branch_delete_requires_user_action')
        with self._lock:
            self._ready()
            self._choice=False;self._choice_revision+=1
            try:
                self._guard_path();current=self._store.read()
                self._store.clear(expected_generation=self._store.generation,user_confirmed=True)
                self._deleted=True;self._plan=None
                return len(current.history) if current is not None else 0
            except Exception:
                self._failed=True;raise BranchArchiveDenied('branch_delete_failed') from None

    def close(self):
        with self._lock:
            if not self._closed:
                self._closed=True;self._plan=None
                self._choice=False;self._attempted.clear();self._lineages.clear()
                try:
                    if self._store is not None:self._store.close()
                finally:
                    if self._directory is not None:self._directory.close()
