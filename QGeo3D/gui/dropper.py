# -*- coding: utf-8 -*-
"""Drag and drop of mining files.

* 3D window and QGeo 3D panel: every format the plugin reads (wireframes, block models,
  strings, points, drillholes, CSV / Excel tables). Files the plugin doesn't know are passed
  on to Qgis2threejs (it loads glTF models / point clouds dropped on its view).
* QGIS main window / map canvas: QGIS's own drag and drop is left alone. While files QGeo 3D reads
  are dragged over the window, a small "QGeo 3D" box shows in the map's bottom-right corner: drop
  them there to open them in QGeo 3D, anywhere else for QGIS.
Drops are handled after the drop event returns, so Explorer isn't held while a CRS dialog is open.
"""

import os

from qgis.gui import QgsCustomDropHandler
from qgis.PyQt.QtCore import QEvent, QObject, QTimer

MINING = {".tridb", ".dm", ".bmf", ".mdl", ".dtm", ".dhdb", ".str", ".dat", ".omf", ".msh",
          ".mod", ".sus", ".den", ".grd", ".gdb"}   # (.mod / .sus / .den: UBC-GIF inversion models with their
                                                    #  .msh; .grd: binary grids GDAL can't open; .gdb: line databases)
WIREFRAME = {".dxf", ".obj", ".gpkg", ".shp", ".dwg", ".stl", ".ply", ".off"}
GIS = {".tab", ".mif"}                   # MapInfo (shapefiles and GeoPackages above; ArcGIS .gdb folders under MINING)
OPEN3D = {".ts", ".pl", ".vs", ".vo", ".so", ".xyz", ".pts"}      # (several objects a file, picked from a list)
GRIDS = {".asc"}
TABLES = {".csv", ".txt", ".tsv", ".xlsx", ".xlsm", ".xls", ".ods"}
CLOUDS = {".las", ".laz"}                # 3D window / panel only: QGIS opens them itself on the map
ALL = MINING | WIREFRAME | TABLES | CLOUDS | OPEN3D | GRIDS | GIS


def ext(p):
    return os.path.splitext(p.rstrip("/\\"))[1].lower()      # (a dropped .gdb folder may end in a separator)


def is_micromine(path):
    """A Micromine data file: the extended-file banner, or a header with its field count (... VARIABLES)."""
    try:
        with open(path, "rb") as f:
            head = f.read(4096)
    except OSError:
        return False
    return head.startswith(b"THIS IS MICROMINE EXTENDED DATA FILE!") or b"VARIABLES\r\n" in head


def _paths(mime):
    if not mime.hasUrls():
        return []
    return [u.toLocalFile().rstrip("/\\") or u.toLocalFile() for u in mime.urls() if u.isLocalFile() and u.toLocalFile()]


class DropFilter(QObject):
    """Event filter for the 3D view and the panel. on_unknown(urls): files we don't read (3D view only)."""

    def __init__(self, dock, on_unknown=None, parent=None):
        super().__init__(parent or dock)
        self.dock = dock
        self.on_unknown = on_unknown

    def eventFilter(self, obj, ev):
        t = ev.type()
        if t in (QEvent.Type.DragEnter, QEvent.Type.DragMove):
            ps = _paths(ev.mimeData())
            if any(ext(p) in ALL for p in ps):
                ev.acceptProposedAction()
                return True
            return False
        if t == QEvent.Type.Drop:
            ps = _paths(ev.mimeData())
            ours = [p for p in ps if ext(p) in ALL]
            if not ours:
                return False
            ev.acceptProposedAction()
            others = [u for u in ev.mimeData().urls() if not (u.isLocalFile() and ext(u.toLocalFile()) in ALL)]
            if others and self.on_unknown is not None:
                QTimer.singleShot(0, lambda urls=list(others): self.on_unknown(urls))
            QTimer.singleShot(0, lambda: self.dock.openDropped(ours))
            return True
        return False


