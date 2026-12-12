# -*- coding: utf-8 -*-
""".gdb line databases (survey lines of channels) -> GeoPackage points and lines.

Read with the MIT-licensed `python-gdb` package (import name `pygdb`, read only). It isn't bundled: when it's
missing the import says how to install it into QGIS's Python.

Each line becomes a polyline; each row a point carrying the line name, its row number and every channel
(array channels as name_0 .. name_n when they are at most MAX_ARRAY wide). Dummy values (float -1e32, the
integer type's minimum) are written as NULL; rows without X / Y are left out.
"""
import os

import numpy as np

MAX_ARRAY = 64
X_NAMES = ("x", "easting", "east", "utm_e", "mga_e", "e", "xm", "x_utm", "x_mga")
Y_NAMES = ("y", "northing", "north", "utm_n", "mga_n", "n", "ym", "y_utm", "y_mga")
Z_NAMES = ("z", "elev", "elevation", "rl", "height", "alt", "altitude", "gps_z", "gpsz")
INSTALL = ("Line databases (.gdb) are read with the python-gdb package, which isn't installed in this QGIS. "
           "Install it from the OSGeo4W Shell:  python -m pip install --user python-gdb  - then restart QGIS.")


def available():
    try:
        import pygdb  # noqa: F401
        return True
    except Exception:
        return False


def _open(path):
    import warnings
    import pygdb
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        return pygdb.GDB(path)


def _pick(names, wanted):
    low = {n.lower(): n for n in names}
    for w in wanted:
        if w in low:
            return low[w]
    return None


def summary(path):
    """{"lines": [names], "channels": [names], "x", "y", "z": guessed channel names (or None), "crs": 'EPSG:n' or
    None, "crs_name": text, "rows": total rows}."""
    from .crs import epsg_from_name
    db = _open(path)
    try:
        names = list(db.channel_names)
        x = y = None
        crs_name = ""
        try:
            for ch, st in (db.channel_settings or {}).items():
                if st.get("_PJ_X") and st.get("_PJ_Y"):
                    x, y = st["_PJ_X"], st["_PJ_Y"]
                    crs_name = (st.get("_PJ_NAME") or "").strip('"')
                    break
        except Exception:  # nosec B110 - a database without this header still reads
            pass
        try:
            cc = db.coordinate_channels or {}
            x, y = x or cc.get("X"), y or cc.get("Y")
            z = cc.get("Z")
        except Exception:
            z = None
        x = x if x in names else _pick(names, X_NAMES)
        y = y if y in names else _pick(names, Y_NAMES)
        z = z if z in names else _pick(names, Z_NAMES)
        if not crs_name:
            try:
                crs_name = " ".join(db.coordinate_systems or [])
            except Exception:
                crs_name = ""
        rows = 0
        for ln in db.line_names:
            if x:
                try:
                    rows += len(db.read(ln, x))
                except Exception:  # nosec B110 - a line that can't be read isn't counted
                    pass
        return {"lines": list(db.line_names), "channels": names, "x": x, "y": y, "z": z,
                "crs": epsg_from_name(crs_name), "crs_name": crs_name, "rows": rows}
    finally:
        db.close()


def _clean(a):
    """Float array with dummies -> NaN; strings left as they are."""
    if a.dtype.kind in "US":
        return a
    if a.dtype.kind == "f":
        a = a.astype(float)
        a[~np.isfinite(a) | (a <= -1e31) | (a >= 1e31)] = np.nan
        return a
    if a.dtype.kind in "iu":
        info = np.iinfo(a.dtype)
        f = a.astype(float)
        f[(a == info.min) | (a == info.max)] = np.nan
        return f
    return a


