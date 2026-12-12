# -*- coding: utf-8 -*-
"""QGeo 3D's menu for a layer in the 3D view (QGIS 4 / Qgis2threejs 3.x).

One menu, used wherever a layer can be clicked - the 3D window's layer list (right-click, double-click on a
surface, the Style button above the list) and QGeo 3D's Objects list: show / hide, zoom, and how the layer is
drawn (what as, height, colour, opacity, sizes for vector layers; drape, opacity, detail, sides for
surfaces). It replaces Qgis2threejs' own layer menu and dialog; every choice is written to Qgis2threejs'
layer settings (gui/q2tlayers.py), which it saves with the project."""
from qgis.PyQt.QtGui import QColor, QCursor
from qgis.PyQt.QtWidgets import QColorDialog, QInputDialog, QMenu
from qgis.core import QgsApplication, QgsProject

from ..core.compat import QActionGroup
from . import q2tlayers as Q

OPACITIES = (100, 75, 50, 25, 10)


def _radio(menu, group, text, on, slot, tip=None):
    a = menu.addAction(text)
    a.setCheckable(True)
    a.setChecked(bool(on))
    group.addAction(a)
    a.triggered.connect(lambda _c=False: slot())
    if tip:
        a.setToolTip(tip)
    return a


def _warn(plugin, what, e):
    from qgis.core import Qgis
    plugin._msg(f"{what}: {e}", Qgis.MessageLevel.Warning, 10)


def _do(plugin, what, fn):
    """Run a change; problems go to the message bar, never an exception out of a menu."""
    def run():
        try:
            fn()
        except Exception as e:
            _warn(plugin, what, e)
    return run


def layer_menu(plugin, window, layer_id, parent):
    """The menu for a layer of the 3D view's layer list, or None if it isn't one."""
    lyr = window.settings.getLayer(layer_id) if layer_id else None
    if lyr is None:
        return None
    m = QMenu(parent)
    # a long list (Height with many surfaces ...) scrolls in one column instead of spreading over the screen
    m.setStyleSheet("QMenu { menu-scrollable: 1; }")
    m.setToolTipsVisible(True)
    bt = getattr(plugin, "blockTree", None)
    ml = QgsProject.instance().mapLayer(layer_id)
    dock = plugin._ensureDock()

    block = False
    if ml is not None:
        from .blocktree import bm_name, is_block_layer
        block = is_block_layer(ml)
    if block:
        bid = "bm:" + bm_name(ml)
        shown = bid in plugin.hook.blockModels and not dock.blocksHidden(bid)
    else:
        shown = bool(lyr.visible)

    src = dock.qgeoStringsFile(ml) if ml is not None else None
    if src:                                   # a QGeo 3D strings table opened as a plain QGIS layer
        a = m.addAction(QgsApplication.getThemeIcon("/mActionToggleEditing.svg"), "Edit these strings in QGeo 3D",
                        lambda: dock.editStringsOf(layer_id))
        a.setToolTip(f"Make {src} the strings file, so its strings can be selected, moved, cut, linked into "
                     "wireframes ...\n(the file you work in now is kept as it is)")
        m.addSeparator()
    a = m.addAction("Show as a 3D surface" if lyr.type == Q.DEM else "Show in 3D")
    a.setCheckable(True)
    a.setChecked(shown)
    if bt is not None:
        a.toggled.connect(lambda on: bt.setLayerShown(layer_id, on))
    else:
        a.setEnabled(False)
    if bt is not None:
        m.addAction("Zoom to", lambda: bt.zoomLayer(layer_id) if not block else bt.zoomBlocks(layer_id))
    from qgis.core import QgsVectorLayer
    if isinstance(ml, QgsVectorLayer):        # QGIS's edit mode (the pencil): the same switch as in QGIS
        from ..core import lock
        a = m.addAction(QgsApplication.getThemeIcon("/mActionToggleEditing.svg"), "Editable")
        a.setCheckable(True)
        a.setChecked(ml.isEditable())
        why = lock.why_not(ml)
        if why and not ml.isEditable():
            a.setEnabled(False)
            a.setToolTip(why)
        else:
            a.setToolTip("QGIS's edit mode for this layer (the pencil) - the same switch as Toggle Editing in QGIS. "
                         "QGeo 3D's edit tools work on it only while it is on; changes are unsaved until you save "
                         "them in QGIS (or Save here).")
        a.toggled.connect(lambda on, d=dock, x=ml: d.setLayerLocked(x, not on))
    m.addSeparator()

    if block:
        m.addAction("Block display, colour and filter…", lambda: bt.showBlocks(layer_id))
    elif lyr.type in Q.VECTOR and ml is not None:
        _vector(plugin, window, lyr, m)
    elif lyr.type == Q.DEM:
        _surface(plugin, window, lyr, m)
    if ml is not None:
        m.addSeparator()
        dock.layerExtras(m, layer_id)
    return m


