"""RAW selection and capture lifecycle using injected devices only."""
import unittest
from types import SimpleNamespace as NS
from unittest.mock import Mock,patch
from dataclasses import replace
from backend.livecue.workers.local_capture_mode import choose_capture,open_capture
from backend.livecue.workers.local_capture_mode import same_capture_name,CaptureStopped
from backend.livecue.workers.local_capture_mode import raw_skipped,reset_raw_state
from backend.livecue.application.dictation import MicStartTiming
from backend.livecue.workers.local_input_meter import InputMeter,validated_metrics
from backend.livecue.workers.local_engine_wire import decode,encode,LocalEngineError
from backend.livecue.workers.local_microphone_check import inspect_microphone

def fake_sd():
    devices=[dict(name='합성 마이크 이름이 아주 길어서 잘리는 장치 이름 ABCDEF'[:31],hostapi=0,max_input_channels=4,default_samplerate=44100),
        dict(name='합성 마이크 이름이 아주 길어서 잘리는 장치 이름 ABCDEF',hostapi=1,max_input_channels=4,default_samplerate=48000)]
    def query(index=None,kind=None):return devices if kind is None else devices[0 if index is None else index]
    return NS(query_devices=Mock(side_effect=query),query_hostapis=Mock(return_value=[dict(name='MME'),dict(name='Windows WASAPI',default_input_device=1)]),
        WasapiSettings=Mock(side_effect=lambda:NS(_streaminfo=NS())),_lib=NS(eStreamOptionRaw=7),check_input_settings=Mock(),
        InputStream=Mock(),devices=devices)

