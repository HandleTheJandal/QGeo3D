# -*- coding: utf-8 -*-
"""Qgis2threejs 3.x layer settings, driven from QGeo 3D (QGIS 4).

Qgis2threejs keeps a properties dictionary per layer, written by its own layer dialog (keys are that
dialog's widget names). These helpers build such dictionaries from a few plain choices - what to draw the
layer as, where its height comes from, sizes, colour, opacity - and always pass the result through
Qgis2threejs' own (never shown) dialog page, so every other key gets the value that dialog would give it
for the chosen object type. The settings are saved by Qgis2threejs with the project (.qto3settings).

Nothing here is used on QGIS 3 / Qgis2threejs 2.x."""
import re

from qgis.core import QgsWkbTypes

DEM, POINT, LINESTRING, POLYGON = 0, 1, 2, 3
VECTOR = (POINT, LINESTRING, POLYGON)

COLOR_FEATURE, COLOR_EXPRESSION = 1, 3          # Qgis2threejs ColorWidgetFunc
OPACITY_FEATURE, OPACITY_EXPRESSION = 1, 2      # Qgis2threejs OpacityWidgetFunc
W_EXPRESSION, W_COLOR, W_OPACITY = 1, 2, 5      # PropertyWidget function types

Z_RADIOS = ("radioButton_zValue", "radioButton_mValue", "radioButton_Expression")
MAX_GEOM = 5

# what QGeo 3D calls Qgis2threejs' object types (anything not listed keeps its Qgis2threejs name)
LABELS = {
    (LINESTRING, "Line"): "Line",
    (LINESTRING, "Thick Line"): "Thick line",
    (LINESTRING, "Pipe"): "Tube (drillhole intervals)",
    (LINESTRING, "Wall"): "Curtain (down to a level)",
    (POLYGON, "Polygon"): "Surface at its own Z (plates, faces)",
    (POLYGON, "Overlay"): "Draped on the surface",
    (POLYGON, "Extruded"): "Extruded block",
    (POINT, "Point"): "Dot",
    (POINT, "Sphere"): "Sphere",
    (POINT, "Disk"): "Disk (dip / dip direction)",
}
ORDER = {LINESTRING: ["Line", "Thick Line", "Pipe"], POLYGON: ["Polygon", "Overlay", "Extruded"],
         POINT: ["Point", "Sphere", "Disk"]}


def has_z(layer):
    ml = layer.mapLayer
    return ml is not None and QgsWkbTypes.hasZ(ml.wkbType())


def supports_z(layer_type, obj):
    """Polygons keep their own Z only as 'Polygon'; lines and points always can."""
    return obj == "Polygon" if layer_type == POLYGON else True


# Points "drawn as a block model": Qgis2threejs boxes sized by the point spacing (block centres), marked on the
# QGIS layer (Qgis2threejs' own settings keep only its own keys)
BLOCK, BLOCK_PROP = "BlockModel", "qgeo3d/drawAsBlock"
BLOCK_LABEL = "Block model (a box per point, the size of the point spacing)"


def object_types(layer_type):
    """[(Qgis2threejs name, label)] - the usual ones first; points also get BLOCK after Box."""
    from Qgis2threejs.core.build.vector.object import ObjectType
    names = [t.name for t in ObjectType.typesByGeomType(layer_type)]
    first = [n for n in ORDER.get(layer_type, []) if n in names]
    out = [(n, LABELS.get((layer_type, n), n)) for n in first + [n for n in names if n not in first]]
    if layer_type == POINT and "Box" in names:
        k = next(i for i, (n, _l) in enumerate(out) if n == "Box")
        out.insert(k + 1, (BLOCK, BLOCK_LABEL))
    return out


def is_block(layer):
    ml = getattr(layer, "mapLayer", None)
    try:
        return ml is not None and str(ml.customProperty(BLOCK_PROP, "")) in ("1", "true", "True")
    except RuntimeError:
        return False


def _set_block(layer, on):
    ml = getattr(layer, "mapLayer", None)
    if ml is None:
        return
    if on:
        ml.setCustomProperty(BLOCK_PROP, "1")
    elif ml.customProperty(BLOCK_PROP, None) is not None:
        ml.removeCustomProperty(BLOCK_PROP)


