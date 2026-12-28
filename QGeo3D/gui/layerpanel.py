# -*- coding: utf-8 -*-
"""The panel's page for whatever is picked in the 3D window's layer list (QGIS 4).

Pick a row on the left and the tab on the right shows what that kind of thing can be given: a block model
gets the Blocks page (colour by, filters, display); a vector layer its 3D style (draw as, height, sizes,
colour, opacity) and labels; a surface its drape, opacity, detail and sides; a wireframe its colour, opacity
and triangle edges. This is the page for everything but block models (those keep the Blocks page, see
dock.showContext). The same choices are on each row's right-click menu (gui/layermenu.py); 'More' opens it."""
from qgis.PyQt.QtCore import Qt
from qgis.PyQt.QtGui import QColor, QCursor
from qgis.PyQt.QtWidgets import (QCheckBox, QComboBox, QDoubleSpinBox, QFormLayout, QLabel, QPushButton, QSpinBox,
                                 QVBoxLayout, QWidget)
from qgis.core import Qgis, QgsProject
from qgis.gui import QgsColorButton

from ..core.q2thook import log
from . import panelwidgets as P
from . import q2tlayers as Q


class LayerPanel(QWidget):

    def __init__(self, dock):
        super().__init__(dock)
        self.dock = dock
        self.lay = QVBoxLayout(self)
        self.lay.setContentsMargins(8, 8, 8, 8)
        self.lay.setSpacing(6)
        self.title = QLabel("")
        self.title.setWordWrap(True)
        self.title.setTextFormat(Qt.TextFormat.RichText)
        self.bMore = QPushButton("More ▾")
        self.bMore.setToolTip("Everything else for this row: show / hide, zoom, export, where it came from …\n"
                              "(the same menu as a right-click on it in the 3D layer list)")
        self.bMore.clicked.connect(self._more)
        self.lay.addLayout(P.hrow(self.title, self.bMore, stretch_at=0))
        self.body = None
        self.current = None
        self._wfLive = None
        dock.hook.__dict__.setdefault("_styleWatchers", []).append(self._meshStyled)
        self.lay.addStretch(1)
        self.show_for(None, None)

    # ------------------------------------------------------------------ plumbing
    @property
    def plugin(self):
        return self.dock.plugin

    def _window(self):
        return self.plugin._q2tAlive()

    def _msg(self, what, e):
        self.plugin._msg(f"{what}: {e}", Qgis.MessageLevel.Warning, 10)

    def _more(self):
        try:
            w = self._window()
            if w is None:
                return
            m = self.plugin._layerListMenuFor(w.ui.treeView.currentIndex())
            if m is not None:
                m.exec(QCursor.pos())
        except Exception as e:
            self._msg("Layer menu", e)

    def _set_body(self, widget):
        sDh = getattr(self.dock, "sDh", None)
        if self.body is not None and sDh is not None and self.body.isAncestorOf(sDh):
            self.dock.dhSectionBack()               # lent to this page: give it back before the page is cleared
        if self.body is not None:
            self.lay.removeWidget(self.body)
            self.body.setParent(None)
            self.body.deleteLater()
        self.body = widget
        if widget is not None:
            P.fit_combos(widget)                    # (a long layer / raster name must not widen the panel)
            self.lay.insertWidget(1, widget)

    def refresh(self):
        if self.current:
            self.show_for(*self.current)

    def show_for(self, kind, key):
        """kind: 'vector' / 'surface' (key = layer id), 'wf' (wireframe id), 'other' (key = text), or None."""
        self.current = (kind, key) if kind else None
        self.bMore.setVisible(bool(kind) and kind != "none")
        try:
            w = self._window()
            if kind == "vector" and w is not None:
                return self._vector(w, key)
            if kind == "surface" and w is not None:
                return self._surface(w, key)
            if kind == "wf":
                return self._wireframe(key)
            if kind == "drill":
                return self._drill(key)
            if kind == "cloud":
                return self._cloud(key)
        except Exception as e:
            log(f"Layer page: {e}")
        self.title.setText("<b>Layer</b>" if kind != "other" else f"<b>{key}</b>")
        self._set_body(P.hint("Click a layer or object in the 3D window's layer list (left) to see its colour, "
                              "filter and display settings here." if kind != "other" else
                              "Nothing to set here for this row - right-click it, or use More, for what it can do."))

    # ------------------------------------------------------------------ vector layers
    def _vector(self, w, lid):
        from .style3d import Style3DDialog
        from . import layerlabels as LL
        lyr = w.settings.getLayer(lid)
        ml = QgsProject.instance().mapLayer(lid)
        if lyr is None or ml is None:
            return self.show_for("other", "Layer")
        geom = {1: "points", 2: "lines", 3: "polygons"}.get(lyr.type, "layer")
        self.title.setText(f"<b>{lyr.name}</b><br><span style='color:gray'>QGIS layer · {geom}"
                           f"{'' if lyr.visible else ' · not shown in 3D'}</span>")
        box = QWidget()
        v = QVBoxLayout(box)
        v.setContentsMargins(0, 0, 0, 0)
        style = Style3DDialog(box, w, lyr, embedded=True)
        v.addWidget(style)
        mgr = getattr(self.plugin, "layerLabels", None)
        if mgr is not None:
            st = LL.get(ml)
            f = QFormLayout()
            f.setFieldGrowthPolicy(QFormLayout.FieldGrowthPolicy.AllNonFixedFieldsGrow)
            cb = QComboBox()
            cb.addItem("(none)", None)
            for n in LL.field_names(ml):
                cb.addItem(n, n)
            cb.setCurrentIndex(max(0, cb.findData(st["field"])) if st["field"] else 0)
            cb.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
            cb.currentIndexChanged.connect(lambda *_: self._label(lid, field=cb.currentData()))
            cb.currentIndexChanged.connect(lambda *_: cv.setChecked(bool(cb.currentData())))
            cv = QCheckBox("Values" if LL.is_line(ml) else "Show")
            cv.setChecked(bool(st["field"] and st["vals"]))
            cv.setToolTip("Turn the labels off and on; the field stays chosen")
            cv.toggled.connect(lambda on: self._label(lid, vals=on))
            bs = QPushButton("Style…")
            bs.setToolTip("Size, colour (or the layer's QGIS colours), bold, halo, box")
            bs.clicked.connect(lambda: self._labelStyle(lid))
            if LL.is_line(ml):
                ck = QCheckBox("Hole IDs")
                ck.setChecked(st["ids"])
                ck.setToolTip("The hole ID at the top of each hole")
                ck.toggled.connect(lambda on: self._label(lid, ids=on))
                cb.setToolTip("A field's value half way along each interval")
                f.addRow("Labels", P.hrow(ck, cv, cb, bs, stretch_at=2))
            else:
                cb.setToolTip("Label each feature with this field")
                f.addRow("Labels", P.hrow(cv, cb, bs, stretch_at=1))
            v.addLayout(f)
            v.addWidget(P.hint("Labels show while the layer is ticked in the 3D layer list."))
        self._set_body(box)

    def _labelStyle(self, lid):
        try:
            from .labelstyledialog import edit_label_style
            edit_label_style(self.plugin, lid, self)
        except Exception as e:
            self._msg("Label style", e)

    def _label(self, lid, **ch):
        try:
            self.plugin.layerLabels.change(lid, **ch)
        except Exception as e:
            self._msg("Labels", e)

    # ------------------------------------------------------------------ surfaces
    def _surface(self, w, lid):
        lyr = w.settings.getLayer(lid)
        st = Q.surface_state(w, lid)
        if lyr is None or st is None:
            return self.show_for("other", "Layer")
        self.title.setText(f"<b>{lyr.name}</b><br><span style='color:gray'>"
                           f"{'Flat plane' if st['plane'] else 'Surface'}"
                           f"{'' if lyr.visible else ' · not shown in 3D'}</span>")

        def change(**ch):
            try:
                Q.surface_change(w, lid, **ch)
            except Exception as e:
                self._msg(f"3D surface {lyr.name}", e)

        box = QWidget()
        f = QFormLayout(box)
        f.setContentsMargins(0, 0, 0, 0)
        f.setFieldGrowthPolicy(QFormLayout.FieldGrowthPolicy.AllNonFixedFieldsGrow)
        cb = QComboBox()
        for did, name, _t in st["drapes"]:
            cb.addItem(name, did)
        cb.setCurrentIndex(max(0, cb.findData(st["drape"])))
        cb.setToolTip("What is draped on the surface. Add the QGIS map, one colour or chosen layers from More ▸ Drape.")
        cb.setEnabled(len(st["drapes"]) > 1)
        cb.currentIndexChanged.connect(lambda *_: change(drape=cb.currentData()))
        f.addRow("Drape", cb)
        sp = QSpinBox()
        sp.setRange(0, 100)
        sp.setSuffix(" %")
        sp.setValue(int(st["opacity"]))
        sp.editingFinished.connect(lambda: change(opacity=sp.value()))
        f.addRow("Opacity", P.hrow(sp, None))
        if st["plane"]:
            lv = QDoubleSpinBox()
            lv.setRange(-1e6, 1e6)
            lv.setDecimals(1)
            try:
                lv.setValue(float(st["altitude"]))
            except ValueError:
                lv.setValue(0.0)
            from ..core.units import unit as _unit
            lv.setSuffix(f" {_unit()} RL")
            lv.editingFinished.connect(lambda: change(altitude=f"{lv.value():g}"))
            f.addRow("Level", P.hrow(lv, None))
        if not st["plane"]:
            ht = QComboBox()
            ht.addItem("From the grid's values (an elevation)", "grid")
            ht.addItem("Flat at an RL (geophysics, depth slice, image)", "flat")
            ht.setCurrentIndex(1 if st.get("flat") is not None else 0)
            ht.setToolTip("A DEM's values are heights. Anything else - a geophysics grid, a depth slice, a map - "
                          "is drawn flat at an RL with itself draped on it.")
            rl = QDoubleSpinBox()
            rl.setRange(-1e6, 1e6)
            rl.setDecimals(1)
            from ..core.units import unit as _unit
            rl.setSuffix(f" {_unit()} RL")
            rl.setValue(st["flat"] if st.get("flat") is not None else Q.flat_rl_guess(w, lyr.mapLayer))
            rl.setEnabled(st.get("flat") is not None)

            def height(_i=None):
                flat = ht.currentData() == "flat"
                rl.setEnabled(flat)
                change(flat=rl.value() if flat else None)
            ht.currentIndexChanged.connect(height)
            rl.editingFinished.connect(lambda: ht.currentData() == "flat" and change(flat=rl.value()))
            f.addRow("Height", ht)
            f.addRow("", P.hrow(rl, None))
        if not st["plane"] and st["detail"] is not None and st.get("flat") is None:
            dt = QSpinBox()
            dt.setRange(1, 6)
            dt.setValue(int(st["detail"]))
            dt.setToolTip("1 = coarse and fast … 6 = finest and slowest")
            dt.editingFinished.connect(lambda: change(detail=dt.value()))
            f.addRow("Detail", P.hrow(dt, None))
        ck = QCheckBox("Sides and base")
        ck.setChecked(st["sides"])
        ck.setToolTip("Close the surface in with sides down to a base, as a block")
        ck.toggled.connect(lambda on: change(sides=on))
        f.addRow("", ck)
        self._set_body(box)

    # ------------------------------------------------------------------ wireframes
    def _drill(self, lid):
        """Drillholes drawn by QGeo 3D (an import, or a layer used as drillholes): colour by a field, tubes,
        hole ID and value labels - the panel's drillhole section, shown here."""
        from qgis.core import QgsProject
        ml = QgsProject.instance().mapLayer(lid)
        if ml is None:
            return self.show_for("other", "Drillholes")
        self.title.setText(f"<b>{ml.name()}</b><br><span style='color:gray'>Drillholes · colour, tubes and "
                           "labels in the 3D view</span>")
        box = QWidget()
        v = QVBoxLayout(box)
        v.setContentsMargins(0, 0, 0, 0)
        self._set_body(box)
        self.dock.dhSectionInto(v, lid)

    def _cloud(self, lid):
        """A QGIS point cloud layer drawn by QGeo 3D: colour by, log scale, dot size, point budget."""
        from .hostedpc import BY_QGIS
        ml = QgsProject.instance().mapLayer(lid)
        if ml is None:
            return self.show_for("other", "Point cloud")
        hp = self.dock.hostedPc
        st = hp.style(ml)
        cloud = hp._clouds.get(lid)
        shown = hp.shown(lid)
        tot = f" · {len(cloud['xyz']):,} of {cloud['total']:,} points" if cloud else ""
        self.title.setText(f"<b>{ml.name()}</b><br><span style='color:gray'>QGIS layer · point cloud{tot}"
                           f"{'' if shown else ' · not shown in 3D'}</span>")
        box = QWidget()
        f = QFormLayout(box)
        f.setContentsMargins(0, 0, 0, 0)
        cb = QComboBox()
        if cloud is not None:
            for k, lab in hp.choices(ml):
                cb.addItem(lab, k)
        else:
            cb.addItem("As the layer's QGIS style", BY_QGIS)
            cb.addItem("Elevation", "Z")
            if st["by"] not in (BY_QGIS, "Z"):
                cb.addItem(st["by"], st["by"])
        cb.setCurrentIndex(max(0, cb.findData(st["by"])))
        if cloud is None:
            cb.setToolTip("Tick the layer to read it: then its attributes are offered too")
        f.addRow("Colour by", cb)
        ck = QCheckBox("Log scale (conductivity, resistivity, grades)")
        ck.setChecked(st["log"])
        free = lambda: cb.currentData() not in (BY_QGIS, "RGB", "Classification", "Z")  # noqa: E731
        ck.setEnabled(free())
        cb.currentIndexChanged.connect(lambda *_: ck.setEnabled(free()))
        f.addRow("", ck)
        sp = QDoubleSpinBox()
        sp.setRange(0.5, 20)
        sp.setDecimals(1)
        sp.setSuffix(" px")
        sp.setSpecialValueText("as QGIS")
        sp.setMinimum(0.0)
        sp.setValue(float(st["size"] or 0.0))
        sp.setToolTip("Dot size on screen; 'as QGIS' takes the layer's own point size")
        f.addRow("Dot size", P.hrow(sp, None))
        mx = QSpinBox()
        mx.setRange(10000, 20000000)
        mx.setSingleStep(250000)
        mx.setGroupSeparatorShown(True)
        mx.setValue(int(st["max"]))
        mx.setToolTip("Large clouds are thinned evenly to this many points (read again when it changes)")
        f.addRow("Show up to", P.hrow(mx, QLabel("points")))
        bt = QPushButton("Apply")

        def apply():
            try:
                hp.setStyle(ml, by=cb.currentData() or BY_QGIS, log=ck.isEnabled() and ck.isChecked(),
                            size=sp.value() or None, max=mx.value())
                self.show_for("cloud", lid)
            except Exception as e:
                self._msg("Point cloud style", e)
        bt.clicked.connect(apply)
        f.addRow("", P.hrow(bt, None))
        f.addRow(P.hint("Colours from the QGIS style follow its Symbology (classification, ramp, RGB); "
                        "other choices colour from the file's own values."))
        self._set_body(box)

    def _wireframe(self, mid):
        hook = self.dock.hook
        m = hook.meshes.get(mid)
        if m is None:
            return self.show_for("other", "Wireframe")
        st = hook.meshStyle(mid)
        self.title.setText(f"<b>{m.name}</b><br><span style='color:gray'>Wireframe · {len(m.triangles):,} triangles"
                           f"{' · hidden' if mid in hook.hiddenMeshes else ''}</span>")
        box = QWidget()
        f = QFormLayout(box)
        f.setContentsMargins(0, 0, 0, 0)
        bt = QgsColorButton()
        bt.setColor(QColor(st.get("color") or "#d9a441"))
        bt.colorChanged.connect(lambda c: hook.setMeshStyle(mid, color=c.name()))
        f.addRow("Colour", P.hrow(bt, None))
        sp = QSpinBox()
        sp.setRange(5, 100)
        sp.setSingleStep(5)
        sp.setSuffix(" %")
        sp.setValue(int(round(100 * float(st.get("opacity", 1.0)))))
        sp.valueChanged.connect(lambda v: hook.setMeshStyle(mid, opacity=v / 100.0))
        f.addRow("Opacity", P.hrow(sp, None))
        ck = QCheckBox("Triangle edges")
        ck.setChecked(bool(st.get("edges", True)))
        ck.setEnabled(self.dock.cbEdges.isChecked())
        ck.setToolTip("This wireframe's triangle edges" if self.dock.cbEdges.isChecked() else
                      "Triangle edges are off for all wireframes (Objects tab)")
        ck.toggled.connect(lambda on: hook.setMeshStyle(mid, edges=on))
        f.addRow("", ck)
        self._set_body(box)
        self._wfLive = (mid, bt, sp, ck)

    def _meshStyled(self, mid):
        """The wireframe shown here was restyled somewhere (right-click menu, a redraw after an edit): the page's
        colour, opacity and edges follow, in place."""
        live = getattr(self, "_wfLive", None)
        if not live or live[0] != mid:
            return
        _m, bt, sp, ck = live
        st = self.dock.hook.meshStyle(mid)
        try:
            for w, set_ in ((bt, lambda: bt.setColor(QColor(st.get("color") or "#d9a441"))),
                            (sp, lambda: sp.setValue(int(round(100 * float(st.get("opacity", 1.0)))))),
                            (ck, lambda: ck.setChecked(bool(st.get("edges", True))))):
                w.blockSignals(True)
                try:
                    set_()
                finally:
                    w.blockSignals(False)
        except RuntimeError:                        # the page was rebuilt for another row
            self._wfLive = None
