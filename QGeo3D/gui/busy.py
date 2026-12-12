# -*- coding: utf-8 -*-
"""Shows that a command is running, and that it finished - kept simple: the wait cursor and a status-bar
message ("⏳ <command>…", then "✓ <command> - done" / "✗ … - failed") in QGIS and in the 3D window.
Nothing is added to the windows and the event loop is never run from here.

    with plugin.busy("Importing grid"):
        ...                       # an exception marks it failed and goes on up
or plugin.busy.start("…") / plugin.busy.stop(ok) in pairs (nested commands show the outer one)."""
import contextlib

from qgis.PyQt.QtCore import Qt
from qgis.PyQt.QtWidgets import QApplication

DONE_MS = 5000


class Busy:

    def __init__(self, plugin):
        self.plugin = plugin
        self._depth = 0
        self._text = ""

    def _statusBars(self):
        out = []
        with contextlib.suppress(Exception):
            out.append(self.plugin.iface.mainWindow().statusBar())
        with contextlib.suppress(Exception):
            w = self.plugin._q2tAlive()
            if w is not None:
                out.append(w.statusBar())
        return out

    def _show(self, text, ms=0):
        for sb in self._statusBars():
            with contextlib.suppress(RuntimeError):
                sb.showMessage(text, ms)
                sb.repaint()

    def start(self, text="Working"):
        self._depth += 1
        if self._depth > 1:
            return
        self._text = text.rstrip(".…")
        with contextlib.suppress(Exception):
            from ..core import crashlog
            crashlog.note(self._text)
        QApplication.setOverrideCursor(Qt.CursorShape.WaitCursor)
        self._show(f"⏳ {self._text}…")

    def stop(self, ok=True, text=None):
        if self._depth <= 0:
            return
        self._depth -= 1
        if self._depth:
            return
        QApplication.restoreOverrideCursor()
        t = text or self._text
        self._show(f"✓ {t} - done" if ok else f"✗ {t} - failed", DONE_MS)

    @contextlib.contextmanager
    def __call__(self, text="Working"):
        self.start(text)
        ok = False
        try:
            yield self
            ok = True
        finally:
            self.stop(ok)

    def close(self):
        while self._depth > 0:
            self.stop(False)
