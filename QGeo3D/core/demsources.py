# -*- coding: utf-8 -*-
"""Elevation (DEM) for a project area from public sources (Add ▸ Elevation (DEM)…).

Phase 1 sources
- Copernicus GLO-30 / GLO-90 (global, surface model): cloud-optimised GeoTIFF tiles on AWS open data, read in
  place (only the parts needed) - no login.
- SRTM 1 arc-second (~30 m): the 1° .hgt tiles of the AWS open-data terrain tiles (no key).
- Geoscience Australia: the national 5 m DEM compiled from lidar (where flown) - WCS 1.0.0 GetCoverage, requested
  in pieces. (GA's SRTM 1 Second DEM / DEM-H services didn't answer GetCoverage when this was written, Dec 2026:
  left out until they do.)
- USGS 3DEP: 1 m (where flown) and 1/3 arc-second (~10 m) DEMs - tiles listed by The National Map API
  (cloud-optimised GeoTIFFs, read in place).

Every source is clipped to the area and warped to the project CRS (one GeoTIFF). Heights stay in the source's
vertical datum unless the local height datum is asked for (AHD, NAVD88, CGVD2013, NZVD2016, ODN, ...: from
EGM2008 / EGM96 through the ellipsoid; the geoid grids come from the PROJ data network when they aren't
installed).

Network: plain HTTP goes through QGIS (its proxy settings); GDAL's own reads (/vsicurl/) are given the same proxy.
"""
import json
import math
import os
import tempfile

from osgeo import gdal, ogr, osr

# vertical CRS (EPSG) of each source's heights
EGM2008, EGM96, AHD, NAVD88 = 3855, 5773, 5711, 5703
CGVD2013, NZVD2016, ODN, MALIN, NAP, JGD2011V = 6647, 7839, 5701, 5731, 5709, 6695
VNAMES = {EGM2008: "EGM2008", EGM96: "EGM96", AHD: "AHD", NAVD88: "NAVD88", CGVD2013: "CGVD2013",
          NZVD2016: "NZVD2016", ODN: "ODN (Newlyn)", MALIN: "Malin Head", NAP: "NAP", JGD2011V: "JGD2011 height"}
VSHORT = {AHD: "AHD", NAVD88: "NAVD88", CGVD2013: "CGVD2013", NZVD2016: "NZVD2016", ODN: "ODN", MALIN: "MalinHead",
          NAP: "NAP", JGD2011V: "JGD2011"}

# the national (mean-sea-level) height datum of a country, by ISO code: (vertical EPSG, geoid model)
LOCAL_DATUMS = {
    "AU": (AHD, "AUSGeoid2020"),
    "US": (NAVD88, "GEOID18"),
    "CA": (CGVD2013, "CGG2013"),
    "NZ": (NZVD2016, "NZGeoid2016"),
    "GB": (ODN, "OSGM15"),
    "IE": (MALIN, "OSGM15"),
    "NL": (NAP, "NLGEO2018"),
    "JP": (JGD2011V, "GSIGEO / JPGEO"),
}
# each local datum's own geodetic frame: (geographic 3D, geographic 2D) EPSG - its geoid model is defined there
LOCAL_FRAME = {AHD: (7843, 7844), NAVD88: (6319, 6318), CGVD2013: (4955, 4617), NZVD2016: (4959, 4167),
               ODN: (4937, 4258), MALIN: (4937, 4258), NAP: (4937, 4258), JGD2011V: (6667, 6668)}
EPOCH = 2020.0                                     # for the ITRF2014 -> national frame step (cm-level either way)
# rough lon/lat boxes, used only when QGIS's own world map can't be read
_COUNTRY_BOXES = [("AU", (112.0, -44.5, 154.5, -9.0)), ("NZ", (165.0, -48.0, 179.9, -33.0)),
                  ("US", (-125.0, 24.0, -66.0, 49.0)), ("US", (-170.0, 51.0, -141.0, 72.0)),
                  ("CA", (-141.0, 49.0, -52.0, 84.0)), ("GB", (-8.7, 49.8, 1.8, 60.9)),
                  ("IE", (-10.7, 51.3, -5.9, 55.5)), ("NL", (3.2, 50.7, 7.3, 53.6)), ("JP", (122.0, 24.0, 146.0, 46.0))]

AUSTRALIA = (112.0, -44.5, 154.5, -9.0)            # lon/lat box: Australian sources and the AHD question
USA = (-180.0, 17.0, -64.0, 72.0)

