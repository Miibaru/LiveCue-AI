"""Question-specific ID selection; exact registered excerpts, no native IO."""
import json,time,unittest
from unittest.mock import Mock,patch
import test_local_gemma as fixtures
from backend.livecue.providers import interview_prompt
from backend.livecue.providers.contracts import Cancellation
from backend.livecue.domain.experiences import RegisteredFact,STARSection
from backend.livecue.application.synthetic_generation import GenerationCommand,GenerationMode
from backend.livecue.application.interview_cards import InterviewCardProjector
from backend.livecue.application.review_card_wire import encode_review_card,decode_review_card
from backend.livecue.workers.local_engine_wire import LocalEngineError


def short_reply(flow,ids):
    sources=[dict(source_id=s.experience_id,revision=s.revision,facts=[dict(fact_id=f.fact_id,section=f.section.value,
        text=s.text[f.start:f.end],tags=f.tags) for f in s.facts]) for s in flow._selection.experiences]
    mapping={f['fact_id']:'F'+str(n) for n,(s,f) in enumerate(interview_prompt.catalog(dict(sources=sources)),1)}
    return json.dumps(dict(fact_ids=[mapping.get(key,key) for key in ids]))

class InterviewFactSelectionTests(unittest.TestCase):
    def setUp(self):
        for target in ('socket.socket','subprocess.Popen'):
            guard=patch(target,side_effect=AssertionError('native_io_forbidden'));m=guard.start()
            self.addCleanup(guard.stop);self.addCleanup(m.assert_not_called)
        self.fx=fixtures.LocalGemmaTests();self.fx.setUp();self.addCleanup(self.fx.doCleanups)
        self.fx.server.chat=Mock(return_value='{"hold":true}')
        self.flow=self.fx.i
        q=self.flow.set_question('합성 점검에서 맡은 행동과 결과를 설명해 주세요.')
        text='합성 행동 하나.\n합성 행동 둘.\n합성 결과 셋.\n미등록 메모는 공개하지 않는다.'
        self.quotes=('합성 행동 하나.','합성 행동 둘.','합성 결과 셋.')
        facts=tuple(RegisteredFact(key,section,text.index(quote),text.index(quote)+len(quote))
                    for key,section,quote in zip(('a1','a2','r1'),(STARSection.ACTION,STARSection.ACTION,STARSection.RESULT),self.quotes))
        e=self.flow.put_experience('selected',text,tuple(reversed(facts)))
        self.flow.confirm_experience(e.experience_id,e.revision,user_confirmed=True)
        self.flow.select_experiences(((e.experience_id,e.revision),),user_confirmed=True)
        self.flow.confirm_question(q.revision,user_confirmed=True);self.fx.s.resume()
        self.fx.server.chat.return_value=short_reply(self.flow,['r1','a2','a1'])
    def run_command(self):
        return fixtures.worker(lambda:self.fx.service.run(GenerationCommand(GenerationMode.INTERVIEW),self.fx.s.snapshot(),self.fx.token(),user_confirmed=True))
    def card(self):return InterviewCardProjector(self.flow).project(self.flow.drafts()[0],self.fx.token())
    def test_selection_order_survives_local_card_and_wire_with_exact_original_text(self):
        self.assertEqual(self.run_command().status,'completed');card=self.card()
        self.assertEqual([f.fact_id for f in card.experiences[0].facts],['r1','a2','a1'])
        self.assertEqual([f.text for f in card.experiences[0].facts],list(reversed(self.quotes)))
        row=decode_review_card(encode_review_card(card));self.assertEqual(row['protocol_version'],1)
        self.assertEqual([f['fact_id'] for f in row['card']['experiences'][0]['facts']],['r1','a2','a1'])
        prompt=self.fx.server.chat.call_args.args[0]
        self.assertNotIn('미등록 메모',prompt);self.assertNotIn('예를 들어',prompt)
        self.assertIn('합성 점검에서 맡은 행동과 결과',prompt)
        self.assertEqual(set(card.experiences[0].missing_sections),{STARSection.SITUATION,STARSection.TASK})
    def test_unknown_and_duplicate_ids_removed_without_inventing_or_repeating(self):
        row=json.loads(short_reply(self.flow,['r1','unknown','a2','a2','a1']))
        row['fact_ids'][4:4]=[True,{}];self.fx.server.chat.return_value=json.dumps(row)
        self.assertEqual(self.run_command().status,'completed')
        self.assertEqual([f.fact_id for f in self.card().experiences[0].facts],['r1','a2','a1'])
        self.assertEqual(self.fx.provider.interview_diagnostics()['ignored_ids'],4)
    def test_all_invalid_and_explicit_hold_keep_no_direction_draft(self):
        for raw in ('{"fact_ids":["unknown"]}','{"fact_ids":[]}','{"hold":true}'):
            with self.subTest(raw=raw):
                self.fx.server.chat.return_value=raw;self.assertEqual(self.run_command().status,'clarify')
                self.assertFalse(self.flow.drafts())
        self.assertEqual(self.fx.provider.interview_diagnostics()['holds'],3)
    def test_missing_action_is_held_instead_of_autofilling_registered_facts(self):
        self.fx.server.chat.return_value=short_reply(self.flow,['r1'])
        self.assertEqual(self.run_command().status,'clarify');self.assertFalse(self.flow.drafts())
    def test_broken_json_and_unexpected_answer_text_use_existing_template(self):
        for raw in ('not json','{"fact_ids":[]', '{"fact_ids":["a2"],"answer":"지어낸 내용"}', '{"hold":true,"hold":false}'):
            self.fx.server.chat.return_value=raw;self.assertEqual(self.run_command().status,'completed')
            card=self.card();self.assertEqual([f.text for f in card.experiences[0].facts],list(self.quotes))
            self.assertNotIn('지어낸 내용',str(card))
        self.assertEqual(self.fx.provider.interview_diagnostics()['json_fallbacks'],4)
    def test_timeout_uses_template_but_engine_error_is_not_hidden(self):
        for error in (TimeoutError(),LocalEngineError('local_llm_timeout')):
            self.fx.server.chat.side_effect=error;self.assertEqual(self.run_command().status,'completed')
            self.assertEqual([f.text for f in self.card().experiences[0].facts],list(self.quotes))
        self.assertEqual(self.fx.provider.interview_diagnostics()['timeout_fallbacks'],2)
        self.fx.server.chat.side_effect=LocalEngineError('local_llm_failed')
        self.assertNotEqual(self.run_command().status,'completed')
        self.assertEqual(self.fx.provider.interview_diagnostics()['timeout_fallbacks'],2)
    def test_stop_during_timeout_does_not_publish_template(self):
        def fail(*a,**k):self.fx.s.stop();raise TimeoutError()
        self.fx.server.chat.side_effect=fail;self.assertNotEqual(self.run_command().status,'completed')
        self.assertFalse(self.flow._drafts);self.assertEqual(self.fx.provider.interview_diagnostics()['timeout_fallbacks'],0)
    def test_parser_bound_and_duplicate_keys_are_rejected(self):
        for raw in ('x'*4097,'{"hold":false}','{"fact_ids":null}','{"fact_ids":[],"fact_ids":[]}'):
            with self.assertRaises(ValueError):interview_prompt.parse(raw,())
    def test_prompt_fact_budget_and_cross_experience_ids_are_request_scoped(self):
        def source(n):return dict(source_id='e'+str(n),revision=1,facts=[dict(fact_id=f'e{n}a{i}',section='action',text='합성 등록 사실') for i in range(16)])
        data=dict(sources=[source(i) for i in range(4)],required_tags=[])
        rows=interview_prompt.catalog(data);self.assertEqual(len(rows),12)
        self.assertEqual({s['source_id'] for s,f in rows},{'e0','e1','e2','e3'})
        self.assertEqual([s['source_id'] for s,f in rows],sorted(s['source_id'] for s,f in rows))
        for s in data['sources']:s['facts']=[dict(fact_id='same',section='action',text='합성 등록 사실')]
        rows=interview_prompt.catalog(data);self.assertEqual(len(rows),4)
        chosen,ignored=interview_prompt.parse('{"fact_ids":["F1","F2"]}',rows)
        self.assertEqual([s['source_id'] for s,f in chosen],['e0','e1']);self.assertEqual(ignored,0)
        self.assertIsNone(interview_prompt.groups(data,()))
