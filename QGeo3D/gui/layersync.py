# -*- coding: utf-8 -*-
"""3D follows QGIS (QGIS 4 / Qgis2threejs 3.x, and QGIS 3.34+ / Qgis2threejs 2.10+): QGeo 3D manages what Qgis2threejs draws.

- Ticking a vector layer in the QGIS Layers panel (or a group above it) draws it in 3D; unticking takes it
  out. A view saved with the project opens as it was saved (it may show layers hidden on the map); a new
  view starts with what is visible in QGIS, and "Match 3D to QGIS layers now" does that at any time.
  Very large layers are not started unasked.
- Rasters and point clouds are never switched on or off here: a visible basemap or image must not turn into
  a DEM build. Tick DEMs / point clouds in the 3D window as before.
- The first time a layer goes into 3D it gets defaults for its kind (lines and polygons with Z at their Z;
  flat polygons and points draped on the DEM shown in 3D, if there is one). Settings already made for a
  layer (in the 3D window or QGeo 3D) are never overwritten.
- A layer's QGIS style or filter changing redraws it in 3D a moment later (outside the signal, once for a
  burst of changes) - colours come from the QGIS symbology.
- Ticking a layer in the 3D window by hand still works; it is only changed again when the layer is switched
  in QGIS.
- Three ways to link (mode()): 'manual' - nothing follows anything; 'oneway' - 3D follows QGIS as above;
  'twoway' - as well, ticking / unticking a vector layer in the 3D window's list switches it in the QGIS
  Layers panel (fromView).

Uses Qgis2threejs' own objects: window.settings (layers, properties), window.getDefaultProperties,
the layer list's check boxes (which build / hide as when clicked) and taskManager.addBuildLayerTask."""
from qgis.PyQt import sip
from qgis.PyQt.QtCore import QObject, QSettings, QTimer
from qgis.core import Qgis, QgsProject

from . import q2tlayers as Q

KEY_ON = "/QGeo3D/followQgisLayers"          # before 0.16.6: on / off
KEY_MODE = "/QGeo3D/layerSyncMode"
MODES = (("manual", "Manual"), ("oneway", "QGIS → 3D"), ("twoway", "Two-way"))
MODE_TIPS = {"manual": "The 3D view and the QGIS Layers panel are ticked separately",
             "oneway": "Ticking / unticking a vector layer in the QGIS Layers panel shows / hides it in 3D",
             "twoway": "Ticking / unticking a vector layer in either list switches it in the other"}

# Qgis2threejs const.LayerType
DEM, POINT, LINESTRING, POLYGON, POINTCLOUD = 0, 1, 2, 3, 4
VECTOR = (POINT, LINESTRING, POLYGON)
BIG_LAYER = 50000                # features: not put into 3D unasked when the view opens


_SUPPORTED = None


def supported():
    """Qgis2threejs' window API that the single layer list drives: Qgis2threejs 3.x (QGIS 4) or 2.10+ (QGIS 3.34+,
    whose window has the same layer settings, tree view and build tasks). Checked once, by what is there rather
    than by version numbers."""
    global _SUPPORTED
    if _SUPPORTED is None:
        try:
            from Qgis2threejs.core.exportsettings import ExportSettings
            from Qgis2threejs.gui.treeview import Q3DTreeView
            from Qgis2threejs.gui.window import PropertiesDialog  # noqa: F401
            from Qgis2threejs.core.build.vector.object import ObjectType  # noqa: F401
            _SUPPORTED = Qgis.versionInt() >= 33400 and all(
                hasattr(ExportSettings, n) for n in ("getLayer", "setLayer", "layers")) and \
                hasattr(Q3DTreeView, "itemFromLayerId")
        except Exception:
            _SUPPORTED = False
    return _SUPPORTED


def mode():
    """'manual' | 'oneway' | 'twoway'."""
    if not supported():
        return "manual"
    s = QSettings()
    m = s.value(KEY_MODE, "", type=str)
    if m not in dict(MODES):
        m = "oneway" if s.value(KEY_ON, True, type=bool) else "manual"
    return m


def set_mode(m):
    if m in dict(MODES):
        QSettings().setValue(KEY_MODE, m)


def enabled():
    return mode() != "manual"