GA_WCS = "https://services.ga.gov.au/gis/services/{svc}/MapServer/WCSServer"
COP_URL = {30: "https://copernicus-dem-30m.s3.amazonaws.com", 90: "https://copernicus-dem-90m.s3.amazonaws.com"}
TNM_API = "https://tnmaccess.nationalmap.gov/api/v1/products"
TNM_DATASET = {1: "Digital Elevation Model (DEM) 1 meter", 10: "National Elevation Dataset (NED) 1/3 arc-second"}


class Source:
    def __init__(self, key, name, cell, surface, vdatum, region, note=""):
        self.key, self.name, self.cell, self.surface, self.vdatum = key, name, cell, surface, vdatum
        self.region, self.note = region, note

    def __repr__(self):
        return f"Source({self.key})"


SOURCES = [
    Source("usgs1", "USGS 3DEP 1 m lidar DEM", 1.0, "bare earth (lidar)", NAVD88, USA,
           "Where flown. 10 x 10 km tiles."),
    Source("ga5", "Geoscience Australia 5 m DEM from lidar", 5.0, "bare earth (lidar)", AHD, AUSTRALIA,
           "Where flown - compiled from 1 m lidar surveys."),
    Source("usgs10", "USGS 3DEP 1/3 arc-second (~10 m) DEM", 10.0, "bare earth", NAVD88, USA, ""),
    Source("cop30", "Copernicus GLO-30", 30.0, "surface (includes trees and buildings)", EGM2008, None,
           "Worldwide."),
    Source("srtm", "SRTM 1 arc-second", 30.0, "surface (radar - includes trees)", EGM96, (-180.0, -56.0, 180.0, 60.0),
           "Worldwide between 60°N and 56°S."),
    Source("cop90", "Copernicus GLO-90", 90.0, "surface (includes trees and buildings)", EGM2008, None,
           "Worldwide; where a 30 m tile isn't released."),
]
BY_KEY = {s.key: s for s in SOURCES}
GA_SVC = {"ga5": "DEM_LiDAR_5m_2025"}
GA_RES = {"ga5": 5.5063478185957097e-05}
SRTM_URL = "https://elevation-tiles-prod.s3.amazonaws.com/skadi"


class Cancelled(Exception):
    pass


# ------------------------------------------------------------------ network (through QGIS)
def http_get(url, timeout_s=60):
    """(bytes, error text or None) - through QGIS's network manager, so its proxy settings apply."""
    from qgis.core import QgsNetworkAccessManager
    from qgis.PyQt.QtCore import QUrl
    from qgis.PyQt.QtNetwork import QNetworkRequest
    req = QNetworkRequest(QUrl(url))
    with _suppress():
        req.setTransferTimeout(int(timeout_s * 1000))
    r = QgsNetworkAccessManager.instance().blockingGet(req)
    err = r.error()
    data = bytes(r.content())
    code = r.attribute(QNetworkRequest.Attribute.HttpStatusCodeAttribute)
    if (hasattr(err, "value") and err.value != 0) or (not hasattr(err, "value") and err):
        return data, f"{r.errorString() or err} (HTTP {code})"
    return data, None


class _suppress:
    def __enter__(self):
        return self

    def __exit__(self, *a):
        return True


def gdal_network():
    """GDAL's own HTTP reads (/vsicurl/) use QGIS's proxy; PROJ may fetch geoid grids."""
    try:
        from qgis.PyQt.QtCore import QSettings
        s = QSettings()
        if str(s.value("proxy/proxyEnabled", "false")).lower() == "true":
            host, port = s.value("proxy/proxyHost", ""), s.value("proxy/proxyPort", "")
            if host:
                gdal.SetConfigOption("GDAL_HTTP_PROXY", f"{host}:{port}" if port else host)
                user, pw = s.value("proxy/proxyUser", ""), s.value("proxy/proxyPassword", "")
                if user:
                    gdal.SetConfigOption("GDAL_HTTP_PROXYUSERPWD", f"{user}:{pw}")
    except Exception:  # nosec B110 - no proxy settings: direct
        pass
    gdal.SetConfigOption("GDAL_DISABLE_READDIR_ON_OPEN", "EMPTY_DIR")
    gdal.SetConfigOption("CPL_VSIL_CURL_ALLOWED_EXTENSIONS", ".tif,.TIF,.tiff,.gz")
    gdal.SetConfigOption("GDAL_HTTP_MULTIRANGE", "YES")
    gdal.SetConfigOption("GDAL_HTTP_MERGE_CONSECUTIVE_RANGES", "YES")
    gdal.SetConfigOption("VSI_CACHE", "TRUE")
    try:
        osr.SetPROJEnableNetwork(True)
    except Exception:  # nosec B110 - older GDAL: the environment variable
        os.environ.setdefault("PROJ_NETWORK", "ON")


