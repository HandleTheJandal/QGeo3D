# -*- coding: utf-8 -*-
"""Where an opened file's objects go: a local (mine) grid tied to real coordinates, and flat lines / points draped
onto a surface (a DEM or a wireframe). Kept per file in the QGIS project, so the file opens the same way next
time; the file itself is never changed.

Applies to files opened through the object list (dock.openOmf): .omf, .dxf / .dwg, .ts .pl .vs .vo, .stl .ply .off,
.xyz."""
import contextlib
import json
import os

import numpy as np
from qgis.core import Qgis, QgsCoordinateReferenceSystem, QgsProject
from qgis.PyQt.QtCore import Qt
from qgis.PyQt.QtWidgets import (QAbstractItemView, QCheckBox, QComboBox, QDialog, QDialogButtonBox,
                                 QDoubleSpinBox, QFormLayout, QHBoxLayout, QLabel, QMenu, QPushButton, QTableWidget,
                                 QTableWidgetItem, QVBoxLayout)

from ..core import localgrid as LG

SCOPE, ENTRY = "QGeo3D", "placements"



def _pop(bar, item):
    """Take a message off the bar if QGIS hasn't deleted it already (it closes itself after its timeout)."""
    from qgis.PyQt import sip
    try:
        if not sip.isdeleted(item):
            bar.popWidget(item)
    except Exception:  # nosec B110 - gone already
        pass

def _norm(p):
    return os.path.normcase(os.path.abspath(p or ""))


def _all():
    s, _ok = QgsProject.instance().readEntry(SCOPE, ENTRY, "")
    try:
        return json.loads(s) if s else {}
    except ValueError:
        return {}


def get(path):
    return _all().get(_norm(path), {})


def _put(path, d):
    a = _all()
    if d:
        a[_norm(path)] = d
    else:
        a.pop(_norm(path), None)
    QgsProject.instance().writeEntry(SCOPE, ENTRY, json.dumps(a))


def _crs(s):
    c = QgsCoordinateReferenceSystem(s or "")
    if not c.isValid() and s:
        c = QgsCoordinateReferenceSystem.fromWkt(s)
    return c


def _crs_str(c):
    return c.authid() or c.toWkt()


# ------------------------------------------------------------------ applied while a file is opened
def place_elements(path, els):
    """The tie (if any) applied to the elements read from the file: (elements, the CRS they are now in or None)."""
    t = get(path).get("tie")
    if not t:
        return els, None
    p = t["params"]
    s = float(np.hypot(p["a"], p["b"]))
    for e in els:
        k = e.get("kind")
        if k in ("surface", "lines", "points") and e.get("vertices") is not None and len(e["vertices"]):
            e["vertices"] = LG.apply(p, e["vertices"])
        elif k == "blocks":
            e["origin"] = LG.apply(p, np.asarray(e["origin"], float).reshape(1, 3))[0]
            e["rot"] = LG.rotate_axes(p, e["rot"])
            if abs(s - 1.0) > 1e-12:
                e["xyz"] = np.asarray(e["xyz"], float) * [s, s, 1.0]
                e["size"] = np.asarray(e["size"], float) * [s, s, 1.0]
    return els, _crs(t["crs"])


def drape_polys(dock, path, polys):
    """Lines / points (project CRS) with their heights from the file's drape surface: (polys, (off, total)) - or
    (polys, None) when the file isn't draped. Lines get points added every `step` metres so they follow the ground."""
    d = get(path).get("drape")
    if not d:
        return polys, None
    from .saveheights import height_fn
    f = height_fn(dock, tuple(d["surface"]), float(d.get("offset", 0.0)), src_crs=QgsProject.instance().crs())
    out, off, tot = [], 0, 0
    step = float(d.get("step", 0.0))
    for poly in polys:
        q = np.array(LG.densify(poly, step) if len(poly) > 1 else poly, float, copy=True)
        for i in range(len(q)):
            z = f(float(q[i, 0]), float(q[i, 1]))
            tot += 1
            if z is None:
                off += 1
            else:
                q[i, 2] = z
        out.append(q)
    return out, (off, tot)


