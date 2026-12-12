# -*- coding: utf-8 -*-
"""A small legend window over the 3D view: the QGIS styles of the layers shown in 3D (e.g. Cu and Au assay
intervals, grade shells, a DEM's colour ramp).

A layer's legend is there while the layer is ticked in the 3D layer list and goes when it is unticked; with several
layers on, they are listed together, in the QGIS layer order. The legends are QGIS's own (QgsLayerTreeModel), so a
style changed in QGIS shows here at once. Its place and whether it is open are remembered.
"""
import contextlib

from qgis.core import QgsLayerTree, QgsLayerTreeModel, QgsProject
from qgis.gui import QgsLayerTreeView
from qgis.PyQt.QtCore import QSettings, Qt, QTimer
from qgis.PyQt.QtWidgets import QLabel, QVBoxLayout, QWidget

GEOM_KEY = "/QGeo3D/legendGeometry"
ON_KEY = "/QGeo3D/legendOn"


class LegendWindow(QWidget):
    def __init__(self, plugin, parent):
        super().__init__(parent, Qt.WindowType.Tool)
        self.plugin = plugin
        self.setWindowTitle("Legend")
        self.setMinimumSize(160, 80)
        v = QVBoxLayout(self)
        v.setContentsMargins(4, 4, 4, 4)
        self.root = QgsLayerTree()
        self.model = QgsLayerTreeModel(self.root, self)
        self.model.setFlag(QgsLayerTreeModel.Flag.ShowLegend, True)
        self.model.setFlag(QgsLayerTreeModel.Flag.ShowLegendAsTree, True)
        for f in ("AllowLegendChangeState", "AllowNodeChangeVisibility", "AllowNodeRename", "AllowNodeReorder"):
            fl = getattr(QgsLayerTreeModel.Flag, f, None)      # a key only: nothing here changes the style
            if fl is not None:
                self.model.setFlag(fl, False)
        self.view = QgsLayerTreeView(self)
        self.view.setModel(self.model)
        self.view.setHeaderHidden(True)
        self.view.setIndentation(10)
        self.view.setToolTip("Styles of the layers shown in 3D - change them in QGIS (Layer Properties ▸ Symbology)")
        self.lblEmpty = QLabel("No styled layer is shown in 3D")
        self.lblEmpty.setStyleSheet("color:#777; padding:6px;")
        self.lblEmpty.setWordWrap(True)
        v.addWidget(self.view)
        v.addWidget(self.lblEmpty)
        self._ids = None
        self._t = QTimer(self)
        self._t.setInterval(700)                    # the 3D layer list's ticks change in many ways: looked at often
        self._t.timeout.connect(self.refresh)
        g = QSettings().value(GEOM_KEY)
        if g is not None:
            with contextlib.suppress(Exception):
                self.restoreGeometry(g)
        else:
            self.resize(240, 320)
            with contextlib.suppress(Exception):
                r = parent.geometry()
                self.move(r.right() - 280, r.top() + 120)
        prj = QgsProject.instance()
        prj.layersWillBeRemoved.connect(self._removing)

    # ------------------------------------------------------------------ what is shown
    def _shown(self):
        """Layer ids drawn in the 3D view now, in the QGIS layer order: those Qgis2threejs draws (its own 'visible'
        - not just a tick, which stays on under a group that is switched off) and those QGeo 3D draws itself
        (wireframes kept as QGIS layers, with at least one of them shown)."""
        w = self.plugin._q2tAlive() if hasattr(self.plugin, "_q2tAlive") else None
        dock = getattr(self.plugin, "dock", None)
        hosted = getattr(dock, "hostedWf", None) if dock is not None else None
        hidden_meshes = getattr(getattr(dock, "hook", None), "hiddenMeshes", set()) if dock is not None else set()
        out = []
        for tl in QgsProject.instance().layerTreeRoot().findLayers():
            ml = tl.layer()
            if ml is None:
                continue
            lid = ml.id()
            try:
                if dock is not None and getattr(dock.store, "layer", None) is not None and \
                        dock._activeKey(ml) == "store":              # the strings table: QGeo 3D draws its strings
                    if "strings" not in dock.hook.hiddenOverlays and getattr(dock, "_stringCounts", (0, 0))[0]:
                        out.append(lid)
                    continue
                mids = list(getattr(hosted, "mids", {}).get(lid, [])) if hosted is not None else []
                if mids:                                         # drawn by QGeo 3D: shown if any of it is
                    if hosted.isShown(lid) and any(m not in hidden_meshes for m in mids):
                        out.append(lid)
                    continue
                s = w.settings.getLayer(lid) if w is not None else None
                if s is not None and getattr(s, "visible", False):
                    out.append(lid)
            except Exception:  # nosec B112 - a layer that went away is left out
                continue
        return out

    def refresh(self):
        if not self.isVisible():
            return
        ids = self._shown()
        if ids == self._ids:
            return
        self._ids = ids
        self.root.removeAllChildren()
        prj = QgsProject.instance()
        for lid in ids:
            ml = prj.mapLayer(lid)
            if ml is not None:
                self.root.addLayer(ml)
        self.view.expandAll()
        self.view.setVisible(bool(ids))
        self.lblEmpty.setVisible(not ids)

    def _removing(self, lids):
        gone = set(lids)
        for tl in list(self.root.findLayers()):
            if tl.layerId() in gone:
                self.root.removeChildNode(tl)
        if self._ids:
            self._ids = [i for i in self._ids if i not in gone]

    # ------------------------------------------------------------------ open / close
    def showEvent(self, e):
        super().showEvent(e)
        self._ids = None
        self.refresh()
        self._t.start()
        QSettings().setValue(ON_KEY, True)

    def hideEvent(self, e):
        self._t.stop()
        QSettings().setValue(GEOM_KEY, self.saveGeometry())
        super().hideEvent(e)

    def closeEvent(self, e):
        QSettings().setValue(ON_KEY, False)
        QSettings().setValue(GEOM_KEY, self.saveGeometry())
        cb = getattr(self, "onClosed", None)
        if cb is not None:
            with contextlib.suppress(Exception):
                cb()
        super().closeEvent(e)

    def stop(self):
        self._t.stop()
        with contextlib.suppress(TypeError, RuntimeError):
            QgsProject.instance().layersWillBeRemoved.disconnect(self._removing)
        with contextlib.suppress(RuntimeError):
            self.root.removeAllChildren()


def was_open():
    return str(QSettings().value(ON_KEY, False)).lower() in ("true", "1")
