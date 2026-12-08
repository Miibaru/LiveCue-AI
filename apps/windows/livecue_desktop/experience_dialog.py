"""Explicit self-reported STAR registration over immutable worker publications."""
from uuid import uuid4
from PySide6.QtCore import Qt
from PySide6.QtWidgets import (QDialog,QVBoxLayout,QHBoxLayout,QLabel,QListWidget,QListWidgetItem,
    QLineEdit,QPlainTextEdit,QPushButton,QTableWidget,QComboBox,QHeaderView)
from backend.livecue.application.experience_editor import ExperienceEditCommand,ExperienceEditAction,ExperienceFactDraft
from backend.livecue.domain.experiences import STARSection

LABELS={STARSection.SITUATION:'상황',STARSection.TASK:'과제',STARSection.ACTION:'본인 행동',STARSection.RESULT:'결과'}


class ExperienceDialog(QDialog):
    def __init__(self,catalog,submit,cancel,parent=None):
        super().__init__(parent);self.setWindowTitle('등록 경험 · 본인 확인과 선택');self.resize(940,880)
        self._closed=False
        self._submit=submit;self._cancel=cancel;self._latest=catalog;self._baseline=None;self._current=None
        self._pending=None;self._invalid=False;self._available=False;self._dirty=False;self._loading=False;self._ids=[]
        self._loaded_row=-1
        layout=QVBoxLayout(self)
        notice=QLabel('입력한 본인 경험 사실만 등록합니다. 사실 확인은 자기보고이며 외부 진실 검증이 아닙니다.\n'
            '등록 → 본인 사실 확인 → 사용 선택 순서입니다. 수정하면 다시 확인·선택해야 합니다.\n'
            '세션 메모리 보관 · 전체 2,000자 · 사실 16행/각 400자 · 선택 4개/합계 6,000자 · 외부 전송 동의 별도')
        notice.setTextFormat(Qt.TextFormat.PlainText);notice.setWordWrap(True);layout.addWidget(notice)
        self.message=QLabel();self.message.setTextFormat(Qt.TextFormat.PlainText);self.message.setWordWrap(True);layout.addWidget(self.message)
        self.list=QListWidget();self.list.setMaximumHeight(140);layout.addWidget(self.list)
        toolbar=QHBoxLayout()
        self.new_button=QPushButton('새 경험');self.add_button=QPushButton('사실 행 추가')
        self.remove_button=QPushButton('현재 사실 행 제거');self.reload_button=QPushButton('현재 경험 다시 불러오기')
        for b in (self.new_button,self.add_button,self.remove_button,self.reload_button):toolbar.addWidget(b)
        layout.addLayout(toolbar)
        self.title=QLineEdit();self.title.setMaxLength(120);self.title.setPlaceholderText('경험 제목');layout.addWidget(self.title)
        self.table=QTableWidget(0,3);self.table.setHorizontalHeaderLabels(['STAR 구분','등록할 본인 사실','영문 태그 · 선택'])
        self.table.horizontalHeader().setSectionResizeMode(1,QHeaderView.ResizeMode.Stretch)
        self.table.setColumnWidth(0,125);self.table.setColumnWidth(2,200);layout.addWidget(self.table)
        label=QLabel('미등록 메모 · 답변 근거로 사용하지 않습니다.');label.setTextFormat(Qt.TextFormat.PlainText);layout.addWidget(label)
        self.notes=QPlainTextEdit();self.notes.setMaximumHeight(90);layout.addWidget(self.notes)
        actions=QHBoxLayout()
        self.save_button=QPushButton('경험 등록/수정 적용');self.confirm_button=QPushButton('본인 사실 확인')
        self.revoke_button=QPushButton('확인 철회');self.select_button=QPushButton('체크한 경험 사용 선택')
        self.delete_button=QPushButton('등록 경험 삭제')
        for b in (self.save_button,self.confirm_button,self.revoke_button,self.select_button,self.delete_button):actions.addWidget(b)
        layout.addLayout(actions)
        self.new_button.clicked.connect(self._new);self.reload_button.clicked.connect(self.reload)
        self.add_button.clicked.connect(lambda:self._append());self.remove_button.clicked.connect(self._remove)
        self.save_button.clicked.connect(self._save);self.select_button.clicked.connect(self._select)
        self.confirm_button.clicked.connect(lambda:self._operate(ExperienceEditAction.CONFIRM))
        self.revoke_button.clicked.connect(lambda:self._operate(ExperienceEditAction.REVOKE))
        self.delete_button.clicked.connect(lambda:self._operate(ExperienceEditAction.DELETE))
        self.list.currentRowChanged.connect(self._load)
        self.title.textChanged.connect(self._edited);self.notes.textChanged.connect(self._edited);self.reload()

    def _edited(self,*args):
        if self._loading:return
        self._dirty=True;self.message.setText('편집 중입니다. 먼저 적용하거나 현재 경험을 다시 불러온 뒤 확인·선택해 주세요.');self._enable()

    def _enable(self):
        enabled=not self._closed and self._available and not self._invalid and self._pending is None
        for widget in (self.list,self.title,self.table,self.notes,self.new_button,self.save_button,self.remove_button):widget.setEnabled(enabled)
        self.add_button.setEnabled(enabled and self.table.rowCount()<16)
        source=self._current;clean=enabled and not self._dirty
        self.confirm_button.setEnabled(clean and source is not None and not source.confirmed and any(f.section is STARSection.ACTION for f in source.facts))
        self.revoke_button.setEnabled(clean and source is not None and source.confirmed)
        self.select_button.setEnabled(clean);self.delete_button.setEnabled(enabled and source is not None)
        self.reload_button.setEnabled(not self._closed and self._latest is not None and self._pending is None)

    def observe(self,catalog,results=()):
        if self._closed:return
        self._latest=catalog;self._available=catalog is not None
        for result in results:
            if result.ticket==self._pending:
                self._pending=None;self._invalid=True
                self.message.setText('경험 요청이 적용됐습니다. 다시 불러와 확인하세요.' if result.status=='completed'
                    else '요청이 적용되지 않았습니다. 입력을 보존했으니 현재 상태를 확인하세요.')
        if catalog is not None and self._baseline is not None and catalog.expected!=self._baseline.expected:
            self._invalid=True
            if not results:self.message.setText('세션/등록 경험이 변경됐습니다. 입력은 보존했으며 다시 불러온 뒤 적용할 수 있습니다.')
        self._enable()

    def _append(self,draft=None):
        if self.table.rowCount()>=16:return
        row=self.table.rowCount();self.table.insertRow(row);self.table.setRowHeight(row,75)
        section=QComboBox()
        for value,label in LABELS.items():section.addItem(label,value.value)
        body=QPlainTextEdit();body.setPlaceholderText('본인이 실제로 경험한 사실 · 400자 이내')
        tags=QLineEdit();tags.setMaxLength(600);tags.setPlaceholderText('testing, teamwork')
        self._ids.append(draft.fact_id if draft is not None else uuid4().hex)
        if draft is not None:
            section.setCurrentIndex(section.findData(draft.section.value));body.setPlainText(draft.text);tags.setText(', '.join(draft.tags))
        for column,widget in enumerate((section,body,tags)):self.table.setCellWidget(row,column,widget)
        section.currentIndexChanged.connect(self._edited);body.textChanged.connect(self._edited);tags.textChanged.connect(self._edited)
        if not self._loading:self._edited()

    def _remove(self):
        row=self.table.currentRow()
        if row>=0:self.table.removeRow(row);self._ids.pop(row);self._edited()

    def _new(self):
        self._loading=True;self._current=None;self.title.clear();self.notes.clear();self.table.setRowCount(0);self._ids=[]
        self.list.setCurrentRow(-1);self._loaded_row=-1
        for section in STARSection:self._append(ExperienceFactDraft(uuid4().hex,section,''))
        self._loading=False;self._dirty=False;self._enable()

    def reload(self):
        if self._latest is None or self._pending is not None:return
        self._baseline=self._latest;self._invalid=False;self._available=True
        self.list.blockSignals(True);self.list.clear()
        for entry in self._baseline.items:
            item=QListWidgetItem(entry.title+' · '+('본인 확인' if entry.source.confirmed else '미확인'))
            item.setFlags(item.flags()|Qt.ItemFlag.ItemIsUserCheckable)
            item.setCheckState(Qt.CheckState.Checked if entry.selected else Qt.CheckState.Unchecked);self.list.addItem(item)
        self.list.blockSignals(False);self._new();self.message.setText('등록된 현재 경험을 불러왔습니다. 확인과 선택은 별도입니다.')

    def _load(self,row):
        if self._loading:return
        if self._baseline is None or not 0<=row<len(self._baseline.items):return
        if self._dirty:
            self.list.blockSignals(True);self.list.setCurrentRow(self._loaded_row);self.list.blockSignals(False)
            self.message.setText('미적용 편집을 보존했습니다. 먼저 적용하거나 현재 경험을 다시 불러와 주세요.');return
        entry=self._baseline.items[row];self._loading=True;self._current=entry.source
        self._loaded_row=row
        self.title.setText(entry.title);self.notes.setPlainText(entry.notes);self.table.setRowCount(0);self._ids=[]
        for draft in entry.facts:self._append(draft)
        self._loading=False;self._dirty=False;self._enable()

    def _send(self,command):
        if not self._available or self._invalid or self._pending is not None:return
        try:self._pending=self._submit(command,self._baseline.expected)
        except Exception:self._pending=None
        self.message.setText('요청을 접수했습니다. 실제 적용 확인 중입니다.' if self._pending is not None else '요청을 접수하지 못했습니다. 입력·현재 상태를 확인하세요.')
        self._enable()

    def _save(self):
        facts=[]
        for row,fact_id in enumerate(self._ids):
            section,body,tags=(self.table.cellWidget(row,i) for i in range(3))
            facts.append(ExperienceFactDraft(fact_id,STARSection(section.currentData()),body.toPlainText(),
                tuple(t.strip() for t in tags.text().split(',') if t.strip())))
        source=self._current
        self._send(ExperienceEditCommand(ExperienceEditAction.PUT,source.experience_id if source else uuid4().hex,
            source.revision if source else None,self.title.text(),tuple(facts),self.notes.toPlainText()))

    def _operate(self,action):
        if self._current is not None and (not self._dirty or action is ExperienceEditAction.DELETE):
            self._send(ExperienceEditCommand(action,self._current.experience_id,self._current.revision))

    def _select(self):
        if self._dirty:return
        choice=tuple((entry.source.experience_id,entry.source.revision) for i,entry in enumerate(self._baseline.items)
            if self.list.item(i).checkState()==Qt.CheckState.Checked)
        self._send(ExperienceEditCommand(ExperienceEditAction.SELECT,selection=choice))

    def _release_private(self):
        if self._closed:return
        self._closed=True;self._available=False;self._invalid=True
        self._cancel();self._loading=True;self.table.setRowCount(0);self._ids=[];self.notes.clear();self.title.clear();self.list.clear()
        self._baseline=self._latest=self._current=None;self._pending=None;self._enable()

    def done(self,result):
        self._release_private();super().done(result)

    def closeEvent(self,event):
        self._release_private();event.accept()
