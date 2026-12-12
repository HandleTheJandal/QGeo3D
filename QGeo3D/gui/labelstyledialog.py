# -*- coding: utf-8 -*-
"""Label style of a layer's 3D labels: size, colour (one colour, or each label in its feature's QGIS colour),
bold, halo, a box behind the text, and whether overlapping labels are drawn. Changes show at once."""
from qgis.PyQt.QtCore import QTimer
from qgis.PyQt.QtGui import QColor
from qgis.PyQt.QtWidgets import (QCheckBox, QDialog, QDialogButtonBox, QFormLayout, QGroupBox, QHBoxLayout,
                                 QRadioButton, QSpinBox, QVBoxLayout, QWidget)

from . import layerlabels as LL


def _colour_button(hexcol):
    from qgis.gui import QgsColorButton
    b = QgsColorButton()
    b.setColor(QColor(hexcol))
    b.setAllowOpacity(False)
    b.setMinimumWidth(60)
    return b


class _KindBox(QGroupBox):
    """Controls for one kind of label ('ids' or 'vals')."""

    def __init__(self, title, st, changed, parent=None):
        super().__init__(title, parent)
        self.changed = changed
        f = QFormLayout(self)
        f.setFieldGrowthPolicy(QFormLayout.FieldGrowthPolicy.AllNonFixedFieldsGrow)
        self.sp = QSpinBox()
        self.sp.setRange(6, 48)
        self.sp.setSuffix(" px")
        f.addRow("Size", self.sp)
        self.rbOne = QRadioButton("One colour")
        self.rbMatch = QRadioButton("As the layer in QGIS")
        self.rbMatch.setToolTip("Each label in the colour its feature is drawn with (the pipe / symbol colour)")
        self.btCol = _colour_button(st["color"])
        w = QWidget()
        h = QHBoxLayout(w)
        h.setContentsMargins(0, 0, 0, 0)
        h.addWidget(self.rbOne)
        h.addWidget(self.btCol)
        h.addSpacing(12)
        h.addWidget(self.rbMatch)
        h.addStretch(1)
        f.addRow("Colour", w)
        self.ckBold = QCheckBox("Bold")
        f.addRow("", self.ckBold)
        self.spHalo = QSpinBox()
        self.spHalo.setRange(0, 8)
        self.spHalo.setSuffix(" px")
        self.spHalo.setSpecialValueText("none")
        self.btHalo = _colour_button(st["halo_color"])
        f.addRow("Halo (buffer)", self._row(self.spHalo, self.btHalo))
        self.ckBox = QCheckBox("Box behind the text")
        self.btBox = _colour_button(st["box_color"])
        self.spOp = QSpinBox()
        self.spOp.setRange(0, 100)
        self.spOp.setSuffix(" % opaque")
        f.addRow("Background", self._row(self.ckBox, self.btBox, self.spOp))
        self.ckOver = QCheckBox("Draw labels that overlap others")
        self.ckOver.setToolTip("Off: a label that would overlap one already drawn is left out")
        f.addRow("", self.ckOver)
        self.set(st)
        for sig in (self.sp.valueChanged, self.spHalo.valueChanged, self.spOp.valueChanged):
            sig.connect(lambda *_: self.changed())
        for sig in (self.rbOne.toggled, self.ckBold.toggled, self.ckBox.toggled, self.ckOver.toggled):
            sig.connect(lambda *_: self.changed())
        for b in (self.btCol, self.btHalo, self.btBox):
            b.colorChanged.connect(lambda *_: self.changed())

    @staticmethod
    def _row(*ws):
        w = QWidget()
        h = QHBoxLayout(w)
        h.setContentsMargins(0, 0, 0, 0)
        for x in ws:
            h.addWidget(x)
        h.addStretch(1)
        return w

    def set(self, st):
        for x in (self.sp, self.rbOne, self.rbMatch, self.btCol, self.ckBold, self.spHalo, self.btHalo, self.ckBox,
                  self.btBox, self.spOp, self.ckOver):
            x.blockSignals(True)
        self.sp.setValue(int(st["size"]))
        self.rbMatch.setChecked(bool(st["match"]))
        self.rbOne.setChecked(not st["match"])
        self.btCol.setColor(QColor(st["color"]))
        self.ckBold.setChecked(bool(st["bold"]))
        self.spHalo.setValue(int(st["halo"]))
        self.btHalo.setColor(QColor(st["halo_color"]))
        self.ckBox.setChecked(bool(st["box"]))
        self.btBox.setColor(QColor(st["box_color"]))
        self.spOp.setValue(int(st["box_opacity"]))
        self.ckOver.setChecked(bool(st["overlap"]))
        for x in (self.sp, self.rbOne, self.rbMatch, self.btCol, self.ckBold, self.spHalo, self.btHalo, self.ckBox,
                  self.btBox, self.spOp, self.ckOver):
            x.blockSignals(False)

    def get(self):
        return {"size": self.sp.value(), "color": self.btCol.color().name(), "match": self.rbMatch.isChecked(),
                "bold": self.ckBold.isChecked(), "halo": self.spHalo.value(),
                "halo_color": self.btHalo.color().name(), "box": self.ckBox.isChecked(),
                "box_color": self.btBox.color().name(), "box_opacity": self.spOp.value(),
                "overlap": self.ckOver.isChecked()}


class LabelStyleDialog(QDialog):

    def __init__(self, plugin, layer_id, parent=None):
        super().__init__(parent)
        from qgis.core import QgsProject
        self.plugin, self.lid = plugin, layer_id
        ml = QgsProject.instance().mapLayer(layer_id)
        self.line = LL.is_line(ml)
        st = LL.get(ml)
        self.setWindowTitle(f"Label style - {ml.name()}")
        v = QVBoxLayout(self)
        self.boxes = {}
        if self.line:
            self.boxes["ids"] = _KindBox("Hole IDs", st["style"]["ids"], self._soon, self)
            self.boxes["vals"] = _KindBox("Values", st["style"]["vals"], self._soon, self)
        else:
            self.boxes["vals"] = _KindBox("Labels", st["style"]["vals"], self._soon, self)
        for b in self.boxes.values():
            v.addWidget(b)
        bb = QDialogButtonBox(QDialogButtonBox.StandardButton.RestoreDefaults | QDialogButtonBox.StandardButton.Close)
        bb.rejected.connect(self.accept)
        bb.button(QDialogButtonBox.StandardButton.RestoreDefaults).clicked.connect(self._defaults)
        v.addWidget(bb)
        self._t = QTimer(self)
        self._t.setSingleShot(True)
        self._t.setInterval(150)
        self._t.timeout.connect(self._apply)

    def _soon(self):
        self._t.start()

    def _apply(self):
        try:
            self.plugin.layerLabels.change(self.lid, style={k: b.get() for k, b in self.boxes.items()})
        except Exception as e:
            from ..core.q2thook import log
            log(f"Label style: {e}")

    def _defaults(self):
        for k, b in self.boxes.items():
            b.set(LL.default_style(k, self.line))
        self._apply()


def edit_label_style(plugin, layer_id, parent=None):
    """Open (not modal: the 3D view can be turned while it is open) - one at a time."""
    old = getattr(plugin, "_labelStyleDlg", None)
    if old is not None:
        try:
            old.close()
        except RuntimeError:
            pass
    dlg = LabelStyleDialog(plugin, layer_id, parent)
    plugin._labelStyleDlg = dlg
    dlg.show()
    dlg.raise_()
    return dlg
