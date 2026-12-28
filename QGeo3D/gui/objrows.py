# -*- coding: utf-8 -*-
"""QGeo 3D's own objects in the 3D window's layer list (QGIS 4).

Everything QGeo 3D shows is listed in a 'QGeo 3D objects' group at the top of the 3D window's layer list, so
the whole view is ticked, picked, zoomed to and styled in one list:

    QGeo 3D objects
      strings.gpkg  ·  edited 14:05        a GeoPackage, with what it holds below it
        outlines (12 strings)               a string layer (bold: the active one)
            3  ore  ·  24 pts  ·  closed    a string
        wireframe 1 #2                      a wireframe saved in that file
      imported wireframe                    wireframes only in the view, block models, drillholes, clouds

The rows are the dock's objectTree(). Ticks, selection (Ctrl / Shift for several strings to link), clicks and
right-clicks are handed to the dock, which keeps its own (unseen) lists as the state they act on - so the
Strings tab's buttons work on what is picked here. (QGIS layers are in the list as themselves.)

The rows are plain items of the list's model marked with two extra roles; Qgis2threejs only ever looks at its
own layer items, and the layer list's change handler (gui/blocktree.py) hands these rows back here."""
from qgis.PyQt import sip
from qgis.PyQt.QtCore import QItemSelectionModel, QModelIndex, QObject, Qt, QTimer
from qgis.PyQt.QtGui import QBrush, QColor, QKeySequence, QStandardItem
from qgis.PyQt.QtWidgets import QAbstractItemView
from qgis.core import QgsApplication, QgsProject

from ..core.q2thook import log

KIND = Qt.ItemDataRole.UserRole + 2          # as gui/q2ttree.py
OBJ = Qt.ItemDataRole.UserRole + 4           # id of a dock objectTree() row
GROUP, ROW = "qgeo-group", "qgeo"
# QGeo 3D's own rows are shaded (the logo's gold, faint enough for light and dark themes) so they stand apart
# from QGIS layers in the same list
SHADE = QColor(217, 164, 65, 46)
QGEO_NOTE = "QGeo 3D object - shown by QGeo 3D, not a QGIS layer"


def shade(item):
    item.setBackground(QBrush(SHADE))


def is_gpkg_layer(layer_id):
    """A layer read from a GeoPackage: native to QGeo 3D (edited with its tools), so shaded like its objects."""
    ml = QgsProject.instance().mapLayer(layer_id) if isinstance(layer_id, str) else None
    return ml is not None and ml.providerType() == "ogr" and ml.source().split("|")[0].lower().endswith(".gpkg")


def shade_if_gpkg(item, layer_id):
    """Shade (once) a list row standing for a GeoPackage layer."""
    if item.data(Qt.ItemDataRole.UserRole + 9):         # the active layer's row keeps its highlight
        return
    if is_gpkg_layer(layer_id) and item.background().color() != SHADE:
        shade(item)


TITLE = "QGeo 3D objects"

ICONS = {"mesh": "/mIconMeshLayer.svg", "line": "/mIconLineLayer.svg", "cloud": "/mIconPointCloudLayer.svg",
         "blocks": "/mIconPolygonLayer.svg", "file": "/mGeoPackage.svg", "folder": "/mActionFolder.svg",
         "source": "/mActionFileOpen.svg"}
CHECKS = {True: Qt.CheckState.Checked, False: Qt.CheckState.Unchecked, "partial": Qt.CheckState.PartiallyChecked}


def _sig(nodes):
    return tuple((tuple(n["id"]), _sig(n.get("children") or [])) for n in nodes)