class MiningDropHandler(QgsCustomDropHandler):
    """QGIS main window / canvas: mining formats QGIS can't open itself."""

    def __init__(self, dock):
        super().__init__()
        self.dock = dock

    def customUriProviderKey(self):
        return "qgeo3d"

    def handleFileDrop(self, file):
        e = ext(file)
        if e not in MINING and e not in (OPEN3D - {".xyz"}) | {".stl", ".ply", ".off"}:
            return False                         # (.xyz: QGIS reads gridded XYZ itself)
        if e == ".dat" and not is_micromine(file):
            return False
        if e == ".gdb" and not os.path.isfile(file):
            return False                         # a file geodatabase (a folder): QGIS opens it itself
        if e == ".grd":
            from ..core.grdfile import is_grd
            if not is_grd(file):
                return False                     # Surfer etc.: QGIS opens them itself
        QTimer.singleShot(0, lambda: self.dock.openDropped([file]))
        return True


class ViewDropCatcher(QObject):
    """Qgis2threejs 3.x draws the 3D view in another process and doesn't pass drops on to QGIS
    (its view app has '# TODO: fileDropped'). While files are dragged over any part of the 3D
    window (toolbar, panels, status bar) a see-through catcher is laid over the view; dropping on
    it hands the files to on_drop(urls)."""

    def __init__(self, window, view_widget, on_drop):
        super().__init__(window)
        from qgis.PyQt.QtWidgets import QApplication
        self.w, self.view, self.on_drop = window, view_widget, on_drop
        self.overlay = None
        QApplication.instance().installEventFilter(self)
        # A drag that comes straight from Explorer onto the view never reaches QGIS: the view is another
        # process's window, so Windows sends the drag there. On Windows the mouse is watched instead: the left
        # button pressed outside the view and still held when the pointer is over it is a drag from elsewhere -
        # the catcher is laid over the view, and Windows then hands the drag to it.
        self._btn = None                 # where the left button went down: "in" / "out" / None (up)
        self._key = None
        self._pressWin = None            # (window, rectangle) the button went down on, outside the view
        self._poll = None
        if os.name == "nt":
            try:
                import ctypes
                self._key = ctypes.windll.user32.GetAsyncKeyState
                self._poll = QTimer(self)
                self._poll.setInterval(80)
                self._poll.timeout.connect(self._watchMouse)
                self._poll.start()
            except Exception:            # nosec B110 - without it, drops still work over the panels
                self._poll = None

    def _overView(self, pos):
        from qgis.PyQt.QtCore import QPoint, QRect
        v = self.view
        if v is None or not v.isVisible() or not self.w.isVisible() or self.w.isMinimized():
            return False
        return QRect(v.mapToGlobal(QPoint(0, 0)), v.size()).contains(pos)

    def _watchMouse(self):
        from qgis.PyQt.QtGui import QCursor
        try:
            down = bool(self._key(0x01) & 0x8000)
            pos = QCursor.pos()
            over = self._overView(pos)
        except Exception:                # window gone
            if self._poll is not None:
                self._poll.stop()
            return
        if not down:
            if self._btn is not None and self.overlay is not None and self.overlay.isVisible():
                QTimer.singleShot(400, self.hide)     # a drop on it hides it itself; anything else: hide
            self._btn = None
            return
        if self._btn is None:            # pressed just now: rotating / picking in the view, or a drag elsewhere
            self._btn = "in" if over else "out"
            try:
                self._pressWin = self._winRect(pos) if self._btn == "out" else None
            except Exception:
                self._pressWin = None
            return
        if self._btn != "out":
            return
        shown = self.overlay is not None and self.overlay.isVisible()
        if not over:                     # the drag went off the view again (back to Explorer ...): out of the way
            if shown:
                self.hide()
            return
        if shown or self._ownWindow():   # (a drag that started in QGIS itself: Qt's own drag events cover it)
            return
        if self._moving():               # a window being moved over the view (a Save As dialog ...)
            return
        self.show()

    def _ownWindow(self):
        """The button went down on one of QGIS's own windows. (Asked of Windows, not of Qt: after a drag from
        another program has crossed a QGIS window, Qt still thinks the button is held - it never saw it let go -
        and the next drag from Explorer would be taken for one inside QGIS and get no drop box.)"""
        try:
            import ctypes
            from ctypes import wintypes
            h = self._pressWin[0] if self._pressWin else None
            if not h:
                return False
            pid = wintypes.DWORD()
            u = ctypes.windll.user32
            u.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
            u.GetWindowThreadProcessId(h, ctypes.byref(pid))
            return pid.value == os.getpid()
        except Exception:                # can't tell: treat it as a drag from elsewhere
            return False

    def _winRect(self, pos=None):
        """(window, its rectangle) - the top-level window under the pointer (pos), or the one recorded."""
        import ctypes
        from ctypes import wintypes
        u = ctypes.windll.user32
        if pos is not None:
            u.WindowFromPoint.restype = wintypes.HWND
            u.WindowFromPoint.argtypes = [wintypes.POINT]
            u.GetAncestor.restype = wintypes.HWND
            u.GetAncestor.argtypes = [wintypes.HWND, ctypes.c_uint]
            r = self.view.devicePixelRatioF() if hasattr(self.view, "devicePixelRatioF") else 1.0
            h = u.WindowFromPoint(wintypes.POINT(int(pos.x() * r), int(pos.y() * r)))
            h = u.GetAncestor(h, 2) if h else None          # GA_ROOT
        else:
            h = self._pressWin[0] if self._pressWin else None
        if not h:
            return None
        rc = wintypes.RECT()
        u.GetWindowRect.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.RECT)]
        u.GetWindowRect(h, ctypes.byref(rc))
        return h, (rc.left, rc.top, rc.right, rc.bottom)

    def _moving(self):
        """The window the button went down on has moved since: it is being dragged by its title bar, not a file."""
        try:
            now = self._winRect()
            return bool(self._pressWin and now and now[1] != self._pressWin[1])
        except Exception:                # can't tell: as before
            return False

    def remove(self):
        from qgis.PyQt.QtWidgets import QApplication
        if self._poll is not None:
            try:
                self._poll.stop()
            except RuntimeError:
                pass
        try:
            QApplication.instance().removeEventFilter(self)
        except RuntimeError:
            pass
        if self.overlay is not None:
            try:
                self.overlay.deleteLater()
            except RuntimeError:
                pass
            self.overlay = None

    def _make(self):
        from qgis.PyQt.QtCore import Qt
        from qgis.PyQt.QtWidgets import QLabel
        o = _Catcher(self)
        o.setParent(self.w, Qt.WindowType.Tool | Qt.WindowType.FramelessWindowHint)
        o.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        o.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating, True)
        o.setAcceptDrops(True)
        lab = QLabel("Drop here to add to the 3D view", o)
        lab.setAlignment(Qt.AlignmentFlag.AlignCenter)
        lab.setStyleSheet("background: rgba(30, 90, 160, 60); border: 3px dashed rgba(30, 90, 160, 200);"
                          "color: #10305a; font-size: 16pt; font-weight: bold;")
        o.label = lab
        self.overlay = o
        return o

    def show(self):
        from qgis.PyQt.QtCore import QPoint, QRect
        try:
            v = self.view
            if v is None or not v.isVisible():
                return
            r = QRect(v.mapToGlobal(QPoint(0, 0)), v.size())
        except RuntimeError:
            return
        o = self.overlay or self._make()
        o.setGeometry(r)
        o.label.setGeometry(0, 0, r.width(), r.height())
        o.show()
        o.raise_()

    def hide(self):
        if self.overlay is not None:
            try:
                if self.overlay.isVisible():
                    self.overlay.hide()
                    for w in (self.view, self.w):        # no strip of the dashed box left on screen
                        if w is not None:
                            w.update()
            except RuntimeError:
                self.overlay = None

    def eventFilter(self, obj, ev):
        if ev.type() != QEvent.Type.DragEnter:
            return False
        try:
            if obj is self.overlay or not hasattr(obj, "window") or obj.window() is not self.w:
                return False
        except RuntimeError:
            return False
        if any(_paths(ev.mimeData())):
            self.show()
        return False