# ------------------------------------------------------------------ vector layers
def _vector(plugin, window, lyr, m):
    lid = lyr.layerId
    props = lyr.properties or Q.default_props(window, lyr)
    st = Q.describe(lyr, props)

    def change(**ch):
        return _do(plugin, f"3D style of {lyr.name}", lambda: Q.change(window, lid, **ch))

    mo = m.addMenu("Draw as")
    g = QActionGroup(mo)
    for name, label in Q.object_types(lyr.type):
        _radio(mo, g, label, name == st["obj"], change(obj=name))

    mz = m.addMenu("Height")
    mz.setToolTipsVisible(True)
    g = QActionGroup(mz)
    if Q.has_z(lyr) and Q.supports_z(lyr.type, st["obj"]):
        _radio(mz, g, "The layer's own Z", st["z"] == "own", change(z="own"))

    def fixed():
        txt, ok = QInputDialog.getText(m.parentWidget(), "Height", "RL in map units (a number, a field name or a "
                                       "QGIS expression):", text=st["level"] if st["z"] == "fixed" else "0")
        if ok and txt.strip():
            change(z="fixed", level=txt.strip())()
    _radio(mz, g, "A fixed RL…" + (f"  ({st['level']})" if st["z"] == "fixed" else ""), st["z"] == "fixed", fixed)
    dems = Q.dem_layers(window)
    if dems:
        # one scrolling column of surfaces: those shown in 3D first, then the rest (greyed text says so)
        mz.addSection("On a surface")
        for did, name, dshown in sorted(dems, key=lambda t: not t[2]):
            a = _radio(mz, g, name, st["z"] == "dem" and st["dem"] == did, change(z="dem", dem=did),
                       tip=None if dshown else "Not shown in 3D (the layer is drawn on it all the same)")
            if not dshown:
                a.setText(f"{name}  (not shown in 3D)")

    mc = m.addMenu("Colour")
    g = QActionGroup(mc)
    _radio(mc, g, "From the QGIS style", st["colour"] == "qgis", change(colour="qgis"))

    def pick():
        c = QColorDialog.getColor(QColor(st["colour"]) if st["colour"].startswith("#") else QColor("#c060ff"),
                                  m.parentWidget(), f"Colour - {lyr.name}")
        if c.isValid():
            change(colour=c.name())()
    _radio(mc, g, "One colour…" + (f"  ({st['colour']})" if st["colour"].startswith("#") else ""),
           st["colour"].startswith("#"), pick)
    if st["colour"] == "other":
        _radio(mc, g, "As it is now (kept)", True, lambda: None)

    mp = m.addMenu("Opacity")
    g = QActionGroup(mp)
    _radio(mp, g, "From the QGIS style", st["opacity"] == "qgis", change(opacity="qgis"))
    cur = None
    if st["opacity"] != "qgis":
        try:
            cur = float(st["opacity"])
        except ValueError:
            _radio(mp, g, "As it is now (kept)", True, lambda: None)
    for pc in OPACITIES:
        _radio(mp, g, f"{pc} %", cur == pc, change(opacity=str(pc)))

    # sizes of the object type in use (radius, thickness, height ...)
    items = Q.geom_items(window, lyr.type, st["obj"], lyr)
    for i, it in enumerate(items):
        name = str(it.get("name", "Size"))
        val = st["sizes"][i] if i < len(st["sizes"]) and st["sizes"][i] else Q._fmt(it.get("defVal", 0))

        def size(i=i, name=name, val=val):
            txt, ok = QInputDialog.getText(m.parentWidget(), name, f"{name} (a number in map units, a field name "
                                           "or a QGIS expression):", text=val)
            if ok and txt.strip():
                sizes = [""] * Q.MAX_GEOM
                sizes[i] = txt.strip()
                change(sizes=sizes)()
        m.addAction(f"{name}: {val}…", size)

    _labels(plugin, lyr, m)
    m.addSeparator()
    m.addAction("3D style…  (all of it in one box)", lambda: plugin.layer3DStyle(lid))


