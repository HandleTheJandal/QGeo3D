# -*- coding: utf-8 -*-
"""Labels in the 3D view for QGIS layers drawn there (QGIS 4): hole IDs, assay values, any field.

Set from a layer's menu in the 3D layer list (Labels ▸ ...), not from a panel: a point or polygon layer is
labelled with one field at each feature (collar names ...); a line layer of drillhole traces / intervals can
show the hole ID at the top of each hole and a field's value half way along each interval.

The choice is kept on the layer (custom property, so it is saved with the project) and the labels follow
the layer: they are drawn while it is ticked in the 3D layer list, taken away when it is unticked, and put
back when the 3D view is opened again. Drawn by QGeo 3D's own label layer (hook.setLabels)."""
import json

from qgis.PyQt import sip
from qgis.PyQt.QtCore import QObject, QTimer
from qgis.core import Qgis, QgsCoordinateTransform, QgsPointXY, QgsProject, QgsWkbTypes

from ..core.q2thook import log

PROP = "qgeo3d/labels"
MAX_LABELS = 5000
ID_COLOUR, VALUE_COLOUR = "#ffffff", "#f2c12e"
# how a kind of label looks: size px, colour, bold, halo (outline) width px and colour, a box behind the text
# (colour, opacity %), and whether labels that overlap others are drawn anyway
# match: each label in the colour QGIS draws its feature with (the pipe's colour), not `color`
STYLE_KEYS = ("size", "color", "match", "bold", "halo", "halo_color", "box", "box_color", "box_opacity", "overlap")


def default_style(kind, line=True):
    """kind: 'ids' (hole IDs) or 'vals' (values / a point or polygon layer's field)."""
    if kind == "ids":
        return {"size": 11, "color": ID_COLOUR, "match": False, "bold": True, "halo": 2, "halo_color": "#000000",
                "box": False, "box_color": "#000000", "box_opacity": 55, "overlap": True}
    return {"size": 10 if line else 11, "color": VALUE_COLOUR if line else ID_COLOUR, "match": False, "bold": False,
            "halo": 2,
            "halo_color": "#000000", "box": False, "box_color": "#000000", "box_opacity": 55, "overlap": False}


def get(ml):
    """{'ids': bool, 'field': name or None, 'vals': bool (values / field labels shown), 'style': {'ids': {...},
    'vals': {...}}} set for a layer."""
    try:
        st = json.loads(ml.customProperty(PROP, "") or "{}")
    except (TypeError, ValueError):
        st = {}
    line = is_line(ml)
    style = {}
    for k in ("ids", "vals"):
        d = default_style(k, line)
        d.update({a: b for a, b in ((st.get("style") or {}).get(k) or {}).items() if a in STYLE_KEYS})
        style[k] = d
    return {"ids": bool(st.get("ids")), "field": st.get("field") or None, "vals": bool(st.get("vals", True)),
            "style": style}


def store(ml, st):
    line = is_line(ml)
    style = {}
    for k in ("ids", "vals"):                    # only what differs from the defaults is kept
        d, cur = default_style(k, line), (st.get("style") or {}).get(k) or {}
        diff = {a: cur[a] for a in STYLE_KEYS if a in cur and cur[a] != d[a]}
        if diff:
            style[k] = diff
    out = {"ids": bool(st.get("ids")), "field": st.get("field") or None}
    if not st.get("vals", True):
        out["vals"] = False
    if style:
        out["style"] = style
    if out["ids"] or out["field"] or style:
        ml.setCustomProperty(PROP, json.dumps(out))
    else:
        ml.removeCustomProperty(PROP)
    QgsProject.instance().setDirty(True)


def symbol_colours(ml):
    """(colour_of(feature) -> '#rrggbb' as the layer's QGIS symbology draws it, done()) - or (None, no-op)."""
    from qgis.core import QgsExpressionContext, QgsExpressionContextUtils, QgsRenderContext
    r = ml.renderer()
    if r is None:
        return None, lambda: None
    r = r.clone()
    ctx = QgsRenderContext()
    ec = QgsExpressionContext(QgsExpressionContextUtils.globalProjectLayerScopes(ml))
    ctx.setExpressionContext(ec)
    try:
        r.startRender(ctx, ml.fields())
    except Exception as e:
        log(f"Label colours of {ml.name()}: {e}")
        return None, lambda: None

    def colour_of(f):
        try:
            ctx.expressionContext().setFeature(f)
            syms = r.symbolsForFeature(f, ctx)
            if syms:
                return syms[0].color().name()
        except Exception:  # nosec B110 - no symbol colour: labels use the default
            pass
        return None

    def done():
        try:
            r.stopRender(ctx)
        except Exception:  # nosec B110 - the renderer may already be stopped
            pass
    return colour_of, done


