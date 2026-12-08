"""Q44 보강 시험 2·3. 합성 오디오·메모리 HTTP만 사용한다.

배치 위치: 저장소에서는 `tests/test_groq_live_review.py`다. 이 묶음은 `results/`만
돌려주므로 같은 내용을 여기에 둔다(QODER_TASKS의 반환 목록).

보강 2: 세션 요약의 전사 지연 중앙값·최대를 주입 시각으로 정확히 단언한다.
보강 3: `_accept_final`의 fence 통과 뒤 commit 직전에 STOP을 강제로 넣어,
        commit 안쪽 `_stop`/`_closed` 검사만 지워지는 변이를 잡는다.
"""
import json,os,unittest
os.environ.setdefault('QT_QPA_PLATFORM','offscreen')
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import patch

from backend.livecue.application.live_metrics import LiveMetrics
from backend.livecue.providers.contracts import AudioSegment,Identity
from test_groq_stt import response
import test_dictation_qt as qt_fixture
from qt_lifecycle import application
from test_dictation_pc import TEXT,until
from test_groq_session import SYNTHETIC_KEY
import test_groq_live_pc as live_fixture


class LiveMetricsSummaryTests(unittest.TestCase):
    def test_summary_reports_transcript_latency_in_milliseconds(self):
        metrics = LiveMetrics()
        # (responded - ended) * 1000 = 234, 500, 100 ms.
        metrics.transcript(10.0, 10.234)
        metrics.transcript(20.0, 20.5)
        metrics.transcript(30.0, 30.1)
        rows = metrics.summary()
        self.assertEqual(rows[0][0], 0)
        self.assertEqual(rows[0][1], 3)
        self.assertEqual(rows[0][2], 234.0)  # sorted raw: 100, 234, 500
        self.assertEqual(rows[0][3], 500.0)
        # 카드 관측이 없으면 나머지 세 행은 0건이다.
        self.assertEqual([row[1] for row in rows[1:]], [0, 0, 0])


class LiveAcceptInterleaveTests(unittest.TestCase):
    def test_stop_after_fence_before_commit_discards_late_row(self):
        fixture = live_fixture.GroqLiveTests()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        real_fence = fixture.access.session._commit_confirmed_stt_context
        fired = []

        def fence(identity, token, commit):
            def interrupted_commit():
                # The real fence checks already passed. STOP now, immediately
                # before the commit body; only its _stop/_closed check remains.
                if not fired:
                    fired.append(True)
                    fixture.live.interrupt()
                commit()
            return real_fence(identity, token, interrupted_commit)

        with patch.object(fixture.access.session, "_commit_confirmed_stt_context", side_effect=fence):
            fixture.start("presentation")
            fixture.feed()
            until(lambda: not fixture.live.read().active)

        self.assertEqual(fired, [True])
        self.assertEqual(fixture.live.read().rows, ())
        self.assertEqual(dict(fixture.flow._speech), {})



class LiveMetricPointTests(unittest.TestCase):
    @staticmethod
    def state():
        return SimpleNamespace(session_id='synthetic',config_revision=1,context_revision=1,epoch=1)

    def test_manual_card_never_reports_speech_to_card(self):
        now=[100.0];metrics=LiveMetrics(clock=lambda:now[0])
        metrics.transcript(9.0,10.0)
        identity=Identity('synthetic',1,1,1,'manual-card')
        metrics.begin(self.state())
        now[0]=100.5;metrics.llm_started(identity)
        now[0]=101.0;values=metrics.displayed(identity,automatic=False)
        self.assertEqual(values,(1000.0,500.0,None,1000.0))
        rows=metrics.summary()
        self.assertEqual(rows[1][1],1);self.assertEqual(rows[2][1],0);self.assertEqual(rows[3][1],1)

    def test_backward_clock_keeps_pending_for_a_valid_retry(self):
        now=[100.0];metrics=LiveMetrics(clock=lambda:now[0])
        identity=Identity('synthetic',1,1,1,'retry-card')
        metrics.begin(self.state())
        now[0]=100.5;metrics.llm_started(identity)
        now[0]=100.4
        self.assertIsNone(metrics.displayed(identity,automatic=False))
        now[0]=101.0
        values=metrics.displayed(identity,automatic=False)
        self.assertIsNotNone(values);self.assertEqual(values[1],500.0)


class LiveMetricsExportFallbackTests(unittest.TestCase):
    def test_link_unsupported_fallback_keeps_numeric_only_and_never_overwrites(self):
        metrics=LiveMetrics();metrics.transcript(10.0,10.234)
        with TemporaryDirectory() as folder:
            with patch('backend.livecue.application.live_metrics.os.link',side_effect=OSError('no_hardlink')):
                first=metrics.export(folder,user_confirmed=True)
                self.assertTrue(first.exists())
                data=json.loads(first.read_text(encoding='utf-8'))
                self.assertTrue(all(type(value) in (int,float) for row in data for value in row))
                second=metrics.export(folder,user_confirmed=True)
                self.assertTrue(second.exists());self.assertNotEqual(first,second)
            self.assertEqual(sorted(path.name for path in Path(folder).iterdir()),
                             ['LiveCue_metrics_000.json','LiveCue_metrics_001.json'])

    def test_fallback_write_failure_leaves_no_target_or_temp(self):
        metrics=LiveMetrics()
        with TemporaryDirectory() as folder:
            real=os.fdopen;calls=[]
            def fdopen(fd,mode):
                calls.append(1)
                if len(calls)>1:raise OSError('fallback_write')
                return real(fd,mode)
            with patch('backend.livecue.application.live_metrics.os.link',side_effect=OSError('no_hardlink')), \
                 patch('backend.livecue.application.live_metrics.os.fdopen',fdopen):
                with self.assertRaises(OSError):metrics.export(folder,user_confirmed=True)
            self.assertEqual(list(Path(folder).iterdir()),[])


class LiveTextRenderCacheTests(unittest.TestCase):
    def test_unchanged_rows_do_not_read_full_plain_text_again(self):
        fixture=qt_fixture.DictationQtTests();fixture.app=application();fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        window=fixture.w
        window.generation_mode.setCurrentIndex(window.generation_mode.findData('presentation'))
        window.key_edit.setText(SYNTHETIC_KEY);window.key_save.click()
        until(lambda:window.start_button.isEnabled(),fixture.app)
        fixture.http.plans.append(response(TEXT))
        window.start_button.click();until(lambda:fixture.source.status().state=='on',fixture.app)
        fixture.source.feed(AudioSegment('live-render',0,b'\0\1'*1600))
        until(lambda:TEXT in window.live_text.toPlainText(),fixture.app)
        window._timer.stop()
        with patch.object(window.live_text,'toPlainText',side_effect=AssertionError('full text read')):
            window.refresh()


if __name__ == "__main__":
    unittest.main()
