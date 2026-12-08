"""Plain text, modeless material editor over cached publications only."""
from pathlib import PureWindowsPath
import re
from uuid import uuid4
from PySide6.QtCore import Qt
from PySide6.QtWidgets import (QDialog,QVBoxLayout,QHBoxLayout,QLabel,QListWidget,
    QListWidgetItem,QLineEdit,QPlainTextEdit,QPushButton,QFileDialog,QCheckBox)
from backend.livecue.application.material_editor import (MaterialEditAction,MaterialEditCommand,
    PptxMaterialAction,PptxMaterialCommand)
from backend.livecue.application.material_edit_channel import MaterialFileImport,PptxFileImport
from backend.livecue.domain.materials import TextFormat


class MaterialDialog(QDialog):
    def __init__(self,catalog,submit,cancel,parent=None,*,on_selected=None):
        super().__init__(parent)
        self.setWindowTitle('발표 참고자료');self.resize(760,820)
        self._closed=False
        self._submit=submit;self._cancel=cancel
        self._on_selected=on_selected;self._pending_select=False
        self._latest=catalog;self._baseline=None;self._current=None
        self._pending=None;self._invalid=False;self._available=False
        layout=QVBoxLayout(self)
        notice=QLabel('자료는 현재 세션의 메모리에만 보관합니다. 외부 전송 동의는 별도입니다.\n'
            '수정한 자료는 다시 선택해 주세요. 원본 파일은 변경하지 않습니다.\n'
            'UTF-8 TXT/MD, PDF, DOCX, PPTX 본문·노트 또는 직접 입력을 지원합니다.\n'
            'Office 화면을 렌더링하지 않아 그림·상속·일부 내용이 생략됩니다.')
        notice.setTextFormat(Qt.TextFormat.PlainText);notice.setWordWrap(True);layout.addWidget(notice)
        self.message=QLabel();self.message.setTextFormat(Qt.TextFormat.PlainText)
        self.message.setWordWrap(True);layout.addWidget(self.message)
        self.list=QListWidget();layout.addWidget(self.list)
        buttons=QHBoxLayout()
        self.new_button=QPushButton('새로 작성');self.import_button=QPushButton('TXT/MD/DOCX 추가')
        self.replace_docx_button=QPushButton('DOCX 파일로 교체')
        self.reload_button=QPushButton('현재 자료 다시 불러오기')
        for button in (self.new_button,self.import_button,self.replace_docx_button,self.reload_button):buttons.addWidget(button)
        layout.addLayout(buttons)
        pdf=QHBoxLayout()
        self.import_pdf_button=QPushButton('PDF 추가');self.replace_pdf_button=QPushButton('PDF 파일로 교체')
        pdf.addWidget(self.import_pdf_button);pdf.addWidget(self.replace_pdf_button);layout.addLayout(pdf)
        pdf_help=QLabel('PDF는 텍스트 레이어만 읽으며 파일 20MiB·128페이지·50만 자까지 처리합니다. '
            '이미지 OCR과 암호화 PDF는 지원하지 않습니다.')
        pdf_help.setTextFormat(Qt.TextFormat.PlainText);pdf_help.setWordWrap(True);layout.addWidget(pdf_help)
        pptx=QHBoxLayout()
        self.pptx_slide=QCheckBox('PPTX 본문 등록');self.pptx_slide.setChecked(True)
        self.pptx_notes=QCheckBox('발표자 노트 등록');self.pptx_notes.setChecked(False)
        self.import_pptx_button=QPushButton('PPTX 추가');self.replace_pptx_button=QPushButton('PPTX 원본 전체 교체')
        for widget in (self.pptx_slide,self.pptx_notes,self.import_pptx_button,self.replace_pptx_button):pptx.addWidget(widget)
        layout.addLayout(pptx)
        help_text=QLabel('PPTX는 체크한 내용을 분리 등록합니다. 질문 근거 사용은 아래 목록에서 별도로 선택하세요.')
        help_text.setWordWrap(True);help_text.setTextFormat(Qt.TextFormat.PlainText);layout.addWidget(help_text)
        self.title=QLineEdit();self.title.setMaxLength(120);self.title.setPlaceholderText('자료 제목')
        layout.addWidget(self.title)
        self.body=QPlainTextEdit();self.body.setPlaceholderText('참고자료를 직접 입력하세요. 최대 100만 문자입니다.')
        layout.addWidget(self.body)
        self.source_details=QPlainTextEdit();self.source_details.setReadOnly(True)
        self.source_details.setMaximumHeight(150);self.source_details.setPlaceholderText('자료를 선택하면 추출 범위와 원문 위치가 표시됩니다.')
        layout.addWidget(self.source_details)
        actions=QHBoxLayout()
        self.save_button=QPushButton('자료 적용');self.select_button=QPushButton('체크한 자료 선택')
        self.delete_button=QPushButton('현재 자료 삭제')
        for button in (self.save_button,self.select_button,self.delete_button):actions.addWidget(button)
        layout.addLayout(actions)
        self.new_button.clicked.connect(self._new);self.reload_button.clicked.connect(self.reload)
        self.import_button.clicked.connect(self._import);self.save_button.clicked.connect(self._save)
        self.replace_docx_button.clicked.connect(self._replace_docx)
        self.import_pdf_button.clicked.connect(self._import_pdf);self.replace_pdf_button.clicked.connect(self._replace_pdf)
        self.import_pptx_button.clicked.connect(self._import_pptx)
        self.replace_pptx_button.clicked.connect(self._replace_pptx)
        self.select_button.clicked.connect(self._select);self.delete_button.clicked.connect(self._delete)
        self.list.currentRowChanged.connect(self._load);self.reload()

    def _enable(self):
        enabled=not self._closed and self._available and not self._invalid and self._pending is None
        for widget in (self.new_button,self.import_button,self.save_button,self.select_button,self.title,self.body,self.list,
                self.pptx_slide,self.pptx_notes,self.import_pptx_button,self.import_pdf_button):
            widget.setEnabled(enabled)
        docx=self._current is not None and self._current.format is TextFormat.DOCX
        pptx=self._current is not None and self._current.format is TextFormat.PPTX
        pdf=self._current is not None and self._current.format is TextFormat.PDF
        self.body.setReadOnly(docx or pptx or pdf);self.title.setReadOnly(docx or pptx or pdf)
        self.save_button.setEnabled(enabled and not (docx or pptx or pdf))
        self.replace_docx_button.setEnabled(enabled and docx)
        self.replace_pdf_button.setEnabled(enabled and pdf)
        self.replace_pptx_button.setEnabled(enabled and pptx and self._pptx_asset() is not None)
        self.delete_button.setText('PPTX 원본 전체 삭제' if pptx else '현재 자료 삭제')
        self.delete_button.setEnabled(enabled and self._current is not None)
        self.reload_button.setEnabled(not self._closed and self._latest is not None and self._pending is None)

    def observe(self,catalog,results=()):
        if self._closed:return
        self._latest=catalog;self._available=catalog is not None
        for outcome in results:
            if self._pending==outcome.ticket:
                self._pending=None;self._invalid=True
                selected=self._pending_select;self._pending_select=False
                if selected and outcome.status=='completed' and self._on_selected is not None:self._on_selected()
                pdf_errors={
                    'pdf_encrypted':'암호화된 PDF는 가져올 수 없습니다. 암호화되지 않은 PDF를 선택하세요.',
                    'pdf_no_text':'텍스트가 추출되지 않았습니다. 이미지·스캔 PDF의 OCR은 지원하지 않습니다.',
                    'pdf_invalid':'PDF를 읽지 못했습니다. 파일 형식과 손상 여부를 확인하세요.',
                    'pdf_page_limit':'PDF는 128페이지 이내로 선택해 주세요.',
                    'pdf_text_limit':'PDF에서 추출하는 텍스트는 50만 자 이내여야 합니다.',
                    'pdf_decoded_limit':'PDF의 압축 해제 또는 페이지 크기 제한을 초과했습니다.',
                    'pdf_resource_limit':'PDF 처리 시간 또는 자원 제한을 초과했습니다. 더 작은 PDF를 선택하세요.',
                    'pdf_unsupported_filter':'지원하지 않는 PDF 압축 형식입니다.',
                    'pdf_unsupported_runtime':'PDF 실행 환경을 확인해야 합니다.'}
                self.message.setText('자료 요청이 적용됐습니다. 현재 자료를 다시 불러와 확인하세요.'
                    if outcome.status=='completed' else pdf_errors.get(outcome.code,
                        '요청이 적용되지 않았습니다. 입력은 보존했습니다. 현재 자료를 확인하세요.'))
        if catalog is not None and self._baseline is not None and catalog.expected!=self._baseline.expected:
            self._invalid=True
            if not results:self.message.setText('세션 또는 자료가 변경됐습니다. 입력은 보존했으며 다시 불러온 뒤 적용할 수 있습니다.')
        self._enable()

    def reload(self):
        if self._latest is None or self._pending is not None:return
        self._baseline=self._latest;self._invalid=False;self._available=True
        self.list.blockSignals(True);self.list.clear()
        for entry in self._baseline.items:
            origin=entry.source.pptx_origin
            role=' · '+('본문' if origin.stream=='slide' else '발표자 노트') if origin is not None else ''
            item=QListWidgetItem(entry.title+' · '+entry.source.format.value+role+' · '+str(len(entry.source.text))+'자')
            item.setFlags(item.flags()|Qt.ItemFlag.ItemIsUserCheckable)
            item.setCheckState(Qt.CheckState.Checked if entry.selected else Qt.CheckState.Unchecked)
            self.list.addItem(item)
        self.list.blockSignals(False)
        self._new();self.message.setText('현재 자료를 불러왔습니다. 선택·적용은 버튼을 눌러 확인하세요.')

    def _new(self):
        self._current=None;self.list.setCurrentRow(-1)
        self.title.clear();self.body.clear();self._enable()
        self.pptx_slide.setChecked(True);self.pptx_notes.setChecked(False)
        self.source_details.clear()

    def _load(self,row):
        if self._baseline is None or not 0<=row<len(self._baseline.items):return
        entry=self._baseline.items[row];self._current=entry.source
        self.title.setText(entry.title);self.body.setPlainText(entry.source.text);self._enable()
        origin=entry.source.docx_origin
        if origin is not None:
            notices={
                'ancillary_stories_omitted':'머리말·꼬리말·각주·주석 등은 생략했습니다.',
                'tracked_deletions_omitted':'변경 추적의 삭제된 내용은 생략했습니다.',
                'tracked_insertions_current_view':'변경 추적의 삽입된 내용을 포함했습니다.',
                'fields_not_evaluated':'필드를 계산하거나 명령을 실행하지 않았습니다.',
                'hyperlink_display_text_only':'링크는 표시 문구만 읽었습니다. 연결 주소를 열지 않았습니다.',
                'visibility_not_rendered':'숨김·레이아웃 표시가 Word 화면과 다를 수 있습니다.',
                'external_package_relationship_ignored':'외부 연결은 읽지 않았습니다.',
            }
            lines=['DOCX 본문·표 추출 미리보기 · 읽기 전용',
                '원본 수정은 Word에서 진행한 뒤 DOCX 파일로 교체해 주세요. 페이지 번호는 제공하지 않습니다.']
            lines.extend(notices.get(w,'지원하지 않는 일부 구조·도형·포함 내용은 생략했습니다.') for w in origin.warnings)
            lines.append('원문 위치 예시 (최대 5개):')
            labels={'body':'본문','tbl':'표','tr':'행','tc':'셀','p':'문단'}
            for block in origin.blocks[:5]:
                location=' › '.join(labels[k]+(' '+i if i else '') for k,i in
                    re.findall(r'/w:(body|tbl|tr|tc|p)(?:\[(\d+)\])?(?=/|$)',block.element_path))
                lines.append(location)
            self.source_details.setPlainText('\n'.join(lines))
        elif entry.source.pptx_origin is not None:
            origin=entry.source.pptx_origin;asset=self._pptx_asset()
            if asset is not None:
                self.pptx_slide.setChecked('slide' in asset.included_streams)
                self.pptx_notes.setChecked('notes' in asset.included_streams)
            self.source_details.setPlainText(self._pptx_details(origin,asset))
        elif entry.source.pdf_origin is not None:
            self.source_details.setPlainText(self._pdf_details(entry.source.pdf_origin))
        else:self.source_details.setPlainText('직접 입력/텍스트 자료 · 줄 번호와 문자 위치를 기준으로 인용합니다.')

    def _pptx_asset(self):
        if self._current is None or self._current.pptx_origin is None or self._baseline is None:return None
        return next((a for a in self._baseline.pptx_assets if a.asset_id==self._current.pptx_origin.asset_id),None)

    @staticmethod
    def _pdf_details(origin):
        empty=[p.number for p in origin.pages if p.start==p.end]
        lines=['PDF 텍스트 추출 미리보기 · 읽기 전용',
            '원본을 수정한 뒤 PDF 파일로 교체해 주세요. 질문의 실제 인용 위치는 원문 조회에서 확인하세요.',
            f'총 {len(origin.pages)}페이지 · 텍스트 추출 {len(origin.pages)-len(empty)}페이지 · 미추출 {len(empty)}페이지',
            '페이지는 PDF 원래 순서이며 인쇄된 페이지 번호와 다를 수 있습니다. 이미지 OCR·도표 해석·정확한 시각 좌표는 제공하지 않습니다.']
        if empty:lines.append('텍스트 미추출 페이지: '+', '.join(str(p) for p in empty)+' (빈 페이지·이미지 등)')
        if 'parser_warnings_present' in origin.warnings:lines.append('일부 내용이 생략되거나 표시와 다를 수 있습니다. 추출문을 확인해 주세요.')
        if 'replacement_characters_present' in origin.warnings:lines.append('읽지 못한 문자가 포함될 수 있습니다. 원문과 비교해 주세요.')
        lines.append('추출 위치 예시 (최대 5개):')
        lines.extend(f'페이지 {p.number} · '+(str(p.end-p.start)+'자' if p.end>p.start else '텍스트 미추출') for p in origin.pages[:5])
        return '\n'.join(lines)

    @staticmethod
    def _pptx_details(origin,asset):
        label=lambda stream:'본문' if stream=='slide' else '발표자 노트'
        lines=['PPTX '+label(origin.stream)+' 추출 미리보기 · 읽기 전용',
            '교체·삭제는 같은 원본의 본문과 노트에 함께 적용합니다. 질문의 실제 인용 위치는 원문 조회에서 확인하세요.',
            '화면 순서·그림/OCR·차트·master/layout 상속은 반영하지 않습니다.']
        if asset is not None:
            lines.append('등록: '+', '.join(label(s) for s in asset.included_streams))
            if asset.omitted_streams:lines.append('등록하지 않은 내용: '+', '.join(label(s) for s in asset.omitted_streams))
            if 'notes' not in asset.available_streams:lines.append('추출 가능한 발표자 노트가 없습니다.')
            if 'slide' not in asset.available_streams:lines.append('추출 가능한 본문이 없습니다.')
        notices={'hidden_slides_included':'숨긴 슬라이드의 텍스트를 포함했습니다.',
            'hidden_shapes_included':'숨긴 도형의 텍스트를 포함했습니다.',
            'notes_non_body_placeholders_omitted':'노트의 슬라이드 이미지·번호·날짜·머리말 등은 생략했습니다.',
            'images_ocr_omitted':'이미지와 이미지 안의 글자는 생략했습니다.',
            'charts_diagrams_embedded_content_omitted':'차트·다이어그램·포함 개체는 생략했습니다.',
            'fields_cached_text_only':'필드는 저장된 표시 글자만 읽었으며 계산하지 않았습니다.',
            'external_relationships_ignored':'외부 연결은 읽지 않았습니다.',
            'merged_cell_continuations_omitted':'병합 셀의 이어진 칸은 생략했습니다.'}
        lines.extend(dict.fromkeys(notices.get(w,'지원하지 않는 서식·구조·시각 효과는 생략하거나 적용하지 않았습니다.') for w in origin.warnings))
        lines.append('원문 위치 예시 (최대 5개):')
        for b in origin.blocks[:5]:
            place=f'슬라이드 {b.slide_number} · '+label(b.stream)+f' · 도형 {b.shape_id}'
            if b.row is not None:place+=f' · 표 {b.row}행 {b.column}셀'
            lines.append(place+'\n'+b.part+' · '+b.element_path)
        return '\n'.join(lines)

    def _send(self,command):
        if not self._available or self._invalid or self._pending is not None:return
        try:self._pending=self._submit(command,self._baseline.expected)
        except Exception:self._pending=None
        self._pending_select=self._pending is not None and getattr(command,'action',None) is MaterialEditAction.SELECT
        self.message.setText('요청을 접수했습니다. 적용 확인 중입니다.' if self._pending is not None
            else '요청을 접수하지 못했습니다. 현재 상태를 확인하세요.')
        self._enable()

    def _save(self):
        if self._current is not None and self._current.format in (TextFormat.DOCX,TextFormat.PPTX,TextFormat.PDF):
            kind='PDF' if self._current.format is TextFormat.PDF else 'Office'
            self.message.setText(kind+' 추출문은 읽기 전용입니다. 원본 파일로 교체해 주세요.');return
        if self.body.document().characterCount()-1>1_000_000:
            self.message.setText('자료는 100만 문자 이내로 입력해 주세요.');return
        source=self._current
        self._send(MaterialEditCommand(MaterialEditAction.PUT,source.document_id if source else uuid4().hex,
            source.revision if source else None,TextFormat.DIRECT,self.body.toPlainText(),self.title.text()))

    def _select(self):
        selection=tuple((entry.source.document_id,entry.source.revision) for i,entry in enumerate(self._baseline.items)
            if self.list.item(i).checkState()==Qt.CheckState.Checked)
        self._send(MaterialEditCommand(MaterialEditAction.SELECT,selection=selection))

    def _delete(self):
        if self._current is not None:
            if self._current.format is TextFormat.PPTX:
                asset=self._pptx_asset()
                if asset is not None:self._send(PptxMaterialCommand(PptxMaterialAction.DELETE,asset.asset_id,
                    expected_import_revision=asset.import_revision))
            else:self._send(MaterialEditCommand(MaterialEditAction.DELETE,self._current.document_id,self._current.revision))

    def _pptx_streams(self):
        streams=tuple(s for s,box in (('slide',self.pptx_slide),('notes',self.pptx_notes)) if box.isChecked())
        if not streams:self.message.setText('등록할 PPTX 본문 또는 발표자 노트를 먼저 체크해 주세요.')
        return streams

    def _import_pptx(self):
        if not self.import_pptx_button.isEnabled():return
        streams=self._pptx_streams()
        if not streams:return
        path,_=QFileDialog.getOpenFileName(self,'PPTX 참고자료 추가','','PowerPoint 문서 (*.pptx)')
        if path:self._send(PptxFileImport(uuid4().hex,path,PureWindowsPath(path).name[:120],streams))

    def _replace_pptx(self):
        if not self.replace_pptx_button.isEnabled():return
        asset=self._pptx_asset();streams=self._pptx_streams()
        if asset is None or not streams:return
        path,_=QFileDialog.getOpenFileName(self,'PPTX 원본 전체 교체','','PowerPoint 문서 (*.pptx)')
        if path:self._send(PptxFileImport(asset.asset_id,path,PureWindowsPath(path).name[:120],streams,asset.import_revision))

    def _import(self):
        if not self.import_button.isEnabled():return
        path,_=QFileDialog.getOpenFileName(self,'참고자료 추가','','지원 자료 (*.txt *.md *.docx)')
        if path:self._send(MaterialFileImport(uuid4().hex,path,PureWindowsPath(path).name[:120]))

    def _import_pdf(self):
        if not self.import_pdf_button.isEnabled():return
        path,_=QFileDialog.getOpenFileName(self,'PDF 참고자료 추가','','PDF 문서 (*.pdf)')
        if path and PureWindowsPath(path).suffix.lower()=='.pdf':
            self._send(MaterialFileImport(uuid4().hex,path,PureWindowsPath(path).name[:120]))

    def _replace_pdf(self):
        if not self.replace_pdf_button.isEnabled() or self._current is None:return
        source=self._current
        path,_=QFileDialog.getOpenFileName(self,'PDF 원본 교체','','PDF 문서 (*.pdf)')
        if path and PureWindowsPath(path).suffix.lower()=='.pdf':
            self._send(MaterialFileImport(source.document_id,path,PureWindowsPath(path).name[:120],source.revision))

    def _replace_docx(self):
        if not self.replace_docx_button.isEnabled() or self._current is None:return
        source=self._current
        path,_=QFileDialog.getOpenFileName(self,'DOCX 원본 교체','','Word 문서 (*.docx)')
        if path and PureWindowsPath(path).suffix.lower()=='.docx':
            self._send(MaterialFileImport(source.document_id,path,PureWindowsPath(path).name[:120],source.revision))

    def _release_private(self):
        if self._closed:return
        self._closed=True;self._available=False;self._invalid=True
        self._cancel();self.body.clear();self.title.clear();self.list.clear();self.source_details.clear()
        self._baseline=self._latest=self._current=None;self._pending=None;self._enable()

    def done(self,result):
        self._release_private();super().done(result)

    def closeEvent(self,event):
        self._release_private();event.accept()
