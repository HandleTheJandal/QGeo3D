# -*- coding: utf-8 -*-
"""Drillholes ▸ Colours…: edit the colour classes of a drillhole interval layer (ranges or categories),
go back to QGeo 3D's own classes, or take the style of the layer in QGIS."""
import re

from qgis.PyQt.QtCore import Qt
from qgis.PyQt.QtGui import QColor
from qgis.PyQt.QtWidgets import (QAbstractItemView, QColorDialog, QComboBox, QDialog, QDialogButtonBox, QHeaderView,
                                 QLabel, QMessageBox, QPushButton, QTableWidget, QTableWidgetItem, QVBoxLayout)

from ..core import bmstyle
from . import panelwidgets as P


def _txt(v):
    return "" if v is None else (f"{v:g}" if isinstance(v, float) else str(v))


# a label QGeo 3D wrote for a range ("0.1 – 0.5", "< 0.1", "≥ 10"): rewritten when From / To change
_AUTO = re.compile(r"^\s*(<|≥|>=|>)?\s*-?[\d.]+(e-?\d+)?(\s*[–-]\s*-?[\d.]+(e-?\d+)?)?\s*$", re.I)


def _f(s):
    s = s.strip().replace(",", "")
    return None if s == "" else float(s)


class DhStyleDialog(QDialog):

    def __init__(self, dock, layer, field):
        super().__init__(dock)
        self.dock, self.layer, self.field = dock, layer, field
        self.setWindowTitle(f"Drillhole colours - {layer.name()} ▸ {field}")
        self.resize(520, 440)
        lay = QVBoxLayout(self)
        self.cbKind = QComboBox()
        self.cbKind.addItem("Ranges (graduated)", "range")
        self.cbKind.addItem("Values (categorized)", "cat")
        lay.addLayout(P.hrow(QLabel(f"<b>{field}</b>"), None, self.cbKind))
        self.tbl = QTableWidget(0, 4)
        self.tbl.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.tbl.verticalHeader().setVisible(False)
        self.tbl.cellDoubleClicked.connect(self._cellDouble)
        lay.addWidget(self.tbl, 1)
        lay.addWidget(P.hint("Double-click a colour to change it · leave From / To empty for an open end · "
                             "a value left empty means 'all other values'. '-' and '<x' count as 0, '>x' as x."))
        bAdd = P.tool("/symbologyAdd.svg", "Add a class", self._add)
        bDel = P.tool("/symbologyRemove.svg", "Remove the selected classes", self._del)
        bDef = QPushButton("Default classes")
        bDef.setToolTip("QGeo 3D's own classes for this field (gold grade bins, quantiles or categories)")
        bDef.clicked.connect(self._default)
        bReset = QPushButton("Reset")
        bReset.setToolTip("Forget the colours edited here: back to the layer's QGIS style if it has one, "
                          "else QGeo 3D's own")
        bReset.clicked.connect(self._reset)
        bFrom = QPushButton(P.icon("/mActionAddOgrLayer.svg"), "From QGIS layer")
        bFrom.setToolTip("Take the graduated / categorized style of this layer in QGIS (its Symbology)")
        bFrom.clicked.connect(self._fromLayer)
        lay.addLayout(P.hrow(bAdd, bDel, bDef, bReset, None, bFrom))
        lay.addWidget(P.hint("Edited colours are kept with the layer and saved with the project."))
        bb = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Apply |
                              QDialogButtonBox.StandardButton.Cancel)
        bb.accepted.connect(self._ok)
        bb.rejected.connect(self.reject)
        bb.button(QDialogButtonBox.StandardButton.Apply).clicked.connect(self.apply)
        lay.addWidget(bb)
        self.cbKind.currentIndexChanged.connect(lambda *_: self._fill({"kind": self.cbKind.currentData(), "classes": []}))
        self._fill(dock.dhClassStyle(layer, field))

    # ------------------------------------------------------------ table
    def _fill(self, st):
        self.cbKind.blockSignals(True)
        self.cbKind.setCurrentIndex(0 if st["kind"] == "range" else 1)
        self.cbKind.blockSignals(False)
        rng = st["kind"] == "range"
        self.tbl.setColumnCount(4 if rng else 3)
        self.tbl.setHorizontalHeaderLabels(["From", "To", "Colour", "Label"] if rng else ["Value", "Colour", "Label"])
        self.tbl.horizontalHeader().setSectionResizeMode(self.tbl.columnCount() - 1, QHeaderView.ResizeMode.Stretch)
        self.tbl.setRowCount(0)
        for c in st["classes"]:
            self._addRow(c)

    def _addRow(self, c):
        rng = self.cbKind.currentData() == "range"
        r = self.tbl.rowCount()
        self.tbl.insertRow(r)
        vals = [_txt(c[0]), _txt(c[1])] if rng else [_txt(c[0])]
        for i, v in enumerate(vals):
            self.tbl.setItem(r, i, QTableWidgetItem(v))
        ci = len(vals)
        it = QTableWidgetItem(c[ci])
        it.setBackground(QColor(c[ci]))
        it.setFlags(it.flags() & ~Qt.ItemFlag.ItemIsEditable)
        self.tbl.setItem(r, ci, it)
        self.tbl.setItem(r, ci + 1, QTableWidgetItem(c[ci + 1]))

    def _cellDouble(self, r, c):
        if c != self.tbl.columnCount() - 2:
            return
        it = self.tbl.item(r, c)
        col = QColorDialog.getColor(QColor(it.text()), self, "Class colour")
        if col.isValid():
            it.setText(col.name())
            it.setBackground(col)

    def _add(self):
        rng = self.cbKind.currentData() == "range"
        self._addRow((None, None, "#9e9e9e", "") if rng else (None, "#9e9e9e", "other"))

    def _del(self):
        for r in sorted({i.row() for i in self.tbl.selectedIndexes()}, reverse=True):
            self.tbl.removeRow(r)

    def _default(self):
        self._fill(self.dock.dhClassStyle(self.layer, self.field, default=True))

    def _fromLayer(self):
        res = bmstyle.from_renderer(self.layer.renderer())
        if not res:
            QMessageBox.information(self, "Drillhole colours", "This layer has no graduated or categorized style "
                                    "in QGIS (set one in its Symbology).")
            return
        if res[0] != self.field:
            QMessageBox.information(self, "Drillhole colours", f"The QGIS style colours by '{res[0]}', not "
                                    f"'{self.field}'. Its classes are used anyway - check the values.")
        self._fill(res[1])

    def _reset(self):
        self.dock.setDhClassStyle(self.layer, self.field, None)     # redraws the 3D view
        self._fill(self.dock.dhClassStyle(self.layer, self.field))

    def style(self):
        rng = self.cbKind.currentData() == "range"
        out = []
        for r in range(self.tbl.rowCount()):
            t = [(self.tbl.item(r, c).text().strip() if self.tbl.item(r, c) else "") for c in range(self.tbl.columnCount())]
            if rng:
                lo, hi = _f(t[0]), _f(t[1])
                auto = (not t[3] or _AUTO.match(t[3])) and (lo is not None or hi is not None)
                out.append((lo, hi, t[2], bmstyle._rlabel(lo, hi) if auto else t[3]))
            else:
                out.append((t[0] if t[0] != "" else None, t[1], t[2] or t[0] or "other"))
        if rng:
            out.sort(key=lambda c: float("-inf") if c[0] is None else c[0])
        return {"kind": "range" if rng else "cat", "classes": out}

    # ------------------------------------------------------------ apply
    def apply(self):
        try:
            st = self.style()
        except ValueError as e:
            QMessageBox.warning(self, "Drillhole colours", f"A From / To value isn't a number: {e}")
            return False
        self.dock.setDhClassStyle(self.layer, self.field, st)
        return True

    def _ok(self):
        if self.apply():
            self.accept()
