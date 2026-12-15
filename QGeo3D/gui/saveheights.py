# -*- coding: utf-8 -*-
"""Save RL from a surface: the heights a layer is draped on in 3D (a DEM, or a wireframe such as topography),
written to the layer itself (a field, and the geometry's Z when it has one) or to a new GeoPackage with 3D
geometry. Opened from a vector layer's menu in the 3D layer list.

Into the layer, the change goes into QGIS's edit buffer (the pencil is switched on): nothing is written until it
is saved in QGIS, and it can be discarded. Read-only imports, real drillholes and layers in protected folders are
never changed: for those the heights go to a new GeoPackage, or a new layer in an existing one. A shapefile or a 2D layer can't take a Z in place (its
geometry type is fixed), so Z goes to a new GeoPackage; the RL field works in place for both."""
import os

from qgis.core import (Qgis, QgsCoordinateTransform, QgsFeature, QgsField, QgsFields, QgsGeometry, QgsPointXY,
                       QgsProject, QgsRasterLayer, QgsVectorFileWriter, QgsVectorLayer, QgsWkbTypes)
from qgis.PyQt.QtWidgets import (QButtonGroup, QCheckBox, QComboBox, QDialog, QDialogButtonBox, QDoubleSpinBox,
                                 QFileDialog, QFormLayout, QInputDialog, QLabel, QLineEdit, QMessageBox,
                                 QRadioButton, QVBoxLayout)

from ..core.compat import field_type
from ..core.q2thook import is_protected, log


def surfaces(dock):
    """[(label, ('dem', layer id) | ('mesh', mesh id))]: single-band rasters of the project, then the wireframes
    in the 3D view (block models left out)."""
    out = []
    for ly in QgsProject.instance().mapLayers().values():
        if isinstance(ly, QgsRasterLayer) and ly.bandCount() == 1 and ly.providerType() == "gdal":
            out.append((f"DEM: {ly.name()}", ("dem", ly.id())))
    for mid, m in getattr(dock.hook, "meshes", {}).items():
        if not str(mid).startswith("bm:"):
            out.append((f"Wireframe: {m.name}", ("mesh", mid)))
    return out


def draped_on(dock, layer_id):
    """The DEM the layer is drawn on in 3D ('dem', id), or None."""
    try:
        from . import q2tlayers as Q
        w = dock.hook.window()
        lyr = w.settings.getLayer(layer_id) if w is not None else None
        if lyr is None:
            return None
        st = Q.describe(lyr, lyr.properties or {})
        return ("dem", st["dem"]) if st.get("z") == "dem" and st.get("dem") else None
    except Exception:
        return None


def height_fn(dock, key, offset=0.0, src_crs=None):
    """f(x, y) -> RL (+ offset) or None off the surface; x, y in src_crs (the layer's)."""
    prj = QgsProject.instance()
    kind, ref = key
    if kind == "dem":
        r = prj.mapLayer(ref)
        if r is None:
            raise ValueError("that DEM is no longer in the project")
        prov = r.dataProvider()
        t = QgsCoordinateTransform(src_crs, r.crs(), prj) if src_crs is not None and src_crs != r.crs() else None
        nodata = prov.sourceNoDataValue(1) if prov.sourceHasNoDataValue(1) else None

        def f(x, y):
            p = t.transform(QgsPointXY(x, y)) if t is not None else QgsPointXY(x, y)
            v, ok = prov.sample(p, 1)
            if not ok or v != v or (nodata is not None and v == nodata):
                return None
            return float(v) + offset
        return f
    from ..core.planning import MeshSurface
    m = dock.hook.meshes.get(ref)
    if m is None:
        raise ValueError("that wireframe is no longer in the 3D view")
    ms = MeshSurface(m.vertices, m.triangles)
    pc = prj.crs()
    t = QgsCoordinateTransform(src_crs, pc, prj) if src_crs is not None and src_crs != pc else None

    def g(x, y):
        p = t.transform(QgsPointXY(x, y)) if t is not None else QgsPointXY(x, y)
        z = ms(p.x(), p.y())
        return None if z is None else z + offset
    return g


