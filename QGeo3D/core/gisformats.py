# -*- coding: utf-8 -*-
"""GIS exchange formats for other desktop GIS: ESRI Shapefile and ArcGIS File Geodatabase (ArcGIS Pro, ArcMap),
and MapInfo TAB / MIF (MapInfo Pro). Written with GDAL / OGR, which QGIS ships.

* Shapefile and File Geodatabase keep Z: wireframes as MultiPatch, strings as 3D lines, points and block
  centres as 3D points. Shapefile field names are cut to 10 characters (GDAL keeps them unique).
* A File Geodatabase is a folder (<name>.gdb) holding many layers: exporting into one that exists adds a layer
  (a layer of the same name is replaced).
* MapInfo TAB / MIF hold no Z, so heights go into fields: points and block centres get RL; strings get RL_MIN,
  RL_MAX and RL_MEAN; wireframes are written as their plan outline (footprint) with RL_MIN and RL_MAX.
"""
import os
import re

import numpy as np

FORMAT_KEYS = ("shp", "fgdb", "tab", "mif")
DRIVER = {"shp": "ESRI Shapefile", "fgdb": "OpenFileGDB", "tab": "MapInfo File", "mif": "MapInfo File"}


def _ogr():
    from osgeo import gdal, ogr, osr
    gdal.UseExceptions()
    return gdal, ogr, osr


def _srs(crs_wkt):
    _, _, osr = _ogr()
    if not crs_wkt:
        return None
    s = osr.SpatialReference()
    s.ImportFromWkt(crs_wkt)
    s.SetAxisMappingStrategy(osr.OAMS_TRADITIONAL_GIS_ORDER)
    return s


def layer_name(name, fmt):
    """A layer name every format accepts: letters, digits and _, not starting with a digit."""
    n = re.sub(r"[^A-Za-z0-9_]+", "_", name or "export").strip("_") or "export"
    if n[0].isdigit():
        n = "L_" + n
    return n[:60] if fmt == "fgdb" else n


def _open(fmt, path, bounds=None):
    """(datasource, layer creation options) - a new file, or the File Geodatabase to add a layer to."""
    _, ogr, _ = _ogr()
    drv = ogr.GetDriverByName(DRIVER[fmt])
    if fmt == "fgdb":
        if os.path.isdir(path):
            ds = ogr.Open(path, 1)
            if ds is None:
                raise ValueError(f"{os.path.basename(path)} is not a File Geodatabase QGeo 3D can write to")
            return ds, []
        return drv.CreateDataSource(path), []
    if os.path.exists(path):
        drv.DeleteDataSource(path)                        # with its .shx / .dbf / .prj / .map / .id ... sidecars
    opts = []
    if fmt == "mif":
        ds = drv.CreateDataSource(path, options=["FORMAT=MIF"])
    else:
        ds = drv.CreateDataSource(path)
    if fmt in ("tab", "mif") and bounds is not None:
        # MapInfo stores integer coordinates within the layer's bounds: without them projected coordinates
        # lose their precision, so the bounds are the data's, padded.
        x0, y0, x1, y1 = bounds
        pad = max(x1 - x0, y1 - y0, 1.0) * 0.05 + 10.0
        opts.append(f"BOUNDS={x0 - pad},{y0 - pad},{x1 + pad},{y1 + pad}")
    return ds, opts


def _layer(ds, fmt, name, srs, gtype, fields, opts):
    """A new layer with QGeo 3D's (name, 'R' | 'C') fields; returns (layer, [field index per field])."""
    _, ogr, _ = _ogr()
    lname = layer_name(name, fmt)
    if fmt == "fgdb":
        for i in range(ds.GetLayerCount()):
            if ds.GetLayerByIndex(i).GetName().lower() == lname.lower():
                ds.DeleteLayer(i)
                break
    lyr = ds.CreateLayer(lname, srs, gtype, options=opts)
    idx = []
    for fname, ftype in fields:
        fd = ogr.FieldDefn(str(fname), ogr.OFTReal if ftype == "R" else ogr.OFTString)
        if ftype != "R":
            fd.SetWidth(254)
        lyr.CreateField(fd)
        idx.append(lyr.GetLayerDefn().GetFieldCount() - 1)     # by position: shapefiles rename long names
    return lyr, idx


def _set(f, i, v, real):
    if v is None:
        return
    if real:
        try:
            x = float(v)
        except (TypeError, ValueError):
            return
        if x == x:
            f.SetField(i, x)
    else:
        f.SetField(i, str(v))


def _bounds(xyz):
    a = np.asarray(xyz, float).reshape(-1, 3)
    if not len(a):
        return None
    return float(a[:, 0].min()), float(a[:, 1].min()), float(a[:, 0].max()), float(a[:, 1].max())


