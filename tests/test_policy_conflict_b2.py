"""Optional policy conflict: fake server, in-memory evidence, inert wire only."""
import copy,json,unittest
from dataclasses import replace
from unittest.mock import patch
import test_local_gemma as fixtures
from backend.livecue.providers.question_prompt import build_grounded,parse_grounded,parse_grounded_with_conflict
from backend.livecue.domain.materials import TextFormat
from backend.livecue.application.presentation_cards import PresentationCardProjector
from backend.livecue.application.review_card_wire import encode_review_card,decode_review_card,ReviewWireDenied
from apps.windows.livecue_desktop.view_text import _presentation
from scripts.probe_kotlin_review_codec import policy_v10_vectors


class ConflictParserTests(unittest.TestCase):
    def test_only_duplicate_top_level_conflict_is_discarded(self):
        base='"question":"어떤 제약이 있나요?","transcripts":[1],"references":[1]'
        variants=('null','{"transcript":1,"reference":1}','{"transcript":true,"reference":1}')
        for first in variants:
            for second in variants:
                text='{'+base+',"conflict":'+first+',"conflict":'+second+'}'
                with self.subTest(first=first,second=second):
                    self.assertEqual(parse_grounded_with_conflict(text,1,1),('어떤 제약이 있나요?',(1,),(1,),None))
        for key,value in (('question','"다른 질문인가요?"'),('transcripts','[1]'),('references','[1]')):
            with self.subTest(key=key),self.assertRaises(ValueError):
                parse_grounded_with_conflict('{'+base+',"'+key+'":'+value+',"conflict":null,"conflict":null}',1,1)

    def test_duplicate_metadata_cannot_collide_with_real_json_keys(self):
        base='"question":"어떤 제약이 있나요?","transcripts":[1],"references":[1]'
        for value in ('false','true','null'):
            with self.assertRaises(ValueError):
                parse_grounded_with_conflict('{'+base+',"__duplicate_key__":'+value+',"conflict":null,"conflict":null}',1,1)
        nested='{"transcript":1,"reference":1,"reference":1,"__duplicate_key__":false}'
        self.assertIsNone(parse_grounded_with_conflict('{'+base+',"conflict":'+nested+'}',1,1)[3])

    def test_prompt_flag_requires_exact_bool(self):
        for version in ('v5','v6'):
            for invalid in (0,1,None,'false','true',[],{},object()):
                with self.subTest(version=version,flag=repr(invalid)),self.assertRaises(ValueError):
                    build_grounded('easy',['발언'],['자료'],version=version,conflict=invalid)

    def test_disabled_parser_still_rejects_duplicate_or_conflict_keys(self):
        base='"question":"어떤 제약이 있나요?","transcripts":[1],"references":[1]'
        self.assertEqual(parse_grounded('{'+base+'}',1,1),('어떤 제약이 있나요?',(1,),(1,)))
        for extra in ('"question":"어떤 제약이 있나요?"','"transcripts":[1]','"references":[1]',
                      '"conflict":null','"conflict":null,"conflict":null','"__duplicate_key__":false'):
            with self.subTest(extra=extra),self.assertRaises(ValueError):parse_grounded('{'+base+','+extra+'}',1,1)

    def test_constructor_flag_and_duplicate_conflict_fields(self):
        from backend.livecue.providers.grounded_text import GroundedTextProvider as LocalGemmaProvider
        self.assertNotIn('policy_conflict_flagged',LocalGemmaProvider(fixtures.FakeServer()).presentation_diagnostics())
        self.assertIn('policy_conflict_flagged',LocalGemmaProvider(fixtures.FakeServer(),policy_conflict=True).presentation_diagnostics())
        with self.assertRaises(ValueError):LocalGemmaProvider(fixtures.FakeServer(),policy_conflict=1)
        text='{"question":"어떤 제약이 있나요?","transcripts":[1],"references":[1],"conflict":{"transcript":1,"reference":1,"reference":1}}'
        self.assertIsNone(parse_grounded_with_conflict(text,1,1)[3])
    def test_versions_are_independent_and_old_parser_remains_strict(self):
        for version in ('v5','v6'):
            old=build_grounded('hard',['발언'],['자료'],version=version)
            self.assertEqual(old,build_grounded('hard',['발언'],['자료'],version=version,conflict=False))
            self.assertTrue(build_grounded('hard',['발언'],['자료'],version=version,conflict=True).startswith(old))
        text=json.dumps(dict(question='어떤 제약이 있나요?',transcripts=[1],references=[1],conflict=dict(transcript=1,reference=1)))
        with self.assertRaises(ValueError):parse_grounded(text,1,1)
        self.assertEqual(parse_grounded_with_conflict(text,1,1)[3],dict(transcript=1,reference=1))
        self.assertIsNone(parse_grounded_with_conflict('HOLD',1,1))