class ObjectRows(QObject):

    def __init__(self, plugin, window):
        super().__init__(window)
        self.plugin = plugin
        self.tv = window.ui.treeView
        self.model = self.tv.model()
        self.active = False
        self._busy = False
        self._group = None
        self._sig = None
        self._expanded = {}                  # row id -> expanded (rows are open until closed)
        self._selMode = None
        self._shortcut = None
        self._timer = QTimer(self)
        self._timer.setSingleShot(True)
        self._timer.setInterval(150)
        self._timer.timeout.connect(self.refresh)
        self._kick = lambda *_a: self.refreshSoon()

    def apply(self):
        if self.active:
            return
        self.active = True
        tv = self.tv
        self.model.rowsRemoved.connect(self._kick)      # the list was rebuilt (arrangement changed ...)
        self.model.rowsInserted.connect(self._kick)     # layers added: shade the GeoPackage ones
        self._selMode = tv.selectionMode()
        tv.setSelectionMode(QAbstractItemView.SelectionMode.ExtendedSelection)     # several strings to link
        tv.selectionModel().selectionChanged.connect(self._selectionChanged)
        tv.clicked.connect(self._clicked)
        tv.expanded.connect(self._expandedChanged)
        tv.collapsed.connect(self._expandedChanged)
        try:
            try:
                from qgis.PyQt.QtGui import QShortcut                  # Qt6
            except ImportError:
                from qgis.PyQt.QtWidgets import QShortcut              # Qt5
            self._shortcut = QShortcut(QKeySequence(QKeySequence.StandardKey.Delete), tv)
            self._shortcut.setContext(Qt.ShortcutContext.WidgetShortcut)
            self._shortcut.activated.connect(self._deleteKey)
        except Exception as e:
            log(f"3D layer list Delete key: {e}")
        self.refreshSoon()

    def restore(self):
        if not self.active:
            return
        self.active = False
        self._timer.stop()
        tv = self.tv
        for sig, slot in ((self.model.rowsRemoved, self._kick), (self.model.rowsInserted, self._kick),
                          (tv.selectionModel().selectionChanged,
                          self._selectionChanged), (tv.clicked, self._clicked), (tv.expanded, self._expandedChanged),
                          (tv.collapsed, self._expandedChanged)):
            try:
                sig.disconnect(slot)
            except (TypeError, RuntimeError):
                pass
        if self._shortcut is not None:
            self._shortcut.setEnabled(False)
            self._shortcut.deleteLater()
            self._shortcut = None
        if self._selMode is not None:
            tv.setSelectionMode(self._selMode)
        g = self._groupItem()
        if g is not None:
            self._busy = True
            try:
                self.model.invisibleRootItem().removeRow(g.row())
            finally:
                self._busy = False
        self._group = None
        self._sig = None

    # ------------------------------------------------------------------ rows
    def owns(self, item):
        return item is not None and item.data(KIND) in (GROUP, ROW)

    def target(self, index):
        """Row id (a tuple) of the object row at a model index, 'group' for the group itself, else None."""
        if not index.isValid():
            return None
        k = self.model.data(index, KIND)
        if k == GROUP:
            return "group"
        if k == ROW:
            d = self.model.data(index, OBJ)
            return tuple(d) if isinstance(d, (tuple, list)) and len(d) == 2 else None
        return None

    def _groupItem(self):
        g = self._group
        if g is not None and not sip.isdeleted(g) and g.model() is self.model:
            return g
        root = self.model.invisibleRootItem()
        for r in range(root.rowCount()):
            if root.child(r).data(KIND) == GROUP:
                self._group = root.child(r)
                return self._group
        self._group = None
        return None

    def _rows(self, parent=None):
        if parent is None:                           # the group's rows and the rows hung under QGIS layers
            for top in [self._groupItem()] + list(self._anchorItems().values()):
                if top is not None:
                    yield from self._rows(top)
            return
        for r in range(parent.rowCount()):
            ch = parent.child(r)
            if ch.data(KIND) != ROW and parent is not self._groupItem():
                continue                             # (a QGIS layer's own child rows: materials)
            yield ch
            yield from self._rows(ch)

    def _layerItem(self, lid):
        """The QGIS layer's row in the list (where QGIS has it), or None."""
        root = self.model.invisibleRootItem()
        stack = [root.child(r) for r in range(root.rowCount())]
        while stack:
            it = stack.pop()
            if it is None or it.data(KIND) in (GROUP, ROW, "quick-group", "quick"):
                continue                             # (not the 'Active in 3D' shortcuts: where QGIS has it)
            if it.data() == lid and it.data(KIND) in ("layer", None):
                return it
            stack.extend(it.child(r) for r in range(it.rowCount()))
        return None

    def _anchorItems(self):
        out = {}
        for lid in list(getattr(self, "_anchors", {})):
            it = self._layerItem(lid)
            if it is not None:
                out[lid] = it
        return out

    def _fillAnchors(self, anchors):
        """Rows of what QGeo 3D shows of a layer that is in QGIS (its strings, its wireframes): under that layer's
        own row, where QGIS has it."""
        old = getattr(self, "_anchors", {})
        want = {a["anchor"]: a for a in anchors}
        for lid in old:                              # no longer hung there
            if lid not in want:
                it = self._layerItem(lid)
                if it is not None:
                    for r in reversed(range(it.rowCount())):
                        if it.child(r).data(KIND) == ROW:
                            it.removeRow(r)
        sigs = getattr(self, "_anchorSigs", {})
        for lid, a in want.items():
            it = self._layerItem(lid)
            if it is None:
                continue
            kids = a.get("children") or []
            mine = [it.child(r) for r in range(it.rowCount()) if it.child(r).data(KIND) == ROW]
            sig = _sig(kids)
            if sigs.get(lid) != sig or len(mine) != len(kids):
                for r in reversed(range(it.rowCount())):
                    if it.child(r).data(KIND) == ROW:
                        it.removeRow(r)
                self._build(it, kids)
                sigs[lid] = sig
                self.tv.setExpanded(it.index(), self._expanded.get(("layer", lid), True))
                for c in self._rows(it):
                    if c.rowCount():
                        self.tv.setExpanded(c.index(), self._expanded.get(tuple(c.data(OBJ)), True))
            # (update in place: the rows after the layer's own material rows)
            first = next((r for r in range(it.rowCount()) if it.child(r).data(KIND) == ROW), None)
            if first is not None:
                self._updateFrom(it, first, kids)
        self._anchors = want
        self._anchorSigs = {k: v for k, v in sigs.items() if k in want}

    def _updateFrom(self, parent, first, nodes):
        for i, n in enumerate(nodes):
            it = parent.child(first + i)
            if it is None:
                return
            self._update1(it, n)
            self._update(it, n.get("children") or [])

    def refreshSoon(self):
        if sip.isdeleted(self) or sip.isdeleted(self._timer):   # the 3D window (our parent) was closed
            self.active = False
            return
        if self.active and not self._busy:
            self._timer.start()

    def refresh(self):
        if not self.active:
            return
        try:
            nodes = self.plugin._ensureDock().objectTree()
            self._busy = True
            try:
                self._fill(nodes)
            finally:
                self._busy = False
            self.selectFromList()
        except RuntimeError as e:                    # window / model gone
            log(f"QGeo 3D objects in the 3D layer list: {e}")

    def _fill(self, nodes):
        anchors = [n for n in nodes if n.get("anchor")]
        nodes = [n for n in nodes if not n.get("anchor")]
        self._fillAnchors(anchors)
        root = self.model.invisibleRootItem()
        g = self._groupItem()
        if not nodes:
            if g is not None:
                root.removeRow(g.row())
                self._group = None
            self._sig = None
            self._hideTwins(nodes)                   # GeoPackage layers are shaded with or without objects
            return
        if g is None:
            g = QStandardItem(TITLE)
            g.setData(GROUP, KIND)
            from .q2ttree import _groupIcon
            g.setIcon(_groupIcon())
            g.setEditable(False)
            shade(g)
            g.setToolTip("Strings, wireframes, block models, drillholes and point clouds shown by QGeo 3D, the saved "
                         "ones under their GeoPackage.\nTick to show, double-click to zoom, right-click for more; "
                         "Ctrl / Shift-click picks several strings.")
            pos = 0                                  # below the 'QGeo 3D' arrangement's sections
            while pos < root.rowCount() and root.child(pos).data(KIND) == "quick-group":
                pos += 1
            root.insertRow(pos, [g])
            self._group = g
            self._sig = None
        sig = _sig(nodes)
        if sig != self._sig:                         # rows added / removed: build them again
            g.removeRows(0, g.rowCount())
            self._build(g, nodes)
            self._sig = sig
            self.tv.setExpanded(g.index(), self._expanded.get("group", True))
            for it in self._rows():
                if it.rowCount():
                    self.tv.setExpanded(it.index(), self._expanded.get(tuple(it.data(OBJ)), True))
        self._update(g, nodes)
        self._hideTwins(nodes)

    def _hideTwins(self, nodes):
        """A QGIS layer shown under its GeoPackage here is hidden from the QGIS folders below (and a folder left
        with nothing to show), so it is listed once."""
        want = set()
        stack = list(nodes)
        while stack:
            n = stack.pop()
            if n.get("qgis"):
                want.add(n["id"][1])
            stack.extend(n.get("children") or [])
        hidden = getattr(self, "_twins", set())
        root = self.model.invisibleRootItem()

        def walk(parent, path):
            """True if anything under parent stays visible."""
            any_shown = False
            pidx = parent.index() if parent is not root else QModelIndex()
            for r in range(parent.rowCount()):
                ch = parent.child(r)
                k = ch.data(KIND)
                if k in (GROUP, ROW, "quick-group", "quick", "mtl"):
                    any_shown = any_shown or k != "mtl"
                    continue
                if k is None and not ch.rowCount() and isinstance(ch.data(), str) \
                        and QgsProject.instance().mapLayer(ch.data()) is not None:
                    k = "layer"                              # the 'Default (by type)' list: rows carry no kind
                if k == "layer":
                    hide = ch.data() in want
                    key = ("layer", ch.data())
                    shade_if_gpkg(ch, ch.data())             # GeoPackage layers shaded like QGeo 3D objects
                elif ch.rowCount():
                    key = ("group",) + path + (ch.text(),)
                    hide = not walk(ch, key[1:])
                else:
                    hide, key = False, None
                if key is not None and (hide or key in hidden):
                    self.tv.setRowHidden(r, pidx, hide)
                    (hidden.add if hide else hidden.discard)(key)
                any_shown = any_shown or not hide
            return any_shown

        walk(root, ())
        self._twins = hidden

    def _build(self, parent, nodes):
        for n in nodes:
            it = QStandardItem()
            it.setData(ROW, KIND)
            it.setData(tuple(n["id"]), OBJ)
            it.setEditable(False)
            it.setCheckable(n.get("check") is not None)
            if n.get("qgis"):                        # a QGIS layer nested under its GeoPackage (shaded: native)
                ml = QgsProject.instance().mapLayer(n["id"][1])
                from .lockicons import layer_icon
                it.setIcon(layer_icon(ml) if ml is not None else QgsApplication.getThemeIcon(ICONS["line"]))
                shade_if_gpkg(it, n["id"][1])
            else:
                it.setIcon(QgsApplication.getThemeIcon(ICONS.get(n.get("icon"), ICONS["mesh"])))
                shade(it)
            self._markActive(it, n)
            parent.appendRow([it])
            self._build(it, n.get("children") or [])

    def _update(self, parent, nodes):
        """Texts, ticks and bold, in place."""
        for i, n in enumerate(nodes):
            it = parent.child(i)
            self._update1(it, n)
            self._update(it, n.get("children") or [])

    def _update1(self, it, n):
        if it.text() != n["label"]:
            it.setText(n["label"])
        tip = (n.get("tip") or n["label"]) + ("" if n.get("qgis") else "\n\n" + QGEO_NOTE)
        if it.toolTip() != tip:
            it.setToolTip(tip)
        if n.get("check") is not None:
            want = CHECKS[n["check"]]
            if it.checkState() != want:
                it.setCheckState(want)
        f = it.font()
        if f.bold() != bool(n.get("bold") or n.get("active")):
            f.setBold(bool(n.get("bold") or n.get("active")))
            it.setFont(f)
        self._markActive(it, n)

    @staticmethod
    def _markActive(it, n):
        """The active layer's rows (where edits go): highlighted."""
        from .lockicons import ACTIVE_BG
        on = bool(n.get("active"))
        if bool(it.data(Qt.ItemDataRole.UserRole + 9)) == on:
            return
        it.setData(on, Qt.ItemDataRole.UserRole + 9)
        if on:
            it.setBackground(QBrush(ACTIVE_BG))
        elif n.get("qgis"):
            it.setBackground(QBrush(SHADE) if is_gpkg_layer(n["id"][1]) else QBrush())
        else:
            shade(it)

    # ------------------------------------------------------------------ events
    def toggled(self, item):
        """A row was ticked / unticked in the list."""
        if self._busy or item.data(KIND) != ROW:
            return
        d = item.data(OBJ)
        if not isinstance(d, (tuple, list)) or len(d) != 2:
            return
        try:
            self.plugin._ensureDock().treeToggled(tuple(d), item.checkState())
        except Exception as e:
            log(f"3D layer list: {d[1]}: {e}")
        self.refreshSoon()

    def _expandedChanged(self, index):
        if self._busy:
            return
        t = self.target(index)
        if t is not None:
            self._expanded["group" if t == "group" else t] = self.tv.isExpanded(index)

    def _selected(self):
        out = []
        for idx in self.tv.selectionModel().selectedIndexes():
            t = self.target(idx)
            if t is not None and t != "group":
                out.append(t)
        return out

    def _selectionChanged(self, *_a):
        if self._busy or getattr(getattr(self.plugin, "quickRows", None), "_busy", False):
            return                       # (the Active in 3D / Recently used rows being redrawn: nobody picked anything)
        try:
            self.plugin._ensureDock().treeSelection(self._selected())
        except Exception as e:
            log(f"3D layer list selection: {e}")

    def selectFromList(self):
        """The strings / wireframes picked elsewhere (a click in the 3D view, the Strings tab) picked here."""
        if not self.active or self._busy or self._groupItem() is None:
            return
        try:
            want = set(self.plugin._ensureDock().treeSelectedIds())
        except Exception as e:
            log(f"3D layer list selection: {e}")
            return
        sm = self.tv.selectionModel()
        self._busy = True
        try:
            first = None
            for it in self._rows():
                nid = tuple(it.data(OBJ) or ())
                if not nid or nid[0] not in ("string", "slayer", "wf"):
                    continue
                on, idx = nid in want, it.index()
                if on != sm.isSelected(idx):
                    sm.select(idx, QItemSelectionModel.SelectionFlag.Select if on
                              else QItemSelectionModel.SelectionFlag.Deselect)
                if on and first is None and nid[0] == "string":
                    first = idx
            p = first.parent() if first is not None else None
            while p is not None and p.isValid() and self.tv.isExpanded(p):
                p = p.parent()
            if first is not None and not p.isValid():        # (scrolling to a row in a closed folder opens it)
                self.tv.scrollTo(first)
        finally:
            self._busy = False

    def _clicked(self, index):
        t = self.target(index)
        if t is None or t == "group":
            return
        try:
            self.plugin._ensureDock().treeClicked(t)
        except Exception as e:
            log(f"3D layer list: {e}")

    def _deleteKey(self):
        """Delete: the strings / saved wireframes picked in the list (the dock warns first)."""
        if any(t[0] in ("string", "slayer", "wf") for t in self._selected()):
            self.plugin._ensureDock().deleteSelected()
