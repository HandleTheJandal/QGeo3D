# -*- coding: utf-8 -*-
"""'QGeo 3D' arrangement of the 3D window's layer list (QGIS 4): two sections above the QGeo 3D objects group.

    Active in 3D (n)            everything shown in the 3D view now: QGIS layers and QGeo 3D objects
    Recently used               picked or ticked lately but not shown now (newest first, kept with the project)
    QGeo 3D objects             (gui/objrows.py)
    ... the QGIS Layers panel's groups and layers (gui/q2ttree.py)

The rows of the two sections are shortcuts: each stands for a layer or object that is also in the list below,
and does what that row does - tick, pick (Layer tab), right-click menu, double-click. QGeo 3D objects are
shaded as in their own group. Qgis2threejs never sees these rows (their kind is neither layer nor material)."""
import json
import time

from qgis.PyQt import sip
from qgis.PyQt.QtCore import QObject, QPoint, Qt, QTimer
from qgis.PyQt.QtGui import QStandardItem
from qgis.core import QgsApplication, QgsProject

from ..core.q2thook import log
from . import objrows as orows
from .lockicons import layer_icon

KIND = orows.KIND
TARGET = Qt.ItemDataRole.UserRole + 5        # ('layer', layer id) or ('obj', (kind, key))
QGROUP, QROW = "quick-group", "quick"
ACTIVE, RECENT = "active", "recent"
RECENT_SHOWN = 8
RECENT_KEPT = 30
RECENT_ENTRY = ("QGeo3D", "recentLayers")
MOVE_DELAY = 3.0    # s after a tick before a row moves between 'Active in 3D' and 'Recently used'
OBJ_KINDS = ("wf", "mesh", "overlay", "slayer")   # QGeo 3D objects listed here (not single strings or files)


def _key(t):
    """Hashable form of a target (JSON turns tuples into lists)."""
    if not t:
        return None
    kind, val = t[0], t[1]
    return (kind, tuple(val) if isinstance(val, (list, tuple)) else val)


