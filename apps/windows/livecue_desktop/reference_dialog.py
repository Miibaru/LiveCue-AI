"""Read-only bounded worker publication; no backend/filesystem access."""
from PySide6.QtCore import Qt
from PySide6.QtGui import QTextCursor,QColor
from PySide6.QtWidgets import QDialog,QVBoxLayout,QLabel,QPlainTextEdit,QTextEdit

from backend.livecue.application.material_edit_channel import MaterialReferencePublication
from backend.livecue.application.docx_reference import validate_docx_origin,paragraph_label
from backend.livecue.application.pptx_reference import validate_pptx_origin,pptx_location_label
from backend.livecue.application.pdf_reference import validate_pdf_origin,pdf_location_label


class MaterialReferenceDialog(QDialog):
    def __init__(self,publication,cancel,parent=None):
        super().__init__(parent)
        if type(publication) is not MaterialReferencePublication:raise ValueError('Invalid reference preview')
        p=publication.preview;start=p.quote_start-p.context_start;end=p.quote_end-p.context_start
        if not 0<=start<end<=len(p.text)<=1200 or end-start>400 or p.text[start:end]!=p.quote:
            raise ValueError('Invalid reference preview span')
        self._publication=publication;self._cancel=cancel;self._closed=False
        self.setWindowTitle('자료 근거 원문');self.resize(760,580);layout=QVBoxLayout(self)
        self.heading=QLabel(f'{p.title} · {p.format.value.upper()} · revision {p.revision}')
        self.heading.setTextFormat(Qt.TextFormat.PlainText);self.heading.setWordWrap(True);layout.addWidget(self.heading)
        notice=QLabel('현재 등록 자료에서 확인한 인용과 주변 문맥입니다. 강조된 부분이 질문의 자료 근거입니다.\n'
            '자료·세션·표시할 결과가 바뀌면 이 미리보기를 닫습니다.')
        notice.setTextFormat(Qt.TextFormat.PlainText);notice.setWordWrap(True);layout.addWidget(notice)
        self.body=QPlainTextEdit();self.body.setReadOnly(True);self.body.setPlainText(p.text)
        self.body.setAccessibleName('자료 원문 문맥 · 강조된 인용');layout.addWidget(self.body)
        cursor=self.body.textCursor();cursor.setPosition(len(p.text[:start].encode('utf-16-le'))//2)
        cursor.setPosition(len(p.text[:end].encode('utf-16-le'))//2,QTextCursor.MoveMode.KeepAnchor)
        selected=QTextEdit.ExtraSelection();selected.cursor=cursor;selected.format.setBackground(QColor('#fff3b0'))
        self.body.setExtraSelections([selected]);self.body.setTextCursor(cursor);self.body.ensureCursorVisible()
        self.locations=QPlainTextEdit();self.locations.setReadOnly(True);self.locations.setMaximumHeight(160);layout.addWidget(self.locations)
        if sum(x is not None for x in (p.docx_origin,p.pptx_origin,p.pdf_origin))>1:raise ValueError('Conflicting reference origin')
        if p.pdf_origin is not None:
            origin=validate_pdf_origin(p.pdf_origin,p.quote_start,p.quote_end,p.quote)
            lines=['PDF 원문 위치 · 물리 페이지와 실제 인용 문자 구간']
            lines.extend(pdf_location_label(loc) for loc in origin.locations)
            lines.append('이미지 OCR·인쇄된 페이지 번호·정확한 시각 좌표는 제공하지 않습니다.')
            if 'empty_pages_present' in origin.warnings:lines.append('추출되지 않은 페이지가 있습니다. 원래 페이지 번호를 유지합니다.')
            self.locations.setPlainText('\n'.join(lines))
        elif p.pptx_origin is not None:
            if p.docx_origin is not None:raise ValueError('Conflicting reference origin')
            origin=validate_pptx_origin(p.pptx_origin,p.quote_start,p.quote_end,p.quote,p.document_id)
            lines=['PPTX 원문 위치 · 실제 인용에 포함된 슬라이드/도형/표 위치']
            lines.extend(pptx_location_label(loc,origin.stream) for loc in origin.locations)
            if origin.warnings:lines.append('일부 내용은 생략되거나 PowerPoint의 표시와 다를 수 있습니다.')
            self.locations.setPlainText('\n'.join(lines))
        elif p.docx_origin is not None:
            origin=validate_docx_origin(p.docx_origin,p.quote_start,p.quote_end,p.quote)
            lines=['DOCX 원문 위치 · 페이지 번호가 아닌 문단/표 위치']
            lines.extend(paragraph_label(loc.element_path) for loc in origin.locations)
            if origin.warnings:lines.append('일부 내용은 생략되거나 Word의 표시와 다를 수 있습니다. 자료 미리보기의 추출 안내를 확인하세요.')
            self.locations.setPlainText('\n'.join(lines))
        else:self.locations.setPlainText('텍스트 자료 · 인용 문자 구간 '+str(p.quote_start)+'~'+str(p.quote_end))

    def observe(self,publication):
        if self._closed:return
        if publication is not self._publication:self.close()

    def _release(self):
        if self._closed:return
        self._closed=True;self._publication=None;self.body.clear();self.body.setExtraSelections([])
        self.heading.clear();self.locations.clear();self._cancel()

    def done(self,result):self._release();super().done(result)
    def closeEvent(self,event):self._release();event.accept()