_SPACING = {}


def point_spacing(ml, limit=300000):
    """(dx, dy, dz) between neighbouring points: the cell size of a regular set of block centres (the commonest
    step between distinct coordinates), else about the mean spacing (sqrt(area / points)). None if empty."""
    import numpy as np
    from qgis.core import QgsFeatureRequest
    if ml is None:
        return None
    key = (ml.id(), ml.featureCount(), ml.subsetString())
    if key in _SPACING:
        return _SPACING[key]
    xs, ys, zs = [], [], []
    own = QgsWkbTypes.hasZ(ml.wkbType())
    for f in ml.getFeatures(QgsFeatureRequest().setNoAttributes().setLimit(limit)):
        g = f.geometry()
        if g is None or g.isEmpty():
            continue
        for v in g.vertices():
            xs.append(v.x())
            ys.append(v.y())
            zs.append(v.z() if own and v.is3D() else 0.0)
            break
    if len(xs) < 2:
        _SPACING[key] = None
        return None

    def step(a):
        u = np.unique(np.round(np.asarray(a, float), 2))
        if len(u) < 2:
            return None
        d = np.diff(u)
        d = np.round(d[d > 0.005], 2)
        if not len(d):
            return None
        vals, counts = np.unique(d, return_counts=True)
        k = int(np.argmax(counts))
        return float(vals[k]) if counts[k] >= 0.3 * len(d) else None

    n = len(xs)
    w, h = max(xs) - min(xs), max(ys) - min(ys)
    mean = (w * h / n) ** 0.5 if w > 0 and h > 0 else max(w, h) / max(1, n - 1)
    sx, sy = step(xs) or mean, step(ys) or mean
    sz = step(zs) if own else None
    sz = sz or min(sx, sy)
    out = tuple(round(v, 3) for v in (sx, sy, sz))
    _SPACING[key] = out
    return out


class _Capture:
    """Stands in for the dialog page: records what an object type asks for."""

    def __init__(self):
        self.kw = {}

    def setupWidgets(self, **kw):
        self.kw = kw


# Qgis2threejs sizes spheres and pipes at 1 % of the scene's width - far too big for collars and drillholes.
# QGeo 3D's defaults (map units): spheres 3, pipes radius 2.
SIZE_DEFAULTS = {(POINT, "Sphere"): 3, (LINESTRING, "Pipe"): 2}


def geom_items(window, layer_type, obj, layer=None):
    """[{'name': 'Radius', 'defVal': ...}, ...] - the sizes Qgis2threejs asks for with this object type
    (QGeo 3D's own default for the first one where SIZE_DEFAULTS has it). Boxes (given the layer) default to
    the point spacing - the full spacing for BLOCK, half of the smallest for a plain box - not Qgis2threejs'
    1 % of the scene."""
    real = "Box" if obj == BLOCK else obj
    items = _geom_items(window, layer_type, real)
    d = SIZE_DEFAULTS.get((layer_type, real))
    if d is not None and items:
        items[0] = dict(items[0], defVal=d)
    if real == "Box" and layer is not None and items:
        try:
            sp = point_spacing(getattr(layer, "mapLayer", None))
        except Exception:
            sp = None
        if sp:
            vals = sp if obj == BLOCK else (round(min(sp) / 2.0, 3),) * 3
            for i in range(min(3, len(items))):
                items[i] = dict(items[i], defVal=vals[i])
    return items


def _geom_items(window, layer_type, obj):
    from Qgis2threejs.core.build.vector.object import ObjectType
    t = ObjectType.typeByName(obj, layer_type)
    if t is None:
        return []
    cap = _Capture()
    try:
        t(window.settings).setupWidgets(cap)
    except Exception:
        return []
    return [it for it in (cap.kw.get("geomItems") or []) if it.get("type", W_EXPRESSION) == W_EXPRESSION][:MAX_GEOM]


