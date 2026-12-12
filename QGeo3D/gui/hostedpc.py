# -*- coding: utf-8 -*-
"""QGIS point cloud layers (LAS / LAZ / COPC) in the 3D view.

Qgis2threejs has no point cloud layers, so they weren't in the 3D layer list at all. Here each QGIS point cloud
layer gets a row in the list (gui/q2ttree.py) and QGeo 3D draws it as coloured dots:
- the points are read from the layer's file (LAZ / COPC converted with QGIS's PDAL tools first), thinned
  evenly to the point budget (Add ▸ Point cloud's setting, 1 million by default);
- colours follow the layer's QGIS style unless its point cloud style (right-click or the Layer page: colour by a
  field / elevation / RGB / classification, log scale, dot size, point budget, as for imported clouds) says
  otherwise; that style is kept on the layer (qgeo3d/pcstyle). By the QGIS style: classification (its colours; unticked classes left out), attribute by
  ramp (its ramp, minimum and maximum), RGB, else elevation; a style change recolours it a moment later;
- whether it is drawn is kept on the layer (custom property qgeo3d/in3d), so it comes back with the project.
"""
import contextlib
import os

import numpy as np
from qgis.PyQt.QtCore import QObject, QSettings, QTimer
from qgis.core import Qgis, QgsPointCloudLayer, QgsProject

from ..core.q2thook import log

PREFIX = "qpc:"
PROP_IN3D = "qgeo3d/in3d"
PROP_STYLE = "qgeo3d/pcstyle"            # {"by": "qgis" | a field | "Z" | "RGB" | ..., "log", "size", "max"}
BY_QGIS = "qgis"
MAX_KEY = "/QGeo3D/cloudMaxPoints"


def is_cloud_layer(ml):
    return isinstance(ml, QgsPointCloudLayer)


def key_of(lid):
    return PREFIX + lid


def _path(ml):
    p = ml.source().split("|")[0]
    return p if os.path.isfile(p) else None


def _attr(cloud, name):
    """The values of a QGIS point cloud attribute name in a cloud read by core.pointcloud."""
    if name in ("Z", "z"):
        return cloud["xyz"][:, 2]
    if name in ("X", "x"):
        return cloud["xyz"][:, 0]
    if name in ("Y", "y"):
        return cloud["xyz"][:, 1]
    f = cloud["fields"]
    if name in f:
        return f[name]
    low = {k.lower(): k for k in f}
    return f.get(low.get(str(name).lower(), ""), None)


def renderer_colours(ml, cloud):
    """(uint8 (n,3) colours, bool keep mask or None, point size px) from the layer's QGIS point cloud style."""
    from ..core import pointcloud as pc
    from qgis.core import (QgsPointCloudAttributeByRampRenderer, QgsPointCloudClassifiedRenderer,
                           QgsPointCloudRgbRenderer)
    r = ml.renderer()
    n = len(cloud["xyz"])
    size = 2.0
    with contextlib.suppress(Exception):
        s = float(r.pointSize())
        size = max(1.0, min(8.0, s if s > 0 else 2.0))
    try:
        if isinstance(r, QgsPointCloudClassifiedRenderer):
            v = _attr(cloud, r.attribute())
            if v is not None:
                v = np.asarray(v).astype(np.int64)
                lut = np.zeros((256, 3), np.uint8)
                on = np.zeros(256, bool)
                for c in r.categories():
                    i = int(c.value())
                    if 0 <= i < 256:
                        col = c.color()
                        lut[i] = (col.red(), col.green(), col.blue())
                        on[i] = bool(c.renderState())
                vi = np.clip(v, 0, 255)
                return lut[vi], on[vi], size
        if isinstance(r, QgsPointCloudAttributeByRampRenderer):
            v = _attr(cloud, r.attribute())
            if v is not None:
                v = np.asarray(v, float)
                lo, hi = float(r.minimum()), float(r.maximum())
                if not hi > lo:
                    ok = np.isfinite(v)
                    lo, hi = (float(np.nanmin(v[ok])), float(np.nanmax(v[ok]))) if ok.any() else (0.0, 1.0)
                sh = r.colorRampShader()
                lut = np.zeros((256, 3), np.uint8)
                for k, x in enumerate(np.linspace(lo, hi, 256)):
                    res = sh.shade(float(x))
                    if res and res[0]:
                        lut[k] = res[1:4]
                t = np.clip(np.nan_to_num((v - lo) / ((hi - lo) or 1.0), nan=0.0), 0, 1)
                return lut[(t * 255).astype(np.int64)], None, size
        if isinstance(r, QgsPointCloudRgbRenderer) and "RGB" in cloud["fields"]:
            return cloud["fields"]["RGB"], None, size
    except Exception as e:
        log(f"Point cloud colours of {ml.name()}: {e}")
    rgb, _lg = pc.colours(cloud, "Z")
    return rgb, None, size