def _labels(plugin, lyr, m):
    """Labels ▸ : hole IDs and a field's values for drillhole lines; one field for points and polygons."""
    from . import layerlabels as LL
    mgr = getattr(plugin, "layerLabels", None)
    ml = lyr.mapLayer
    if mgr is None or ml is None:
        return
    lid = lyr.layerId
    st = LL.get(ml)
    ml_menu = m.addMenu("Labels")
    ml_menu.setToolTipsVisible(True)
    line = LL.is_line(ml)
    names = LL.field_names(ml)

    def toggle_vals(on):
        ch = {"vals": on}
        if on and not st["field"] and names:
            ch["field"] = names[0]               # nothing chosen yet: the first (a grade for intervals)
        mgr.change(lid, **ch)

    if line:
        a = ml_menu.addAction("Hole IDs")
        a.setCheckable(True)
        a.setChecked(st["ids"])
        a.setToolTip("The hole ID at the top of each hole")
        a.toggled.connect(lambda on: _do(plugin, "Labels", lambda: mgr.change(lid, ids=on))())
    a = ml_menu.addAction(f"Values ({st['field']})" if line and st["field"] else "Values" if line else
                          (f"Labels ({st['field']})" if st["field"] else "Labels"))
    a.setCheckable(True)
    a.setChecked(bool(st["field"] and st["vals"]))
    a.setToolTip("Turn the labels off and on; the field stays chosen")
    a.toggled.connect(lambda on: _do(plugin, "Labels", lambda: toggle_vals(on))())
    sub = ml_menu.addMenu("Values field" if line else "Field")
    sub.setToolTipsVisible(True)
    sub.setToolTip("A field's value half way along each interval" if line else "Label each feature with this field")
    g = QActionGroup(sub)
    _radio(sub, g, "(none)", not st["field"], _do(plugin, "Labels", lambda: mgr.change(lid, field=None)))
    for n in names[:40]:
        _radio(sub, g, n, st["field"] == n, _do(plugin, "Labels", lambda n=n: mgr.change(lid, field=n, vals=True)))
    if st["field"] and st["field"] not in names[:40]:
        _radio(sub, g, st["field"], True, lambda: None)
    ml_menu.addSeparator()

    def style():
        from .labelstyledialog import edit_label_style
        edit_label_style(plugin, lid, plugin.iface.mainWindow())
    ml_menu.addAction("Label style…  (size, colour, halo, box)", _do(plugin, "Label style", style))
    if not lyr.visible:
        ml_menu.addSeparator()
        a = ml_menu.addAction("Shown while the layer is ticked in 3D")
        a.setEnabled(False)


