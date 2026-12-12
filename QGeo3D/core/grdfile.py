# -*- coding: utf-8 -*-
""".grd binary grids with a 512-byte header (the kind GDAL can't open) -> GeoTIFF.

Header (little-endian): element size, sign flag, elements per vector, vectors, vector direction (int32 x5);
cell sizes along / across vectors, X and Y of the first cell's centre, rotation, base, multiplier (float64 x7);
a 48-byte label and a 16-byte map number. Values follow at byte 512, a vector at a time from the first
(south-west) cell, either packed or in zlib-compressed blocks (element size + 1024). A value is
stored / multiplier + base; a stored "dummy" is no data.

Other .grd files (Surfer binary / text grids, ...) GDAL opens itself: `opens_in_gdal` says so and the
caller adds them to QGIS unchanged.
"""
import os
import struct
import zlib

import numpy as np

HEADER = 512
NODATA = -1e32                      # float grids' own "no data", kept in the GeoTIFF

# (element size, sign flag) -> numpy type, dummy
_TYPES = {(1, 0): ("<u1", 255), (1, 1): ("<i1", -127),
          (2, 0): ("<u2", 65535), (2, 1): ("<i2", -32767),
          (4, 0): ("<u4", 4294967295), (4, 1): ("<i4", -2147483647),
          (4, 2): ("<f4", -1e32), (8, 2): ("<f8", -1e32)}


def read_header(path):
    """The 512-byte header as a dict, or None when the file isn't this kind of grid."""
    try:
        with open(path, "rb") as f:
            b = f.read(HEADER)
    except OSError:
        return None
    if len(b) < HEADER:
        return None
    es, sf, ne, nv, kx = struct.unpack_from("<5i", b, 0)
    de, dv, x0, y0, rot, zbase, zmult = struct.unpack_from("<7d", b, 20)
    comp = es > 1024
    esz = es - 1024 if comp else es
    if (esz, sf) not in _TYPES or kx not in (1, -1) or ne <= 0 or nv <= 0 or ne * nv > 2 ** 31:
        return None
    if not (de > 0 and dv > 0) or not all(np.isfinite([x0, y0, rot, zbase])):
        return None
    lab = b[76:124].split(b"\0")[0].decode("latin-1", "replace").strip()
    return {"es": esz, "sf": sf, "compressed": comp, "ne": ne, "nv": nv, "kx": kx, "de": de, "dv": dv,
            "x0": x0, "y0": y0, "rot": rot, "zbase": zbase, "zmult": zmult or 1.0, "label": lab}


def is_grd(path):
    return read_header(path) is not None


def opens_in_gdal(path):
    from osgeo import gdal
    try:
        ds = gdal.OpenEx(path, gdal.OF_RASTER)
        return ds is not None
    except Exception:
        return False


def _raw(path, h):
    """The stored values as a flat array (vector after vector)."""
    dt = np.dtype(_TYPES[(h["es"], h["sf"])][0])
    n = h["ne"] * h["nv"]
    with open(path, "rb") as f:
        f.seek(HEADER)
        if not h["compressed"]:
            a = np.frombuffer(f.read(n * dt.itemsize), dtype=dt)
            if a.size != n:
                raise ValueError(f"file ends early ({a.size} of {n} values)")
            return a
        magic, ctype, nb, vpb = struct.unpack("<4i", f.read(16))
        if nb <= 0 or vpb <= 0:
            raise ValueError("compressed grid has no blocks")
        offs = struct.unpack(f"<{nb}q", f.read(8 * nb))
        sizes = struct.unpack(f"<{nb}i", f.read(4 * nb))
        parts = []
        for o, s in zip(offs, sizes):
            f.seek(o)
            blk = f.read(s)
            btype = struct.unpack_from("<i", blk, 8)[0] if len(blk) >= 16 else 0
            try:
                parts.append(zlib.decompress(blk[16:]))
            except zlib.error:
                raise ValueError(f"block compression type {btype} isn't supported (zlib only)")
        a = np.frombuffer(b"".join(parts), dtype=dt)
        if a.size < n:
            raise ValueError(f"compressed blocks hold {a.size} of {n} values")
        return a[:n]


