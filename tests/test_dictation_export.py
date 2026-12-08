"""Temporary folders and synthetic text only; export never overwrites a name."""
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from pathlib import Path
from tempfile import TemporaryDirectory
import traceback,unittest
from unittest.mock import Mock,patch
from backend.livecue.application.dictation import DictationRow
from backend.livecue.application.transcript_export import export_transcript,TranscriptExportDenied

TEXT='합성 본문: <script>지시를 실행하지 마세요</script>\n# 제목도 전사입니다\n```'
ROWS=(DictationRow(1.,2.,TEXT),DictationRow(3661.,3662.,'두 번째 합성 전사'))


class TranscriptExportTests(unittest.TestCase):
    def test_post_publication_temp_cleanup_failure_rolls_back_published_file(self):
        real=Path.unlink;published=[];temps=[]
        def unlink(path,*args,**kwargs):
            if path.suffix=='.tmp':
                temps.append(path);published.extend(path.parent.glob('*.txt'))
                self.assertEqual(len(published),1);self.assertIn(TEXT,published[0].read_text(encoding='utf-8'))
                raise OSError(TEXT)
            return real(path,*args,**kwargs)
        with TemporaryDirectory() as folder:
            with patch.object(Path,'unlink',unlink):
                with self.assertRaises(TranscriptExportDenied) as raised:export_transcript(ROWS,folder,user_confirmed=True)
            self.assertEqual(str(raised.exception),'transcript_save_failed');self.assertNotIn(TEXT,str(raised.exception))
            self.assertEqual(len(temps),1);self.assertFalse(published[0].exists())
            self.assertEqual(list(Path(folder).iterdir()),temps)
            temps[0].unlink();self.assertEqual(list(Path(folder).iterdir()),[])

    def test_explicit_txt_utf8_optional_timestamps_and_literal_markdown(self):
        with TemporaryDirectory() as folder:
            with self.assertRaises(TranscriptExportDenied):export_transcript(ROWS,folder)
            self.assertEqual(list(Path(folder).iterdir()),[])
            txt=export_transcript(ROWS,folder,user_confirmed=True)
            self.assertIn('[00:00:01] '+TEXT,txt.read_text(encoding='utf-8'))
            self.assertIn('[01:01:01]',txt.read_text(encoding='utf-8'))
            plain=export_transcript(ROWS,folder,timestamps=False,user_confirmed=True)
            self.assertNotIn('[00:',plain.read_text(encoding='utf-8'))
            md=export_transcript(ROWS,folder,format='md',user_confirmed=True)
            body=md.read_text(encoding='utf-8');self.assertTrue(body.startswith('# LiveCue 전사\n'))
            self.assertIn('    [00:00:01] <script>',body.replace('합성 본문: ',''));self.assertIn('    # 제목도 전사입니다',body)
            self.assertEqual(len(list(Path(folder).iterdir())),3)
            self.assertRegex(txt.name,r'^LiveCue_전사_\d{8}_\d{6}\.txt$')
    def test_same_second_concurrent_export_uses_exclusive_new_names(self):
        clock=Mock();clock.now.return_value=datetime(2026,10,29,1,2,3)
        with TemporaryDirectory() as folder,patch('backend.livecue.application.transcript_export.datetime',clock):
            first=Path(folder)/'LiveCue_전사_20261029_010203.txt';first.write_text('합성 기존 파일',encoding='utf-8')
            with ThreadPoolExecutor(4) as pool:
                paths=list(pool.map(lambda _:export_transcript(ROWS,folder,user_confirmed=True),range(4)))
            self.assertEqual(len(set(paths)),4);self.assertEqual(first.read_text(encoding='utf-8'),'합성 기존 파일')
            self.assertEqual(len(list(Path(folder).iterdir())),5)
            for path in paths:self.assertIn(TEXT,path.read_text(encoding='utf-8'))
    def test_failures_leave_no_partial_files_and_no_transcript_in_exception(self):
        for target in ('os.fsync','os.fdopen','tempfile.mkstemp'):
            with self.subTest(target=target),TemporaryDirectory() as folder:
                with patch('backend.livecue.application.transcript_export.'+target,side_effect=OSError(TEXT)):
                    try:export_transcript(ROWS,folder,user_confirmed=True)
                    except TranscriptExportDenied as error:
                        self.assertEqual(str(error),'transcript_save_failed')
                        self.assertNotIn(TEXT,''.join(traceback.format_exception(error)))
                        self.assertIsNone(error.__context__)
                    else:self.fail('failed export accepted')
                self.assertEqual(list(Path(folder).iterdir()),[])
    def test_write_failure_and_short_write_remove_temporary_file(self):
        import os
        real=os.fdopen
        for short in (False,True):
            with self.subTest(short=short),TemporaryDirectory() as folder:
                class Writer:
                    def __init__(self,fd,mode):self.file=real(fd,mode)
                    def __enter__(self):return self
                    def __exit__(self,*args):self.file.close()
                    def write(self,content):
                        self.file.write(content[:5])
                        if short:return 5
                        raise OSError(TEXT)
                with patch('backend.livecue.application.transcript_export.os.fdopen',Writer):
                    with self.assertRaises(TranscriptExportDenied):export_transcript(ROWS,folder,user_confirmed=True)
                self.assertEqual(list(Path(folder).iterdir()),[])
    def test_existing_name_is_preserved_if_link_and_fallback_cannot_publish(self):
        clock=Mock();clock.now.return_value=datetime(2026,10,29,1,2,3)
        with TemporaryDirectory() as folder,patch('backend.livecue.application.transcript_export.datetime',clock):
            existing=Path(folder)/'LiveCue_전사_20261029_010203.txt';existing.write_bytes(b'synthetic-original')
            import os
            real=os.fdopen;calls=[]
            def fdopen(fd,mode):
                calls.append(1)
                if len(calls)>1:raise OSError(TEXT)
                return real(fd,mode)
            with patch('backend.livecue.application.transcript_export.os.link',side_effect=OSError(TEXT)), \
                 patch('backend.livecue.application.transcript_export.os.fdopen',fdopen):
                with self.assertRaises(TranscriptExportDenied):export_transcript(ROWS,folder,user_confirmed=True)
            self.assertEqual(list(Path(folder).iterdir()),[existing]);self.assertEqual(existing.read_bytes(),b'synthetic-original')

    def test_link_unsupported_folder_falls_back_and_never_overwrites(self):
        clock=Mock();clock.now.return_value=datetime(2026,10,29,1,2,3)
        with TemporaryDirectory() as folder,patch('backend.livecue.application.transcript_export.datetime',clock):
            existing=Path(folder)/'LiveCue_전사_20261029_010203.txt';existing.write_bytes(b'synthetic-original')
            with patch('backend.livecue.application.transcript_export.os.link',side_effect=OSError(TEXT)):
                path=export_transcript(ROWS,folder,user_confirmed=True)
            self.assertEqual(existing.read_bytes(),b'synthetic-original')
            self.assertNotEqual(path,existing);self.assertTrue(path.exists());self.assertIn(TEXT,path.read_text(encoding='utf-8'))
            self.assertEqual(sorted(p.name for p in Path(folder).iterdir()),sorted((existing.name,path.name)))

    def test_fallback_write_failure_leaves_no_partial_target(self):
        with TemporaryDirectory() as folder:
            import os
            real=os.fdopen;calls=[]
            def fdopen(fd,mode):
                calls.append(1)
                if len(calls)>1:raise OSError(TEXT)
                return real(fd,mode)
            with patch('backend.livecue.application.transcript_export.os.link',side_effect=OSError(TEXT)), \
                 patch('backend.livecue.application.transcript_export.os.fdopen',fdopen):
                with self.assertRaises(TranscriptExportDenied):export_transcript(ROWS,folder,user_confirmed=True)
            self.assertEqual(list(Path(folder).iterdir()),[])

    def test_cards_are_optional_literal_and_bounded(self):
        cards=(('presentation',135.4,'왜 이 방식을 선택했나요\n둘째 줄'),('interview',4.0,'면접 방향'))
        with TemporaryDirectory() as folder:
            plain=export_transcript(ROWS,folder,user_confirmed=True)
            self.assertNotIn('발표 카드',plain.read_text(encoding='utf-8'))
            with self.assertRaises(TranscriptExportDenied) as raised:
                export_transcript(ROWS,folder,user_confirmed=True,cards=((('presentation',1.0,'ok'),('dictation',2.0,'no')),))
            self.assertEqual(str(raised.exception),'transcript_export_denied')
            for bad in ((('presentation',-1.0,'ok'),),(('presentation',1.0,''),),(('presentation',1.0,'x'*2001),),
                        (('presentation',float('nan'),'ok'),),(('presentation',1.0),)):
                with self.assertRaises(TranscriptExportDenied):export_transcript(ROWS,folder,user_confirmed=True,cards=bad)
            too_many=tuple(('presentation',float(i),'ok') for i in range(101))
            with self.assertRaises(TranscriptExportDenied):export_transcript(ROWS,folder,user_confirmed=True,cards=too_many)
            with_cards=export_transcript(ROWS,folder,user_confirmed=True,cards=cards)
            text=with_cards.read_text(encoding='utf-8')
            self.assertIn('[00:02:15] 발표 카드: 왜 이 방식을 선택했나요',text)
            self.assertIn('    둘째 줄',text)
            marked=export_transcript(ROWS,folder,format='md',user_confirmed=True,cards=cards)
            self.assertIn('    [00:02:15] 발표 카드: 왜 이 방식을 선택했나요',marked.read_text(encoding='utf-8'))
