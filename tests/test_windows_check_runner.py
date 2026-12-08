"""Cloud runs refusal checks only; never execute the Windows bundle here."""
from contextlib import redirect_stderr,redirect_stdout
from io import StringIO
from pathlib import Path
from tempfile import TemporaryDirectory
import os
import unittest
from unittest.mock import patch
from scripts import windows_check as runner

class WindowsRunnerRefusalTests(unittest.TestCase):
    def clean_environment(self):
        return {k:v for k,v in os.environ.items() if not k.upper().startswith('LIVECUE_CLOUD_TEST_')}
    def test_non_windows_refuses_before_process_or_output_creation(self):
        with TemporaryDirectory() as folder, patch.dict(os.environ,self.clean_environment(),clear=True), \
             patch.object(runner.sys,'platform','linux'),patch.object(runner.subprocess,'run') as run,redirect_stderr(StringIO()) as error:
            target=Path(folder)/'report.txt'
            self.assertEqual(runner.main(['--output',str(target)]),2)
            self.assertIn('Windows is required',error.getvalue());run.assert_not_called();self.assertFalse(target.exists())
    def test_every_enabled_cloud_bypass_refuses_before_platform_checks(self):
        for name in ('LIVECUE_CLOUD_TEST_FONT','LIVECUE_CLOUD_TEST_POSIX_PATHS','LIVECUE_CLOUD_TEST_FUTURE'):
            for value in ('1','true','unexpected'):
                with self.subTest(name=name,value=value),patch.dict(os.environ,{**self.clean_environment(),name:value},clear=True), \
                     patch.object(runner.subprocess,'run') as run,redirect_stderr(StringIO()) as error:
                    self.assertEqual(runner.main([]),2);self.assertIn('bypass',error.getvalue());run.assert_not_called()
    def test_disabled_bypasses_still_cannot_run_on_linux(self):
        for value in ('','0','false','off','no'):
            with self.subTest(value=value),patch.dict(os.environ,{**self.clean_environment(),'LIVECUE_CLOUD_TEST_FONT':value},clear=True), \
                 patch.object(runner.sys,'platform','linux'),patch.object(runner.subprocess,'run') as run,redirect_stderr(StringIO()) as error:
                self.assertEqual(runner.main([]),2);self.assertIn('Windows is required',error.getvalue());run.assert_not_called()

class WindowsRunnerExecutionTests(unittest.TestCase):
    def clean_environment(self):
        return {k:v for k,v in os.environ.items() if not k.upper().startswith('LIVECUE_CLOUD_TEST_')}

    def execute(self,stdout,returncode,*,argv=None):
        # Patch the platform gate itself, not os.name: on Linux os.name='nt' makes pathlib build
        # WindowsPath objects, so --output would create a stray relative file. Gates are tested above.
        class Child:
            def __init__(self):self.stdout=stdout;self.returncode=returncode;self.stderr=''
        with TemporaryDirectory() as folder, patch.dict(os.environ,self.clean_environment(),clear=True), \
             patch.object(runner,'ROOT',Path(folder)),patch.object(runner,'CHECKS',(('synthetic',('synthetic',)),)), \
             patch.object(runner,'refusal',return_value=None), \
             patch.object(runner,'_app_environment',return_value=True), \
             patch.object(runner.subprocess,'run',return_value=Child()) as child:
            argv=[] if argv is None else argv
            with redirect_stdout(StringIO()) as output, redirect_stderr(StringIO()) as error:
                code=runner.main(argv)
        return code,output.getvalue(),child,error.getvalue()

    def test_success_reports_row_and_returns_zero(self):
        code,text,child,_=self.execute('WINDOWS_CHECK_RESULT 2 0 0\n',0)
        self.assertEqual(code,0);self.assertIn('synthetic | 2 | 0 | 0',text);child.assert_called_once()

    def test_failure_row_returns_one(self):
        code,text,_,_=self.execute('WINDOWS_CHECK_RESULT 0 1 0\n',1)
        self.assertEqual(code,1);self.assertIn('synthetic | 0 | 1 | 0',text)

    def test_all_skipped_or_zero_passed_returns_three(self):
        for report in ('WINDOWS_CHECK_RESULT 0 0 3\n','WINDOWS_CHECK_RESULT 0 0 0\n'):
            with self.subTest(report=report):
                code,text,_,_=self.execute(report,0)
                self.assertEqual(code,3);self.assertIn('synthetic |',text)

    def test_existing_output_file_is_not_overwritten(self):
        with TemporaryDirectory() as folder:
            target=Path(folder)/'report.txt';target.write_text('synthetic-original',encoding='utf-8')
            code,_,_,_=self.execute('WINDOWS_CHECK_RESULT 1 0 0\n',0,argv=['--output',str(target)])
            self.assertEqual(code,2);self.assertEqual(target.read_text(encoding='utf-8'),'synthetic-original')

    def test_non_app_environment_refuses_before_subprocess(self):
        with TemporaryDirectory() as folder,patch.dict(os.environ,self.clean_environment(),clear=True), \
             patch.object(runner,'ROOT',Path(folder)),patch.object(runner.sys,'platform','win32'), \
             patch.object(runner.os,'name','nt'),patch.object(runner,'_app_environment',return_value=False), \
             patch.object(runner.subprocess,'run') as child,redirect_stderr(StringIO()) as error:
            self.assertEqual(runner.main([]),2);self.assertIn('app environment',error.getvalue());child.assert_not_called()

