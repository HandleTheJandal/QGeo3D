# -*- coding: utf-8 -*-
"""Native toolbar and status bar for the Qgis2threejs 3D window.

Replaces the small in-view button bar with a proper Qt toolbar grouped as
View · Section · Tools · Display · Add, and adds permanent status-bar fields
(cursor E/N/RL, snap source, mode, GPU and triangle count).

The toolbar holds no state of its own: every control mirrors a widget in the
QGeo 3D panel so both stay in step.
"""

import contextlib
import os

from qgis.PyQt.QtCore import QSize, Qt, QTimer
from qgis.PyQt.QtGui import QIcon, QKeySequence
from qgis.PyQt.QtWidgets import (QDoubleSpinBox, QLabel, QMenu, QToolBar, QToolButton)

from ..core.compat import QAction, QActionGroup

try:
    from qgis.PyQt.QtGui import QShortcut                  # Qt6
except ImportError:
    from qgis.PyQt.QtWidgets import QShortcut              # Qt5

ICON_DIR = os.path.join(os.path.dirname(os.path.dirname(__file__)), "icons")


def icon(name):
    if name.startswith("/"):                     # a QGIS theme icon
        from qgis.core import QgsApplication
        return QgsApplication.getThemeIcon(name)
    return QIcon(os.path.join(ICON_DIR, name + ".svg"))