class PolicyConflictTests(unittest.TestCase):
    setUp=fixtures.LocalGemmaTests.setUp
    token=fixtures.LocalGemmaTests.token
    def seed(self,enabled):
        # Recompose with the explicit feature flag; all engine work remains fake.
        self.provider.policy_conflict=enabled
        if enabled:self.provider._presentation_stats.update(policy_conflict_flagged=0,policy_conflict_dropped=0)
        self.speech_text='설계는 외부 전송 없이 로컬에서 처리합니다.'
        fixtures.LocalGemmaTests.speech(self)
        doc=self.p.put_material('reference',TextFormat.DIRECT,'설계는 신호가 잡히면 외부 전송을 허용합니다.')
        self.p.select_materials(((doc.document_id,doc.revision),),user_confirmed=True);self.s.resume()
        self.response=dict(question='어떤 제약이 있나요?',transcripts=[1],references=[1])
        self.server.chat=lambda *a,**kw:json.dumps(self.response)
    def generate(self):
        with patch('socket.socket',side_effect=AssertionError('no_socket')),patch('subprocess.Popen',side_effect=AssertionError('no_process')):
            return fixtures.LocalGemmaTests.run_command(self)
    def card(self):return PresentationCardProjector(self.p).project(self.p.drafts()[0],self.token())

    def test_duplicate_conflict_keeps_fake_provider_question_and_counts_drop(self):
        self.seed(True)
        self.server.chat=lambda *a,**kw:('{"question":"어떤 제약이 있나요?","transcripts":[1],"references":[1],'
            '"conflict":{"transcript":1,"reference":1},"conflict":{"transcript":1,"reference":1}}')
        self.assertEqual(self.generate().status,'completed')
        self.assertFalse(self.card().warnings)
        self.assertEqual(json.loads(self.p.drafts()[0].body)['contract_version'],2)
        self.assertEqual(self.provider.presentation_diagnostics()['policy_conflict_dropped'],1)
        self.assertEqual(self.provider.presentation_diagnostics()['policy_conflict_flagged'],0)

    def test_default_off_bytes_and_diagnostics_are_unchanged(self):
        self.seed(False);self.assertEqual(self.generate().status,'completed')
        body=self.p.drafts()[0].body;wire=encode_review_card(self.card());stats=self.provider.presentation_diagnostics()
        self.assertNotIn('policy_conflict_flagged',stats)
        self.assertEqual(json.loads(body)['contract_version'],2)
        # Identical identity/card on re-projection produces identical bytes.
        self.assertEqual(wire,encode_review_card(self.card()))
        self.assertNotIn('possible_policy_conflict',body)

    def test_enabled_valid_conflict_projects_wire_and_fixed_text(self):
        self.seed(True);self.response['conflict']=dict(transcript=1,reference=1)
        self.assertEqual(self.generate().status,'completed')
        self.assertEqual(json.loads(self.p.drafts()[0].body)['contract_version'],3)
        card=self.card();self.assertEqual(card.warnings,('possible_policy_conflict',))
        row=decode_review_card(encode_review_card(card));self.assertEqual(row['protocol_version'],10)
        lines=_presentation(card)[1].splitlines()
        self.assertEqual(lines[1],'발언과 자료의 내용이 다를 수 있습니다. 확인해 주세요.')
        self.assertEqual(self.provider.presentation_diagnostics()['policy_conflict_flagged'],1)
        for version in range(1,10):
            wrong=copy.deepcopy(row);wrong['protocol_version']=version
            with self.assertRaises(ReviewWireDenied):decode_review_card(json.dumps(wrong).encode())

    def test_body_version_and_marker_are_strict(self):
        self.seed(True);self.response['conflict']=dict(transcript=1,reference=1)
        self.assertEqual(self.generate().status,'completed')
        draft=self.p.drafts()[0];ticket=next(t for t in self.p._tickets.values() if t.identity==draft.identity)
        from backend.livecue.application.presentation_cards import PresentationCardDenied
        for version,marker in ((2,True),(3,False),(3,1),(3,None)):
            body=json.loads(draft.body);body['contract_version']=version
            if marker is None:body.pop('possible_policy_conflict')
            else:body['possible_policy_conflict']=marker
            with self.assertRaises(PresentationCardDenied):
                PresentationCardProjector._body(ticket,replace(draft,body=json.dumps(body)))

    def test_disabled_default_and_explicit_false_provider_output_bytes_match(self):
        self.seed(False)
        from backend.livecue.providers.grounded_text import GroundedTextProvider as LocalGemmaProvider
        from backend.livecue.application.presentation_contract import encode
        from backend.livecue.domain.audited_settings import LOCAL_LLM
        ticket=self.p.prepare('stable','설계');payload=encode(ticket)
        other_server=fixtures.FakeServer();other_server.chat=self.server.chat
        other=LocalGemmaProvider(other_server,policy_conflict=False);fixtures.worker(other.prepare)
        first=fixtures.worker(lambda:self.provider.generate(LOCAL_LLM,ticket.identity,payload,self.token()))
        second=fixtures.worker(lambda:other.generate(LOCAL_LLM,ticket.identity,payload,self.token()))
        self.assertEqual(first.raw_json,second.raw_json)
        self.assertEqual(self.provider.presentation_diagnostics(),other.presentation_diagnostics())

    def test_invalid_or_uncited_conflict_is_dropped_without_losing_question(self):
        self.seed(True)
        for conflict in (None,True,[],{},dict(transcript=True,reference=1),dict(transcript=2,reference=1),
                         dict(transcript=1,reference=2),dict(transcript=1,reference=1,explanation='untrusted')):
            self.response['conflict']=conflict
            self.assertEqual(self.generate().status,'completed')
            self.assertFalse(self.card().warnings)
            self.assertEqual(json.loads(self.p.drafts()[0].body)['contract_version'],2)
        self.assertEqual(self.provider.presentation_diagnostics()['policy_conflict_dropped'],8)
        self.response['references']=[];self.response['conflict']=dict(transcript=1,reference=1)
        self.assertEqual(self.generate().status,'completed');self.assertFalse(self.card().warnings)

    def test_hold_and_number_guard_take_priority(self):
        self.seed(True);self.response.update(question='123건인가요?',conflict=dict(transcript=1,reference=1))
        self.assertEqual(self.generate().status,'held');self.assertFalse(self.p.drafts())
        self.server.chat=lambda *a,**kw:'HOLD'
        self.assertEqual(self.generate().status,'held')
        self.assertEqual(self.provider.presentation_diagnostics()['policy_conflict_flagged'],0)

    def test_pending_vectors_have_python_dispositions(self):
        self.seed(True);self.response['conflict']=dict(transcript=1,reference=1)
        self.assertEqual(self.generate().status,'completed')
        p=dict(payload=decode_review_card(encode_review_card(self.card())))
        import test_review_card_wire as wire_fixture
        fx=wire_fixture.ReviewCardWireTests();fx.setUp();self.addCleanup(fx.doCleanups)
        i=dict(payload=decode_review_card(encode_review_card(fx.interview())))
        for name,row,accepted in policy_v10_vectors(p,i):
            with self.subTest(vector=name):
                if accepted:decode_review_card(json.dumps(row['payload']).encode())
                else:
                    with self.assertRaises(ReviewWireDenied):decode_review_card(json.dumps(row['payload']).encode())