def hint(dock, path, els):
    """After a file is opened: offer to tie it (coordinates near 0,0) and / or drape it (flat lines or points, with a
    surface to drape on)."""
    pl = get(path)
    xy = [np.asarray(e["vertices"], float) for e in els
          if e.get("kind") in ("surface", "lines", "points") and e.get("vertices") is not None and len(e["vertices"])]
    if not xy:
        return
    v = np.vstack(xy)
    local = not pl.get("tie") and LG.looks_local(v)
    vec = [np.asarray(e["vertices"], float) for e in els
           if e.get("kind") in ("lines", "points") and e.get("vertices") is not None and len(e["vertices"])]
    from .saveheights import surfaces
    flat = not pl.get("drape") and bool(vec) and float(np.abs(np.vstack(vec)[:, 2]).max()) == 0.0 and \
        bool(surfaces(dock))
    if not (local or flat):
        return
    name = os.path.basename(path)
    bits = (["its coordinates look like a local grid (near 0,0)"] if local else []) + \
        (["its lines / points are flat (all at RL 0)"] if flat else [])
    bar = dock.plugin.iface.messageBar()
    item = bar.createMessage("QGeo 3D", f"{name}: {' and '.join(bits)}.")
    if local:
        b = QPushButton("Tie to real coordinates…")
        b.clicked.connect(lambda: (_pop(bar, item), tie_dialog(dock, path)))
        item.layout().addWidget(b)
    if flat:
        b = QPushButton("Drape onto a surface…")
        b.clicked.connect(lambda: (_pop(bar, item), drape_dialog(dock, path)))
        item.layout().addWidget(b)
    bar.pushWidget(item, Qgis.MessageLevel.Info, 30)


# ------------------------------------------------------------------ opening again with the new placement
def _imports_of(dock, path):
    n = _norm(path)
    return [(k, v) for k, v in list(getattr(dock, "imports", {}).items()) if _norm(v.get("path")) == n]


def reopen(dock, path, crs=None):
    """Take the file's objects out of the 3D view and open the same ones again (its placement applied)."""
    from ..core import asciiformats, omf1
    items = _imports_of(dock, path)
    if not items:
        dock.plugin._msg(f"{os.path.basename(path)}: nothing of it is in the 3D view.", Qgis.MessageLevel.Info, 6)
        return None
    crs0 = crs or items[0][1].get("crs")
    names = set()
    for k, v in items:
        if k in dock.hook.blockModels:
            names.add(dock.hook.blockModels[k].name)
            dock.hook.removeBlocks(k)
        elif k in dock.hook.meshes:
            names.add(dock.hook.meshes[k].name)
            dock.hook.removeMesh(k)
        elif str(k).startswith("omf:"):
            names.add(str(k).split(":", 2)[2])
            dock.hook.setOverlay(k, None)
        dock.imports.pop(k, None)
    R = omf1 if path.lower().endswith(".omf") else asciiformats
    uids = [u for u, nm, *_r in R.summary(path) if nm in names]
    t = get(path).get("tie")
    return dock.openOmf(path, _crs(t["crs"]) if t else crs0, uids=uids or None)


def add_menu(dock, m, path):
    """The file's Placement submenu."""
    pl = get(path)
    sub = m.addMenu("Placement")
    sub.setToolTipsVisible(True)
    a = sub.addAction("Tie local grid to real coordinates…" + ("  (tied)" if pl.get("tie") else ""),
                      lambda: tie_dialog(dock, path))
    a.setToolTip("Pairs of points known in both grids (picked in the 3D view or typed) give the shift and "
                 "rotation (and scale) that put this file in real coordinates")
    a = sub.addAction("Drape onto a surface…" + ("  (draped)" if pl.get("drape") else ""),
                      lambda: drape_dialog(dock, path))
    a.setToolTip("Lines and points take their heights from a DEM or wireframe")
    if pl:
        sub.addSeparator()
        if pl.get("tie"):
            sub.addAction("Remove the tie (back to the file's own coordinates)", lambda: _clear(dock, path, "tie"))
        if pl.get("drape"):
            sub.addAction("Remove the drape (heights as drawn)", lambda: _clear(dock, path, "drape"))
    return sub


