# -*- coding: utf-8 -*-
"""TIN geometries read and written as one numpy array.

A TIN Z in WKB is a 9-byte header and then one 109-byte record a triangle (byte order, type, 1 ring, 4 points,
4 x XYZ): fixed size, so a whole wireframe is read, edited and written in one pass. Going through QGIS or OGR a
triangle at a time took about 2 s an edit at 20,000 triangles, and 20 s at 200,000."""
import numpy as np

HEAD = 9
REC = np.dtype([("bo", "u1"), ("type", "<u4"), ("rings", "<u4"), ("n", "<u4"), ("p", "<f8", (4, 3))])
TINZ, TRIZ = 1016, 1017
_TINS = (TINZ, 1015)                      # (a polyhedral surface of triangles reads the same way)
_PATCHES = (TRIZ, 1003)


def _parse(wkb):
    """(type, records) of little-endian TIN Z / PolyhedralSurface Z bytes made of plain triangles, else None."""
    if len(wkb) < HEAD or wkb[0] != 1:
        return None
    typ, n = (int(x) for x in np.frombuffer(wkb, "<u4", 2, 1))
    if typ not in _TINS or n < 1 or len(wkb) != HEAD + n * REC.itemsize:
        return None
    r = np.frombuffer(wkb, REC, n, HEAD)
    if not ((r["bo"] == 1).all() and np.isin(r["type"], _PATCHES).all() and (r["rings"] == 1).all()
            and (r["n"] == 4).all()):
        return None
    return typ, r


def points(g):
    """(triangles, 4, 3) array of QgsGeometry g - each triangle's corners and its first one again - or None when
    it isn't a TIN Z of plain triangles (the caller then reads it the slow way)."""
    try:
        got = _parse(bytes(g.asWkb()))
    except Exception:
        return None
    return None if got is None else np.array(got[1]["p"])


def unique_nodes(P):
    """The distinct corners (n, 3) of triangles P, sorted by x, y, z."""
    v = np.ascontiguousarray(np.asarray(P, float).reshape(-1, 3))
    v = v[np.lexsort((v[:, 2], v[:, 1], v[:, 0]))]
    keep = np.ones(len(v), bool)
    keep[1:] = (v[1:] != v[:-1]).any(axis=1)
    return v[keep]


def move_node(g, old, new, tol=1e-6):
    """Every corner of g at `old` moved to `new`, in g itself. True when moved, False when none is there, None
    when g isn't a TIN Z of plain triangles."""
    wkb = bytearray(bytes(g.asWkb()))
    if _parse(bytes(wkb)) is None:
        return None
    r = np.frombuffer(wkb, REC, -1, HEAD)
    hit = (np.abs(r["p"] - np.asarray(old, float)) <= tol).all(axis=2)
    if not hit.any():
        return False
    r["p"][hit] = np.asarray(new, float)
    del r
    g.fromWkb(bytes(wkb))
    return True


def tin_wkb(vertices, triangles):
    """The WKB of a TIN Z from a mesh's arrays."""
    T = np.asarray(triangles, np.int64).reshape(-1, 3)
    r = np.zeros(len(T), REC)
    r["bo"], r["type"], r["rings"], r["n"] = 1, TRIZ, 1, 4
    r["p"] = np.asarray(vertices, float)[T[:, [0, 1, 2, 0]]]
    return b"\x01" + np.array([TINZ, len(T)], "<u4").tobytes() + r.tobytes()