# ------------------------------------------------------------------ area
def lonlat_box(xmin, ymin, xmax, ymax, wkt):
    """The area (in a CRS) as a lon/lat box (WGS 84), densified edges."""
    src = osr.SpatialReference()
    src.ImportFromWkt(wkt)
    dst = osr.SpatialReference()
    dst.ImportFromEPSG(4326)
    for s in (src, dst):
        s.SetAxisMappingStrategy(osr.OAMS_TRADITIONAL_GIS_ORDER)
    ct = osr.CoordinateTransformation(src, dst)
    pts = []
    for i in range(11):
        f = i / 10.0
        for x, y in ((xmin + f * (xmax - xmin), ymin), (xmin + f * (xmax - xmin), ymax),
                     (xmin, ymin + f * (ymax - ymin)), (xmax, ymin + f * (ymax - ymin))):
            p = ct.TransformPoint(x, y)
            pts.append(p[:2])
    xs, ys = [p[0] for p in pts], [p[1] for p in pts]
    return min(xs), min(ys), max(xs), max(ys)


def _inside(ll, region):
    if region is None:
        return True
    return not (ll[2] < region[0] or ll[0] > region[2] or ll[3] < region[1] or ll[1] > region[3])


def in_australia(ll):
    return _inside(ll, AUSTRALIA) and _inside(ll, (112.0, -44.5, 154.5, -9.0))


# ------------------------------------------------------------------ availability
def _cop_tiles(ll, res):
    """Copernicus tile URLs over a lon/lat box (1° tiles named by their south-west corner)."""
    out = []
    code = "10" if res == 30 else "30"
    for lat in range(math.floor(ll[1]), math.floor(ll[3] - 1e-9) + 1):
        for lon in range(math.floor(ll[0]), math.floor(ll[2] - 1e-9) + 1):
            ns = f"{'N' if lat >= 0 else 'S'}{abs(lat):02d}_00"
            ew = f"{'E' if lon >= 0 else 'W'}{abs(lon):03d}_00"
            name = f"Copernicus_DSM_COG_{code}_{ns}_{ew}_DEM"
            out.append(f"{COP_URL[res]}/{name}/{name}.tif")
    return out


def _srtm_tiles(ll):
    out = []
    for lat in range(math.floor(ll[1]), math.floor(ll[3] - 1e-9) + 1):
        for lon in range(math.floor(ll[0]), math.floor(ll[2] - 1e-9) + 1):
            ns = f"{'N' if lat >= 0 else 'S'}{abs(lat):02d}"
            name = f"{ns}{'E' if lon >= 0 else 'W'}{abs(lon):03d}"
            out.append(f"{SRTM_URL}/{ns}/{name}.hgt.gz")
    return out


def _exists(url):
    """A file on the web exists (a HEAD request through GDAL)."""
    gdal_network()
    try:
        return gdal.VSIStatL("/vsicurl/" + url) is not None
    except Exception:
        return False


def _cop_available(urls):
    """The tiles that exist (sea and unreleased tiles don't): the tile list is read once per session."""
    if not urls:
        return []
    res = 30 if "-30m" in urls[0] else 90
    cache = _cop_available.__dict__.setdefault("lists", {})
    if res not in cache:
        data, err = http_get(f"{COP_URL[res]}/tileList.txt", 90)
        cache[res] = None if err else set(data.decode("utf8", "ignore").split())
    names = cache[res]
    if names is None:                                # list not reachable: try them all
        return urls
    return [u for u in urls if u.rsplit("/", 2)[-2] in names]


def _tnm_items(ll, cell):
    q = (f"{TNM_API}?datasets={_q(TNM_DATASET[cell])}&bbox={ll[0]:.6f},{ll[1]:.6f},{ll[2]:.6f},{ll[3]:.6f}"
         "&prodFormats=GeoTIFF&outputFormat=JSON&max=200")
    data, err = http_get(q, 60)
    if err:
        raise RuntimeError(f"The National Map: {err}")
    try:
        items = json.loads(data.decode("utf8", "ignore")).get("items") or []
    except ValueError:
        raise RuntimeError("The National Map gave an answer that isn't JSON") from None
    out = []
    for it in items:
        u = it.get("downloadURL") or ""
        if u.lower().endswith((".tif", ".tiff")):
            out.append((it.get("title") or os.path.basename(u), u, it.get("publicationDate") or ""))
    if cell == 10:                                   # 1/3 arc-second: current tiles only (no historical copies)
        cur = [o for o in out if "/current/" in o[1]]
        out = cur or out
    return out


