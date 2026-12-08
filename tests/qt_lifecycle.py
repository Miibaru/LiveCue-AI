"""Retain QApplication and destroy test dialogs on the GUI thread explicitly."""
import gc
from PySide6.QtCore import QCoreApplication,QEvent,QThread,QTimer
from PySide6.QtWidgets import QApplication

_application=None
def application():
    global _application
    _application=QApplication.instance() or QApplication([])
    return _application

def dispose_dialog(dialog):
    app=application()
    if QThread.currentThread()!=app.thread():raise AssertionError('qt_cleanup_requires_gui_thread')
    inventory=getattr(dialog,'_inventory',None)
    if inventory is not None:
        inventory.join(2)
        if inventory.is_alive():raise AssertionError('test_inventory_thread_still_running')
    for timer in dialog.findChildren(QTimer):
        timer.stop()
        try:timer.timeout.disconnect()
        except RuntimeError:pass
    dialog.reject();dialog.deleteLater()
    QCoreApplication.sendPostedEvents(None,QEvent.Type.DeferredDelete)
    from shiboken6 import isValid
    if isValid(dialog):raise AssertionError('qt_dialog_deletion_not_completed')
    gc.collect()  # Collect signal cycles here, never on a later STT worker.
