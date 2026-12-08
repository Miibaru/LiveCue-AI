"""Explicit synthetic-only launcher; no production engine or user data.

Argument parsing/help do not import Qt. Only the selected demo runtime installs
an audit guard, constructs a memory-only SimulationRegistry and a Qt view. Only an explicit
process simulation flag permits one fixed SDK-free child after Start.
"""
import argparse
import json
import os
import sys
import time


class DemoArgumentParser(argparse.ArgumentParser):
    def error(self, message):
        # Do not echo arbitrary CLI values (a user may have pasted a secret).
        self.print_usage(sys.stderr)
        self.exit(2, '실행 옵션을 확인하세요.\n')


def parse_options(argv=None):
    parser = DemoArgumentParser(prog='livecue-desktop', allow_abbrev=False,
        description='LiveCue AI 합성 데모. 실제 모델·녹음·저장·네트워크 연결을 시작하지 않습니다.')
    modes=parser.add_mutually_exclusive_group()
    modes.add_argument('--synthetic-demo', action='store_true', help='합성 메모리 세션과 Qt 화면만 실행')
    modes.add_argument('--provider',choices=('groq','cloudflare'),help='STT·LLM 공급자 구성 (기본 groq, cloudflare는 미구현)')
    generation=parser.add_mutually_exclusive_group()
    generation.add_argument('--synthetic-process-generation',action='store_true',help='명시적 합성 child 생성·종료 연결; 실제 AI 아님')
    generation.add_argument('--synthetic-generation',action='store_true',help='명시적 가짜 공급자와 합성 생성 요청 UI 연결')
    parser.add_argument('--synthetic-stt',action='store_true',help='명시 합성 PCM/STT child 데모; 실제 모델·녹음 아님')
    parser.add_argument('--offscreen-smoke', action='store_true', help='화면 밖 합성 버튼·수명 시험 후 종료')
    options = parser.parse_args(argv)
    if not options.synthetic_demo and (options.synthetic_generation or options.synthetic_process_generation or options.synthetic_stt):
        parser.error('Explicit synthetic mode required')
    if options.offscreen_smoke and not (options.synthetic_demo or options.provider):
        parser.error('Explicit smoke mode required')
    if options.synthetic_stt and options.synthetic_process_generation:parser.error('Conflicting fixed child profiles')
    return options


