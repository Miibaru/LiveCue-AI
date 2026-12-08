"""Bounded, read-only copies of displayed cards; no workflow or provider access."""
from PySide6.QtCore import Qt,Signal
from PySide6.QtWidgets import QWidget,QVBoxLayout,QHBoxLayout,QLabel,QPushButton,QGroupBox,QPlainTextEdit


class QuestionStack(QWidget):
    delete_requested=Signal(object)
    clear_requested=Signal()

    def __init__(self,parent=None):
        super().__init__(parent)
        self.setAccessibleName('쌓인 질문')
        self._layout=QVBoxLayout(self);self._layout.setContentsMargins(0,0,0,0)
        row=QHBoxLayout();self.count=QLabel('쌓인 질문 0개');self.count.setObjectName('lcSection')
        self.clear_button=QPushButton('질문 모두 삭제');self.clear_button.setObjectName('lcDanger')
        self.clear_button.setAccessibleName('쌓인 질문 모두 삭제');self.clear_button.setEnabled(False)
        self.clear_button.clicked.connect(self.clear_requested.emit)
        row.addWidget(self.count);row.addStretch(1);row.addWidget(self.clear_button);self._layout.addLayout(row)
        self.history=QWidget();self._history_layout=QVBoxLayout(self.history)
        self._history_layout.setContentsMargins(0,0,0,0);self._history_layout.setSpacing(10)
        self._layout.addWidget(self.history);self.panels={}

    def add_current(self,group):self._layout.insertWidget(self._layout.count()-1,group)

    def sync(self,entries,current,groups,mode,expected,*,enabled=True,limit=100):
        entries=tuple(e for e in entries if e.mode==mode)
        self.count.setText(f'쌓인 질문 {len(entries)}개 · 최신순')
        self.count.setToolTip(f'최근 {limit}개까지 보관해요 · 새 세션이나 창 닫기에서 비워져요.')
        self.clear_button.setEnabled(enabled and bool(entries))
        keys={e.key for e in entries}
        shown={key for key in current.values() if key in keys}
        # A control ACK can promote a snapshot back to the current-card widget.
        # Keep existing panels in place until a held history delete is released.
        if any(panel[3].isDown() for panel in self.panels.values()):
            shown.difference_update(self.panels)
        for name,group in groups.items():
            group.setVisible(name==mode and (not entries or current.get(name) in shown))
        history=tuple(e for e in reversed(entries) if e.key not in shown)
        wanted={e.key for e in history}
        for key in tuple(self.panels):
            if key not in wanted:self._remove(key)
        for index,entry in enumerate(history):
            panel=self.panels.get(entry.key)
            if panel is None:
                group=QGroupBox();group.setObjectName('lcResult');box=QVBoxLayout(group)
                heading=QLabel();heading.setTextFormat(Qt.TextFormat.PlainText);heading.setWordWrap(True)
                body=QPlainTextEdit();body.setReadOnly(True);body.setTabChangesFocus(True)
                body.setObjectName('lcCardText');body.setFixedHeight(224);body.setPlainText(entry.body)
                body.setAccessibleName(f'쌓인 질문 {entry.number} · 근거와 검토 내용')
                delete=QPushButton('이 질문 삭제');delete.setAccessibleName(f'쌓인 질문 {entry.number} 삭제')
                delete.clicked.connect(lambda checked=False,key=entry.key:self.delete_requested.emit(key))
                box.addWidget(heading);box.addWidget(body);box.addWidget(delete)
                panel=(group,heading,body,delete);self.panels[entry.key]=panel
                self._history_layout.insertWidget(index,group)
            identity=entry.identity
            stale=(expected is None or any(getattr(identity,k,None)!=getattr(expected,k,None)
                for k in ('session_id','config_revision','context_revision','epoch')))
            panel[1].setText(f'질문 {entry.number} · '+('이전 발언 기준' if stale else '생성한 질문'))
            panel[3].setEnabled(enabled)
        self.history.setVisible(bool(history))

    def _remove(self,key):
        group,heading,body,button=self.panels.pop(key)
        heading.clear();body.clear();button.setEnabled(False)
        self._history_layout.removeWidget(group);group.hide();group.setParent(None);group.deleteLater()

    def clear(self):
        for key in tuple(self.panels):self._remove(key)
        self.count.setText('쌓인 질문 0개');self.clear_button.setEnabled(False)