class ViewerToolbar:
    """Builds and owns the toolbar + status widgets on one Q3DWindow."""

    def __init__(self, plugin, window):
        self.plugin = plugin
        self.dock = plugin.dock
        self.hook = plugin.hook
        self.w = window
        self._conns = []                # (signal, slot) on panel widgets, undone in remove()
        self._build()
        self._buildStatus()
        self._hookDrops()
        self._buildMsgBar()
        self._viewButtonsAction()
        self.setViewButtons(self.viewButtonsOn())
        from .legendwin import was_open
        if was_open():                            # open last time: open again with the 3D window
            QTimer.singleShot(1500, lambda: self.aLegend.setChecked(True))
        with contextlib.suppress(Exception):      # Edit vertices / Link greyed out like the panel's tools
            self.dock._toolsSoon()

    # ------------------------------------------------------------- toolbar
    def _act(self, name, text, slot=None, checkable=False, tip=None):
        a = QAction(icon(name), text, self.tb)
        a.setCheckable(checkable)
        a.setToolTip(tip or text)
        if slot is not None:
            (a.toggled if checkable else a.triggered).connect(slot)
        self.tb.addAction(a)
        return a

    # buttons in the view (Centre on QGIS, Plan, N E S W, Query, Orbit point) or on the toolbar
    VB_KEY = "QGeo3D/viewButtons"

    @classmethod
    def viewButtonsOn(cls):
        from qgis.PyQt.QtCore import QSettings
        return str(QSettings().value(cls.VB_KEY, "true")).lower() in ("true", "1")

    def setViewButtons(self, on):
        """The buttons across the top of the 3D view (on), or their copies on the toolbar (off). Remembered."""
        from qgis.PyQt.QtCore import QSettings
        QSettings().setValue(self.VB_KEY, bool(on))
        self.hook.setWebToolbarVisible(bool(on))
        for a in getattr(self, "_inView", []):
            a.setVisible(not on)
        av = getattr(self, "aViewButtons", None)
        if av is not None and av.isChecked() != bool(on):
            av.blockSignals(True)
            av.setChecked(bool(on))
            av.blockSignals(False)

    def _viewButtonsAction(self):
        a = self.aViewButtons = QAction("Buttons in the 3D view", self.w)
        a.setCheckable(True)
        a.setChecked(self.viewButtonsOn())
        a.setToolTip("Centre on QGIS, Plan / N E S W, Query and Orbit point as buttons across the top of the view "
                     "(off: on the toolbar instead)")
        a.toggled.connect(self.setViewButtons)
        m = getattr(self.plugin, "q2tMenu", None)
        if m is not None:
            m.addSeparator()
            m.addAction(a)
        self.tb.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self._connect(self.tb.customContextMenuRequested, self._tbMenu)

    def _tbMenu(self, pos):
        from qgis.PyQt.QtWidgets import QMenu
        m = QMenu(self.tb)
        m.addAction(self.aViewButtons)
        m.exec(self.tb.mapToGlobal(pos))

    def _label(self, text):
        lab = QLabel(text)
        lab.setStyleSheet("color:#6b7b88; font-size:10px; font-weight:600; padding:0 4px 0 8px;")
        self.tb.addWidget(lab)
        return lab

    def _build(self):
        d, h = self.dock, self.hook
        tb = self.tb = QToolBar("QGeo 3D", self.w)
        tb.setObjectName("QGeo3DToolbar")
        tb.setIconSize(QSize(20, 20))
        tb.setMovable(True)
        tb.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonIconOnly)

        # View
        self._label("VIEW")
        self._inView = []                # the toolbar's copies of the in-view buttons (hidden while those show)
        self._inView.append(self._act("plan", "Plan view", lambda: h.setView("plan"),
                                      tip="Plan view: looking down, north up"))
        for k, name in (("N", "north"), ("E", "east"), ("S", "south"), ("W", "west")):
            self._inView.append(self._act("view" + k, f"Facing {name}", lambda _=False, k=k: h.setView(k),
                                          tip=f"Facing {name} (keeps the orbit point and zoom)"))
        self._act("recentre", "Recentre", lambda: h.recentre(), tip="Fit wireframes and orbit around their centre")
        self._inView.append(self._act("/mActionPanToSelected.svg", "Centre on QGIS", lambda: h.centreOnMap(),
                                      tip="Centre the 3D view on the area of the QGIS map (the view direction is kept)"))
        self._inView.append(self._act("orbit", "Orbit point", h.startOrbitPick,
                                      tip="Click a surface in the 3D view to orbit around it (or double-click anywhere)"))
        # perspective / orthographic: Qgis2threejs' own camera switch, shown as one toggle (on = perspective)
        ui = getattr(self.w, "ui", None)
        qo, qp = getattr(ui, "actionOrthographic", None), getattr(ui, "actionPerspective", None)
        if qo is not None and qp is not None:
            self.aPersp = self._act("persp", "Perspective view", lambda on: (qp if on else qo).trigger(),
                                    checkable=True,
                                    tip="Perspective view: distant things look smaller. Switch off for orthographic "
                                        "(no perspective, so parallel lines stay parallel and sizes can be compared). "
                                        "The switch keeps the size of what is in the middle of the view; if that is "
                                        "not at the orbit point, the orbit point moves to it.")
            self.aPersp.setChecked(qp.isChecked())
            self._connect(qp.toggled, lambda on: self._mirror(self.aPersp, on))
        tb.addSeparator()

        # Section
        self._label("SECTION")
        self.aDraw = self._act("section", "Draw section on map", self._draw, checkable=True,
                               tip="Click A then B on the map (the 3D window minimises while you draw)")
        self.aDraw3D = self._act("section3d", "Draw section in 3D", d.drawSection3D, checkable=True,
                                 tip="Cut the section here. Plan view: click A then B (vertical section). Side view: "
                                     "click the RL (horizontal section). Oblique: you're asked which. Esc cancels.")
        self.aLook = self._act("look", "Look along section", lambda: d.lookSection())
        self.aClip = self._act("clip", "Clip to section", d.cbClip.setChecked, checkable=True,
                               tip="Show only what lies inside the section slab")
        self.aClip.setChecked(d.cbClip.isChecked())
        self._connect(d.cbClip.toggled, lambda on: self._mirror(self.aClip, on))
        self.spWidth = QDoubleSpinBox()
        self.spWidth.setRange(0.1, 100000)
        self.spWidth.setDecimals(1)
        self.spWidth.setSuffix(" m")
        self.spWidth.setToolTip("Section width")
        self.spWidth.setValue(d.spWidth.value())
        self.spWidth.valueChanged.connect(d.spWidth.setValue)
        self._connect(d.spWidth.valueChanged, self._widthFromDock)
        tb.addWidget(self.spWidth)
        self.spStep = QDoubleSpinBox()
        self.spStep.setRange(0.0, 100000)
        self.spStep.setDecimals(1)
        self.spStep.setSuffix(" m")
        from qgis.core import QgsProject
        from ..core.units import set_suffixes
        self._unitSuffixes = lambda *_a: set_suffixes([(self.spWidth, " {u}"), (self.spStep, " {u}")])
        self._unitSuffixes()
        self._connect(QgsProject.instance().crsChanged, self._unitSuffixes)
        self.spStep.setSpecialValueText("step: auto")
        self.spStep.setPrefix("step ")
        self.spStep.setToolTip("Section step for ◀ / ▶. Auto (lowest value, type 0) = half the section width; "
                               "or type a distance")
        self.spStep.setValue(d.spStep.value())
        self.spStep.valueChanged.connect(d.spStep.setValue)
        self._connect(d.spStep.valueChanged, self._stepFromDock)
        tb.addWidget(self.spStep)
        self.aBack = self._act("back", "Step towards viewer", lambda: d.step(-1))
        self.lblOff = QLabel(" +0.0 m ")
        self.lblOff.setToolTip("Offset from the drawn section line")
        self.lblOff.setStyleSheet("font-family:Consolas,monospace; padding:0 2px;")
        tb.addWidget(self.lblOff)
        self.aFwd = self._act("fwd", "Step away from viewer", lambda: d.step(+1))
        tb.addSeparator()

        # Tools
        self._label("TOOLS")
        self.aQuery = self._act("query", "Query", self._query, checkable=True,
                                tip="Click an object to see its attributes (Esc clears) - the arrow: anything "
                                    "clicked, or only the layer picked in the layer list")
        qm = QMenu(self.tb)
        qm.setToolTipsVisible(True)
        grp = QActionGroup(qm)
        self.aQScope = {}
        for label, data in d.QUERY_SCOPES:
            a = qm.addAction(label, lambda data=data: d.setQueryScope(data))
            a.setCheckable(True)
            grp.addAction(a)
            self.aQScope[data] = a
        self.aQScope["selected"].setToolTip("Only the layer or QGeo 3D object picked in the 3D layer list is "
                                            "queried - things in front of it are looked through")
        self.syncQueryScope(d.queryScope())
        qb = self.tb.widgetForAction(self.aQuery)
        if isinstance(qb, QToolButton):
            qb.setMenu(qm)
            qb.setPopupMode(QToolButton.ToolButtonPopupMode.MenuButtonPopup)
        self.aString = self._act("string", "Digitise string", d.bDig.setChecked, checkable=True,
                                 tip="Digitise (D) a string into the active string layer: click points in the 3D view · Backspace "
                                     "undoes a point · Enter / right-click / double-click finishes the string · Esc "
                                     "cancels it (twice: stop digitising)")
        self._connect(d.bDig.toggled, lambda on: self._mirror(self.aString, on))
        self.aLink = self._act("link", "Link selected", d.linkSelected,
                  tip="Link the strings selected in the list into the wireframe chosen in Into. Closed outlines are linked section by section; 2-point strings are tie lines. Ends stay open; use Close end.")
        self.aMeasure = self._act("measure", "Measure", d.setMeasure, checkable=True,
                                  tip="Click A and B: length, bearing, plunge; a third point C gives the dip and dip "
                                      "direction of the plane A B C. Snaps like digitising. Esc ends")
        self.aPathMeasure = self._act("/mActionMeasure.svg", "Measure path", d.setPathMeasure, checkable=True,
                                      tip="Click points along a path (they snap like digitising): each segment's "
                                          "length in the view, total length, horizontal length and ΔRL. Right-click "
                                          "or Backspace removes the last point, Esc ends")
        mu = QToolButton()                     # the measure tools' unit
        mu.setText("units")
        mu.setToolTip("Measure units: Auto follows the project (m and km, or ft and mi in a feet project)")
        mu.setPopupMode(QToolButton.ToolButtonPopupMode.InstantPopup)
        um = QMenu(mu)
        grp = QActionGroup(um)
        cur = getattr(d.hook, "measureUnit", "auto")
        for key, text in (("auto", "Auto (project unit)"), ("m", "m"), ("km", "km"), ("ft", "ft (feet)"),
                          ("yd", "yd (yards)"), ("mi", "mi (miles)")):
            a = um.addAction(text)
            a.setCheckable(True)
            a.setChecked(key == cur)
            grp.addAction(a)
            a.triggered.connect(lambda _c=False, k=key, b=mu: (d.hook.setMeasureUnit(k),
                                                                b.setText("units" if k == "auto" else k)))
        mu.setMenu(um)
        mu.setText("units" if cur == "auto" else cur)
        self.tb.addWidget(mu)
        self.aSnap = self._act("snap", "Snap (S)", lambda on: d.cbSnapOn.setChecked(on), checkable=True,
                               tip="Snapping on / off (S): points snap to drillholes, strings, wireframe vertices "
                                   "and point clouds while digitising, measuring, editing or adding triangles")
        self.aSnap.setChecked(d.cbSnapOn.isChecked())
        self._connect(d.cbSnapOn.toggled, lambda on: self._mirror(self.aSnap, on))
        self.aTrace = self._act("trace", "Trace (T)", lambda on: d.cbTrace.setChecked(on), checkable=True,
                                tip="Trace on / off (T): two clicks on one string add the vertices between them; "
                                    "two clicks on a surface follow the surface")
        self.aTrace.setChecked(d.cbTrace.isChecked())
        self._connect(d.cbTrace.toggled, lambda on: self._mirror(self.aTrace, on))
        self._keys = []
        for key, cb in (("S", d.cbSnapOn), ("T", d.cbTrace)):     # also when the focus is outside the 3D view
            sc = QShortcut(QKeySequence(key), self.w)
            sc.setContext(Qt.ShortcutContext.WindowShortcut)
            sc.activated.connect(lambda cb=cb: self._toggleKey(cb))
            self._keys.append(sc)
        self.aEdit = self._act("editv", "Edit vertices", d.setEditVertices, checkable=True,
                               tip="Drag vertices of the strings (and of the wireframes selected in Objects) in 3D; "
                                   "Delete removes the vertex under the cursor; saved to the strings GeoPackage")
        vb = QToolButton()
        vb.setIcon(icon("views"))
        vb.setToolTip("Saved views (camera and section)")
        vb.setPopupMode(QToolButton.ToolButtonPopupMode.InstantPopup)
        vm = QMenu(vb)
        vm.aboutToShow.connect(lambda: self._fillViewMenu(vm))
        vb.setMenu(vm)
        tb.addWidget(vb)
        tb.addSeparator()

        # Display: one button, its switches in a menu (they are set once, not worked with)
        self._label("DISPLAY")
        nDisplay = len(tb.actions())
        self.aEdges = self._act("edges", "Triangle edges", d.cbEdges.setChecked, checkable=True)
        self.aEdges.setChecked(d.cbEdges.isChecked())
        self._connect(d.cbEdges.toggled, lambda on: self._mirror(self.aEdges, on))
        self.aBlocks = self._act("blocks", "Block model", self._blocks, checkable=True,
                                 tip="Show / hide the loaded block model")
        self.aBlocks.setChecked(True)
        self.aGrid = self._act("grid", "Coordinate grid", h.setGrid, checkable=True,
                               tip="Coordinate grid while the view is aligned: plan (E/N), facing N/S (E/RL), "
                                   "facing E/W (N/RL) or along the section (chainage/RL)")
        self.aGrid.setChecked(h.gridOn)
        self.aScale = self._act("scalebar", "Scale bar", self._scaleBar, checkable=True,
                                tip="Scale bar with the CRS name and the view coordinate")
        self.aScale.setChecked(h.scaleOn)
        self.aCoord = self._act("viewcoord", "View coordinate", h.setViewCoord, checkable=True,
                                tip="Under the scale bar: the northing of the view when facing N/S, the easting "
                                    "facing E/W, the RL in plan")
        self.aCoord.setChecked(h.viewCoordOn)
        self.aCoord.setEnabled(h.scaleOn)
        self.aChip = self._act("chip", "Section label", h.setChip, checkable=True,
                               tip="Section label at the top left: azimuth, look direction, width, offset")
        self.aChip.setChecked(h.chipOn)
        self.aInset = self._act("inset", "Section window", lambda on: h.setInset(on=on), checkable=True,
                                tip="Plan window of the section line and slab, shown while a section is drawn (▾ bottom left / "
                                    "top left)")
        self.aInset.setChecked(h.insetOn)
        mi = QMenu(tb)
        self.aInsetBL = mi.addAction("Bottom left", lambda: self._insetPos("bl"))
        self.aInsetTL = mi.addAction("Top left", lambda: self._insetPos("tl"))
        for a in (self.aInsetBL, self.aInsetTL):
            a.setCheckable(True)
        (self.aInsetTL if h.insetPos == "tl" else self.aInsetBL).setChecked(True)
        mi.setTitle("Section window position")
        self.aLogo = self._act("../icon", "QGeo 3D logo", h.setLogo, checkable=True,
                               tip="QGeo 3D logo at the bottom left of the view, opposite the X Y Z axes")
        self.aLogo.setChecked(getattr(h, "logoOn", True))
        self.aLegend = self._act("legend", "Legend", self._legend, checkable=True,
                                 tip="Open legend window")
        db = QToolButton()
        db.setIcon(icon("grid"))
        db.setText("Display")
        db.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonTextBesideIcon)
        db.setPopupMode(QToolButton.ToolButtonPopupMode.InstantPopup)
        db.setToolTip("What is drawn over the view: triangle edges, block model, coordinate grid, scale bar, "
                      "section label and window, logo, legend")
        dm = QMenu(db)
        dm.setToolTipsVisible(True)
        for a in tb.actions()[nDisplay:]:
            tb.removeAction(a)
            dm.addAction(a)
            if a is self.aBlocks or a is self.aCoord:
                dm.addSeparator()
            if a is self.aInset:
                dm.addMenu(mi)
                dm.addSeparator()
        mz = dm.addMenu("Wheel zoom speed")
        mz.setToolTipsVisible(True)
        gz = QActionGroup(mz)
        cur = h.zoomSpeed()
        for v, txt in ((1, "Slow (as Qgis2threejs)"), (2, "Normal"), (3, "Fast"), (5, "Faster"), (8, "Fastest")):
            a = mz.addAction(f"{txt}  ·  {v}×")
            a.setCheckable(True)
            a.setChecked(abs(cur - v) < 1e-6)
            gz.addAction(a)
            a.triggered.connect(lambda _c=False, v=v: h.setZoomSpeed(v))
        db.setMenu(dm)
        tb.addWidget(db)
        tb.addAction(self.aLegend)           # the legend also as its own button, beside Display (on / off)
        self._displayMenu = dm
        tb.addSeparator()

        # Add
        add = QToolButton()
        add.setIcon(icon("add"))
        add.setText("Add")
        add.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonTextBesideIcon)
        add.setPopupMode(QToolButton.ToolButtonPopupMode.InstantPopup)
        m = QMenu(add)
        m.addAction("Wireframe from file (DXF / OBJ / GPKG / Micromine .tridb / Datamine / Surpac)…", self.plugin.addFromFile)
        m.addAction("Wireframe from active layer", self.plugin.addFromActiveLayer)
        m.addSeparator()
        m.addAction("Block model (Micromine .DAT / Datamine .dm / Vulcan .bmf / Surpac .mdl)…", d.loadBlockModelDialog)
        m.addAction("Datamine file (.dm: wireframe, block model or drillholes)…", d.openDatamineDialog)
        m.addAction("Surpac file (.str strings / .dtm surface or solid / .mdl block model)…", d.openSurpacDialog)
        m.addAction("Micromine file (.tridb wireframes / .STR strings / .DAT points, strings or block model / .DHDB)…",
                    d.openMicromineDialog)
        m.addAction("Open Mining Format (.omf) / Leapfrog mesh (.msh)…", d.openOmfDialog)
        m.addAction("Other 3D files (.ts .pl .vs .vo / .stl .ply .off / .xyz / .dwg)…", d.openOtherDialog)
        m.addAction("GIS files: Shapefile / MapInfo .tab .mif / GeoPackage…", d.openGisDialog)
        m.addAction("ArcGIS File Geodatabase (.gdb folder)…", d.openFgdbDialog)
        m.addAction("Drillholes: active layer as snap targets", d.useDrillLayer)
        m.addAction("Drillholes: load Micromine database (.DHDB)…", d.loadDhdbDialog)
        m.addAction("Drillholes from CSV / Excel (collars, surveys, intervals)…", lambda: d.tableDrillholesDialog())
        m.addAction("Block model from CSV / Excel…", lambda: d.tableBlocksDialog())
        m.addSeparator()
        m.addAction("Elevation (DEM) from the web: Copernicus, SRTM, USGS lidar, GA lidar…", d.openDemDialog)
        m.addSeparator()
        m.addAction("Saved wireframes from strings GeoPackage", d.showSavedWireframes)
        add.setMenu(m)
        add.setToolTip("Add data to the 3D view")
        tb.addWidget(add)
        self.aExport = self._act("export", "Export…", lambda: d.exportDialog(),
                                 tip="Export a wireframe, block model or GeoPackage / QGIS layer as Micromine, "
                                     "Datamine, Surpac, DXF, OBJ, CSV, Leapfrog, OMF, Shapefile, ArcGIS File "
                                     "Geodatabase or MapInfo")
        # (the grade-tonnage report is on the block model's right-click menu and in the Blocks tab)
        self._act("pdf", "Section plot (PDF)…", d.sectionPlotDialog,
                  tip="The 3D view with title block and legend on a print layout, saved as PDF")

        self.w.addToolBar(Qt.ToolBarArea.TopToolBarArea, tb)
        self.syncSection()

    def _scaleBar(self, on):
        self.hook.setScaleBar(on)
        if hasattr(self, "aCoord"):
            self.aCoord.setEnabled(on)      # the view coordinate lives inside the scale bar box

    def _insetPos(self, pos):
        self.aInsetBL.setChecked(pos == "bl")
        self.aInsetTL.setChecked(pos == "tl")
        self.hook.setInset(on=True, pos=pos)
        self._mirror(self.aInset, True)

    def _connect(self, sig, slot):
        sig.connect(slot)
        self._conns.append((sig, slot))

    def _toggleKey(self, cb):
        """S / T pressed in the 3D window outside the web view (the page handles them itself)."""
        from qgis.PyQt.QtWidgets import QAbstractSpinBox, QApplication, QComboBox, QLineEdit
        w = QApplication.focusWidget()
        if isinstance(w, (QLineEdit, QAbstractSpinBox, QComboBox)):
            return
        while w is not None:
            if "Web" in w.metaObject().className() or "RenderWidgetHost" in w.metaObject().className():
                return
            w = w.parentWidget()
        cb.setChecked(not cb.isChecked())

    def _mirror(self, action, on):
        try:
            if action.isChecked() != on:
                action.blockSignals(True)
                action.setChecked(on)
                action.blockSignals(False)
        except RuntimeError:            # toolbar already deleted with its window
            pass

    def _stepFromDock(self, v):
        if abs(self.spStep.value() - v) > 1e-9:
            self.spStep.blockSignals(True)
            self.spStep.setValue(v)
            self.spStep.blockSignals(False)

    def _widthFromDock(self, v):
        if abs(self.spWidth.value() - v) > 1e-9:
            self.spWidth.blockSignals(True)
            self.spWidth.setValue(v)
            self.spWidth.blockSignals(False)

    def _draw(self, on):
        self.dock.bDraw.setChecked(on)

    def syncQueryScope(self, scope):
        a = getattr(self, "aQScope", {}).get(scope)
        if a is not None and not a.isChecked():
            a.setChecked(True)

    def _query(self, on):
        if on:
            self._mirror(self.aString, False)
        self.hook.setQueryMode(on)

    def _blocks(self, on):
        for bid in list(self.hook.blockModels):
            self.dock.setBlocksShown(bid, on)
        self.dock._fillWfList()

    def syncSection(self):
        """Called by the panel whenever the section changes."""
        d = self.dock
        self._mirror(self.aDraw, d.bDraw.isChecked())
        hz = getattr(d, "secMode", "vertical") == "horizontal"
        self.lblOff.setText(f" {d.spRL.value():,.1f} mRL " if hz and d.levelOn else " - " if hz else
                            f" {d.offset:+.1f} m ")
        self.lblOff.setToolTip("RL of the horizontal section" if hz else "Offset from the drawn section line")
        self.spWidth.setToolTip("Level thickness" if hz else "Section width")
        if getattr(self, "_hz", None) != hz:                 # the toolbar shows the current kind's controls
            self._hz = hz
            self.aLook.setIcon(icon("plan" if hz else "look"))
            self.aLook.setText("Look down on level" if hz else "Look along section")
            self.aBack.setIcon(icon("down" if hz else "back"))
            self.aFwd.setIcon(icon("up" if hz else "fwd"))
            self.aBack.setText("Step down" if hz else "Step towards viewer")
            self.aFwd.setText("Step up" if hz else "Step away from viewer")
            for a in (self.aLook, self.aBack, self.aFwd):
                a.setToolTip(a.text())
        has = d.hasSection()
        for a in (self.aBack, self.aFwd, self.aLook):
            a.setEnabled(has)
        has_bm = bool(self.hook.blockModels)
        self.aBlocks.setEnabled(has_bm)
        if has_bm:
            self._mirror(self.aBlocks, any(b not in self.hook.hiddenMeshes for b in self.hook.blockModels))

    # ---------------------------------------------------------- status bar
    def _hideDevButton(self):
        """Qgis2threejs shows a warning button that opens the browser developer tools whenever the 3D page logs
        a JavaScript warning or error. Kept hidden (Window ▸ Developer Tools still opens them)."""
        b = getattr(getattr(self.w, "ui", None), "toolButtonConsoleStatus", None)
        if b is None:
            return
        try:
            b.hide()
            b.show = lambda *a: None              # Qgis2threejs calls .show() from Python on each warning
            b.setMaximumWidth(0)
        except RuntimeError:
            pass

    def _buildStatus(self):
        self._hideDevButton()
        sb = self.w.statusBar()
        mono = "font-family:Consolas,monospace; padding:0 6px;"
        self.lblXYZ = QLabel("E —  N —  RL —")
        self.lblXYZ.setStyleSheet(mono)
        self.lblXYZ.setMinimumWidth(300)
        self.lblSrc = QLabel("")
        self.lblSrc.setStyleSheet("color:#6b7b88; padding:0 6px;")
        self.lblMode = QLabel("Navigate")
        self.lblMode.setStyleSheet("padding:0 6px; font-weight:600;")
        self.lblGpu = QLabel("")
        self.lblGpu.setStyleSheet("color:#6b7b88; padding:0 6px;")
        self.status = [self.lblXYZ, self.lblSrc, self.lblMode, self.lblGpu]
        for lab in self.status:
            sb.addPermanentWidget(lab)
        self._gpu = None

    def updateStatus(self, info):
        if not info:
            return
        c = info.get("c")
        if c and len(c) >= 3 and all(isinstance(v, (int, float)) for v in c[:3]):   # (a point off the scene: none)
            from qgis.core import QgsProject
            crs = QgsProject.instance().crs()
            self.lblXYZ.setText(f"E {c[0]:,.1f}  N {c[1]:,.1f}  RL {c[2]:,.1f}  ·  {crs.authid()}")
            self.lblXYZ.setToolTip(f"Cursor in the project coordinate system: {crs.description()}")
        src = info.get("src")
        self.lblSrc.setText({"section": "on section", "surface": "surface", "block": "block", "wireframe": "wireframe",
                             "line": "drillhole / line", "vertex": "snap: string vertex",
                             "drill": "snap: drillhole", "end": "snap: drillhole",
                             "cloud": "point cloud"}.get(src, f"snap: {src}" if src else ""))
        mode = info.get("mode") or "Navigate"
        self.lblMode.setText(mode)
        self._mirror(self.aQuery, mode == "Query")
        if self.hook.queryMode != (mode == "Query"):
            self.hook.queryMode = mode == "Query"
        if self._gpu is None:
            g = self.hook.gpuInfo()
            from ..core.gpu import short_name
            self._gpu = short_name(g.split(" · ")[0]) if g else ""       # the card in a few words; full name in the tip
            with contextlib.suppress(Exception):
                self.lblGpu.setToolTip(g)
        tris = info.get("tris")
        self.lblGpu.setText(f"{self._gpu}  ·  {tris / 1000:,.0f}k tri" if tris is not None and self._gpu else self._gpu)

    def _fillViewMenu(self, m):
        d = self.dock
        m.clear()
        m.addAction("Save current view…", d.saveView)
        views = d._views()
        if views:
            m.addSeparator()
            for i, vw in enumerate(views):
                m.addAction(vw.get("name", f"View {i + 1}"), lambda i=i: d.goView(i))
            m.addSeparator()
            m.addAction("Previous view", lambda: d.stepView(-1))
            m.addAction("Next view", lambda: d.stepView(+1))

    # ------------------------------------------------------------- cleanup
    def _hookDrops(self):
        """Files dropped on the 3D view: ours are opened by the panel, the rest go to Qgis2threejs."""
        from .dropper import DropFilter
        self._dropView = None
        self._dropSig = None
        self._catcher = None
        view = getattr(self.w.ui, "webView", None)
        if view is not None:                         # Qgis2threejs 2.x: the web view is a widget here
            with contextlib.suppress(Exception):
                self._drop = DropFilter(self.dock, on_unknown=getattr(self.w, "fileDropped", None), parent=self.tb)
                view.installEventFilter(self._drop)
                self._dropView = view
            return
        # Qgis2threejs 3.x: the view (often in another process) reports drops through fileDropped(urls);
        # take ours and pass the rest on
        wv = getattr(self.w, "webView", None)
        sig = getattr(wv, "fileDropped", None)
        if sig is None:
            return
        try:
            sig.disconnect(self.w.fileDropped)
        except (TypeError, RuntimeError):
            pass
        sig.connect(self._viewDropped)
        self._dropSig = sig
        # Qgis2threejs 3.3's separate view process doesn't send drops itself: QGeo 3D starts it with a hook
        # (core/q2tpatch.apply_view_drops) that sends each drop back as an event
        self._dropEv = None
        srv = getattr(wv, "socketServer", None)
        if srv is not None:
            from ..core import q2tpatch

            def _event(method, params, payload):
                if method == q2tpatch.DROP_EVENT:
                    from qgis.PyQt.QtCore import QUrl
                    urls = [QUrl.fromLocalFile(p) for p in (params or {}).get("paths", []) if p]
                    # after this returns, never from here: the event is handed over in the middle of reading the
                    # view's socket, and until that is done the view can't answer - the file was read, but its
                    # wireframe never drawn (nobody could say the scene was ready)
                    QTimer.singleShot(0, lambda: self._viewDropped(urls))

            with contextlib.suppress(Exception):
                srv.eventReceived.connect(_event)
                self._dropEv = (srv, _event)
            if q2tpatch.view_drops_on(wv) or (q2tpatch.apply_view_drops() and getattr(wv, "viewProcess", 1) is None):
                return                                   # drops arrive as events: no catcher needed
        # a view process started before the hook (QGeo 3D loaded with the 3D window open): catch drops ourselves
        cont = getattr(self.w.ui, "webViewContainer", None)
        if cont is not None:
            from .dropper import ViewDropCatcher
            try:
                self._catcher = ViewDropCatcher(self.w, cont, self._viewDropped)
            except Exception as e:
                from ..core.q2thook import log
                log(f"Drop catcher not available: {e}")

    def _viewDropped(self, urls):
        from .dropper import ALL, ext
        paths = []
        for u in urls:
            p = u.toLocalFile() if hasattr(u, "toLocalFile") else str(u)
            paths.append(p)
        ours = [p for p in paths if p and ext(p) in ALL]
        others = [u for u, p in zip(urls, paths) if not (p and ext(p) in ALL)]
        if others:
            self.w.fileDropped(others)
        if ours:
            self.dock.openDropped(ours)

    # ------------------------------------------------------------------ notices in the 3D window
    def _buildMsgBar(self):
        """QGeo 3D's notices (editing off, saved, could not ...) along the top of the 3D view, as in QGIS: a
        QGIS message bar laid over the view, there only while it has a message."""
        from qgis.gui import QgsMessageBar
        from qgis.PyQt.QtCore import QObject, QEvent
        host = self.w.centralWidget() or self.w
        bar = self.msgBar = QgsMessageBar(host)
        bar.setSizePolicy(bar.sizePolicy().horizontalPolicy(), bar.sizePolicy().verticalPolicy())

        class _Fit(QObject):
            def eventFilter(s, obj, ev):
                if ev.type() in (QEvent.Type.Resize, QEvent.Type.Show):
                    self._fitMsgBar()
                return False
        self._fit = _Fit(host)
        host.installEventFilter(self._fit)
        self._fitMsgBar()

    def _fitMsgBar(self):
        bar = getattr(self, "msgBar", None)
        if bar is None:
            return
        try:
            host = bar.parentWidget()
            bar.setGeometry(0, 0, host.width(), max(bar.sizeHint().height(), 30))
            bar.raise_()
        except RuntimeError:
            pass

    def pushMessage(self, text, level, duration):
        """A notice shown in the 3D window (while it is on screen)."""
        bar = getattr(self, "msgBar", None)
        try:
            if bar is None or not self.w.isVisible() or self.w.isMinimized():
                return False
            bar.pushMessage("QGeo 3D", text, level, duration)
            self._fitMsgBar()
            QTimer.singleShot(0, self._fitMsgBar)
            return True
        except RuntimeError:                       # the window is going
            return False

    def _legend(self, on):
        from .legendwin import LegendWindow
        lw = getattr(self, "_legendWin", None)
        if on:
            if lw is None:
                lw = self._legendWin = LegendWindow(self.plugin, self.w)
                lw.onClosed = lambda: self._mirror(self.aLegend, False)
            lw.show()
            lw.raise_()
        elif lw is not None:
            lw.close()

    def remove(self):
        bar = getattr(self, "msgBar", None)
        if bar is not None:
            with contextlib.suppress(Exception):
                (bar.parentWidget() or self.w).removeEventFilter(self._fit)
                bar.clearWidgets()
                bar.deleteLater()
            self.msgBar = None
        lw = getattr(self, "_legendWin", None)
        if lw is not None:
            with contextlib.suppress(Exception):
                lw.onClosed = None
                lw.hide()
                lw.stop()
                lw.deleteLater()
            self._legendWin = None
        c = getattr(self, "_catcher", None)
        if c is not None:
            with contextlib.suppress(Exception):
                c.remove()
            self._catcher = None
        try:
            if getattr(self, "_dropView", None) is not None:
                self._dropView.removeEventFilter(self._drop)
            if getattr(self, "_dropSig", None) is not None:
                self._dropSig.disconnect(self._viewDropped)
                self._dropSig.connect(self.w.fileDropped)
            ev = getattr(self, "_dropEv", None)
            if ev is not None:
                self._dropEv = None
                ev[0].eventReceived.disconnect(ev[1])
        except (RuntimeError, TypeError):
            pass
        # (the in-view button bar is NOT switched back on here: this runs when the plugin reloads or the window is
        #  re-dressed, after the new toolbar has hidden it - it then stayed on top of the view)
        for sig, slot in self._conns:
            try:
                sig.disconnect(slot)
            except (TypeError, RuntimeError):
                pass
        self._conns = []
        for sc in getattr(self, "_keys", []):
            with contextlib.suppress(RuntimeError):
                sc.setEnabled(False)
                sc.deleteLater()
        self._keys = []
        try:
            sb = self.w.statusBar()
            for lab in self.status:
                sb.removeWidget(lab)
                lab.deleteLater()
            self.w.removeToolBar(self.tb)
            self.tb.deleteLater()
        except RuntimeError:            # window already gone
            pass
