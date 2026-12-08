"""Recording-file transcription view (P4): its own window, no microphone.

The window owns the session calls; this dialog only draws them. It is modeless so the live
presentation/interview session stays usable, and it is closed with the main window.
"""
from PySide6.QtCore import Qt
from PySide6.QtWidgets import (QCheckBox,QComboBox,QDialog,QFrame,QHBoxLayout,QLabel,QPlainTextEdit,
    QPushButton,QVBoxLayout,QWidget)


def label(text=''):
    value=QLabel(text);value.setTextFormat(Qt.TextFormat.PlainText);value.setWordWrap(True);return value


class AudioFileDialog(QDialog):
    def __init__(self,parent=None):
        super().__init__(parent)
        self.setWindowTitle('녹음 파일 전사 · 마이크 미사용')
        self.setModal(False)
        self.resize(760,600)
        box=QVBoxLayout(self)
        box.setContentsMargins(0,0,0,0)
        box.setSpacing(0)
        body=QWidget();body.setObjectName('lcRoot')
        body_box=QVBoxLayout(body)
        body_box.setContentsMargins(18,14,18,14)
        body_box.setSpacing(10)
        top_card=QFrame();top_card.setObjectName('lcPrep')
        top_box=QVBoxLayout(top_card)
        top_box.setContentsMargins(14,12,14,12)
        top_box.setSpacing(8)
        header_title=QLabel('녹음 파일 전사');header_title.setObjectName('lcSection')
        top_box.addWidget(header_title)
        intro=label('오디오 파일을 선택한 뒤 [확인 후 파일 전사]를 누르면 해당 파일만 Groq로 보내 전사합니다. '
            '마이크는 켜지지 않으며, 전사 결과는 직접 저장하기 전까지 파일로 남지 않아요.')
        intro.setObjectName('lcHint')
        top_box.addWidget(intro)
        choose=QHBoxLayout()
        choose.setSpacing(8)
        self.choose=QPushButton('녹음 파일 선택')
        self.confirm=QPushButton('확인 후 파일 전사');self.confirm.setObjectName('lcPrimary')
        self.cancel=QPushButton('파일 전사 취소');self.cancel.setObjectName('lcDanger')
        for button in (self.choose,self.confirm,self.cancel):choose.addWidget(button)
        choose.addStretch(1)
        top_box.addLayout(choose)
        status_row=QHBoxLayout()
        status_row.setSpacing(8)
        self.status=label('지원 형식: WAV (MP3·M4A는 지원 준비 중)')
        self.status.setObjectName('lcBasisQuote')
        status_row.addWidget(self.status,1)
        self.partial=label();self.partial.setObjectName('lcChip');self.partial.setVisible(False)
        status_row.addWidget(self.partial,0)
        top_box.addLayout(status_row)
        body_box.addWidget(top_card)
        self.transcript=QPlainTextEdit();self.transcript.setReadOnly(True)
        self.transcript.setPlaceholderText('선택한 녹음 파일의 전사 결과가 시간순으로 여기에 표시됩니다.')
        self.transcript.setAccessibleName('녹음 파일 확정 전사');body_box.addWidget(self.transcript,1)
        box.addWidget(body,1)
        footer=QFrame();footer.setObjectName('lcFooter')
        footer_box=QVBoxLayout(footer)
        footer_box.setContentsMargins(18,10,18,12)
        footer_box.setSpacing(6)
        self.message=label('');self.message.setObjectName('lcMessage');footer_box.addWidget(self.message)
        save=QHBoxLayout()
        save.setSpacing(10)
        save_title=QLabel('전사 내보내기');save_title.setObjectName('lcSection')
        save.addWidget(save_title)
        save.addStretch(1)
        self.format=QComboBox();self.format.addItem('텍스트 (.txt)','txt');self.format.addItem('마크다운 (.md)','md')
        self.times=QCheckBox('시간 표시');self.times.setChecked(True)
        self.save=QPushButton('전사 저장');self.save.setObjectName('lcPrimary')
        for widget in (self.format,self.times,self.save):save.addWidget(widget)
        footer_box.addLayout(save)
        footer_row=QHBoxLayout()
        footer_note=label('창을 닫으면 저장하지 않은 전사 내용은 사라져요. 내보낸 파일은 저장 폴더에서 직접 관리해 주세요.')
        footer_note.setObjectName('lcHint')
        footer_row.addWidget(footer_note,1)
        self.close_button=QPushButton('닫기');footer_row.addWidget(self.close_button,0)
        footer_box.addLayout(footer_row)
        box.addWidget(footer)
        self.close_button.clicked.connect(self.hide)

    def observe(self,*,view,preparation,running,notice,saved_name,saving,save_enabled):
        """Mirror the session and preparation state; no decisions are made here."""
        self.transcript.setPlainText('\n'.join(view))
        self.partial.setText('전사 중…' if running else '')
        self.partial.setVisible(bool(running))
        text='지원 형식: WAV (MP3·M4A는 지원 준비 중)' if notice=='MP3·M4A: 지원 준비 중' else notice
        if saved_name:text+=' · '+saved_name
        self.status.setText('전사 저장 중…' if saving else text)
        self.save.setEnabled(save_enabled and not saving)
        self.message.clear()
