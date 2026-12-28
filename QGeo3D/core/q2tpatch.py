# -*- coding: utf-8 -*-
"""Run-time fixes for Qgis2threejs 3.x, applied while QGeo 3D is loaded (each only where it is needed,
so a fixed Qgis2threejs is left alone; remove() puts the originals back):

1. QGIS 4: "Polygon" layers with Z values (EM plates ...) and "Overlay" layers draped on a DEM land in the
   wrong place - northing and RL swapped (https://github.com/minorua/Qgis2threejs/issues/428).
   Qgis2threejs reads QgsTessellator's vertex buffer as x, z, -y (QGIS 3); QGIS 4's tessellator returns
   x, y, z. One line in TINGeometry.fromQgsGeometry is swapped - only when the tessellator really returns
   x, y, z and Qgis2threejs still has the old line.

2. Features QGIS doesn't draw (an unticked category or range, a rule that matches nothing) are still
   exported, in black (no symbol -> colour 0). They are skipped, as on the map.

3. A raster that isn't an elevation (a geophysics grid, a depth slice, a scanned map) is drawn as a flat
   surface at an RL with itself draped on it, instead of its values being used as heights. Qgis2threejs has no
   such option for a raster layer, so its DEM provider is chosen by QGeo 3D for layers that ask for it
   (layer property qgeo3d_flatRL, set from the Layer page)."""
import contextlib
import inspect
import textwrap

MARK = "_qgeo3d_patched"

# 1. polygon axis order
TIN_OLD = "v_func(fv[i], -fv[i + 2], fv[i + 1])"
TIN_NEW = "v_func(fv[i], fv[i + 1], fv[i + 2])"

# 2. features QGIS doesn't draw
FEAT_OLD = """        for f in self.mapLayer.getFeatures(request or QgsFeatureRequest()):
            # geometry
"""
FEAT_NEW = """        try:
            # (QGeo 3D) the render context gets the layer's scope, as on QGIS's own map: rule and expression
            # styles that use layer variables or aggregates then decide as they do there
            from qgis.core import QgsExpressionContextUtils as _QECU
            self.renderContext.expressionContext().appendScopes(_QECU.globalProjectLayerScopes(self.mapLayer))
        except Exception:
            pass
        for f in self.mapLayer.getFeatures(request or QgsFeatureRequest()):
            # not drawn in QGIS (unticked category / range, no matching rule): not in 3D either (QGeo 3D)
            try:
                self.renderContext.expressionContext().setFeature(f)
                if not self.renderer.willRenderFeature(f, self.renderContext):
                    continue
            except Exception:
                pass
            # geometry
"""


def _tessellator_z_up():
    from qgis.core import QgsLineString, QgsPoint, QgsPolygon, QgsTessellator
    t = QgsTessellator()
    t.addPolygon(QgsPolygon(QgsLineString([QgsPoint(1, 2, 30), QgsPoint(5, 2, 30), QgsPoint(5, 9, 40),
                                           QgsPoint(1, 2, 30)])), 0)
    fv = memoryview(t.vertexBuffer()).cast("f")
    return len(fv) >= 3 and (abs(fv[2] - 30) < 1e-3 or abs(fv[2] - 40) < 1e-3)


def _targets():
    """[(name, class, attribute, old, new, extra check)] of the fixes this Qgis2threejs can take."""
    out = []
    with contextlib.suppress(Exception):
        from Qgis2threejs.core import geometry
        out.append(("polygon Z", geometry, geometry.TINGeometry, "fromQgsGeometry", TIN_OLD, TIN_NEW,
                    _tessellator_z_up))
    with contextlib.suppress(Exception):
        from Qgis2threejs.core.build.vector import layer
        out.append(("undrawn features", layer, layer.VectorLayer, "features", FEAT_OLD, FEAT_NEW, None))
    return out


def _func(cls, attr):
    f = cls.__dict__[attr]
    return f.__func__ if isinstance(f, (classmethod, staticmethod)) else f


def _needed(t):
    _n, _mod, cls, attr, old, _new, check = t
    if getattr(cls, MARK + attr, False):
        return False
    try:
        return old in inspect.getsource(_func(cls, attr)) and (check is None or check())
    except Exception:
        return False


def needed(which="polygon Z"):
    """True when that Qgis2threejs bug would still show here (not patched yet)."""
    return any(_needed(t) for t in _targets() if t[0] == which)


