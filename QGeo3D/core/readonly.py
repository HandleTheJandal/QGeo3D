"""Read-only imports: nothing is written to disk.

An import kept read-only is converted into a GeoPackage held in GDAL's memory (/vsimem/qgeo3d/...), which QGIS
reads like any GeoPackage. Its path carries what is needed to build it again - the kind of import, the source
file, its coordinate system and the import's settings - so when a project that uses it is opened, the path
preprocessor below rebuilds it from the source file before QGIS reads the layer. The project keeps its layers,
styles and 3D settings; the source file stays the only copy of the data.
"""
import base64
import json
import os
import zlib

from .q2thook import log

ROOT = "/vsimem/qgeo3d/"
_BUILDERS = {}


def _crs_str(c):
    if c is None:
        return ""
    if isinstance(c, str):
        return c
    try:
        return c.authid() or c.toWkt()
    except Exception:
        return str(c)


def _crs(s):
    from qgis.core import QgsCoordinateReferenceSystem
    if not s:
        return None
    c = QgsCoordinateReferenceSystem(s)
    if not c.isValid():
        c = QgsCoordinateReferenceSystem.fromWkt(s)
    return c if c.isValid() else None


def _token(spec):
    raw = zlib.compress(json.dumps(spec, sort_keys=True, separators=(",", ":")).encode("utf-8"), 9)
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def _spec(token):
    pad = "=" * (-len(token) % 4)
    return json.loads(zlib.decompress(base64.urlsafe_b64decode(token + pad)).decode("utf-8"))


def folder(kind, src, crs, **extra):
    """In-memory folder for a read-only import of `kind` from `src` (in `crs`); extra: what else rebuilding
    it needs (must be JSON)."""
    spec = {"k": kind, "src": os.path.abspath(src) if src else "", "crs": _crs_str(crs), "x": extra}
    return ROOT + _token(spec)


def join(folder_, name):
    return folder_.rstrip("/") + "/" + name


def is_ro(path):
    return isinstance(path, str) and ROOT in path.replace("\\", "/")


def file_of(source):
    """The GeoPackage path of a layer source (drops '|layername=...')."""
    return source.split("|")[0].replace("\\", "/")


def exists(path):
    from osgeo import gdal
    return gdal.VSIStatL(file_of(path)) is not None


def unlink(path):
    from osgeo import gdal
    try:
        if gdal.VSIStatL(file_of(path)) is None:      # nothing there yet (a first import): nothing to drop
            return
        gdal.Unlink(file_of(path))
    except Exception as e:
        log(f"Read-only import: could not drop {path}: {e}")


def info(path):
    """{kind, src, crs, extra} of a read-only import's path, or None."""
    if not is_ro(path):
        return None
    try:
        tok = file_of(path).split(ROOT, 1)[1].split("/", 1)[0]
        s = _spec(tok)
        return {"kind": s.get("k"), "src": s.get("src"), "crs": _crs(s.get("crs")), "extra": s.get("x") or {}}
    except Exception as e:
        log(f"Read-only import path not understood: {e}")
        return None


def builder(kind):
    def reg(fn):
        _BUILDERS[kind] = fn
        return fn
    return reg


def build(path):
    """(Re)build the in-memory GeoPackage of `path` from its source file. True when it is there afterwards."""
    if exists(path):
        return True
    i = info(path)
    if i is None:
        return False
    fn = _BUILDERS.get(i["kind"])
    if fn is None:
        log(f"Read-only import of an unknown kind ({i['kind']}): {path}")
        return False
    if not i["src"] or not os.path.exists(i["src"]):
        log(f"Read-only import: its source file is gone: {i['src']}")
        return False
    try:
        fn(i["src"], file_of(path), i["crs"], i["extra"])
    except Exception as e:
        log(f"Read-only import: could not read {i['src']} again: {e}")
        return False
    return exists(path)


def preprocess(path):
    """QgsPathResolver preprocessor: a read-only import's layer is rebuilt from its source as the project opens."""
    try:
        if is_ro(path):
            # whatever was put in front of it when the project was written (a drive, ../..) goes
            path = ROOT + path.replace("\\", "/").split(ROOT, 1)[1]
            if not exists(path):
                build(path)
    except Exception as e:                  # never stop a project from loading
        log(f"Read-only import: {e}")
    return path


_PRE_ID = None


def install():
    global _PRE_ID
    from qgis.core import QgsPathResolver
    if _PRE_ID is None:
        _PRE_ID = QgsPathResolver.setPathPreprocessor(preprocess)
    return _PRE_ID


def uninstall():
    global _PRE_ID
    from qgis.core import QgsPathResolver
    if _PRE_ID is not None:
        try:
            QgsPathResolver.removePathPreprocessor(_PRE_ID)
        except Exception as e:
            log(f"Read-only imports: {e}")
        _PRE_ID = None


# ------------------------------------------------------------------ how each kind is built
@builder("dhdb")
def _dhdb(src, out, crs, x):
    from .drillholes import build_gpkg
    build_gpkg(src, out, crs)


@builder("dmdh")
def _dmdh(src, out, crs, x):
    from .dmfile import write_drillholes_gpkg
    write_drillholes_gpkg(src, out, crs)


@builder("mmstr")
def _mmstr(src, out, crs, x):
    from . import micromine as mm
    mm.write_strings_gpkg(src, out, crs)


@builder("mmpts")
def _mmpts(src, out, crs, x):
    from . import micromine as mm
    mm.write_points_gpkg(src, out, crs)


@builder("spstr")
def _spstr(src, out, crs, x):
    from .surpac import write_strings_gpkg
    write_strings_gpkg(src, out, crs)


@builder("dhtables")
def _dhtables(src, out, crs, x):
    from .drillholes import build_from_tables
    from . import tables as T
    cfg = x.get("cfg") or {}

    def read(spec):
        fields, rows, _h = T.read_table(spec["path"], spec.get("sheet"), spec.get("header"))
        return dict(spec, fields=fields, rows=rows)
    collar = read(cfg["collar"])
    survey = read(cfg["survey"]) if cfg.get("survey") else None
    intervals = [read(sp) for sp in cfg.get("intervals", [])]
    build_from_tables(collar, survey, intervals, out, crs, src, dip_positive_down=cfg.get("dip_positive_down", False))


@builder("grd")
def _grd(src, out, crs, x):
    from .grdfile import to_tiff
    to_tiff(src, out, crs.toWkt() if crs is not None else None)


@builder("gdb")
def _gdb(src, out, crs, x):
    from .gdbfile import write_gpkg
    write_gpkg(src, out, crs.toWkt() if crs is not None else None, x.get("x"), x.get("y"), x.get("z"),
               x.get("name"))
