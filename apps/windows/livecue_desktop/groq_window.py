"""Groq desktop window. Start = consent (2026-11-05); layout lives in groq_layout.py."""
from datetime import datetime,timezone
from html import escape
import threading,time
from PySide6.QtCore import QEvent,Qt
from PySide6.QtWidgets import (QApplication,QGroupBox,QVBoxLayout,QLineEdit,QCheckBox,QPushButton,
    QWidget,QHBoxLayout,QPlainTextEdit,QComboBox,QFileDialog,QMessageBox)
from .audio_file_dialog import AudioFileDialog
from .window import LiveCueWindow,plain_label
from .groq_layout import GroqLayoutMixin
from backend.livecue.application.engine_session import SessionControl
from backend.livecue.application.desktop_status import SessionPhase
from backend.livecue.application.groq_session import CONSENT_EXPIRED
from backend.livecue.application.dictation import DictationSession,GroqMicSource,MicStartTiming
from backend.livecue.application.transcript_export import timestamp
from backend.livecue.application.audio_file import FilePreparation,FileAudioSource
from backend.livecue.application.groq_live import GroqLiveSession
from backend.livecue.application.live_card_log import LiveCardLog
from backend.livecue.application.synthetic_generation import GenerationCommand,GenerationMode
from backend.livecue.application.material_presentation import recent_speech_query
from backend.livecue.application.manual_input_editor import ManualInputCommand,ManualInputAction