def _q(s):
    from urllib.parse import quote
    return quote(s, safe="")


def availability(ll):
    """[(Source, available: True/False/None (unknown), detail text)] for a lon/lat box, best first."""
    rows = []
    for s in SOURCES:
        if not _inside(ll, s.region):
            continue
        try:
            if s.key in ("cop30", "cop90"):
                tiles = _cop_available(_cop_tiles(ll, 30 if s.key == "cop30" else 90))
                rows.append((s, bool(tiles), f"{len(tiles)} tile(s)" if tiles else "no tile here (sea, or not released)"))
            elif s.key == "srtm":
                tiles = [u for u in _srtm_tiles(ll) if _exists(u)]
                rows.append((s, bool(tiles), f"{len(tiles)} tile(s)" if tiles else "no tile here"))
            elif s.key in ("usgs1", "usgs10"):
                items = _tnm_items(ll, 1 if s.key == "usgs1" else 10)
                rows.append((s, bool(items), f"{len(items)} tile(s)" if items else "not flown here"))
            elif s.key in GA_SVC:
                frac = _ga_coverage(s.key, ll)
                if frac is None:
                    rows.append((s, None, "coverage not checked (service didn't answer)"))
                else:
                    rows.append((s, frac > 0.02, f"{frac:.0%} of the area" if frac > 0.02 else "not flown here"))
        except Exception as e:
            rows.append((s, None, f"couldn't check: {e}"))
    return rows


def recommended(rows):
    """The finest source that covers the area (bare earth before surface at the same cell)."""
    ok = [r for r in rows if r[1]]
    return ok[0][0] if ok else None


# ------------------------------------------------------------------ Geoscience Australia WCS
def _ga_url(key, b, w, h):
    return (GA_WCS.format(svc=GA_SVC[key]) + "?service=WCS&version=1.0.0&request=GetCoverage&coverage=1"
            f"&CRS=EPSG:4283&BBOX={b[0]:.7f},{b[1]:.7f},{b[2]:.7f},{b[3]:.7f}&WIDTH={w}&HEIGHT={h}&FORMAT=GeoTIFF")


def _ga_piece(key, b, w, h, path):
    data, err = http_get(_ga_url(key, b, w, h), 120)
    if err or not data.startswith((b"II*", b"MM\x00*", b"II+", b"MM\x00+")):
        txt = data[:200].decode("utf8", "ignore") if data else ""
        raise RuntimeError(f"Geoscience Australia ({GA_SVC[key]}): {err or 'no GeoTIFF returned'} {txt[:80]}".strip())
    with open(path, "wb") as f:
        f.write(data)
    return path


def _valid_fraction(path):
    import numpy as np
    ds = gdal.Open(path)
    b = ds.GetRasterBand(1)
    a = b.ReadAsArray().astype(float)
    nd = b.GetNoDataValue()
    ok = np.isfinite(a) & (a > -1e30)
    if nd is not None:
        ok &= a != nd
    ok &= a != 0.0                                   # the 5 m service answers 0 where it has no data
    return float(ok.mean()) if a.size else 0.0


def _ga_coverage(key, ll):
    """Fraction of the area the service has data for, from a coarse request; None if it didn't answer."""
    tmp = os.path.join(tempfile.mkdtemp(prefix="qgeo_dem_"), "cov.tif")
    try:
        _ga_piece(key, ll, 64, 64, tmp)
        return _valid_fraction(tmp)
    except Exception:
        return None


def _ga_pieces(key, ll, cancel, progress, folder, max_px=2000):
    """The area at the service's own cell, in pieces of at most max_px x max_px; their files."""
    res = GA_RES[key]
    nx, ny = max(1, math.ceil((ll[2] - ll[0]) / res)), max(1, math.ceil((ll[3] - ll[1]) / res))
    cx, cy = math.ceil(nx / max_px), math.ceil(ny / max_px)
    files, k, n = [], 0, cx * cy
    for j in range(cy):
        for i in range(cx):
            if cancel():
                raise Cancelled()
            x0 = ll[0] + i * max_px * res
            x1 = min(ll[2], x0 + max_px * res)
            y1 = ll[3] - j * max_px * res
            y0 = max(ll[1], y1 - max_px * res)
            w, h = max(1, round((x1 - x0) / res)), max(1, round((y1 - y0) / res))
            k += 1
            progress(0.6 * k / n, f"Downloading piece {k} of {n}")
            files.append(_ga_piece(key, (x0, y0, x1, y1), w, h, os.path.join(folder, f"p{k}.tif")))
    return files


