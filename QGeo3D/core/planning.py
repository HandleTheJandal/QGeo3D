# -*- coding: utf-8 -*-
"""Drillhole planning (pure numpy): planned holes as a collar, azimuth, dip, length and an optional constant
lift / drift, desurveyed with the same minimum-curvature code as imported holes (core/desurvey.py).

Conventions as everywhere in QGeo 3D: map coordinates, azimuth in degrees clockwise from grid north, dip in
degrees with negative = down. Lift turns the hole upward (dip towards +90), drift turns it clockwise (azimuth
increases); both are rates in degrees per RATE_PER metres (100 or 30), applied from the collar.

Two ways to plan a hole:
- from the collar: the collar is fixed (optionally dropped onto a surface), the hole runs azimuth / dip / length;
- from a target: the target is fixed (a point on a wireframe or a string vertex), the collar is found up the hole
  where it meets a surface (DEM, topography wireframe, or a fixed RL; with an offset above / below it), or at a
  fixed length back from the target. The hole can run on past the target.
"""

import csv
import math
import re

import numpy as np

from .desurvey import position, stations

RATE_UNITS = (("°/100 m", 100.0), ("°/30 m", 30.0))
STEP = 10.0                     # station spacing of a deviated hole (m)


# ------------------------------------------------------------------ hole geometry
def survey_table(az, dip, length, lift=0.0, drift=0.0, per=100.0, step=STEP):
    """(depth, azimuth, dip) stations from the collar to `length`. A straight hole: just the collar station."""
    az, dip, length = float(az), float(dip), max(float(length), 0.0)
    if not (lift or drift):
        return [(0.0, az % 360.0, dip)]
    ds = list(np.arange(0.0, length, step)) + [length]
    out = []
    for d in ds:
        out.append((float(d), (az + drift * d / per) % 360.0, float(np.clip(dip + lift * d / per, -90.0, 90.0))))
    return out


def trace(collar, az, dip, length, lift=0.0, drift=0.0, per=100.0, step=STEP):
    """(depths (n,), xyz (n,3)) along the hole, collar to end of hole (map coordinates)."""
    length = max(float(length), 1e-6)
    return stations(np.asarray(collar, float), survey_table(az, dip, length, lift, drift, per, step), length)


def _relative(az, dip, length, lift, drift, per, step=2.0):
    """The hole from a collar at the origin, stations every `step` m (for searching along it)."""
    d, p = trace((0.0, 0.0, 0.0), az, dip, length, lift, drift, per, min(step, STEP))
    if len(d) < 3:                                        # straight: add points so the search can step
        n = max(int(math.ceil(length / step)), 1)
        dd = np.linspace(0.0, length, n + 1)
        dirv = (p[-1] - p[0]) / max(d[-1] - d[0], 1e-9)
        return dd, dd[:, None] * dirv[None, :]
    return d, p


def from_collar(collar, az, dip, length, lift=0.0, drift=0.0, per=100.0, surface=None, offset=0.0):
    """A hole from a fixed collar. surface (optional): the collar's RL is set to the surface there + offset.
    Returns a hole dict (see make_hole)."""
    c = np.asarray(collar, float).copy()
    if surface is not None:
        z = surface(c[0], c[1])
        if z is None:
            raise ValueError("The collar is off the surface")
        c[2] = float(z) + float(offset)
    return make_hole(c, None, float(az), float(dip), float(length), None, lift, drift, per, mode="collar")


def from_target(target, az, dip, lift=0.0, drift=0.0, per=100.0, surface=None, offset=0.0, length=None,
                past=0.0, lmax=5000.0):
    """A hole through a fixed target. The collar is where the hole, run back up from the target with the given
    collar azimuth / dip, meets `surface` (+ offset, metres above it; negative below) - or, with `length`, that
    far back from the target. past: metres drilled beyond the target. Returns a hole dict."""
    t = np.asarray(target, float)
    if length is not None:
        L = float(length)
        if L <= 0:
            raise ValueError("The length to the target must be more than 0")
        d, p = _relative(az, dip, L, lift, drift, per)
        collar = t - p[-1]
    else:
        if surface is None:
            raise ValueError("No surface to find the collar on")
        L, collar = _find_collar(t, az, dip, lift, drift, per, surface, float(offset), lmax)
    return make_hole(collar, t, float(az), float(dip), L + max(float(past), 0.0), L, lift, drift, per,
                     mode="target", past=max(float(past), 0.0))


