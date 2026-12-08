"""Independent secret-free engine drafts; no discovery, downloads or calls."""
from PySide6.QtCore import Qt
from PySide6.QtWidgets import QDialog, QVBoxLayout, QFormLayout, QGroupBox, QComboBox, QLineEdit, QPushButton, QLabel
from backend.livecue.domain.engines import STTSettings, LLMSettings, STTEngine, LLMEngine
from backend.livecue.application.engine_session import SessionControl, Snapshot


class EngineSettingsDialog(QDialog):
    def __init__(self, stt, llm, submit, parent=None, *, expected):
        if (type(stt) is not STTSettings or type(llm) is not LLMSettings or not callable(submit)
                or type(expected) is not Snapshot or expected.closed):
            raise ValueError('Invalid engine settings editor')
        super().__init__(parent)
        self.setWindowTitle('독립 엔진 설정')
        self._submit = submit
        self._available = False
        self._expected = expected
        self._invalidated = False
        self.editors = {}
        layout = QVBoxLayout(self)
        notice = QLabel('설정 변경은 세션을 일시정지합니다.\n클라우드 선택은 전송 동의나 비용 허가가 아닙니다.\n모델 ID와 고정 revision만 입력하세요. API 키는 입력하지 마세요.')
        notice.setTextFormat(Qt.TextFormat.PlainText)
        notice.setWordWrap(True)
        layout.addWidget(notice)
        self.message = QLabel()
        self.message.setTextFormat(Qt.TextFormat.PlainText)
        layout.addWidget(self.message)
        for kind, value in (('stt', stt), ('llm', llm)):
            group = QGroupBox('음성 인식 STT' if kind == 'stt' else '질문·답변 LLM')
            form = QFormLayout(group)
            provider = QComboBox()
            for text, engine in ((('로컬 Whisper', STTEngine.OPENVINO_WHISPER), ('Gemini STT · 별도 허가 필요', STTEngine.GEMINI_LIVE))
                    if kind == 'stt' else (('로컬 Gemma', LLMEngine.LLAMA_CPP_GEMMA), ('Gemini LLM · 별도 허가 필요', LLMEngine.GEMINI))):
                provider.addItem(text, engine)
            model = QLineEdit(value.model)
            revision = QLineEdit(value.revision)
            for edit in (model, revision):
                edit.setMaxLength(128)
            device = QComboBox()
            apply = QPushButton('STT만 적용' if kind == 'stt' else 'LLM만 적용')
            self.editors[kind] = (provider, model, revision, device, apply)
            provider.setCurrentIndex(provider.findData(value.provider))
            self._devices(kind, value.device)
            provider.currentIndexChanged.connect(lambda index, kind=kind: self._provider_changed(kind))
            apply.clicked.connect(lambda checked=False, kind=kind: self._apply(kind))
            for label, widget in (('공급자', provider), ('모델 ID', model), ('고정 revision', revision), ('실행 장치', device), ('', apply)):
                form.addRow(label, widget)
            layout.addWidget(group)
        self.set_available(False)

    def _devices(self, kind, selected=None):
        provider, model, revision, device, apply = self.editors[kind]
        local = provider.currentData() in (STTEngine.OPENVINO_WHISPER, LLMEngine.LLAMA_CPP_GEMMA)
        choices = (('CPU', 'GPU.0') if kind == 'stt' else ('CPU', 'Vulkan0')) if local else ('cloud',)
        device.clear()
        for value in choices:
            device.addItem(value, value)
        if selected in choices:
            device.setCurrentIndex(device.findData(selected))

    def _provider_changed(self, kind):
        provider, model, revision, device, apply = self.editors[kind]
        self._devices(kind)
        if provider.currentData() in (STTEngine.OPENVINO_WHISPER, LLMEngine.LLAMA_CPP_GEMMA):
            default = STTSettings() if kind == 'stt' else LLMSettings()
            model.setText(default.model)
            revision.setText(default.revision)
        else:
            model.clear()
            revision.clear()
        self.message.setText('편집 중입니다. 적용 전에는 세션 설정이 바뀌지 않습니다.')

    def set_available(self, available):
        self._available = available is True and not self._invalidated
        for widgets in self.editors.values():
            for widget in widgets:
                widget.setEnabled(self._available)

    def observe_snapshot(self, snapshot):
        # Missing/stale publication is handled by temporary disabling. A real
        # different publication invalidates this draft, including our own apply.
        # Keep typed text; require an explicit reopen to read the new baseline.
        if snapshot is not None and snapshot != self._expected:
            self._invalidated = True
            self.set_available(False)
            self.message.setText('세션이 변경됐습니다. 입력은 보존했지만 적용할 수 없습니다. 닫고 다시 열어 주세요.')

    def _apply(self, kind):
        if not self._available:
            return
        provider, model, revision, device, apply = self.editors[kind]
        try:
            cls = STTSettings if kind == 'stt' else LLMSettings
            engine = STTEngine if kind == 'stt' else LLMEngine
            settings = cls(provider=engine(provider.currentData()), model=model.text(), revision=revision.text(), device=device.currentData())
        except ValueError:
            self.message.setText('모델 ID·고정 revision·장치를 확인해 주세요. 빈 값이나 경로는 사용할 수 없습니다.')
            return
        self.set_available(False)
        accepted = self._submit(SessionControl.SET_STT if kind == 'stt' else SessionControl.SET_LLM, settings, self._expected)
        self.message.setText('적용 요청을 접수했습니다. 주 화면의 적용 결과를 확인해 주세요.' if accepted
            else '적용 요청을 접수하지 못했습니다. 현재 상태를 확인해 주세요.')