def _clear(dock, path, what):
    pl = dict(get(path))
    old = pl.pop(what, None)
    _put(path, pl)
    crs = _crs(old.get("orig_crs")) if what == "tie" and old and old.get("orig_crs") else None
    reopen(dock, path, crs)


# ------------------------------------------------------------------ drape
def drape_dialog(dock, path):
    from .saveheights import surfaces
    srfs = surfaces(dock)
    if not srfs:
        dock.plugin._msg("Add a DEM (a single-band raster) to the project or a wireframe to the 3D view first.",
                         Qgis.MessageLevel.Info, 8)
        return None
    d = get(path).get("drape") or {}
    dlg = QDialog(dock)
    dlg.setWindowTitle(f"Drape {os.path.basename(path)}")
    f = QFormLayout(dlg)
    f.addRow(QLabel("Lines and points take their heights from the surface (wireframes / faces keep theirs). "
                    "The file isn't changed."))
    cb = QComboBox()
    for lab, key in srfs:
        cb.addItem(lab, key)
        if list(key) == list(d.get("surface") or []):
            cb.setCurrentIndex(cb.count() - 1)
    f.addRow("Surface", cb)
    off = QDoubleSpinBox()
    off.setRange(-10000, 10000)
    off.setDecimals(2)
    off.setValue(float(d.get("offset", 0.0)))
    off.setSuffix(" m")
    off.setToolTip("Added to the surface's RL (e.g. -1 to sit just under the ground)")
    f.addRow("Offset", off)
    st = QDoubleSpinBox()
    st.setRange(0, 1000)
    st.setDecimals(1)
    st.setValue(float(d.get("step", 10.0)))
    st.setSuffix(" m")
    st.setSpecialValueText("vertices only")
    st.setToolTip("A point is added along lines at least this often, so long straight lines follow the ground "
                  "(0: only the drawn vertices get heights)")
    f.addRow("Follow the ground every", st)
    bb = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel)
    bb.button(QDialogButtonBox.StandardButton.Ok).setText("Drape")
    bb.accepted.connect(dlg.accept)
    bb.rejected.connect(dlg.reject)
    f.addRow(bb)
    if dlg.exec() != QDialog.DialogCode.Accepted:
        return None
    pl = dict(get(path))
    pl["drape"] = {"surface": list(cb.currentData()), "offset": off.value(), "step": st.value()}
    _put(path, pl)
    return reopen(dock, path)


