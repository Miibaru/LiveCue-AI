"""Plain-text local mobile controls. QR/secret pixels never leave the UI memory."""
from datetime import datetime
import threading
from PySide6.QtCore import QObject,Signal,Qt,QTimer
from PySide6.QtGui import QImage,QPixmap,QPainter,QColor
from PySide6.QtWidgets import QDialog,QVBoxLayout,QHBoxLayout,QLabel,QComboBox,QSpinBox,QPushButton,QMessageBox,QListWidget
from backend.livecue.security.lan_policy import LANConfig,network_interfaces

MESSAGES={
    'private_network_profile_required':'개인(Private) 네트워크만 사용할 수 있어요 · Wi-Fi 프로필과 방화벽 Private·LocalSubnet 규칙을 직접 확인해 주세요',
    'network_query_failed':'네트워크를 조회하지 못했어요 · LAN 연결을 열지 않았어요',
    'lan_port_unavailable':'포트를 사용할 수 없어요 · 다른 포트로 자동 변경하지 않아요',
    'pause_pc_input_first':'PC 마이크 듣기를 멈춘 뒤 모바일 연결을 켜 주세요',
    'network_profile_or_address_changed':'프로필이나 IP가 바뀌어 연결을 닫았어요 · 설정 확인 후 다시 페어링해 주세요',
    'mobile_cleanup_unconfirmed':'모바일 연결 종료를 확인하지 못했어요',
}

def label(text=''):
    widget=QLabel(text);widget.setTextFormat(Qt.TextFormat.PlainText);widget.setWordWrap(True);return widget

class PairingQRDialog(QDialog):
    def __init__(self,mode,parent=None):
        super().__init__(parent);self.mode=mode;self.setWindowTitle('휴대폰 연결 · 확인 숫자를 비교해 주세요')
        self.inbox=mode.pairing;payload,number=mode.open_pairing()
        import segno
        qr=segno.make(payload,micro=False);matrix=tuple(qr.matrix);scale=5;border=4;size=(len(matrix)+2*border)*scale
        image=QImage(size,size,QImage.Format.Format_RGB32);image.fill(QColor('white'))
        painter=QPainter(image);painter.setPen(Qt.PenStyle.NoPen);painter.setBrush(QColor('black'))
        for y,row in enumerate(matrix):
            for x,dark in enumerate(row):
                if dark:painter.drawRect((x+border)*scale,(y+border)*scale,scale,scale)
        painter.end()
        box=QVBoxLayout(self);self.picture=QLabel();self.picture.setPixmap(QPixmap.fromImage(image));self.picture.setContextMenuPolicy(Qt.ContextMenuPolicy.NoContextMenu)
        self.number=label(number);self.number.setStyleSheet('font-size:24px;font-weight:600');self.remaining=label()
        box.addWidget(self.picture);box.addWidget(self.number);box.addWidget(self.remaining)
        self.cancel=QPushButton('취소');self.cancel.clicked.connect(self.reject);box.addWidget(self.cancel)
        self.timer=QTimer(self);self.timer.setInterval(250);self.timer.timeout.connect(self.tick);self.timer.start();self.tick()
    def tick(self):
        if self.inbox.has_exchange():self.accept();return
        remaining=self.inbox.remaining()
        self.remaining.setText(f'남은 시간 {remaining}초 · 모르는 기기의 요청은 거부해 주세요')
        if not remaining:
            self.picture.setPixmap(QPixmap());self.number.clear()
            if self.inbox.pending() is None:self.reject()
            else:self.remaining.setText('QR 시간이 끝났어요 · 받은 요청의 승인 대기 시간은 따로 적용해요')
    def done(self,result):
        self.timer.stop();self.picture.setPixmap(QPixmap());self.number.clear();self.remaining.clear()
        if not self.inbox.has_exchange():self.inbox.cancel()
        super().done(result)
    def closeEvent(self,event):self.done(0);event.accept()

class InventorySignals(QObject):loaded=Signal(object)