# ------------------------------------------------------------------ build
def estimate_mb(area_w, area_h, cell):
    return (area_w / cell) * (area_h / cell) * 4 / 1e6


def source_files(key, ll, cancel=lambda: False, progress=lambda f, t: None, folder=None):
    """GDAL paths of the source data over the area (in place for cloud GeoTIFFs, downloaded for GA)."""
    gdal_network()
    if key in ("cop30", "cop90"):
        tiles = _cop_available(_cop_tiles(ll, 30 if key == "cop30" else 90))
        if not tiles:
            raise RuntimeError("Copernicus has no tile over this area (sea, or not released)")
        return ["/vsicurl/" + u for u in tiles]
    if key == "srtm":
        tiles = [u for u in _srtm_tiles(ll) if _exists(u)]
        if not tiles:
            raise RuntimeError("SRTM has no tile over this area")
        for k, u in enumerate(tiles, 1):              # whole compressed tiles (~10-25 MB each)
            if cancel():
                raise Cancelled()
            progress(0.6 * k / (len(tiles) + 1), f"Reading SRTM tile {k} of {len(tiles)}")
        return ["/vsigzip//vsicurl/" + u for u in tiles]
    if key in ("usgs1", "usgs10"):
        items = _tnm_items(ll, 1 if key == "usgs1" else 10)
        if not items:
            raise RuntimeError("USGS 3DEP has no tile of this kind over this area")
        return ["/vsicurl/" + u for _t, u, _d in items]
    if key in GA_SVC:
        return _ga_pieces(key, ll, cancel, progress, folder or tempfile.mkdtemp(prefix="qgeo_dem_"))
    raise KeyError(key)


_WORLD = None


def country_at(lon, lat):
    """ISO 3166 alpha-2 code of the country at lon/lat (QGIS's own world map), or None."""
    global _WORLD
    try:
        if _WORLD is None:
            from qgis.core import QgsApplication
            _WORLD = []
            path = os.path.join(QgsApplication.pkgDataPath(), "resources", "data", "world_map.gpkg")
            ds = ogr.Open(path) if os.path.exists(path) else None
            if ds is not None:
                lyr = ds.GetLayerByName("countries") or ds.GetLayer(0)
                names = [lyr.GetLayerDefn().GetFieldDefn(i).GetName() for i in range(lyr.GetLayerDefn().GetFieldCount())]
                fld = next((n for n in names if n.upper() in ("ISO_A2", "ISO_A2_EH", "ISO2", "ISO_3166_1")), None)
                for f in lyr if fld else []:
                    g = f.GetGeometryRef()
                    if g is not None:
                        _WORLD.append((str(f.GetField(fld) or "").upper(), g.Clone()))
        if _WORLD:
            pt = ogr.CreateGeometryFromWkt(f"POINT ({lon} {lat})")
            for code, g in _WORLD:
                if g.Contains(pt):
                    return code
            return None
    except Exception:  # nosec B110 - no area answer: fall back to the country boxes
        pass
    for code, b in _COUNTRY_BOXES:
        if b[0] <= lon <= b[2] and b[1] <= lat <= b[3]:
            return code
    return None


def local_datum(lon, lat):
    """(vertical EPSG, geoid model name) of the national height datum where lon/lat is, or None."""
    return LOCAL_DATUMS.get(country_at(lon, lat) or "")


def vertical_wkt(horizontal_wkt, vepsg):
    """A compound CRS: the horizontal one + a vertical datum (EPSG code)."""
    h = osr.SpatialReference()
    h.ImportFromWkt(horizontal_wkt)
    v = osr.SpatialReference()
    v.ImportFromEPSG(int(vepsg))
    c = osr.SpatialReference()
    c.SetCompoundCS(f"{h.GetName()} + {v.GetName()}", h, v)
    return c.ExportToWkt()


def _srs(code):
    r = osr.SpatialReference()
    r.SetFromUserInput(code)
    r.SetAxisMappingStrategy(osr.OAMS_TRADITIONAL_GIS_ORDER)
    return r