class QuickRows(QObject):

    def __init__(self, plugin, window):
        super().__init__(window)
        self.plugin = plugin
        self.wnd = window
        self.tv = window.ui.treeView
        self.model = self.tv.model()
        self.active = False
        self._busy = False
        self._sig = None
        self._expanded = {ACTIVE: True, RECENT: True}
        self._recent = self._loadRecent()
        self._timer = QTimer(self)
        self._timer.setSingleShot(True)
        self._timer.setInterval(200)
        self._timer.timeout.connect(self.refresh)
        self._kick = lambda *_a: self.refreshSoon()
        prj = QgsProject.instance()                       # the list belongs to the project: follow it
        prj.cleared.connect(self._projectCleared)
        prj.readProject.connect(self._projectRead)

    def _projectCleared(self):
        if sip.isdeleted(self):
            return
        self._recent = []
        self.refreshSoon()

    def _projectRead(self, *_a):
        if sip.isdeleted(self):
            return
        self._recent = self._loadRecent()
        self.refreshSoon()

    # ------------------------------------------------------------------ on / off
    def apply(self):
        if self.active:
            return
        self.active = True
        self.model.rowsRemoved.connect(self._kick)          # the list was rebuilt
        self.model.dataChanged.connect(self._dataChanged)
        self.tv.selectionModel().currentChanged.connect(self._currentChanged)
        self.tv.expanded.connect(self._expandedChanged)
        self.tv.collapsed.connect(self._expandedChanged)
        self.plugin.hook.itemsChanged.connect(self._kick)
        self.refreshSoon()

    def restore(self):
        if not self.active:
            return
        self.active = False
        self._timer.stop()
        for sig, slot in ((self.model.rowsRemoved, self._kick), (self.model.dataChanged, self._dataChanged),
                          (self.tv.selectionModel().currentChanged, self._currentChanged),
                          (self.tv.expanded, self._expandedChanged), (self.tv.collapsed, self._expandedChanged),
                          (self.plugin.hook.itemsChanged, self._kick)):
            try:
                sig.disconnect(slot)
            except (TypeError, RuntimeError):
                pass
        self._busy = True
        try:
            self._removeGroups()
        finally:
            self._busy = False
        self._sig = None
        old = getattr(self, "_oldScrollMode", None)
        if old is not None:
            try:
                self.tv.setVerticalScrollMode(old)
            except RuntimeError:
                pass
            self._oldScrollMode = None

    def refreshSoon(self):
        if sip.isdeleted(self) or sip.isdeleted(self._timer):   # the 3D window (our parent) was closed
            self.active = False
            return
        if self.active and not self._busy:
            self._timer.start()

    # ------------------------------------------------------------------ rows
    def owns(self, item):
        return item is not None and item.data(KIND) in (QGROUP, QROW)

    def target(self, index):
        """('layer', id) / ('obj', (kind, key)) for a shortcut row, 'group' for a section heading, else None."""
        if not index.isValid():
            return None
        k = self.model.data(index, KIND)
        if k == QGROUP:
            return "group"
        if k == QROW:
            t = self.model.data(index, TARGET)
            return _key(t)
        return None

    def _groups(self):
        root = self.model.invisibleRootItem()
        return [root.child(r) for r in range(root.rowCount()) if root.child(r).data(KIND) == QGROUP]

    def _removeGroups(self):
        root = self.model.invisibleRootItem()
        for g in self._groups():
            root.removeRow(g.row())

    # ------------------------------------------------------------------ what goes in
    def _layerItems(self):
        """layer id -> its row in the list below (one walk of the model)."""
        out = {}
        stack = [self.model.invisibleRootItem()]
        while stack:
            it = stack.pop()
            for r in range(it.rowCount()):
                ch = it.child(r)
                k = ch.data(KIND)
                if k == "layer":
                    lid = ch.data()
                    if isinstance(lid, str):
                        out[lid] = ch
                elif k not in (QGROUP, QROW, "mtl"):
                    stack.append(ch)
        return out

    def _objNodes(self):
        """QGeo 3D object nodes worth a shortcut: id -> node."""
        out = {}
        try:
            nodes = self.plugin._ensureDock().objectTree()
        except Exception as e:
            log(f"Quick list: {e}")
            return out
        stack = list(nodes)
        while stack:
            n = stack.pop()
            nid = tuple(n["id"])
            if nid[0] in OBJ_KINDS:
                out[nid] = n
            stack.extend(n.get("children") or [])
        return out

    def _entries(self):
        layers, objs = self._layerItems(), self._objNodes()
        active = []
        tl = getattr(self.plugin, "treeLayout", None)
        tl = tl if tl is not None and tl.active else None
        for lid, it in layers.items():
            if it.checkState() == Qt.CheckState.Checked and not (tl is not None and tl.hiddenByGroup(it)):
                active.append(("layer", lid))
        ticked = {t[1] for t in active}
        for nid, n in objs.items():
            if n.get("check") in (True, "partial"):
                if nid[0] == "overlay" and str(nid[1]).startswith("drill:") and nid[1][6:] in ticked:
                    continue                     # the same drillholes as a ticked QGIS layer: listed once
                active.append(("obj", nid))
        order = {tl.layerId(): i for i, tl in enumerate(QgsProject.instance().layerTreeRoot().findLayers())}
        active.sort(key=lambda t: (0, str(t[1])) if t[0] == "obj" else (1, order.get(t[1], 10 ** 6)))
        seen = {_key(t) for t in active}
        recent = []
        for t in self._recent:
            k = _key(t)
            if k in seen or k is None:
                continue
            if (k[0] == "layer" and k[1] in layers) or (k[0] == "obj" and k[1] in objs):
                recent.append(k)
                seen.add(k)
            if len(recent) >= RECENT_SHOWN:
                break
        return active, recent, layers, objs

    # ------------------------------------------------------------------ build
    def refresh(self):
        if not self.active:
            return
        try:
            active, recent, layers, objs = self._entries()
            rows = {ACTIVE: [self._rowSpec(t, layers, objs) for t in active],
                    RECENT: [self._rowSpec(t, layers, objs) for t in recent]}
            sig = tuple((sec, tuple((r["target"], r["label"], r["check"]) for r in rows[sec])) for sec in rows)
            if sig == self._sig and len(self._groups()) == (2 if recent else 1):
                return
            memb = tuple(tuple(r["target"] for r in rows[sec]) for sec in (ACTIVE, RECENT))
            wait = MOVE_DELAY - (time.monotonic() - getattr(self, "_lastTick", 0.0))
            if getattr(self, "_memb", None) is not None and memb != self._memb and wait > 0 and self._groups():
                self._ticksInPlace()                  # a tick: rows move to the other section a moment later
                QTimer.singleShot(int(wait * 1000) + 50, self.refreshSoon)
                return
            self._memb = memb
            self._busy = True
            try:
                self._fill(rows)
            finally:
                self._busy = False
            self._sig = sig
        except RuntimeError as e:                     # window / model gone
            log(f"Quick list: {e}")
            self.active = False

    def _ticksInPlace(self):
        """While a row waits to move: its tick shows what it stands for now."""
        layers, objs = self._layerItems(), self._objNodes()
        self._sig = None            # the rows no longer show what _sig says: a tick back on must redraw them
        self._busy = True
        try:
            for g in self._groups():
                for r in range(g.rowCount()):
                    it = g.child(r)
                    t = _key(it.data(TARGET))
                    if t is None:
                        continue
                    if t[0] == "layer":
                        src = layers.get(t[1])
                        on = src is not None and src.checkState() == Qt.CheckState.Checked
                    else:
                        n = objs.get(t[1])
                        on = n is not None and n.get("check") in (True, "partial")
                    want = Qt.CheckState.Checked if on else Qt.CheckState.Unchecked
                    if it.checkState() != want:
                        it.setCheckState(want)
        finally:
            self._busy = False

    def _rowSpec(self, t, layers, objs):
        if t[0] == "layer":
            it = layers[t[1]]
            ml = QgsProject.instance().mapLayer(t[1])
            return {"target": t, "label": it.text(), "check": it.checkState() == Qt.CheckState.Checked,
                    "icon": layer_icon(ml) if ml is not None else it.icon(), "qgeo": False}
        n = objs[t[1]]
        return {"target": t, "label": n["label"], "check": n.get("check") in (True, "partial"),
                "icon": QgsApplication.getThemeIcon(orows.ICONS.get(n.get("icon"), orows.ICONS["mesh"])), "qgeo": True}

    def _anchor(self):
        """The first row in sight below the two sections, and where it is now - so the list can be scrolled back
        after the sections grow or shrink, and what you are looking at doesn't jump."""
        h = self.tv.viewport().height()
        for y in range(0, h, 4):
            idx = self.tv.indexAt(QPoint(8, y))
            if not idx.isValid():
                continue
            top = idx
            while top.parent().isValid():
                top = top.parent()
            if self.model.data(top, KIND) == QGROUP:
                continue
            it = self.model.itemFromIndex(idx)
            if it is not None:
                return it, self.tv.visualRect(idx).top()
        return None

    def _keepAnchor(self, anchor):
        if anchor is None:
            return
        it, y0 = anchor
        try:
            self.tv.doItemsLayout()
            y1 = self.tv.visualRect(it.index()).top()
        except RuntimeError:
            return
        if y1 != y0:
            sb = self.tv.verticalScrollBar()
            if self.tv.verticalScrollMode() != self.tv.ScrollMode.ScrollPerPixel:
                self._oldScrollMode = self.tv.verticalScrollMode()
                self.tv.setVerticalScrollMode(self.tv.ScrollMode.ScrollPerPixel)
                self.tv.doItemsLayout()
                y1 = self.tv.visualRect(it.index()).top()
            sb.setValue(sb.value() + (y1 - y0))

    def _fill(self, rows):
        anchor = self._anchor()
        try:
            self._fillRows(rows)
        finally:
            self._keepAnchor(anchor)

    def _fillRows(self, rows):
        cur = self.tv.currentIndex()
        keep = _key(self.model.data(cur, TARGET)) if self.model.data(cur, KIND) == QROW else None
        self._removeGroups()
        root = self.model.invisibleRootItem()
        pos = 0
        for sec, title, tip in ((ACTIVE, "Active in 3D", "Everything shown in the 3D view now - QGIS layers and "
                                 "QGeo 3D objects (shaded). Each row is a shortcut to its row further down."),
                                (RECENT, "Recently used", "Layers and objects picked or ticked lately that are not "
                                 "shown now, newest first (kept with the project).")):
            if sec == RECENT and not rows[sec]:
                continue
            g = QStandardItem(f"{title}  ({len(rows[sec])})" if sec == ACTIVE else title)
            g.setData(QGROUP, KIND)
            g.setData(sec, TARGET)
            g.setEditable(False)
            g.setIcon(QgsApplication.getThemeIcon("/mActionShowAllLayers.svg" if sec == ACTIVE
                                                  else "/mActionHistory.svg"))
            g.setToolTip(tip)
            f = g.font()
            f.setItalic(True)
            g.setFont(f)
            for r in rows[sec]:
                it = QStandardItem(r["label"])
                it.setData(QROW, KIND)
                it.setData(list(r["target"][:1]) + [list(r["target"][1]) if isinstance(r["target"][1], tuple)
                                                    else r["target"][1]], TARGET)
                it.setEditable(False)
                it.setCheckable(True)
                it.setCheckState(Qt.CheckState.Checked if r["check"] else Qt.CheckState.Unchecked)
                it.setIcon(r["icon"])
                it.setToolTip(f"{r['label']}\n\nShortcut - the same "
                              f"{'QGeo 3D object' if r['qgeo'] else 'QGIS layer'} as in the list below"
                              + ("\n\n" + orows.QGEO_NOTE if r["qgeo"] else ""))
                if r["qgeo"] or (r["target"][0] == "layer" and orows.is_gpkg_layer(r["target"][1])):
                    orows.shade(it)
                g.appendRow([it])
            root.insertRow(pos, [g])
            self.tv.setExpanded(g.index(), self._expanded.get(sec, True))
            pos += 1
            if keep is not None:                      # the row picked before the rebuild stays picked
                for r in range(g.rowCount()):
                    if _key(g.child(r).data(TARGET)) == keep:
                        self.tv.setCurrentIndex(g.child(r).index())
                        keep = None
                        break

    # ------------------------------------------------------------------ events
    def toggled(self, item):
        """A shortcut was ticked / unticked: the layer or object it stands for is."""
        if self._busy or item.data(KIND) != QROW:
            return
        t = _key(item.data(TARGET))
        on = item.checkState() == Qt.CheckState.Checked
        self._lastTick = time.monotonic()
        try:
            if t[0] == "layer":
                bt = getattr(self.plugin, "blockTree", None)
                if bt is not None:
                    bt.setLayerShown(t[1], on)       # its row below is ticked: Qgis2threejs draws it
            else:
                self.plugin._ensureDock().treeToggled(t[1], item.checkState())
        except Exception as e:
            log(f"Quick list: {e}")
        self.note(t)
        for ms in (700, 1500):                        # a shown / hidden state can come back from the view later
            QTimer.singleShot(ms, self.refreshSoon)       # (refreshSoon checks the window is still there)

    def _dataChanged(self, topLeft, bottomRight, roles=()):
        if self._busy:
            return
        if roles and Qt.ItemDataRole.CheckStateRole not in roles:
            return
        self._lastTick = time.monotonic()             # (a tick anywhere in the list)
        item = self.model.itemFromIndex(topLeft)
        rows, bt = getattr(self.plugin, "objRows", None), getattr(self.plugin, "blockTree", None)
        by_us = (rows is not None and rows._busy) or (bt is not None and getattr(bt, "_sync", False))
        if item is not None and not by_us and not self.owns(item):
            t = self._targetOf(topLeft)
            if t is not None:
                self.note(t)                          # ticked in the list below
        self.refreshSoon()

    def _targetOf(self, index):
        """The layer / object a row of the list stands for (any row)."""
        t = self.target(index)
        if t is not None:
            return None if t == "group" else t
        rows = getattr(self.plugin, "objRows", None)
        o = rows.target(index) if rows is not None else None
        if o is not None and o != "group":
            if o[0] == "qlayer":
                return ("layer", o[1])
            return ("obj", tuple(o)) if o[0] in OBJ_KINDS else None
        if self.model.data(index, KIND) == "layer":
            lid = self.model.data(index, Qt.ItemDataRole.UserRole + 1)
            return ("layer", lid) if isinstance(lid, str) else None
        return None

    def _currentChanged(self, cur, _prev):
        if self._busy or not cur.isValid():
            return
        t = self._targetOf(cur)
        if t is None:
            return
        if self.target(cur) is not None and t[0] == "obj":
            try:                                      # a QGeo 3D object picked here: as if picked below
                self.plugin._ensureDock().treeSelection([t[1]])
            except Exception as e:
                log(f"Quick list: {e}")
        self.note(t)

    def _expandedChanged(self, index):
        if self._busy or self.model.data(index, KIND) != QGROUP:
            return
        self._expanded[self.model.data(index, TARGET)] = self.tv.isExpanded(index)

    # ------------------------------------------------------------------ recently used
    def note(self, t):
        k = _key(t)
        if k is None:
            return
        rec = [k] + [x for x in (_key(y) for y in self._recent) if x != k]
        self._recent = rec[:RECENT_KEPT]
        self._saveRecent()
        self.refreshSoon()

    def _loadRecent(self):
        raw, _ok = QgsProject.instance().readEntry(*RECENT_ENTRY, "[]")
        try:
            return [_key(t) for t in json.loads(raw or "[]") if t]
        except (ValueError, TypeError, IndexError):
            return []

    def _saveRecent(self):
        out = [[k[0], list(k[1]) if isinstance(k[1], tuple) else k[1]] for k in self._recent]
        prj = QgsProject.instance()
        data = json.dumps(out)
        if prj.readEntry(*RECENT_ENTRY, "")[0] == data:
            return
        dirty = prj.isDirty()
        prj.writeEntry(*RECENT_ENTRY, data)
        if not dirty:
            prj.setDirty(False)              # the order of the 'Recently used' list alone is not worth a save question
