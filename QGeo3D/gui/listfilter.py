# -*- coding: utf-8 -*-
"""Search box and 'in 3D only' switch for the 3D window's layer list (QGIS 4).

Projects list hundreds of layers there, nearly all unticked. Typing shows only the rows whose name (or whose
folder's name) contains the text; the switch shows only what is ticked - what is in the 3D view. Rows are
hidden in the view, never taken out of the model, so Qgis2threejs and QGeo 3D still see every layer."""
from qgis.PyQt.QtCore import QModelIndex, QObject, Qt, QTimer
from qgis.PyQt.QtWidgets import QHBoxLayout, QLineEdit, QToolButton, QWidget
from qgis.core import QgsApplication


class ListFilter(QObject):

    def __init__(self, tree_view):
        super().__init__(tree_view)
        self.tv = tree_view
        self.model = tree_view.model()
        self.row = QWidget()
        h = QHBoxLayout(self.row)
        h.setContentsMargins(0, 0, 0, 0)
        h.setSpacing(2)
        self.edit = QLineEdit()
        self.edit.setPlaceholderText("Find a layer…")
        self.edit.setClearButtonEnabled(True)
        self.edit.setToolTip("Show only the layers and objects whose name, or whose folder's name, contains this")
        self.only = QToolButton()
        self.only.setCheckable(True)
        self.only.setAutoRaise(True)
        self.only.setIcon(QgsApplication.getThemeIcon("/mActionShowAllLayers.svg"))
        self.only.setText("In 3D")
        self.only.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonTextBesideIcon)
        self.only.setToolTip("Show only what is ticked - the layers and objects that are in the 3D view")
        h.addWidget(self.edit, 1)
        h.addWidget(self.only)
        self._timer = QTimer(self)
        self._timer.setSingleShot(True)
        self._timer.setInterval(200)
        self._timer.timeout.connect(self.apply)
        self._was = False
        self._soon = lambda *_a: self._timer.start() if self.active() else None
        self.edit.textChanged.connect(lambda _t: self._timer.start())
        self.only.toggled.connect(lambda _on: self.apply())
        for sig in (self.model.rowsInserted, self.model.rowsRemoved, self.model.dataChanged):
            sig.connect(self._soon)

    def close(self):
        self._timer.stop()
        for sig in (self.model.rowsInserted, self.model.rowsRemoved, self.model.dataChanged):
            try:
                sig.disconnect(self._soon)
            except (TypeError, RuntimeError):
                pass
        self._show_all()
        self.row.setParent(None)
        self.row.deleteLater()

    def active(self):
        return bool(self.edit.text().strip()) or self.only.isChecked()

    def _show_all(self, parent=None):
        parent = parent or self.model.invisibleRootItem()
        idx = parent.index() if parent is not self.model.invisibleRootItem() else QModelIndex()
        for r in range(parent.rowCount()):
            self.tv.setRowHidden(r, idx, False)
            self._show_all(parent.child(r))

    def apply(self):
        if not self.active():
            if self._was:
                self._show_all()
            self._was = False
            return
        self._was = True
        needle = self.edit.text().strip().lower()
        self._walk(self.model.invisibleRootItem(), QModelIndex(), needle, self.only.isChecked(), not needle, True)

    def _walk(self, parent, pidx, needle, ticked, named, parent_on):
        """Hide / show the rows under parent; True if any is shown. named: an ancestor's name matched."""
        any_shown = False
        for r in range(parent.rowCount()):
            it = parent.child(r)
            ok = named or needle in it.text().lower()
            on = it.checkState() != Qt.CheckState.Unchecked if it.isCheckable() else parent_on
            if it.rowCount():
                show = self._walk(it, it.index(), needle, ticked, ok, on if it.isCheckable() else True)
                if not show and it.isCheckable():
                    show = ok and (on or not ticked)
                if show and needle:
                    self.tv.setExpanded(it.index(), True)       # a match inside a closed folder is no use
            else:
                show = ok and (not ticked or (on and (it.isCheckable() or parent.isCheckable())))
            self.tv.setRowHidden(r, pidx, not show)
            any_shown = any_shown or show
        return any_shown