class MobileSettingsDialog(QDialog):
    def __init__(self,mode,parent=None,*,interfaces=network_interfaces):
        super().__init__(parent);self.mode=mode;self.setWindowTitle('모바일 연결 설정');self.setModal(False)
        self.qr=None;self.approval=None;self._pending_id=None;self._closed=False
        box=QVBoxLayout(self);box.addWidget(label('입력은 PC 마이크와 휴대폰 중 하나만 사용해요 · 모바일 연결은 기본 꺼짐'))
        self.source=QComboBox();self.source.setAccessibleName('마이크 입력 원천')
        self.source.addItem('PC 마이크 · PC 전사','pc');self.source.addItem('휴대폰 마이크 · PC 전사','phone')
        self.source.setCurrentIndex(1 if getattr(mode,'input_source','pc')=='phone' else 0);box.addWidget(self.source)
        self.address=QComboBox();self.address.setAccessibleName('LAN 인터페이스');box.addWidget(self.address)
        self.port=QSpinBox();self.port.setRange(1,65535);self.port.setValue(48765);self.port.setPrefix('포트 ');box.addWidget(self.port)
        self.notice=label('네트워크 확인 중');box.addWidget(self.notice)
        row=QHBoxLayout();self.enable=QPushButton('모바일 연결 켜기');self.disable=QPushButton('모바일 연결 끄기')
        self.enable.clicked.connect(self.enable_mobile);self.disable.clicked.connect(mode.stop);row.addWidget(self.enable);row.addWidget(self.disable);box.addLayout(row)
        self.pair=QPushButton('휴대폰 연결');self.pair.clicked.connect(self.open_qr);box.addWidget(self.pair)
        self.devices=QListWidget();box.addWidget(self.devices);self.revoke=QPushButton('선택 기기 철회');self.revoke.clicked.connect(self.revoke_selected);box.addWidget(self.revoke)
        self.close_button=QPushButton('닫기');self.close_button.clicked.connect(self.reject);box.addWidget(self.close_button)
        self.signals=InventorySignals(self);self.signals.loaded.connect(self.inventory_loaded)
        def query():
            try:rows=interfaces()
            except Exception:rows=()
            try:self.signals.loaded.emit(rows)
            except RuntimeError:pass
        self._inventory=threading.Thread(target=query,name='mobile-network-inventory',daemon=True);self._inventory.start()
        self.timer=QTimer(self);self.timer.setInterval(100);self.timer.timeout.connect(self.refresh);self.timer.start();self.refresh()
    def inventory_loaded(self,rows):
        if self._closed:return
        self.address.clear()
        for row in rows:self.address.addItem(f'{row.alias} · {row.address} · {row.profile}',row)
        if not rows:self.notice.setText('사설 IPv4를 찾지 못했어요 · Wi-Fi와 Private 프로필을 확인해 주세요')
        self.refresh()
    def enable_mobile(self):
        selected=self.address.currentData()
        if selected is None:return
        if selected.profile!='Private':self.notice.setText(MESSAGES['private_network_profile_required']);return
        answer=QMessageBox.question(self,'모바일 연결 확인',
            f'{selected.address}:{self.port.value()}에 연결을 열까요?\n같은 사설 네트워크에서만 사용하고, 모르는 기기는 승인하지 마세요.\nIP가 바뀌면 인증서를 다시 만들고 기존 페어링은 무효가 돼요.',
            QMessageBox.StandardButton.Yes|QMessageBox.StandardButton.No,QMessageBox.StandardButton.No)
        if answer!=QMessageBox.StandardButton.Yes:return
        try:
            if hasattr(self.mode,'set_input_source'):self.mode.set_input_source(self.source.currentData())
            self.mode.start(LANConfig(selected.address,selected.index,self.port.value(),enabled=True,user_confirmed=True))
        except Exception:self.notice.setText('모바일 연결을 시작하지 못했어요 · 입력과 설정을 확인해 주세요')
    def open_qr(self):
        if self.qr is not None and self.qr.isVisible():self.qr.raise_();return
        inbox=self.mode.pairing
        devices=inbox.devices() if inbox else ()
        if devices:
            answer=QMessageBox.question(self,'휴대폰 다시 연결','기존 휴대폰 연결을 끊고 새로 연결할까요?',QMessageBox.StandardButton.Yes|QMessageBox.StandardButton.No,QMessageBox.StandardButton.No)
            if answer!=QMessageBox.StandardButton.Yes:return
            for device in devices:inbox.revoke(device.device_id)
        try:self.qr=PairingQRDialog(self.mode,self);self.qr.show()
        except Exception:self.notice.setText('페어링 창을 열지 못했어요 · 기존 기기를 철회하거나 연결 상태를 확인해 주세요')
    def approval_dialog(self,view):
        dialog=QMessageBox(self);dialog.setWindowTitle('기기 연결 승인');dialog.setTextFormat(Qt.TextFormat.PlainText)
        dialog.setText('기기 이름(기기가 보낸 비신뢰 텍스트): '+view.name+'\n기기 ID: '+view.device_id[:8]+
            '\n요청 시각: '+datetime.fromtimestamp(view.requested_at).strftime('%H:%M:%S')+'\n확인 숫자: '+view.number+'\n방금 내가 스캔한 휴대폰이 맞을 때만 승인해 주세요 · 확인 숫자만으로 요청자를 구별할 수 없어요')
        dialog.setStandardButtons(QMessageBox.StandardButton.Yes|QMessageBox.StandardButton.No)
        dialog.button(QMessageBox.StandardButton.Yes).setText('승인');dialog.button(QMessageBox.StandardButton.No).setText('거부')
        dialog.setDefaultButton(QMessageBox.StandardButton.No);dialog.setEscapeButton(QMessageBox.StandardButton.No)
        def decide(result):
            inbox=self.mode.pairing
            if inbox is not None:
                try:inbox.decide(view.request_id,result==QMessageBox.StandardButton.Yes)
                except Exception:pass
        dialog.finished.connect(decide);return dialog
    def refresh(self):
        if self._closed:return
        v=self.mode.view();active=v.phase=='enabled';busy=v.phase=='preparing'
        self.enable.setEnabled(not active and not busy and v.cleanup and self.address.count()>0)
        self.disable.setEnabled(active or busy);self.pair.setEnabled(active)
        self.address.setEnabled(not active and not busy);self.port.setEnabled(not active and not busy)
        self.source.setEnabled(not active and not busy)
        if v.error:self.notice.setText(MESSAGES.get(v.error,'모바일 연결을 준비하지 못했어요 · 인증서와 설정을 확인해 주세요'))
        elif active or busy:
            gaps=getattr(self.mode,'audio_diagnostics',lambda:{})().get('gaps',0)
            self.notice.setText(v.notice+(f' · 오디오 끊김 {gaps}회' if active else ''))
        inbox=self.mode.pairing;rows=inbox.devices() if inbox else ()
        ids=tuple(row.device_id for row in rows)
        if ids!=getattr(self,'_device_ids',None):
            self._device_ids=ids;self.devices.clear()
            for row in rows:self.devices.addItem(row.name+' · '+row.device_id[:8])
        self.revoke.setEnabled(bool(rows))
        view=inbox.pending() if inbox else None
        if inbox is not None and inbox.has_exchange() and self.qr is not None and self.qr.isVisible():self.qr.accept()
        if view is not None and self._pending_id!=view.request_id:
            self._pending_id=view.request_id;self.approval=self.approval_dialog(view);self.approval.show()
        elif view is None and self.approval is not None and self.approval.isVisible():self.approval.reject()
    def revoke_selected(self):
        inbox=self.mode.pairing;index=self.devices.currentRow()
        if inbox is not None and 0<=index<len(self._device_ids):inbox.revoke(self._device_ids[index]);self.refresh()
    def done(self,result):
        self._closed=True;self.timer.stop()
        if self.qr is not None:self.qr.reject()
        if self.approval is not None:self.approval.reject()
        super().done(result)
