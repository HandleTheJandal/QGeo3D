# -*- coding: utf-8 -*-
"""Wireframes kept as QGIS layers (QGIS hosts them, QGeo 3D draws them).

A QGIS vector layer of triangulated surfaces (TIN Z, PolyhedralSurface Z) is a wireframe layer: it sits in the
QGIS Layers panel like any layer and shows on the 2D map, and it is ticked, styled and locked from its one row in
the 3D layer list. Qgis2threejs can't draw TIN geometries, so QGeo 3D draws each feature as a wireframe (fast,
with edges, picking and editing) and Qgis2threejs is kept from building the layer, as for block-centre layers.

- Colour and opacity come from the layer's QGIS style (each feature's symbol: single, categorised by name ...).
- A style change, an edit or a reload redraws it a moment later.
- Edits made in 3D go into the layer's QGIS edit session (only while its pencil is on), unsaved until saved.
- QGeo 3D's own wireframes table (the GeoPackage it saves built wireframes in) is the same thing: once it is a
  QGIS layer, its saved wireframes are listed as that layer's features and take their look from its QGIS style
  (a look changed in QGeo 3D is written back to the style); never drawn twice.
- Triangle edges (not a QGIS symbol property) are kept on the layer, per feature (PROP_EDGES).
- Whether it is drawn in 3D is kept on the layer (custom property), so it comes back with the project.
"""
import contextlib

from qgis.PyQt.QtCore import QObject, QTimer
from qgis.core import Qgis, QgsProject, QgsVectorLayer, QgsWkbTypes

from ..core.q2thook import log

PREFIX = "qwf:"
PROP_IN3D = "qgeo3d/in3d"
PROP_EDGES = "qgeo3d/edges"                 # JSON {feature id or "*": triangle edges on}
PROP_HIDDEN = "qgeo3d/hiddenFeatures"       # JSON [feature ids switched off in 3D while the layer is on]


def hidden_fids(ml):
    import json
    try:
        return {int(x) for x in json.loads(str(ml.customProperty(PROP_HIDDEN, "") or "[]"))}
    except (TypeError, ValueError):
        return set()


def layer_edges(ml):
    import json
    try:
        return json.loads(str(ml.customProperty(PROP_EDGES, "") or "{}"))
    except (TypeError, ValueError):
        return {}


def edges_for(ml, fid, edges=None):
    e = layer_edges(ml) if edges is None else edges
    v = e.get(str(fid), e.get("*"))
    return None if v is None else bool(v)


def is_wireframe_layer(ml):
    """A vector layer of triangulated surfaces (what Qgis2threejs can't draw)."""
    if not isinstance(ml, QgsVectorLayer) or not ml.isValid():
        return False
    try:
        return QgsWkbTypes.displayString(QgsWkbTypes.flatType(ml.wkbType())) in ("TIN", "PolyhedralSurface",
                                                                                   "Triangle")
    except Exception:
        return False


def write_look(ml, fid, st):
    """A wireframe's look (colour, opacity, edges) into its layer's QGIS style: its category's symbol (categorised
    renderer) or the layer's symbol and opacity (single symbol); triangle edges on the layer (PROP_EDGES)."""
    import json
    from qgis.core import QgsCategorizedSymbolRenderer, QgsSingleSymbolRenderer
    from qgis.PyQt.QtGui import QColor
    col, op, edges = st.get("color"), st.get("opacity"), st.get("edges")
    r = ml.renderer()
    changed = False
    if isinstance(r, QgsCategorizedSymbolRenderer):
        f = ml.getFeature(fid)
        val = f[r.classAttribute()] if f.isValid() and r.classAttribute() in ml.fields().names() else None
        for i, c in enumerate(r.categories()):
            if val is not None and str(c.value()) == str(val):
                sym = c.symbol().clone()
                if col:
                    sym.setColor(QColor(col))
                    with contextlib.suppress(Exception):
                        sym.symbolLayer(0).setStrokeColor(QColor(col))
                if op is not None:
                    sym.setOpacity(min(1.0, float(op) / max(ml.opacity(), 1e-6)))
                r.updateCategorySymbol(i, sym)
                changed = True
                break
    elif isinstance(r, QgsSingleSymbolRenderer) and r.symbol() is not None:
        if col:
            sym = r.symbol().clone()
            sym.setColor(QColor(col))
            with contextlib.suppress(Exception):
                sym.symbolLayer(0).setStrokeColor(QColor(col))
            r.setSymbol(sym)
        if op is not None:
            ml.setOpacity(min(1.0, float(op) / max(r.symbol().opacity(), 1e-6)))
        changed = True
    if edges is not None:
        e = layer_edges(ml)
        key = str(fid) if isinstance(r, QgsCategorizedSymbolRenderer) or e.get(str(fid)) is not None else "*"
        if e.get(key) != bool(edges):
            e[key] = bool(edges)
            ml.setCustomProperty(PROP_EDGES, json.dumps(e))
    if changed:
        ml.triggerRepaint()
        with contextlib.suppress(Exception):
            from qgis.utils import iface
            iface.layerTreeView().refreshLayerSymbology(ml.id())


