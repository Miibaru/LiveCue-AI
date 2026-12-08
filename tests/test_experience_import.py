from contextlib import closing
from dataclasses import replace
from pathlib import Path
import sqlite3
import sys
from tempfile import TemporaryDirectory
from threading import Event,Thread
import time
import unittest
from unittest.mock import patch

ROOT=Path(__file__).resolve().parents[1];sys.path.insert(0,str(ROOT));sys.path.insert(0,str(ROOT/'scripts'))
from backend.livecue.application.engine_session import EngineSession,SimulationRegistry
from backend.livecue.application.experience_interview import ExperienceInterview,InterviewDenied
from backend.livecue.application.experience_archive import ExperienceArchive,ExperienceArchiveDenied
from backend.livecue.domain.experiences import ExperienceLibrary,ExperienceDenied,RegisteredFact,STARSection
from backend.livecue.domain.materials import MaterialLibrary,MaterialDenied
from backend.livecue.providers.contracts import Cancellation
from archive_protection_fake import fake_protection_type
from test_private_directory import FakeDirectorySecurity
from experience_contract_v2 import encode,validate
from synthetic_interview import SyntheticInterviewProvider


class ExperienceBatchImportTests(unittest.TestCase):
    def setUp(self):
        self.library=ExperienceLibrary();self.addCleanup(self.library.close)
        self.source=ExperienceLibrary();self.addCleanup(self.source.close)
        self.one=self.source.put('one','합성😀 점검',(RegisteredFact('action',STARSection.ACTION,0,6,('testing',)),))
        self.two=self.source.put('two','합성 별도 점검')

    def test_batch_import_preserves_text_facts_and_existing_objects(self):
        old=self.library.put('existing','합성 기존 내용')
        result=self.library.import_unconfirmed((self.one,self.two),user_confirmed=True)
        self.assertEqual([s.experience_id for s in result],['one','two'])
        self.assertEqual(result[0].text,self.one.text);self.assertEqual(result[0].facts,self.one.facts)
        self.assertFalse(result[0].confirmed);self.assertIsNone(result[0].confirmation_revision)
        self.assertIs(self.library.get('existing'),old)
        self.assertEqual([s.revision for s in result],[old.revision+1,old.revision+2])

    def test_late_bad_hash_rolls_back_entire_batch_and_preserves_selection(self):
        old=self.library.put('existing',self.one.text,self.one.facts)
        old=self.library.confirm(old.experience_id,old.revision,user_confirmed=True)
        selection=self.library.select(((old.experience_id,old.revision),),user_confirmed=True)
        bad=replace(self.two,content_sha256='0'*64)
        with self.assertRaises(ExperienceDenied):self.library.import_unconfirmed((self.one,bad),user_confirmed=True)
        self.assertTrue(self.library.validate_selection(selection))
        self.assertIs(self.library.get('existing'),old)
        with self.assertRaises(ExperienceDenied):self.library.get('one')
        next_snapshot=self.library.put('next','합성 다음')
        self.assertEqual(next_snapshot.revision,old.revision+1)

    def test_collision_and_duplicate_ids_never_overwrite(self):
        old=self.library.put('one','합성 원래 내용')
        for snapshots in [(self.one,self.two),(self.two,self.two)]:
            with self.assertRaises(ExperienceDenied):self.library.import_unconfirmed(snapshots,user_confirmed=True)
        self.assertIs(self.library.get('one'),old)
        with self.assertRaises(ExperienceDenied):self.library.get('two')

    def test_action_types_confirmation_and_size_bounds(self):
        confirmed=self.source.confirm('one',self.one.revision,user_confirmed=True)
        for snapshots in [(),[self.one],(confirmed,),(replace(self.one,revision=True),),
                          tuple(replace(self.one,experience_id=f'x{i}') for i in range(5))]:
            with self.assertRaises(ExperienceDenied):self.library.import_unconfirmed(snapshots,user_confirmed=True)
        with self.assertRaises(ExperienceDenied):self.library.import_unconfirmed((self.one,))

    def test_cancel_at_final_staging_checkpoint_changes_nothing(self):
        with self.assertRaises(ExperienceDenied):self.library.import_unconfirmed((self.one,self.two),user_confirmed=True,before_commit=lambda:False)
        with self.assertRaises(ExperienceDenied):self.library.get('one')
        self.assertEqual(self.library.put('next','합성').revision,1)

    def test_library_capacity_failure_is_atomic(self):
        for i in range(64):self.library.put(f'existing-{i}','합성')
        with self.assertRaises(ExperienceDenied):self.library.import_unconfirmed((self.one,),user_confirmed=True)
        self.assertEqual(self.library.get('existing-63').revision,64)

    def test_success_invalidates_selection_but_not_existing_confirmation(self):
        old=self.library.put('existing',self.one.text,self.one.facts)
        old=self.library.confirm(old.experience_id,old.revision,user_confirmed=True)
        selection=self.library.select(((old.experience_id,old.revision),),user_confirmed=True)
        self.library.import_unconfirmed((self.one,),user_confirmed=True)
        with self.assertRaises(ExperienceDenied):self.library.validate_selection(selection)
        self.assertIs(self.library.get('existing'),old);self.assertTrue(old.confirmed)