def dem_layers(window):
    """[(layerId, name, shown in 3D)] of the project's DEM-capable rasters."""
    out = []
    for lyr in window.settings.layers():
        if lyr.type == DEM and lyr.mapLayer is not None:
            out.append((lyr.layerId, lyr.name, bool(lyr.visible)))
    return out


def dem_in_view(window):
    for lid, _name, shown in dem_layers(window):
        if shown:
            return lid
    return None


def normalize(window, layer, props):
    """The complete properties Qgis2threejs' own layer dialog gives for `props` (it is never shown)."""
    from Qgis2threejs.gui.window import PropertiesDialog
    c = layer.clone()
    c.properties = dict(props or {})
    dlg = PropertiesDialog(window, window.settings, window.qgisIface)
    try:
        dlg.setLayer(c)
        return dlg.page.properties()
    finally:
        dlg.deleteLater()


# ------------------------------------------------------------------ plain choices <-> properties
def _color_hex(wv):
    """'#rrggbb' of a fixed colour, else None (QGIS style / random / expression on fields)."""
    if not isinstance(wv, dict) or wv.get("comboData") != COLOR_EXPRESSION:
        return None
    m = re.fullmatch(r"\s*'?(?:0x|#)([0-9a-fA-F]{6})'?\s*", str(wv.get("editText") or ""))
    return "#" + m.group(1).lower() if m else None


def describe(layer, props):
    """Plain choices held in a properties dictionary:
    {obj, z: 'own' | 'dem' | 'fixed', dem, level, sizes: [text ...], colour: 'qgis' | '#rrggbb' | 'other',
     opacity: 'qgis' | text}"""
    p = props or {}
    d = {"obj": p.get("comboBox_ObjectType"), "dem": p.get("comboBox_altitudeMode"),
         "level": str(p.get("fieldExpressionWidget_altitude") or "0")}
    if p.get("radioButton_zValue"):
        d["z"] = "own"
    elif d["dem"]:
        d["z"] = "dem"
    else:
        d["z"] = "fixed"
    d["sizes"] = []
    for i in range(MAX_GEOM):
        v = p.get(f"geomWidget{i}")
        d["sizes"].append(str(v.get("editText", "")) if isinstance(v, dict) and v else "")
    c = p.get("comboEdit_Color")
    if not isinstance(c, dict) or c.get("comboData") in (None, COLOR_FEATURE):
        d["colour"] = "qgis"
    else:
        d["colour"] = _color_hex(c) or "other"
    o = p.get("comboEdit_Opacity")
    if isinstance(o, dict) and o.get("comboData") == OPACITY_EXPRESSION:
        d["opacity"] = str(o.get("editText") or "100")
    else:
        d["opacity"] = "qgis"
    if d["obj"] == "Box" and is_block(layer):
        d["obj"] = BLOCK
    return d


def build(layer, props, ch):
    """`props` with the plain choices `ch` (as from describe; missing keys are left alone) written in.
    Pass the result through normalize()."""
    p = dict(props or {})
    obj = ch.get("obj") or p.get("comboBox_ObjectType")
    if ch.get("obj"):
        _set_block(layer, ch["obj"] == BLOCK)
    if obj == BLOCK:
        obj = "Box"
    if obj:
        p["comboBox_ObjectType"] = obj
    z = ch.get("z")
    if z:
        for k in Z_RADIOS:
            p.pop(k, None)
        if z == "own" and has_z(layer) and supports_z(layer.type, obj):
            p["radioButton_zValue"] = True
            p["comboBox_altitudeMode"] = None
            p["fieldExpressionWidget_altitude"] = "0"            # an addend to the layer's Z
        elif z == "dem" and ch.get("dem"):
            p["radioButton_Expression"] = True
            p["comboBox_altitudeMode"] = ch["dem"]
            p["fieldExpressionWidget_altitude"] = "0"            # height above the surface
        else:
            p["radioButton_Expression"] = True
            p["comboBox_altitudeMode"] = None
            p["fieldExpressionWidget_altitude"] = str(ch.get("level") or "0")
    for i, txt in enumerate(ch.get("sizes") or []):
        if i < MAX_GEOM and str(txt).strip() != "":
            p[f"geomWidget{i}"] = {"type": W_EXPRESSION, "comboData": None, "comboText": "Expression",
                                   "editText": str(txt).strip()}
    col = ch.get("colour")
    if col == "qgis":
        p["comboEdit_Color"] = {"type": W_COLOR, "comboData": COLOR_FEATURE, "comboText": "Feature style",
                                "editText": ""}
    elif isinstance(col, str) and re.fullmatch(r"#[0-9a-fA-F]{6}", col):
        p["comboEdit_Color"] = {"type": W_COLOR, "comboData": COLOR_EXPRESSION, "comboText": "Expression",
                                "editText": "'0x" + col[1:].lower() + "'"}
    op = ch.get("opacity")
    if op == "qgis":
        p["comboEdit_Opacity"] = {"type": W_OPACITY, "comboData": OPACITY_FEATURE, "comboText": "Feature style",
                                  "editText": ""}
    elif op not in (None, ""):
        p["comboEdit_Opacity"] = {"type": W_OPACITY, "comboData": OPACITY_EXPRESSION, "comboText": "Expression",
                                  "editText": str(op)}
    return p


