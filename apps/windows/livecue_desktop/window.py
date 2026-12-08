"""Qt view of a supplied controller; no capture, inference or network bootstrap."""
import hashlib
import os
from dataclasses import replace
from pathlib import Path
from PySide6.QtCore import Qt, QTimer, QEvent
from PySide6.QtGui import QFont, QFontDatabase, QFontMetrics, QShortcut, QKeySequence
from PySide6.QtWidgets import QWidget, QLabel, QPushButton, QPlainTextEdit, QVBoxLayout, QHBoxLayout, QGroupBox, QComboBox, QLineEdit, QScrollArea, QGridLayout, QLayout

from backend.livecue.application.desktop_controller import DesktopController, WorkerPhase
from backend.livecue.application.engine_session import SessionControl
from backend.livecue.domain.engines import LLMEngine
from .view_text import build_desktop_text
from .runtime_view import validate_provenance,runtime_text
from .settings_dialog import EngineSettingsDialog
from .material_dialog import MaterialDialog
from .reference_dialog import MaterialReferenceDialog
from backend.livecue.application.material_reference import MaterialReferenceQuery
from .experience_dialog import ExperienceDialog
from .manual_input_dialog import ManualInputDialog
from backend.livecue.application.synthetic_generation import GenerationCommand,GenerationMode
from backend.livecue.application.generation_notice import generation_message


def plain_label(text=''):
    label = QLabel(text)
    label.setTextFormat(Qt.TextFormat.PlainText)
    label.setWordWrap(True)
    return label


FONT_DIR = Path(__file__).resolve().parent / 'fonts'
# User decision 2026-11-05: use the bundled NanumGothic (SIL OFL 1.1) on every PC instead of
# the Windows-only Malgun Gothic. Files are pinned so a swapped font file is refused.
BUNDLED_FONTS = {
    'NanumGothic-Regular.ttf': '76f45ef4a6bcff344c837c95a7dcc26e017e38b5846d5ae0cdcb5b86be2e2d31',
    'NanumGothic-Bold.ttf': 'f96298f9fb18e364d2370f4c3ce948ac67a2b61af992d7234bc15c42b033c674',
}
KOREAN_FONT_FAMILY = 'NanumGothic'


def windows_korean_font():
    """Load the bundled NanumGothic and check Korean glyphs. Name kept for existing callers.

    Fails rather than silently drawing unreadable Korean when the bundled font is missing,
    altered or lacks the required glyphs.
    """
    family = KOREAN_FONT_FAMILY
    if family not in QFontDatabase.families():
        for name, digest in BUNDLED_FONTS.items():
            raw = (FONT_DIR / name).read_bytes()
            if hashlib.sha256(raw).hexdigest() != digest:
                raise ValueError('Bundled Korean font altered')
            font_id = QFontDatabase.addApplicationFontFromData(raw)
            if family not in QFontDatabase.applicationFontFamilies(font_id):
                raise ValueError('Bundled Korean font unavailable')
    font = QFont(family, 11)
    metrics = QFontMetrics(font)
    if not all(metrics.inFontUcs4(ord(c)) for c in '가나다발표면접근거'):
        raise ValueError('Korean glyphs unavailable')
    return font


