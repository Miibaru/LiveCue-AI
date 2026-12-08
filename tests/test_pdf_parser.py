"""Actual pypdf parsing runs only in the owned 512MiB Windows child."""
from concurrent.futures import ThreadPoolExecutor
import hashlib
import json
import os
from pathlib import Path
import sys
from threading import Event
import time
import unittest

from backend.livecue.ingestion.pdf_contract import (
    PARSER, BASE_WARNINGS, MAX_CHARACTERS, PdfDenied, PdfText, PdfFailure, decode_pdf_reply)
from backend.livecue.application.document_process import SessionDocumentProcess, DocumentProcessDenied
from backend.livecue.application.engine_session import EngineSession, SimulationRegistry
from backend.livecue.providers.contracts import Cancellation
ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT/'scripts'))
from pdf_native_port import run_pdf, PdfNativePort
from pdf_synthetic import pdf, text
from windows_owned_job import OwnedJobError

AUDITS = []


class PdfReplyTests(unittest.TestCase):
    def row(self):
        return dict(v=1,status='ok',parser_version=PARSER,input_sha256='a'*64,
            content_sha256=hashlib.sha256('synthetic\n\n한글😀'.encode()).hexdigest(),text='synthetic\n\n한글😀',
            pages=[dict(number=1,start=0,end=9,decoded_bytes=30),dict(number=2,start=11,end=14,decoded_bytes=30)],
            warnings=list(BASE_WARNINGS),decoded_total_bytes=60)
    def decode(self, row):
        return decode_pdf_reply(json.dumps(row,ensure_ascii=False).encode(),expected_sha256='a'*64)
    def test_immutable_unicode_pages_hashes_and_redacted_repr(self):
        result = self.decode(self.row())
        self.assertIsInstance(result,PdfText)
        self.assertEqual(result.text[result.pages[1].start:result.pages[1].end],'한글😀')
        self.assertNotIn('synthetic',repr(result))
        self.assertEqual(result.parser_version,PARSER)
    def test_hash_parser_length_types_and_extra_fields(self):
        for key,value in (('v',True),('parser_version','future'),('input_sha256','b'*64),('content_sha256','c'*64),
                          ('text','\x00'),('decoded_total_bytes',True),('decoded_total_bytes',61),('pages',[]),('warnings',[])):
            row=self.row();row[key]=value
            with self.subTest(key=key):
                with self.assertRaises(PdfDenied):self.decode(row)
        row=self.row();row['path']='synthetic-not-allowed'
        with self.assertRaises(PdfDenied):self.decode(row)
    def test_numbered_exact_page_ranges_and_separator(self):
        for key,value in (('number',True),('number',3),('start',10),('end',999),('decoded_bytes',-1),('decoded_bytes',9*1024*1024)):
            row=self.row();row['pages'][1][key]=value
            with self.assertRaises(PdfDenied):self.decode(row)
        row=self.row();row['text']='synthetic--한글😀';row['content_sha256']=hashlib.sha256(row['text'].encode()).hexdigest()
        with self.assertRaises(PdfDenied):self.decode(row)
    def test_duplicate_deep_float_or_unknown_error_json_is_rejected(self):
        for raw in (b'{"v":1,"v":1,"status":"error","code":"pdf_invalid"}',
                    b'['*100+b'0'+b']'*100,b'{"v":1.0,"status":"error","code":"pdf_invalid"}',
                    b'{"v":1,"status":"error","code":"private-error"}'):
            with self.assertRaises(PdfDenied):decode_pdf_reply(raw,expected_sha256='a'*64)
        self.assertEqual(self.decode(dict(v=1,status='error',code='pdf_encrypted')),PdfFailure('pdf_encrypted'))
    def test_warning_set_is_canonical_and_consistent(self):
        for warnings in (list(BASE_WARNINGS)*2,['no_ocr'],list(BASE_WARNINGS)+['empty_pages_present'],list(BASE_WARNINGS)+['unknown']):
            row=self.row();row['warnings']=warnings
            with self.assertRaises(PdfDenied):self.decode(row)

    def test_native_port_admission_is_explicit_bounded_and_pre_cancelled(self):
        for kwargs in ({},{'user_confirmed':True,'timeout':True},{'user_confirmed':True,'timeout':float('inf')},
                       {'user_confirmed':True,'cancel':object()}):
            with self.assertRaises(OwnedJobError):run_pdf(b'synthetic',**kwargs)
        event=Event();event.set()
        result=run_pdf(b'synthetic',user_confirmed=True,cancel=event)
        self.assertEqual(result.status,'cancelled');self.assertEqual(result.audit,{})

    def test_fixed_child_process_guard_rejects_spawn_without_logging_arguments(self):
        from pdf_parser_child import deny_process_event
        for event in ('subprocess.Popen','os.system','os.spawn','os.exec','_winapi.CreateProcess'):
            with self.assertRaises(PermissionError) as caught:
                deny_process_event(event,('synthetic-private-command',))
            self.assertNotIn('private',str(caught.exception))
        self.assertIsNone(deny_process_event('import',('synthetic-module',)))