def default_choices(window, layer):
    """How a layer goes into 3D the first time: its own Z if it has one (lines, points, plates), else on the
    surface shown in 3D (flat polygons draped); colours and opacity from the QGIS style."""
    z_layer = has_z(layer)
    dem = dem_in_view(window)
    ch = {"colour": "qgis", "opacity": "qgis"}
    if layer.type == POLYGON:
        if z_layer:
            ch.update(obj="Polygon", z="own")
        elif dem:
            ch.update(obj="Overlay", z="dem", dem=dem)
        else:
            ch.update(obj="Polygon", z="fixed", level="0")
    elif z_layer:
        ch.update(z="own")
    elif dem:
        ch.update(z="dem", dem=dem)
    return ch


def default_props(window, layer):
    props = normalize(window, layer, build(layer, {}, default_choices(window, layer)))
    d = SIZE_DEFAULTS.get((layer.type, props.get("comboBox_ObjectType")))
    if d is not None:                            # QGeo 3D's size, not Qgis2threejs' 1 % of the scene
        props = normalize(window, layer, build(layer, props, {"sizes": [_fmt(d)]}))
    return props


def apply(window, layer_id, props):
    """Store `props` (normalized) for the layer and redraw it if it is shown. True when stored."""
    target = window.settings.getLayer(layer_id)
    if target is None:
        return False
    c = target.clone()
    c.properties = props
    if target.visible:
        window.updateLayerProperties(c)          # as its dialog's OK: stores, rebuilds if changed
    else:
        window.settings.setLayer(c)
    return True


def _fmt(v):
    return f"{v:g}" if isinstance(v, (int, float)) else str(v)


def change(window, layer_id, **ch):
    """One or two plain choices (as in describe) changed on a vector layer, the rest kept. A new object type
    gets its own default sizes, and a height that it can't use is replaced. True when stored."""
    lyr = window.settings.getLayer(layer_id)
    if lyr is None or lyr.type not in VECTOR:
        return False
    props = dict(lyr.properties or default_props(window, lyr))
    cur = describe(lyr, props)
    obj = ch.get("obj")
    if obj and obj != cur["obj"]:
        for i in range(MAX_GEOM):
            props.pop(f"geomWidget{i}", None)
        ch.setdefault("sizes", [_fmt(it.get("defVal", 0)) for it in geom_items(window, lyr.type, obj, lyr)])
        if "z" not in ch:
            dem = cur["dem"] or dem_in_view(window) or next((d[0] for d in dem_layers(window)), None)
            if obj == "Overlay" and dem:
                ch.update(z="dem", dem=dem)
            elif cur["z"] == "own" and not supports_z(lyr.type, obj):
                ch.update(z="dem", dem=dem) if dem else ch.update(z="fixed", level="0")
            elif obj == "Polygon" and lyr.type == POLYGON and has_z(lyr):
                ch.update(z="own")
    return apply(window, layer_id, normalize(window, lyr, build(lyr, props, ch)))