def set_enabled(on):
    set_mode("oneway" if on else "manual")


def _gone(ml):
    """True for no layer, or one that was removed from the project (Qgis2threejs can still list it)."""
    return ml is None or sip.isdeleted(ml)


def _log(msg):
    try:
        from ..core.q2thook import log
        log(msg)
    except Exception:                       # nosec B110 - logging must never fail
        return


class LayerSync(QObject):

    def __init__(self, window, set_shown, notify=None, is_shown=None):
        """window: the Qgis2threejs window. set_shown(layerId, on): ticks / unticks a layer in its list.
        notify(text): a message for the user. is_shown(layerId): whether the layer is in the 3D view now -
        for layers QGeo 3D draws itself (block models), which Qgis2threejs never counts as visible."""
        super().__init__(window)
        self.w = window
        self.setShown = set_shown
        self.isShown = is_shown
        self.notify = notify
        self._seen = {}                      # layerId -> visible in QGIS at the last look
        self.twoWay = False                  # ticks in the 3D list switch the layer in QGIS too
        self.active = False
        self._styled = {}                    # layerId -> map layer whose style signals are connected
        self._pending = set()                # layers to redraw
        self._full = QTimer(self)
        self._full.setSingleShot(True)
        self._full.setInterval(300)
        self._full.timeout.connect(self.syncAll)
        self._kick = lambda *_a: self._full.start()      # the tree's signals carry arguments
        self._redraw = QTimer(self)
        self._redraw.setSingleShot(True)
        self._redraw.setInterval(400)
        self._redraw.timeout.connect(self._rebuildPending)

    # ------------------------------------------------------------ on / off
    def start(self):
        if self.active:
            return
        self.active = True
        root = QgsProject.instance().layerTreeRoot()
        for s in (root.visibilityChanged, root.addedChildren, root.removedChildren):
            s.connect(self._kick)
        self.syncAll()

    def stop(self):
        if not self.active:
            return
        self.active = False
        root = QgsProject.instance().layerTreeRoot()
        for s in (root.visibilityChanged, root.addedChildren, root.removedChildren):
            try:
                s.disconnect(self._kick)
            except (TypeError, RuntimeError):
                pass
        for lid, ml in list(self._styled.items()):
            self._unwatch(lid, ml)
        self._styled = {}
        self._seen = {}
        self._full.stop()
        self._redraw.stop()

    # ------------------------------------------------------------ sync
    def _settingsLayers(self):
        try:
            return list(self.w.settings.layers())
        except RuntimeError:                 # window gone
            self.stop()
            return []

    def _shown(self, lyr):
        if self.isShown is not None:
            try:
                return bool(self.isShown(lyr.layerId))
            except Exception as e:           # fall back to Qgis2threejs' own flag
                _log(f"3D follow QGIS: {lyr.name}: {e}")
        return bool(lyr.visible)

    def fromView(self, layerId, on):
        """Two-way link: a vector layer was ticked / unticked in the 3D window's list - switch it in the QGIS
        Layers panel. Groups above it are switched on if that is what it takes to show it; other layers that
        then appear on the map are not pulled into 3D."""
        if not (self.active and self.twoWay):
            return
        root = QgsProject.instance().layerTreeRoot()
        node = root.findLayer(layerId)
        lyr = next((x for x in self._settingsLayers() if x.layerId == layerId), None)
        if node is None or lyr is None or lyr.type not in VECTOR or bool(node.isVisible()) == bool(on):
            return
        if on:
            node.setItemVisibilityCheckedParentRecursive(True)
        else:
            node.setItemVisibilityChecked(False)
        for x in self._settingsLayers():        # note how QGIS is now, without acting on it
            if x.type in VECTOR and x.layerId in self._seen and not _gone(x.mapLayer):
                n = root.findLayer(x.layerId)
                self._seen[x.layerId] = bool(n is not None and n.isVisible())

    def matchNow(self):
        """Make the 3D view's vector layers exactly those visible in QGIS (QGeo 3D menu)."""
        self._seen = {}
        self.syncAll(match=True)

    def syncAll(self, match=False):
        """Vector layers whose QGIS visibility changed since the last look are put into / taken out of 3D.
        A layer ticked by hand in the 3D window stays as it is until it is switched in QGIS.
        The first look only notes how things are, so a view saved with the project (which may show layers
        that are hidden on the map) opens as it was saved - unless nothing is in 3D yet (a new view) or
        `match` is set: then the view is matched to QGIS."""
        if not self.active:
            return
        first = not self._seen
        root = QgsProject.instance().layerTreeRoot()
        big = []
        layers = self._settingsLayers()
        note_only = first and not match and any(self._shown(lyr) for lyr in layers if lyr.type in VECTOR)
        for lyr in layers:
            if lyr.type not in VECTOR or _gone(lyr.mapLayer):
                continue
            node = root.findLayer(lyr.layerId)
            want = bool(node is not None and node.isVisible())
            self._watch(lyr)
            changed = self._seen.get(lyr.layerId) != want
            self._seen[lyr.layerId] = want
            if note_only or not changed or want == self._shown(lyr):
                continue
            if want and first:               # opening the view: don't start very large builds unasked
                try:
                    n = lyr.mapLayer.featureCount()
                except Exception:
                    n = 0
                if n > BIG_LAYER:
                    big.append(lyr.name)
                    continue
            if want and not lyr.properties:
                try:
                    lyr.properties = Q.default_props(self.w, lyr)
                except Exception as e:      # Qgis2threejs fills its own defaults when it builds
                    _log(f"3D defaults for {lyr.name}: {e}")
            try:
                self.setShown(lyr.layerId, want)
            except Exception as e:
                _log(f"3D follow QGIS: {lyr.name}: {e}")
        ids = {lyr.layerId for lyr in layers}
        for lid in [k for k in self._styled if k not in ids]:      # layers gone from the window
            self._unwatch(lid, self._styled.pop(lid))
        for lid in [k for k in self._seen if k not in ids]:
            del self._seen[lid]
        if big and self.notify is not None:
            self.notify(f"{len(big)} large layer(s) on in QGIS were not put into 3D automatically "
                        f"({', '.join(big[:4])}{' …' if len(big) > 4 else ''}). Untick and tick one in the QGIS "
                        "Layers panel to draw it.")

    # ------------------------------------------------------------ style / filter changes
    def _watch(self, lyr):
        ml = lyr.mapLayer
        if _gone(ml) or self._styled.get(lyr.layerId) is ml:
            return
        old = self._styled.get(lyr.layerId)
        if old is not None:
            self._unwatch(lyr.layerId, old)
        slot = self._slot(lyr.layerId)
        for name in ("rendererChanged", "styleChanged", "subsetStringChanged"):
            sig = getattr(ml, name, None)
            if sig is not None:
                sig.connect(slot)
        ml._q2t4SyncSlot = slot
        self._styled[lyr.layerId] = ml

    def _unwatch(self, lid, ml):
        try:
            slot = getattr(ml, "_q2t4SyncSlot", None)
            if slot is None:
                return
            for name in ("rendererChanged", "styleChanged", "subsetStringChanged"):
                sig = getattr(ml, name, None)
                if sig is not None:
                    try:
                        sig.disconnect(slot)
                    except TypeError:
                        pass
        except RuntimeError:                 # the layer was removed from the project: nothing to disconnect
            return

    def _slot(self, lid):
        def changed(*_a):
            self._pending.add(lid)
            self._redraw.start()             # a moment later: QGIS is still swapping the renderer now
        return changed

    def _rebuildPending(self):
        ids, self._pending = self._pending, set()
        if not self.active:
            return
        for lyr in self._settingsLayers():
            if lyr.layerId in ids and lyr.visible and lyr.type in VECTOR and not _gone(lyr.mapLayer):
                try:
                    self.w.controller.taskManager.addBuildLayerTask(lyr)
                except Exception as e:
                    _log(f"3D redraw {lyr.name}: {e}")


def make(window, set_shown, notify=None, is_shown=None):
    """A started LayerSync for a Qgis2threejs window, or None where it doesn't apply / is switched off."""
    if not enabled():
        return None
    s = LayerSync(window, set_shown, notify, is_shown)
    s.twoWay = mode() == "twoway"
    QTimer.singleShot(0, s.start)
    return s


__all__ = ["LayerSync", "make", "enabled", "set_enabled", "supported", "mode", "set_mode", "MODES", "MODE_TIPS"]