def apply():
    """Apply the fixes that are needed. Returns the names of those applied now."""
    done = []
    for t in _targets():
        name, mod, cls, attr, old, new, _check = t
        if not _needed(t):
            continue
        try:
            orig = cls.__dict__[attr]
            raw = inspect.getsource(_func(cls, attr))
            fixed_raw = raw.replace(old, new, 1)              # replace in the indented source, then dedent
            if fixed_raw == raw:
                continue
            fixed = textwrap.dedent(fixed_raw)
            ns = {}
            exec(compile(fixed, f"{mod.__file__} (fixed by QGeo 3D)", "exec"), mod.__dict__, ns)  # noqa: S102 # nosec B102 - Qgis2threejs' own source, a few lines changed
            fn = ns[attr]
            if isinstance(orig, classmethod) and not isinstance(fn, classmethod):
                fn = classmethod(fn)
            setattr(cls, "_qgeo3d_orig_" + attr, orig)
            setattr(cls, attr, fn)
            setattr(cls, MARK + attr, True)
            done.append(name)
        except Exception as e:
            _log(f"Qgis2threejs fix '{name}' not applied: {e}")
    return done


def _log(msg):
    with contextlib.suppress(Exception):
        from .q2thook import log
        log(msg)


def remove():
    for _n, _mod, cls, attr, *_rest in _targets():
        if not getattr(cls, MARK + attr, False):
            continue
        with contextlib.suppress(Exception):
            setattr(cls, attr, getattr(cls, "_qgeo3d_orig_" + attr))
            delattr(cls, "_qgeo3d_orig_" + attr)
        setattr(cls, MARK + attr, False)


def rebuild_layers(window, polygons_only=True):
    """Rebuild layers of an open Qgis2threejs window (built before the fixes)."""
    n = 0
    if window is None:
        return n
    with contextlib.suppress(Exception):
        for lyr in window.settings.layers():
            if not lyr.visible or lyr.mapLayer is None or lyr.type not in (1, 2, 3):      # vector layers
                continue
            if polygons_only and lyr.properties.get("comboBox_ObjectType") not in ("Polygon", "Overlay"):
                continue
            window.controller.taskManager.addBuildLayerTask(lyr)
            n += 1
    return n


FLAT_KEY = "qgeo3d_flatRL"


def apply_flat():
    """Fix 3 (a wrapper, so it works on Qgis2threejs 2.10 and 3.x alike). True when in place."""
    try:
        from Qgis2threejs.core import exportsettings as es
    except Exception:
        return False
    cls = es.ExportSettings
    if getattr(cls, MARK + "flat", False):
        return True
    orig = cls.demProviderByLayerId
    flat_cls = getattr(es, "FlatDEMProvider", None)
    if flat_cls is None:
        return False

    class FlatOverGrid(flat_cls):
        """Heights all at one RL; anything else (the grid's extent, cell size ...) from the raster itself."""

        def __init__(self, value, real):
            super().__init__(value)
            self._real = real

        def __getattr__(self, name):
            return getattr(self.__dict__["_real"], name)

    def demProviderByLayerId(self, id):
        real = orig(self, id)
        try:
            if not str(id).startswith(("fp:", "plugin:")):
                lyr = self.getLayer(id)
                v = (lyr.properties or {}).get(FLAT_KEY) if lyr is not None else None
                if v not in (None, ""):
                    return FlatOverGrid(float(v), real)
        except Exception as e:
            _log(f"Flat surface {id}: {e}")
        return real

    cls._qgeo3d_orig_flat = orig
    cls.demProviderByLayerId = demProviderByLayerId
    setattr(cls, MARK + "flat", True)
    return True


def remove_flat():
    with contextlib.suppress(Exception):
        from Qgis2threejs.core import exportsettings as es
        cls = es.ExportSettings
        if getattr(cls, MARK + "flat", False):
            cls.demProviderByLayerId = cls._qgeo3d_orig_flat
            setattr(cls, MARK + "flat", False)


# 4. heights of vector features on a DEM: Qgis2threejs reads each vertex's height with its own 1 x 1 pixel
#    warp of the DEM, and does it again for every vertex each time the scene is rebuilt (any pan or zoom of
#    the map, any change to the project). The heights are remembered per DEM (its file / source, the scene CRS
#    and resampling), so a rebuild only reads points it hasn't read before. A DEM whose file changes, or a
#    source that isn't a plain file, gets new entries (the file's modification time is part of the key).
DEM_CACHE_MAX = 3_000_000                       # points, over all DEMs (~ 300 MB at most)
_dem_cache = {}
_dem_count = [0]


def _dem_key(prov):
    import os
    try:
        fn = getattr(prov, "filename", None)
        if fn:
            try:
                mt = os.path.getmtime(fn)
            except OSError:
                mt = None
            return ("gdal", fn, mt, getattr(prov, "dest_wkt", None), getattr(prov, "source_wkt", None),
                    (getattr(prov, "_opts", None) or {}).get("resampleAlg"))
        p = getattr(prov, "provider", None)
        if p is not None:
            uri = p.dataSourceUri()
            mt = None
            src = uri.split("|")[0]
            if os.path.isfile(src):
                mt = os.path.getmtime(src)
            dest = getattr(prov, "dest_crs", None)
            return ("qgis", uri, mt, dest.authid() if dest is not None else None)
    except Exception:
        return None
    return None