# ------------------------------------------------------------------ surfaces (DEM layers, flat planes)
ELEVATION_WORDS = ("dem", "dtm", "dsm", "elev", "height", "topo", "lidar", "terrain", "ahd", "srtm", "copernicus",
                   "bathym", "surface rl", " rl", "_rl")


def is_elevation(ml):
    """A raster whose values are heights (a DEM): single band, named like one. Anything else - a geophysics
    grid, a depth slice, an image or scanned map - is drawn flat."""
    import re
    try:
        if ml.bandCount() != 1:
            return False
    except Exception:
        return False
    n = " " + re.sub(r"[^a-z0-9 _]", " ", ml.name().lower()) + " "
    if re.search(r"\b(hillshade|shade|slope|aspect)\b", n):
        return False
    return any(re.search(r"(^|[^a-z])" + re.escape(w.strip()) + r"([^a-z]|$)", n) for w in ELEVATION_WORDS)


def flat_rl_guess(window, ml):
    """An RL for a flat grid: the ground (the DEM shown in 3D, at the grid's centre) less a depth in its name
    ('50 m depth slice'), else the ground, else 0."""
    import re
    ground = None
    try:
        dem = dem_in_view(window)
        dml = window.settings.getLayer(dem).mapLayer if dem else None
        if dml is not None:
            from qgis.core import QgsCoordinateTransform, QgsProject
            c = ml.extent().center()
            if dml.crs() != ml.crs():
                c = QgsCoordinateTransform(ml.crs(), dml.crs(), QgsProject.instance()).transform(c)
            v, ok = dml.dataProvider().sample(c, 1)
            if ok:
                ground = float(v)
    except Exception:
        ground = None
    m = re.search(r"(\d+(?:\.\d+)?)\s*m\s*(?:depth|deep|below)", ml.name(), re.I)
    depth = float(m.group(1)) if m else 0.0
    return round((ground if ground is not None else 0.0) - depth, 1)


def _drapes_itself(p, layer_id):
    cur = p.get("mtlId")
    for m in p.get("materials") or []:
        if m.get("id") == cur and m.get("type") == MTL_LAYER and \
                list((m.get("properties") or {}).get("layerIds") or []) == [layer_id]:
            return True
    return False


def flat_defaults(window, lyr):
    """Properties for a raster that isn't an elevation, shown the first time: flat at a guessed RL with itself
    draped (transparent around it)."""
    import copy
    p = copy.deepcopy(lyr.properties) if lyr.properties else dict(window.getDefaultProperties(lyr))
    from ..core.q2tpatch import FLAT_KEY
    p[FLAT_KEY] = flat_rl_guess(window, lyr.mapLayer)
    base = {"spinBox_Opacity": 100, "checkBox_Shading": False, "checkBox_FlatShading": False,
            "comboBox_TextureSize": 1024, "checkBox_TransparentBackground": True, "layerIds": [lyr.layerId]}
    m = {"id": _uid(), "name": lyr.name, "type": MTL_LAYER, "properties": base}
    p["materials"] = [m] + [x for x in (p.get("materials") or []) if x.get("type") != MTL_LAYER]
    p["mtlId"] = m["id"]
    return p


MTL_MAP, MTL_LAYER, MTL_FILE, MTL_COLOR = 0, 1, 2, 3            # Qgis2threejs DEMMtlType


def _uid():
    from qgis.PyQt.QtCore import QUuid
    return QUuid.createUuid().toString()[1:9]


def _surface_props(window, lyr):
    import copy
    return copy.deepcopy(lyr.properties) if lyr.properties else dict(window.getDefaultProperties(lyr))