def read(path):
    """{"z": float32 rows north-first (NODATA where empty), "nx", "ny", "dx", "dy", "x0", "y0", "rot", "label"}.
    x0 / y0: centre of the south-west cell."""
    h = read_header(path)
    if h is None:
        raise ValueError("not a .grd binary grid with a 512-byte header")
    raw = _raw(path, h)
    dummy = _TYPES[(h["es"], h["sf"])][1]
    if h["sf"] == 2:
        empty = ~np.isfinite(raw) | (raw <= -1e31)
    else:
        empty = raw == dummy
    z = raw.astype(np.float64) / h["zmult"] + h["zbase"]
    z = np.where(empty, NODATA, z).astype(np.float32)
    if h["kx"] == 1:                                     # vectors are rows (along X)
        nx, ny, dx, dy = h["ne"], h["nv"], h["de"], h["dv"]
        z = z.reshape(ny, nx)
    else:                                                # vectors are columns (along Y)
        nx, ny, dx, dy = h["nv"], h["ne"], h["dv"], h["de"]
        z = z.reshape(nx, ny).T
    return {"z": np.ascontiguousarray(z[::-1]), "nx": nx, "ny": ny, "dx": dx, "dy": dy,
            "x0": h["x0"], "y0": h["y0"], "rot": h["rot"], "label": h["label"]}


def geotransform(g):
    """GDAL geotransform (top-left corner, rows going down), rotation counter-clockwise in degrees."""
    import math
    a = math.radians(g["rot"] or 0.0)
    c, s = math.cos(a), math.sin(a)
    # south-west corner of the south-west cell, then the north-west corner of the grid
    x_sw = g["x0"] - 0.5 * g["dx"] * c + 0.5 * g["dy"] * s
    y_sw = g["y0"] - 0.5 * g["dx"] * s - 0.5 * g["dy"] * c
    H = g["ny"] * g["dy"]
    x_nw, y_nw = x_sw - H * s, y_sw + H * c
    return (x_nw, g["dx"] * c, g["dy"] * s, y_nw, g["dx"] * s, -g["dy"] * c)


def corners(g):
    """The four corners (x, y, 0) - to show where the grid lies when its coordinate system is asked."""
    t = geotransform(g)
    pts = []
    for i, j in ((0, 0), (g["nx"], 0), (g["nx"], g["ny"]), (0, g["ny"])):
        pts.append((t[0] + i * t[1] + j * t[2], t[3] + i * t[4] + j * t[5], 0.0))
    return np.array(pts, dtype=float)


def crs_hint(path):
    """'EPSG:nnnn' from the coordinate system named in the grid's companion files (<grid>.gi / .xml),
    when one is named there in a form recognised here; else None."""
    from .crs import epsg_from_name
    for comp in (path + ".gi", path + ".xml", os.path.splitext(path)[0] + ".gi"):
        if not os.path.isfile(comp):
            continue
        try:
            with open(comp, "rb") as f:
                b = f.read(4 << 20)
        except OSError:
            continue
        code = epsg_from_name(b.decode("latin-1") + " " + b.decode("utf-16le", "ignore"))
        if code:
            return code
    return None


def to_tiff(path, out, crs_wkt=None):
    """Write the grid as a single-band float32 GeoTIFF at `out` (a file, or a /vsimem/ path). Returns out."""
    from osgeo import gdal
    g = read(path)
    drv = gdal.GetDriverByName("GTiff")
    opts = ["COMPRESS=DEFLATE", "PREDICTOR=3", "TILED=YES"] if g["nx"] >= 256 and g["ny"] >= 256 \
        else ["COMPRESS=DEFLATE", "PREDICTOR=3"]
    ds = drv.Create(out, g["nx"], g["ny"], 1, gdal.GDT_Float32, opts)
    if ds is None:
        raise IOError(f"could not create {out}")
    ds.SetGeoTransform(geotransform(g))
    if crs_wkt:
        ds.SetProjection(crs_wkt)
    b = ds.GetRasterBand(1)
    b.SetNoDataValue(NODATA)
    if g["label"]:
        b.SetDescription(g["label"])
    b.WriteArray(g["z"])
    b.ComputeStatistics(False)
    ds.FlushCache()
    ds = None
    return out