def _find_collar(t, az, dip, lift, drift, per, surface, offset, lmax):
    """Depth L of the target below a collar on the surface: the first L (from the target up) where the collar
    candidate t - P(L) is on or above surface + offset."""
    d, p = _relative(az, dip, lmax, lift, drift, per, step=2.0)

    def f(i_or_L):
        if isinstance(i_or_L, (int, np.integer)):
            c = t - p[i_or_L]
        else:
            c = t - position(d, p, i_or_L)
        z = surface(c[0], c[1])
        return None if z is None else c[2] - (float(z) + offset)

    v0 = f(0)
    if v0 is not None and v0 >= 0:
        raise ValueError("The target is on or above the surface")
    for i in range(1, len(d)):
        v = f(i)
        if v is None or v < 0:
            continue
        lo, hi = d[i - 1], d[i]                   # f(lo) < 0 (or off the surface), f(hi) >= 0
        for _ in range(60):                       # bisection to 1 mm
            mid = 0.5 * (lo + hi)
            vm = f(mid)
            if vm is not None and vm >= 0:
                hi = mid
            else:
                lo = mid
            if hi - lo < 1e-3:
                break
        return float(hi), t - position(d, p, hi)
    raise ValueError(f"The hole doesn't reach the surface within {lmax:,.0f} m of the target "
                     "(check the dip, or that the surface covers the collar area)")


def make_hole(collar, target, az, dip, length, target_depth, lift=0.0, drift=0.0, per=100.0, mode="collar",
              past=0.0, hole_id=""):
    collar = [float(x) for x in collar]
    d, p = trace(collar, az, dip, length, lift, drift, per)
    eoh = p[-1]
    if target is None:
        target = eoh
        target_depth = float(length)
    return {"hole_id": hole_id, "mode": mode, "collar": collar, "azimuth": float(az) % 360.0, "dip": float(dip),
            "length": float(length), "target": [float(x) for x in target], "target_depth": float(target_depth),
            "past": float(past), "lift": float(lift or 0.0), "drift": float(drift or 0.0), "per": float(per),
            "eoh": [float(x) for x in eoh], "xyz": p, "depths": d}


def rebuild(h, **changes):
    """The hole again with some of its values changed, keeping what its mode fixes: a target-mode hole keeps its
    target (collar found again with `surface` / `offset` or its length to the target), a collar-mode hole its
    collar. changes: az, dip, length, lift, drift, per, past, surface, offset, fixed_length (bool)."""
    g = dict(az=h["azimuth"], dip=h["dip"], lift=h["lift"], drift=h["drift"], per=h["per"])
    for k in ("az", "dip", "lift", "drift", "per"):
        if k in changes:
            g[k] = changes[k]
    if h["mode"] == "target":
        past = changes.get("past", h["past"])
        if changes.get("fixed_length") or changes.get("surface") is None:
            L = changes.get("length", h["target_depth"])
            n = from_target(h["target"], g["az"], g["dip"], g["lift"], g["drift"], g["per"], length=L, past=past)
        else:
            n = from_target(h["target"], g["az"], g["dip"], g["lift"], g["drift"], g["per"],
                            surface=changes["surface"], offset=changes.get("offset", 0.0), past=past)
    else:
        n = from_collar(h["collar"], g["az"], g["dip"], changes.get("length", h["length"]), g["lift"], g["drift"],
                        g["per"], surface=changes.get("surface"), offset=changes.get("offset", 0.0))
    n["hole_id"] = h.get("hole_id", "")
    n["comment"] = h.get("comment", "")
    return n


def az_dip(v):
    """(azimuth, dip) of a direction vector (dip negative = down)."""
    v = np.asarray(v, float)
    az = math.degrees(math.atan2(v[0], v[1])) % 360.0
    dip = math.degrees(math.atan2(v[2], math.hypot(v[0], v[1])))
    return az, dip


def _finish(n, h, mode):
    n["hole_id"] = h.get("hole_id", "")
    n["comment"] = h.get("comment", "")
    for k in ("surf_kind", "surf_ref", "surf_name", "surf_value"):
        if k in h:
            n[k] = h[k]
    n["mode"] = mode
    return n