def _flat(fmt):
    return fmt in ("tab", "mif")


# ------------------------------------------------------------------ wireframes
def _tin(v, t):
    """A TIN Z geometry of the mesh's triangles."""
    _, ogr, _ = _ogr()
    tin = ogr.Geometry(ogr.wkbTINZ)
    for a, b, c in t:
        ring = ogr.Geometry(ogr.wkbLinearRing)
        for i in (a, b, c, a):
            ring.AddPoint(float(v[i, 0]), float(v[i, 1]), float(v[i, 2]))
        tri = ogr.Geometry(ogr.wkbTriangleZ)
        tri.AddGeometry(ring)
        tin.AddGeometry(tri)
    return tin


def _footprint(v, t):
    """Plan outline of a mesh: the union of its triangles seen from above (an OGR polygon / multipolygon)."""
    _, ogr, _ = _ogr()
    mp = ogr.Geometry(ogr.wkbMultiPolygon)
    for a, b, c in t:
        p = v[[a, b, c], :2]
        if abs((p[1, 0] - p[0, 0]) * (p[2, 1] - p[0, 1]) - (p[2, 0] - p[0, 0]) * (p[1, 1] - p[0, 1])) < 1e-9:
            continue                                      # vertical / degenerate: no area in plan
        ring = ogr.Geometry(ogr.wkbLinearRing)
        for x, y in (p[0], p[1], p[2], p[0]):
            ring.AddPoint_2D(float(x), float(y))
        g = ogr.Geometry(ogr.wkbPolygon)
        g.AddGeometry(ring)
        mp.AddGeometry(g)
    if mp.GetGeometryCount() == 0:
        return None
    u = mp.UnionCascaded()
    return u.Buffer(0) if u is not None and not u.IsValid() else u


def write_meshes(fmt, path, meshes, crs_wkt=None, name="wireframes"):
    _, ogr, _ = _ogr()
    srs = _srs(crs_wkt)
    allv = np.vstack([np.asarray(m.vertices, float).reshape(-1, 3) for m in meshes]) if meshes else np.zeros((0, 3))
    ds, opts = _open(fmt, path, _bounds(allv))
    if fmt == "shp":
        opts = opts + ["SHPT=MULTIPATCH"]
    flat = _flat(fmt)
    fields = [("NAME", "C"), ("TRIANGLES", "R")] + ([("RL_MIN", "R"), ("RL_MAX", "R")] if flat else [])
    gtype = ogr.wkbMultiPolygon if flat else ogr.wkbTINZ
    lyr, idx = _layer(ds, fmt, name, srs, gtype, fields, opts)
    n = 0
    for m in meshes:
        v = np.asarray(m.vertices, float).reshape(-1, 3)
        t = np.asarray(m.triangles, int).reshape(-1, 3)
        if not len(t):
            continue
        if flat:
            g = _footprint(v, t)
            if g is None:
                continue
            if ogr.GT_Flatten(g.GetGeometryType()) == ogr.wkbPolygon:
                g = ogr.ForceToMultiPolygon(g)
        else:
            g = _tin(v, t)
        f = ogr.Feature(lyr.GetLayerDefn())
        f.SetGeometry(g)
        _set(f, idx[0], getattr(m, "name", "") or name, False)
        _set(f, idx[1], len(t), True)
        if flat:
            used = v[np.unique(t)]
            _set(f, idx[2], used[:, 2].min(), True)
            _set(f, idx[3], used[:, 2].max(), True)
        lyr.CreateFeature(f)
        n += 1
    ds = None
    what = "plan outline(s)" if flat else "wireframe(s)"
    return f"{n} {what} -> {path}"


# ------------------------------------------------------------------ strings
def write_strings(fmt, path, strings, fields=(), crs_wkt=None, name="strings"):
    _, ogr, _ = _ogr()
    srs = _srs(crs_wkt)
    pts = [np.asarray(s["pts"], float).reshape(-1, 3) for s in strings]
    ds, opts = _open(fmt, path, _bounds(np.vstack(pts)) if pts else None)
    flat = _flat(fmt)
    extra = [("RL_MIN", "R"), ("RL_MAX", "R"), ("RL_MEAN", "R")] if flat else []
    names = {f[0].upper() for f in fields}
    extra = [e for e in extra if e[0] not in names]
    fl = list(fields) + extra
    lyr, idx = _layer(ds, fmt, name, srs, ogr.wkbLineString if flat else ogr.wkbLineString25D, fl, opts)
    n = 0
    for s, p in zip(strings, pts):
        if len(p) < 2:
            continue
        g = ogr.Geometry(ogr.wkbLineString if flat else ogr.wkbLineString25D)
        for x, y, z in p:
            if flat:
                g.AddPoint_2D(float(x), float(y))
            else:
                g.AddPoint(float(x), float(y), float(z))
        f = ogr.Feature(lyr.GetLayerDefn())
        f.SetGeometry(g)
        at = s.get("attrs", {}) or {}
        for (fn, ft), i in zip(fields, idx):
            _set(f, i, at.get(fn), ft == "R")
        if flat and extra:
            z = p[:, 2]
            vals = {"RL_MIN": z.min(), "RL_MAX": z.max(), "RL_MEAN": z.mean()}
            for (fn, _ft), i in zip(extra, idx[len(fields):]):
                _set(f, i, vals[fn], True)
        lyr.CreateFeature(f)
        n += 1
    ds = None
    return f"{n} string(s) -> {path}"


