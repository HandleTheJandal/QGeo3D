# -*- coding: utf-8 -*-
"""Add ▸ Elevation (DEM)…: an area, the sources that cover it (the best one recommended - you always choose),
then a GeoTIFF in the project CRS saved where Save As opens (Import settings ▸ Default location), added to QGIS
with a hillshade under "Elevation" - a surface in the 3D view."""
import os

from qgis.core import (Qgis, QgsCoordinateReferenceSystem, QgsCoordinateTransform, QgsGeometry,
                       QgsHillshadeRenderer, QgsMapLayer, QgsPointXY, QgsProject, QgsRasterLayer, QgsRectangle)
from qgis.gui import QgsMapTool, QgsRubberBand
from qgis.PyQt.QtCore import QThread, Qt, QTimer, pyqtSignal
from qgis.PyQt.QtGui import QColor
from qgis.PyQt.QtWidgets import (QAbstractItemView, QApplication, QButtonGroup, QCheckBox, QComboBox, QDialog,
                                 QDialogButtonBox, QDoubleSpinBox, QGridLayout, QGroupBox, QHBoxLayout, QHeaderView,
                                 QLabel, QMessageBox, QProgressDialog, QPushButton, QRadioButton, QTableWidget,
                                 QTableWidgetItem, QVBoxLayout)

from ..core import demsources as D

BIG_MB = 200.0
_RUNNING = []          # source checks still running (kept alive until they finish, even if the dialog closes)


class _Checker(QThread):
    """Asks every source about the area in the background; a row as each answers, then all of them sorted."""
    row = pyqtSignal(object)
    done = pyqtSignal(object)

    def __init__(self, ll, gen):
        super().__init__()
        self.ll, self.gen = ll, gen

    def run(self):
        try:
            rows = D.availability(self.ll, on_row=lambda r: self.row.emit((self.gen, r)))
        except Exception:  # nosec B110 - never leave the dialog waiting
            rows = []
        self.done.emit((self.gen, rows))