def surface_state(window, layer_id):
    """{plane, detail (1-6), sides, altitude, drapes: [(id, name, type)], drape: id, opacity (0-100)} of a
    surface layer, or None."""
    lyr = window.settings.getLayer(layer_id)
    if lyr is None or lyr.type != DEM:
        return None
    p = _surface_props(window, lyr)
    mtls = [m for m in (p.get("materials") or []) if isinstance(m, dict)]
    cur = p.get("mtlId") or (mtls[0].get("id") if mtls else None)
    m = next((m for m in mtls if m.get("id") == cur), mtls[0] if mtls else {})
    from ..core.q2tpatch import FLAT_KEY
    flat = p.get(FLAT_KEY)
    return {"plane": str(layer_id).startswith("fp:"), "detail": p.get("horizontalSlider_DEMSize"),
            "flat": None if flat in (None, "") else float(flat),
            "sides": bool(p.get("checkBox_Sides")), "altitude": str(p.get("lineEdit_Altitude") or "0"),
            "drapes": [(m.get("id"), m.get("name", ""), m.get("type")) for m in mtls], "drape": m.get("id"),
            "opacity": (m.get("properties") or {}).get("spinBox_Opacity", 100)}


def surface_change(window, layer_id, **ch):
    """Change a surface: detail=1..6, sides=bool, altitude=text (flat plane), opacity=0..100 (of the drape in
    use), drape=id (use an existing one), add=('map',) | ('color', '#rrggbb') | ('layers', [ids], name)."""
    lyr = window.settings.getLayer(layer_id)
    if lyr is None or lyr.type != DEM:
        return False
    p = _surface_props(window, lyr)
    if ch.get("detail") is not None:
        p["horizontalSlider_DEMSize"] = max(1, min(6, int(ch["detail"])))
    if ch.get("sides") is not None:
        p["checkBox_Sides"] = bool(ch["sides"])
    if ch.get("altitude") is not None:
        p["lineEdit_Altitude"] = str(ch["altitude"])
    from ..core.q2tpatch import FLAT_KEY
    if "flat" in ch:                             # a raster drawn flat at this RL (None: its values are heights)
        if ch["flat"] is None:
            p.pop(FLAT_KEY, None)
        else:
            p[FLAT_KEY] = float(ch["flat"])
            if not ch.get("add") and not _drapes_itself(p, layer_id):
                ch["add"] = ("layers", [layer_id], lyr.name)     # the grid itself on its flat surface
    mtls = p.setdefault("materials", [])
    add = ch.get("add")
    if add:
        base = {"spinBox_Opacity": 100, "checkBox_Shading": True, "checkBox_FlatShading": False}
        if add[0] == "map":
            old = next((m for m in mtls if m.get("type") == MTL_MAP), None)
            if old is None:
                base.update(comboBox_TextureSize=1024, checkBox_TransparentBackground=False)
                old = {"id": _uid(), "name": "map (canvas)", "type": MTL_MAP, "properties": base}
                mtls.append(old)
            p["mtlId"] = old["id"]
        elif add[0] == "color":
            from qgis.PyQt.QtGui import QColor
            c = QColor(add[1])
            base["colorButton_Color"] = [c.red(), c.green(), c.blue()]
            mtls.append({"id": _uid(), "name": f"colour {c.name()}", "type": MTL_COLOR, "properties": base})
            p["mtlId"] = mtls[-1]["id"]
        elif add[0] == "layers" and add[1]:
            # (transparent outside the layers: a flat grid only covers its own area)
            base.update(comboBox_TextureSize=1024, checkBox_TransparentBackground=True, layerIds=list(add[1]))
            mtls.append({"id": _uid(), "name": add[2] if len(add) > 2 and add[2] else "layers", "type": MTL_LAYER,
                         "properties": base})
            p["mtlId"] = mtls[-1]["id"]
    if ch.get("drape") and any(m.get("id") == ch["drape"] for m in mtls):
        p["mtlId"] = ch["drape"]
    if ch.get("remove_drape") and len(mtls) > 1:
        mtls[:] = [m for m in mtls if m.get("id") != ch["remove_drape"]]
        if p.get("mtlId") == ch["remove_drape"]:
            p["mtlId"] = mtls[0].get("id")
    if ch.get("opacity") is not None and mtls:
        cur = p.get("mtlId") or mtls[0].get("id")
        m = next((m for m in mtls if m.get("id") == cur), mtls[0])
        m.setdefault("properties", {})["spinBox_Opacity"] = max(0, min(100, int(round(float(ch["opacity"])))))
    return apply(window, layer_id, p)