def style_from_looks(ml, field, looks):
    """A categorised QGIS style for a wireframes layer: one category per value of `field`, each with its
    wireframe's look {value: {'color', 'opacity', 'edges', 'name'}}; edges kept per feature (PROP_EDGES)."""
    import json
    from qgis.core import QgsCategorizedSymbolRenderer, QgsFillSymbol, QgsRendererCategory
    cats, edges = [], {}
    for val, lk in looks.items():
        col = lk.get("color") or "#e0503c"
        sym = QgsFillSymbol.createSimple({"color": col, "outline_color": col, "outline_width": "0.1"})
        sym.setOpacity(float(lk.get("opacity", 1.0)))
        cats.append(QgsRendererCategory(val, sym, str(lk.get("name") or val)))
    ml.setRenderer(QgsCategorizedSymbolRenderer(field, cats))
    ml.setOpacity(1.0)
    for f in ml.getFeatures():
        lk = looks.get(f[field])
        if lk is not None and lk.get("edges") is not None:
            edges[str(f.id())] = bool(lk["edges"])
    ml.setCustomProperty(PROP_EDGES, json.dumps(edges))


def mid_of(lid, fid):
    return f"{PREFIX}{lid}:{fid}"


def parse(mid):
    """(layer id, feature id) of a hosted wireframe's mesh id, or None."""
    s = str(mid)
    if not s.startswith(PREFIX):
        return None
    lid, _sep, fid = s[len(PREFIX):].rpartition(":")
    try:
        return lid, int(fid)
    except ValueError:
        return None