class HostedClouds(QObject):

    def __init__(self, dock):
        super().__init__(dock)
        self.dock = dock
        self._clouds = {}                       # layer id -> cloud read from the file (xyz in the project CRS)
        self._wired = set()
        self._t = QTimer(self)
        self._t.setSingleShot(True)
        self._t.setInterval(300)
        self._t.timeout.connect(self._recolour)
        self._dirty = set()

    @property
    def hook(self):
        return self.dock.hook

    def shown(self, lid):
        k = key_of(lid)
        return k in self.hook.overlays and k not in self.hook.hiddenOverlays

    # ------------------------------------------------------------------ style
    def style(self, ml):
        import json
        try:
            st = json.loads(ml.customProperty(PROP_STYLE, "") or "{}")
        except (TypeError, ValueError):
            st = {}
        return {"by": st.get("by") or BY_QGIS, "log": bool(st.get("log", False)),
                "size": float(st["size"]) if st.get("size") else None,
                "max": int(st.get("max") or QSettings().value(MAX_KEY, 1000000) or 1000000)}

    def setStyle(self, ml, **ch):
        """Change the point cloud style (by, log, size, max) and redraw it if shown."""
        import json
        st = self.style(ml)
        old_max = st["max"]
        st.update({k: v for k, v in ch.items() if k in ("by", "log", "size", "max")})
        ml.setCustomProperty(PROP_STYLE, json.dumps(st))
        QgsProject.instance().setDirty(True)
        if st["max"] != old_max:
            self._clouds.pop(ml.id(), None)
        if self.shown(ml.id()):
            self._draw(ml)

    def choices(self, ml):
        """[(key, label)] to colour by: the QGIS style first, then what the file holds."""
        from ..core import pointcloud as pc
        cloud = self.cloud(ml)
        return [(BY_QGIS, "As the layer's QGIS style")] + (pc.colour_options(cloud["fields"]) if cloud else [])

    def cloud(self, ml):
        """The points as read (reading them if needed), or None."""
        if ml.id() not in self._clouds:
            busy = getattr(self.dock.plugin, "busy", None)
            if busy is not None:
                busy.start(f"Reading {ml.name()}")
            ok = False
            try:
                self._clouds[ml.id()] = self._read(ml)
                ok = True
            except Exception as e:
                self.dock.plugin._msg(f"Could not read {ml.name()}: {e}", Qgis.MessageLevel.Warning, 10)
                return None
            finally:
                if busy is not None:
                    busy.stop(ok)
        return self._clouds[ml.id()]

    def editStyle(self, ml, parent=None):
        """The point cloud style dialog (as for imported clouds), with 'As the layer's QGIS style' first."""
        cloud = self.cloud(ml)
        if cloud is None:
            return
        st = self.style(ml)
        res = self.dock._pcStyleDialog(ml.name(), cloud, self.choices(ml),
                                       {"by": st["by"], "log": st["log"], "size": st["size"] or 2,
                                        "max": st["max"]})
        if res is None:
            return
        self.setStyle(ml, by=res.get("by") or BY_QGIS, log=bool(res.get("log")), size=float(res.get("size", 2)),
                      max=int(res.get("max", st["max"])))

    def wanted(self, ml):
        return str(ml.customProperty(PROP_IN3D, "")) in ("1", "true", "True")

    def show(self, ml, on):
        """Draw (on) or hide a point cloud layer in 3D. False when it can't be read."""
        lid = ml.id()
        if on:
            ml.setCustomProperty(PROP_IN3D, "1")
        elif ml.customProperty(PROP_IN3D, None) is not None:
            ml.removeCustomProperty(PROP_IN3D)
        k = key_of(lid)
        if not on:
            if k in self.hook.overlays:
                self.hook.setOverlayVisible(k, False)
            return True
        if k in self.hook.overlays and lid in self._clouds:
            self.hook.setOverlayVisible(k, True)
            return True
        return self._draw(ml)

    def _read(self, ml):
        from ..core import pointcloud as pc
        from ..core.crs import transform_xyz
        path = _path(ml)
        if path is None:
            raise IOError(f"{ml.name()} is not a local LAS / LAZ / COPC file")
        mx = self.style(ml)["max"]
        src = path
        h = pc.read_header(path)
        if h["compressed"] or path.lower().endswith(pc.COMPRESSED):
            src = pc.to_las(path)
        cloud = pc.read_las(src, mx)
        crs = ml.crs() if ml.crs().isValid() else (pc.las_crs(src) or QgsProject.instance().crs())
        cloud["xyz"] = transform_xyz(cloud["xyz"], crs, QgsProject.instance().crs())
        return cloud

    def _draw(self, ml):
        from ..core import pointcloud as pc
        lid = ml.id()
        busy = getattr(self.dock.plugin, "busy", None)
        ok = False
        if busy is not None:
            busy.start(f"Reading {ml.name()}")
        try:
            if lid not in self._clouds:
                self._clouds[lid] = self._read(ml)
            cloud = self._clouds[lid]
            st = self.style(ml)
            rgb, keep, size = renderer_colours(ml, cloud)
            if st["by"] != BY_QGIS:
                rgb, _lg = pc.colours(cloud, st["by"], log=st["log"])
                keep = None
            if st["size"]:
                size = st["size"]
            xyz = cloud["xyz"]
            if keep is not None:
                xyz, rgb = xyz[keep], rgb[keep]
            if not len(xyz):
                self.hook.setOverlay(key_of(lid), None)
                ok = True
                return True
            self.hook.setOverlay(key_of(lid), pc.payload(xyz, rgb, size))
            self._wire(ml)
            ok = True
            return True
        except Exception as e:
            self.dock.plugin._msg(f"Could not show {ml.name()} in 3D: {e}", Qgis.MessageLevel.Warning, 10)
            return False
        finally:
            if busy is not None:
                busy.stop(ok)

    def _wire(self, ml):
        if ml.id() in self._wired:
            return
        self._wired.add(ml.id())
        lid = ml.id()
        with contextlib.suppress(Exception):
            ml.rendererChanged.connect(lambda lid=lid: self._soon(lid))
            ml.styleChanged.connect(lambda lid=lid: self._soon(lid))
            ml.dataSourceChanged.connect(lambda lid=lid: self._reload(lid))
            ml.willBeDeleted.connect(lambda lid=lid: self._removed(lid))

    def _soon(self, lid):
        self._dirty.add(lid)
        self._t.start()

    def _recolour(self):
        for lid in list(self._dirty):
            self._dirty.discard(lid)
            ml = QgsProject.instance().mapLayer(lid)
            if ml is not None and self.shown(lid):
                self._draw(ml)

    def _reload(self, lid):
        self._clouds.pop(lid, None)
        self._soon(lid)

    def _removed(self, lid):
        self._clouds.pop(lid, None)
        self._wired.discard(lid)
        with contextlib.suppress(Exception):
            if key_of(lid) in self.hook.overlays:
                self.hook.setOverlay(key_of(lid), None)

    def reapply(self):
        """After a project opens: draw the point cloud layers that were shown in 3D."""
        for ml in QgsProject.instance().mapLayers().values():
            if is_cloud_layer(ml) and self.wanted(ml) and not self.shown(ml.id()):
                self._draw(ml)

    def stop(self):
        self._t.stop()
        for lid in list(self._clouds):
            self._removed(lid)