def clear_dem_cache():
    _dem_cache.clear()
    _dem_count[0] = 0


def _dem_provider_classes():
    out = []
    for mod in ("Qgis2threejs.core.build.dem.demprovider", "Qgis2threejs.demprovider",
                "Qgis2threejs.core.demprovider"):
        try:
            m = __import__(mod, fromlist=["x"])
        except Exception:  # nosec B112 - a module this Qgis2threejs lacks is skipped
            continue
        base = getattr(m, "DEMProviderBase", None)
        if base is not None and "readValue" in base.__dict__:
            out.append(base)
        for name in ("GDALDEMProvider", "QGISRasterDEMProvider"):
            c = getattr(m, name, None)
            if c is not None and "readValue" in c.__dict__ and c not in out:
                out.append(c)
    return out


def apply_dem_cache():
    """Fix 4. True when in place."""
    done = False
    for cls in _dem_provider_classes():
        if getattr(cls, MARK + "dem", False):
            done = True
            continue
        orig = cls.__dict__["readValue"]

        def readValue(self, x, y, _orig=orig):
            k = self.__dict__.get("_qgeo3d_demkey", 0)
            if k == 0:
                k = self.__dict__["_qgeo3d_demkey"] = _dem_key(self)
            if k is None:
                return _orig(self, x, y)
            d = _dem_cache.get(k)
            if d is None:
                d = _dem_cache[k] = {}
            pt = (round(x, 3), round(y, 3))
            v = d.get(pt)
            if v is None:
                v = _orig(self, x, y)
                if _dem_count[0] >= DEM_CACHE_MAX:
                    clear_dem_cache()
                    d = _dem_cache[k] = {}
                d[pt] = v
                _dem_count[0] += 1
            return v

        cls._qgeo3d_orig_readValue = orig
        cls.readValue = readValue
        setattr(cls, MARK + "dem", True)
        done = True
    return done


def remove_dem_cache():
    for cls in _dem_provider_classes():
        if getattr(cls, MARK + "dem", False):
            cls.readValue = cls._qgeo3d_orig_readValue
            setattr(cls, MARK + "dem", False)
    clear_dem_cache()


# ------------------------------------------------------------------ files dropped on the 3D view (Qgis2threejs 3.3)
# Qgis2threejs 3.3 on QGIS 4 draws the view in a separate process. That process receives the drop
# (Q3DWebEngineView.dropEvent emits fileDropped) but never sends it to QGIS ("TODO: fileDropped" in
# gui/webview/app.py). The view process is started with the same app module, plus this hook, which passes
# each drop back to QGIS as a "qgeo_drop" event; the 3D window's toolbar opens the files. Qgis2threejs's
# files are not changed.
DROP_EVENT = "qgeo_drop"
_VIEW_APP = "Qgis2threejs.gui.webview.app"
_VIEW_CODE = ("import " + _VIEW_APP + " as A;o=A.WebView.__init__;"
              "A.WebView.__init__=lambda s,*a,**k:(o(s,*a,**k),s.fileDropped.connect("
              "lambda u,s=s:s.socketClient.sendEvent('" + DROP_EVENT + "',"
              "{'paths':[x.toLocalFile() for x in u if x.isLocalFile()]})))[0];A.main()")


def view_drop_args(args):
    """The view process's arguments with the drop hook: "-m <app>" becomes "-c <app + hook>"."""
    args = list(args)
    for i in range(len(args) - 1):
        if args[i] == "-m" and args[i + 1] == _VIEW_APP:
            args[i:i + 2] = ["-c", _VIEW_CODE]
            break
    return args


def apply_view_drops():
    """Start Qgis2threejs 3.x view processes with the drop hook. True when in place (False on 2.x, where the
    view is in QGIS and drops already arrive)."""
    try:
        from Qgis2threejs.gui.webview import webviewproxy as wp
    except Exception:
        return False
    if getattr(wp, MARK + "drops", False):
        return True
    base = getattr(wp, "QProcess", None)
    if base is None:
        return False

    class DropHookProcess(base):
        def start(self, program, arguments=None, *rest):
            if arguments is None:
                return base.start(self, program, *rest)
            return base.start(self, program, view_drop_args(arguments), *rest)

    wp._qgeo3d_QProcess = base
    wp.QProcess = DropHookProcess
    setattr(wp, MARK + "drops", True)
    return True


def view_drops_on(webview):
    """True when this 3D window's view process was started with the drop hook."""
    proc = getattr(webview, "viewProcess", None)
    try:
        return proc is not None and "-c" in list(proc.arguments())
    except Exception:
        return False
