# -*- coding: utf-8 -*-
"""Typing wins over QGeo 3D's shortcut keys and over the 3D view.

QLineEdit claims plain keys before shortcuts (it accepts the ShortcutOverride event), but spin boxes and
some other inputs don't - so typing "2" or Backspace in the section width box fired the panel's shortcuts
(Backspace = undo, D / E / M / I / U / C / O, S / T). This filter accepts ShortcutOverride for keys a text
input uses whenever such an input has the focus inside the QGeo 3D panel or the Qgis2threejs window; the
key then goes to the input. Ctrl+Z / Ctrl+Y undo and redo the text while typing, as in any text box."""
from qgis.PyQt.QtCore import QEvent, QObject, Qt, QTimer
from qgis.PyQt.QtWidgets import (QAbstractSpinBox, QApplication, QComboBox, QLineEdit, QPlainTextEdit, QTextEdit,
                                 QWidget)

_EDIT_KEYS = {Qt.Key.Key_Backspace, Qt.Key.Key_Delete, Qt.Key.Key_Left, Qt.Key.Key_Right, Qt.Key.Key_Home,
              Qt.Key.Key_End, Qt.Key.Key_Space}


def _log(msg):
    try:
        from ..core.q2thook import log
        log(msg)
    except Exception:                       # nosec B110 - logging must never fail
        return


def _editing(w):
    if isinstance(w, (QLineEdit, QAbstractSpinBox, QTextEdit, QPlainTextEdit)):
        return not (isinstance(w, QLineEdit) and w.isReadOnly())
    return isinstance(w, QComboBox) and w.isEditable()


class TypingGuard(QObject):

    def __init__(self, roots_func):
        """roots_func() -> the widgets whose inputs are guarded (QGeo 3D panel, 3D window)."""
        super().__init__()
        self._roots = roots_func

    def install(self):
        QApplication.instance().installEventFilter(self)

    def remove(self):
        app = QApplication.instance()
        if app is not None:
            app.removeEventFilter(self)

    def _ours(self, w):
        for r in self._roots():
            try:
                if r is not None and (r is w or r.isAncestorOf(w)):
                    return True
            except RuntimeError:
                continue
        return False

    def _takeKeyboard(self, w):
        """Qgis2threejs 3.x shows the 3D view as a window of another process inside the 3D window. After a
        click in the view, Windows keeps sending the keyboard there even when an input of ours is clicked
        (Qt moves its own focus only): typing went to the 3D view (Backspace = undo). Give the keyboard
        back to our window, then focus the input."""
        import sys
        try:
            win = w.window()
            if sys.platform == "win32":
                import ctypes
                ctypes.windll.user32.SetFocus(int(win.winId()))
            win.activateWindow()
            w.setFocus(Qt.FocusReason.MouseFocusReason)
        except Exception as e:
            _log(f"Typing guard: {e}")

    def eventFilter(self, obj, ev):
        t = ev.type()
        if t == QEvent.Type.MouseButtonPress:
            try:
                w = obj if isinstance(obj, QWidget) else None
                tgt = None
                while w is not None:                  # the input clicked (or its line edit)
                    if _editing(w):
                        tgt = w
                        break
                    w = w.parentWidget()
                if tgt is not None and self._ours(tgt):
                    QTimer.singleShot(0, lambda tg=tgt: self._takeKeyboard(tg))
            except Exception as e:
                _log(f"Typing guard: {e}")
            return False
        if t != QEvent.Type.ShortcutOverride:
            return False
        try:
            w = QApplication.focusWidget()
            if w is None or obj is not w and not (hasattr(obj, "isAncestorOf") and obj.isAncestorOf(w)):
                return False
            if not _editing(w) or not self._ours(w):
                return False
            mods = ev.modifiers() & ~Qt.KeyboardModifier.KeypadModifier
            key = ev.key()
            plain = mods in (Qt.KeyboardModifier.NoModifier, Qt.KeyboardModifier.ShiftModifier)
            undo = mods & Qt.KeyboardModifier.ControlModifier and key in (Qt.Key.Key_Z, Qt.Key.Key_Y)
            if (plain and (ev.text() or key in _EDIT_KEYS)) or undo:
                ev.accept()                  # the input gets the key, not a shortcut
        except Exception:                    # never break QGIS' keyboard
            return False
        return False
