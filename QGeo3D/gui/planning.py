# -*- coding: utf-8 -*-
"""Drillhole planning panel (Section tab ▸ Drillhole planning).

Plan holes in the 3D view:
- from targets: click a point on a wireframe or a string vertex (anything that snaps); the collar is found up the
  hole on a surface (a DEM raster, a wireframe such as topography, or a fixed RL; with an offset above / below it)
  or at a fixed length back from the target; the hole can run on past the target;
- from collars: click the collar (dropped onto a surface if one is chosen), the hole runs azimuth / dip / length.
Lift and drift (degrees per 100 m or per 30 m) bend the hole; the target stays on it.

Holes are kept in a GeoPackage table 'planned_holes' (3D lines with the hole's values as fields): by default a new
GeoPackage of its own, or the strings GeoPackage. They are drawn in 3D, listed with the spacing to the nearest
other hole (imported drillholes and the other planned holes), and export as a collar sheet and, if wanted, a
down-hole survey table (CSV).
"""

import datetime
import json
import os

import numpy as np
from qgis.core import (Qgis, QgsCoordinateTransform, QgsFeature, QgsField, QgsFields, QgsGeometry, QgsLineString,
                       QgsPoint, QgsPointXY, QgsProject, QgsRasterLayer, QgsVectorFileWriter,
                       QgsVectorLayer)
from qgis.PyQt.QtCore import QObject, Qt, QTimer
from qgis.PyQt.QtWidgets import (QAbstractItemView, QButtonGroup, QComboBox, QDoubleSpinBox, QFileDialog,
                                 QGridLayout, QHeaderView, QLabel, QLineEdit, QMenu, QMessageBox, QPushButton,
                                 QRadioButton, QSpinBox, QTableWidget, QTableWidgetItem, QToolButton, QWidget)

from ..core import planning as PL
from ..core.compat import field_type
from ..core.q2thook import is_protected, log
from . import panelwidgets as P

_DBL, _STR = "double", "string"                  # core.compat.field_type kinds

TABLE = "planned_holes"
OVERLAY = "planned"
LABELS = "plannedIds"
COLOUR, SELECTED = "#ff8c00", (255, 255, 255)
PROJ_KEY = ("QGeo3D", "plannedGpkg")
FIELDS = (("hole_id", _STR), ("mode", _STR), ("collar_x", _DBL), ("collar_y", _DBL), ("collar_z", _DBL),
          ("azimuth", _DBL), ("dip", _DBL), ("length", _DBL), ("target_x", _DBL), ("target_y", _DBL),
          ("target_z", _DBL), ("target_depth", _DBL), ("past", _DBL), ("lift", _DBL), ("drift", _DBL),
          ("rate_per", _DBL), ("comment", _STR), ("changed", _STR),
          ("surf_kind", _STR), ("surf_ref", _STR), ("surf_name", _STR), ("surf_value", _DBL))
COLS = ("Hole", "East", "North", "RL", "Azimuth", "Dip", "Length", "Target depth", "Nearest (m)")


def _dspin(lo, hi, val, dec=1, step=1.0, suffix=""):
    s = QDoubleSpinBox()
    s.setRange(lo, hi)
    s.setDecimals(dec)
    s.setSingleStep(step)
    s.setValue(val)
    if suffix:
        s.setSuffix(suffix)
    s.setKeyboardTracking(False)
    return s


