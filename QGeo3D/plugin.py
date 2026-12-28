# -*- coding: utf-8 -*-
"""QGeo 3D - geological strings & wireframes for the Qgis2threejs 3D view.

Companion plugin: hooks into a running Qgis2threejs exporter window rather than
forking it. Feature 1: wireframes with triangle edges. Feature 2: section slabs.
"""

import contextlib
import os

from qgis.PyQt.QtCore import QEvent, QObject, QSettings, Qt, QTimer
import qgis.utils
try:
    from qgis.PyQt import sip
except ImportError:                     # older PyQt builds
    import sip
from qgis.PyQt.QtWidgets import (QComboBox, QFileDialog, QHBoxLayout, QLabel, QMenu, QToolButton, QVBoxLayout,
                                 QWidget)
from .core.compat import QAction, QActionGroup
from qgis.core import Qgis, QgsProject

from .core import mesh as meshio
from .core.q2thook import Q3DHook, log
from .gui.dock import Q2T4Dock
from .gui.q2ttree import QgisTreeLayout
from .gui.viewertoolbar import ViewerToolbar

MENU = "&QGeo 3D"
SETTINGS_DIR = "/QGeo3D/lastDir"
SETTINGS_DOCK_IN_3D = "/QGeo3D/dockIn3DWindow"
SETTINGS_QGIS_TREE = "/QGeo3D/qgisLayerTree"
SETTINGS_ARRANGE_QUICK = "/QGeo3D/arrangeQuick"     # the 'QGeo 3D' arrangement (on top of the QGIS tree)
SETTINGS_VIEWER_STATE = "/QGeo3D/viewer/state"
SETTINGS_VIEWER_GEOMETRY = "/QGeo3D/viewer/geometry"


def _theme_icon(name):
    from qgis.core import QgsApplication
    return QgsApplication.getThemeIcon(name)


class _CloseFilter(QObject):
    """Calls cb when the watched window is about to close."""

    def __init__(self, cb):
        super().__init__()
        self.cb = cb

    def eventFilter(self, obj, ev):
        if ev.type() == QEvent.Type.Close:
            self.cb()
        return False


def format_stats(s):
    parts = [f"{s['triangles']:,} triangles", f"{s['vertices']:,} vertices"]
    if s.get("closed"):
        from .core import units as U
        parts.append(f"closed, volume {U.vol_text(s['volume'])}")
        if s.get("inside_out"):
            parts.append("normals inward")
    elif "open_edges" in s:
        parts.append(f"OPEN ({s['open_edges']} open edges)")
    if s.get("nonmanifold_edges"):
        parts.append(f"{s['nonmanifold_edges']} non-manifold edges")
    if s.get("inconsistent_edges"):
        parts.append(f"{s['inconsistent_edges']} inconsistently wound edges")
    return ", ".join(parts)