def run_demo(*, offscreen_smoke=False,synthetic_generation=False,synthetic_process_generation=False,synthetic_stt=False):
    if synthetic_generation and synthetic_process_generation or synthetic_stt and synthetic_process_generation:raise RuntimeError('Conflicting simulation modes')
    from .demo_guard import DemoGuard
    guard=DemoGuard(process_mode=synthetic_process_generation,stt_mode=synthetic_stt)
    attempts=guard.attempts
    sys.addaudithook(guard)
    generation_enabled=synthetic_generation or synthetic_process_generation
    if offscreen_smoke:
        os.environ['QT_QPA_PLATFORM'] = 'offscreen'
    from PySide6.QtCore import QEvent, QTimer
    from PySide6.QtWidgets import QApplication
    from .runtime import DemoRuntime
    from backend.livecue.application.desktop_controller import DesktopController, WorkerPhase
    from backend.livecue.application.desktop_status import SessionPhase
    from backend.livecue.application.material_presentation import MaterialPresentation,PresentationDenied
    from backend.livecue.application.material_editor import MaterialEditor
    from backend.livecue.application.experience_interview import ExperienceInterview
    from backend.livecue.application.experience_editor import ExperienceEditor
    from backend.livecue.application.manual_input_editor import ManualInputEditor
    from .window import LiveCueWindow, plain_label

    if QApplication.instance() is not None:
        raise RuntimeError('Standalone demo requires its own application process')

    class DemoApplication(QApplication):
        def event(self, event):
            window = getattr(self,'demo_window',None)
            # Convert an ordinary Qt Quit into the same nonblocking STOP/close
            # path as the window's close button. Never join on the GUI thread.
            if event.type() == QEvent.Type.Quit and window is not None:
                if not window._safe_to_close(window._controller.read()):
                    window.close()
                    return True
            return super().event(event)

    app = DemoApplication([])
    if offscreen_smoke and app.platformName() != 'offscreen':
        raise RuntimeError('Offscreen platform unavailable')
    from backend.livecue.application.presentation_contract import encode as pe,validate as pv
    from backend.livecue.application.interview_contract import encode as ie,validate as iv
    from backend.livecue.application.synthetic_generation import SyntheticGeneration
    from backend.livecue.providers.synthetic_grounded import SyntheticGroundedProvider
    from backend.livecue.application.presentation_cards import PresentationCardProjector
    from backend.livecue.application.interview_cards import InterviewCardProjector
    from backend.livecue.providers.process_grounded import ProcessGroundedProvider
    provider=(ProcessGroundedProvider(synthetic_mode=True) if synthetic_process_generation else
              SyntheticGroundedProvider() if synthetic_generation else None)
    from backend.livecue.providers.persistent_session_stt import PersistentSessionSTTProvider
    from backend.livecue.application.stt_workflow import SyntheticSTTWorkflow
    stt=PersistentSessionSTTProvider(synthetic_confirmed=True) if synthetic_stt else None
    runtime=DemoRuntime(stt,provider,synthetic_confirmed=True);session=runtime.session
    def unavailable_generation(*args,**kwargs):
        raise PresentationDenied('Generation is not connected in this demo')
    materials=MaterialPresentation(session,encoder=pe if generation_enabled else unavailable_generation,validator=pv if generation_enabled else unavailable_generation)
    experiences=ExperienceInterview(session,encoder=ie if generation_enabled else unavailable_generation,validator=iv if generation_enabled else unavailable_generation)
    bridge=SyntheticSTTWorkflow(materials,stt,synthetic_confirmed=True) if stt is not None else None
    controller = DesktopController(session,stt_demo=bridge,runtime_composition=runtime.composition,material_editor=MaterialEditor(materials),experience_editor=ExperienceEditor(experiences),
        manual_input_editor=ManualInputEditor(materials,experiences),
        generation=SyntheticGeneration(materials,experiences,provider,synthetic_mode=True) if generation_enabled else None,
        review_projectors=(PresentationCardProjector(materials),InterviewCardProjector(experiences)) if generation_enabled else ())
    runtime.attach_controller(controller)
    window = LiveCueWindow(controller,runtime_provenance=runtime.provenance)
    app.demo_window = window
    window.setWindowTitle('LiveCue AI · 합성 데모')
    window.content_layout.insertWidget(0,plain_label('합성 데모 · 실제 모델·마이크·저장·네트워크를 연결하지 않습니다.'))
    checks = []
    runtime_checks=[]
    failure = False
    timer = None
    stage = 'new'
    deadline = time.monotonic()+8
    failure_deadline = None

    def tick():
        nonlocal failure, stage, failure_deadline
        try:
            view = controller.read()
            if failure:
                if not view.worker_alive or time.monotonic() >= failure_deadline:
                    timer.stop();app.exit(1)
                return
            if time.monotonic() > deadline or view.worker_phase is WorkerPhase.FAILED or view.generation is not None and view.generation.error_code is not None:
                raise RuntimeError('Synthetic lifecycle failed')
            window.refresh()
            if stage == 'new':
                if view.worker_phase is not WorkerPhase.NEW or view.worker_alive:
                    raise RuntimeError('Unexpected implicit startup')
                checks.append('no_implicit_worker_start')
                if not runtime.initial_paused:raise RuntimeError('Unexpected catalog startup')
                runtime_checks.append('catalog_paused_construction')
                checks.append('explicit_synthetic_provider_only' if generation_enabled else 'explicit_synthetic_stt_registry' if synthetic_stt else 'empty_simulation_registry')
                if synthetic_stt:
                    if stt.status()['native'] or guard.stt_launches:raise RuntimeError('Implicit STT child')
                    checks.append('no_implicit_stt_child')
                if synthetic_process_generation:
                    if provider.read() is not None or guard.launches:raise RuntimeError('Implicit child')
                    checks.append('no_implicit_child')
                window.start_button.click();stage='paused' 
            elif stage == 'paused' and window.resume_button.isEnabled() and (not generation_enabled or view.generation.ready):
                if view.status.phase is not SessionPhase.PAUSED:
                    raise RuntimeError('Unexpected initial state')
                if synthetic_process_generation:
                    process=view.generation.process_status
                    if process is None or not process.ready or not process.sdk_free or not process.pid:raise RuntimeError('Child unavailable')
                    checks.append('cached_child_ready')
                checks.append('explicit_start_paused')
                window.resume_button.click();stage='running'
            elif stage in ('running','after-stt') and window.pause_button.isEnabled():
                if synthetic_stt and stage=='running':
                    if not window.stt_demo_button.isEnabled():return
                    checks.append('explicit_resume');window.stt_demo_button.click();stage='stt-request'
                else:
                    if not synthetic_stt:checks.append('explicit_resume')
                    window.settings_button.click();dialog=window._settings_dialog
                    if dialog is None or dialog.isModal():raise RuntimeError('Settings unavailable')
                    checks.append('modeless_settings');window.pause_button.click();stage='repaused'
            elif stage=='stt-request' and view.stt_demo is not None and not view.stt_demo.busy and view.stt_demo.latest is not None:
                if view.stt_demo.latest.disposition!='confirmed' or guard.stt_launches!=1 or provider is not None and provider.calls!=0:
                    raise RuntimeError('Synthetic PCM handoff failed')
                if generation_enabled:
                    window.generation_query.setText('합성')
                    if not window.generation_button.isEnabled():return
                checks.extend(('explicit_synthetic_pcm','confirmed_transcript_handoff','no_implicit_generation'))
                if generation_enabled:
                    window.generation_button.click();stage='stt-question'
                else:stage='after-stt'
            elif stage=='stt-question' and '합성 STT · 실제 녹음 아님' in window.cards['presentation'][1].toPlainText():
                if provider.calls!=1:raise RuntimeError('Unexpected generation count')
                checks.append('explicit_question_uses_simulated_stt');stage='after-stt'
            elif stage == 'repaused' and window.resume_button.isEnabled():
                checks.append('explicit_pause')
                stage='closing'
                # Also exercise application-level Quit interception.
                app.quit()
            elif stage == 'closing' and not view.worker_alive and view.session_closed_observed:
                if window._timer.isActive() or window._settings_dialog.isVisible():
                    return
                if attempts:
                    raise RuntimeError('Forbidden access attempted')
                if not runtime.composition.status()['closed'] or not runtime.composition.status()['close_signals_verified']:
                    raise RuntimeError('Catalog close unconfirmed')
                if '합성 등록' in window.runtime_label.text():raise RuntimeError('Runtime provenance retained after STOP')
                runtime_checks.extend(('catalog_closed_after_worker','runtime_provenance_hidden'))
                if synthetic_process_generation:
                    process=view.generation.process_status
                    if (process is None or not process.cleanup_confirmed or not process.child_exit_confirmed
                            or process.supervisor_alive or process.io_threads_alive or guard.launches!=1):raise RuntimeError('Child cleanup unconfirmed')
                    checks.extend(('actual_child_and_pipe_cleanup','one_fixed_child_only'))
                if synthetic_stt:
                    native=stt.status()['native']
                    if (not view.stt_demo_cleanup_confirmed or view.stt_demo.alive or not native.get('cleanup_verified')
                            or native.get('final_accounting',{}).get('active')!=0 or guard.stt_launches!=1):raise RuntimeError('STT cleanup unconfirmed')
                    checks.extend(('stt_child_cleanup','one_fixed_stt_child_only'))
                checks.extend(('actual_worker_exit'  ,'closed_session_observed','settings_closed','python_network_process_attempts_zero'))
                timer.stop();app.exit(0)
        except Exception:
            failure=True
            failure_deadline=time.monotonic()+2
            window.close()

    if offscreen_smoke:
        # The smoke driver owns exit after confirming actual worker cleanup.
        app.setQuitOnLastWindowClosed(False)
        timer=QTimer(app);timer.setInterval(10);timer.timeout.connect(tick);timer.start()
    exit_code = 1
    try:
        window.show()
        exit_code = app.exec()
    finally:
        if timer is not None:timer.stop()
        # Unexpected loop exit is not a successful cleanup. Offer STOP once;
        # never force/kill or block the UI waiting for an unconfirmed worker.
        if controller.read().worker_alive and not window._stop_sent:
            window.close()
        window._timer.stop()
        if not controller._started:runtime.composition.close()
    view = controller.read()
    clean = window._safe_to_close(view) and not view.worker_alive
    success = exit_code == 0 and clean and not failure and not attempts
    if offscreen_smoke:
        success = success and stage == 'closing' and len(runtime_checks)==3 and len(checks) == ((14 if synthetic_process_generation else 10)+(6+(1 if generation_enabled else 0) if synthetic_stt else 0))
        result={'status':'SYNTHETIC_DEMO_SMOKE_PASSED' if success else 'SYNTHETIC_DEMO_SMOKE_FAILED',
            'checks':checks,'passed':len(checks),'qt_platform':app.platformName(),
            'runtime_checks':runtime_checks,'runtime_catalog_closed':runtime.composition.status()['closed'],
            'worker_alive_at_exit':view.worker_alive,'closed_session_observed':view.session_closed_observed,
            'python_network_process_attempts':attempts,'actual_model_calls':0,'actual_microphone_calls':0,
            'server_listeners_started':0,'actual_user_content_files_read':0,'synthetic_generation_enabled':generation_enabled,
            'synthetic_process_generation_enabled':synthetic_process_generation,'permitted_child_launches':guard.launches+guard.stt_launches,
            'synthetic_stt_enabled':synthetic_stt,'synthetic_stt_cleanup':view.stt_demo_cleanup_confirmed,
            'synthetic_stt_native':stt.status()['native'] if stt is not None else None,
            'synthetic_provider_calls':provider.calls if provider else 0,
            'generation_worker_alive_at_exit':view.generation.alive if view.generation else False,
            'generation_cleanup_confirmed':view.generation_cleanup_confirmed,
            'limitations':['Synthetic session only; actual generation requires explicit UI request','No native packet capture','No actual model/Android integration; process simulation only when explicitly selected']}
        print(json.dumps(result,ensure_ascii=True))
    return 0 if success else 1


def main(argv=None):
    options = parse_options(argv)
    try:
        if not options.synthetic_demo:
            if options.provider=='cloudflare':
                print('Cloudflare는 아직 준비되지 않았어요. 다른 공급자로 자동 전환하지 않아요.',file=sys.stderr)
                return 2
            from .groq_bootstrap import run_groq
            return run_groq(offscreen_smoke=options.offscreen_smoke)
        return run_demo(offscreen_smoke=options.offscreen_smoke,synthetic_generation=options.synthetic_generation,synthetic_process_generation=options.synthetic_process_generation,synthetic_stt=options.synthetic_stt)
    except KeyboardInterrupt:
        print('합성 데모가 중단됐습니다. 종료 상태는 확인되지 않았습니다.',file=sys.stderr)
        return 130
    except Exception:
        print('합성 데모를 실행하지 못했습니다. 실행 환경과 종료 상태를 확인하세요.',file=sys.stderr)
        return 1