class LiveCueWindow(QWidget):
    # Q46: keep the last shown card until dismissed/replaced. Only the Groq live window opts in;
    # the base window keeps the original rule (edits, pause or pending controls hide old cards).
    RETAIN_CARDS = False
    """GUI thread only: cached reads and bounded command admission, never join.

    The owner supplies a controller constructed on the same GUI thread. Closing
    an active session requests STOP once and waits by timer for observed cleanup.
    A failed/uncertain cleanup keeps the window open; no silent forced exit.
    """

    def __init__(self, controller, parent=None,*,runtime_provenance=None):
        if type(controller) is not DesktopController:
            raise ValueError('A local desktop controller is required')
        super().__init__(parent)
        validate_provenance(runtime_provenance);self._runtime_provenance=runtime_provenance
        self.setFont(windows_korean_font())
        self._controller = controller
        self._started = False
        self._closing = False
        self._stop_sent = False
        self._fault = False
        self._pending = set()
        self._card_values = {}
        self._retained_cards = {}
        self._dismissed_cards = set()
        self._view = None
        self._settings_dialog = None
        self._material_dialog = None
        self._experience_dialog = None
        self._manual_input_dialog = None
        self._generation_ticket = None
        self._stt_demo_ticket = None
        self.setWindowTitle('LiveCue AI')
        self.resize(820, 900)
        self.setMinimumSize(480,360)
        self._outer_layout=QVBoxLayout(self)
        self.viewport_scroll=QScrollArea()
        self.viewport_scroll.setWidgetResizable(True)
        self.viewport_scroll.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.content=QWidget();layout=QVBoxLayout(self.content)
        self.content_layout=layout
        layout.setSizeConstraint(QLayout.SizeConstraint.SetMinAndMaxSize)
        self.viewport_scroll.setWidget(self.content)
        self._outer_layout.addWidget(self.viewport_scroll)
        layout.addWidget(plain_label('분석 기능 연결 전 · 세션 제어와 검토 결과 표시'))
        self.status_label = plain_label()
        self.execution_mode_label = plain_label(self._execution_mode_text())
        self._outer_layout.insertWidget(0,self.execution_mode_label)
        self.worker_label = plain_label()
        self.stt_label = plain_label()
        self.llm_label = plain_label()
        self.activity_label = plain_label()
        self.message_label = plain_label()
        for label in (self.status_label, self.worker_label, self.stt_label, self.llm_label, self.activity_label):
            layout.addWidget(label)
        self.runtime_label=plain_label();self.runtime_label.setVisible(runtime_provenance is not None);layout.addWidget(self.runtime_label)
        controls = QGridLayout()
        self.start_button = QPushButton('시작')
        self.resume_button = QPushButton('세션 재개')
        self.pause_button = QPushButton('일시정지')
        self.stop_button = QPushButton('세션 중지 · Ctrl+Shift+S')
        self.stop_button.setAccessibleName('세션 중지')
        self._outer_layout.insertWidget(0,self.stop_button)
        self.settings_button = QPushButton('엔진 설정')
        self.materials_button = QPushButton('참고자료')
        self.experiences_button = QPushButton('등록 경험')
        for index,button in enumerate((self.start_button,self.resume_button,self.pause_button,
                self.settings_button,self.materials_button,self.experiences_button)):
            controls.addWidget(button,index//2,index%2)
        layout.addLayout(controls)
        self.manual_input_button=QPushButton('발언 / 면접 질문 직접 입력')
        layout.addWidget(self.manual_input_button)
        self.manual_input_button.clicked.connect(self._open_manual_input)
        self.stt_demo_panel=QWidget();demo_layout=QVBoxLayout(self.stt_demo_panel);demo_layout.setContentsMargins(0,0,0,0)
        self.stt_demo_label=plain_label('합성 STT · 실제 녹음·AI 아님');demo_layout.addWidget(self.stt_demo_label)
        demo_buttons=QHBoxLayout();self.stt_demo_button=QPushButton('합성 PCM 1회 전달');self.stt_demo_cancel=QPushButton('합성 STT 종료')
        demo_buttons.addWidget(self.stt_demo_button);demo_buttons.addWidget(self.stt_demo_cancel);demo_layout.addLayout(demo_buttons);layout.addWidget(self.stt_demo_panel)
        self.stt_demo_button.clicked.connect(self._request_stt_demo);self.stt_demo_cancel.clicked.connect(self._cancel_stt_demo)
        layout.addWidget(self.message_label)
        self.generation_group=QGroupBox('합성 결과 요청 · 실제 AI 호출 아님')
        gb=QVBoxLayout(self.generation_group);inputs=QGridLayout();buttons=QGridLayout()
        self.generation_mode=QComboBox()
        self.generation_mode.addItem('발표 질문',GenerationMode.PRESENTATION.value)
        self.generation_mode.addItem('면접 답변 방향',GenerationMode.INTERVIEW.value)
        self.generation_difficulty=QComboBox()
        for value,name in [('easy','쉬움'),('medium','보통'),('hard','어려움')]:self.generation_difficulty.addItem(name,value)
        self.generation_difficulty.setCurrentIndex(1)
        self.generation_query=QLineEdit();self.generation_query.setMaxLength(256)
        self.generation_query.setPlaceholderText('발표 질문의 초점 / 자료 검색어')
        inputs.addWidget(self.generation_mode,0,0);inputs.addWidget(self.generation_difficulty,0,1)
        inputs.addWidget(self.generation_query,1,0,1,2)
        self.generation_button=QPushButton('합성 결과 요청')
        self.generation_cancel_button=QPushButton('이 생성 취소 · 일시정지')
        self.generation_status_label=plain_label('시작 대기')
        buttons.addWidget(self.generation_button,0,0,1,2)
        buttons.addWidget(self.generation_cancel_button,1,0,1,2)
        buttons.addWidget(self.generation_status_label,2,0,1,2)
        gb.addWidget(plain_label('입력/자료 또는 확인 질문·선택 경험을 준비하고 세션을 재개하세요. 고정 합성 예시이며 내용의 관련성을 검토해야 합니다.'))
        gb.addLayout(inputs);gb.addLayout(buttons);layout.addWidget(self.generation_group)
        self.generation_button.clicked.connect(self._request_generation)
        self.generation_cancel_button.clicked.connect(self._cancel_generation)
        self.generation_mode.currentIndexChanged.connect(self.refresh)
        self.generation_difficulty.currentIndexChanged.connect(self.refresh)
        self.generation_query.textChanged.connect(self.refresh)
        self.cards = {}
        self._reference_dialog=None;self._reference_ticket=None
        self.reference_choices=QComboBox();self.reference_button=QPushButton('자료 근거 원문 보기')
        self.reference_button.setEnabled(False)
        self.reference_button.clicked.connect(self._request_reference)
        self.reference_choices.currentIndexChanged.connect(self.refresh)
        for mode, title in (('presentation', '발표 질문'), ('interview', '면접 답변 방향')):
            group = QGroupBox(title)
            box = QVBoxLayout(group)
            heading = plain_label(title)
            body = QPlainTextEdit()
            body.setReadOnly(True)
            body.setTabChangesFocus(True)
            body.setAccessibleName(title+' · 근거와 검토 내용')
            body.setMinimumHeight(180)
            dismiss = QPushButton('이 초안 버리기')
            dismiss.setEnabled(False)
            dismiss.clicked.connect(lambda checked=False, mode=mode: self._dismiss(mode))
            box.addWidget(heading)
            box.addWidget(body)
            if mode=='presentation':
                box.addWidget(self.reference_choices);box.addWidget(self.reference_button)
            box.addWidget(dismiss)
            layout.addWidget(group)
            self.cards[mode] = (heading, body, dismiss)
        self.start_button.clicked.connect(self._start)
        self.resume_button.clicked.connect(lambda: self._send(SessionControl.RESUME))
        self.pause_button.clicked.connect(lambda: self._send(SessionControl.PAUSE))
        self.stop_button.clicked.connect(lambda: self._send(SessionControl.STOP))
        self.settings_button.clicked.connect(self._open_settings)
        self.materials_button.clicked.connect(self._open_materials)
        self.experiences_button.clicked.connect(self._open_experiences)
        self.keyboard_help=plain_label('Ctrl+Enter: 합성 요청 · Ctrl+Shift+X: 생성 취소 · Ctrl+Shift+S: 세션 중지. Tab으로 제어와 근거 사이를 이동합니다.')
        layout.insertWidget(1,self.keyboard_help)
        self.generation_mode.setAccessibleName('결과 모드')
        self.generation_difficulty.setAccessibleName('질문 난이도')
        self.generation_query.setAccessibleName('발표 질문 초점 또는 자료 검색어')
        self.generation_query.setAccessibleDescription('최대 256자. 입력만으로 생성하지 않습니다. Ctrl+Enter로 명시 요청합니다.')
        self._shortcuts={}
        for name,key,button in [('request','Ctrl+Return',self.generation_button),('request_keypad','Ctrl+Enter',self.generation_button),
                ('cancel','Ctrl+Shift+X',self.generation_cancel_button),('stop','Ctrl+Shift+S',self.stop_button)]:
            shortcut=QShortcut(QKeySequence(key),self);shortcut.setContext(Qt.ShortcutContext.WindowShortcut)
            shortcut.setAutoRepeat(False);shortcut.activated.connect(button.click);self._shortcuts[name]=shortcut
        self.generation_button.setToolTip('합성 결과 요청 · Ctrl+Enter')
        self.generation_cancel_button.setToolTip('현재 생성 취소와 세션 일시정지 · Ctrl+Shift+X')
        self.stop_button.setToolTip('세션 중지 · Ctrl+Shift+S · 실제 worker 종료는 상태로 확인합니다.')
        focus_order=[self.stop_button,self.start_button,self.resume_button,self.pause_button,self.settings_button,
            self.materials_button,self.experiences_button,self.manual_input_button,self.stt_demo_button,self.stt_demo_cancel,self.generation_mode,
            self.generation_difficulty,self.generation_query,self.generation_button,self.generation_cancel_button]
        for mode,(_,body,dismiss) in self.cards.items():
            focus_order.append(body)
            if mode=='presentation':focus_order.extend((self.reference_choices,self.reference_button))
            focus_order.append(dismiss)
        for before,after in zip(focus_order,focus_order[1:]):QWidget.setTabOrder(before,after)
        self._focus_target=None
        self._focus_reveal_timer=QTimer(self);self._focus_reveal_timer.setSingleShot(True)
        self._focus_reveal_timer.timeout.connect(self._reveal_focus)
        for widget in focus_order:widget.installEventFilter(self)
        self._timer = QTimer(self)
        self._timer.setInterval(100)
        self._timer.timeout.connect(self.refresh)
        self.refresh()
        self._timer.start()

    def _execution_mode_text(self):
        return '실행 방식: PC 단독'

    def eventFilter(self,watched,event):
        if event.type()==QEvent.Type.FocusIn and self.content.isAncestorOf(watched):
            # One latest target/timer; let the widget finish its own cursor/focus
            # handling before revealing the complete focused control.
            self._focus_target=watched;self._focus_reveal_timer.start(0)
        return super().eventFilter(watched,event)

    def _reveal_focus(self):
        target=self._focus_target;self._focus_target=None
        if target is None or not target.hasFocus() or not target.isVisible():return
        point=target.mapTo(self.content,target.rect().center());view=self.viewport_scroll.viewport()
        xmargin=max(0,min(target.width()//2+12,(view.width()-2)//2))
        ymargin=max(0,min(target.height()//2+12,(view.height()-2)//2))
        self.viewport_scroll.ensureVisible(point.x(),point.y(),xmargin,ymargin)

    def _install_dialog_stop(self,dialog):
        shortcut=QShortcut(QKeySequence('Ctrl+Shift+S'),dialog)
        shortcut.setContext(Qt.ShortcutContext.WindowShortcut);shortcut.setAutoRepeat(False)
        shortcut.activated.connect(self.stop_button.click)
        dialog._livecue_stop_shortcut=shortcut

    def _hide_cards(self):
        self._card_values.clear()
        self.reference_button.setEnabled(False);self._reference_ticket=None
        if self._reference_dialog is not None:self._reference_dialog.close()
        self._controller.cancel_reference_preview()
        for heading, body, button in self.cards.values():
            body.setPlainText('표시할 최신 검토 결과가 없습니다.')
            button.setEnabled(False)

    def _clear_cards(self):
        """STOP/close/fault: the retained card is discarded, not merely hidden."""
        self._retained_cards.clear();self._dismissed_cards.clear()
        self._hide_cards()

    def _card_is_dismissed(self,mode,value):
        return (mode,value.dismiss_identity) in self._dismissed_cards

    def _start(self):
        if self._started or self._fault or self._closing:
            return
        self._started = True
        try:
            self._controller.start()
        except Exception:
            self._fault = True
            self.message_label.setText('시작하지 못했습니다. 상태를 확인해 주세요.')
        self.refresh()

    def _open_settings(self):
        if not self.settings_button.isEnabled() or self._view is None:
            return
        if self._settings_dialog is not None:
            self._settings_dialog.close()
            self._settings_dialog.deleteLater()
        status = self._view.status
        self._settings_dialog = EngineSettingsDialog(status.configured_stt, status.configured_llm,
            lambda action, settings, expected: self._send(action, settings=settings, expected=expected), self,
            expected=status.expected)
        self._settings_dialog.set_available(True)
        self._install_dialog_stop(self._settings_dialog)
        self._settings_dialog.setModal(False)
        self._settings_dialog.show()

    def _send(self, action, *, settings=None, expected=None):
        if action is not SessionControl.STOP and (self._pending or self._fault or self._closing):
            return False
        if action is SessionControl.STOP and self._stop_sent:
            return False
        self._hide_cards()
        if action is SessionControl.STOP:self._clear_cards()
        try:
            ticket = self._controller.post(action, settings=settings, user_confirmed=True, expected=expected)
            self._pending.add(ticket)
            if action is SessionControl.STOP:
                self._stop_sent = True
            self.message_label.setText('요청을 접수했습니다. 적용 확인 중입니다.')
            accepted = True
        except Exception:
            self.message_label.setText('요청을 접수하지 못했습니다. 현재 상태를 확인해 주세요.')
            accepted = False
        self.refresh()
        return accepted

    def _dismiss(self, mode):
        value = self._card_values.get(mode)
        if self._fault or self._closing or self._pending or value is None or not value.dismiss_enabled:
            return
        expected = self._view.status.expected if self._view is not None else None
        stale = (value.dismiss_identity is None or expected is None
                 or value.dismiss_identity.context_revision != expected.context_revision)
        self._retained_cards.pop(mode, None)
        if value.dismiss_identity is not None:
            self._dismissed_cards.add((mode, value.dismiss_identity))
        self._hide_cards()
        if stale:
            self.message_label.setText('이전 카드를 화면에서 지웠어요.')
            self.refresh();return
        try:
            self._controller.post_review_dismiss(mode, value.dismiss_identity, user_confirmed=True)
            self.message_label.setText('초안 폐기를 요청했습니다. 처리 확인 중입니다.')
        except Exception:
            self.message_label.setText('초안 폐기를 접수하지 못했습니다. 최신 결과를 확인해 주세요.')
        self.refresh()

    def _open_materials(self):
        if not self.materials_button.isEnabled() or self._view.materials is None:return
        if self._material_dialog is not None:
            self._material_dialog.close();self._material_dialog.deleteLater()
        self._material_dialog=MaterialDialog(self._view.materials,self._post_material,
            self._controller.cancel_material_edits,self,on_selected=getattr(self,'_materials_confirmed',None))
        self._install_dialog_stop(self._material_dialog)
        self._material_dialog.setModal(False);self._material_dialog.show()

    def _post_material(self,command,expected):
        self._hide_cards()
        ticket=self._controller.post_material(command,expected,user_confirmed=True)
        return ticket

    def _request_reference(self):
        if not self.reference_button.isEnabled() or self._view is None:return
        value=self._card_values.get('presentation')
        if value is None or value.dismiss_identity is None:return
        if self._reference_dialog is not None:
            self._reference_dialog.close();self._reference_dialog.deleteLater();self._reference_dialog=None
        try:
            query=MaterialReferenceQuery(value.dismiss_identity,self.reference_choices.currentIndex())
            self._reference_ticket=self._controller.post_material(query,self._view.status.expected,user_confirmed=True)
            self.message_label.setText('자료 근거의 현재 원문을 확인하는 중입니다.')
        except Exception:self.message_label.setText('원문을 확인하지 못했습니다. 최신 결과와 자료를 확인하세요.')
        self.refresh()

    def _open_experiences(self):
        if not self.experiences_button.isEnabled() or self._view.experiences is None:return
        if self._experience_dialog is not None:
            self._experience_dialog.close();self._experience_dialog.deleteLater()
        self._experience_dialog=ExperienceDialog(self._view.experiences,self._post_experience,
            self._controller.cancel_experience_edits,self)
        self._install_dialog_stop(self._experience_dialog)
        self._experience_dialog.setModal(False);self._experience_dialog.show()

    def _post_experience(self,command,expected):
        self._hide_cards();return self._controller.post_experience(command,expected,user_confirmed=True)

    def _open_manual_input(self):
        if not self.manual_input_button.isEnabled() or self._view.manual_input is None:return
        if self._manual_input_dialog is not None:
            self._manual_input_dialog.close();self._manual_input_dialog.deleteLater()
        self._manual_input_dialog=ManualInputDialog(self._view.manual_input,self._post_manual_input,
            self._controller.cancel_manual_input,self)
        self._install_dialog_stop(self._manual_input_dialog)
        self._manual_input_dialog.setModal(False);self._manual_input_dialog.show()

    def _post_manual_input(self,command,expected):
        self._hide_cards();return self._controller.post_manual_input(command,expected,user_confirmed=True)

    def _generation_query_text(self):return self.generation_query.text()

    def _request_generation(self):
        if not self.generation_button.isEnabled() or self._view is None:return
        mode=GenerationMode(self.generation_mode.currentData())
        command=(GenerationCommand(mode,self._generation_query_text(),self.generation_difficulty.currentData())
            if mode is GenerationMode.PRESENTATION else GenerationCommand(mode))
        self._hide_cards()
        try:
            self._generation_ticket=self._controller.post_generation(command,self._view.status.expected,user_confirmed=True)
            self.message_label.setText('합성 생성 요청을 접수했습니다. 적용 결과를 기다리는 중입니다.')
        except Exception:self.message_label.setText('합성 요청을 접수하지 못했습니다. 입력·선택·세션 상태를 확인하세요.')
        self.refresh()

    def _cancel_generation(self):
        if self._generation_ticket is None:return
        try:
            accepted=self._controller.cancel_generation(self._generation_ticket,user_confirmed=True)
            self.message_label.setText('생성 취소와 일시정지를 요청했습니다.' if accepted else '이미 처리된 요청입니다. 현재 결과를 확인하세요.')
        except Exception:self.message_label.setText('취소 접수를 확인하지 못했습니다. 세션 중지 상태를 확인하세요.')
        self._hide_cards();self.refresh()

    def _request_stt_demo(self):
        if self._view is None:return
        try:
            self._stt_demo_ticket=self._controller.post_stt_demo(self._view.status.expected,user_confirmed=True)
            self.message_label.setText('고정 합성 PCM을 요청했습니다. 실제 녹음·AI가 아니며 질문을 자동 생성하지 않습니다.')
            self._hide_cards()
        except Exception:self.message_label.setText('합성 입력을 접수하지 못했습니다. 현재 세션 상태를 확인하세요.')
        self.refresh()

    def _cancel_stt_demo(self):
        try:
            self._controller.cancel_stt_demo(user_confirmed=True)
            self.message_label.setText('합성 STT 종료를 요청했습니다. 이미 반영된 발언은 직접 입력 화면에서 확인할 수 있습니다.')
        except Exception:self.message_label.setText('합성 STT 종료 접수를 확인하지 못했습니다.')
        self.refresh()

    @staticmethod
    def _safe_to_close(view):
        return (view.worker_phase is WorkerPhase.NEW or
            not view.worker_alive and view.session_closed_observed and view.error_code in (None,'worker_start_failed')
            and view.review_cleanup_confirmed is not False and view.synthetic_audio_cleanup_confirmed is not False
            and view.material_cleanup_confirmed is not False and view.experience_cleanup_confirmed is not False
            and view.manual_input_cleanup_confirmed is not False and view.generation_cleanup_confirmed is not False
            and view.stt_demo_cleanup_confirmed is not False and (view.stt_demo is None or not view.stt_demo.alive)
            and (view.generation is None or not view.generation.alive))

    def _show_generation_controls(self,generation):return generation is not None
    def _on_generation_result(self,result):pass
    def _on_manual_input_result(self,result):pass
    def _start_enabled(self,view):return view.worker_phase is WorkerPhase.NEW and not self._started and not self._fault
    def _generation_enabled(self,running,presentation):return running and (not presentation or bool(self.generation_query.text().strip()))

    def refresh(self):
        try:
            self._view = self._controller.read()
            for result in self._controller.drain_stt_demo_results():
                if result.ticket is self._stt_demo_ticket:
                    self._stt_demo_ticket=None
                    self.message_label.setText('합성 확정 발언을 반영했습니다. 질문 생성은 별도 요청입니다.' if result.status=='completed' and result.disposition=='confirmed' else
                        '합성 무음 결과입니다. 전사를 추가하지 않았습니다.' if result.status=='completed' else '합성 입력은 취소되었거나 현재 세션과 맞지 않아 폐기했습니다.')
            for result in self._controller.drain_results():
                self._pending.discard(result.ticket)
                self.message_label.setText('요청이 적용됐습니다.' if result.status == 'completed'
                    else '요청이 적용되지 않았습니다. 현재 상태를 확인해 주세요.')
            for result in self._controller.drain_review_dismiss_results():
                self.message_label.setText('초안을 버렸습니다.' if result.status == 'completed'
                    else '초안 폐기를 확인하지 못했습니다. 현재 상태를 확인해 주세요.')
            for result in self._controller.drain_generation_results():
                if result.ticket is self._generation_ticket:self._generation_ticket=None
                self._on_generation_result(result)
                self.message_label.setText(generation_message(result))
            text = build_desktop_text(self._view)
            material_results=self._controller.drain_material_results()
            experience_results=self._controller.drain_experience_results()
            manual_input_results=self._controller.drain_manual_input_results()
            for result in manual_input_results:
                self.message_label.setText('직접 입력 요청이 적용됐습니다.' if result.status=='completed' else '직접 입력을 적용하지 못했습니다. 현재 상태를 확인하세요.')
                self._on_manual_input_result(result)
            for result in experience_results:
                self.message_label.setText('경험 요청이 적용됐습니다.' if result.status=='completed' else '경험 요청이 적용되지 않았습니다. 현재 상태를 확인하세요.')
            for result in material_results:
                if result.ticket==self._reference_ticket:
                    if result.status!='completed':
                        self._reference_ticket=None;self.message_label.setText('원문을 확인하지 못했습니다. 최신 결과와 자료를 확인하세요.')
                else:
                    self.message_label.setText('참고자료 요청이 적용됐습니다.' if result.status=='completed'
                        else '참고자료 요청이 적용되지 않았습니다. 현재 자료를 확인하세요.')
            self.execution_mode_label.setText(self._execution_mode_text())
            self.status_label.setText(text.session_text)
            self.runtime_label.setText('실행 구성 확인 필요 · 실제 AI 미연결' if self._fault else
                runtime_text(self._runtime_provenance,self._view,closing=self._closing or self._stop_sent))
            self.worker_label.setText(text.worker_text)
            self.stt_label.setText(text.stt_setting)
            self.llm_label.setText(text.llm_setting)
            self.activity_label.setText('\n'.join(text.activity_lines))
            self.start_button.setEnabled(self._start_enabled(self._view))
            available = not self._pending and not self._closing and not self._fault
            self.resume_button.setEnabled(available and text.resume_enabled)
            self.pause_button.setEnabled(available and text.pause_enabled)
            self.stop_button.setEnabled(text.stop_enabled and not self._stop_sent)
            settings_available = available and (text.resume_enabled or text.pause_enabled)
            self.settings_button.setEnabled(settings_available)
            stt_demo=self._view.stt_demo
            self.stt_demo_panel.setVisible(stt_demo is not None)
            stt_busy=stt_demo is not None and stt_demo.busy
            generation=self._view.generation
            self.generation_group.setVisible(self._show_generation_controls(generation))
            busy=stt_busy or generation is not None and generation.busy
            running=(available and text.pause_enabled and generation is not None and generation.started and generation.alive
                and not busy and generation.ready and not generation.closing and generation.error_code is None
                and self._view.status.configured_llm.provider in (LLMEngine.LLAMA_CPP_GEMMA,LLMEngine.GROQ))
            presentation=self.generation_mode.currentData()==GenerationMode.PRESENTATION.value
            self.generation_mode.setEnabled(not busy and not self._closing and generation is not None)
            self.generation_difficulty.setEnabled(not busy and presentation and generation is not None)
            self.generation_query.setEnabled(not busy and presentation and generation is not None)
            self.generation_button.setEnabled(self._generation_enabled(running,presentation))
            self.generation_cancel_button.setEnabled(busy and self._generation_ticket is not None and not self._closing)
            self._shortcuts['request'].setEnabled(self.generation_button.isEnabled())
            self._shortcuts['request_keypad'].setEnabled(self.generation_button.isEnabled())
            self._shortcuts['cancel'].setEnabled(self.generation_cancel_button.isEnabled())
            self._shortcuts['stop'].setEnabled(self.stop_button.isEnabled())
            self.stt_demo_button.setEnabled(stt_demo is not None and stt_demo.ready and not busy and available and text.pause_enabled and not self._closing)
            self.stt_demo_cancel.setEnabled(stt_demo is not None and stt_demo.started and not stt_demo.closing and not self._closing)
            self.stt_demo_label.setText('합성 STT · 실제 녹음·AI 아님 · '+('처리 중' if stt_busy else
                '종료 정리 확인 필요' if stt_demo is not None and stt_demo.error_code else
                '종료됨 · 자동 재시작 없음' if stt_demo is not None and stt_demo.exited else
                '고정 0.1초 입력 · 질문 생성은 별도 요청'))
            self.generation_status_label.setText('합성 worker 미연결' if generation is None else
                '합성 생성 중' if generation.busy else '합성 worker 확인 필요' if generation.error_code else
                '클라우드 생성 미연결' if self._view.status.configured_llm.provider is LLMEngine.GEMINI else
                '합성 준비 중' if generation.started and not generation.ready and not generation.exited and not generation.closing else
                '합성 worker 대기' if generation.alive else '합성 worker 종료' if generation.exited else '시작 대기')
            self.materials_button.setEnabled(settings_available and self._view.materials is not None)
            self.experiences_button.setEnabled(settings_available and self._view.experiences is not None)
            self.manual_input_button.setEnabled(settings_available and self._view.manual_input is not None)
            if self._manual_input_dialog is not None:
                if self._view.session_closed_observed:self._manual_input_dialog.close()
                else:self._manual_input_dialog.observe(self._view.manual_input,manual_input_results)
            if self._experience_dialog is not None:self._experience_dialog.observe(self._view.experiences,experience_results)
            if self._material_dialog is not None:
                if self._view.session_closed_observed:self._material_dialog.close()
                else:self._material_dialog.observe(self._view.materials,material_results)
            if self._settings_dialog is not None:
                self._settings_dialog.observe_snapshot(self._view.status.expected)
                self._settings_dialog.set_available(settings_available)
            self._card_values.clear()
            values = {value.mode:value for value in text.cards} if (available or self.RETAIN_CARDS) else {}
            expected = self._view.status.expected if self._view is not None else None
            if (self._closing or self._fault or self._stop_sent or expected is None
                    or expected.closed or self._view.session_closed_observed):
                self._clear_cards();values = {}
            for mode, (heading, body, button) in self.cards.items():
                value = values.get(mode)
                stale = False
                if (value is not None and value.dismiss_enabled
                        and not self._card_is_dismissed(mode,value)):
                    self._retained_cards[mode] = value
                    display = value
                else:
                    display = self._retained_cards.get(mode) if self.RETAIN_CARDS else None
                    if display is not None:
                        stale = (expected is not None and display.dismiss_identity is not None
                                 and display.dismiss_identity.context_revision != expected.context_revision)
                        # Retained cards are read-only: no reference lookup on an old identity.
                        display = replace(display, reference_options=())
                content = (('이전 발언 기준\n' if stale else '') + display.body
                           if display is not None else '표시할 최신 검토 결과가 없습니다.')
                if body.toPlainText() != content:
                    body.setPlainText(content)
                if display is not None:
                    heading.setText(display.title)
                button.setEnabled(display is not None and available)
                if display is not None and available:
                    self._card_values[mode] = display
            reference_value=self._card_values.get('presentation')
            # A concurrent republication can make one optimistic cache read miss.
            # Keep the pending lookup for the next fresh view; show no preview
            # until the controller validates it against the current card.
            reference_cache_changed=any(v.mode=='presentation' and v.reason=='cache_changed'
                for v in self._view.review_cards)
            if self._reference_ticket is not None and reference_value is None and not reference_cache_changed:
                self._controller.cancel_reference_preview();self._reference_ticket=None
            options=reference_value.reference_options if reference_value is not None else ()
            if tuple(self.reference_choices.itemText(i) for i in range(self.reference_choices.count()))!=options:
                self.reference_choices.blockSignals(True);self.reference_choices.clear();self.reference_choices.addItems(options)
                self.reference_choices.blockSignals(False)
            self.reference_button.setEnabled(available and bool(options) and self._reference_ticket is None and self._view.materials is not None)
            publication=self._view.material_reference
            if self._reference_dialog is not None:self._reference_dialog.observe(publication)
            if publication is not None and publication.ticket==self._reference_ticket:
                if self._reference_dialog is not None:self._reference_dialog.close();self._reference_dialog.deleteLater()
                self._reference_dialog=MaterialReferenceDialog(publication,self._controller.cancel_reference_preview,self)
                self._install_dialog_stop(self._reference_dialog);self._reference_dialog.setModal(False);self._reference_dialog.show()
                self._reference_ticket=None;self.message_label.setText('현재 등록 자료의 인용 위치를 확인했습니다.')
            if text.error_text:
                self.message_label.setText(text.error_text)
            if self._closing:
                if self._safe_to_close(self._view):
                    self.close()
                else:
                    self.message_label.setText('세션 중지와 종료 정리를 확인하는 중입니다.')
        except Exception:
            self._fault = True
            self._clear_cards()
            self.start_button.setEnabled(False)
            self.resume_button.setEnabled(False)
            self.pause_button.setEnabled(False)
            self.settings_button.setEnabled(False)
            self.materials_button.setEnabled(False)
            self.experiences_button.setEnabled(False)
            self.manual_input_button.setEnabled(False)
            self.generation_button.setEnabled(False);self.generation_cancel_button.setEnabled(False)
            self.stt_demo_button.setEnabled(False);self.stt_demo_cancel.setEnabled(False)
            if self._settings_dialog is not None:
                self._settings_dialog.set_available(False)
            self.runtime_label.setText('실행 구성 확인 필요 · 실제 AI 미연결')
            self.message_label.setText('화면 상태를 확인하지 못했습니다. 중지 상태를 확인해 주세요.')

    def closeEvent(self, event):
        if self._view is not None and self._safe_to_close(self._view):
            if self._settings_dialog is not None:
                self._settings_dialog.close()
            if self._material_dialog is not None:
                self._material_dialog.close()
            if self._experience_dialog is not None:self._experience_dialog.close()
            if self._manual_input_dialog is not None:self._manual_input_dialog.close()
            self.generation_query.blockSignals(True);self.generation_query.clear();self.generation_query.blockSignals(False)
            self._generation_ticket=None;self._stt_demo_ticket=None
            self._focus_reveal_timer.stop();self._focus_target=None
            self._clear_cards()
            self._runtime_provenance=None;self.runtime_label.clear()
            self._timer.stop()
            event.accept()
            return
        event.ignore()
        self._closing = True
        self._clear_cards()
        if not self._stop_sent:
            self._send(SessionControl.STOP)
        self.message_label.setText('세션 중지와 종료 정리를 확인하는 중입니다.')