class HostedWireframes(QObject):
    """lid -> mesh ids drawn for it; keeps them in step with the layer."""

    def __init__(self, dock):
        super().__init__(dock)
        self.dock = dock
        self.mids = {}                       # lid -> [mesh ids] (hosted ones, and QGeo's saved ones it shows)
        self._ownCopy = {}                   # saved wireframe's mesh id -> (lid, stand-in mesh id) until it loads
        self._applying = False               # a look being set from QGIS (not written back to it)
        self._keepHidden = {}                # lid -> saved wireframes to keep hidden when the layer is first shown
        self._showing = False
        self._watchedHook = None
        self._wired = set()
        self._timers = {}
        self._quietUntil = 0.0
        prj = QgsProject.instance()
        prj.layersWillBeRemoved.connect(self._removed)
        self._quietSlot = lambda *_a: self._quiet(8)
        for sig in (prj.cleared, prj.readProject):       # Qgis2threejs resets its list then: not the user
            sig.connect(self._quietSlot)

    def stop(self):
        """The panel goes (plugin unloaded): no project signals left pointing at it."""
        prj = QgsProject.instance()
        for sig, slot in ((prj.layersWillBeRemoved, self._removed), (prj.cleared, self._quietSlot),
                          (prj.readProject, self._quietSlot)):
            with contextlib.suppress(TypeError, RuntimeError):
                sig.disconnect(slot)
        for t in self._timers.values():
            t.stop()

    def _quiet(self, s):
        import time
        self._quietUntil = time.time() + s

    @property
    def hook(self):
        return self.dock.hook

    # ------------------------------------------------------------------ show / hide
    def show(self, ml, on):
        """The layer's row ticked / unticked in the 3D layer list."""
        import time
        lid = ml.id()
        if time.time() > self._quietUntil and str(ml.customProperty(PROP_IN3D, "0")) != ("1" if on else "0"):
            with contextlib.suppress(Exception):
                ml.setCustomProperty(PROP_IN3D, "1" if on else "0")
        if on and not self._live(lid):
            self.draw(ml)
        keep = self._keepHidden.pop(lid, set()) if on else set()
        hid = hidden_fids(ml) if on else set()
        self._showing = True                            # (the whole layer: not one feature switched)
        try:
            for mid in self.mids.get(lid, []):
                if mid in self.hook.meshes:
                    p = parse(mid)
                    self.hook.setMeshVisible(mid, on and mid not in keep and not (p and p[1] in hid))
        finally:
            self._showing = False
        self._wire(ml)
        QTimer.singleShot(0, self.dock._fillWfList)

    def hosts(self, lid):
        """A layer whose triangles QGeo 3D draws (Qgis2threejs can't): its 3D look comes from its QGIS style."""
        return lid in self.mids

    def setLayerOpacity(self, lid, percent):
        """Opacity of a wireframe layer QGeo 3D draws: the QGIS layer's own opacity (which the drawing follows, and
        the QGIS map shows too). The 3D style's opacity setting is Qgis2threejs's and never reached it."""
        ml = QgsProject.instance().mapLayer(lid)
        if ml is None or not self.hosts(lid):
            return False
        ml.setOpacity(max(0.0, min(1.0, float(percent) / 100.0)))
        ml.triggerRepaint()
        self.soon(lid)
        return True

    def _live(self, lid):
        return any(m in self.hook.meshes for m in self.mids.get(lid, []))

    def isShown(self, lid):
        return any(m in self.hook.meshes and m not in self.hook.hiddenMeshes for m in self.mids.get(lid, []))

    def _ownWireframes(self, ml):
        """QGeo 3D's own wireframes table: feature wf_no -> its saved wireframe's mesh id."""
        import os
        try:
            wp = self.dock.wireframeGpkg()
        except Exception:
            wp = None
        src = ml.source().split("|")
        if not wp or os.path.normcase(os.path.abspath(src[0])) != os.path.normcase(os.path.abspath(wp)):
            return None
        lname = next((p.split("=", 1)[1] for p in src[1:] if p.lower().startswith("layername=")), "")
        if lname and lname.lower() != "wireframes":
            return None
        return {f.id(): f"built{f['wf_no']}" for f in ml.getFeatures()
                if "wf_no" in ml.fields().names() and f["wf_no"] is not None}

    def draw(self, ml):
        """(Re)draw every feature of the layer as a wireframe in its QGIS colour."""
        from ..core.mesh import read_qgis_features
        lid = ml.id()
        own = self._ownWireframes(ml) or {}
        hidden = not self.isShown(lid) and self._live(lid)
        for mid in self.mids.get(lid, []):             # the old drawing (not QGeo's saved wireframes: theirs)
            if str(mid).startswith(PREFIX) and mid in self.hook.meshes:
                self.hook.removeMesh(mid)
        mids = []
        try:
            feats = read_qgis_features(ml, self.dock.projectCrs())
        except Exception as e:
            self.dock.plugin._msg(f"{ml.name()}: could not read its triangles - {e}", Qgis.MessageLevel.Critical, 8)
            return []
        self._watch()
        colours = self._colours(ml, [f for _fid, f, _m in feats])
        edges = layer_edges(ml)
        for fid, _f, mesh in feats:
            if fid in own and own[fid] in self.hook.meshes:
                mids.append(own[fid])                   # already drawn as a saved wireframe: its look from QGIS
                self._ownCopy.pop(own[fid], None)
                col, op = colours.get(fid, (None, None))
                self._setLook(own[fid], col, op, edges_for(ml, fid, edges))
                continue
            if not len(mesh.triangles):
                continue
            col, op = colours.get(fid, (None, 1.0))
            mid = mid_of(lid, fid)
            try:
                self.hook.addMesh(mesh, color=col, opacity=op, mid=mid, zoom=False)
                mids.append(mid)
                e = edges_for(ml, fid, edges)
                if e is not None:
                    self._setLook(mid, None, None, e)
                if fid in own:                          # a saved wireframe not loaded yet (project opening):
                    self._ownCopy[own[fid]] = (lid, mid)    # a stand-in, swapped for it when it loads
            except Exception as e:
                log(f"Wireframe layer {ml.name()} feature {fid}: {e}")
        self.mids[lid] = mids
        self._showing = True
        try:
            if hidden:
                for mid in mids:
                    self.hook.setMeshVisible(mid, False)
            else:
                hid = hidden_fids(ml)
                for mid in mids:
                    p = parse(mid)
                    if p and p[1] in hid and mid in self.hook.meshes:
                        self.hook.setMeshVisible(mid, False)
        finally:
            self._showing = False
        return mids

    def _setLook(self, mid, col, op, edges):
        if mid not in self.hook.meshes or (col is None and op is None and edges is None):
            return
        cur = self.hook.meshStyle(mid) or {}
        if (col is None or str(cur.get("color", "")).lower() == str(col).lower()) and \
                (op is None or abs(float(cur.get("opacity", 1.0)) - float(op)) < 1e-3) and \
                (edges is None or bool(cur.get("edges", True)) == bool(edges)):
            return
        self._applying = True
        try:
            self.hook.setMeshStyle(mid, color=col, opacity=op, edges=edges)
        finally:
            self._applying = False

    def _watch(self):
        """Looks changed in QGeo 3D (menu, Layer tab) written back to the layer's QGIS style."""
        h = self.hook
        if h is None or self._watchedHook is h:
            return
        h.__dict__.setdefault("_styleWatchers", []).append(self._styled)
        h.__dict__.setdefault("_visWatchers", []).append(self._visChanged)
        self._watchedHook = h

    def _visChanged(self, mid, on):
        """One feature of a wireframe layer switched on / off in 3D (its row, its menu): kept on the layer, so it
        comes back that way with the project. (The whole layer switched: not recorded per feature.)"""
        if self._showing:
            return
        p = parse(mid)
        if p is None:
            return
        ml = QgsProject.instance().mapLayer(p[0])
        if ml is None or not self.isShown(p[0]) and not on:
            return
        import json
        hid = hidden_fids(ml)
        new = (hid - {p[1]}) if on else (hid | {p[1]})
        if new != hid:
            ml.setCustomProperty(PROP_HIDDEN, json.dumps(sorted(new)))

    def _layerOf(self, mid):
        """(layer, feature id) a drawn wireframe belongs to: a hosted one, or a saved one shown by its table."""
        p = parse(mid)
        if p is not None:
            ml = QgsProject.instance().mapLayer(p[0])
            return (ml, p[1]) if ml is not None else (None, None)
        for lid, ids in self.mids.items():
            if mid in ids:
                ml = QgsProject.instance().mapLayer(lid)
                own = self._ownWireframes(ml) if ml is not None else None
                fid = next((f for f, m in (own or {}).items() if m == mid), None)
                if fid is not None:
                    return ml, fid
        return None, None

    def _styled(self, mid):
        if self._applying:
            return
        ml, fid = self._layerOf(mid)
        if ml is None:
            return
        try:
            write_look(ml, fid, self.hook.meshStyle(mid) or {})
        except Exception as e:
            log(f"Wireframe look to QGIS ({ml.name()}): {e}")

    def ownLoaded(self, own_mid):
        """A saved wireframe has just been drawn: take out the stand-in the layer of its table drew while it wasn't
        there yet (else it is in the view twice), and let the layer's row switch the saved one instead; its look
        comes from the layer's QGIS style."""
        lid, copy = self._ownCopy.pop(own_mid, (None, None))
        if copy is None:
            for l2, ids in self.mids.items():          # (a saved one the layer already lists: its QGIS look)
                if own_mid in ids:
                    self.soon(l2)
            return
        if copy not in self.hook.meshes:                # (its layer gone meanwhile: nothing to swap)
            return
        shown = copy not in self.hook.hiddenMeshes
        self.hook.removeMesh(copy)
        ids = self.mids.get(lid, [])
        self.mids[lid] = [own_mid if m == copy else m for m in ids]
        if not shown and own_mid in self.hook.meshes:
            self.hook.setMeshVisible(own_mid, False)
        self.soon(lid)
        QTimer.singleShot(0, self.dock._fillWfList)

    @staticmethod
    def _colours(ml, feats):
        """fid -> (colour, opacity) from the layer's renderer."""
        from qgis.core import QgsExpressionContextUtils, QgsRenderContext
        out = {}
        r = ml.renderer()
        if r is None:
            return out
        ctx = QgsRenderContext()                  # (with the layer's scopes and each feature set: rule-based and
        ctx.expressionContext().appendScopes(QgsExpressionContextUtils.globalProjectLayerScopes(ml))
        try:                                      # expression styles pick the feature's own symbol)
            r.startRender(ctx, ml.fields())
            for f in feats:
                ctx.expressionContext().setFeature(f)
                sym = r.symbolForFeature(f, ctx)
                if sym is None:
                    continue
                c = sym.color()
                out[f.id()] = (c.name(), round(ml.opacity() * sym.opacity() * c.alphaF(), 2))
        except Exception as e:
            log(f"Wireframe layer colours: {e}")
        finally:
            with contextlib.suppress(Exception):
                r.stopRender(ctx)
        return out

    # ------------------------------------------------------------------ keep in step
    def _wire(self, ml):
        lid = ml.id()
        if lid in self._wired:
            return
        self._wired.add(lid)
        for sig in ("rendererChanged", "styleChanged", "dataChanged", "afterCommitChanges", "afterRollBack",
                    "geometryChanged", "opacityChanged"):
            s = getattr(ml, sig, None)
            if s is not None:
                with contextlib.suppress(Exception):
                    s.connect(lambda *_a, i=lid: self.soon(i))

    def soon(self, lid):
        t = self._timers.get(lid)
        if t is None:
            t = QTimer(self)
            t.setSingleShot(True)
            t.setInterval(400)
            t.timeout.connect(lambda i=lid: self._redraw(i))
            self._timers[lid] = t
        t.start()

    def _redraw(self, lid):
        ml = QgsProject.instance().mapLayer(lid)
        if ml is None or not self._live(lid):
            return
        if getattr(self.dock, "_savingHosted", False):
            return                                     # our own write coming back
        self.draw(ml)
        self.dock._fillWfList()

    def _removed(self, lids):
        gone = set(lids)
        for own_mid in [k for k, (lid, _c) in self._ownCopy.items() if lid in gone]:
            self._ownCopy.pop(own_mid, None)
        for lid in lids:
            for mid in self.mids.pop(lid, []):
                if str(mid).startswith(PREFIX) and mid in self.hook.meshes:
                    with contextlib.suppress(Exception):
                        self.hook.removeMesh(mid)
            self._wired.discard(lid)
            t = self._timers.pop(lid, None)          # its redraw timer goes with it (one a layer stayed behind)
            if t is not None:
                t.stop()
                t.deleteLater()

    def reapply(self):
        """After a project is read (3D window open): layers that were drawn in 3D are ticked again."""
        bt = getattr(self.dock.plugin, "blockTree", None)
        if bt is None:
            return
        for ml in QgsProject.instance().mapLayers().values():
            if is_wireframe_layer(ml) and str(ml.customProperty(PROP_IN3D, "0")) == "1":
                with contextlib.suppress(Exception):
                    bt.setLayerShown(ml.id(), True)

    # ------------------------------------------------------------------ edits back to the layer
    def save(self, mid, mesh):
        """Write an edited hosted wireframe back to its feature. True when written."""
        from qgis.core import QgsGeometry
        from ..core import lock, tinwkb
        from ..core.q2thook import is_protected
        p = parse(mid)
        if p is None:
            return False
        lid, fid = p
        ml = QgsProject.instance().mapLayer(lid)
        if ml is None:
            return False
        if lock.is_locked(ml):
            self.dock.plugin._msg(f"{ml.name()} is not being edited - switch editing on (the pencil) to change it.",
                                  Qgis.MessageLevel.Warning, 8)
            return False
        if is_protected(ml.source().split("|")[0]):
            self.dock.plugin._msg(f"{ml.name()} is in a protected folder - not saved.", Qgis.MessageLevel.Warning, 8)
            return False
        v = mesh.vertices
        prj = self.dock.projectCrs()
        if ml.crs().isValid() and prj is not None and ml.crs() != prj:
            from ..core.crs import transform_xyz
            v = transform_xyz(v, prj, ml.crs())
        g = QgsGeometry()
        g.fromWkb(tinwkb.tin_wkb(v, mesh.triangles))
        self.dock._savingHosted = True
        try:
            ok = ml.changeGeometry(fid, g)               # into QGIS's edit session: unsaved until saved there
            ml.triggerRepaint()
        finally:
            QTimer.singleShot(800, lambda: setattr(self.dock, "_savingHosted", False))
        if not ok:
            self.dock.plugin._msg(f"{ml.name()}: the layer did not accept the change - not saved.", Qgis.MessageLevel.Warning, 8)
        return bool(ok)


def hosted_opacity(lid, percent=None):
    """For the layer menu and the 3D style panel: if QGeo 3D draws this layer, set its opacity (percent given)
    and return True; with no percent, its opacity now in % (None when QGeo 3D doesn't draw it)."""
    try:
        from qgis.utils import plugins
        hw = getattr(getattr(plugins.get("QGeo3D"), "dock", None), "hostedWf", None)
    except Exception:
        hw = None
    if hw is None or not hw.hosts(lid):
        return None if percent is None else False
    if percent is None:
        ml = QgsProject.instance().mapLayer(lid)
        return round(ml.opacity() * 100) if ml is not None else None
    return hw.setLayerOpacity(lid, percent)
