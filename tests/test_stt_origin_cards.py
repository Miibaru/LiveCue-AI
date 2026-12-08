"""Owned synthetic STT provenance: projection, v6 contract and protected opt-in."""
import copy
from dataclasses import replace
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
from test_stt_workflow import HandoffFixture,worker
from backend.livecue.application.presentation_cards import PresentationCardProjector,PresentationCardDenied
from backend.livecue.application.review_card_wire import encode_review_card,decode_review_card,ReviewWireDenied
from backend.livecue.application.material_archive import MaterialDraftArchive,MaterialArchiveDenied
from backend.livecue.application.session_archive import StorageChoice
from backend.livecue.application.manual_input_editor import ManualInputEditor,ManualInputCommand,ManualInputAction
from backend.livecue.application.experience_interview import ExperienceInterview
from backend.livecue.providers.contracts import TranscriptEvent
from apps.windows.livecue_desktop.view_text import _presentation
from archive_protection_fake import fake_protection_type
from test_private_directory import FakeDirectorySecurity

class STTOriginTests(HandoffFixture):
    def card(self):
        self.ticket,self.review=self.draft()
        return PresentationCardProjector(self.flow).project(self.review,self.token())
    def row(self):return decode_review_card(encode_review_card(self.card()))
    def test_current_owned_origin_is_captured_and_projected_with_v6(self):
        self.ingest();row=self.row()
        self.assertEqual(row['protocol_version'],6)
        self.assertEqual(row['card']['transcript_evidence'][0]['origin'],'simulated_stt')
        self.assertEqual(self.ticket.transcript_origins,(('segment1',1,'simulated_stt'),))
    def test_all_old_versions_deny_simulated_origin_instead_of_dropping_it(self):
        self.ingest();row=self.row()
        for v in (1,2,3,4,5,True,7):
            bad=copy.deepcopy(row);bad['protocol_version']=v
            with self.subTest(v=v),self.assertRaises(ReviewWireDenied):decode_review_card(json.dumps(bad).encode())
    def test_v6_requires_simulated_evidence_and_strict_origin_enum(self):
        self.ingest();row=self.row()
        for origin in ('manual_confirmed','transcript','real_stt','',None):
            bad=copy.deepcopy(row);bad['card']['transcript_evidence'][0]['origin']=origin
            with self.subTest(origin=origin),self.assertRaises(ReviewWireDenied):decode_review_card(json.dumps(bad).encode())
    def test_mixed_manual_and_simulated_quotes_keep_distinct_origins(self):
        editor=self.editor();editor.apply(ManualInputCommand(ManualInputAction.PUT_SPEECH,'manual',text='합성 수동 발언'),self.session.snapshot(),self.token(),user_confirmed=True)
        self.session.resume();self.ingest();original=self.llm._render
        def render(data):
            body=json.loads(original(data));body['transcript_evidence']=[{k:s[k] for k in ('source_id','revision','locator')}|{'quote':s['text']} for s in data['sources'] if s['kind']=='transcript'];return json.dumps(body,ensure_ascii=False)
        self.llm._render=render;row=self.row()
        self.assertEqual(row['protocol_version'],6)
        self.assertEqual([s['origin'] for s in row['card']['transcript_evidence']],['manual_confirmed','simulated_stt'])
    def editor(self):
        interview=ExperienceInterview(self.session,encoder=lambda *a:None,validator=lambda *a:None);self.addCleanup(interview.close)
        return ManualInputEditor(self.flow,interview)
    def test_editor_snapshot_then_explicit_manual_edit_replaces_provenance_and_pauses(self):
        self.ingest();editor=self.editor();snap=editor.snapshot()
        self.assertEqual(snap.speech[0].origin,'simulated_stt')
        editor.apply(ManualInputCommand(ManualInputAction.PUT_SPEECH,'segment1',1,'합성 수정 발언'),snap.expected,self.token(),user_confirmed=True)
        self.assertEqual(editor.snapshot().speech[0].origin,'manual_confirmed');self.assertTrue(self.session.snapshot().paused)
        self.session.resume();self.assertEqual(self.row()['protocol_version'],1)
    def test_windows_label_preserves_origin_even_with_sample_timing(self):
        self.ingest();card=self.card();e=replace(card.transcript_evidence[0],segment_start_sample=0,segment_end_sample=16000)
        _,body=_presentation(replace(card,transcript_evidence=(e,)))
        self.assertIn('합성 STT · 실제 녹음 아님',body);self.assertIn('0.00~1.00초',body)
    def test_decoded_wire_is_inert_and_cannot_become_owned_review(self):
        self.ingest();row=self.row()
        with self.assertRaises(PresentationCardDenied):PresentationCardProjector(self.flow).project(row,self.token())
    def test_stop_revokes_projection_of_previously_owned_origin(self):
        self.ingest();self.card();self.session.stop()
        with self.assertRaises(PresentationCardDenied):PresentationCardProjector(self.flow).project(self.review,self.token())
    def test_forged_ticket_origin_is_denied_by_current_registry(self):
        self.ingest();self.card();object.__setattr__(self.ticket,'transcript_origins',(('segment1',1,'manual_confirmed'),))
        with self.assertRaises(PresentationCardDenied):PresentationCardProjector(self.flow).project(self.review,self.token())
    def sink(self):
        tmp=TemporaryDirectory(prefix='stt-origin-');self.addCleanup(tmp.cleanup);root=Path(tmp.name)
        for target,value in [('backend.livecue.security.private_directory.WindowsDirectorySecurity',FakeDirectorySecurity),('backend.livecue.storage.protected_session.CurrentUserProtection',fake_protection_type())]:
            patcher=patch(target,value);patcher.start();self.addCleanup(patcher.stop)
        sink=MaterialDraftArchive.create(self.flow,self.session,root,'private',user_confirmed=True);self.addCleanup(sink.close)
        return sink,root/'private'/'sessions.db'
    def test_protected_save_v6_preserves_exact_used_speech_origins_without_plaintext(self):
        self.ingest();self.card();sink,path=self.sink();sink.set_choice(StorageChoice(drafts=True),user_confirmed=True)
        sink.save(self.review,self.token(),user_confirmed=True);record,=sink.read_saved(user_confirmed=True);body=json.loads(record.body)
        self.assertEqual(body['format'],'livecue.review-draft.v6');origin,=body['transcript_origins']
        self.assertEqual(origin,dict(source_id=self.review.transcript_ids[0],segment_id='segment1',revision=1,origin='simulated_stt'))
        self.assertNotIn(b'simulated_stt',path.read_bytes());self.assertNotIn(self.flow._speech['segment1'].text.encode(),path.read_bytes())
    def test_save_default_off_and_stop_do_not_create_database(self):
        self.ingest();self.card();sink,path=self.sink()
        with self.assertRaises(MaterialArchiveDenied):sink.save(self.review,self.token(),user_confirmed=True)
        self.assertFalse(path.exists());sink.set_choice(StorageChoice(drafts=True),user_confirmed=True);self.session.stop()
        with self.assertRaises(MaterialArchiveDenied):sink.save(self.review,self.token(),user_confirmed=True)
        self.assertFalse(path.exists())
    def test_cancelled_save_and_forged_origin_do_not_create_database(self):
        self.ingest();self.card();sink,path=self.sink();sink.set_choice(StorageChoice(drafts=True),user_confirmed=True);token=self.token();token.cancel()
        with self.assertRaises(MaterialArchiveDenied):sink.save(self.review,token,user_confirmed=True)
        object.__setattr__(self.ticket,'transcript_origins',(('segment1',1,'transcript'),))
        with self.assertRaises(MaterialArchiveDenied):sink.save(self.review,self.token(),user_confirmed=True)
        self.assertFalse(path.exists())
    def test_v6_retains_pdf_docx_pptx_reference_positions(self):
        from backend.livecue.application.material_editor import MaterialEditor,MaterialEditAction,MaterialEditCommand
        from backend.livecue.domain.materials import TextFormat
        from test_docx_ingestion import package,paragraph
        from test_pptx_reference_cards import install_pptx,use_all_references
        from test_pptx_ingestion import package as deck,shape
        from test_pdf_reference_cards import install_pdf
        editor=MaterialEditor(self.flow)
        worker(lambda:editor.apply(MaterialEditCommand(MaterialEditAction.PUT,'docx',format=TextFormat.DOCX,value=package(paragraph('synthetic docx')),title='합성 docx'),self.session.snapshot(),self.token(),user_confirmed=True))
        worker(lambda:install_pptx(self.flow,self.session,self.token(),deck([shape(2,'synthetic pptx')]),streams=('slide',)))
        install_pdf(self.flow,self.session,self.token())
        docs=tuple(self.flow._library._documents.values())
        self.flow.select_materials(tuple((d.document_id,d.revision) for d in docs),user_confirmed=True)
        self.session.resume();self.ingest();use_all_references(self.llm)
        ticket=self.flow.prepare('mixed','synthetic');self.assertEqual(worker(lambda:self.flow.run(ticket,self.token())).status,'completed')
        row=decode_review_card(encode_review_card(PresentationCardProjector(self.flow).project(self.flow.drafts()[0],self.token())))
        self.assertEqual(row['protocol_version'],6)
        refs=row['card']['reference_evidence'];self.assertTrue(all(any(key in ref for ref in refs) for key in ('pdf_origin','pptx_origin','docx_origin')))
