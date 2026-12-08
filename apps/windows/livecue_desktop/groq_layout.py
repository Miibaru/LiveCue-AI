"""Mode-focused layout for the Groq window (user request 2026-11-05).

Only re-parents widgets that LiveCueWindow/GroqWindow already own; behaviour stays in those
classes. Transcript and evidence edits share one pane; preparation, generation and results
share the other. Diagnostics and key settings live in a bounded settings strip.
"""
from pathlib import Path
import tempfile
from PySide6.QtCore import QPointF, Qt
from PySide6.QtGui import QColor, QImage, QPainter, QPen, QPolygonF
from PySide6.QtWidgets import (QAbstractButton, QButtonGroup, QCheckBox, QComboBox, QFrame, QGroupBox, QGridLayout, QHBoxLayout, QLabel, QLayout, QPushButton,
    QScrollArea, QSizePolicy, QSplitter, QVBoxLayout, QWidget)
from .question_stack import QuestionStack

MODES = (('presentation', '발표'), ('interview', '면접'))
GENERATE_TEXT = {'presentation': '질문 만들기', 'interview': '답변 방향 만들기'}
STATUS_TEXT = {'합성 worker 미연결': '생성기 연결 안 됨', '합성 생성 중': '만드는 중…', '합성 worker 확인 필요': '생성기 확인 필요',
               '합성 준비 중': '생성기 준비 중', '합성 worker 대기': '준비됨', '합성 worker 종료': '생성기 종료됨',
               '시작 대기': '세션을 시작하면 만들 수 있어요'}

