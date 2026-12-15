# -*- coding: utf-8 -*-
"""More elevation sources for Add ▸ Elevation (DEM)… (used by demsources.py).

- The USGS 3DEP best-available image service (exportImage): 1 m where flown, 10 m elsewhere, one seamless layer.
  Coverage is read from a small 64 x 64 request; the DEM is requested in pieces at the cell asked for.
- Natural Resources Canada: the HRDEM mosaic (1 m and 2 m, lidar) found through the CCMEO STAC catalogue, and the
  MRDEM 30 m DTM covering all of Canada - cloud-optimised GeoTIFFs read in place.

Every function here takes a lon/lat box (WGS 84) `ll` = (west, south, east, north)."""
import json
import math
import os
import re

from osgeo import gdal, ogr

USGS_BEST = "https://elevation.nationalmap.gov/arcgis/rest/services/3DEPElevation/ImageServer"
STAC = "https://datacube.services.geo.ca/stac/api/search"
MRDEM_DTM = "https://canelevation-dem.s3.ca-central-1.amazonaws.com/mrdem-30/mrdem-30-dtm.tif"


def _http(url, timeout_s=60, tries=2):
    """(bytes, error) - asked again once when the server is busy (HTTP 5xx) or doesn't answer in time."""
    from .demsources import http_get
    for k in range(tries):
        data, err = http_get(url, timeout_s)
        if not err or not any(t in err for t in ("HTTP 5", "timed out", "status code 5")) or k == tries - 1:
            return data, err
    return data, err


def _json(url, timeout_s=60, what="the service"):
    data, err = _http(url, timeout_s)
    if err:
        raise RuntimeError(f"{what}: {err}")
    try:
        js = json.loads(data.decode("utf8", "ignore"))
    except ValueError:
        raise RuntimeError(f"{what} gave an answer that isn't JSON") from None
    if isinstance(js, dict) and js.get("error"):
        raise RuntimeError(f"{what}: {js['error'].get('message', js['error'])}")
    return js


def _q(s):
    from urllib.parse import quote
    return quote(s, safe="")


def _env(ll):
    return json.dumps({"xmin": ll[0], "ymin": ll[1], "xmax": ll[2], "ymax": ll[3], "spatialReference": {"wkid": 4326}})


def box_m(ll):
    """Width and height of a lon/lat box in metres (roughly)."""
    lat = math.radians((ll[1] + ll[3]) / 2)
    return (ll[2] - ll[0]) * 111320.0 * max(0.05, math.cos(lat)), (ll[3] - ll[1]) * 110574.0


def _box_geom(ll):
    return ogr.CreateGeometryFromWkt(f"POLYGON (({ll[0]} {ll[1]},{ll[2]} {ll[1]},{ll[2]} {ll[3]},{ll[0]} {ll[3]},"
                                     f"{ll[0]} {ll[1]}))")


def _fraction(path_or_ds):
    """Share of a raster's cells that hold a height."""
    import numpy as np
    ds = gdal.Open(path_or_ds) if isinstance(path_or_ds, str) else path_or_ds
    if ds is None:
        return None
    b = ds.GetRasterBand(1)
    a = b.ReadAsArray().astype(float)
    nd = b.GetNoDataValue()
    ok = np.isfinite(a) & (a > -1000.0) & (a < 30000.0)
    if nd is not None:
        ok &= a != nd
    return float(ok.mean()) if a.size else 0.0


# ------------------------------------------------------------------ ArcGIS image services
def _export_url(url, b, w, h, sr=4326):
    return (f"{url}/exportImage?bbox={b[0]:.8f},{b[1]:.8f},{b[2]:.8f},{b[3]:.8f}&bboxSR={sr}&size={w},{h}"
            "&format=tiff&pixelType=F32&noData=-9999&noDataInterpretation=esriNoDataMatchAny"
            "&interpolation=RSP_BilinearInterpolation&f=image")


def _export(url, b, w, h, path, timeout_s=180, rule=None):
    u = _export_url(url, b, w, h) + (("&mosaicRule=" + _q(json.dumps(rule))) if rule else "")
    data, err = _http(u, timeout_s)
    if err or not data.startswith((b"II*", b"MM\x00*", b"II+", b"MM\x00+")):
        txt = data[:300].decode("utf8", "ignore") if data else ""
        m = re.search(r'"message"\s*:\s*"([^"]+)"', txt)
        raise RuntimeError(err or (m.group(1) if m else "no GeoTIFF returned"))
    with open(path, "wb") as f:
        f.write(data)
    return path


def image_coverage(url, ll, folder):
    """Share of the area the service has heights for (a 64 x 64 request); None if it didn't answer."""
    p = os.path.join(folder, "cov.tif")
    try:
        _export(url, ll, 64, 64, p, 25)
    except Exception:
        return None
    return _fraction(p)