def with_heights(geom, f):
    """(the geometry with every vertex's Z from f (vertices off the surface keep theirs, or 0), the RL of its
    first vertex on the surface or None, how many vertices were off the surface)."""
    from qgis.core import QgsPoint
    g = QgsGeometry(geom)
    if not QgsWkbTypes.hasZ(g.wkbType()):
        g.get().addZValue(0.0)
    new = []
    for v in g.vertices():
        new.append((v.x(), v.y(), f(v.x(), v.y()), v.z()))
    first, off = None, 0
    for i, (x, y, z, z0) in enumerate(new):
        if z is None:
            off += 1
            continue
        g.moveVertex(QgsPoint(x, y, z), i)
        if first is None:
            first = z
    return g, first, off


class SaveHeightsDialog(QDialog):
    def __init__(self, dock, layer):
        super().__init__(dock)
        self.dock, self.ml = dock, layer
        self.setWindowTitle(f"Save RL from a surface - {layer.name()}")
        v = QVBoxLayout(self)
        intro = QLabel("Write the heights this layer is draped on (a DEM, or a wireframe such as topography) to a "
                       "field, and to the geometry's Z. Every vertex of a line or polygon gets its own height.")
        intro.setWordWrap(True)
        v.addWidget(intro)
        f = QFormLayout()
        self.cbSurf = QComboBox()
        for label, key in surfaces(dock):
            self.cbSurf.addItem(label, key)
        cur = draped_on(dock, layer.id())
        if cur is not None:
            i = next((k for k in range(self.cbSurf.count()) if tuple(self.cbSurf.itemData(k)) == tuple(cur)), -1)
            if i >= 0:
                self.cbSurf.setCurrentIndex(i)
        f.addRow("Surface", self.cbSurf)
        self.spOff = QDoubleSpinBox()
        self.spOff.setRange(-100000, 100000)
        self.spOff.setDecimals(2)
        self.spOff.setToolTip("Added to the surface's height (negative: below it)")
        f.addRow("Offset", self.spOff)
        self.ckField = QCheckBox("An RL field")
        self.ckField.setChecked(True)
        self.edField = QLineEdit("RL")
        f.addRow(self.ckField, self.edField)
        self.ckZ = QCheckBox("The geometry's Z")
        self.ckZ.setChecked(True)
        f.addRow(self.ckZ)
        v.addLayout(f)
        from ..core import lock
        why = lock.why_not(layer)
        self.hasZ = QgsWkbTypes.hasZ(layer.wkbType())
        self.rbIn = QRadioButton("Into this layer (QGIS edit mode: save or discard it in QGIS)")
        self.rbNew = QRadioButton("A new GeoPackage with 3D geometry…")
        self.rbAdd = QRadioButton("A new layer in an existing GeoPackage…")
        self.rbAdd.setToolTip("Adds a layer to a GeoPackage you pick; its other layers are left as they are")
        g = QButtonGroup(self)
        for rb in (self.rbIn, self.rbNew, self.rbAdd):
            g.addButton(rb)
            v.addWidget(rb)
        self.lblWhy = QLabel("")
        self.lblWhy.setWordWrap(True)
        self.lblWhy.setProperty("role", "hint")
        v.addWidget(self.lblWhy)
        if why:
            self.rbIn.setEnabled(False)
            self.rbIn.setToolTip(why)
        (self.rbNew if why else self.rbIn).setChecked(True)
        self._why = why
        for w in (self.rbIn, self.rbNew, self.rbAdd, self.ckZ, self.ckField):
            w.toggled.connect(self._update)
        bb = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel)
        bb.accepted.connect(self._ok)
        bb.rejected.connect(self.reject)
        v.addWidget(bb)
        self._bb = bb
        self._update()

    def _update(self, *_a):
        notes = []
        if self._why:
            notes.append(f"Not into this layer: {self._why}")
        if self.rbIn.isChecked() and self.ckZ.isChecked() and not self.hasZ:
            notes.append("This layer has no Z (a 2D layer, or a shapefile made 2D): in place only the RL field can be "
                         "written - choose a GeoPackage option for 3D geometry.")
        self.edField.setEnabled(self.ckField.isChecked())
        self.lblWhy.setText("\n".join(notes))
        ok = self.cbSurf.count() > 0 and (self.ckField.isChecked() or self.ckZ.isChecked())
        self._bb.button(QDialogButtonBox.StandardButton.Ok).setEnabled(ok)

    def _ok(self):
        try:
            if self.rbIn.isChecked():
                n = self.intoLayer()
            elif self.rbAdd.isChecked():
                n = self.toGpkg(append=True)
            else:
                n = self.toGpkg()
        except Exception as e:
            log(f"Save RL: {e}")
            self.dock.plugin._msg(f"RL not saved: {e}", Qgis.MessageLevel.Critical, 10)
            return
        if n is not None:
            self.accept()

    # ------------------------------------------------------------------
    def _fn(self):
        return height_fn(self.dock, tuple(self.cbSurf.currentData()), self.spOff.value(), self.ml.crs())

    def intoLayer(self):
        ml, f = self.ml, self._fn()
        name = self.edField.text().strip() or "RL"
        want_field, want_z = self.ckField.isChecked(), self.ckZ.isChecked() and self.hasZ
        if not ml.isEditable() and not ml.startEditing():
            raise IOError("editing can't be switched on for this layer")
        ml.beginEditCommand("Save RL from a surface")
        try:
            idx = ml.fields().indexOf(name)
            if want_field and idx < 0:
                if not ml.addAttribute(QgsField(name, field_type("double"))):
                    raise IOError(f"the field {name} can't be added")
                idx = ml.fields().indexOf(name)
            done = off = 0
            for ft in ml.getFeatures():
                if not ft.hasGeometry():
                    continue
                g, first, o = with_heights(ft.geometry(), f)
                off += o
                if first is None:
                    continue
                if want_z:
                    ml.changeGeometry(ft.id(), g)
                if want_field and idx >= 0:
                    ml.changeAttributeValue(ft.id(), idx, round(first, 3))
                done += 1
        except Exception:
            ml.destroyEditCommand()
            raise
        ml.endEditCommand()
        ml.triggerRepaint()
        if hasattr(self.dock, "_ptRebuild"):
            self.dock._ptRebuild(ml)
        self.dock.plugin._msg(f"{ml.name()}: RL from {self.cbSurf.currentText()} for {done} feature(s)"
                              + (f"; {off} vertex(es) off the surface kept their height" if off else "")
                              + " - unsaved: save the layer's edits in QGIS to keep them.",
                              Qgis.MessageLevel.Success, 10)
        return done

    def _pickExisting(self):
        """An existing GeoPackage and a free layer name in it, or (None, None)."""
        ml = self.ml
        folder = os.path.dirname(ml.source().split("|")[0]) or os.path.expanduser("~")
        p = QFileDialog.getOpenFileName(self, "Add the layer to which GeoPackage?", folder, "GeoPackage (*.gpkg)")[0]
        if not p:
            return None, None
        if is_protected(p):
            raise PermissionError(f"{os.path.dirname(p)} is a protected folder")
        from osgeo import ogr
        ds = ogr.Open(p)
        if ds is None:
            raise IOError(f"{os.path.basename(p)} can't be opened as a GeoPackage")
        names = {ds.GetLayer(i).GetName() for i in range(ds.GetLayerCount())}
        ds = None
        if names & {"qgeo3d_source", "q2t4_source"}:
            raise PermissionError(f"{os.path.basename(p)} is a drillhole database - pick another GeoPackage")
        name = f"{ml.name()} RL"
        while True:
            name, ok = QInputDialog.getText(self, "Layer name", f"Name of the new layer in {os.path.basename(p)}:",
                                            text=name)
            name = name.strip()
            if not ok or not name:
                return None, None
            if name not in names:
                return p, name
            a = QMessageBox.question(self, "Layer name",
                                     f"{os.path.basename(p)} already has a layer called {name}. Replace it?",
                                     QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No)
            if a == QMessageBox.StandardButton.Yes:
                return p, name

    def toGpkg(self, append=False):
        ml, f = self.ml, self._fn()
        if append:
            p, lname = self._pickExisting()
        else:
            lname = ml.name()
            start = os.path.join(os.path.dirname(ml.source().split("|")[0]) or os.path.expanduser("~"),
                                 f"{ml.name()} RL.gpkg")
            p = self.dock._pickSave("GeoPackage with the heights", start) if hasattr(self.dock, "_pickSave") else \
                QFileDialog.getSaveFileName(self, "GeoPackage with the heights", start, "GeoPackage (*.gpkg)")[0]
            if p and not p.lower().endswith(".gpkg"):
                p += ".gpkg"
        if not p:
            return None
        if is_protected(p):
            raise PermissionError(f"{os.path.dirname(p)} is a protected folder")
        name = self.edField.text().strip() or "RL"
        want_field, want_z = self.ckField.isChecked(), self.ckZ.isChecked()
        wkb = QgsWkbTypes.addZ(ml.wkbType()) if want_z else ml.wkbType()
        flds = QgsFields(ml.fields())
        if want_field and flds.indexOf(name) < 0:
            flds.append(QgsField(name, field_type("double")))
        fid_i = flds.indexOf("fid")
        if fid_i >= 0:                                     # (the GeoPackage makes its own fid)
            flds.remove(fid_i)
        mem = QgsVectorLayer(f"{QgsWkbTypes.displayString(wkb)}?crs={ml.crs().authid()}", ml.name(), "memory")
        mem.dataProvider().addAttributes(flds.toList())
        mem.updateFields()
        feats, done, off = [], 0, 0
        for ft in ml.getFeatures():
            nf = QgsFeature(mem.fields())
            for n in mem.fields().names():
                if ft.fields().indexOf(n) >= 0:
                    nf[n] = ft[n]
            if ft.hasGeometry():
                g, first, o = with_heights(ft.geometry(), f)
                off += o
                nf.setGeometry(g if want_z else ft.geometry())
                if want_field and first is not None:
                    nf[name] = round(first, 3)
                done += first is not None
            feats.append(nf)
        mem.dataProvider().addFeatures(feats)
        o = QgsVectorFileWriter.SaveVectorOptions()
        o.driverName, o.layerName, o.fileEncoding = "GPKG", lname, "UTF-8"
        o.actionOnExistingFile = (QgsVectorFileWriter.ActionOnExistingFile.CreateOrOverwriteLayer if os.path.exists(p)
                                  else QgsVectorFileWriter.ActionOnExistingFile.CreateOrOverwriteFile)
        res = QgsVectorFileWriter.writeAsVectorFormatV3(mem, p, QgsProject.instance().transformContext(), o)
        if res[0] != QgsVectorFileWriter.WriterError.NoError:
            raise IOError(res[1])
        out = QgsVectorLayer(f"{p}|layername={lname}", lname if append else f"{ml.name()} (RL)", "ogr")
        if out.isValid():
            QgsProject.instance().addMapLayer(out)
        self.dock.plugin._msg(f"{ml.name()}: RL from {self.cbSurf.currentText()} for {done} feature(s) -> {p}" + (f" (layer {lname})" if append else "")
                              + (f"; {off} vertex(es) off the surface kept their height" if off else ""),
                              Qgis.MessageLevel.Success, 10)
        return done


def open_dialog(dock, layer_id):
    ml = QgsProject.instance().mapLayer(layer_id)
    if not isinstance(ml, QgsVectorLayer):
        return
    if not surfaces(dock):
        dock.plugin._msg("No DEM or wireframe to take heights from - add one first.", Qgis.MessageLevel.Info, 6)
        return
    SaveHeightsDialog(dock, ml).exec()
