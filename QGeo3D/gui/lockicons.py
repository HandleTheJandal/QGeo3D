# -*- coding: utf-8 -*-
"""Layer icons in the 3D layer list follow QGIS's edit mode: QGIS's own icon for the layer, which carries the
pencil while the layer is being edited (as in the QGIS Layers panel). Switching editing on or off anywhere
re-icons the rows and re-checks QGeo 3D's edit tools."""
import contextlib

from qgis.PyQt.QtCore import QObject, Qt, QTimer
from qgis.PyQt.QtGui import QBrush, QColor
from qgis.core import QgsApplication, QgsIconUtils, QgsProject, QgsVectorLayer

# the active layer (where edits go): its row(s) highlighted - a layer id, a list of ids, or None
ACTIVE = None
ACTIVE_BG = QColor(230, 90, 40, 80)


def is_active(lid):
    return bool(lid) and (lid == ACTIVE or (isinstance(ACTIVE, (list, tuple)) and lid in ACTIVE))


def mark_active(item, lid):
    """The active layer's row: highlighted and bold; any other row: back to its usual look."""
    on = is_active(lid)
    f = item.font()
    was = item.data(Qt.ItemDataRole.UserRole + 9)
    if on:
        if not was:
            item.setData(True, Qt.ItemDataRole.UserRole + 9)
        item.setBackground(QBrush(ACTIVE_BG))
        if not f.bold():
            f.setBold(True)
            item.setFont(f)
    elif was:
        item.setData(False, Qt.ItemDataRole.UserRole + 9)
        from .objrows import SHADE, is_gpkg_layer
        item.setBackground(QBrush(SHADE) if is_gpkg_layer(lid) else QBrush())
        if f.bold():
            f.setBold(False)
            item.setFont(f)


def layer_icon(ml):
    """As the QGIS Layers panel shows it: the pencil while the layer is being edited (with unsaved changes: the
    'edited' pencil), else the layer's own icon."""
    try:
        if isinstance(ml, QgsVectorLayer) and ml.isEditable():
            name = "/mIconEditableEdits.svg" if ml.isModified() else "/mActionToggleEditing.svg"
            ic = QgsApplication.getThemeIcon(name)
            if not ic.isNull():
                return ic
    except RuntimeError:
        pass
    return QgsIconUtils.iconForLayer(ml)


def refresh_model(model, lid=None):
    """Re-icon the rows of QGIS layers in a 3D layer list model (all, or one layer's)."""
    prj = QgsProject.instance()
    stack = [model.invisibleRootItem()]
    while stack:
        it = stack.pop()
        for r in range(it.rowCount()):
            ch = it.child(r)
            if ch is None:
                continue
            d = ch.data()
            t = ch.data(Qt.ItemDataRole.UserRole + 5)     # a shortcut row of 'Active in 3D' / 'Recently used'
            if isinstance(t, (list, tuple)) and len(t) == 2 and t[0] == "layer":
                d = t[1]
            if isinstance(d, str) and (lid is None or d == lid):
                ml = prj.mapLayer(d)
                if ml is not None:
                    ch.setIcon(layer_icon(ml))
                    mark_active(ch, d)
            stack.append(ch)


class EditWatch(QObject):
    """Every vector layer's editingStarted / editingStopped -> on_change(layer id); an edit made -> on_icon(id)."""

    def __init__(self, on_change, on_icon=None):
        super().__init__()
        self.on_change = on_change
        self.on_icon = on_icon or on_change
        self._wired = set()
        prj = QgsProject.instance()
        prj.layersAdded.connect(self._added)
        self._added(list(prj.mapLayers().values()))

    def _fire(self, lid):
        QTimer.singleShot(0, lambda: self.on_change(lid))

    def _icon(self, lid):
        if lid not in self.__dict__.setdefault("_iconDue", set()):
            self._iconDue.add(lid)
            QTimer.singleShot(150, lambda: (self._iconDue.discard(lid), self.on_icon(lid)))

    def _added(self, layers):
        for ml in layers:
            if isinstance(ml, QgsVectorLayer) and ml.id() not in self._wired:
                self._wired.add(ml.id())
                for sig in (ml.editingStarted, ml.editingStopped, ml.afterCommitChanges, ml.afterRollBack):
                    sig.connect(lambda i=ml.id(): self._fire(i))
                for sig in (ml.editCommandEnded, ml.layerModified):     # the pencil gains its 'edited' mark
                    sig.connect(lambda i=ml.id(): self._icon(i))
                ml.willBeDeleted.connect(lambda i=ml.id(): self._wired.discard(i))

    def stop(self):
        with contextlib.suppress(TypeError, RuntimeError):
            QgsProject.instance().layersAdded.disconnect(self._added)
        self.on_change = self.on_icon = lambda *_a: None
