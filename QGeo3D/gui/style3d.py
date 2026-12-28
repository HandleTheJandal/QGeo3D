# -*- coding: utf-8 -*-
"""3D style… - how one QGIS vector layer is drawn in the 3D view (QGIS 4 / Qgis2threejs 3.x).

One box in place of Qgis2threejs' layer properties: what to draw the layer as, where its height comes from,
its sizes, colour and opacity (the same choices as the layer's right-click menu, gui/layermenu.py). It
writes Qgis2threejs' own layer settings (gui/q2tlayers.py), which are saved with the project."""
from qgis.PyQt.QtGui import QColor
from qgis.PyQt.QtCore import Qt
from qgis.PyQt.QtWidgets import (QComboBox, QDialog, QDialogButtonBox, QDoubleSpinBox, QFormLayout, QLabel,
                                 QLineEdit, QMessageBox, QVBoxLayout)
from qgis.gui import QgsColorButton

from . import panelwidgets as P
from . import q2tlayers as Q


class Style3DDialog(QDialog):

    def __init__(self, parent, window, layer, embedded=False):
        """window: the Qgis2threejs window; layer: its Layer object (from window.settings).
        embedded: used as a plain widget inside the panel (gui/layerpanel.py) - an Apply button only."""
        super().__init__(parent)
        self._embedded = bool(embedded)
        if embedded:
            self.setWindowFlags(Qt.WindowType.Widget)
        self.w, self.layerId = window, layer.layerId
        self.layer = layer
        self.setWindowTitle(f"3D style - {layer.name}")
        self.resize(430, 0)
        props = layer.properties or Q.default_props(window, layer)
        self.props = dict(props)
        st = Q.describe(layer, props)

        lay = QVBoxLayout(self)
        if embedded:
            lay.setContentsMargins(0, 0, 0, 0)
        f = QFormLayout()
        f.setFieldGrowthPolicy(QFormLayout.FieldGrowthPolicy.AllNonFixedFieldsGrow)
        lay.addLayout(f)

        self.cbObj = QComboBox()
        for name, label in Q.object_types(layer.type):
            self.cbObj.addItem(label, name)
        i = self.cbObj.findData(st["obj"])
        self.cbObj.setCurrentIndex(max(0, i))
        f.addRow("Draw as", self.cbObj)

        # height
        self.cbZ = QComboBox()
        self.cbZ.setToolTip("Where the layer's height comes from")
        f.addRow("Height", self.cbZ)
        self.leLevel = QLineEdit(st["level"])
        self.leLevel.setToolTip("RL in map units: a number, a field name or a QGIS expression")
        self.lblLevel = QLabel("RL")
        f.addRow(self.lblLevel, self.leLevel)

        # sizes (radius, thickness, height ... as the object type names them)
        self.sizeRows = []
        for i in range(Q.MAX_GEOM):
            lab, le = QLabel(""), QLineEdit()
            le.setToolTip("A number in map units, a field name or a QGIS expression")
            f.addRow(lab, le)
            self.sizeRows.append((lab, le))
        self._sizes0 = list(st["sizes"])
        self._obj0 = st["obj"]

        # colour
        self.cbCol = QComboBox()
        self.cbCol.addItem("From the QGIS style", "qgis")
        self.cbCol.addItem("One colour", "fixed")
        if st["colour"] == "other":
            self.cbCol.addItem("As it is now (kept)", "other")
        self.btCol = QgsColorButton()
        self.btCol.setColor(QColor(st["colour"]) if st["colour"].startswith("#") else QColor("#c060ff"))
        self.cbCol.setCurrentIndex(self.cbCol.findData("fixed" if st["colour"].startswith("#") else st["colour"]))
        f.addRow("Colour", P.hrow(self.cbCol, self.btCol, stretch_at=0))

        # opacity
        self.cbOp = QComboBox()
        self.cbOp.addItem("From the QGIS style", "qgis")
        self.cbOp.addItem("Set", "fixed")
        self.spOp = QDoubleSpinBox()
        self.spOp.setRange(0, 100)
        self.spOp.setDecimals(0)
        self.spOp.setSuffix(" %")
        self._opText = None
        from .hostedwf import hosted_opacity
        self._hostedOp = hosted_opacity(layer.layerId) if hasattr(layer, "layerId") else None
        if self._hostedOp is not None:            # QGeo 3D draws this layer: its opacity is the QGIS layer's
            st = dict(st, opacity=str(self._hostedOp))
        if st["opacity"] == "qgis":
            self.spOp.setValue(100)
        else:
            try:
                self.spOp.setValue(float(st["opacity"]))
            except ValueError:                   # an expression on fields: kept unless changed here
                self._opText = st["opacity"]
                self.cbOp.addItem("As it is now (kept)", "other")
        self.cbOp.setCurrentIndex(self.cbOp.findData("qgis" if st["opacity"] == "qgis" else
                                                     "other" if self._opText else "fixed"))
        f.addRow("Opacity", P.hrow(self.cbOp, self.spOp, stretch_at=0))

        lay.addWidget(P.hint("Unticked categories, filters and visibility come from QGIS. These settings are "
                             "saved with the project."))
        if embedded:
            bb = QDialogButtonBox(QDialogButtonBox.StandardButton.Apply)
        else:
            bb = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Apply |
                                  QDialogButtonBox.StandardButton.Cancel)
            bb.accepted.connect(self._ok)
            bb.rejected.connect(self.reject)
        bb.button(QDialogButtonBox.StandardButton.Apply).clicked.connect(self.apply)
        lay.addLayout(P.hrow(None, bb))

        self._zWanted = st["z"]
        self._demWanted = st["dem"]
        self.cbObj.currentIndexChanged.connect(self._objChanged)
        self.cbZ.currentIndexChanged.connect(self._zChanged)
        self.cbCol.currentIndexChanged.connect(lambda *_: self.btCol.setVisible(self.cbCol.currentData() == "fixed"))
        self.cbOp.currentIndexChanged.connect(lambda *_: self.spOp.setVisible(self.cbOp.currentData() == "fixed"))
        self.btCol.setVisible(self.cbCol.currentData() == "fixed")
        self.spOp.setVisible(self.cbOp.currentData() == "fixed")
        self._objChanged(first=True)

    # ------------------------------------------------------------ rows that depend on the choices
    def _objChanged(self, _i=None, first=False):
        obj = self.cbObj.currentData()
        # height choices for this object type
        cur = self._zWanted if first else (self.cbZ.currentData() or (None, None))[0]
        dem = self._demWanted if first else (self.cbZ.currentData() or (None, None))[1]
        self.cbZ.blockSignals(True)
        self.cbZ.clear()
        if Q.has_z(self.layer) and Q.supports_z(self.layer.type, obj):
            self.cbZ.addItem("The layer's own Z", ("own", None))
        for lid, name, shown in Q.dem_layers(self.w):
            self.cbZ.addItem(f"On the surface: {name}" + ("" if shown else "  (not shown in 3D)"), ("dem", lid))
        self.cbZ.addItem("A fixed RL", ("fixed", None))
        want = -1
        for k in range(self.cbZ.count()):
            z, lid = self.cbZ.itemData(k)
            if z == cur and (z != "dem" or lid == dem or dem is None):
                want = k
                break
        if want < 0 and obj == "Overlay":                    # draped: the first surface
            want = next((k for k in range(self.cbZ.count()) if self.cbZ.itemData(k)[0] == "dem"), -1)
        self.cbZ.setCurrentIndex(max(0, want))
        self.cbZ.blockSignals(False)
        self._zChanged()
        # sizes
        items = Q.geom_items(self.w, self.layer.type, obj, self.layer)
        same = first or obj == self._obj0
        for i, (lab, le) in enumerate(self.sizeRows):
            on = i < len(items)
            lab.setVisible(on)
            le.setVisible(on)
            if on:
                lab.setText(str(items[i].get("name", "Size")))
                old = self._sizes0[i] if same and i < len(self._sizes0) else ""
                dv = items[i].get("defVal", 0)
                le.setText(old or (f"{dv:g}" if isinstance(dv, (int, float)) else str(dv)))
        self._nSizes = len(items)
        self.adjustSize()

    def _zChanged(self, _i=None):
        z = (self.cbZ.currentData() or ("fixed", None))[0]
        self.lblLevel.setVisible(z == "fixed")
        self.leLevel.setVisible(z == "fixed")

    # ------------------------------------------------------------ result
    def choices(self):
        z, dem = self.cbZ.currentData() or ("fixed", None)
        ch = {"obj": self.cbObj.currentData(), "z": z, "dem": dem, "level": self.leLevel.text().strip() or "0",
              "sizes": [le.text() if i < self._nSizes else "" for i, (_lab, le) in enumerate(self.sizeRows)]}
        c = self.cbCol.currentData()
        if c == "qgis":
            ch["colour"] = "qgis"
        elif c == "fixed":
            ch["colour"] = self.btCol.color().name()
        o = self.cbOp.currentData()
        if o == "qgis":
            ch["opacity"] = "qgis"
        elif o == "fixed":
            ch["opacity"] = f"{self.spOp.value():g}"
        return ch

    def apply(self):
        try:
            lyr = self.w.settings.getLayer(self.layerId)
            if lyr is None:
                QMessageBox.information(self, "3D style", "This layer is no longer in the 3D view's layer list.")
                return False
            ch = self.choices()
            if getattr(self, "_hostedOp", None) is not None:
                from .hostedwf import hosted_opacity
                op = ch.pop("opacity", None)
                if op not in (None, "qgis"):
                    hosted_opacity(self.layerId, float(op))
            props = Q.normalize(self.w, lyr, Q.build(lyr, self.props, ch))
            Q.apply(self.w, self.layerId, props)
            self.props = dict(props)
            d = Q.describe(lyr, props)
            self._sizes0, self._obj0 = d["sizes"], d["obj"]
            return True
        except Exception as e:
            QMessageBox.warning(self, "3D style", f"The 3D style could not be applied: {e}")
            return False

    def reject(self):
        if not self._embedded:               # (Esc in the panel must not close the page)
            super().reject()

    def _ok(self):
        if self.apply():
            self.accept()


def open_for(parent, window, layer_id):
    """Show the dialog for a QGIS layer id. Returns False when the layer has no 3D style (not a vector layer
    Qgis2threejs lists)."""
    lyr = window.settings.getLayer(layer_id) if window is not None else None
    if lyr is None or lyr.type not in Q.VECTOR or lyr.mapLayer is None:
        return False
    Style3DDialog(parent, window, lyr).exec()
    return True