class CaptureModeTests(unittest.TestCase):
    def test_notebook_shape_mme_one_truncated_name_matches_wasapi_nine(self):
        sd=fake_sd();full=sd.devices[1]['name']
        sd.devices[:]=[dict(name='출력 '+str(i),hostapi=0,max_input_channels=0,default_samplerate=48000) for i in range(10)]
        sd.devices[1]=dict(name=full[:31],hostapi=0,max_input_channels=4,default_samplerate=44100)
        sd.devices[9]=dict(name=full,hostapi=1,max_input_channels=4,default_samplerate=48000)
        sd.query_hostapis.return_value[1]['default_input_device']=9
        sd.query_devices.side_effect=lambda index=None,kind=None:sd.devices if kind is None else sd.devices[1 if index is None else index]
        for device in (None,1):
            choice=choose_capture(sd,device)
            self.assertEqual(choice[:3],(9,48000,2));self.assertEqual(choice[-1],'raw')
        sd.InputStream.assert_not_called()

    def test_review_a_default_device_mismatch_preserves_global_default(self):
        sd=fake_sd();sd.devices[0]['name']='USB 마이크';sd.devices[1]['name']='내장 마이크'
        self.assertEqual(choose_capture(sd),(None,44100,2,None,'default'))
        info=inspect_microphone(sd)
        self.assertEqual((info['name'],info['capture_mode']),('USB 마이크','default'))
        sd.InputStream.assert_not_called()

    def test_review_b_short_prefix_is_not_device_identity(self):
        sd=fake_sd();sd.devices[0]['name']='USB 마이크';sd.devices[1]['name']='USB 마이크 2'
        self.assertEqual(choose_capture(sd,0),(0,44100,2,None,'default'))
        self.assertEqual(inspect_microphone(sd,0)['capture_mode'],'default')
        for size in (30,31,32):
            prefix='x'*size
            self.assertEqual(same_capture_name(prefix,prefix+' other'),size==31)
            self.assertEqual(same_capture_name(prefix+' other',prefix),size==31)
        self.assertTrue(same_capture_name('동일 입력','동일 입력'))
        self.assertFalse(same_capture_name('', ''))

    def test_stop_before_open_during_constructor_start_and_retry(self):
        import threading
        for phase in ('before','constructor','start','retry'):
            sd=fake_sd();stop=threading.Event();stream=Mock()
            stream.__enter__=Mock();stream.__exit__=Mock()
            def construct(**kwargs):
                if phase in ('constructor','retry'):stop.set()
                if phase=='retry':raise ValueError('raw_open_failed')
                return stream
            sd.InputStream.side_effect=construct
            if phase=='before':stop.set()
            if phase=='start':stream.__enter__.side_effect=stop.set
            with self.assertRaises(CaptureStopped):
                with open_capture(sd,cancelled=stop.is_set):self.fail('cancelled_stream_yielded')
            self.assertEqual(sd.InputStream.call_count,0 if phase=='before' else 1)
            if phase in ('constructor','start'):stream.close.assert_called_once()

    def test_child_capture_stop_finishes_with_slow_fake_raw_open(self):
        import ast,threading,time
        from pathlib import Path
        from backend.livecue.workers.local_vad import LocalVAD
        tree=ast.parse(Path('scripts/local_capture_child.py').read_text(encoding='utf-8'))
        tree.body=[n for n in tree.body if isinstance(n,ast.ClassDef) and n.name=='Child']
        scope=dict(threading=threading,open_capture=open_capture,LocalVAD=LocalVAD,InputMeter=InputMeter,LocalEngineError=LocalEngineError)
        exec(compile(tree,'synthetic-capture-child','exec'),scope)
        for failed in (False,True):
            child=scope['Child']();child.pipeline=True;child.send=Mock()
            sd=fake_sd();opening=threading.Event();stream=Mock()
            stream.__enter__=Mock();stream.__exit__=Mock()
            def slow_open(**kwargs):
                opening.set();child.stop_capture.wait(.5)
                if failed:raise ValueError('raw_open_failed')
                return stream
            sd.InputStream.side_effect=slow_open
            with patch.dict('sys.modules',sounddevice=sd,numpy=NS()):
                try:
                    child.capture_start(dict(request_id='synthetic',user_started=True))
                    self.assertTrue(opening.wait(1))
                    started=time.monotonic();child.capture_stop(None)
                    self.assertLess(time.monotonic()-started,2)
                    self.assertIsNone(child.capture)
                    self.assertEqual(sd.InputStream.call_count,1);child.send.assert_not_called()
                    if not failed:stream.close.assert_called_once();stream.__enter__.assert_not_called()
                finally:child.capture_stop(None)

    def test_default_wasapi_input_and_truncated_integer_name_choose_raw(self):
        for device in (None,0,1):
            sd=fake_sd();choice=choose_capture(sd,device)
            self.assertEqual(choice[:3],(1,48000,2));self.assertEqual(choice[-1],'raw')
            self.assertEqual(choice[3]._streaminfo.version,1);self.assertEqual(choice[3]._streaminfo.streamOption,7)
            sd.check_input_settings.assert_called_once();sd.InputStream.assert_not_called()
    def test_duplicate_or_missing_name_candidates_preserve_original(self):
        for duplicate in (True,False):
            sd=fake_sd()
            if duplicate:sd.devices.append(dict(sd.devices[1]))
            else:sd.devices[1]['name']='다른 입력'
            self.assertEqual(choose_capture(sd,0),(0,44100,2,None,'default'))
    def test_raw_check_private_api_and_enumeration_failures_fall_back(self):
        for failure in ('check','streaminfo','constant','enumerate'):
            sd=fake_sd()
            if failure=='check':sd.check_input_settings.side_effect=ValueError()
            elif failure=='streaminfo':sd.WasapiSettings.side_effect=lambda:NS()
            elif failure=='constant':sd._lib=NS()
            else:sd.query_hostapis.side_effect=RuntimeError()
            self.assertEqual(choose_capture(sd,None),(None,44100,2,None,'default'))
    def test_raw_constructor_and_start_failure_retry_original_once(self):
        for phase in ('constructor','enter'):
            sd=fake_sd();good=Mock();bad=Mock();bad.__enter__=Mock(side_effect=ValueError());good.__enter__=Mock();good.__exit__=Mock()
            sd.InputStream.side_effect=[ValueError(),good] if phase=='constructor' else [bad,good]
            with open_capture(sd,0) as (stream,rate,mode):
                self.assertIs(stream,good);self.assertEqual((rate,mode),(44100,'default'))
            self.assertEqual(sd.InputStream.call_count,2)
            self.assertIn('extra_settings',sd.InputStream.call_args_list[0].kwargs)
            self.assertNotIn('extra_settings',sd.InputStream.call_args_list[1].kwargs)
            self.assertEqual(sd.InputStream.call_args_list[1].kwargs['device'],0)
            good.__exit__.assert_called_once()
    def test_default_open_failure_has_no_more_retry_and_read_failure_never_reopens(self):
        sd=fake_sd();sd.InputStream.side_effect=ValueError()
        with self.assertRaises(ValueError):
            with open_capture(sd):pass
        self.assertEqual(sd.InputStream.call_count,2)
        sd=fake_sd();sd.check_input_settings.side_effect=ValueError();sd.InputStream.side_effect=ValueError()
        with self.assertRaises(ValueError):
            with open_capture(sd):pass
        self.assertEqual(sd.InputStream.call_count,1)
        sd=fake_sd();stream=Mock();stream.__enter__=Mock();stream.__exit__=Mock();sd.InputStream.return_value=stream
        with self.assertRaises(RuntimeError):
            with open_capture(sd):raise RuntimeError('read failed')
        self.assertEqual(sd.InputStream.call_count,1);stream.__exit__.assert_called_once()
    def test_capture_choice_is_reused_until_device_list_changes(self):
        sd=fake_sd()
        first=choose_capture(sd,1);self.assertEqual(first[:3],(1,48000,2));sd.check_input_settings.reset_mock()
        second=choose_capture(sd,1);self.assertEqual(second,first);sd.check_input_settings.assert_not_called()
        sd.query_hostapis.return_value[1]['default_input_device']=0
        choose_capture(sd,1);sd.check_input_settings.assert_called_once()
    def test_preflight_reports_raw_without_opening(self):
        sd=fake_sd();self.assertEqual(inspect_microphone(sd)['capture_mode'],'raw');sd.InputStream.assert_not_called()
        sd._lib=NS();self.assertEqual(inspect_microphone(sd)['capture_mode'],'default');sd.InputStream.assert_not_called()
    def test_event_and_diagnostic_mode_values_are_strict(self):
        for kind in ('mic','microphone_info'):
            for mode in ('raw','default'):
                self.assertEqual(decode(encode(dict(type=kind,request_id='fake',capture_mode=mode)))['capture_mode'],mode)
            for mode in ('RAW','',None,True,1,[]):
                with self.assertRaises(LocalEngineError):decode(encode(dict(type=kind,request_id='fake',capture_mode=mode)))
                with self.assertRaises(LocalEngineError):decode(encode(dict(type=kind,request_id='fake',diagnostics=dict(capture_mode=mode))))
    def test_silence_warning_starts_at_ten_seconds_clears_and_counts_episodes(self):
        meter=InputMeter('raw')
        def quiet(n):
            for _ in range(n):meter.observe((0,),0,0,.0002,False,False)
        quiet(199);self.assertFalse(meter.snapshot()['silent_warning_active'])
        quiet(1);self.assertTrue(meter.snapshot()['silent_warning_active']);self.assertEqual(meter.snapshot()['silent_warning'],1)
        quiet(10);self.assertEqual(meter.snapshot()['silent_warning'],1)
        meter.observe((.01,),.01,.1,.0002,False,False);self.assertFalse(meter.snapshot()['silent_warning_active'])
        quiet(200);self.assertEqual(meter.snapshot()['silent_warning'],2)
        self.assertEqual(validated_metrics(dict(meter.snapshot(),capture_mode='invalid')),{})

    def test_source_carries_mode_warning_and_retains_numeric_diagnostics_on_stop(self):
        from backend.livecue.application.audio_source import PCMicSource
        meter=InputMeter('raw')
        for _ in range(200):meter.observe((0,),0,0,.0002,False,False)
        engine=Mock(_capture_id='synthetic',dropped_segments=0)
        engine.request.return_value=dict(state='on',capture_mode='raw')
        engine.mic_status.return_value=dict(state='on',level=0,capture_mode='raw',diagnostics=meter.snapshot())
        source=PCMicSource(lambda:engine);source.start(user_started=True)
        self.assertEqual(source.status().capture_mode,'raw');self.assertTrue(source.status().silent_warning)
        source.stop();self.assertFalse(source.status().silent_warning)
        self.assertEqual(source.diagnostics()['silent_warning'],1)
        self.assertEqual(source.diagnostics()['capture_mode'],'raw')

    def test_source_preflight_rejects_unrecognized_mode_even_with_fake_client(self):
        from backend.livecue.application.audio_source import PCMicSource
        engine=Mock();source=PCMicSource(lambda:engine)
        for mode in ('raw','default','invalid',None,True):
            engine.request.return_value=dict(name='합성 입력',available=True,code=None,capture_mode=mode)
            if mode in ('raw','default'):self.assertEqual(source.inspect_microphone().capture_mode,mode)
            else:
                with self.assertRaises(LocalEngineError):source.inspect_microphone()