def height_shift(from_v, to_v):
    """A function (lon, lat) -> metres to add to a height in from_v (a global geoid: EGM2008 / EGM96, on WGS 84)
    to get it in to_v (a national datum), done step by step so no frame difference is skipped:
    global geoid -> WGS 84 ellipsoid (taken as ITRF2014) -> the national frame (Helmert, at EPOCH) -> the national
    geoid. Raises RuntimeError when a geoid grid can't be found or fetched."""
    gdal_network()
    geo3d, geo2d = LOCAL_FRAME[to_v]
    t1 = osr.CoordinateTransformation(_srs(f"EPSG:4326+{from_v}"), _srs("EPSG:4979"))
    t2 = osr.CoordinateTransformation(_srs("EPSG:7912"), _srs(f"EPSG:{geo3d}"))
    t3 = osr.CoordinateTransformation(_srs(f"EPSG:{geo3d}"), _srs(f"EPSG:{geo2d}+{to_v}"))

    def f(lon, lat):
        h = t1.TransformPoint(lon, lat, 100.0)[2]
        if not math.isfinite(h) or abs(h - 100.0) < 1e-9:
            raise RuntimeError(f"the {VNAMES.get(from_v, from_v)} geoid grid couldn't be found or fetched")
        x, y, h2 = t2.TransformPoint(lon, lat, h, EPOCH)[:3]
        H = t3.TransformPoint(x, y, h2)[2]
        if not math.isfinite(H) or abs(H - h2) < 1e-9:
            raise RuntimeError(f"the {VNAMES.get(to_v, to_v)} geoid grid couldn't be found or fetched")
        return H - 100.0
    return f


def datum_ready(lon, lat, from_v, to_v, area_wkt=None):
    """(True, shift in m) when heights can be moved from from_v to to_v here (the grids found or fetched), else
    (False, reason)."""
    try:
        return True, height_shift(from_v, to_v)(lon, lat)
    except Exception as e:
        return False, str(e)


def _apply_shift(path, from_v, to_v, progress=lambda f, t: None):
    """Add the from_v -> to_v height shift to the DEM at `path` (in place): worked out on a coarse grid (it changes
    slowly - the difference of two geoids) and interpolated to every cell."""
    shift = height_shift(from_v, to_v)
    ds = gdal.Open(path, gdal.GA_Update)
    gt, nx, ny = ds.GetGeoTransform(), ds.RasterXSize, ds.RasterYSize
    wkt = ds.GetProjection()
    to_ll = osr.CoordinateTransformation(_srs(wkt) if wkt else _srs("EPSG:4326"), _srs("EPSG:4326"))
    w, h = nx * gt[1], ny * -gt[5]
    sx = max(2, min(60, int(w / 500) + 2))           # about every 500 m, at most 60 x 60 points
    sy = max(2, min(60, int(h / 500) + 2))
    g = gdal.GetDriverByName("MEM").Create("", sx, sy, 1, gdal.GDT_Float64)
    dx, dy = w / (sx - 1), h / (sy - 1)
    g.SetGeoTransform((gt[0] - dx / 2, dx, 0, gt[3] + dy / 2, 0, -dy))   # point i at the centre of coarse cell i
    g.SetProjection(wkt)
    rows = []
    for j in range(sy):
        row = []
        for i in range(sx):
            lon, lat = to_ll.TransformPoint(gt[0] + i * dx, gt[3] - j * dy, 0.0)[:2]
            row.append(shift(lon, lat))
        rows.append(row)
        progress(j / sy, "Converting the heights")
    import numpy as np
    g.GetRasterBand(1).WriteArray(np.array(rows, dtype="float64"))
    fine = gdal.Warp("", g, format="MEM", width=nx, height=ny, outputBounds=(gt[0], gt[3] + ny * gt[5],
                     gt[0] + nx * gt[1], gt[3]), resampleAlg="bilinear", outputType=gdal.GDT_Float32)
    b = ds.GetRasterBand(1)
    nd = b.GetNoDataValue()
    fb = fine.GetRasterBand(1)
    step = 1024
    for y0 in range(0, ny, step):
        hh = min(step, ny - y0)
        a = b.ReadAsArray(0, y0, nx, hh)
        d = fb.ReadAsArray(0, y0, nx, hh)
        m = a != nd if nd is not None else np.ones(a.shape, bool)
        a[m] = a[m] + d[m]
        b.WriteArray(a, 0, y0)
    b.FlushCache()
    ds = None
    return float(np.mean(rows))