STYLE = """
QWidget#lcRoot, QWidget#lcRight, QScrollArea#lcRightScroll, QScrollArea#lcTranscriptScroll { background: #f1f5f7; color: #18313d; }
QDialog { background: #f4f7f9; color: #18313d; }
QFrame#lcHeader { background: #ffffff; border-bottom: 1px solid #dbe4e9; }
QFrame#lcToolbar { background: #f8fbfc; border-bottom: 1px solid #dbe4e9; }
QFrame#lcFooter { background: #ffffff; border-top: 1px solid #dbe4e9; }
QFrame#lcModeSwitch { background: #edf3f6; border: 1px solid #d5e1e7; border-radius: 8px; padding: 2px; }
QFrame#lcPrep { background: #ffffff; border: 1px solid #d5e1e7; border-radius: 10px; }
QLabel#lcBrand { font-size: 20px; font-weight: 700; color: #0f3544; letter-spacing: -0.3px; }
QLabel#lcHint { color: #526977; font-size: 12px; }
QLabel#lcFieldLabel { color: #2b4c59; font-size: 13px; font-weight: 700; }
QLabel#lcMessage { color: #183d4b; font-size: 12px; font-weight: 700; }
QLabel#lcBasisQuote { color: #1c3b47; background: #f4f8fa; border: 1px solid #dce7ec; border-radius: 6px; padding: 6px 10px; }
QLabel#lcExecBadge { color: #355965; background: #eef4f6; border: 1px solid #d5e1e7; border-radius: 6px; padding: 4px 10px; font-size: 12px; font-weight: 700; }
QLabel#lcChip { color: #075f69; background: #e6f4f5; border: 1px solid #bce0e4; border-radius: 6px; padding: 5px 11px; font-size: 12px; font-weight: 700; }
QLabel#lcLatency { color: #355965; background: #edf4f6; border: 1px solid #d7e4e8; border-radius: 6px; padding: 4px 8px; font-size: 12px; }
QLabel#lcSection { font-size: 15px; font-weight: 700; color: #153846; }
QPushButton { font-size: 13px; min-height: 20px; background: #ffffff; border: 1px solid #b8cbd4; border-radius: 7px; padding: 6px 12px; color: #20424f; }
QPushButton:hover { background: #e8f3f4; border-color: #4f818d; }
QPushButton:pressed { background: #d8eaec; }
QPushButton:focus, QLineEdit:focus, QComboBox:focus, QPlainTextEdit:focus, QListWidget:focus, QTableWidget:focus { border: 2px solid #087e8b; }
QPushButton:disabled { background: #edf1f4; color: #7a8c98; border-color: #d9e1e6; }
QPushButton#lcMode { min-width: 56px; padding: 5px 14px; border: 1px solid transparent; border-radius: 6px; background: transparent; color: #355965; font-weight: 700; }
QPushButton#lcMode:hover { background: #dfecef; color: #153f50; }
QPushButton#lcMode:checked { background: #153f50; color: #ffffff; border-color: #153f50; font-weight: 700; }
QPushButton#lcMode:disabled { background: transparent; color: #8fa1ac; border-color: transparent; }
QPushButton#lcMode:checked:disabled { background: #3b5c6b; color: #e4eef2; border-color: #3b5c6b; }
QPushButton#lcPrimary, QPushButton#lcAccent { background: #087e8b; color: #ffffff; border-color: #087e8b; font-weight: 700; padding: 7px 16px; }
QPushButton#lcPrimary:hover, QPushButton#lcAccent:hover { background: #066672; border-color: #066672; }
QPushButton#lcPrimary:disabled, QPushButton#lcAccent:disabled { background: #dce8ec; color: #657f8a; border-color: #cadbe1; }
QPushButton#lcControl { padding: 7px 12px; }
QPushButton#lcMic { min-width: 118px; padding: 6px 12px; font-weight: 700; }
QPushButton#lcMic[listening="true"] { background: #fff0ed; color: #a52e24; border-color: #daaaa1; font-weight: 700; }
QPushButton#lcDanger { color: #a52e24; border-color: #daaaa1; background: #fffafa; padding: 7px 14px; font-weight: 700; }
QPushButton#lcDanger:hover { background: #fdeceb; border-color: #c87d70; }
QPushButton#lcDanger:disabled { background: #f2f4f6; color: #987d79; border-color: #e3d9d7; }
QGroupBox { background: #ffffff; border: 1px solid #d5e1e7; border-radius: 10px; margin-top: 0px; padding: 32px 14px 12px 14px; }
QGroupBox::title { subcontrol-origin: padding; subcontrol-position: top left; left: 14px; top: 9px; padding: 0px; color: #153846; font-size: 14px; font-weight: 700; }
QGroupBox#lcResult { border: 1px solid #b8d8dd; border-top: 3px solid #087e8b; padding: 34px 14px 12px 14px; }
QPlainTextEdit { background: #ffffff; color: #203b48; border: 1px solid #d5e1e7; border-radius: 8px; padding: 8px 10px; selection-background-color: #c5e8ed; selection-color: #123746; }
QPlainTextEdit#lcCardText { background: #f8fbfc; border: 1px solid #e1ebf0; border-radius: 8px; padding: 10px; font-size: 15px; }
QLineEdit { background: #ffffff; color: #203b48; border: 1px solid #b8cbd4; border-radius: 6px; padding: 5px 8px; min-height: 20px; }
QComboBox { background: #ffffff; color: #203b48; border: 1px solid #b8cbd4; border-radius: 6px; padding: 5px 28px 5px 10px; min-height: 20px; }
QComboBox:hover { border-color: #568591; }
QComboBox::drop-down { subcontrol-origin: padding; subcontrol-position: top right; width: 24px; border: none; border-left: 1px solid #dce6ec; background: #f4f8fa; border-top-right-radius: 5px; border-bottom-right-radius: 5px; }
QComboBox::drop-down:hover { background: #e8f3f4; }
QComboBox:disabled, QLineEdit:disabled { background: #edf1f4; color: #7a8c98; border-color: #d9e1e6; }
QComboBox::drop-down:disabled { background: #edf1f4; border-left-color: #d9e1e6; }
QComboBox QAbstractItemView { background: #ffffff; color: #203b48; border: 1px solid #b8cbd4; selection-background-color: #e2f2f4; selection-color: #123746; outline: 0; }
QCheckBox { color: #2b4c59; spacing: 6px; font-size: 13px; }
QFrame#lcSettings { background: #e9f0f3; border-bottom: 1px solid #d5e1e7; }
QScrollArea#lcSettingsScroll, QWidget#lcSettingsContent { background: #e9f0f3; }
QScrollArea#lcDiagScroll, QWidget#lcDiag { background: #ffffff; border: none; }
QWidget#lcDiag QLabel { color: #526977; font-size: 12px; }
QFrame#lcDiagCard { background: #ffffff; border: 1px solid #d5e1e7; border-radius: 10px; }
QGroupBox#lcCloudPanel { padding: 26px 12px 6px 12px; }
QListWidget, QTableWidget { background: #ffffff; color: #203b48; border: 1px solid #d5e1e7; border-radius: 8px; padding: 4px; gridline-color: #e3ecee; selection-background-color: #e2f2f4; selection-color: #123746; }
QHeaderView::section { background: #eef4f6; color: #183d4b; border: none; border-bottom: 1px solid #d5e1e7; border-right: 1px solid #e3ecee; padding: 6px 8px; font-weight: 700; }
QTabWidget::pane { background: #ffffff; border: 1px solid #d5e1e7; border-radius: 8px; padding: 6px; }
QTabBar::tab { background: #e7eff2; color: #355965; border: 1px solid #d5e1e7; border-bottom: none; border-top-left-radius: 6px; border-top-right-radius: 6px; padding: 6px 14px; margin-right: 4px; font-weight: 700; }
QTabBar::tab:selected { background: #ffffff; color: #153846; }
QSplitter::handle { background: #dde7ec; }
QSplitter::handle:horizontal { width: 3px; }
QSplitter::handle:vertical { height: 3px; }
QScrollBar:vertical { background: transparent; width: 10px; margin: 2px; }
QScrollBar::handle:vertical { background: #b8cbd4; min-height: 28px; border-radius: 4px; }
QScrollBar::handle:vertical:hover { background: #8faab7; }
QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical { height: 0px; border: none; background: transparent; }
QScrollBar::add-page:vertical, QScrollBar::sub-page:vertical { background: transparent; }
QScrollBar:horizontal { background: transparent; height: 10px; margin: 2px; }
QScrollBar::handle:horizontal { background: #b8cbd4; min-width: 28px; border-radius: 4px; }
QScrollBar::handle:horizontal:hover { background: #8faab7; }
QScrollBar::add-line:horizontal, QScrollBar::sub-line:horizontal { width: 0px; border: none; background: transparent; }
QScrollBar::add-page:horizontal, QScrollBar::sub-page:horizontal { background: transparent; }
"""


