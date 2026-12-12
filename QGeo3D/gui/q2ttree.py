# -*- coding: utf-8 -*-
"""Make the Qgis2threejs window's layer list mirror the QGIS Layers panel.

Qgis2threejs groups its layer list by type (DEM / Point / Line / Polygon / Point Cloud).
This replaces that, for one window, with the QGIS layer-tree structure: same groups,
nesting and order (and group expanded state). Layers Qgis2threejs can't show are left out,
empty groups are hidden, and layers that aren't in the QGIS project (flat planes, point
cloud URLs, DEM provider plugins) go in a final "Other 3D layers" group.

Groups have a checkbox that works as in QGIS: unticking a group hides everything below it in 3D without
changing the ticks below (they show greyed and come back when the group is ticked again). Which groups are
off, and which layers are ticked under them, is kept with the project (QGeo3D/groupsOff3D).

Only methods of that one tree-view instance are replaced, and restore() puts Qgis2threejs's
own type grouping back. Logical depth (group = 0, layer = 1, material = 2) is kept so the
Qgis2threejs context menus, double-click and material switching keep working unchanged.
"""

import json

from qgis.PyQt.QtCore import QObject, Qt, QTimer
from qgis.PyQt.QtGui import QBrush, QColor, QStandardItem
from qgis.PyQt.QtWidgets import QMenu
from qgis.core import QgsApplication, QgsLayerTreeGroup, QgsProject

KIND = Qt.ItemDataRole.UserRole + 2         # "group" | "other" | "layer" | "mtl"
ID = Qt.ItemDataRole.UserRole + 1           # Q2T's own item.data() role
NAMES = Qt.ItemDataRole.UserRole + 4        # a group's path of names (kept by name: indices change)
ENTRY = ("QGeo3D", "groupsOff3D")
GREY = QColor(150, 150, 150)

PATCHED = ("addLayer", "itemFromLayerId", "uncheckAll", "clearLayers", "removeLayer",
           "indexDepth", "currentChanged", "showContextMenu", "updateLayerMaterials")


def _walk(item):
    for r in range(item.rowCount()):
        ch = item.child(r)
        yield ch
        yield from _walk(ch)


_GROUP_ICON = []


def _groupIcon():
    """Groups in the 3D layer list: a stack of layers (icons/layers.svg)."""
    if not _GROUP_ICON:
        import os
        from qgis.PyQt.QtGui import QIcon
        p = os.path.join(os.path.dirname(os.path.dirname(__file__)), "icons", "layers.svg")
        _GROUP_ICON.append(QIcon(p) if os.path.isfile(p) else QgsApplication.getThemeIcon("/mActionFolder.svg"))
    return _GROUP_ICON[0]