def _colour(items, style):
    """Each label's colour: its feature's QGIS colour (match) or the style's one colour."""
    for it in items:
        rc = it.pop("rc", None)
        it["color"] = rc if style.get("match") and rc else style["color"]
    return items


def spec_style(style):
    """A label style as the 3D view's setLabels takes it."""
    return {"bold": bool(style["bold"]), "halo": float(style["halo"]),
            "haloColor": style["halo_color"], "box": bool(style["box"]), "boxColor": style["box_color"],
            "boxOpacity": float(style["box_opacity"]) / 100.0, "overlap": bool(style["overlap"])}


def is_line(ml):
    gt = getattr(ml, "geometryType", None)          # (point cloud and raster layers have none)
    return gt is not None and gt() == Qgis.GeometryType.Line


def field_names(ml):
    """Fields offered for labels: grades first for interval layers, the hole / name field first otherwise."""
    names = [f.name() for f in ml.fields() if f.name().lower() != "fid" and not f.name().startswith("q2t4_")]
    first = []
    try:
        if is_line(ml):
            from ..core.fieldnames import grade_fields
            first = list(grade_fields(names))
        else:
            from ..core.tables import guess
            h = guess([(n, "C") for n in names], "hole", numeric=False)
            first = [h] if h else []
    except Exception as e:
        log(f"Label fields: {e}")
    return first + [n for n in names if n not in first]


def _text(v):
    if v is None or (hasattr(v, "isNull") and v.isNull()):
        return None
    if isinstance(v, float):
        return f"{v:.3g}" if abs(v) < 1000 else f"{v:,.0f}"
    s = str(v).strip()
    return s or None