class QGeo3DPlugin:

    def __init__(self, iface):
        self.iface = iface
        self.hook = Q3DHook()
        self.actions = []

    # ------------------------------------------------------------- gui
    def _report(self):
        from .gui.report import show_report
        self._reportDlg = show_report(self, include_error=True)

    @staticmethod
    def _iconPath():
        """The QGeo 3D icon: outlined in gold on a dark QGIS theme, in slate on a light one."""
        from qgis.PyQt.QtWidgets import QApplication
        dark = QApplication.palette().window().color().lightness() < 128
        return os.path.join(os.path.dirname(__file__), "icon_dark.svg" if dark else "icon.svg")

    def initGui(self):
        mw = self.iface.mainWindow()
        try:                                   # hard crashes leave a Python stack in <profile>/QGeo3D/crash.log
            from .core import crashlog
            prev = crashlog.start()
            if prev:
                QTimer.singleShot(3000, lambda: self._lastCrash(prev))
        except Exception as e:
            log(f"Crash log: {e}")
        try:                                   # colour / color: the spelling follows the project's units
            from .core.spelling import Speller
            self.speller = Speller(mw)
        except Exception as e:
            log(f"Spelling: {e}")
        from .gui.busy import Busy
        self.busy = Busy(self)                 # "⏳ working… / ✓ done" while a command runs
        try:                                   # problem reports (QGeo 3D menu, and an offer after a QGeo 3D error)
            from .gui.report import ErrorWatch
            self.errorWatch = ErrorWatch(self)
            self.errorWatch.install()
        except Exception as e:
            self.errorWatch = None
            log(f"Error watch: {e}")
        try:
            from .core.crs import ensure_proj
            if not ensure_proj():
                log("GDAL's PROJ database doesn't match this PROJ version (mixed OSGeo4W install) - "
                    "QGeo 3D works around it, but QGIS itself may fall back to ballpark datum shifts. "
                    "Update the 'proj' and 'proj-data' packages with the OSGeo4W installer.")
        except Exception as e:
            log(f"PROJ check failed: {e}")
        try:
            from .core.crs import proj_db_problem
            msg = proj_db_problem()
            if msg:
                log(msg, Qgis.MessageLevel.Warning)
                QTimer.singleShot(4000, lambda m=msg: self._msg(m, Qgis.MessageLevel.Warning, 0))
        except Exception as e:
            log(f"PROJ database check failed: {e}")
        self.q2tWindow = None
        self.q2tMenu = None
        self.viewerToolbar = None
        self.treeLayout = None
        self._closeFilter = _CloseFilter(self._onQ2TClose)

        def act(text, slot, checkable=False, checked=False):
            a = QAction(text, mw)
            a.setCheckable(checkable)
            if checkable:
                a.setChecked(checked)
                a.toggled.connect(slot)
            else:
                a.triggered.connect(slot)
            self.iface.addPluginToMenu(MENU, a)
            self.actions.append(a)
            return a

        # dock panel (main UI)
        self.dock = None
        self.actPanel = None
        self._dropHandler = None
        self._makeDock()
        self.actions.append(self.actPanel)

        def sep():
            a = QAction(mw)
            a.setSeparator(True)
            self.iface.addPluginToMenu(MENU, a)
            self.actions.append(a)

        sep()
        # Add > : the same list as the panel's Add button (wireframes, Micromine / Datamine / Surpac /
        # OMF files, block models incl. GeoPackage, drillholes, saved wireframes), rebuilt each time
        self.actAdd = QAction(_theme_icon("/mActionAdd.svg"), "Add to 3D view", mw)
        self._addSubMenu = QMenu(mw)
        self._addSubMenu.aboutToShow.connect(self._fillAddMenu)
        self.actAdd.setMenu(self._addSubMenu)
        self.iface.addPluginToMenu(MENU, self.actAdd)
        self.actions.append(self.actAdd)
        self.actExport = act("Export…", lambda: self._ensureDock().exportDialog())
        self.actExport.setIcon(_theme_icon("/mActionFileSaveAs.svg"))
        self.actExport.setToolTip("Wireframes, strings, block models and drillholes to Micromine / Datamine / "
                                  "Surpac / Leapfrog / DXF / OBJ / CSV")
        sep()
        # things that start in QGIS: a section line drawn on the map, how the 3D layer list follows QGIS
        from .gui import panelwidgets as _pw

        def draw_section():
            self._ensureDock().showTab("Section")
            self.dock.bDraw.setChecked(True)
        self.actDrawSection = act("Draw section on the map", draw_section)
        self.actDrawSection.setIcon(_pw.icon("section"))
        self.actDrawSection.setToolTip("Click two points on the QGIS map: the 3D view is cut along that line")

        def draw_section_3d():
            self._ensureDock().showTab("Section")
            self.dock.drawSection3D(True)
        self.actDrawSection3D = act("Draw section in 3D (plan)", draw_section_3d)
        self.actDrawSection3D.setIcon(_pw.icon("section3d"))
        self.actDrawSection3D.setToolTip("The 3D view turns to plan: click two points there and it is cut along "
                                         "that line")

        def submenu(text, icon=None):
            a = QAction(text, mw)
            if icon is not None:
                a.setIcon(icon)
            m = QMenu(mw)
            m.setToolTipsVisible(True)
            a.setMenu(m)
            self.iface.addPluginToMenu(MENU, a)
            self.actions.append(a)
            return a, m
        self.actLink, self._linkMenu = submenu("Link 3D layers to QGIS", _pw.icon("layers"))
        sep()
        self.actSettings, self._settingsMenu = submenu("Settings", _theme_icon("/mActionOptions.svg"))
        self.actProtect = QAction("Protected folders (never written to)…", mw)
        self.actProtect.triggered.connect(self.editProtected)
        from .core import gpu as _gpu
        self.actGpu = QAction("Automatic GPU settings", mw)
        self.actGpu.setCheckable(True)
        self.actGpu.setChecked(QSettings().value(_gpu.KEY_AUTO, True, type=bool))
        self.actGpu.toggled.connect(self._gpuToggled)
        self.actGpu.setToolTip("Use the high-performance graphics card for QGIS (laptops with two GPUs) and set "
                               "the 3D view's drawing resolution for the card it runs on")
        # camera actions: they only mean something in the 3D window, so they are on its menu and toolbar only
        self.viewActions = []
        # (the same names, icons and tooltips as the 3D window's toolbar and its in-view buttons)
        from .gui.viewertoolbar import icon as _tb_icon
        for ic, text, tip, slot in (
                ("recentre", "Recentre", "Fit wireframes and orbit around their centre", lambda: self.hook.recentre()),
                ("/mActionPanToSelected.svg", "Centre on QGIS",
                 "Centre the 3D view on the area of the QGIS map (the view direction is kept)",
                 lambda: self.hook.centreOnMap()),
                ("orbit", "Orbit point", "Click a surface in the 3D view to orbit around it (or double-click anywhere)",
                 self.hook.startOrbitPick)):
            a = QAction(_tb_icon(ic), text, mw)
            a.setToolTip(tip)
            a.triggered.connect(lambda _c=False, f=slot: f())
            self.viewActions.append(a)
        # Help ▸ : questions, problem reports, shortcut keys, guide, about (links only - nothing is sent)
        from .gui import helpmenu as _help
        self.actHelp = QAction(_theme_icon("/mActionHelpContents.svg"), "Help", mw)
        hm = QMenu(mw)
        hm.addAction("Questions and ideas (GitHub Discussions)…", lambda: _help.open_url(_help.DISCUSSIONS))
        self.actReport = hm.addAction("Report a problem…", lambda: self._report())
        hm.addSeparator()
        hm.addAction(_theme_icon("/mActionHelpContents.svg"), "Handbook…", lambda: _help.open_handbook(mw))
        hm.addAction("Shortcut keys…", lambda: setattr(self, "_helpDlg", _help.show_shortcuts(mw)))
        hm.addAction("User guide (README on GitHub)…", lambda: _help.open_url(_help.GUIDE))
        hm.addAction("About QGeo 3D…", lambda: setattr(self, "_helpDlg", _help.show_about(mw)))
        self._helpMenu = hm
        self.actHelp.setMenu(hm)
        self.iface.addPluginToMenu(MENU, self.actHelp)
        self.actions.append(self.actHelp)
        self.hook.gpuWarning.connect(lambda m: self._msg(m, Qgis.MessageLevel.Warning, 15))
        if self.actGpu.isChecked():
            QTimer.singleShot(2000, self._gpuPrefer)

        # one toolbar dropdown
        self.toolButton = QToolButton(mw)
        self.toolButton.setText("QGeo 3D")
        from qgis.PyQt.QtGui import QIcon as _QIcon
        self.icon = _QIcon(self._iconPath())
        self.toolButton.setIcon(self.icon)
        self.toolButton.setIconSize(self.iface.iconSize())     # the toolbar's size (a QToolButton starts at 16)
        with contextlib.suppress(Exception):
            mw.iconSizeChanged.connect(lambda sz: self.toolButton.setIconSize(sz))
        self.toolButton.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonIconOnly)
        self.toolButton.setToolTip("QGeo 3D: open the 3D viewer, or bring it to the front\n(arrow: the QGeo 3D menu)")
        self.toolButton.setPopupMode(QToolButton.ToolButtonPopupMode.MenuButtonPopup)   # click = viewer, arrow = menu
        self.toolButton.clicked.connect(lambda _c=False: self.showViewer())
        m = QMenu(self.toolButton)
        for a in self.actions:
            m.addAction(a)
        self.toolButton.setMenu(m)
        self.toolbarAction = self.iface.addToolBarWidget(self.toolButton)

        # "3D viewer": what a click on the toolbar button does, also first in its menu
        self.actViewer = QAction(self.icon, "3D viewer", mw)
        self.actViewer.setToolTip("Open the 3D viewer, or bring it to the front")
        self.actViewer.triggered.connect(self.showViewer)
        m.insertAction(m.actions()[0] if m.actions() else None, self.actViewer)
        self.iface.addPluginToMenu(MENU, self.actViewer)
        self.iface.removePluginMenu(MENU, self.actHelp)          # Help stays the last item
        self.iface.addPluginToMenu(MENU, self.actHelp)
        # Qgis2threejs keeps its own toolbar button: it opens the 3D window as plain Qgis2threejs (QGeo 3D
        # stays out of it), ours opens it as QGeo 3D. Qgis2threejs may load after us, so look for its button
        # again once QGIS has finished starting
        self._q2tButtonHidden = None
        self._q2tWatched = None
        self._watchQ2TButton()
        with contextlib.suppress(Exception):
            self.iface.initializationCompleted.connect(self._watchQ2TButton)
            self.iface.initializationCompleted.connect(self._hidePanelInQgis)
        QTimer.singleShot(1000, self._q2tPolygonFix)
        try:                                   # typing in a number box beats the panel's shortcut keys
            from .gui.typingguard import TypingGuard
            self.typingGuard = TypingGuard(lambda: [self.dock, self._q2tAlive()])
            self.typingGuard.install()
        except Exception as e:
            self.typingGuard = None
            log(f"Typing guard: {e}")
        QTimer.singleShot(3000, self._watchQ2TButton)
        QTimer.singleShot(3000, self._hidePanelInQgis)

        # menu + panel inside the Qgis2threejs window
        self.actDockIn3D = QAction("Panel inside the 3D window", mw)
        self.actDockIn3D.setCheckable(True)
        self.actDockIn3D.setChecked(QSettings().value(SETTINGS_DOCK_IN_3D, True, type=bool))
        self.actDockIn3D.toggled.connect(self._dockIn3DToggled)
        self.actQgisTree = QAction("3D layer list arranged like the QGIS Layers panel", mw)
        self.actQgisTree.setCheckable(True)
        self.actQgisTree.setChecked(QSettings().value(SETTINGS_QGIS_TREE, True, type=bool))
        self.actQgisTree.toggled.connect(self._qgisTreeToggled)
        from .gui import layersync
        # how the 3D layer list is linked to the QGIS Layers panel: manual / QGIS -> 3D / two-way (QGIS 4)
        self.syncActions = {}
        self.syncGroup = QActionGroup(mw)
        for key, label in layersync.MODES:
            a = QAction(label, mw)
            a.setCheckable(True)
            a.setChecked(layersync.mode() == key)
            a.setEnabled(layersync.supported())
            a.setToolTip(layersync.MODE_TIPS[key] + ". Rasters and point clouds are always ticked in the 3D "
                         "window only.")
            a.triggered.connect(lambda _c=False, k=key: self._setSyncMode(k))
            self.syncGroup.addAction(a)
            self.syncActions[key] = a
        self.objRows = None
        self.quickRows = None
        self.actMatchQgis = QAction("Match 3D to QGIS layers now", mw)
        self.actMatchQgis.setEnabled(layersync.supported())
        self.actMatchQgis.setToolTip("Draw exactly the vector layers that are visible in the QGIS Layers panel")
        self.actMatchQgis.triggered.connect(self._matchQgisNow)
        self.layerSync = None
        try:                                    # read-only imports rebuilt in memory when a project opens; locks
            from .core import lock, readonly
            readonly.install()
            lock.install()
            from .gui.lockicons import EditWatch     # QGIS's edit mode (pencil) on / off -> tools and icons follow
            self.editWatch = EditWatch(lambda lid: self.dock._editModeChanged(lid) if self.dock is not None else None,
                                       lambda lid: self.dock._lockIconsSoon(lid) if self.dock is not None else None)
        except Exception as e:
            log(f"Read-only imports / locks: {e}")
        try:                                    # read-only imports, wireframe looks and 3D settings kept with the project
            from .gui.persist import ProjectState
            self.projectState = ProjectState(self)
        except Exception as e:
            self.projectState = None
            log(f"Project state: {e}")
        # fill the two submenus of the QGeo 3D menu now that their actions exist
        for a in self.syncActions.values():
            self._linkMenu.addAction(a)
        self._linkMenu.addSeparator()
        self._linkMenu.addAction(self.actMatchQgis)
        self.actLink.setEnabled(layersync.supported())
        self.actImport = QAction("Import settings…", mw)
        self.actImport.setToolTip("Where GeoPackages written by imports go, and whether block models write one")
        self.actImport.triggered.connect(lambda _c=False: self._ensureDock().importSettings())
        for a in (self.actDockIn3D, self.actQgisTree, None, self.actImport, self.actGpu, self.actProtect):
            self._settingsMenu.addSeparator() if a is None else self._settingsMenu.addAction(a)
        # QGIS Layers panel right-click: the layer's 3D style / use a raster as the 3D surface
        self._treeActions = []
        if layersync.supported():
            a1 = QAction(_theme_icon("/mActionOptions.svg"), "3D style (QGeo 3D)…", mw)
            a1.triggered.connect(self.layer3DStyle)
            a2 = QAction(_theme_icon("/mIconRaster.svg"), "Show / hide as 3D surface (QGeo 3D)", mw)
            a2.triggered.connect(self.toggle3DSurface)
            try:
                self.iface.addCustomActionForLayerType(a1, "", Qgis.LayerType.Vector, True)
                self.iface.addCustomActionForLayerType(a2, "", Qgis.LayerType.Raster, True)
                self._treeActions = [a1, a2]
            except Exception as e:
                log(f"Layers panel actions: {e}")
        self.treeLayout = None
        self.hook.windowConnected.connect(self._onQ2TWindow)

        # if a Q2T window is already open (e.g. plugin reload or update), re-attach to it
        with contextlib.suppress(Exception):
            w = self.hook.window()
            if w is not None:
                self.hook.inject()
                QTimer.singleShot(0, lambda w=w: self._dressWindow(w))   # menu, panel, title

    def _dressWindow(self, w):
        """Give an open 3D window QGeo 3D's menu, panel, toolbar and title, if it hasn't got them."""
        try:
            if w is None or sip.isdeleted(w) or self.hook.plain or self.hook._closing(w):
                return
            if getattr(self, "q2tWindow", None) is w:      # already dressed
                return
            self._onQ2TWindow(w)
        except Exception as e:
            log(f"Attach to the open 3D window: {e}")

    def _fillAddMenu(self):
        """Plugins / toolbar menu > Add: a fresh copy of the panel's Add menu."""
        m = self._addSubMenu
        m.clear()
        try:
            src = self._ensureDock()._addMenu()
        except Exception as e:
            log(f"Add menu: {e}")
            return
        self._addSrc = src                  # keeps the actions alive while they're listed
        for a in src.actions():
            m.addAction(a)

    # ------------------------------------------------- Qgis2threejs window
    def _makeDock(self):
        """Create the panel (again, if Qt destroyed it), its menu entry and its drop handling."""
        from .gui.dropper import CornerDrop, DropFilter
        old_act = self.actPanel
        self.dock = Q2T4Dock(self)
        # drag and drop: the panel takes every format we read; QGIS's window keeps its own and shows a small
        # QGeo 3D drop box in the map's corner while files we read are dragged over it
        self.dock.setAcceptDrops(True)
        self._dockDrop = DropFilter(self.dock)
        self.dock.installEventFilter(self._dockDrop)
        if self._dropHandler is not None:
            with contextlib.suppress(Exception):
                self._dropHandler.stop()
        self._dropHandler = CornerDrop(self.iface, self.dock)
        self.iface.addDockWidget(Qt.DockWidgetArea.RightDockWidgetArea, self.dock)
        self.dock.hide()                 # never open in the QGIS window unless asked for (menu entry)
        self.actPanel = self.dock.toggleViewAction()
        self.actPanel.triggered.connect(self._panelAsked)
        self.actPanel.setText("QGeo 3D panel")
        self.actPanel.setIcon(_theme_icon("/mDockify.svg"))      # (the cube is the 3D viewer's)
        self.iface.addPluginToMenu(MENU, self.actPanel)
        if old_act is not None:                      # replace the dead entry everywhere it was listed
            self.actions = [self.actPanel if a is old_act else a for a in self.actions]
            with contextlib.suppress(Exception):
                m = self.toolButton.menu()
                m.insertAction(m.actions()[0] if m.actions() else None, self.actPanel)

    def _gpuPrefer(self):
        from .core import gpu
        try:
            changed, msg = gpu.prefer_high_performance()
        except Exception as e:
            log(f"GPU preference not set: {e}")
            return
        if msg:
            log(msg + " (" + ", ".join(changed) + ")")
            self._msg(msg, Qgis.MessageLevel.Info, 12)

    def _gpuToggled(self, on):
        from .core import gpu
        QSettings().setValue(gpu.KEY_AUTO, bool(on))
        try:
            if on:
                self._gpuPrefer()
            else:
                gpu.undo_preferences()
        except Exception as e:
            log(f"GPU settings: {e}")
        if self.hook.window() is not None:
            self.hook.tuneGpu()

    def editProtected(self):
        from .gui.protectdialog import ProtectedFoldersDialog
        ProtectedFoldersDialog(self.iface.mainWindow()).exec()

    def _panelAsked(self, on):
        """The user ticked / unticked the panel entry: only then may it show in the QGIS window."""
        self._panelWanted = bool(on)

    def _hidePanelInQgis(self):
        """QGIS restores dock widgets it saw open last session; keep ours closed in the QGIS
        window unless the user asked for it this session."""
        with contextlib.suppress(Exception):
            if self.dock is None or sip.isdeleted(self.dock):
                return
            if self.dock.parent() is self.iface.mainWindow() and not getattr(self, "_panelWanted", False):
                self.dock.hide()

    def _ensureDock(self):
        """The panel can die with a 3D window it was docked in: rebuild it rather than leave the plugin broken."""
        try:
            alive = self.dock is not None and not sip.isdeleted(self.dock)
        except Exception:
            alive = False
        if not alive:
            log("QGeo 3D panel was destroyed - recreating it")
            self._makeDock()
            self.actions = [a for a in self.actions if not sip.isdeleted(a)]
        return self.dock

    # ------------------------------------------------------------ plain Qgis2threejs / QGeo 3D
    def _watchQ2TButton(self):
        """Qgis2threejs' own button (toolbar, Web menu) opens the 3D window without QGeo 3D."""
        q = qgis.utils.plugins.get("Qgis2threejs")
        a = getattr(q, "action", None) if q is not None else None
        if a is None or a is self._q2tWatched:
            return
        try:
            a.triggered.connect(self._q2tButtonClicked)
            self._q2tWatched = a
        except (TypeError, RuntimeError) as e:
            log(f"Qgis2threejs button: {e}")

    def _unwatchQ2TButton(self):
        a, self._q2tWatched = getattr(self, "_q2tWatched", None), None
        if a is not None:
            with contextlib.suppress(TypeError, RuntimeError):
                a.triggered.disconnect(self._q2tButtonClicked)

    def _q2tButtonClicked(self, *_a):
        """(Runs after Qgis2threejs has opened / raised its window.) Plain Qgis2threejs was asked for: QGeo
        3D leaves the window alone. A window QGeo 3D has already dressed is closed and opened again plain."""
        if getattr(self, "_toPlain", False):
            return
        w = self._q2tAlive()
        self.hook.plain = True
        if w is None or self.hook._closing(w):
            if not getattr(self, "_plainTold", False):
                self._plainTold = True
                self._msg("Opened as plain Qgis2threejs. The QGeo 3D button opens the same view with QGeo 3D's "
                          "layer list, wireframes, block models and strings.", Qgis.MessageLevel.Info, 8)
            return
        q = qgis.utils.plugins.get("Qgis2threejs")
        self._toPlain = True
        try:
            self._dockToQgis()
            w.close()                        # as if the user closed it: QGeo 3D lets go of it
        except Exception as e:
            log(f"Switch to plain Qgis2threejs: {e}")

        tries = {"n": 0}

        def reopen():
            # Qgis2threejs lets go of its window only once Qt has deleted it, which can take a moment
            try:
                if q is not None and getattr(q, "liveExporter", None) is not None and tries["n"] < 40:
                    tries["n"] += 1
                    QTimer.singleShot(300, reopen)
                    return
                if q is not None and getattr(q, "liveExporter", None) is None:
                    q.action.trigger()
            except Exception as e:
                log(f"Switch to plain Qgis2threejs: {e}")
            self._toPlain = False
        QTimer.singleShot(400, reopen)

    def showViewer(self):
        self._ensureDock()
        self.hook.plain = False             # the QGeo 3D button: QGeo 3D's viewer (takes over a plain window)
        try:
            w = self.hook.window(open_if_needed=True)
        except Exception as e:
            self._msg(str(e), Qgis.MessageLevel.Critical, 10)
            return
        if w is None:
            return
        self._dressWindow(w)                # a window opened before QGeo 3D loaded (or was reloaded)
        if w.isMinimized():
            if self.dock is not None and getattr(self.dock, "_3dState", None) is not None:
                self.dock._raise3DWindow()          # restore the state it had before Draw on map
            else:
                # keep maximised/full-screen: Qt keeps those flags alongside Minimized
                w.setWindowState((w.windowState() & ~Qt.WindowState.WindowMinimized) | Qt.WindowState.WindowActive)
        w.show()
        w.raise_()
        w.activateWindow()

    def _orbitControls(self, w):
        """Qgis2threejs 3.x starts with Map controls (left drag pans, right drag rotates) - the
        opposite of 2.x / QGIS 3 (left rotates, right pans). Use Orbit controls unless the user picked
        a scheme in View > Controls, which is remembered (QGeo 3D setting /QGeo3D/controls)."""
        ui = getattr(w, "ui", None)
        if ui is None or not hasattr(ui, "actionOrbitControls") or not hasattr(w.settings, "controls"):
            return                                   # Qgis2threejs 2.x: Orbit already
        s = QSettings()
        if not getattr(w, "_q2t4CtrlHooked", False):
            def picked(action):
                QSettings().setValue("/QGeo3D/controls", "Orbit" if action is ui.actionOrbitControls else "Map")
            with contextlib.suppress(Exception):
                ui.actionGroupControls.triggered.connect(picked)
                w._q2t4CtrlHooked = True
        want = s.value("/QGeo3D/controls", "Orbit") or "Orbit"
        s.setValue("/Qgis2threejs/lastControls", want)      # Qgis2threejs' own default for new scenes
        if w.settings.controls() == want:
            (ui.actionOrbitControls if want == "Orbit" else ui.actionMapControls).setChecked(True)
            return
        w.settings.setControls(want)
        (ui.actionOrbitControls if want == "Orbit" else ui.actionMapControls).setChecked(True)
        try:
            if self.hook.sceneReady():               # already built with the other controls: rebuild
                w.controller.taskManager.addReloadPageTask()
        except Exception as e:
            log(f"Controls: {e}")

    def _foldQ2TMenus(self, w, ours):
        """Qgis2threejs' own menus (File, Scene, View, Window, Help) under one 'Viewer' menu at the left of
        the 3D window's menu bar, so the bar reads: Viewer | QGeo 3D."""
        try:
            if getattr(w, "_qgeoFolded", None):
                return
            bar = w.menuBar()
            olds = [a for a in bar.actions() if a.menu() is not None and a.menu() is not ours and a.isVisible()]
            if not olds:
                return
            vm = QMenu("&Viewer", w)
            vm.setToolTipsVisible(True)
            for a in olds:                  # (a menu's bar entry and its entry in 'Viewer' are one action, so
                bar.removeAction(a)         # it is moved, not hidden: hidden, 'Viewer' would open empty)
                vm.addAction(a)
            bar.insertMenu(ours.menuAction(), vm)
            w._qgeoFolded = (vm, olds)
        except Exception as e:
            log(f"3D window menus: {e}")

    def _unfoldQ2TMenus(self, w):
        folded, w._qgeoFolded = getattr(w, "_qgeoFolded", None), None
        if not folded:
            return
        vm, olds = folded
        with contextlib.suppress(Exception):
            bar = w.menuBar()
            before = getattr(self, "q2tMenu", None)
            before = before.menuAction() if before is not None and not sip.isdeleted(before) and \
                before.menuAction() in bar.actions() else None
            for a in olds:
                vm.removeAction(a)
                a.setVisible(True)
                bar.insertAction(before, a)
            bar.removeAction(vm.menuAction())
            vm.deleteLater()

    def _onQ2TWindow(self, w):
        """A Qgis2threejs window was hooked: give it our menu and (optionally) the panel."""
        self._ensureDock()
        if self.hook._closing(w):
            return                          # never decorate (or dock the panel into) a closing window
        self.q2tWindow = w
        self._orbitControls(w)
        menu = QMenu("QGeo &3D", w)
        for a in self.actions:
            if not sip.isdeleted(a):
                menu.addAction(a)
        vm = QMenu("Camera", menu)                  # before Settings / Help
        for a in self.viewActions:
            vm.addAction(a)
        menu.insertMenu(self.actSettings, vm)
        self.q2tCamMenu = vm
        w.menuBar().addMenu(menu)
        self.q2tMenu = menu
        self._foldQ2TMenus(w, menu)
        w.installEventFilter(self._closeFilter)
        if self.actDockIn3D.isChecked():
            self._dockToQ2T()
        try:
            self.viewerToolbar = ViewerToolbar(self, w)
        except Exception as e:          # fall back to the in-view button bar
            self.viewerToolbar = None
            self.hook.setWebToolbarVisible(True)
            log(f"Could not add the 3D window toolbar: {e}")
        self.treeLayout = QgisTreeLayout(w)
        self._takeLayerList(w)
        self._addArrangeCombo(w)
        if self.actQgisTree.isChecked():
            try:
                self.treeLayout.apply()
            except Exception as e:      # never break the 3D window over a layer-list nicety
                log(f"Could not mirror the QGIS layer tree: {e}")
        try:
            from .gui.blocktree import BlockLayerTree
            self.blockTree = BlockLayerTree(self, w)
            self.blockTree.apply()
        except Exception as e:
            self.blockTree = None
            log(f"Block layers in the 3D layer list: {e}")
        self.objRows = None
        if self._ownsLayerList:
            try:
                from .gui.objrows import ObjectRows
                self.objRows = ObjectRows(self, w)
                self.objRows.apply()
            except Exception as e:
                self.objRows = None
                log(f"QGeo 3D objects in the 3D layer list: {e}")
        self.quickRows = None
        if self._ownsLayerList:
            try:
                from .gui.quicklist import QuickRows
                self.quickRows = QuickRows(self, w)
                if self._arrangeQuick():
                    self.quickRows.apply()
            except Exception as e:
                self.quickRows = None
                log(f"'QGeo 3D' arrangement of the 3D layer list: {e}")
        self._startLayerSync(w)
        try:
            from .gui.cursorfix import CursorFix
            old = getattr(self, "cursorFix", None)
            if old is not None:
                old.detach()
            self.cursorFix = CursorFix(w)
            QTimer.singleShot(2000, self.cursorFix.attach)       # docks / toolbars added after this
        except Exception as e:
            log(f"Cursor fix: {e}")
        self._restoreLayout(w)
        try:                                 # the 3D window carries QGeo 3D's name and icon
            if not hasattr(w, "_qgeoOldTitle"):
                w._qgeoOldTitle, w._qgeoOldIcon = w.windowTitle(), w.windowIcon()
            w.setWindowTitle("QGeo 3D")
            w.setWindowIcon(self.icon)
        except Exception as e:
            log(f"3D window title: {e}")
        if self.hook.sceneReady():          # window was already loaded: add our JS + data now
            self.hook.refresh()
        self._centreWhenBuilt(w)
        QTimer.singleShot(1500, self.dock.autoShowSaved)     # saved wireframes back in the new view
        if getattr(self, "projectState", None) is not None:  # read-only imports and looks kept with the project
            QTimer.singleShot(1800, self.projectState.restore)

    def _centreWhenBuilt(self, w):
        """A 3D window opens centred on the QGIS map: once its layers are built, the orbit point goes to the
        middle of the map area at the height of what is drawn there (Qgis2threejs itself aims at RL 0, far
        below the data in high country). Once per window, and only when the view shows nothing and the user hasn't
        moved it - a view already on the data is left alone (it used to jump several seconds after opening)."""
        state = {"done": False, "tries": 0}

        def later():
            state["tries"] += 1
            if state["tries"] <= 40:                # a big project can take a minute to build
                QTimer.singleShot(1500, centre)

        def centre(*_a):
            if state["done"] or self._q2tAlive() is not w:
                return
            if not self.hook.sceneReady():
                return later()
            try:
                if w.controller.taskManager.isTaskRunning:
                    return later()
            except Exception as e:
                log(f"Centre on the QGIS map: {e}")
            state["done"] = True
            with contextlib.suppress(Exception):
                w.controller.taskManager.allTasksFinalized.disconnect(soon)
            # only a view that shows nothing, and one the user hasn't moved (JS decides)
            self.hook.js("window.Q2T4 && (Q2T4.autoCentreOnMap ? Q2T4.autoCentreOnMap() : Q2T4.centreOnMap(false))")

        def soon(*_a):
            QTimer.singleShot(600, centre)          # after QGeo 3D's own objects are in as well

        try:
            w.controller.taskManager.allTasksFinalized.connect(soon)
        except Exception as e:
            log(f"Centre on the QGIS map: {e}")
        QTimer.singleShot(6000, centre)             # nothing to build / already built

    # ------------------------------------------------------------ 3D follows QGIS
    def _startLayerSync(self, w):
        old = getattr(self, "layerSync", None)
        if old is not None:
            with contextlib.suppress(Exception):
                old.stop()
        self.layerSync = None
        try:
            from .gui import layersync
            bt = getattr(self, "blockTree", None)
            if bt is None:
                return
            self.layerSync = layersync.make(w, bt.setLayerShown,
                                            lambda t: self._msg(t, Qgis.MessageLevel.Info, 12), bt.isLayerShown)
        except Exception as e:
            log(f"3D follows QGIS: {e}")

    # ------------------------------------------------------------ the 3D window's layer list (QGIS 4)
    _ownsLayerList = False

    def _takeLayerList(self, w):
        """QGIS 4: right-click, double-click and the Style button in the 3D window's layer list show QGeo
        3D's menus (gui/layermenu.py, the dock's objectMenu) in place of Qgis2threejs' menu and dialogs."""
        from .gui import layersync
        self._ownsLayerList = False
        if not layersync.supported():
            return
        tv = w.ui.treeView
        try:
            tv.customContextMenuRequested.disconnect()
            tv.customContextMenuRequested.connect(self._layerListMenu)
        except (TypeError, RuntimeError) as e:
            log(f"3D layer list menu: {e}")
            return
        self.treeLayout.menuOwner = self
        self._ownsLayerList = True
        with contextlib.suppress(Exception):
            tv.selectionModel().currentChanged.connect(self._layerListCurrent)
        try:                                    # one list: the panel's own list and drillhole section go
            from .gui.layerlabels import LayerLabels
            if getattr(self, "layerLabels", None) is None:
                self.layerLabels = LayerLabels(self)
            self._ensureDock().setSingleList(True)
            QTimer.singleShot(4000, self.layerLabels.refreshAll)     # labels saved with the project
        except Exception as e:
            log(f"3D layer list: {e}")

    def _layerContext(self, kind, val):
        """(kind, key) for dock.showContext from a row of the 3D layer list, or None."""
        w = self._q2tAlive()
        if w is None:
            return None
        if kind in (None, "none"):
            return (None, None)                  # nothing picked: the layer page's hint, not the Blocks page
        if kind == "layer":
            from .gui.blocktree import bm_name, is_block_layer
            from .gui.hostedpc import is_cloud_layer
            lyr = w.settings.getLayer(val)
            ml = QgsProject.instance().mapLayer(val)
            if ml is not None and is_cloud_layer(ml):
                return ("cloud", val)
            if lyr is None:
                return None
            if ml is not None and is_block_layer(ml):
                bid = "bm:" + bm_name(ml)
                return ("blocks", bid if bid in self.hook.blockModels else None)
            if lyr.type == 0:
                return ("surface", val)
            if lyr.type in (1, 2, 3) and ml is not None:
                return ("vector", val)
            return ("other", lyr.name)
        if kind == "obj":
            if val[0] == "wf":
                return ("wf", val[1])
            if val[0] == "mesh" and val[1] in self.hook.blockModels:
                return ("blocks", val[1])
            if val[0] in ("string", "slayer", "sfile"):
                return ("strings", None)
            if str(val[1]).startswith("drill:"):              # drillholes: colour by, tubes, labels
                return ("drill", str(val[1])[6:])
            return ("other", str(val[1]).split(":", 1)[-1])
        return None

    def _layerListCurrent(self, cur, _prev=None):
        """The row picked in the 3D layer list is the one Export and Coordinate system act on."""
        try:
            kind, val = self._layerListTarget(cur)
            dock = self._ensureDock()
            dock.rowPicked(kind, val)            # a layer whose pencil is on becomes the active layer (edits go there)
            dock.setPickTarget(kind, val)                          # and what Select picks
            if kind == "layer":                 # (QGeo 3D's own rows: the dock's treeSelection)
                dock.selectObject("q2t", val)
            ctx = self._layerContext(kind, val)
            if ctx is not None:
                dock.showContext(*ctx)          # the panel shows what this kind of row can be given
        except Exception as e:
            log(f"3D layer list: {e}")

    def _releaseLayerList(self, w):
        if not self._ownsLayerList:
            return
        self._ownsLayerList = False
        rows = getattr(self, "objRows", None)
        quick = getattr(self, "quickRows", None)
        self.objRows = self.quickRows = None
        tv = w.ui.treeView
        with contextlib.suppress(Exception):
            if quick is not None:
                quick.restore()
        with contextlib.suppress(Exception):
            if rows is not None:
                rows.restore()
        with contextlib.suppress(Exception):
            tv.customContextMenuRequested.disconnect(self._layerListMenu)
            tv.customContextMenuRequested.connect(tv.showContextMenu)
        with contextlib.suppress(Exception):
            tv.selectionModel().currentChanged.disconnect(self._layerListCurrent)
        with contextlib.suppress(Exception):
            self._ensureDock().setSingleList(False)

    def _layerListTarget(self, idx):
        """What a row of the 3D layer list is: ('layer', id) | ('obj', (kind, key)) | ('objgroup', None) |
        ('group', None) | ('none', None)."""
        w = self._q2tAlive()
        if w is None or not idx.isValid():
            return ("none", None)
        tv = w.ui.treeView
        quick = getattr(self, "quickRows", None)
        q = quick.target(idx) if quick is not None and quick.active else None
        if q == "group":
            return ("group", None)
        if q is not None:
            return q                                    # a shortcut: what it stands for
        rows = getattr(self, "objRows", None)
        t = rows.target(idx) if rows is not None else None
        if t == "group":
            return ("objgroup", None)
        if t is not None and t[0] == "qlayer":
            return ("layer", t[1])                      # a QGIS layer nested under its GeoPackage
        if t is not None:
            return ("obj", t)
        depth = tv.indexDepth(idx)
        if depth == 2:                                  # a surface's drape: its layer
            idx, depth = idx.parent(), 1
        if depth == 1:
            lid = tv.model().data(idx, Qt.ItemDataRole.UserRole + 1)
            return ("layer", lid) if isinstance(lid, str) and lid else ("none", None)
        return ("group", None)

    def _multiRemove(self, m, tv, idx):
        """Several rows selected (Ctrl / Shift click): the menu's Remove takes them all out of the 3D view - imported
        objects removed, QGIS layers unticked. Files are never changed."""
        if m is None:
            return
        sel = [i for i in tv.selectionModel().selectedRows(0)] if tv.selectionModel() else []
        if len(sel) < 2 or idx not in sel:
            return
        objs, lids = [], []
        for i in sel:
            k, v = self._layerListTarget(i)
            if k == "obj" and isinstance(v, (tuple, list)) and len(v) == 2:
                if v[0] == "wf":
                    objs.append(("mesh", v[1]))
                elif v[0] in ("mesh", "overlay"):
                    objs.append((v[0], v[1]))
            elif k == "layer" and v:
                lids.append(v)
        objs = [o for o in dict.fromkeys(objs) if not (o[0] == "overlay" and o[1] == "strings")]
        n = len(objs) + len(lids)
        if n < 2:
            return
        dock = self._ensureDock()

        def go():
            if objs:
                dock.removeItems(objs)
            bt = getattr(self, "blockTree", None)
            for lid in lids:
                if bt is not None:
                    with contextlib.suppress(Exception):
                        bt.setLayerShown(lid, False)
        old = [a for a in m.actions() if a.text() in ("Remove from the 3D view", "Remove from 3D view")]
        a = QAction(f"Remove the {n} selected rows from the 3D view", m)
        a.setToolTip("Imported objects leave the 3D view, QGIS layers are unticked. No file is changed")
        a.triggered.connect(lambda _c=False: go())
        if old:
            m.insertAction(old[0], a)
            for o in old:
                m.removeAction(o)
        else:
            m.addSeparator()
            m.addAction(a)

    def _layerListMenuFor(self, idx):
        from .gui import layermenu, layersync
        from .gui import panelwidgets as _pw
        w = self._q2tAlive()
        if w is None:
            return None
        tv = w.ui.treeView
        kind, val = self._layerListTarget(idx)
        dock = self._ensureDock()
        if kind == "layer":
            from .gui.hostedpc import is_cloud_layer
            ml = QgsProject.instance().mapLayer(val)
            if ml is not None and is_cloud_layer(ml):
                return self._cloudLayerMenu(tv, ml)
            return layermenu.layer_menu(self, w, val, tv)
        if kind == "obj":
            m = dock.treeMenu(val, tv)
            self._multiRemove(m, tv, idx)
            return m
        m = QMenu(tv)
        m.setToolTipsVisible(True)
        if kind == "objgroup":
            m.addAction("Show all", lambda: dock._wfSetAll(True))
            m.addAction("Hide all", lambda: dock._wfSetAll(False))
            am = dock._addMenu()
            am.setTitle("Add to the 3D view")
            m.addMenu(am)
            m._qgeoAdd = am                      # keep it alive with the menu
            if self.hook.meshes:
                m.addSeparator()
                m.addAction("Remove all wireframes from the 3D view", self.hook.clear)
            return m
        if kind == "group" or kind == "none":
            rows = self._groupCheckRows(tv, idx if kind == "group" else None)
            on = sum(1 for it in rows if it.checkState() == Qt.CheckState.Checked)
            where = "in this group" if kind == "group" else "in the list"
            a = m.addAction(f"Untick all {where} ({on})", lambda: self._groupSetChecked(tv, idx, kind, False))
            a.setEnabled(on > 0)
            a.setToolTip("Hide every layer below this row in the 3D view")
            a = m.addAction(f"Tick all {where} ({len(rows) - on} more)",
                            lambda: self._groupSetChecked(tv, idx, kind, True))
            a.setEnabled(len(rows) > on)
            a.setToolTip("Show every layer below this row in the 3D view (each is built - this can take a while)")
            lids = [tv.model().data(it.index(), Qt.ItemDataRole.UserRole + 1) for it in rows]
            gps = sorted({g for g in (dock.gpkgOfLayer(QgsProject.instance().mapLayer(lid))
                                      for lid in lids if isinstance(lid, str) and lid) if g})
            for gp in gps[:4]:                       # the GeoPackage(s) this group's layers read
                b = m.addAction(f"GeoPackage tables… ({os.path.basename(gp)})", lambda gp=gp: dock.gpkgTablesDialog(gp))
                b.setToolTip("Choose which tables of this GeoPackage are open")
            m.addSeparator()
        m.addAction("Add a flat plane", w.addPlane)
        sm = m.addMenu(_pw.icon("layers"), "Link 3D layers to QGIS")
        sm.setToolTipsVisible(True)
        for a in self.syncActions.values():
            sm.addAction(a)
        if layersync.supported():
            m.addAction(self.actMatchQgis)
        return m

    def _cloudLayerMenu(self, tv, ml):
        """Right-click on a QGIS point cloud layer's row in the 3D layer list."""
        dock = self._ensureDock()
        m = QMenu(tv)
        m.setToolTipsVisible(True)
        it = tv.itemFromLayerId(ml.id())
        a = m.addAction("Show in 3D")
        a.setCheckable(True)
        a.setChecked(bool(it is not None and it.checkState() == Qt.CheckState.Checked))
        a.toggled.connect(lambda on: it.setCheckState(Qt.CheckState.Checked if on else Qt.CheckState.Unchecked)
                          if it is not None else None)
        m.addAction("Zoom to (2D map)", lambda: (self.iface.mapCanvas().setExtent(
            self.iface.mapCanvas().mapSettings().layerExtentToOutputExtent(ml, ml.extent())),
            self.iface.mapCanvas().refresh()))
        m.addAction("Point cloud style…  (colour by, dot size, point budget)",
                    lambda: dock.hostedPc.editStyle(ml, self.iface.mainWindow()))
        m.addAction("Read the file again", lambda: dock.hostedPc._reload(ml.id()))
        return m

    def _groupCheckRows(self, tv, idx):
        """The tickable layer rows below a group row (idx), or in the whole list (idx None) - real layer rows
        only, not the 'Active in 3D' / 'Recently used' shortcuts, which follow them."""
        model = tv.model()
        root = model.itemFromIndex(idx) if idx is not None and idx.isValid() else model.invisibleRootItem()
        if root is None:
            return []
        kind_role = Qt.ItemDataRole.UserRole + 2
        quick = getattr(self, "quickRows", None)
        is_quick_group = quick is not None and quick.active and idx is not None and quick.target(idx) == "group"
        out, stack = [], [root]
        while stack:
            it = stack.pop()
            for r in range(it.rowCount()):
                ch = it.child(r)
                if ch is None:
                    continue
                k = ch.data(kind_role)
                if ch.isCheckable() and (k == "layer" or (is_quick_group and k == "quick")):
                    out.append(ch)
                elif quick is not None and quick.active and not is_quick_group and quick.owns(ch):
                    continue                     # shortcut sections: not part of the whole-list count
                stack.append(ch)
        return out

    def _groupSetChecked(self, tv, idx, kind, on):
        rows = self._groupCheckRows(tv, idx if kind == "group" else None)
        want = Qt.CheckState.Checked if on else Qt.CheckState.Unchecked
        with self.busy(("Showing" if on else "Hiding") + f" {len(rows)} layers"):
            for it in rows:
                with contextlib.suppress(RuntimeError):
                    if it.checkState() != want:
                        it.setCheckState(want)

    def _layerListMenu(self, pos):
        w = self._q2tAlive()
        if w is None:
            return
        tv = w.ui.treeView
        try:
            m = self._layerListMenuFor(tv.indexAt(pos))
            if m is not None:
                m.exec(tv.viewport().mapToGlobal(pos))
        except Exception as e:
            self._msg(f"3D layer list: {e}", Qgis.MessageLevel.Warning, 10)

    def _styleCurrentLayer(self):
        """The Style button above the 3D layer list: the menu of the row that is selected."""
        from qgis.PyQt.QtGui import QCursor
        w = self._q2tAlive()
        if w is None:
            return
        idx = w.ui.treeView.currentIndex()
        if self._layerListTarget(idx)[0] in ("none", "group"):
            self._msg("Click a layer or object in the list first, then Style.", Qgis.MessageLevel.Info, 5)
            return
        try:
            m = self._layerListMenuFor(idx)
            if m is not None:
                m.exec(QCursor.pos())
        except Exception as e:
            self._msg(f"3D layer list: {e}", Qgis.MessageLevel.Warning, 10)

    def layerListActivated(self):
        """Double-click in the 3D layer list (QGIS 4): a vector layer's 3D style box, a surface's menu, zoom
        to a QGeo 3D object. False where Qgis2threejs should handle it (QGIS 3)."""
        from qgis.PyQt.QtGui import QCursor
        from .gui import layermenu
        if not self._ownsLayerList:
            return False
        w = self._q2tAlive()
        if w is None:
            return True
        kind, val = self._layerListTarget(w.ui.treeView.currentIndex())
        try:
            if kind == "obj":
                self._ensureDock().treeActivated(val)
            elif kind == "layer":
                lyr = w.settings.getLayer(val)
                if lyr is not None and lyr.type in (1, 2, 3) and lyr.mapLayer is not None:
                    self.layer3DStyle(val)
                elif lyr is not None:
                    m = layermenu.layer_menu(self, w, val, w.ui.treeView)
                    if m is not None:
                        m.exec(QCursor.pos())
        except Exception as e:
            self._msg(f"3D layer list: {e}", Qgis.MessageLevel.Warning, 10)
        return True

    def removeFlatPlane(self, layer_id):
        from qgis.PyQt.QtWidgets import QMessageBox
        w = self._q2tAlive()
        lyr = w.settings.getLayer(layer_id) if w is not None else None
        if lyr is None or not str(layer_id).startswith("fp:"):
            return
        if QMessageBox.question(w, "QGeo 3D", f"Remove the flat plane '{lyr.name}' from the 3D view?") != \
                QMessageBox.StandardButton.Yes:
            return
        w.controller.hideLayer(lyr)
        w.settings.removeLayer(layer_id)
        w.ui.treeView.removeLayer(layer_id)

    def _setSyncMode(self, m):
        """manual / oneway / twoway: how the 3D layer list is linked to the QGIS Layers panel."""
        from .gui import layersync
        if m not in dict(layersync.MODES) or not layersync.supported():
            return
        layersync.set_mode(m)
        for k, a in self.syncActions.items():
            a.setChecked(k == m)
        cb = getattr(self, "syncCombo", None)
        if cb is not None:
            with contextlib.suppress(RuntimeError):
                cb.blockSignals(True)
                cb.setCurrentIndex(max(0, cb.findData(m)))
                cb.blockSignals(False)
        w = self._q2tAlive()
        ls = getattr(self, "layerSync", None)
        if m == "manual":
            if ls is not None:
                with contextlib.suppress(Exception):
                    ls.stop()
            self.layerSync = None
        elif ls is None:
            if w is not None:
                self._startLayerSync(w)
        else:
            ls.twoWay = m == "twoway"

    def _treeLayerId(self):
        lyr = self.iface.layerTreeView().currentLayer() if self.iface.layerTreeView() is not None else None
        return lyr.id() if lyr is not None else None

    def layer3DStyle(self, layer_id=None):
        """3D style… for a QGIS vector layer (Layers panel right-click, or QGeo 3D's Objects list)."""
        lid = layer_id if isinstance(layer_id, str) and layer_id else self._treeLayerId()
        w = self._q2tAlive()
        if w is None:
            self._msg("Open the 3D view first (QGeo 3D ▸ 3D viewer), then set the layer's 3D style.",
                      Qgis.MessageLevel.Info, 8)
            return
        try:
            from .gui.style3d import open_for
            if not lid or not open_for(w, w, lid):
                self._msg("Pick a point, line or polygon layer for a 3D style.", Qgis.MessageLevel.Info, 6)
        except Exception as e:
            self._msg(f"3D style: {e}", Qgis.MessageLevel.Warning, 10)

    def toggle3DSurface(self):
        """Layers panel right-click on a raster: use it as a surface (DEM) in the 3D view, or take it out."""
        lid = self._treeLayerId()
        w = self._q2tAlive()
        bt = getattr(self, "blockTree", None)
        if w is None or bt is None:
            self._msg("Open the 3D view first (QGeo 3D ▸ 3D viewer).", Qgis.MessageLevel.Info, 8)
            return
        lyr = w.settings.getLayer(lid) if lid else None
        if lyr is None or lyr.type != 0:
            self._msg("Only single-band (elevation) rasters can be a 3D surface.", Qgis.MessageLevel.Info, 8)
            return
        on = not lyr.visible
        bt.setLayerShown(lid, on)
        self._msg(f"{lyr.name}: {'shown as a surface in 3D' if on else 'taken out of the 3D view'}",
                  Qgis.MessageLevel.Info, 5)

    def _matchQgisNow(self):
        w = self._q2tAlive()
        if w is None:
            self._msg("Open the 3D view first (QGeo 3D ▸ 3D viewer).", Qgis.MessageLevel.Info, 8)
            return
        ls = getattr(self, "layerSync", None)
        if ls is not None:
            QTimer.singleShot(0, ls.matchNow)
            return
        # link is manual: match once, then leave the two lists separate again
        from .gui import layersync
        bt = getattr(self, "blockTree", None)
        if bt is None:
            return
        once = layersync.LayerSync(w, bt.setLayerShown, lambda t: self._msg(t, Qgis.MessageLevel.Info, 12),
                                   bt.isLayerShown)
        once.active = True
        try:
            once.syncAll(match=True)
        finally:
            once.active = False
            for lid, ml in list(once._styled.items()):
                once._unwatch(lid, ml)
            once.deleteLater()

    # ------------------------------------------------------------ 3D window layout
    LAYOUT_VERSION = 4103            # QMainWindow.saveState version tag for our layout

    def _saveLayout(self, w):
        """Toolbars, docks (sizes, sides, floating), window size and the panel's own state."""
        try:
            if self._badMaximised(w):
                return                       # don't keep proportions from a squashed window
            s = QSettings()
            s.setValue(SETTINGS_VIEWER_STATE, w.saveState(self.LAYOUT_VERSION))
            s.setValue(SETTINGS_VIEWER_GEOMETRY, w.saveGeometry())
            if self.dock is not None and self.dock.parent() is w:
                self.dock.saveUiState()
        except Exception as e:
            log(f"Could not save the 3D window layout: {e}")

    def _restoreLayout(self, w):
        s = QSettings()
        st = s.value(SETTINGS_VIEWER_STATE)
        if st:
            try:
                w.restoreState(st, self.LAYOUT_VERSION)       # puts our panel and toolbar back too
            except Exception as e:
                log(f"Could not restore the 3D window layout: {e}")
        if self.dock is not None:
            try:
                self.dock.restoreUiState()
            except Exception as e:
                log(f"Could not restore the panel state: {e}")
        # Qt 6 on Windows can bring a window back flagged maximised but at its old normal size
        # (it then fills only part of the screen): re-maximise it once it is on screen
        w._q3dSettled = False
        for ms in (300, 1500, 4000, 10000):
            QTimer.singleShot(ms, lambda: self._settleLayout(w))

    @staticmethod
    def _badMaximised(w):
        if not (w.windowState() & Qt.WindowState.WindowMaximized):
            return False
        avail = w.screen().availableGeometry()
        g = w.frameGeometry()
        return g.width() < avail.width() * 0.9 or g.height() < avail.height() * 0.9

    def _settleLayout(self, w):
        """Once the window is on screen at its real size: re-apply the saved dock layout (dock sizes
        are proportional to the window size at the time they are restored) and keep it readable."""
        try:
            if not w.isVisible():
                return
            if self._badMaximised(w):
                w.showNormal()
                w.showMaximized()
                log("3D window was maximised at the wrong size - re-maximised")
                QTimer.singleShot(200, lambda: self._settleLayout(w))
                return
            if getattr(w, "_q3dSettled", True):
                return
            w._q3dSettled = True
            st = QSettings().value(SETTINGS_VIEWER_STATE)
            if st:
                w.restoreState(st, self.LAYOUT_VERSION)
            self._readableDocks(w)
        except RuntimeError:
            pass

    @staticmethod
    def _readableDocks(w):
        """Qgis2threejs' Layers list taller than its Animation panel, and a left column wide enough
        to read layer names."""
        from qgis.PyQt.QtWidgets import QDockWidget
        lay = w.findChild(QDockWidget, "dockWidgetLayers")
        ani = w.findChild(QDockWidget, "dockWidgetAnimation")
        left = [d for d in (lay, ani) if d is not None and d.isVisible() and not d.isFloating()
                and w.dockWidgetArea(d) == Qt.DockWidgetArea.LeftDockWidgetArea]
        if lay in left and ani in left and lay.height() < ani.height():
            tot = lay.height() + ani.height()
            w.resizeDocks([lay, ani], [int(tot * 0.7), tot - int(tot * 0.7)], Qt.Orientation.Vertical)
        if left and min(d.width() for d in left) < 230:
            w.resizeDocks(left, [270] * len(left), Qt.Orientation.Horizontal)

    def _q2tAlive(self):
        w = self.q2tWindow
        if w is None:
            return None
        try:
            w.objectName()                  # raises if the C++ window is gone
        except RuntimeError:
            self.q2tWindow = self.q2tMenu = self.viewerToolbar = None
            return None
        return w

    def _dockToQ2T(self):
        w = self._q2tAlive()
        if w is None or self.dock is None or self.dock.parent() is w:
            return
        self.iface.removeDockWidget(self.dock)
        w.addDockWidget(Qt.DockWidgetArea.RightDockWidgetArea, self.dock)
        self.dock.show()

    def _onQ2TClose(self):
        """The 3D window is closing: keep the panel, drop the toolbar (it dies with the window)."""
        w = self._q2tAlive()
        if w is not None:
            self._saveLayout(w)              # before the panel leaves the window
        # helpers that live in the window die with it: let go of them now, so nothing calls them afterwards
        for name in ("quickRows", "objRows", "listFilter", "layerSync"):
            obj = getattr(self, name, None)
            setattr(self, name, None)
            if obj is not None:
                with contextlib.suppress(Exception):
                    (obj.restore if name in ("objRows", "quickRows") else obj.close if name == "listFilter"
                     else obj.stop)()
        self.arrangeRow = self.arrangeCombo = self.syncCombo = None
        self._ownsLayerList = False
        ll = getattr(self, "layerLabels", None)
        if ll is not None:
            ll._names = {}                   # its labels went with the page
        self._dockToQgis()
        if self.viewerToolbar is not None:
            with contextlib.suppress(Exception):
                self.viewerToolbar.remove()
            self.viewerToolbar = None

    def _dockToQgis(self):
        """Bring the panel back to the QGIS window (also called just before the 3D window closes,
        otherwise the panel would be destroyed with it)."""
        w = self._q2tAlive()
        if self.dock is None or w is None or self.dock.parent() is not w:
            return
        w.removeDockWidget(self.dock)
        self.iface.addDockWidget(Qt.DockWidgetArea.RightDockWidgetArea, self.dock)
        self.dock.setVisible(False)          # back in the QGIS window: closed until asked for
        self._panelWanted = False

    def _addArrangeCombo(self, w):
        """'Arrange: Default / QGIS layers panel' selector above the 3D window's layer list."""
        tv = w.ui.treeView
        lay = tv.parentWidget().layout()
        row = QWidget()
        row.setObjectName("q2t4ArrangeRow")
        v = QVBoxLayout(row)
        v.setContentsMargins(2, 2, 2, 2)
        v.setSpacing(2)
        h = QHBoxLayout()
        h.setContentsMargins(0, 0, 0, 0)
        v.addLayout(h)
        h.addWidget(QLabel("Arrange:"))
        cb = QComboBox()
        cb.addItem("Default (by type)", "type")
        cb.addItem("QGIS Layers panel", "qgis")
        tip = ("Default: Qgis2threejs groups layers by type (DEM, Point, Line, Polygon).\n"
               "QGIS Layers panel: same folders and order as the QGIS Layers panel.")
        if self._ownsLayerList:
            cb.addItem("QGeo 3D", "qgeo")
            tip += ("\nQGeo 3D: 'Active in 3D' (everything shown now) and 'Recently used' at the top, then the "
                    "QGeo 3D objects, then the QGIS Layers panel's folders.")
        cb.setCurrentIndex(max(0, cb.findData(self._arrangeKey())))
        cb.setToolTip(tip)
        cb.currentIndexChanged.connect(lambda *_: self._setArrange(cb.currentData()))
        h.addWidget(cb, 1)
        self.syncCombo = None
        if self._ownsLayerList:
            from .gui import layersync
            h2 = QHBoxLayout()
            h2.setContentsMargins(0, 0, 0, 0)
            v.addLayout(h2)
            h2.addWidget(QLabel("Link to QGIS:"))
            sc = QComboBox()
            for key, label in layersync.MODES:
                sc.addItem(label, key)
                sc.setItemData(sc.count() - 1, layersync.MODE_TIPS[key], Qt.ItemDataRole.ToolTipRole)
            sc.setCurrentIndex(max(0, sc.findData(layersync.mode())))
            sc.setToolTip("How this list is linked to the QGIS Layers panel (vector layers).\n"
                          "Manual: ticked separately.  QGIS → 3D: a layer ticked / unticked in QGIS is shown / "
                          "hidden here.\nTwo-way: ticking it here switches it in QGIS as well.")
            sc.currentIndexChanged.connect(lambda *_: self._setSyncMode(sc.currentData()))
            h2.addWidget(sc, 1)
            bMatch = QToolButton()
            bMatch.setAutoRaise(True)
            bMatch.setIcon(_theme_icon("/mActionRefresh.svg"))
            bMatch.setToolTip("Match now: show exactly the vector layers that are visible in the QGIS Layers panel")
            bMatch.clicked.connect(self._matchQgisNow)
            h2.addWidget(bMatch)
            bStyle = QToolButton()
            bStyle.setAutoRaise(True)
            bStyle.setIcon(_theme_icon("/mActionOptions.svg"))
            bStyle.setText("Style")
            bStyle.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonTextBesideIcon)
            bStyle.setToolTip("3D style of the selected layer or object: draw as, colour, opacity, sizes, edges …\n"
                              "(the same menu as a right-click on it)")
            bStyle.clicked.connect(self._styleCurrentLayer)
            h2.addWidget(bStyle)
            self.syncCombo = sc
            try:                                 # find a layer / show only what is in 3D
                from .gui.listfilter import ListFilter
                self.listFilter = ListFilter(tv)
                v.addWidget(self.listFilter.row)
            except Exception as e:
                self.listFilter = None
                log(f"3D layer list filter: {e}")
        lay.insertWidget(0, row)
        self.arrangeRow, self.arrangeCombo = row, cb

    def _removeArrangeCombo(self):
        lf, self.listFilter = getattr(self, "listFilter", None), None
        if lf is not None:
            with contextlib.suppress(Exception):
                lf.close()
        row = getattr(self, "arrangeRow", None)
        self.arrangeRow = self.arrangeCombo = self.syncCombo = None
        if row is not None:
            try:
                row.setParent(None)
                row.deleteLater()
            except RuntimeError:
                pass

    def _arrangeQuick(self):
        return QSettings().value(SETTINGS_ARRANGE_QUICK, True, type=bool) and self.actQgisTree.isChecked()

    def _arrangeKey(self):
        if not self.actQgisTree.isChecked():
            return "type"
        return "qgeo" if self._arrangeQuick() and self._ownsLayerList else "qgis"

    def _setArrange(self, key):
        """Arrange box: 'type' (Qgis2threejs), 'qgis' (QGIS Layers panel) or 'qgeo' (QGIS Layers panel with
        'Active in 3D' / 'Recently used' above the QGeo 3D objects)."""
        QSettings().setValue(SETTINGS_ARRANGE_QUICK, key == "qgeo")
        if self.actQgisTree.isChecked() != (key != "type"):
            self.actQgisTree.setChecked(key != "type")          # -> _qgisTreeToggled
        else:
            self._applyQuick()

    def _applyQuick(self):
        quick = getattr(self, "quickRows", None)
        if quick is None:
            return
        try:
            if self._arrangeQuick():
                quick.apply()
            else:
                quick.restore()
        except RuntimeError as e:
            log(f"'QGeo 3D' arrangement: {e}")

    def _qgisTreeToggled(self, on):
        QSettings().setValue(SETTINGS_QGIS_TREE, bool(on))
        cb = getattr(self, "arrangeCombo", None)
        if cb is not None:
            try:
                cb.blockSignals(True)
                cb.setCurrentIndex(max(0, cb.findData(self._arrangeKey())))
                cb.blockSignals(False)
            except RuntimeError:
                pass
        if not on:
            self._applyQuick()                   # off before the tree goes back to Qgis2threejs' own
        if self._q2tAlive() is None or self.treeLayout is None:
            return
        if on:
            self.treeLayout.apply()
            self._applyQuick()
        else:
            self.treeLayout.restore()

    def _dockIn3DToggled(self, on):
        QSettings().setValue(SETTINGS_DOCK_IN_3D, bool(on))
        if on:
            self._dockToQ2T()
        else:
            self._dockToQgis()
            self.dock.show()                 # asked for in the QGIS window
            self._panelWanted = True

    def _q2tPolygonFix(self):
        """Qgis2threejs fixes while QGeo 3D is loaded (core/q2tpatch.py): polygons with Z in QGIS 4
        (northing / RL swapped), and features QGIS doesn't draw exported in black. Layers of an open 3D
        window are redrawn."""
        try:
            from .core import q2tpatch
            q2tpatch.apply_flat()                # rasters that aren't elevations: flat at an RL
            q2tpatch.apply_dem_cache()           # heights on a DEM read once, not at every rebuild
            q2tpatch.apply_view_drops()          # files dropped on the 3D view reach QGIS (Qgis2threejs 3.3)
            done = q2tpatch.apply()
            if not done:
                return
            log("Qgis2threejs fixes applied: " + ", ".join(done))
            n = q2tpatch.rebuild_layers(self._q2tAlive(), polygons_only="undrawn features" not in done)
            if n:
                self._msg(f"QGeo 3D corrected Qgis2threejs ({', '.join(done)}): {n} layer(s) redrawn.",
                          Qgis.MessageLevel.Info, 8)
        except Exception as e:
            log(f"Qgis2threejs fixes not applied: {e}")

    def _lastCrash(self, text):
        from .core import crashlog
        log("QGIS closed unexpectedly last time. The record (" + crashlog.path() + "):\n" + text[-6000:],
            Qgis.MessageLevel.Critical)
        self._msg("QGIS closed unexpectedly last time. What it was doing is in " + crashlog.path() +
                  " (also in the QGeo 3D log) - please send it with a problem report.", Qgis.MessageLevel.Warning, 0)

    def unload(self):
        with contextlib.suppress(Exception):
            self.speller.stop()
        with contextlib.suppress(Exception):
            self.busy.close()
        with contextlib.suppress(Exception):
            from .core import crashlog
            crashlog.stop()
        with contextlib.suppress(Exception):
            from .core import lock, readonly
            lock.uninstall()
            readonly.uninstall()
            if getattr(self, "editWatch", None) is not None:
                self.editWatch.stop()
                self.editWatch = None
        with contextlib.suppress(Exception):
            if getattr(self, "projectState", None) is not None:
                self.projectState.stop()
                self.projectState = None
        with contextlib.suppress(Exception):
            if getattr(self, "typingGuard", None) is not None:
                self.typingGuard.remove()
                self.typingGuard = None
        with contextlib.suppress(Exception):
            from .core import q2tpatch
            q2tpatch.remove()
            q2tpatch.remove_flat()
            q2tpatch.remove_dem_cache()
        ew = getattr(self, "errorWatch", None)
        if ew is not None:
            ew.remove()
            self.errorWatch = None
        with contextlib.suppress(Exception):
            w = self._q2tAlive()
            if w is not None and self.dock is not None and not sip.isdeleted(self.dock):
                self._saveLayout(w)
        try:
            if self.dock is not None and sip.isdeleted(self.dock):
                self.dock = None            # destroyed with a 3D window: nothing left to tidy
        except Exception:
            self.dock = None
        with contextlib.suppress(Exception):
            self._dropHandler.stop()
            if self.dock is not None:
                self.dock.removeEventFilter(self._dockDrop)
        try:
            self.hook.windowConnected.disconnect(self._onQ2TWindow)
        except TypeError:
            pass
        self._unwatchQ2TButton()
        self._dockToQgis()
        w = self._q2tAlive()
        quick, self.quickRows = getattr(self, "quickRows", None), None
        if quick is not None:
            with contextlib.suppress(Exception):
                quick.restore()
        if w is not None and self.treeLayout is not None:
            with contextlib.suppress(Exception):
                self.treeLayout.restore()
        if w is not None:
            self._releaseLayerList(w)
            self._unfoldQ2TMenus(w)
            with contextlib.suppress(Exception):
                if hasattr(w, "_qgeoOldTitle"):
                    w.setWindowTitle(w._qgeoOldTitle)
                    w.setWindowIcon(w._qgeoOldIcon)
                    del w._qgeoOldTitle, w._qgeoOldIcon
        self.objRows = None
        ll = getattr(self, "layerLabels", None)
        if ll is not None:
            with contextlib.suppress(Exception):
                ll.close()
        self.layerLabels = None
        self.treeLayout = None
        cf = getattr(self, "cursorFix", None)
        if cf is not None:
            with contextlib.suppress(Exception):
                cf.detach()
        self.cursorFix = None
        ls = getattr(self, "layerSync", None)
        if ls is not None:
            with contextlib.suppress(Exception):
                ls.stop()
        self.layerSync = None
        for a in getattr(self, "_treeActions", []):
            with contextlib.suppress(Exception):
                self.iface.removeCustomActionForLayerType(a)
        self._treeActions = []
        bt = getattr(self, "blockTree", None)
        if bt is not None and w is not None:
            with contextlib.suppress(Exception):
                bt.restore()
        self.blockTree = None
        self.q2tCamMenu = None
        self._removeArrangeCombo()
        if self.viewerToolbar is not None and w is not None:
            try:
                self.viewerToolbar.remove()
            except RuntimeError:
                pass
        self.viewerToolbar = None
        if w is not None:
            w.removeEventFilter(self._closeFilter)
            if self.q2tMenu is not None and not sip.isdeleted(self.q2tMenu):
                w.menuBar().removeAction(self.q2tMenu.menuAction())
                self.q2tMenu.deleteLater()
        self.q2tWindow = self.q2tMenu = None
        if getattr(self, "dock", None) is not None:
            self.dock.cleanup()             # needs the hook (stops digitise mode)
        self.hook.unload()
        if getattr(self, "dock", None) is not None:
            self.iface.removeDockWidget(self.dock)
            self.dock.deleteLater()
            self.dock = None
        for a in self.actions:
            if not sip.isdeleted(a):
                self.iface.removePluginMenu(MENU, a)
        self.iface.removeToolBarIcon(self.toolbarAction)
        with contextlib.suppress(Exception):
            self.iface.initializationCompleted.disconnect(self._watchQ2TButton)
            self.iface.initializationCompleted.disconnect(self._hidePanelInQgis)
        self._restoreQ2TButton()
        if getattr(self, "actViewer", None) is not None:
            self.iface.removePluginMenu(MENU, self.actViewer)
        self.actions = []

    # ------------------------------------------- Qgis2threejs' own button
    def _restoreQ2TButton(self):
        a = getattr(self, "_q2tButtonHidden", None)
        self._q2tButtonHidden = None
        q = qgis.utils.plugins.get("Qgis2threejs")
        if a is None or q is None or getattr(q, "action", None) is not a:
            return
        try:
            self.iface.addWebToolBarIcon(a)
        except RuntimeError:            # Qgis2threejs already unloaded
            pass

    # --------------------------------------------------------- helpers
    def _msg(self, text, level=Qgis.MessageLevel.Info, duration=6):
        with contextlib.suppress(Exception):         # in the project's spelling (US in feet projects)
            from .core.spelling import spell
            text = spell(text)
        self.iface.messageBar().pushMessage("QGeo 3D", text, level, duration)
        vt = getattr(self, "viewerToolbar", None)          # and in the 3D window, where the work is
        if vt is not None:
            try:
                vt.pushMessage(text, level, duration)
            except Exception:  # nosec B110 - the 3D window may be closing; the message is still logged
                pass
        log(text, level)

    def addMesh(self, mesh, **style):
        """Public entry point (also used for scripted tests)."""
        stats = mesh.stats()
        mid = self.hook.addMesh(mesh, **style)
        text = f"{mesh.name}: {format_stats(stats)}"
        if mesh.warnings:
            text += " | " + "; ".join(mesh.warnings)
        self._msg(text, Qgis.MessageLevel.Warning if mesh.warnings else Qgis.MessageLevel.Success)
        return mid, stats

    def addFile(self, path, crs=None, **style):
        """Wireframe/surface from a file. Files that don't record a CRS (DXF, OBJ, Datamine, Surpac)
        ask for it (unless `crs` is given); the mesh is transformed into the project CRS."""
        from .core.crs import transform_xyz
        if path.lower().endswith((".gpkg", ".shp")) and self.dock is not None and crs is None:
            # already a file QGIS reads: opened as it is, nothing converted and nothing asked (editing is
            # switched on with QGIS's pencil; Save as… copies it if wanted)
            return self.dock.openVectorFile(path)
        if path.lower().endswith(".tridb") and self.dock is not None:     # may hold many wireframes
            return self.dock.loadTridb(path, crs)
        if path.lower().endswith((".omf", ".ts", ".pl", ".vs", ".vo", ".so", ".stl", ".ply", ".off", ".xyz", ".pts")) \
                and self.dock is not None:                                 # surfaces, lines, points, blocks
            return self.dock.openOmf(path, crs)
        if path.lower().endswith(".dwg") and self.dock is not None:       # through DXF
            return self.dock.openDwg(path, crs)
        with self.busy(f"Reading {os.path.basename(path)}"):
            mesh = meshio.read_file(path)
        by_hand = crs is None                   # (a reload passes the CRS)
        if crs is None:
            from .gui.crsdialog import ask_source_crs
            crs = ask_source_crs(self.iface.mainWindow(), path, mesh.vertices)
            if crs is None:
                self._msg(f"{os.path.basename(path)}: import cancelled", Qgis.MessageLevel.Info)
                return None
        keep = "readonly"
        if by_hand and self.dock is not None:   # the one import question: name -> CRS -> where it is kept
            keep = self.dock._storageChoice(os.path.basename(path), path, folder=False)
            if keep is None:
                self._msg(f"{os.path.basename(path)}: import cancelled", Qgis.MessageLevel.Info)
                return None
        with self.busy(f"Adding {os.path.basename(path)}"):
            mesh.src_vertices = mesh.vertices.copy()
            mesh.src_crs = crs
            mesh.vertices = transform_xyz(mesh.src_vertices, crs, QgsProject.instance().crs())
            res = self.addMesh(mesh, **style)
        if self.dock is not None and res:
            self.dock.registerImport(res[0], "mesh", path, crs)
            if keep != "readonly":
                tgt = keep[1] if keep[0] == "add" else None
                QTimer.singleShot(0, lambda: self.dock.meshesToGpkg([res[0]], tgt))
        return res

    def addLayer(self, layer, selected_only=False, **style):
        crs = QgsProject.instance().crs()
        with self.busy(f"Adding {layer.name()}"):
            return self.addMesh(meshio.read_qgis_layer(layer, crs, selected_only), **style)

    # --------------------------------------------------------- actions
    def addFromFile(self):
        s = QSettings()
        path, _ = QFileDialog.getOpenFileName(
            self.iface.mainWindow(), "Add wireframe", s.value(SETTINGS_DIR, ""),
            "Wireframes (*.dxf *.DXF *.obj *.gpkg *.shp *.dm *.DM *.dtm *.DTM *.tridb *.TRIDB *.msh *.omf *.ts *.stl *.ply *.off *.dwg);;GOCAD / mesh files (*.ts *.stl *.ply *.off);;Drawings (*.dwg);;Leapfrog mesh (*.msh);;Open Mining Format (*.omf);;Micromine wireframes (*.tridb *.TRIDB);;Surpac DTM (*.dtm *.DTM);;Datamine wireframe (*pt.dm *tr.dm *PT.dm *TR.dm);;All files (*)")
        if not path:
            return
        s.setValue(SETTINGS_DIR, os.path.dirname(path))
        try:
            self.addFile(path)
        except Exception as e:      # surface any reader/bridge error to the user
            self._msg(f"Failed to load {os.path.basename(path)}: {e}", Qgis.MessageLevel.Critical, 10)

    def addFromActiveLayer(self):
        layer = self.iface.activeLayer()
        if layer is None or layer.type() != Qgis.LayerType.Vector or \
                layer.geometryType() != Qgis.GeometryType.Polygon:
            self._msg("Select a polygon (PolygonZ / TIN / PolyhedralSurface) layer first.", Qgis.MessageLevel.Warning)
            return
        try:
            self.addLayer(layer, selected_only=layer.selectedFeatureCount() > 0)
        except Exception as e:
            self._msg(f"Failed to load {layer.name()}: {e}", Qgis.MessageLevel.Critical, 10)