def ahd_ready(lon, lat, from_v):
    """(True, shift in m) when heights can be moved from a geoid datum to AHD here, else (False, reason)."""
    from_ll = osr.SpatialReference()
    from_ll.ImportFromEPSG(7844)
    return datum_ready(lon, lat, from_v, AHD, from_ll.ExportToWkt())


def _clip(path, shape_wkt, shape_srs_wkt):
    """Cells of the GeoTIFF at `path` outside the polygon(s) `shape_wkt` (in shape_srs_wkt) set to no data."""
    ds = gdal.Open(path, gdal.GA_Update)
    if ds is None:
        return
    r_srs = osr.SpatialReference()
    r_srs.ImportFromWkt(ds.GetProjection())
    s_srs = osr.SpatialReference()
    s_srs.ImportFromWkt(shape_srs_wkt)
    for sr in (r_srs, s_srs):
        sr.SetAxisMappingStrategy(osr.OAMS_TRADITIONAL_GIS_ORDER)
    g = ogr.CreateGeometryFromWkt(shape_wkt)
    if not r_srs.IsSame(s_srs):
        g.Transform(osr.CoordinateTransformation(s_srs, r_srs))
    mem = ogr.GetDriverByName("Memory").CreateDataSource("clip")
    lyr = mem.CreateLayer("clip", r_srs, ogr.wkbUnknown)
    f = ogr.Feature(lyr.GetLayerDefn())
    f.SetGeometry(g)
    lyr.CreateFeature(f)
    b = ds.GetRasterBand(1)
    nd = b.GetNoDataValue()
    if nd is None:
        nd = -9999.0 if b.DataType in (gdal.GDT_Float32, gdal.GDT_Float64) else -32768
        b.SetNoDataValue(nd)
    gt = ds.GetGeoTransform()
    nx, ny = ds.RasterXSize, ds.RasterYSize
    step = 1024                                       # in blocks of rows: the mask burnt, the cells outside cleared
    for y0 in range(0, ny, step):
        h = min(step, ny - y0)
        m = gdal.GetDriverByName("MEM").Create("", nx, h, 1, gdal.GDT_Byte)
        m.SetGeoTransform((gt[0] + y0 * gt[2], gt[1], gt[2], gt[3] + y0 * gt[5], gt[4], gt[5]))
        m.SetProjection(ds.GetProjection())
        gdal.RasterizeLayer(m, [1], lyr, burn_values=[1])
        inside = m.GetRasterBand(1).ReadAsArray() == 1
        m = None
        a = b.ReadAsArray(0, y0, nx, h)
        a[~inside] = nd
        b.WriteArray(a, 0, y0)
    b.FlushCache()
    b = None
    ds.FlushCache()
    ds = None