class QgisTreeLayout(QObject):

    def __init__(self, window):
        super().__init__(window)
        self.wnd = window
        self.tv = window.ui.treeView
        self._orig = {}
        self.active = False
        self.menuOwner = None           # set when QGeo 3D shows its own menu for the list (plugin.py)
        self._groups = {}               # path tuple -> QStandardItem
        self._other = None
        self._off, self._held = set(), set()     # unticked groups (name paths), layers ticked under them
        self._loadState()
        self._rebuildTimer = QTimer(self)
        self._rebuildTimer.setSingleShot(True)
        self._rebuildTimer.setInterval(250)
        self._rebuildTimer.timeout.connect(self.rebuild)

    # ------------------------------------------------------------ on / off
    def apply(self):
        if self.active:
            return
        tv = self.tv
        for name in PATCHED:
            self._orig[name] = getattr(tv, name)
        tv.addLayer = self.addLayer
        tv.itemFromLayerId = self.itemFromLayerId
        tv.uncheckAll = self.uncheckAll
        tv.clearLayers = self.clearLayers
        tv.removeLayer = self.removeLayer
        tv.indexDepth = self.indexDepth
        tv.currentChanged = self.currentChanged
        tv.showContextMenu = self.showContextMenu
        tv.updateLayerMaterials = self.updateLayerMaterials
        # Q2T connected these bound methods in setup(): reconnect to ours
        if self.menuOwner is None:
            tv.customContextMenuRequested.disconnect()
            tv.customContextMenuRequested.connect(self.showContextMenu)
        self.active = True
        self._watch(True)
        self.rebuild()

    def restore(self):
        if not self.active:
            return
        self._watch(False)
        tv = self.tv
        for name in PATCHED:
            try:
                delattr(tv, name)               # back to the class methods
            except AttributeError:
                pass
        if self.menuOwner is None:
            tv.customContextMenuRequested.disconnect()
            tv.customContextMenuRequested.connect(tv.showContextMenu)
        self.active = False
        # rebuild Q2T's type groups
        root = tv.model().invisibleRootItem()
        root.removeRows(0, root.rowCount())
        tv.layerGroupItems = {}
        for typ, name in tv.LAYER_GROUP_ITEMS:
            item = QStandardItem(name)
            item.setData(typ)
            item.setIcon(tv.icons[typ])
            item.setEditable(False)
            tv.layerGroupItems[typ] = item
            root.appendRow([item])
        tv.addLayers(self.wnd.settings.layers())
        tv.expandAll()

    def _watch(self, on):
        root = QgsProject.instance().layerTreeRoot()
        sigs = (root.addedChildren, root.removedChildren, root.nameChanged, root.layerOrderChanged)
        for s in sigs:
            try:
                if on:
                    s.connect(self._rebuildTimer.start)
                else:
                    s.disconnect(self._rebuildTimer.start)
            except (TypeError, RuntimeError):
                pass

    # -------------------------------------------------------------- build
    def rebuild(self):
        if not self.active:
            return
        tv = self.tv
        layers = list(self.wnd.settings.layers())
        layers += self._cloudRows({lyr.layerId for lyr in layers})
        order = {tl.layerId(): i for i, tl in enumerate(QgsProject.instance().layerTreeRoot().findLayers())}
        layers.sort(key=lambda lyr: order.get(lyr.layerId, len(order) + 1))     # stable: extras keep their order
        self._loadState()
        self.clearLayers()
        for lyr in layers:
            self.addLayer(lyr)
        self._applyExpanded()

    @staticmethod
    def _cloudRows(have):
        """Rows for QGIS point cloud layers (Qgis2threejs has none; QGeo 3D draws them - gui/hostedpc.py)."""
        from types import SimpleNamespace
        from qgis.core import QgsPointCloudLayer
        out = []
        for tl in QgsProject.instance().layerTreeRoot().findLayers():
            ml = tl.layer()
            if isinstance(ml, QgsPointCloudLayer) and ml.id() not in have:
                on = str(ml.customProperty("qgeo3d/in3d", "")) in ("1", "true", "True")
                out.append(SimpleNamespace(name=ml.name(), layerId=ml.id(), visible=on, cloud=True))
        return out

    def _groupPath(self, layerId):
        """[(path, QgsLayerTreeGroup), ...] from the top group down, or None if not in the project."""
        node = QgsProject.instance().layerTreeRoot().findLayer(layerId)
        if node is None:
            return None
        chain = []
        p = node.parent()
        while p is not None and p.parent() is not None:     # stop at the root
            chain.append(p)
            p = p.parent()
        chain.reverse()
        out, path = [], ()
        for g in chain:
            path = path + (g.parent().children().index(g),)
            out.append((path, g))
        return out

    def _parentItem(self, layer):
        root = self.tv.model().invisibleRootItem()
        groups = self._groupPath(layer.layerId)
        if groups is None:
            if self._other is None:
                it = QStandardItem("Other 3D layers")
                it.setData("other", KIND)
                self._makeCheckable(it, ("\x00other",))
                it.setIcon(_groupIcon())
                it.setEditable(False)
                root.appendRow([it])
                self._other = it
            return self._other
        parent = root
        names = ()
        for path, g in groups:
            names = names + (g.name(),)
            it = self._groups.get(path)
            if it is None:
                it = QStandardItem(g.name())
                it.setData("group", KIND)
                it.setData(path, Qt.ItemDataRole.UserRole + 3)
                self._makeCheckable(it, names)
                it.setIcon(_groupIcon())
                it.setEditable(False)
                parent.appendRow([it])
                self._groups[path] = it
            parent = it
        return parent

    def _applyExpanded(self):
        tv = self.tv
        root = QgsProject.instance().layerTreeRoot()
        for path, it in self._groups.items():
            node = root
            for i in path:
                node = node.children()[i]
            tv.setExpanded(it.index(), isinstance(node, QgsLayerTreeGroup) and node.isExpanded())
        if self._other is not None:
            tv.setExpanded(self._other.index(), True)

    # ------------------------------------------------- group checkboxes (as in QGIS)
    def _makeCheckable(self, it, names):
        it.setData(names, NAMES)
        it.setCheckable(True)
        it.setCheckState(Qt.CheckState.Unchecked if tuple(names) in self._off else Qt.CheckState.Checked)

    @staticmethod
    def isGroup(item):
        return item is not None and item.data(KIND) in ("group", "other")

    @staticmethod
    def _groupOff(item):
        """item or a group above it is unticked."""
        while item is not None:
            if item.data(KIND) in ("group", "other") and item.isCheckable() and \
                    item.checkState() == Qt.CheckState.Unchecked:
                return True
            item = item.parent()
        return False

    def hiddenByGroup(self, item):
        return item is not None and self._groupOff(item.parent())

    def shown(self, item):
        """A layer row is shown in 3D: ticked and no group above it unticked."""
        return item.checkState() == Qt.CheckState.Checked and not self.hiddenByGroup(item)

    def mark(self, item):
        """Grey italic: ticked, but hidden by an unticked group (as QGIS shows it)."""
        held = item.checkState() == Qt.CheckState.Checked and self.hiddenByGroup(item)
        f = item.font()
        if f.italic() != held:
            f.setItalic(held)
            item.setFont(f)
        if held:
            item.setForeground(QBrush(GREY))
        elif item.data(Qt.ItemDataRole.ForegroundRole) is not None:
            item.setData(None, Qt.ItemDataRole.ForegroundRole)

    def layerRowsUnder(self, item):
        return [it for it in _walk(item) if it.data(KIND) == "layer"]

    def groupToggled(self, item):
        names = tuple(item.data(NAMES) or ())
        if item.checkState() == Qt.CheckState.Unchecked:
            self._off.add(names)
        else:
            self._off.discard(names)
        self._saveState()

    def setHeld(self, layerId, held):
        if held == (layerId in self._held):
            return
        if held:
            self._held.add(layerId)
        else:
            self._held.discard(layerId)
        self._saveState()

    def _loadState(self):
        try:
            txt, _ok = QgsProject.instance().readEntry(*ENTRY, "")
            d = json.loads(txt) if txt else {}
        except (TypeError, ValueError):
            d = {}
        self._off = {tuple(p) for p in d.get("off", [])}
        self._held = set(d.get("held", []))

    def _saveState(self):
        prj = QgsProject.instance()
        if not self._off and not self._held:
            prj.removeEntry(*ENTRY)
        else:
            prj.writeEntry(*ENTRY, json.dumps({"off": sorted(list(p) for p in self._off),
                                               "held": sorted(self._held)}))

    # ------------------------------------------------- replaced methods
    def addLayer(self, layer):
        item = QStandardItem(layer.name)
        item.setCheckable(True)
        item.setData(layer.layerId)
        item.setData("layer", KIND)
        item.setEditable(False)
        ml = QgsProject.instance().mapLayer(layer.layerId)
        if ml is not None:
            from .lockicons import layer_icon
            item.setIcon(layer_icon(ml))           # QGIS's icon (pencil while edited), padlock when locked
        parent = self._parentItem(layer)
        if layer.visible:
            item.setCheckState(Qt.CheckState.Checked)
            font = item.font()
            font.setBold(True)
            item.setFont(font)
        elif layer.layerId in self._held and self._groupOff(parent):
            item.setCheckState(Qt.CheckState.Checked)    # ticked, hidden by an unticked group above it
        parent.appendRow([item])
        self.updateLayerMaterials(item)
        self.mark(item)
        return item

    def updateLayerMaterials(self, layerItem, layer=None):
        self._orig["updateLayerMaterials"](layerItem, layer)
        for r in range(layerItem.rowCount()):
            layerItem.child(r).setData("mtl", KIND)

    def _layerItems(self):
        for it in _walk(self.tv.model().invisibleRootItem()):
            if it.data(KIND) == "layer":
                yield it

    def itemFromLayerId(self, layerId):
        for it in self._layerItems():
            if it.data() == layerId:
                return it
        return None

    def uncheckAll(self):
        """(Qgis2threejs, before it ticks what its settings show.) Rows held under an unticked group keep their
        tick: they aren't shown, and their tick is what the group brings back."""
        for it in list(self._layerItems()):
            if it.data() in self._held and self.hiddenByGroup(it):
                continue
            it.setCheckState(Qt.CheckState.Unchecked)

    def clearLayers(self):
        root = self.tv.model().invisibleRootItem()
        root.removeRows(0, root.rowCount())
        self._groups = {}
        self._other = None

    def removeLayer(self, layerId):
        it = self.itemFromLayerId(layerId)
        if it is None:
            return
        parent = it.parent() or self.tv.model().invisibleRootItem()
        parent.removeRow(it.row())
        # drop groups left empty
        while parent is not self.tv.model().invisibleRootItem() and parent.rowCount() == 0:
            gp = parent.parent() or self.tv.model().invisibleRootItem()
            if parent is self._other:
                self._other = None
            else:
                self._groups = {k: v for k, v in self._groups.items() if v is not parent}
            gp.removeRow(parent.row())
            parent = gp

    def indexDepth(self, idx):
        """Logical depth: 0 group (or empty space), 1 layer, 2 material."""
        if not idx.isValid():
            return -1
        return {"layer": 1, "mtl": 2}.get(self.tv.model().data(idx, KIND), 0)

    def currentChanged(self, current, previous):
        from qgis.PyQt.QtWidgets import QTreeView
        QTreeView.currentChanged(self.tv, current, previous)
        tv = self.tv
        if not current.isValid() or tv.model().data(current, KIND) != "mtl":
            return
        layer = tv.layerFromIndex(current.parent())
        if layer:
            layer.properties["mtlId"] = tv.model().data(current, ID)
            layer = layer.clone()
            try:                                    # Qgis2threejs 3.x: build options are an argument
                from Qgis2threejs.core.exportsettings import BuildDEMOptions
            except ImportError:
                BuildDEMOptions = None
            if BuildDEMOptions is not None:
                tv.controller.taskManager.addBuildLayerTask(layer, BuildDEMOptions(onlyMaterial=True))
            else:                                   # 2.x: on the layer
                layer.opt.onlyMaterial = True
                tv.controller.taskManager.addBuildLayerTask(layer)
        item = tv.model().itemFromIndex(current)
        parent = item.parent()
        font = item.font()
        for row in range(parent.rowCount()):
            font.setBold(row == item.row())
            parent.child(row).setFont(font)

    def showContextMenu(self, pos):
        tv = self.tv
        idx = tv.indexAt(pos)
        kind = tv.model().data(idx, KIND) if idx.isValid() else None
        m = None
        if kind == "layer":
            layerId = tv.model().data(idx, ID) or ""
            m = getattr(tv, "contextMenuPC", None) if layerId.startswith("pc:") else \
                tv.contextMenuFP if layerId.startswith("fp:") else tv.contextMenuLyr
            m = m or tv.contextMenuLyr          # Qgis2threejs 3.x has no point-cloud menu
        elif kind == "mtl":
            m = tv.contextMenuMtl
        else:                           # group, "Other 3D layers" or empty space
            m = QMenu(tv)
            for name in ("actionAddPlane", "actionAddPointCloudLayer"):    # the latter: 2.x only
                act = getattr(self.wnd.ui, name, None)
                if act is not None:
                    m.addAction(act)
        m.exec(tv.mapToGlobal(pos))