# ------------------------------------------------------------------ tie
class TieDialog(QDialog):
    """Point pairs local <-> real (picked in the 3D view, snapping to string vertices, or typed) -> the fit."""
    COLS = ("Local E", "Local N", "Real E", "Real N", "Error (m)")

    def __init__(self, dock, path):
        super().__init__(dock)
        from qgis.gui import QgsProjectionSelectionWidget
        self.dock, self.path = dock, path
        self.setWindowTitle(f"Tie {os.path.basename(path)} to real coordinates")
        self.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose, True)
        self.fitted = None
        self._picking = None
        lay = QVBoxLayout(self)
        lay.addWidget(QLabel(
            "Find two or more points you can see in both: a drill collar, a grid peg, a survey line's end, a road "
            "corner.<br>For each pair click <b>Pick local</b> and click the point on this file's objects in the 3D "
            "view, then <b>Pick real</b> and click the same point on data already in real coordinates (or type "
            "the numbers).<br>Picks snap to string vertices. Three or more pairs show how well they agree."))
        self.tbl = QTableWidget(0, len(self.COLS))
        self.tbl.setHorizontalHeaderLabels(self.COLS)
        self.tbl.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.tbl.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self.tbl.itemChanged.connect(lambda *_a: self._fit())
        lay.addWidget(self.tbl)
        row = QHBoxLayout()
        for text, slot in (("Add pair", self._add), ("Pick local", lambda: self._pick("local")),
                           ("Pick real", lambda: self._pick("real")), ("Remove pair", self._remove)):
            b = QPushButton(text)
            b.clicked.connect(slot)
            row.addWidget(b)
        lay.addLayout(row)
        f = QFormLayout()
        self.crsW = QgsProjectionSelectionWidget()
        pc = QgsProject.instance().crs()
        t = get(path).get("tie") or {}
        self.crsW.setCrs(_crs(t["crs"]) if t.get("crs") else pc)
        self.crsW.setToolTip("The coordinate system the real coordinates are in (the file's objects are placed in it)")
        self.crsW.crsChanged.connect(lambda *_a: self._fit())
        f.addRow("Real coordinates in", self.crsW)
        self.cbScale = QCheckBox("Fit a scale too (otherwise 1:1 - usual for a metric mine grid)")
        self.cbScale.setChecked(bool(t.get("scale")))
        self.cbScale.toggled.connect(lambda *_a: self._fit())
        f.addRow("", self.cbScale)
        lay.addLayout(f)
        self.lblFit = QLabel("")
        self.lblFit.setWordWrap(True)
        lay.addWidget(self.lblFit)
        self.bb = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel)
        self.bb.button(QDialogButtonBox.StandardButton.Ok).setText("Apply")
        self.bb.accepted.connect(self._apply)
        self.bb.rejected.connect(self.reject)
        lay.addWidget(self.bb)
        for pr in t.get("pairs") or []:
            self._add(pr)
        if not self.tbl.rowCount():
            self._add()
            self._add()
        self.resize(620, 420)
        self._fit()

    # rows
    def _add(self, vals=None):
        self.tbl.blockSignals(True)
        r = self.tbl.rowCount()
        self.tbl.insertRow(r)
        for c in range(5):
            it = QTableWidgetItem("" if not vals or c >= 4 or vals[c] is None else f"{vals[c]:.3f}")
            if c == 4:
                it.setFlags(it.flags() & ~Qt.ItemFlag.ItemIsEditable)
            self.tbl.setItem(r, c, it)
        self.tbl.blockSignals(False)
        self.tbl.selectRow(r)

    def _remove(self):
        r = self.tbl.currentRow()
        if r >= 0:
            self.tbl.removeRow(r)
            self._fit()

    def _num(self, r, c):
        try:
            return float(self.tbl.item(r, c).text().replace(",", ""))
        except (AttributeError, ValueError):
            return None

    def pairs(self):
        out = []
        for r in range(self.tbl.rowCount()):
            v = [self._num(r, c) for c in range(4)]
            out.append(v)
        return out

    # picking in the 3D view
    def _pick(self, which):
        r = self.tbl.currentRow()
        if r < 0:
            self._add()
            r = self.tbl.currentRow()
        self._picking = (which, r)
        msg = (f"Tie: click the point on {os.path.basename(self.path)}'s objects" if which == "local"
               else "Tie: click the same point on data in real coordinates") + " · Esc cancels"
        if not self.dock.hook.js(f"!!(window.Q2T4 && Q2T4.startPlanPick('tie', {json.dumps(msg)}))", wait=True):
            self._picking = None
            self.dock.plugin._msg("Open the 3D view first.", Qgis.MessageLevel.Info, 4)

    def onEvent(self, ev):
        if ev.get("type") == "planMode" and not ev.get("active"):
            self._picking = None
            return
        if ev.get("type") != "planPick" or self._picking is None:
            return
        which, r = self._picking
        self._picking = None
        self.dock.hook.js("window.Q2T4 && Q2T4.stopPlanPick && Q2T4.stopPlanPick()")
        from ..core.crs import transform_xyz
        p = np.array([ev.get("p")], float)
        prj = QgsProject.instance().crs()
        if which == "local":                          # back to the file's own numbers
            items = _imports_of(self.dock, self.path)
            cur = items[0][1].get("crs") if items else prj
            q = transform_xyz(p, prj, cur)
            t = get(self.path).get("tie")
            if t:
                q = LG.inverse(t["params"], q)
            cols = (0, 1)
        else:
            q = transform_xyz(p, prj, self.crsW.crs())
            cols = (2, 3)
        if r >= self.tbl.rowCount():
            return
        self.tbl.blockSignals(True)
        self.tbl.item(r, cols[0]).setText(f"{q[0, 0]:.3f}")
        self.tbl.item(r, cols[1]).setText(f"{q[0, 1]:.3f}")
        self.tbl.blockSignals(False)
        self._fit()
        self.raise_()
        self.activateWindow()

    # the fit
    def _fit(self):
        full = [(r, v) for r, v in enumerate(self.pairs()) if None not in v]
        self.tbl.blockSignals(True)
        for r in range(self.tbl.rowCount()):
            self.tbl.item(r, 4).setText("")
        self.fitted = None
        ok = self.bb.button(QDialogButtonBox.StandardButton.Ok)
        try:
            if len(full) < 2:
                raise ValueError(f"{len(full)} complete pair(s) - two or more are needed")
            p = LG.fit([v[:2] for _r, v in full], [v[2:] for _r, v in full], scale=self.cbScale.isChecked())
            for (r, _v), e in zip(full, p["residuals"]):
                self.tbl.item(r, 4).setText(f"{e:.2f}")
            self.fitted = p
            txt = (f"Rotation {p['rotation']:+.4f}°  ·  shift E {p['tx']:,.2f}  N {p['ty']:,.2f}  ·  "
                   f"scale {p['scale']:.6f}")
            if len(full) >= 3:
                txt += f"  ·  RMS error {p['rms']:.2f} m"
            elif not self.cbScale.isChecked():
                txt += f"  (the two pairs alone would give scale {p['free_scale']:.6f})"
            if len(full) == 2:
                txt += "<br>Two pairs always fit exactly: add a third to check them."
            if abs(p["free_scale"] - 1) > 0.01:
                txt += ("<br><b>The points disagree on scale by more than 1 %</b> - check the pairs (same points, "
                        "in the right order) or the units (feet?).")
            self.lblFit.setText(txt)
            ok.setEnabled(True)
        except ValueError as e:
            self.lblFit.setText(str(e))
            ok.setEnabled(False)
        finally:
            self.tbl.blockSignals(False)

    def _apply(self):
        if self.fitted is None:
            return
        p = self.fitted
        old = get(self.path)
        items = _imports_of(self.dock, self.path)
        have = items and items[0][1].get("crs") is not None
        orig = (old.get("tie") or {}).get("orig_crs") or (_crs_str(items[0][1]["crs"]) if have else "")
        pl = dict(old)
        pl["tie"] = {"params": {k: float(p[k]) for k in ("a", "b", "tx", "ty")}, "crs": _crs_str(self.crsW.crs()),
                     "scale": self.cbScale.isChecked(), "pairs": [v for v in self.pairs() if None not in v],
                     "rotation": p["rotation"], "rms": p["rms"], "orig_crs": orig}
        _put(self.path, pl)
        self.accept()
        reopen(self.dock, self.path)
        self.dock.plugin._msg(f"{os.path.basename(self.path)} tied: rotation {p['rotation']:+.4f}°, scale "
                              f"{p['scale']:.6f}" + (f", RMS {p['rms']:.2f} m" if len(pl['tie']['pairs']) > 2 else ""),
                              Qgis.MessageLevel.Success, 10)

    def done(self, r):
        if self._picking is not None:
            with contextlib.suppress(Exception):
                self.dock.hook.js("window.Q2T4 && Q2T4.stopPlanPick && Q2T4.stopPlanPick()")
        if getattr(self.dock, "_tieDlg", None) is self:
            self.dock._tieDlg = None
        super().done(r)


def tie_dialog(dock, path):
    old = getattr(dock, "_tieDlg", None)
    if old is not None:
        with contextlib.suppress(RuntimeError):
            old.close()
    dlg = TieDialog(dock, path)
    dock._tieDlg = dlg
    dlg.setModal(False)
    dlg.show()
    return dlg


__all__ = ["get", "place_elements", "drape_polys", "hint", "reopen", "add_menu", "tie_dialog", "drape_dialog",
           "QMenu"]