class Planner(QObject):
    def __init__(self, dock):
        super().__init__(dock)
        self.dock = dock
        self.holes = []
        self.path = None
        self.spacing = {}            # hole_id -> (nearest name, at-target distance, closest name, distance, depth)
        self._meshSurf = {}
        self._loading = False
        self._u = "m"

    # ------------------------------------------------------------------ UI
    def build(self, sec):
        self.lblFile = P.PathLabel("")
        bFile = QToolButton()
        bFile.setText("File")
        bFile.setPopupMode(QToolButton.ToolButtonPopupMode.InstantPopup)
        m = QMenu(bFile)
        m.addAction("New GeoPackage…", self.newFile)
        m.addAction("Open a GeoPackage…", self.openFile)
        m.addAction("Use the strings GeoPackage", self.useStringsFile)
        m.addSeparator()
        self.aLoadQ = m.addAction("Load into QGIS", self.loadIntoQgis)
        bFile.setMenu(m)
        bFile.setToolTip("Where planned holes are kept (table 'planned_holes'): a GeoPackage of their own (made "
                         "when the first hole is planned, unless you pick one), or the strings GeoPackage")
        sec.add(P.hrow(QLabel("Holes file"), self.lblFile, bFile, stretch_at=1))

        self.edPrefix = QLineEdit("PH")
        self.edPrefix.setToolTip("Hole names: this prefix + the next number (PH001, PH002 …)")
        self.spStart = QSpinBox()
        self.spStart.setRange(1, 999999)
        self.spStart.setValue(1)
        self.spStart.setToolTip("First number used with this prefix (later holes take the next free number)")
        sec.add(P.hrow(QLabel("Prefix"), self.edPrefix, QLabel("from"), self.spStart, None))

        self.rbTarget, self.rbCollar = QRadioButton("From targets"), QRadioButton("From collars")
        self.rbTarget.setChecked(True)
        self.rbTarget.setToolTip("Click targets (a wireframe, a string vertex …): the collar is found up the hole")
        self.rbCollar.setToolTip("Click collars: the hole runs from there at the azimuth, dip and length")
        g = QButtonGroup(sec)
        g.addButton(self.rbTarget)
        g.addButton(self.rbCollar)
        sec.add(P.hrow(self.rbTarget, self.rbCollar, None))

        grid = QGridLayout()
        grid.setHorizontalSpacing(6)
        grid.setVerticalSpacing(4)
        self.spAz = _dspin(0, 360, 90, 1, 5, "°")
        self.spAz.setWrapping(True)
        self.spDip = _dspin(-90, 90, -60, 1, 5, "°")
        self.spDip.setToolTip("Negative = down (−90 vertical)")
        bSecAz = QToolButton()
        bSecAz.setText("Section")
        bSecAz.setToolTip("Azimuth along the section line (click again for the other way)")
        bSecAz.clicked.connect(self.sectionAzimuth)
        grid.addWidget(QLabel("Azimuth"), 0, 0)
        grid.addWidget(self.spAz, 0, 1)
        grid.addWidget(bSecAz, 0, 2)
        grid.addWidget(QLabel("Dip"), 0, 3)
        grid.addWidget(self.spDip, 0, 4)

        self.lblCollar = QLabel("Collar on")
        self.cbSurf = QComboBox()
        self.cbSurf.setToolTip("Where the collar goes: on a DEM or a wireframe (topography) or a fixed RL - found up "
                               "the hole from the target - or a fixed length back from the target")
        self.cbSurf.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
        self.cbSurf.setMinimumContentsLength(12)
        self.lblVal = QLabel("Offset")
        self.spVal = _dspin(-100000, 100000, 0.0, 2, 1, " m")
        grid.addWidget(self.lblCollar, 1, 0)
        grid.addWidget(self.cbSurf, 1, 1, 1, 2)
        grid.addWidget(self.lblVal, 1, 3)
        grid.addWidget(self.spVal, 1, 4)

        self.lblLen = QLabel("Past target")
        self.spLen = _dspin(0, 10000, 20, 1, 5, " m")
        grid.addWidget(self.lblLen, 2, 0)
        grid.addWidget(self.spLen, 2, 1)

        self.spLift = _dspin(-50, 50, 0, 2, 0.5, "°")
        self.spLift.setToolTip("Lift: how fast the hole turns upward (negative: downward)")
        self.spDrift = _dspin(-50, 50, 0, 2, 0.5, "°")
        self.spDrift.setToolTip("Drift: how fast the hole turns clockwise (negative: anticlockwise)")
        self.cbPer = QComboBox()
        for t, v in PL.RATE_UNITS:
            self.cbPer.addItem(t, v)
        grid.addWidget(QLabel("Lift"), 3, 0)
        grid.addWidget(self.spLift, 3, 1)
        grid.addWidget(QLabel("Drift"), 3, 3)
        grid.addWidget(self.spDrift, 3, 4)
        grid.addWidget(QLabel("per"), 4, 3)
        grid.addWidget(self.cbPer, 4, 4)
        w = QWidget()
        w.setLayout(grid)
        sec.add(w)

        self.bPick = QPushButton(P.icon("add"), "Pick targets")
        self.bPick.setCheckable(True)
        self.bPick.setToolTip("Click in the 3D view: each click plans a hole (right-click or Esc ends)")
        self.bPick.toggled.connect(self.setPicking)
        sec.add(P.hrow(self.bPick, None))

        self.tbl = QTableWidget(0, len(COLS))
        self.tbl.setHorizontalHeaderLabels(COLS)
        self.tbl.verticalHeader().setVisible(False)
        self.tbl.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.tbl.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.tbl.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeMode.ResizeToContents)
        self.tbl.setMinimumHeight(140)
        self.tbl.itemSelectionChanged.connect(self._selChanged)
        self.tbl.itemDoubleClicked.connect(lambda _it: self.zoomSelected())
        self.tbl.setToolTip("Select holes to change them with the values above (a target-planned hole keeps its "
                            "target, a collar-planned hole its collar) · double-click zooms to a hole")
        sec.add(self.tbl)
        self.lblInfo = QLabel("")
        self.lblInfo.setProperty("role", "hint")
        self.lblInfo.setWordWrap(True)
        sec.add(self.lblInfo)

        bDel = QPushButton("Delete")
        bDel.clicked.connect(self.deleteSelected)
        bRen = QPushButton("Rename…")
        bRen.clicked.connect(self.renameSelected)
        bExp = QPushButton(P.icon("export"), "Export")
        em = QMenu(bExp)
        em.addAction("Collar sheet (CSV)…", lambda: self.export(False))
        em.addAction("Collar sheet and survey table (CSV)…", lambda: self.export(True))
        em.addSeparator()
        self.aPosDown = em.addAction("Positive dip = down")
        self.aPosDown.setCheckable(True)
        bExp.setMenu(em)
        sec.add(P.hrow(bDel, bRen, bExp, None))

        self.rbTarget.toggled.connect(self._modeChanged)
        for s in (self.spAz, self.spDip, self.spVal, self.spLen, self.spLift, self.spDrift):
            s.valueChanged.connect(self._valuesChanged)
        self.cbSurf.currentIndexChanged.connect(self._surfChanged)
        self.cbPer.currentIndexChanged.connect(self._valuesChanged)
        self._fillSurfaces()
        self._modeChanged()
        self._showFile()
        prj = QgsProject.instance()
        prj.readProject.connect(self._projectRead)
        prj.cleared.connect(self.projectCleared)
        prj.layersAdded.connect(lambda *_a: self._fillSurfaces())
        prj.layersRemoved.connect(lambda *_a: self._fillSurfaces())
        QTimer.singleShot(0, self.projectOpened)
        prj.crsChanged.connect(self._applyUnits)
        self._applyUnits()
        sec.toggled.connect(lambda on: on and self._fillSurfaces())

    def _applyUnits(self, *_a):
        """Lengths in the project's unit (feet in a US ft CRS): suffixes, column, rate units."""
        from ..core.units import unit
        try:
            u = unit()
            self._u = u
            for sp in (self.spVal, self.spLen):
                sp.setSuffix(f" {u}")
            self.tbl.setHorizontalHeaderItem(8, QTableWidgetItem(f"Nearest ({u})"))
            for i, (_t, v) in enumerate(PL.RATE_UNITS):
                self.cbPer.setItemText(i, f"°/{v:g} {u}")
            self.refresh()
        except RuntimeError:
            pass

    # ------------------------------------------------------------------ settings in the panel
    def _fillSurfaces(self):
        cb = getattr(self, "cbSurf", None)
        if cb is None:
            return
        try:
            cur = cb.currentData()
        except RuntimeError:
            return
        cb.blockSignals(True)
        cb.clear()
        for lyr in QgsProject.instance().mapLayers().values():
            if isinstance(lyr, QgsRasterLayer) and lyr.bandCount() == 1:
                cb.addItem(f"DEM: {lyr.name()}", ("dem", lyr.id()))
        for mid, mesh in self.dock.hook.meshes.items():
            cb.addItem(f"Wireframe: {mesh.name}", ("mesh", mid))
        cb.addItem("Fixed RL", ("rl", None))
        if self.rbTarget.isChecked():
            cb.addItem("Fixed length back from the target", ("len", None))
        else:
            cb.insertItem(0, "As clicked", ("none", None))
        # (not findData: with Qt 5 it only finds the very same tuple object, so a DEM or wireframe chosen - whose
        # entry is made anew each time - was lost for the first entry whenever the list was filled again)
        i = next((k for k in range(cb.count()) if cb.itemData(k) == cur), -1) if cur is not None else -1
        cb.setCurrentIndex(i if i >= 0 else 0)
        cb.blockSignals(False)
        self._surfLabels()

    def _surfLabels(self):
        k = (self.cbSurf.currentData() or ("none", None))[0]
        self.lblVal.setText({"rl": "RL", "len": "Length"}.get(k, "Offset"))
        self.spVal.setEnabled(k != "none")
        self.spVal.setToolTip({"rl": "RL of the collars", "len": "Length from the collar to the target"}.get(
            k, "Collar this far above the surface (negative: below)"))

    def _modeChanged(self, *_a):
        tgt = self.rbTarget.isChecked()
        self.lblLen.setText("Past target" if tgt else "Length")
        self.spLen.blockSignals(True)
        self.spLen.setValue(20.0 if tgt else 200.0)
        self.spLen.blockSignals(False)
        self.spLen.setToolTip("Metres drilled beyond the target" if tgt else "Hole length (collar to end of hole)")
        self.bPick.setText("Pick targets" if tgt else "Pick collars")
        self._fillSurfaces()
        if self.bPick.isChecked():
            self.setPicking(True)

    def _surfChanged(self, *_a):
        k, ref = self.cbSurf.currentData() or ("none", None)
        rows = self._selected()
        self.spVal.blockSignals(True)
        if rows:                                    # a hole picked: start from what it has now (no jump)
            self.spVal.setValue(self._holeValue(self.holes[rows[0]], k, ref))
        elif k == "len":
            self.spVal.setValue(200.0)
        elif k == "rl":
            self.spVal.setValue(self._defaultRL())
        else:
            self.spVal.setValue(0.0)
        self.spVal.blockSignals(False)
        self._surfLabels()
        self._valuesChanged()

    def _surfInfo(self):
        """Where the collar was put, kept with the hole: kind, layer / wireframe id, its name, and the offset /
        RL / length used."""
        k, ref = self.cbSurf.currentData() or ("none", None)
        return {"surf_kind": k, "surf_ref": ref, "surf_name": self.cbSurf.currentText(),
                "surf_value": float(self.spVal.value())}

    def _surfIndex(self, kind, ref):
        cb = self.cbSurf
        return next((i for i in range(cb.count())
                     if (cb.itemData(i) or (None, None))[0] == kind and (cb.itemData(i) or (None, None))[1] == ref), -1)

    def _showHoleSurface(self, h):
        """Put the hole's own collar choice and value in the panel (signals blocked)."""
        k, ref = h.get("surf_kind"), h.get("surf_ref")
        self.cbSurf.blockSignals(True)
        self.spVal.blockSignals(True)
        try:
            i = self._surfIndex(k, ref) if k else -1
            if i >= 0:
                self.cbSurf.setCurrentIndex(i)
                self.spVal.setValue(h.get("surf_value") or 0.0)
            else:                                   # planned before holes kept this, or its surface is gone
                cur = (self.cbSurf.currentData() or ("none", None))[0]
                self.spVal.setValue(self._holeValue(h, cur))
        finally:
            self.spVal.blockSignals(False)
            self.cbSurf.blockSignals(False)
        self._surfLabels()

    def _holeValue(self, h, kind, ref=None):
        """The value a hole has for a collar choice: its length to the target, its collar RL, or its own offset
        when it was planned on that very surface (else 0)."""
        if kind == "len":
            return round(h["target_depth"], 2)
        if kind == "rl":
            return round(h["collar"][2], 2)
        if kind in ("dem", "mesh") and h.get("surf_kind") == kind and h.get("surf_ref") == ref:
            return h.get("surf_value") or 0.0
        return 0.0

    def _defaultRL(self):
        h = self._selected()
        if h:
            return round(self.holes[h[0]]["collar"][2], 2)
        return 0.0

    def sectionAzimuth(self):
        s = self.dock.currentSection() if hasattr(self.dock, "currentSection") else None
        if s is None:
            self.dock.plugin._msg("Draw or turn on a section first.", Qgis.MessageLevel.Info, 4)
            return
        a = round(s.azimuth, 1) % 360.0
        if abs(((self.spAz.value() - a) + 180) % 360 - 180) < 0.05:
            a = (a + 180.0) % 360.0
        self.spAz.setValue(a)

    def surface(self):
        """(callable z(x, y) or None, kind, value)."""
        k, key = self.cbSurf.currentData() or ("none", None)
        v = self.spVal.value()
        if k == "dem":
            lyr = QgsProject.instance().mapLayer(key)
            if lyr is None:
                return None, k, v
            pr = lyr.dataProvider()
            dst = QgsProject.instance().crs()
            xf = QgsCoordinateTransform(dst, lyr.crs(), QgsProject.instance()) if lyr.crs() != dst else None

            def z(x, y):
                pt = QgsPointXY(x, y)
                if xf is not None:
                    pt = xf.transform(pt)
                val, ok = pr.sample(pt, 1)
                return float(val) if ok and val == val else None
            return z, k, v
        if k == "mesh":
            mesh = self.dock.hook.meshes.get(key)
            if mesh is None:
                return None, k, v
            ms = self._meshSurf.get(key)
            if ms is None or ms[0] is not mesh:
                ms = (mesh, PL.MeshSurface(mesh.vertices, mesh.triangles))
                self._meshSurf[key] = ms
            return ms[1], k, v
        if k == "rl":
            return PL.FlatSurface(v), k, 0.0
        return None, k, v

    def params(self):
        return dict(az=self.spAz.value(), dip=self.spDip.value(), lift=self.spLift.value(),
                    drift=self.spDrift.value(), per=float(self.cbPer.currentData() or 100.0))

    # ------------------------------------------------------------------ picking
    def setPicking(self, on):
        hook = self.dock.hook
        if on:
            self._fillSurfaces()
            what = "target" if self.rbTarget.isChecked() else "collar"
            msg = ("Plan holes: click a target (wireframe, string vertex …) for each hole · right-click or Esc ends"
                   if what == "target" else "Plan holes: click a collar for each hole · right-click or Esc ends")
            if not hook.js(f"!!(window.Q2T4 && Q2T4.startPlanPick({json.dumps(what)}, {json.dumps(msg)}))",
                           wait=True):
                self.dock.plugin._msg("Open the 3D view first.", Qgis.MessageLevel.Info, 4)
                self._mirror(False)
        else:
            hook.js("window.Q2T4 && Q2T4.stopPlanPick && Q2T4.stopPlanPick()")

    def _mirror(self, on):
        self.bPick.blockSignals(True)
        self.bPick.setChecked(bool(on))
        self.bPick.blockSignals(False)

    def onEvent(self, ev):
        t = ev.get("type")
        if t == "planMode":
            self._mirror(bool(ev.get("active")))
            return
        if t == "planPick":
            try:
                self.planAt(ev.get("p"), ev.get("what") or "target")
            except ValueError as e:
                self.dock.plugin._msg(f"Hole not planned: {e}", Qgis.MessageLevel.Warning, 6)
            except Exception as e:
                log(f"Planning: {e}")
                self.dock.plugin._msg(f"Hole not planned: {e}", Qgis.MessageLevel.Critical, 8)

    def planAt(self, p, what):
        if not self._ensureFile():
            return None
        prm = self.params()
        surf, k, v = self.surface()
        if what == "target":
            if k == "len":
                h = PL.from_target(p, prm["az"], prm["dip"], prm["lift"], prm["drift"], prm["per"], length=v,
                                   past=self.spLen.value())
            else:
                if surf is None:
                    raise ValueError("choose where the collar goes (a DEM, a wireframe or a fixed RL)")
                h = PL.from_target(p, prm["az"], prm["dip"], prm["lift"], prm["drift"], prm["per"], surface=surf,
                                   offset=v, past=self.spLen.value())
        else:
            h = PL.from_collar(p, prm["az"], prm["dip"], self.spLen.value(), prm["lift"], prm["drift"], prm["per"],
                               surface=surf if k in ("dem", "mesh", "rl") else None, offset=v)
        h.update(self._surfInfo())
        h["hole_id"] = PL.next_name(self.edPrefix.text().strip(), [x["hole_id"] for x in self.holes],
                                    self.spStart.value())
        h["comment"] = ""
        self.holes.append(h)
        self.save()
        self.refresh(select=[len(self.holes) - 1])
        c = h["collar"]
        self.dock.plugin._msg(f"{h['hole_id']}: collar {c[0]:,.1f} E {c[1]:,.1f} N {c[2]:,.1f} RL · "
                              f"{h['azimuth']:.1f}° / {h['dip']:.1f}° · {h['length']:,.1f} {self._u}",
                              Qgis.MessageLevel.Info, 5)
        return h

    # ------------------------------------------------------------------ editing selected holes
    def _selected(self):
        return sorted({i.row() for i in self.tbl.selectedIndexes()})

    def _selChanged(self):
        rows = self._selected()
        if rows and not self._loading:
            h = self.holes[rows[0]]
            self._loading = True
            try:
                self.spAz.setValue(h["azimuth"])
                self.spDip.setValue(h["dip"])
                self.spLift.setValue(h["lift"])
                self.spDrift.setValue(h["drift"])
                i = self.cbPer.findData(h["per"])
                if i >= 0:
                    self.cbPer.setCurrentIndex(i)
                (self.rbTarget if h["mode"] == "target" else self.rbCollar).setChecked(True)
                self.spLen.setValue(h["past"] if h["mode"] == "target" else h["length"])
                self._showHoleSurface(h)
            finally:
                self._loading = False
        self._info()
        self.draw()

    def _valuesChanged(self, *_a):
        if self._loading:
            return
        rows = self._selected()
        if not rows:
            return
        prm = self.params()
        surf, k, v = self.surface()
        bad = []
        for r in rows:
            h = self.holes[r]
            try:
                if h["mode"] == "target":
                    if k == "len":
                        n = PL.rebuild(h, fixed_length=True, length=v, past=self.spLen.value(), **prm)
                    elif surf is not None:
                        n = PL.rebuild(h, surface=surf, offset=v, past=self.spLen.value(), **prm)
                    else:
                        n = PL.rebuild(h, fixed_length=True, past=self.spLen.value(), **prm)
                else:
                    n = PL.rebuild(h, length=self.spLen.value(),
                                   surface=surf if k in ("dem", "mesh", "rl") else None, offset=v, **prm)
                n.update(self._surfInfo())
                self.holes[r] = n
            except ValueError as e:
                bad.append(f"{h['hole_id']}: {e}")
        self.save()
        self.refresh(select=rows)
        if bad:
            self.dock.plugin._msg("Not changed - " + "; ".join(bad[:3]), Qgis.MessageLevel.Warning, 6)

    def deleteSelected(self):
        rows = self._selected()
        if not rows:
            return
        names = ", ".join(self.holes[r]["hole_id"] for r in rows[:6]) + (" …" if len(rows) > 6 else "")
        if QMessageBox.question(self.dock, "QGeo 3D", f"Delete {len(rows)} planned hole(s)?\n{names}") != \
                QMessageBox.StandardButton.Yes:
            return
        for r in reversed(rows):
            del self.holes[r]
        self.save()
        self.refresh()

    def renameSelected(self):
        from qgis.PyQt.QtWidgets import QInputDialog
        rows = self._selected()
        if len(rows) != 1:
            self.dock.plugin._msg("Select one hole to rename.", Qgis.MessageLevel.Info, 4)
            return
        h = self.holes[rows[0]]
        name, ok = QInputDialog.getText(self.dock, "QGeo 3D", "Hole name", text=h["hole_id"])
        name = (name or "").strip()
        if not ok or not name or name == h["hole_id"]:
            return
        if any(x["hole_id"] == name for x in self.holes):
            self.dock.plugin._msg(f"{name} is already used.", Qgis.MessageLevel.Warning, 5)
            return
        h["hole_id"] = name
        self.save()
        self.refresh(select=rows)

    def zoomSelected(self):
        rows = self._selected()
        if not rows:
            return
        p = np.vstack([self.holes[r]["xyz"] for r in rows])
        c = (p.min(axis=0) + p.max(axis=0)) / 2
        r = max(float(np.linalg.norm(p.max(axis=0) - p.min(axis=0))) / 2, 10.0)
        self.dock.hook.js(f"window.Q2T4 && Q2T4.zoomToBox && Q2T4.zoomToBox({c.tolist()}, {r})")

    # ------------------------------------------------------------------ spacing
    def _drillSegments(self):
        out = {}
        for name, spec in self.dock.hook.overlays.items():
            if not str(name).startswith("drill:"):
                continue
            try:
                A, B = PL.segments_from_payload(json.loads(spec))
            except Exception:  # nosec B112 - a target that can't be read is skipped
                continue
            if len(A):
                out[name] = (A, B)
        return out

    def _spacing(self):
        """Per hole: nearest other hole at the target, and the closest approach along the hole."""
        self.spacing = {}
        if not self.holes:
            return
        drill = self._drillSegments()
        for i, h in enumerate(self.holes):
            xyz = h["xyz"]
            lo, hi = xyz.min(axis=0) - 300.0, xyz.max(axis=0) + 300.0
            groups = {}
            for name, (A, B) in drill.items():           # existing holes near this one (one group per hole set)
                m = ((np.minimum(A, B) <= hi) & (np.maximum(A, B) >= lo)).all(axis=1)
                if m.any():
                    groups[self.dock._dhLabel(name[6:]) if hasattr(self.dock, "_dhLabel") else name] = (A[m], B[m])
            for j, o in enumerate(self.holes):
                if j != i:
                    groups[o["hole_id"]] = PL.segments_of([o["xyz"]])
            n_at, d_at = PL.nearest(h["target"], groups)
            n_ca, d_ca, dep = PL.closest_approach(xyz, groups)
            self.spacing[h["hole_id"]] = (n_at, d_at, n_ca, d_ca, dep)

    def _info(self):
        rows = self._selected()
        if not self.holes:
            self.lblInfo.setText("")
            return
        tot = sum(h["length"] for h in self.holes)
        u = self._u
        txt = f"{len(self.holes)} hole(s), {tot:,.1f} {u} planned."
        if len(rows) == 1:
            h = self.holes[rows[0]]
            s = self.spacing.get(h["hole_id"])
            t = h["target"]
            txt += (f"\n{h['hole_id']}: target {t[0]:,.1f} E {t[1]:,.1f} N {t[2]:,.1f} RL at "
                    f"{h['target_depth']:,.1f} {u}")
            if h.get("surf_name"):
                gone = h.get("surf_kind") in ("dem", "mesh") and self._surfIndex(h["surf_kind"], h.get("surf_ref")) < 0
                txt += f" · collar on {h['surf_name']}" + (" (no longer in the project)" if gone else "")
            if s and s[1] is not None:
                txt += f"\nNearest at the target: {s[0]} {s[1]:,.1f} {u}"
                if s[3] is not None:
                    txt += f" · closest along the hole: {s[2]} {s[3]:,.1f} {u} at {s[4]:,.0f} {u}"
        self.lblInfo.setText(txt)

    # ------------------------------------------------------------------ list and 3D
    def refresh(self, select=None):
        self._spacing()
        tb = self.tbl
        self._loading = True
        try:
            tb.setRowCount(len(self.holes))
            for r, h in enumerate(self.holes):
                c = h["collar"]
                s = self.spacing.get(h["hole_id"])
                vals = (h["hole_id"], f"{c[0]:,.1f}", f"{c[1]:,.1f}", f"{c[2]:,.1f}", f"{h['azimuth']:.1f}",
                        f"{h['dip']:.1f}", f"{h['length']:,.1f}", f"{h['target_depth']:,.1f}",
                        f"{s[1]:,.1f}" if s and s[1] is not None else "")
                for k, v in enumerate(vals):
                    it = QTableWidgetItem(v)
                    if k:
                        it.setTextAlignment(int(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter))
                    if k == 8 and s and s[0]:
                        it.setToolTip(f"Nearest at the target: {s[0]}"
                                      + (f"\nClosest along the hole: {s[2]} {s[3]:,.1f} {self._u} at "
                                         f"{s[4]:,.0f} {self._u}"
                                         if s[3] is not None else ""))
                    tb.setItem(r, k, it)
            if select is not None:
                tb.clearSelection()
                from qgis.PyQt.QtCore import QItemSelectionModel
                F = QItemSelectionModel.SelectionFlag
                for r in select:
                    if 0 <= r < len(self.holes):
                        tb.selectionModel().select(tb.model().index(r, 0), F.Select | F.Rows)
        finally:
            self._loading = False
        self._info()
        self.draw()

    def draw(self):
        hook = self.dock.hook
        if not self.holes:
            hook.setOverlay(OVERLAY, None)
            hook.setLabels(LABELS, None)
            return
        from ..core.strings import polyline_payload
        sel = set(self._selected())
        cols = [SELECTED if i in sel else (255, 140, 0) for i in range(len(self.holes))]
        hook.setOverlay(OVERLAY, polyline_payload([h["xyz"] for h in self.holes], COLOUR, snap="ends", point_size=7,
                                                  line_colors=cols))
        hook.setLabels(LABELS, {"items": [{"p": list(h["collar"]), "text": h["hole_id"], "color": COLOUR}
                                          for h in self.holes], "size": 11})

    # ------------------------------------------------------------------ the GeoPackage
    def _showFile(self):
        self.lblFile.setText(self.path or "a new GeoPackage when the first hole is planned")
        with_file = bool(self.path and os.path.exists(self.path))
        if hasattr(self, "aLoadQ"):
            self.aLoadQ.setEnabled(with_file)

    def _defaultPath(self):
        prj = QgsProject.instance()
        base = os.path.splitext(os.path.basename(prj.fileName()))[0] if prj.fileName() else ""
        folder = prj.homePath() or (self.dock._defaultSaveDir() if hasattr(self.dock, "_defaultSaveDir") else "")
        return os.path.join(folder or os.path.expanduser("~"), f"{base + ' ' if base else ''}planned holes.gpkg")

    def _ensureFile(self):
        if self.path:
            return True
        return self.newFile()

    def newFile(self):
        p = self.dock._pickSave("New GeoPackage for planned holes", self._defaultPath()) \
            if hasattr(self.dock, "_pickSave") else QFileDialog.getSaveFileName(
                self.dock, "New GeoPackage for planned holes", self._defaultPath(), "GeoPackage (*.gpkg)")[0]
        if not p:
            return False
        if not p.lower().endswith(".gpkg"):
            p += ".gpkg"
        self._setPath(p, load=os.path.exists(p))
        if not self.holes or not self._hasTable(p):
            self.save()
        return True

    def openFile(self):
        p, _ = QFileDialog.getOpenFileName(self.dock, "GeoPackage with planned holes",
                                           os.path.dirname(self.path or self._defaultPath()), "GeoPackage (*.gpkg)")
        if p:
            self._setPath(p, load=True)

    def useStringsFile(self):
        sp = getattr(self.dock.store, "path", None)
        if not sp:
            self.dock.plugin._msg("No strings GeoPackage yet.", Qgis.MessageLevel.Info, 4)
            return
        self._setPath(sp, load=self._hasTable(sp))
        if not self._hasTable(sp):
            self.save()

    def _setPath(self, p, load=True):
        self.path = p
        QgsProject.instance().writeEntry(PROJ_KEY[0], PROJ_KEY[1], p)
        if load:
            self.holes = self._read(p)
        self._showFile()
        self.refresh()

    @staticmethod
    def _hasTable(p):
        if not p or not os.path.exists(p):
            return False
        lyr = QgsVectorLayer(f"{p}|layername={TABLE}", "t", "ogr")
        return lyr.isValid()

    def _projectRead(self, *_a):
        QTimer.singleShot(0, self.projectOpened)

    def projectOpened(self):
        p, ok = QgsProject.instance().readEntry(PROJ_KEY[0], PROJ_KEY[1], "")
        if ok and p and os.path.exists(p):
            if p != self.path:
                try:
                    self.path = p
                    self.holes = self._read(p)
                    self._showFile()
                    self.refresh()
                except RuntimeError:             # the panel is gone (the plugin was reloaded)
                    pass

    def projectCleared(self):
        self.path = None
        self.holes = []
        self.spacing = {}
        self._meshSurf = {}
        try:
            self._showFile()
            self.refresh()
        except RuntimeError:
            pass

    def _read(self, p):
        lyr = QgsVectorLayer(f"{p}|layername={TABLE}", "planned", "ogr")
        if not lyr.isValid():
            return []
        out = []
        for f in lyr.getFeatures():
            try:
                g = lambda k, dflt=0.0: f[k] if f.fieldNameIndex(k) >= 0 and f[k] is not None and f[k] == f[k] \
                    else dflt                                                                   # noqa: E731
                tgt = (g("target_x"), g("target_y"), g("target_z"))
                h = PL.make_hole((g("collar_x"), g("collar_y"), g("collar_z")), tgt, g("azimuth"), g("dip"),
                                 g("length"), g("target_depth"), g("lift"), g("drift"), g("rate_per", 100.0),
                                 str(g("mode", "collar")), g("past"), str(g("hole_id", "")))
                h["comment"] = str(g("comment", "") or "")
                h["surf_kind"] = str(g("surf_kind", "") or "") or None
                h["surf_ref"] = str(g("surf_ref", "") or "") or None
                h["surf_name"] = str(g("surf_name", "") or "")
                h["surf_value"] = float(g("surf_value", 0.0) or 0.0)
                out.append(h)
            except Exception as e:
                log(f"Planned hole not read: {e}")
        return out

    def save(self):
        """Write every planned hole to the table (replacing it)."""
        p = self.path
        if not p:
            return False
        if is_protected(p):
            self.dock.plugin._msg(f"{os.path.dirname(p)} is a protected folder: planned holes not saved.",
                                  Qgis.MessageLevel.Warning, 8)
            return False
        crs = QgsProject.instance().crs()
        mem = QgsVectorLayer(f"LineStringZ?crs={crs.authid()}", TABLE, "memory")
        flds = QgsFields()
        for n, t in FIELDS:
            flds.append(QgsField(n, field_type(t)))
        mem.dataProvider().addAttributes(flds)
        mem.updateFields()
        now = datetime.datetime.now().isoformat(timespec="seconds")
        feats = []
        for h in self.holes:
            f = QgsFeature(mem.fields())
            f.setGeometry(QgsGeometry(QgsLineString([QgsPoint(*map(float, q)) for q in h["xyz"]])))
            c, t = h["collar"], h["target"]
            f.setAttributes([h["hole_id"], h["mode"], c[0], c[1], c[2], h["azimuth"], h["dip"], h["length"],
                             t[0], t[1], t[2], h["target_depth"], h["past"], h["lift"], h["drift"], h["per"],
                             h.get("comment", "") or "", now, h.get("surf_kind") or "", h.get("surf_ref") or "",
                             h.get("surf_name") or "", float(h.get("surf_value") or 0.0)])
            feats.append(f)
        mem.dataProvider().addFeatures(feats)
        o = QgsVectorFileWriter.SaveVectorOptions()
        o.driverName = "GPKG"
        o.layerName = TABLE
        o.fileEncoding = "UTF-8"
        o.actionOnExistingFile = (QgsVectorFileWriter.ActionOnExistingFile.CreateOrOverwriteLayer if os.path.exists(p)
                                  else QgsVectorFileWriter.ActionOnExistingFile.CreateOrOverwriteFile)
        res = QgsVectorFileWriter.writeAsVectorFormatV3(mem, p, QgsProject.instance().transformContext(), o)
        if res[0] != QgsVectorFileWriter.WriterError.NoError:
            self.dock.plugin._msg(f"Planned holes not saved: {res[1]}", Qgis.MessageLevel.Critical, 10)
            return False
        for lyr in QgsProject.instance().mapLayers().values():          # loaded into QGIS: show the change
            if isinstance(lyr, QgsVectorLayer) and self._reads(lyr):
                lyr.dataProvider().reloadData()
                lyr.triggerRepaint()
        self._showFile()
        return True

    def _reads(self, lyr):
        try:
            src = lyr.source()
            path = src.split("|")[0]
            return (os.path.normcase(os.path.abspath(path)) == os.path.normcase(os.path.abspath(self.path or ""))
                    and f"layername={TABLE}" in src)
        except Exception:
            return False

    def loadIntoQgis(self):
        if not self.path or not self._hasTable(self.path):
            return
        if any(isinstance(lyr, QgsVectorLayer) and self._reads(lyr)
               for lyr in QgsProject.instance().mapLayers().values()):
            self.dock.plugin._msg("The planned holes are already in QGIS.", Qgis.MessageLevel.Info, 4)
            return
        lyr = QgsVectorLayer(f"{self.path}|layername={TABLE}", "Planned holes", "ogr")
        if lyr.isValid():
            QgsProject.instance().addMapLayer(lyr)

    # ------------------------------------------------------------------ export
    def export(self, with_survey):
        if not self.holes:
            self.dock.plugin._msg("No planned holes to export.", Qgis.MessageLevel.Info, 4)
            return
        rows = self._selected()
        holes = [self.holes[r] for r in rows] if len(rows) > 1 else self.holes
        start = os.path.splitext(self.path or self._defaultPath())[0] + " collars.csv"
        p, _ = QFileDialog.getSaveFileName(self.dock, "Collar sheet (CSV)", start, "CSV (*.csv)")
        if not p:
            return
        if not p.lower().endswith(".csv"):
            p += ".csv"
        if is_protected(p):
            self.dock.plugin._msg(f"{os.path.dirname(p)} is a protected folder: nothing written.",
                                  Qgis.MessageLevel.Warning, 8)
            return
        pos = self.aPosDown.isChecked()
        PL.write_csv(p, PL.collar_fields(self._u), PL.collar_rows(holes, pos))
        written = [p]
        if with_survey:
            sp = p[:-4] + (" survey.csv" if not p.lower().endswith(" collars.csv") else "")
            if p.lower().endswith(" collars.csv"):
                sp = p[: -len(" collars.csv")] + " survey.csv"
            PL.write_csv(sp, PL.SURVEY_FIELDS, PL.survey_rows(holes, pos))
            written.append(sp)
        self.dock.plugin._msg(f"{len(holes)} hole(s) written: " + " and ".join(os.path.basename(w) for w in written),
                              Qgis.MessageLevel.Success, 6)
