# -*- coding: utf-8 -*-
"""QGeo 3D dock panel: wireframes, camera, sections."""

import contextlib
import json
import os
import sys
import re

import numpy as np

from qgis.PyQt.QtCore import QSettings, Qt, QTimer
from qgis.PyQt.QtGui import QColor, QIcon
from qgis.PyQt.QtWidgets import (QAbstractItemView, QCheckBox, QComboBox, QDockWidget, QFrame, QInputDialog, QListWidget, QListWidgetItem, QDoubleSpinBox, QFileDialog, QFormLayout, QGridLayout, QHBoxLayout, QLabel, QLineEdit, QMenu, QPushButton, QToolButton, QScrollArea, QSpinBox, QTabWidget, QTableWidget, QTableWidgetItem,
                                 QVBoxLayout, QWidget, QStyledItemDelegate)
from qgis.core import Qgis, QgsApplication, QgsGeometry, QgsIconUtils, QgsPointXY, QgsProject, QgsVectorLayer, QgsWkbTypes

from ..core.q2thook import is_protected, log, sandbox_dir
from ..core.section import Section
from ..core.strings import (StringStore, delete_section, layer_polylines, load_sections, load_wireframes,
                            polyline_payload, save_section, save_wireframe, string_records)
from ..core import wireframing
from ..core.crs import open_gpkg_layer
from .maptools import SectionLineTool
from .tools import LeapfrogMixin, ToolsMixin
from . import panelwidgets as _pw
from ..core.compat import enum as _enum
from ..core.compat import gdal_soft

DRILL_COLOR = "#d24bff"
STRING_COLOR = "#ffd400"


def work_dir():
    return os.path.join(os.path.dirname(sandbox_dir()), "work")


OUT_KEY_MODE = "/QGeo3D/importOutMode"      # GeoPackages: ask | work (= read-only). (Older: project / source / custom)
OUT_DEFAULT = "ask"                          # default: each import asks - save as a GeoPackage, or read-only
OUT_KEY_DIR = "/QGeo3D/importOutDir"         # the custom folder of the default location
LOC_KEY = "/QGeo3D/saveLocation"             # where every Save As starts: project | source | custom
LOC_DEFAULT = "project"
COORD_FIELDS = {"EAST", "NORTH", "RL", "_EAST", "_NORTH", "_RL", "X", "Y", "Z", "XC", "YC", "ZC", "EASTING",
                "NORTHING", "ELEVATION", "ELEV", "_GEOM_X", "_GEOM_Y", "_GEOM_Z", "XCENTRE", "YCENTRE", "ZCENTRE"}
BM_GPKG_KEY = "/QGeo3D/blockGpkgMode"            # converted files (block models, grids): ask | never (read-only)
SUBDIR = "QGeo 3D data"                         # subfolder for the project / source-file choices
OLD_SUBDIR = "QGIS2Three4 data"                  # kept when it already exists (data from before the rename)


def _subdir(base):
    """<base>/QGeo 3D data. (Files already saved in an older "QGIS2Three4 data" folder stay there; projects
    refer to them by their full path.)"""
    return os.path.join(base, SUBDIR)


OUT_MODES = [("ask", "Ask: save as a GeoPackage, or read-only"), ("work", "Read-only")]
CONV_MODES = [("ask", "Ask: convert, or read-only"), ("never", "Read-only")]
LOC_MODES = [("project", "Project folder (\"QGeo 3D data\" subfolder)"), ("source", "Next to the imported file"),
             ("custom", "Custom folder…")]


def _migrate_import_settings():
    """Settings from before 11 Dec 2026: a folder chosen as the GeoPackage setting becomes the default location
    (every import then asks); "always convert" block models become "ask"."""
    from qgis.PyQt.QtCore import QSettings
    st = QSettings()
    old = st.value(OUT_KEY_MODE, OUT_DEFAULT) or OUT_DEFAULT
    if old in ("project", "source", "custom"):
        if not st.value(LOC_KEY, ""):
            st.setValue(LOC_KEY, old)
        st.setValue(OUT_KEY_MODE, "ask")
    if (st.value(BM_GPKG_KEY, "ask") or "ask") not in ("ask", "never"):
        st.setValue(BM_GPKG_KEY, "ask")


def _row(*widgets):
    h = QHBoxLayout()
    h.setContentsMargins(0, 0, 0, 0)
    for w in widgets:
        h.addWidget(w)
    return h


class _NameDelegate(QStyledItemDelegate):
    """In-place rename in the Wireframing list (F2, or click a selected item): the editor shows the bare
    name, and the new name is written to the strings / wireframes GeoPackage."""

    def __init__(self, dock):
        super().__init__(dock.lstStrings)
        self.dock = dock

    def setEditorData(self, editor, index):
        editor.setText(index.data(Qt.ItemDataRole.UserRole + 1) or "")
        editor.selectAll()

    def setModelData(self, editor, model, index):
        key, text = index.data(Qt.ItemDataRole.UserRole), editor.text()
        QTimer.singleShot(0, lambda: self.dock.renameItem(key, text))


class Q2T4Dock(ToolsMixin, LeapfrogMixin, QDockWidget):

    def __init__(self, plugin):
        super().__init__("QGeo 3D")
        self.setObjectName("QGeo3DDock")
        self.plugin = plugin
        self.iface = plugin.iface
        self.hook = plugin.hook
        self.canvas = self.iface.mapCanvas()

        self.baseSection = None     # as drawn
        self.offset = 0.0           # current step offset from base (m, + = away from viewer)
        self.secMode = "vertical"   # the one section is vertical (a line on the map) or horizontal (an RL)
        self.levelOn = False        # a horizontal section is cut (at spRL)

        # canvas overlays (not layers: nothing is added to the project)
        self.rbSlab = QgsRubberBand_(self.canvas, Qgis.GeometryType.Polygon, QColor(232, 52, 28, 40), QColor(232, 52, 28, 160), 1)
        self.rbLine = QgsRubberBand_(self.canvas, Qgis.GeometryType.Line, None, QColor(232, 52, 28, 230), 2)

        self.rbStrings = QgsRubberBand_(self.canvas, Qgis.GeometryType.Line, None, QColor(230, 170, 0, 255), 2)
        self.rbStrings.setIcon(_enum("QgsRubberBand.IconType.ICON_CIRCLE", "QgsRubberBand.ICON_CIRCLE"))
        self.rbStrings.setIconSize(5)

        self.tool = SectionLineTool(self.canvas)
        self.tool.sectionDrawn.connect(self._onSectionDrawn)

        self.store = StringStore(self)
        self.store.changed.connect(self.refreshStrings)
        self.store.changed.connect(self._strChanged)               # strings undo steps
        self.store.changed.connect(self._wireStoreEdit)            # its pencil makes it the active layer
        self.store.changed.connect(self._autoRebuildSoon)          # wireframes follow their strings
        self.hook.itemsChanged.connect(self._wfBaselineSoon)       # (what their strings were when shown)
        self.store.changed.connect(self._rememberStore)            # the project keeps which strings file it uses
        self._lastProjectCrs = QgsProject.instance().crs()
        QgsProject.instance().crsChanged.connect(self._projectCrsChanged)
        QgsProject.instance().cleared.connect(self._projectCleared)
        self.drillLayerId = None

        self._build()
        self._unitSuffixes()
        self._tonnageUi()
        QgsProject.instance().readProject.connect(lambda *_a: QTimer.singleShot(0, self._tonnageUi))
        QgsProject.instance().cleared.connect(lambda: QTimer.singleShot(0, self._tonnageUi))
        QgsProject.instance().writeProject.connect(self._relativeFilePaths)
        self._hookToolAvailability()

        # JS -> Python events (finished strings, mode changes) are polled
        self.pollTimer = QTimer(self)
        self.pollTimer.setInterval(200)
        self.pollTimer.timeout.connect(self._poll)
        self.pollTimer.start()

        # show strings already saved for this project
        QTimer.singleShot(0, self._openExisting)

    def _openExisting(self):
        try:
            dp = self.defaultGpkg()
            if self._defaultDropped():
                return                                  # removed from the 3D view: not opened again
            if self.store.layer is None and os.path.exists(dp):
                self.ensureStore(create=False)          # opening the project writes nothing
        except Exception as e:
            log(f"Could not open strings GeoPackage: {e}")

    # ------------------------------------------------------------------ ui
    def _page(self, *sections, stretch_last=False):
        body = QWidget()
        body.setObjectName("q3dPage")
        v = QVBoxLayout(body)
        v.setContentsMargins(4, 4, 4, 4)
        v.setSpacing(6)
        for i, s in enumerate(sections):
            v.addWidget(s, 1 if (stretch_last and i == len(sections) - 1) else 0)
        if not stretch_last:
            v.addStretch(1)
        sa = QScrollArea()
        sa.setWidgetResizable(True)
        sa.setFrameShape(QFrame.Shape.NoFrame)
        sa.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        sa.setWidget(body)
        return sa, body

    def _addMenu(self):
        """Everything the panel can open, in one menu (also on the 3D toolbar's Add ▾)."""
        m = QMenu(self)
        for text, ic, slot in (
                ("Wireframe from file…", "open", self.plugin.addFromFile),
                ("Wireframe from active layer", "/mActionAddOgrLayer.svg", self.plugin.addFromActiveLayer),
                (None, None, None),
                ("Micromine file (.tridb / .STR / .DAT / .DHDB)…", None, self.openMicromineDialog),
                ("Datamine file (.dm)…", None, self.openDatamineDialog),
                ("Surpac file (.str / .dtm / .mdl)…", None, self.openSurpacDialog),
                ("Leapfrog / OMF (.omf)…", None, getattr(self, "openOmfDialog", None)),
                ("Other 3D files (.ts .pl .vs .vo / .stl .ply .off / .xyz / .dwg)…", None, self.openOtherDialog),
                (None, None, None),
                ("Block model (.DAT / .dm / .bmf / .mdl)…", "blocks", self.loadBlockModelDialog),
                ("Block model from GeoPackage…", "/mIconGeoPackage.svg", lambda: self.loadBlockModelGpkgDialog()),
                ("Block model from CSV / Excel…", "/mActionOpenTable.svg", lambda: self.tableBlocksDialog()),
                ("Block model from active point layer", "/mActionAddOgrLayer.svg", self.loadBlockModelActiveLayer),
                (None, None, None),
                ("Drillholes: Micromine .DHDB…", None, self.loadDhdbDialog),
                ("Drillholes from CSV / Excel…", "/mActionOpenTable.svg", lambda: self.tableDrillholesDialog()),
                (None, None, None),
                ("Point cloud (.las / .laz)…", "/mIconPointCloudLayer.svg", self.openPointCloudDialog),
                ("Point cloud from active layer", "/mIconPointCloudLayer.svg", self.loadPointCloudActiveLayer),
                ("Grid (.grd) → raster…", "/mIconRaster.svg", self.openGridDialog),
                ("Line database (.gdb) → points / lines…", "/mIconPointLayer.svg", self.openGdbDialog),
                (None, None, None),
                ("Elevation (DEM) from the web: Copernicus, SRTM, USGS lidar, GA lidar…", "/mIconRasterLayer.svg",
                 self.openDemDialog),
                (None, None, None),
                ("Saved wireframes (strings GeoPackage)", None, self.showSavedWireframes)):
            if text is None:
                m.addSeparator()
                continue
            if slot is None:
                continue
            a = m.addAction(_pw.icon(ic) if ic else QIcon(), text)
            a.triggered.connect(lambda _=False, f=slot: f())
        return m

    def _build(self):
        """Inspector: Objects · Section · Blocks · Strings · Query tabs, each a column of
        collapsible sections. View/camera controls live on the 3D window's toolbar."""
        P = _pw
        self._remember = {}

        def section(key, title, expanded=True, tools=()):
            s = P.Section(title, expanded, tools)
            self._remember["sec_" + key] = s
            return s

        # ================================================================ Objects
        bAdd = QPushButton(P.icon("add"), "Add")
        bAdd.setProperty("role", "primary")
        bAdd.setToolTip("Open a wireframe, block model, drillholes, strings or points - or drop files on the 3D view")
        bAdd.setMenu(self._addMenu())
        bAdd.setMinimumWidth(bAdd.fontMetrics().horizontalAdvance("Add") + 64)   # room for icon + menu arrow
        bExp = QPushButton(P.icon("export"), "Export…")
        bExp.setToolTip("Write the selected wireframe / block model, or any GeoPackage / QGIS layer, as Micromine, "
                        "Datamine, Surpac, Leapfrog, OMF, DXF, OBJ or CSV")
        bExp.clicked.connect(lambda: self.exportDialog())

        sObj = section("objects", "In the 3D view")
        sObj.add(P.hrow(bAdd, bExp, None))
        self.lstWf = QListWidget()
        self.lstWf.setMinimumHeight(150)
        self.lstWf.setAlternatingRowColors(True)
        self.lstWf.setToolTip("Tick to show, untick to hide. Double-click to zoom to it.")
        self.lstWf.itemChanged.connect(self._wfItemChanged)
        self.lstWf.itemDoubleClicked.connect(self._wfZoom)
        self.lstWf.itemClicked.connect(self._objClicked)
        self.lstWf.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.lstWf.customContextMenuRequested.connect(self._objListMenu)
        sObj.add(self.lstWf, 1)
        self.cbEdges = QCheckBox("Triangle edges")
        self.cbEdges.setChecked(True)
        self.cbEdges.toggled.connect(self.hook.setEdgesVisible)
        tAll = P.tool("/mActionShowAllLayers.svg", "Show all", lambda: self._wfSetAll(True))
        tNone = P.tool("/mActionHideAllLayers.svg", "Hide all", lambda: self._wfSetAll(False))
        tZoom = P.tool("zoom", "Zoom to the selected item",
                       lambda: self.lstWf.currentItem() and self._wfZoom(self.lstWf.currentItem()))
        tCrs = P.tool("/mActionSetProjection.svg", "Coordinate system of the selected item's file - change it if it "
                      "was set wrong on import", self.changeCrs)
        tRem = P.tool("/mActionRemoveLayer.svg", "Remove the selected item from the 3D view (files and GeoPackages "
                      "are not touched)", self._wfRemove)
        tClr = P.tool("delete", "Clear all wireframes from the 3D view", self.hook.clear)
        sObj.add(P.hrow(tAll, tNone, tZoom, tCrs, tRem, None, self.cbEdges, tClr))
        self._objTools = [tAll, tNone, tZoom, tCrs, tRem, tClr]
        self.sObj = sObj
        self.hook.itemsChanged.connect(self._fillWfList)
        self.hook.itemsChanged.connect(lambda: QTimer.singleShot(0, self._watchBmStyles))
        def _added(layers=(), *_):
            QTimer.singleShot(0, self._watchBmStyles)
            ids = [ly.id() for ly in (layers or [])]
            QTimer.singleShot(0, lambda: self._q2tAddNew(ids))        # into the open 3D window's list
        self._onLayersAdded = _added
        QgsProject.instance().layersAdded.connect(self._onLayersAdded)
        QTimer.singleShot(0, lambda: P.fit_combos(self))      # every drop-down shrinks with the panel
        QgsProject.instance().layersWillBeRemoved.connect(self._q2tDropGone)     # ... and out of it
        self.hook.itemsChanged.connect(self._updateHud)

        # drillholes
        sDh = section("drill", "Drillholes: styles and labels")
        self.sDh = sDh
        self.cbDhLayer = QComboBox()
        self.cbDhLayer.setToolTip("Drillhole / channel layer to style: the line layers in the 3D view (Objects list). "
                                  "Clicking one in the list above, or right-click ▸ Styles and labels, picks it here. "
                                  "Its interval ends snap in the 3D view.")
        self.cbDhLayer.addItem("(none)", None)
        self.cbDhLayer.currentIndexChanged.connect(self._dhLayerChosen)
        bDhClr = P.tool("delete", "Stop styling / labelling the drillhole layer", self.clearDrill)
        sDh.add(P.hrow(QLabel("Layer"), self.cbDhLayer, bDhClr, stretch_at=1))
        self.lblDrill = P.hint("Pick a drillhole layer - or click one in the list above")
        sDh.add(self.lblDrill)
        self.cbDhField = QComboBox()
        self.cbDhField.setToolTip("Field the interval tubes are coloured by (grade classes for Au, quantiles for "
                                  "other numbers, one colour per code)")
        self.cbDhTubes = QCheckBox("Tubes")
        self.cbDhTubes.setToolTip("Draw the intervals as coloured tubes")
        self.spDhRad = QDoubleSpinBox()
        self.spDhRad.setRange(0.05, 50)
        self.spDhRad.setDecimals(2)
        self.spDhRad.setValue(0.6)
        self.spDhRad.setPrefix("radius ")
        self.spDhRad.setSuffix(" m")
        self.spDhRad.setToolTip("Tube radius")
        self.cbDhIds = QCheckBox("Hole IDs")
        self.cbDhIds.setToolTip("Hole ID at the top of each hole")
        self.cbDhGrade = QCheckBox("Values")
        self.cbDhGrade.setToolTip("Value of the colour field at each interval (on the section when one is set)")
        bDhApply = QPushButton("Apply to 3D view")
        bDhApply.setProperty("role", "primary")
        bDhApply.setToolTip("Draw the drillholes with these colours, tubes and labels")
        bDhApply.clicked.connect(self.drillDisplay)
        self.bDhApply = bDhApply
        f = QFormLayout()
        f.setFieldGrowthPolicy(QFormLayout.FieldGrowthPolicy.AllNonFixedFieldsGrow)
        self.bDhColours = QPushButton("Colours…")
        self.bDhColours.setToolTip("Edit the colour ranges / categories, colours and labels for this field")
        self.bDhColours.clicked.connect(self.openDhColours)
        f.addRow("Colour by", P.hrow(self.cbDhField, self.bDhColours, stretch_at=0))
        f.addRow("Show", P.hrow(self.cbDhTubes, self.spDhRad, None))
        f.addRow("Labels", P.hrow(self.cbDhIds, self.cbDhGrade, None))
        sDh.add(f)
        sDh.add(P.hrow(bDhApply, None))          # under the options, on the left where it is seen
        self.lblDhLegend = QLabel("")
        self.lblDhLegend.setWordWrap(True)
        self.lblDhLegend.setTextFormat(Qt.TextFormat.RichText)
        sDh.add(self.lblDhLegend)

        # where imports write
        sOut = section("output", "Import settings", expanded=False)
        from qgis.PyQt.QtCore import QSettings
        _migrate_import_settings()
        self.cbOut = QComboBox()
        for k, lab in OUT_MODES:
            self.cbOut.addItem(lab, k)
        self.cbOut.setCurrentIndex(max(0, self.cbOut.findData(QSettings().value(OUT_KEY_MODE, OUT_DEFAULT) or OUT_DEFAULT)))
        self.cbOut.setToolTip("Imports that become a GeoPackage (drillholes, strings, points, wireframes): ask each "
                              "time - a new GeoPackage, added to one you have, or read-only - or always read-only "
                              "(nothing written; read from the file again when the project opens)")
        self.cbOut.currentIndexChanged.connect(self._outModeChanged)
        self.cbBmGpkg = QComboBox()
        for k, lab in CONV_MODES:
            self.cbBmGpkg.addItem(lab, k)
        self.cbBmGpkg.setCurrentIndex(max(0, self.cbBmGpkg.findData(QSettings().value(BM_GPKG_KEY, "ask") or "ask")))
        self.cbBmGpkg.setToolTip("Files that can be converted - block models (to a GeoPackage of block centres) and "
                                 "grids (to a GeoTIFF): ask each time, or always read-only (shown from the file as it "
                                 "is, nothing written). The original file is never changed.")
        self.cbBmGpkg.currentIndexChanged.connect(
            lambda _=0: QSettings().setValue(BM_GPKG_KEY, self.cbBmGpkg.currentData()))
        self.cbLoc = QComboBox()
        for k, lab in LOC_MODES:
            self.cbLoc.addItem(lab, k)
        self.cbLoc.setCurrentIndex(max(0, self.cbLoc.findData(QSettings().value(LOC_KEY, LOC_DEFAULT) or LOC_DEFAULT)))
        self.cbLoc.setToolTip("Where every Save As starts (imports, Load into QGIS, editable copies, conversions). "
                              "The Save As window always comes up - this is only the folder it opens in.")
        self.cbLoc.currentIndexChanged.connect(self._locChanged)
        bOut = P.tool("/mActionFileOpen.svg", "Choose the custom folder", self._chooseOutDir)
        f = QFormLayout()
        f.addRow("GeoPackages", self.cbOut)
        f.addRow("Converted files", self.cbBmGpkg)
        f.addRow("Default location", P.hrow(self.cbLoc, bOut, stretch_at=0))
        sOut.add(f)
        self.lblOut = P.PathLabel("")
        sOut.add(self.lblOut)
        self._outLabel()
        self.sOut = sOut

        # ================================================================ Section
        sSec = section("section", "Section line")
        self.bDraw = QPushButton(P.icon("section"), "Draw on map")
        self.bDraw.setCheckable(True)
        self.bDraw.setProperty("role", "primary")
        self.bDraw.setToolTip("Click A then B on the map canvas (snapping applies). Right-click/Esc cancels.")
        self.bDraw.toggled.connect(self._toggleDraw)
        self.canvas.mapToolSet.connect(self._mapToolChanged)
        bSel = QPushButton("Use selected line")
        bSel.setToolTip("First to last vertex of the selected line feature in the active layer")
        bSel.clicked.connect(self._useSelectedLine)
        self.bDraw3D = QPushButton(P.icon("section3d"), "Draw in 3D")
        self.bDraw3D.setCheckable(True)
        self.bDraw3D.setToolTip("Cut the section in the 3D view. Plan view: click A then B for a vertical section. "
                                "Side view: click the RL for a horizontal one. Oblique view: you're asked which. "
                                "Snapping applies; Esc cancels.")
        self.bDraw3D.toggled.connect(self.drawSection3D)
        bClr = P.tool("delete", "Clear the section", self.clearSection)
        sSec.add(P.flow(self.bDraw, self.bDraw3D, bSel, bClr))          # (wraps in a narrow panel)
        self.cbSecKind = QComboBox()
        self.cbSecKind.addItem(P.icon("section"), "Vertical", "vertical")
        self.cbSecKind.addItem(P.icon("plan"), "Horizontal (level plan)", "horizontal")
        self.cbSecKind.setToolTip("One section at a time: vertical (a line on the map, looked along) or horizontal "
                                  "(an RL, looked down on). Draw in 3D picks it from the view: plan view cuts a "
                                  "vertical section, a side view a horizontal one; an oblique view asks.")
        self.cbSecKind.currentIndexChanged.connect(lambda _i: self.setSecMode(self.cbSecKind.currentData()))
        self.spRL = QDoubleSpinBox()
        self.spRL.setRange(-20000.0, 20000.0)
        self.spRL.setDecimals(1)
        self.spRL.setSuffix(" mRL")
        self.spRL.setKeyboardTracking(False)
        self.spRL.setToolTip("Elevation of the middle of the horizontal section")
        self.spRL.valueChanged.connect(lambda _v: self._rlEdited())
        self.spRL.editingFinished.connect(lambda: self._rlEdited() if not self.levelOn else None)
        self.bMidRL = P.tool("recentre", "Set the RL to the middle of what's showing in the 3D view",
                             lambda *_: self.levelFromView())
        self.rlRow = QWidget()                      # a widget, so the row can be shown / hidden with the kind
        self.rlRow.setLayout(P.hrow(QLabel("RL"), self.spRL, self.bMidRL, stretch_at=1))
        self.rlRow.layout().setContentsMargins(0, 0, 0, 0)
        sSec.add(P.hrow(QLabel("Kind"), self.cbSecKind, stretch_at=1))
        sSec.add(self.rlRow)
        self.lblInfo = P.card("No section")
        sSec.add(self.lblInfo)

        self.spWidth = QDoubleSpinBox()
        self.spWidth.setRange(0.1, 100000)
        self.spWidth.setDecimals(1)
        self.spWidth.setValue(self._lastSecWidth())        # the last one used (20 m the first time)
        self.spWidth.setSuffix(" m")
        self.spWidth.setToolTip("Total section width (half either side of the section line)")
        self.spWidth.valueChanged.connect(self._update)
        self.spWidth.valueChanged.connect(self._keepSecWidth)
        self.spStep = QDoubleSpinBox()
        self.spStep.setRange(0.0, 100000)            # 0 = auto: half the section width
        self.spStep.setDecimals(1)
        self.spStep.setSuffix(" m")
        self.spStep.setSpecialValueText("Auto (½ width)")
        self.spStep.setToolTip("How far the step buttons move the section (◀ / ▶) or level (▼ / ▲). Auto (the lowest "
                               "value, type 0): half the width / thickness, so each step overlaps the last by half. "
                               "Or type a distance.")
        from qgis.PyQt.QtCore import QSettings as _QS
        try:
            self.spStep.setValue(float(_QS().value("/QGeo3D/sectionStep", 0.0)))
        except (TypeError, ValueError):
            self.spStep.setValue(0.0)
        self.spStep.valueChanged.connect(lambda v: _QS().setValue("/QGeo3D/sectionStep", float(v)))
        self.spStep.valueChanged.connect(lambda _v: self._update())
        g2 = QGridLayout()
        g2.setContentsMargins(0, 0, 0, 0)
        self.lblWidth = QLabel("Width")
        g2.addWidget(self.lblWidth, 0, 0)
        g2.addWidget(self.spWidth, 0, 1)
        g2.addWidget(QLabel("Step"), 0, 2)
        g2.addWidget(self.spStep, 0, 3)
        g2.setColumnStretch(1, 1)
        g2.setColumnStretch(3, 1)
        sSec.add(g2)

        bBack = self.bSecBack = QPushButton(P.icon("back"), "")
        bBack.setToolTip("Move the section towards the viewer by one step")
        bBack.clicked.connect(lambda: self.step(-1))
        self.lblOffset = QLabel("offset 0.0 m")
        self.lblOffset.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.lblOffset.setStyleSheet("font-weight:600")
        bFwd = self.bSecFwd = QPushButton(P.icon("fwd"), "")
        bFwd.setToolTip("Move the section away from the viewer by one step")
        bFwd.clicked.connect(lambda: self.step(+1))
        bLook = self.bSecLook = QPushButton(P.icon("look"), "Look along")
        bLook.setToolTip("Turn the 3D view to look along the section, keeping the zoom and orbit point - click "
                         "again for the other side")
        bLook.clicked.connect(lambda: self.lookSection())
        sSec.add(P.hrow(bBack, self.lblOffset, bFwd, bLook, stretch_at=1))

        self.cbClip = QCheckBox("Clip 3D view to section")
        self.cbClip.setChecked(True)
        self.cbClip.toggled.connect(self._update)
        self.cbEnds = QCheckBox("Limit to line ends")
        self.cbEnds.toggled.connect(self._update)
        self.cbFrame = QCheckBox("Section frame")
        from qgis.PyQt.QtCore import QSettings as _QSf
        self.cbFrame.setChecked(str(_QSf().value("/QGeo3D/sectionFrame", "true")).lower() in ("true", "1"))
        self.cbFrame.toggled.connect(lambda on: _QSf().setValue("/QGeo3D/sectionFrame", bool(on)))   # (kept)
        self.cbFrame.toggled.connect(self._update)
        sSec.add(P.hrow(self.cbClip, self.cbFrame, None))
        sSec.add(P.hrow(self.cbEnds, None))
        self._secModeUi()

        sSaved = section("savedsec", "Saved sections")
        self._buildSavedSections(sSaved)
        sViews = section("views", "Saved views")
        sViews.add(self._buildViews())
        sPlan = section("planning", "Drillhole planning", expanded=False)
        from .planning import Planner
        self.planner = Planner(self)
        self.planner.build(sPlan)

        # ================================================================ Blocks
        sBm = section("blocks", "Block model")
        bBm = QPushButton(P.icon("open"), "Load block model…")
        bBm.setProperty("role", "primary")
        bBm.setToolTip("Micromine .DAT, Datamine .dm, Vulcan .bmf or Surpac .mdl block model (read only). "
                       "Also GeoPackage / shapefile point layers of block centres. Sub-blocked and rotated models are supported.")
        bBm.clicked.connect(self.loadBlockModelDialog)
        bBmCsv = P.tool("/mActionOpenTable.svg", "Block model from CSV / Excel", lambda: self.tableBlocksDialog())
        bBmLyr = P.tool("/mActionAddOgrLayer.svg", "Block model from the active point layer (block centres, "
                        "e.g. a GeoPackage)", self.loadBlockModelActiveLayer)
        bBmGpkg = P.tool("/mIconGeoPackage.svg", "Block model from GeoPackage: choose from the block-centre "
                         "GeoPackages in the work / output / project folders, or browse", lambda: self.loadBlockModelGpkgDialog())
        sBm.add(P.hrow(bBm, bBmGpkg, bBmCsv, bBmLyr, None))
        self.cbBmField = QComboBox()
        self.cbBmField.currentIndexChanged.connect(lambda _=0: self._bmUpdate())
        # filters: rows of field / comparison / value - any fields, all rows must hold (see _bmFilters)
        self.bmFilterBox = QWidget()
        self._bmFilterLay = QVBoxLayout(self.bmFilterBox)
        self._bmFilterLay.setContentsMargins(0, 0, 0, 0)
        self._bmFilterLay.setSpacing(2)
        self._bmFilterRows = []
        self._bmAddFilterRow()
        self.cbBmAir = QCheckBox("Hide")
        self.cbBmAir.setChecked(True)
        self.cbBmAir.setToolTip("Hide air, mined-out, void or other blocks matching the rule")
        self.cbBmAir.toggled.connect(lambda _=0: self._bmUpdate())
        self.leBmHide = QLineEdit()
        self.leBmHide.setPlaceholderText("e.g. density <= 0 or rock = 3")
        self.leBmHide.setToolTip("Blocks matching any part are hidden. Parts: <field> <op> <number>, "
                                 "ops = == != < <= > >=, joined with 'or' or commas.\n"
                                 "Examples: density <= 0 · insitu_pct <= 0 · rock = 3 or rock = 4 · void = 1")
        self.leBmHide.editingFinished.connect(self._bmUpdate)
        self.bBmHide = QToolButton()
        self.bBmHide.setIcon(_pw.icon("/mActionOptions.svg"))
        self.bBmHide.setAutoRaise(True)
        self.bBmHide.setStyleSheet("QToolButton::menu-indicator { image: none; }")
        self.bBmHide.setToolTip("Suggested rules from this model's fields")
        self.bBmHide.setPopupMode(QToolButton.ToolButtonPopupMode.InstantPopup)
        self.bBmHide.setMenu(QMenu(self.bBmHide))
        self.bBmHide.menu().aboutToShow.connect(self._fillHideMenu)
        self.spBmOp = QDoubleSpinBox()
        self.spBmOp.setRange(0.1, 1.0)
        self.spBmOp.setSingleStep(0.1)
        self.spBmOp.setValue(1.0)
        self.spBmOp.setToolTip("Opacity of the blocks")
        self.spBmOp.editingFinished.connect(self._bmUpdate)
        self.cbBmDisplay = QComboBox()
        self.cbBmDisplay.addItem("Solid blocks", "solid")
        self.cbBmDisplay.addItem("Outlines on section", "outline")
        self.cbBmDisplay.addItem("Solid + outlines", "both")
        self.cbBmDisplay.setToolTip("Outlines: each block cut by the section line, drawn as its outline "
                                    "shrunk towards its centre and coloured by class (needs a section)")
        self.cbBmDisplay.currentIndexChanged.connect(lambda _=0: self._bmDisplayChanged())
        self.spBmShrink = QSpinBox()
        self.spBmShrink.setRange(0, 50)
        self.spBmShrink.setValue(10)
        self.spBmShrink.setPrefix("shrink ")
        self.spBmShrink.setSuffix(" %")
        self.spBmShrink.setToolTip("Blocks are shrunk by this much about their centres, so neighbouring blocks stay "
                                   "apart.\nSolid blocks: 0 = touching (fastest); shrunk blocks are each drawn "
                                   "whole, up to 400,000 blocks.\nOutlines / Solid + outlines: the outlines on the "
                                   "section are shrunk, the solid blocks are not.")
        self._bmShrink = {"solid": 0, "outline": 10, "both": 10}        # remembered per display
        self.spBmShrink.setValue(self._bmShrink["solid"])
        self.spBmShrink.valueChanged.connect(self._bmShrinkChanged)
        f = QFormLayout()
        f.setFieldGrowthPolicy(QFormLayout.FieldGrowthPolicy.AllNonFixedFieldsGrow)
        f.setRowWrapPolicy(QFormLayout.RowWrapPolicy.WrapLongRows)       # (labels above the fields when narrow)
        tBmCol = P.tool("/symbology.svg", "Colours…: edit the colour classes, load or save a QGIS style (.qml), "
                        "or take the style of the block-centre layer in QGIS", self.bmStyleDialog, text="Colours…")
        f.addRow("Colour by", P.hrow(self.cbBmField, tBmCol, stretch_at=0))
        f.addRow("Filter", self.bmFilterBox)
        f.addRow(self.cbBmAir, P.hrow(self.leBmHide, self.bBmHide, stretch_at=0))
        f.addRow("Display", P.hrow(self.cbBmDisplay, self.spBmShrink, stretch_at=0))
        bBmQgis = QPushButton(P.icon("export"), "Apply to QGIS layer")
        bBmQgis.setToolTip("Give the block model's layer in QGIS (its block centres) the colour classes and the "
                           "filter set here: Colour by and Colours… become its symbology, the Filter rows and the "
                           "Hide rule its filter - so the map shows the same blocks, in the same colours, as the "
                           "3D view.")
        bBmQgis.clicked.connect(self.bmApplyToQgis)
        f.addRow("Opacity", P.hrow(self.spBmOp, None, bBmQgis))
        sBm.add(f)

        sBmRes = section("bmresult", "Tonnes and grade")
        self.lblBm = P.card("Load a block model to see tonnes, grade and metal of the blocks shown.")
        sBmRes.add(self.lblBm)
        bGt = QPushButton(P.icon("report"), "Grade-tonnage report…")
        bGt.setToolTip("Tonnes, grade and metal by cut-off and resource category - for the blocks shown, all blocks, "
                       "blocks inside wireframes or in the section slab; curve, CSV / Excel export")
        bGt.clicked.connect(lambda: self.reportDialog())
        bWr = QPushButton("Inside wireframe…")
        bWr.setToolTip("Report of the blocks whose centres are inside the selected / ticked wireframes")
        bWr.clicked.connect(lambda: self.reportDialog("mesh"))
        bSaveG = QPushButton(P.icon("save"), "Save as GeoPackage…")
        bSaveG.setToolTip("Write the block centres (all blocks or those shown) with every field to a GeoPackage "
                          "and add it to QGIS")
        bSaveG.clicked.connect(self.saveBlocksGpkg)
        sBmRes.add(P.hrow(bGt, bWr))
        sBmRes.add(P.hrow(bSaveG, None))

        # ================================================================ Strings
        # ---- strings file: where strings go, and what is shown
        sFile = section("strfile", "Strings file")
        self.lblGpkg = P.PathLabel("")
        bGpkg = P.tool("/mActionFileOpen.svg", "Choose / create the GeoPackage that strings are saved to",
                       self.chooseGpkg)
        tAdd = P.tool("/mActionAddOgrLayer.svg", "Add the strings layer to the project for 2D editing "
                      "(refused for ringfenced projects)", self.addStringsLayerToProject)
        sFile.add(P.hrow(QLabel("File"), self.lblGpkg, bGpkg, tAdd, stretch_at=1))
        self.cbStrMap = QCheckBox("Show on map")
        self.cbStrMap.setChecked(True)
        self.cbStrMap.setToolTip("Show the strings on the QGIS map. When the strings layer is in the project this ticks "
                                 "it on / off in the Layers panel (and follows that tick).")
        self.cbStrMap.toggled.connect(self._strMapToggled)
        QgsProject.instance().layerTreeRoot().visibilityChanged.connect(self._syncStrMap)
        self.cbStr3D = QCheckBox("Show in 3D")
        self.cbStr3D.setChecked(True)
        self.cbStr3D.setToolTip("Show the strings in the 3D view (hidden strings can't be snapped to or edited)")
        self.cbStr3D.toggled.connect(self._strings3D)
        sFile.add(P.hrow(self.cbStrMap, self.cbStr3D, None))
        self.hook.itemsChanged.connect(self._syncStrings3D)
        self.lblStrings = P.hint("")
        sFile.add(self.lblStrings)

        # ---- digitise new strings
        sStr = section("strings", "Digitise")
        self.cbLayer = QComboBox()
        self.cbLayer.setEditable(True)
        self.cbLayer.setInsertPolicy(QComboBox.InsertPolicy.NoInsert)
        self.cbLayer.setMinimumContentsLength(12)
        self.cbLayer.setToolTip("String layer that new strings (and copies) go into. Pick one, or type a new name "
                                "to start a new layer. Click a layer in the Wireframing list to make it active.")
        self.cbLayer.setEditText("strings")
        self.cbLayer.currentTextChanged.connect(lambda *_: QTimer.singleShot(0, self._fillStringList))
        self.bDig = QPushButton(P.icon("string"), "D\u0332igitise in 3D")
        self.bDig.setCheckable(True)
        self.bDig.setProperty("role", "primary")
        self.bDig.setToolTip("Digitise (D): click points in the 3D view. Backspace: undo point · Enter / right-click "
                             "/ double-click: finish string · Esc: cancel string (twice: stop) · D again: stop")
        self.bDig.toggled.connect(self._toggleDigitise)
        self.lblDigLayer = QLabel("Layer")
        sStr.add(P.hrow(self.lblDigLayer, self.cbLayer, self.bDig, stretch_at=1))
        self._secStrFile = sFile                     # (shown for the strings file only - see _editHeaderUpdate)
        self.cbClosed = QCheckBox("Close outlines")
        self.cbClosed.setChecked(True)
        self.cbClosed.setToolTip("Join the last point to the first. Closed outlines are needed to link strings "
                                 "into a solid wireframe.")
        self.cbTrace = QCheckBox("Trace (T)")
        self.cbTrace.setToolTip("Two clicks on the same string add the vertices between them (the shorter way round "
                                "a closed outline); two clicks on a surface follow the surface. "
                                "Press T in the 3D view to toggle it.")
        self.cbTrace.toggled.connect(lambda on: self.hook.js(f"window.Q2T4 && Q2T4.setTrace({'true' if on else 'false'})"))
        tDel = P.tool("/mActionUndo.svg", "Delete the last string", self.deleteLastString)
        sStr.add(P.hrow(self.cbClosed, self.cbTrace, None, tDel))

        # ---- snapping: one set of controls for digitising, editing, measuring and triangles
        sSnap = section("snapping", "Snapping")
        self.cbSnapOn = QCheckBox("Snap (S)")
        self.cbSnapOn.setChecked(True)
        self.cbSnapOn.setToolTip("Snap while digitising, editing, measuring or adding triangles. "
                                 "Press S in the 3D view to toggle it.")
        self.cbSnapOn.toggled.connect(lambda on: self.hook.js(f"window.Q2T4 && Q2T4.toggleSnap({'true' if on else 'false'})"))
        self.cbSnapMode = QComboBox()
        for k, lab, tip in (("all", "All", "Vertices first, then lines, then surfaces, then the section plane (the ticks "
                                    "below apply)"),
                            ("node", "Nodes", "Vertices only: string and wireframe vertices, drillhole interval ends"),
                            ("string", "Lines", "String vertices, else anywhere along a line - strings and QGIS line "
                                                 "layers"),
                            ("surface", "Surfaces", "Surfaces only: wireframes, DEM, Qgis2threejs layers")):
            self.cbSnapMode.addItem(lab, k)
            self.cbSnapMode.setItemData(self.cbSnapMode.count() - 1, tip, Qt.ItemDataRole.ToolTipRole)
        self.cbSnapMode.setToolTip("What points snap to. Nothing in reach: the section plane, else the plane "
                                   "through the orbit point.")
        from qgis.PyQt.QtCore import QSettings as _QS
        self.cbSnapMode.setCurrentIndex(max(0, self.cbSnapMode.findData(_QS().value("/QGeo3D/snapMode", "all"))))
        self.cbSnapMode.currentIndexChanged.connect(self._snapModeChanged)
        self.spTol = QSpinBox()
        self.spTol.setRange(2, 50)
        self.spTol.setValue(12)
        self.spTol.setSuffix(" px")
        self.spTol.setPrefix("within ")
        self.spTol.setToolTip("Snap distance on screen")
        self.spTol.valueChanged.connect(self._snapChanged)
        sSnap.add(P.hrow(self.cbSnapOn, self.cbSnapMode, self.spTol, None))
        self.cbSnapSec = QCheckBox("Section plane")
        self.cbSnapSurf = QCheckBox("Surfaces")
        self.cbSnapDh = QCheckBox("Drillholes")
        self.cbSnapStr = QCheckBox("String vertices")
        self.cbSnapLine = QCheckBox("Lines")
        self.cbSnapLine.setToolTip("Anywhere along a line - strings and QGIS line layers - when no vertex is within "
                                   "reach (vertices still come first)")
        for cb in (self.cbSnapSec, self.cbSnapSurf, self.cbSnapDh, self.cbSnapStr, self.cbSnapLine):
            cb.setChecked(True)
            cb.toggled.connect(self._snapChanged)
        self.cbSnapSurf.setToolTip("DEM / wireframes / Q2T layers (inside the section). With a section active, "
                                   "hits are projected onto the section plane.")
        self.wSnapKinds = QWidget()
        grid = QGridLayout(self.wSnapKinds)
        grid.setContentsMargins(0, 0, 0, 0)
        grid.addWidget(QLabel("Include"), 0, 0)
        grid.addWidget(self.cbSnapStr, 0, 1)
        grid.addWidget(self.cbSnapSurf, 0, 2)
        grid.addWidget(self.cbSnapDh, 1, 1)
        grid.addWidget(self.cbSnapSec, 1, 2)
        grid.addWidget(self.cbSnapLine, 2, 1)
        grid.setColumnStretch(3, 1)
        sSnap.add(self.wSnapKinds)
        self.cbSnapOn.toggled.connect(self._snapUi)
        QTimer.singleShot(0, self._snapUi)

        # ---- edit strings already digitised
        sEd = section("strtools", "Edit strings")
        from qgis.PyQt.QtWidgets import QButtonGroup
        self._toolGroup = QButtonGroup(self)
        self._toolGroup.setExclusive(False)
        self.strToolButtons = {}
        # shortcut keys (in the 3D view and this panel): the key's letter is underlined on the button
        for mode, ic, text, tip in (
                ("select", "select", "Se\u0332lect", "Select (E): click a string or a wireframe triangle to select it, or a node to pick "
                                                    "that node · Shift+click adds / removes · drag a box on empty space "
                                                    "· Delete deletes the picked nodes, else the selected strings. Selection follows the Wireframing list and the QGIS "
                                                    "strings layer."),
                ("move", "editv", "M\u0332ove", "Move (M): drag vertices of strings (and of a wireframe selected in "
                                                "Objects); Delete removes the node under the cursor"),
                ("insert", "/mActionAddNodesItem.svg", "I\u0332nsert",
                 "Insert (I): click on a string segment to add a point there"),
                ("cut", "string_cut", "Cu\u0332t", "Cut (U): click a vertex or segment: an open string splits in two "
                                                  "there; a closed outline opens (the clicked segment is removed)"),
                ("copy", "/mActionEditCopy.svg", "C\u0332opy",
                 "Copy (C): click a string to duplicate it (asks for an offset)"),
                ("delnode", "/mActionDeleteSelected.svg", "Delete n\u0332ode",
                 "Delete node (N): click a node of a string to remove it (a string keeps at least 2 points; a "
                 "closed outline down to its last 2 opens into a line). Or pick nodes with Select and press Delete. Ctrl+Z puts it back.")):
            b = QPushButton(P.icon(ic), text)            # same style as Link selected / Link one by one / Close end
            b.setToolTip(tip)
            b.setCheckable(True)
            b.toggled.connect(lambda on, m=mode: self.setStringTool(m if on else None, sender=m))
            self.strToolButtons[mode] = b
            self._toolGroup.addButton(b)
        tClose = QPushButton(P.icon("string_close"), "Clo\u0332se")
        tClose.setToolTip("Close (O): close the selected open strings (join the last point to the first). Select "
                          "them with Select, or in the Wireframing list.")
        tClose.clicked.connect(self.closeSelectedStrings)
        self.bStrClose = tClose
        bUnsel = QPushButton(QgsApplication.getThemeIcon("/mActionDeselectAll.svg"), "Unselect all")
        bUnsel.setToolTip("Unselect all strings (and features of the picked GeoPackage layer) - in the 3D view, the "
                          "Wireframing list and QGIS")
        bUnsel.clicked.connect(self.unselectAll)
        self.bUnselect = bUnsel
        from qgis.PyQt.QtWidgets import QSizePolicy as _QSP
        gEd = QGridLayout()                           # 2 rows of 3 equal buttons
        gEd.setContentsMargins(0, 0, 0, 0)
        gEd.setHorizontalSpacing(4)
        gEd.setVerticalSpacing(4)
        edButtons = list(self.strToolButtons.values()) + [tClose]
        for i, b in enumerate(edButtons):
            b.setSizePolicy(_QSP.Policy.Ignored, _QSP.Policy.Fixed)
            b.setMinimumWidth(60)
            gEd.addWidget(b, i // 3, i % 3)
        bUnsel.setSizePolicy(_QSP.Policy.Ignored, _QSP.Policy.Fixed)
        gEd.addWidget(bUnsel, (len(edButtons) + 2) // 3, 0, 1, 3)       # (the row under the tools)
        for c in range(3):
            gEd.setColumnStretch(c, 1)
        sEd.add(gEd)
        from qgis.PyQt.QtGui import QKeySequence
        try:
            from qgis.PyQt.QtGui import QShortcut                  # Qt6
        except ImportError:
            from qgis.PyQt.QtWidgets import QShortcut              # Qt5
        self._toolKeys = []
        for key, tool in (("D", "digitise"), ("E", "select"), ("M", "move"), ("I", "insert"), ("U", "cut"),
                          ("C", "copy"), ("O", "close"), ("N", "delnode")):
            sc = QShortcut(QKeySequence(key), self)
            sc.setContext(Qt.ShortcutContext.WidgetWithChildrenShortcut)
            sc.activated.connect(lambda t=tool: self.editToolKey(t))
            self._toolKeys.append(sc)

        sWf = section("wireframing", "Wireframing")
        sWf.add(P.hint("Wireframes and strings · tick = shown in 3D · double-click zooms. Select a wireframe to add "
                       "triangles / linked strings to it; with none selected a new wireframe is made."))
        self.lstStrings = QListWidget()
        self.lstStrings.setSelectionMode(QAbstractItemView.SelectionMode.ExtendedSelection)
        self.lstStrings.setMinimumHeight(110)
        self.lstStrings.setAlternatingRowColors(True)
        self.lstStrings.setToolTip("Wireframes in the 3D view and the strings in the strings GeoPackage (File above).\n"
                                   "Tick = shown in 3D · double-click zooms.\n"
                                   "Select a wireframe: Add triangles and Link selected put their triangles into it.\n"
                                   "Select two or more strings (Ctrl/Shift-click) to link: closed outlines are ordered "
                                   "section by section, open strings link in number order.")
        # (added below the Wireframing buttons - see "list and its row" further down)
        self.lstStrings.itemSelectionChanged.connect(self._listSelectionTo3D)
        self.lstStrings.itemChanged.connect(self._wfListTicked)
        self.lstStrings.itemDoubleClicked.connect(self._zoomString)
        self.lstStrings.itemClicked.connect(self._listClicked)
        self.lstStrings.itemPressed.connect(self._listPressed)
        self.lstStrings.viewport().installEventFilter(self)
        self.lstStrings.setEditTriggers(QAbstractItemView.EditTrigger.EditKeyPressed |
                                        QAbstractItemView.EditTrigger.SelectedClicked)
        self.lstStrings.setItemDelegate(_NameDelegate(self))
        self.lstStrings.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.lstStrings.customContextMenuRequested.connect(self._stringListMenu)
        self.lstStrings.itemSelectionChanged.connect(self._targetLabel)
        self.hook.itemsChanged.connect(self._fillStringList)
        self.bCap = QPushButton(P.icon("string_cap"), "Close end")
        self.bCap.setCheckable(True)
        self.bCap.setToolTip("Click a closed outline in the 3D view to cap the wireframe there (its outline is "
                             "triangulated and joined to the wireframe that uses its points - or to the wireframe "
                             "selected in the list). Tie lines (2-point strings) drawn across the outline between "
                             "two of its vertices become edges of the cap. Clicking a capped outline again redoes "
                             "its cap. Linking itself leaves the ends open. Backspace undoes, Esc ends.")
        self.bCap.toggled.connect(self.setCapPick)
        self.spSG = QDoubleSpinBox()
        self.spSG.setRange(0.1, 20)
        self.spSG.setDecimals(2)
        self.spSG.setValue(2.70)
        self.spSG.setPrefix("SG ")
        self.spSG.setToolTip("Specific gravity (t/m³) used for tonnage")
        self.cbTon = QComboBox()
        from ..core.units import MODES as _TMODES
        for k, t in _TMODES:
            self.cbTon.addItem(t, k)
        self.cbTon.setToolTip("How tonnage is worked out: specific gravity to metric tonnes, specific gravity to US "
                              "short tons (2,000 lb), or a tonnage factor (cubic feet per short ton). Kept with the "
                              "project. Records saved in the GeoPackage keep metric tonnes.")
        self.cbTon.currentIndexChanged.connect(self._tonnageChanged)
        self.spSG.valueChanged.connect(self._tonnageChanged)
        bLink = QPushButton(P.icon("link"), "Link selected")
        bLink.setToolTip("Link the strings selected in the list into the wireframe chosen in Into. Closed outlines are linked section by section; open strings through the outlines' points (selected or not) are tie lines and become edges. Ends stay open; use Close end.")
        self.bLink = bLink
        bLink.setIcon(P.icon("link"))
        bLink.clicked.connect(self.linkSelected)
        tLoad = P.tool("/mActionShowAllLayers.svg", "Show the wireframes saved in the strings GeoPackage",
                       self.showSavedWireframes)
        tWfRem = P.tool("/mActionRemoveLayer.svg", "Remove the wireframes selected in this box from the 3D view - "
                        "asks whether to delete them from their GeoPackage too", self._removeSelectedWireframes)
        self.bValidate = QPushButton(P.icon("wf_validate"), "Validate")
        self.bValidate.setToolTip("Check the wireframe picked in Into (only that one): open edges, "
                                  "edges on 3+ triangles, crossing triangles, winding, inside-out, zero-area / "
                                  "duplicate triangles, unjoined corners, separate pieces - with Show problems and "
                                  "Repair")
        self.bValidate.clicked.connect(self.validateSelected)
        self.bShowSaved = QPushButton(P.icon("/mActionShowAllLayers.svg"), "Show saved")
        self.bShowSaved.setToolTip("Show the wireframes saved in the strings GeoPackage in the 3D view")
        self.bShowSaved.clicked.connect(self.showSavedWireframes)
        tDelSel = P.tool("delete", "Delete the strings / wireframes selected in the list from the GeoPackage (it "
                         "warns first, and only those you selected) - or press Delete in the list", self.deleteSelected)
        rowList = P.hrow(None, tLoad, tWfRem, tDelSel)
        self._wfListRowTools = (tLoad, tWfRem, tDelSel)          # (they act on the list: shown with it)
        self.lblWfFile = P.PathLabel("")
        bWfFile = P.tool("/mActionFileSaveAs.svg", "Save wireframes in the strings GeoPackage or in a separate one",
                         self.chooseWireframeGpkg)
        sWf.add(P.hrow(QLabel("Saved in"), self.lblWfFile, bWfFile, stretch_at=1))
        QgsProject.instance().readProject.connect(self._readProjectLabels)
        QTimer.singleShot(0, self._wfFileLabel)
        self.bLinkPick = QPushButton(P.icon("wf_link_pick"), "Link one by one")
        self.bLinkPick.setCheckable(True)
        self.bLinkPick.setToolTip("Click strings in the 3D view one after another: each is linked to the one before "
                                  "(the least-area set of triangles that crosses nothing; open strings through the "
                                  "outlines' points are tie lines and become edges). The wireframe builds as you go (orange). Backspace undoes the last string, "
                                  "Enter / Esc finishes and saves. With a wireframe selected in the list the "
                                  "triangles go into it.")
        self.bLinkPick.toggled.connect(self.setLinkPick)
        self.cbWf = QComboBox()
        self.cbWf.setToolTip("Wireframe that Link selected, Link one by one, Close end and Add triangles put their "
                             "triangles into. 'New wireframe' makes a new one (asks for a name), which then becomes "
                             "active. Click a wireframe in the list to make it active.")
        self.cbWf.addItem("New wireframe", None)
        self.cbWf.currentIndexChanged.connect(lambda *_: self._targetLabel())
        self.cbWf.currentIndexChanged.connect(self._wfPicked)        # (remembered; the tools rechecked at once)
        sWf.add(P.hrow(QLabel("Into"), self.cbWf, stretch_at=1))
        self.bTri = QPushButton(P.icon("wf_tri_add"), "Add triangles")
        self.bTri.setCheckable(True)
        self.bTri.setToolTip("Asks which wireframe to put them in, then click three corners per triangle in the 3D "
                             "view - snaps as set in Snapping (S toggles it). "
                             "Backspace removes the last corner, Esc ends.")
        self.bTri.toggled.connect(self.setTriangles)
        self.bTriDel = QPushButton(P.icon("wf_tri_del"), "Delete triangle")
        self.bTriDel.setCheckable(True)
        self.bTriDel.setToolTip("Click a triangle of a wireframe in the 3D view to delete it (it shows red under the "
                                "cursor). Only wireframes being edited (their file's / layer's pencil on, the active "
                                "layer). Ctrl+Z puts it back. Esc ends.")
        self.bTriDel.toggled.connect(self.setTriDelete)
        self.bSelDel = QPushButton(P.icon("wf_sel_del"), "Delete selected")
        self.bSelDel.setToolTip("Delete the triangles selected with Select (Edit strings ▸ Select; Shift+click adds) - "
                                "the same as pressing Delete. Ctrl+Z puts them back.")
        self.bSelDel.clicked.connect(self.deleteSelectedTriangles)
        self.bObjDel = QPushButton(P.icon("wf_obj_del"), "Delete object")
        self.bObjDel.setCheckable(True)
        self.bObjDel.setToolTip("Move over a wireframe in the 3D view - the whole wireframe shows red - and click to "
                                "delete it (asks first). Only wireframes being edited. Esc ends.")
        self.bObjDel.toggled.connect(self.setObjDelete)
        tTriUndo = P.tool("/mActionUndo.svg", "Undo the last string or wireframe edit (Ctrl+Z)", self.undoAny)
        tTriRedo = P.tool("/mActionRedo.svg", "Redo (Ctrl+Y or Ctrl+Shift+Z)", self.redoAny)
        from qgis.PyQt.QtGui import QKeySequence
        try:
            from qgis.PyQt.QtGui import QShortcut                  # Qt6
        except ImportError:
            from qgis.PyQt.QtWidgets import QShortcut              # Qt5
        for keys, slot in (("Ctrl+Z", self.undoAny), ("Backspace", self.undoAny), ("Ctrl+Y", self.redoAny),
                           ("Ctrl+Shift+Z", self.redoAny)):
            sc = QShortcut(QKeySequence(keys), self)
            sc.setContext(Qt.ShortcutContext.WidgetWithChildrenShortcut)
            sc.activated.connect(slot)
        tTriSave = P.tool("save", "Save the triangles as a new wireframe (strings GeoPackage)", self.saveTriangles)
        tTriAdd = P.tool("/mActionAddNodesItem.svg", "Put the blue (pending) triangles into a wireframe - "
                         "choose it from the list", self.addTrianglesToWireframe)
        self.tTriAdd = tTriAdd
        tTriClr = P.tool("/mActionDeleteSelected.svg", "Discard the pending (blue, not yet saved) triangles",
                         self.discardPendingTriangles)
        # the buttons: equal width, three to a row
        from qgis.PyQt.QtWidgets import QGridLayout as _QGL, QSizePolicy as _QSP
        from qgis.PyQt.QtCore import QSize as _QSz
        grid = _QGL()
        grid.setContentsMargins(0, 0, 0, 0)
        grid.setHorizontalSpacing(4)
        grid.setVerticalSpacing(4)
        for r, row in enumerate(((bLink, self.bLinkPick, self.bCap),
                                 (self.bTri, self.bTriDel, self.bSelDel),
                                 (self.bObjDel, self.bValidate, self.bShowSaved))):
            for c, b in enumerate(row):
                b.setSizePolicy(_QSP.Policy.Ignored, _QSP.Policy.Fixed)
                b.setMinimumWidth(60)
                b.setIconSize(_QSz(18, 18))
                grid.addWidget(b, r, c)
        for c in range(3):
            grid.setColumnStretch(c, 1)
        sWf.add(grid)
        sWf.add(P.hrow(QLabel("Undo"), tTriUndo, tTriRedo, None, QLabel("Pending (blue):"), tTriAdd, tTriSave, tTriClr))
        self.lblTri = P.hint("")
        sWf.add(self.lblTri)
        # list and its row: below the buttons
        sWf.add(self.lstStrings, 1)
        sWf.add(rowList)
        from qgis.PyQt.QtGui import QKeySequence as _QKS
        try:
            from qgis.PyQt.QtGui import QShortcut as _QSc                  # Qt6
        except ImportError:
            from qgis.PyQt.QtWidgets import QShortcut as _QSc              # Qt5
        scDel = _QSc(_QKS(_QKS.StandardKey.Delete), self.lstStrings)
        scDel.setContext(Qt.ShortcutContext.WidgetShortcut)
        scDel.activated.connect(self.deleteSelected)
        scDelObj = _QSc(_QKS(_QKS.StandardKey.Delete), self.lstWf)
        scDelObj.setContext(Qt.ShortcutContext.WidgetShortcut)
        scDelObj.activated.connect(self._wfRemove)
        sWf.add(P.hrow(self.cbTon, self.spSG, None))
        self.lblWf = P.hint("")
        sWf.add(self.lblWf)
        self.hook.itemsChanged.connect(lambda: QTimer.singleShot(0, self._updateWfLabel))
        self.cbWf.currentIndexChanged.connect(lambda *_: QTimer.singleShot(0, self._updateWfLabel))

        # ================================================================ Query
        sQ = section("query", "Query")
        self._buildQuery(sQ)

        # ================================================================ tabs
        self.tabs = QTabWidget()
        self.tabs.setDocumentMode(True)
        self.tabs.setObjectName("q3dPanel")
        self.tabs.setStyleSheet(P.STYLE)
        bodies = []
        for title, ic, secs, stretch in (("Objects", "open", (sObj, sDh, sOut), False),
                                         ("Section", "section", (sSec, sSaved, sViews, sPlan), False),
                                         ("Blocks", "blocks", (sBm, sBmRes), False),
                                         ("Strings", "string", (sFile, sStr, sSnap, sEd, sWf), False),
                                         ("Query", "query", (sQ,), True)):
            sa, body = self._page(*secs, stretch_last=stretch)
            bodies.append(body)
            if title == "Blocks":
                # one tab for whatever is picked in the 3D layer list: the Blocks page for a block model, the
                # layer page (gui/layerpanel.py) for a vector layer, surface or wireframe - see showContext
                from qgis.PyQt.QtWidgets import QStackedWidget
                from .layerpanel import LayerPanel
                self.layerStack = QStackedWidget()
                self.layerStack.addWidget(sa)
                self.layerPanel = LayerPanel(self)
                self.layerStack.addWidget(self.layerPanel)
                self.layerStack.setCurrentIndex(1)       # nothing picked yet: the layer page, not the Blocks page
                self.layerTab = self.tabs.addTab(self._layerTabBox(), P.icon("layers"), "Layer")
                continue
            if title == "Strings":
                # the edit tools (strings file, digitise, snapping, edit, wireframing): a page of the Layer tab,
                # shown for the active layer - the one layer the edit tools change
                self.editPage = sa
                self.layerStack.addWidget(sa)            # page 2
                # below the tools: the colour / display settings of the picked row being edited
                from .layerpanel import LayerPanel
                sStyle = section("editstyle", "Colour and display")
                self.editLayerPanel = LayerPanel(self)
                sStyle.add(self.editLayerPanel)
                lay = body.layout()
                lay.insertWidget(max(0, lay.count() - 1), sStyle)
                sStyle.setVisible(False)
                self._secEditStyle = sStyle
                continue
            i = self.tabs.addTab(sa, P.icon(ic), title)
            if title == "Query":
                self.queryTab = i
        self.setWidget(self.tabs)
        self.tabs.tabBarClicked.connect(lambda _i: setattr(self, "_ctxTab", None))   # a tab the user chose stays
        self._fitCombos()          # after setWidget: before it the drop-downs aren't children of the panel yet
        self.tabs.setMinimumWidth(min(420, max(b.minimumSizeHint().width() for b in bodies) + 24))
        self._remember["queryHeader"] = self.tblQ.horizontalHeader()

    def _fitCombos(self):
        """Drop-downs size to the panel, not to their longest entry: long layer names would otherwise make
        the page wider than the panel and push the right edge (and buttons) out of sight. The open list
        still shows entries in full."""
        for cb in self.findChildren(QComboBox):
            cb.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
            cb.setMinimumContentsLength(8)
            cb.setMinimumWidth(80)       # Qt 5 still sizes the minimum to the longest entry without this
            cb.view().setTextElideMode(Qt.TextElideMode.ElideNone)
            if not getattr(cb, "_q2tFitHooked", False):
                cb._q2tFitHooked = True
                cb.model().rowsInserted.connect(lambda *_a, c=cb: self._fitPopup(c))
                cb.model().modelReset.connect(lambda *_a, c=cb: self._fitPopup(c))
            self._fitPopup(cb)

    @staticmethod
    def _fitPopup(cb):
        fm = cb.view().fontMetrics()
        w = max([fm.horizontalAdvance(cb.itemText(i)) for i in range(cb.count())] or [0]) + 40
        cb.view().setMinimumWidth(min(w, 900))

    def _buildSavedSections(self, sec):
        P = _pw
        self.lstSec = QListWidget()
        self.lstSec.setMinimumHeight(90)
        self.lstSec.setMaximumHeight(160)
        self.lstSec.setAlternatingRowColors(True)
        self.lstSec.setToolTip("Sections saved in the strings GeoPackage. Double-click to go to one.")
        self.lstSec.itemDoubleClicked.connect(lambda _it: self.loadSavedSection())
        sec.add(self.lstSec)
        bSave = QPushButton(P.icon("save"), "Save current…")
        bSave.clicked.connect(self.saveSection)
        tGo = P.tool("look", "Go to the selected section", self.loadSavedSection)
        tDel = P.tool("/mActionDeleteSelected.svg", "Delete the selected section", self.deleteSavedSection)
        sec.add(P.hrow(bSave, None, tGo, tDel))

    def _buildQuery(self, sec):
        P = _pw
        self.bQuery = QPushButton(P.icon("query"), "Query mode")
        self.bQuery.setCheckable(True)
        self.bQuery.setProperty("role", "primary")
        self.bQuery.setToolTip("Click objects in the 3D view to see their attributes here (Esc clears)")
        self.bQuery.toggled.connect(self._toggleQuery)
        self.bQSel = P.tool("select", "Select the queried feature in QGIS", self._querySelect, text="Select in QGIS")
        self.bQZoom = P.tool("orbit", "Make the queried point the 3D orbit centre", self._queryZoom, text="Orbit here")
        sec.add(P.flow(self.bQuery, self.bQSel, self.bQZoom))         # (wraps in a narrow panel)
        self.cbQScope = QComboBox()
        for label, data in self.QUERY_SCOPES:
            self.cbQScope.addItem(label, data)
        self.cbQScope.setToolTip("What a click in the 3D view queries: whatever is under the cursor, or only the "
                                 "layer (or QGeo 3D object) picked in the 3D layer list - so it can be reached "
                                 "behind or among other things")
        self.cbQScope.setCurrentIndex(max(0, self.cbQScope.findData(self.queryScope())))
        self.cbQScope.currentIndexChanged.connect(lambda _i: self.setQueryScope(self.cbQScope.currentData()))
        sec.add(P.hrow(QLabel("Query"), self.cbQScope, stretch_at=1))
        self.lblQTitle = P.hint("Click an object in the 3D view with Query on.")
        self.lblQTitle.setTextFormat(Qt.TextFormat.RichText)
        sec.add(self.lblQTitle)
        self.tblQ = QTableWidget(0, 2)
        self.tblQ.setHorizontalHeaderLabels(["Field", "Value"])
        self.tblQ.horizontalHeader().setStretchLastSection(True)
        self.tblQ.verticalHeader().setVisible(False)
        self.tblQ.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.tblQ.setAlternatingRowColors(True)
        self.tblQ.verticalHeader().setDefaultSectionSize(20)
        self.tblQ.setMinimumHeight(240)
        sec.add(self.tblQ, 1)
        self.bQSel.setEnabled(False)
        self.bQZoom.setEnabled(False)
        self._lastQuery = None

    # ------------------------------------------------------------ remembered panel state
    UI_KEY = "/QGeo3D/panel/"

    def saveUiState(self):
        from qgis.PyQt.QtCore import QSettings
        s = QSettings()
        s.setValue(self.UI_KEY + "tab", self.tabs.currentIndex())
        for key, w in self._uiRemember().items():
            try:
                if hasattr(w, "isExpanded"):
                    s.setValue(self.UI_KEY + key, w.isExpanded())
                elif hasattr(w, "saveState"):
                    s.setValue(self.UI_KEY + key, w.saveState())
            except RuntimeError:
                pass

    def restoreUiState(self):
        from qgis.PyQt.QtCore import QSettings
        s = QSettings()
        try:
            i = int(s.value(self.UI_KEY + "tab", 0) or 0)
            self.tabs.setCurrentIndex(i if self.tabs.isTabVisible(i) else self.layerTab)
        except (TypeError, ValueError):
            pass
        for key, w in self._uiRemember().items():
            v = s.value(self.UI_KEY + key)
            if v is None:
                continue
            try:
                if hasattr(w, "setExpanded"):
                    w.setExpanded(str(v).lower() in ("true", "1"))
                elif hasattr(w, "restoreState"):
                    w.restoreState(v)
            except (RuntimeError, TypeError):
                pass

    def _uiRemember(self):
        """name -> widget whose state is kept between sessions (collapsible sections, splitters, headers)."""
        return dict(getattr(self, "_remember", {}))

    # ------------------------------------------------- wireframe on/off list
    OVERLAY_LABELS = {"drill": "Drillholes", "strings": "Strings", "blocksec": "Block outlines on section",
                      "check:open": "Wireframe check: open edges", "check:nonmanifold": "Wireframe check: edges on 3+ triangles",
                      "check:bad": "Wireframe check: bad triangles",
                      "check:cross": "Wireframe check: crossing triangles", "planned": "Planned drillholes"}

    def objectEntries(self):
        """Everything QGeo 3D has in the 3D view, as rows for a list:
        [{kind, key, label, shown, tip, layer}] - kind 'mesh' (wireframes, block models), 'overlay', 'q2t' (a QGIS
        layer drawn in 3D; layer = its id) or 'strings' (key 'all': every string ticked off)."""
        out = []
        for mid, mesh in self.hook.meshes.items():
            if str(mid).startswith("qwf:"):          # a wireframe layer's: listed as that QGIS layer
                continue
            out.append({"kind": "mesh", "key": mid, "label": f"{mesh.name}  ·  {len(mesh.triangles):,} tri",
                        "shown": mid not in self.hook.hiddenMeshes})
        for bid, bm in self.hook.blockModels.items():
            out.append({"kind": "mesh", "key": bid, "label": f"{bm.name}  ·  {len(bm.shown):,} blocks",
                        "shown": not self.blocksHidden(bid)})
        for name in self.hook.overlays:
            if name in self.hook.ghostOverlays:          # drawn as its QGIS layer(s); kept only for snapping
                continue
            label = self.OVERLAY_LABELS.get(name, name)
            if name.startswith("surpac:"):
                label = f"Surpac strings: {name[7:]}"
            elif name.startswith("mm:"):
                label = f"Micromine strings: {name[3:]}"
            elif name.startswith("mmpts:"):
                label = f"Micromine points: {name[6:]}"
            elif name.startswith("omf:") and name.count(":") >= 2:
                _f, _e = name[4:].split(":", 1)          # an object of a file holding several: "file — object"
                label = f"{_f} — {_e}"
            elif name.startswith("cloud:"):
                ci = getattr(self, "_clouds", {}).get(name, {})
                cnt = (f"{ci['shown']:,} of {ci['total']:,} points" if ci.get("shown", 0) < ci.get("total", 0)
                       else f"{ci.get('shown', 0):,} points")
                label = f"{name[6:]}  ·  point cloud  ·  {cnt}"
            if name.startswith("drill:"):
                label = f"Drillholes: {self._dhLabel(name[6:])}"
            out.append({"kind": "overlay", "key": name, "label": label, "shown": name not in self.hook.hiddenOverlays})
        for lid, name, shown in self._q2tEntries():   # QGIS layers ticked in the 3D layer list
            out.append({"kind": "q2t", "key": lid, "label": f"{name}  ·  3D layer", "shown": bool(shown), "layer": lid,
                        "tip": f"{name}: a QGIS layer drawn in 3D (ticked in the 3D window's layer list).\n"
                               "Tick / untick shows / hides it there too · double-click zooms · right-click for "
                               "its 3D style · Remove takes it off this list (and hides it)."})
        gp = os.path.basename(self.store.path) if getattr(self.store, "path", None) else ""
        for e in out:                            # where strings and built wireframes are kept
            kind, key = e["kind"], e["key"]
            if kind == "overlay" and key == "strings" and gp:
                shown, total = getattr(self, "_stringCounts", (None, None))
                cnt = f"{shown} of {total} shown" if total is not None and shown != total else f"{total} strings"
                e["label"] = f"Strings  ·  {cnt}  ·  {gp}"
                e["tip"] = (f"Digitised strings, saved in\n{self.store.path}\n\nUntick to hide them all. "
                            "Strings tab ▸ Wireframing list: tick / untick single strings.")
            elif kind == "mesh" and str(key).startswith("built") and self.wireframeGpkg():
                wp = self.wireframeGpkg()
                e["label"] = f"{e['label']}  ·  saved in {os.path.basename(wp)}"
                e["tip"] = (f"Wireframe built in QGeo 3D, saved in layer 'wireframes' of\n{wp}\n"
                            "(Strings tab ▸ Wireframing ▸ Wireframes saved in)")
        if "strings" not in self.hook.overlays and gp and getattr(self, "_stringCounts", (0, 0))[1]:
            out.append({"kind": "strings", "key": "all", "shown": False,       # all ticked off
                        "label": f"Strings  ·  all {self._stringCounts[1]} hidden  ·  {gp}",
                        "tip": f"Digitised strings, saved in\n{self.store.path}\n\nTick to show them all again."})
        for e in out:                            # source file + CRS of imported items
            info = getattr(self, "imports", {}).get(e["key"])
            if info and info.get("crs") is not None:
                c = info["crs"]
                e["label"] = f"{e['label']}  ·  {c.authid() or 'custom CRS'}"
                e["tip"] = (f"{os.path.basename(info['path'])}\nCoordinate system: {c.authid()} {c.description()}"
                            "\n(CRS… to change)")
        return out

    def _fillWfList(self):
        lst = self.lstWf
        sel = {it.data(Qt.ItemDataRole.UserRole) for it in lst.selectedItems()}
        lst.blockSignals(True)
        lst.clear()
        for e in self.objectEntries():
            if e.get("layer"):
                it = QListWidgetItem(QgsIconUtils.iconForLayer(QgsProject.instance().mapLayer(e["layer"])), e["label"])
            else:
                it = QListWidgetItem(e["label"])
            it.setData(Qt.ItemDataRole.UserRole, (e["kind"], e["key"]))
            it.setFlags(it.flags() | Qt.ItemFlag.ItemIsUserCheckable)
            it.setCheckState(Qt.CheckState.Checked if e["shown"] else Qt.CheckState.Unchecked)
            if e.get("tip"):
                it.setToolTip(e["tip"])
            lst.addItem(it)
            it.setSelected((e["kind"], e["key"]) in sel)
        lst.blockSignals(False)
        self._fillDhLayers()
        rows = getattr(self.plugin, "objRows", None)         # the same rows in the 3D window's layer list
        if rows is not None:
            rows.refreshSoon()
        self._toolsSoon()

    def _q2tEntries(self):
        """[(layerId, name, shown)] of the Qgis2threejs layers pinned to the Objects list."""
        w = self.hook._window
        out = []
        if w is None:
            return out
        try:
            for lid in list(getattr(self, "_q2tPinned", [])):
                lyr = w.settings.getLayer(lid)
                if lyr is None or QgsProject.instance().mapLayer(lid) is None:
                    self._q2tPinned.remove(lid)
                    continue
                out.append((lid, lyr.name, bool(lyr.visible)))
        except RuntimeError:                          # window gone
            pass
        return out

    def setSingleList(self, on):
        """QGIS 4: everything in the 3D view is listed, ticked and styled in the 3D window's layer list, so
        the list here, its buttons and the drillhole styling section are not shown (Add, Export and the
        Triangle edges switch stay). The list itself is kept, unseen: Export and Coordinate system use the
        row picked in it, which follows the row picked in the 3D layer list (selectObject)."""
        self._singleList = bool(on)
        self.lstWf.setVisible(not on)
        self.lstStrings.setVisible(not on)
        for b in getattr(self, "_wfListRowTools", ()):
            b.setVisible(not on)
        for b in self._objTools:
            b.setVisible(not on)
        self.sDh.setVisible(not on)
        self.sObj.btn.setText("Add and export" if on else "In the 3D view")
        # ... which leaves the Objects tab with nothing the 3D toolbar and the QGeo 3D menu don't have (Add,
        # Export, Triangle edges; Import settings is under Settings): the tab goes too
        was = self.tabs.currentIndex()
        self.tabs.setTabVisible(0, not on)
        if on and was == 0:
            self.tabs.setCurrentIndex(self.layerTab)

    def importSettings(self):
        """QGeo 3D ▸ Settings ▸ Import settings…: the Objects tab's section in a box of its own."""
        from qgis.PyQt.QtWidgets import QDialog, QDialogButtonBox
        dlg = getattr(self, "_importDlg", None)
        if dlg is None:
            dlg = self._importDlg = QDialog(self)
            dlg.setWindowTitle("QGeo 3D - import settings")
            lay = QVBoxLayout(dlg)
            self.sOut.btn.setChecked(True)
            self.sOut.btn.hide()
            lay.addWidget(self.sOut)                 # (moved out of the Objects tab)
            self.sOut.show()
            bb = QDialogButtonBox(QDialogButtonBox.StandardButton.Close)
            bb.rejected.connect(dlg.close)
            lay.addWidget(bb)
            dlg.resize(560, 190)
        dlg.show()
        dlg.raise_()

    def selectObject(self, kind, key):
        """Pick a row of the (possibly unseen) Objects list - what Export and Coordinate system act on."""
        lst = self.lstWf
        lst.blockSignals(True)
        lst.clearSelection()
        for i in range(lst.count()):
            d = lst.item(i).data(Qt.ItemDataRole.UserRole)
            if isinstance(d, (tuple, list)) and tuple(d) == (kind, key):
                lst.setCurrentItem(lst.item(i))
                lst.item(i).setSelected(True)
                break
        else:
            lst.setCurrentItem(None)
        lst.blockSignals(False)
        self._toolsSoon()

    def _drillOnly(self, lid):
        """The drillholes drawn by QGeo 3D (tubes, coloured lines) are shown: the same QGIS layer is not also drawn
        by Qgis2threejs."""
        bt = getattr(self.plugin, "blockTree", None)
        if bt is not None and lid and bt.isLayerShown(lid):
            self._drillSwap = True
            try:
                bt.setLayerShown(lid, False)
            finally:
                self._drillSwap = False

    def _drillShown(self, key, on):
        """A drillhole overlay with its tubes, shown / hidden together."""
        self.hook.setOverlayVisible(key, on)
        if key in getattr(self.hook, "tubes", {}):
            self.hook.tubes[key]["visible"] = bool(on)
            self.hook.js(f"window.Q2T4 && Q2T4.setTubesVisible && Q2T4.setTubesVisible({json.dumps(key)}, "
                         f"{'true' if on else 'false'})")

    def q2tLayerToggled(self, layerId, on):
        """A layer was ticked / unticked in the 3D window's layer list: keep it on the Objects list."""
        dk = self._dk(layerId)
        if on and not getattr(self, "_drillSwap", False) and (dk in getattr(self.hook, "tubes", {}) or (
                dk in self.hook.overlays and dk not in self.hook.ghostOverlays and dk not in self.hook.hiddenOverlays)):
            self._drillShown(dk, False)          # drawn once: the QGIS layer now, QGeo 3D's drillholes hidden
            if dk in self.hook.ghostOverlays:
                self.hook.setOverlayVisible(dk, True)    # (a ghost copy is not drawn: it stays on for snapping)
        for gkey, lids in list(getattr(self, "_ghostOf", {}).items()):
            if layerId in lids and gkey in self.hook.overlays:      # snapping follows what is shown
                self.hook.setOverlayVisible(gkey, bool(on))
        ll = getattr(self.plugin, "layerLabels", None)
        if ll is not None:
            ll.refresh(layerId)                  # its labels come and go with it
        pins = self.__dict__.setdefault("_q2tPinned", [])
        if on and layerId not in pins:
            pins.append(layerId)
        QTimer.singleShot(0, self._fillWfList)
        if layerId == getattr(self, "_ptEdit", None):
            self._toolsSoon()                    # the picked GeoPackage layer shown / hidden: its tools follow
        if on:
            QTimer.singleShot(0, lambda: self._warnPolyZ(layerId))

    # ---------------------------------------------- polygons with Z (plates) in QGIS 4
    @staticmethod
    def _isPolyZ(lid):
        from qgis.core import QgsWkbTypes
        lyr = QgsProject.instance().mapLayer(lid)
        return lyr is not None and lyr.type() == Qgis.LayerType.Vector and \
            lyr.geometryType() == Qgis.GeometryType.Polygon and QgsWkbTypes.hasZ(lyr.wkbType())

    @staticmethod
    def q2tPolygonZBroken():
        """True where Qgis2threejs would still misplace 'Polygon' layers with Z (QGIS 4, not yet corrected
        by core/q2tpatch.py)."""
        from ..core import q2tpatch
        return q2tpatch.needed()

    def _warnPolyZ(self, lid):
        """Once per layer: a 'Polygon' layer with Z in the 3D window lands in the wrong place (QGIS 4)."""
        warned = self.__dict__.setdefault("_polyZWarned", set())
        if lid in warned or not self._isPolyZ(lid) or not self.q2tPolygonZBroken():
            return
        try:
            props = self.hook._window.settings.getLayer(lid).properties
        except Exception:
            return
        if props.get("comboBox_ObjectType") != "Polygon" or not props.get("radioButton_zValue"):
            return
        warned.add(lid)
        lyr = QgsProject.instance().mapLayer(lid)
        self.plugin._msg(f"'{lyr.name()}': Qgis2threejs draws polygons with Z in the wrong place in QGIS 4 "
                         "(northing and RL swapped) and QGeo 3D's fix isn't on. Right-click it in QGeo 3D ▸ "
                         "Objects ▸ Draw with QGeo 3D.",
                         Qgis.MessageLevel.Warning, 15)

    def drawPolyLayerWithQGeo(self, lid):
        """A polygon-with-Z layer (EM plates ...) as a QGeo 3D wireframe in the layer's colour; hides the
        Qgis2threejs copy."""
        lyr = QgsProject.instance().mapLayer(lid)
        if lyr is None:
            return None
        style = {}
        with contextlib.suppress(Exception):
            from qgis.core import QgsRenderContext
            syms = lyr.renderer().symbols(QgsRenderContext())
            if len(syms) == 1:
                style["color"] = syms[0].color().name()
                style["opacity"] = round(syms[0].opacity() * syms[0].color().alphaF(), 2)
        res = self.plugin.addLayer(lyr, **style)
        if res:
            bt = getattr(self.plugin, "blockTree", None)
            if bt is not None:
                with contextlib.suppress(Exception):
                    bt.setLayerShown(lid, False)
            self._fillWfList()
        return res

    def _wfItemChanged(self, it):
        if it is None:                       # the list was rebuilt while Qt was still delivering the signal
            return
        kind, key = it.data(Qt.ItemDataRole.UserRole)
        self.setObjectShown(kind, key, it.checkState() == Qt.CheckState.Checked)

    def setObjectShown(self, kind, key, on):
        """Show / hide one row of objectEntries() (the Objects list and the 3D window's layer list)."""
        if kind == "q2t":
            bt = getattr(self.plugin, "blockTree", None)
            if bt is not None:
                bt.setLayerShown(key, on)
            return
        if kind == "strings":                    # every string had been ticked off one by one
            if on:
                self._hiddenStrings = set()
                QgsProject.instance().writeEntry(*self.HIDDEN_KEY, "[]")
                self.hook.setOverlayVisible("strings", True)
                self.refreshStrings()
            return
        if kind == "mesh" and key in self.hook.blockModels:
            self.setBlocksShown(key, on)
        elif kind == "mesh":
            self.hook.setMeshVisible(key, on)
        elif str(key).startswith("drill:"):
            self._drillShown(key, on)
            if on:
                self._drillOnly(key[6:])
        else:
            self.hook.setOverlayVisible(key, on)

    def editToolKey(self, tool):
        """Shortcut keys E / M / I / U / C / N / O (3D view or panel): Select / Move / Insert / Cut / Copy / Delete
        node on or off,
        Close the selected strings."""
        if tool == "close":
            self.closeSelectedStrings()
            return
        if tool == "digitise":
            self.bDig.setChecked(not self.bDig.isChecked())
            return
        b = self.strToolButtons.get(tool)
        if b is not None:
            if not b.isEnabled() and not b.isChecked():       # greyed out: say why instead
                self.plugin._msg(b.toolTip().split("\n\n")[0], Qgis.MessageLevel.Info, 6)
                return
            b.setChecked(not b.isChecked())

    def _strings3D(self, on):
        self.hook.setOverlayVisible("strings", on)
        self._toolsSoon()
        if not on and getattr(self, "_editMode", None):           # nothing left to edit
            self.setStringTool(None)
            self._syncToolButtons(None)

    def _strMapLayers(self):
        """Project layers showing the strings GeoPackage's strings table."""
        p = os.path.normcase(os.path.normpath(self.store.path)) if getattr(self.store, "path", None) else ""
        if not p:
            return []
        out = []
        for lyr in QgsProject.instance().mapLayers().values():
            src = lyr.source()
            if os.path.normcase(os.path.normpath(src.split("|")[0])) == p and "layername=strings" in src.lower():
                out.append(lyr)
        return out

    def _strMapToggled(self, on):
        """Show on map: tick / untick the strings layer in the Layers panel (or draw them as a map overlay
        when the layer isn't in the project)."""
        root = QgsProject.instance().layerTreeRoot()
        for lyr in self._strMapLayers():
            n = root.findLayer(lyr.id())
            if n is None:
                continue
            if on:
                n.setItemVisibilityCheckedParentRecursive(True)      # its group too, else it stays hidden
            else:
                n.setItemVisibilityChecked(False)
        self.refreshStrings()

    def _syncStrMap(self, *_):
        """Layers panel tick -> the Show on map box."""
        try:
            lays = self._strMapLayers()
            if not lays:
                return
            root = QgsProject.instance().layerTreeRoot()
            vis = any(root.findLayer(lyr.id()) is not None and root.findLayer(lyr.id()).isVisible() for lyr in lays)
            if self.cbStrMap.isChecked() != vis:
                self.cbStrMap.blockSignals(True)
                self.cbStrMap.setChecked(vis)
                self.cbStrMap.blockSignals(False)
        except RuntimeError:
            pass

    def _syncStrings3D(self):
        on = "strings" not in self.hook.hiddenOverlays
        if self.cbStr3D.isChecked() != on:
            self.cbStr3D.blockSignals(True)
            self.cbStr3D.setChecked(on)
            self.cbStr3D.blockSignals(False)

    def _snapUi(self, *_):
        """Dim the snap controls when snapping is off; the Include ticks only apply in All mode."""
        on = self.cbSnapOn.isChecked()
        self.cbSnapMode.setEnabled(on)
        self.spTol.setEnabled(on)
        self.wSnapKinds.setVisible(self.cbSnapMode.currentData() == "all")
        self.wSnapKinds.setEnabled(on)

    def _snapModeChanged(self, *_):
        from qgis.PyQt.QtCore import QSettings
        m = self.cbSnapMode.currentData()
        QSettings().setValue("/QGeo3D/snapMode", m)
        self.cbSnapOn.blockSignals(True)
        self.cbSnapOn.setChecked(True)
        self.cbSnapOn.blockSignals(False)
        self.hook.js(f"window.Q2T4 && Q2T4.setSnapMode && Q2T4.setSnapMode({json.dumps(m)})")
        self._snapUi()

    def _wfSetAll(self, on):
        for mid in list(self.hook.meshes):
            self.hook.setMeshVisible(mid, on)
        for bid in list(self.hook.blockModels):
            self.setBlocksShown(bid, on)
        bt = getattr(self.plugin, "blockTree", None)
        if bt is not None:
            for lid, _n, shown in self._q2tEntries():
                if shown != on:
                    bt.setLayerShown(lid, on)

    def _wfZoom(self, it):
        """Double-click: show the item if it was ticked off, then zoom to it (view direction kept)."""
        if it is None:
            return
        self.zoomObject(*it.data(Qt.ItemDataRole.UserRole))

    def zoomObject(self, kind, key):
        if kind == "strings":
            return
        if kind == "q2t":
            bt = getattr(self.plugin, "blockTree", None)
            if bt is not None:
                bt.zoomLayer(key)
            return
        outline_mode = key in self.hook.blockModels and self.cbBmDisplay.currentData() == "outline"
        if kind == "mesh" and key in self.hook.blockModels and self.blocksHidden(key):
            self.setBlocksShown(key, True)
        elif kind == "mesh" and key in self.hook.hiddenMeshes and not outline_mode:
            self.hook.setMeshVisible(key, True)
        elif kind == "overlay" and key in self.hook.hiddenOverlays:
            self.hook.setOverlayVisible(key, True)
        self.hook.zoomTo(key)

    def _wfRemove(self):
        keys = [it.data(Qt.ItemDataRole.UserRole) for it in self.lstWf.selectedItems()]
        q2t = [k[1] for k in keys if isinstance(k, (tuple, list)) and k[0] == "q2t"]
        if q2t:                                   # 3D layers: hide and take off the list (the layer stays in QGIS)
            bt = getattr(self.plugin, "blockTree", None)
            for lid in q2t:
                if bt is not None:
                    bt.setLayerShown(lid, False)
                if lid in getattr(self, "_q2tPinned", []):
                    self._q2tPinned.remove(lid)
            self._fillWfList()
        rest = [k for k in keys if isinstance(k, (tuple, list)) and k[0] != "q2t"]
        if rest or not q2t:
            self.removeItems(rest)

    def _removeSelectedWireframes(self):
        keys = [("mesh", d[1]) for d in (self._key(it) for it in self.lstStrings.selectedItems())
                if isinstance(d, (tuple, list)) and d[0] == "wf"]
        if not keys:
            self.plugin._msg("Select the wireframes to remove in the Wireframing box first.", Qgis.MessageLevel.Info, 5)
            return
        self.removeItems(keys)

    def removeItems(self, keys):
        """Remove items from the 3D view; offers to delete what QGeo 3D saved for them as well
        (a saved wireframe's entry in its GeoPackage, or GeoPackages written on import). Source files
        (.dm, .DAT, DXF, ...) are never deleted, nor anything in a protected folder."""
        from qgis.PyQt.QtWidgets import QMessageBox
        if not keys:
            self.plugin._msg("Select what to remove first.", Qgis.MessageLevel.Info, 4)
            return
        files, saved = set(), []
        for kind, key in keys:
            if kind == "mesh" and str(key).startswith("built") and self.wireframeGpkg():
                saved.append(key)
            for f in getattr(self, "gpkgOf", {}).get(key, ()):
                if os.path.exists(f) and not is_protected(f):
                    files.add(f)
        delete = False
        if files or saved:
            lines = [f"  • wireframe '{self.hook.meshes[k].name}' in {os.path.basename(self.wireframeGpkg())}"
                     for k in saved if k in self.hook.meshes]
            lines += [f"  • {os.path.basename(f)}  ({os.path.dirname(f)})" for f in sorted(files)]
            mb = QMessageBox(QMessageBox.Icon.Question, "Remove",
                             f"Remove {len(keys)} item(s) from the 3D view.\n\nAlso delete what QGeo 3D saved for them?\n"
                             + "\n".join(lines) + "\n\nSource files are never deleted.", parent=self)
            bView = mb.addButton("Remove from view only", QMessageBox.ButtonRole.AcceptRole)
            bDel = mb.addButton("Remove and delete", QMessageBox.ButtonRole.DestructiveRole)
            mb.addButton(QMessageBox.StandardButton.Cancel)
            mb.setDefaultButton(bView)
            mb.exec()
            if mb.clickedButton() not in (bView, bDel):
                return
            delete = mb.clickedButton() is bDel
        for kind, key in keys:
            if key != "strings":
                getattr(self, "imports", {}).pop(key, None)
            if kind == "mesh" and key in self.hook.blockModels:
                self.hook.removeBlocks(key)
                self._bmSectionUpdate()
                self._bmUpdateLabel()
            elif kind == "mesh":
                self.hook.removeMesh(key)
                if key == "manual":
                    self._manualTris = []
            elif str(key).startswith("drill:"):
                self.clearDrill(key[6:])
            elif key == "blocksec":
                self.cbBmDisplay.setCurrentIndex(0)
            elif str(key).startswith(("surpac:", "mm:", "mmpts:", "csv:", "cloud:", "omf:")):
                self.hook.setOverlay(key, None)
                getattr(self, "_clouds", {}).pop(key, None)
            elif key == "strings":
                self.plugin._msg("Strings stay while a strings GeoPackage is open - untick to hide them, or "
                                 "delete them with Edit strings ▸ Select.", Qgis.MessageLevel.Info)
        if not delete:
            return
        from ..core.strings import delete_saved_wireframe
        done, failed = [], []
        for k in saved:
            try:
                if delete_saved_wireframe(self.wireframeGpkg(), int(str(k)[5:])):
                    done.append(f"wireframe #{str(k)[5:]}")
            except Exception as e:
                failed.append(f"wireframe #{str(k)[5:]}: {e}")
        for f in sorted(files):
            try:
                self._dropLayersUsing(f)
                os.remove(f)
                done.append(os.path.basename(f))
            except OSError as e:
                failed.append(f"{os.path.basename(f)}: {e} (QGIS may still hold it open - try after a restart)")
        for k in [k for k, v in getattr(self, "gpkgOf", {}).items() if v & files]:
            self.gpkgOf[k] -= files
        self._fillWfList()
        if done:
            self.plugin._msg("Deleted: " + ", ".join(done), Qgis.MessageLevel.Info, 8)
        if failed:
            self.plugin._msg("Not deleted: " + "; ".join(failed), Qgis.MessageLevel.Warning, 12)

    # ---------------------------------------------------------------- query
    QUERY_SCOPE_KEY = "/QGeo3D/queryScope"
    QUERY_SCOPES = [("Anything clicked", "any"), ("Only the selected layer", "selected")]

    def queryScope(self):
        v = QSettings().value(self.QUERY_SCOPE_KEY, "any")
        return v if v in ("any", "selected") else "any"

    def setQueryScope(self, scope):
        """Query anything clicked ('any') or only the layer picked in the 3D layer list ('selected'). Kept."""
        scope = scope if scope in ("any", "selected") else "any"
        QSettings().setValue(self.QUERY_SCOPE_KEY, scope)
        cb = getattr(self, "cbQScope", None)
        if cb is not None and cb.currentData() != scope:
            cb.blockSignals(True)
            cb.setCurrentIndex(max(0, cb.findData(scope)))
            cb.blockSignals(False)
        vt = self._vtb()
        if vt is not None and hasattr(vt, "syncQueryScope"):
            vt.syncQueryScope(scope)
        self._pushQueryScope()

    def _queryOnly(self):
        """With 'only the selected layer': what Query may hit - {meshes, layers (QGIS ids), js (3D page ids),
        blocks, label}; None when anything clicked is queried."""
        if self.queryScope() != "selected":
            return None
        spec = {"meshes": [], "layers": [], "blocks": [], "label": ""}
        kind, val = getattr(self, "_listPick", (None, None))
        prj = QgsProject.instance()
        if kind == "layer" or (kind == "obj" and isinstance(val, tuple) and val[0] == "qlayer"):
            lid = val if kind == "layer" else val[1]
            ml = prj.mapLayer(lid)
            if ml is not None:
                spec["layers"] = [lid]
                spec["meshes"] = list(getattr(self.hostedWf, "mids", {}).get(lid, []))
                spec["label"] = ml.name()
        elif kind == "obj" and isinstance(val, tuple) and len(val) == 2:
            k, key = val
            if k in ("wf", "mesh") and key in self.hook.blockModels:
                spec["blocks"], spec["label"] = [key], self.hook.blockModels[key].name
            elif k in ("wf", "mesh") and key in self.hook.meshes:
                spec["meshes"], spec["label"] = [key], self.hook.meshes[key].name
            elif k == "ifile":
                n = self._treeNode(val) or {}
                spec["meshes"] = [c["id"][1] for c in n.get("children", []) if c["id"][0] == "wf"]
                spec["label"] = os.path.basename(str(key))
            elif k == "overlay" and str(key).startswith("drill:"):
                dl = prj.mapLayer(str(key)[6:])
                if dl is not None:
                    spec["layers"], spec["label"] = [dl.id()], dl.name()
            elif k in ("slayer", "string", "sfile") or (k == "overlay" and key == "strings"):
                if self.store.layer is not None:
                    spec["layers"], spec["label"] = [self.store.layer.id()], "the strings"
        js = []
        w = self.hook._window
        if w is not None and spec["layers"]:
            with contextlib.suppress(Exception):
                js = [str(lyr.jsLayerId) for lyr in w.settings.layers()
                      if lyr.mapLayer is not None and lyr.mapLayer.id() in spec["layers"]]
        spec["js"] = js
        return spec

    def _pushQueryScope(self):
        spec = self._queryOnly()
        self.hook.queryOnly = spec
        if self.hook._window is not None:
            self.hook.js(f"window.Q2T4 && Q2T4.setQueryOnly && Q2T4.setQueryOnly({json.dumps(spec)})")

    def _queryCandidates(self):
        """Visible line/point layers to test against the click ray: label, QgsVectorLayer."""
        out, seen = [], set()
        w = self.hook._window
        if w is not None:
            for lyr in w.settings.layers():
                if lyr.visible and lyr.type in (1, 2) and lyr.mapLayer is not None:     # POINT, LINESTRING
                    out.append((lyr.name, lyr.mapLayer))
                    seen.add(lyr.mapLayer.id())
        for dlid in self._drillKeys():
            if self._dk(dlid) in self.hook.hiddenOverlays:
                continue
            dl = QgsProject.instance().mapLayer(dlid)
            if dl is not None and dl.id() not in seen:
                out.append((dl.name(), dl))
                seen.add(dl.id())
        if self.store.layer is not None and "strings" in self.hook.overlays and "strings" not in self.hook.hiddenOverlays:
            if self.store.layer.id() not in seen:
                out.append(("Strings", self.store.layer))
        return out

    def _handleQuery(self, ev):
        from ..core import query as Q
        import json
        hit = ev.get("hit")
        only = self._queryOnly()
        if only is not None:
            if not (only["meshes"] or only["layers"] or only["blocks"]):
                html = ("<b>No layer selected</b><div class='q2t4-q-note'>Query is set to the selected layer only: "
                        "pick a layer or object in the 3D layer list (or set Query to Anything clicked).</div>")
                self.lblQTitle.setText("<b>No layer selected</b> - pick one in the 3D layer list, or set Query to "
                                       "Anything clicked.")
                self.hook.js(f"window.Q2T4 && Q2T4.showQueryResult({json.dumps(html)}, null, null)")
                return
            if hit and not ((hit.get("block") is not None and hit["block"] in only["blocks"]) or
                            (hit.get("mesh") is not None and hit["mesh"] in only["meshes"]) or
                            (hit.get("jsLayerId") is not None and str(hit["jsLayerId"]) in only["js"])):
                hit = ev["hit"] = None                   # something else was in front: looked through
        if hit and hit.get("block") is not None and hit["block"] in self.hook.blockModels:
            bm = self.hook.blockModels[hit["block"]]
            try:
                i = int(bm.classes[hit["cls"]][2][hit["instance"]])
                rows = bm.row(i)
                res = {"title": f"{bm.name}  ·  block {i + 1}", "rows": rows,
                       "point": [float(x) for x in bm.world(bm.xyz[i])], "highlight": None}
                html = self._showQuery(res)
                c, sz = bm.xyz[i], bm.size[i] / 2.0
                corners = [[c[0] + dx * sz[0], c[1] + dy * sz[1], c[2] + dz * sz[2]] for dx, dy, dz in
                           ((-1, -1, -1), (1, -1, -1), (1, 1, -1), (-1, 1, -1), (-1, -1, -1), (-1, -1, 1), (1, -1, 1),
                            (1, 1, 1), (-1, 1, 1), (-1, -1, 1), (-1, 1, 1), (-1, 1, -1), (1, 1, -1), (1, 1, 1),
                            (1, -1, 1), (1, -1, -1))]
                corners = bm.world(corners).tolist()
                self.hook.js(f"window.Q2T4 && Q2T4.showQueryResult({json.dumps(html)}, {json.dumps(corners)}, {json.dumps(res['point'])})")
            except (IndexError, KeyError, TypeError) as e:
                log(f"Block query failed: {e}")
            return
        if hit:
            if hit.get("mesh") is not None and hit["mesh"] in self.hook.meshes:
                m = self.hook.meshes[hit["mesh"]]
                st = m.stats()
                hit["name"] = m.name
                info = {"Triangles": st["triangles"], "Closed": "yes" if st.get("closed") else "no"}
                if st.get("volume") is not None:
                    from ..core import units as U
                    if U.unit() == "ft":
                        info["Volume ft³"] = round(st["volume"], 2)
                    info["Volume m³"] = round(U.to_m3(st["volume"]), 2)
                info["Source"] = m.source
                hit["info"] = info
            elif hit.get("jsLayerId") is not None and self.hook._window is not None:
                for lyr in self.hook._window.settings.layers():
                    if str(lyr.jsLayerId) == str(hit["jsLayerId"]):
                        hit["name"] = lyr.name
                        if lyr.mapLayer is not None:
                            hit["qgisLayerId"] = lyr.mapLayer.id()
                        break
        try:
            cands = self._queryCandidates()
            if only is not None:
                cands = [(lab, ly) for lab, ly in cands if ly.id() in only["layers"]]
            res = Q.query(ev, cands, self.hook.clipSpec(),
                          self.canvas.mapSettings().destinationCrs())
            htmlStr = self._showQuery(res)
        except Exception as e:
            res, htmlStr = None, f"<b>Query failed</b><div>{e}</div>"
            log(f"Query failed: {e}")
        hl = res.get("highlight") if res else None
        pt = res.get("point") if res else None
        self.hook.js(f"window.Q2T4 && Q2T4.showQueryResult({json.dumps(htmlStr)}, {json.dumps(hl)}, {json.dumps(pt)})")

    # ---------------------------------------------------- query: inspector

    @staticmethod
    def _shown(k, v):
        return not (v is None or (hasattr(v, "isNull") and v.isNull()) or v == "" or
                    str(k).startswith("q2t4_") or k == "fid")

    @staticmethod
    def _fmt(v):
        if isinstance(v, float):
            return f"{v:,.2f}" if abs(v) >= 1e5 else (f"{v:.4f}".rstrip("0").rstrip(".") or "0")
        return str(v)

    def _showQuery(self, res):
        """Fill Inspector ▸ Query with every field and return the compact HTML card for the 3D view."""
        import html as H
        self._lastQuery = res
        self.tblQ.setRowCount(0)
        if res is None:
            self.lblQTitle.setText("<b>Nothing here</b> - no object within the section under the cursor.")
            self.bQSel.setEnabled(False)
            self.bQZoom.setEnabled(False)
            return "<b>Nothing here</b><div class='q2t4-q-note'>No object within the section under the cursor.</div>"
        p = res["point"]
        self.lblQTitle.setText(f"<b>{H.escape(str(res['title']))}</b><br>"
                               f"<span style='font-family:Consolas,monospace'>E {p[0]:,.2f} &nbsp;N {p[1]:,.2f} "
                               f"&nbsp;RL {p[2]:,.2f}</span>")
        rows = [(k, v) for k, v in res["rows"] if self._shown(k, v)]
        self.tblQ.setRowCount(len(rows))
        for r, (k, v) in enumerate(rows):
            self.tblQ.setItem(r, 0, QTableWidgetItem(str(k)))
            it = QTableWidgetItem(self._fmt(v))
            if isinstance(v, (int, float)):
                it.setTextAlignment(int(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter))
            self.tblQ.setItem(r, 1, it)
        self.tblQ.resizeColumnToContents(0)
        self.bQSel.setEnabled(bool(res.get("layer_id")) and res.get("fid") is not None)
        self.bQZoom.setEnabled(True)

        card = [f"<div class='q2t4-q-title'>{H.escape(str(res['title']))}</div>",
                f"<div class='q2t4-q-xyz'>E {p[0]:,.1f} &nbsp; N {p[1]:,.1f} &nbsp; RL {p[2]:,.1f}</div>"]
        # every field: hole / sample / interval first, then the grades (highlighted), then the rest
        from ..core.fieldnames import grade_info
        import re as _re
        first_re = _re.compile(r"^(hole|bhid|dhid|hole_?id|holeid|sample|sample_?id|sampleid|from|to|depth_?from|"
                               r"depth_?to|from_?m|to_?m|m_?from|m_?to)$", _re.I)
        rest = [(k, v) for k, v in rows if str(k).upper() not in COORD_FIELDS]
        head = [(k, v) for k, v in rest if first_re.match(str(k))]
        grades = [(k, v) for k, v in rest if (k, v) not in head and grade_info(str(k)) is not None]
        other = [(k, v) for k, v in rest if (k, v) not in head and (k, v) not in grades]
        gset = {str(k) for k, _v in grades}
        if rest:
            card.append("<table>" + "".join(
                f"<tr><td>{H.escape(str(k))}</td><td{' class=q2t4-q-g' if str(k) in gset else ''}>"
                f"{H.escape(self._fmt(v))}</td></tr>" for k, v in head + grades + other) + "</table>")
        card.append(f"<div class='q2t4-q-note'>{len(rows)} fields · also in Inspector ▸ Query</div>")
        qt = getattr(self, "queryTab", 3)
        if self.tabs.currentIndex() != qt and self.isVisible():
            self.tabs.setCurrentIndex(qt)
        return "".join(card)

    def _toggleQuery(self, on):
        self.hook.setQueryMode(on)
        vt = self._vtb()
        if vt is not None:
            vt._mirror(vt.aQuery, on)

    def _querySelect(self):
        q = self._lastQuery
        lyr = QgsProject.instance().mapLayer(q.get("layer_id")) if q else None
        if lyr is None:
            return
        lyr.selectByIds([int(q["fid"])])
        self.iface.setActiveLayer(lyr)
        self.plugin._msg(f"Selected feature {q['fid']} in {lyr.name()}")

    def _queryZoom(self):
        q = self._lastQuery
        if q:
            x, y, z = q["point"]
            self.hook.js(f"window.Q2T4 && Q2T4._setOrbit(Q2T4.mapToWorld({x}, {y}, {z}))")

    # --------------------------------------------------- saved sections
    def _fillSecList(self):
        self.lstSec.clear()
        for r in load_sections(self.store.path) if self.store.path else []:
            it = QListWidgetItem(f"{r['name']}  ·  {r['width']:g} m")
            it.setData(Qt.ItemDataRole.UserRole, r)
            self.lstSec.addItem(it)

    def saveSection(self):
        s = self.currentSection()
        if s is None and self.secMode == "horizontal":
            self.plugin._msg("Saved sections hold vertical sections. A horizontal section is kept with a saved "
                             "view (Saved views ▸ +).", Qgis.MessageLevel.Info)
            return
        if s is None:
            self.plugin._msg("Draw a section first.", Qgis.MessageLevel.Warning)
            return
        name, ok = QInputDialog.getText(self, "Save section", "Name:",
                                        text=f"Az {s.azimuth:.0f} {self.offset:+.0f} m")
        if not ok or not name.strip():
            return
        try:
            self.ensureStore()
            save_section(self.store.path, s, name.strip())
        except Exception as e:
            self.plugin._msg(f"Could not save section: {e}", Qgis.MessageLevel.Critical, 10)
            return
        self._fillSecList()

    SEC_WIDTH_KEY = "/QGeo3D/sectionWidth"
    SEC_WIDTH_DEFAULT = 20.0

    def _lastSecWidth(self):
        """The section width / level thickness last used, in any project (20 m the first time)."""
        try:
            v = float(QSettings().value(self.SEC_WIDTH_KEY, self.SEC_WIDTH_DEFAULT))
        except (TypeError, ValueError):
            v = self.SEC_WIDTH_DEFAULT
        return v if 0.1 <= v <= 100000 else self.SEC_WIDTH_DEFAULT

    def _keepSecWidth(self, v):
        QSettings().setValue(self.SEC_WIDTH_KEY, float(v))

    def loadSavedSection(self):
        it = self.lstSec.currentItem()
        if it is None:
            return
        r = it.data(Qt.ItemDataRole.UserRole)
        self.spWidth.blockSignals(True)
        self.spWidth.setValue(r["width"])
        self.spWidth.blockSignals(False)
        self._keepSecWidth(r["width"])
        self.setSection(r["a"], r["b"])

    def deleteSavedSection(self):
        it = self.lstSec.currentItem()
        if it is None:
            return
        try:
            delete_section(self.store.path, it.data(Qt.ItemDataRole.UserRole)["fid"])
        except Exception as e:
            self.plugin._msg(f"Could not delete section: {e}", Qgis.MessageLevel.Critical, 10)
        self._fillSecList()

    # ------------------------------------------------------------- HUD
    def _vtb(self):
        return getattr(self.plugin, "viewerToolbar", None)

    def _updateHud(self, *_):
        s = self.currentSection()
        chip = None if s is None else (f"Section {s.azimuth:.1f}° · looking {s.view_azimuth:.1f}° · "
                                       f"{s.width:g} m · {self.offset:+.1f} m")
        lv = self.levelSpec()
        if lv:
            chip = f"Level {lv['rl']:,.1f} mRL · {lv['width']:g} m thick"
        items = []
        for mid, m in self.hook.meshes.items():
            if mid not in self.hook.hiddenMeshes and len(m.vertices):
                mn, mx = m.vertices.min(axis=0), m.vertices.max(axis=0)
                items.append({"bbox": [float(mn[0]), float(mn[1]), float(mx[0]), float(mx[1])], "color": "#E2A72E"})
        for bid, bm in self.hook.blockModels.items():
            bb = bm.world_bbox() if bid not in self.hook.hiddenMeshes else None
            if bb:
                items.append({"bbox": bb, "color": "#5FB36B"})
        for _dlid in self._drillKeys():
            if self._dk(_dlid) in self.hook.hiddenOverlays:
                continue
            lyr = QgsProject.instance().mapLayer(_dlid)
            if lyr is not None:
                e = lyr.extent()
                if not e.isEmpty():
                    items.append({"bbox": [e.xMinimum(), e.yMinimum(), e.xMaximum(), e.yMaximum()], "color": "#D24BFF"})
        inset = None
        if s is not None:                 # the section window only means something with a section line
            inset = {"items": items, "slab": [list(p) for p in s.slab_polygon()], "line": [list(s.a), list(s.b)],
                     "dir": list(s.n)}
        from ..core.crs import short_name
        prj = self.projectCrs()
        u = self._mapUnit(prj)
        sec_txt = None
        if s is not None:
            cx, cy = s.centre
            az = s.azimuth % 180.0
            if min(abs(az - 0), abs(az - 180)) < 0.05:          # N-S line: an easting section
                sec_txt = f"Section {cx:,.1f} {u}E"
            elif abs(az - 90) < 0.05:                            # E-W line: a northing section
                sec_txt = f"Section {cy:,.1f} {u}N"
            else:
                sec_txt = f"Section az {s.azimuth:.1f}° · centre {cx:,.1f} {u}E  {cy:,.1f} {u}N"
            if abs(self.offset) > 1e-9:
                sec_txt += f"  ({self.offset:+.1f} {u})"
        if lv:
            sec_txt = f"Level {lv['rl']:,.1f} {u}RL"
        from ..core.units import m_per_unit as _mpu
        self.hook.setHud(chip=chip, inset=inset,
                         scale={"crs": short_name(prj), "crsFull": f"{prj.authid()} {prj.description()}",
                                "section": sec_txt, "unit": self._mapUnit(prj), "mpu": _mpu(prj)})
        vt = self._vtb()
        if vt is not None:
            try:
                vt.syncSection()
            except RuntimeError:
                pass

    @staticmethod
    def _mapUnit(crs):
        """'ft' for foot-based CRSs, else 'm' (labels: mE / mN / mRL or ftE / ftN / ftRL)."""
        try:
            from qgis.core import QgsUnitTypes
            name = QgsUnitTypes.toAbbreviatedString(crs.mapUnits()).lower()
        except Exception:
            name = ""
        return "ft" if "ft" in name or "feet" in name or "foot" in name else "m"

    # ------------------------------------------------------------ Datamine
    def openDatamineDialog(self):
        from qgis.PyQt.QtCore import QSettings
        start = QSettings().value("/QGeo3D/lastDmDir", "")
        path, _ = QFileDialog.getOpenFileName(self, "Open Datamine file", start, "Datamine (*.dm *.DM)")
        if path:
            QSettings().setValue("/QGeo3D/lastDmDir", os.path.dirname(path))
            self.openDatamine(path)

    def openDatamine(self, path):
        """Route a .dm file by its fields: wireframe (pt/tr), block model or drillholes."""
        from ..core import dmfile
        try:
            k = dmfile.kind(path)
        except Exception as e:
            self.plugin._msg(f"Could not read {os.path.basename(path)}: {e}", Qgis.MessageLevel.Critical, 10)
            return None
        if k == "wireframe":
            try:
                return self.plugin.addFile(path)
            except Exception as e:
                self.plugin._msg(f"Could not load wireframe: {e}", Qgis.MessageLevel.Critical, 10)
                return None
        if k == "blockmodel":
            return self.loadBlockModel(path)
        if k == "drillholes":
            return self.loadDmDrillholes(path)
        self.plugin._msg(f"{os.path.basename(path)} is a Datamine {k} file; only wireframes, block models "
                         "and desurveyed drillholes are loaded so far.", Qgis.MessageLevel.Warning, 10)
        return None

    def loadDmDrillholes(self, path, crs=None, name=None):
        """Desurveyed Datamine drillholes -> work/<name>_drillholes.gpkg (in their own CRS),
        QGIS group, 3D snap overlay (reprojected to the project CRS by QGIS)."""
        from ..core.dmfile import read_drillholes, write_drillholes_gpkg
        import numpy as np
        if name is None:
            name = self._importName(f"{os.path.splitext(os.path.basename(path))[0]} drillholes (Datamine)", "drillholes")
            if name is None:
                return None
        if crs is None:
            from .crsdialog import ask_source_crs
            try:
                rows, _dm = read_drillholes(path)
                pts = np.array([r[3] for r in rows] + [r[4] for r in rows]) if rows else None
            except Exception:
                pts = None
            crs = ask_source_crs(self, path, pts)
            if crs is None:
                return None
        od = self._importDir(path, ro={"kind": "dmdh", "crs": crs})
        if od is None:
            return None
        out = self._freshGpkg(self._outPath(od, f"{self._safeName(name)}_drillholes.gpkg"))
        try:
            n = write_drillholes_gpkg(path, out, crs)
        except Exception as e:
            self.plugin._msg(f"Could not load drillholes: {e}", Qgis.MessageLevel.Critical, 10)
            return None
        prj = QgsProject.instance()
        root = prj.layerTreeRoot()
        gname = name
        old = root.findGroup(gname)
        if old is not None:
            root.removeChildNode(old)
        grp = root.insertGroup(0, gname)
        lyr = open_gpkg_layer(out, "intervals", f"{name} intervals")
        if lyr.isValid():
            prj.addMapLayer(lyr, False)
            grp.addLayer(lyr)
            self.iface.setActiveLayer(lyr)
            self.useDrillLayer()
            self._noteGpkg(self._dk(), out)
            self.registerImport(self._dk(), "overlay", path, crs,
                                reload=lambda c, p=path, n=name: self.loadDmDrillholes(p, c, n))
        self.plugin._msg(f"{n} intervals from {os.path.basename(path)} written to {out}", Qgis.MessageLevel.Success, 8)
        return n

    # -------------------------------------------------------------- Surpac
    def openSurpacDialog(self):
        from qgis.PyQt.QtCore import QSettings
        start = QSettings().value("/QGeo3D/lastSurpacDir", "")
        path, _ = QFileDialog.getOpenFileName(self, "Open Surpac file", start,
                                              "Surpac (*.str *.STR *.dtm *.DTM *.mdl *.MDL);;Strings (*.str *.STR);;"
                                              "DTM / solids (*.dtm *.DTM)")
        if path:
            QSettings().setValue("/QGeo3D/lastSurpacDir", os.path.dirname(path))
            self.openSurpac(path)

    def openSurpac(self, path):
        ext = os.path.splitext(path)[1].lower()
        if ext == ".dtm":
            try:
                return self.plugin.addFile(path)
            except Exception as e:
                self.plugin._msg(f"Could not load DTM: {e}", Qgis.MessageLevel.Critical, 10)
                return None
        if ext == ".str":
            return self.loadSurpacStrings(path)
        if ext == ".mdl":
            return self.loadBlockModel(path)
        self.plugin._msg(f"Not a Surpac file: {os.path.basename(path)}", Qgis.MessageLevel.Warning)
        return None

    def loadSurpacStrings(self, path, crs=None):
        """Surpac strings -> work/<name>_surpac.gpkg (in their own CRS), a QGIS layer and a 3D overlay
        (reprojected to the project CRS; vertices snap)."""
        from ..core.surpac import read_str, write_strings_gpkg
        from ..core.strings import polyline_payload
        from ..core.crs import transform_xyz
        name = os.path.splitext(os.path.basename(path))[0]
        if crs is None:
            from .crsdialog import ask_source_crs
            try:
                rec = read_str(path)["records"]
            except Exception:
                rec = None
            crs = ask_source_crs(self, path, rec)
            if crs is None:
                return None
        od = self._importDir(path, ro={"kind": "spstr", "crs": crs})
        if od is None:
            return None
        out = self._freshGpkg(self._outPath(od, f"{name}_surpac.gpkg"))
        try:
            n, polys = write_strings_gpkg(path, out, crs)
            polys = [transform_xyz(pl, crs, self.projectCrs()) for pl in polys]
        except Exception as e:
            self.plugin._msg(f"Could not load strings: {e}", Qgis.MessageLevel.Critical, 10)
            return None
        prj = QgsProject.instance()
        root = prj.layerTreeRoot()
        gname = "Surpac strings"
        grp = root.findGroup(gname) or root.insertGroup(0, gname)
        for node in list(grp.findLayers()):
            if node.layer() is not None and node.layer().source().startswith(out):
                grp.removeChildNode(node)
        lyr = open_gpkg_layer(out, "strings", name)
        self._noteGpkg(f"surpac:{name}", out)
        if lyr.isValid():
            prj.addMapLayer(lyr, False)
            grp.addLayer(lyr)
        self.hook.setOverlay(f"surpac:{name}", polyline_payload(polys, "#00b4ff", snap="all", point_size=0))
        self.registerImport(f"surpac:{name}", "overlay", path, crs,
                            reload=lambda c, p=path: self.loadSurpacStrings(p, c))
        self.plugin._msg(f"{n} string segment(s) from {os.path.basename(path)}", Qgis.MessageLevel.Success, 6)
        return n

    # ------------------------------------------------------------ Micromine
    MM_FILTER = ("Micromine (*.tridb *.TRIDB *.STR *.str *.DAT *.dat *.DHDB *.dhdb);;"
                 "Wireframes (*.tridb *.TRIDB *pt.dat *pt.DAT *tr.dat *tr.DAT);;"
                 "Strings (*.STR *.str);;Data files: points / strings / block model (*.DAT *.dat);;"
                 "Drillhole database (*.DHDB *.dhdb)")

    def openMicromineDialog(self):
        from qgis.PyQt.QtCore import QSettings
        start = QSettings().value("/QGeo3D/lastMmDir", "")
        paths, _ = QFileDialog.getOpenFileNames(self, "Open Micromine files", start, self.MM_FILTER)
        if not paths:
            return
        QSettings().setValue("/QGeo3D/lastMmDir", os.path.dirname(paths[0]))
        from ..core import micromine as mm
        wf = [p for p in paths if p.lower().endswith(".dat") and mm.is_mesh_dat(p)]
        if wf:                                   # wireframe .DAT pairs: opened together, asked once
            self.openMmWireframes(wf)
        for p in paths:
            if p not in wf:
                self.openMicromine(p)

    def openMicromine(self, path):
        """Route a Micromine file: .tridb wireframes, .DHDB drillholes, .STR/.DAT by their fields
        (block model, strings, points; downhole interval files need their .DHDB)."""
        from ..core import micromine as mm
        ext = os.path.splitext(path)[1].lower()
        try:
            if ext == ".tridb":
                return self.loadTridb(path)
            if ext == ".dhdb":
                return self.loadDhdb(path)
            k = mm.dat_kind(path)
        except Exception as e:
            self.plugin._msg(f"Could not read {os.path.basename(path)}: {e}", Qgis.MessageLevel.Critical, 10)
            return None
        if k == "wireframe":
            return self.openMmWireframes([path])
        if k == "blockmodel":
            return self.loadBlockModel(path)
        if k == "strings":
            return self.loadMmStrings(path)
        if k == "points":
            return self.loadMmPoints(path)
        if k == "intervals":
            self.plugin._msg(f"{os.path.basename(path)} is a downhole interval file (FROM / TO, no coordinates): "
                             "open the drillhole database (.DHDB) that uses it.", Qgis.MessageLevel.Warning, 10)
            return None
        self.plugin._msg(f"{os.path.basename(path)} has no east / north fields, so there is nothing to place in 3D.",
                         Qgis.MessageLevel.Warning, 10)
        return None

    def openMmWireframes(self, paths, crs=None):
        """Wireframes written as points + triangles .DAT pairs (either half of each pair given; both halves
        given open it once). Several pairs: ticked in a list, then one coordinate system and one import
        question for all of them."""
        from qgis.PyQt.QtWidgets import QMessageBox
        from ..core import micromine as mm
        from ..core.crs import transform_xyz
        from .pickdialog import pick_items
        infos, seen = [], set()
        for p in paths:
            try:
                i = mm.mesh_dat_info(p)
            except Exception as e:
                self.plugin._msg(f"Could not open {os.path.basename(p)}: {e}", Qgis.MessageLevel.Warning, 10)
                continue
            key = os.path.normcase(os.path.abspath(i["pt"]))
            if key not in seen:
                seen.add(key)
                infos.append(i)
        if not infos:
            return None
        infos.sort(key=lambda i: i["name"].lower())
        if len(infos) > 1:
            rows = [(f"{i['name']}  ·  {i['triangles']:,} tri", i["triangles"] <= 500000,
                     f"{i['points']:,} points\n{os.path.basename(i['pt'])}\n{os.path.basename(i['tr'])}")
                    for i in infos]
            sel = pick_items(self, "Open wireframes",
                             f"{len(infos)} wireframes (points + triangles .DAT pairs). Tick the ones to open "
                             "(large surfaces are unticked: over 500,000 triangles is slow in the 3D view).", rows)
            if not sel:
                return None
            infos = [infos[k] for k in sel]
        big = sum(i["triangles"] for i in infos)
        if big > 3000000 and QMessageBox.question(
                self, "Large wireframes", f"{big:,} triangles in total. The 3D view may become slow or run out of "
                "memory. Open anyway?") != QMessageBox.StandardButton.Yes:
            return None
        meshes = []
        for i in infos:
            self.plugin.busy.start(f"Reading {i['name']} ({i['triangles']:,} triangles)")
            try:
                m, info = mm.read_mesh_dat(i["pt"])
                if info.get("dropped"):
                    m.warnings.append(f"{info['dropped']} triangle(s) referenced missing points and were dropped")
                meshes.append((m, i["pt"]))
            except Exception as e:
                self.plugin._msg(f"Could not read {i['name']}: {e}", Qgis.MessageLevel.Critical, 10)
            finally:
                self.plugin.busy.stop(sys.exc_info()[0] is None)
        if not meshes:
            return None
        by_hand = crs is None and not getattr(self, "_reloading", False)
        if crs is None:
            from .crsdialog import ask_source_crs
            import numpy as np
            crs = ask_source_crs(self, meshes[0][1], np.vstack([m.vertices[::max(1, len(m.vertices) // 20000)]
                                                                 for m, _p in meshes]))
            if crs is None:
                return None
        keep = "readonly"
        if by_hand:                              # the one import question, once for all of them
            what = meshes[0][0].name if len(meshes) == 1 else f"{len(meshes)} wireframes"
            keep = self._storageChoice(what, meshes[0][1], folder=False)
            if keep is None:
                return None
        out = []
        prj = self.projectCrs()
        for m, ptp in meshes:
            m.src_vertices = m.vertices.copy()
            m.src_crs = crs
            m.vertices = transform_xyz(m.src_vertices, crs, prj)
            res = self.plugin.addMesh(m)
            if res:
                self.registerImport(res[0], "mesh", ptp, crs)
                out.append(res)
        if out and keep != "readonly":
            mids = [r[0] for r in out]
            tgt = keep[1] if keep[0] == "add" else None
            QTimer.singleShot(0, lambda: self.meshesToGpkg(mids, tgt))
        if out:
            self.plugin._msg(f"{len(out)} wireframe(s) opened: " + ", ".join(m.name for m, _p in meshes[:4])
                             + (" …" if len(meshes) > 4 else ""), Qgis.MessageLevel.Success, 8)
        return out

    def loadTridb(self, path, crs=None, names=None, reload=False):
        """Wireframes from a Micromine .tridb (ticked in a list when the file holds more than one).
        Each becomes a mesh in the Micromine colour; CRS asked once for the file."""
        from qgis.PyQt.QtWidgets import QMessageBox
        from ..core import micromine as mm
        from ..core.crs import transform_xyz
        from .pickdialog import pick_items
        items = mm.list_tridb(path)
        if not items:
            self.plugin._msg(f"{os.path.basename(path)} holds no wireframes.", Qgis.MessageLevel.Warning, 8)
            return None
        if names is None:
            if len(items) == 1:
                names = [items[0]["name"]]
            else:
                rows = []
                for w in items:
                    tri = f"{w['triangles']:,} tri" if w["triangles"] is not None else "?"
                    extra = " · ".join(x for x in (w["code"], w["title"]) if x)
                    rows.append((f"{w['name']}  ·  {tri}" + (f"  ·  {extra}" if extra else ""),
                                 (w["triangles"] or 0) <= 500000,
                                 f"{w['points'] or '?'} points; extent E {w['extent'][0]}–{w['extent'][1]}, "
                                 f"N {w['extent'][2]}–{w['extent'][3]}, RL {w['extent'][4]}–{w['extent'][5]}"))
                sel = pick_items(self, "Open wireframes",
                                 f"<b>{os.path.basename(path)}</b> holds {len(items)} wireframes. Tick the ones to open "
                                 "(large surfaces are unticked: over 500,000 triangles is slow in the 3D view).", rows)
                if not sel:
                    return None
                names = [items[i]["name"] for i in sel]
        big = sum((w["triangles"] or 0) for w in items if w["name"] in names)
        if big > 3000000 and QMessageBox.question(
                self, "Large wireframes", f"{big:,} triangles in total. The 3D view may become slow or run out of "
                "memory. Open anyway?") != QMessageBox.StandardButton.Yes:
            return None
        self.plugin.busy.start(f"Reading {os.path.basename(path)}")
        try:
            meshes = mm.read_tridb(path, names)
        except Exception as e:
            self.plugin._msg(f"Could not read {os.path.basename(path)}: {e}", Qgis.MessageLevel.Critical, 10)
            return None
        finally:
            self.plugin.busy.stop(sys.exc_info()[0] is None)
        if not meshes:
            return None
        # a fresh import asks where it is kept, whether or not its CRS had to be asked (Add / drop may have
        # settled it already); reopening the project or changing the CRS (a reload) doesn't ask again
        by_hand = not reload and not getattr(self, "_reloading", False)
        if crs is None:
            from .crsdialog import ask_source_crs
            import numpy as np
            crs = ask_source_crs(self, path, np.vstack([m.vertices for m, _w in meshes]))
            if crs is None:
                return None
        keep = "readonly"
        if by_hand:                              # the one import question: name -> CRS -> where it is kept
            what = names[0] if len(names) == 1 else f"{len(names)} wireframes from {os.path.basename(path)}"
            keep = self._storageChoice(what, path, folder=False)
            if keep is None:
                return None
        out = []
        prj = self.projectCrs()
        for m, w in meshes:
            m.src_vertices = m.vertices.copy()
            m.src_crs = crs
            m.vertices = transform_xyz(m.src_vertices, crs, prj)
            style = {"color": m.color} if m.color else {}
            res = self.plugin.addMesh(m, **style)
            if res:
                self.registerImport(res[0], "mesh", path, crs)
                out.append(res)
        if out and keep != "readonly":
            mids = [r[0] for r in out]
            tgt = keep[1] if keep[0] == "add" else None
            QTimer.singleShot(0, lambda: self.meshesToGpkg(mids, tgt))
        return out

    def _mmGroup(self, gname, out):
        prj = QgsProject.instance()
        root = prj.layerTreeRoot()
        grp = root.findGroup(gname) or root.insertGroup(0, gname)
        for node in list(grp.findLayers()):
            if node.layer() is not None and node.layer().source().startswith(out):
                grp.removeChildNode(node)
        return prj, grp

    def loadMmStrings(self, path, crs=None):
        """Micromine strings (.STR or a .DAT with JOIN) -> work/<name>_mmstr.gpkg, QGIS layer, 3D overlay."""
        from ..core import micromine as mm
        from ..core.strings import mixed_payload
        from ..core.crs import transform_xyz
        name = os.path.splitext(os.path.basename(path))[0]
        if crs is None:
            from .crsdialog import ask_source_crs
            try:
                xyz = mm.read_points(path)[0]
            except Exception:
                xyz = None
            crs = ask_source_crs(self, path, xyz)
            if crs is None:
                return None
        od = self._importDir(path, ro={"kind": "mmstr", "crs": crs})
        if od is None:
            return None
        out = self._freshGpkg(self._outPath(od, f"{name}_mmstr.gpkg"))
        try:
            n, polys = mm.write_strings_gpkg(path, out, crs)
            single = [st["pts"] for st in mm.read_strings(path)["strings"] if len(st["pts"]) == 1]
            prj_polys = [transform_xyz(p, crs, self.projectCrs()) for p in polys + single]
        except Exception as e:
            self.plugin._msg(f"Could not load strings: {e}", Qgis.MessageLevel.Critical, 10)
            return None
        prj, grp = self._mmGroup("Micromine strings", out)
        lyr = open_gpkg_layer(out, "strings", name)
        self._noteGpkg(f"mm:{name}", out)
        if lyr.isValid():
            prj.addMapLayer(lyr, False)
            grp.addLayer(lyr)
        key = f"mm:{name}"
        self.hook.setOverlay(key, mixed_payload(prj_polys, "#ffb000", point_size=5))
        self.registerImport(key, "overlay", path, crs, reload=lambda c, p=path: self.loadMmStrings(p, c))
        extra = f" and {len(single)} single point(s)" if single else ""
        self.plugin._msg(f"{n} string(s){extra} from {os.path.basename(path)}", Qgis.MessageLevel.Success, 6)
        return n

    def loadMmPoints(self, path, crs=None):
        """Micromine points (.DAT / .STR with east, north[, RL]) -> work/<name>_mmpts.gpkg (PointZ, all
        fields), QGIS layer, 3D point overlay (vertices snap)."""
        from ..core import micromine as mm
        from ..core.strings import mixed_payload
        from ..core.crs import transform_xyz
        name = os.path.splitext(os.path.basename(path))[0]
        if crs is None:
            from .crsdialog import ask_source_crs
            try:
                xyz = mm.read_points(path)[0]
            except Exception as e:
                self.plugin._msg(f"Could not read {os.path.basename(path)}: {e}", Qgis.MessageLevel.Critical, 10)
                return None
            crs = ask_source_crs(self, path, xyz)
            if crs is None:
                return None
        od = self._importDir(path, ro={"kind": "mmpts", "crs": crs})
        if od is None:
            return None
        out = self._freshGpkg(self._outPath(od, f"{name}_mmpts.gpkg"))
        try:
            n, xyz = mm.write_points_gpkg(path, out, crs)
            p = transform_xyz(xyz, crs, self.projectCrs())
        except Exception as e:
            self.plugin._msg(f"Could not load points: {e}", Qgis.MessageLevel.Critical, 10)
            return None
        prj, grp = self._mmGroup("Micromine points", out)
        lyr = open_gpkg_layer(out, "points", name)
        self._noteGpkg(f"mmpts:{name}", out)
        if lyr.isValid():
            prj.addMapLayer(lyr, False)
            grp.addLayer(lyr)
        key = f"mmpts:{name}"
        self.hook.setOverlay(key, mixed_payload([q[None, :] for q in p], "#ff5ad2", point_size=4))
        self.registerImport(key, "overlay", path, crs, reload=lambda c, p=path: self.loadMmPoints(p, c))
        self.plugin._msg(f"{n:,} point(s) from {os.path.basename(path)}" +
                         (" (3D view shows 300,000 of them)" if n > 300000 else ""), Qgis.MessageLevel.Success, 6)
        return n

    # ---------------------------------------------------------- point clouds
    PC_FILTER = "Point clouds (*.las *.LAS *.laz *.LAZ)"
    PC_KEY_MAX = "/QGeo3D/cloudMaxPoints"

    def openPointCloudDialog(self):
        from qgis.PyQt.QtCore import QSettings
        start = QSettings().value("/QGeo3D/lastPcDir", "")
        path, _ = QFileDialog.getOpenFileName(self, "Open point cloud", start, self.PC_FILTER)
        if path:
            QSettings().setValue("/QGeo3D/lastPcDir", os.path.dirname(path))
            self.loadPointCloud(path)

    def openGridDialog(self):
        from qgis.PyQt.QtCore import QSettings
        start = QSettings().value("/QGeo3D/lastGridDir", "")
        paths, _ = QFileDialog.getOpenFileNames(self, "Open grids", start, "Grids (*.grd *.GRD);;All files (*)")
        if paths:
            QSettings().setValue("/QGeo3D/lastGridDir", os.path.dirname(paths[0]))
            for p in paths:
                self.loadGrid(p)

    def openGdbDialog(self):
        from qgis.PyQt.QtCore import QSettings
        start = QSettings().value("/QGeo3D/lastGridDir", "")
        paths, _ = QFileDialog.getOpenFileNames(self, "Open line databases", start,
                                                "Line databases (*.gdb *.GDB);;All files (*)")
        if paths:
            QSettings().setValue("/QGeo3D/lastGridDir", os.path.dirname(paths[0]))
            for p in paths:
                self.loadGdb(p)

    def loadGrid(self, path):
        """A .grd grid -> a QGIS raster layer (shown in 3D as a surface, or flat at an RL). Grids GDAL reads
        (Surfer and the like) are added as they are; grids with a 512-byte header are converted to GeoTIFF:
        read-only (in memory, rebuilt from the .grd when the project opens) or saved where you choose."""
        from qgis.core import QgsCoordinateReferenceSystem, QgsRasterLayer
        from qgis.PyQt.QtCore import QSettings
        from qgis.PyQt.QtWidgets import QMessageBox
        from ..core import grdfile, readonly
        name = os.path.splitext(os.path.basename(path))[0]
        if not grdfile.is_grd(path):
            if not grdfile.opens_in_gdal(path):
                self.plugin._msg(f"{os.path.basename(path)}: not a grid QGIS or QGeo 3D can read.",
                                 Qgis.MessageLevel.Warning, 8)
                return None
            lyr = self.plugin.iface.addRasterLayer(path, name)
            return lyr if lyr and lyr.isValid() else None
        try:
            g = grdfile.read(path)
        except Exception as e:
            self.plugin._msg(f"Could not read {os.path.basename(path)}: {e}", Qgis.MessageLevel.Critical, 10)
            return None
        hint = grdfile.crs_hint(path)
        crs = QgsCoordinateReferenceSystem(hint) if hint else None
        if crs is None or not crs.isValid():
            from .crsdialog import ask_source_crs
            crs = ask_source_crs(self, path, grdfile.corners(g))
            if crs is None:
                return None
        # where the GeoTIFF goes
        if (QSettings().value(BM_GPKG_KEY, "ask") or "ask") == "never":     # Converted files: read-only
            out = None
        else:
            box = QMessageBox(self)
            box.setWindowTitle("Import grid - read-only or GeoTIFF")
            box.setIcon(QMessageBox.Icon.Question)
            box.setText(f"<b>{os.path.basename(path)}</b> ({g['nx']} x {g['ny']} cells of {g['dx']:g} m): "
                        "keep it read-only, or save it as a GeoTIFF?")
            box.setInformativeText(
                f"Read-only: shown from {os.path.basename(path)} as it is. Nothing is written; it is read again "
                "from the file when the project opens.\nGeoTIFF: a .tif in a folder you choose, which any GIS "
                "can open.")
            bRo = box.addButton("Read-only", QMessageBox.ButtonRole.AcceptRole)
            bTif = box.addButton("Save GeoTIFF…", QMessageBox.ButtonRole.AcceptRole)
            box.addButton(QMessageBox.StandardButton.Cancel)
            box.setDefaultButton(bRo)
            box.exec()
            c = box.clickedButton()
            if c is bRo:
                out = None
            elif c is bTif:
                out = self._pickSaveTif(name, path)
                if not out:
                    return None
            else:
                return None
        if out is None:
            out = readonly.join(readonly.folder("grd", path, crs), name + ".tif")
        self.plugin.busy.start(f"Converting {os.path.basename(path)}")
        try:
            if readonly.is_ro(out):
                readonly.unlink(out)
            grdfile.to_tiff(path, out, crs.toWkt())
        except Exception as e:
            self.plugin.busy.stop(False)
            self.plugin._msg(f"Could not convert {os.path.basename(path)}: {e}", Qgis.MessageLevel.Critical, 10)
            return None
        self.plugin.busy.stop()
        lyr = QgsRasterLayer(out, name, "gdal")
        if not lyr.isValid():
            self.plugin._msg(f"{os.path.basename(path)}: the GeoTIFF didn't open in QGIS.", Qgis.MessageLevel.Critical, 10)
            return None
        lyr.setCrs(crs)
        self._gridStyle(lyr)
        QgsProject.instance().addMapLayer(lyr)
        where = "read-only" if readonly.is_ro(out) else out
        self.plugin._msg(f"{name}: {g['nx']} x {g['ny']} grid added ({crs.authid() or crs.description()}, {where}).",
                         Qgis.MessageLevel.Success, 6)
        return lyr

    def loadGdb(self, path):
        """A .gdb line database -> GeoPackage points (every channel) and survey lines, in a group of their own.
        Read-only (in memory, rebuilt from the .gdb when the project opens) or saved in a GeoPackage."""
        from qgis.core import QgsCoordinateReferenceSystem, QgsLayerTreeGroup
        from qgis.PyQt.QtWidgets import QComboBox as _CB, QDialog, QDialogButtonBox, QLabel
        from ..core import gdbfile, readonly
        if os.path.isdir(path):                          # an ArcGIS File Geodatabase: its layers, as any GIS file
            return self.openVectorFile(path)
        if not gdbfile.available():
            self.plugin._msg(gdbfile.INSTALL, Qgis.MessageLevel.Warning, 15)
            return None
        name = os.path.splitext(os.path.basename(path))[0]
        self.plugin.busy.start(f"Reading {os.path.basename(path)}")
        try:
            s = gdbfile.summary(path)
        except Exception as e:
            self.plugin.busy.stop(False)
            self.plugin._msg(f"Could not read {os.path.basename(path)}: {e}", Qgis.MessageLevel.Critical, 10)
            return None
        self.plugin.busy.stop()
        if not s["lines"] or not s["channels"]:
            self.plugin._msg(f"{os.path.basename(path)} holds no lines.", Qgis.MessageLevel.Warning, 8)
            return None
        if not s["x"] and not s["y"] and not s["rows"]:      # e.g. a VTEM waveform: channels, but no positions
            self.plugin._msg(f"{os.path.basename(path)} has no coordinate channels ({', '.join(s['channels'][:6])}) - "
                             "nothing to place on the map.", Qgis.MessageLevel.Warning, 10)
            return None
        # which channels are the coordinates
        dlg = QDialog(self)
        dlg.setWindowTitle("Line database - coordinates")
        lay = QFormLayout(dlg)
        lay.addRow(QLabel(f"<b>{os.path.basename(path)}</b>: {len(s['lines'])} lines, {len(s['channels'])} channels, "
                          f"{s['rows']:,} rows."))
        combos = {}
        for key, label, none in (("x", "Easting (X)", False), ("y", "Northing (Y)", False),
                                 ("z", "Height (Z)", True)):
            cb = _CB(dlg)
            if none:
                cb.addItem("(none - flat)", None)
            for c in s["channels"]:
                cb.addItem(c, c)
            i = cb.findData(s[key]) if s[key] else (0 if none else -1)
            cb.setCurrentIndex(max(0, i))
            combos[key] = cb
            lay.addRow(label, cb)
        bb = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel, dlg)
        bb.accepted.connect(dlg.accept)
        bb.rejected.connect(dlg.reject)
        lay.addRow(bb)
        if dlg.exec() != QDialog.DialogCode.Accepted:
            return None
        x, y, z = (combos[k].currentData() for k in ("x", "y", "z"))
        if not x or not y or x == y:
            self.plugin._msg("Choose two different channels for X and Y.", Qgis.MessageLevel.Warning, 8)
            return None
        crs = QgsCoordinateReferenceSystem(s["crs"]) if s["crs"] and x == s.get("x") and y == s.get("y") else None
        if crs is None or not crs.isValid():
            from .crsdialog import ask_source_crs
            crs = ask_source_crs(self, path, gdbfile.sample_xyz(path, x, y))
            if crs is None:
                return None
        ch = self._storageChoice(os.path.basename(path), path)
        if ch is None:
            return None
        if ch == "readonly":
            out = readonly.join(readonly.folder("gdb", path, crs, x=x, y=y, z=z, name=name), name + ".gpkg")
        elif ch[0] == "add":
            out = ch[1]
        else:
            out, k = os.path.join(ch[1], name + ".gpkg"), 2
            while os.path.exists(out):
                out, k = os.path.join(ch[1], f"{name}_{k}.gpkg"), k + 1
        self.plugin.busy.start(f"Converting {os.path.basename(path)}")
        try:
            if readonly.is_ro(out):
                readonly.unlink(out)
            pname, lname, rows, skipped = gdbfile.write_gpkg(path, out, crs.toWkt(), x, y, z, name)
        except Exception as e:
            self.plugin.busy.stop(False)
            self.plugin._msg(f"Could not convert {os.path.basename(path)}: {e}", Qgis.MessageLevel.Critical, 10)
            return None
        self.plugin.busy.stop()
        prj = QgsProject.instance()
        grp = prj.layerTreeRoot().insertGroup(0, name)
        added = []
        for ln in (lname, pname):
            if not ln:
                continue
            lyr = QgsVectorLayer(f"{out}|layername={ln}", ln, "ogr")
            if lyr.isValid():
                prj.addMapLayer(lyr, False)
                grp.addLayer(lyr)
                added.append(lyr)
        if not isinstance(grp, QgsLayerTreeGroup) or not added:
            self.plugin._msg(f"{os.path.basename(path)}: the GeoPackage didn't open in QGIS.", Qgis.MessageLevel.Critical, 10)
            return None
        where = "read-only" if readonly.is_ro(out) else out
        extra = f"; left out (arrays wider than {gdbfile.MAX_ARRAY}): {', '.join(skipped)}" if skipped else ""
        self.plugin._msg(f"{name}: {rows:,} points on {len(s['lines'])} line(s) ({crs.authid() or crs.description()}, "
                         f"{where}){extra}.", Qgis.MessageLevel.Success, 8)
        return added

    def openDemDialog(self):
        """Add ▸ Elevation (DEM)…"""
        from .demdialog import open_dem_dialog
        return open_dem_dialog(self)

    def _pickSaveTif(self, name, src, title="Save the grid as a GeoTIFF"):
        """A GeoTIFF to write (never in a protected folder); None if cancelled."""
        from qgis.PyQt.QtWidgets import QMessageBox
        start = os.path.join(self._defaultSaveDir(src), name + ".tif")
        while True:
            p, _ = QFileDialog.getSaveFileName(self, title, start, "GeoTIFF (*.tif)")
            if not p:
                return None
            if not p.lower().endswith((".tif", ".tiff")):
                p += ".tif"
            if not is_protected(p):
                self._lastSaveDir = os.path.dirname(p)
                return p
            QMessageBox.warning(self, "QGeo 3D",
                                f"{os.path.dirname(p)}\n\nis a protected folder, so QGeo 3D writes nothing there "
                                "(QGeo 3D ▸ Settings ▸ Protected folders…). Choose another place.")
            start = os.path.join(self._saveStart(os.path.dirname(p)), os.path.basename(p))

    @staticmethod
    def _gridStyle(lyr):
        """Colour a grid with a stretched rainbow ramp (2 - 98 % of its values)."""
        import numpy as _np
        from osgeo import gdal
        from qgis.core import QgsColorRampShader, QgsRasterShader, QgsSingleBandPseudoColorRenderer, QgsStyle
        try:
            prov = lyr.dataProvider()
            ds = gdal.Open(lyr.source())
            a = ds.GetRasterBand(1).ReadAsArray().astype(float)
            ds = None
            a = a[(a > -1e31) & _np.isfinite(a)]
            if not a.size:
                return
            lo, hi = (float(v) for v in _np.percentile(a, (2, 98)))
            if not hi > lo:
                return
            ramp = QgsStyle.defaultStyle().colorRamp("Turbo") or QgsStyle.defaultStyle().colorRamp("Spectral")
            if ramp is None:
                return
            sh = QgsColorRampShader(lo, hi, ramp)
            sh.classifyColorRamp(255, -1)
            rs = QgsRasterShader()
            rs.setRasterShaderFunction(sh)
            r = QgsSingleBandPseudoColorRenderer(prov, 1, rs)
            r.setClassificationMin(lo)
            r.setClassificationMax(hi)
            lyr.setRenderer(r)
        except Exception as e:
            log(f"Grid style: {e}")

    def loadPointCloudActiveLayer(self):
        from qgis.core import QgsPointCloudLayer
        lyr = self.plugin.iface.activeLayer()
        if not isinstance(lyr, QgsPointCloudLayer):
            self.plugin._msg("Select a point cloud layer (LAS / LAZ) in the Layers panel first.",
                             Qgis.MessageLevel.Info, 6)
            return None
        path = lyr.source().split("|")[0]
        if not os.path.isfile(path):
            self.plugin._msg(f"{lyr.name()} is not a local LAS / LAZ file ({lyr.providerType()}).",
                             Qgis.MessageLevel.Warning, 8)
            return None
        return self.loadPointCloud(path, lyr.crs(), name=lyr.name())

    def _pcProjectCrs(self, path):
        """CRS of a point cloud layer in the project that shows this file (set by the user), else None."""
        from qgis.core import QgsPointCloudLayer
        p = os.path.normcase(os.path.normpath(path))
        for lyr in QgsProject.instance().mapLayers().values():
            if isinstance(lyr, QgsPointCloudLayer) and lyr.crs().isValid() and \
                    os.path.normcase(os.path.normpath(lyr.source().split("|")[0])) == p:
                return lyr.crs()
        return None

    def loadPointCloud(self, path, crs=None, name=None, opts=None, ask=True):
        """LAS / LAZ -> coloured dots in the 3D view (thinned to a point budget). LAZ / COPC go through
        QGIS's PDAL tools first. Colour by the file's RGB, elevation, intensity, classification or an
        extra attribute; the style can be changed later (right-click ▸ Point cloud style…)."""
        from qgis.PyQt.QtCore import QSettings
        from qgis.PyQt.QtWidgets import QApplication
        from ..core import pointcloud as pc
        from ..core.crs import transform_xyz
        if not name:
            name = self._importName(os.path.splitext(os.path.basename(path))[0].replace(".copc", ""), "point cloud")
            if name is None:
                return None
        key = f"cloud:{name}"
        opts = dict(opts or {})
        opts.setdefault("max", int(QSettings().value(self.PC_KEY_MAX, 1000000) or 1000000))
        src = path
        self.plugin.busy.start(f"Reading {os.path.basename(path)}")
        try:
            h = pc.read_header(path)
            if h["compressed"] or path.lower().endswith(pc.COMPRESSED):
                self.plugin._msg(f"Converting {os.path.basename(path)} to LAS with QGIS's PDAL tools…",
                                 Qgis.MessageLevel.Info, 4)
                QApplication.processEvents()
                src = pc.to_las(path)
            cloud = pc.read_las(src, opts["max"])
        except Exception as e:
            self.plugin.busy.stop(False)
            self.plugin._msg(f"Could not read {os.path.basename(path)}: {e}", Qgis.MessageLevel.Critical, 10)
            return None
        self.plugin.busy.stop()
        if crs is None:
            crs = pc.las_crs(src) or self._pcProjectCrs(path)
        if crs is None:
            from .crsdialog import ask_source_crs
            crs = ask_source_crs(self, path, cloud["xyz"][:: max(1, len(cloud["xyz"]) // 2000)])
            if crs is None:
                return None
        choices = pc.colour_options(cloud["fields"])
        if ask or opts.get("by") not in [k for k, _l in choices]:
            res = self._pcStyleDialog(name, cloud, choices, opts)
            if res is None:
                return None
            if res["max"] != opts["max"]:                    # new point budget: read again
                QSettings().setValue(self.PC_KEY_MAX, res["max"])
                return self.loadPointCloud(path, crs, name, res, ask=False)
            opts = res
        self.plugin.busy.start(f"Building point cloud {os.path.basename(path)}")
        try:
            rgb, legend = pc.colours(cloud, opts["by"], log=opts.get("log", False))
            xyz = transform_xyz(cloud["xyz"], crs, self.projectCrs())
            spec = pc.payload(xyz, rgb, opts.get("size", 2))
        except Exception as e:
            self.plugin.busy.stop(False)
            self.plugin._msg(f"Could not show {os.path.basename(path)}: {e}", Qgis.MessageLevel.Critical, 10)
            return None
        self.plugin.busy.stop()
        if not hasattr(self, "_clouds"):
            self._clouds = {}
        self._clouds[key] = {"path": path, "name": name, "opts": opts, "shown": spec["count"],
                             "total": cloud["total"], "legend": legend}
        self.hook.setOverlay(key, spec)
        self.registerImport(key, "overlay", path, crs,
                            reload=lambda c, p=path, n=name, o=opts: self.loadPointCloud(p, c, n, o, ask=False))
        lg = ""
        if legend and "lo" in legend:
            lg = f" · {legend['label']} {legend['lo']:.4g} (blue) – {legend['hi']:.4g} (red)"
        part = f"{spec['count']:,} of {cloud['total']:,}" if spec["count"] < cloud["total"] else f"{spec['count']:,}"
        self.plugin._msg(f"{name}: {part} points{lg}", Qgis.MessageLevel.Success, 8)
        return spec["count"]

    def _pcStyleDialog(self, name, cloud, choices, opts):
        """Colour by / log scale / dot size / point budget. Returns the options, or None if cancelled."""
        from qgis.PyQt.QtWidgets import QDialog, QDialogButtonBox, QSpinBox
        dlg = QDialog(self)
        dlg.setWindowTitle(f"Point cloud: {name}")
        f = QFormLayout(dlg)
        f.addRow(QLabel(f"<b>{name}</b> - {cloud['total']:,} points "
                        f"(LAS {cloud['header']['version']}, point format {cloud['header']['format']})"))
        cb = QComboBox()
        for k, lab in choices:
            cb.addItem(lab, k)
        i = cb.findData(opts.get("by"))
        cb.setCurrentIndex(max(0, i))
        cbLog = QCheckBox("Log scale (for conductivity, resistivity, grades)")
        cbLog.setChecked(bool(opts.get("log", False)))
        cbLog.setEnabled(cb.currentData() not in ("RGB", "Classification", "Z"))
        cb.currentIndexChanged.connect(lambda *_: cbLog.setEnabled(cb.currentData() not in ("RGB", "Classification", "Z")))
        sp = QDoubleSpinBox()
        sp.setRange(0.5, 20)
        sp.setDecimals(1)
        sp.setSuffix(" px")
        sp.setValue(float(opts.get("size", 2)))
        mx = QSpinBox()
        mx.setRange(10000, 20000000)
        mx.setSingleStep(250000)
        mx.setGroupSeparatorShown(True)
        mx.setValue(int(opts.get("max", 1000000)))
        mx.setToolTip("Large clouds are thinned evenly to this many points. Over a few million points the 3D "
                      "view gets slow (QGIS 3) or may run out of memory.")
        f.addRow("Colour by", cb)
        f.addRow("", cbLog)
        f.addRow("Dot size", sp)
        f.addRow("Show up to", mx)
        bb = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel)
        bb.accepted.connect(dlg.accept)
        bb.rejected.connect(dlg.reject)
        f.addRow(bb)
        if dlg.exec() != QDialog.DialogCode.Accepted:
            return None
        return {"by": cb.currentData(), "log": cbLog.isEnabled() and cbLog.isChecked(), "size": sp.value(),
                "max": mx.value()}

    def pointCloudStyle(self, key):
        """Right-click ▸ Point cloud style…: change colours / dot size / point budget."""
        info = getattr(self, "_clouds", {}).get(key)
        imp = getattr(self, "imports", {}).get(key)
        if not info or not imp:
            return
        self.loadPointCloud(info["path"], imp["crs"], info["name"], info["opts"], ask=True)

    # ------------------------------------------------------- drag and drop
    def openDropped(self, paths):
        """Open dropped files by type. Several CSV / Excel files dropped together go into one drillhole
        dialog (collar / survey / interval tables assigned from their names)."""
        from .dropper import ext, is_micromine, TABLES
        from qgis.PyQt.QtGui import QCursor
        from qgis.PyQt.QtWidgets import QMenu
        tables = [p for p in paths if ext(p) in TABLES]
        from ..core import micromine as _mm
        mmwf = [p for p in paths if ext(p) == ".dat" and _mm.is_mesh_dat(p)]   # wireframe pt + tr pairs
        if mmwf:
            try:
                self.openMmWireframes(mmwf)
            except Exception as ex:
                self.plugin._msg(f"Could not open the wireframes: {ex}", Qgis.MessageLevel.Critical, 10)
        for p in paths:
            e = ext(p)
            if e in TABLES or p in mmwf:
                continue
            try:
                if e == ".tridb":
                    self.loadTridb(p)
                elif e == ".dm":
                    self.openDatamine(p)
                elif e in (".bmf", ".mdl"):
                    self.loadBlockModel(p)
                elif e == ".dhdb":
                    self.loadDhdb(p)
                elif e in (".str", ".dat"):
                    if is_micromine(p):
                        self.openMicromine(p)
                    elif e == ".str":
                        self.loadSurpacStrings(p)
                    else:
                        self.plugin._msg(f"{os.path.basename(p)} is not a Micromine data file.", Qgis.MessageLevel.Warning, 8)
                elif e == ".omf":
                    self.openOmf(p)
                elif e in (".las", ".laz"):
                    self.loadPointCloud(p)
                elif e in (".gpkg", ".shp", ".tab", ".mif"):
                    self.openVectorFile(p)
                elif e == ".msh" or e in (".mod", ".sus", ".den"):
                    from ..core import ubc                 # UBC-GIF inversion voxels -> block model
                    if e == ".msh" and not ubc.is_msh(p):
                        self.plugin.addFile(p)             # a Leapfrog mesh
                    elif e == ".msh" or ubc.mesh_for(p):
                        self.loadBlockModel(p)
                    else:
                        self.plugin._msg(f"{os.path.basename(p)}: no UBC mesh (.msh) beside it.",
                                         Qgis.MessageLevel.Warning, 8)
                elif e == ".dxf":
                    self.openCad(p)
                elif e in (".dtm", ".obj"):
                    self.plugin.addFile(p)
                elif e in (".ts", ".pl", ".vs", ".vo", ".so", ".stl", ".ply", ".off", ".xyz", ".pts"):
                    self.openOmf(p)                      # surfaces / lines / points / voxets, picked from a list
                elif e == ".dwg":
                    self.openDwg(p)
                elif e == ".asc":
                    lyr = self.plugin.iface.addRasterLayer(p, os.path.splitext(os.path.basename(p))[0])
                    if not (lyr and lyr.isValid()):
                        self.plugin._msg(f"{os.path.basename(p)}: not a grid QGIS can read.", Qgis.MessageLevel.Warning, 8)
                elif e == ".grd":
                    self.loadGrid(p)
                elif e == ".gdb":
                    if os.path.isdir(p):                 # an ArcGIS File Geodatabase (a folder)
                        self.openVectorFile(p)
                    else:                                # a line database (a file)
                        self.loadGdb(p)
            except Exception as ex:
                self.plugin._msg(f"Could not open {os.path.basename(p)}: {ex}", Qgis.MessageLevel.Critical, 10)
        if tables:
            m = QMenu(self)
            names = ", ".join(os.path.basename(t) for t in tables[:3]) + (" …" if len(tables) > 3 else "")
            m.addSection(names)
            aD = m.addAction("Drillholes (collars, surveys, intervals)…")
            aB = m.addAction("Block model…") if len(tables) == 1 else None
            a = m.exec(QCursor.pos())
            if a is aD:
                self.tableDrillholesDialog(tables)
            elif a is not None and a is aB:
                self.tableBlocksDialog(tables[0])

    OTHER_FILTER = ("3D files (*.ts *.pl *.vs *.vo *.so *.stl *.ply *.off *.xyz *.pts *.dwg *.TS *.PL *.VS *.VO *.STL *.PLY "
                    "*.OFF *.XYZ *.DWG);;Surfaces, lines, points, voxets (*.ts *.pl *.vs *.vo *.so);;"
                    "Meshes (*.stl *.ply *.off);;Points (*.xyz *.pts);;Drawings (*.dwg);;All files (*)")

    def openOtherDialog(self):
        from qgis.PyQt.QtCore import QSettings
        paths, _ = QFileDialog.getOpenFileNames(self, "Open 3D files", QSettings().value("/QGeo3D/otherDir", ""),
                                                self.OTHER_FILTER)
        if paths:
            QSettings().setValue("/QGeo3D/otherDir", os.path.dirname(paths[0]))
            self.openDropped(paths)

    GIS_FILTER = ("GIS files (*.shp *.SHP *.tab *.TAB *.mif *.MIF *.gpkg *.GPKG);;Shapefile (*.shp *.SHP);;"
                  "MapInfo (*.tab *.TAB *.mif *.MIF);;GeoPackage (*.gpkg *.GPKG);;All files (*)")

    def openGisDialog(self):
        """Shapefiles, MapInfo .tab / .mif and GeoPackages: opened as they are (openVectorFile)."""
        from qgis.PyQt.QtCore import QSettings
        paths, _ = QFileDialog.getOpenFileNames(self, "Open GIS files", QSettings().value("/QGeo3D/gisDir", ""),
                                                self.GIS_FILTER)
        if paths:
            QSettings().setValue("/QGeo3D/gisDir", os.path.dirname(paths[0]))
            self.openDropped(paths)

    def openFgdbDialog(self):
        """An ArcGIS File Geodatabase: a folder named <name>.gdb."""
        from qgis.PyQt.QtCore import QSettings
        p = QFileDialog.getExistingDirectory(self, "Open an ArcGIS File Geodatabase (the .gdb folder)",
                                             QSettings().value("/QGeo3D/gisDir", ""))
        if not p:
            return
        if not p.lower().rstrip("/\\").endswith(".gdb"):
            self.plugin._msg("Pick the folder whose name ends in .gdb (the File Geodatabase itself).",
                             Qgis.MessageLevel.Warning, 8)
            return
        QSettings().setValue("/QGeo3D/gisDir", os.path.dirname(p.rstrip("/\\")))
        self.openVectorFile(p)

    def openDwg(self, path, crs=None):
        """A .dwg drawing: converted to DXF with the ODA File Converter (in a temporary folder), then read as
        any DXF. The import keeps the .dwg as its source, so a CRS change converts it again."""
        import hashlib
        import tempfile
        from ..core.asciiformats import dwg_to_dxf
        from .odaprompt import ensure
        if ensure(self) is None:
            return None
        work = os.path.join(tempfile.gettempdir(), "qgeo3d_dwg",
                            hashlib.md5(os.path.abspath(path).encode("utf-8"), usedforsecurity=False).hexdigest()[:12])
        os.makedirs(work, exist_ok=True)
        with self.plugin.busy(f"Converting {os.path.basename(path)} to DXF"):
            dxf = dwg_to_dxf(path, work)
        return self.openCad(dxf, crs)

    PLACEABLE = (".omf", ".dxf", ".ts", ".pl", ".vs", ".vo", ".so", ".stl", ".ply", ".off", ".xyz", ".pts")

    def _placeable(self, path):
        """Files opened through the object list, whose placement (local-grid tie, drape) can be set."""
        return bool(path) and str(path).lower().endswith(self.PLACEABLE)

    def openCad(self, path, crs=None):
        """A DXF (or a DWG converted to one): faces as wireframes, 3D polylines as lines and points as points, one
        object a CAD layer, picked from a list when there are several. Only faces: opened as a wireframe as before."""
        from ..core.asciiformats import dxf_has_vectors
        from . import placement
        if dxf_has_vectors(path) or placement.get(path):
            return self.openOmf(path, crs)
        return self.plugin.addFile(path, crs)

    # -------------------------------------------------------------- export
    def exportDialog(self, preselect=None):
        """Export a 3D object or a vector layer (GeoPackage etc.) to a mining-package format."""
        from .exportdialog import ExportDialog, export_sources
        from qgis.PyQt.QtWidgets import QDialog
        srcs = export_sources(self)
        if not srcs:
            self.plugin._msg("Nothing to export: load a wireframe / block model or add a point, line or polygon layer.",
                             Qgis.MessageLevel.Info, 8)
            return None
        if preselect is None:
            its = self.lstWf.selectedItems()
            if its:
                kind, key = its[0].data(Qt.ItemDataRole.UserRole)
                preselect = ("blocks", key) if key in self.hook.blockModels else ("mesh", key) if kind == "mesh" else \
                    ("layer", key) if kind == "q2t" else None
            if preselect is None and self.iface.activeLayer() is not None:
                preselect = ("layer", self.iface.activeLayer().id())
        pf = QgsProject.instance().fileName()
        base = _subdir(os.path.dirname(pf)) if pf else work_dir()
        exp = os.path.join(work_dir() if is_protected(base) else base, "export")   # starting folder only
        os.makedirs(exp, exist_ok=True)
        dlg = ExportDialog(self, srcs, preselect, exp)
        if dlg.exec() != QDialog.DialogCode.Accepted:
            return None
        return self.runExport(dlg.config())

    def runExport(self, cfg):
        import json
        from ..core import writers as W
        from ..core import exporting as X
        kind, (stype, sid), crs = cfg["kind"], cfg["source"], cfg["crs"]
        note = None
        self.plugin.busy.start("Exporting")
        try:
            if stype == "mesh":
                m = self.hook.meshes[sid]
                col = json.loads(self.hook.payloads[sid]).get("color") if sid in self.hook.payloads else None
                data, fields = X.mesh_in(m, crs, col), []
            elif stype == "blocks":
                bmx = self.hook.blockModels[sid]
                if cfg["fmt"] in ("lf_csv", "omf", "dm_bm"):         # these hold a rotation: world centroids + azimuth / axes
                    data, fields, note = X.blocks_rotated_in(bmx, crs)
                else:
                    data, fields, note = X.blocks_in(bmx, crs)
            else:
                lyr = QgsProject.instance().mapLayer(sid)
                fn = {"strings": X.layer_strings, "points": X.layer_points, "blocks": X.layer_blocks,
                      "wireframe": X.layer_wireframe}[kind]
                data, fields = fn(lyr, crs, cfg.get("selected", False))
                if kind == "wireframe" and not len(data.triangles):
                    raise ValueError("the layer has no polygon / TIN faces")
            name = cfg["label"].split(":", 1)[-1].split("·")[0].strip()
            msg = W.export(kind, cfg["fmt"], cfg["path"], data, fields, name=name, crs=crs)
        except Exception as e:
            self.plugin._msg(f"Export failed: {e}", Qgis.MessageLevel.Critical, 12)
            return None
        finally:
            self.plugin.busy.stop(sys.exc_info()[0] is None)
        self.plugin._msg(f"Exported ({crs.authid()}): {msg}" + (f" - note: {note}" if note else ""),
                         Qgis.MessageLevel.Warning if note else Qgis.MessageLevel.Success, 12)
        return msg

    # ------------------------------------------------------ CSV / Excel
    def tableDrillholesDialog(self, path=None):
        from .tabledialog import DrillholeTableDialog
        from qgis.PyQt.QtWidgets import QDialog
        dlg = DrillholeTableDialog(self, path)
        if dlg.exec() == QDialog.DialogCode.Accepted:
            return self.loadTableDrillholes(dlg.config())
        return None

    def tableBlocksDialog(self, path=None):
        from .tabledialog import BlockTableDialog
        from qgis.PyQt.QtWidgets import QDialog
        dlg = BlockTableDialog(self, path)
        if dlg.exec() == QDialog.DialogCode.Accepted:
            return self.loadTableBlocks(dlg.config())
        return None

    @staticmethod
    def _readSpec(spec):
        from ..core import tables as T
        fields, rows, _h = T.read_table(spec["path"], spec.get("sheet"), spec.get("header"))
        return dict(spec, fields=fields, rows=rows)

    @gdal_soft
    def loadTableDrillholes(self, cfg, crs=None):
        """Collars (+ surveys, + interval tables) from CSV / Excel -> desurveyed GeoPackage in work/,
        QGIS group, 3D snap overlay of the first interval table (or the traces)."""
        from ..core.drillholes import build_from_tables
        from osgeo import ogr
        import numpy as np
        try:
            collar = self._readSpec(cfg["collar"])
            survey = self._readSpec(cfg["survey"]) if cfg.get("survey") else None
            intervals = [self._readSpec(sp) for sp in cfg.get("intervals", [])]
        except Exception as e:
            self.plugin._msg(f"Could not read the tables: {e}", Qgis.MessageLevel.Critical, 10)
            return None
        src_path = cfg["collar"]["path"]
        name = cfg.get("name")
        if not name:
            name = os.path.splitext(os.path.basename(src_path))[0]
            if cfg["collar"].get("sheet") and len(intervals) == 0 and survey is None:
                name += f" {cfg['collar']['sheet']}"
            name = self._importName(f"{name} drillholes", "drillholes")
            if name is None:
                return None
        if crs is None:
            from .crsdialog import ask_source_crs
            c = cfg["collar"]
            pts = np.array([[r.get(c["east"]), r.get(c["north"]), r.get(c["rl"]) if c.get("rl") else 0]
                            for r in collar["rows"] if r.get(c["east"]) is not None and r.get(c["north"]) is not None],
                           float) if collar["rows"] else None
            crs = ask_source_crs(self, src_path, pts)
            if crs is None:
                return None
        od = self._importDir(src_path, ro={"kind": "dhtables", "crs": crs, "cfg": self._jsonable(dict(cfg, name=name))})
        if od is None:
            return None
        out = self._freshGpkg(self._outPath(od, f"{self._safeName(name)}_drillholes.gpkg"))
        self.plugin.busy.start("Building drillholes")
        try:
            rep = build_from_tables(collar, survey, intervals, out, crs, src_path,
                                    dip_positive_down=cfg.get("dip_positive_down", False))
        except Exception as e:
            self.plugin._msg(f"Could not build drillholes: {e}", Qgis.MessageLevel.Critical, 10)
            return None
        finally:
            self.plugin.busy.stop(sys.exc_info()[0] is None)
        prj = QgsProject.instance()
        root = prj.layerTreeRoot()
        gname = name
        old = root.findGroup(gname)
        if old is not None:
            root.removeChildNode(old)
        grp = root.insertGroup(0, gname)
        ds = ogr.Open(out)
        snap = None
        for i in range(ds.GetLayerCount()):
            ln = ds.GetLayerByIndex(i).GetName()
            if ln in ("qgeo3d_source", "q2t4_source"):
                continue
            lyr = open_gpkg_layer(out, ln, ln)
            if lyr.isValid():
                prj.addMapLayer(lyr, False)
                grp.addLayer(lyr)
                if ln != "collars" and (snap is None or snap.name() == "traces"):
                    snap = lyr
        ds = None
        if snap is not None:
            self.iface.setActiveLayer(snap)
            self.useDrillLayer()
            self._noteGpkg(self._dk(), out)
            self.registerImport(self._dk(), "overlay", src_path, crs,
                                reload=lambda c, cfg=dict(cfg, name=name): self.loadTableDrillholes(cfg, c))
        ints = ", ".join(f"{k} {a:,}/{b:,}" for k, (a, b) in rep["intervals"].items())
        msg = f"{rep['holes']} holes" + (f"; intervals placed: {ints}" if ints else "")
        if rep["no_survey"]:
            msg += f"; {len(rep['no_survey'])} hole(s) without survey or collar azimuth/dip (collar only)"
        self.plugin._msg(msg + f" -> {out}", Qgis.MessageLevel.Success, 10)
        self._drillProblems(rep, name)
        return rep

    @staticmethod
    def drillProblemsText(rep):
        """What an import found wrong in the tables, one line each ('' if nothing)."""
        lines = []
        if rep.get("no_survey"):
            lines.append(f"Holes with no survey and no collar azimuth / dip (a collar, no trace): "
                         f"{', '.join(map(str, rep['no_survey']))}")
        for t, ov in (rep.get("overlaps") or {}).items():
            lines.append(f"\n{t}: {len(ov)} overlapping interval(s)")
            for hid, a, b in ov[:500]:
                lines.append(f"   {hid}: {a[0]:g}-{a[1]:g} overlaps {b[0]:g}-{b[1]:g}")
            if len(ov) > 500:
                lines.append(f"   … and {len(ov) - 500} more")
        for t, sk in (rep.get("skipped") or {}).items():
            lines.append(f"\n{t}: {len(sk)} interval(s) left out")
            whole = {}                                    # a hole missing or without a trace: one line for it
            for hid, a, b, why in sk:
                if why in ("not in the collar table", "no trace (no survey)"):
                    whole.setdefault((hid, why), []).append((a, b))
            for (hid, why), iv in list(whole.items())[:500]:
                lo = min((x for x, _y in iv if x is not None), default=None)
                hi = max((y for _x, y in iv if y is not None), default=None)
                lines.append(f"   {hid}: {len(iv)} interval(s) {lo:g}-{hi:g} - {why}" if lo is not None and
                             hi is not None else f"   {hid}: {len(iv)} interval(s) - {why}")
            rest = [x for x in sk if x[3] not in ("not in the collar table", "no trace (no survey)")]
            for hid, a, b, why in rest[:500]:
                lines.append(f"   {hid}: {a if a is not None else '?'}-{b if b is not None else '?'} - {why}")
            if len(rest) > 500:
                lines.append(f"   … and {len(rest) - 500} more")
        return "\n".join(lines).strip()

    def _drillProblems(self, rep, name):
        """Problems in the drillhole tables: a warning with Show (the list, to copy) - or leave it and carry on."""
        txt = self.drillProblemsText(rep)
        if not txt:
            return
        n_ov = sum(len(v) for v in (rep.get("overlaps") or {}).values())
        n_sk = sum(len(v) for v in (rep.get("skipped") or {}).values())
        bits = ([f"{n_ov} overlapping interval(s)"] if n_ov else []) + \
            ([f"{n_sk} interval(s) left out"] if n_sk else []) + \
            ([f"{len(rep['no_survey'])} hole(s) without a trace"] if rep.get("no_survey") else [])
        self._lastDrillProblems = (name, txt)
        log(f"{name}: problems in the tables\n{txt}")
        from qgis.PyQt.QtWidgets import QPushButton
        bar = self.iface.messageBar()
        w = bar.createMessage("QGeo 3D", f"{name}: {', '.join(bits)} - the drillholes are loaded; Show lists them "
                                         "(or close this to ignore it)")
        b = QPushButton("Show")
        b.clicked.connect(lambda _c=False, n=name, t=txt: self.showDrillProblems(n, t))
        w.layout().addWidget(b)
        bar.pushWidget(w, Qgis.MessageLevel.Warning, 0)

    def showDrillProblems(self, name=None, txt=None):
        from qgis.PyQt.QtWidgets import QDialog, QDialogButtonBox, QPlainTextEdit, QVBoxLayout
        if txt is None:
            name, txt = getattr(self, "_lastDrillProblems", (None, None))
            if not txt:
                return
        dlg = QDialog(self)
        dlg.setWindowTitle(f"Drillhole tables - {name}")
        v = QVBoxLayout(dlg)
        ed = QPlainTextEdit(txt)
        ed.setReadOnly(True)
        v.addWidget(ed)
        bb = QDialogButtonBox(QDialogButtonBox.StandardButton.Close)
        bb.rejected.connect(dlg.reject)
        v.addWidget(bb)
        dlg.resize(620, 420)
        dlg.exec()

    def _tableBlockModel(self, cfg):
        """A BlockModel from a CSV / Excel table spec (it remembers the spec, so a project can read it again)."""
        from ..core.blockmodel import BlockModel
        t = self._readSpec(cfg)
        bm = BlockModel.from_table(t["fields"], t["rows"], cfg["cols"], cfg["name"], cfg["path"])
        hdr = cfg.get("lf_header") or {}
        if hdr.get("azimuth"):                  # Leapfrog-style rotated model: world centroids -> model
            from ..core.leapfrog import place
            pl = place(bm.xyz, bm.size[0] if len(bm.size) else [1, 1, 1], hdr)
            if pl is not None:
                bm.xyz, R, o, note = pl
                bm.rot, bm.origin, bm.rotated = R, o, True
                bm.notes.append(note)
        bm.table_cfg = {k: v for k, v in cfg.items() if k in ("path", "sheet", "header", "cols", "name", "lf_header")}
        return bm

    def loadTableBlocks(self, cfg, crs=None):
        """Block model from CSV / Excel (centres + sizes or fixed sizes) -> same path as other models."""
        self.plugin.busy.start("Reading block model")
        try:
            bm = self._tableBlockModel(cfg)
        except Exception as e:
            self.plugin._msg(f"Could not read block model table: {e}", Qgis.MessageLevel.Critical, 10)
            return None
        finally:
            self.plugin.busy.stop(sys.exc_info()[0] is None)
        return self._addBlockModel(bm, cfg["path"], crs=crs)

    # ------------------------------------------------------- drillholes DB
    def loadDhdbDialog(self):
        from qgis.PyQt.QtCore import QSettings
        start = QSettings().value("/QGeo3D/lastDhdbDir", "")
        path, _ = QFileDialog.getOpenFileName(self, "Micromine drillhole database", start,
                                              "Micromine drillhole database (*.DHDB *.dhdb)")
        if path:
            QSettings().setValue("/QGeo3D/lastDhdbDir", os.path.dirname(path))
            self.loadDhdb(path)

    @gdal_soft
    def loadDhdb(self, path, crs=None, name=None):
        """Desurvey (minimum curvature) into work/<name>_desurveyed.gpkg (in the database's CRS)
        and add a QGIS group."""
        from ..core.drillholes import build_gpkg
        from osgeo import ogr
        if name is None:
            name = self._importName(f"{os.path.splitext(os.path.basename(path))[0]} drillholes (desurveyed)",
                                    "drillholes")
            if name is None:
                return None
        if crs is None:
            from .crsdialog import ask_source_crs
            crs = ask_source_crs(self, path, None)
            if crs is None:
                return None
        od = self._importDir(path, ro={"kind": "dhdb", "crs": crs})
        if od is None:
            return None
        out = self._freshGpkg(self._outPath(od, f"{self._safeName(name)}_desurveyed.gpkg"))  # work/ is ours: rebuild from the (read-only) source
        self.plugin.busy.start(f"Reading {os.path.basename(path)}")
        try:
            rep = build_gpkg(path, out, crs)
        except Exception as e:
            self.plugin._msg(f"Could not load drillhole database: {e}", Qgis.MessageLevel.Critical, 10)
            return None
        finally:
            self.plugin.busy.stop(sys.exc_info()[0] is None)
        prj = QgsProject.instance()
        root = prj.layerTreeRoot()
        gname = name
        old = root.findGroup(gname)
        if old is not None:
            root.removeChildNode(old)
        grp = root.insertGroup(0, gname)
        ds = ogr.Open(out)
        first_interval = traces_lyr = None
        for i in range(ds.GetLayerCount()):
            ln = ds.GetLayerByIndex(i).GetName()
            if ln in ("qgeo3d_source", "q2t4_source"):
                continue
            lyr = open_gpkg_layer(out, ln, ln)
            if lyr.isValid():
                prj.addMapLayer(lyr, False)
                grp.addLayer(lyr)
                if ln not in ("collars", "traces") and first_interval is None:
                    first_interval = lyr
                if ln == "traces":
                    traces_lyr = lyr
        ds = None
        if first_interval is None and traces_lyr is not None and traces_lyr.featureCount() > 0:
            first_interval = traces_lyr          # planning databases: no interval files, show the traces
        if first_interval is not None:
            self.iface.setActiveLayer(first_interval)
            self.useDrillLayer()
            self._noteGpkg(self._dk(), out)
            self.registerImport(self._dk(), "overlay", path, crs,
                                reload=lambda c, p=path, n=name: self.loadDhdb(p, c, n))
        ns = len(rep["no_survey"])
        if ns:
            self.plugin._msg(f"{rep['holes']} holes into {out}; {ns} have no survey and no collar azimuth / dip, so "
                             f"they have a collar but no trace (e.g. {', '.join(map(str, rep['no_survey'][:5]))})",
                             Qgis.MessageLevel.Warning, 15)
        else:
            self.plugin._msg(f"{rep['holes']} holes desurveyed into {out}", Qgis.MessageLevel.Success, 8)
        self._drillProblems(rep, name)
        return rep

    # ------------------------------------------- where import GeoPackages go
    def _saveStart(self, start):
        """A place to start a save dialog: `start`, unless its folder is protected - then the last folder
        saved to, the project's folder, or Documents (the first that isn't protected)."""
        from qgis.PyQt.QtCore import QStandardPaths
        start = str(start or "")
        isdir = os.path.isdir(start)
        folder = start if isdir else os.path.dirname(start)
        if folder and not is_protected(folder):
            return start
        docs = QStandardPaths.writableLocation(QStandardPaths.StandardLocation.DocumentsLocation)
        for alt in (getattr(self, "_lastSaveDir", None), QgsProject.instance().homePath(), docs):
            if alt and os.path.isdir(alt) and not is_protected(alt):
                return alt if isdir or not start else os.path.join(alt, os.path.basename(start))
        return start

    def _pickSave(self, title, start, folder=False, keep=False):
        """Save dialog (a file, or a folder) that never returns a protected place: it starts somewhere writable,
        and a protected pick is explained and asked again. An existing GeoPackage picked: asked whether to add to
        it (the default) or replace the whole GeoPackage (_existingGpkg) - self._lastSaveMode says which
        ("new", "append" or "overwrite"). Returns the path ('.gpkg' added), or None when cancelled.
        (keep: kept for callers; the question is always asked.)"""
        from qgis.PyQt.QtWidgets import QMessageBox
        start = self._saveStart(start)
        self._lastSaveMode = "new"
        while True:
            if folder:
                path = QFileDialog.getExistingDirectory(self, title, start)
            else:
                path, _ = QFileDialog.getSaveFileName(self, title, start, "GeoPackage (*.gpkg)",
                                                      options=QFileDialog.Option.DontConfirmOverwrite)
            if not path:
                return None
            if not folder and not path.lower().endswith(".gpkg"):
                path += ".gpkg"
            if not is_protected(path):
                if not folder and os.path.exists(path):
                    mode = self._existingGpkg(path)
                    if mode is None:                      # cancelled: pick again
                        start = path
                        continue
                    self._lastSaveMode = mode
                self._lastSaveDir = path if folder else os.path.dirname(path)
                return path
            QMessageBox.warning(
                self, "QGeo 3D",
                f"{path if folder else os.path.dirname(path)}\n\nis a protected folder, so QGeo 3D writes nothing "
                "there (QGeo 3D ▸ Settings ▸ Protected folders…). Choose another place.")
            start = self._saveStart(path)

    def _existingGpkg(self, path):
        """An existing GeoPackage chosen to save into: "append" (the default - its tables are kept, new ones are
        added), "overwrite" (the whole file replaced: it is cleared here) or None (cancelled)."""
        from qgis.PyQt.QtWidgets import QMessageBox
        from osgeo import ogr
        try:
            ds = ogr.Open(path)
            tables = [ds.GetLayer(i).GetName() for i in range(ds.GetLayerCount())] if ds is not None else []
            ds = None
        except Exception:
            tables = []
        listed = ", ".join(tables[:8]) + (" …" if len(tables) > 8 else "")
        mb = QMessageBox(QMessageBox.Icon.Question, "GeoPackage already exists",
                         f"<b>{os.path.basename(path)}</b> already exists"
                         + (f" ({len(tables)} table{'s' if len(tables) != 1 else ''}: {listed})" if tables else "")
                         + ".<br><br>Add to it, keeping what is in it, or replace the whole GeoPackage?", parent=self)
        bAdd = mb.addButton("Append", QMessageBox.ButtonRole.AcceptRole)
        bOver = mb.addButton("Overwrite the whole GeoPackage", QMessageBox.ButtonRole.DestructiveRole)
        mb.addButton(QMessageBox.StandardButton.Cancel)
        mb.setDefaultButton(bAdd)
        bAdd.setToolTip("New tables are added; nothing already in it is changed")
        bOver.setToolTip("Everything in it is deleted first" + (f": {listed}" if tables else ""))
        mb.exec()
        if mb.clickedButton() is bAdd:
            return "append"
        if mb.clickedButton() is not bOver:
            return None
        return "overwrite" if self._clearGpkg(path) else None

    def _clearGpkg(self, path):
        """Delete a GeoPackage that is to be written again from scratch. QGIS layers reading it are taken out of
        the project first; QGeo 3D's own strings / wireframes file is not replaced this way. True when gone."""
        from qgis.PyQt.QtWidgets import QMessageBox
        norm = lambda x: os.path.normcase(os.path.abspath(x))    # noqa: E731
        own = [p for p in (self.store.path if getattr(self.store, "layer", None) is not None else None,
                           self.wireframeGpkg()) if p]
        if any(norm(p) == norm(path) for p in own):
            QMessageBox.warning(self, "QGeo 3D", f"{os.path.basename(path)} is this project's strings / wireframes "
                                "file, so it can't be overwritten here. Append to it, or choose another file.")
            return False
        prj = QgsProject.instance()
        users = [ly for ly in prj.mapLayers().values() if ly.providerType() == "ogr" and
                 norm(ly.source().split("|")[0]) == norm(path)]
        if users:
            names = "\n".join(f"  • {ly.name()}" for ly in users[:12]) + ("\n  …" if len(users) > 12 else "")
            if QMessageBox.question(self, "Overwrite the GeoPackage",
                                    f"These QGIS layers read {os.path.basename(path)} and are removed from the "
                                    f"project before it is overwritten:\n{names}\n\nOverwrite it?") != \
                    QMessageBox.StandardButton.Yes:
                return False
            prj.removeMapLayers([ly.id() for ly in users])
        try:
            for ext in ("", "-wal", "-shm"):
                if os.path.exists(path + ext):
                    os.remove(path + ext)
        except OSError as e:
            QMessageBox.warning(self, "QGeo 3D", f"{path} could not be overwritten ({e}) - it may be open in "
                                "another program. Close it there, or choose another file.")
            return False
        return True

    def _importDir(self, src=None, quiet_ask=False, scratch=False, ro=None):
        """Folder for an import's GeoPackage, from the 'Save GeoPackages to' setting. Falls back to the
        plugin work folder when the choice is impossible (unsaved project, ringfenced or read-only folder).
        Returns None if the user cancels a dialog. scratch: always the plugin work folder (imports whose
        own 'save as GeoPackage' question follows: strings).
        ro: {kind, crs, ...} of the import - with it, "read-only" is offered and answered with an in-memory folder
        (core/readonly.py: nothing written, rebuilt from the source when the project opens)."""
        from qgis.PyQt.QtCore import QSettings
        from ..core.q2thook import is_protected
        mode = "work" if scratch else (QSettings().value(OUT_KEY_MODE, OUT_DEFAULT) or OUT_DEFAULT)
        cand, why = None, None
        self._addNext = None                 # (set below when this import goes into an existing GeoPackage)
        if mode == "work" and ro is not None:           # Settings: read-only for every import
            return self._roFolder(src, ro)
        if mode == "ask":
            # each import: read-only (nothing written), a new GeoPackage in a folder the user picks, or its tables
            # added to a GeoPackage they already have - the one question every import asks (_storageChoice). Only
            # a reload of the same import (after a coordinate-system change) reuses the answer.
            done = self.__dict__.setdefault("_importChoice", {})
            k = os.path.normcase(os.path.abspath(src)) if src else None
            again = getattr(self, "_reloading", False) and k in done
            if again and done[k] == "readonly" and ro is not None:
                return self._roFolder(src, ro)
            if again and isinstance(done[k], tuple):              # ("add", GeoPackage)
                self._addNext = done[k][1]
                return self._workDirReady()
            if again:
                cand = done[k]
            elif quiet_ask:                      # never asks: the folder used last for this file (or any), else temporary
                prev = done.get(k)
                cand = prev if isinstance(prev, str) and prev != "readonly" else getattr(self, "_lastAskDir", None)
                if not cand:
                    mode = "work"
            else:
                name = os.path.basename(src) if src else "This import"
                ch = self._storageChoice(name, src, allow_ro=ro is not None)
                if ch is None:
                    return None
                if ch == "readonly":
                    if k:
                        done[k] = "readonly"
                    return self._roFolder(src, ro)
                if ch[0] == "add":
                    if k:
                        done[k] = ("add", ch[1])
                    self._addNext = ch[1]                # written to the work folder first, then added (see _noteGpkg)
                    return self._workDirReady()
                cand = ch[1]
                self._lastAskDir = cand
                if k:
                    done[k] = cand
        if cand:
            plug = os.path.normcase(os.path.realpath(os.path.dirname(os.path.dirname(__file__))))
            if os.path.normcase(os.path.realpath(cand)).startswith(plug):
                why = f"{cand} is inside the plugin's own folder (it is replaced on every plugin update)"
                cand = None
            elif is_protected(cand):
                why = f"{cand} is ringfenced (protected data)"
                cand = None
            else:
                try:
                    os.makedirs(cand, exist_ok=True)
                    probe = os.path.join(cand, ".q2t4_write_test")
                    with open(probe, "w") as f:
                        f.write("")
                    os.remove(probe)
                except OSError as e:
                    why = f"can't write to {cand} ({e.strerror or e})"
                    cand = None
        if cand is None:
            cand = work_dir()
            os.makedirs(cand, exist_ok=True)
            if mode != "work" and why:
                self.plugin._msg(f"GeoPackage saved in the plugin work folder instead: {why}.", Qgis.MessageLevel.Info, 8)
        return cand

    @staticmethod
    def _workDirReady():
        d = work_dir()
        os.makedirs(d, exist_ok=True)
        return d

    @staticmethod
    def _outPath(folder, name):
        """A file in an import folder (an in-memory folder of a read-only import too)."""
        from ..core import readonly
        return readonly.join(folder, name) if readonly.is_ro(folder) else os.path.join(folder, name)

    @staticmethod
    def _jsonable(d):
        """The parts of an import's settings that can be written down (no rows or data read from files)."""
        import json as _j
        out = {}
        for k, v in (d or {}).items():
            if k in ("rows", "fields", "data"):
                continue
            try:
                _j.dumps(v)
                out[k] = v
            except (TypeError, ValueError):
                if isinstance(v, dict):
                    out[k] = Q2T4Dock._jsonable(v)
                elif isinstance(v, list):
                    out[k] = [Q2T4Dock._jsonable(x) if isinstance(x, dict) else x for x in v
                              if isinstance(x, (dict, str, int, float, bool, type(None)))]
        return out

    def _roFolder(self, src, ro):
        """In-memory folder for a read-only import (nothing written to disk)."""
        from ..core import readonly
        ro = dict(ro or {})
        kind, crs = ro.pop("kind", "?"), ro.pop("crs", None)
        return readonly.folder(kind, src, crs, **ro)

    def _storageChoice(self, what, src=None, allow_ro=True, folder=True):
        """The one question every import asks: keep it read-only, save it in a new GeoPackage, or add it to a
        GeoPackage you have. Returns "readonly", ("new", folder - or a file when folder=False), ("add", GeoPackage)
        or None (cancelled)."""
        from qgis.PyQt.QtCore import QSettings
        from qgis.PyQt.QtWidgets import QCheckBox as _CB, QMessageBox
        if allow_ro and (QSettings().value(OUT_KEY_MODE, OUT_DEFAULT) or OUT_DEFAULT) == "work":
            return "readonly"
        fname = os.path.basename(src) if src else what
        box = QMessageBox(self)
        box.setWindowTitle("Import - read-only or GeoPackage")
        box.setIcon(QMessageBox.Icon.Question)
        box.setText(f"<b>{what}</b>: keep it read-only, or save it in a GeoPackage?" if allow_ro else
                    f"<b>{what}</b>: which GeoPackage should it go into?")
        lines = []
        if allow_ro:
            lines.append(f"Read-only: shown from {fname} as it is. Nothing is written; it is read again from the "
                         "file when the project opens, and it can't be edited.")
        lines += ["New GeoPackage: a new file in a folder you choose - layers you can edit.",
                  "Add to a GeoPackage: its tables go into a GeoPackage you already have (nothing in it is replaced).",
                  "", "Later: right-click it in the layer list ▸ Save as / Add to a GeoPackage…"]
        box.setInformativeText("\n".join(lines))
        bRo = box.addButton("Read-only", QMessageBox.ButtonRole.AcceptRole) if allow_ro else None
        bNew = box.addButton("New GeoPackage…", QMessageBox.ButtonRole.AcceptRole)
        bAdd = box.addButton("Add to a GeoPackage…", QMessageBox.ButtonRole.AcceptRole)
        box.addButton(QMessageBox.StandardButton.Cancel)
        box.setDefaultButton(bRo or bNew)
        cb = None
        if allow_ro:
            cb = _CB("Always read-only - don't ask again (QGeo 3D ▸ Settings ▸ Import settings)")
            box.setCheckBox(cb)
        box.exec()
        c = box.clickedButton()
        if bRo is not None and c is bRo:
            if cb is not None and cb.isChecked():
                QSettings().setValue(OUT_KEY_MODE, "work")
                i = self.cbOut.findData("work") if hasattr(self, "cbOut") else -1
                if i >= 0:
                    self.cbOut.blockSignals(True)
                    self.cbOut.setCurrentIndex(i)
                    self.cbOut.blockSignals(False)
                    self._outLabel()
            return "readonly"
        if c is bAdd:
            tgt = self._pickGpkgToAddTo(f"Add {what} to a GeoPackage")
            return ("add", tgt) if tgt else None
        if c is bNew:
            start = self._defaultSaveDir(src)
            if folder:
                d = self._pickSave(f"Save the GeoPackage for {what} in…", start, folder=True)
                if d:
                    self._lastAskDir = d
                return ("new", d) if d else None
            return ("new", None)
        return None

    def _pickGpkgToAddTo(self, title, start=""):
        """An existing GeoPackage to add to (never one in a protected folder); None if cancelled."""
        from qgis.PyQt.QtWidgets import QMessageBox
        start = self._saveStart(start or getattr(self, "_lastSaveDir", None) or QgsProject.instance().homePath())
        while True:
            path, _ = QFileDialog.getOpenFileName(self, title, start, "GeoPackage (*.gpkg)")
            if not path:
                return None
            if not is_protected(path):
                self._lastSaveDir = os.path.dirname(path)
                return path
            QMessageBox.warning(self, "QGeo 3D", f"{os.path.dirname(path)}\n\nis a protected folder, so QGeo 3D "
                                "writes nothing there (QGeo 3D ▸ Settings ▸ Protected folders…). Choose another.")
            start = self._saveStart(os.path.dirname(path))

    def _outModeChanged(self, i=None):
        from qgis.PyQt.QtCore import QSettings
        QSettings().setValue(OUT_KEY_MODE, self.cbOut.currentData())
        self._outLabel()

    def _locChanged(self, i=None):
        from qgis.PyQt.QtCore import QSettings
        mode = self.cbLoc.currentData()
        if mode == "custom" and not QSettings().value(OUT_KEY_DIR, ""):
            self._chooseOutDir()
            return
        QSettings().setValue(LOC_KEY, mode)
        self._outLabel()

    def _chooseOutDir(self):
        from qgis.PyQt.QtCore import QSettings
        d = QFileDialog.getExistingDirectory(self, "Default location for Save As",
                                             QSettings().value(OUT_KEY_DIR, "") or QgsProject.instance().homePath())
        if d:
            from ..core.q2thook import is_protected
            if is_protected(d):
                self.plugin._msg("That folder is ringfenced (protected data) - choose another.", Qgis.MessageLevel.Warning, 8)
                d = None
            else:
                QSettings().setValue(OUT_KEY_DIR, d)
                QSettings().setValue(LOC_KEY, "custom")
        cur = QSettings().value(LOC_KEY, LOC_DEFAULT) or LOC_DEFAULT
        self.cbLoc.blockSignals(True)
        self.cbLoc.setCurrentIndex(max(0, self.cbLoc.findData(cur)))
        self.cbLoc.blockSignals(False)
        self._outLabel()

    def _outLabel(self):
        from qgis.PyQt.QtCore import QSettings
        mode = self.cbLoc.currentData()
        pf = QgsProject.instance().fileName()
        txt = {"project": os.path.join(os.path.dirname(pf), SUBDIR) if pf else
               "(project not saved yet: next to the imported file)",
               "source": "<the imported file's folder>",
               "custom": QSettings().value(OUT_KEY_DIR, "") or "(choose a folder)"}.get(mode, "")
        self.lblOut.setText("Save As opens in: " + (txt if len(txt) < 70 else "…" + txt[-68:]))
        self.lblOut.setToolTip(txt)

    def _defaultSaveDir(self, src=None):
        """The folder a Save As opens in (Import settings ▸ Default location): the project's "QGeo 3D data"
        folder, the imported file's folder, or the custom folder - the next of these that exists and isn't
        protected when it can't be used; Documents last. Never the plugin's own folder."""
        from qgis.PyQt.QtCore import QSettings, QStandardPaths
        mode = QSettings().value(LOC_KEY, LOC_DEFAULT) or LOC_DEFAULT
        pf = QgsProject.instance().fileName()
        src_dir = os.path.dirname(os.path.abspath(str(src))) if src and not str(src).startswith("/vsi") else None
        proj = _subdir(os.path.dirname(pf)) if pf else None
        custom = QSettings().value(OUT_KEY_DIR, "") or None
        order = {"project": [proj, src_dir, custom], "source": [src_dir, proj, custom],
                 "custom": [custom, proj, src_dir]}.get(mode, [proj, src_dir, custom])
        plug = os.path.normcase(os.path.realpath(os.path.dirname(os.path.dirname(__file__))))
        for d in order:
            if not d or is_protected(d) or os.path.normcase(os.path.realpath(d)).startswith(plug):
                continue
            if d == proj and not os.path.isdir(d):
                try:
                    os.makedirs(d, exist_ok=True)        # the project's "QGeo 3D data" folder, made when first used
                except OSError:
                    continue
            if os.path.isdir(d):
                return d
        return QStandardPaths.writableLocation(QStandardPaths.StandardLocation.DocumentsLocation)

    def _noteGpkg(self, key, path):
        """Remember the GeoPackage QGeo 3D wrote for a 3D item (so Remove can offer to delete it)."""
        if not hasattr(self, "gpkgOf"):
            self.gpkgOf = {}
        self.gpkgOf.setdefault(key, set()).add(path)
        tgt = self.__dict__.get("_addFor", {}).pop(os.path.normcase(os.path.abspath(path)), None)
        if tgt:                              # this import goes into an existing GeoPackage: once it is done
            QTimer.singleShot(0, lambda k=key, t=tgt: self.appendImportTo(k, t))
        elif not self._isTemporary(path):    # saved where the user keeps data: shown as ordinary QGIS layers
            QTimer.singleShot(0, lambda k=key: self.asQgisLayers(k))
        from ..core import readonly
        if readonly.is_ro(path) or str(key).startswith("drill:"):
            # read-only imports can't be edited at all; desurveyed drillholes start locked (unlock in the layer's
            # menu) so a stray Move or Delete can't shift a hole
            QTimer.singleShot(400, lambda p=path: self._lockImport(p))

    def _lockImport(self, path):
        from ..core import lock
        if lock.lock_file_layers(path, True):
            self._toolsSoon()
            self._lockIconsSoon()

    def _lockIconsSoon(self, lid=None):
        """Layer icons in the 3D layer list follow QGIS's edit mode (the pencil) - re-iconed in place, nothing
        rebuilt."""
        def go():
            from . import lockicons
            bt = getattr(self.plugin, "blockTree", None)
            if bt is not None:
                with contextlib.suppress(Exception):
                    lockicons.refresh_model(bt.model, lid)
        QTimer.singleShot(0, go)

    def setLayerLocked(self, ml, on):
        """Layer menu ▸ Editable: QGIS's edit mode (on = stop editing; QGIS asks to save / discard)."""
        from ..core import lock
        if not on and not lock.can_unlock(ml):
            why = lock.why_not(ml)
            if why:
                self.plugin._msg(f"{ml.name()}: can't switch editing on - {why}", Qgis.MessageLevel.Warning, 10)
            return
        lock.set_locked(ml, on, self.iface)
        self._editModeChanged(ml.id())

    # ------------------------------------------------------------ the active layer (where edits go)
    # Any number of layers can be in QGIS edit mode (the pencil) - nothing is saved when another is worked on -
    # but only one is the ACTIVE layer: the one the edit tools change. Switching a layer's pencil on makes it the
    # active layer, and so does picking the row of a layer whose pencil is on. Its row is highlighted in the 3D
    # layer list and the Layer tab shows its tools. QGeo 3D's own strings file counts as one layer ('store').
    def _activeKey(self, ml):
        """'store' for a layer reading QGeo 3D's strings table, else the layer id."""
        sl = getattr(self.store, "layer", None)
        if ml is None:
            return None
        if sl is not None and (ml is sl or ml.id() == sl.id()):
            return "store"
        try:
            n = lambda x: os.path.normcase(os.path.abspath(x)) if x else ""        # noqa: E731
            src = ml.source().split("|")
            lname = next((q.split("=", 1)[1] for q in src[1:] if q.lower().startswith("layername=")), "")
            if sl is not None and n(src[0]) == n(self.store.path) and lname == "strings":
                return "store"
        except Exception:  # nosec B110 - a layer that went away is not the strings layer
            pass
        return ml.id()

    def activeEdit(self):
        """'store', a layer id, or None."""
        a = getattr(self, "_activeEdit", None)
        if a == "store" and getattr(self.store, "layer", None) is None:
            return None
        if a not in (None, "store") and QgsProject.instance().mapLayer(a) is None:
            return None
        return a

    def activeEditLayer(self):
        a = self.activeEdit()
        if a == "store":
            return self.store.layer
        return QgsProject.instance().mapLayer(a) if a else None

    def activeEditName(self):
        ml = self.activeEditLayer()
        if ml is None:
            return ""
        if self.activeEdit() == "store":
            return f"{ml.name()} ({os.path.basename(self.store.path or '')})"
        return f"{ml.name()} ({os.path.basename(ml.source().split('|')[0])})"

    def _isEditing(self, key):
        from ..core import lock
        if key == "store":
            sl = getattr(self.store, "layer", None)
            if sl is not None and not lock.is_locked(sl):
                return True
            # (its table read by a project layer whose pencil is on)
            return any(self._activeKey(ml) == "store" and not lock.is_locked(ml)
                       for ml in QgsProject.instance().mapLayers().values() if isinstance(ml, QgsVectorLayer))
        ml = QgsProject.instance().mapLayer(key) if key else None
        return ml is not None and not lock.is_locked(ml) and not lock.is_drillholes(ml)   # (never real drillholes)

    def setActiveEdit(self, key, quiet=False):
        """Make `key` ('store', a layer id or None) the active layer: what the edit tools change."""
        if key is not None and not self._isEditing(key):
            key = None
        if key == getattr(self, "_activeEdit", None):
            return
        self._activeEdit = key
        self._ptEdit = None if key in (None, "store") else key     # (what the edit tools work on)
        self._lockedPick = None
        self._layerSel = []
        if key == "store":
            sl = self.store.layer
            from ..core import lock
            if sl is not None and lock.is_locked(sl):       # the project layer's pencil: the strings file's own on
                lock.set_locked(sl, False, self.iface)
        with contextlib.suppress(Exception):
            if self.hook.js("!!(window.Q2T4 && Q2T4.edit && Q2T4.edit.active)", wait=True):
                self._refreshEditItems()
        self._activeChanged()
        if not quiet and key is not None:
            self.plugin._msg(f"Active layer: {self.activeEditName()} - the edit tools change this layer only.",
                             Qgis.MessageLevel.Info, 4)

    def _activeChanged(self):
        """The highlight, the Layer tab's header and tools follow the active layer."""
        from . import lockicons
        a = self.activeEdit()
        if a not in (None, "store"):
            with contextlib.suppress(Exception):
                self._wfIntoForLayer(a)
        lockicons.ACTIVE = self.activeEditLayer().id() if a not in (None, "store") else (
            [ml.id() for ml in QgsProject.instance().mapLayers().values()
             if isinstance(ml, QgsVectorLayer) and self._activeKey(ml) == "store"] if a == "store" else None)
        self._lockIconsSoon()
        with contextlib.suppress(Exception):
            rows = getattr(self.plugin, "objRows", None)
            if rows is not None:
                rows.refreshSoon()
        with contextlib.suppress(Exception):
            lp = getattr(self, "_listPick", None)
            ctx = getattr(self, "_lastCtx", None)
            if ctx and ctx[0] in ("wf", "vector"):
                self.showContext(*ctx)                # the picked row may now be (or no longer be) edited
            elif a is not None and lp and self._pickKey(*lp) == a:
                self._layerTabAs("tools")             # the row picked is the active layer: its tools
            self._editHeaderUpdate()
        self._toolsSoon()

    def _wireStoreEdit(self):
        """The strings file's own layer: its pencil makes it the active layer (as any layer's)."""
        sl = getattr(self.store, "layer", None)
        if sl is None or getattr(self, "_wiredStore", None) is sl:
            return
        self._wiredStore = sl
        sl.editingStarted.connect(lambda: QTimer.singleShot(0, lambda: self._editModeChanged("store")))
        sl.editingStopped.connect(lambda: QTimer.singleShot(0, lambda: self._editModeChanged("store")))
        if getattr(self, "_activeEdit", None) == "store":
            self._activeChanged()
        elif getattr(self, "_activeEdit", None) is None and sl.isEditable():
            self.setActiveEdit("store", quiet=True)     # opened with its pencil on: the active layer

    def rowPicked(self, kind, val):
        """A row picked in the 3D layer list: a layer whose pencil is on becomes the active layer."""
        key = self._pickKey(kind, val)
        if key is not None and self._isEditing(key):
            self.setActiveEdit(key)

    def _editModeChanged(self, lid):
        """A layer's QGIS edit mode switched (here or in QGIS): switched on, it becomes the active layer; the
        active layer switched off, there is none until another is picked or switched on. (Decided 27 Dec 2026: no
        fallback to the strings file, even with its pencil on - edits never go to a layer nobody picked.)"""
        if getattr(self, "_dead", False):
            return
        if lid == "store":
            key = "store"
        else:
            ml = QgsProject.instance().mapLayer(lid)
            if ml is None:
                return
            key = self._activeKey(ml)
        if self._isEditing(key):
            self.setActiveEdit(key)
        elif getattr(self, "_activeEdit", None) == key:
            self.setActiveEdit(None, quiet=True)
            self.plugin._msg("No active layer: switch on a layer's pencil (or pick a layer whose pencil is on) to "
                             "edit it.", Qgis.MessageLevel.Info, 5)
        self._toolsSoon()
        self._lockIconsSoon(None if lid == "store" else lid)

    def _dropLayersUsing(self, path):
        """Remove project layers reading `path` (Windows keeps open GeoPackages locked, so they
        must go before the file is rewritten) and any group left empty."""
        prj = QgsProject.instance()

        def norm(p):
            p = p.replace("\\", "/")
            return p if p.startswith("/vsimem/") else os.path.normcase(os.path.abspath(p))
        key = norm(path)
        groups = set()
        for lyr in list(prj.mapLayers().values()):
            src = lyr.source().split("|")[0]
            if norm(src) == key:
                node = prj.layerTreeRoot().findLayer(lyr.id())
                if node is not None and node.parent() is not None:
                    groups.add(node.parent())
                if lyr.id() == self.drillLayerId or self._dk(lyr.id()) in self.hook.overlays or \
                        self._dk(lyr.id()) in getattr(self.hook, "tubes", {}):
                    self.clearDrill(lyr.id())
                prj.removeMapLayer(lyr.id())
        for g in groups:
            if g is not prj.layerTreeRoot() and not g.children() and g.parent() is not None:
                g.parent().removeChildNode(g)
        from qgis.PyQt.QtWidgets import QApplication
        QApplication.processEvents()

    def _freshGpkg(self, out):
        """Path to (re)write a GeoPackage of ours: drops layers using it and deletes it; if QGIS still
        holds the file open (its connection pool does), uses <name>_2.gpkg, _3 ... instead.
        A read-only import's in-memory GeoPackage is simply dropped and made again (nothing on disk)."""
        from ..core import readonly
        if readonly.is_ro(out):
            out = out.replace("\\", "/")
            self._dropLayersUsing(out)
            readonly.unlink(out)
            self.__dict__.pop("_addNext", None)
            return out
        base, ext = os.path.splitext(out)
        cands = [out] + [f"{base}_{i}{ext}" for i in range(2, 50)]
        for c in cands:
            self._dropLayersUsing(c)
        nxt = self.__dict__.pop("_addNext", None)          # the import's tables go on into this GeoPackage
        for c in cands:
            ok = not os.path.exists(c)
            if not ok:
                try:
                    os.remove(c)
                    ok = True
                except OSError:
                    continue
            if nxt:
                self.__dict__.setdefault("_addFor", {})[os.path.normcase(os.path.abspath(c))] = nxt
            return c
        raise OSError(f"No free file name next to {out}")

    # -------------------------------------------------- coordinate systems
    def projectCrs(self):
        return QgsProject.instance().crs()

    def registerImport(self, key, kind, path, crs, reload=None):
        """Remember where an item came from and its source CRS, so the CRS can be changed later."""
        if not hasattr(self, "imports"):
            self.imports = {}
        from ..core.crs import _qcrs
        self.imports[key] = {"kind": kind, "path": path, "crs": _qcrs(crs), "reload": reload}
        self._fillWfList()

    @staticmethod
    def _bmCorners(bm):
        import numpy as np
        if not len(bm.xyz):
            return None
        lo = (bm.xyz - bm.size / 2).min(axis=0)
        hi = (bm.xyz + bm.size / 2).max(axis=0)
        return bm.world(np.array([[x, y, z] for x in (lo[0], hi[0]) for y in (lo[1], hi[1]) for z in (lo[2], hi[2])],
                                 float))

    def changeCrs(self):
        """Objects ▸ Coordinate system…: say which CRS the selected item's file is really in."""
        from .crsdialog import CrsDialog
        from qgis.PyQt.QtWidgets import QDialog
        its = self.lstWf.selectedItems() or ([self.lstWf.currentItem()] if self.lstWf.currentItem() else [])
        if not its:
            self.plugin._msg("Select an item in the list first.", Qgis.MessageLevel.Info)
            return
        kind, key = its[0].data(Qt.ItemDataRole.UserRole)
        info = getattr(self, "imports", {}).get(key)
        prj = self.projectCrs()
        if info is None and str(key).startswith("drill:") and QgsProject.instance().mapLayer(key[6:]) is not None:
            lyr = QgsProject.instance().mapLayer(key[6:])
            dlg = CrsDialog(self, "Coordinate system", f"Coordinate system of the layer <b>{lyr.name()}</b>:",
                            None, lyr.crs(), allow_remember=False)
            if dlg.exec() == QDialog.DialogCode.Accepted and dlg.crs().isValid():
                lyr.setCrs(dlg.crs())
                self.iface.setActiveLayer(lyr)
                self.useDrillLayer()
            return
        if info is None:
            self.plugin._msg("This item came from a QGIS layer, which already has a coordinate system - "
                             "change it in the layer's properties.", Qgis.MessageLevel.Info, 8)
            return
        name = os.path.basename(info["path"])
        dlg = CrsDialog(self, "Coordinate system",
                        f"Which coordinate system is <b>{name}</b> really in? It is currently read as "
                        f"<b>{info['crs'].authid() or info['crs'].description()}</b>.", None, info["crs"],
                        allow_remember=False)
        if dlg.exec() != QDialog.DialogCode.Accepted or not dlg.crs().isValid():
            return
        new = dlg.crs()
        self.plugin.busy.start("Re-projecting")
        try:
            self.reprojectImport(key, new)
        except Exception as e:
            self.plugin._msg(f"Could not change the coordinate system: {e}", Qgis.MessageLevel.Critical, 10)
            return
        finally:
            self.plugin.busy.stop(sys.exc_info()[0] is None)
        self.plugin._msg(f"{name}: now read as {new.authid()} {new.description()}", Qgis.MessageLevel.Success, 6)

    def reprojectImport(self, key, src=None, refresh_qgis_layers=True):
        """Re-place an imported item: its file is in `src` (default: unchanged), shown in the
        project CRS. Used by CRS… and when the project CRS changes."""
        import json
        info = self.imports[key]
        src = src or info["crs"]
        prj = self.projectCrs()
        if info["kind"] == "mesh":
            from ..core.crs import transform_xyz
            m = self.hook.meshes[key]
            m.vertices = transform_xyz(m.src_vertices, src, prj)
            m.src_crs = src
            st = json.loads(self.hook.payloads[key])
            self.hook.addMesh(m, color=st.get("color"), edgeColor=st.get("edgeColor", "#1a1a1a"),
                              opacity=st.get("opacity", 1.0), mid=key, zoom=False)
        elif info["kind"] == "blocks":
            bm = self.hook.blockModels[key]
            bm.set_crs(src, prj)
            self.hook.setBlocks(key, bm, bm.payload(*bm._last_args))
            if refresh_qgis_layers:
                self._bmToQgis(bm)              # block-centre layer in the new placement
            if key == getattr(self, "bmId", None):
                self._bmSectionUpdate()
                self._bmUpdateLabel()
        elif info.get("reload"):
            self._reloading = True               # the import question isn't asked again: its answer is reused
            try:
                info["reload"](src)
            finally:
                self._reloading = False
        info["crs"] = src
        self.imports[key] = info
        self._fillWfList()
        self._updateHud()

    def _metricSG(self):
        """The SG for metric tonnes in saved records (a tonnage factor turned into its SG)."""
        from ..core.units import metric_sg
        return metric_sg()

    def _tonnageUi(self, *_a):
        """The panel's tonnage control from the project's setting."""
        from ..core.units import tonnage
        if getattr(self, "cbTon", None) is None:
            return
        s = tonnage()
        self._tonLoading = True
        try:
            self.cbTon.setCurrentIndex(max(0, self.cbTon.findData(s["mode"])))
            self._tonSpin(s)
        finally:
            self._tonLoading = False
        self._updateWfLabel()
        if hasattr(self, "_bmUpdateLabel"):
            self._bmUpdateLabel()

    def _tonSpin(self, s):
        sp = self.spSG
        sp.blockSignals(True)
        if s["mode"] == "tf":
            sp.setPrefix("TF ")
            sp.setSuffix(" ft³/ton")
            sp.setRange(1.0, 100.0)
            sp.setDecimals(2)
            sp.setValue(float(s["tf"]))
            sp.setToolTip("Tonnage factor: cubic feet of rock per short ton (SG 2.7 = 11.87 ft³/ton)")
        else:
            sp.setPrefix("SG ")
            sp.setSuffix("")
            sp.setRange(0.1, 20)
            sp.setDecimals(2)
            sp.setValue(float(s["sg"]))
            sp.setToolTip("Specific gravity (t/m³) used for tonnage")
        sp.blockSignals(False)

    def _tonnageChanged(self, *_a):
        if getattr(self, "_tonLoading", False):
            return
        from ..core.units import save_tonnage, tonnage, sg_to_tf, tf_to_sg
        old = tonnage()
        mode = self.cbTon.currentData() or "t"
        v = self.spSG.value()
        if mode != old["mode"]:                 # switching: carry the value over (SG <-> its tonnage factor)
            sg = old["sg"] if old["mode"] != "tf" else tf_to_sg(old["tf"])
            s = save_tonnage(mode, sg=sg, tf=round(sg_to_tf(sg), 2) if mode == "tf" and old["mode"] != "tf" else None)
            self._tonSpin(s)
        elif mode == "tf":
            save_tonnage(mode, tf=v)
        else:
            save_tonnage(mode, sg=v)
        self._updateWfLabel()
        if hasattr(self, "_bmUpdateLabel"):
            self._bmUpdateLabel()

    def _unitSuffixes(self):
        """Lengths in the panel in the project's unit (feet in a US ft CRS)."""
        from ..core.units import set_suffixes
        set_suffixes([(w, t) for w, t in ((getattr(self, "spDhRad", None), " {u}"), (getattr(self, "spRL", None), " {u}RL"),
                                          (getattr(self, "spWidth", None), " {u}"), (getattr(self, "spStep", None), " {u}"))
                      if w is not None])
        try:                                     # colour / color with the project's units
            from ..core.spelling import respell
            respell(self)
            w = self.hook.window() if getattr(self, "hook", None) is not None else None
            if w is not None:
                respell(w)
            from ..core.spelling import american
            self.hook.js(f"window.Q2T4 && Q2T4.setUsSpelling && Q2T4.setUsSpelling({'true' if american() else 'false'})")
        except Exception as e:
            log(f"Spelling: {e}")

    def _projectCrsChanged(self):
        """The project CRS changed: re-place every import, the drillhole overlay, strings and the section.
        Never opens the 3D window - the data waits for it."""
        self._unitSuffixes()
        self._tonnageUi()                     # (a feet project defaults to short tons)
        with self.hook.noOpen():
            self._projectCrsChangedImpl()

    def _projectCrsChangedImpl(self):
        new = self.projectCrs()
        old = getattr(self, "_lastProjectCrs", None)
        self._lastProjectCrs = new
        if old is None or old == new:
            return
        from ..core.crs import transform_xyz
        if self.baseSection is not None:               # keep the section where it was on the ground
            a, b = transform_xyz([[*self.baseSection.a, 0], [*self.baseSection.b, 0]], old, new)
            self.baseSection = Section((a[0], a[1]), (b[0], b[1]), self.spWidth.value())
        for key in list(getattr(self, "imports", {})):
            try:
                self.reprojectImport(key, refresh_qgis_layers=False)   # centre layers carry their own CRS
            except Exception as e:
                log(f"Could not re-place {key} in {new.authid()}: {e}")
        for _dlid in self._drillKeys():
            if self._dk(_dlid) in getattr(self, "imports", {}) or self._dk(_dlid) not in self.hook.overlays:
                continue
            lyr = QgsProject.instance().mapLayer(_dlid)
            if lyr is not None:
                self.hook.setOverlay(self._dk(_dlid), polyline_payload(layer_polylines(lyr, new), DRILL_COLOR,
                                                                       snap="ends", point_size=4))
        self.refreshStrings()
        self._update()

    # ---------------------------------------------------------- block model
    def loadBlockModelDialog(self):
        from qgis.PyQt.QtCore import QSettings
        start = QSettings().value("/QGeo3D/lastBmDir", "")
        path, _ = QFileDialog.getOpenFileName(
            self, "Load block model", start,
            "Block models (*.DAT *.dat *.dm *.DM *.bmf *.BMF *.mdl *.MDL *.msh *.MSH *.mod *.MOD *.csv *.CSV *.xlsx *.XLSX *.xls *.XLS "
            "*.gpkg *.GPKG *.shp *.SHP);;"
            "Micromine (*.DAT *.dat);;Datamine (*.dm *.DM);;Vulcan (*.bmf *.BMF);;Surpac (*.mdl *.MDL);;"
            "UBC-GIF inversion model (*.msh *.MSH *.mod *.MOD *.sus *.den);;"
            "CSV / Excel (*.csv *.CSV *.txt *.xlsx *.XLSX *.xlsm *.xls *.XLS);;GeoPackage / shapefile point layer (*.gpkg *.GPKG *.shp *.SHP)")
        if path:
            QSettings().setValue("/QGeo3D/lastBmDir", os.path.dirname(path))
            from ..core.tables import TABLE_EXT
            e = os.path.splitext(path)[1].lower()
            if e in (".gpkg", ".shp"):
                self.loadBlockModelFile(path)
            elif e in TABLE_EXT:
                self.tableBlocksDialog(path)
            else:
                self.loadBlockModel(path)

    def loadBlockModelFile(self, path, layer_name=None):
        """Block model from a point layer of a GeoPackage / shapefile (asks which, if several)."""
        from ..core.layerblocks import point_layers
        pts = point_layers(path)
        if not pts:
            self.plugin._msg(f"{os.path.basename(path)} has no point layer to read as a block model.",
                             Qgis.MessageLevel.Warning, 8)
            return None
        if layer_name is None:
            if len(pts) == 1:
                layer_name = pts[0][0]
            else:
                from .gpkgpicker import BlockGpkgDialog
                dlg = BlockGpkgDialog(self, files=[path], title=f"Block model - {os.path.basename(path)}")
                if not dlg.exec() or not dlg.chosen():
                    return None
                res = None
                for p, n in dlg.chosen():
                    res = self.loadBlockModelFile(p, n) or res
                return res
        lyr = open_gpkg_layer(path, layer_name, layer_name) if path.lower().endswith(".gpkg") \
            else QgsVectorLayer(path, layer_name, "ogr")
        if not lyr.isValid():
            self.plugin._msg(f"Could not open layer {layer_name} of {os.path.basename(path)}",
                             Qgis.MessageLevel.Critical, 8)
            return None
        return self.loadBlockModelLayer(lyr, path, layer_name=layer_name)

    def showTab(self, name):
        """Bring the panel forward on one of its tabs (Objects, Section, Blocks, Strings, Query)."""
        if name.lower().startswith("block"):
            self._layerTabAs("blocks")
            self.tabs.setCurrentIndex(self.layerTab)
        elif name.lower().startswith(("string", "edit", "wirefram")):
            self._layerTabAs("tools")                # the edit tools: the Layer tab's page for the active layer
            self.tabs.setCurrentIndex(self.layerTab)
        else:
            for i in range(self.tabs.count()):
                if self.tabs.tabText(i).strip().lower().startswith(name.lower()):
                    self.tabs.setCurrentIndex(i)
                    break
        self.show()
        self.raise_()

    def _layerTabAs(self, which, icon=None):
        """The one tab for what is picked: the Blocks page (block model), the edit tools (the active layer) or the
        layer page (anything else). icon: the picked row's type icon (point, line, polygon, raster, mesh, point
        cloud); default: layers."""
        blocks, tools = which == "blocks", which == "tools"
        self.layerStack.setCurrentIndex(0 if blocks else 2 if tools else 1)
        self.tabs.setTabText(self.layerTab, "Blocks" if blocks else "Layer")
        if tools:
            icon = QgsApplication.getThemeIcon("/mActionToggleEditing.svg")
        if icon is None or icon.isNull():
            icon = _pw.icon("blocks" if blocks else "layers")
        self.tabs.setTabIcon(self.layerTab, icon)
        with contextlib.suppress(Exception):
            self._editHeaderUpdate()

    def _layerTabBox(self):
        """The Layer tab: a strip naming the active layer (where edits go) above the page for what is picked."""
        from qgis.PyQt.QtWidgets import QFrame, QHBoxLayout, QLabel, QPushButton, QVBoxLayout, QWidget
        box = QWidget()
        v = QVBoxLayout(box)
        v.setContentsMargins(0, 0, 0, 0)
        v.setSpacing(0)
        hdr = self.editHdr = QFrame()
        hdr.setObjectName("q3dEditHdr")
        h = QHBoxLayout(hdr)
        h.setContentsMargins(8, 5, 6, 5)
        self.lblEditHdr = QLabel("")
        self.lblEditHdr.setWordWrap(True)
        self.lblEditHdr.setTextFormat(Qt.TextFormat.RichText)
        self.bEditTools = QPushButton(QgsApplication.getThemeIcon("/mActionToggleEditing.svg"), "Edit tools")
        self.bEditTools.setToolTip("The edit tools for the active layer (digitise, snapping, edit, wireframing)")
        self.bEditTools.clicked.connect(lambda: self._layerTabAs("tools"))
        self.bEditInfo = QPushButton("Style / info")
        self.bEditInfo.setToolTip("The active layer's own page: colour, height, labels ...")
        self.bEditInfo.clicked.connect(self._showActiveInfo)
        h.addWidget(self.lblEditHdr, 1)
        h.addWidget(self.bEditTools)
        h.addWidget(self.bEditInfo)
        v.addWidget(hdr)
        v.addWidget(self.layerStack, 1)
        return box

    def _editHeaderUpdate(self):
        import html as _H
        if not hasattr(self, "lblEditHdr"):
            return
        a = self.activeEdit()
        on_tools = self.layerStack.currentIndex() == 2
        if a is None:
            self.editHdr.setStyleSheet("QFrame#q3dEditHdr { background: rgba(120,120,120,30); }")
            self.lblEditHdr.setText("<span style='color:#666'>No active layer - switch on a layer's pencil "
                                    "(right-click it ▸ Editable) to edit it.</span>")
        else:
            self.editHdr.setStyleSheet("QFrame#q3dEditHdr { background: rgba(230,90,40,55); }")
            self.lblEditHdr.setText(f"✎ Active layer: <b>{_H.escape(self.activeEditName())}</b>"
                                    "<br><span style='color:#555'>the edit tools change this layer only</span>")
        self.bEditTools.setVisible(not on_tools)
        self.bEditInfo.setVisible(a is not None and on_tools and a != "store")
        # the strings file's own settings (its file, which of its string layers new strings go in) only when it is
        # the active layer or nothing is: with another layer active they don't apply
        store_page = a in (None, "store")
        for w in (getattr(self, "_secStrFile", None), getattr(self, "lblDigLayer", None), getattr(self, "cbLayer", None)):
            if w is not None:
                w.setVisible(store_page)
        if hasattr(self, "bDig"):
            self.bDig.setToolTip(("Digitise (D) into " + self.activeEditName() + ": " if not store_page else
                                  "Digitise (D): ") + "click points in the 3D view. Backspace: undo point · Enter / "
                                 "right-click / double-click: finish · Esc: cancel (twice: stop) · D again: stop")

    def _showActiveInfo(self):
        a = self.activeEdit()
        if a not in (None, "store"):
            self.layerPanel.show_for("vector", a)
            self._layerTabAs("layer", self._ctxIcon("vector", a))

    def _pickKey(self, kind, val):
        """The active-layer key ('store' / a layer id) of a row of the 3D layer list, or None."""
        if kind == "layer":
            ml = QgsProject.instance().mapLayer(val) if isinstance(val, str) else None
            return self._activeKey(ml) if ml is not None else None
        if kind == "obj" and isinstance(val, (tuple, list)) and len(val) == 2:
            if val[0] in ("slayer", "string"):
                return "store"
            if val[0] == "sfile":
                n = lambda x: os.path.normcase(os.path.abspath(str(x))) if x else ""       # noqa: E731
                return "store" if self.store.path and n(val[1]) == n(self.store.path) else None
            if val[0] == "qlayer":
                ml = QgsProject.instance().mapLayer(val[1])
                return self._activeKey(ml) if ml is not None else None
        return None

    @staticmethod
    def _ctxIcon(kind, key):
        """The QGIS type icon for a picked row (as the Layers panel shows it), or None for the layers icon."""
        try:
            if kind in ("vector", "surface", "cloud", "drill"):
                ml = QgsProject.instance().mapLayer(key)
                return QgsIconUtils.iconForLayer(ml) if ml is not None else None
            if kind == "wf":
                return QgsApplication.getThemeIcon("/mIconMeshLayer.svg")
        except RuntimeError:
            pass
        return None

    def showContext(self, kind, key):
        """A row was picked in the 3D window's layer list: the panel goes to what that kind of thing can be
        given. kind: 'blocks' (key = block model id; None = a block layer not loaded yet), 'vector' /
        'surface' (layer id), 'wf' (wireframe id), 'strings', 'other' (key = its name).
        The page is always made ready; the panel only turns to it from the Objects or Blocks / Layer tab (or
        from a tab it turned to itself), so ticking a row while working on Section, Strings or Query doesn't
        take that tab away."""
        cur = self.tabs.currentIndex()
        turn = cur == self.layerTab or self.tabs.tabText(cur).strip().lower().startswith("objects") or \
            cur == getattr(self, "_ctxTab", None)
        self._lastCtx = (kind, key)
        a = self.activeEdit()
        active_vec = kind == "vector" and a is not None and key is not None and \
            self._activeKey(QgsProject.instance().mapLayer(key)) == a
        editable_wf = kind == "wf" and key is not None and hasattr(self, "_meshEditable") and self._meshEditable(key)
        sty = getattr(self, "_secEditStyle", None)
        if kind == "strings" or active_vec or editable_wf:
            # the strings file, the active layer or a wireframe being edited: the edit tools, open, with the
            # row's colour / display settings below them (the strings file's tools even when it isn't active -
            # they are greyed out, saying why)
            self._layerTabAs("tools")
            if sty is not None:
                sty.setVisible(active_vec or editable_wf)
                if active_vec or editable_wf:
                    self.editLayerPanel.show_for(kind, key)
            if active_vec or editable_wf:
                for k in (("strtools", "wireframing") if editable_wf else ("strtools",)):
                    sec = self._remember.get("sec_" + k)
                    if sec is not None and not sec.isExpanded():
                        sec.setExpanded(True)
            if turn:
                self.tabs.setCurrentIndex(self.layerTab)
                self._ctxTab = self.layerTab
            return
        if sty is not None:
            sty.setVisible(False)
        if kind == "blocks":
            if key is not None:
                self.setCurrentBm(key)
            self._layerTabAs("blocks")
        else:
            self.layerPanel.show_for(kind, key)
            self._layerTabAs("layer", self._ctxIcon(kind, key))
        if turn:
            self.tabs.setCurrentIndex(self.layerTab)

    def setCurrentBm(self, bid):
        """Make a loaded block model the one the Blocks page shows and changes."""
        bm = self.hook.blockModels.get(bid)
        if bm is None or (bm is getattr(self, "bm", None) and bid == getattr(self, "bmId", None)):
            return
        self.bm, self.bmId = bm, bid
        ws = (self.cbBmField, self.cbBmAir, self.leBmHide, self.spBmOp, self.spBmShrink)
        for x in ws:
            x.blockSignals(True)
        try:
            self.cbBmField.clear()
            self.cbBmField.addItems(bm.numeric)
            self.cbBmField.setCurrentText(getattr(bm, "colorField", None) or bm.default_field() or "")
            rule = getattr(bm, "hide_rule", None)
            self.cbBmAir.setChecked(rule is None or bool(rule))
            self.leBmHide.setText(rule if rule else bm.default_hide_rule())
            self.leBmHide.setStyleSheet("")
            args = getattr(bm, "_last_args", None)
            if args:
                self.spBmOp.setValue(float(args[3]))
            self._bmShrink["solid"] = int(round(100 * float(getattr(bm, "shrink", 0.0) or 0.0)))
            if self.cbBmDisplay.currentData() == "solid":
                self.spBmShrink.setValue(self._bmShrink["solid"])
        finally:
            for x in ws:
                x.blockSignals(False)
        self._bmResetFilters(bm)
        self._bmSectionUpdate()
        self._bmUpdateLabel()

    def loadBlockModelGpkgDialog(self):
        """Blocks ▸ from GeoPackage: list the block-centre layers of the GeoPackages in the work, output and
        project folders (and those already in the project); open the ones selected."""
        from .gpkgpicker import BlockGpkgDialog
        dlg = BlockGpkgDialog(self)
        if not dlg.exec():
            return None
        res = None
        for p, n in dlg.chosen():
            res = self.loadBlockModelFile(p, n) or res
        return res

    def loadBlockModelActiveLayer(self):
        lyr = self.iface.activeLayer()
        if lyr is None or lyr.type() != Qgis.LayerType.Vector or lyr.geometryType() != Qgis.GeometryType.Point:
            self.plugin._msg("Select a point layer (block centres) in the Layers panel first.",
                             Qgis.MessageLevel.Warning, 8)
            return None
        return self.loadBlockModelLayer(lyr, None, selected_only=lyr.selectedFeatureCount() > 0)

    def loadBlockModelLayer(self, lyr, path=None, selected_only=False, layer_name=None):
        """Block model from a QGIS point layer: centre / size fields under the usual names, else the
        point geometry and the centre spacing. The layer's own CRS is used."""
        from ..core.blockmodel import BlockModel
        from ..core.layerblocks import block_columns, layer_table
        self.plugin.busy.start(f"Reading block model {lyr.name()}")
        try:
            fields, rows = layer_table(lyr, selected_only)
            cols, notes = block_columns(fields, rows)
            place = None
            if path and path.lower().endswith(".gpkg"):
                from ..core.blockmodel import read_gpkg_placement
                place = read_gpkg_placement(path, layer_name or lyr.name())
                names = {f[0] for f in fields}
                if place and all(n in names for n in place[2]):
                    # saved by QGeo 3D from a rotated / re-placed model: model coordinates + placement
                    cols["xc"], cols["yc"], cols["zc"] = place[2]
                    notes = [n for n in notes if not n.startswith(("centre fields differ", "block centres from"))]
                else:
                    place = None
        except Exception as e:
            self.plugin.busy.stop(False)
            self.plugin._msg(f"{lyr.name()}: can't read it as a block model - {e}", Qgis.MessageLevel.Critical, 10)
            return None
        self.plugin.busy.stop()
        sizes = [cols[k] for k in ("dx", "dy", "dz")]
        if not all(isinstance(v, str) for v in sizes):          # regular size guessed: let the user check it
            txt = ", ".join(v if isinstance(v, str) else ("" if v is None else f"{v:g}") for v in sizes)
            txt, ok = QInputDialog.getText(self, "Block size", f"{lyr.name()} has no block size fields.\n"
                                           "Block size X, Y, Z (m), or a field name for each:", text=txt)
            if not ok:
                return None
            parts = [p.strip() for p in txt.replace(";", ",").split(",")]
            if len(parts) != 3:
                self.plugin._msg("Give three sizes: X, Y, Z", Qgis.MessageLevel.Warning, 6)
                return None
            for k, p in zip(("dx", "dy", "dz"), parts):
                try:
                    cols[k] = float(p)
                except ValueError:
                    cols[k] = p
            notes = [n for n in notes if not n.startswith("regular block size")]
        self.plugin.busy.start(f"Reading block model {lyr.name()}")
        try:
            name = lyr.name()
            for tail in (" (block centres)", " (block centres, shown blocks only)"):
                name = name.replace(tail, "")
            if path and name.lower() in ("blocks", "points", "layer", os.path.splitext(os.path.basename(path))[0].lower()):
                name = os.path.splitext(os.path.basename(path))[0]       # generic layer name: use the file's
                if name.lower().endswith("_blocks"):
                    name = name[:-7]
            bm = BlockModel.from_table(fields, rows, cols, name, path or lyr.source())
            bm.notes.extend(notes)
            if place:
                bm.rot, bm.origin = place[0], place[1]
                bm.rotated = not np.allclose(bm.rot, np.eye(3))
            from ..core.blockmodel import GPKG_MODEL_XYZ
            junk = {"fid", "_geom_x", "_geom_y", "_geom_z"} | {n.lower() for n in GPKG_MODEL_XYZ}
            bm.numeric = [n for n in bm.numeric if n.lower() not in junk]
        except Exception as e:
            self.plugin._msg(f"Could not read block model from {lyr.name()}: {e}", Qgis.MessageLevel.Critical, 10)
            return None
        finally:
            self.plugin.busy.stop(sys.exc_info()[0] is None)
        crs = lyr.crs() if lyr.crs().isValid() else None
        return self._addBlockModel(bm, path or lyr.source().split("|")[0], add_to_qgis=False, crs=crs, ask_name=False)

    def loadBlockModel(self, path, add_to_qgis=True, crs=None):
        from ..core.blockmodel import BlockModel
        self.plugin.busy.start(f"Reading block model {os.path.basename(path)}")
        try:
            bm = BlockModel.load(path)
        except Exception as e:
            self.plugin._msg(f"Could not read block model: {e}", Qgis.MessageLevel.Critical, 10)
            return None
        finally:
            self.plugin.busy.stop(sys.exc_info()[0] is None)
        return self._addBlockModel(bm, path, add_to_qgis, crs)

    @staticmethod
    def _bmCutoff(bm, field, target=300000):
        """A starting cut-off for a big model: 0.5 when that keeps 1 .. 500,000 blocks (a grade), else the value
        with about `target` blocks at or above it, to 2 significant figures."""
        import numpy as np
        v = np.asarray(bm.data.get(field), float)
        v = v[np.isfinite(v)]
        if not len(v):
            return 0.5
        n05 = int((v >= 0.5).sum())
        if 0 < n05 <= 500000:
            return 0.5
        q = float(np.quantile(v, max(0.0, 1 - target / len(v))))
        if q == 0:
            return 0.0
        from math import floor, log10
        d = 1 - int(floor(log10(abs(q))))
        return round(q, d)

    def _addBlockModel(self, bm, path, add_to_qgis=True, crs=None, ask_name=True):
        if ask_name:
            nm = self._importName(bm.name, "block model")
            if nm is None:
                return None
            bm.name = nm
        for note in bm.notes:
            self.plugin._msg(f"{bm.name}: {note}", Qgis.MessageLevel.Warning, 10)
        if crs is None:
            from .crsdialog import ask_source_crs
            crs = ask_source_crs(self, path, self._bmCorners(bm))
            if crs is None:
                self.plugin._msg(f"{bm.name}: import cancelled", Qgis.MessageLevel.Info)
                return None
        bm.set_crs(crs, self.projectCrs())
        self.bmId = "bm:" + bm.name
        self.registerImport(self.bmId, "blocks", path, crs)
        self.bm = bm
        self.cbBmField.blockSignals(True)
        self.cbBmField.clear()
        self.cbBmField.addItems(bm.numeric)
        self.cbBmField.setCurrentText(bm.default_field() or "")
        self.cbBmField.blockSignals(False)
        f = bm.default_field()
        self.leBmHide.setText(bm.default_hide_rule())
        self.leBmHide.setStyleSheet("")
        self._bmResetFilters(bm)
        if f and len(bm.select(f, None, bm.default_hide_rule() if self.cbBmAir.isChecked() else "")) > 500000:
            # millions of blocks are too much for the 3D view: start with a cut-off - 0.5 for a grade that has
            # blocks above it, else the value with about 300,000 blocks above it (inversion models: the
            # strongest cells)
            cut = self._bmCutoff(bm, f)
            self._bmSetFilterRow(0, f, ">=", cut)
            self.plugin._msg(f"{bm.name} has {len(bm):,} blocks - showing {f} ≥ {cut:g} only. "
                             "Change or clear the filter on the Blocks tab.", Qgis.MessageLevel.Info, 10)
        self._bmUpdate()
        if add_to_qgis and self._wantBmGpkg(bm):
            self._bmToQgis(bm)
        return bm

    def _wantBmGpkg(self, bm):
        """Block-centre GeoPackage on load: per the Import settings (write / ask / don't write)."""
        from qgis.PyQt.QtCore import QSettings
        mode = QSettings().value(BM_GPKG_KEY, "ask") or "ask"
        if mode == "never":                      # Converted files: read-only
            return False
        ch = self._storageChoice(f"{bm.name} ({len(bm):,} blocks)", None, folder=False)
        if ch is None or ch == "readonly":           # (the blocks stay loaded, read from their file)
            return False
        if ch[0] == "add":
            QTimer.singleShot(0, lambda t=ch[1]: self.saveBlocksGpkg(add_to=t, ask_add=True))
        else:
            QTimer.singleShot(0, self.saveBlocksGpkg)    # asks which blocks and where
        return False

    def saveBlocksGpkg(self, add_to=None, ask_add=False):
        """Blocks ▸ Save as GeoPackage…: all blocks or the blocks shown, to a file you choose. add_to: added as a
        table to that existing GeoPackage instead (ask_add: that was asked for, so a cancelled pick ends here)."""
        if ask_add and not add_to:
            return
        bm = getattr(self, "bm", None)
        if bm is None or getattr(self, "bmId", None) not in self.hook.blockModels:
            self.plugin._msg("Load a block model first.", Qgis.MessageLevel.Warning, 6)
            return
        which = ["All blocks", f"Blocks shown in 3D ({len(bm.shown):,})"]
        ch, ok = QInputDialog.getItem(self, "Save block model as GeoPackage",
                                      f"{bm.name}: {len(bm):,} blocks. Write:", which, 0, False)
        if not ok:
            return
        idx = None if ch == which[0] else bm.shown
        if add_to:                           # written to the work folder, then its table added to add_to
            tmp = self._freshGpkg(os.path.join(self._workDirReady(), f"{self._safeName(bm.name)}_blocks.gpkg"))
            self._bmToQgis(bm, out=tmp, idx=idx)
            self.appendImportTo(f"bm:{bm.name}", add_to)
            return
        od = self._defaultSaveDir(getattr(bm, "path", None))      # Import settings ▸ Default location
        path = self._pickSave("Save block model as GeoPackage", os.path.join(od, f"{bm.name}_blocks.gpkg"))
        if not path:
            return
        if self._lastSaveMode == "append":       # added to the GeoPackage picked: written apart, then its table added
            tmp = self._freshGpkg(os.path.join(self._workDirReady(), f"{self._safeName(bm.name)}_blocks.gpkg"))
            self._bmToQgis(bm, out=tmp, idx=idx)
            self.appendImportTo(f"bm:{bm.name}", path)
            return
        self._bmToQgis(bm, out=path, idx=idx)

    def _bmToQgis(self, bm, out=None, idx="auto"):
        from ..core.blockmodel import write_gpkg
        big = len(bm) > 500000                  # millions of sub-blocks: only the blocks shown in 3D
        if idx == "auto":
            idx = bm.shown if big else None
        else:
            big = idx is not None
        if out is None:
            od = self._importDir(getattr(bm, "path", None), quiet_ask=True)
            out = self._freshGpkg(os.path.join(od or work_dir(), f"{bm.name}_blocks.gpkg"))
        elif os.path.exists(out):
            try:
                os.remove(out)
            except OSError as e:
                self.plugin._msg(f"Can't replace {out}: {e}", Qgis.MessageLevel.Warning, 8)
                return
        try:
            write_gpkg(bm, out, self.canvas.mapSettings().destinationCrs(), idx=idx)
        except Exception as e:
            self.plugin._msg(f"Block model shown in 3D, but the QGIS layer could not be written: {e}",
                             Qgis.MessageLevel.Warning, 10)
            return
        from qgis.core import QgsGraduatedSymbolRenderer, QgsMarkerSymbol, QgsRendererRange
        prj = QgsProject.instance()
        root = prj.layerTreeRoot()
        gname = f"Block model: {bm.name}"
        old = root.findGroup(gname)
        if old is not None:
            root.removeChildNode(old)
        grp = root.insertGroup(0, gname)
        lyr = open_gpkg_layer(out, "blocks", f"{bm.name} (block centres{', shown blocks only' if big else ''})")
        self._noteGpkg(f"bm:{bm.name}", out)
        if not lyr.isValid():
            return
        f = bm.default_field()
        if f:
            def sym(col):
                return QgsMarkerSymbol.createSimple({"name": "square", "size": "1.2", "color": col, "outline_style": "no"})
            br = bm.breaks(f)
            if br:
                ranges = [QgsRendererRange(-1e30 if lo is None else float(lo), 1e30 if hi is None else float(hi),
                                           sym(col), lab) for lo, hi, col, lab in br]
                lyr.setRenderer(QgsGraduatedSymbolRenderer(f, ranges))
            else:                      # coded field (resource category ...): one colour per code
                from qgis.core import QgsCategorizedSymbolRenderer, QgsRendererCategory
                cats = []
                for lab, col, ci in bm.classify(f, np.arange(len(bm))):
                    code = float(bm.data[f][ci[0]])
                    cats.append(QgsRendererCategory(code, sym(col), lab))
                lyr.setRenderer(QgsCategorizedSymbolRenderer(f, cats))
        prj.addMapLayer(lyr, False)
        grp.addLayer(lyr)
        root.findLayer(lyr.id()).setItemVisibilityChecked(False)     # 100k points: off until wanted

    def _hideRule(self, bm):
        """Current hide rule for bm ('' = hide nothing); invalid rules are reported and ignored."""
        if not self.cbBmAir.isChecked():
            return ""
        rule = self.leBmHide.text().strip()
        try:
            bm.parse_rule(rule)
            self.leBmHide.setStyleSheet("")
            return rule
        except ValueError as e:
            self.leBmHide.setStyleSheet("border: 1px solid #d62728;")
            self.plugin._msg(f"Hide rule: {e}", Qgis.MessageLevel.Warning, 6)
            return getattr(bm, "hide_rule", bm.default_hide_rule())

    # ------------------------------------------------- block filters (field / comparison / value rows)
    BM_OPS = (("≥", ">="), (">", ">"), ("≤", "<="), ("<", "<"), ("=", "=="), ("≠", "!="))

    def _bmAddFilterRow(self, field=None, op=">=", value=0.0):
        """One more filter row. The first row carries the + button, the others a remove button."""
        first = not self._bmFilterRows
        w = QWidget()
        h = QHBoxLayout(w)
        h.setContentsMargins(0, 0, 0, 0)
        h.setSpacing(4)
        cbF = QComboBox()
        cbF.setMinimumWidth(70)
        cbF.setToolTip("Field to filter on - any numeric field, not only the one the blocks are coloured by")
        cbO = QComboBox()
        for label, o in self.BM_OPS:
            cbO.addItem(label, o)
        cbO.setCurrentIndex(max(0, cbO.findData(op)))
        sp = QDoubleSpinBox()
        sp.setRange(-1e12, 1e12)
        sp.setDecimals(3)
        sp.setValue(float(value))
        sp.setMinimumWidth(70)                       # (its range would otherwise ask for room for 13 digits)
        sp.setToolTip("Only blocks whose field passes this are shown (blocks with no value in the field are not)")
        if first:
            b = _pw.tool("/symbologyAdd.svg", "Add another filter - blocks must pass every row",
                       lambda: self._bmAddFilterRow())
        else:
            b = _pw.tool("/symbologyRemove.svg", "Remove this filter", lambda: self._bmRemoveFilterRow(w))
        h.addWidget(cbF, 1)
        h.addWidget(cbO)
        h.addWidget(sp, 1)
        h.addWidget(b)
        self._bmFilterLay.addWidget(w)
        self._bmFilterRows.append((w, cbF, cbO, sp))
        self._bmFillFilterFields(cbF, field)
        cbF.currentIndexChanged.connect(lambda _=0, c=cbF, s=sp: (self._bmFilterDecimals(s, c.currentData()),
                                                                 self._bmUpdate()))
        cbO.currentIndexChanged.connect(lambda _=0: self._bmUpdate())
        sp.editingFinished.connect(self._bmUpdate)
        return w

    def _bmFillFilterFields(self, cb, keep=None):
        bm = getattr(self, "bm", None)
        keep = keep if keep is not None else cb.currentData()
        cb.blockSignals(True)
        cb.clear()
        cb.addItem("(no filter)", None)
        for n in (bm.numeric if bm is not None else []):
            cb.addItem(n, n)
        cb.setCurrentIndex(max(0, cb.findData(keep)) if keep else 0)
        cb.blockSignals(False)

    def _bmRemoveFilterRow(self, w):
        for i, row in enumerate(self._bmFilterRows):
            if row[0] is w and i > 0:
                self._bmFilterRows.pop(i)
                self._bmFilterLay.removeWidget(w)
                w.deleteLater()
                break
        self._bmUpdate()

    def _bmFilterDecimals(self, sp, field=None, value=None):
        """Enough decimals for the field's values (an inversion's 0.0004 SI isn't 0.000): about 3 significant
        figures of a typical value, at least 3."""
        import numpy as np
        from math import floor, log10
        ref = abs(float(value)) if value else 0.0
        bm = getattr(self, "bm", None)
        if not ref and field and bm is not None and field in bm.data:
            v = np.abs(np.asarray(bm.data[field], float))
            v = v[np.isfinite(v) & (v > 0)]
            ref = float(np.median(v)) if len(v) else 0.0
        d = 3 if not ref else max(3, min(10, 2 - int(floor(log10(ref)))))
        if sp.decimals() != d:
            sp.setDecimals(d)
            sp.setSingleStep(10.0 ** -(d - 1) if d > 3 else 1.0)

    def _bmSetFilterRow(self, i, field, op, value):
        _w, cbF, cbO, sp = self._bmFilterRows[i]
        for x in (cbF, cbO, sp):
            x.blockSignals(True)
        cbF.setCurrentIndex(max(0, cbF.findData(field)))
        cbO.setCurrentIndex(max(0, cbO.findData(op)))
        self._bmFilterDecimals(sp, field, value)
        sp.setValue(float(value))
        for x in (cbF, cbO, sp):
            x.blockSignals(False)

    def _bmResetFilters(self, bm):
        """A newly loaded model: its fields in the rows, its own filters if it has any, else one empty row."""
        want = list(getattr(bm, "filters", None) or [])
        for w, *_r in self._bmFilterRows[1:]:
            self._bmFilterLay.removeWidget(w)
            w.deleteLater()
        del self._bmFilterRows[1:]
        self._bmFillFilterFields(self._bmFilterRows[0][1], "")
        self._bmSetFilterRow(0, None, ">=", 0.0)
        for i, (f, op, v) in enumerate(want):
            if i == 0:
                self._bmSetFilterRow(0, f, op, v)
            else:
                self._bmAddFilterRow(f, op, v)

    def _bmFilters(self):
        """[(field, op, value)] of the rows that have a field chosen."""
        return [(cbF.currentData(), cbO.currentData(), sp.value())
                for _w, cbF, cbO, sp in self._bmFilterRows if cbF.currentData()]

    def _fillHideMenu(self):
        m = self.bBmHide.menu()
        m.clear()
        bm = getattr(self, "bm", None)
        if bm is None:
            m.addAction("Load a block model first").setEnabled(False)
            return
        sugg = bm.hide_suggestions()
        for rule, label in sugg:
            m.addAction(f"{label}    [{rule}]", lambda r=rule: self._setHideRule(r))
        if len(sugg) > 1:
            m.addSeparator()
            allr = " or ".join(r for r, _l in sugg if not r.lower().endswith("= 2") or "fill" not in _l)
            m.addAction(f"All of the above    [{allr}]", lambda r=allr: self._setHideRule(r))
        m.addSeparator()
        m.addAction("Show everything (no rule)", lambda: self._setHideRule(""))

    def _setHideRule(self, rule):
        self.leBmHide.setText(rule)
        self.cbBmAir.setChecked(bool(rule))
        self._bmUpdate()

    def _bmUpdate(self):
        bm = getattr(self, "bm", None)
        if bm is None:
            return
        field = self.cbBmField.currentText() or bm.default_field()
        rule = self._hideRule(bm)
        bm.hide_rule = rule
        bm.filters = self._bmFilters()
        bm.shrink = self.spBmShrink.value() / 100.0 if self.cbBmDisplay.currentData() == "solid" else 0.0
        spec = bm.payload(field, None, rule, self.spBmOp.value())
        if bm.shrink and not bm.shrunk:
            self.plugin._msg(f"{len(bm.shown):,} blocks shown - too many to draw shrunk (limit "
                             f"{bm.SHRINK_MAX:,}). Filter the model down, or set shrink to 0.",
                             Qgis.MessageLevel.Info, 8)
        self.hook.setBlocks(self.bmId, bm, spec)
        if self.cbBmDisplay.currentData() == "outline":
            self.hook.setMeshVisible(self.bmId, False)
        self._bmSectionUpdate()
        self._bmUpdateLabel()

    # ------------------------------------------------- block colours / QGIS styles
    def bmStyleDialog(self):
        bm, bid = getattr(self, "bm", None), getattr(self, "bmId", None)
        if bm is None or bid not in self.hook.blockModels:
            self.plugin._msg("Load a block model first.", Qgis.MessageLevel.Info, 5)
            return
        from .bmstyledialog import BmStyleDialog
        dlg = BmStyleDialog(self, bid, bm, self.cbBmField.currentText() or bm.default_field())
        dlg.exec()

    def bmQgisLayers(self, bm):
        """QGIS point layers holding this block model's centres."""
        from .blocktree import bm_name, is_block_layer
        out = []
        src = os.path.normcase(os.path.abspath(bm.path)) if getattr(bm, "path", None) else None
        for ml in QgsProject.instance().mapLayers().values():
            with contextlib.suppress(Exception):
                if not is_block_layer(ml):
                    continue
                p = os.path.normcase(os.path.abspath((ml.source() or "").split("|")[0]))
                if bm_name(ml) == bm.name or (src and p == src):
                    out.append(ml)
        return out

    def _bmStyleNow(self, bm, field):
        """The colour classes the model is drawn with for field: the edited / loaded style, else the default
        classes written out as a style (core.bmstyle)."""
        from ..core import bmstyle
        st = getattr(bm, "styles", {}).get(field)
        if st is not None:
            return st
        if bm.data[field].dtype == object:
            return None
        br = bm.breaks(field)
        if br is not None:
            return {"kind": "range", "classes": [tuple(c) for c in br]}
        import numpy as np
        return {"kind": "cat", "classes": [(bmstyle._num(bm.data[field][ci[0]]), col, lab)
                                           for lab, col, ci in bm.classify(field, np.arange(len(bm)))]}

    @staticmethod
    def _bmQgisFilter(bm, ml, filters, rule):
        """The Filter rows and the Hide rule as a QGIS layer filter (subset string) for ml; '' = no filter.
        Raises ValueError naming a field the layer doesn't have."""
        names = {f.name().lower(): f.name() for f in ml.fields()}

        def q(f):
            n = names.get(str(f).lower())
            if n is None:
                raise ValueError(f"the QGIS layer has no field '{f}'")
            return '"' + n.replace('"', '""') + '"'
        ops = {"==": "=", "!=": "<>"}
        parts = [f"{q(f)} {ops.get(op, op)} {v:g}" for f, op, v in filters or ()]
        for f, op, v in (bm.parse_rule(rule) if rule else ()):
            air = op == "<=" and v <= 0 and f in (bm.densityField, bm.propField, bm.tonnesField)
            hit = f"{q(f)} {ops.get(op, op)} {v:g}"
            parts.append(f"{q(f)} > {v:g}" if air else f"({q(f)} IS NULL OR NOT ({hit}))")
        return " AND ".join(parts)

    def bmApplyToQgis(self):
        """Blocks ▸ Apply to QGIS layer: the block-centre layer(s) in QGIS get this model's colour classes and
        filter."""
        from ..core import bmstyle
        bm = getattr(self, "bm", None)
        if bm is None or getattr(self, "bmId", None) not in self.hook.blockModels:
            self.plugin._msg("Load a block model first.", Qgis.MessageLevel.Info, 5)
            return
        layers = self.bmQgisLayers(bm)
        if not layers:
            self.plugin._msg(f"{bm.name} has no block-centre layer in QGIS to apply to - Save as GeoPackage… "
                             "(below) makes one.", Qgis.MessageLevel.Warning, 10)
            return
        field = self.cbBmField.currentText() or bm.default_field()
        style = self._bmStyleNow(bm, field) if field else None
        filters, rule = self._bmFilters(), self._hideRule(bm)
        done, notes = [], []
        self._styleFromUs = True
        try:
            for ml in layers:
                what = []
                qf = next((f.name() for f in ml.fields() if f.name().lower() == str(field).lower()), None)
                if style is not None and qf:
                    ml.setRenderer(bmstyle.to_renderer(qf, style))
                    self.iface.layerTreeView().refreshLayerSymbology(ml.id())
                    what.append(f"colours by {qf}")
                elif field:
                    notes.append(f"{ml.name()}: no field '{field}' to colour by")
                try:
                    expr = self._bmQgisFilter(bm, ml, filters, rule)
                    if ml.isEditable():
                        notes.append(f"{ml.name()}: being edited - filter not changed")
                    elif ml.setSubsetString(expr):
                        what.append(f"filter {expr}" if expr else "no filter")
                    else:
                        notes.append(f"{ml.name()}: QGIS did not accept the filter {expr}")
                except ValueError as e:
                    notes.append(f"{ml.name()}: filter not set - {e}")
                ml.triggerRepaint()
                if what:
                    done.append(f"{ml.name()}: " + ", ".join(what))
        finally:
            self._styleFromUs = False
        if done:
            self.plugin._msg("Applied to QGIS - " + "; ".join(done), Qgis.MessageLevel.Success, 10)
        for n in notes:
            self.plugin._msg(n, Qgis.MessageLevel.Warning, 10)

    def applyBmStyle(self, bid, field, style, to_qgis=False):
        """Colour block model bid by field with style (core.bmstyle); optionally style its QGIS layer too."""
        bm = self.hook.blockModels.get(bid)
        if bm is None or not field:
            return
        bm.__dict__.setdefault("styles", {})[field] = style
        if to_qgis:
            from ..core import bmstyle
            self._styleFromUs = True
            try:
                for ml in self.bmQgisLayers(bm):
                    qf = next((f.name() for f in ml.fields() if f.name().lower() == field.lower()), None)
                    if qf:
                        ml.setRenderer(bmstyle.to_renderer(qf, style))
                        ml.triggerRepaint()
                        self.iface.layerTreeView().refreshLayerSymbology(ml.id())
            finally:
                self._styleFromUs = False
        self._restyleBm(bid, field)

    def _restyleBm(self, bid, field):
        bm = self.hook.blockModels.get(bid)
        if bm is None:
            return
        if bm is getattr(self, "bm", None):
            self.cbBmField.blockSignals(True)
            if self.cbBmField.findText(field) < 0:
                self.cbBmField.addItem(field)
            self.cbBmField.setCurrentText(field)
            self.cbBmField.blockSignals(False)
            self._bmUpdate()
            return
        args = list(getattr(bm, "_last_args", (field, None, True, 1.0)))
        args[0] = field
        self.hook.setBlocks(bid, bm, bm.payload(*args))

    def _watchBmStyles(self, *_):
        """Block models follow the style of their QGIS block-centre layer (Symbology changes, loaded styles)."""
        if getattr(self, "_dead", False):
            return
        watched = self.__dict__.setdefault("_styleWatch", {})
        for bid, bm in list(self.hook.blockModels.items()):
            for ml in self.bmQgisLayers(bm):
                key = (bid, ml.id())
                if key in watched:
                    continue
                cb = (lambda b=bid, lid=ml.id(): self._qgisStyleChanged(b, lid))
                try:
                    ml.rendererChanged.connect(cb)
                except (AttributeError, TypeError):
                    continue
                watched[key] = cb
                self._qgisStyleChanged(bid, ml.id(), initial=True)

    def _unwatchBmStyles(self):
        for (bid, lid), cb in list(getattr(self, "_styleWatch", {}).items()):
            ml = QgsProject.instance().mapLayer(lid)
            if ml is not None:
                try:
                    ml.rendererChanged.disconnect(cb)
                except (TypeError, RuntimeError):
                    pass
        self._styleWatch = {}

    def _qgisStyleChanged(self, bid, lid, initial=False):
        try:
            self._qgisStyleChangedImpl(bid, lid, initial)
        except RuntimeError:                      # panel being torn down
            pass

    def _qgisStyleChangedImpl(self, bid, lid, initial=False):
        if getattr(self, "_styleFromUs", False):
            return
        from ..core import bmstyle
        bm = self.hook.blockModels.get(bid)
        ml = QgsProject.instance().mapLayer(lid)
        if bm is None or ml is None or not getattr(bm, "followQgis", True):
            return
        res = bmstyle.from_renderer(ml.renderer())
        if res is None:
            return
        field = bmstyle.match_field(bm, res[0])
        if field is None:
            return
        if initial and getattr(bm, "styles", {}).get(field) == res[1]:
            return
        bm.__dict__.setdefault("styles", {})[field] = res[1]
        self._restyleBm(bid, field)

    def blocksHidden(self, bid):
        """True when the user ticked the block model off (in Outlines mode the solid blocks are hidden
        on purpose, so hiddenMeshes alone can't tell)."""
        bm = self.hook.blockModels.get(bid)
        if bm is None:
            return True
        if "userHidden" in bm.__dict__:
            return bm.userHidden
        if bid == getattr(self, "bmId", None) and self.cbBmDisplay.currentData() == "outline":
            return "blocksec" in self.hook.hiddenOverlays
        return bid in self.hook.hiddenMeshes

    def setBlocksShown(self, bid, on):
        """Show / hide a block model: its solid blocks and its outlines on the section line."""
        bm = self.hook.blockModels.get(bid)
        if bm is None:
            return
        bm.userHidden = not on
        current = bid == getattr(self, "bmId", None)
        mode = self.cbBmDisplay.currentData() if current else "solid"
        self.hook.setMeshVisible(bid, on and mode != "outline")
        if current and "blocksec" in self.hook.overlays:
            self.hook.setOverlayVisible("blocksec", on)
        self._fillWfList()

    def _bmShrinkChanged(self, *_a):
        mode = self.cbBmDisplay.currentData()
        self._bmShrink[mode] = self.spBmShrink.value()
        if mode == "solid":
            self._bmUpdate()                     # the solid blocks themselves
        else:
            self._bmSectionUpdate()              # the outlines on the section

    def _bmDisplayChanged(self):
        mode = self.cbBmDisplay.currentData()
        was = float(getattr(getattr(self, "bm", None), "shrink", 0.0) or 0.0)
        self.spBmShrink.blockSignals(True)
        self.spBmShrink.setValue(self._bmShrink.get(mode, 0))
        self.spBmShrink.blockSignals(False)
        if (self._bmShrink["solid"] / 100.0 if mode == "solid" else 0.0) != was:
            self._bmUpdate()                     # solid blocks go to / from shrunk
        if mode != "solid" and self.currentSection() is None:
            self.plugin._msg("Block outlines are drawn on a vertical section - in a horizontal section the solid "
                             "blocks are shown, cut at the level." if self.secMode == "horizontal" else
                             "Block outlines are drawn on the section line - draw a section first.",
                             Qgis.MessageLevel.Info, 6)
        self._bmSectionUpdate()
        self._fillWfList()

    def _bmSectionUpdate(self):
        """Block outlines on the section line (overlay 'blocksec')."""
        from ..core.blockmodel import outline_payload
        bm, s = getattr(self, "bm", None), self.currentSection()
        mode = self.cbBmDisplay.currentData() if hasattr(self, "cbBmDisplay") else "solid"
        bid = getattr(self, "bmId", None)
        if bid in self.hook.blockModels:          # outlines only: solid blocks hidden (shown in a horizontal section)
            level = getattr(self, "secMode", "vertical") == "horizontal" and getattr(self, "levelOn", False)
            self.hook.setMeshVisible(bid, (mode != "outline" or level) and not self.blocksHidden(bid))
        if bm is None or s is None or mode == "solid" or getattr(self, "bmId", None) not in self.hook.blockModels:
            if "blocksec" in self.hook.overlays:
                self.hook.setOverlay("blocksec", None)
                self._bmUpdateLabel()
            return
        try:
            corners, cols = bm.section_outlines(s.a, s.b, self.spBmShrink.value() / 100.0, self.cbEnds.isChecked())
        except ValueError as e:
            self.plugin._msg(str(e), Qgis.MessageLevel.Warning, 8)
            return
        self._bmSectionCount = len(corners)
        self.hook.setOverlay("blocksec", outline_payload(corners, cols))
        if self.blocksHidden(self.bmId):                 # block model ticked off: its outlines too
            self.hook.setOverlayVisible("blocksec", False)
        self._bmUpdateLabel()

    def reportDialog(self, scope=None):
        if getattr(self, "bm", None) is None:
            self.plugin._msg("Load a block model first (Blocks tab).", Qgis.MessageLevel.Warning, 6)
            return
        from .reportdialog import ReportDialog
        sel = []
        for it in (self.lstWf.selectedItems() if hasattr(self, "lstWf") else []):
            d = it.data(Qt.ItemDataRole.UserRole)
            if isinstance(d, (tuple, list)) and d[0] == "mesh":
                sel.append(d[1])
        self._report = ReportDialog(self, scope, sel)
        self._report.show()

    def _bmUpdateLabel(self):
        bm = getattr(self, "bm", None)
        if bm is None or getattr(self, "bmId", None) not in self.hook.blockModels:
            self.lblBm.setText("")
            return
        st = bm.stats()
        lines = [f"<b>{bm.name}</b>: {st['blocks']:,} of {len(bm):,} blocks shown"]
        if "tonnes" in st:
            from ..core.units import tonnes_shown
            tv, tu = tonnes_shown(st["tonnes"])
            t = f"{tv:,.0f} {'tons' if tu == 'st' else 't'}"
            if "grade" in st:
                u = st["grade_unit"]
                g = f"{st['grade']:.2f}" if st["grade"] >= 0.1 or u not in ("ppm", "ppb") else f"{st['grade']:.3g}"
                t += f" @ {g} {u} {st['grade_field']} = {st['metal']:,.0f} {st['metal_unit']}"
            lines.append(t)
            if st.get("tonnes_from"):
                lines.append(f"<span style='color:#888'>{'tons' if tu == 'st' else 'tonnes'} from {st['tonnes_from']}"
                             + (" (metric tonnes ÷ 0.9072)" if tu == "st" else "") + "</span>")
        if "blocksec" in self.hook.overlays:
            lines.append(f"{getattr(self, '_bmSectionCount', 0):,} block outlines on the section")
        import html as _H
        leg = " ".join(f"<span style='color:{c}'>■</span> {_H.escape(lab)} ({n:,})" for lab, c, n in bm.legend())
        lines.append(leg)
        self.lblBm.setText("<br>".join(lines))

    # ------------------------------------------------------------ section
    def currentSection(self):
        """The vertical section (None while the section is horizontal)."""
        if self.baseSection is None or self.secMode != "vertical":
            return None
        return self.baseSection.offset(self.offset).with_width(self.spWidth.value())

    def hasSection(self):
        return self.currentSection() is not None or (self.secMode == "horizontal" and self.levelOn)

    def levelSpec(self):
        """The horizontal section for the 3D view: {rl, width, enabled, showFrame}, or None."""
        if self.secMode != "horizontal" or not self.levelOn:
            return None
        return {"rl": self.spRL.value(), "width": self.spWidth.value(), "enabled": self.cbClip.isChecked(),
                "showFrame": self.cbFrame.isChecked()}

    def setSecMode(self, mode, update=True):
        """Vertical or horizontal: one section at a time. Each keeps its own line / RL for switching back."""
        mode = "horizontal" if mode == "horizontal" else "vertical"
        if self.cbSecKind.currentData() != mode:
            self.cbSecKind.blockSignals(True)
            self.cbSecKind.setCurrentIndex(self.cbSecKind.findData(mode))
            self.cbSecKind.blockSignals(False)
        if mode == self.secMode:
            return
        self.secMode = mode
        self._secModeUi()
        if update:
            self._update()

    def _secModeUi(self):
        """The Section card shows the controls of the current kind (the 3D toolbar follows in syncSection)."""
        hz = self.secMode == "horizontal"
        self.rlRow.setVisible(hz)
        self.cbEnds.setVisible(not hz)
        self.lblWidth.setText("Thickness" if hz else "Width")
        self.spWidth.setToolTip("Slab thickness (half above the RL, half below)" if hz else
                                "Total section width (half either side of the section line)")
        self.bDraw3D.setToolTip("Cut the section in the 3D view. Plan view: click A then B for a vertical section. "
                                "Side view: click the RL for a horizontal one. Oblique view: you're asked which. "
                                "Snapping applies; Esc cancels.")
        for b, ic, tip in ((self.bSecBack, "down" if hz else "back", "Move the level down by one step" if hz else
                            "Move the section towards the viewer by one step"),
                           (self.bSecFwd, "up" if hz else "fwd", "Move the level up by one step" if hz else
                            "Move the section away from the viewer by one step")):
            b.setIcon(_pw.icon(ic))
            b.setToolTip(tip)
        self.bSecLook.setIcon(_pw.icon("plan" if hz else "look"))
        self.bSecLook.setText("Look down" if hz else "Look along")
        self.bSecLook.setToolTip("Turn the 3D view to plan, looking down on the level" if hz else
                                 "Turn the 3D view to look along the section, keeping the zoom and orbit "
                                 "point - click again for the other side")

    def setSection(self, a, b, look=True):
        self.baseSection = Section(a, b, self.spWidth.value())
        self.offset = 0.0
        self.setSecMode("vertical", update=False)
        self._update()
        if look:
            self.hook.viewSection()

    def setLevel(self, rl, look=False):
        """A horizontal section at RL."""
        self.spRL.blockSignals(True)
        self.spRL.setValue(float(rl))
        self.spRL.blockSignals(False)
        self.levelOn = True
        self.setSecMode("horizontal", update=False)
        self._update()
        if look:
            self.lookSection()

    def _rlEdited(self):
        if self.secMode == "horizontal":
            self.levelOn = True
            self._update()

    def levelFromView(self):
        """RL = the middle of what's visible in the 3D view."""
        v = None
        if self.hook.window(open_if_needed=False) is not None and self.hook.sceneReady():
            self.hook.inject()
            v = self.hook.js("window.Q2T4 && Q2T4.midRL ? Q2T4.midRL() : null", wait=True, timeout_ms=2000)
        if isinstance(v, (int, float)):
            self.setLevel(round(float(v)))
        else:
            self.plugin._msg("Open the 3D view (with something in it) to take the RL from it.",
                             Qgis.MessageLevel.Info, 6)

    def lookSection(self):
        if self.secMode == "horizontal":
            if self.hook.window(open_if_needed=True) is None or not self.hook.sceneReady():
                return
            self.hook.inject()
            self.hook.js("window.Q2T4 && Q2T4.viewLevel && Q2T4.viewLevel()")
        else:
            self.hook.viewSection()

    def step(self, direction):
        d = direction * self.stepDistance()
        if self.secMode == "horizontal":            # -1 = down, +1 = up
            if not self.levelOn:
                return
            self.spRL.blockSignals(True)
            self.spRL.setValue(self.spRL.value() + d)
            self.spRL.blockSignals(False)
            self._update()                          # (the camera and orbit point stay where they are)
            return
        if self.baseSection is None:
            return
        self.offset += d
        self._update()
        # the camera and orbit point stay where they are: the section moves through the view

    def stepDistance(self):
        """◀ / ▶ (▼ / ▲) step: the manual distance, or (Auto) half the section width / thickness."""
        v = self.spStep.value()
        return v if v > 0 else self.spWidth.value() / 2.0

    def clearSection(self):
        if self.secMode == "horizontal":
            self.levelOn = False
        else:
            self.baseSection = None
            self.offset = 0.0
        self._update()

    def _update(self, *_):
        self.hook.setLevel(self.levelSpec())
        if self.secMode == "horizontal":
            self.rbSlab.reset(Qgis.GeometryType.Polygon)
            self.rbLine.reset(Qgis.GeometryType.Line)
            self.hook.setSection(None)
            if self.levelOn:
                rl, h = self.spRL.value(), self.spWidth.value() / 2.0
                self.lblInfo.setText(f"Horizontal section at {rl:,.1f} mRL, {rl - h:,.1f} - {rl + h:,.1f} mRL")
                self.lblOffset.setText(f"{rl:,.1f} mRL")
            else:
                self.lblInfo.setText("No horizontal section - Draw in 3D from a side view, or set the RL")
                self.lblOffset.setText("-")
            self._bmSectionUpdate()
            self._updateHud()
            return
        s = self.currentSection()
        if s is None:
            self.lblInfo.setText("No section")
            self.lblOffset.setText("offset 0.0 m")
            self.rbSlab.reset(Qgis.GeometryType.Polygon)
            self.rbLine.reset(Qgis.GeometryType.Line)
            self.hook.setSection(None)
            self._bmSectionUpdate()
            self._updateHud()
            return
        self.lblInfo.setText(s.describe())
        self.lblOffset.setText(f"offset {self.offset:+.1f} m")
        self.rbSlab.setToGeometry(QgsGeometry.fromPolygonXY([[QgsPointXY(*p) for p in s.slab_polygon()]]), None)
        self.rbLine.setToGeometry(QgsGeometry.fromPolylineXY([QgsPointXY(*s.a), QgsPointXY(*s.b)]), None)
        spec = s.to_spec(enabled=self.cbClip.isChecked(),
                         limit_ends=self.cbEnds.isChecked(),
                         show_frame=self.cbFrame.isChecked())
        try:
            rng = self.hook.demProfileRange(s)
        except Exception:       # sampling is a nicety; never block the section
            rng = None
        if rng:
            spec["surfMin"], spec["surfMax"] = rng
        self.hook.setSection(spec)
        self._bmSectionUpdate()
        self._updateHud()

    def _viewKind(self):
        """'plan', 'side' or 'oblique' from the 3D camera (None when the view doesn't answer)."""
        v = self.hook.js("window.Q2T4 && Q2T4.viewDirZ ? Q2T4.viewDirZ() : null", wait=True, timeout_ms=2000)
        if not isinstance(v, (int, float)):
            return None
        dz = abs(float(v))
        return "plan" if dz >= 0.94 else "side" if dz <= 0.34 else "oblique"      # within ~20 deg of plan / level

    def drawSection3D(self, on=True):
        """Cut the section in the 3D view. Plan view: a vertical section, A then B. Side view: a horizontal
        section, one click at the RL. Oblique: asks which (vertical turns the view to plan, horizontal levels it)."""
        def mirror(state):
            for b in (getattr(self, "bDraw3D", None), getattr(self._vtbOrNone(), "aDraw3D", None)):
                if b is not None and b.isChecked() != bool(state):
                    b.blockSignals(True)
                    b.setChecked(bool(state))
                    b.blockSignals(False)
        mirror(on)
        if on:
            if self.bDraw.isChecked():
                self.bDraw.setChecked(False)            # not on the map at the same time
            if self.hook.window(open_if_needed=True) is None or not self.hook.sceneReady():
                mirror(False)
                return
            self.hook.inject()
            kind = self._viewKind()
            if kind == "oblique":
                from qgis.PyQt.QtWidgets import QMessageBox
                mb = QMessageBox(QMessageBox.Icon.Question, "Draw section",
                                 "The 3D view is oblique. Which section do you want to cut?",
                                 parent=self.hook._window or self)
                bV = mb.addButton("Vertical (turn to plan)", QMessageBox.ButtonRole.AcceptRole)
                bH = mb.addButton("Horizontal (level the view)", QMessageBox.ButtonRole.AcceptRole)
                mb.addButton(QMessageBox.StandardButton.Cancel)
                mb.exec()
                kind = "plan" if mb.clickedButton() is bV else "side" if mb.clickedButton() is bH else None
                if kind is None:
                    mirror(False)
                    return
            if kind == "side":
                self.hook.js("window.Q2T4 && Q2T4.startLevelDraw && Q2T4.startLevelDraw()")
            else:
                self.hook.js("window.Q2T4 && Q2T4.startSecDraw && Q2T4.startSecDraw()")
        else:
            self.hook.js("window.Q2T4 && Q2T4.sd && Q2T4.sd.active && Q2T4.stopSecDraw();"
                         "window.Q2T4 && Q2T4.ld && Q2T4.ld.active && Q2T4.stopLevelDraw()")

    def _vtbOrNone(self):
        try:
            return self._vtb()
        except Exception:
            return None

    def _sectionDrawn3D(self, ev):
        self.drawSection3D(False)
        if ev.get("cancel"):
            return
        if ev.get("rl") is not None:
            self.setLevel(ev["rl"])
            return
        if not ev.get("a") or not ev.get("b"):
            return
        self.setSection(tuple(ev["a"][:2]), tuple(ev["b"][:2]))

    def _onSectionDrawn(self, a, b):
        self.bDraw.blockSignals(True)       # don't restore the 3D window twice
        self.bDraw.setChecked(False)
        self.bDraw.blockSignals(False)
        if self.canvas.mapTool() is self.tool:
            self.canvas.unsetMapTool(self.tool)
        self.setSection((a.x(), a.y()), (b.x(), b.y()))
        self._raise3DWindow()

    def _raiseQgis(self):
        """Bring the map to the front. The Qgis2threejs window is owned by the QGIS main window,
        and Windows always keeps an owned window above its owner, so raising QGIS isn't enough:
        the 3D window is minimised while drawing and restored afterwards."""
        w = self.hook._window
        try:
            if w is not None and w.isVisible() and not w.isMinimized():
                self._3dState = w.windowState()
                w.showMinimized()
        except RuntimeError:
            pass
        mw = self.iface.mainWindow()
        if mw.isMinimized():
            mw.showNormal()
        mw.raise_()
        mw.activateWindow()
        self.canvas.setFocus()

    def _raise3DWindow(self):
        w = self.hook._window
        if w is None:
            return
        try:
            if w.isMinimized():
                st = getattr(self, "_3dState", None)
                if st is not None:
                    w.setWindowState(st & ~Qt.WindowState.WindowMinimized)
                    w.show()
                else:
                    w.showNormal()
            self._3dState = None
            w.raise_()
            w.activateWindow()
        except RuntimeError:            # window already closed
            pass

    def _toggleDraw(self, on):
        if on and getattr(self, "bDraw3D", None) is not None and self.bDraw3D.isChecked():
            self.drawSection3D(False)                    # one way of drawing at a time
        vt = self._vtb()
        if vt is not None:
            vt._mirror(vt.aDraw, on)
        if on:
            self.canvas.setMapTool(self.tool)
            self._raiseQgis()           # the button may be in the 3D window; drawing happens on the map
        else:
            if self.canvas.mapTool() is self.tool:
                self.canvas.unsetMapTool(self.tool)
            if getattr(self, "_3dState", None) is not None:     # cancelled: bring the 3D view back
                self._raise3DWindow()

    def _mapToolChanged(self, new, old=None):
        if new is not self.tool and self.bDraw.isChecked():
            self.bDraw.blockSignals(True)
            self.bDraw.setChecked(False)
            self.bDraw.blockSignals(False)
            vt = self._vtb()
            if vt is not None:
                vt._mirror(vt.aDraw, False)
            if getattr(self, "_3dState", None) is not None:
                self._raise3DWindow()

    def _useSelectedLine(self):
        layer = self.iface.activeLayer()
        feats = list(layer.getSelectedFeatures()) if layer is not None and hasattr(layer, "getSelectedFeatures") else []
        geoms = [f.geometry() for f in feats if f.geometry().type() == Qgis.GeometryType.Line]
        if not geoms:
            self.plugin._msg("Select one line feature in the active layer first.", Qgis.MessageLevel.Warning)
            return
        g = QgsGeometry(geoms[0])
        if layer.crs() != self.canvas.mapSettings().destinationCrs():
            from qgis.core import QgsCoordinateTransform, QgsProject
            g.transform(QgsCoordinateTransform(layer.crs(), self.canvas.mapSettings().destinationCrs(), QgsProject.instance()))
        verts = [v for v in g.vertices()]
        self.setSection((verts[0].x(), verts[0].y()), (verts[-1].x(), verts[-1].y()))

    # ------------------------------------------------------------ strings
    def _rememberStore(self, changed_by_user=False):
        """Record the strings GeoPackage in the project (saved with it), so it is opened again with the project.
        Recording it doesn't mark the project as changed (no 'save the project?' for it) unless the user chose
        another strings file."""
        path = getattr(self.store, "path", None)
        if not path or getattr(self.store, "layer", None) is None or getattr(self, "_projectLoading", False):
            return
        prj = QgsProject.instance()
        cur, _ok = prj.readEntry(*self.STRINGS_KEY, "")
        cur = self._projectPath(cur)
        if os.path.normcase(os.path.abspath(cur or "")) != os.path.normcase(os.path.abspath(path)):
            was = prj.isDirty()
            prj.writeEntry(*self.STRINGS_KEY, os.path.abspath(path))
            if not was and not changed_by_user:
                prj.setDirty(False)

    @staticmethod
    def _projectPath(rec):
        """A file path recorded in the project: relative to the project file (as QGIS stores its layers), or
        absolute."""
        if not rec:
            return rec
        try:
            return QgsProject.instance().pathResolver().readPath(rec) or rec
        except Exception:
            return rec

    def _relativeFilePaths(self, *_a):
        """As the project is written: the strings and planned-holes GeoPackages recorded relative to the project
        file (when QGIS stores paths that way), so a project copied or moved with its files still finds them."""
        prj = QgsProject.instance()
        from .planning import PROJ_KEY
        for key in (self.STRINGS_KEY, PROJ_KEY):
            rec, ok = prj.readEntry(*key, "")
            if not ok or not rec:
                continue
            full = os.path.abspath(self._projectPath(rec))
            try:
                rel = prj.pathResolver().writePath(full) or full
            except Exception:
                rel = full
            if rel != rec:
                prj.writeEntry(*key, rel)

    def defaultGpkg(self):
        """The strings GeoPackage the project uses (recorded in it), if it is still there; else
        <project folder>/QGeo 3D data/<project>_strings.gpkg - unless the project already has a strings file in
        the work folder (kept, so its strings and wireframes stay in use), or the project is unsaved or in a
        protected folder (work folder)."""
        rec, _ok = QgsProject.instance().readEntry(*self.STRINGS_KEY, "")
        rec = self._projectPath(rec)
        if rec and os.path.exists(rec):
            return rec
        if rec and getattr(self, "_toldMissingStore", None) != rec:   # (said once: this is asked often)
            self._toldMissingStore = rec
            self.plugin._msg(f"This project's strings file isn't there any more: {rec} - a default one is used. "
                             "Strings file ▸ Open to point to it.", Qgis.MessageLevel.Warning, 15)
        proj = QgsProject.instance().baseName() or "untitled"
        name = f"{proj}_strings.gpkg"
        old = os.path.join(work_dir(), name)
        dropped, _ok = QgsProject.instance().readEntry(*self.DROPPED_KEY, "")
        if os.path.exists(old) and not (dropped and os.path.normcase(os.path.abspath(dropped)) ==
                                        os.path.normcase(os.path.abspath(old))):
            return old
        pf = QgsProject.instance().fileName()
        if pf:
            d = _subdir(os.path.dirname(pf))
            if not is_protected(d):
                try:
                    os.makedirs(d, exist_ok=True)
                    return os.path.join(d, name)
                except OSError:
                    pass
        return old

    def _defaultDropped(self):
        """The project's strings file was removed from the 3D view (so it isn't opened by itself again)."""
        dropped, _ok = QgsProject.instance().readEntry(*self.DROPPED_KEY, "")
        return bool(dropped) and os.path.normcase(os.path.abspath(dropped)) == \
            os.path.normcase(os.path.abspath(self.defaultGpkg()))

    def ensureStore(self, create=True):
        """The strings file, opened. create=False: only if it already has a strings table (nothing written)."""
        if self.store.layer is None:
            path = self.defaultGpkg()
            existed = os.path.exists(path)
            if create:                           # strings wanted: a strings file removed earlier is the project's again
                QgsProject.instance().removeEntry(*self.DROPPED_KEY)
            self.store.open(path, self.canvas.mapSettings().destinationCrs(), create_layer=create)
            self.lblGpkg.setText(self.store.path)
            self._gpkgNote(self.store.path, existed, "strings")
        return self.store

    def _gpkgNote(self, path, existed, what):
        """Say so when a GeoPackage is made (it also shows as 'new' in the 3D layer list)."""
        if path and not existed and os.path.exists(path):
            self.plugin._msg(f"New GeoPackage created for {what}: {path}", Qgis.MessageLevel.Success, 10)

    def chooseGpkg(self):
        cur = self.store.path
        path = self._pickSave("Strings GeoPackage", cur or self.defaultGpkg())
        if not path:
            return
        try:
            existed = os.path.exists(path)
            self.store.open(path, self.canvas.mapSettings().destinationCrs())
            self.lblGpkg.setText(path)
            self._gpkgNote(path, existed, "strings")
            self._rememberStore(changed_by_user=True)   # a new choice: the project has changed
            self.showSavedWireframes()           # that GeoPackage's wireframes come with it
        except Exception as e:
            self.plugin._msg(str(e), Qgis.MessageLevel.Critical, 10)

    def _snapOpts(self):
        return {"section": self.cbSnapSec.isChecked(), "surface": self.cbSnapSurf.isChecked(),
                "drill": self.cbSnapDh.isChecked(), "strings": self.cbSnapStr.isChecked(),
                "lines": self.cbSnapLine.isChecked(), "tol": self.spTol.value()}

    def _snapChanged(self, *_):
        self.hook.setSnap(**self._snapOpts())

    def _storeForDigitise(self):
        """Somewhere for new strings to go, asked for (never made silently): the strings file if there is one, else
        a new GeoPackage or one you have. False if cancelled or locked."""
        from ..core import lock
        if getattr(self, "_lockedPick", None) and QgsProject.instance().mapLayer(self._lockedPick) is not None:
            ml = QgsProject.instance().mapLayer(self._lockedPick)
            self.plugin._msg(f"{ml.name()} is not being edited - switch editing on (the pencil: Toggle Editing in QGIS, "
                             "or right-click it ▸ Editable) to digitise into it.", Qgis.MessageLevel.Warning, 8)
            return False
        if self.store.layer is None and not os.path.exists(self.defaultGpkg()):
            ch = self._storageChoice("New strings", None, allow_ro=False, folder=False)
            if ch is None:
                return False
            path = ch[1] if ch[0] == "add" else self._pickSave("New strings GeoPackage", self.defaultGpkg(), keep=True)
            if not path:
                return False
            existed = os.path.exists(path)
            self.store.open(path, self.canvas.mapSettings().destinationCrs())
            self.lblGpkg.setText(path)
            self._gpkgNote(path, existed, "strings")
        self.ensureStore()
        lyr = self.store.layer
        if lyr is not None and lock.is_locked(lyr):
            if not lock.can_unlock(lyr):
                self.plugin._msg(f"{lyr.name()}: {lock.why_not(lyr)}", Qgis.MessageLevel.Warning, 8)
                return False
            lyr.startEditing()                   # Digitise = editing the strings layer (its pencil comes on)
            self.plugin._msg(f"Editing {lyr.name()} - new strings are unsaved until you save them (QGIS Save Layer "
                             "Edits, or Save here).", Qgis.MessageLevel.Info, 6)
        return True

    def _toggleDigitise(self, on):
        if on:
            try:
                if self._editLayerObj() is None and not self._storeForDigitise():
                    self._setDigButton(False)
                    return
            except Exception as e:
                self.plugin._msg(str(e), Qgis.MessageLevel.Critical, 10)
                self._setDigButton(False)
                return
            self.hook.snapOpts.update(self._snapOpts())
            if not self.hook.startDigitise():
                self.plugin._msg("3D view is still loading - try again in a moment.", Qgis.MessageLevel.Warning)
                self._setDigButton(False)
                return
            self._sendTraceItems()
            self.hook.js(f"Q2T4.dig.snapMode = {json.dumps(self.cbSnapMode.currentData())}; "
                         f"Q2T4.dig.snapOn = {'true' if self.cbSnapOn.isChecked() else 'false'}; "
                         f"Q2T4.dig.trace = {'true' if self.cbTrace.isChecked() else 'false'};")
        else:
            self.hook.stopDigitise()

    def _setDigButton(self, on):
        self.bDig.blockSignals(True)
        self.bDig.setChecked(on)
        self.bDig.blockSignals(False)
        vt = self._vtb()                         # keep the 3D window's toolbar button in step too
        if vt is not None and hasattr(vt, "aString"):
            vt._mirror(vt.aString, bool(on))

    def _sectionTag(self):
        s = self.currentSection()
        lv = self.levelSpec()
        if s is None and lv:
            return f"level {lv['rl']:.1f} w {lv['width']:g}"
        if s is None:
            return ""
        cx, cy = s.centre
        return f"az {s.azimuth:05.1f} off {self.offset:+.1f} w {s.width:g} c {cx:.1f},{cy:.1f}"

    def _poll(self):
        if self.hook._page is None:
            # notice a Qgis2threejs window opened on its own: hook it (ringfence, menu, panel)
            with contextlib.suppress(Exception):
                self.hook.window()
            if self.hook._page is None:
                return
        try:
            info = self.hook.poll()
        except Exception:
            return
        if not info:
            return
        events = info.get("events") or []
        if isinstance(events, str):
            import json
            events = json.loads(events)
        vt = self._vtb()
        if vt is not None:
            try:
                vt.updateStatus(info)
            except RuntimeError:
                pass
        q = info.get("mode") == "Query"
        if self.bQuery.isChecked() != q:
            self.bQuery.blockSignals(True)
            self.bQuery.setChecked(q)
            self.bQuery.blockSignals(False)
        for ev in events:
            if ev.get("type") == "mode":
                self._setDigButton(bool(ev.get("active")))
            elif ev.get("type") == "query":
                self._handleQuery(ev)
            elif ev.get("type") in ("measure", "measureMode", "pathMeasure", "pathMeasureMode", "editMode", "vertexMoved", "vertexDeleted",
                                    "vertexInserted", "stringCut", "stringCopy", "snapToggled", "traceToggled",
                                    "stringsSelected", "stringsDelete", "pointsDelete", "triDelMode", "triangleDelete",
                                    "triMode", "triangle", "linkPick", "linkUndo", "capPick", "capUndo", "renameSelected", "undo", "redo", "editTool", "stringMoved",
                                    "trianglesDelete", "trianglesSelected", "objectDelete"):
                self._toolEvent(ev)
            elif ev.get("type") in ("planPick", "planMode") and ev.get("what") == "tie":
                if getattr(self, "_tieDlg", None) is not None:
                    with contextlib.suppress(RuntimeError):
                        self._tieDlg.onEvent(ev)
                continue
            elif ev.get("type") in ("planPick", "planMode"):
                if getattr(self, "planner", None) is not None:
                    self.planner.onEvent(ev)
                continue
            elif ev.get("type") in ("sectionDrawn3D", "levelDrawn3D"):
                self._sectionDrawn3D(ev)
                continue
            elif ev.get("type") == "string":
                if self._editLayerObj() is not None:       # a GeoPackage layer is picked: the new feature goes there
                    self._digitisedInto(ev)
                    continue
                try:
                    self.ensureStore()
                    pts, kinds = list(ev["pts"]), list(ev.get("kinds") or [])
                    if self.cbClosed.isChecked() and len(pts) >= 3:
                        pts.append(pts[0])
                        kinds.append("close")
                    lay = self.activeLayer()
                    no = self.store.add(pts, lay, self._sectionTag(), kinds, layer=lay)
                    log(f"String {no} saved ({len(pts)} points) to {self.store.path}")
                except Exception as e:
                    self.plugin._msg(f"Could not save string: {e}", Qgis.MessageLevel.Critical, 10)

    # strings hidden one by one (ticks in the Wireframing list), kept in the project
    HIDDEN_KEY = ("QGeo3D", "hiddenStrings")

    def hiddenStrings(self):
        if getattr(self, "_hiddenStrings", None) is None:
            import json as _json
            raw, ok = QgsProject.instance().readEntry(*self.HIDDEN_KEY, "[]")
            try:
                self._hiddenStrings = {int(n) for n in _json.loads(raw or "[]")}
            except (ValueError, TypeError):
                self._hiddenStrings = set()
        return self._hiddenStrings

    def setStringShown(self, no, on):
        import json as _json
        h = self.hiddenStrings()
        (h.discard if on else h.add)(int(no))
        QgsProject.instance().writeEntry(*self.HIDDEN_KEY, _json.dumps(sorted(h)))
        self._pushStrings()
        if getattr(self, "_editMode", None) or getattr(self.bDig, "isChecked", lambda: False)():
            self._refreshEditItems()
        self._fillWfList()

    def _pushStrings(self):
        """Visible strings -> the 3D overlay and the 2D map band."""
        hidden = self.hiddenStrings()
        recs = string_records(self.store)
        gone = hidden - {no for no, *_ in recs}
        if gone and self.store.layer is not None:        # deleted strings: their numbers may be reused
            import json as _json
            hidden -= gone
            QgsProject.instance().writeEntry(*self.HIDDEN_KEY, _json.dumps(sorted(hidden)))
        shown = [(no, pts) for no, _n, pts, _c in recs if no not in hidden]
        cols = self._stringStyleColours([no for no, _p in shown])
        if cols is not None:                     # loaded into QGIS: drawn with the layer's QGIS style
            shown = [(no, pts) for no, pts in shown if no in cols]       # (a category switched off in QGIS: not drawn)
        polys = [pts for _no, pts in shown]
        self._stringCounts = (len(polys), len(recs))
        self.hook.setOverlay("strings", polyline_payload(
            polys, STRING_COLOR, snap="all", point_size=6,
            line_colors=[cols[no] for no, _p in shown] if cols is not None else None) if polys else None)
        return polys

    def _stringStyleColours(self, nos):
        """{string_no: (r, g, b)} from the QGIS style of the strings layer loaded into QGIS (its symbol for each
        string; strings its style doesn't draw are left out), or None when it isn't in QGIS."""
        sq = self._storeQgisLayer() if hasattr(self, "_storeQgisLayer") else None
        if sq is None or not nos:
            return None
        self._watchStringStyle(sq)
        from qgis.core import QgsExpressionContextUtils, QgsFeatureRequest, QgsRenderContext
        r = sq.renderer()
        if r is None:
            return None
        ctx = QgsRenderContext()
        ctx.expressionContext().appendScopes(QgsExpressionContextUtils.globalProjectLayerScopes(sq))
        out = {}
        want = set(int(n) for n in nos)
        try:
            r.startRender(ctx, sq.fields())
            idx = sq.fields().indexOf("string_no")
            for f in sq.getFeatures(QgsFeatureRequest()):
                try:
                    no = int(f[idx]) if idx >= 0 else None
                except (TypeError, ValueError):
                    continue
                if no not in want:
                    continue
                ctx.expressionContext().setFeature(f)
                sym = r.symbolForFeature(f, ctx)
                if sym is None:
                    continue
                c = sym.color()
                out[no] = (c.red(), c.green(), c.blue())
        finally:
            with contextlib.suppress(Exception):
                r.stopRender(ctx)
        return out

    def _watchStringStyle(self, sq):
        """A style change in QGIS redraws the strings."""
        if getattr(self, "_strStyleWatched", None) == sq.id():
            return
        self._strStyleWatched = sq.id()
        for sig in (sq.rendererChanged, sq.styleChanged):
            with contextlib.suppress(Exception):
                sig.connect(self._stringStyleChanged)

    def _stringStyleChanged(self, *_a):
        from qgis.PyQt import sip
        if not getattr(self, "_dead", False) and not sip.isdeleted(self):
            QTimer.singleShot(0, self._pushStrings)

    def refreshStrings(self, *_):
        polys = self._pushStrings()
        inProject = self.store.layer is not None and QgsProject.instance().mapLayer(self.store.layer.id()) is not None
        if polys and self.cbStrMap.isChecked() and not inProject:
            self.rbStrings.setToGeometry(QgsGeometry.fromMultiPolylineXY(
                [[QgsPointXY(p[0], p[1]) for p in pl] for pl in polys]), None)
        else:
            self.rbStrings.reset(Qgis.GeometryType.Line)
        self._fillStringList()
        self._fillSecList()
        self._syncStrMap()
        n = self.store.count()
        self.lblStrings.setText(f"{n} string(s) in {os.path.basename(self.store.path)}" if self.store.path else "")

    def deleteLastString(self):
        no = self.store.delete_last()
        if no is not None:
            self.plugin._msg(f"Deleted string {no}")

    def addStringsLayerToProject(self):
        proj = QgsProject.instance().fileName()
        if is_protected(proj):
            self.plugin._msg("This project is ringfenced, so the strings layer isn't added to it. "
                             f"Strings stay in {self.store.path or self.defaultGpkg()} and show on the map as an overlay.",
                             Qgis.MessageLevel.Warning, 10)
            return
        try:
            self.ensureStore()
        except Exception as e:
            self.plugin._msg(str(e), Qgis.MessageLevel.Critical, 10)
            return
        lyr = open_gpkg_layer(self.store.path, "strings", "QGeo 3D strings")
        QgsProject.instance().addMapLayer(lyr)
        self.store.adoptProjectLayer(lyr)

    # ---------------------------------------------------------- wireframing
    def _fillStringList(self, *_):
        """Wireframing box: the wireframes in the 3D view, then the strings."""
        keep = {self._key(it) for it in self.lstStrings.selectedItems()}
        hidden = self.hiddenStrings()
        self.lstStrings.blockSignals(True)
        self.lstStrings.clear()
        from qgis.PyQt.QtGui import QFont

        collapsed = self._collapsedGroups()
        def arrow(g):
            return "▸" if g in collapsed else "▾"

        def header(text, gkey):
            h = QListWidgetItem(f"{arrow(gkey)} {text}")
            h.setData(Qt.ItemDataRole.UserRole, ("hdr", gkey))
            h.setToolTip("Click the arrow or double-click to minimise / maximise")
            h.setFlags(Qt.ItemFlag.ItemIsEnabled)
            f = QFont(h.font())
            f.setBold(True)
            h.setFont(f)
            self.lstStrings.addItem(h)
        wfs = [(mid, m) for mid, m in self.hook.meshes.items() if not str(mid).startswith(("bm:", "qwf:"))]
        header(f"Wireframes ({len(wfs)})", "wf")
        for mid, m in wfs:
            where = ("saved" if str(mid).startswith("built") else
                     "pending - not saved" if mid == "manual" else "3D view only")
            it = QListWidgetItem(f"  {m.name}  ·  {len(m.triangles):,} tri  ·  {where}")
            it.setData(Qt.ItemDataRole.UserRole, ("wf", mid))
            it.setFlags(it.flags() | Qt.ItemFlag.ItemIsUserCheckable)
            it.setCheckState(Qt.CheckState.Unchecked if mid in self.hook.hiddenMeshes else Qt.CheckState.Checked)
            it.setToolTip("Select to put new triangles / linked strings into this wireframe"
                          + (" · F2 or right-click renames" if str(mid).startswith("built") else ""))
            if str(mid).startswith("built"):
                it.setFlags(it.flags() | Qt.ItemFlag.ItemIsEditable)
                it.setData(Qt.ItemDataRole.UserRole + 1, m.name.rsplit(" #", 1)[0])
            self.lstStrings.addItem(it)
            it.setHidden("wf" in collapsed)
            if ("wf", mid) in keep:
                it.setSelected(True)
        recs = string_records(self.store)
        from ..core.strings import string_layers
        lay = string_layers(self.store)
        groups = {}
        for r in recs:
            groups.setdefault(lay.get(r[0]) or r[1] or "strings", []).append(r)
        active = self.activeLayer()
        header(f"String layers ({len(groups)})  ·  {len(recs)} strings", "layers")
        for lname, rs in groups.items():
            shown = sum(1 for r in rs if r[0] not in hidden)
            h = QListWidgetItem(f"{arrow('layer:' + lname)} {'● ' if lname == active else '   '}{lname}  "
                                f"({len(rs)} string{'s' if len(rs) != 1 else ''})")
            h.setData(Qt.ItemDataRole.UserRole, ("layer", lname))
            h.setData(Qt.ItemDataRole.UserRole + 1, lname)
            h.setFlags(h.flags() | Qt.ItemFlag.ItemIsUserCheckable | Qt.ItemFlag.ItemIsEditable)
            h.setCheckState(Qt.CheckState.Checked if shown == len(rs) else
                            Qt.CheckState.Unchecked if shown == 0 else Qt.CheckState.PartiallyChecked)
            f = QFont(h.font())
            f.setBold(lname == active)
            h.setFont(f)
            h.setToolTip(f"String layer '{lname}'" + (" - active: new strings go here" if lname == active else
                         " - click to make it the active layer") + "\nTick shows / hides the whole layer · selecting "
                         "it selects its strings · arrow or double-click minimises / maximises · F2 or right-click "
                         "renames")
            self.lstStrings.addItem(h)
            h.setHidden("layers" in collapsed)
            if ("layer", lname) in keep:
                h.setSelected(True)
            for no, name, pts, closed in rs:
                n = len(pts) - (1 if closed else 0)
                label = f"{name}  ·  " if name and name != lname else ""
                it = QListWidgetItem(f"        {no}  {label}{n} pts  ·  {'closed' if closed else 'open'}")
                it.setData(Qt.ItemDataRole.UserRole, no)
                it.setData(Qt.ItemDataRole.UserRole + 1, name)
                it.setFlags(it.flags() | Qt.ItemFlag.ItemIsUserCheckable | Qt.ItemFlag.ItemIsEditable)
                it.setToolTip(f"String {no} in layer '{lname}' · double-click zooms · F2 renames · right-click: "
                              "move to another layer")
                it.setCheckState(Qt.CheckState.Unchecked if no in hidden else Qt.CheckState.Checked)
                self.lstStrings.addItem(it)
                it.setHidden("layers" in collapsed or ("layer:" + lname) in collapsed)
                if no in keep:
                    it.setSelected(True)
        self.lstStrings.blockSignals(False)
        self._fillLayerCombo(list(groups))
        self._fillWfCombo()
        self._targetLabel()
        rows = getattr(self.plugin, "objRows", None)         # the same rows in the 3D window's layer list
        if rows is not None:
            rows.refreshSoon()
        self._toolsSoon()

    @staticmethod
    def _key(it):
        return it.data(Qt.ItemDataRole.UserRole)

    def selectedStringNos(self):
        """Strings selected in the Wireframing list; a selected layer counts as all its strings."""
        out, lay = [], None
        for d in (self._key(it) for it in self.lstStrings.selectedItems()):
            if isinstance(d, int):
                out.append(d)
            elif isinstance(d, (tuple, list)) and d[0] == "layer":
                if lay is None:
                    from ..core.strings import string_layers
                    lay = string_layers(self.store)
                out += [n for n, l in sorted(lay.items()) if l == d[1]]
        return list(dict.fromkeys(out))

    # ------------------------------------------------------------ string layers / active wireframe
    def activeLayer(self):
        cb = getattr(self, "cbLayer", None)
        t = cb.currentText().strip() if cb is not None else ""
        return t or "strings"

    def setActiveLayer(self, name):
        if getattr(self, "cbLayer", None) is not None and name:
            self.cbLayer.setEditText(name)

    def _fillLayerCombo(self, names):
        cb = getattr(self, "cbLayer", None)
        if cb is None:
            return
        cur = cb.currentText()
        names = list(dict.fromkeys(list(names) + ([cur] if cur.strip() else [])))
        if [cb.itemText(i) for i in range(cb.count())] == names:
            return
        cb.blockSignals(True)
        cb.clear()
        cb.addItems(names)
        cb.setEditText(cur)
        cb.blockSignals(False)

    def _fillWfCombo(self):
        cb = getattr(self, "cbWf", None)
        if cb is None:
            return
        cur = cb.currentData()
        items = [("New wireframe", None)] + [(m.name, mid) for mid, m in self.hook.meshes.items()
                                             if not str(mid).startswith("bm:") and mid not in ("manual", "linking")]
        if cur is None:
            # the wireframe picked last, back in the list (it is taken out for a moment while it is redrawn after
            # an edit - without this, Into fell back to New wireframe)
            cur = getattr(self, "_wfPick", None)
        if [(cb.itemText(i), cb.itemData(i)) for i in range(cb.count())] != items:
            cb.blockSignals(True)
            cb.clear()
            for t, d in items:
                cb.addItem(t, d)
            cb.blockSignals(False)
        i = cb.findData(cur) if cur is not None else 0
        cb.blockSignals(True)
        cb.setCurrentIndex(max(0, i))
        cb.blockSignals(False)

    def _wfPicked(self, *_):
        """Into changed (by the user or the tools, not by a refill): remembered, and the tools that depend on it
        (Add triangles ...) rechecked straight away."""
        cb = getattr(self, "cbWf", None)
        if cb is not None:
            self._wfPick = cb.currentData()
        self._toolsSoon()

    def _wfIntoForLayer(self, lid):
        """A wireframe layer made the active layer, holding one wireframe: Into takes it (unless another wireframe
        was picked there already)."""
        hw = getattr(self, "hostedWf", None)
        if hw is None or not lid or self.wfTarget() is not None:
            return
        mids = [m for m in hw.mids.get(lid, []) if m in self.hook.meshes]
        if len(mids) == 1:
            self._setActiveWf(mids[0])

    def _setActiveWf(self, mid):
        self._fillWfCombo()
        cb = getattr(self, "cbWf", None)
        if cb is not None:
            i = cb.findData(mid) if mid is not None else 0
            if i >= 0:
                cb.setCurrentIndex(i)
        self._targetLabel()

    # ------------------------------------------------------------ minimise / maximise groups
    GROUPS_KEY = "/QGeo3D/collapsedGroups"

    def _collapsedGroups(self):
        if getattr(self, "_collapsed", None) is None:
            from qgis.PyQt.QtCore import QSettings
            v = QSettings().value(self.GROUPS_KEY, []) or []
            self._collapsed = set([v] if isinstance(v, str) else v)
        return self._collapsed

    @staticmethod
    def _groupKey(d):
        if isinstance(d, (tuple, list)) and d[0] == "hdr" and d[1] in ("wf", "layers"):
            return d[1]
        if isinstance(d, (tuple, list)) and d[0] == "layer":
            return "layer:" + d[1]
        return None

    def toggleGroup(self, g, collapse=None):
        from qgis.PyQt.QtCore import QSettings
        c = self._collapsedGroups()
        collapse = (g not in c) if collapse is None else collapse
        (c.add if collapse else c.discard)(g)
        QSettings().setValue(self.GROUPS_KEY, sorted(c))
        QTimer.singleShot(0, self._fillStringList)

    def setAllLayersCollapsed(self, collapse):
        from ..core.strings import string_layers
        for lname in set(string_layers(self.store).values()):
            (self._collapsedGroups().add if collapse else self._collapsedGroups().discard)("layer:" + lname)
        self._collapsedGroups().discard("layers")
        self.toggleGroup("wf", collapse)

    def _listPressed(self, it):
        """A press on a group row's arrow minimises / maximises the group."""
        if it is None:
            return
        g = self._groupKey(self._key(it))
        if not g:
            return
        try:
            from qgis.PyQt.QtGui import QCursor
            from qgis.PyQt.QtWidgets import QStyle, QStyleOptionViewItem
            L = self.lstStrings
            pp = getattr(self, "_pressPos", None)              # where the press happened (event filter)
            x = pp.x() if pp is not None else L.viewport().mapFromGlobal(QCursor.pos()).x()
            idx = L.indexFromItem(it)
            opt = QStyleOptionViewItem()
            L.initViewItemOption(opt)
            opt.rect = L.visualRect(idx)
            L.itemDelegate().initStyleOption(opt, idx)
            tr = L.style().subElementRect(QStyle.SubElement.SE_ItemViewItemText, opt, L)
            x0 = tr.left()
        except Exception:
            x0 = 20 if it.flags() & Qt.ItemFlag.ItemIsUserCheckable else 2
        if x0 - 3 <= x <= x0 + self.lstStrings.fontMetrics().horizontalAdvance("▾ ") + 4:
            self._arrowClick = True                 # the click that follows only opens / closes the group
            self.toggleGroup(g)

    def eventFilter(self, obj, ev):
        """Remember where the Wireframing list was pressed (for the group arrows)."""
        try:
            from qgis.PyQt.QtCore import QEvent
            if ev.type() == QEvent.Type.MouseButtonPress and obj is self.lstStrings.viewport():
                p = ev.position().toPoint() if hasattr(ev, "position") else ev.pos()
                self._pressPos = p
        except (AttributeError, RuntimeError):
            pass
        return super().eventFilter(obj, ev)

    def _listClicked(self, it):
        if getattr(self, "_arrowClick", False):
            self._arrowClick = False
            return
        if it is None:                       # the list was rebuilt while Qt was still delivering the click
            return
        d = self._key(it)
        if isinstance(d, (tuple, list)) and d[0] == "layer":
            if d[1] != self.activeLayer():
                self.setActiveLayer(d[1])
        elif isinstance(d, (tuple, list)) and d[0] == "wf" and d[1] in self.hook.meshes and d[1] != "manual":
            self._setActiveWf(d[1])

    def setLayerShown(self, lname, on):
        import json as _json
        from ..core.strings import string_layers
        h = self.hiddenStrings()
        for n, l in string_layers(self.store).items():
            if l == lname:
                (h.discard if on else h.add)(int(n))
        QgsProject.instance().writeEntry(*self.HIDDEN_KEY, _json.dumps(sorted(h)))
        self._pushStrings()
        if getattr(self, "_editMode", None) or getattr(self.bDig, "isChecked", lambda: False)():
            self._refreshEditItems()
        self._fillWfList()
        self._fillStringList()

    def moveStringsToLayer(self, nos, layer=None):
        from ..core import editing as E
        if layer is None:
            layer, ok = QInputDialog.getText(self, "New string layer", "Name of the new layer:", text="")
            if not ok:
                return
        layer = (layer or "").strip()
        if not layer or not nos:
            return
        try:
            n = E.set_string_layer(self.store, nos, layer)
        except Exception as e:
            self.plugin._msg(f"Not moved: {e}", Qgis.MessageLevel.Critical, 8)
            return
        self.plugin._msg(f"{n} string(s) moved to layer '{layer}'", Qgis.MessageLevel.Info, 4)

    def _wfListTicked(self, it):
        if it is None:
            return
        d = self._key(it)
        on = it.checkState() == Qt.CheckState.Checked
        if isinstance(d, (tuple, list)) and d[0] == "layer":
            on = it.checkState() != Qt.CheckState.Unchecked
            QTimer.singleShot(0, lambda n=d[1], o=on: self.setLayerShown(n, o))
            return
        # after the click has been delivered: showing / hiding rebuilds this list, which deletes the item
        if isinstance(d, int):
            QTimer.singleShot(0, lambda n=d, o=on: self.setStringShown(n, o))
        elif isinstance(d, (tuple, list)) and d[0] == "wf":
            QTimer.singleShot(0, lambda m=d[1], o=on: self.hook.setMeshVisible(m, o))

    def _targetLabel(self):
        if not hasattr(self, "lblTri"):
            return
        tgt = self.wfTarget()
        if getattr(self, "bTri", None) is not None and self.bTri.isChecked():
            self.lblTri.setText(f"Adding triangles to: {self.hook.meshes[tgt].name}" if tgt else
                                "Adding triangles to a new wireframe (blue until saved)")
        else:
            self.lblTri.setText("")                   # (only while Add triangles is on)

    def _askWfName(self, default):
        """Name for a new wireframe (None = cancelled)."""
        txt, ok = QInputDialog.getText(self, "New wireframe", "Name of the new wireframe:", text=default)
        if not ok:
            return None
        return txt.strip() or default

    def _newWfDefault(self):
        n = 1 + sum(1 for k in self.hook.meshes if str(k).startswith("built"))
        return f"wireframe {n}"

    def _stringListMenu(self, pos):
        """Right-click in the Wireframing list."""
        it = self.lstStrings.itemAt(pos)
        if it is None:
            return
        self.stringMenu(self._key(it), self.lstStrings, it).exec(self.lstStrings.viewport().mapToGlobal(pos))

    def stringMenu(self, key, parent, it=None, tree=False):
        """Menu of a string, string layer or wireframe row: Rename, Zoom to, Open path, move to a layer,
        Delete … from GeoPackage, Delete layer. Used by the Wireframing list and the 3D window's layer list
        (tree: no minimise / maximise entries - that list has its own arrows)."""
        from qgis.PyQt.QtWidgets import QMenu
        it = it if it is not None else self._stringItem(key)
        m = QMenu(parent)
        m.setToolTipsVisible(True)
        g = None if tree else self._groupKey(key)
        if g:
            col = g in self._collapsedGroups()
            m.addAction("Maximise" if col else "Minimise", lambda: self.toggleGroup(g))
            m.addAction("Minimise all", lambda: self.setAllLayersCollapsed(True))
            m.addAction("Maximise all", lambda: self.setAllLayersCollapsed(False))
            m.addSeparator()
        if isinstance(key, (tuple, list)) and key[0] == "layer":
            if key[1] != self.activeLayer():
                m.addAction("Make active layer (new strings go here)", lambda: self.setActiveLayer(key[1]))
            m.addAction("Rename layer…", lambda: self.renameItem(key))
            a = m.addAction("Open path", lambda: self.revealPath(self.store.path))
            a.setToolTip(self.store.path or "")
        if isinstance(key, int) or (isinstance(key, (tuple, list)) and key[0] == "wf" and str(key[1]).startswith("built")):
            m.addAction("Rename…", lambda: self.renameItem(key))
        if isinstance(key, int) or (isinstance(key, (tuple, list)) and key[0] == "wf"):
            m.addAction("Zoom to", lambda: self._zoomString(it))
            path = self.store.path if isinstance(key, int) else self.itemPath("mesh", key[1])
            a = m.addAction("Open path", lambda p=path: self.revealPath(p))
            a.setEnabled(bool(path))
            a.setToolTip(path or "Not from a file")
        # what the delete actions work on: the selection if the clicked item is in it, else the clicked item
        sel = [self._key(i) for i in self.lstStrings.selectedItems()] if it is not None and it.isSelected() else [key]
        nos = [k for k in sel if isinstance(k, int)]
        if any(isinstance(k, (tuple, list)) and k[0] == "layer" for k in sel):
            from ..core.strings import string_layers
            lay = string_layers(self.store)
            for k in sel:
                if isinstance(k, (tuple, list)) and k[0] == "layer":
                    nos += [n for n, l in sorted(lay.items()) if l == k[1]]
            nos = list(dict.fromkeys(nos))
        if nos and not (isinstance(key, (tuple, list)) and key[0] == "layer"):
            from ..core.strings import string_layers
            mv = m.addMenu(f"Move {len(nos)} string{'s' if len(nos) > 1 else ''} to layer")
            for lname in dict.fromkeys(string_layers(self.store).values()):
                mv.addAction(lname, lambda ln=lname: self.moveStringsToLayer(nos, ln))
            mv.addSeparator()
            mv.addAction("New layer…", lambda: self.moveStringsToLayer(nos, None))
        wfs = [k[1] for k in sel if isinstance(k, (tuple, list)) and k[0] == "wf"]
        built_sel = [w for w in wfs if str(w).startswith("built") and w in self.hook.meshes]
        if nos or built_sel:
            m.addSeparator()
            parts = ([f"{len(nos)} string{'s' if len(nos) > 1 else ''}"] if nos else []) + \
                ([f"{len(built_sel)} wireframe{'s' if len(built_sel) > 1 else ''}"] if built_sel else [])
            a = m.addAction(QgsApplication.getThemeIcon("/mActionFileSave.svg"), "Save",
                            lambda: self._saveSelection(nos, built_sel))
            a.setToolTip(f"Write {' and '.join(parts)} to the GeoPackage now (changes pending in QGIS included) "
                         f"and check {'them' if len(nos) + len(built_sel) > 1 else 'it'}\n{self.store.path or ''}")
        if isinstance(key, int) or (isinstance(key, (tuple, list)) and key[0] == "layer"):
            m.addSeparator()                     # the strings file as a QGIS layer (as the wireframes)
            can, tip = self.qgisLoadState("strings", "strings")
            a = m.addAction(QgsApplication.getThemeIcon("/mActionAddLayer.svg"), "Load into QGIS",
                            lambda: self.loadIntoQgis("strings", "strings"))
            a.setEnabled(can)
            a.setToolTip(tip + ("\nAll the strings and tie lines go in, as one QGIS layer: its row ticks them on "
                                "and off here and its QGIS style colours them" if can else ""))
        if nos or wfs:
            m.addSeparator()
        if nos:
            m.addAction(f"Delete {len(nos)} string{'s' if len(nos) > 1 else ''} from GeoPackage…",
                        lambda: self.deleteStringsFromGpkg(nos))
        if wfs:
            built = [w for w in wfs if str(w).startswith("built")]
            if built:
                m.addAction(f"Delete {len(built)} wireframe{'s' if len(built) > 1 else ''} from GeoPackage…",
                            lambda: self.deleteWireframesFromGpkg(built))
            others = [w for w in wfs if not str(w).startswith("built")]
            if others:
                m.addAction("Remove from 3D view", lambda: self.removeItems([("mesh", w) for w in others]))
        self._addDeleteLayerMenu(m)
        return m

    def _addRemoveMenu(self, m, nid):
        """A file row's Remove: the file and everything under it, or one of the rows under it. Only the 3D view
        changes - nothing is deleted from the file."""
        n = self._treeNode(nid) or {"children": []}
        kids = n.get("children") or []
        what = os.path.basename(str(nid[1]))
        a = m.addAction("Remove from the 3D view", lambda: self.removeFileRow(nid))
        a.setToolTip(f"{what} and everything listed under it leave the 3D view (and this project's list). "
                     "Nothing is deleted from the file")
        if kids:
            sub = m.addMenu("Remove one from the 3D view")
            sub.setToolTipsVisible(True)
            for c in kids:
                sub.addAction(str(c["label"]).split("  ·  ")[0], lambda c=c: self.removeTreeRows([c]))

    def removeTreeRows(self, nodes):
        """Rows of the layer list out of the 3D view (string layers and strings are hidden, wireframes removed,
        QGIS layers unticked). Files are never changed."""
        bt = getattr(self.plugin, "blockTree", None)
        imported = []
        for c in nodes:
            kind, key = c["id"][0], c["id"][1]
            if kind == "wf" and key in self.hook.meshes:
                if str(key).startswith(("built", "manual", "linking")):
                    self.hook.removeMesh(key)
                else:
                    imported.append(("mesh", key))
            elif kind == "qlayer" and bt is not None:
                bt.setLayerShown(key, False)
            elif kind in ("slayer", "string"):
                self.treeToggled(c["id"], Qt.CheckState.Unchecked)
        if imported:
            self.removeItems(imported)
        self._fillWfList()
        self._fillStringList()

    def removeFileRow(self, nid):
        """A file row and everything under it out of the 3D view. The strings file stops being this project's:
        it isn't opened again with the project (the file itself is kept)."""
        n = self._treeNode(nid) or {"children": []}
        if nid[0] == "sfile":
            path = nid[1]
            self.hook.js("window.Q2T4 && Q2T4.stopEdit && Q2T4.stopEdit()")
            for mid in [k for k in self.hook.meshes if str(k).startswith(("built", "manual", "linking"))]:
                self.hook.removeMesh(mid)
            bt = getattr(self.plugin, "blockTree", None)
            for c in n.get("children") or []:
                if c["id"][0] == "qlayer" and bt is not None:
                    bt.setLayerShown(c["id"][1], False)
            if self.store.path and os.path.normcase(os.path.abspath(self.store.path)) == \
                    os.path.normcase(os.path.abspath(path)):
                self.store.close()
                self.lblGpkg.setText("")
            prj = QgsProject.instance()
            prj.writeEntry(*self.DROPPED_KEY, path)          # not picked up again as this project's strings file
            sep, _ok = prj.readEntry(*self.WF_KEY, "")
            if sep and os.path.normcase(os.path.abspath(sep)) == os.path.normcase(os.path.abspath(path)):
                prj.writeEntry(*self.WF_KEY, "")
            self._fillWfList()
            self._fillStringList()
            self.plugin._msg(f"{os.path.basename(path)} removed from the 3D view - the file is kept ({path}).",
                             Qgis.MessageLevel.Info, 8)
            return
        self.removeTreeRows(n.get("children") or [])

    def _addDeleteLayerMenu(self, m):
        from ..core.strings import gpkg_layer_count, LAYER_NAME, WF_LAYER
        sub = m.addMenu("Delete layer")
        sp, wp = self.store.path, self.wireframeGpkg()
        ns = gpkg_layer_count(sp, LAYER_NAME) if sp else None
        nw = gpkg_layer_count(wp, WF_LAYER) if wp else None
        if ns:                                   # only layers that hold something (an empty one: nothing to delete)
            a = sub.addAction(f"Strings layer '{LAYER_NAME}'  ({ns} strings)…", lambda: self.deleteGpkgLayer("strings"))
            a.setToolTip(sp)
        if nw:
            a = sub.addAction(f"Wireframes layer '{WF_LAYER}'  ({nw} wireframes)…",
                              lambda: self.deleteGpkgLayer("wireframes"))
            a.setToolTip(wp)
        sub.setToolTipsVisible(True)
        if sub.isEmpty():
            m.removeAction(sub.menuAction())

    def _confirmDelete(self, title, what, undo_note):
        """Warning listing exactly what will be deleted; True = go ahead."""
        from qgis.PyQt.QtWidgets import QMessageBox
        mb = QMessageBox(QMessageBox.Icon.Warning, title, what + "\n\n" + undo_note, parent=self)
        bDel = mb.addButton("Delete", QMessageBox.ButtonRole.DestructiveRole)
        bCancel = mb.addButton(QMessageBox.StandardButton.Cancel)
        mb.setDefaultButton(bCancel)
        mb.exec()
        return mb.clickedButton() is bDel

    def deleteSelected(self):
        """Delete button: the strings / wireframes selected in the Wireframing list (warns first); with nothing
        selected, the pending (blue) triangles."""
        sel = [self._key(i) for i in self.lstStrings.selectedItems()]
        nos = [k for k in sel if isinstance(k, int)]
        wfs = [k[1] for k in sel if isinstance(k, (tuple, list)) and k[0] == "wf"]
        if nos:
            self.deleteStringsFromGpkg(nos)
        built = [w for w in wfs if str(w).startswith("built")]
        if built:
            self.deleteWireframesFromGpkg(built)
        others = [w for w in wfs if not str(w).startswith("built")]
        if others:
            self.removeItems([("mesh", w) for w in others])
        if nos or wfs:
            return
        self.plugin._msg("Nothing to delete - select strings or wireframes in the Wireframing list first.",
                         Qgis.MessageLevel.Info, 5)

    def discardPendingTriangles(self):
        n = len(getattr(self, "_manualTris", []) or [])
        if not n:
            self.plugin._msg("No pending (blue) triangles.", Qgis.MessageLevel.Info, 4)
            return
        if self._confirmDelete("Discard triangles", f"Discard the {n} pending (blue, not saved) triangle(s)?",
                               "This can't be undone."):
            self.clearTriangles()

    def deleteStringsFromGpkg(self, nos):
        recs = {r[0]: r for r in string_records(self.store)}
        nos = [n for n in nos if n in recs]
        if not nos:
            return
        if is_protected(self.store.path):
            self.plugin._msg("Protected folder - strings not deleted.", Qgis.MessageLevel.Warning, 6)
            return
        lines = [f"  • {n}  {recs[n][1] or '(no name)'}  ·  {len(recs[n][2]) - (1 if recs[n][3] else 0)} pts  ·  "
                 f"{'closed' if recs[n][3] else 'open'}" for n in nos[:25]]
        if len(nos) > 25:
            lines.append(f"  … and {len(nos) - 25} more")
        if not self._confirmDelete(
                "Delete strings",
                f"Delete {len(nos)} string(s) from\n{self.store.path}\n(layer '{self.store.layer.name()}'):\n\n"
                + "\n".join(lines) + "\n\nWireframes built from them are kept.",
                "Ctrl+Z (Undo) brings them back while QGIS stays open."):
            return
        fids = [fid for fid, no in self._fidNo().items() if no in set(nos)]
        lyr = self.store.layer
        if lyr.isEditable():
            lyr.deleteFeatures(fids)
        else:
            lyr.dataProvider().deleteFeatures(fids)
            lyr.reload()
        lyr.triggerRepaint()
        self.store.changed.emit()
        self.hook.js("window.Q2T4 && Q2T4.setSelectedStrings([])")
        self._refreshEditItems()
        self.plugin._msg(f"{len(fids)} string(s) deleted from {os.path.basename(self.store.path)} (Ctrl+Z undoes)",
                         Qgis.MessageLevel.Info, 6)

    def deleteWireframesFromGpkg(self, mids, confirm=True):
        """Delete saved wireframes from their GeoPackage and the 3D view (asks first unless confirm=False, as
        when undoing a split takes back the pieces it saved)."""
        from ..core.strings import delete_saved_wireframe
        wp = self.wireframeGpkg()
        mids = [mid for mid in mids if str(mid).startswith("built")]
        if not mids or not wp:
            return
        if is_protected(wp):
            self.plugin._msg("Protected folder - wireframes not deleted.", Qgis.MessageLevel.Warning, 6)
            return
        lines = []
        for mid in mids:
            mm = self.hook.meshes.get(mid)
            st = mm.stats() if mm is not None else {}
            from ..core import units as U
            vol = f"  ·  {U.vol_text(st['volume'])}" if st.get("closed") and st.get("volume") else ""
            lines.append(f"  • {mm.name if mm is not None else mid}  ·  {len(mm.triangles) if mm is not None else '?'} "
                         f"triangles{vol}")
        if confirm and not self._confirmDelete(
                "Delete wireframes",
                f"Delete {len(mids)} wireframe(s) from\n{wp}\n(layer 'wireframes') and from the 3D view:\n\n"
                + "\n".join(lines) + "\n\nThe strings they were built from are kept.",
                "This can't be undone."):
            return
        done, failed = 0, []
        for mid in mids:
            try:
                if delete_saved_wireframe(wp, int(str(mid)[5:])):
                    done += 1
                if mid in self.hook.meshes:
                    self.hook.removeMesh(mid)
                self._triUndo = [e for e in getattr(self, "_triUndo", []) if e[1] != mid]
                self._redo = [e for e in getattr(self, "_redo", []) if e[1] != mid]
            except Exception as e:
                failed.append(f"#{str(mid)[5:]}: {e}")
        self._fillStringList()
        self._fillWfList()
        if confirm or failed:
            self.plugin._msg(f"{done} wireframe(s) deleted from {os.path.basename(wp)}"
                             + (f" · not deleted: {'; '.join(failed)}" if failed else ""),
                             Qgis.MessageLevel.Warning if failed else Qgis.MessageLevel.Info, 8)
        return done

    def deleteGpkgLayer(self, which):
        """Delete the whole strings or wireframes layer (table) from its GeoPackage; the file stays."""
        from ..core.strings import delete_gpkg_layer, gpkg_layer_count, LAYER_NAME, WF_LAYER
        if which == "strings":
            path, lname = self.store.path, LAYER_NAME
        else:
            path, lname = self.wireframeGpkg(), WF_LAYER
        if not path:
            return
        if is_protected(path):
            self.plugin._msg("Protected folder - nothing deleted.", Qgis.MessageLevel.Warning, 6)
            return
        n = gpkg_layer_count(path, lname)
        if n is None:
            self.plugin._msg(f"No layer '{lname}' in {os.path.basename(path)}.", Qgis.MessageLevel.Info, 5)
            return
        prj = [lyr for lyr in QgsProject.instance().mapLayers().values()
               if os.path.normcase(os.path.normpath(lyr.source().split("|")[0])) == os.path.normcase(os.path.normpath(path))
               and f"layername={lname}" in lyr.source()]
        if which == "strings":
            body = (f"Delete the whole layer '{lname}' - all {n} string(s) - from\n{path}\n\n"
                    "The strings disappear from the 3D view and the map. Wireframes are kept.")
        else:
            built = [mid for mid in self.hook.meshes if str(mid).startswith("built")]
            body = (f"Delete the whole layer '{lname}' - all {n} saved wireframe(s) - from\n{path}\n\n"
                    f"{len(built)} of them shown in the 3D view are removed from it. Strings are kept.")
        if prj:
            body += "\n\nThese QGIS layers use it and are removed from the project:\n" + \
                    "\n".join(f"  • {lyr.name()}" for lyr in prj)
        body += "\n\nThe GeoPackage file itself stays."
        if not self._confirmDelete("Delete layer", body, "This can't be undone."):
            return
        try:
            if which == "strings":
                self.hook.js("window.Q2T4 && Q2T4.stopEdit && Q2T4.stopEdit()")
                self.store.close()
                self._triUndo = [e for e in getattr(self, "_triUndo", []) if e[0] != "strings"]
                self._redo = [e for e in getattr(self, "_redo", []) if e[0] != "strings"]
                self._strLast = None
            else:
                for mid in [k for k in self.hook.meshes if str(k).startswith("built")]:
                    self.hook.removeMesh(mid)
                    self._triUndo = [e for e in getattr(self, "_triUndo", []) if e[1] != mid]
                    self._redo = [e for e in getattr(self, "_redo", []) if e[1] != mid]
            if prj:
                QgsProject.instance().removeMapLayers([lyr.id() for lyr in prj])
            ok = delete_gpkg_layer(path, lname)
        except Exception as e:
            self.plugin._msg(f"Layer not deleted: {e}", Qgis.MessageLevel.Critical, 10)
            return
        self._fillStringList()
        self._fillWfList()
        self.plugin._msg(f"Layer '{lname}' deleted from {os.path.basename(path)}" if ok else
                         f"No layer '{lname}' found in {os.path.basename(path)}", Qgis.MessageLevel.Info, 8)

    def _objClicked(self, it):
        """Clicking a drillhole line layer in Objects picks it in Drillholes: styles and labels."""
        if it is None:
            return
        d = it.data(Qt.ItemDataRole.UserRole)
        if isinstance(d, (tuple, list)) and d[0] == "q2t" and any(lid == d[1] for _t, lid in self._dhLayerCandidates()):
            if d[1] != getattr(self, "drillLayerId", None):
                QTimer.singleShot(0, lambda lid=d[1]: self.styleDrillLayer(lid))

    # ------------------------------------------- everything in the 3D view as a tree (3D layer list, QGIS 4)
    def _stringItem(self, key):
        """The Wireframing list's row with this key (string number, ('layer', name) or ('wf', id))."""
        for i in range(self.lstStrings.count()):
            d = self._key(self.lstStrings.item(i))
            if d == key or (isinstance(d, (tuple, list)) and isinstance(key, (tuple, list)) and tuple(d) == tuple(key)):
                return self.lstStrings.item(i)
        return None

    @staticmethod
    def _listKey(nid):
        """Wireframing-list key of a tree row id, or None."""
        if nid[0] == "string":
            return nid[1]
        if nid[0] == "slayer":
            return ("layer", nid[1])
        if nid[0] == "wf":
            return ("wf", nid[1])
        return None

    def _fileTag(self, path):
        """'new' / 'edited 14:05' for a GeoPackage made or written since the 3D view was opened."""
        import time
        t0 = self.__dict__.setdefault("_treeT0", time.time())
        try:
            st = os.stat(path)
        except OSError:
            return "not written yet"
        if st.st_ctime >= t0 - 2:
            return "new"
        if st.st_mtime >= t0 - 2:
            return "edited " + time.strftime("%H:%M", time.localtime(st.st_mtime))
        return ""

    def objectTree(self):
        """What QGeo 3D has in the 3D view, as nested rows for the 3D window's layer list:
        GeoPackage files first - each with the string layers (and their strings) and the saved wireframes it
        holds - then wireframes that are only in the view, block models, drillholes, point clouds.
        Row: {id, label, tip, check (True / False / 'partial' / None), bold, icon, children}."""
        files, top = {}, []

        def file_node(path, what):
            key = os.path.normcase(os.path.abspath(path))
            n = files.get(key)
            if n is None:
                n = files[key] = {"id": ("sfile", path), "label": os.path.basename(path), "icon": "file",
                                  "check": None, "bold": False, "children": [], "holds": []}
            if what not in n["holds"]:
                n["holds"].append(what)
            return n

        sources = {}

        def source_node(path):
            key = os.path.normcase(os.path.abspath(path))
            n = sources.get(key)
            if n is None:
                n = sources[key] = {"id": ("ifile", path), "label": os.path.basename(path), "icon": "source",
                                    "check": None, "bold": False, "children": [],
                                    "tip": f"{path}\nRead from this file (read-only): the file isn't changed"}
            return n

        sp = self.store.path if getattr(self.store, "layer", None) is not None else None
        wp = self.wireframeGpkg()
        sfile = file_node(sp, "strings") if sp else None
        tgt = self.wfTarget()
        layer = None
        ownq = self._ownWfQgisLayer()                 # saved wireframes moved into QGIS: that layer's features
        ownq_rows = []
        for i in range(self.lstStrings.count()):
            it = self.lstStrings.item(i)
            d = self._key(it)
            if isinstance(d, (tuple, list)) and d[0] == "wf":
                m = self.hook.meshes.get(d[1])
                if m is None:
                    continue
                built = str(d[1]).startswith("built")
                node = {"id": ("wf", d[1]), "label": m.name + ("  ·  not saved" if d[1] == "manual" else ""),
                        "icon": "mesh", "check": d[1] not in self.hook.hiddenMeshes, "bold": d[1] == tgt,
                        "children": [], "tip": it.text().strip() + ("\nNew triangles and linked strings go into "
                                                                    "this wireframe" if d[1] == tgt else "")}
                src = str((getattr(self, "imports", {}).get(d[1]) or {}).get("path") or "")
                if built and ownq is not None:
                    node["tip"] = f"{m.name} - a feature of the QGIS layer {ownq.name()} (its look is the layer's " \
                                  "QGIS style)" + ("\nNew triangles and linked strings go into this wireframe"
                                                   if d[1] == tgt else "")
                    ownq_rows.append(node)
                elif built and wp:
                    file_node(wp, "wireframes")["children"].append(node)
                elif src and d[1] in getattr(self, "imports", {}):
                    source_node(src)["children"].append(node)      # under the file it was read from
                else:
                    top.append(node)
            elif isinstance(d, (tuple, list)) and d[0] == "layer" and sfile is not None:
                cs = it.checkState()
                active = d[1] == self.activeLayer()
                layer = {"id": ("slayer", d[1]), "label": it.text().lstrip("▸▾● ").strip(), "icon": "folder",
                         "check": True if cs == Qt.CheckState.Checked else False if cs == Qt.CheckState.Unchecked
                         else "partial", "bold": active, "children": [],
                         "tip": f"String layer '{d[1]}'" + (" - active: new strings go here" if active else
                                                            " - click to make it the active layer")}
                sfile["children"].append(layer)
            elif isinstance(d, int) and layer is not None:
                layer["children"].append({"id": ("string", d), "label": it.text().strip(), "icon": "line",
                                          "check": it.checkState() == Qt.CheckState.Checked, "bold": False,
                                          "children": [], "tip": f"String {d} · double-click zooms"})
        for n in files.values():
            tag = self._fileTag(n["id"][1])
            n["label"] += f"  ·  {tag}" if tag else ""
            n["tip"] = (f"{n['id'][1]}\nGeoPackage holding: {' and '.join(n['holds'])}"
                        + (f"\n{tag.capitalize()} since the 3D view was opened" if tag in ("new",) or
                           tag.startswith("edited") else ""))
            n["bold"] = bool(tag) and tag != "not written yet"
        for e in self.objectEntries():
            kind, key = e["kind"], e["key"]
            if kind in ("q2t", "strings") or (kind == "overlay" and key == "strings") or \
                    (kind == "mesh" and key in self.hook.meshes):
                continue
            icon = "blocks" if kind == "mesh" else "cloud" if str(key).startswith("cloud:") else "line"
            top.append({"id": (kind, key), "label": str(e["label"]).split("  ·  ")[0], "icon": icon,
                        "check": bool(e["shown"]), "bold": bool(e["shown"]), "children": [],
                        "tip": e["label"] + ("\n" + e["tip"] if e.get("tip") else "")})
        # QGIS layers stay where QGIS has them; what QGeo 3D shows of a layer that is in QGIS (the strings of the
        # strings table, the wireframes of the wireframes table) hangs under that layer's row there
        anchors = []
        sq = self._storeQgisLayer()
        if sq is not None and sfile is not None:
            moved = [c for c in sfile["children"] if c["id"][0] == "slayer"]
            if moved:
                sfile["children"] = [c for c in sfile["children"] if c["id"][0] != "slayer"]
                anchors.append({"id": ("qanchor", sq.id()), "anchor": sq.id(), "label": sq.name(), "check": None,
                                "children": moved})
        if ownq is not None:                      # the layer's features (drawn from QGIS)
            for mid in list(self.hostedWf.mids.get(ownq.id(), [])):
                m = self.hook.meshes.get(mid)
                if m is None or str(mid).startswith("built"):
                    continue
                ownq_rows.append({"id": ("wf", mid), "label": m.name, "icon": "mesh",
                                  "check": mid not in self.hook.hiddenMeshes, "bold": mid == tgt, "children": [],
                                  "tip": f"{m.name} - a feature of the QGIS layer {ownq.name()} (its look is the "
                                         "layer's QGIS style)"})
        if ownq is not None and ownq_rows:
            anchors.append({"id": ("qanchor", ownq.id()), "anchor": ownq.id(), "label": ownq.name(), "check": None,
                            "children": ownq_rows})
        for n in sources.values():               # ticked when all its wireframes are shown, half when some are
            ch = [c["check"] for c in n["children"]]
            n["check"] = True if all(ch) else False if not any(ch) else "partial"
            n["tip"] += f"\n{len(ch)} wireframe{'s' if len(ch) != 1 else ''}"
        # the active layer (where edits go) highlighted: the strings file's row, or a QGIS layer's row
        from .lockicons import is_active
        act = self.activeEdit()
        norm_ = lambda x: os.path.normcase(os.path.abspath(x)) if x else ""        # noqa: E731
        stack = list(files.values())
        while stack:
            n = stack.pop()
            if n["id"][0] == "sfile" and act == "store" and norm_(n["id"][1]) == norm_(self.store.path):
                n["active"] = True
                n["tip"] = n.get("tip", "") + "\nActive layer: the edit tools change its strings"
            elif n["id"][0] == "qlayer" and is_active(n["id"][1]):
                n["active"] = True
            stack.extend(n.get("children") or [])
        # a GeoPackage row is only there for what it holds: an empty strings file isn't listed
        return [n for n in files.values() if n["children"]] + list(sources.values()) + top + anchors

    def _storeQgisLayer(self):
        """A QGIS layer (in the Layers panel) reading the strings file's strings table, or None."""
        sl = getattr(self.store, "layer", None)
        if sl is None:
            return None
        for tl in QgsProject.instance().layerTreeRoot().findLayers():
            ly = tl.layer()
            if isinstance(ly, QgsVectorLayer) and self._activeKey(ly) == "store":
                return ly
        return None

    def _qgisLayersInFiles(self, files):
        """QGIS layers read from one of QGeo 3D's GeoPackages nest under that file's row - as the QGIS layers they
        are: ticked in 3D like any QGIS layer, not shaded. Other GeoPackages' layers stay where they are in the QGIS
        folders (in QGIS's order); every GeoPackage layer, wherever it is listed, is picked to edit it with the same
        tools as strings."""
        if not files:
            return
        norm = lambda x: os.path.normcase(os.path.abspath(x))    # noqa: E731
        bt = getattr(self.plugin, "blockTree", None)
        own = {getattr(self.store.layer, "id", lambda: None)()} if getattr(self.store, "layer", None) is not None \
            else set()
        for tl in QgsProject.instance().layerTreeRoot().findLayers():
            ly = tl.layer()
            if not isinstance(ly, QgsVectorLayer) or ly.providerType() != "ogr" or ly.id() in own:
                continue
            path = ly.source().split("|")[0]
            if not path.lower().endswith(".gpkg"):
                continue
            n = files.get(norm(path))
            if n is None:
                continue
            on = bool(bt.isLayerShown(ly.id())) if bt is not None else False
            n["children"].append({"id": ("qlayer", ly.id()), "label": ly.name(), "icon": "qgis", "qgis": True,
                                  "check": on, "bold": False, "children": [],
                                  "tip": f"{ly.name()} - QGIS layer read from this GeoPackage (style it in QGIS, or "
                                         "right-click here). Pick it to edit it with the same tools as strings."})

    def _treeNode(self, nid):
        """A row of objectTree() by its id (with its children), or None."""
        stack = list(self.objectTree())
        while stack:
            n = stack.pop()
            if tuple(n["id"]) == tuple(nid):
                return n
            stack.extend(n.get("children") or [])
        return None

    def treeToggled(self, nid, state):
        if nid[0] == "ifile":                    # a source file: all its wireframes
            n = self._treeNode(nid)
            on = state != Qt.CheckState.Unchecked
            for c in (n or {}).get("children", []):
                if c["id"][0] == "wf" and c["id"][1] in self.hook.meshes:
                    self.hook.setMeshVisible(c["id"][1], on)
            QTimer.singleShot(0, self._fillWfList)
            return None
        if nid[0] == "qlayer":                   # a QGIS layer nested under its GeoPackage
            bt = getattr(self.plugin, "blockTree", None)
            if bt is not None:
                bt.setLayerShown(nid[1], state == Qt.CheckState.Checked)
            return None
        key = self._listKey(nid)
        if key is None:
            return self.setObjectShown(nid[0], nid[1], state == Qt.CheckState.Checked)
        it = self._stringItem(key)
        if it is not None:
            it.setCheckState(state)              # as a tick in the Wireframing list
        elif nid[0] == "wf":
            self.hook.setMeshVisible(nid[1], state == Qt.CheckState.Checked)
        if nid[0] in ("wf", "mesh"):             # a wireframe shown / hidden: the tool on follows (hidden: not edited)
            QTimer.singleShot(0, self._editFollowsMesh)
            self._toolsSoon()

    def treeSelection(self, nids):
        """Rows picked in the 3D layer list -> the Wireframing list's selection (strings to link, the
        wireframe to check / export) and the strings highlighted in 3D."""
        keys = [self._listKey(n) for n in nids]
        lst = self.lstStrings
        lst.blockSignals(True)
        for i in range(lst.count()):
            it = lst.item(i)
            d = self._key(it)
            if isinstance(d, (tuple, list)) and d[0] == "hdr":
                continue
            d = tuple(d) if isinstance(d, (tuple, list)) else d
            it.setSelected(d in keys)
        lst.blockSignals(False)
        self._listSelectionTo3D()
        self._targetLabel()
        for n in nids[-1:]:
            if n[0] == "wf":
                self.selectObject("mesh", n[1])
            elif n[0] in ("mesh", "overlay"):
                self.selectObject(n[0], n[1])
        self._toolsSoon()

    def treeSelectedIds(self):
        out = []
        for it in self.lstStrings.selectedItems():
            d = self._key(it)
            if isinstance(d, int):
                out.append(("string", d))
            elif isinstance(d, (tuple, list)) and d[0] == "layer":
                out.append(("slayer", d[1]))
            elif isinstance(d, (tuple, list)) and d[0] == "wf":
                out.append(("wf", d[1]))
        return out

    def treeClicked(self, nid):
        if nid[0] == "qlayer":
            return
        key = self._listKey(nid)
        it = self._stringItem(key) if key is not None else None
        if it is not None and not isinstance(key, int):
            self._listClicked(it)                # a layer becomes the active one, a wireframe the target

    def treeActivated(self, nid):
        """Double-click: zoom."""
        key = self._listKey(nid)
        if nid[0] == "qlayer":
            bt = getattr(self.plugin, "blockTree", None)
            if bt is not None:
                bt.zoomLayer(nid[1])
        elif nid[0] == "ifile":
            n = self._treeNode(nid)
            kids = [c["id"][1] for c in (n or {}).get("children", []) if c["id"][0] == "wf"]
            if kids:
                self.zoomObject("mesh", kids[0])
        elif key is None:
            if nid[0] != "sfile":
                self.zoomObject(nid[0], nid[1])
        elif nid[0] != "slayer":
            self._zoomString(self._stringItem(key))

    def treeMenu(self, nid, parent):
        from qgis.PyQt.QtWidgets import QMenu
        from ..core.compat import QAction
        if nid[0] == "sfile":
            path = nid[1]
            m = QMenu(parent)
            m.setToolTipsVisible(True)
            a = m.addAction(QgsApplication.getThemeIcon("/mActionFileSave.svg"), "Save",
                            lambda: self.saveGpkgFile(path))
            a.setToolTip("Write its strings and wireframes to the file now (changes pending in QGIS included) and "
                         "check them\n" + path)
            a = m.addAction("Open path", lambda: self.revealPath(path))
            a.setToolTip(path)
            self._addFileEditable(m, path)
            m.addSeparator()
            m.addAction("Strings saved in…", self.chooseGpkg).setToolTip(self.store.path or "")
            same = lambda x, y: bool(x and y) and os.path.normcase(os.path.abspath(x)) == \
                os.path.normcase(os.path.abspath(y))                                       # noqa: E731
            here = same(self.wireframeGpkg(), path)
            a = QAction("Wireframes saved here", m)
            a.setCheckable(True)
            a.setChecked(here)
            a.toggled.connect(lambda on, p_=path: self.setWireframeGpkg(p_) if on else self.chooseWireframeGpkg())
            m.addAction(a)
            a.setToolTip(("Built and hand-made wireframes are saved in this GeoPackage" +
                          (" - the same one as the strings" if same(path, self.store.path) else "") +
                          ". Untick to pick another.") if here else
                         f"Save built and hand-made wireframes in this GeoPackage"
                         f"{' (with the strings)' if same(path, self.store.path) else ''} - now they go to "
                         f"{os.path.basename(self.wireframeGpkg() or '') or 'the strings file'}")
            m.addAction("Wireframes saved in…", self.chooseWireframeGpkg).setToolTip(self.wireframeGpkg() or "")
            m.addAction("Show the wireframes saved here", self.showSavedWireframes)
            m.addSeparator()
            wf_ok, wf_tip = self._ownWfState()
            st_ok, st_tip = self.qgisLoadState("strings", "strings")
            a = m.addAction(QgsApplication.getThemeIcon("/mActionAddLayer.svg"), "Load into QGIS", lambda: (
                wf_ok and self._ownWfToQgis(), st_ok and self.loadIntoQgis("strings", "strings")))
            a.setEnabled(wf_ok or st_ok)
            a.setToolTip("\n".join(t for ok_, t in ((wf_ok, wf_tip), (st_ok, st_tip)) if ok_) or wf_tip)
            self._addRemoveMenu(m, nid)
            return m
        if nid[0] == "ifile":
            path = nid[1]
            m = QMenu(parent)
            m.setToolTipsVisible(True)
            m.addAction("Zoom to", lambda: self.treeActivated(nid))
            a = m.addAction("Open path", lambda: self.revealPath(path))
            a.setToolTip(path)
            if self._placeable(path):
                from . import placement
                placement.add_menu(self, m, path)
            m.addSeparator()
            self._addRemoveMenu(m, nid)
            return m
        if nid[0] == "wf":
            m = self.objectMenu("mesh", nid[1], parent, show_toggle=True)
            if str(nid[1]).startswith("built"):
                first = m.actions()[0] if m.actions() else None
                a = QAction("Rename…", m)
                a.triggered.connect(lambda _c=False: self.renameItem(("wf", nid[1])))
                m.insertAction(first, a)
                a = QAction("Rebuild from its strings", m)
                a.setToolTip("Link its strings again as they are now (after moving points or adding tie lines), "
                             "in the same order; a closed wireframe gets its ends closed again. Ctrl+Z undoes.")
                a.triggered.connect(lambda _c=False: self.rebuildWireframe(nid[1]))
                m.insertAction(first, a)
                # the pencil: a saved wireframe is edited with the strings file it is kept with
                if getattr(self.store, "layer", None) is not None:
                    sub = QMenu(m)
                    ed = self._addFileEditable(sub, self.store.path, only_strings=True)
                    if ed is not None:
                        ed.setParent(m)
                        ed.setToolTip("Edit this wireframe (and the strings file it is saved with): the pencil, as "
                                      "on the strings file. While it is on, the triangle tools change it.")
                        m.insertAction(m.actions()[0], ed)
                        m.insertSeparator(m.actions()[1])
            return m
        if nid[0] in ("slayer", "string"):
            m = self.stringMenu(self._listKey(nid), parent, tree=True)
            if nid[0] == "slayer" and m is not None and getattr(self.store, "layer", None) is not None:
                first = m.actions()[0] if m.actions() else None
                sub = QMenu(m)                       # (built, then its actions moved to the top of the menu)
                self._addFileEditable(sub, self.store.path, only_strings=True)
                for a in sub.actions():
                    a.setParent(m)
                    m.insertAction(first, a)
            return m
        return self.objectMenu(nid[0], nid[1], parent, show_toggle=True)

    def _objListMenu(self, pos):
        """Right-click in Objects ▸ In the 3D view."""
        it = self.lstWf.itemAt(pos)
        if it is None:
            return
        d = it.data(Qt.ItemDataRole.UserRole)
        if not isinstance(d, (tuple, list)) or len(d) != 2:
            return
        m = self.objectMenu(d[0], d[1], self.lstWf)
        if m is not None:
            m.exec(self.lstWf.viewport().mapToGlobal(pos))

    def objectMenu(self, kind, key, parent, show_toggle=False):
        """The one menu for a row of objectEntries(): show / zoom, its style, where it came from. Used by the
        Objects list and by the 3D window's layer list (QGIS layers get their 3D style menu from
        gui/layermenu.py)."""
        from qgis.PyQt.QtWidgets import QMenu
        if kind == "q2t":
            m = None
            w = self.hook._window
            from . import layersync
            if w is not None and layersync.supported():      # QGIS 4: the layer's 3D style menu
                with contextlib.suppress(Exception):
                    from . import layermenu
                    m = layermenu.layer_menu(self.plugin, w, key, parent)
            if m is None:
                m = QMenu(parent)
                m.setToolTipsVisible(True)
                m.addAction("Zoom to", lambda: self.zoomObject(kind, key))
                self.layerExtras(m, key)
            return m
        m = QMenu(parent)
        m.setToolTipsVisible(True)
        shown = next((e["shown"] for e in self.objectEntries() if (e["kind"], e["key"]) == (kind, key)), True)
        if show_toggle:
            a = m.addAction("Show in 3D")
            a.setCheckable(True)
            a.setChecked(bool(shown))
            a.toggled.connect(lambda on: self.setObjectShown(kind, key, on))
        if kind != "strings":
            m.addAction("Zoom to", lambda: self.zoomObject(kind, key))
        is_wf = kind == "mesh" and key in self.hook.meshes
        if is_wf:                                 # a wireframe: colour, opacity, its triangle edges
            m.addSeparator()
            st = self.hook.meshStyle(key)
            m.addAction("Colour…", lambda: self._pickMeshColour(key))
            mo = m.addMenu("Opacity")
            cur = int(round(100 * float(st.get("opacity", 1.0))))
            for pc in (100, 75, 50, 25, 10):
                a = mo.addAction(f"{pc} %", lambda pc=pc: self.hook.setMeshStyle(key, opacity=pc / 100.0))
                a.setCheckable(True)
                a.setChecked(pc == cur)
            a = m.addAction("Triangle edges")
            a.setCheckable(True)
            a.setChecked(bool(st.get("edges", True)))
            a.setEnabled(self.cbEdges.isChecked())
            a.setToolTip("This wireframe's triangle edges" if self.cbEdges.isChecked() else
                         "Triangle edges are off for all wireframes (Objects ▸ Triangle edges)")
            a.toggled.connect(lambda on: self.hook.setMeshStyle(key, edges=on))
        elif kind == "mesh" and key in self.hook.blockModels:
            m.addAction("Block display, colour and filter…", lambda: self.showTab("Blocks"))

            def report():
                self.setCurrentBm(key)
                self.reportDialog()
            a = m.addAction(_pw.icon("report"), "Grade-tonnage report…", report)
            a.setToolTip("Tonnes, grade and metal by cut-off and resource category (blocks shown, all, inside "
                         "wireframes or the section)")

            def save_bm(add=False):
                self.setCurrentBm(key)
                self.saveBlocksGpkg(add_to=self._pickGpkgToAddTo("Add the block model to a GeoPackage") if add
                                    else None, ask_add=add)
            a = m.addAction("Save as GeoPackage…", save_bm)
            a.setToolTip("Block centres (all, or the blocks shown) to a GeoPackage you choose, added to QGIS")
            a = m.addAction("Add to a GeoPackage…", lambda: save_bm(True))
            a.setToolTip("Block centres added as a table to a GeoPackage you already have (nothing in it is replaced)")
        if is_wf and not str(key).startswith(("built", "manual", "linking")):
            a = m.addAction("Save as editable GeoPackage…", lambda: self.meshesToGpkg([key]))
            a.setToolTip("An imported wireframe is read-only. This saves it in a GeoPackage you choose, which "
                         "becomes the wireframes file - so triangles can be added and deleted, and it is kept "
                         "with the project. The imported file is not changed")
        dh = key[6:] if kind == "overlay" and str(key).startswith("drill:") else None
        if dh and any(lid == dh for _t, lid in self._dhLayerCandidates()):
            a = m.addAction("Drillhole display…", lambda: self.drillholeDisplay(dh))
            a.setToolTip("Colour the intervals by a field (grade classes, codes), draw them as tubes, and label hole "
                         "IDs and values - instead of a plain line")
        if kind == "overlay" and str(key).startswith("cloud:"):
            m.addAction("Point cloud style…", lambda: self.pointCloudStyle(key))
        if kind == "overlay" and not str(key).startswith(("mm:", "surpac:")) and \
                any(os.path.exists(f) for f in getattr(self, "gpkgOf", {}).get(key, ())):
            a = m.addAction("Save as GeoPackage…", lambda: self.importToGpkg(key))
            a.setToolTip("Move this import's GeoPackage to a file you choose; its QGIS layers follow.\nNow in: "
                         + "; ".join(sorted(getattr(self, "gpkgOf", {}).get(key, ()))))
            a = m.addAction("Add to a GeoPackage…", lambda: self.appendImportTo(key))
            a.setToolTip("Add this import's tables to a GeoPackage you already have (nothing in it is replaced); "
                         "its QGIS layers then read from there")
        if kind == "overlay" and str(key).startswith(("mm:", "surpac:")):
            a = m.addAction("Save as editable GeoPackage…", lambda: self.overlayToStrings(key))
            a.setToolTip("Imported strings are read-only. This saves them in a GeoPackage you choose, which becomes "
                         "the strings file - so they can be selected, edited, snapped to and linked into "
                         "wireframes. The imported file is not changed")
        m.addSeparator()
        if kind == "mesh" and str(key).startswith("built") and key in self.hook.meshes:
            a = m.addAction(QgsApplication.getThemeIcon("/mActionFileSave.svg"), "Save", lambda: self.saveWireframe(key))
            a.setToolTip("Write this wireframe to its GeoPackage now and check it (open edges, holes, inside-out "
                         "...). Edits are written as you make them; this also runs the check.\n"
                         + (self.wireframeGpkg() or ""))
        can, tip = self.qgisLoadState(kind, key)
        a = m.addAction(QgsApplication.getThemeIcon("/mActionAddLayer.svg"), "Load into QGIS",
                        lambda: self.loadIntoQgis(kind, key))
        a.setEnabled(can)
        a.setToolTip(tip)
        if kind == "mesh" or (kind == "overlay" and key != "strings"):
            def export():
                self.selectObject(kind, key)
                self.exportDialog()
            m.addAction("Export…", export)
        info = getattr(self, "imports", {}).get(key)
        if info and info.get("crs") is not None:
            def crs():
                self.selectObject(kind, key)
                self.changeCrs()
            a = m.addAction(f"Coordinate system ({info['crs'].authid() or 'custom'})…", crs)
            a.setToolTip("Change it if it was set wrong on import")
        if info and self._placeable(info.get("path")):
            from . import placement
            placement.add_menu(self, m, info["path"])
        path = self.itemPath(kind, key)
        if path and path.lower().endswith(".gpkg") and os.path.exists(path):
            a = m.addAction("GeoPackage tables…", lambda: self.gpkgTablesDialog(path))
            a.setToolTip(f"Choose which tables of {os.path.basename(path)} are open")
        a = m.addAction("Open path", lambda: self.revealPath(path))
        a.setEnabled(bool(path))
        a.setToolTip(path or "Not from a file")
        if kind != "strings" and not (kind == "overlay" and key == "strings"):
            m.addAction("Remove from the 3D view", lambda: self.removeItems([(kind, key)]))
        if kind == "mesh" and str(key).startswith("built"):
            m.addSeparator()
            m.addAction("Delete wireframe from GeoPackage…", lambda: self.deleteWireframesFromGpkg([key]))
        if (kind == "overlay" and key == "strings") or kind == "strings" or \
                (kind == "mesh" and str(key).startswith("built")):
            if not (kind == "mesh" and str(key).startswith("built")):
                m.addSeparator()
            self._addDeleteLayerMenu(m)
        return m

    def importToGpkg(self, key, path=None):
        """An import's GeoPackage (drillholes, points, point cloud ...) copied to a file the user chooses; the
        QGIS layers that read it are pointed at the new file, so everything stays as it is on screen."""
        import shutil
        files = [f for f in sorted(getattr(self, "gpkgOf", {}).get(key, ())) if os.path.exists(f)]
        if not files:
            self.plugin._msg("No GeoPackage is recorded for this item in this session.", Qgis.MessageLevel.Info, 6)
            return 0
        if len(files) == 1 and path is None:
            info = getattr(self, "imports", {}).get(key) or {}
            folder = self._defaultSaveDir(info.get("path"))      # Import settings ▸ Default location
            path = self._pickSave("Save as GeoPackage", os.path.join(folder, os.path.basename(files[0])))
            if not path:
                return 0
            if self._lastSaveMode == "append":
                return self.appendImportTo(key, path)
            targets = {files[0]: path}
        else:
            info = getattr(self, "imports", {}).get(key) or {}
            folder = path or self._pickSave(f"Save the {len(files)} GeoPackages in…",
                                            self._defaultSaveDir(info.get("path")), folder=True)
            if not folder:
                return 0
            targets = {f: os.path.join(folder, os.path.basename(f)) for f in files}
            for f, t in list(targets.items()):
                if os.path.exists(t) and os.path.normcase(os.path.abspath(t)) != os.path.normcase(os.path.abspath(f)):
                    mode = self._existingGpkg(t)
                    if mode is None:
                        return 0
                    if mode == "append":                  # all its tables added to that GeoPackage instead
                        return self.appendImportTo(key, t)
        norm = lambda x: os.path.normcase(os.path.abspath(x))    # noqa: E731
        moved = 0
        try:
            for old, new in targets.items():
                if norm(old) == norm(new):
                    continue
                if is_protected(new):
                    self.plugin._msg("That folder is protected - choose another.", Qgis.MessageLevel.Warning, 8)
                    return moved
                os.makedirs(os.path.dirname(new), exist_ok=True)
                shutil.copy2(old, new)
                for ext in ("-wal", "-shm"):
                    if os.path.exists(old + ext):
                        shutil.copy2(old + ext, new + ext)
                for lyr in QgsProject.instance().mapLayers().values():
                    src = lyr.source()
                    head = src.split("|")[0]
                    if lyr.providerType() == "ogr" and norm(head) == norm(old):
                        lyr.setDataSource(new + src[len(head):], lyr.name(), "ogr")
                self.gpkgOf[key].discard(old)
                self.gpkgOf[key].add(new)
                moved += 1
        except Exception as e:
            self.plugin._msg(f"Could not save the GeoPackage: {e}", Qgis.MessageLevel.Critical, 10)
            return moved
        if moved:
            self._lastAskDir = os.path.dirname(next(iter(targets.values())))
            self.plugin._msg("Saved in " + "; ".join(targets.values()) + " - the QGIS layers now read from there. "
                             "The earlier copy was left where it was.", Qgis.MessageLevel.Success, 12)
            self.asQgisLayers(key)
        return moved

    # ------------------------------------------ saved imports: ordinary QGIS layers in 3D
    @staticmethod
    def _isTemporary(path):
        """In the plugin's work folder (a temporary import), not where the user keeps data. A read-only import
        (in memory, rebuilt from its file) is not temporary: it is shown as its QGIS layers, like a saved one."""
        from ..core import readonly
        if readonly.is_ro(path):
            return False
        try:
            wd = os.path.normcase(os.path.realpath(work_dir()))
            return os.path.normcase(os.path.realpath(path)).startswith(wd + os.sep)
        except (OSError, ValueError):
            return True

    def _importLayerIds(self, key):
        """QGIS layers that stand for an import in 3D: a drillhole import's interval layer; otherwise the point
        and line layers reading its GeoPackage (or its tables in the GeoPackage it was added to)."""
        prj = QgsProject.instance()
        if str(key).startswith("drill:"):
            return [key[6:]] if prj.mapLayer(key[6:]) is not None else []
        norm = lambda x: os.path.normcase(os.path.abspath(x))    # noqa: E731
        files = {norm(f) for f in getattr(self, "gpkgOf", {}).get(key, ())}
        added = {}
        for (k, t), mp in getattr(self, "_addedTo", {}).items():
            if k == key:
                added.setdefault(t, set()).update(mp.values())
        out = []
        for ly in prj.mapLayers().values():
            if not isinstance(ly, QgsVectorLayer) or ly.providerType() != "ogr":
                continue
            parts = ly.source().split("|")
            head = norm(parts[0])
            name = next((p.split("=", 1)[1] for p in parts[1:] if p.lower().startswith("layername=")), None)
            if (head in files or (head in added and name in added[head])) and \
                    ly.geometryType() in (Qgis.GeometryType.Point, Qgis.GeometryType.Line):
                out.append(ly.id())
        return out

    def asQgisLayers(self, key, tries=6):
        """A saved import (not temporary) is shown in 3D as its ordinary QGIS layer(s), in their QGIS group -
        styled in QGIS and with the 3D layer list's right-click menu - instead of as a QGeo 3D object. QGeo 3D's
        copy stays, not drawn and not listed, only to snap to; it follows the layer's tick and goes with it.
        QGIS 4 (one layer list) only; temporary imports stay QGeo 3D objects."""
        from . import layersync
        if key not in self.hook.overlays or key in self.hook.ghostOverlays or \
                str(key).startswith(("cloud:", "bm:", "check:")) or key == "strings":
            return False
        if not layersync.supported():
            return False
        lids = self._importLayerIds(key)
        w = self.hook.window()
        bt = getattr(self.plugin, "blockTree", None)
        if not lids or w is None or bt is None:
            return False
        self._ensureInQ2T(w, lids)
        if any(w.settings.getLayer(lid) is None for lid in lids):  # the 3D list hasn't got the new layers yet
            if tries > 0:
                QTimer.singleShot(500, lambda: self.asQgisLayers(key, tries - 1))
            return False
        from . import q2tlayers as Q
        names = []
        for lid in lids:
            L = w.settings.getLayer(lid)
            if not L.properties:
                try:
                    Q.apply(w, lid, Q.default_props(w, L))
                except Exception as e:           # Qgis2threejs fills its own defaults when it builds
                    log(f"3D defaults for {L.name}: {e}")
            bt.setLayerShown(lid, True)
            names.append(L.name)
        self.hook.setOverlayGhost(key, True)
        self.hook.setOverlayVisible(key, True)   # snapping on while the layer is shown
        self.__dict__.setdefault("_ghostOf", {})[key] = lids
        if not getattr(self, "_ghostWatch", False):
            QgsProject.instance().layersWillBeRemoved.connect(self._ghostLayersGone)
            self._ghostWatch = True
        self._fillWfList()
        self.plugin._msg(f"{', '.join(names)}: drawn in 3D as {'QGIS layers' if len(names) > 1 else 'a QGIS layer'} "
                         "in its QGIS group - style it in QGIS, or right-click it in the 3D layer list. QGeo 3D keeps "
                         "a hidden copy to snap to.", Qgis.MessageLevel.Info, 10)
        return True

    def openVectorFile(self, path, tables=None):
        """A GeoPackage, shapefile, MapInfo .tab / .mif or ArcGIS File Geodatabase (a .gdb folder), dropped or
        added from a menu, is opened as it is - it is already a file QGIS
        reads, so nothing is converted and nothing asked. It is read-only until editing is switched on with QGIS's
        pencil (core/lock.py); Save as… copies it if wanted:
        * its point, line and polygon tables become ordinary QGIS layers, in a QGIS group named after the file,
          shown in 3D (block-model points are drawn as blocks, as any block layer);
        * QGeo 3D wireframes in it (TIN / polyhedral tables) are opened from it: editable when it is (or becomes)
          the project's wireframes file, otherwise shown from the file;
        * other TIN / polyhedral tables (shapefile and File Geodatabase MultiPatch included) are shown as
          wireframes, read from the file."""
        from osgeo import ogr
        from ..core.crs import gpkg_crs
        path = path.rstrip("/\\") or path                 # a .gdb folder may come with a trailing separator
        ds = ogr.Open(path)
        if ds is None:
            self.plugin._msg(f"Could not open {os.path.basename(path)}", Qgis.MessageLevel.Warning, 8)
            return
        single = path.lower().endswith((".shp", ".tab", ".mif"))      # one layer a file
        if tables is None and not single and \
                any(r[2] for r in self.gpkgTableRows(path)):     # already open: change which tables are
            ds = None
            return self.gpkgTablesDialog(path)
        solid = (ogr.wkbTIN, ogr.wkbPolyhedralSurface, ogr.wkbTriangle)
        plain, tins, rows = [], [], []
        for i in range(ds.GetLayerCount()):
            L = ds.GetLayerByIndex(i)
            gt = ogr.GT_Flatten(L.GetGeomType())
            if gt == ogr.wkbUnknown:                 # MultiPatch (shapefile, File Geodatabase): look at a feature
                L.ResetReading()
                f0 = L.GetNextFeature()
                g0 = f0.GetGeometryRef() if f0 is not None else None
                if g0 is not None:
                    g0t = ogr.GT_Flatten(g0.GetGeometryType())
                    if g0t in solid:
                        gt = g0t
                    elif g0t == ogr.wkbGeometryCollection and g0.Is3D() and g0.GetGeometryCount() and all(
                            ogr.GT_Flatten(g0.GetGeometryRef(k).GetGeometryType()) in solid + (ogr.wkbPolygon,)
                            for k in range(g0.GetGeometryCount())):
                        gt = ogr.wkbTIN               # a large MultiPatch: strips / fans / triangles
                f0 = g0 = None
                L.ResetReading()
            if gt in solid:
                tins.append((L.GetName(), [L.GetLayerDefn().GetFieldDefn(j).GetName()
                                           for j in range(L.GetLayerDefn().GetFieldCount())]))
                what = "wireframes"
            elif gt != ogr.wkbNone:
                plain.append(L.GetName())
                what = ogr.GeometryTypeToName(L.GetGeomType()).lower()
            else:
                continue
            n = L.GetFeatureCount()
            rows.append((L.GetName(), f"{L.GetName()}  ·  {what}  ·  {n:,} feature{'s' if n != 1 else ''}"))
        ds = None
        if tables is not None:                                       # chosen already (GeoPackage tables…)
            plain = [t for t in plain if t in tables]
            tins = [(n, f) for n, f in tins if n in tables]
        elif len(rows) > 1 and not single:   # like a .tridb: tick the tables to open
            from .pickdialog import pick_items
            sel = pick_items(self, "Open " + ("File Geodatabase" if os.path.isdir(path) else "GeoPackage"),
                             f"<b>{os.path.basename(path)}</b> holds {len(rows)} tables. Tick the ones to open.",
                             [(lab, True, nm) for nm, lab in rows])
            if not sel:
                return
            keep = {rows[i][0] for i in sel}
            plain = [t for t in plain if t in keep]
            tins = [(n, f) for n, f in tins if n in keep]
        norm = lambda x: os.path.normcase(os.path.abspath(x))    # noqa: E731
        base = os.path.splitext(os.path.basename(path))[0]
        lids = []
        if plain:
            prj = QgsProject.instance()
            root = prj.layerTreeRoot()
            group = root.findGroup(base) or root.insertGroup(0, base)
            for t in plain:
                src = path if single else f"{path}|layername={t}"
                ml = QgsVectorLayer(src, t if len(plain) > 1 or t != base else base, "ogr")
                if not ml.isValid():
                    log(f"{path}: table {t} could not be read")
                    continue
                if path.lower().endswith((".tab", ".mif")) and not ml.crs().authid().upper().startswith("EPSG:"):
                    from ..core.crs import layer_epsg_crs
                    c = layer_epsg_crs(path)               # MapInfo's own CRS numbers -> the matching EPSG code
                    if c is not None:
                        ml.setCrs(c)
                prj.addMapLayer(ml, False)
                group.addLayer(ml)
                lids.append(ml.id())
            # (QGeo 3D strings tables stay ordinary QGIS layers: QGeo 3D's tools edit them once their pencil is
            #  on, and QGIS keeps their styling - a layer in QGIS is never taken over as a QGeo 3D-only object)
            if lids:
                QTimer.singleShot(300, lambda: self._showIn3D(lids))
        qgeo_wf = any(n == "wireframes" and "wf_no" in f for n, f in tins)
        others = [n for n, f in tins if not (n == "wireframes" and "wf_no" in f)]
        shown = []
        if qgeo_wf:
            for k, info in list(getattr(self, "imports", {}).items()):     # an earlier read-only import of it
                if k in self.hook.meshes and norm(str(info.get("path") or "")) == norm(path):
                    self.hook.removeMesh(k)
                    self.imports.pop(k, None)
            wf = self.wireframeGpkg()
            if not wf or norm(wf) == norm(path):
                same = self.store.path and norm(self.store.path) == norm(path)
                QgsProject.instance().writeEntry(*self.WF_KEY, "" if same else path)
                self._wfFileLabel()
                for mid in [k for k in self.hook.meshes if str(k).startswith("built")]:
                    self.hook.removeMesh(mid)
                self.showSavedWireframes()
                shown.append("its wireframes (this is now the wireframes file - switch on editing with the pencil "
                             "to change them)")
            else:
                others.insert(0, "wireframes")
        from ..core import mesh as meshio
        for t in others:                                 # read from the file, shown as wireframes, no questions
            try:
                ml = QgsVectorLayer(path if single else f"{path}|layername={t}", t, "ogr")
                if not ml.isValid():
                    continue
                mesh = meshio.read_qgis_layer(ml, self.projectCrs())
                mesh.name = base if t in ("wireframes", base) else f"{base} · {t}"
                res = self.plugin.addMesh(mesh)
                if res:
                    self.registerImport(res[0], "mesh", path, gpkg_crs(path, t) or ml.crs())
                    self.imports[res[0]]["table"] = t
                    shown.append(f"{t} (from the file)")
            except Exception as ex:
                log(f"{path}: {t}: {ex}")
        self._fillWfList()
        what = ([f"{len(lids)} layer(s) in the QGIS group '{base}'"] if lids else []) + shown
        self.plugin._msg(f"{os.path.basename(path)}: " + ("; ".join(what) if what else "nothing to show"),
                         Qgis.MessageLevel.Info if what else Qgis.MessageLevel.Warning, 8)

    def gpkgTableRows(self, path):
        """[(table, label, loaded)] of a GeoPackage's point / line / polygon / TIN tables. Loaded: a QGIS layer reads
        it, a wireframe was opened from it, or it is the project's wireframes table."""
        from osgeo import ogr
        norm = lambda x: os.path.normcase(os.path.abspath(x))    # noqa: E731
        ds = ogr.Open(path)
        if ds is None:
            return []
        meshes = {str(i.get("table")) for k, i in getattr(self, "imports", {}).items()
                  if k in self.hook.meshes and norm(str(i.get("path") or "")) == norm(path)}
        wf = self.wireframeGpkg()
        out = []
        for i in range(ds.GetLayerCount()):
            L = ds.GetLayerByIndex(i)
            gt = ogr.GT_Flatten(L.GetGeomType())
            if gt == ogr.wkbNone:
                continue
            t = L.GetName()
            solid = gt in (ogr.wkbTIN, ogr.wkbPolyhedralSurface, ogr.wkbTriangle)
            what = "wireframes" if solid else ogr.GeometryTypeToName(L.GetGeomType()).lower()
            n = L.GetFeatureCount()
            loaded = bool(self._layersReading(path, t) or t in meshes or
                          (t == "wireframes" and wf and norm(wf) == norm(path)) or
                          (t == "strings" and self.store.path and norm(self.store.path) == norm(path)))
            out.append((t, f"{t}  ·  {what}  ·  {n:,} feature{'s' if n != 1 else ''}", loaded))
        return out

    def gpkgTablesDialog(self, path):
        """Revisit which tables of a GeoPackage are open: ticked = open. Newly ticked tables are opened as they are
        (QGIS layers / wireframes); unticked ones are taken out of QGIS and the 3D view - the file is not changed."""
        from .pickdialog import pick_items
        rows = self.gpkgTableRows(path)
        if not rows:
            self.plugin._msg(f"No tables to open in {os.path.basename(path)}.", Qgis.MessageLevel.Info, 6)
            return
        sel = pick_items(self, "GeoPackage tables",
                         f"<b>{os.path.basename(path)}</b>: ticked tables are open. Tick to open, untick to take "
                         "out of QGIS and the 3D view (the file is not changed).",
                         [(lab, loaded, t) for t, lab, loaded in rows])
        if sel is None:
            return
        want = {rows[i][0] for i in sel}
        add = [t for t, _l, loaded in rows if not loaded and t in want]
        drop = [t for t, _l, loaded in rows if loaded and t not in want]
        norm = lambda x: os.path.normcase(os.path.abspath(x))    # noqa: E731
        kept, editing = [], []
        for t in drop:
            lys = self._layersReading(path, t)
            if any(ly.isEditable() and ly.isModified() for ly in lys if isinstance(ly, QgsVectorLayer)):
                editing.append(t)                        # unsaved edits: left open, not thrown away
                continue
            for ly in lys:
                QgsProject.instance().removeMapLayer(ly.id())
            for k, i in list(getattr(self, "imports", {}).items()):
                if k in self.hook.meshes and norm(str(i.get("path") or "")) == norm(path) and i.get("table") == t:
                    self.hook.removeMesh(k)
                    self.imports.pop(k, None)
            wf = self.wireframeGpkg()
            if t == "wireframes" and wf and norm(wf) == norm(path):
                kept.append(t)
        if add:
            self.openVectorFile(path, tables=add)
        self._fillWfList()
        if editing:
            self.plugin._msg(f"{os.path.basename(path)}: {', '.join(editing)} left open - it has unsaved edits. Save "
                             "or discard them, then untick it again.", Qgis.MessageLevel.Warning, 10)
        elif kept:
            self.plugin._msg(f"{os.path.basename(path)}: its wireframes table stays open - it is the project's "
                             "wireframes file.", Qgis.MessageLevel.Info, 8)
        elif drop and not add:
            self.plugin._msg(f"{os.path.basename(path)}: {', '.join(drop)} taken out (the file is unchanged).",
                             Qgis.MessageLevel.Info, 6)

    @staticmethod
    def gpkgOfLayer(ml):
        """The GeoPackage a QGIS layer reads, or None."""
        try:
            src = ml.source().split("|")[0]
        except Exception:
            return None
        return src if src.lower().endswith(".gpkg") and os.path.exists(src) else None

    def _showIn3D(self, lids, tries=6):
        """New QGIS layers ticked in the open 3D window (once Qgis2threejs has them), with 3D defaults."""
        w = self.hook.window()
        bt = getattr(self.plugin, "blockTree", None)
        if w is None or bt is None:
            return
        lids = [lid for lid in lids if QgsProject.instance().mapLayer(lid) is not None]
        self._ensureInQ2T(w, lids)
        if any(w.settings.getLayer(lid) is None for lid in lids) and tries > 0:
            QTimer.singleShot(500, lambda: self._showIn3D(lids, tries - 1))
            return
        from . import q2tlayers as Q
        for lid in lids:
            L = w.settings.getLayer(lid)
            if L is None:
                continue
            if not L.properties:
                try:
                    Q.apply(w, lid, Q.default_props(w, L))
                except Exception as e:
                    log(f"3D defaults for {L.name}: {e}")
            bt.setLayerShown(lid, True)

    def _ensureInQ2T(self, w, lids):
        """Qgis2threejs reads the project's layers only when its window opens, so layers added while it is open
        (an import, a layer added in QGIS) are missing from the 3D layer list: they are appended - without
        renumbering the layers already drawn - and the list redrawn. True if any was added."""
        cur = list(w.settings.layers())
        if not cur:
            return False
        Layer = type(cur[0])
        added = []
        for lid in lids:
            if w.settings.getLayer(lid) is not None:
                continue
            ml = QgsProject.instance().mapLayer(lid)
            if ml is None:
                continue
            try:
                lyr = Layer.fromQgsMapLayer(ml)
            except Exception as e:
                log(f"3D layer list: {ml.name()}: {e}")
                continue
            if lyr is None or getattr(lyr, "type", None) is None:
                continue                          # a kind of layer Qgis2threejs doesn't draw
            w.settings.addLayer(lyr)
            added.append(lyr)
        if not added:
            return False
        tl = getattr(self.plugin, "treeLayout", None)
        if tl is not None and getattr(tl, "active", False):
            tl.rebuild()                          # arranged like the QGIS Layers panel: into its group
        else:
            for lyr in added:
                w.ui.treeView.addLayer(lyr)
        return True

    def _q2tAddNew(self, lids):
        try:
            w = self.hook.window()
            if w is not None and lids:
                self._ensureInQ2T(w, lids)
        except Exception as e:
            log(f"3D layer list: new layers: {e}")

    def _q2tDropGone(self, ids):
        """Layers being removed from the project leave the open 3D window's list too (Qgis2threejs keeps them
        until its window is reopened). Shown ones are switched off first, while they still exist."""
        try:
            w = self.hook.window()
            if w is None:
                return
            bt = getattr(self.plugin, "blockTree", None)
            for lid in ids:
                lyr = w.settings.getLayer(lid)
                if lyr is None:
                    continue
                if lyr.visible and bt is not None:
                    bt.setLayerShown(lid, False)
                w.settings.removeLayer(lid)
                w.ui.treeView.removeLayer(lid)
        except Exception as e:
            log(f"3D layer list: removed layers: {e}")

    def _ghostLayersGone(self, ids):
        """QGIS layers removed: the hidden snapping copies that stood behind them go too."""
        gone = set(ids)
        for key, lids in list(getattr(self, "_ghostOf", {}).items()):
            if set(lids) <= gone:
                self._ghostOf.pop(key, None)
                if key in self.hook.overlays:
                    self.hook.setOverlay(key, None)

    def appendImportTo(self, key, target=None):
        """Add the tables of an import's GeoPackage(s) to a GeoPackage the user already has; the import's QGIS
        layers then read from there. Tables are named <file>_<table> (_2, _3 ... if the name is taken); nothing
        already in the GeoPackage is replaced, except this import's own tables when it is added again (a reload
        after a CRS change). The GeoPackage added to is never offered for deletion by Remove."""
        import re
        from osgeo import gdal, ogr
        norm = lambda x: os.path.normcase(os.path.abspath(x))    # noqa: E731
        files = [f for f in sorted(getattr(self, "gpkgOf", {}).get(key, ())) if os.path.exists(f)]
        if not files:
            self.plugin._msg("No GeoPackage is recorded for this item in this session.", Qgis.MessageLevel.Info, 6)
            return 0
        if target is None:
            target = self._pickGpkgToAddTo("Add to a GeoPackage")
            if not target:
                return 0
        if is_protected(target):
            self.plugin._msg("That folder is protected - choose another.", Qgis.MessageLevel.Warning, 8)
            return 0
        files = [f for f in files if norm(f) != norm(target)]
        if not files:
            self.plugin._msg("It is already in that GeoPackage.", Qgis.MessageLevel.Info, 6)
            return 0
        added = self.__dict__.setdefault("_addedTo", {})       # (key, target) -> {(file base, table): new name}
        prev = added.get((key, norm(target)), {})
        taken = set()
        if os.path.exists(target):
            ds = ogr.Open(target)
            if ds is None:
                self.plugin._msg(f"{target} can't be opened as a GeoPackage.", Qgis.MessageLevel.Warning, 8)
                return 0
            taken = {ds.GetLayerByIndex(i).GetName() for i in range(ds.GetLayerCount())}
            ds = None
        taken -= set(prev.values())                             # its own earlier copies are replaced
        plan, mine = {}, {}
        for f in files:
            ds = ogr.Open(f)
            if ds is None:
                continue
            base = re.sub(r"[^A-Za-z0-9_]+", "_", os.path.splitext(os.path.basename(f))[0]).strip("_") or "import"
            m = {}
            for i in range(ds.GetLayerCount()):
                t = ds.GetLayerByIndex(i).GetName()
                new = prev.get((base, t))
                if new is None:
                    new, n = f"{base}_{t}", 2
                    while new in taken:
                        new, n = f"{base}_{t}_{n}", n + 1
                taken.add(new)
                m[t] = new
                mine[(base, t)] = new
            ds = None
            plan[f] = m
        self.plugin.busy.start("Adding to the GeoPackage")
        try:
            for f, m in plan.items():
                for t, new in m.items():
                    opts = gdal.VectorTranslateOptions(format="GPKG", layers=[t], layerName=new,
                                                       accessMode="overwrite" if os.path.exists(target) else None)
                    out = gdal.VectorTranslate(target, f, options=opts)
                    if out is None:
                        raise IOError(gdal.GetLastErrorMsg() or f"could not copy {t}")
                    out = None
        except Exception as e:
            self.plugin._msg(f"Could not add to {os.path.basename(target)}: {e}", Qgis.MessageLevel.Critical, 10)
            return 0
        finally:
            self.plugin.busy.stop(sys.exc_info()[0] is None)
        added[(key, norm(target))] = mine
        moved = 0
        for lyr in QgsProject.instance().mapLayers().values():   # the import's QGIS layers follow
            if lyr.providerType() != "ogr":
                continue
            parts = lyr.source().split("|")
            f = next((f for f in plan if norm(f) == norm(parts[0])), None)
            if f is None:
                continue
            m, names = plan[f], list(plan[f])
            for i, part in enumerate(parts[1:], 1):
                low = part.lower()
                if low.startswith("layername="):
                    parts[i] = "layername=" + m.get(part.split("=", 1)[1], part.split("=", 1)[1])
                    break
                if low.startswith("layerid="):
                    try:
                        parts[i] = "layername=" + m[names[int(part.split("=", 1)[1])]]
                    except (ValueError, IndexError, KeyError):
                        pass
                    break
            else:
                parts.append("layername=" + m[names[0]])
            parts[0] = target
            lyr.setDataSource("|".join(parts), lyr.name(), "ogr")
            moved += 1
        self._lastSaveDir = os.path.dirname(target)
        n = sum(len(m) for m in plan.values())
        self.plugin._msg(f"{n} table(s) added to {target}" + (f" - {moved} QGIS layer(s) now read from there" if moved
                         else "") + ". Nothing already in it was replaced.", Qgis.MessageLevel.Success, 12)
        self._fillWfList()
        self.asQgisLayers(key)
        return n

    @property
    def hostedWf(self):
        """Wireframes kept as QGIS layers (gui/hostedwf.py)."""
        h = self.__dict__.get("_hostedWf")
        if h is None:
            from .hostedwf import HostedWireframes
            h = self._hostedWf = HostedWireframes(self)
        return h

    @property
    def hostedPc(self):
        """QGIS point cloud layers drawn in 3D (gui/hostedpc.py)."""
        h = self.__dict__.get("_hostedPc")
        if h is None:
            from .hostedpc import HostedClouds
            h = self._hostedPc = HostedClouds(self)
        return h

    def saveWireframe(self, mid, check=True, quiet=False):
        """Menu ▸ Save: write a saved wireframe as it is now to its GeoPackage, then check it."""
        from ..core import editing as E
        m = self.hook.meshes.get(mid)
        if m is not None and str(mid).startswith("qwf:"):     # kept as a QGIS layer: its edits saved, as in QGIS
            from . import hostedwf
            ok = self.hostedWf.save(mid, m)
            ml = QgsProject.instance().mapLayer(hostedwf.parse(mid)[0])
            if ok and ml is not None and ml.isModified():
                self._savingHosted = True
                try:
                    ok = ml.commitChanges(False)                # Save Layer Edits (editing stays on)
                finally:
                    QTimer.singleShot(800, lambda: setattr(self, "_savingHosted", False))
                if not ok:
                    self.plugin._msg(f"{ml.name()}: not saved - {'; '.join(ml.commitErrors())}",
                                     Qgis.MessageLevel.Warning, 10)
            if ok:
                getattr(self, "_editedWfs", set()).discard(mid)
                if not quiet:
                    self.plugin._msg(f"{m.name} saved", Qgis.MessageLevel.Success, 5)
            return ok
        path = self.wireframeGpkg()
        if m is None or not str(mid).startswith("built") or not path:
            return False
        if is_protected(path):
            self.plugin._msg(f"{os.path.dirname(path)} is a protected folder - not saved.", Qgis.MessageLevel.Warning, 8)
            return False
        try:
            ok = E.update_saved_wireframe(path, int(str(mid)[5:]), m,
                                          self.store.layer.crs() if self.store.layer is not None else None)
        except Exception as e:
            self.plugin._msg(f"{m.name}: not saved - {e}", Qgis.MessageLevel.Critical, 10)
            return False
        if not ok:
            self.plugin._msg(f"{m.name}: not found in {os.path.basename(path)} - not saved.", Qgis.MessageLevel.Warning, 8)
            return False
        getattr(self, "_editedWfs", set()).discard(mid)
        if not quiet:
            self.plugin._msg(f"{m.name} saved in {path}", Qgis.MessageLevel.Success, 5)
        return True

    def saveStrings(self, nos=None):
        """Menu ▸ Save on a string, a string layer or the strings file (nos None = all): changes still pending
        in QGIS (the strings layer open for editing there) are written to the GeoPackage, then the strings are
        checked. (QGeo 3D's own edits are written as they are made.)"""
        from qgis.PyQt.QtWidgets import QMessageBox
        import numpy as np
        lyr, path = getattr(self.store, "layer", None), self.store.path
        if lyr is None or not path:
            self.plugin._msg("No strings file is open.", Qgis.MessageLevel.Info, 5)
            return False
        if is_protected(path):
            self.plugin._msg(f"{os.path.dirname(path)} is a protected folder - not saved.", Qgis.MessageLevel.Warning, 8)
            return False
        norm = lambda x: os.path.normcase(os.path.abspath(x))    # noqa: E731
        users = [lyr] + [ly for ly in QgsProject.instance().mapLayers().values()
                         if ly is not lyr and ly.providerType() == "ogr" and
                         norm(ly.source().split("|")[0]) == norm(path) and "layername=strings" in ly.source().lower()]
        committed, failed = 0, []
        for ly in users:
            try:
                if ly.isEditable() and ly.isModified():
                    try:
                        ok = ly.commitChanges(False)             # keep editing on, as it was
                    except TypeError:                              # older QGIS: no stopEditing argument
                        ok = ly.commitChanges()
                        if ok:
                            ly.startEditing()
                    if ok:
                        committed += 1
                    else:
                        failed.append(f"{ly.name()}: " + "; ".join(ly.commitErrors()[:3]))
            except RuntimeError:
                continue
        if failed:
            QMessageBox.warning(self, "Save strings", "Not all changes could be written:\n\n" + "\n".join(failed))
        want = None if nos is None else set(nos)
        n, issues = 0, []
        for f in lyr.getFeatures():
            no = f["string_no"]
            if want is not None and no not in want:
                continue
            n += 1
            g = f.geometry()
            pts = np.array([[v.x(), v.y(), v.z() if v.is3D() and v.z() == v.z() else 0.0] for v in g.vertices()]) \
                if g is not None and not g.isEmpty() else np.zeros((0, 3))
            closed = len(pts) > 3 and np.linalg.norm(pts[0] - pts[-1]) < 1e-3
            if len(pts) < 2:
                issues.append(f"String {no}: {len(pts)} point(s) - a string needs at least 2")
                continue
            body = pts[:-1] if closed else pts
            rep_n = int((np.linalg.norm(np.diff(body, axis=0), axis=1) < 1e-6).sum()) if len(body) > 1 else 0
            if rep_n:
                issues.append(f"String {no}: {rep_n} repeated point(s) (the same point twice in a row)")
            if closed and len(body) < 3:
                issues.append(f"String {no}: a closed outline with only {len(body)} distinct point(s)")
        what = (f"{n} string{'s' if n != 1 else ''}") + f" in {os.path.basename(path)}"
        head = f"Saved: {what}" + (f" ({committed} layer(s) with pending QGIS edits written)" if committed else "")
        if issues:
            QMessageBox.warning(self, "Strings check", head + ".\n\nCheck:\n" + "\n".join(f"  • {i}" for i in issues[:20])
                                + (f"\n  … and {len(issues) - 20} more" if len(issues) > 20 else ""))
        else:
            self.plugin._msg(head + " - check passed.", Qgis.MessageLevel.Success, 6)
        return True

    def _saveSelection(self, nos, mids):
        if nos:
            self.saveStrings(nos)
        for k in mids:
            self.saveWireframe(k, check=False, quiet=True)

    def saveGpkgFile(self, path):
        """Menu ▸ Save on a GeoPackage row: its strings and the wireframes saved in it."""
        norm = lambda x: os.path.normcase(os.path.abspath(x))    # noqa: E731
        did = False
        if self.store.path and norm(self.store.path) == norm(path) and self.store.layer is not None:
            self.saveStrings(None)
            did = True
        wfp = self.wireframeGpkg()
        if wfp and norm(wfp) == norm(path):
            mids = [k for k in self.hook.meshes if str(k).startswith("built")]
            saved = [k for k in mids if self.saveWireframe(k, check=False, quiet=True)]
            if saved:
                self.plugin._msg(f"{len(saved)} wireframe(s) saved in {path}", Qgis.MessageLevel.Success, 5)
            did = did or bool(mids)
        if not did:
            self.plugin._msg(f"Nothing of {os.path.basename(path)} is open to save.", Qgis.MessageLevel.Info, 5)
        return did

    def meshesToGpkg(self, mids, path=None):
        """Imported wireframes (read-only) saved in a GeoPackage the user chooses, which becomes the wireframes
        file; they come back as saved wireframes (editable), the imported copies are taken out of the view."""
        import copy
        from ..core.crs import gpkg_crs, transform_xyz
        mids = [m for m in mids if m in self.hook.meshes and not str(m).startswith(("built", "manual", "linking"))]
        if not mids:
            return 0
        if path is None:
            info = getattr(self, "imports", {}).get(mids[0]) or {}
            folder = self._defaultSaveDir(info.get("path"))      # Import settings ▸ Default location
            base = os.path.splitext(os.path.basename(str(info.get("path") or "wireframes")))[0]
            start = os.path.join(folder, f"{base}_wireframes.gpkg")
            path = self._pickSave("Save as an editable wireframes GeoPackage", start, keep=True)
            if not path:
                return 0
        if not path.lower().endswith(".gpkg"):
            path += ".gpkg"
        if is_protected(path):
            self.plugin._msg("That folder is protected - choose another.", Qgis.MessageLevel.Warning, 8)
            return 0
        prj = self.projectCrs()
        try:
            existed = os.path.exists(path)
            dst = (gpkg_crs(path, "wireframes") if existed else None) or prj
            n, saved = 0, []
            for mid in mids:
                mesh = self.hook.meshes[mid]
                disk = copy.copy(mesh)
                disk.vertices = transform_xyz(mesh.vertices, prj, dst)
                saved.append(save_wireframe(path, disk, mesh.name, (), None, mesh.stats(), crs=dst))
                n += 1
        except Exception as e:
            self.plugin._msg(f"Could not save the wireframe: {e}", Qgis.MessageLevel.Critical, 10)
            return 0
        same = self.store.path and os.path.normcase(os.path.abspath(self.store.path)) == \
            os.path.normcase(os.path.abspath(path))
        QgsProject.instance().writeEntry(*self.WF_KEY, "" if same else path)
        self._wfFileLabel()
        for mid in mids:                                  # the read-only copies
            self.hook.removeMesh(mid)
            getattr(self, "imports", {}).pop(mid, None)
        for mid in [k for k in self.hook.meshes if str(k).startswith("built")]:
            self.hook.removeMesh(mid)
        self.showSavedWireframes()
        self._gpkgNote(path, existed, "wireframes")
        self._fillWfList()
        self._fillStringList()
        self.plugin._msg(f"{n} wireframe(s) saved in {path} - now editable, and kept with the project.",
                         Qgis.MessageLevel.Success, 12)
        return n

    def overlayToStrings(self, key, path=None):
        """Imported Micromine / Surpac strings (read-only) saved in a GeoPackage the user chooses, which becomes
        the strings file: the strings go in as a string layer named after the import (added to what the file
        already holds). The import itself is left as it is, hidden in 3D so the lines aren't drawn twice."""
        from ..core.crs import open_gpkg_layer, transform_xyz
        name = str(key).split(":", 1)[1]
        mine = {os.path.normcase(os.path.abspath(p)) for p in getattr(self, "gpkgOf", {}).get(key, ())}
        src = next((p for p in sorted(getattr(self, "gpkgOf", {}).get(key, ())) if os.path.exists(p)), None)
        lyr = open_gpkg_layer(src, "strings", name) if src else None
        if lyr is None or not lyr.isValid():
            self.plugin._msg(f"{name}: the strings written when it was imported can't be found - add the file again, "
                             "then Save as editable GeoPackage.", Qgis.MessageLevel.Warning, 10)
            return 0
        prj = self.projectCrs()
        polys = []
        for f in lyr.getFeatures():
            g = f.geometry()
            if g is None or g.isEmpty():
                continue
            for part in g.constParts():
                pts = [[v.x(), v.y(), v.z() if v.is3D() and v.z() == v.z() else 0.0] for v in part.vertices()]
                if len(pts) >= 2:
                    polys.append(transform_xyz(pts, lyr.crs(), prj))
        if not polys:
            self.plugin._msg(f"{name}: no strings to save.", Qgis.MessageLevel.Info, 6)
            return 0
        if path is None:
            info = getattr(self, "imports", {}).get(key) or {}
            folder = self._defaultSaveDir(info.get("path"))      # Import settings ▸ Default location
            start = os.path.join(folder, f"{name}_strings.gpkg")
            path = self._pickSave(f"Save '{name}' as an editable strings GeoPackage", start, keep=True)
            if not path:
                return 0
        if not path.lower().endswith(".gpkg"):
            path += ".gpkg"
        if is_protected(path):
            self.plugin._msg("That folder is protected - choose another.", Qgis.MessageLevel.Warning, 8)
            return 0
        if os.path.normcase(os.path.abspath(path)) in mine:
            self.plugin._msg("That file is the read-only copy made by the import - choose another name.",
                             Qgis.MessageLevel.Warning, 10)
            return 0
        try:
            if self.store.layer is None or os.path.normcase(os.path.abspath(self.store.path)) != \
                    os.path.normcase(os.path.abspath(path)):
                existed = os.path.exists(path)
                self.store.open(path, self.canvas.mapSettings().destinationCrs())
                self.lblGpkg.setText(path)
                self._gpkgNote(path, existed, "strings")
                self.showSavedWireframes()
            store = self.store
            store.blockSignals(True)
            try:
                for pts in polys:
                    store.add([tuple(p) for p in pts], name="", layer=name)
            finally:
                store.blockSignals(False)
        except Exception as e:
            self.plugin._msg(f"Could not save the strings: {e}", Qgis.MessageLevel.Critical, 10)
            return 0
        self.setObjectShown("overlay", key, False)
        self.setActiveLayer(name)
        self.refreshStrings()
        self._fillWfList()
        self.plugin._msg(f"{len(polys)} string(s) from {name} saved in {path} (string layer '{name}') - they can now "
                         "be selected and edited. The read-only import is hidden.", Qgis.MessageLevel.Success, 12)
        return len(polys)

    # ------------------------------------------------------------ 3D objects as QGIS layers
    def _layersReading(self, path, table=None):
        """QGIS layers in the project that read a file (and table)."""
        norm = lambda x: os.path.normcase(os.path.abspath(x)).replace("\\", "/")    # noqa: E731
        want = norm(path)
        out = []
        for ly in QgsProject.instance().mapLayers().values():
            parts = ly.source().split("|")
            if norm(parts[0]) != want:
                continue
            name = next((q.split("=", 1)[1] for q in parts[1:] if q.lower().startswith("layername=")), None)
            if table is None or name is None or name == table:
                out.append(ly)
        return out

    def _importTables(self, key):
        """[(file, table, geometry)] of the point / line / polygon tables an import wrote (TIN tables left out)."""
        from osgeo import ogr
        from ..core import readonly
        out = []
        for f in sorted(getattr(self, "gpkgOf", {}).get(key, ())):
            if not (os.path.exists(f) or readonly.is_ro(f)):
                continue
            ds = ogr.Open(f)
            if ds is None:
                continue
            for i in range(ds.GetLayerCount()):
                lyr = ds.GetLayer(i)
                gt = ogr.GT_Flatten(lyr.GetGeomType())
                if gt in (ogr.wkbPoint, ogr.wkbMultiPoint, ogr.wkbLineString, ogr.wkbMultiLineString,
                          ogr.wkbPolygon, ogr.wkbMultiPolygon):
                    out.append((f, lyr.GetName(), gt))
            ds = None
        return out

    def qgisLoadState(self, kind, key):
        """(can load, tooltip) for an object's Load into QGIS."""
        try:
            if kind == "mesh" and key in self.hook.blockModels:
                return True, "The block centres as a point layer (GeoPackage), in a QGIS group of the model's name"
            if kind == "mesh" and key in self.hook.meshes:
                from .hostedwf import PREFIX
                if str(key).startswith(PREFIX):
                    return False, "Already a QGIS layer"
                if str(key).startswith(("built", "manual", "linking")):
                    return self._ownWfState()
                return True, ("Moves the wireframe into QGIS: saved in a GeoPackage you choose (its own folder "
                              "offered first) and added as a QGIS layer, drawn in 3D and ticked on and off from its "
                              "row in the 3D layer list. The copy in QGeo 3D objects is taken out")
            if kind == "overlay" and key == "planned":
                pl = getattr(self, "planner", None)
                if pl is None or not pl.path or not pl._hasTable(pl.path):
                    return False, "Not saved yet - plan a hole first"
                if pl._readers():
                    return False, "Already in QGIS: the planned_holes table of " + pl.path
                return True, ("The planned holes table as a QGIS line layer (nothing is copied): edit it there, or "
                              "with its pencil on change the holes with the string edit tools - the holes follow")
            if (kind == "overlay" and key == "strings") or kind == "strings":
                if not self.store.path:
                    return False, "No strings file yet"
                if self._layersReading(self.store.path, "strings"):
                    return False, "Already in QGIS: " + self.store.path
                return True, "The strings GeoPackage as a QGIS line layer: " + self.store.path
            if kind != "overlay":
                return False, "Not available for this item"
            if str(key).startswith("drill:"):
                return (False, "Already in QGIS (its interval layer)") if QgsProject.instance().mapLayer(key[6:]) \
                    else (False, "Its QGIS layer was removed - add the drillholes again")
            if str(key).startswith("cloud:"):
                path = self.itemPath(kind, key)
                if path and self._layersReading(path):
                    return False, "Already in QGIS: " + path
                return (True, "The point cloud file as a QGIS point cloud layer: " + path) if path else \
                    (False, "Not from a file")
            if self._importLayerIds(key):
                return False, "Already in QGIS (the layers reading its GeoPackage)"
            if self._importTables(key):
                return True, ("The tables this import wrote (GeoPackage) as QGIS layers, in a group of its name; "
                              "it is then drawn in 3D as those layers")
            return False, "Nothing QGIS can read was written for this item"
        except Exception as e:
            return False, f"Not available: {e}"

    def loadIntoQgis(self, kind, key):
        """A QGeo 3D object as a QGIS layer: wireframes (PolygonZ), block centres, imported strings / points /
        drillholes (their GeoPackages), point cloud files and the strings file."""
        try:
            if kind == "mesh" and key in self.hook.blockModels:
                bm = self.hook.blockModels[key]
                self._bmToQgis(bm)
                self.plugin._msg(f"{bm.name}: block centres added to QGIS (group 'Block model: {bm.name}', off "
                                 "until ticked).", Qgis.MessageLevel.Success, 8)
                return
            if kind == "mesh" and str(key).startswith(("built", "manual", "linking")):
                return self._ownWfToQgis()
            if kind == "mesh" and key in self.hook.meshes:
                return self._meshToQgis(key)
            if kind == "overlay" and key == "planned":
                return self.planner.loadIntoQgis()
            if (kind == "overlay" and key == "strings") or kind == "strings":
                from ..core.crs import open_gpkg_layer
                lyr = open_gpkg_layer(self.store.path, "strings", "QGeo 3D strings")
                res = self._addToQgisGroup([lyr], "From QGeo 3D", key, hide3d=True)
                QTimer.singleShot(0, self._pushStrings)     # drawn with its QGIS style now (and style changes follow)
                return res
            if str(key).startswith("cloud:"):
                from qgis.core import QgsPointCloudLayer
                path = self.itemPath(kind, key)
                lyr = QgsPointCloudLayer(path, os.path.splitext(os.path.basename(path))[0], "pdal")
                return self._addToQgisGroup([lyr], "From QGeo 3D", key, hide3d=True)
            from ..core.crs import open_gpkg_layer
            name = str(key).split(":", 1)[-1]
            lyrs = [open_gpkg_layer(f, t, t if t.lower() != name.lower() else name)
                    for f, t, _g in self._importTables(key)]
            if self._addToQgisGroup(lyrs, name, key):
                QTimer.singleShot(0, lambda: self.asQgisLayers(key))
        except Exception as e:
            self.plugin._msg(f"Could not load into QGIS: {e}", Qgis.MessageLevel.Critical, 10)

    def _addToQgisGroup(self, lyrs, group, key, hide3d=False, note=None):
        lyrs = [ly for ly in lyrs if ly is not None and ly.isValid()]
        if not lyrs:
            self.plugin._msg("Could not open it as a QGIS layer.", Qgis.MessageLevel.Warning, 8)
            return False
        prj = QgsProject.instance()
        root = prj.layerTreeRoot()
        grp = root.findGroup(group) or root.insertGroup(0, group)
        for ly in lyrs:
            prj.addMapLayer(ly, False)
            grp.addLayer(ly)
        if hide3d:
            self._keepOutOf3D([ly.id() for ly in lyrs])
        from ..core import readonly
        if note is None:
            tmp = any(readonly.is_ro(ly.source().split("|")[0]) or self._isTemporary(ly.source().split("|")[0])
                      for ly in lyrs if ly.providerType() == "ogr")
            note = " Its GeoPackage is temporary - right-click it ▸ Save as GeoPackage… to keep it." if tmp else ""
        self.plugin._msg(f"{', '.join(ly.name() for ly in lyrs)}: added to QGIS (group '{group}').{note}",
                         Qgis.MessageLevel.Success, 10)
        return True

    def _keepOutOf3D(self, lids, tries=6):
        """New QGIS layers that copy what QGeo 3D already draws: left unticked in the 3D layer list."""
        bt = getattr(self.plugin, "blockTree", None)
        w = self.hook.window()
        if bt is None or w is None:
            return
        left = [lid for lid in lids if w.settings.getLayer(lid) is None]
        for lid in lids:
            if lid not in left:
                with contextlib.suppress(Exception):
                    bt.setLayerShown(lid, False)
        if left and tries > 0:
            QTimer.singleShot(500, lambda: self._keepOutOf3D(left, tries - 1))

    def _ownWfState(self):
        """(can load, tooltip) for the saved (editable) wireframes' table."""
        from ..core.strings import WF_LAYER
        wfp = self.wireframeGpkg()
        if not wfp or not os.path.exists(wfp):
            return False, "Not saved yet - Save first"
        if self._layersReading(wfp, WF_LAYER):
            return False, "Already in QGIS: the wireframes table of " + wfp
        return True, (f"Adds the wireframes table of {os.path.basename(wfp)} to QGIS as a layer (nothing is copied). "
                      "Its saved wireframes are then switched from that layer's row - and with Link to QGIS, from "
                      "the QGIS Layers panel")

    def _ownWfToQgis(self):
        """The saved (editable) wireframes' own table added to QGIS: the same wireframes, not a copy - the layer's
        row shows / hides them (hostedwf: QGeo 3D's own table is drawn by its saved wireframes, never twice)."""
        from ..core.crs import open_gpkg_layer
        from ..core.strings import WF_LAYER
        from .hostedwf import PROP_IN3D
        can, tip = self._ownWfState()
        if not can:
            self.plugin._msg(tip, Qgis.MessageLevel.Info, 6)
            return None
        wfp = self.wireframeGpkg()
        name = f"{os.path.splitext(os.path.basename(wfp))[0]} - wireframes"
        ql = open_gpkg_layer(wfp, WF_LAYER, name)
        if ql is None or not ql.isValid():
            self.plugin._msg(f"QGIS could not open the wireframes table of {wfp}.", Qgis.MessageLevel.Warning, 8)
            return None
        shown = any(k not in self.hook.hiddenMeshes for k in self.hook.meshes
                    if str(k).startswith(("built", "manual", "linking")))
        ql.setCustomProperty(PROP_IN3D, "1" if shown else "0")
        try:                                   # each saved wireframe's look carried into the QGIS style
            from .hostedwf import style_from_looks
            looks = {}
            if "wf_no" in ql.fields().names():
                for f in ql.getFeatures():
                    n = f["wf_no"]
                    mid = f"built{n}"
                    if n is None or n in looks:
                        continue
                    st = dict(self.hook.meshStyle(mid) or {}) if mid in self.hook.meshes else {}
                    m = self.hook.meshes.get(mid)
                    st["name"] = m.name if m is not None else (f["name"] if "name" in ql.fields().names() else n)
                    looks[n] = st
                style_from_looks(ql, "wf_no", looks)
        except Exception as e:
            log(f"Wireframes style to QGIS: {e}")
        self._addToQgisGroup([ql], "From QGeo 3D", ql.id(),
                             note=" Its saved wireframes are switched from this layer's row in the 3D layer list.")
        node = QgsProject.instance().layerTreeRoot().findLayer(ql.id())
        if node is not None:
            node.setItemVisibilityChecked(shown)
        try:                                   # from now on QGeo 3D reads them from the QGIS layer: its own copies go
            import json
            from .hostedwf import PROP_HIDDEN
            hid = [f.id() for f in ql.getFeatures() if "wf_no" in ql.fields().names() and
                   f"built{f['wf_no']}" in self.hook.hiddenMeshes]
            ql.setCustomProperty(PROP_HIDDEN, json.dumps(hid))
            if self.wfTarget() and str(self.wfTarget()).startswith("built"):
                self._setActiveWf(None)
            for mid in [k for k in self.hook.meshes if str(k).startswith("built")]:
                self.hook.removeMesh(mid)
            self.hostedWf.show(ql, shown)       # drawn from the layer now (its 3D-list row ticks a moment later)
        except Exception as e:
            log(f"Saved wireframes to the QGIS layer: {e}")
        self._showHostedSoon(ql.id(), shown)
        self._fillWfList()
        return wfp

    def _meshToQgis(self, key):
        """A wireframe moved into QGIS: written as a TIN Z table to a GeoPackage the user picks (the original's
        folder offered first; an existing GeoPackage is added to), added to QGIS as a wireframe layer - which
        QGeo 3D draws, ticked on and off from its row in the 3D layer list like the wireframe it replaces - and the
        QGeo 3D copy taken out, so it isn't there twice."""
        import struct
        from osgeo import ogr, osr
        from ..core.crs import open_gpkg_layer
        from .hostedwf import PROP_IN3D
        mesh = self.hook.meshes[key]
        safe = self._safeName(mesh.name)
        src = str(self.itemPath("mesh", key) or "").split("|")[0]
        from ..core import readonly
        folder = self._defaultSaveDir(src if src and not readonly.is_ro(src) else None)
        out = self._pickSave(f"Load {mesh.name} into QGIS - save it in a GeoPackage",
                             os.path.join(folder, f"{safe}_wireframe.gpkg"), keep=True)
        if not out:
            return None
        v, t = np.asarray(mesh.vertices, float), np.asarray(mesh.triangles, np.int64)
        n = len(t)
        # WKB, built at once: TIN Z of n triangles (each one closed 4-point ring)
        tri = np.zeros(n, dtype=np.dtype([("bo", "u1"), ("ty", "<u4"), ("nr", "<u4"), ("np", "<u4"),
                                          ("xyz", "<f8", (4, 3))]))
        tri["bo"], tri["ty"], tri["nr"], tri["np"] = 1, 1017, 1, 4
        tri["xyz"][:, :3] = v[t]
        tri["xyz"][:, 3] = v[t[:, 0]]
        wkb = struct.pack("<BII", 1, 1016, n) + tri.tobytes()
        srs = osr.SpatialReference()
        srs.ImportFromWkt(self.projectCrs().toWkt())
        existed = os.path.exists(out)
        try:
            ds = ogr.Open(out, 1) if existed else ogr.GetDriverByName("GPKG").CreateDataSource(out)
            if ds is None:
                raise RuntimeError(f"can't write {out}")
            have = {ds.GetLayer(i).GetName().lower() for i in range(ds.GetLayerCount())}
            table, i = safe, 2
            while table.lower() in have:
                table, i = f"{safe}_{i}", i + 1
            lyr = ds.CreateLayer(table, srs, ogr.wkbTINZ)
            st = mesh.stats()
            for fn, ft in (("name", ogr.OFTString), ("triangles", ogr.OFTInteger), ("closed", ogr.OFTInteger),
                           ("area", ogr.OFTReal), ("volume", ogr.OFTReal), ("source", ogr.OFTString)):
                lyr.CreateField(ogr.FieldDefn(fn, ft))
            f = ogr.Feature(lyr.GetLayerDefn())
            f.SetField("name", mesh.name)
            f.SetField("triangles", n)
            f.SetField("closed", int(bool(st.get("closed"))))
            f.SetField("area", float(st.get("area") or 0.0))
            if st.get("volume") is not None:
                f.SetField("volume", float(st["volume"]))
            f.SetField("source", src)
            f.SetGeometry(ogr.CreateGeometryFromWkb(wkb))
            if lyr.CreateFeature(f) != 0:
                raise RuntimeError("the triangles could not be written")
            f = lyr = ds = None
        except Exception as e:
            self.plugin._msg(f"Could not save {mesh.name}: {e}", Qgis.MessageLevel.Critical, 10)
            return None
        ql = open_gpkg_layer(out, table, mesh.name)
        if ql is None or not ql.isValid():
            self.plugin._msg(f"{mesh.name}: written to {out}, but QGIS could not open it.", Qgis.MessageLevel.Warning, 10)
            return None
        style = self.hook.meshStyle(key) or {}
        shown = key not in self.hook.hiddenMeshes
        col = style.get("color")
        if col:
            from qgis.core import QgsFillSymbol
            sym = QgsFillSymbol.createSimple({"color": col, "outline_color": col, "outline_width": "0.1"})
            ql.renderer().setSymbol(sym)
        op = style.get("opacity")
        if op is not None:
            ql.setOpacity(float(op))
        if style.get("edges") is not None:
            import json
            from .hostedwf import PROP_EDGES
            ql.setCustomProperty(PROP_EDGES, json.dumps({"*": bool(style["edges"])}))
        ql.setCustomProperty(PROP_IN3D, "1" if shown else "0")
        # the QGeo 3D copy goes: the QGIS layer is the wireframe now (and what the project keeps)
        self.hook.removeMesh(key)
        getattr(self, "imports", {}).pop(key, None)
        self.__dict__.setdefault("_wfQgis", {}).pop(key, None)
        note = f" Saved in {out}" + (" (added to it)." if existed else ".") + " Its 3D view is ticked on and off " \
            "from its row in the 3D layer list."
        self._addToQgisGroup([ql], "From QGeo 3D", ql.id(), note=note)
        node = QgsProject.instance().layerTreeRoot().findLayer(ql.id())
        if node is not None:                     # hidden in 3D: unticked in QGIS too (the two can be linked)
            node.setItemVisibilityChecked(shown)
        self._showHostedSoon(ql.id(), shown)
        self._fillWfList()
        return out

    def _showHostedSoon(self, lid, on, tries=10):
        """A new wireframe layer ticked (or not) in the 3D layer list, once the list has its row."""
        bt = getattr(self.plugin, "blockTree", None)
        if bt is None or QgsProject.instance().mapLayer(lid) is None:
            return
        if bt.tv.itemFromLayerId(lid) is None:
            if tries > 0:
                QTimer.singleShot(500, lambda: self._showHostedSoon(lid, on, tries - 1))
            return
        bt.setLayerShown(lid, on)

    def layerExtras(self, m, lid):
        """QGeo 3D's own entries for a QGIS layer drawn in 3D, added to its menu."""
        if not getattr(self, "_singleList", False) and any(x == lid for _t, x in self._dhLayerCandidates()):
            m.addAction("Drillhole styles and labels…", lambda: self.styleDrillLayer(lid))
        if self._isPolyZ(lid):
            a = m.addAction("Draw with QGeo 3D (as a wireframe)", lambda: self.drawPolyLayerWithQGeo(lid))
            a.setToolTip("Plates and other polygons with Z drawn by QGeo 3D as a wireframe; its copy in the 3D "
                         "layer list is hidden")
        ml = QgsProject.instance().mapLayer(lid)
        if isinstance(ml, QgsVectorLayer) and ml.geometryType() in (Qgis.GeometryType.Point, Qgis.GeometryType.Line,
                                                                   Qgis.GeometryType.Polygon):
            from . import saveheights
            a = m.addAction("Save RL from a surface…", lambda: saveheights.open_dialog(self, lid))
            a.setToolTip("Write the heights this layer is draped on (a DEM or a wireframe) to an RL field and the "
                         "geometry's Z - into the layer, or a new GeoPackage")
        gp = self.gpkgOfLayer(QgsProject.instance().mapLayer(lid))
        if gp:
            a = m.addAction("GeoPackage tables…", lambda: self.gpkgTablesDialog(gp))
            a.setToolTip(f"Choose which tables of {os.path.basename(gp)} are open")
        path = self.itemPath("q2t", lid)
        a = m.addAction("Open path", lambda: self.revealPath(path))
        a.setEnabled(bool(path))
        a.setToolTip(path or "Not from a file")

    def _pickMeshColour(self, mid):
        from qgis.PyQt.QtGui import QColor
        from qgis.PyQt.QtWidgets import QColorDialog
        c = QColorDialog.getColor(QColor(self.hook.meshStyle(mid).get("color") or "#d9a441"), self, "Wireframe colour")
        if c.isValid():
            self.hook.setMeshStyle(mid, color=c.name())

    def itemPath(self, kind, key):
        """The file an item in the 3D view came from (or is saved in); '' if none."""
        try:
            if (kind == "overlay" and key == "strings") or kind == "strings":
                return self.store.path or ""
            if kind == "overlay" and key == "planned":
                return getattr(getattr(self, "planner", None), "path", None) or ""
            if kind == "mesh" and str(key).startswith("built"):
                return self.wireframeGpkg() or ""
            imp = getattr(self, "imports", {}).get(key)
            if imp and imp.get("path"):
                return str(imp["path"])
            lid = key if kind == "q2t" else (key[6:] if kind == "overlay" and str(key).startswith("drill:") else None)
            if lid:
                lyr = QgsProject.instance().mapLayer(lid)
                if lyr is not None:
                    from qgis.core import QgsProviderRegistry
                    parts = QgsProviderRegistry.instance().decodeUri(lyr.providerType(), lyr.source())
                    return parts.get("path") or lyr.source().split("|")[0]
            if kind == "mesh":
                obj = self.hook.meshes.get(key) or self.hook.blockModels.get(key)
                src = getattr(obj, "source", "") or getattr(obj, "path", "")
                if src:
                    return str(src)
        except Exception as e:
            log(f"Path of {kind} {key}: {e}")
        return ""

    def revealPath(self, path):
        """Show a file in Explorer (selected), or open a folder."""
        import sys
        from qgis.PyQt.QtCore import QProcess, QUrl
        from qgis.PyQt.QtGui import QDesktopServices
        p = str(path or "").split("|")[0].strip()
        if p.lower().startswith("file:///"):
            p = p[8:]
        if not p or not os.path.exists(p):
            self.plugin._msg(f"Not found: {p or 'no path'}", Qgis.MessageLevel.Warning, 6)
            return
        p = os.path.normpath(p)
        try:
            if os.path.isdir(p):
                QDesktopServices.openUrl(QUrl.fromLocalFile(p))
            elif sys.platform.startswith("win"):
                proc = QProcess()                       # Explorer with the file selected
                proc.setProgram("explorer.exe")
                proc.setNativeArguments(f'/select,"{p}"')
                proc.startDetached()
            elif sys.platform == "darwin":
                QProcess.startDetached("open", ["-R", p])
            else:
                QDesktopServices.openUrl(QUrl.fromLocalFile(os.path.dirname(p)))
        except Exception as e:
            self.plugin._msg(f"Can't open {p}: {e}", Qgis.MessageLevel.Warning, 6)

    def renameItem(self, key, name=None):
        """Rename a string (key = string_no) or a saved wireframe (key = ('wf', 'built<n>')); asks when
        name is None."""
        from ..core.strings import rename_saved_wireframe
        from ..core import editing as E
        if isinstance(key, (tuple, list)) and key[0] == "wf" and str(key[1]).startswith("built"):
            mid = key[1]
            m = self.hook.meshes.get(mid)
            if m is None:
                return
            old = m.name.rsplit(" #", 1)[0]
        elif isinstance(key, int):
            old = next((r[1] for r in string_records(self.store) if r[0] == key), "")
        elif isinstance(key, (tuple, list)) and key[0] == "layer":
            old = key[1]
        else:
            return
        if name is None:
            name, ok = QInputDialog.getText(self, "Rename", "New name:", text=old)
            if not ok:
                return
        name = (name or "").strip()
        if not name or name == old:
            return
        try:
            if isinstance(key, (tuple, list)) and key[0] == "layer":
                from ..core.strings import string_layers
                nos = [n for n, l in string_layers(self.store).items() if l == old]
                E.set_string_layer(self.store, nos, name, rename_from=old)
                if self.activeLayer() == old:
                    self.setActiveLayer(name)
            elif isinstance(key, int):
                E.rename_string(self.store, key, name)
            else:
                no = int(str(mid)[5:])
                if not rename_saved_wireframe(self.wireframeGpkg(), no, name):
                    raise KeyError(f"wireframe #{no} not found in {self.wireframeGpkg()}")
                m.name = f"{name} #{no}"
                with contextlib.suppress(Exception):
                    self.hook.itemsChanged.emit()
        except Exception as e:
            self.plugin._msg(f"Not renamed: {e}", Qgis.MessageLevel.Critical, 8)
            return
        self._fillStringList()
        self.plugin._msg(f"Renamed to {name}", Qgis.MessageLevel.Info, 3)

    def renameSelected3D(self):
        """F2 in the 3D view (Select tool): rename the one selected string (a GeoPackage feature: its form)."""
        if self._editLayerObj() is not None:
            fids = list(getattr(self, "_layerSel", []))
            if fids:
                self._pointForm(fids[0])
            return
        nos = self.selectedStringNos()
        if len(nos) != 1:
            self.plugin._msg("Select one string (Select tool or the Wireframing list) to rename it.",
                             Qgis.MessageLevel.Info, 4)
            return
        self.renameItem(nos[0])

    def _zoomString(self, it):
        if it is None:
            return
        no = it.data(Qt.ItemDataRole.UserRole)
        g = self._groupKey(no)
        if g:                                       # a group row: double-click minimises / maximises it
            self.toggleGroup(g)
            return
        if isinstance(no, (tuple, list)):
            if no[0] == "wf":
                if no[1] in self.hook.hiddenMeshes:
                    it.setCheckState(Qt.CheckState.Checked)
                self.hook.zoomTo(no[1])
            return
        for n, _name, pts, _c in string_records(self.store):
            if n == no:
                import numpy as np
                p = np.asarray(pts, float)
                if no in self.hiddenStrings():
                    it.setCheckState(Qt.CheckState.Checked)
                c = (p.min(axis=0) + p.max(axis=0)) / 2
                r = max(float(np.linalg.norm(p.max(axis=0) - p.min(axis=0))) / 2, 5.0)
                self.hook.js(f"window.Q2T4 && Q2T4.zoomToBox && Q2T4.zoomToBox({c.tolist()}, {r})")
                return

    def buildWireframe(self, string_nos, cap=True, sg=None, name=None, save=True):
        """Link the given strings; returns (mesh, stats, wf_no). Used by the button and by tests."""
        recs = {r[0]: r for r in string_records(self.store)}
        chosen = [recs[n] for n in string_nos]
        name = name or "wireframe"
        outlines = [r[2] for r in chosen if r[3]]
        opens = [r for r in chosen if not r[3]]
        # open strings with points on the outlines' vertices are tie lines (any length); also the open strings
        # of the file that weren't selected but run along these outlines
        ties = []
        if outlines:
            onv = np.vstack([np.asarray(o, float) for o in outlines])

            def on_outlines(p):
                return int(sum(float(np.min(np.linalg.norm(onv - q, axis=1))) <= 1e-3 for q in np.asarray(p, float)))
            ties = [r[2] for r in opens if len(r[2]) == 2 or on_outlines(r[2]) >= 2]
            opens = [r for r in opens if not any(r[2] is t for t in ties)]
            extra = [r[2] for no, r in recs.items() if not r[3] and no not in string_nos and on_outlines(r[2]) >= 2]
            ties += extra
        saved_nos = list(string_nos)                     # what the wireframe records: its strings, in linking order
        if outlines and opens:
            raise ValueError("Mix of open and closed strings selected - link one kind at a time "
                             "(open strings through the outlines' points are taken as tie lines)")
        if outlines:
            # several outlines on one section (branching) or outlines inside outlines (holes): the general
            # builder; otherwise the strings are linked section by section (tie lines guide the links)
            cl = [wireframing.clean_string(o, closed=True)[0] for o in outlines]
            groups = wireframing.group_sections(cl)
            nos_o = [n for n in string_nos if recs[n][3]]
            saved_nos = nos_o                            # (tie lines are found again from the file on a rebuild)
            if any(len(g) > 1 for g in groups):
                seg = [np.asarray(t, float)[k:k + 2] for t in ties for k in range(len(t) - 1)]
                mesh = wireframing.build_solid(outlines, seg, name=name, cap=cap)
            else:
                order = [next(i for i, c in enumerate(cl) if c is g[0]) for g in groups]
                saved_nos = [nos_o[i] for i in order]    # section order: a rebuild links them the same way round
                mesh = wireframing.link_chain([cl[i] for i in order], [True] * len(order), cap=cap, name=name,
                                              tie_lines=ties, labels=[str(nos_o[i]) for i in order])
        else:
            mesh = wireframing.build_wireframe([r[2] for r in chosen], closed=False, cap=False, name=name)
        if (getattr(mesh, "build_notes", None) or getattr(mesh, "build_info", None)) and hasattr(self, "_buildNotes"):
            self._buildNotes(mesh)
        stats = mesh.stats()
        wf_no = None
        if save:
            import copy
            disk = copy.copy(mesh)                       # saved in the strings GeoPackage's own CRS
            disk.vertices = self.store.to_layer_crs(mesh.vertices)
            wf_no = save_wireframe(self.wireframeGpkg(), disk, name, saved_nos, sg, stats,
                                   crs=self.store.layer.crs() if self.store.layer is not None else None)
            mesh.name = f"{name} #{wf_no}"
        return mesh, stats, wf_no

    # ------------------------------------------------------------ wireframes follow their strings
    def _autoRebuildSoon(self):
        if not hasattr(self, "_autoRbTimer"):
            self._autoRbTimer = QTimer(self)
            self._autoRbTimer.setSingleShot(True)
            self._autoRbTimer.timeout.connect(self._autoRebuild)
        self._autoRbTimer.start(700)

    def _wfInfo(self, mid):
        """(string numbers, closed) recorded for saved wireframe mid."""
        from ..core.strings import saved_wireframe_info
        if not self.wireframeGpkg():
            return None
        try:
            return saved_wireframe_info(self.wireframeGpkg(), int(str(mid)[5:]))
        except Exception:
            return None

    @staticmethod
    def _tieSig(recs, nos):
        import hashlib
        h = hashlib.md5(usedforsecurity=False)   # a change check, not security
        own = [np.asarray(recs[n][2], float) for n in nos if n in recs]
        own = np.vstack(own) if own else np.zeros((0, 3))
        lo, hi = (own.min(axis=0) - 0.01, own.max(axis=0) + 0.01) if len(own) else (None, None)
        for no in sorted(recs):
            r = recs[no]
            if r[3] or no in nos or not len(own):
                continue
            # only an open string on two or more of this wireframe's own vertices is a tie line of it (match_ties):
            # any other one drawn in the file, however far away, relinked every wireframe and undid its hand edits
            p = np.asarray(r[2], float)
            q = p[((p >= lo) & (p <= hi)).all(axis=1)]
            if sum(float(np.abs(own - v).max(axis=1).min()) <= 0.01 for v in q) >= 2:
                h.update(np.round(p, 3).tobytes())
        return h.hexdigest()

    @staticmethod
    def _strSig(recs, nos):
        """Fingerprint of a wireframe's own strings (their points, in linking order)."""
        import hashlib
        h = hashlib.md5(usedforsecurity=False)   # a change check, not security
        for no in nos:
            r = recs[no]
            h.update(f"{no}:{int(bool(r[3]))}:".encode())
            h.update(np.round(np.asarray(r[2], float), 3).tobytes())
        return h.hexdigest()

    def _wfKey(self, mid):
        return (self.wireframeGpkg() or "", str(mid))

    def _wfBaselineSoon(self):
        if not hasattr(self, "_wfBaseTimer"):
            self._wfBaseTimer = QTimer(self)
            self._wfBaseTimer.setSingleShot(True)
            self._wfBaseTimer.timeout.connect(self._wfBaselines)
        self._wfBaseTimer.start(300)

    def _wfBaselines(self, recs=None):
        """Record, for each saved wireframe in the view not seen yet, its strings and tie lines as they are now:
        the auto rebuild compares against this, so only a real move of a string (not a hand edit of the
        wireframe's triangles) relinks it."""
        if getattr(self, "_dead", False) or getattr(self.store, "layer", None) is None or not self.wireframeGpkg():
            return
        ssig = self.__dict__.setdefault("_wfStrSigs", {})
        tsig = self.__dict__.setdefault("_wfTieSigs", {})
        todo = [mid for mid in self.hook.meshes if str(mid).startswith("built") and self._wfKey(mid) not in ssig]
        if not todo:
            return
        if recs is None:
            recs = {r[0]: r for r in string_records(self.store)}
        for mid in todo:
            info = self._wfInfo(mid)
            if not info or len(info[0]) < 2 or any(n not in recs for n in info[0]):
                continue
            ssig[self._wfKey(mid)] = self._strSig(recs, info[0])
            tsig[self._wfKey(mid)] = self._tieSig(recs, info[0])

    def _autoRebuild(self):
        try:
            self._autoRebuildNow()
        finally:
            self._strBurstDone = True          # relinked or not, the edits so far are dealt with: the next one is new

    def _autoRebuildNow(self):
        """Saved wireframes made by linking strings are linked again when one of their own strings has moved
        or a tie line has changed since the wireframe was shown or last linked (fingerprints - a wireframe
        trimmed by hand is not relinked until a string really moves). Ctrl+Z undoes it."""
        if getattr(self, "_dead", False) or getattr(self.store, "layer", None) is None or not self.wireframeGpkg():
            return
        recs = {r[0]: r for r in string_records(self.store)}
        ssig = self.__dict__.setdefault("_wfStrSigs", {})
        tsig = self.__dict__.setdefault("_wfTieSigs", {})
        quiet_undo, self._quietRelink = getattr(self, "_quietRelink", False), False
        for mid, m in list(self.hook.meshes.items()):
            if not str(mid).startswith("built"):
                continue
            info = self._wfInfo(mid)
            if not info or len(info[0]) < 2 or any(n not in recs for n in info[0]):
                continue
            nos, key = info[0], self._wfKey(mid)
            s_now, t_now = self._strSig(recs, nos), self._tieSig(recs, nos)
            if key not in ssig:                       # not seen before this change: nothing to compare with
                ssig[key], tsig[key] = s_now, t_now
                continue
            if ssig[key] != s_now or tsig.get(key) != t_now:
                ssig[key], tsig[key] = s_now, t_now
                self._gateBypass = True
                try:
                    self.rebuildWireframe(mid, quiet=True, attach="follow" if quiet_undo else True)
                finally:
                    self._gateBypass = False

    def rebuildWireframe(self, mid, quiet=False, attach=False):
        """Link a saved wireframe's strings again as they are now - same order, current tie lines - and close
        its ends again if it was closed. Replaces its triangles (undoable). Outlines sharing a section (a
        branching solid) are built again the way Build does it."""
        m = self.hook.meshes.get(mid)
        if m is None or not str(mid).startswith("built") or not self.wireframeGpkg():
            return
        info = self._wfInfo(mid)
        recs = {r[0]: r for r in string_records(self.store)} if getattr(self.store, "layer", None) is not None else {}
        if not info or len(info[0]) < 2:
            self.plugin._msg(f"{m.name}: the strings it was made from aren't recorded - link them again "
                             "(Link one by one).", Qgis.MessageLevel.Warning, 10)
            return
        nos, closed = info
        missing = [n for n in nos if n not in recs]
        if missing:
            self.plugin._msg(f"{m.name}: string(s) {', '.join(map(str, missing))} no longer exist - can't rebuild.",
                             Qgis.MessageLevel.Warning, 10)
            return
        ties = [r[2] for no, r in recs.items() if not r[3] and no not in nos and len(r[2]) >= 2]
        opened = [n for n in nos if not recs[n][3]]
        if opened and len(opened) < len(nos):            # an outline opened (cut, or down to its last 2 nodes)
            self.plugin._msg(f"{m.name}: left as it was - string {', '.join(map(str, opened))} is no longer a closed "
                             "outline. Close it (or Ctrl+Z), or link the other outlines again without it.",
                             Qgis.MessageLevel.Warning, 10)
            return
        try:
            cl = [wireframing.clean_string(recs[n][2], closed=True)[0] for n in nos if recs[n][3]]
            branching = len(cl) == len(nos) and any(len(g) > 1 for g in wireframing.group_sections(cl))
            if branching:
                new, _st, _w = self.buildWireframe(sorted(nos), cap=closed, save=False)
            else:
                new = wireframing.link_chain([recs[n][2] for n in nos], [recs[n][3] for n in nos],
                                             cap=closed and all(recs[n][3] for n in nos), name=m.name,
                                             tie_lines=ties, labels=[str(n) for n in nos])
        except Exception as e:
            self.plugin._msg(f"{m.name}: rebuild failed - {e}", Qgis.MessageLevel.Critical, 10)
            return
        hand = mid in getattr(self, "_handEdits", set())
        # following an undo / redo of a string edit: part of that, no undo step of its own
        if attach != "follow" and not (attach and self._attachToStringsUndo(mid, m)):
            self._pushTriUndo(("mesh", mid, m))
        self._rebuildingWf = True
        try:
            done = self._replaceMesh(
                mid, m, new.triangles, f"rebuilt from strings {', '.join(map(str, nos))}"
                + (" as they moved" if quiet else "")
                + (" - its hand edits were replaced" if hand else "") + " (Ctrl+Z undoes)", vertices=new.vertices)
        finally:
            self._rebuildingWf = False
        if done is not False:
            getattr(self, "_handEdits", set()).discard(mid)
        self.__dict__.setdefault("_wfStrSigs", {})[self._wfKey(mid)] = self._strSig(recs, nos)
        self.__dict__.setdefault("_wfTieSigs", {})[self._wfKey(mid)] = self._tieSig(recs, nos)
        if not quiet or getattr(new, "build_notes", None):
            self._buildNotes(new)
        self._updateWfLabel()

    def wfTarget(self):
        """The active wireframe ('Into' picker; None = make a new one)."""
        cb = getattr(self, "cbWf", None)
        mid = cb.currentData() if cb is not None else None
        return mid if mid in self.hook.meshes and mid not in ("manual", "linking") else None

    def linkSelected(self):
        if self._editLayerObj() is not None:            # GeoPackage lines / rings picked with Select, in that order
            fids = list(getattr(self, "_layerSel", []) or [])
            if len(fids) < 2:
                self.plugin._msg("Select at least two lines (Select tool).", Qgis.MessageLevel.Warning)
                return
            self._linkChain = [("g", f"g:{fid}:0:0") for fid in fids]
            self._linkTarget = self.wfTarget()
            self._linkFinish()
            return
        nos = self.selectedStringNos()
        if len(nos) < 2:
            self.plugin._msg("Select at least two strings in the list.", Qgis.MessageLevel.Warning)
            return
        sg = self._metricSG()
        tgt = self.wfTarget()
        if tgt is not None:                       # into an existing wireframe
            try:
                mesh, st, _ = self.buildWireframe(sorted(nos), cap=False, sg=sg, save=False)
            except Exception as e:
                self.plugin._msg(f"Wireframing failed: {e}", Qgis.MessageLevel.Critical, 10)
                return
            V = mesh.vertices
            self.mergeTriangles(tgt, [[V[a], V[b], V[c]] for a, b, c in mesh.triangles], "strings linked into it")
            getattr(self, "_editedWfs", set()).discard(tgt)
            self._validateIfClosed(tgt)
            return
        try:
            name = self._askWfName(self._newWfDefault())
            if name is None:
                return
            mesh, st, wf_no = self.buildWireframe(sorted(nos), cap=False, sg=sg, name=name)
            self.hook.addMesh(mesh, color="#e0503c", opacity=0.75, mid=f"built{wf_no}", zoom=False)
            self._hostedOwnLoaded(f"built{wf_no}")
        except Exception as e:
            self.plugin._msg(f"Wireframing failed: {e}", Qgis.MessageLevel.Critical, 10)
            return
        self._reportBuilt(st, wf_no, sg)

    @staticmethod
    def _wfStatusText(st, label, sg):
        """Status line for a wireframe (stats from Mesh.stats()) and its message level."""
        from ..core import units as U
        if st.get("closed"):
            txt = (f"{label}: {st['triangles']} triangles, edges all joined. Volume {U.vol_text(st['volume'])} "
                   f"{U.mass_text(st['volume'])} - not yet validated (Validate checks for crossing triangles)")
            level = Qgis.MessageLevel.Info
        else:
            txt = (f"{label}: {st.get('triangles', 0)} triangles, open ({st.get('open_edges', 0)} open edges), "
                   f"area {U.area_text(st.get('area', 0))}. Use Close end on the end outlines to make it a solid.")
            level = Qgis.MessageLevel.Info
        if st.get("nonmanifold_edges") or st.get("inconsistent_edges"):
            txt += f" Check: {st.get('nonmanifold_edges', 0)} non-manifold, {st.get('inconsistent_edges', 0)} inconsistent edges."
            level = Qgis.MessageLevel.Warning
        return txt, level

    def _reportBuilt(self, st, wf_no, sg):
        if wf_no is not None:
            self._setActiveWf(f"built{wf_no}")           # further links / caps / triangles go into it
        txt, level = self._wfStatusText(st, f"#{wf_no}", sg)
        self.lblWf.setText(txt)
        self.plugin._msg(txt, level, 10)
        if wf_no is not None:
            self._validateIfClosed(f"built{wf_no}")

    def _updateWfLabel(self, *_):
        """Keep the status line under Wireframing in step with the active wireframe as it is edited
        (Close end, Add / Delete triangles, Link one by one, undo...). Left alone while a pick tool is
        showing its own instructions there."""
        if getattr(self, "_linkChain", None) is not None or getattr(self, "_editMode", None) == "link":
            return
        mid = self.wfTarget()
        m = self.hook.meshes.get(mid) if mid else None
        if m is None:
            self.lblWf.setText("")
            return
        try:
            txt, _lv = self._wfStatusText(m.stats(), m.name, None)
        except Exception:
            return
        self.lblWf.setText(txt)

    def _validateIfClosed(self, mid):
        """After linking: refresh the wireframe's label. It is checked only when asked (Validate)."""
        self._updateWfLabel()

    def autoShowSaved(self):
        """When a 3D window opens: put the wireframes saved in the strings GeoPackage back in the view
        (they live in the GeoPackage; the 3D view itself starts empty after a QGIS restart)."""
        try:
            if self.store.layer is None:
                dp = self.defaultGpkg()
                if not os.path.exists(dp) or self._defaultDropped():
                    return
                from ..core.strings import gpkg_layer_count, LAYER_NAME, WF_LAYER
                if not gpkg_layer_count(dp, LAYER_NAME) and not gpkg_layer_count(dp, WF_LAYER):
                    return                           # (an empty leftover: nothing to put back, not opened)
                self.ensureStore()
            if any(str(k).startswith("built") for k in self.hook.meshes):
                return
            from ..core.strings import load_wireframes
            wp = self.wireframeGpkg()
            n = len(list(load_wireframes(wp))) if wp and os.path.exists(wp) else 0
            if n:
                self.showSavedWireframes()
                self.plugin._msg(f"{n} saved wireframe(s) shown from {os.path.basename(wp)}",
                                 Qgis.MessageLevel.Info, 5)
        except Exception as e:
            log(f"Could not show saved wireframes: {e}")

    # ---------------------------------------------------------- where wireframes are saved
    WF_KEY = ("QGeo3D", "wireframeGpkg")
    DROPPED_KEY = ("QGeo3D", "droppedStringsFile")     # a strings file removed from the 3D view: not reopened
    STRINGS_KEY = ("QGeo3D", "stringsGpkg")             # the strings GeoPackage this project uses

    def wireframeGpkg(self):
        """GeoPackage that built / hand-made wireframes go to: the strings GeoPackage unless the project
        sets a separate one (Wireframing ▸ Wireframes saved in)."""
        sep, ok = QgsProject.instance().readEntry(*self.WF_KEY, "")
        return sep if sep else self.store.path

    def _wfFileLabel(self):
        if not hasattr(self, "lblWfFile"):
            return
        sep, _ = QgsProject.instance().readEntry(*self.WF_KEY, "")
        self.lblWfFile.setText(sep if sep else "same file as the strings")
        self.lblWfFile.setToolTip(sep or (self.store.path or ""))

    def _fileLayers(self, path, only_strings=False):
        """The layers QGeo 3D edits in a GeoPackage: its strings layer, and its wireframes layer when that is in
        QGIS."""
        n = lambda x: os.path.normcase(os.path.abspath(x)) if x else ""            # noqa: E731
        out = []
        sl = getattr(self.store, "layer", None)
        if sl is not None and n(self.store.path) == n(path):
            out.append(sl)
        wl = None if only_strings else self._ownWfQgisLayer()
        if wl is not None and n(wl.source().split("|")[0]) == n(path):
            out.append(wl)
        return out

    def _addFileEditable(self, m, path, only_strings=False):
        """The pencil, as in QGIS: QGIS's edit mode for the layers QGeo 3D edits in this GeoPackage."""
        from ..core import lock
        from ..core.compat import QAction
        lys = self._fileLayers(path, only_strings)
        if not lys:
            return None
        on = any(ml.isEditable() for ml in lys)
        a = QAction(QgsApplication.getThemeIcon("/mActionToggleEditing.svg"), "Editable", m)
        a.setCheckable(True)
        a.setChecked(on)
        why = next((lock.why_not(ml) for ml in lys if lock.why_not(ml)), None)
        if why and not on:
            a.setEnabled(False)
            a.setToolTip(why)
        else:
            a.setToolTip("QGIS's edit mode (the pencil) for " + " and ".join(ml.name() for ml in lys) +
                         " - the same switch as Toggle Editing in QGIS. Strings and wireframes are drawn into it only "
                         "while it is on; changes are unsaved until you save them (Save here, or in QGIS).")
        a.toggled.connect(lambda v, x=lys: [self.setLayerLocked(ml, not v) for ml in x])
        m.addAction(a)
        return a

    def setWireframeGpkg(self, path):
        """Built and hand-made wireframes saved in this GeoPackage from now on (the strings file: kept as 'the
        same file as the strings')."""
        n = lambda x: os.path.normcase(os.path.abspath(x)) if x else ""            # noqa: E731
        QgsProject.instance().writeEntry(*self.WF_KEY, "" if n(path) == n(self.store.path) else path)
        self._wfFileLabel()
        for mid in [k for k in self.hook.meshes if str(k).startswith("built")]:   # show that file's wireframes
            self.hook.removeMesh(mid)
        self.showSavedWireframes()
        self._fillWfList()
        self.plugin._msg(f"Wireframes now saved in {os.path.basename(self.wireframeGpkg() or '')}"
                         + (" (with the strings)" if n(path) == n(self.store.path) else ""), Qgis.MessageLevel.Info, 5)

    def chooseWireframeGpkg(self):
        """Wireframes saved in: the strings file, or a separate GeoPackage (new or existing)."""
        from qgis.PyQt.QtWidgets import QMessageBox
        mb = QMessageBox(QMessageBox.Icon.Question, "Wireframes saved in",
                         "Save built and hand-made wireframes in the strings GeoPackage, or in a separate one?", parent=self)
        bSame = mb.addButton("Same file as strings", QMessageBox.ButtonRole.AcceptRole)
        bSep = mb.addButton("Separate file…", QMessageBox.ButtonRole.ActionRole)
        mb.addButton(QMessageBox.StandardButton.Cancel)
        mb.exec()
        if mb.clickedButton() is bSame:
            path = ""
        elif mb.clickedButton() is bSep:
            start = self._defaultSaveDir()
            path = self._pickSave("GeoPackage for wireframes", os.path.join(start, "wireframes.gpkg"))
            if not path:
                return
        else:
            return
        QgsProject.instance().writeEntry(*self.WF_KEY, path)
        self._wfFileLabel()
        for mid in [k for k in self.hook.meshes if str(k).startswith("built")]:   # show that file's wireframes
            self.hook.removeMesh(mid)
        self.showSavedWireframes()
        self._fillWfList()
        self.plugin._msg(f"Wireframes now saved in {os.path.basename(self.wireframeGpkg() or '')}",
                         Qgis.MessageLevel.Info, 5)

    def _ownWfQgisLayer(self):
        """The QGIS layer reading QGeo 3D's own wireframes table (the saved wireframes moved into QGIS), or None."""
        try:
            wp = self.wireframeGpkg()
        except Exception:
            wp = None
        if not wp:
            return None
        n = os.path.normcase(os.path.abspath(wp))
        for ml in QgsProject.instance().mapLayers().values():
            if not isinstance(ml, QgsVectorLayer):
                continue
            src = ml.source().split("|")
            if os.path.normcase(os.path.abspath(src[0])) != n:
                continue
            lname = next((q.split("=", 1)[1] for q in src[1:] if q.lower().startswith("layername=")), "")
            if lname.lower() == "wireframes":
                return ml
        return None

    def _hostedOwnLoaded(self, mid):
        """A saved wireframe drawn: the layer of its table (if in QGIS) drops any stand-in copy of it."""
        h = getattr(self, "_hostedWf", None)
        if h is not None:
            try:
                h.ownLoaded(mid)
            except Exception as e:
                log(f"Saved wireframe {mid}: {e}")

    def showSavedWireframes(self):
        wp = self.wireframeGpkg()
        if not wp or not os.path.exists(wp):
            return
        if self._ownWfQgisLayer() is not None:  # moved into QGIS: drawn from that layer (QGIS style), not twice
            return
        try:
            from ..core.crs import transform_xyz, gpkg_crs
            src_crs = gpkg_crs(wp, "wireframes") or (self.store.layer.crs() if self.store.layer is not None else None)
            for wf_no, nm, mesh in load_wireframes(wp):
                if src_crs is not None:
                    mesh.vertices = transform_xyz(mesh.vertices, src_crs, self.projectCrs())
                mesh.name = f"{nm} #{wf_no}"
                self.hook.addMesh(mesh, color="#e0503c", opacity=0.75, mid=f"built{wf_no}", zoom=False)
                self._hostedOwnLoaded(f"built{wf_no}")
        except Exception as e:
            self.plugin._msg(f"Could not load wireframes: {e}", Qgis.MessageLevel.Critical, 10)

    # ---------------------------------------------------------- drillholes
    def _dk(self, lid=None):
        """3D overlay / tube key of a drillhole layer (several drillhole layers can be shown at once)."""
        return f"drill:{lid or self.drillLayerId}"

    def _drillKeys(self):
        """Drillhole layer ids shown in 3D (overlay or tubes)."""
        out = []
        for k in list(self.hook.overlays) + list(getattr(self.hook, "tubes", {})):
            if str(k).startswith("drill:") and k[6:] not in out:
                out.append(k[6:])
        return out

    def _dhLabel(self, lid):
        lyr = QgsProject.instance().mapLayer(lid)
        if lyr is None:
            return lid
        node = QgsProject.instance().layerTreeRoot().findLayer(lid)
        grp = node.parent().name() if node is not None and node.parent() is not None and node.parent().name() else ""
        return f"{grp} ▸ {lyr.name()}" if grp else lyr.name()

    def _importName(self, default, what):
        """Name for an import (its QGIS group / layer and 3D object). None if cancelled."""
        txt, ok = QInputDialog.getText(self, f"Import {what}",
                                       f"Name for the {what} (QGIS group and 3D view).\nA new name keeps earlier "
                                       "imports; the same name replaces them.", text=default)
        if not ok:
            return None
        return txt.strip() or default

    @staticmethod
    def _safeName(name):
        return re.sub(r'[\\/:*?"<>|]+', "_", name).strip() or "import"

    def _saveDhStyle(self):
        lid = getattr(self, "drillLayerId", None)
        if not lid:
            return
        if not hasattr(self, "_dhStyles"):
            self._dhStyles = {}
        self._dhStyles[lid] = {"field": self.cbDhField.currentText(), "tubes": self.cbDhTubes.isChecked(),
                               "radius": self.spDhRad.value(), "ids": self.cbDhIds.isChecked(),
                               "values": self.cbDhGrade.isChecked(), "legend": self.lblDhLegend.text()}

    def _loadDhStyle(self, lid):
        st = getattr(self, "_dhStyles", {}).get(lid)
        if not st:                               # not styled yet: plain lines, no tubes or labels
            for cb in (self.cbDhTubes, self.cbDhIds, self.cbDhGrade):
                cb.setChecked(False)
            self.lblDhLegend.setText("")
            return
        if self.cbDhField.findText(st["field"]) >= 0:
            self.cbDhField.setCurrentText(st["field"])
        self.cbDhTubes.setChecked(st["tubes"])
        self.spDhRad.setValue(st["radius"])
        self.cbDhIds.setChecked(st["ids"])
        self.cbDhGrade.setChecked(st["values"])
        self.lblDhLegend.setText(st.get("legend", ""))

    def useDrillLayer(self, layer=None):
        """Use a line layer of drillhole intervals / traces (default: the active QGIS layer) for snapping,
        colours, tubes and labels."""
        layer = layer if layer is not None and not isinstance(layer, bool) else self.iface.activeLayer()
        if layer is None or not hasattr(layer, "geometryType") or \
                layer.geometryType() != Qgis.GeometryType.Line:
            self.plugin._msg("Select a line (LineStringZ) layer of drillhole intervals first.", Qgis.MessageLevel.Warning)
            return
        polys = layer_polylines(layer, self.canvas.mapSettings().destinationCrs())
        if not polys:
            self.plugin._msg("No line features in that layer.", Qgis.MessageLevel.Warning)
            return
        if not QgsWkbTypes.hasZ(layer.wkbType()):
            self.plugin._msg("Layer has no Z - drillholes will sit at RL 0.", Qgis.MessageLevel.Warning)
        in3d = layer.id() in {lid for lid, _n, _s in self._q2tEntries()}
        self._saveDhStyle()                      # the layer styled so far keeps its display and settings
        key = self._dk(layer.id())
        # a layer the 3D window already draws (and snaps to) needs no second copy; others get thin lines.
        # A layer already shown (styled earlier) keeps what it has.
        if key not in self.hook.overlays and key not in getattr(self.hook, "tubes", {}) and not in3d:
            self.hook.setOverlay(key, polyline_payload(polys, DRILL_COLOR, snap="ends", point_size=4))
        self.drillLayerId = layer.id()
        self.lblDrill.setText(f"{layer.name()}: {len(polys)} intervals - choose colours and labels, then Apply to 3D view")
        self._fillDhFields(layer)
        self._loadDhStyle(layer.id())
        self._fillWfList()
        self._fillDhLayers()

    def _dhLayerCandidates(self):
        """[(label, layerId)] - line layers in the 3D view, plus the drillhole layer in use."""
        out, ids = [], set()
        for lid, name, _shown in self._q2tEntries():
            lyr = QgsProject.instance().mapLayer(lid)
            if lyr is not None and hasattr(lyr, "geometryType") and lyr.geometryType() == Qgis.GeometryType.Line:
                node = QgsProject.instance().layerTreeRoot().findLayer(lid)
                grp = node.parent().name() if node is not None and node.parent() is not None else ""
                out.append((f"{name}  ·  {grp}" if grp else f"{name}  ·  3D layer", lid))
                ids.add(lid)
        for cur in [getattr(self, "drillLayerId", None)] + self._drillKeys():
            if cur and cur not in ids:
                lyr = QgsProject.instance().mapLayer(cur)
                if lyr is not None:
                    out.append((self._dhLabel(cur), cur))
                    ids.add(cur)
        # the other interval tables (and traces) imported with those: line layers in the same group
        root = QgsProject.instance().layerTreeRoot()
        for cur in list(ids):
            node = root.findLayer(cur)
            grp = node.parent() if node is not None else None
            if grp is None or grp is root:
                continue
            for ch in grp.findLayers():
                lyr = ch.layer()
                if lyr is not None and lyr.id() not in ids and hasattr(lyr, "geometryType") and \
                        lyr.geometryType() == Qgis.GeometryType.Line:
                    out.append((self._dhLabel(lyr.id()), lyr.id()))
                    ids.add(lyr.id())
        return out

    def _fillDhLayers(self):
        cb = getattr(self, "cbDhLayer", None)
        if cb is None:
            return
        items = [("(none)", None)] + self._dhLayerCandidates()
        cb.blockSignals(True)
        if [(cb.itemText(i), cb.itemData(i)) for i in range(cb.count())] != items:
            cb.clear()
            for t, d in items:
                cb.addItem(t, d)
        cb.setCurrentIndex(max(0, cb.findData(getattr(self, "drillLayerId", None))))
        cb.blockSignals(False)

    def _dhLayerChosen(self, *_):
        lid = self.cbDhLayer.currentData()
        if lid is None:
            self._saveDhStyle()
            self.drillLayerId = None
            self.lblDrill.setText("Pick a drillhole layer - or click one in the list above")
            self.lblDhLegend.setText("")
            return
        if lid == getattr(self, "drillLayerId", None):
            return
        lyr = QgsProject.instance().mapLayer(lid)
        if lyr is not None:
            self.useDrillLayer(lyr)

    def drillholeDisplay(self, lid=None):
        """Layer menu ▸ Drillhole display…: colour by field, tubes, hole ID and value labels for a drillhole layer.
        With one layer list (QGIS 4) the panel has no Objects tab to hold that section, so it opens in a box of
        its own and goes back to its place when the box closes."""
        if not getattr(self, "_singleList", False):
            return self.styleDrillLayer(lid)
        from qgis.PyQt.QtWidgets import QDialog, QDialogButtonBox
        dlg = getattr(self, "_dhDlg", None)
        if dlg is None:
            dlg = self._dhDlg = QDialog(self)
            dlg.setWindowTitle("QGeo 3D - drillhole display")
            lay = QVBoxLayout(dlg)
            bb = QDialogButtonBox(QDialogButtonBox.StandardButton.Close)
            bb.rejected.connect(dlg.close)
            lay.addWidget(bb)
            dlg.finished.connect(lambda *_: self._dhDisplayClosed())
            dlg.resize(460, 380)
        self.dhSectionInto(dlg.layout(), lid)
        dlg.show()
        dlg.raise_()
        dlg.activateWindow()

    def dhSectionInto(self, lay, lid=None):
        """Lend the drillhole display section (colour by, tubes, labels) to lay - the Layer page or the box -
        set to layer lid. dhSectionBack() returns it to its place in the panel."""
        if getattr(self, "_dhHome", None) is None:            # where it lives in the panel (remembered once)
            home = self.sDh.parentWidget()
            hl = home.layout() if home is not None else None
            self._dhHome = (hl, hl.indexOf(self.sDh) if hl is not None else -1)
        if self.sDh.parentWidget() is not lay.parentWidget():
            lay.insertWidget(0, self.sDh, 1)
        self.sDh.btn.setChecked(True)
        self.sDh.btn.hide()
        self.sDh.show()
        lyr = QgsProject.instance().mapLayer(lid) if lid else None
        if lyr is not None and lid != getattr(self, "drillLayerId", None):
            self.useDrillLayer(lyr)
        self._fillDhLayers()

    def _dhDisplayClosed(self):
        dlg = getattr(self, "_dhDlg", None)
        if dlg is not None and self.sDh.parentWidget() is dlg:     # (not if the Layer page has it now)
            self.dhSectionBack()

    def dhSectionBack(self):
        """The drillhole display section goes back to its place in the panel."""
        hl, i = getattr(self, "_dhHome", None) or (None, -1)
        try:
            self.sDh.btn.show()
            if hl is not None and hasattr(hl, "insertWidget"):
                hl.insertWidget(max(i, 0), self.sDh)
            self.sDh.setVisible(not getattr(self, "_singleList", False))
        except RuntimeError:
            pass

    def styleDrillLayer(self, lid):
        """Objects list ▸ Styles and labels: pick the layer here and bring the section into view."""
        if not getattr(self, "_singleList", False):
            self.showTab("Objects")
        lyr = QgsProject.instance().mapLayer(lid) if lid else None
        if lyr is not None and lid != getattr(self, "drillLayerId", None):
            self.useDrillLayer(lyr)
        self._fillDhLayers()
        try:
            self.sDh.btn.setChecked(True)
            from qgis.PyQt.QtWidgets import QScrollArea
            w = self.sDh.parentWidget()
            while w is not None and not isinstance(w, QScrollArea):
                w = w.parentWidget()
            if w is not None:
                QTimer.singleShot(0, lambda: w.ensureWidgetVisible(self.sDh))
        except (AttributeError, RuntimeError):
            pass

    def _fillDhFields(self, layer):
        from ..core.fieldnames import grade_fields
        names = [f.name() for f in layer.fields() if f.name().lower() != "fid" and not f.name().startswith("q2t4_")]
        cur = self.cbDhField.currentText()
        self.cbDhField.blockSignals(True)
        self.cbDhField.clear()
        self.cbDhField.addItem("(none)")
        self.cbDhField.addItems(names)
        g = grade_fields(names)
        qf = self._qgisDhField(layer)            # the field the layer's QGIS style colours by
        self.cbDhField.setCurrentText(qf if qf in names else cur if cur in names else (g[0] if g else "(none)"))
        self.cbDhField.blockSignals(False)
        if not hasattr(self, "_dhRendWatch"):
            self._dhRendWatch = set()
        if layer.id() not in self._dhRendWatch:   # QGIS style changed: redraw the tubes in its colours
            self._dhRendWatch.add(layer.id())
            layer.rendererChanged.connect(lambda lid=layer.id(): self._dhRendererSoon(lid))

    DH_PROP = "qgeo3d/dhColours"                 # edited colours, kept on the layer (saved with the project)

    def _dhEdited(self, layer, field):
        """Colours edited in QGeo 3D for this layer and field: this session's, else those saved in the project."""
        st = getattr(self, "_dhClasses", {}).get((layer.id(), field))
        if st is not None:
            return st
        import json
        try:
            saved = json.loads(layer.customProperty(self.DH_PROP, "") or "{}")
        except (TypeError, ValueError):
            return None
        st = saved.get(field)
        if not st or st.get("kind") not in ("range", "cat"):
            return None
        st = {"kind": st["kind"], "classes": [tuple(c) for c in st.get("classes", [])]}
        self.__dict__.setdefault("_dhClasses", {})[(layer.id(), field)] = st
        return st

    @staticmethod
    def _qgisDhStyle(layer):
        """(field, style) of a drillhole layer's graduated / categorized QGIS style on a field, else None."""
        from ..core import bmstyle
        try:
            res = bmstyle.from_renderer(layer.renderer())
        except Exception:
            return None
        if not res:
            return None
        f = (res[0] or "").strip().strip('"')
        names = {n.lower(): n for n in layer.fields().names()}
        if f.lower() not in names:
            return None
        st = dict(res[1])
        if st["kind"] == "range":
            st["upper_incl"] = True              # as QGIS draws it
        return names[f.lower()], st

    def _qgisDhField(self, layer):
        q = self._qgisDhStyle(layer)
        return q[0] if q else None

    def _dhRendererSoon(self, lid):
        """A QGIS style changed: redraw a moment later, outside the signal (QGIS is still swapping the
        renderer then), and once for a burst of changes."""
        from qgis.PyQt.QtCore import QTimer
        t = getattr(self, "_dhRendTimer", None)
        if t is None:
            t = self._dhRendTimer = QTimer(self)
            t.setSingleShot(True)
            t.setInterval(400)
            t.timeout.connect(lambda: self._dhRendererChanged(getattr(self, "_dhRendLid", None)))
        self._dhRendLid = lid
        t.start()

    def _dhRendererChanged(self, lid):
        if lid != getattr(self, "drillLayerId", None) or not self.cbDhTubes.isChecked():
            return
        lyr = QgsProject.instance().mapLayer(lid) if lid else None
        if lyr is None or self._dhEdited(lyr, self.cbDhField.currentText()) is not None:
            return                               # colours edited in QGeo 3D win
        if self._dk(lid) in getattr(self.hook, "tubes", {}):
            q = self._qgisDhStyle(lyr)
            if q and q[0] != self.cbDhField.currentText():
                self.cbDhField.setCurrentText(q[0])
            self.drillDisplay()

    def drillDisplay(self):
        """Tubes coloured by the chosen field and / or hole ID and value labels for the drill layer."""
        import html as _H
        from ..core import tubes as TB
        layer = QgsProject.instance().mapLayer(self.drillLayerId) if getattr(self, "drillLayerId", None) else None
        if layer is None:
            self.plugin._msg("Pick the interval layer first (select it, then Use active layer).", Qgis.MessageLevel.Warning)
            return
        field = self.cbDhField.currentText()
        field = None if field in ("", "(none)") else field
        groups = []                              # which feature (interval) each segment belongs to
        ivs, hole_field = TB.layer_intervals(layer, self.canvas.mapSettings().destinationCrs(), field, groups=groups)
        legend_html = ""
        if self.cbDhTubes.isChecked() and ivs:
            st = self._dhEdited(layer, field) if field else None
            if st is None and field:
                q = self._qgisDhStyle(layer)         # the layer's own QGIS colours
                st = q[1] if q and q[0] == field else None
            if st is not None:
                legend, colour = TB.style_colours(st)
            else:
                legend, colour = TB.classes(field, [v for _a, _b, v, _h in ivs]) if field else ([], lambda v: "#c060ff")
            spec = TB.tube_spec([(a, b) for a, b, _v, _h in ivs], [colour(v) for _a, _b, v, _h in ivs],
                                self.spDhRad.value())
            self.hook.setTubes(self._dk(), spec)
            legend_html = " ".join(f"<span style='color:{c}'>■</span> {_H.escape(str(lab))}" for lab, c in legend)
            # the snap lines stay (they snap) but in dark grey, so the tube colours read
            self.hook.setOverlay(self._dk(), polyline_payload(layer_polylines(layer, self.canvas.mapSettings().destinationCrs()),
                                                              "#3a3a3a", snap="ends", point_size=0))
        else:
            self.hook.setTubes(self._dk(), None)
            self.hook.setOverlay(self._dk(), polyline_payload(layer_polylines(layer, self.canvas.mapSettings().destinationCrs()),
                                                              DRILL_COLOR, snap="ends", point_size=4))
        holes, grades = TB.label_specs(ivs, field if self.cbDhGrade.isChecked() else None, groups=groups)
        self.hook.setLabels(f"drillIds:{self.drillLayerId}",
                            {"items": holes, "size": 11} if self.cbDhIds.isChecked() and holes else None)
        self.hook.setLabels(f"drillVals:{self.drillLayerId}", {"items": grades, "size": 10} if grades else None)
        self._drillOnly(self.drillLayerId)       # QGeo 3D's drillholes replace the plain QGIS lines (not both)
        self.lblDhLegend.setText((f"<b>{_H.escape(field)}</b>: " if field else "") + legend_html +
                                 ("" if hole_field or not self.cbDhIds.isChecked() else
                                  "<br>No hole ID field found in this layer."))
        self._saveDhStyle()

    def dhClassStyle(self, layer, field, default=False):
        """Colour classes of a drillhole field: the edited ones, else QGeo 3D's own."""
        from ..core import tubes as TB
        st = None if default else self._dhEdited(layer, field)
        if st is not None:
            return st
        q = None if default else self._qgisDhStyle(layer)
        if q and q[0] == field:
            return q[1]
        idx = layer.fields().indexOf(field)
        vals = [ft.attribute(idx) for ft in layer.getFeatures()] if idx >= 0 else []
        return TB.default_style(field, vals)

    def setDhClassStyle(self, layer, field, st):
        """Use these colours for this layer and field; st None goes back to the QGIS style / QGeo 3D's own.
        Kept on the layer, so they are saved with the project."""
        import json
        if not hasattr(self, "_dhClasses"):
            self._dhClasses = {}
        try:
            saved = json.loads(layer.customProperty(self.DH_PROP, "") or "{}")
        except (TypeError, ValueError):
            saved = {}
        if st is None:
            self._dhClasses.pop((layer.id(), field), None)
            saved.pop(field, None)
        else:
            self._dhClasses[(layer.id(), field)] = st
            saved[field] = {"kind": st["kind"], "classes": [list(c) for c in st["classes"]]}
        if saved:
            layer.setCustomProperty(self.DH_PROP, json.dumps(saved))
        else:
            layer.removeCustomProperty(self.DH_PROP)
        QgsProject.instance().setDirty(True)
        if layer.id() == getattr(self, "drillLayerId", None):
            self.cbDhTubes.setChecked(True)
            self.drillDisplay()

    def openDhColours(self):
        layer = QgsProject.instance().mapLayer(self.drillLayerId) if getattr(self, "drillLayerId", None) else None
        field = self.cbDhField.currentText()
        if layer is None or field in ("", "(none)"):
            self.plugin._msg("Pick a drillhole layer and a 'Colour by' field first.", Qgis.MessageLevel.Info, 5)
            return
        from .dhstyledialog import DhStyleDialog
        DhStyleDialog(self, layer, field).exec()

    def clearDrill(self, lid=None):
        """Take one drillhole layer (default: the one picked in Drillholes) out of the 3D view."""
        lid = lid if isinstance(lid, str) and lid else getattr(self, "drillLayerId", None)
        if not lid:
            return
        key = self._dk(lid)
        getattr(self, "imports", {}).pop(key, None)
        getattr(self, "_dhStyles", {}).pop(lid, None)
        self.hook.setOverlay(key, None)
        self.hook.setTubes(key, None)
        self.hook.setLabels(f"drillIds:{lid}", None)
        self.hook.setLabels(f"drillVals:{lid}", None)
        if lid == getattr(self, "drillLayerId", None):
            self.lblDhLegend.setText("")
            self.drillLayerId = None
            self.lblDrill.setText("Pick a drillhole layer - or click one in the list above")
        self._fillDhLayers()
        self._fillWfList()

    # ------------------------------------------------------------- cleanup
    def _projectCleared(self):
        """Another project is opening (or New project): what the 3D view and the panel hold belongs to
        the old one - its wireframes, block models, drillholes, section and strings GeoPackage. Let it
        go, so nothing is re-placed into the new project's CRS or digitised into the old file."""
        try:
            with self.hook.noOpen():
                for mid in list(self.hook.meshes):
                    self.hook.removeMesh(mid)
                for bid in list(self.hook.blockModels):
                    self.hook.removeBlocks(bid)
                for name in list(self.hook.overlays):
                    self.hook.setOverlay(name, None)
                for name in list(getattr(self.hook, "tubes", {})):
                    self.hook.setTubes(name, None)
                for name in list(getattr(self.hook, "labels", {})):
                    self.hook.setLabels(name, None)
            # undo / redo and the picks go with the project: wireframes are numbered built1, built2 ... in every one,
            # so an old step would put the last project's shape into this one's wireframe, and save it
            self._triUndo, self._redo = [], []
            self._strLast = self._strFresh = self._undoFile = None
            self._strBurst, self._quietRelink = [], False
            self._tinNodes, self._wfPick, self._pickTarget = {}, None, None
            self._unwatchBmStyles()
            self.imports = {}
            self.bm, self.bmId = None, None
            self.drillLayerId = None
            self._dhStyles = {}
            self._dhClasses = {}
            self._q2tPinned = []
            self._hiddenStrings = set()
            self.baseSection = None
            self.offset = 0.0
            self.levelOn = False
            self.setSecMode("vertical", update=False)       # a new project starts with a vertical section kind
            self.showContext(None, None)
            self._projectLoading = True             # (nothing recorded in the project until it is read)
            self.store.close()
            self.lblGpkg.setText("")
            if getattr(self, "_manualTris", None):
                log(f"{len(self._manualTris)} unsaved manual triangle(s) kept from the previous project - "
                    "Strings tab > Discard to drop them")
            self._lastProjectCrs = None          # the new project's CRS is taken as it is, nothing re-placed
            QTimer.singleShot(0, self._afterProjectSwitch)
        except RuntimeError:                     # panel being torn down with QGIS
            pass

    def _afterProjectSwitch(self):
        self._projectLoading = False                 # (a project read, or a new one: its strings file is recorded)
        self._rememberStore()
        try:
            self._lastProjectCrs = QgsProject.instance().crs()
            self.cbBmField.clear()
            self._bmUpdateLabel()
            self._update()
            self._fillWfList()
            self._fillStringList()
            self._wfFileLabel()
        except Exception as e:
            log(f"Project switch: {e}")

    def _readProjectLabels(self, *_a):
        if not getattr(self, "_dead", False):
            self._projectLoading = False
            self._openProjectStore()
            self._wfFileLabel()
            QTimer.singleShot(1500, self._lockIconsSoon)      # padlocks once the 3D list has the project's layers

    def _openProjectStore(self):
        """The project has been read: its own strings GeoPackage (recorded in it) is opened, with its saved
        wireframes - replacing a default one opened meanwhile."""
        rec, _ok = QgsProject.instance().readEntry(*self.STRINGS_KEY, "")
        rec = self._projectPath(rec)
        if not rec:
            return
        if not os.path.exists(rec):
            self.plugin._msg(f"This project's strings file isn't there any more: {rec} - Strings file ▸ Open to "
                             "point to it.", Qgis.MessageLevel.Warning, 15)
            return
        cur = getattr(self.store, "path", None)
        if self.store.layer is not None and cur and \
                os.path.normcase(os.path.abspath(cur)) == os.path.normcase(os.path.abspath(rec)):
            return
        try:
            for k in [k for k in self.hook.meshes if str(k).startswith("built")]:
                self.hook.removeMesh(k)            # (a default file's wireframes)
            self.store.open(rec, self.canvas.mapSettings().destinationCrs(), create_layer=False)
            self.lblGpkg.setText(rec)
            self.showSavedWireframes()
        except Exception as e:
            self.plugin._msg(f"Could not open the project's strings file {rec}: {e}", Qgis.MessageLevel.Warning, 12)

    def cleanup(self):
        self.pollTimer.stop()
        # every project signal to this panel goes with it (a reloaded plugin left them pointing at deleted widgets)
        for sig, slot in ((QgsProject.instance().readProject, self._readProjectLabels),
                          (QgsProject.instance().readProject, getattr(self, "_readProjectViews", None)),
                          (QgsProject.instance().layersWillBeRemoved, getattr(self, "_ghostLayersGone", None))):
            if slot is not None:
                with contextlib.suppress(TypeError, RuntimeError):
                    sig.disconnect(slot)
        for k in ("_hostedWf", "_hostedPc"):
            h = self.__dict__.get(k)
            if h is not None:
                with contextlib.suppress(Exception):
                    h.stop()
        try:
            QgsProject.instance().cleared.disconnect(self._projectCleared)
        except (TypeError, RuntimeError):
            pass
        self._unwatchBmStyles()
        try:
            QgsProject.instance().layersAdded.disconnect(self._onLayersAdded)
        except (TypeError, RuntimeError, AttributeError):
            pass
        with contextlib.suppress(TypeError, RuntimeError):
            QgsProject.instance().layersWillBeRemoved.disconnect(self._q2tDropGone)
        try:
            QgsProject.instance().layerTreeRoot().visibilityChanged.disconnect(self._syncStrMap)
        except (TypeError, RuntimeError, AttributeError):
            pass
        self._dead = True
        try:
            QgsProject.instance().crsChanged.disconnect(self._projectCrsChanged)
        except TypeError:
            pass
        with contextlib.suppress(Exception):
            self.hook.stopDigitise()
        try:
            self.canvas.mapToolSet.disconnect(self._mapToolChanged)
        except TypeError:
            pass
        if self.canvas.mapTool() is self.tool:
            self.canvas.unsetMapTool(self.tool)
        self.tool.cleanup()
        for rb in (self.rbSlab, self.rbLine, self.rbStrings):
            rb.reset()
            self.canvas.scene().removeItem(rb)


def QgsRubberBand_(canvas, gtype, fill, stroke, width):
    from qgis.gui import QgsRubberBand
    rb = QgsRubberBand(canvas, gtype)
    if fill is not None:
        rb.setFillColor(fill)
    rb.setStrokeColor(stroke)
    rb.setWidth(width)
    return rb