def _rebuilt(h, collar, az, dip, length, lift, drift, per, target_depth):
    """The hole from collar / azimuth / dip / length (with its lift and drift); a target-planned hole keeps its
    target at target_depth down the new trace, the rest past it."""
    length = max(float(length), 1e-3)
    if h["mode"] == "target":
        td = min(max(float(target_depth), 0.0), length)
        d, p = trace(collar, az, dip, length, lift, drift, per)
        t = position(d, p, td)
        n = make_hole(collar, t, az, dip, length, td, lift, drift, per, mode="target", past=length - td)
    else:
        n = make_hole(collar, None, az, dip, length, None, lift, drift, per, mode="collar")
    return _finish(n, h, h["mode"])


def apply_values(h, **v):
    """The hole with values typed in a table (its collar sheet): collar (x, y, z), azimuth, dip, length, lift,
    drift, per, target (x, y, z), target_depth. The trace follows the collar, azimuth, dip and length; a new
    target re-aims the hole from its collar straight at it (the distance past it kept)."""
    c = [float(x) for x in v.get("collar", h["collar"])]
    if "target" in v and not np.allclose(np.asarray(v["target"], float), np.asarray(h["target"], float), atol=1e-6):
        t = np.asarray(v["target"], float)
        dv = t - np.asarray(c)
        L = float(np.linalg.norm(dv))
        if L < 1e-6:
            raise ValueError("The target is at the collar")
        az, dip = az_dip(dv)
        past = max(float(h.get("past", 0.0)), 0.0) if h["mode"] == "target" else 0.0
        n = make_hole(c, t, az, dip, L + past, L, 0.0, 0.0, h["per"], mode="target", past=past)
        return _finish(n, h, "target")
    length = float(v.get("length", h["length"]))
    td = float(v.get("target_depth", h["target_depth"]))
    if "length" in v and "target_depth" not in v and h["mode"] == "target":
        td = min(td, length)                       # the target stays where it is down the hole unless cut off
    return _rebuilt(h, c, float(v.get("azimuth", h["azimuth"])), float(v.get("dip", h["dip"])), length,
                    float(v.get("lift", h["lift"])), float(v.get("drift", h["drift"])), float(v.get("per", h["per"])),
                    td)


def apply_trace(h, pts, tol=1e-4):
    """The hole after its line was edited (its vertices moved with the string tools). The whole line moved: the
    hole moves with it (azimuth, dip, lift and drift kept). Only the collar moved: a target-planned hole is
    re-aimed from there at its target (straight), a collar-planned hole keeps its end. Otherwise the hole runs
    straight from the first vertex to the last; a target-planned hole keeps its target depth (on the new line).
    Returns (hole, note) - note says when a curved hole was made straight."""
    pts = np.asarray(pts, float).reshape(-1, 3)
    if len(pts) < 2:
        raise ValueError("A hole needs at least two points")
    old = np.asarray(h["xyz"], float)
    if len(pts) == len(old):
        dl = pts - old
        if np.allclose(dl, dl[0], atol=tol):
            if np.allclose(dl[0], 0.0, atol=tol):
                return h, ""
            n = make_hole(np.asarray(h["collar"]) + dl[0],
                          np.asarray(h["target"]) + dl[0] if h["mode"] == "target" else None,
                          h["azimuth"], h["dip"], h["length"], h["target_depth"] if h["mode"] == "target" else None,
                          h["lift"], h["drift"], h["per"], mode=h["mode"], past=h["past"])
            return _finish(n, h, h["mode"]), ""
    curved = bool(h["lift"] or h["drift"])
    note = "made straight (its lift / drift set to 0)" if curved else ""
    c, e = pts[0], pts[-1]
    first_only = (len(pts) == len(old) and not np.allclose(pts[0], old[0], atol=tol)
                  and np.allclose(pts[1:], old[1:], atol=tol))
    if first_only and h["mode"] == "target":
        t = np.asarray(h["target"], float)
        dv = t - c
        L = float(np.linalg.norm(dv))
        if L < 1e-6:
            raise ValueError("The collar is on the target")
        az, dip = az_dip(dv)
        n = make_hole(c, t, az, dip, L + h["past"], L, 0.0, 0.0, h["per"], mode="target", past=h["past"])
        return _finish(n, h, "target"), note
    if first_only:                                   # a collar-planned hole: its end stays
        e = old[-1]
    dv = e - c
    L = float(np.linalg.norm(dv))
    if L < 1e-6:
        raise ValueError("The hole has no length")
    az, dip = az_dip(dv)
    return _rebuilt(h, c, az, dip, L, 0.0, 0.0, h["per"], h["target_depth"]), note