def build(key, area, area_wkt, out_path, cell=None, ahd=False, keep_original=None, cancel=lambda: False,
          progress=lambda f, t: None, shape_wkt=None, vdatum_to=None):
    """The DEM of `area` (xmin, ymin, xmax, ymax in area_wkt) from source `key`, warped to area_wkt at `cell`,
    written to out_path (GeoTIFF). ahd: heights converted to AHD. keep_original: also a copy in the source's
    own CRS there. vdatum_to: heights converted to that vertical datum (EPSG) instead. shape_wkt: a polygon (in area_wkt) - cells outside it become no data, in both files.
    Returns {path, original, cell, vdatum, source}."""
    src = BY_KEY[key]
    ll = lonlat_box(*area, area_wkt)
    pad = 0.002                                      # a little around, so the warp has data to the edges
    ll = (ll[0] - pad, ll[1] - pad, ll[2] + pad, ll[3] + pad)
    work = tempfile.mkdtemp(prefix="qgeo_dem_")
    progress(0.02, "Finding the data")
    files = source_files(key, ll, cancel, progress, work)
    if cancel():
        raise Cancelled()
    vrt = os.path.join(work, "src.vrt")
    v = gdal.BuildVRT(vrt, files, resampleAlg="bilinear")
    if v is None:
        raise RuntimeError("the source tiles couldn't be combined: " + (gdal.GetLastErrorMsg() or "unknown"))
    v = None                                         # (written on close)
    cell = float(cell or src.cell)
    vds = gdal.Open(vrt)
    src_wkt = vds.GetProjection()
    nd = vds.GetRasterBand(1).GetNoDataValue()
    vds = None
    vto = src.vdatum
    s_srs, t_srs = src_wkt, area_wkt
    to_v = vdatum_to or (AHD if ahd else None)
    conv = bool(to_v) and src.vdatum != to_v          # (the heights: shifted after the warp, _apply_shift)

    def cb(f, _m, _d):
        progress(0.6 + 0.38 * f, "Clipping and reprojecting")
        return 0 if cancel() else 1
    opts = gdal.WarpOptions(srcSRS=s_srs, dstSRS=t_srs, outputBounds=area, xRes=cell, yRes=cell,
                            targetAlignedPixels=True, resampleAlg="bilinear", dstNodata=-9999.0,
                            srcNodata=nd if nd is not None else (0.0 if key == "ga5" else None),
                            outputType=gdal.GDT_Float32, multithread=True, callback=cb,
                            creationOptions=["COMPRESS=DEFLATE", "PREDICTOR=3", "TILED=YES", "BIGTIFF=IF_SAFER"],
                            warpOptions=["NUM_THREADS=ALL_CPUS"],
                            transformerOptions=[])
    ds = gdal.Warp(out_path, vrt, options=opts)
    if ds is None:
        if cancel():
            raise Cancelled()
        raise RuntimeError(gdal.GetLastErrorMsg() or "the DEM could not be written")
    b = ds.GetRasterBand(1)
    b.SetDescription("Elevation")
    b.SetUnitType("m")
    ds.SetMetadata({"QGEO3D_SOURCE": src.name, "QGEO3D_SURFACE": src.surface,
                    "QGEO3D_VERTICAL_DATUM": VNAMES.get(vto, str(vto)), "QGEO3D_CELL_M": f"{cell:g}"})
    ds.FlushCache()
    ds = None
    if conv:
        _apply_shift(out_path, src.vdatum, to_v, lambda f, t: progress(0.9 + 0.08 * f, t))
        vto = to_v
        d2 = gdal.Open(out_path, gdal.GA_Update)
        d2.SetMetadataItem("QGEO3D_VERTICAL_DATUM", VNAMES.get(vto, str(vto)))
        d2 = None
    upm = _metres_per_unit(area_wkt)
    if abs(upm - 1.0) > 1e-9:                     # a feet CRS (State Plane ft, US survey ft): heights in its unit too
        progress(0.975, "Heights to feet")
        _scale_heights(out_path, 1.0 / upm)
    if shape_wkt:
        progress(0.98, "Clipping to the shape")
        _clip(out_path, shape_wkt, area_wkt)
    orig = None
    if keep_original:
        progress(0.985, "Keeping the original")
        o = gdal.Warp(keep_original, vrt, options=gdal.WarpOptions(       # clipped, in the source's own CRS
            outputBounds=area, outputBoundsSRS=area_wkt, resampleAlg="near",
            creationOptions=["COMPRESS=DEFLATE", "TILED=YES", "BIGTIFF=IF_SAFER"]))
        if o is not None:
            o = None
            orig = keep_original
            if shape_wkt:
                _clip(orig, shape_wkt, area_wkt)
    progress(1.0, "Done")
    return {"path": out_path, "original": orig, "cell": cell, "vdatum": VNAMES.get(vto, str(vto)), "source": src.name,
            "unit": "ft" if abs(upm - 1.0) > 1e-9 else "m"}


def _metres_per_unit(wkt):
    """Metres in one linear unit of a projected CRS (1 for metres, geographic or unknown)."""
    try:
        sr = osr.SpatialReference()
        sr.ImportFromWkt(wkt)
        if not sr.IsProjected():
            return 1.0
        f = float(sr.GetLinearUnits())
        return f if f > 0 else 1.0
    except Exception:
        return 1.0


def _scale_heights(path, k):
    """Every height of the GeoTIFF at `path` times k (no-data cells kept), unit noted in its metadata."""
    import numpy as np
    ds = gdal.Open(path, gdal.GA_Update)
    b = ds.GetRasterBand(1)
    nd = b.GetNoDataValue()
    nx, ny = ds.RasterXSize, ds.RasterYSize
    for y0 in range(0, ny, 1024):
        h = min(1024, ny - y0)
        a = b.ReadAsArray(0, y0, nx, h)
        m = a != nd if nd is not None else np.ones(a.shape, bool)
        a[m] = a[m] * k
        b.WriteArray(a, 0, y0)
    b.SetUnitType("ft")
    ds.SetMetadataItem("QGEO3D_HEIGHT_UNIT", "ft")
    b.FlushCache()
    b = None
    ds = None