try:
    from qgis.PyQt.QtWidgets import QWidget as _QW
except ImportError:          # pragma: no cover
    _QW = object


class _Catcher(_QW):
    def __init__(self, owner):
        super().__init__()
        self.owner = owner

    def dragEnterEvent(self, ev):
        if _paths(ev.mimeData()):
            ev.acceptProposedAction()

    def dragMoveEvent(self, ev):
        ev.acceptProposedAction()

    def dragLeaveEvent(self, ev):
        self.owner.hide()

    def dropEvent(self, ev):
        urls = list(ev.mimeData().urls())
        ev.acceptProposedAction()
        self.owner.hide()
        QTimer.singleShot(0, lambda: self.owner.on_drop(urls))


class CornerDrop(QObject):
    """The small drop box in the map's corner (QGIS main window). Watches drags over QGIS's window without taking
    them; the box shows while files QGeo 3D reads are dragged there, and a drop on it opens them in QGeo 3D."""

    def __init__(self, iface, dock):
        super().__init__(iface.mainWindow())
        from qgis.PyQt.QtWidgets import QApplication
        self.iface, self.dock = iface, dock
        self.box = None
        self._hide = QTimer(self)
        self._hide.setSingleShot(True)
        self._hide.setInterval(350)
        self._hide.timeout.connect(self._hideBox)
        QApplication.instance().installEventFilter(self)

    def stop(self):
        from qgis.PyQt.QtWidgets import QApplication
        QApplication.instance().removeEventFilter(self)
        self._hideBox()
        if self.box is not None:
            self.box.deleteLater()
            self.box = None

    def _ours(self, mime):
        return any(ext(p) in ALL for p in _paths(mime))

    def _makeBox(self):
        from qgis.PyQt.QtCore import Qt
        from qgis.PyQt.QtWidgets import QLabel

        corner = self

        class Box(QLabel):
            def __init__(self, parent):
                super().__init__("⬇  QGeo 3D\ndrop here", parent)
                self.setAcceptDrops(True)
                self.setAlignment(Qt.AlignmentFlag.AlignCenter)
                self.setFixedSize(118, 52)
                self._hot(False)

            def _hot(self, on):
                self.setStyleSheet(
                    "QLabel{border:2px dashed %s;border-radius:8px;background:rgba(%s);color:%s;font-weight:600;}"
                    % (("#1b6fd1", "27,111,209,0.92", "white") if on else ("#1b6fd1", "255,255,255,0.88", "#1b4f8f")))

            def dragEnterEvent(self, ev):
                if corner._ours(ev.mimeData()):
                    ev.acceptProposedAction()
                    corner._hide.stop()
                    self._hot(True)

            def dragMoveEvent(self, ev):
                ev.acceptProposedAction()

            def dragLeaveEvent(self, ev):
                self._hot(False)
                corner._hide.start()

            def dropEvent(self, ev):
                ours = [p for p in _paths(ev.mimeData()) if ext(p) in ALL]
                ev.acceptProposedAction()
                corner._hideBox()
                if ours:
                    QTimer.singleShot(0, lambda: corner.dock.openDropped(ours))

        return Box(self.iface.mapCanvas())

    def _showBox(self):
        c = self.iface.mapCanvas()
        if c is None or not c.isVisible():
            return
        if self.box is None:
            self.box = self._makeBox()
        b = self.box
        b._hot(False)
        b.move(c.width() - b.width() - 14, c.height() - b.height() - 14)
        b.show()
        b.raise_()

    def _hideBox(self):
        self._hide.stop()
        if self.box is not None:
            self.box.hide()

    def eventFilter(self, obj, ev):
        t = ev.type()
        if t in (QEvent.Type.DragEnter, QEvent.Type.DragMove, QEvent.Type.DragLeave, QEvent.Type.Drop):
            try:
                w = obj.window() if hasattr(obj, "window") else None
            except RuntimeError:
                w = None
            if w is not None and w is self.iface.mainWindow() and obj is not self.box:
                if t == QEvent.Type.Drop:
                    self._hideBox()
                elif t == QEvent.Type.DragLeave:
                    self._hide.start()
                elif self._ours(ev.mimeData()):
                    self._hide.stop()
                    if self.box is None or not self.box.isVisible():
                        self._showBox()
        return False                     # QGIS handles every drag as it always has