class RawSplitTimingTests(unittest.TestCase):
    """P5: per-attempt stream open times and skipping RAW for a device that already failed."""
    def setUp(self):reset_raw_state()
    def timed(self,stream_factory):
        sd=fake_sd();sd.InputStream.side_effect=stream_factory
        timing=MicStartTiming()
        class Choice:pass
        with open_capture(sd,0,timing=timing) as (stream,rate,mode):pass
        return sd,timing,mode
    def stream(self):
        value=Mock();value.__enter__=Mock();value.__exit__=Mock();return value
    def test_raw_failure_records_both_attempts_and_skips_raw_next_start(self):
        def factory(**kwargs):
            if 'extra_settings' in kwargs:raise ValueError('raw_open_failed')
            return self.stream()
        sd,timing,mode=self.timed(factory)
        self.assertEqual(mode,'default')
        self.assertIsNotNone(timing.get('raw_open_ms'));self.assertIsNotNone(timing.get('default_open_ms'))
        self.assertEqual(timing.get('raw_skipped'),0.)
        self.assertEqual(timing.mode(),'default')
        self.assertTrue(raw_skipped(sd,0))
        # Next start on the same device goes straight to the default mode.
        timing2=MicStartTiming();sd.check_input_settings.reset_mock();sd.InputStream.reset_mock()
        sd.InputStream.side_effect=factory
        with open_capture(sd,0,timing=timing2) as (stream,rate,mode2):pass
        self.assertEqual(mode2,'default');self.assertEqual(timing2.get('raw_skipped'),1.)
        self.assertIsNone(timing2.get('raw_open_ms'));self.assertIsNotNone(timing2.get('default_open_ms'))
        sd.check_input_settings.assert_not_called()
        self.assertEqual(sd.InputStream.call_count,1)
    def test_raw_success_records_only_the_raw_attempt(self):
        sd,timing,mode=self.timed(lambda **kwargs:self.stream())
        self.assertEqual(mode,'raw');self.assertIsNotNone(timing.get('raw_open_ms'))
        self.assertIsNone(timing.get('default_open_ms'));self.assertEqual(timing.get('raw_skipped'),0.)
        self.assertFalse(raw_skipped(sd,0))
    def test_device_signature_change_retries_raw(self):
        def failing(**kwargs):
            if 'extra_settings' in kwargs:raise ValueError('raw_open_failed')
            return self.stream()
        sd,_,_=self.timed(failing);self.assertTrue(raw_skipped(sd,0))
        sd.devices.append(dict(name='새 마이크',hostapi=1,max_input_channels=2,default_samplerate=16000))
        self.assertFalse(raw_skipped(sd,0))
    def test_raw_that_opened_a_second_slower_than_default_is_skipped(self):
        from backend.livecue.workers import local_capture_mode as mode
        sd=fake_sd()
        mode._note_raw(sd,0,default_ms=50.)
        mode._note_raw(sd,0,raw_ms=1200.)
        self.assertTrue(raw_skipped(sd,0))
        mode._note_raw(sd,0,raw_ms=1040.)
        self.assertTrue(raw_skipped(sd,0))  # the decision stays until the device signature changes
        reset_raw_state();mode._note_raw(sd,0,default_ms=50.);mode._note_raw(sd,0,raw_ms=900.)
        self.assertFalse(raw_skipped(sd,0))