@unittest.skipUnless(os.name=='nt' and (ROOT/'.venv-app/Lib/site-packages/pypdf').is_dir(),'Approved pypdf Windows runtime')
class PdfParserNativeTests(unittest.TestCase):
    def parse(self, value):
        run = run_pdf(value,user_confirmed=True)
        AUDITS.append(dict(case=self._testMethodName,**run.audit))
        self.assertEqual(run.status,'completed',run.audit)
        self.assertTrue(run.audit['cleanup_verified'],run.audit)
        self.assertEqual(run.audit['final_accounting']['active'],0)
        # TotalProcesses is cumulative and includes some failed associations;
        # it is not the active process limit or a child-execution trace.
        self.assertEqual(run.audit['pre_resume_accounting']['active'],1)
        self.assertEqual(run.audit['native_limits']['active_process_limit'],1)
        self.assertEqual(run.audit['native_limits']['process_memory_bytes'],512*1024*1024)
        self.assertNotIn('text',run.audit)
        result = decode_pdf_reply(run.response,expected_sha256=hashlib.sha256(value).hexdigest())
        self.assertEqual(run.audit['document_status'],'error' if type(result) is PdfFailure else 'ok')
        if type(result) is PdfFailure:self.assertEqual(run.audit['document_error_code'],result.code)
        return result
    def test_text_compressed_empty_middle_and_physical_page_numbers(self):
        value=pdf([text('synthetic first'),None,text('synthetic third')],compress=True)
        result=self.parse(value)
        self.assertIsInstance(result,PdfText)
        self.assertEqual([p.number for p in result.pages],[1,2,3])
        self.assertEqual(result.pages[1].start,result.pages[1].end)
        self.assertIn('empty_pages_present',result.warnings)
        self.assertIn('synthetic third',result.text[result.pages[2].start:result.pages[2].end])
    def test_tounicode_korean_and_astral_codepoint_offsets(self):
        value=pdf([b'BT /F1 12 Tf 10 100 Td <000100020003> Tj ET'],unicode_font=True)
        result=self.parse(value)
        self.assertIsInstance(result,PdfText)
        self.assertIn('한글😀',result.text)
        self.assertEqual(result.pages[0].end,len(result.text))
    def test_blank_and_image_only_do_not_become_success_materials(self):
        for value in (pdf([None]),pdf([b'q 1 0 0 1 0 0 cm /Im0 Do Q'],image=True)):
            self.assertEqual(self.parse(value),PdfFailure('pdf_no_text'))
    def test_encrypted_is_rejected_before_password_handling(self):
        self.assertEqual(self.parse(pdf([text('private')],encrypted=True)),PdfFailure('pdf_encrypted'))
    def test_malformed_and_truncated_inputs_are_structured_failures(self):
        for value in (b'not a PDF',pdf([text('synthetic')])[:150]):
            self.assertEqual(self.parse(value),PdfFailure('pdf_invalid'))
    def test_page_count_limit(self):
        self.assertEqual(self.parse(pdf([text('synthetic')]*129)),PdfFailure('pdf_page_limit'))
    def test_compressed_oversized_decoded_stream_is_rejected(self):
        value=pdf([b'%'+b'x'*(8*1024*1024)+b'\n'+text('synthetic')],compress=True)
        self.assertEqual(self.parse(value),PdfFailure('pdf_resource_limit'))
    def test_total_decoded_budget_across_pages(self):
        content=b'%'+b'x'*(7500*1024)+b'\n'+text('synthetic')
        self.assertEqual(self.parse(pdf([content]*9,compress=True)),PdfFailure('pdf_decoded_limit'))
    def test_character_limit_is_not_silent_truncation(self):
        self.assertEqual(self.parse(pdf([text('a'*(MAX_CHARACTERS+1))])),PdfFailure('pdf_text_limit'))
    def test_exact_character_boundary_is_accepted(self):
        result=self.parse(pdf([text('a'*MAX_CHARACTERS)]))
        self.assertIsInstance(result,PdfText)
        self.assertEqual(len(result.text),MAX_CHARACTERS)
    def test_actual_parser_port_deadline_discards_packet_and_cleans_up(self):
        value=pdf([text('synthetic deadline')])
        result=run_pdf(value,user_confirmed=True,timeout=.01)
        AUDITS.append(dict(case=self._testMethodName,**result.audit))
        self.assertEqual(result.status,'deadline',result.audit)
        self.assertIsNone(result.response)
        self.assertTrue(result.audit['cleanup_verified'])
    def test_form_text_and_resources_are_bounded_and_extracted(self):
        result=self.parse(pdf([b'/Fm0 Do'],form=text('synthetic form')))
        self.assertIsInstance(result,PdfText)
        self.assertIn('synthetic form',result.text)
        self.assertGreater(result.decoded_total_bytes,0)
    def test_external_decoder_is_disabled_for_page_stream(self):
        self.assertEqual(self.parse(pdf([b'synthetic-not-jbig2'],filter_name='JBIG2Decode')),PdfFailure('pdf_unsupported_filter'))
    def test_real_parser_port_current_session_and_one_shot_consume(self):
        session=EngineSession('synthetic-pdf-parser-session',SimulationRegistry())
        bridge=SessionDocumentProcess(session,PdfNativePort())
        value=pdf([text('synthetic session PDF')])
        try:
            with ThreadPoolExecutor(1) as pool:
                ticket=pool.submit(bridge.run,value,expected=session.snapshot(),
                    cancellation=Cancellation(time.monotonic()+5,time.monotonic),user_confirmed=True).result(6)
                self.assertEqual(ticket.status,'ready')
                raw=pool.submit(bridge.consume,ticket,user_confirmed=True).result(3)
                self.assertIsInstance(decode_pdf_reply(raw,expected_sha256=hashlib.sha256(value).hexdigest()),PdfText)
                with self.assertRaises(DocumentProcessDenied):pool.submit(bridge.consume,ticket,user_confirmed=True).result(3)
        finally:bridge.close()
