import json
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

ROOT=Path(__file__).resolve().parents[1];sys.path.insert(0,str(ROOT));sys.path.insert(0,str(ROOT/'scripts'))

from backend.livecue.application.engine_session import EngineSession,SimulationRegistry
from backend.livecue.application.experience_interview import ExperienceInterview,InterviewDenied
from backend.livecue.application.experience_archive import ExperienceArchive
from backend.livecue.application.experience_branch_archive import ExperienceBranchArchive,BranchArchiveDenied
from backend.livecue.domain.engines import LLMEngine,LLMSettings
from backend.livecue.domain.experiences import ExperienceDenied
from experience_contract_v2 import encode,validate
from synthetic_interview import SyntheticInterviewProvider
import test_branch_creation as fixtures


class SavedInterviewIntegrationTests(unittest.TestCase):
    def setUp(self):
        self.fixture=fixtures.BranchCreationTests('test_owned_current_plan_creates_copy_with_saving_off_and_original_unchanged')
        self.addCleanup(self.fixture.doCleanups);self.fixture.setUp();self.branch=self.fixture.create()
        self.flow=self.fixture.flow;self.session=self.fixture.session;self.provider=self.fixture.fixture.provider
        self.token=self.fixture.fixture.token;self.base=self.flow.get_experience('one')

    def question(self):
        question=self.flow.set_question('검증 작업 경험을 설명해 주세요.')
        self.flow.confirm_question(question.revision,user_confirmed=True);return question
    def ready(self):
        current=self.flow.get_experience('one')
        if not current.confirmed:current=self.flow.confirm_experience('one',current.revision,user_confirmed=True)
        self.question();self.flow.select_experiences((('one',current.revision),),user_confirmed=True)
        self.session.resume();return current
    def run_direction(self,name='direction'):
        return self.flow.run(self.flow.prepare(name,required_tags=('testing',)),self.token())

    def test_historical_confirmation_and_created_copy_do_not_authorize_generation(self):
        self.question();self.session.resume()
        with self.assertRaises(ExperienceDenied):self.flow.select_experiences((('one',self.base.revision),),user_confirmed=True)
        with self.assertRaises(InterviewDenied):self.flow.prepare('unconfirmed')
        self.assertTrue(any(h.historically_confirmed for h in self.branch.read_saved(user_confirmed=True).history))
        self.assertEqual(self.provider.calls,0);self.assertEqual(self.flow.drafts(),())

    def test_current_confirmation_and_selection_use_live_not_canonical_revision(self):
        current=self.ready();self.branch.set_choice(True,user_confirmed=True)
        self.branch.save(current,self.token(),user_confirmed=True)
        self.assertEqual(self.branch.read_saved(user_confirmed=True).history[-1].snapshot.revision,4)
        self.assertEqual(self.run_direction().status,'completed');draft,=self.flow.drafts()
        self.assertEqual(draft.facts[0].revision,1);self.assertEqual(draft.facts[0].quote,current.quote('action'))
        self.assertEqual(self.provider.payloads[0]['sources'][0]['revision'],1)
        payload=json.dumps(self.provider.payloads[0],ensure_ascii=False)
        self.assertNotIn('미등록 메모',payload);self.assertNotIn('two',payload)
        self.assertTrue(draft.review_required);self.assertEqual(self.fixture.source_hash(),self.fixture.original_hash)

    def test_storage_on_and_saved_confirmation_do_not_confirm_question(self):
        confirmed=self.flow.confirm_experience('one',self.base.revision,user_confirmed=True)
        self.branch.set_choice(True,user_confirmed=True);self.branch.save(confirmed,self.token(),user_confirmed=True)
        self.flow.set_question('합성 미확인 질문');self.flow.select_experiences((('one',1),),user_confirmed=True);self.session.resume()
        with self.assertRaises(InterviewDenied):self.flow.prepare('unconfirmed-question')
        self.assertEqual(self.provider.calls,0)

    def test_edit_saved_unconfirmed_then_confirm_requires_new_selection_and_ticket(self):
        self.ready();old=self.flow.prepare('old');self.branch.set_choice(True,user_confirmed=True)
        text=self.base.text.replace('3개','7개')
        edited=self.flow.put_experience('one',text,self.base.facts,expected_revision=self.base.revision)
        self.branch.save(edited,self.token(),user_confirmed=True)
        with self.assertRaises(InterviewDenied):self.flow.run(old,self.token())
        self.assertEqual(self.provider.calls,0);self.assertEqual(self.flow.drafts(),())
        confirmed=self.flow.confirm_experience('one',edited.revision,user_confirmed=True)
        self.branch.save(confirmed,self.token(),user_confirmed=True);self.session.resume()
        with self.assertRaises(InterviewDenied):self.flow.prepare('selection-required')
        self.flow.select_experiences((('one',edited.revision),),user_confirmed=True);self.session.resume()
        self.assertEqual(self.run_direction('new').status,'completed')
        self.assertEqual(self.flow.drafts()[0].facts[0].revision,2)
        self.assertEqual(self.branch.read_saved(user_confirmed=True).history[-1].snapshot.revision,5)

    def test_provider_cannot_use_canonical_revision_as_live_fact_revision(self):
        self.ready();self.provider.mutate=lambda data:data['star'][0].update(revision=4)
        self.assertEqual(self.run_direction().status,'rejected');self.assertEqual(self.flow.drafts(),())

    def test_revoking_live_confirmation_invalidates_draft_but_preserves_saved_history(self):
        current=self.ready();self.branch.set_choice(True,user_confirmed=True);self.branch.save(current,self.token(),user_confirmed=True)
        self.run_direction();history=self.branch.read_saved(user_confirmed=True)
        self.flow.revoke_experience('one',current.revision)
        self.assertEqual(self.flow.drafts(),());self.assertTrue(self.session.snapshot().paused)
        self.assertEqual(self.branch.read_saved(user_confirmed=True),history)
        self.branch.save(self.flow.get_experience('one'),self.token(),user_confirmed=True)
        self.assertFalse(self.branch.read_saved(user_confirmed=True).history[-1].historically_confirmed)

    def test_inflight_live_revocation_discards_result_even_with_saved_confirmation(self):
        current=self.ready();self.branch.set_choice(True,user_confirmed=True);self.branch.save(current,self.token(),user_confirmed=True)
        self.provider.before_return=lambda _:self.flow.revoke_experience('one',current.revision)
        self.assertEqual(self.run_direction().status,'discarded');self.assertEqual(self.flow.drafts(),())
        self.assertTrue(self.branch.read_saved(user_confirmed=True).history[-1].historically_confirmed)

    def test_copy_delete_does_not_revoke_live_facts_or_confirmed_selection(self):
        current=self.ready();self.assertEqual(self.run_direction().status,'completed');draft=self.flow.drafts()[0]
        self.branch.delete_saved(user_confirmed=True)
        self.assertEqual(self.flow.drafts(),(draft,));self.assertIs(self.flow.get_experience('one'),current)
        self.assertEqual(self.run_direction('still-live').status,'completed');self.assertIsNone(self.branch.read_saved(user_confirmed=True))

    def test_inflight_copy_delete_alone_does_not_forge_or_cancel_live_fact_authority(self):
        self.ready();self.provider.before_return=lambda _:self.branch.delete_saved(user_confirmed=True)
        self.assertEqual(self.run_direction().status,'completed');self.assertEqual(len(self.flow.drafts()),1)
        self.assertIsNone(self.branch.read_saved(user_confirmed=True))

    def test_reopen_only_cannot_populate_new_workflow_or_generate(self):
        current=self.ready();self.branch.set_choice(True,user_confirmed=True);self.branch.save(current,self.token(),user_confirmed=True)
        self.branch.close();reopened=ExperienceBranchArchive.open_existing(self.fixture.root,'branch',user_confirmed=True);self.addCleanup(reopened.close)
        flow,session,provider=self.fixture.fixture.flow();question=flow.set_question('합성 질문')
        flow.confirm_question(question.revision,user_confirmed=True);session.resume()
        self.assertFalse(reopened.read_saved(user_confirmed=True).history[-1].snapshot.confirmed)
        with self.assertRaises(ExperienceDenied):flow.get_experience('one')
        with self.assertRaises(InterviewDenied):flow.prepare('history-not-authority')
        self.assertEqual(provider.calls,0)

    def test_failed_storage_is_not_false_revocation_of_current_confirmed_fact(self):
        current=self.ready();self.branch.set_choice(True,user_confirmed=True)
        with patch.object(self.branch._store,'_commit',side_effect=OSError('synthetic failure')):
            with self.assertRaises(BranchArchiveDenied):self.branch.save(current,self.token(),user_confirmed=True)
        self.assertIs(self.flow.get_experience('one'),current)
        self.assertEqual(self.run_direction().status,'completed')
        with self.assertRaises(BranchArchiveDenied):self.branch.read_saved(user_confirmed=True)

    def test_cloud_selection_with_saved_facts_does_not_bypass_common_policy(self):
        self.fixture.source.close();cloud=SyntheticInterviewProvider(LLMEngine.GEMINI)
        session=EngineSession('synthetic-cloud',SimulationRegistry(llm=(cloud,)))
        flow=ExperienceInterview(session,encoder=encode,validator=validate);self.addCleanup(flow.close)
        source=ExperienceArchive.open_existing(flow,session,self.fixture.root,'private',user_confirmed=True);self.addCleanup(source.close)
        receipt,=source.apply_import(source.prepare_import(('one',),user_confirmed=True),self.token(),user_confirmed=True)
        plan=source.prepare_branch((receipt,),self.token(),user_confirmed=True)
        branch=ExperienceBranchArchive.create(source,plan,self.fixture.root,'cloud-copy',self.token(),user_confirmed=True);self.addCleanup(branch.close)
        confirmed=flow.confirm_experience('one',receipt.snapshot.revision,user_confirmed=True)
        branch.set_choice(True,user_confirmed=True);branch.save(confirmed,self.token(),user_confirmed=True)
        session.update_llm(LLMSettings(LLMEngine.GEMINI,'synthetic-model','fixed-revision','cloud'),expected_revision=session.snapshot().config_revision)
        question=flow.set_question('합성 질문');flow.confirm_question(question.revision,user_confirmed=True)
        flow.select_experiences((('one',confirmed.revision),),user_confirmed=True);session.resume()
        result=flow.run(flow.prepare('no-external-permission'),self.token())
        self.assertEqual((result.status,result.code),('denied','external_policy_required'))
        self.assertEqual(cloud.calls,0);self.assertEqual(cloud.payloads,[]);self.assertEqual(flow.drafts(),())


if __name__=='__main__':unittest.main()
