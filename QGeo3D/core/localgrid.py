# -*- coding: utf-8 -*-
"""Local (mine) grid <-> real coordinates: a 2D similarity transform (shift, rotation and optionally scale) fitted
to pairs of points known in both, by least squares. Heights are not changed.

    real_x = a * x - b * y + tx
    real_y = b * x + a * y + ty          (a = s cos r, b = s sin r)
"""
import math

import numpy as np


def fit(local, real, scale=False):
    """Fit from point pairs (n >= 2; local and real (n, 2+)). scale False keeps the scale at 1 (rotation + shift
    only). Returns {a, b, tx, ty, scale, rotation (degrees, anticlockwise), rms, residuals (n,), free_scale}."""
    L = np.asarray(local, float)[:, :2]
    R = np.asarray(real, float)[:, :2]
    if len(L) < 2 or len(L) != len(R):
        raise ValueError("at least two pairs of points are needed")
    lc, rc = L.mean(0), R.mean(0)
    l0, r0 = L - lc, R - rc
    ss = (l0 ** 2).sum()
    if ss <= 0:
        raise ValueError("the local points are all in the same place")
    sa = (l0[:, 0] * r0[:, 0] + l0[:, 1] * r0[:, 1]).sum()
    sb = (l0[:, 0] * r0[:, 1] - l0[:, 1] * r0[:, 0]).sum()
    a, b = sa / ss, sb / ss                          # best similarity (with scale)
    free_scale = math.hypot(a, b)
    if not scale:                                    # same rotation, scale 1
        a, b = a / free_scale, b / free_scale
    tx = rc[0] - (a * lc[0] - b * lc[1])
    ty = rc[1] - (b * lc[0] + a * lc[1])
    p = {"a": a, "b": b, "tx": tx, "ty": ty}
    res = np.hypot(*(apply(p, L)[:, :2] - R).T)
    p.update(scale=math.hypot(a, b), rotation=math.degrees(math.atan2(b, a)), rms=float(np.sqrt((res ** 2).mean())),
             residuals=res, free_scale=free_scale)
    return p


def apply(p, xyz):
    """Local -> real; Z (if any) kept."""
    v = np.array(xyz, float, copy=True)
    x, y = v[:, 0].copy(), v[:, 1].copy()
    v[:, 0] = p["a"] * x - p["b"] * y + p["tx"]
    v[:, 1] = p["b"] * x + p["a"] * y + p["ty"]
    return v


def inverse(p, xyz):
    """Real -> local."""
    v = np.array(xyz, float, copy=True)
    d = p["a"] ** 2 + p["b"] ** 2
    x, y = v[:, 0] - p["tx"], v[:, 1] - p["ty"]
    v[:, 0] = (p["a"] * x + p["b"] * y) / d
    v[:, 1] = (-p["b"] * x + p["a"] * y) / d
    return v


def rotate_axes(p, rot):
    """A block model's axes (columns of rot) turned with the grid."""
    s = math.hypot(p["a"], p["b"])
    c, sn = p["a"] / s, p["b"] / s
    R = np.array([[c, -sn, 0], [sn, c, 0], [0, 0, 1.0]])
    return R @ np.asarray(rot, float)


def looks_local(xyz, limit=50000.0):
    """True when the coordinates sit near 0,0 (a mine grid or a drawing's own units, not a map projection)."""
    v = np.asarray(xyz, float)
    return bool(len(v)) and float(np.abs(v[:, :2]).max()) < limit


def densify(poly, step):
    """Points added along each segment so none is longer than step (step <= 0: unchanged)."""
    poly = np.asarray(poly, float)
    if step <= 0 or len(poly) < 2:
        return poly
    out = [poly[0]]
    for p0, p1 in zip(poly[:-1], poly[1:]):
        d = math.hypot(*(p1[:2] - p0[:2]))
        n = int(math.ceil(d / step)) if d > step else 1
        for k in range(1, n + 1):
            out.append(p0 + (p1 - p0) * (k / n))
    return np.array(out)