def _combo_arrow_style():
    base = Path(tempfile.gettempdir())
    paths = {}
    for key, color in (('active', '#355965'), ('disabled', '#8a9ca7')):
        target = base / f'livecue_combo_{key}.png'
        if not target.exists():
            image = QImage(12, 8, QImage.Format.Format_ARGB32)
            image.fill(Qt.GlobalColor.transparent)
            painter = QPainter(image)
            painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
            pen = QPen(QColor(color), 1.8)
            pen.setCapStyle(Qt.PenCapStyle.RoundCap)
            pen.setJoinStyle(Qt.PenJoinStyle.RoundJoin)
            painter.setPen(pen)
            painter.drawPolyline(QPolygonF([QPointF(2.5, 2.3), QPointF(6.0, 5.7), QPointF(9.5, 2.3)]))
            painter.end()
            image.save(str(target))
        paths[key] = target.as_posix()
    return (
        f'QComboBox::down-arrow {{ image: url("{paths["active"]}"); width: 12px; height: 8px; }}\n'
        f'QComboBox::down-arrow:disabled {{ image: url("{paths["disabled"]}"); width: 12px; height: 8px; }}\n'
    )


def _row(*widgets):
    row = QHBoxLayout()
    row.setContentsMargins(0, 0, 0, 0)
    row.setSpacing(8)
    for widget in widgets:
        if widget is None:
            row.addStretch(1)
        else:
            row.addWidget(widget)
    return row


def _named(widget, name):
    widget.setObjectName(name)
    return widget