def image_pieces(url, ll, cell_m, folder, cancel, progress, max_px=2000, max_cells=60e6, rule=None):
    """The area from an image service at about cell_m metres, in pieces of at most max_px x max_px; their files.
    (Asked in lon/lat; each piece comes back in the service's own coordinate system.)"""
    from .demsources import Cancelled
    wm, hm = box_m(ll)
    cell_m = max(float(cell_m), math.sqrt(wm * hm / max_cells))   # never more than ~60 M cells in all
    nx, ny = max(1, math.ceil(wm / cell_m)), max(1, math.ceil(hm / cell_m))
    cx, cy = math.ceil(nx / max_px), math.ceil(ny / max_px)
    dx, dy = (ll[2] - ll[0]) / cx, (ll[3] - ll[1]) / cy
    files, k, n = [], 0, cx * cy
    for j in range(cy):
        for i in range(cx):
            if cancel():
                raise Cancelled()
            k += 1
            progress(0.6 * k / n, f"Downloading piece {k} of {n}")
            b = (ll[0] + i * dx, ll[1] + j * dy, ll[0] + (i + 1) * dx, ll[1] + (j + 1) * dy)
            w, h = max(1, math.ceil(nx / cx)), max(1, math.ceil(ny / cy))
            files.append(_export(url, b, w, h, os.path.join(folder, f"p{k}.tif"), rule=rule))
    return files


# ------------------------------------------------------------------ USGS 1 m coverage (fast)
def usgs_1m_ids(ll):
    """Catalogue ids of the 3DEP 1 m rasters over the area (the image service's own list - seconds)."""
    js = _json(f"{USGS_BEST}/query?geometry={_q(_env(ll))}&geometryType=esriGeometryEnvelope&inSR=4326"
               "&spatialRel=esriSpatialRelIntersects&where=" + _q("LowPS <= 1.5 AND Category = 1") +
               "&outFields=OBJECTID&returnGeometry=false&f=json", 40, "USGS 3DEP")
    return [f["attributes"]["OBJECTID"] for f in js.get("features") or []]


def usgs_1m_pieces(ll, cell_m, folder, cancel, progress):
    """The area's 3DEP 1 m heights from the image service, only its 1 m rasters (no gaps filled by 10 m)."""
    ids = usgs_1m_ids(ll)
    if not ids:
        raise RuntimeError("USGS 3DEP has no 1 m DEM over this area")
    return image_pieces(USGS_BEST, ll, max(1.0, cell_m), folder, cancel, progress,
                        rule={"mosaicMethod": "esriMosaicLockRaster", "lockRasterIds": ids})


def usgs_1m_coverage(ll, folder=None):
    """Share of the area with 3DEP 1 m heights: the 1 m rasters in the 3DEP image service's catalogue, drawn alone
    at 64 x 64 (their footprints are whole project tiles, often half empty). Remembered per area."""
    import tempfile
    key = tuple(round(v, 6) for v in ll)
    memo = usgs_1m_coverage.__dict__.setdefault("memo", {})
    if key in memo:
        return memo[key]
    ids = usgs_1m_ids(ll)
    if not ids:
        memo[key] = 0.0
        return 0.0
    rule = json.dumps({"mosaicMethod": "esriMosaicLockRaster", "lockRasterIds": ids})
    p = os.path.join(folder or tempfile.mkdtemp(prefix="qgeo_dem_"), "cov1m.tif")
    data, err = _http(_export_url(USGS_BEST, ll, 64, 64) + "&mosaicRule=" + _q(rule), 40)
    if err or not data.startswith((b"II*", b"MM\x00*")):
        raise RuntimeError(f"USGS 3DEP: {err or 'no GeoTIFF returned'}")
    with open(p, "wb") as f:
        f.write(data)
    memo[key] = _fraction(p) or 0.0
    return memo[key]


def _cover(features, ll):
    """Share of the lon/lat box covered by the union of ArcGIS JSON polygons (in lon/lat)."""
    box = _box_geom(ll)
    u = None
    for f in features:
        rings = (f.get("geometry") or {}).get("rings") or []
        if not rings:
            continue
        g = ogr.Geometry(ogr.wkbPolygon)
        for r in rings:
            ring = ogr.Geometry(ogr.wkbLinearRing)
            for x, y in r:
                ring.AddPoint_2D(x, y)
            g.AddGeometry(ring)
        g = g.Buffer(0)
        if g is None or g.IsEmpty():
            continue
        g = g.Intersection(box)
        u = g if u is None else u.Union(g)
    return 0.0 if u is None or box.GetArea() <= 0 else min(1.0, u.GetArea() / box.GetArea())


# ------------------------------------------------------------------ Canada (NRCan)
def stac_items(ll, collection):
    js = _json(f"{STAC}?collections={collection}&bbox={ll[0]:.6f},{ll[1]:.6f},{ll[2]:.6f},{ll[3]:.6f}&limit=50",
               40, "NRCan STAC")
    out = []
    for it in js.get("features") or []:
        a = (it.get("assets") or {}).get("dtm") or {}
        if a.get("href"):
            out.append("/vsicurl/" + a["href"])
    return out


def cog_coverage(files, ll):
    """Share of the area the cloud GeoTIFFs hold heights for (read at 64 x 64 from their overviews)."""
    if not files:
        return 0.0
    from .demsources import gdal_network
    gdal_network()
    ds = gdal.Warp("", files, options=gdal.WarpOptions(
        format="MEM", dstSRS="EPSG:4326", outputBounds=ll, width=64, height=64, resampleAlg="near",
        dstNodata=-9999.0, outputType=gdal.GDT_Float32))
    return _fraction(ds) if ds is not None else None