class LayerLabels(QObject):

    def __init__(self, plugin):
        super().__init__()
        self.plugin = plugin
        self._names = {}                     # layer id -> label set names in the 3D view
        self._pending = set()
        self._timer = QTimer(self)
        self._timer.setSingleShot(True)
        self._timer.setInterval(300)
        self._timer.timeout.connect(self._run)
        QgsProject.instance().layersWillBeRemoved.connect(self._removed)

    def close(self):
        try:
            QgsProject.instance().layersWillBeRemoved.disconnect(self._removed)
        except (TypeError, RuntimeError):
            pass
        self._timer.stop()

    # ------------------------------------------------------------------ what to show
    def change(self, layer_id, **ch):
        """Menu choice: ids=bool, vals=bool (values shown, field kept), field=name (None: no field), style={'ids' /
        'vals': {key: value}} (merged into the current style)."""
        ml = QgsProject.instance().mapLayer(layer_id)
        if ml is None:
            return
        st = get(ml)
        sty = ch.pop("style", None)
        st.update(ch)
        if sty:
            for k, d in sty.items():
                if k in st["style"]:
                    st["style"][k].update({a: b for a, b in d.items() if a in STYLE_KEYS})
        store(ml, st)
        self.refresh(layer_id, now=True)

    def refresh(self, layer_id, now=False):
        """Draw / take away a layer's labels to match its settings and whether it is shown in 3D."""
        self._pending.add(layer_id)
        if now:
            self._run()
        else:
            self._timer.start()

    def refreshAll(self):
        w = self.plugin._q2tAlive()
        if w is None:
            return
        for lyr in w.settings.layers():
            ml = lyr.mapLayer
            if ml is not None and not sip.isdeleted(ml) and lyr.type in (1, 2, 3) and ml.customProperty(PROP, ""):
                self._pending.add(lyr.layerId)
        if self._pending:
            self._timer.start()

    def _removed(self, ids):
        for lid in ids:
            self._clear(lid)

    def _clear(self, lid):
        for n in self._names.pop(lid, []):
            self.plugin.hook.setLabels(n, None)

    def _run(self):
        ids, self._pending = self._pending, set()
        w = self.plugin._q2tAlive()
        for lid in ids:
            try:
                self._apply(w, lid)
            except Exception as e:
                log(f"Labels for {lid}: {e}")

    def _apply(self, w, lid):
        ml = QgsProject.instance().mapLayer(lid)
        if ml is not None and not hasattr(ml, "fields"):
            return                                      # point cloud / raster: no labels
        lyr = w.settings.getLayer(lid) if w is not None else None
        bt = getattr(self.plugin, "blockTree", None)
        shown = lyr is not None and (bt.isLayerShown(lid) if bt is not None else bool(lyr.visible))
        st = get(ml) if ml is not None else {"ids": False, "field": None, "vals": False}
        if ml is None or not shown or not (st["ids"] or (st["field"] and st["vals"])):
            self._clear(lid)
            return
        dest = self.plugin.iface.mapCanvas().mapSettings().destinationCrs()
        hook = self.plugin.hook
        n_ids, n_val = f"lyr:{lid}:ids", f"lyr:{lid}:vals"
        if is_line(ml):
            from ..core import tubes as TB
            field = st["field"] if st["field"] in ml.fields().names() else None
            groups, cols = [], []
            match = st["style"]["ids"]["match"] or st["style"]["vals"]["match"]
            colour_of, done = symbol_colours(ml) if match else (None, lambda: None)
            try:
                ivs, _hole = TB.layer_intervals(ml, dest, field, groups=groups,
                                                colours=cols if colour_of else None, colour_of=colour_of)
            finally:
                done()
            holes, vals = TB.label_specs(ivs, field, groups=groups, colours=cols if colour_of else None)
            if not st["ids"]:
                holes = []
        else:
            holes, vals = [], self._feature_labels(w, lyr, ml, dest, st["field"], st["style"]["vals"]["match"])
        if not st["vals"]:
            vals = []
        si, sv = st["style"]["ids"], st["style"]["vals"]
        holes, vals = _colour(holes, si), _colour(vals, sv)
        # hole IDs are placed before values, so a value next to the collar never hides the ID
        hook.setLabels(n_ids, {"items": holes[:MAX_LABELS], "size": int(si["size"]), "priority": 2,
                               "style": spec_style(si)} if holes else None)
        hook.setLabels(n_val, {"items": vals[:MAX_LABELS], "size": int(sv["size"]), "priority": 1,
                               "style": spec_style(sv)} if vals else None)
        self._names[lid] = [n_ids, n_val]

    # ------------------------------------------------------------------ points / polygons
    def _feature_labels(self, w, lyr, ml, dest, field, match=False):
        if not field or field not in ml.fields().names():
            return []
        colour_of, done = symbol_colours(ml) if match else (None, lambda: None)
        try:
            return self._features(w, lyr, ml, dest, field, colour_of)
        finally:
            done()

    def _features(self, w, lyr, ml, dest, field, colour_of):
        tr = QgsCoordinateTransform(ml.crs(), dest, QgsProject.instance()) if ml.crs() != dest else None
        zf = self._height(w, lyr, ml, dest)
        own = QgsWkbTypes.hasZ(ml.wkbType())
        out = []
        for f in ml.getFeatures():
            txt = _text(f[field])
            g = f.geometry()
            if txt is None or g is None or g.isEmpty():
                continue
            z0 = 0.0
            if own:
                v = next(g.vertices(), None)
                z0 = v.z() if v is not None and v.is3D() else 0.0
            pt = g.asPoint() if g.type() == Qgis.GeometryType.Point and not g.isMultipart() else g.centroid().asPoint()
            if tr is not None:
                pt = tr.transform(pt)
            out.append({"p": [pt.x(), pt.y(), zf(pt.x(), pt.y(), z0)], "text": txt, "color": ID_COLOUR})
            if colour_of is not None:
                c = colour_of(f)
                if c:
                    out[-1]["rc"] = c
            if len(out) >= MAX_LABELS:
                break
        return out

    def _height(self, w, lyr, ml, dest):
        """f(x, y, own z) -> RL the layer's features are drawn at in 3D (its 3D style's height choice)."""
        from . import q2tlayers as Q
        try:
            d = Q.describe(lyr, lyr.properties or Q.default_props(w, lyr))
        except Exception as e:
            log(f"Label heights: {e}")
            d = {"z": "own"}
        if d.get("z") == "dem" and d.get("dem"):
            dem = QgsProject.instance().mapLayer(d["dem"])
            if dem is not None and dem.dataProvider() is not None:
                prov = dem.dataProvider()
                tr = QgsCoordinateTransform(dest, dem.crs(), QgsProject.instance()) if dem.crs() != dest else None

                def on_dem(x, y, _z):
                    p = QgsPointXY(x, y)
                    if tr is not None:
                        p = tr.transform(p)
                    v, ok = prov.sample(p, 1)
                    return float(v) if ok and v == v else 0.0
                return on_dem
        if d.get("z") == "fixed":
            try:
                level = float(d.get("level") or 0)
            except ValueError:
                level = 0.0
            return lambda _x, _y, _z: level
        return lambda _x, _y, z: z


__all__ = ["LayerLabels", "get", "store", "field_names", "is_line", "default_style", "STYLE_KEYS"]