class ExperienceImportTests(unittest.TestCase):
    def setUp(self):
        self.temp=TemporaryDirectory(prefix='livecue-experience-import-');self.addCleanup(self.temp.cleanup)
        self.root=Path(self.temp.name).resolve();self.api=FakeDirectorySecurity();self.network=[]
        for p in [patch('backend.livecue.security.private_directory.WindowsDirectorySecurity',return_value=self.api),
                  patch('backend.livecue.storage.experience_store.CurrentUserProtection',fake_protection_type())]:
            p.start();self.addCleanup(p.stop)
        def deny(*args,**kwargs):self.network.append(True);raise AssertionError('Network forbidden')
        for target in ['socket.create_connection','socket.socket.connect','socket.socket.connect_ex','socket.getaddrinfo']:
            p=patch(target,side_effect=deny);p.start();self.addCleanup(p.stop)
        source,session,_=self.flow()
        archive=ExperienceArchive.create(source,session,self.root,'private',user_confirmed=True);self.addCleanup(archive.close)
        archive.set_choice(True,user_confirmed=True);snapshot=None
        for i in range(4):
            text=f'합성😀 점검 {i}개를 수행했다.\r\n미등록 메모.'
            snapshot=source.put_experience('one',text,
                (RegisteredFact('action',STARSection.ACTION,0,text.index('.')+1,('testing',)),),expected_revision=snapshot.revision if snapshot else None)
            archive.save(snapshot,self.token(),user_confirmed=True)
        snapshot=source.confirm_experience('one',snapshot.revision,user_confirmed=True)
        archive.save(snapshot,self.token(),user_confirmed=True);self.original=snapshot
        other=source.put_experience('two','합성 별도 점검을 수행했다.',(RegisteredFact('action',STARSection.ACTION,0,14),))
        archive.save(other,self.token(),user_confirmed=True);archive.close()
        self.target,self.session,self.provider=self.flow()
        self.archive=ExperienceArchive.open_existing(self.target,self.session,self.root,'private',user_confirmed=True)
        self.addCleanup(self.archive.close)

    def tearDown(self):self.assertEqual(self.network,[])
    def flow(self):
        provider=SyntheticInterviewProvider();session=EngineSession('synthetic-session',SimulationRegistry(llm=(provider,)))
        flow=ExperienceInterview(session,encoder=encode,validator=validate);self.addCleanup(flow.close)
        return flow,session,provider
    def token(self):return Cancellation(time.monotonic()+20,time.monotonic)
    def prepare(self,ids=('one',)):
        return self.archive.prepare_import(ids,user_confirmed=True)
    def apply(self,ticket,token=None):
        return self.archive.apply_import(ticket,token or self.token(),user_confirmed=True)
    def absent(self,*ids):
        for experience_id in ids:
            with self.assertRaises(ExperienceDenied):self.target.get_experience(experience_id)

    def test_latest_selected_only_unconfirmed_with_revision_origin_receipt(self):
        state=self.session.snapshot();ticket=self.prepare();result,=self.apply(ticket)
        self.assertEqual(result.source_revision,4);self.assertEqual(result.source_event_sequence,5)
        self.assertEqual(result.snapshot.revision,1);self.assertEqual(result.source_generation,6)
        self.assertEqual(result.snapshot.text,self.original.text);self.assertEqual(result.snapshot.facts,self.original.facts)
        self.assertFalse(result.snapshot.confirmed);self.assertIsNone(result.snapshot.confirmation_revision)
        self.assertEqual(result.source_content_sha256,self.original.content_sha256)
        self.assertEqual(self.session.snapshot().context_revision,state.context_revision+1)
        self.assertTrue(self.session.snapshot().paused);self.assertFalse(self.archive.choice)
        self.absent('two');self.assertEqual(self.provider.calls,0)
        self.assertNotIn(self.original.text,repr(ticket));self.assertNotIn(self.original.text,repr(result))

    def test_import_does_not_confirm_select_generate_or_enable_storage(self):
        receipt,=self.apply(self.prepare())
        with self.assertRaises(ExperienceDenied):self.target.select_experiences(((receipt.experience_id,receipt.snapshot.revision),),user_confirmed=True)
        self.session.resume()
        with self.assertRaises(InterviewDenied):self.target.prepare('not-authorized')
        with self.assertRaises(ExperienceArchiveDenied):self.archive.set_choice(True,user_confirmed=True)
        self.assertEqual(self.provider.calls,0)

    def test_preparing_does_not_mutate_target_or_source(self):
        before=self.session.snapshot();generation=self.archive._store.generation
        self.prepare(('two','one'));self.assertEqual(self.session.snapshot(),before)
        self.assertEqual(self.archive._store.generation,generation);self.absent('one','two')

    def test_selection_and_apply_require_separate_user_actions(self):
        with self.assertRaises(ExperienceArchiveDenied):self.archive.prepare_import(('one',))
        ticket=self.prepare()
        with self.assertRaises(ExperienceArchiveDenied):self.archive.apply_import(ticket,self.token())
        self.absent('one');self.apply(ticket)

    def test_invalid_selection_bounds_duplicates_and_missing_id(self):
        for ids in [(),['one'],('one','one'),('missing',),(True,),tuple(f'x{i}' for i in range(5))]:
            with self.assertRaises(ExperienceArchiveDenied):self.prepare(ids)
        self.absent('one','two')

    def test_copied_and_replayed_tickets_are_denied(self):
        ticket=self.prepare()
        with self.assertRaises(ExperienceArchiveDenied):self.apply(replace(ticket))
        self.apply(ticket)
        with self.assertRaises(ExperienceArchiveDenied):self.apply(ticket)

    def test_source_delete_invalidates_prepared_import(self):
        ticket=self.prepare();self.archive.delete_saved('two',user_confirmed=True)
        with self.assertRaises(ExperienceArchiveDenied):self.apply(ticket)
        self.absent('one')

    def test_target_context_change_invalidates_ticket(self):
        ticket=self.prepare();self.target.set_question('새 합성 질문')
        with self.assertRaises(ExperienceArchiveDenied):self.apply(ticket)
        self.absent('one')

    def test_existing_id_aborts_whole_batch_without_overwrite(self):
        existing=self.target.put_experience('two','합성 현재 경험')
        before=self.session.snapshot();ticket=self.prepare(('one','two'))
        with self.assertRaises(ExperienceArchiveDenied):self.apply(ticket)
        self.assertIs(self.target.get_experience('two'),existing);self.absent('one')
        self.assertEqual(self.session.snapshot(),before)

    def test_expired_cancelled_and_stopped_imports_do_not_mutate(self):
        for token in [Cancellation(time.monotonic()-1,time.monotonic),self.token()]:
            token.cancel();ticket=self.prepare()
            with self.assertRaises(ExperienceArchiveDenied):self.apply(ticket,token)
        ticket=self.prepare();self.session.stop()
        with self.assertRaises(ExperienceArchiveDenied):self.apply(ticket)
        self.assertEqual(self.provider.calls,0)

    def test_cancellation_during_second_staged_record_is_atomic(self):
        ticket=self.prepare(('one','two'));token=self.token();original=MaterialLibrary.put;calls=[]
        def put(library,*args,**kwargs):
            result=original(library,*args,**kwargs);calls.append(True)
            if len(calls)==2:token.cancel()
            return result
        before=self.session.snapshot()
        with patch.object(MaterialLibrary,'put',put):
            with self.assertRaises(ExperienceArchiveDenied):self.apply(ticket,token)
        self.absent('one','two');self.assertEqual(self.session.snapshot(),before)

    def test_staging_exception_on_second_record_keeps_original_revision_counter(self):
        ticket=self.prepare(('one','two'));original=MaterialLibrary.put;calls=[]
        def put(library,*args,**kwargs):
            calls.append(True)
            if len(calls)==2:raise MaterialDenied('synthetic staging failure')
            return original(library,*args,**kwargs)
        with patch.object(MaterialLibrary,'put',put):
            with self.assertRaises(ExperienceArchiveDenied):self.apply(ticket)
        self.absent('one','two')
        self.assertEqual(self.target.put_experience('next','합성 다음').revision,1)

    def test_external_source_writer_causes_import_to_fail_closed(self):
        ticket=self.prepare();path=self.archive._directory.path/'experiences.db'
        with closing(sqlite3.connect(path)) as connection:
            connection.execute('UPDATE experience_history SET payload=?',(b'synthetic external writer',));connection.commit()
        with self.assertRaises(ExperienceArchiveDenied):self.apply(ticket)
        self.absent('one')

    def test_two_prepared_tickets_cannot_reapply_stale_target_state(self):
        first=self.prepare(('one',));second=self.prepare(('two',))
        self.apply(first)
        with self.assertRaises(ExperienceArchiveDenied):self.apply(second)
        self.absent('two')

    def test_ticket_registry_bound(self):
        with patch.object(self.archive,'MAX_IMPORT_TICKETS',2):
            self.prepare();self.prepare()
            with self.assertRaises(ExperienceArchiveDenied):self.prepare()

    def test_existing_generation_work_is_invalidated_by_import(self):
        old=self.target.put_experience('existing','합성 점검을 수행했다.',(RegisteredFact('action',STARSection.ACTION,0,12),))
        old=self.target.confirm_experience(old.experience_id,old.revision,user_confirmed=True)
        q=self.target.set_question('점검 경험을 설명해 주세요.')
        self.target.confirm_question(q.revision,user_confirmed=True)
        self.target.select_experiences(((old.experience_id,old.revision),),user_confirmed=True);self.session.resume()
        pending=self.target.prepare('pending');self.assertEqual(self.target.run(pending,self.token()).status,'completed')
        self.assertEqual(len(self.target.drafts()),1)
        self.apply(self.prepare())
        self.assertEqual(self.target.drafts(),());self.assertTrue(self.session.snapshot().paused)
        with self.assertRaises(InterviewDenied):self.target.run(pending,self.token())
        self.session.resume()
        with self.assertRaises(InterviewDenied):self.target.prepare('after-import')
        self.assertEqual(self.provider.calls,1)

    def test_explicit_reconfirmation_selection_and_question_allow_fake_direction(self):
        receipt,=self.apply(self.prepare());current=receipt.snapshot
        q=self.target.set_question('점검 경험을 설명해 주세요.')
        self.target.confirm_question(q.revision,user_confirmed=True)
        self.target.confirm_experience(current.experience_id,current.revision,user_confirmed=True)
        self.target.select_experiences(((current.experience_id,current.revision),),user_confirmed=True);self.session.resume()
        self.assertEqual(self.target.run(self.target.prepare('after-confirm'),self.token()).status,'completed')
        self.assertEqual(self.provider.calls,1)

    def race(self,mutation):
        ticket=self.prepare();entered=Event();release=Event();started=Event();finished=Event();outcomes=[]
        original=self.target._library.import_unconfirmed
        def import_batch(*args,**kwargs):
            entered.set()
            if not release.wait(3):raise RuntimeError('synthetic timeout')
            return original(*args,**kwargs)
        def importing():
            try:self.apply(ticket);outcomes.append('imported')
            except Exception:outcomes.append('failed')
        def changing():
            started.set()
            try:mutation()
            finally:finished.set()
        with patch.object(self.target._library,'import_unconfirmed',side_effect=import_batch):
            importer=Thread(target=importing);importer.start();self.assertTrue(entered.wait(3))
            changer=Thread(target=changing);changer.start();self.assertTrue(started.wait(3))
            self.assertFalse(finished.wait(.05));release.set();importer.join(3);changer.join(3)
            self.assertFalse(importer.is_alive());self.assertFalse(changer.is_alive())
        self.assertEqual(outcomes,['imported']);self.assertTrue(finished.is_set());self.assertEqual(self.provider.calls,0)

    def test_real_thread_source_delete_serializes_after_memory_import(self):
        self.race(lambda:self.archive.delete_saved('one',user_confirmed=True))
        self.assertFalse(self.target.get_experience('one').confirmed)
        self.assertEqual([h.snapshot.experience_id for h in self.archive.read_saved(user_confirmed=True)],['two'])

    def test_real_thread_stop_serializes_after_memory_import(self):
        self.race(self.session.stop)
        self.assertTrue(self.session.snapshot().closed)


if __name__=='__main__':unittest.main()