# ------------------------------------------------------------------ points / block centres
def write_points(fmt, path, xyz, fields=(), rows=(), crs_wkt=None, name="points", sizes=None):
    _, ogr, _ = _ogr()
    srs = _srs(crs_wkt)
    xyz = np.asarray(xyz, float).reshape(-1, 3)
    ds, opts = _open(fmt, path, _bounds(xyz))
    flat = _flat(fmt)
    skip = {"EAST", "NORTH", "RL"} if flat else set()
    fl = [f for f in fields if f[0].upper() not in skip]
    lead = ([("RL", "R")] if flat else []) + \
        ([("XINC", "R"), ("YINC", "R"), ("ZINC", "R")] if sizes is not None else [])
    lyr, idx = _layer(ds, fmt, name, srs, ogr.wkbPoint if flat else ogr.wkbPoint25D, lead + fl, opts)
    nl = len(lead)
    rows = list(rows) if rows is not None else []
    for k, (x, y, z) in enumerate(xyz):
        g = ogr.Geometry(ogr.wkbPoint if flat else ogr.wkbPoint25D)
        if flat:
            g.AddPoint_2D(float(x), float(y))
        else:
            g.AddPoint(float(x), float(y), float(z))
        f = ogr.Feature(lyr.GetLayerDefn())
        f.SetGeometry(g)
        j = 0
        if flat:
            _set(f, idx[0], z, True)
            j = 1
        if sizes is not None:
            for c in range(3):
                _set(f, idx[j + c], sizes[k][c], True)
        r = rows[k] if k < len(rows) else {}
        for (fn, ft), i in zip(fl, idx[nl:]):
            _set(f, i, r.get(fn), ft == "R")
        lyr.CreateFeature(f)
    ds = None
    return f"{len(xyz):,} {'block centres' if sizes is not None else 'points'} -> {path}"


def mapinfo_crs_note(path, crs_wkt):
    """MapInfo stores its own datum and projection numbers, and has none for some datums (NAD83(2011) and
    NAD83(CSRS) are written as WGS 84). Read the file back and compare: a note when its coordinate system
    identifies as a different EPSG code, else None."""
    from .crs import epsg_match
    _, ogr, _ = _ogr()
    src = _srs(crs_wkt)
    if src is None:
        return None
    want = epsg_match(src)
    ds = ogr.Open(path)
    got_srs = ds.GetLayer(0).GetSpatialRef() if ds is not None else None
    got = epsg_match(got_srs) if got_srs is not None else None
    ds = None
    if want and got and want != got:
        _, _, osr = _ogr()
        gs = osr.SpatialReference()
        gs.ImportFromEPSG(got)
        return (f"MapInfo has no datum for {src.GetName()} (EPSG:{want}); the file says {gs.GetName()} "
                f"(EPSG:{got}). The two can differ by a metre or two.")
    if want and not got:
        return f"MapInfo could not record {src.GetName()} (EPSG:{want}) exactly; check the coordinate system in MapInfo."
    return None


def export(kind, fmt, path, data, fields=(), name="export", crs_wkt=None):
    """writers.export for the GIS formats."""
    if kind == "wireframe":
        msg = write_meshes(fmt, path, list(data) if isinstance(data, (list, tuple)) else [data], crs_wkt, name)
    elif kind == "strings":
        msg = write_strings(fmt, path, data, fields, crs_wkt, name)
    elif kind == "points":
        xyz, rows = data
        msg = write_points(fmt, path, xyz, fields, rows, crs_wkt, name)
    elif kind == "blocks":
        xyz, size, rows = data[:3]
        msg = write_points(fmt, path, xyz, fields, rows, crs_wkt, name, sizes=np.asarray(size, float).reshape(-1, 3))
    else:
        raise ValueError(f"Can't write {kind} as {fmt}")
    if fmt in ("tab", "mif"):
        note = mapinfo_crs_note(path, crs_wkt)
        if note:
            msg += " - note: " + note
    return msg