class GroqWindow(GroqLayoutMixin,LiveCueWindow):
    RETAIN_CARDS=True
    START_WAIT_SECONDS=3.
    MIC_OPEN_WAIT_SECONDS=10.
    MIC_OPEN_SLOW_TEXT='마이크 열기가 늦어지고 있어요 · 중지한 뒤 Windows 마이크 설정과 장치 상태를 확인해 주세요.'
    def __init__(self,controller,access,*,dictation_source_factory=None,live_clock=None):
        self.cloud=access;self._cloud_closed=False
        self.dictation=DictationSession(access,**({} if dictation_source_factory is None else {'source_factory':dictation_source_factory}))
        self.live=GroqLiveSession(access,controller._generation.service._presentation,
            **({} if dictation_source_factory is None else {'source_factory':dictation_source_factory}),
            **({} if live_clock is None else {'clock':live_clock}))
        self._live_requested=False;self._live_render_count=-1;self._shown_candidate=None;self._live_card_metrics={}
        self._auto_ticket=None;self._auto_cards={};self._auto_cancelled=[];self._auto_notice=''
        self._dictation_requested=False;self._dictation_render_count=-1
        self.cards_log=LiveCardLog();self._start_clicked_at=None
        self._live_start_deadline=None;self._mic_opening=False
        self._mic_open_deadline=None;self._mic_open_slow=False
        self._ignored_starts=0;self._ignored_reason=None
        # Q48: presses the window could not honour are counted, with the reason at press time.
        self._start_blocked={};self._start_press_at=None;self._unprocessed_starts=0;self._unprocessed_last=None
        self._last_start_press=None
        self.restart_requested=False;self.restart_mode=None;self._close_confirmed=False
        self._exclude_ticket=None;self._basis_edit_action=None;self._basis_items=()
        self.file_preparation=FilePreparation();self._file_running=False;self._file_source_factory=None;self._file_start_requested=False
        super().__init__(controller)
        self._stack_delete_pressed={}
        for mode,(_,_,button) in self.cards.items():
            # Keep a press bound to its card if a new result arrives before release.
            button.clicked.disconnect()
            button.pressed.connect(lambda mode=mode:self._remember_stack_delete(mode))
            button.clicked.connect(lambda checked=False,mode=mode:self._delete_pressed_card(mode))
        self._assist_keyboard_help=self.keyboard_help.text()
        modes=QWidget();self._mode_row=modes;mode_row=QHBoxLayout(modes);mode_row.setContentsMargins(0,0,0,0)
        mode_row.addWidget(plain_label('사용 모드'))
        mode_row.addWidget(self.generation_mode)
        self.mode_notice=plain_label('모드는 세션을 시작하기 전이나 끝난 뒤에 바꿀 수 있어요.')
        mode_row.addWidget(self.mode_notice)
        self.generation_mode.currentIndexChanged.connect(self._select_mode)
        # P4: recording-file transcription lives in its own window; nothing here uses the microphone.
        self.audio_dialog=AudioFileDialog(self)
        self.choose_audio_file=self.audio_dialog.choose;self.confirm_audio_file=self.audio_dialog.confirm
        self.cancel_audio_file=self.audio_dialog.cancel;self.file_notice=self.audio_dialog.status
        self.dictation_status=self.audio_dialog.status;self.dictation_partial=self.audio_dialog.partial
        self.dictation_text=self.audio_dialog.transcript;self.export_format=self.audio_dialog.format
        self.export_times=self.audio_dialog.times;self.save_transcript=self.audio_dialog.save
        self.choose_audio_file.clicked.connect(self._choose_audio_file);self.confirm_audio_file.clicked.connect(self._confirm_audio_file)
        self.cancel_audio_file.clicked.connect(self._cancel_audio_file);self.save_transcript.clicked.connect(self._save_transcript)
        panel=QGroupBox('Groq 설정 · 무료 한도만 사용');layout=QVBoxLayout(panel)
        self.key_edit=QLineEdit();self.key_edit.setEchoMode(QLineEdit.EchoMode.Password);self.key_edit.setMaxLength(512)
        self.key_edit.setPlaceholderText('Groq 키 입력');layout.addWidget(self.key_edit)
        self.key_save=QPushButton('키 등록');self.key_load=QPushButton('저장한 키 불러오기');self.key_delete=QPushButton('키 삭제')
        for button in (self.key_save,self.key_load,self.key_delete):layout.addWidget(button)
        self.key_label=plain_label();layout.addWidget(self.key_label)
        self.cloud_label=plain_label();self.usage_label=plain_label()
        layout.addWidget(self.cloud_label);layout.addWidget(self.usage_label)
        layout.addWidget(plain_label('시작을 누르면 음성·전사·선택한 자료가 Groq(미국)로 전송돼요. 무료 한도 안에서만 쓰고, 다른 공급자·모델·유료로 자동 전환하지 않아요.'))
        self.content_layout.insertWidget(0,panel);self.cloud_panel=panel
        self.content_layout.insertWidget(0,modes)
        self.live_panel=QGroupBox('Groq 실시간 발언 · 자동 생성 안 함');live=QVBoxLayout(self.live_panel)
        self.live_status=plain_label();live.addWidget(self.live_status)
        self.live_text=QPlainTextEdit();self.live_text.setReadOnly(True);self.live_text.setAccessibleName('Groq 확정 발언');live.addWidget(self.live_text)
        self.candidate_group=QGroupBox('면접 질문 후보');candidate=QVBoxLayout(self.candidate_group)
        self.candidate_text=plain_label();candidate.addWidget(self.candidate_text)
        row=QHBoxLayout();self.candidate_accept=QPushButton('이 질문으로 답변 준비');self.candidate_edit=QPushButton('수정');self.candidate_ignore=QPushButton('무시')
        self.candidate_accept.clicked.connect(lambda:self._use_candidate(True));self.candidate_edit.clicked.connect(lambda:self._use_candidate(False));self.candidate_ignore.clicked.connect(self._ignore_candidate)
        for button in (self.candidate_accept,self.candidate_edit,self.candidate_ignore):row.addWidget(button)
        candidate.addLayout(row);live.addWidget(self.candidate_group)
        self.card_latency={}
        for mode,(heading,body,button) in self.cards.items():
            label=plain_label();label.setStyleSheet('background:#eef4f5;padding:4px;border-radius:4px;')
            heading.parentWidget().layout().addWidget(label);self.card_latency[mode]=label
        self.metrics_summary=plain_label();live.addWidget(self.metrics_summary)
        self.auto_toggle=QCheckBox('자동 생성 · 발표 모드 · 최소 60초 간격 · 세션 5회')
        self.auto_toggle.setAccessibleName('발표 자동 생성')
        self.auto_toggle.setAccessibleDescription('기본은 꺼짐입니다. 켠 동안 새 확정 발언마다 최대 60초 간격으로 자동 요청합니다.')
        self.auto_toggle.toggled.connect(self._toggle_auto)
        live.addWidget(self.auto_toggle)
        self.auto_notice=plain_label();live.addWidget(self.auto_notice)
        self.save_metrics=QPushButton('숫자 계측 저장');self.save_metrics.clicked.connect(self._save_metrics);live.addWidget(self.save_metrics)
        self.content_layout.insertWidget(2,self.live_panel)
        self.key_save.clicked.connect(self._save_key);self.key_load.clicked.connect(self._load_key);self.key_delete.clicked.connect(self._delete_key)
        # Speech recognition on/off, independent of the session and of question generation.
        self.mic_button=QPushButton('음성 인식')
        self.mic_button.setAccessibleName('음성 인식 켜기·끄기')
        self.mic_button.setAccessibleDescription('질문 시간처럼 다른 사람의 말이 질문 근거에 섞이지 않게 음성 인식만 끄거나 다시 켭니다. 세션과 질문 만들기는 그대로입니다.')
        self.mic_button.setToolTip('음성 인식만 끄고 켭니다 · 세션과 질문 만들기는 그대로예요')
        self.mic_button.clicked.connect(self._toggle_mic)
        self.new_session_button=QPushButton('새 세션')
        self.new_session_button.setAccessibleName('새 세션 시작')
        self.new_session_button.setAccessibleDescription('지금 세션을 정리하고 같은 앱에서 새 세션을 시작합니다.')
        self.new_session_button.clicked.connect(self._new_session)
        self.new_session_button.setVisible(False)
        self._build_layout()
        QApplication.instance().installEventFilter(self)
        self.audio_file_button.clicked.connect(self._open_audio_file)
        self.save_live_transcript.clicked.connect(self._save_live_transcript)
        self.start_timing_label=plain_label('마이크 시작 시간 기록 없음')
        self.start_timing_label.setAccessibleName('마이크 시작 시간')
        self._diagnostics_box.addWidget(self.start_timing_label)
        self._install_steady_buttons()
        self.refresh()
        if dictation_source_factory is None:
            threading.Thread(target=self._preload_capture_import,name='LiveCueSounddevicePreload',daemon=True).start()
    def _save_key(self):
        try:self.cloud.register_key(self.key_edit.text());self.message_label.setText('키를 보호 저장소에 등록했어요.')
        except Exception:self.message_label.setText('키를 저장하지 못했어요. 입력과 보호 저장소를 확인해 주세요.')
        finally:self.key_edit.clear()
        self.refresh()
    def _load_key(self):
        try:self.cloud.load_key()
        except Exception:self.message_label.setText('저장한 키를 불러오지 못했어요.')
        self.refresh()
    def _delete_key(self):
        try:self.cloud.delete_key()
        except Exception:self.message_label.setText('키 삭제를 확인하지 못했어요. 전송은 중지했어요.')
        self.key_edit.clear();self.refresh()
    def _prepare_transfer(self):
        """Start button = consent (user decision 2026-11-05). Loads the stored key only now.

        Returns None when the resume may proceed, else a short ASCII reason code.
        """
        if not self.cloud.has_key():
            try:self.cloud.load_key()
            except Exception:pass
        if not self.cloud.has_key():
            self.message_label.setText('Groq 키가 없어요 · 오른쪽 위 설정에서 키를 등록해 주세요.')
            self.settings_frame.setVisible(True);self.settings_toggle.setChecked(True);return 'no_key'
        try:self.cloud.start_by_user(user_started=True)
        except Exception:
            self.message_label.setText('Groq 전송을 시작하지 못했어요 · 키와 세션 상태를 확인해 주세요.');return 'consent_failed'
        return None
    def _open_settings(self):
        if hasattr(self,'settings_frame'):
            shown=not self.settings_frame.isVisible()
            self.settings_frame.setVisible(shown);self.settings_toggle.setChecked(shown)
    def _start(self):self._send(SessionControl.RESUME)
    def _select_mode(self):
        self.live.interrupt()
        try:
            if not self.live.can_select() or self._file_running:raise ValueError('mode_locked')
            self.live.select(self.generation_mode.currentData())
            self.mode_notice.setText('모드는 세션을 시작하기 전이나 끝난 뒤에 바꿀 수 있어요.')
        except Exception:
            self.generation_mode.blockSignals(True)
            self.generation_mode.setCurrentIndex(self.generation_mode.findData(self.live.mode))
            self.generation_mode.blockSignals(False)
            self.mode_notice.setText('세션 중에는 모드를 바꿀 수 없어요 · 먼저 세션을 중지해 주세요.')
        self.refresh()
    def _show_generation_controls(self,generation):
        return super()._show_generation_controls(generation)
    def _request_generation(self):
        if not self.generation_button.isEnabled() or self._view is None:return
        self.live.metrics.begin(self._view.status.expected)
        super()._request_generation()
    def _generation_query_text(self):
        query=self.generation_query.text()
        manual=None if self._view is None else self._view.manual_input
        return query if query.strip() or manual is None else recent_speech_query(manual.speech)
    def _generation_enabled(self,running,presentation):
        if self._exclude_ticket is not None:return False
        if not presentation:return running
        return running and (bool(self.generation_query.text().strip()) or
            self._view is not None and self._view.manual_input is not None and bool(self._view.manual_input.speech))
    def _on_generation_result(self,result):
        ticket=getattr(result,'ticket',None)
        # A request dropped by the toggle/STOP still owes the gate its discard count.
        if any(ticket is dropped for dropped in self._auto_cancelled):
            self._auto_cancelled=[dropped for dropped in self._auto_cancelled if ticket is not dropped]
            self.live.auto_generation_result(result);self.refresh();return
        if result.ticket is self._auto_ticket:self._finish_auto(result)
    def _card_is_dismissed(self,mode,value):
        return (super()._card_is_dismissed(mode,value) or
            self.cards_log.is_deleted((mode,getattr(value.dismiss_identity,'request_id',None))))
    def _dismiss(self,mode):
        value=self._card_values.get(mode)
        if self._fault or self._closing or self._pending or value is None or not value.dismiss_enabled:return
        key=(mode,getattr(value.dismiss_identity,'request_id',None))
        self.cards_log.remove(key)
        super()._dismiss(mode)
    def _remember_stack_delete(self,mode):
        value=self._card_values.get(mode)
        self._stack_delete_pressed[mode]=None if value is None else (mode,getattr(value.dismiss_identity,'request_id',None))
    def _delete_pressed_card(self,mode):
        key=self._stack_delete_pressed.pop(mode,None)
        if key is not None:self._delete_stack_entry(key)
    def _delete_stack_entry(self,key):
        if self._closing or self._fault:return
        value=self._card_values.get(key[0])
        if value is not None and getattr(value.dismiss_identity,'request_id',None)==key[1]:
            self._dismiss(key[0]);return
        if not self.cards_log.remove(key):return
        retained=self._retained_cards.get(key[0])
        if retained is not None and getattr(retained.dismiss_identity,'request_id',None)==key[1]:
            self._dismissed_cards.add((key[0],retained.dismiss_identity));self._retained_cards.pop(key[0],None)
        self.message_label.setText('선택한 질문을 삭제했어요.');self.refresh()
    def _clear_question_stack(self):
        if self._closing or self._fault:return
        self.cards_log.discard()
        for mode,value in tuple(self._retained_cards.items())+tuple(self._card_values.items()):
            if value.dismiss_identity is not None:self._dismissed_cards.add((mode,value.dismiss_identity))
        self._retained_cards.clear();self._hide_cards()
        self.message_label.setText('쌓인 질문을 모두 삭제했어요.');self.refresh()
    def _ignore_candidate(self):
        try:self.live.candidates.take(self._shown_candidate,ignore=True)
        except ValueError:self.message_label.setText('질문 후보가 바뀌었어요 · 다시 확인해 주세요')
        self.refresh()
    def _use_candidate(self,adopt):
        suggestion=self._shown_candidate
        if suggestion is None or not self.manual_input_button.isEnabled():return
        if self._manual_input_dialog is not None and self._manual_input_dialog.isVisible():return
        if self._view.manual_input is None or self._view.manual_input.expected!=suggestion.expected:return
        try:text=self.live.candidates.take(suggestion)
        except ValueError:self.refresh();return
        self.live.interrupt();self._open_manual_input()
        if self._manual_input_dialog is not None:self._manual_input_dialog.seed_question(text,adopt=adopt)
        self.refresh()
    def _toggle_auto(self,checked):
        try:self.live.set_auto_generation(bool(checked))
        except Exception:
            self.auto_toggle.blockSignals(True);self.auto_toggle.setChecked(False);self.auto_toggle.blockSignals(False)
            self.auto_notice.setText('자동 생성은 발표 모드에서만 켤 수 있어요.')
            return
        if not checked:
            self.auto_notice.setText('')
            self._cancel_auto_request()
        self.refresh()
    def _cancel_auto_request(self):
        """Drop the pending automatic request; the controller cancels through its pause path."""
        ticket=self._auto_ticket
        self.live.cancel_auto_generation()
        if ticket is None:return
        self._auto_ticket=None;self._auto_cancelled.append(ticket)
        try:
            if self._controller.cancel_generation(ticket,user_confirmed=True):
                self.auto_notice.setText('자동 생성을 취소하고 일시정지했어요')
        except Exception:pass
    def _auto_caption(self,identity):
        start=self._auto_cards.get(getattr(identity,'request_id',None))
        if start is None:return None
        seconds=int(start);return f'자동 생성됨 · 발언 {seconds//60:02d}:{seconds%60:02d} 기준'
    def _maybe_auto_generate(self):
        """Issue at most one automatic presentation request; the gate owns the caps."""
        view=self._view;generation=None if view is None else view.generation
        available=not self._pending and not self._closing and not self._fault and self._exclude_ticket is None
        running=(generation is not None and generation.started and generation.alive and generation.ready
            and not generation.closing and not generation.busy and generation.error_code is None)
        if (view is None or not available or not running or self._auto_ticket is not None
                or not self.auto_toggle.isChecked() or self.dictation.mode!='presentation'):return
        manual=view.manual_input
        if manual is None or not manual.speech:return
        claim,reason=self.live.auto_generation_claim()
        if claim is None:
            if reason in ('usage','session_limit'):
                self._auto_notice='자동 생성을 잠시 쉬어요'
                self.auto_notice.setText(self._auto_notice)
            return
        state=view.status.expected
        self.live.metrics.begin(state)
        try:
            self._auto_ticket=self._controller.post_generation(
                GenerationCommand(GenerationMode.PRESENTATION,recent_speech_query(manual.speech),
                    self.generation_difficulty.currentData()),state,user_confirmed=True)
        except Exception:
            self._auto_ticket=None;self.live.auto_generation_denied()
            self.auto_notice.setText('자동 생성 요청을 접수하지 못했어요')
            return
        self._auto_cards_start=claim
    def _finish_auto(self,result):
        self._auto_ticket=None
        claim=getattr(self,'_auto_cards_start',None)
        self._auto_cards_start=None
        if result.status=='completed':
            self._auto_cards[result.request_id]=0. if claim is None else claim.transcript_start
            self.auto_notice.setText('')
        elif self.live.auto_generation_reason(result)=='limit':
            self.auto_notice.setText('자동 생성을 잠시 쉬어요')
        self.live.auto_generation_result(result)
    def _save_metrics(self):
        if not self.save_metrics.isEnabled():return
        directory=QFileDialog.getExistingDirectory(self,'숫자 계측을 저장할 폴더')
        if directory:
            try:self.live.save_metrics(directory,user_confirmed=True);self.message_label.setText('숫자 계측을 저장했어요 · 전사와 질문은 넣지 않았어요.')
            except Exception:self.message_label.setText('계측을 저장하지 못했어요 · 폴더(이동식 매체 포함)와 권한을 확인해 주세요.')
    def _save_transcript(self):
        """Recording-file transcript: only after that file session finished."""
        if not self.save_transcript.isEnabled():return
        folder=QFileDialog.getExistingDirectory(self,'전사를 저장할 폴더')
        if folder:
            try:self.dictation.save(folder,format=self.export_format.currentData(),timestamps=self.export_times.isChecked(),user_confirmed=True)
            except Exception:self.message_label.setText('전사를 저장하지 못했어요 · 폴더(이동식 매체 포함)와 권한을 확인해 주세요.')
        self.refresh()
    def _save_live_transcript(self):
        """This presentation/interview session; cards only when the user asks for them."""
        if not self.save_live_transcript.isEnabled():return
        folder=QFileDialog.getExistingDirectory(self,'이 세션의 전사를 저장할 폴더')
        if folder:
            cards=self.cards_log.rows() if self.include_cards.isChecked() else ()
            try:
                self.live.save(folder,format=self.live_export_format.currentData(),
                    timestamps=self.live_export_times.isChecked(),user_confirmed=True,cards=cards)
                self.message_label.setText('전사 저장을 시작했어요 · 완료 전에는 창을 닫지 말아 주세요.')
            except Exception:self.message_label.setText('전사를 저장하지 못했어요 · 폴더(이동식 매체 포함)와 권한을 확인해 주세요.')
        self.refresh()
    def _open_audio_file(self):
        """P4: recording files get their own window; the microphone session stays untouched."""
        if not self.audio_file_button.isEnabled():return
        self.audio_dialog.show();self.audio_dialog.raise_();self.refresh()
    def _choose_audio_file(self):
        if not self.choose_audio_file.isEnabled():return
        path,_=QFileDialog.getOpenFileName(self,'녹음 파일 선택','','오디오 (*.wav *.mp3 *.m4a)')
        if path:
            try:self.file_preparation.begin(path)
            except Exception:self.file_notice.setText('파일 확인을 시작하지 못했어요.')
        self.refresh()
    def _confirm_audio_file(self):
        if not self.confirm_audio_file.isEnabled():return
        plan=self.file_preparation.plan
        if QMessageBox.question(self,'파일 전사 확인',self.file_preparation.notice+'\n이 오디오를 Groq로 보낼까요?',QMessageBox.StandardButton.Yes|QMessageBox.StandardButton.No,QMessageBox.StandardButton.No)!=QMessageBox.StandardButton.Yes:
            self.file_preparation.close();self.refresh();return
        hint=self.cloud.stt.term_hint;old=self.dictation.source_factory
        self.dictation.source_factory=lambda:FileAudioSource(plan,hint=hint)
        try:self.dictation.select('dictation')
        except Exception:
            self.dictation.source_factory=old;self.file_notice.setText('지금은 파일 전사를 시작할 수 없어요 · 실시간 세션을 먼저 중지해 주세요.')
            self.refresh();return
        self._file_start_requested=True
        if self._send(SessionControl.RESUME):self._file_running=True;self._file_source_factory=old
        else:
            self._file_start_requested=False;self.dictation.source_factory=old
            try:self.dictation.select('presentation')
            except Exception:pass
        self.refresh()
    def _cancel_audio_file(self):
        self.file_preparation.close()
        if self._file_running:self._send(SessionControl.STOP)
        self._finish_audio_file();self.refresh()
    def _finish_audio_file(self):
        self._file_running=False
        self.dictation.file_progress=(0,0);self.file_preparation.close()
        if self._file_source_factory is not None:
            self.dictation.source_factory=self._file_source_factory;self._file_source_factory=None
        # The file session kept the LLM source blocked; the live session is the only mic path.
        try:self.dictation.select('presentation')
        except Exception:pass
    def _preload_capture_import(self):
        try:
            started=time.monotonic()
            import sounddevice  # noqa: F401 - pre-import only; never opens a device.
            self._capture_preload_ms=(time.monotonic()-started)*1000
        except Exception:pass
    def _sync_start_timing(self):
        if not hasattr(self,'start_timing_label'):return
        timing=self.live.start_timing;parts=[];total=0.;complete=True
        for label,key in (('시작→재개 확인','button_to_ready_ms'),('sounddevice 준비','import_ms'),
                          ('장치 선택','device_select_ms'),('스트림 열기','stream_open_ms')):
            value=timing.get(key)
            if value is None:complete=False;continue
            parts.append(f'{label} {value:.0f} ms');total+=value
        for label,key in (('RAW 시도','raw_open_ms'),('기본 재시도','default_open_ms')):
            value=timing.get(key)
            if value is not None:parts.append(f'{label} {value:.0f} ms')
        if timing.mode() is not None:parts.append('모드 '+timing.mode())
        if timing.stage() is not None and (self.live.listening()=='opening' or self._mic_failure_hint(None,self.live.read()) is not None):
            parts.append('단계 '+timing.stage())
        for stage,code in timing.failures():parts.append('실패 '+stage+(f' {code}' if code is not None else ''))
        if timing.get('raw_skipped')==1.:parts.append('RAW 건너뜀')
        if self._ignored_starts:parts.append(f'무시된 시작 {self._ignored_starts}회({self._ignored_reason})')
        if self._start_blocked:
            codes=' · '.join(f'{code} {count}' for code,count in sorted(self._start_blocked.items()))
            parts.append(f'꺼진 시작 누름 {sum(self._start_blocked.values())}회({codes})')
        if self._unprocessed_starts:
            press,processed,why=self._unprocessed_last
            when=(f'누름 {self._wall_time(press)} · 처리 없음' if processed is None else
                f'누름 {self._wall_time(press)} → 처리 {self._wall_time(processed)} ({(processed-press)*1000:.0f} ms)')
            parts.append(f'처리 안 된 시작 누름 {self._unprocessed_starts}회({why}) · '+when)
        text=(' · '.join(parts)+(' · 총 %.0f ms'%total if complete else '')) if parts else '마이크 시작 시간 기록 없음'
        preload=getattr(self,'_capture_preload_ms',None)
        if preload is not None:text+=' · 사전 준비 %.0f ms'%preload
        self.start_timing_label.setText(text)
    @staticmethod
    def _wall_time(value):
        whole=int(value)
        return time.strftime('%H:%M:%S',time.localtime(whole))+f'.{int((value-whole)*1000):03d}'
    def _note_rejected_start(self,reason,message):
        """A start the window could not honour: count it and say why (short ASCII code only)."""
        if type(reason) is not str or not reason.isascii() or len(reason)>32:raise ValueError('invalid_start_reason')
        self._ignored_starts+=1;self._ignored_reason=reason
        self._record_unprocessed_start(reason,time.time())
        if message:self.message_label.setText(message)
    def eventFilter(self,watched,event):
        """Q48: a press on Start is counted even when Qt never turns it into a click."""
        if not isinstance(watched,QWidget) or not (watched is self or self.isAncestorOf(watched)):
            return False
        if (event.type()==QEvent.Type.MouseButtonPress and not self._closing
                and event.button()==Qt.MouseButton.LeftButton):
            self._note_start_press(event)
        return super().eventFilter(watched,event)
    def _note_start_press(self,event):
        point=event.globalPosition().toPoint();now=time.monotonic();last=self._last_start_press
        # Qt re-delivers an ignored press to the parent widget; the same physical press is one click.
        if last is not None and last[0]==point.x() and last[1]==point.y() and now-last[2]<.005:return
        self._last_start_press=(point.x(),point.y(),now)
        button=self.start_button
        if not button.isVisible() or not button.rect().contains(button.mapFromGlobal(point)):return
        if button.isEnabled():self._begin_start_press()
        else:self._count_blocked_start_press()
    def _begin_start_press(self):
        # A previous press that never reached _send stays visible as its own counted click.
        if self._start_press_at is not None:self._record_unprocessed_start('press_lost',None)
        self._start_press_at=time.time()
    def _count_blocked_start_press(self):
        reason=self._start_block_reason() or 'unknown'
        self._start_blocked[reason]=self._start_blocked.get(reason,0)+1
        self._sync_start_timing()
    def _record_unprocessed_start(self,reason,processed_at):
        press=self._start_press_at
        if press is None:return
        self._unprocessed_starts+=1;self._unprocessed_last=(press,processed_at,reason)
        self._start_press_at=None;self._sync_start_timing()
    def _start_block_reason(self,state=None):
        """Short ASCII code for why Start cannot run now; mirrors refresh()'s order."""
        if self._closing:return 'closing'
        if self._fault:return 'fault'
        if self._mic_opening:return 'mic_opening'
        if self._pending:return 'pending'
        view=self._view
        if view is None:return 'worker_not_ready'
        if view.session_closed_observed:return 'closed'
        expected=view.status.expected
        if expected is None:return 'worker_not_ready'
        if expected.closed:return 'closed'
        state=self.cloud.view() if state is None else state
        if expected.epoch!=state.epoch:return 'stale_state'
        if self.file_preparation.plan is not None or not self.file_preparation.finished():return 'file_prep'
        if self._file_running:return 'file_running'
        # While a session is running Start is not the control (stop/pause are); no block reason.
        live=self.live.read()
        if view.status.phase is SessionPhase.RUNNING or live.active or live.busy:return None
        if (self.live.source_factory is GroqMicSource and not self.live.capture_dependency_available()
                and not live.active and not live.finished):return 'no_capture'
        if not self.resume_button.isEnabled():return 'not_ready'
        return None
    def _sync_start_button(self,state):
        """One place decides the start slot: label, enablement and the new-session swap."""
        view=self._view
        closed=view is not None and view.session_closed_observed and self._safe_to_close(view)
        self.new_session_button.setVisible(closed)
        self.new_session_button.setEnabled(closed and not self._closing and not self._pending and not self._fault)
        self.start_button.setVisible(not closed)
        reason=None if closed else self._start_block_reason(state)
        self.start_button.setText('시작' if reason is None else self.START_TEXT.get(reason,'준비 중…'))
        if closed or reason is not None:self.start_button.setEnabled(False)
    def _toggle_mic(self):
        """Turn speech recognition off/on only. The session and question generation keep running."""
        if self._exclude_ticket is not None or not self.mic_button.isEnabled():return
        listening=self.live.listening()
        if listening=='on':
            self._live_requested=False;self._mic_opening=False
            if self.live.stop_listening():
                self.message_label.setText('음성 인식을 껐어요 · 이제 말해도 질문 근거에 들어가지 않아요. 질문 만들기는 지금까지의 발언으로 쓸 수 있어요.')
        elif listening=='off':
            # A fresh record for this attempt; a refused start keeps the previous diagnostics.
            previous=self.live.start_timing;self.live.start_timing=MicStartTiming()
            try:
                self.live.start(user_started=True)
                self._begin_mic_open()
            except Exception:
                self.live.start_timing=previous
                self.message_label.setText('음성 인식을 켜지 못했어요 · 마이크와 전송 설정을 확인해 주세요.')
        self.refresh()
    def _begin_mic_open(self):
        self._mic_opening=True;self._mic_open_slow=False
        self._mic_open_deadline=time.monotonic()+self.MIC_OPEN_WAIT_SECONDS
        self.message_label.setText('마이크 여는 중…')
    def _sync_mic_open(self,live):
        if not self._mic_opening or self._live_requested:return
        listening=self.live.listening()
        if listening=='on' or not live.active:
            self._mic_opening=False;self._mic_open_deadline=None;self._mic_open_slow=False
            if listening=='on':self.message_label.setText('음성 인식을 켰어요 · 새 발언이 질문 근거에 들어가요.')
            elif live.notice:self.message_label.setText(live.notice)
            elif self.message_label.text() in ('마이크 여는 중…',self.MIC_OPEN_SLOW_TEXT):
                self.message_label.setText('음성 인식이 꺼졌어요.')
        elif (listening=='opening' and not self._mic_open_slow and self._mic_open_deadline is not None
                and time.monotonic()>=self._mic_open_deadline):
            # Native open remains owned by its worker. Warn once and leave Stop
            # available; do not close the stream from the GUI or start a retry.
            self._mic_open_slow=True
            self.message_label.setText(self.MIC_OPEN_SLOW_TEXT)
    def _mic_button_state(self,state,live):
        """(text, enabled, on) for the mic button."""
        if self._exclude_ticket is not None:
            return ('근거 복원 중…' if self._basis_edit_action is ManualInputAction.UNDO_EXCLUSION else '근거 제외 중…'),False,False
        listening=self.live.listening()
        if listening=='opening':return '음성 인식 여는 중…',False,False
        if listening=='stopping':return '음성 인식 끄는 중…',False,True
        view=self._view;expected=None if view is None else view.status.expected
        running=(expected is not None and not expected.paused and not expected.closed and state.ready
                 and not self._pending and not self._closing and not self._fault and not self._file_running
                 and not (view is not None and view.session_closed_observed))
        if listening=='on':return '음성 인식 끄기',running,True
        if running and self.live.capture_dependency_available():return '음성 인식 켜기',True,False
        return '음성 인식 꺼짐',False,False
    def _sync_mic_button(self,state,live):
        text,enabled,on=self._mic_button_state(state,live)
        self.mic_button.setText(text);self.mic_button.setEnabled(enabled)
        if self.mic_button.property('listening')!=on:
            self.mic_button.setProperty('listening',on)
            self.mic_button.style().unpolish(self.mic_button);self.mic_button.style().polish(self.mic_button)
    MIC_RETRY_HINT=' · 우측의 [음성 인식 켜기]로 다시 시도할 수 있어요.'
    def _mic_failure_hint(self,state,live):
        """None unless the shown notice is this attempt's capture failure; else the retry hint or ''."""
        if not live.notice or live.notice!=self.live.start_timing.failure_notice():return None
        retry=(state is not None and self._mic_button_state(state,live)[1]
               and self.live.listening()=='off' and not live.finished)
        return self.MIC_RETRY_HINT if retry else ''
    def _sync_mic_failure_notice(self,live,hint):
        if hint is not None and self.message_label.text() in (live.notice,live.notice+self.MIC_RETRY_HINT):
            self.message_label.setText(live.notice+hint)
    def _sync_basis_label(self):
        """Show which speech the next question is built from, so room noise is visible before it is used."""
        if not hasattr(self,'basis_label'):return
        manual=None if self._view is None else self._view.manual_input
        speech=() if manual is None else tuple(manual.speech)
        text=recent_speech_query(speech).strip()
        self.basis_label.setText('질문 근거 발언: '+((text if len(text)<=90 else '…'+text[-90:]) if speech else '아직 없어요'))
        items=tuple((s.segment_id,s.revision,s.text) for s in speech)
        if items!=self._basis_items:
            selected=self.basis_choices.currentData();self.basis_choices.blockSignals(True)
            self.basis_choices.clear()
            for segment,revision,body in items:
                index=self.basis_choices.count()
                self.basis_choices.addItem(body[:90]+('…' if len(body)>90 else ''),(segment,revision))
                tooltip='<qt>'+escape(body).replace('\n','<br>')+'</qt>'
                self.basis_choices.setItemData(index,tooltip,Qt.ItemDataRole.ToolTipRole)
            index=self.basis_choices.findData(selected)
            if index>=0:self.basis_choices.setCurrentIndex(index)
            self.basis_choices.blockSignals(False);self._basis_items=items
        available=(self.live.mode=='presentation' and self.manual_input_button.isEnabled()
            and self._exclude_ticket is None and not self._pending and not self._closing and not self._fault
            and not self._file_running and self.live.listening()=='off')
        self.basis_choices.setEnabled(available and bool(speech))
        self.exclude_basis_button.setEnabled(available and bool(speech))
        self.undo_basis_button.setEnabled(available and manual is not None and manual.can_undo_exclusion)
        self.basis_help.setText('음성 인식을 끈 뒤 제외할 발언을 고르세요 · 원래 전사는 남아요')
        self.basis_controls.setVisible(self.live.mode=='presentation')
    def _exclude_basis_speech(self):
        if not self.exclude_basis_button.isEnabled() or self.live.listening()!='off':return
        manual=None if self._view is None else self._view.manual_input
        selected=self.basis_choices.currentData()
        if manual is None or not any((s.segment_id,s.revision)==selected for s in manual.speech):
            self.refresh();return
        command=ManualInputCommand(ManualInputAction.EXCLUDE_SPEECH,selected[0],selected[1])
        self._post_basis_edit(command,manual.expected)
    def _undo_basis_exclusion(self):
        if not self.undo_basis_button.isEnabled() or self.live.listening()!='off':return
        manual=None if self._view is None else self._view.manual_input
        if manual is None or not manual.can_undo_exclusion:self.refresh();return
        self._post_basis_edit(ManualInputCommand(ManualInputAction.UNDO_EXCLUSION),manual.expected)
    def _post_basis_edit(self,command,expected):
        try:
            self._exclude_ticket=self._controller.post_manual_input(command,expected,user_confirmed=True)
            self._basis_edit_action=command.action
        except Exception:
            self.message_label.setText('발언이 바뀌었어요 · 다시 선택해 주세요.');self.refresh();return
        self.live.auto.discard_context();self.live.candidates.clear();self.live.metrics.interrupt()
        if self._auto_ticket is not None:
            self._auto_cancelled.append(self._auto_ticket);self._auto_ticket=None
        self.cards_log.discard()
        self._clear_cards()
        self.message_label.setText('마지막으로 제외한 발언을 복원하는 중이에요.'
            if command.action is ManualInputAction.UNDO_EXCLUSION else '선택한 발언을 질문 근거에서 제외하는 중이에요.')
        self.refresh()
    def _on_manual_input_result(self,result):
        if result.ticket is not self._exclude_ticket:return
        undo=self._basis_edit_action is ManualInputAction.UNDO_EXCLUSION
        self._exclude_ticket=None
        self._basis_edit_action=None
        if result.status=='completed':
            self.message_label.setText('마지막 제외를 취소하고 질문 근거를 복원했어요.' if undo else
                '선택한 발언을 질문 근거에서 제외했어요 · 원래 전사는 남아요.')
        else:
            self.message_label.setText('제외를 취소하지 못했어요 · 현재 근거를 확인해 주세요.' if undo else
                '발언을 제외하지 못했어요 · 현재 근거를 확인하고 다시 선택해 주세요.')
    START_TEXT={'closing':'세션 정리 중…','fault':'상태 확인 필요','mic_opening':'마이크 여는 중…',
        'pending':'요청 처리 중…','worker_not_ready':'준비 중…','stale_state':'준비 중…',
        'file_prep':'파일 준비 중…','file_running':'파일 전사 중…','no_capture':'마이크 입력 없음',
        'not_ready':'준비 중…','closed':'세션 종료됨'}
    def _new_session(self):
        """Q48: discard this window through the normal close path; the app opens a new session."""
        if not self.new_session_button.isEnabled():return
        text='새 세션을 시작할까요?'
        if self._unsaved_transcript():
            text='저장하지 않은 전사는 사라져요. '+text
        # Materials and experiences live only in this session's memory library (Q48 survey).
        text+='\n등록한 참고자료·등록 경험은 새 세션에서 다시 등록해야 해요.'
        if QMessageBox.question(self,'새 세션',text,QMessageBox.StandardButton.Yes|QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.No)!=QMessageBox.StandardButton.Yes:return
        self.restart_mode=self.live.mode
        self.restart_requested=True
        self.close()
    def _send(self,action,**kwargs):
        starting=action is SessionControl.RESUME
        if starting and self._start_press_at is None:self._start_press_at=time.time()
        if starting and self._file_running:
            self._note_rejected_start('file_running','파일 전사 중에는 시작할 수 없어요 · 끝난 뒤 다시 시작해 주세요.')
            return False
        clicked_at=time.monotonic() if starting else None
        if starting:
            self.live.start_timing.reset();self._start_clicked_at=None
        if starting:
            blocked=self._prepare_transfer()
            if blocked is not None:
                self._note_rejected_start(blocked,'');self.refresh();return False
        if starting and not self.cloud.view().ready:
            self._note_rejected_start('not_ready','전송 준비가 끝나지 않았어요 · 잠시 뒤 다시 시작해 주세요.')
            self.refresh();return False
        if starting and not self._file_start_requested and not self.live.capture_dependency_available():
            self._note_rejected_start('no_capture','마이크 입력 구성 요소가 없어요 · 실행 환경을 확인해 주세요.')
            self.refresh();return False
        if action in (SessionControl.PAUSE,SessionControl.STOP):
            self._live_requested=False;self._start_clicked_at=None;self._start_press_at=None;self._mic_opening=False;self.live.interrupt()
            self._mic_open_deadline=None;self._mic_open_slow=False
            self._dictation_requested=False;self.dictation.interrupt();self.cloud.interrupt()
        accepted=super()._send(action,**kwargs)
        if not accepted and starting:
            self._note_rejected_start('session_rejected','시작 요청을 접수하지 못했어요 · 세션 상태를 확인해 주세요.')
        if accepted and starting:
            self._start_clicked_at=clicked_at
            self._live_start_deadline=clicked_at+self.START_WAIT_SECONDS
            self._mic_opening=not self._file_start_requested
            self.dictation.mark_started()
            self._dictation_requested=self._file_start_requested
            self._live_requested=not self._file_start_requested
            self._file_start_requested=False
            self.refresh()
        return accepted
    def refresh(self):
        return self._steady_refresh(self._refresh_body)
    def _refresh_body(self):
        super().refresh()
        if not hasattr(self,'settings_frame'):return
        state=self.cloud.view()
        if self._live_requested and not self._pending:
            expected=None if self._view is None else self._view.status.expected
            resumed=state.ready and expected is not None and not expected.paused
            if resumed:
                self._live_requested=False
                if self._start_clicked_at is not None:
                    self.live.start_timing.set(button_to_ready_ms=max(0.,(time.monotonic()-self._start_clicked_at)*1000))
                    self._start_clicked_at=None
                try:self.live.start(user_started=True)
                except Exception:
                    self._mic_opening=False
                    self._note_rejected_start('start_failed','실시간 전사를 시작하지 못했어요 · 마이크와 전송 설정을 확인해 주세요.')
                else:self._start_press_at=None;self._begin_mic_open()
            elif expected is not None and expected.closed:
                self._live_requested=False;self._mic_opening=False;self._start_clicked_at=None
                self._note_rejected_start('closed','세션이 닫혀 마이크를 켜지 못했어요 · 다시 시작해 주세요.')
            elif self._live_start_deadline is not None and time.monotonic()>self._live_start_deadline:
                self._live_requested=False;self._mic_opening=False;self._start_clicked_at=None
                self._note_rejected_start('resume_timeout','재개 확인이 늦어 마이크를 켜지 못했어요 · 다시 시작해 주세요.')
            # Otherwise keep the request: the next refresh checks again instead of dropping the click.
        if self._dictation_requested and not self._pending:
            self._dictation_requested=False
            if state.ready and self._view is not None and self._view.status.expected is not None and not self._view.status.expected.paused:
                try:self.dictation.start(user_started=True)
                except Exception:self.message_label.setText('실시간 전사를 시작하지 못했어요 · 마이크와 전송 설정을 확인해 주세요.')
        speech=self.dictation.read();dictating=speech.mode=='dictation'
        if self._file_running and speech.finished:self._finish_audio_file()
        current_live=self.live.read()
        self._sync_mic_open(current_live)
        self._sync_mode_layout()
        idle_text='시작을 누르면 마이크를 켜요'
        expected_now=None if self._view is None else self._view.status.expected
        if (not current_live.active and not current_live.finished and expected_now is not None
                and not expected_now.paused and not expected_now.closed):
            idle_text='음성 인식이 꺼져 있어요 · 전사 옆 음성 인식 켜기로 다시 켤 수 있어요'
        listening=self.live.listening()
        mic_hint=self._mic_failure_hint(state,current_live)
        self.live_status.setText(current_live.notice+(mic_hint or '') if current_live.notice else (self.MIC_OPEN_SLOW_TEXT if self._mic_open_slow and listening=='opening'
            else '마이크 여는 중…' if listening=='opening' else '마이크 끄는 중…' if listening=='stopping'
            else '전사 중…' if current_live.busy else '마이크 입력 중 · 생성은 직접 눌러 주세요' if current_live.active else idle_text))
        if (self.live.source_factory is GroqMicSource and not self.live.capture_dependency_available()
                and not current_live.active and not current_live.finished):
            self.live_status.setText('마이크 입력 구성 요소가 없어요 · 실행 환경을 확인해 주세요.')
            self.start_button.setEnabled(False);self.resume_button.setEnabled(False)
        if len(current_live.rows)!=self._live_render_count:
            self._live_render_count=len(current_live.rows)
            self.live_text.setPlainText('\n'.join(f'[{timestamp(r.start_seconds)}] {r.text}' for r in current_live.rows))
        self._shown_candidate=self.live.candidates.read()
        self.candidate_group.setVisible(not dictating and self._shown_candidate is not None)
        self.candidate_text.setText(self._shown_candidate.candidate.text if self._shown_candidate else '')
        if self._fault or self._closing:self.cards_log.discard()
        else:self.cards_log.observe(self._card_values,self.live.metrics.clock())
        for mode,value in self._card_values.items():
            automatic=self._auto_caption(value.dismiss_identity) is not None
            metrics=self.live.metrics.displayed(value.dismiss_identity,automatic=automatic)
            if metrics is not None:self._live_card_metrics[mode]=(value.dismiss_identity,metrics,automatic)
        for mode,label in self.card_latency.items():
            card=self._card_values.get(mode);entry=self._live_card_metrics.get(mode)
            caption=self._auto_caption(card.dismiss_identity) if card is not None else None
            prefix=(caption+' · ') if caption else '수동 생성 · '
            label.setText(prefix+' · '.join(f'{name} {value:.0f} ms' for name,value in
                zip(('전사','생성','발화 끝→카드','버튼→카드'),entry[1]) if value is not None)
                if not dictating and card is not None and entry is not None and entry[0]==card.dismiss_identity else '')
        summary=self.live.auto_generation_summary()
        auto_text=(' · 자동 %d건 · 건너뜀 %d%s · 취소 %d · 폐기 %d' % (summary.automatic,summary.skipped,
            f'({summary.reason_text()})' if summary.reasons else '',summary.cancelled,summary.discarded))
        self.metrics_summary.setText(('세션 요약 · '+' / '.join(f'{name} {row[1]}건 · 중앙 {row[2]:g} ms · 최대 {row[3]:g} ms'
            for name,row in zip(self.live.metrics.NAMES,self.live.metrics.summary()))+auto_text) if current_live.finished else '')
        self.auto_toggle.setVisible(not dictating and self.live.mode=='presentation')
        self.auto_toggle.setEnabled(not dictating and not self._closing and not self._fault and not self._pending)
        if self.live.mode!='presentation' and self.auto_toggle.isChecked():
            self.auto_toggle.blockSignals(True);self.auto_toggle.setChecked(False);self.auto_toggle.blockSignals(False)
            self.live.set_auto_generation(False)
        self.save_metrics.setEnabled(not dictating and current_live.finished and any(row[1] for row in self.live.metrics.summary()) and not self._closing)
        self._maybe_auto_generate()
        file_idle=self.file_preparation.finished() and not self._file_running and not self._pending
        self.choose_audio_file.setEnabled(file_idle and not self.live.read().active and not self._closing)
        self.confirm_audio_file.setEnabled(self.choose_audio_file.isEnabled() and self.file_preparation.plan is not None)
        self.cancel_audio_file.setEnabled(not self.file_preparation.finished() or self.file_preparation.plan is not None or self._file_running and not speech.finished)
        notice=self.file_preparation.notice or 'MP3·M4A: 지원 준비 중'
        if self._file_running:notice+=f' · 완료 {self.dictation.file_progress[0]}/{self.dictation.file_progress[1]}'
        if speech.saved_path is not None:notice+=' · '+speech.saved_path.name
        notice=speech.notice or notice
        self.audio_dialog.observe(view=[f'[{timestamp(row.start_seconds)}] {row.text}' for row in speech.rows],
            preparation=self.file_preparation,running=speech.busy,notice=notice,saved_name=None,
            saving=speech.saving,save_enabled=speech.finished and bool(speech.rows) and not self._closing)
        self.audio_file_button.setEnabled(not self._closing and not self.live.read().active and not self._file_running and not self._pending)
        self.generation_mode.setEnabled(not self._pending and not self._closing and self.live.can_select() and not self._file_running)
        self.save_live_transcript.setEnabled(current_live.finished and bool(current_live.rows) and not self._closing)
        self.include_cards.setEnabled(bool(self.cards_log.rows()) and current_live.finished)
        if not self.include_cards.isEnabled():self.include_cards.setChecked(False)
        self.keyboard_help.setText('Ctrl+Shift+S: 세션 중지 · 전사는 세션이 끝난 뒤 직접 저장해 주세요.')
        if dictating:
            for button in (self.generation_button,self.generation_cancel_button,self.materials_button,self.experiences_button,self.manual_input_button):button.setEnabled(False)
            for name in ('request','request_keypad','cancel'):self._shortcuts[name].setEnabled(False)
            self._hide_cards()
        for mode,(_,body,_) in self.cards.items():body.parentWidget().setVisible(not dictating and self._card_visible(mode))
        self.key_label.setText('등록 키: '+state.masked_key)
        self.cloud_label.setText(CONSENT_EXPIRED if state.consent_expired else '시작을 누르면 전송해요 · 키가 필요해요.' if not state.ready else
            '클라우드 전송 중 · 실제 외부 연결은 차단됨' if state.cloud_transfer else '클라우드 전송 대기 · 일시정지')
        if self.cloud.external_enabled:
            self.cloud_label.setText(CONSENT_EXPIRED if state.consent_expired else '클라우드 전송: '+self.cloud.external_status())
        def stamp(value):return datetime.fromtimestamp(value,timezone.utc).strftime('%m-%d %H:%M:%S UTC')
        self.usage_label.setText(f'오늘 요청 {state.requests}회 · 오디오 {state.audio_seconds:g}초 · 토큰 {state.tokens}개\n'
            f'남은 하루 한도 {state.remaining_percent:.1f}% · 한도 갱신 {stamp(state.reset_at)} · 표시 갱신 {stamp(state.updated_at)}\n'+state.notice)
        self.activity_label.setText(('마이크: 켜짐' if speech.microphone=='on' else '마이크: 종료 확인 필요' if speech.microphone=='error' else '마이크: 꺼짐')+
            ' · 음성 파일 저장: 안 함 · 실제 외부 호출: 차단됨')
        if self.cloud.external_enabled:
            self.activity_label.setText(('마이크: 켜짐' if speech.microphone=='on' else '마이크: 종료 확인 필요' if speech.microphone=='error' else '마이크: 꺼짐')+
                ' · 음성 파일 저장: 안 함 · 클라우드 전송: '+self.cloud.external_status())
        if not dictating:self.activity_label.setText(('마이크: 켜짐' if current_live.microphone=='on' else '마이크: 종료 확인 필요' if current_live.microphone=='error' else '마이크: 꺼짐')+
            ' · 음성 파일 저장: 안 함 · 클라우드 전송: '+(self.cloud.external_status() if self.cloud.external_enabled else '실제 외부 호출 차단됨'))
        current=self._view is not None and self._view.status.expected is not None and self._view.status.expected.epoch==state.epoch
        self.start_button.setEnabled(current and self.resume_button.isEnabled())
        if self.file_preparation.plan is not None or not self.file_preparation.finished():
            self.start_button.setEnabled(False);self.resume_button.setEnabled(False)
        if self._file_running:
            self.pause_button.setEnabled(False);self.resume_button.setEnabled(False);self.start_button.setEnabled(False)
        if not current:
            for b in (self.start_button,self.resume_button,self.generation_button):b.setEnabled(False)
        if not state.ready:self.generation_button.setEnabled(False)
        if dictating and not self._file_running and not speech.finished and not self.dictation.capture_dependency_available():
            self.start_button.setEnabled(False);self.resume_button.setEnabled(False)
            self.dictation_status.setText('마이크 입력 구성 요소가 없어요 · 실행 환경을 확인해 주세요.')
        self._sync_start_button(state)
        self._sync_mic_button(state,current_live)
        self._sync_mic_failure_notice(current_live,mic_hint)
        self._sync_basis_label()
        self._sync_header(state,speech if dictating else current_live)
        self._sync_start_timing()
        current={mode:(mode,value.dismiss_identity.request_id) for mode,value in self._card_values.items()
            if value.dismiss_identity is not None}
        self.question_stack.sync(self.cards_log.entries(),current,
            {mode:body.parentWidget() for mode,(_,body,_) in self.cards.items()},self.live.mode,
            None if self._view is None else self._view.status.expected,enabled=not self._closing and not self._fault,
            limit=self.cards_log.LIMIT)
        self.question_stack.setVisible(not dictating)
    def _unsaved_transcript(self):
        return any(view.rows and view.saved_path is None for view in (self.live.read(),self.dictation.read()))
    def closeEvent(self,event):
        # Audit ②: the cleanup below wipes the transcripts at once, so an unsaved one needs a yes first.
        # A confirmed new session and the follow-up close after stop/cleanup are not asked again.
        if not self._close_confirmed and not self.restart_requested and self._unsaved_transcript():
            if QMessageBox.question(self,'창 닫기','저장하지 않은 전사는 사라져요. 창을 닫을까요?',
                    QMessageBox.StandardButton.Yes|QMessageBox.StandardButton.No,
                    QMessageBox.StandardButton.No)!=QMessageBox.StandardButton.Yes:
                event.ignore();return
            self._close_confirmed=True
        self._stack_delete_pressed.clear()
        self._basis_items=();self._exclude_ticket=None;self._basis_edit_action=None
        if hasattr(self,'basis_choices'):self.basis_choices.clear()
        self._live_requested=False;self._start_clicked_at=None;self._auto_ticket=None;self._auto_cards.clear();self._auto_cancelled.clear()
        self._mic_opening=False;self._mic_open_deadline=None;self._mic_open_slow=False
        self.cards_log.clear()
        if hasattr(self,'question_stack'):self.question_stack.clear()
        if hasattr(self,'audio_dialog'):self.audio_dialog.close()
        if hasattr(self,'auto_notice'):self.auto_notice.clear()
        self.live.close()
        if hasattr(self,'live_text'):
            self._live_render_count=-1;self.live_text.clear();self.candidate_text.clear();self.metrics_summary.clear()
            for label in self.card_latency.values():label.clear()
        self.file_preparation.close()
        self._dictation_requested=False;self.dictation.close()
        if hasattr(self,'dictation_text'):self.dictation_text.clear();self.dictation_partial.clear()
        if not self._cloud_closed:
            self._cloud_closed=True;self.cloud.close();self.key_edit.clear()
        super().closeEvent(event)
        if event.isAccepted():
            # Q48: the app tears this window down after the event loop returns (bootstrap.settle).
            app=QApplication.instance()
            if app is not None:app.removeEventFilter(self)
    def _safe_to_close(self,view):
        return super()._safe_to_close(view) and self.dictation.wait_closed(0) and self.live.wait_closed(0) and self.file_preparation.finished()
