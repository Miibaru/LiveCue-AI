from dataclasses import replace
from pathlib import Path
import sys
from threading import Barrier,Thread
import unittest
from unittest.mock import patch

ROOT=Path(__file__).resolve().parents[1];sys.path.insert(0,str(ROOT))
from backend.livecue.domain.experiences import ExperienceLibrary,ExperienceDenied,RegisteredFact,STARSection


class ExperienceTests(unittest.TestCase):
    def setUp(self):self.lib=ExperienceLibrary();self.addCleanup(self.lib.close)
    def put(self,id='experience-1',text='합성😀 점검을 수행했다. 결과는 기록했다.'):
        end=text.index('.')+1 if '.' in text else min(len(text),400)
        return self.lib.put(id,text,(RegisteredFact('action',STARSection.ACTION,0,end,('testing',)),))
    def ready(self,id='experience-1'):
        s=self.put(id);return self.lib.confirm(id,s.revision,user_confirmed=True)
    def selected(self,s):return self.lib.select(((s.experience_id,s.revision),),user_confirmed=True)
    def test_original_fact_quote_codepoints_and_missing_star_not_filled(self):
        s=self.put();self.assertEqual(s.quote('action'),'합성😀 점검을 수행했다.')
        self.assertEqual(set(s.missing_sections),{'situation','task','result'});self.assertFalse(s.confirmed)
        self.assertNotIn(s.text,repr(s));self.assertNotIn('수행했다',repr(s.facts))
    def test_explicit_fact_confirmation_and_selection_are_separate(self):
        s=self.put()
        with self.assertRaises(ExperienceDenied):self.lib.confirm(s.experience_id,s.revision)
        with self.assertRaises(ExperienceDenied):self.selected(s)
        confirmed=self.lib.confirm(s.experience_id,s.revision,user_confirmed=True)
        self.assertTrue(confirmed.confirmed);self.assertEqual(confirmed.revision,s.revision)
        with self.assertRaises(ExperienceDenied):self.lib.select(((s.experience_id,s.revision),))
        self.assertTrue(self.lib.validate_selection(self.selected(confirmed)))
    def test_no_action_fact_cannot_be_confirmed_or_invented(self):
        s=self.lib.put('empty','합성 결과만 기록했다.',(RegisteredFact('result',STARSection.RESULT,0,3),))
        with self.assertRaises(ExperienceDenied):self.lib.confirm('empty',s.revision,user_confirmed=True)
        self.assertEqual(s.missing_sections,('situation','task','action'))
    def test_invalid_fact_schema_span_tags_and_duplicate_ids_rejected(self):
        text='합성 점검';good=RegisteredFact('fact',STARSection.ACTION,0,2)
        for fact in [replace(good,start=True),replace(good,end=99),replace(good,start=3,end=2),replace(good,section='action'),replace(good,tags=('UPPER',)),replace(good,tags=('same','same')),replace(good,fact_id='../path')]:
            with self.assertRaises(ExperienceDenied):self.lib.put('bad',text,(fact,))
        for facts in [[good],(good,good),tuple(replace(good,fact_id='f'+str(i)) for i in range(17))]:
            with self.assertRaises(ExperienceDenied):self.lib.put('bad',text,facts)
        with self.assertRaises(ExperienceDenied):self.lib.put('bad',' '*3,(good,))
    def test_body_limits_invalid_unicode_and_control_characters(self):
        for text in ['', '\ud800','x\x00y','x'*2001]:
            with self.assertRaises(ExperienceDenied):self.lib.put('bad',text)
        for id in ['../path',True,[]]:
            with self.assertRaises(ExperienceDenied):self.lib.put(id,'합성')
    def test_identical_edit_resets_confirmation_and_invalidates_selection(self):
        s=self.ready();selection=self.selected(s)
        new=self.lib.put(s.experience_id,s.text,s.facts,expected_revision=s.revision)
        self.assertFalse(new.confirmed);self.assertIsNone(new.confirmation_revision);self.assertGreater(new.revision,s.revision)
        with self.assertRaises(ExperienceDenied):self.lib.validate_selection(selection)
        with self.assertRaises(ExperienceDenied):self.selected(new)
    def test_tag_only_edit_also_requires_new_confirmation(self):
        s=self.ready();selection=self.selected(s)
        new=self.lib.put(s.experience_id,s.text,(replace(s.facts[0],tags=('review',)),),expected_revision=s.revision)
        self.assertFalse(new.confirmed)
        with self.assertRaises(ExperienceDenied):self.lib.validate_selection(selection)
    def test_delete_recreate_does_not_revive_old_selection_or_revision(self):
        s=self.ready();selection=self.selected(s);self.lib.delete(s.experience_id,expected_revision=s.revision);new=self.ready()
        self.assertGreater(new.revision,s.revision)
        with self.assertRaises(ExperienceDenied):self.lib.validate_selection(selection)
    def test_confirmation_revocation_and_reconfirmation_cannot_revive_token(self):
        s=self.ready();selection=self.selected(s)
        revoked=self.lib.revoke_confirmation(s.experience_id,s.revision);self.assertFalse(revoked.confirmed)
        again=self.lib.confirm(s.experience_id,s.revision,user_confirmed=True)
        self.assertGreater(again.confirmation_revision,s.confirmation_revision)
        with self.assertRaises(ExperienceDenied):self.lib.validate_selection(selection)
    def test_copied_and_foreign_same_ids_selection_denied(self):
        s=self.ready();selection=self.selected(s);other=ExperienceLibrary();self.addCleanup(other.close)
        o=other.put(s.experience_id,s.text,s.facts);other.confirm(o.experience_id,o.revision,user_confirmed=True)
        with self.assertRaises(ExperienceDenied):self.lib.validate_selection(replace(selection))
        with self.assertRaises(ExperienceDenied):other.validate_selection(selection)
    def test_failed_update_and_bad_selection_preserve_valid_selection(self):
        s=self.ready();selection=self.selected(s)
        with self.assertRaises(ExperienceDenied):self.lib.put(s.experience_id,'새 합성',expected_revision=999)
        for revisions in [((s.experience_id,True),),((s.experience_id,s.revision),)*2,(('missing',1),)]:
            with self.assertRaises(ExperienceDenied):self.lib.select(revisions,user_confirmed=True)
        self.assertTrue(self.lib.validate_selection(selection))
    def test_selection_count_and_total_text_are_bounded(self):
        sources=[]
        for i in range(5):
            s=self.put('e'+str(i),'가'*2000);sources.append(self.lib.confirm(s.experience_id,s.revision,user_confirmed=True))
        with self.assertRaises(ExperienceDenied):self.lib.select(tuple((s.experience_id,s.revision) for s in sources),user_confirmed=True)
        with self.assertRaises(ExperienceDenied):self.lib.select(tuple((s.experience_id,s.revision) for s in sources[:4]),user_confirmed=True)
        token=self.lib.select(tuple((s.experience_id,s.revision) for s in sources[:3]),user_confirmed=True)
        self.assertTrue(self.lib.validate_selection(token))
    def test_empty_selection_clears_previous_and_cannot_generate_by_default(self):
        s=self.ready();old=self.selected(s);empty=self.lib.select((),user_confirmed=True)
        with self.assertRaises(ExperienceDenied):self.lib.validate_selection(old)
        with self.assertRaises(ExperienceDenied):self.lib.validate_selection(empty)
        self.assertTrue(self.lib.validate_selection(empty,allow_empty=True))
    def test_two_writers_same_revision_only_one_commits(self):
        s=self.ready();barrier=Barrier(2);results=[];errors=[]
        def write(text):
            barrier.wait()
            try:results.append(self.lib.put(s.experience_id,text,(),expected_revision=s.revision))
            except ExperienceDenied:errors.append('denied')
        threads=[Thread(target=write,args=(v,)) for v in ['합성 A','합성 B']]
        for t in threads:t.start()
        for t in threads:t.join(2)
        self.assertFalse(any(t.is_alive() for t in threads));self.assertEqual(len(results),1);self.assertEqual(errors,['denied'])
    def test_capacity_and_close_are_fail_closed_without_files(self):
        with patch('builtins.open',side_effect=AssertionError('No files')),patch.object(ExperienceLibrary,'MAX_EXPERIENCES',1):
            s=self.ready()
            with self.assertRaises(ExperienceDenied):self.put('extra')
            selection=self.selected(s);self.lib.close();self.lib.close()
            for action in [lambda:self.lib.validate_selection(selection),lambda:self.ready(),lambda:self.lib.get(s.experience_id)]:
                with self.assertRaises(ExperienceDenied):action()


if __name__=='__main__':unittest.main()