class GroqLayoutMixin:
    # --- Steady buttons -------------------------------------------------------------------
    # The 100 ms refresh used to toggle a button False -> True inside one call. Qt cancels a
    # mouse press that is in progress when the button is disabled, so a click that spanned a
    # refresh tick (every human click does) never produced `clicked`. Field report 2026-11-05:
    # "I clicked Start 10+ times". Inside a refresh we now only record the wanted state and apply
    # the final one once, and only when it differs from the real state.
    def _install_steady_buttons(self):
        self._steady_depth = 0
        self._steady_wanted = {}
        self._steady_real = {}
        for button in self.findChildren(QAbstractButton):
            if button.window() is not self:
                continue
            real_set, real_is = button.setEnabled, button.isEnabled
            self._steady_real[button] = (real_set, real_is)

            def set_enabled(value, button=button, real_set=real_set):
                if self._steady_depth:
                    self._steady_wanted[button] = bool(value)
                else:
                    real_set(value)

            def is_enabled(button=button, real_is=real_is):
                if self._steady_depth and button in self._steady_wanted:
                    return self._steady_wanted[button]
                return real_is()

            button.setEnabled = set_enabled
            button.isEnabled = is_enabled
        self._steady_ready = True

    def _steady_refresh(self, body):
        if not getattr(self, '_steady_ready', False):
            return body()
        self._steady_depth += 1
        try:
            return body()
        finally:
            self._steady_depth -= 1
            if self._steady_depth == 0:
                wanted, self._steady_wanted = self._steady_wanted, {}
                for button, value in wanted.items():
                    real_set, real_is = self._steady_real[button]
                    if real_is() != value:
                        real_set(value)

    """Builds and syncs the mode-focused layout. Call `_build_layout()` once after widgets exist."""

    def _build_layout(self):
        self.setStyleSheet(STYLE + _combo_arrow_style())
        self.resize(1240, 840)
        self.setMinimumSize(760, 600)
        outer = self._outer_layout
        # Take the old top-level items out; they are re-parented below.
        for widget in (self.execution_mode_label, self.stop_button, self.viewport_scroll):
            outer.removeWidget(widget)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(0)
        root = _named(QWidget(), 'lcRoot')
        outer.addWidget(root)
        page = QVBoxLayout(root)
        page.setContentsMargins(0, 0, 0, 0)
        page.setSpacing(0)

        # Header: brand, mode switch, status chips, settings toggle.
        header = _named(QFrame(), 'lcHeader')
        head = QHBoxLayout(header)
        head.setContentsMargins(18, 9, 18, 9)
        head.setSpacing(10)
        head.addWidget(_named(QLabel('LiveCue'), 'lcBrand'))
        head.addSpacing(8)
        mode_switch = _named(QFrame(), 'lcModeSwitch')
        mode_switch_box = QHBoxLayout(mode_switch)
        mode_switch_box.setContentsMargins(2, 2, 2, 2)
        mode_switch_box.setSpacing(3)
        self.mode_buttons = {}
        self._mode_group = QButtonGroup(self)
        self._mode_group.setExclusive(True)
        for value, title in MODES:
            button = _named(QPushButton(title), 'lcMode')
            button.setCheckable(True)
            button.setAccessibleName(title + ' 모드')
            button.clicked.connect(lambda checked=False, value=value: self._choose_mode(value))
            self._mode_group.addButton(button)
            self.mode_buttons[value] = button
            mode_switch_box.addWidget(button)
        head.addWidget(mode_switch)
        head.addStretch(1)
        self.activity_label.setObjectName('lcHint')
        self.usage_chip = _named(QLabel(), 'lcChip')
        self.execution_mode_label.setObjectName('lcExecBadge')
        head.addWidget(self.execution_mode_label)
        self.settings_toggle = QPushButton('설정')
        self.settings_toggle.setCheckable(True)
        self.settings_toggle.setAccessibleName('설정 열기')
        self.settings_toggle.clicked.connect(self._open_settings)
        self.audio_file_button = QPushButton('녹음 파일 전사')
        self.audio_file_button.setAccessibleName('녹음 파일 전사 열기')
        head.addWidget(self.audio_file_button)
        head.addWidget(self.settings_toggle)
        self.activity_label.setWordWrap(True)
        page.addWidget(header)

        # Settings strip (collapsed): key, usage and diagnostics.
        self.settings_frame = _named(QFrame(), 'lcSettings')
        settings_outer = QVBoxLayout(self.settings_frame)
        settings_outer.setContentsMargins(0, 0, 0, 0)
        settings_scroll = _named(QScrollArea(), 'lcSettingsScroll')
        settings_scroll.setWidgetResizable(True)
        settings_scroll.setFrameShape(QFrame.Shape.NoFrame)
        settings_content = _named(QWidget(), 'lcSettingsContent')
        settings = QHBoxLayout(settings_content)
        settings_scroll.setWidget(settings_content)
        settings_outer.addWidget(settings_scroll)
        self.settings_frame.setMaximumHeight(260)
        settings.setContentsMargins(18, 6, 18, 6)
        settings.setSpacing(14)
        self.cloud_panel.setObjectName('lcCloudPanel')
        self.cloud_panel.setTitle('Groq API 키 · 무료 한도 전용')
        self.cloud_panel.setMaximumWidth(620)
        self.key_edit.setPlaceholderText('Groq API 키 입력 (gsk_...)')
        self.key_save.setObjectName('lcPrimary')
        self.key_delete.setObjectName('lcDanger')
        cloud_layout = self.cloud_panel.layout()
        if cloud_layout is not None:
            cloud_layout.setContentsMargins(0, 0, 0, 0)
            cloud_layout.setSpacing(3)
            for widget in (self.key_save, self.key_load, self.key_delete, self.key_label, self.cloud_label):
                cloud_layout.removeWidget(widget)
            cloud_layout.insertLayout(1, _row(self.key_save, self.key_load, self.key_delete))
            cloud_layout.insertLayout(2, _row(self.key_label, None, self.cloud_label))
            for label in self.cloud_panel.findChildren(QLabel):
                label.setObjectName('lcHint')
                if '시작을 누르면 음성' in label.text():
                    label.setText('세션을 시작하면 음성·전사·선택 자료가 Groq(미국) 서버로 전송돼요. 무료 한도 내에서만 동작하며 유료나 다른 모델로 자동 전환되지 않아요.')
            self.key_label.setObjectName('lcFieldLabel')
        settings.addWidget(self.cloud_panel, 1)
        diag_card = _named(QFrame(), 'lcDiagCard')
        diagnostics = QVBoxLayout(diag_card)
        diagnostics.setContentsMargins(14, 8, 14, 8)
        diagnostics.setSpacing(4)
        self.save_metrics.setText('성능 기록 저장')
        diagnostics.addLayout(_row(_named(QLabel('진단 정보'), 'lcSection'), None, self.save_metrics))
        self.diagnostics_scroll = _named(QScrollArea(), 'lcDiagScroll')
        self.diagnostics_scroll.setWidgetResizable(True)
        self.diagnostics_scroll.setFrameShape(QFrame.Shape.NoFrame)
        self.diagnostics_scroll.setMaximumHeight(320)
        self._diagnostics = _named(QWidget(), 'lcDiag')
        self._diagnostics_box = QVBoxLayout(self._diagnostics)
        self._diagnostics_box.setContentsMargins(0, 2, 4, 2)
        self._diagnostics_box.setSpacing(3)
        self._diagnostics_box.setAlignment(Qt.AlignmentFlag.AlignTop)
        self.diagnostics_scroll.setWidget(self._diagnostics)
        diagnostics.addWidget(self.diagnostics_scroll)
        self._diagnostics_box.addWidget(self.metrics_summary)
        settings.addWidget(diag_card, 1)
        self.settings_frame.setVisible(False)
        page.addWidget(self.settings_frame)

        # Control bar and status strip inside a clean subheader toolbar.
        toolbar = _named(QFrame(), 'lcToolbar')
        toolbar_box = QVBoxLayout(toolbar)
        toolbar_box.setContentsMargins(18, 8, 18, 8)
        toolbar_box.setSpacing(4)
        controls = QHBoxLayout()
        controls.setContentsMargins(0, 0, 0, 0)
        controls.setSpacing(8)
        self.start_button.setText('시작')
        self.start_button.setObjectName('lcPrimary')
        self.resume_button.setText('재개')
        self.pause_button.setText('일시정지')
        self.stop_button.setText('중지')
        self.stop_button.setObjectName('lcDanger')
        self.pause_button.setObjectName('lcControl')
        self.resume_button.setObjectName('lcControl')
        self.new_session_button.setObjectName('lcPrimary')
        # Q48: after a confirmed session stop the "new session" button takes the start slot.
        for button in (self.new_session_button, self.start_button, self.pause_button, self.resume_button, self.stop_button):
            controls.addWidget(button)
        # Speech recognition is separate from the session: off during Q&A, on again when wanted.
        self.mic_button.setObjectName('lcMic')
        self.mic_button.setProperty('listening', False)
        # The microphone toggle lives beside its transcript, separate from session controls.
        self.message_label.setObjectName('lcMessage')
        controls.addStretch(1)
        controls.addWidget(self.usage_chip)
        toolbar_box.addLayout(controls)
        self.mode_notice.setObjectName('lcHint')
        self.activity_label.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        notice = QHBoxLayout()
        notice.setContentsMargins(0, 0, 0, 0)
        notice.setSpacing(12)
        notice.addWidget(self.mode_notice, 1)
        notice.addWidget(self.activity_label, 1)
        toolbar_box.addLayout(notice)
        page.addWidget(toolbar)

        # Body: transcript on the left, mode tools on the right.
        splitter = QSplitter(Qt.Orientation.Horizontal)
        splitter.setChildrenCollapsible(False)
        self.workspace_splitter = splitter
        left = _named(QWidget(), 'lcRight')
        left_box = QVBoxLayout(left)
        left_box.setContentsMargins(18, 12, 12, 12)
        left_box.setSpacing(8)

        self.transcript_title = _named(QLabel('실시간 발언'), 'lcSection')
        left_box.addLayout(_row(self.transcript_title, None, self.mic_button))
        left_box.addWidget(self.live_status)
        transcript_content = _named(QWidget(), 'lcRight')
        transcript_box = QVBoxLayout(transcript_content)
        transcript_box.setContentsMargins(0, 0, 0, 0)
        transcript_box.setSpacing(10)
        transcript_box.setSizeConstraint(QLayout.SizeConstraint.SetMinimumSize)
        transcript_box.addWidget(self.live_text, 1)
        self.live_status.setObjectName('lcHint')
        self.live_text.setPlaceholderText('상단에서 발표 또는 면접 모드를 고른 뒤 [시작]을 눌러 주세요.\n인식된 실시간 발언이 시간순으로 여기에 표시됩니다.')
        self.live_text.setMinimumHeight(130)
        self.live_text.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding)
        self.transcript_scroll = _named(QScrollArea(), 'lcTranscriptScroll')
        self.transcript_scroll.setWidgetResizable(True)
        self.transcript_scroll.setFrameShape(QFrame.Shape.NoFrame)
        self.transcript_scroll.setWidget(transcript_content)
        left_box.addWidget(self.transcript_scroll, 1)
        left.setMinimumWidth(340)
        splitter.addWidget(left)

        right_scroll = _named(QScrollArea(), 'lcRightScroll')
        right_scroll.setWidgetResizable(True)
        right_scroll.setFrameShape(QFrame.Shape.NoFrame)
        right = _named(QWidget(), 'lcRight')
        right_box = QVBoxLayout(right)
        right_box.setContentsMargins(12, 12, 18, 12)
        right_box.setSpacing(10)
        self.right_scroll = right_scroll
        # Presentation preparation.
        self.presentation_prep = _named(QFrame(), 'lcPrep')
        prep = QVBoxLayout(self.presentation_prep)
        prep.setContentsMargins(14, 10, 14, 10)
        prep.setSpacing(8)
        prep.addWidget(_named(QLabel('발표 준비'), 'lcSection'))
        self.materials_button.setText('참고자료 관리')
        prep.addLayout(_row(self.materials_button, self.auto_toggle, None))
        self.auto_toggle.setText('자동 질문 생성 (60초 간격 · 세션당 최대 5회)')
        self.auto_notice.setObjectName('lcHint')
        prep.addWidget(self.auto_notice)
        right_box.addWidget(self.presentation_prep)
        # Interview preparation.
        self.interview_prep = _named(QFrame(), 'lcPrep')
        iprep = QVBoxLayout(self.interview_prep)
        iprep.setContentsMargins(14, 10, 14, 10)
        iprep.setSpacing(8)
        iprep.addWidget(_named(QLabel('면접 준비'), 'lcSection'))
        self.experiences_button.setText('등록 경험 관리')
        self.manual_input_button.setText('질문 직접 입력')
        iprep.addLayout(_row(self.experiences_button, self.manual_input_button, None))
        self.candidate_group.setTitle('인식된 면접 질문 후보')
        iprep.addWidget(self.candidate_group)
        right_box.addWidget(self.interview_prep)
        # Shared generation box and the two cards.
        self.generation_group.setTitle('질문 생성')
        self.generation_mode.setVisible(False)
        intro = self.generation_group.findChildren(QLabel)
        if intro:
            intro[0].setVisible(False)
        self.generation_button.setObjectName('lcAccent')
        self.generation_button.setToolTip('생성 요청 · Ctrl+Enter')
        self.generation_difficulty.setMinimumWidth(96)
        self.generation_difficulty.setMaximumWidth(140)
        self.generation_query.setPlaceholderText('질문 초점이나 자료 검색어를 입력해 주세요 (선택)')
        for grid in self.generation_group.findChildren(QGridLayout):
            if grid.indexOf(self.generation_difficulty) >= 0:
                grid.removeWidget(self.generation_mode)
                grid.removeWidget(self.generation_difficulty)
                grid.removeWidget(self.generation_query)
                diff_label = _named(QLabel('난이도'), 'lcFieldLabel')
                grid.addWidget(diff_label, 0, 0, Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter)
                grid.addWidget(self.generation_difficulty, 0, 1)
                grid.addWidget(self.generation_query, 0, 2)
                grid.setColumnStretch(0, 0)
                grid.setColumnStretch(1, 0)
                grid.setColumnStretch(2, 1)
                grid.setHorizontalSpacing(8)
                grid.setVerticalSpacing(6)
        # Which speech the next question will be built from (the last confirmed utterances).
        self.basis_label = _named(QLabel('질문 근거 발언: 아직 없어요'), 'lcBasisQuote')
        self.basis_label.setTextFormat(Qt.TextFormat.PlainText)
        self.basis_label.setWordWrap(True)
        self.basis_label.setMaximumHeight(54)
        self.basis_group = QGroupBox('질문에 사용할 발언')
        basis_box = QVBoxLayout(self.basis_group)
        basis_box.setContentsMargins(0, 4, 0, 0)
        basis_box.setSpacing(6)
        basis_box.addWidget(self.basis_label)
        transcript_box.addWidget(self.basis_group)
        self.basis_controls=QWidget()
        basis=QVBoxLayout(self.basis_controls);basis.setContentsMargins(0,0,0,0);basis.setSpacing(6)
        self.basis_choices=QComboBox();self.basis_choices.setAccessibleName('질문 근거에서 제외할 발언')
        self.basis_choices.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
        self.basis_choices.setMinimumContentsLength(12)
        self.basis_choices.setSizePolicy(QSizePolicy.Policy.Expanding,QSizePolicy.Policy.Fixed)
        self.exclude_basis_button=QPushButton('선택한 발언 제외')
        self.exclude_basis_button.clicked.connect(self._exclude_basis_speech)
        self.undo_basis_button=QPushButton('마지막 제외 취소')
        self.undo_basis_button.setAccessibleName('마지막 발언 제외 취소')
        self.undo_basis_button.setToolTip('새 발언·편집·세션 변경 전에 마지막 제외 한 번만 되돌립니다. 마이크는 켜지지 않아요.')
        self.undo_basis_button.clicked.connect(self._undo_basis_exclusion)
        basis.addWidget(self.basis_choices)
        basis.addLayout(_row(self.exclude_basis_button,self.undo_basis_button,None))
        self.basis_help=QLabel();self.basis_help.setWordWrap(True)
        self.basis_help.setObjectName('lcHint')
        self.basis_help.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Minimum)
        basis.addWidget(self.basis_help)
        basis_box.addWidget(self.basis_controls)
        self.generation_cancel_button.setText('생성 취소')
        if self.generation_group.layout() is not None:
            self.generation_group.layout().setSpacing(8)
        for grid in self.generation_group.findChildren(QGridLayout):
            if grid.indexOf(self.generation_button) >= 0:
                grid.removeWidget(self.generation_button)
                grid.removeWidget(self.generation_cancel_button)
                grid.removeWidget(self.generation_status_label)
                grid.addWidget(self.generation_button, 0, 0)
                grid.addWidget(self.generation_cancel_button, 0, 1)
                grid.setColumnStretch(0, 1)
                grid.addWidget(self.generation_status_label, 1, 0, 1, 2)
                grid.setHorizontalSpacing(8)
                grid.setVerticalSpacing(6)
        self.generation_status_label.setObjectName('lcHint')
        self.generation_status_label.setWordWrap(True)
        right_box.addWidget(self.generation_group)
        self.question_stack=QuestionStack()
        self.question_stack.delete_requested.connect(self._delete_stack_entry)
        self.question_stack.clear_requested.connect(self._clear_question_stack)
        for mode, (heading, body, dismiss) in self.cards.items():
            group = body.parentWidget()
            group.setObjectName('lcResult')
            if group.layout() is not None:
                group.layout().setSpacing(8)
            body.setObjectName('lcCardText')
            body.setMinimumHeight(224)
            body.setPlaceholderText('생성된 질문과 근거가 여기에 표시됩니다.' if mode == 'presentation' else '확인한 질문의 답변 방향과 경험 근거가 여기에 표시됩니다.')
            heading.setVisible(False)
            dismiss.setText('이 질문 삭제' if mode=='presentation' else '이 답변 방향 삭제')
            if mode in getattr(self, 'card_latency', {}):
                self.card_latency[mode].setStyleSheet('')
                self.card_latency[mode].setObjectName('lcLatency')
            self.question_stack.add_current(group)
        right_box.addWidget(self.question_stack)
        right_box.addStretch(1)
        right_scroll.setWidget(right)
        splitter.addWidget(right_scroll)
        splitter.setStretchFactor(0, 4)
        splitter.setStretchFactor(1, 6)
        splitter.setSizes([450, 750])
        page.addWidget(splitter, 1)

        # Footer: session summary and numeric metrics export.
        footer = _named(QFrame(), 'lcFooter')
        footer_box = QVBoxLayout(footer)
        footer_box.setContentsMargins(18, 6, 18, 8)
        footer_box.setSpacing(4)
        self.message_label.setWordWrap(True)
        footer_box.addWidget(self.message_label)
        foot = QHBoxLayout()
        footer_box.addLayout(foot)
        foot.setContentsMargins(0, 0, 0, 0)
        foot.setSpacing(10)
        self.metrics_summary.setObjectName('lcHint')
        foot.addWidget(_named(QLabel('전사 내보내기'), 'lcSection'))
        foot.addStretch(1)
        # Live transcript save: the mode's own transcript, cards optional and off by default.
        self.live_export_format = QComboBox()
        self.live_export_format.addItem('텍스트 (.txt)', 'txt')
        self.live_export_format.addItem('마크다운 (.md)', 'md')
        self.live_export_times = QCheckBox('시간 표시')
        self.live_export_times.setChecked(True)
        self.include_cards = QCheckBox('질문 카드 포함')
        self.include_cards.setAccessibleDescription('이 세션에서 화면에 표시된 카드를 전사 뒤에 덧붙입니다.')
        self.save_live_transcript = _named(QPushButton('전사 저장'), 'lcPrimary')
        self.save_live_transcript.setAccessibleName('이 세션의 전사 저장')
        for widget in (self.live_export_format, self.live_export_times, self.include_cards, self.save_live_transcript):
            foot.addWidget(widget)
        page.addWidget(footer)
        self._footer = footer

        # Whatever is left on the old page is diagnostics: session/worker/engine text, shortcuts, demo.
        while self.content_layout.count():
            item = self.content_layout.takeAt(0)
            widget = item.widget()
            if widget is not None:
                widget.setObjectName('lcHint')
                if isinstance(widget, QLabel) and '분석 기능 연결 전' in widget.text():
                    widget.setVisible(False)
                self._diagnostics_box.addWidget(widget)
        self.viewport_scroll.setVisible(False)
        # Old containers that are now empty.
        self.live_panel.setVisible(False)
        self._mode_row.setVisible(False)
        self.settings_button.setVisible(False)

    def resizeEvent(self, event):
        super().resizeEvent(event)
        splitter = getattr(self, "workspace_splitter", None)
        if splitter is not None:
            orientation = Qt.Orientation.Vertical if self.width() < 1000 else Qt.Orientation.Horizontal
            if splitter.orientation() != orientation:
                splitter.setOrientation(orientation)
                splitter.setSizes([400, 500])

    def _choose_mode(self, value):
        index = self.generation_mode.findData(value)
        if index >= 0 and self.generation_mode.isEnabled():
            self.generation_mode.setCurrentIndex(index)
        self.refresh()

    def _sync_mode_layout(self):
        if not hasattr(self, 'mode_buttons'):
            return
        mode = self.live.mode
        unlocked = (not self._pending and not self._closing
                    and self.live.can_select() and not self._file_running)
        for value, button in self.mode_buttons.items():
            button.setChecked(value == mode)
            button.setEnabled(unlocked or value == mode)
        self.transcript_title.setText('실시간 발언')
        self.presentation_prep.setVisible(mode == 'presentation')
        self.basis_group.setVisible(mode == 'presentation')
        self.generation_group.setTitle('질문 생성' if mode == 'presentation' else '답변 방향 생성')
        self.interview_prep.setVisible(mode == 'interview')
        if mode in GENERATE_TEXT:
            self.generation_button.setText(GENERATE_TEXT[mode])
        self.generation_query.setVisible(mode == 'presentation')

    def _card_visible(self, mode):
        return self.live.mode == mode

    def _sync_header(self, state, speech):
        if not hasattr(self, 'usage_chip'):
            return
        self.usage_chip.setText(f'오늘 남은 한도 {state.remaining_percent:.0f}%')
        self.auto_notice.setVisible(bool(self.auto_notice.text()))
        self.metrics_summary.setVisible(bool(self.metrics_summary.text().strip()))
        messages = {
            '합성 생성 요청을 접수했습니다. 적용 결과를 기다리는 중입니다.': '생성 요청을 접수했어요. 결과를 기다려 주세요.',
            '합성 요청을 접수하지 못했습니다. 입력·선택·세션 상태를 확인하세요.': '생성 요청을 접수하지 못했어요. 입력과 세션 상태를 확인해 주세요.',
            '합성 결과가 준비됐습니다. 관련성과 근거를 검토하세요.': '결과가 준비됐어요. 내용과 근거를 확인해 주세요.',
            '요청이 적용됐습니다.': '요청을 반영했어요.',
            '요청이 적용되지 않았습니다. 현재 상태를 확인해 주세요.': '요청을 반영하지 못했어요. 현재 상태를 확인해 주세요.',
            '초안을 버렸습니다.': '카드를 지웠어요.',
            '초안 폐기를 확인하지 못했습니다. 현재 상태를 확인해 주세요.': '카드를 지우지 못했어요. 현재 상태를 확인해 주세요.',
            '직접 입력 요청이 적용됐습니다.': '직접 입력한 내용을 반영했어요.',
            '직접 입력을 적용하지 못했습니다. 현재 상태를 확인하세요.': '직접 입력을 반영하지 못했어요. 현재 상태를 확인해 주세요.',
            '경험 요청이 적용됐습니다.': '등록 경험을 반영했어요.',
            '경험 요청이 적용되지 않았습니다. 현재 상태를 확인하세요.': '등록 경험을 반영하지 못했어요. 현재 상태를 확인해 주세요.',
            '참고자료 요청이 적용됐습니다.': '참고자료를 반영했어요.',
            '참고자료 요청이 적용되지 않았습니다. 현재 자료를 확인하세요.': '참고자료를 반영하지 못했어요. 등록된 자료를 확인해 주세요.',
            '원문을 확인하지 못했습니다. 최신 결과와 자료를 확인하세요.': '자료 원문을 확인하지 못했어요. 최신 결과와 자료를 확인해 주세요.',
            '현재 등록 자료의 인용 위치를 확인했습니다.': '참고자료의 인용 위치를 열었어요.',
            '세션 중지와 종료 정리를 확인하는 중입니다.': '세션을 중지하고 정리하는 중이에요…',
            '화면 상태를 확인하지 못했습니다. 중지 상태를 확인해 주세요.': '화면 상태를 확인하지 못했어요. 중지 상태를 확인해 주세요.',
        }
        self.message_label.setText(messages.get(self.message_label.text(), self.message_label.text()))
        self.message_label.setVisible(bool(self.message_label.text().strip()))
        self.generation_status_label.setText(STATUS_TEXT.get(self.generation_status_label.text(), self.generation_status_label.text()))
        status_map = {'일시정지': '세션 상태: 대기 중 (일시정지)', '실행 중': '세션 상태: 실행 중', '중지됨': '세션 상태: 종료됨'}
        if hasattr(self, 'status_label'):
            self.status_label.setText(status_map.get(self.status_label.text(), self.status_label.text()))
        worker_map = {'작업 중': '내부 엔진: 정상 대기 중', '종료됨': '내부 엔진: 종료됨'}
        if hasattr(self, 'worker_label'):
            self.worker_label.setText(worker_map.get(self.worker_label.text(), self.worker_label.text()))
        if self.mode_notice.text() == '모드는 세션을 시작하기 전이나 끝난 뒤에 바꿀 수 있어요.':
            self.mode_notice.setText('발표·면접 모드는 세션 시작 전이나 종료 후에 변경할 수 있어요.')
        live_map = {
            '시작을 누르면 마이크를 켜요': '시작을 누르면 마이크가 켜지고 실시간 음성 인식을 시작해요.',
            '음성 인식이 꺼져 있어요 · 전사 옆 음성 인식 켜기로 다시 켤 수 있어요': '음성 인식이 꺼져 있어요 · 우측의 [음성 인식 켜기]로 언제든 다시 켤 수 있어요.',
            '마이크 입력 중 · 생성은 직접 눌러 주세요': '마이크로 음성을 듣는 중이에요 · 필요한 순간에 생성 버튼을 눌러 주세요.',
        }
        self.live_status.setText(live_map.get(self.live_status.text(), self.live_status.text()))
        if self.basis_help.text() == '음성 인식을 끈 뒤 제외할 발언을 고르세요 · 원래 전사는 남아요':
            self.basis_help.setText('음성 인식을 끈 뒤 질문 근거에서 뺄 발언을 선택해 주세요 · 전체 전사 기록은 그대로 남아요.')
        if hasattr(self, 'keyboard_help') and self.keyboard_help.text().startswith('Ctrl+Shift+S:'):
            self.keyboard_help.setText('단축키: Ctrl+Enter 생성 요청 · Ctrl+Shift+X 생성 취소 · Ctrl+Shift+S 세션 중지')
        if self.cloud_label.text() == '시작을 누르면 전송해요 · 키가 필요해요.':
            self.cloud_label.setText('키 등록 후 [시작]을 누르면 전송이 켜져요.')
        has_choices = self.reference_choices.count() > 0
        self.reference_choices.setVisible(has_choices)
        self.reference_button.setVisible(has_choices)
        for label in self.card_latency.values():
            label.setVisible(bool(label.text()))
        microphone = '마이크 켜짐' if speech.microphone == 'on' else '마이크 확인 필요' if speech.microphone == 'error' else '마이크 꺼짐'
        transfer = self.cloud.external_status() if self.cloud.external_enabled else '외부 전송 차단됨'
        self.activity_label.setText(f'{microphone} · {transfer}')