def sample_xyz(path, x, y, z=None, n=2000):
    """A few coordinates (for the coordinate-system question)."""
    db = _open(path)
    try:
        pts = []
        for ln in db.line_names:
            try:
                X, Y = _clean(db.read(ln, x)), _clean(db.read(ln, y))
            except Exception:  # nosec B112 - a line that can't be read is skipped
                continue
            k = np.isfinite(X) & np.isfinite(Y)
            pts.append(np.column_stack([X[k], Y[k], np.zeros(k.sum())]))
        a = np.vstack(pts) if pts else np.zeros((0, 3))
        return a[:: max(1, len(a) // n)]
    finally:
        db.close()


def write_gpkg(path, out, crs_wkt, x, y, z=None, name=None):
    """Points ('<name>_points') and lines ('<name>_lines') of the database into GeoPackage `out` (created, or added
    to). A database holding a single line (stations of a grid or a depth slice kept as one "line") gets no lines
    layer. Returns (points layer, lines layer or None, rows written, skipped channel names)."""
    from osgeo import ogr, osr
    name = name or os.path.splitext(os.path.basename(path))[0]
    db = _open(path)
    srs = None
    if crs_wkt:
        srs = osr.SpatialReference()
        srs.ImportFromWkt(crs_wkt)
        srs.SetAxisMappingStrategy(osr.OAMS_TRADITIONAL_GIS_ORDER)
    drv = ogr.GetDriverByName("GPKG")
    ds = drv.Open(out, 1) if (out.startswith("/vsimem/") and _vsi_exists(out)) or os.path.exists(out) \
        else drv.CreateDataSource(out)
    if ds is None:
        db.close()
        raise IOError(f"could not open or create {out}")
    have = {ds.GetLayerByIndex(i).GetName() for i in range(ds.GetLayerCount())}

    def free(n):
        k, c = n, 2
        while k in have:
            k, c = f"{n}_{c}", c + 1
        have.add(k)
        return k

    try:
        chans = list(db.channel_names)
        # field layout from the first line that has each channel
        kinds, widths, skipped = {}, {}, []
        for ln in db.line_names:
            for c in db.channels_on_line(ln):
                if c in kinds or c in skipped:
                    continue
                try:
                    a = db.read(ln, c)
                except Exception:
                    skipped.append(c)
                    continue
                if a.ndim == 2:
                    if a.shape[1] > MAX_ARRAY:
                        skipped.append(c)
                        continue
                    widths[c] = a.shape[1]
                kinds[c] = "s" if a.dtype.kind in "US" else ("i" if a.dtype.kind in "iu" and a.ndim == 1 else "f")
        chans = [c for c in chans if c in kinds]
        pname = free(f"{name}_points")
        lname = free(f"{name}_lines") if len(db.line_names) > 1 else None
        gt = ogr.wkbPoint25D if z else ogr.wkbPoint
        pl = ds.CreateLayer(pname, srs, gt, ["SPATIAL_INDEX=YES"])
        pl.CreateField(ogr.FieldDefn("line", ogr.OFTString))
        pl.CreateField(ogr.FieldDefn("row", ogr.OFTInteger))
        ll = None
        if lname:
            ll = ds.CreateLayer(lname, srs, ogr.wkbLineString25D if z else ogr.wkbLineString, ["SPATIAL_INDEX=YES"])
            ll.CreateField(ogr.FieldDefn("line", ogr.OFTString))
            ll.CreateField(ogr.FieldDefn("points", ogr.OFTInteger))
        fields = []                                   # (field name, channel, column or None)
        used = {"line", "row", "fid"}
        for c in chans:
            cols = range(widths[c]) if c in widths else [None]
            for j in cols:
                fn = c if j is None else f"{c}_{j}"
                base, k = fn, 2
                while fn.lower() in used:
                    fn, k = f"{base}_{k}", k + 1
                used.add(fn.lower())
                t = {"s": ogr.OFTString, "i": ogr.OFTInteger64, "f": ogr.OFTReal}[kinds[c]]
                pl.CreateField(ogr.FieldDefn(fn, t))
                fields.append((fn, c, j))
        pdef = pl.GetLayerDefn()
        idx = {fn: pdef.GetFieldIndex(fn) for fn, _, _ in fields}
        rows = 0
        ds.StartTransaction()
        for ln in db.line_names:
            have_c = set(db.channels_on_line(ln))
            if x not in have_c or y not in have_c:
                continue
            X, Y = _clean(db.read(ln, x)), _clean(db.read(ln, y))
            n = len(X)
            Z = _clean(db.read(ln, z)) if z and z in have_c else None
            data = {}
            for c in chans:
                if c not in have_c:
                    continue
                try:
                    a = db.read(ln, c)
                except Exception:  # nosec B112 - a channel that can't be read is skipped
                    continue
                if len(a) != n:
                    continue                          # a channel at another fiducial rate: left out of this line
                data[c] = a if kinds[c] == "s" else _clean(a) if a.ndim == 1 else _clean(a.reshape(-1)).reshape(a.shape)
            ok = np.isfinite(X) & np.isfinite(Y)
            line_pts = []
            for i in np.nonzero(ok)[0]:
                f = ogr.Feature(pdef)
                f.SetField(0, ln)
                f.SetField(1, int(i))
                zz = float(Z[i]) if Z is not None and np.isfinite(Z[i]) else 0.0
                g = ogr.Geometry(gt)
                if z:
                    g.AddPoint(float(X[i]), float(Y[i]), zz)
                    line_pts.append((float(X[i]), float(Y[i]), zz))
                else:
                    g.AddPoint_2D(float(X[i]), float(Y[i]))
                    line_pts.append((float(X[i]), float(Y[i])))
                f.SetGeometryDirectly(g)
                for fn, c, j in fields:
                    a = data.get(c)
                    if a is None:
                        continue
                    v = a[i] if j is None else a[i, j]
                    if kinds[c] == "s":
                        f.SetField(idx[fn], str(v))
                    elif np.isfinite(v):
                        f.SetField(idx[fn], int(v) if kinds[c] == "i" else float(v))
                pl.CreateFeature(f)
                rows += 1
            if ll is not None and len(line_pts) >= 2:
                f = ogr.Feature(ll.GetLayerDefn())
                f.SetField(0, ln)
                f.SetField(1, len(line_pts))
                g = ogr.Geometry(ll.GetGeomType())
                for p in line_pts:
                    if z:
                        g.AddPoint(*p)
                    else:
                        g.AddPoint_2D(*p)
                f.SetGeometryDirectly(g)
                ll.CreateFeature(f)
        ds.CommitTransaction()
        return pname, lname, rows, skipped
    finally:
        ds = None
        db.close()


def _vsi_exists(p):
    from osgeo import gdal
    return gdal.VSIStatL(p) is not None
