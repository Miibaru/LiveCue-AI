"""Request-local F numbers and registered STAR availability, all providers fake."""
import json,unittest
import test_interview_fact_selection as fixtures
from backend.livecue.providers import interview_prompt
from backend.livecue.domain.experiences import RegisteredFact,STARSection
from backend.livecue.application.review_card_wire import encode_review_card,decode_review_card


class ShortNumberTests(unittest.TestCase):
    def rows(self):
        return tuple((dict(source_id='original-experience-'+str(n),revision=1),
            dict(fact_id='same-original-fact',section='action',text='등록 원문 '+str(n))) for n in range(2))
    def test_prompt_hides_original_ids_and_maps_duplicate_original_ids_by_pair(self):
        rows=self.rows();prompt=interview_prompt.build('확인된 질문',rows)
        self.assertIn('interview-fact-selection-v2',prompt)
        self.assertNotIn('original-experience',prompt);self.assertNotIn('same-original-fact',prompt)
        self.assertIn('"fact_id":"F1"',prompt);self.assertIn('"fact_id":"F2"',prompt)
        chosen,ignored=interview_prompt.parse('{"fact_ids":["F2","F1"]}',rows)
        self.assertEqual(chosen,(rows[1],rows[0]));self.assertEqual(ignored,0)
    def test_out_of_range_noncanonical_original_and_duplicate_numbers_are_ignored(self):
        chosen,ignored=interview_prompt.parse(json.dumps(dict(fact_ids=['F2','F0','F13','F01','F2','same-original-fact',1])),self.rows())
        self.assertEqual(chosen,(self.rows()[1],));self.assertEqual(ignored,6)
    def test_number_table_is_recreated_for_each_request(self):
        first=self.rows();second=tuple(reversed(first))
        self.assertEqual(interview_prompt.parse('{"fact_ids":["F1"]}',first)[0],(first[0],))
        self.assertEqual(interview_prompt.parse('{"fact_ids":["F1"]}',second)[0],(second[0],))


class RegisteredMissingSectionsTests(unittest.TestCase):
    setUp=fixtures.InterviewFactSelectionTests.setUp
    run_command=fixtures.InterviewFactSelectionTests.run_command
    card=fixtures.InterviewFactSelectionTests.card
    def register(self,sections):
        quotes=['합성 등록 원문 '+str(n)+'.' for n in range(len(sections))];text='\n'.join(quotes)
        facts=tuple(RegisteredFact('fact'+str(n),section,text.index(quote),text.index(quote)+len(quote)) for n,(section,quote) in enumerate(zip(sections,quotes)))
        e=self.flow.put_experience('new',text,facts);self.flow.confirm_experience(e.experience_id,e.revision,user_confirmed=True)
        self.flow.select_experiences(((e.experience_id,e.revision),),user_confirmed=True);self.fx.s.resume()
    def test_registered_unselected_sections_are_not_missing_but_template_is_unchanged(self):
        self.register([STARSection.ACTION]+[STARSection.RESULT]*7+[STARSection.SITUATION,STARSection.TASK])
        self.fx.server.chat.return_value='{"fact_ids":["F1"]}'
        self.assertEqual(self.run_command().status,'completed');card=self.card()
        self.assertEqual(len(card.experiences[0].facts),1);self.assertEqual(card.experiences[0].missing_sections,())
        wire=decode_review_card(encode_review_card(card));self.assertEqual(wire['protocol_version'],1)
        self.fx.server.chat.return_value='broken-json';self.assertEqual(self.run_command().status,'completed')
        self.assertEqual(set(self.card().experiences[0].missing_sections),{STARSection.SITUATION,STARSection.TASK})
    def test_unregistered_result_stays_missing_when_other_registered_sections_are_unselected(self):
        self.register([STARSection.SITUATION,STARSection.TASK,STARSection.ACTION])
        self.fx.server.chat.return_value='{"fact_ids":["F3"]}'
        self.assertEqual(self.run_command().status,'completed')
        self.assertEqual(self.card().experiences[0].missing_sections,(STARSection.RESULT,))
