"""Exercise the real module entry point in fresh isolated offscreen processes."""
import importlib.util
import json
from pathlib import Path
import subprocess
import sys
import unittest

ROOT=Path(__file__).resolve().parents[1]
AVAILABLE=importlib.util.find_spec('PySide6') is not None


@unittest.skipUnless(AVAILABLE,'Requires authorized .venv-app Qt')
class QtDemoProcessTests(unittest.TestCase):
    def run_child(self,args,expected_code=0):
        child=subprocess.run([sys.executable,'-E','-s','-W','error::ResourceWarning',*args],cwd=ROOT,
            stdin=subprocess.DEVNULL,capture_output=True,text=True,encoding='utf-8',timeout=12)
        self.assertEqual(child.returncode,expected_code,child.stderr)
        self.assertNotIn('ResourceWarning',child.stderr)
        self.assertNotIn('Traceback',child.stderr)
        return json.loads(child.stdout.strip().splitlines()[-1])

    def test_real_cli_smoke_exits_after_actual_worker_cleanup(self):
        result=self.run_child(['-m','apps.windows.livecue_desktop','--synthetic-demo','--offscreen-smoke'])
        self.assertEqual(result['status'],'SYNTHETIC_DEMO_SMOKE_PASSED')
        self.assertEqual(result['passed'],10)
        self.assertEqual(result['qt_platform'],'offscreen')
        self.assertFalse(result['worker_alive_at_exit'])
        self.assertTrue(result['closed_session_observed'])
        self.assertEqual(result['python_network_process_attempts'],[])
        self.assertEqual(result['actual_model_calls'],0)

    def test_explicit_generation_cli_starts_and_stops_optional_idle_worker(self):
        result=self.run_child(['-m','apps.windows.livecue_desktop','--synthetic-demo','--synthetic-generation','--offscreen-smoke'])
        self.assertTrue(result['synthetic_generation_enabled']);self.assertEqual(result['synthetic_provider_calls'],0)
        self.assertFalse(result['generation_worker_alive_at_exit']);self.assertTrue(result['generation_cleanup_confirmed'])
        self.assertEqual(result['actual_model_calls'],0);self.assertEqual(result['python_network_process_attempts'],[])

    def test_application_quit_before_start_leaves_no_worker(self):
        code='''
import os,json,threading
os.environ['QT_QPA_PLATFORM']='offscreen'
from unittest.mock import patch
from PySide6.QtCore import QTimer
from PySide6.QtWidgets import QApplication
from apps.windows.livecue_desktop.bootstrap import main
original=QApplication.exec
def quit_before_start(self):
    QTimer.singleShot(0,self.quit)
    return original()
with patch.object(QApplication,'exec',quit_before_start):
    result=main(['--synthetic-demo'])
print(json.dumps({'code':result,'workers':[t.name for t in threading.enumerate() if t.name=='LiveCueDesktopControl']}))
raise SystemExit(result)
'''
        result=self.run_child(['-c',code])
        self.assertEqual(result,{'code':0,'workers':[]})

    def test_worker_failure_exits_nonzero_without_raw_exception_or_cleanup_claim(self):
        code='''
from threading import current_thread,main_thread
from unittest.mock import patch
from backend.livecue.application.engine_session import EngineSession
from apps.windows.livecue_desktop.bootstrap import main
original=EngineSession.snapshot
def fail_worker(self):
    if current_thread() is not main_thread():
        raise RuntimeError('synthetic-private-sentinel')
    return original(self)
with patch.object(EngineSession,'snapshot',fail_worker):
    result=main(['--synthetic-demo','--offscreen-smoke'])
raise SystemExit(result)
'''
        result=self.run_child(['-c',code],expected_code=1)
        self.assertEqual(result['status'],'SYNTHETIC_DEMO_SMOKE_FAILED')
        self.assertFalse(result['closed_session_observed'])
        self.assertFalse(result['worker_alive_at_exit'])
        self.assertNotIn('synthetic-private-sentinel',json.dumps(result))

    def test_opt_in_process_cli_waits_for_actual_child_and_pipe_cleanup(self):
        result=self.run_child(['-m','apps.windows.livecue_desktop','--synthetic-demo','--synthetic-process-generation','--offscreen-smoke'])
        self.assertEqual(result['status'],'SYNTHETIC_DEMO_SMOKE_PASSED');self.assertEqual(result['passed'],14)
        self.assertTrue(result['synthetic_process_generation_enabled']);self.assertEqual(result['permitted_child_launches'],1)
        self.assertTrue(result['generation_cleanup_confirmed']);self.assertFalse(result['generation_worker_alive_at_exit'])
        self.assertEqual(result['synthetic_provider_calls'],0);self.assertEqual(result['python_network_process_attempts'],[])

    def test_stt_cli_explicit_input_releases_one_owned_child_without_generation(self):
        result=self.run_child(['-m','apps.windows.livecue_desktop','--synthetic-demo','--synthetic-stt','--offscreen-smoke'])
        self.assertEqual(result['passed'],16);self.assertTrue(result['synthetic_stt_cleanup']);self.assertEqual(result['synthetic_provider_calls'],0)
        self.assertEqual(result['permitted_child_launches'],1);self.assertTrue(result['synthetic_stt_native']['cleanup_verified'])
        self.assertEqual(result['synthetic_stt_native']['final_accounting']['active'],0);self.assertEqual(result['python_network_process_attempts'],[])
    def test_stt_and_explicit_fake_generation_cli_preserve_origin_and_cleanup(self):
        result=self.run_child(['-m','apps.windows.livecue_desktop','--synthetic-demo','--synthetic-stt','--synthetic-generation','--offscreen-smoke'])
        self.assertEqual(result['passed'],17);self.assertEqual(result['synthetic_provider_calls'],1)
        self.assertIn('explicit_question_uses_simulated_stt',result['checks']);self.assertTrue(result['synthetic_stt_cleanup']);self.assertTrue(result['generation_cleanup_confirmed'])