def angle_to_plane(direction, normal):
    """Angle (degrees, 0-90) between a hole direction and a plane with the given normal (90 = square on)."""
    a = np.asarray(direction, float)
    n = np.asarray(normal, float)
    la, ln = np.linalg.norm(a), np.linalg.norm(n)
    if la < 1e-12 or ln < 1e-12:
        return None
    return float(np.degrees(np.arcsin(min(1.0, abs(np.dot(a, n)) / (la * ln)))))


def direction_at(h, depth):
    d, p = h["depths"], h["xyz"]
    a = position(d, p, max(depth - 0.5, 0.0))
    b = position(d, p, min(depth + 0.5, d[-1]))
    return b - a


# ------------------------------------------------------------------ surfaces
class FlatSurface:
    def __init__(self, rl):
        self.rl = float(rl)

    def __call__(self, x, y):
        return self.rl


class MeshSurface:
    """z(x, y) of a wireframe (a topography surface, say): the highest triangle above (x, y), None off it."""

    def __init__(self, vertices, triangles, cell=None):
        v = np.asarray(vertices, float).reshape(-1, 3)
        t = np.asarray(triangles, np.int64).reshape(-1, 3)
        self.v, self.t = v, t
        a, b, c = v[t[:, 0]], v[t[:, 1]], v[t[:, 2]]
        self.a, self.b, self.c = a, b, c
        lo = np.minimum(np.minimum(a, b), c)[:, :2]
        hi = np.maximum(np.maximum(a, b), c)[:, :2]
        self.lo, self.hi = lo, hi
        ext = (hi.max(axis=0) - lo.min(axis=0)) if len(t) else np.array([1.0, 1.0])
        self.cell = float(cell or max(np.sqrt(max(ext[0] * ext[1], 1e-6) / max(len(t), 1)) * 2.0, 1e-3))
        self.o = lo.min(axis=0) if len(t) else np.zeros(2)
        self.grid = {}
        i0 = np.floor((lo - self.o) / self.cell).astype(np.int64)
        i1 = np.floor((hi - self.o) / self.cell).astype(np.int64)
        for k in range(len(t)):
            for gx in range(i0[k, 0], i1[k, 0] + 1):
                for gy in range(i0[k, 1], i1[k, 1] + 1):
                    self.grid.setdefault((gx, gy), []).append(k)

    def __call__(self, x, y):
        key = (int(math.floor((x - self.o[0]) / self.cell)), int(math.floor((y - self.o[1]) / self.cell)))
        ks = self.grid.get(key)
        if not ks:
            return None
        ks = np.asarray(ks)
        a, b, c = self.a[ks], self.b[ks], self.c[ks]
        v0, v1 = b[:, :2] - a[:, :2], c[:, :2] - a[:, :2]
        w = np.array([x, y]) - a[:, :2]
        den = v0[:, 0] * v1[:, 1] - v1[:, 0] * v0[:, 1]
        ok = np.abs(den) > 1e-12
        den = np.where(ok, den, 1.0)
        s = (w[:, 0] * v1[:, 1] - v1[:, 0] * w[:, 1]) / den
        r = (v0[:, 0] * w[:, 1] - w[:, 0] * v0[:, 1]) / den
        e = -1e-9
        inside = ok & (s >= e) & (r >= e) & (s + r <= 1 - e)
        if not inside.any():
            return None
        z = a[:, 2] + s * (b[:, 2] - a[:, 2]) + r * (c[:, 2] - a[:, 2])
        return float(z[inside].max())


# ------------------------------------------------------------------ spacing
def segments_of(polylines):
    """(A, B) segment end arrays of a list of (n,3) polylines."""
    A, B = [], []
    for p in polylines:
        p = np.asarray(p, float).reshape(-1, 3)
        if len(p) >= 2:
            A.append(p[:-1])
            B.append(p[1:])
    if not A:
        return np.zeros((0, 3)), np.zeros((0, 3))
    return np.vstack(A), np.vstack(B)


def segments_from_payload(spec):
    """(A, B) segments of an overlay spec made by strings.polyline_payload (a drillhole overlay, say)."""
    import base64
    try:
        off = np.asarray(spec["offset"], float)
        pos = np.frombuffer(base64.b64decode(spec["pos"]), "<f4").reshape(-1, 3).astype(float) + off
        seg = np.frombuffer(base64.b64decode(spec["seg"]), "<u4").reshape(-1, 2)
    except Exception:
        return np.zeros((0, 3)), np.zeros((0, 3))
    return pos[seg[:, 0]], pos[seg[:, 1]]