# ------------------------------------------------------------------ surfaces
def _surface(plugin, window, lyr, m):
    lid = lyr.layerId
    st = Q.surface_state(window, lid)
    if st is None:
        return

    def change(**ch):
        return _do(plugin, f"3D surface {lyr.name}", lambda: Q.surface_change(window, lid, **ch))

    md = m.addMenu("Drape")
    md.setToolTipsVisible(True)
    g = QActionGroup(md)
    kinds = {Q.MTL_MAP: "the QGIS map", Q.MTL_LAYER: "layers", Q.MTL_FILE: "image file", Q.MTL_COLOR: "one colour"}
    for did, name, typ in st["drapes"]:
        _radio(md, g, f"{name}  ·  {kinds.get(typ, '')}".rstrip(" ·"), did == st["drape"], change(drape=did))
    md.addSeparator()
    if not any(t == Q.MTL_MAP for _i, _n, t in st["drapes"]):
        md.addAction("Add: the QGIS map as it is on screen", change(add=("map",)))

    def colour():
        c = QColorDialog.getColor(QColor("#b9b2a3"), m.parentWidget(), f"Surface colour - {lyr.name}")
        if c.isValid():
            change(add=("color", c.name()))()
    md.addAction("Add: one colour…", colour)

    def layers():
        ids, name = _pick_layers(m.parentWidget())
        if ids:
            change(add=("layers", ids, name))()
    a = md.addAction("Add: chosen QGIS layers…", layers)
    a.setToolTip("An image of just these layers (a geology map, an air photo), whatever is ticked in QGIS")
    if len(st["drapes"]) > 1:
        cur = next((n for i, n, _t in st["drapes"] if i == st["drape"]), "")
        md.addAction(f"Remove '{cur}'", change(remove_drape=st["drape"]))

    mp = m.addMenu("Opacity")
    g = QActionGroup(mp)
    for pc in OPACITIES:
        _radio(mp, g, f"{pc} %", st["opacity"] == pc, change(opacity=pc))

    if st["plane"]:
        def level():
            txt, ok = QInputDialog.getText(m.parentWidget(), "Flat plane", "Level (RL in map units):",
                                           text=st["altitude"])
            if ok and txt.strip():
                change(altitude=txt.strip())()
        m.addAction(f"Level: {st['altitude']}…", level)
    elif st["detail"] is not None:
        mr = m.addMenu("Detail")
        g = QActionGroup(mr)
        names = {1: "1  (coarse, fastest)", 6: "6  (finest, slowest)"}
        for d in range(1, 7):
            _radio(mr, g, names.get(d, str(d)), st["detail"] == d, change(detail=d))

    a = m.addAction("Sides and base")
    a.setCheckable(True)
    a.setChecked(st["sides"])
    a.setToolTip("Close the surface in with sides down to a base, as a block")
    a.toggled.connect(lambda on: change(sides=on)())

    if st["plane"]:
        m.addSeparator()
        m.addAction("Remove this flat plane", lambda: plugin.removeFlatPlane(lid))


def _pick_layers(parent):
    """A tick list of the project's layers -> ([ids], name)."""
    from qgis.PyQt.QtCore import Qt
    from qgis.PyQt.QtWidgets import QDialog, QDialogButtonBox, QListWidget, QListWidgetItem, QVBoxLayout
    from qgis.core import QgsIconUtils
    d = QDialog(parent)
    d.setWindowTitle("Layers to drape on the surface")
    lay = QVBoxLayout(d)
    lst = QListWidget()
    for tl in QgsProject.instance().layerTreeRoot().findLayers():
        ml = tl.layer()
        if ml is None or not ml.isSpatial():
            continue
        it = QListWidgetItem(QgsIconUtils.iconForLayer(ml), ml.name())
        it.setData(Qt.ItemDataRole.UserRole, ml.id())
        it.setFlags(it.flags() | Qt.ItemFlag.ItemIsUserCheckable)
        it.setCheckState(Qt.CheckState.Unchecked)
        lst.addItem(it)
    lay.addWidget(lst)
    bb = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel)
    bb.accepted.connect(d.accept)
    bb.rejected.connect(d.reject)
    lay.addWidget(bb)
    d.resize(360, 420)
    if d.exec() != QDialog.DialogCode.Accepted:
        return [], ""
    picked = [lst.item(i) for i in range(lst.count()) if lst.item(i).checkState() == Qt.CheckState.Checked]
    ids = [it.data(Qt.ItemDataRole.UserRole) for it in picked]
    name = picked[0].text() + (f" + {len(picked) - 1}" if len(picked) > 1 else "") if picked else ""
    return ids, name


def popup(menu, pos=None):
    if menu is not None:
        menu.exec(pos if pos is not None else QCursor.pos())


__all__ = ["layer_menu", "popup"]