def target_crs(project_crs, lon, lat):
    """The CRS the DEM is made in: the project's when it is projected (metres); else GDA2020 / MGA in Australia,
    NAD83 / UTM in the USA, WGS 84 / UTM elsewhere."""
    if project_crs.isValid() and not project_crs.isGeographic():
        b = project_crs.bounds()                     # its area of use (lon/lat); far outside it: a local one
        if b.isEmpty() or b.contains(lon, lat):
            return project_crs
    zone = int((lon + 180) // 6) + 1
    if D.in_australia((lon, lat, lon, lat)) and 46 <= zone <= 59:
        epsg = 7800 + zone                         # GDA2020 / MGA zone (EPSG:7846 ... 7859)
    elif -180 <= lon <= -60 and lat > 0 and 1 <= zone <= 23:
        epsg = 26900 + zone                        # NAD83 / UTM
    else:
        epsg = (32600 if lat >= 0 else 32700) + zone
    return QgsCoordinateReferenceSystem(f"EPSG:{epsg}")


def _isPolygons(ml):
    return ml is not None and ml.type() == QgsMapLayer.LayerType.VectorLayer and \
        ml.geometryType() == Qgis.GeometryType.Polygon


class PolygonTool(QgsMapTool):
    """Click the corners of a polygon; right-click or double-click to finish, Backspace takes the last corner
    back, Esc cancels. done(QgsGeometry or None)."""

    def __init__(self, canvas, done):
        super().__init__(canvas)
        self._done = done
        self._pts = []
        self._rb = QgsRubberBand(canvas, Qgis.GeometryType.Polygon)
        self._rb.setColor(QColor(220, 60, 20, 60))
        self._rb.setStrokeColor(QColor(220, 60, 20))
        self._rb.setWidth(2)
        self.setCursor(Qt.CursorShape.CrossCursor)

    def _show(self, extra=None):
        pts = self._pts + ([extra] if extra is not None else [])
        self._rb.reset(Qgis.GeometryType.Polygon)
        for i, p in enumerate(pts):
            self._rb.addPoint(p, i == len(pts) - 1)

    def canvasMoveEvent(self, e):
        if self._pts:
            self._show(QgsPointXY(e.mapPoint()))

    def canvasReleaseEvent(self, e):
        if e.button() == Qt.MouseButton.RightButton:
            self._finish()
            return
        if e.button() != Qt.MouseButton.LeftButton:
            return
        p = QgsPointXY(e.mapPoint())
        if not self._pts or p != self._pts[-1]:
            self._pts.append(p)
        self._show()

    def canvasDoubleClickEvent(self, e):
        self._finish()

    def keyPressEvent(self, e):
        if e.key() == Qt.Key.Key_Escape:
            self._pts = []
            self._finish()
        elif e.key() in (Qt.Key.Key_Backspace, Qt.Key.Key_Delete) and self._pts:
            self._pts.pop()
            self._show()

    def _finish(self):
        pts, self._pts = self._pts, []
        self._rb.reset(Qgis.GeometryType.Polygon)
        g = QgsGeometry.fromPolygonXY([pts + [pts[0]]]) if len(pts) >= 3 else None
        if g is not None and (g.isEmpty() or g.area() <= 0):
            g = None
        done, self._done = self._done, None
        if done:
            done(g)

    def deactivate(self):
        self._rb.reset(Qgis.GeometryType.Polygon)
        super().deactivate()


class DemDialog(QDialog):
    def __init__(self, dock):
        super().__init__(dock)
        self.dock = dock
        self.canvas = dock.canvas
        self.setWindowTitle("Add elevation (DEM)")
        self.setMinimumWidth(720)
        self._rows = []
        self._tool = None
        self._drawn = None
        v = QVBoxLayout(self)

        # --- area
        ga = QGroupBox("Area")
        g = QGridLayout(ga)
        self._drawnPoly = None
        self.rbView, self.rbLayer, self.rbBox, self.rbPoly = (
            QRadioButton("The map view"), QRadioButton("A layer"), QRadioButton("A box drawn on the map"),
            QRadioButton("A polygon drawn on the map"))
        bg = QButtonGroup(self)
        for r in (self.rbView, self.rbLayer, self.rbBox, self.rbPoly):
            bg.addButton(r)
        self.cbLayer = QComboBox()
        for ml in QgsProject.instance().mapLayers().values():
            if ml.type() in (QgsMapLayer.LayerType.VectorLayer, QgsMapLayer.LayerType.RasterLayer) and ml.isSpatial():
                self.cbLayer.addItem(ml.name(), ml.id())
        from qgis.utils import iface
        al = iface.activeLayer() if iface is not None else None
        if al is not None and self.cbLayer.findData(al.id()) >= 0:
            self.cbLayer.setCurrentIndex(self.cbLayer.findData(al.id()))
        self.spBuf = QDoubleSpinBox()
        self.spBuf.setRange(0, 100000)
        self.spBuf.setDecimals(0)
        self.spBuf.setSingleStep(100)
        from ..core.units import unit as _unit
        self.spBuf.setSuffix(f" {_unit()} buffer")
        self.spBuf.setValue(500)
        self.cbShape = QCheckBox("Clip to its polygons (no data outside)")
        self.cbShape.setToolTip("Cells outside the layer's polygons (plus the buffer) become no data. Without "
                                "this the DEM is the rectangle around them")
        self.cbSel = QCheckBox("Only the selected features")
        lo = QHBoxLayout()
        lo.setContentsMargins(20, 0, 0, 0)
        lo.addWidget(self.cbShape)
        lo.addWidget(self.cbSel)
        lo.addStretch(1)
        self.bDraw = QPushButton("Draw…")
        self.bDraw.clicked.connect(self._draw)
        self.bPoly = QPushButton("Draw…")
        self.bPoly.setToolTip("Click the corners; right-click or double-click to finish. Backspace takes the last "
                              "corner back, Esc cancels")
        self.bPoly.clicked.connect(self._drawPoly)
        self.lblArea = QLabel("")
        self.lblArea.setStyleSheet("color:#555;")
        g.addWidget(self.rbView, 0, 0)
        g.addWidget(self.rbLayer, 1, 0)
        g.addWidget(self.cbLayer, 1, 1)
        g.addWidget(self.spBuf, 1, 2)
        g.addLayout(lo, 2, 0, 1, 3)
        g.addWidget(self.rbBox, 3, 0)
        g.addWidget(self.bDraw, 3, 1)
        g.addWidget(self.rbPoly, 4, 0)
        g.addWidget(self.bPoly, 4, 1)
        g.addWidget(self.lblArea, 5, 0, 1, 3)
        g.setColumnStretch(1, 1)
        (self.rbLayer if self.cbLayer.count() and al is not None else self.rbView).setChecked(True)
        v.addWidget(ga)

        # --- sources
        gs = QGroupBox("Source")
        sl = QVBoxLayout(gs)
        self.tbl = QTableWidget(0, 5)
        self.tbl.setHorizontalHeaderLabels(["Source", "Cell", "Surface", "Heights", "Over this area"])
        self.tbl.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.tbl.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self.tbl.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.tbl.verticalHeader().setVisible(False)
        self.tbl.horizontalHeader().setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
        self.tbl.setMinimumHeight(190)
        self.tbl.itemSelectionChanged.connect(self._picked)
        sl.addWidget(self.tbl)
        h = QHBoxLayout()
        self.bCheck = QPushButton("Check sources again")
        self.bCheck.clicked.connect(self._check)
        h.addWidget(self.bCheck)
        h.addStretch(1)
        self.lblNote = QLabel("")
        self.lblNote.setWordWrap(True)
        self.lblNote.setStyleSheet("color:#555;")
        sl.addLayout(h)
        sl.addWidget(self.lblNote)
        v.addWidget(gs)

        # --- output
        go = QGroupBox("Result")
        ol = QGridLayout(go)
        self.spCell = QDoubleSpinBox()
        self.spCell.setRange(0.5, 3000)
        self.spCell.setDecimals(1)
        self.spCell.setSuffix(" m cells")
        self.spCell.valueChanged.connect(self._sizeNote)
        self.lblSize = QLabel("")
        self._localV = None
        self.cbAhd = QCheckBox("Convert the heights to the local height datum")
        self.cbAhd.setToolTip("Collar RLs and survey are usually in the country's own height datum (AHD, NAVD88, "
                              "CGVD2013, NZVD2016, ODN...). This source's heights are on a global geoid: converting "
                              "moves them to the local datum (via the national geoid model; the grids are fetched "
                              "when first needed)")
        self.cbFill = QCheckBox("Fill the gaps from the next sources")
        self.cbFill.setChecked(True)
        self.cbFill.setToolTip("Where this source has no heights, take them from the next finest source that has, "
                               "and so on - one DEM with no holes. The heights all end in one vertical datum")
        self.cbOrig = QCheckBox("Also keep the original (clipped, in the source's own coordinate system)")
        self.lblCrs = QLabel("")
        self.lblCrs.setStyleSheet("color:#555;")
        ol.addWidget(QLabel("Cell size"), 0, 0)
        ol.addWidget(self.spCell, 0, 1)
        ol.addWidget(self.lblSize, 0, 2)
        ol.addWidget(self.cbAhd, 1, 0, 1, 3)
        ol.addWidget(self.cbFill, 2, 0, 1, 3)
        ol.addWidget(self.cbOrig, 3, 0, 1, 3)
        ol.addWidget(self.lblCrs, 4, 0, 1, 3)
        ol.setColumnStretch(2, 1)
        v.addWidget(go)

        bb = QDialogButtonBox()
        self.bOk = bb.addButton("Download and add…", QDialogButtonBox.ButtonRole.AcceptRole)
        bb.addButton(QDialogButtonBox.StandardButton.Cancel)
        bb.accepted.connect(self._go)
        bb.rejected.connect(self.reject)
        v.addWidget(bb)

        for w in (self.rbView, self.rbLayer, self.rbBox, self.rbPoly):
            w.toggled.connect(lambda on: on and self._areaChanged())
        self._layerOpts(reset=True)
        self.cbLayer.currentIndexChanged.connect(lambda _i: (self._layerOpts(reset=True),
                                                             self.rbLayer.isChecked() and self._areaChanged()))
        for c in (self.cbShape, self.cbSel):
            c.toggled.connect(lambda _on: self.rbLayer.isChecked() and self._areaChanged())
        self.canvas.selectionChanged.connect(self._selChanged)
        self.spBuf.editingFinished.connect(lambda: self.rbLayer.isChecked() and self._areaChanged())
        self._areaChanged(check=False)
        QTimer.singleShot(50, self._check)

    # ------------------------------------------------------------- area
    def _projCrs(self):
        return QgsProject.instance().crs()

    def _layer(self):
        return QgsProject.instance().mapLayer(self.cbLayer.currentData() or "")

    def _useSel(self, ml):
        return self.cbSel.isChecked() and self.cbSel.isEnabled() and ml is not None and \
            ml.type() == QgsMapLayer.LayerType.VectorLayer and ml.selectedFeatureCount() > 0

    def _layerOpts(self, reset=False):
        """The polygon / selection options follow the chosen layer (selected features: on when there are some)."""
        ml = self._layer()
        poly = _isPolygons(ml)
        nsel = ml.selectedFeatureCount() if ml is not None and ml.type() == QgsMapLayer.LayerType.VectorLayer else 0
        self.cbShape.setEnabled(poly)
        self.cbSel.setEnabled(nsel > 0)
        self.cbSel.setText(f"Only the selected features ({nsel})" if nsel else "Only the selected features")
        for c, on in ((self.cbShape, poly), (self.cbSel, nsel > 0)):
            if reset or not c.isEnabled():
                c.blockSignals(True)
                c.setChecked(on)
                c.blockSignals(False)

    def _selChanged(self, layer):
        ml = self._layer()
        if ml is None or layer is None or layer.id() != ml.id():
            return
        had = self.cbSel.isEnabled()
        self._layerOpts(reset=not had)                # (first selection made: on; later changes keep the choice)
        if self.rbLayer.isChecked():
            self._areaChanged()

    def area(self):
        """(rectangle in the target CRS, target CRS, lon/lat box, clip shape in the target CRS or None) or None."""
        pc = self._projCrs()
        prj = QgsProject.instance()
        shape = None                                   # (QgsGeometry, its CRS)
        if self.rbView.isChecked():
            r, crs = self.canvas.extent(), self.canvas.mapSettings().destinationCrs()
        elif self.rbLayer.isChecked():
            ml = self._layer()
            if ml is None:
                return None
            sel = self._useSel(ml)
            r, crs = (ml.boundingBoxOfSelected() if sel else ml.extent()), ml.crs()
            if self.cbShape.isChecked() and _isPolygons(ml):
                geoms = [f.geometry() for f in (ml.getSelectedFeatures() if sel else ml.getFeatures())
                         if f.hasGeometry()]
                if geoms:
                    shape = (QgsGeometry.unaryUnion(geoms), crs)
        elif self.rbBox.isChecked():
            if self._drawn is None:
                return None
            r, crs = self._drawn
        else:
            if self._drawnPoly is None:
                return None
            shape = self._drawnPoly
            r, crs = shape[0].boundingBox(), shape[1]
        if r is None or r.isEmpty():
            return None
        wgs = QgsCoordinateReferenceSystem("EPSG:4326")
        c = QgsCoordinateTransform(crs, wgs, prj).transformBoundingBox(r)
        tgt = target_crs(pc, c.center().x(), c.center().y())
        buf = self.spBuf.value() if self.rbLayer.isChecked() else 0
        g = None
        if shape is not None:
            g = QgsGeometry(shape[0])
            if g.transform(QgsCoordinateTransform(shape[1], tgt, prj)) != Qgis.GeometryOperationResult.Success:
                return None
            if buf > 0:
                g = g.buffer(buf, 8)
            if g is None or g.isEmpty():
                return None
            t = g.boundingBox()
        else:
            t = QgsCoordinateTransform(crs, tgt, prj).transformBoundingBox(r)
            if buf > 0:
                t = t.buffered(buf)
        if t.width() <= 0 or t.height() <= 0:
            return None
        ll = QgsCoordinateTransform(tgt, wgs, prj).transformBoundingBox(t)
        return t, tgt, (ll.xMinimum(), ll.yMinimum(), ll.xMaximum(), ll.yMaximum()), g

    def _areaChanged(self, check=True):
        a = self.area()
        if a is None:
            self.lblArea.setText("Draw a box on the map" if self.rbBox.isChecked() else
                                 "Draw a polygon on the map" if self.rbPoly.isChecked() else "Choose an area")
        else:
            r, tgt, _ll, shp = a
            clip = f"  ·  clipped to the shape ({shp.area() / 1e6:,.2f} km²)" if shp is not None else ""
            self.lblArea.setText(f"{r.width() / 1000:,.2f} × {r.height() / 1000:,.2f} km{clip}  ·  "
                                 f"{tgt.authid()} {tgt.description()}")
            pc = self._projCrs()
            why = "" if tgt == pc else ("  (the project's CRS isn't in metres)" if pc.isGeographic() else
                                         "  (the area is outside the project CRS's area of use)")
            self.lblCrs.setText(f"Made in {tgt.authid()} - {tgt.description()}{why}")
        self._sizeNote()
        if check:
            self._check()

    def _draw(self):
        from qgis.gui import QgsMapToolExtent
        self.rbBox.setChecked(True)
        prev = self.canvas.mapTool()
        self._tool = QgsMapToolExtent(self.canvas)

        def done(rect):
            self.canvas.setMapTool(prev) if prev is not None else self.canvas.unsetMapTool(self._tool)
            self._drawn = (QgsRectangle(rect), self.canvas.mapSettings().destinationCrs())
            self.show()
            self.raise_()
            self._areaChanged()
        self._tool.extentChanged.connect(done)
        self.canvas.setMapTool(self._tool)
        self.hide()
        self.dock.plugin._msg("Drag a box on the map for the DEM area.", Qgis.MessageLevel.Info, 6)

    def _drawPoly(self):
        self.rbPoly.setChecked(True)
        prev = self.canvas.mapTool()

        def done(geom):
            self.canvas.setMapTool(prev) if prev is not None else self.canvas.unsetMapTool(self._tool)
            if geom is not None:
                self._drawnPoly = (geom, self.canvas.mapSettings().destinationCrs())
            self.show()
            self.raise_()
            self._areaChanged()
        self._tool = PolygonTool(self.canvas, done)
        self.canvas.setMapTool(self._tool)
        self.hide()
        self.dock.plugin._msg("Click the corners of the DEM area on the map; right-click or double-click to "
                              "finish (Backspace: take a corner back, Esc: cancel).", Qgis.MessageLevel.Info, 10)

    # ------------------------------------------------------------- sources
    def _check(self):
        a = self.area()
        self.tbl.setRowCount(0)
        self._rows = []
        self._gen = getattr(self, "_gen", 0) + 1
        if a is None:
            self.lblNote.setText("")
            self._picked()
            return
        self.lblNote.setText("Checking which sources cover the area… (you can change the area meanwhile)")
        self.bCheck.setEnabled(False)
        th = _Checker(a[2], self._gen)
        th.row.connect(self._gotRow)
        th.done.connect(self._gotAll)
        th.finished.connect(lambda t=th: _RUNNING.remove(t) if t in _RUNNING else None)
        _RUNNING.append(th)
        th.start()

    def _gotRow(self, msg):
        gen, r = msg
        if gen != getattr(self, "_gen", -1):
            return
        self._rows.append(r)
        self._fill(final=False)

    def _gotAll(self, msg):
        gen, rows = msg
        if gen != getattr(self, "_gen", -1):
            return
        self._rows = rows
        self.bCheck.setEnabled(True)
        self._fill(final=True)

    def _fill(self, final):
        keep = self.source()
        rows = self._rows
        order = {s.key: i for i, s in enumerate(D.SOURCES)}
        rows.sort(key=lambda r: (round(r[0].cell, 3), order[r[0].key]))
        rec = D.recommended(rows) if final else None
        self.tbl.blockSignals(True)
        self.tbl.setRowCount(len(rows))
        pick = None
        for i, (s, ok, detail, _f) in enumerate(rows):
            name = s.name + ("   ★ recommended" if s is rec else "")
            vals = [name, s.celltext, s.surface, D.VNAMES.get(s.vdatum, ""), detail]
            for j, t in enumerate(vals):
                it = QTableWidgetItem(t)
                it.setToolTip(f"{s.name}\n{s.note}".strip())
                if ok is False:
                    it.setFlags(it.flags() & ~Qt.ItemFlag.ItemIsEnabled)
                if s is rec and j == 0:
                    f = it.font()
                    f.setBold(True)
                    it.setFont(f)
                self.tbl.setItem(i, j, it)
            if (keep is not None and s is keep) or (keep is None and s is rec):
                pick = i
        self.tbl.resizeColumnsToContents()
        self.tbl.horizontalHeader().setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
        self.tbl.blockSignals(False)
        if pick is not None:
            self.tbl.selectRow(pick)
        if final:
            self.lblNote.setText("The best source here is recommended - choose any that covers the area."
                                 if rec else "No source covers this area.")
        else:
            self.lblNote.setText(f"Checking which sources cover the area… ({len(rows)} answered)")
        self._picked()

    def source(self):
        rows = self.tbl.selectionModel().selectedRows() if self.tbl.selectionModel() else []
        if not rows or rows[0].row() >= len(self._rows):
            return None
        s, ok, _d, _f = self._rows[rows[0].row()]
        return s if ok is not False else None

    def _fillers(self, s):
        """The sources that would fill this one's gaps, or [] when it covers the area."""
        row = next((r for r in self._rows if r[0] is s), None)
        if row is None or (row[3] is not None and row[3] >= 0.995):
            return []
        return D.gap_fillers(self._rows, s)

    def _picked(self):
        s = self.source()
        self.bOk.setEnabled(s is not None)
        fl = self._fillers(s) if s is not None else []
        self.cbFill.setVisible(bool(fl))
        if fl:
            row = next(r for r in self._rows if r[0] is s)
            cov = f"{row[3]:.0%} of the area" if row[3] is not None else "part of the area"
            self.cbFill.setText(f"Fill the gaps from the next sources ({s.name} covers {cov}; then "
                                + ", ".join(f.name for f in fl) + ")")
        if s is None:
            return
        a = self.area()
        f = self._mpu(a)                             # the DEM's cell is in its CRS's unit (feet in a US ft CRS)
        self.spCell.setSuffix(f" {'ft' if f < 0.5 else 'm'} cells")
        self.spCell.blockSignals(True)
        self.spCell.setValue(s.cell / f if f >= 0.5 else round(s.cell / f / 5.0) * 5.0)
        self.spCell.blockSignals(False)
        ld = D.local_datum((a[2][0] + a[2][2]) / 2, (a[2][1] + a[2][3]) / 2) if a is not None else None
        self._localV = ld[0] if ld and s.vdatum != ld[0] else None
        self.cbAhd.setVisible(self._localV is not None)
        self.cbAhd.setChecked(self._localV is not None)
        if ld:
            self.cbAhd.setText(f"Convert the heights to {D.VNAMES.get(ld[0], ld[0])} (from "
                               f"{D.VNAMES.get(s.vdatum, '')}, via {ld[1]})")
        self._sizeNote()

    @staticmethod
    def _mpu(a):
        from ..core.units import m_per_unit
        return m_per_unit(a[1]) if a is not None else 1.0

    def _u(self):
        return "ft" if self._mpu(self.area()) < 0.5 else "m"

    def _sizeNote(self, *_a):
        a = self.area()
        if a is None:
            self.lblSize.setText("")
            return
        mb = D.estimate_mb(a[0].width(), a[0].height(), self.spCell.value())
        self.lblSize.setText(f"about {mb:,.0f} MB" if mb >= 1 else "under 1 MB")
        self.lblSize.setStyleSheet("color:#b00;" if mb > BIG_MB else "color:#555;")

    # ------------------------------------------------------------- go
    def _go(self):
        s, a = self.source(), self.area()
        if s is None or a is None:
            return
        rect, tgt, ll, shape = a
        cell = self.spCell.value()
        mb = D.estimate_mb(rect.width(), rect.height(), cell)
        if mb > BIG_MB:
            coarser = next((c for c in (2, 5, 10, 20, 30, 50, 100, 200, 500) if c > cell and
                            D.estimate_mb(rect.width(), rect.height(), c) <= BIG_MB), cell * 4)
            box = QMessageBox(QMessageBox.Icon.Question, "Large DEM",
                              f"At {cell:g} {self._u()} cells this DEM is about {mb:,.0f} MB.", parent=self)
            bC = box.addButton(f"Use {coarser:g} {self._u()} cells (about {D.estimate_mb(rect.width(), rect.height(), coarser):,.0f} MB)",
                               QMessageBox.ButtonRole.AcceptRole)
            bK = box.addButton(f"Keep {cell:g} {self._u()}", QMessageBox.ButtonRole.AcceptRole)
            box.addButton(QMessageBox.StandardButton.Cancel)
            box.setDefaultButton(bC)
            box.exec()
            if box.clickedButton() is bC:
                cell = coarser
            elif box.clickedButton() is not bK:
                return
        to_v = self._localV if (self._localV and not self.cbAhd.isHidden() and self.cbAhd.isChecked()) else None
        if to_v:
            vn = D.VNAMES.get(to_v, str(to_v))
            okv, shift = D.datum_ready((ll[0] + ll[2]) / 2, (ll[1] + ll[3]) / 2, s.vdatum, to_v, tgt.toWkt())
            if not okv:
                if QMessageBox.question(self, vn, f"The heights can't be converted to {vn} here: {shift}.\n\n"
                                        f"Make the DEM in {D.VNAMES.get(s.vdatum)} instead?") != \
                        QMessageBox.StandardButton.Yes:
                    return
                to_v = None
        fill = self._fillers(s) if self.cbFill.isVisible() and self.cbFill.isChecked() else []
        name = f"DEM_{s.short}{'_filled' if fill else ''}_{cell:g}{self._u()}" + \
            (f"_{D.VSHORT.get(to_v, to_v)}" if to_v else "")
        out = self.dock._pickSaveTif(name, None, "Save the DEM as a GeoTIFF")
        if not out:
            return
        orig = os.path.splitext(out)[0] + "_original.tif" if self.cbOrig.isChecked() else None
        prog = QProgressDialog(f"{s.name}…", "Cancel", 0, 1000, self)
        prog.setWindowTitle("Elevation (DEM)")
        prog.setWindowModality(Qt.WindowModality.WindowModal)
        prog.setMinimumDuration(0)
        prog.setValue(0)

        def progress(f, text):
            prog.setLabelText(f"{s.name}\n{text}")
            prog.setValue(int(1000 * max(0.0, min(1.0, f))))
            QApplication.processEvents()
        try:
            box = (rect.xMinimum(), rect.yMinimum(), rect.xMaximum(), rect.yMaximum())
            if fill:
                res = D.build_filled([s.key] + [f.key for f in fill], box, tgt.toWkt(), out, cell=cell, vdatum_to=to_v,
                                     keep_original=orig, cancel=prog.wasCanceled, progress=progress,
                                     shape_wkt=shape.asWkt() if shape is not None else None)
            else:
                res = D.build(s.key, box, tgt.toWkt(), out, cell=cell, vdatum_to=to_v, keep_original=orig,
                              cancel=prog.wasCanceled, progress=progress,
                              shape_wkt=shape.asWkt() if shape is not None else None)
        except D.Cancelled:
            prog.close()
            for p in (out, orig):
                if p and os.path.exists(p):
                    try:
                        os.remove(p)
                    except OSError:
                        pass
            return
        except Exception as e:
            prog.close()
            QMessageBox.warning(self, "Elevation (DEM)", f"{s.name}: the DEM could not be made.\n\n{e}")
            return
        prog.close()
        self.addToQgis(res, s)
        self.accept()

    def addToQgis(self, res, s):
        prj = QgsProject.instance()
        root = prj.layerTreeRoot()
        grp = root.findGroup("Elevation") or root.insertGroup(0, "Elevation")
        base = os.path.splitext(os.path.basename(res["path"]))[0]
        lyr = QgsRasterLayer(res["path"], base, "gdal")
        if not lyr.isValid():
            self.dock.plugin._msg(f"{res['path']} was written but QGIS can't open it.", Qgis.MessageLevel.Warning, 10)
            return
        hs = QgsHillshadeRenderer(lyr.dataProvider(), 1, 315.0, 45.0)
        hs.setMultiDirectional(True)
        lyr.setRenderer(hs)
        u = res.get("unit", "m")
        lyr.setCustomProperty("qgeo3d/dem", f"{res['source']} · {res['cell']:g} {u} · heights {res['vdatum']}"
                              + (" in feet" if u == "ft" else ""))
        md = lyr.metadata()
        md.setAbstract(f"{res['source']} ({s.surface}), {res['cell']:g} {u} cells, heights in {res['vdatum']}"
                       + (" (feet)" if u == "ft" else "") + ". "
                       "Made by QGeo 3D.")
        lyr.setMetadata(md)
        prj.addMapLayer(lyr, False)
        grp.insertLayer(0, lyr)
        if res.get("original"):
            o = QgsRasterLayer(res["original"], base + " (original)", "gdal")
            if o.isValid():
                prj.addMapLayer(o, False)
                grp.addLayer(o).setItemVisibilityChecked(False)
        gaps = ""
        if res.get("filled") is not None:
            gaps = "; ".join(f"{nm} filled {sh:.0%}" if sh is not None else f"{nm} couldn't be read"
                             for nm, sh in res["filled"])
            gaps = f" ({gaps}" + (f"; {res['gaps']:.0%} still empty" if res.get("gaps", 0) > 0.001 else "") + ")"
        self.dock.plugin._msg(f"DEM added: {base} - {res['source']}{gaps}, {res['cell']:g} {u}, heights {res['vdatum']}"
                              + (" in feet" if u == "ft" else "") + " "
                              f"({res['path']}). It is a surface in the 3D view (Height ▸ On a surface).",
                              Qgis.MessageLevel.Success, 12)


def _disconnect(dlg):
    try:
        dlg.canvas.selectionChanged.disconnect(dlg._selChanged)
    except (TypeError, RuntimeError):
        pass


def open_dem_dialog(dock):
    dlg = DemDialog(dock)
    dlg.finished.connect(lambda _r: _disconnect(dlg))
    dlg.show()
    dock._demDlg = dlg                   # (kept while it is open)
    return dlg