def point_segment_distance(p, A, B):
    """Distances from point p to every segment A[i]-B[i]."""
    if len(A) == 0:
        return np.zeros(0)
    p = np.asarray(p, float)
    ab = B - A
    L2 = np.einsum("ij,ij->i", ab, ab)
    t = np.where(L2 > 0, np.einsum("ij,ij->i", p - A, ab) / np.where(L2 > 0, L2, 1.0), 0.0)
    t = np.clip(t, 0.0, 1.0)
    q = A + t[:, None] * ab
    return np.linalg.norm(q - p, axis=1)


def nearest(p, groups):
    """groups: {name: (A, B)} -> (name, distance) of the nearest segment to p, or (None, None)."""
    best = (None, None)
    for name, (A, B) in groups.items():
        if len(A) == 0:
            continue
        dd = point_segment_distance(p, A, B)
        i = int(np.argmin(dd))
        if best[1] is None or dd[i] < best[1]:
            best = (name, float(dd[i]))
    return best


def closest_approach(xyz, groups, step=5.0):
    """Closest any point along a hole (polyline xyz) comes to the other holes: (name, distance, depth)."""
    xyz = np.asarray(xyz, float)
    seg = np.diff(xyz, axis=0)
    dl = np.linalg.norm(seg, axis=1)
    pts, deps, run = [xyz[0]], [0.0], 0.0
    for i in range(len(seg)):
        n = max(int(math.ceil(dl[i] / step)), 1)
        for k in range(1, n + 1):
            pts.append(xyz[i] + seg[i] * k / n)
            deps.append(run + dl[i] * k / n)
        run += dl[i]
    best = (None, None, None)
    for name, (A, B) in groups.items():
        if len(A) == 0:
            continue
        for j in range(0, len(pts)):
            dd = point_segment_distance(pts[j], A, B)
            m = float(dd.min())
            if best[1] is None or m < best[1]:
                best = (name, m, float(deps[j]))
    return best


# ------------------------------------------------------------------ names
def next_name(prefix, existing, start=1, width=3):
    """prefix + the next free number (zero padded): VKA26RC + 001, 002 ... after the highest already used."""
    used = []
    pat = re.compile(re.escape(prefix) + r"(\d+)$")
    for e in existing:
        m = pat.match(str(e))
        if m:
            used.append(int(m.group(1)))
    n = max([start - 1] + used) + 1
    w = max(width, max([len(str(u)) for u in used], default=0))
    return f"{prefix}{n:0{w}d}"


# ------------------------------------------------------------------ export
COLLAR_FIELDS = ["HoleID", "East", "North", "RL", "Depth", "Azimuth", "Dip", "Target_East", "Target_North",
                 "Target_RL", "Target_Depth", "Lift", "Drift", "Rate_per_m", "Comment"]
SURVEY_FIELDS = ["HoleID", "Depth", "Azimuth", "Dip"]


def collar_fields(unit="m"):
    """Collar sheet header (Rate_per_m / Rate_per_ft)."""
    return [("Rate_per_" + unit) if f == "Rate_per_m" else f for f in COLLAR_FIELDS]


def collar_rows(holes, positive_down=False):
    """positive_down: dips read positive downward, so Lift (a rate of change of dip) flips sign with them."""
    s = -1.0 if positive_down else 1.0
    out = []
    for h in holes:
        c, t = h["collar"], h["target"]
        out.append([h["hole_id"], round(c[0], 3), round(c[1], 3), round(c[2], 3), round(h["length"], 2),
                    round(h["azimuth"], 2), round(s * h["dip"], 2), round(t[0], 3), round(t[1], 3), round(t[2], 3),
                    round(h["target_depth"], 2), round(s * h["lift"], 3), round(h["drift"], 3), int(h["per"]),
                    h.get("comment", "") or ""])
    return out


def survey_rows(holes, positive_down=False, step=STEP):
    """Down-hole survey rows: the collar and end of hole for a straight hole, every `step` m for a deviated one."""
    s = -1.0 if positive_down else 1.0
    out = []
    for h in holes:
        st = survey_table(h["azimuth"], h["dip"], h["length"], h["lift"], h["drift"], h["per"], step)
        if len(st) == 1:
            st = [st[0], (h["length"], st[0][1], st[0][2])]
        for d, a, p in st:
            out.append([h["hole_id"], round(d, 2), round(a, 2), round(s * p, 2)])
    return out


def write_csv(path, header, rows):
    with open(path, "w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(header)
        w.writerows(rows)
