"""Modeless manual input view: cached data/commands only, no backend work."""
from uuid import uuid4
from dataclasses import replace
from PySide6.QtCore import Qt
from PySide6.QtWidgets import (QDialog,QVBoxLayout,QHBoxLayout,QTabWidget,QWidget,
    QLabel,QPushButton,QPlainTextEdit,QListWidget)
from backend.livecue.application.manual_input_editor import (
    ManualInputSnapshot,ManualInputAction as A,ManualInputCommand as C,validate_manual_input)


def label(text):
    value=QLabel(text);value.setTextFormat(Qt.TextFormat.PlainText);value.setWordWrap(True);return value


class ManualInputDialog(QDialog):
    def __init__(self,catalog,submit,cancel,parent=None):
        if type(catalog) is not ManualInputSnapshot or not callable(submit) or not callable(cancel):
            raise ValueError('Manual input view unavailable')
        super().__init__(parent)
        self.setWindowTitle('직접 입력 · 발언 / 면접 질문');self.resize(920,760)
        self._submit=submit;self._cancel=cancel;self._latest=catalog;self._baseline=None
        self._pending=None;self._invalid=False;self._available=True;self._loading=False;self._closed=False
        self._speech_current=None;self._speech_new_id=uuid4().hex;self._loaded_row=-1
        self._speech_dirty=False;self._question_dirty=False
        self._candidate_accept=None;self._candidate_set_applied=False
        box=QVBoxLayout(self)
        box.addWidget(label('발언마다 입력 출처를 표시합니다. 합성 STT는 실제 녹음이 아닙니다. 수정한 발언은 직접 입력으로 반영되며, AI 생성·세션 재개·외부 전송을 시작하지 않습니다.'))
        self.message=label('');box.addWidget(self.message)
        self.reload_button=QPushButton('현재 내용 다시 불러오기 · 미적용 편집 버림')
        self.reload_button.clicked.connect(self.reload);box.addWidget(self.reload_button)
        self.tabs=QTabWidget();box.addWidget(self.tabs)
        speech=QWidget();sb=QVBoxLayout(speech)
        sb.addWidget(label('발표 발언 · 최근 맥락만 유지하며 구간당 2,000자까지 입력합니다. 아래 확인 버튼으로 확정합니다.'))
        self.speech_list=QListWidget();self.speech_list.setMaximumHeight(120);sb.addWidget(self.speech_list)
        self.speech_body=QPlainTextEdit();self.speech_body.setPlaceholderText('확인할 발표 발언을 직접 입력하세요.');sb.addWidget(self.speech_body)
        self.speech_status=label('');sb.addWidget(self.speech_status)
        buttons=QHBoxLayout();self.new_button=QPushButton('새 발언 · 미적용 발언 편집 버림')
        self.save_speech_button=QPushButton('내용을 확인하고 발언 반영');self.delete_speech_button=QPushButton('현재 발언 삭제')
        for button in (self.new_button,self.save_speech_button,self.delete_speech_button):buttons.addWidget(button)
        sb.addLayout(buttons);self.tabs.addTab(speech,'발표 발언')
        question=QWidget();qb=QVBoxLayout(question)
        qb.addWidget(label('면접 질문 · 최대 1,000자. 반영 → 현재 질문 확인 → 등록 경험에서 다시 선택 순서로 진행하세요. 질문 수정·확인 철회는 이전 답변 방향을 무효화합니다.'))
        self.question_status=label('');qb.addWidget(self.question_status)
        self.question_body=QPlainTextEdit();self.question_body.setPlaceholderText('면접 질문을 직접 입력하거나 수정하세요.');qb.addWidget(self.question_body)
        qbuttons=QHBoxLayout();self.save_question_button=QPushButton('질문 반영 · 아직 미확인')
        self.confirm_question_button=QPushButton('현재 질문 확인');self.revoke_question_button=QPushButton('질문 확인 철회')
        for button in (self.save_question_button,self.confirm_question_button,self.revoke_question_button):qbuttons.addWidget(button)
        qb.addLayout(qbuttons);self.tabs.addTab(question,'면접 질문')
        self.speech_list.currentRowChanged.connect(self._load_speech)
        self.speech_body.textChanged.connect(self._edited);self.question_body.textChanged.connect(self._edited)
        self.new_button.clicked.connect(self._new_speech)
        self.save_speech_button.clicked.connect(self._save_speech)
        self.delete_speech_button.clicked.connect(self._delete_speech)
        self.save_question_button.clicked.connect(self._save_question)
        self.confirm_question_button.clicked.connect(lambda:self._question_action(A.CONFIRM_QUESTION))
        self.revoke_question_button.clicked.connect(lambda:self._question_action(A.REVOKE_QUESTION))
        self.reload()

    def _edited(self):
        if self._loading or self._closed:return
        original=self._speech_current.text if self._speech_current else ''
        self._speech_dirty=self.speech_body.toPlainText()!=original
        q=None if self._baseline is None else self._baseline.question
        self._question_dirty=self.question_body.toPlainText()!=(q.text if q else '')
        self._enable()

    def seed_question(self,text,*,adopt=False):
        """Explicit local candidate click uses the existing SET/CONFIRM commands."""
        if self._closed or self._pending is not None or self._invalid or not self._available:return False
        validate_manual_input(C(A.SET_QUESTION,text=text))
        self.tabs.setCurrentIndex(1);self.question_body.setPlainText(text)
        self.message.setText('질문 후보를 가져왔어요 · 고친 뒤 반영하고 확인해 주세요')
        if adopt:
            q=self._baseline.question;expected=self._baseline.expected
            self._candidate_accept=(replace(expected,context_revision=expected.context_revision+1,epoch=expected.epoch+1,paused=True),
                1 if q is None else q.revision+1,text)
            self._candidate_set_applied=False
            self._send(C(A.SET_QUESTION,expected_revision=q.revision if q else None,text=text))
            if self._pending is None:self._candidate_accept=None
        return True

    def _enable(self):
        valid=not self._closed and self._available and not self._invalid and self._pending is None
        text=self.speech_body.toPlainText();qtext=self.question_body.toPlainText()
        self.speech_body.setReadOnly(not valid);self.question_body.setReadOnly(not valid)
        self.speech_list.setEnabled(valid);self.new_button.setEnabled(valid)
        self.save_speech_button.setEnabled(valid and self._speech_dirty and bool(text.strip()) and len(text)<=2000)
        self.delete_speech_button.setEnabled(valid and self._speech_current is not None)
        self.save_question_button.setEnabled(valid and self._question_dirty and bool(qtext.strip()) and len(qtext)<=1000)
        q=self._baseline.question if self._baseline else None
        clean=valid and not self._question_dirty and q is not None
        self.confirm_question_button.setEnabled(clean and not q.confirmed)
        self.revoke_question_button.setEnabled(clean and q.confirmed)
        self.reload_button.setEnabled(not self._closed and self._latest is not None and self._pending is None)
        self.speech_status.setText(f'{len(text)}/2000자 · '+('새 직접 입력' if self._speech_current is None else
            f'revision {self._speech_current.revision} · '+('직접 입력 · 사용자 확인' if self._speech_current.origin=='manual_confirmed' else '로컬 STT · 실제 마이크 · 직접 입력으로 수정 가능' if self._speech_current.origin=='local_stt' else '합성 STT · 실제 녹음 아님 · 직접 입력으로 수정 가능' if self._speech_current.origin=='simulated_stt' else '전사 입력 · 직접 입력으로 수정 가능')))

    def reload(self):
        if self._closed or self._latest is None or self._pending is not None:return
        self._candidate_accept=None;self._candidate_set_applied=False
        self._baseline=self._latest;self._available=True;self._invalid=False;self._loading=True
        self.speech_list.clear()
        for e in self._baseline.speech:
            self.speech_list.addItem(f'{e.segment_id} · revision {e.revision} · '+('직접 입력' if e.origin=='manual_confirmed' else '로컬 STT · 실제 마이크' if e.origin=='local_stt' else '합성 STT' if e.origin=='simulated_stt' else '전사 입력'))
        self._speech_current=None;self._loaded_row=-1;self._speech_new_id=uuid4().hex;self.speech_body.clear()
        q=self._baseline.question;self.question_body.setPlainText(q.text if q else '')
        self.question_status.setText('등록된 질문 없음' if q is None else
            f'revision {q.revision} · '+('확인됨' if q.confirmed else '미확인')+' · '+('직접 입력' if q.origin=='manual' else '기존 질문 입력'))
        self._speech_dirty=self._question_dirty=False;self._loading=False
        self.message.setText('현재 내용을 불러왔습니다. 입력을 반영하면 세션을 일시정지합니다.');self._enable()

    def _new_speech(self):
        self._loading=True;self._speech_current=None;self._loaded_row=-1;self._speech_new_id=uuid4().hex
        self.speech_list.setCurrentRow(-1);self.speech_body.clear();self._speech_dirty=False;self._loading=False;self._enable()

    def _load_speech(self,row):
        if self._loading or self._closed or self._baseline is None or not 0<=row<len(self._baseline.speech):return
        if self._speech_dirty:
            self.speech_list.blockSignals(True);self.speech_list.setCurrentRow(self._loaded_row);self.speech_list.blockSignals(False)
            self.message.setText('미적용 발언 편집을 보존했습니다. 먼저 반영하거나 다시 불러오세요.');return
        self._loading=True;self._speech_current=self._baseline.speech[row];self._loaded_row=row
        self.speech_body.setPlainText(self._speech_current.text);self._speech_dirty=False;self._loading=False;self._enable()

    def _send(self,command):
        if self._closed or not self._available or self._invalid or self._pending is not None:return
        try:
            validate_manual_input(command);self._pending=self._submit(command,self._baseline.expected)
        except Exception:self._pending=None
        self.message.setText('요청을 접수했습니다. 적용 확인 중입니다.' if self._pending is not None else '접수하지 못했습니다. 입력과 현재 상태를 확인하세요.')
        self._enable()

    def _save_speech(self):
        if not self.save_speech_button.isEnabled():return
        e=self._speech_current
        self._send(C(A.PUT_SPEECH,e.segment_id if e else self._speech_new_id,e.revision if e else None,self.speech_body.toPlainText()))

    def _delete_speech(self):
        if self.delete_speech_button.isEnabled():
            e=self._speech_current;self._send(C(A.DELETE_SPEECH,e.segment_id,e.revision))

    def _save_question(self):
        if not self.save_question_button.isEnabled():return
        q=self._baseline.question
        self._send(C(A.SET_QUESTION,expected_revision=q.revision if q else None,text=self.question_body.toPlainText()))

    def _question_action(self,action):
        button=self.confirm_question_button if action is A.CONFIRM_QUESTION else self.revoke_question_button
        if button.isEnabled():self._send(C(action,expected_revision=self._baseline.question.revision))

    def observe(self,catalog,results=()):
        if self._closed:return
        self._latest=catalog;self._available=catalog is not None
        for result in results:
            if result.ticket==self._pending:
                self._pending=None;self._invalid=True
                self._candidate_set_applied=result.status=='completed' and self._candidate_accept is not None
                if result.status!='completed':self._candidate_accept=None
                self.message.setText('입력 요청이 적용됐습니다. 다시 불러와 확인하세요.' if result.status=='completed' else '적용을 확인하지 못했습니다. 입력은 보존했습니다.')
        if catalog is not None and self._baseline is not None and catalog.expected!=self._baseline.expected:
            self._invalid=True
            if not results:self.message.setText('세션/입력 맥락이 변경됐습니다. 편집은 보존했으며 다시 불러온 뒤 적용하세요.')
        if self._candidate_set_applied and self._candidate_accept is not None and catalog is not None:
            expected,revision,text=self._candidate_accept;self._candidate_accept=None;self._candidate_set_applied=False
            q=catalog.question
            if catalog.expected==expected and q is not None and (q.revision,q.text,q.confirmed)==(revision,text,False):
                self.reload();self._question_action(A.CONFIRM_QUESTION)
            else:self.message.setText('질문이나 세션이 바뀌었어요 · 현재 질문을 다시 확인해 주세요')
        self._enable()

    def _release_private(self):
        if self._closed:return
        self._closed=True;self._available=False;self._invalid=True;self._cancel();self._loading=True
        self.speech_body.clear();self.question_body.clear();self.speech_list.clear()
        self._baseline=self._latest=self._speech_current=None;self._pending=None
        self._candidate_accept=None;self._candidate_set_applied=False
        self._enable()

    def done(self,result):
        self._release_private();super().done(result)

    def closeEvent(self,event):
        self._release_private();event.accept()
