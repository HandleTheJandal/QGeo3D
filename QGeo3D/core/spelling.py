# -*- coding: utf-8 -*-
"""Spelling that follows the project's units: 'colour' in metre projects, 'color' in feet (US) projects.

Applied to QGeo 3D's own windows as they are shown (menus, dialogs, the 3D window's toolbar) and to the panel when
the project CRS changes. Only text people read is changed (labels, buttons, menu items, tooltips, titles, list and
table headers); a widget's original text is kept so switching back to metres restores it.
"""
import re

from qgis.PyQt.QtCore import QEvent, QObject
from qgis.PyQt.QtWidgets import (QAbstractButton, QApplication, QComboBox, QGroupBox, QLabel,
                                 QTableWidget, QTabWidget, QTreeWidget, QWidget)

_SHOW = getattr(getattr(QEvent, "Type", QEvent), "Show", None) or QEvent.Show
_US = [(re.compile(r"\b([Cc])olour"), r"\1olor"), (re.compile(r"\bCOLOUR"), "COLOR")]


def american():
    from .units import unit
    return unit() == "ft"


def spell(text, us=None):
    """text in the spelling of the project (us: force)."""
    if not text or not isinstance(text, str):
        return text
    if us is None:
        us = american()
    if not us:
        return text
    for rx, rep in _US:
        text = rx.sub(rep, text)
    return text


def _fix(obj, key, get, put, us):
    """Respell one text of obj, remembering the original (re-taken when the text was changed since)."""
    try:
        cur = get()
    except Exception:
        return
    if not isinstance(cur, str):
        return
    memo = obj.property("_qgeoSp_" + key)
    if not us and memo is None:                  # metres, never respelled: nothing to put back
        return
    orig = memo[0] if isinstance(memo, (list, tuple)) and len(memo) == 2 and memo[1] == cur else cur
    new = spell(orig, us)
    if new != cur:
        put(new)
    obj.setProperty("_qgeoSp_" + key, [orig, new])


def _action(a, us):
    _fix(a, "t", a.text, a.setText, us)
    _fix(a, "tt", a.toolTip, a.setToolTip, us)
    m = a.menu()
    if m is not None:
        respell(m, us)


def respell(root, us=None):
    """Every readable text of root and its children, in the project's spelling."""
    if root is None:
        return
    if us is None:
        us = american()
    widgets = [root] + root.findChildren(QWidget)
    for w in widgets:
        try:
            _fix(w, "tip", w.toolTip, w.setToolTip, us)
            if w.isWindow():
                _fix(w, "win", w.windowTitle, w.setWindowTitle, us)
            if isinstance(w, (QLabel, QAbstractButton)):
                _fix(w, "txt", w.text, w.setText, us)
            elif isinstance(w, QGroupBox):
                _fix(w, "ttl", w.title, w.setTitle, us)
            elif isinstance(w, QComboBox):
                for i in range(w.count()):
                    _fix(w, f"i{i}", lambda i=i: w.itemText(i), lambda t, i=i: w.setItemText(i, t), us)
            elif isinstance(w, QTabWidget):
                for i in range(w.count()):
                    _fix(w, f"tab{i}", lambda i=i: w.tabText(i), lambda t, i=i: w.setTabText(i, t), us)
            elif isinstance(w, QTableWidget):
                for i in range(w.columnCount()):
                    it = w.horizontalHeaderItem(i)
                    if it is not None:
                        _fix(w, f"h{i}", it.text, it.setText, us)
            elif isinstance(w, QTreeWidget):
                it = w.headerItem()
                for i in range(w.columnCount()):
                    _fix(w, f"h{i}", lambda i=i: it.text(i), lambda t, i=i: it.setText(i, t), us)
            for a in w.actions():
                _action(a, us)
        except RuntimeError:                     # deleted on the C++ side meanwhile
            continue


def _ours(w):
    """A window of QGeo 3D's own (or shown from it / from the 3D window)."""
    seen = 0
    while w is not None and seen < 40:
        seen += 1
        cls = type(w)
        if cls.__module__.startswith("QGeo3D") or (w.objectName() or "").startswith("QGeo3D") or \
                cls.__name__ == "Q3DWindow":
            return True
        w = w.parentWidget()
    return False


class Speller(QObject):
    """Respells QGeo 3D's menus and dialogs as they open (feet projects; metre projects get their original text)."""

    def __init__(self, parent=None):
        super().__init__(parent)
        QApplication.instance().installEventFilter(self)

    def stop(self):
        try:
            QApplication.instance().removeEventFilter(self)
        except Exception:                              # nosec B110 - app shutting down
            pass

    def eventFilter(self, obj, ev):
        try:
            if ev.type() == _SHOW and isinstance(obj, QWidget) and obj.isWindow() and _ours(obj):
                respell(obj)
        except Exception:                              # nosec B110 - never break a window opening
            pass
        return False
