# -*- coding: utf-8 -*-
"""Drillhole intervals as coloured tubes (hexagonal prisms) for the 3D view, and label specs.

Colour classes: Au-type grades use the assay classes (scaled for ppb / oz/t), other numbers six
quantile classes, codes / text one colour per value (up to 12, the rest grey)."""

import base64

import numpy as np

from . import fieldnames as FN
from .blockmodel import AU_CLASSES, CAT_PALETTE

NO_VALUE = "#6b6b6b"
RAMP = ["#2c7bb6", "#00a6ca", "#90eb9d", "#f9d057", "#f29e2e", "#d7191c"]


def _b64(a):
    return base64.b64encode(np.ascontiguousarray(a).tobytes()).decode("ascii")


NO_DATA = {"", "NS", "N/S", "NA", "N/A", "NR", "ND", "NULL", "NONE", "NAN", "IS", "LNR"}


def _num(v):
    """A number from a value: numbers, numeric text ("0.12", "1,250"), below-detection text ("<0.01"
    and "-" -> 0) and over-limit text (">10" -> 10). Negative numbers stay as they are. None for blanks, "NS" and other text."""
    if isinstance(v, bool):
        return None
    if isinstance(v, (int, float)):
        return None if v != v else float(v)
    t = str(v).strip().replace(",", "")
    if t in ("-", "--", "---") or t.startswith("<"):
        return 0.0                           # "-" or "<x": assayed, below detection
    t = t.lstrip(">= ")                      # ">x": over the upper limit - read as x
    try:
        x = float(t)
    except ValueError:
        return None
    if x != x:
        return None
    return x


def _label(v, fmt=None):
    """Text for a value label: numbers (also numbers stored as text) to a sensible precision; "<0.01",
    "-", ">10" as written; None for blanks and other text."""
    x = _num(v)
    if x is None:
        return None
    if isinstance(v, str):
        try:
            float(v.strip().replace(",", ""))
        except ValueError:
            return v.strip()                 # "<0.01", "-", ">10": as the lab wrote it
    if fmt:
        return fmt.format(x)
    ax = abs(x)
    if ax == 0:
        return "0"
    if ax >= 100:
        return f"{x:.0f}"
    if ax >= 1:
        return f"{x:.2f}"
    return f"{x:.2g}"                         # 0.0012, 0.25


def _ckey(v):
    """Category key: 2 and "2" and 2.0 match; text is trimmed."""
    if v is None or (isinstance(v, float) and v != v):
        return None
    try:
        f = float(str(v).strip())
        return int(f) if f.is_integer() else f
    except ValueError:
        return str(v).strip()


def default_style(name, values):
    """QGeo 3D's own classes for a field: {"kind": "range", "classes": [(lo, hi, colour, label)]} for numbers
    (gold grade bins, else quantiles), {"kind": "cat", "classes": [(value, colour, label)]} for text."""
    vals = [v for v in values if v is not None and not (isinstance(v, float) and v != v)
            and str(v).strip().upper() not in NO_DATA]
    info = FN.grade_info(name) if name else None
    nums = [_num(v) for v in vals]
    good = [x for x in nums if x is not None]
    # numeric if (nearly) every value reads as a number - a few "NS" don't make it categorical
    num = bool(good) and (len(good) == len(vals) or (len(good) >= 0.8 * len(vals) and
                                                     (info is not None or len(set(good)) > 12)))
    if num:
        vals = good
    if num and info and info["element"] == "AU":
        f = {"g/t": 1.0, "ppm": 1.0, "ppb": 1000.0, "oz/t": 1 / 34.2857}.get(info["unit"], 1.0)
        return {"kind": "range", "classes": [((None if lo is None else lo * f), (None if hi is None else hi * f), col, lab)
                                             for lo, hi, col, lab in AU_CLASSES]}
    if num and (len(set(vals)) > 12 or info is not None):
        a = np.asarray(vals, float)
        pos = a[a > 0]
        if len(pos) and (a <= 0).mean() > 0.05:
            # many zeros / below detection: they get the lowest colour, the rest are split in five
            qs = np.unique(np.quantile(pos, np.linspace(0, 1, 6)))
            cl = [(None, float(qs[0]), RAMP[0], "≤ 0 (below detection)")] + \
                 [(float(qs[i]), float(qs[i + 1]) if i < len(qs) - 2 else None, RAMP[min(i + 1, 5)],
                   f"{qs[i]:.3g} – {qs[i + 1]:.3g}") for i in range(len(qs) - 1)]
        else:
            qs = np.unique(np.quantile(a, np.linspace(0, 1, 7)))
            cl = [(float(qs[i]), float(qs[i + 1]) if i < len(qs) - 2 else None, RAMP[min(i, 5)],
                   f"{qs[i]:.3g} – {qs[i + 1]:.3g}") for i in range(len(qs) - 1)]
        if cl and cl[0][0] is not None:
            cl[0] = (None,) + tuple(cl[0][1:])          # the lowest class takes everything below it
        return {"kind": "range", "classes": cl}
    cats = sorted({_ckey(v) for v in vals} - {None}, key=lambda x: (str(type(x)), x))
    cl = [(c, CAT_PALETTE[i % len(CAT_PALETTE)], f"{c:g}" if isinstance(c, float) else str(c))
          for i, c in enumerate(cats[:12])]
    return {"kind": "cat", "classes": cl}


def style_colours(st):
    """(legend [(label, colour)], value -> colour) for a style from default_style or the Colours dialog.
    Values in no class are grey; a category with value None takes all other values."""
    cl = st.get("classes") or []
    if st.get("kind") == "cat":
        lut = {_ckey(v): col for v, col, _l in cl if v is not None}
        other = next((col for v, col, _l in cl if v is None), NO_VALUE)
        return [(lab, col) for _v, col, lab in cl], (lambda v: lut.get(_ckey(v), other))

    upper = st.get("upper_incl", False)          # QGIS styles: a class takes its upper bound (lo < v <= hi)

    def colour(v):
        v = _num(v)
        if v is None:
            return NO_VALUE
        for i, (lo, hi, col, _l) in enumerate(cl):
            if upper:
                if (lo is None or v > lo or (i == 0 and v == lo)) and (hi is None or v <= hi):
                    return col
            elif (lo is None or v >= lo) and (hi is None or v < hi):
                return col
        return NO_VALUE
    return [(lab, col) for _lo, _hi, col, lab in cl], colour


def classes(name, values):
    """(legend [(label, colour)], value -> colour) with QGeo 3D's own classes."""
    return style_colours(default_style(name, values))


def tube_spec(segments, colours, radius=0.6, sides=6, max_verts=65000):
    """segments: (n, 2, 3) map coords; colours: hex per segment. -> spec for Q2T4.setTubes."""
    seg = np.asarray(segments, float).reshape(-1, 2, 3)
    if not len(seg):
        return None
    offset = np.round((seg.reshape(-1, 3).min(axis=0) + seg.reshape(-1, 3).max(axis=0)) / 2, 3)
    rgb = np.array([[int(c[i:i + 2], 16) for i in (1, 3, 5)] for c in colours], np.uint8)
    ang = np.linspace(0, 2 * np.pi, sides, endpoint=False)
    per = 2 * sides                              # vertices per tube (no caps: they're open-ended pipes)
    n_chunk = max_verts // per
    chunks = []
    for s0 in range(0, len(seg), n_chunk):
        S = seg[s0:s0 + n_chunk] - offset
        a, b = S[:, 0], S[:, 1]
        d = b - a
        L = np.linalg.norm(d, axis=1)
        ok = L > 1e-6
        d[ok] /= L[ok, None]
        d[~ok] = [0, 0, -1]
        ref = np.where(np.abs(d[:, 2:3]) < 0.9, np.array([[0, 0, 1.0]]), np.array([[1.0, 0, 0]]))
        u = np.cross(d, ref)
        u /= np.linalg.norm(u, axis=1)[:, None]
        v = np.cross(d, u)
        ring = np.cos(ang)[None, :, None] * u[:, None, :] + np.sin(ang)[None, :, None] * v[:, None, :]   # (m, sides, 3)
        P = np.concatenate([a[:, None, :] + radius * ring, b[:, None, :] + radius * ring], axis=1)   # (m, 2s, 3)
        N = np.concatenate([ring, ring], axis=1)
        m = len(S)
        base = (np.arange(m) * per)[:, None]
        k = np.arange(sides)
        k2 = (k + 1) % sides
        quads = np.stack([k, k2, sides + k2, k, sides + k2, sides + k], axis=1).ravel()   # 6 per side
        idx = (base + quads[None, :]).ravel().astype(np.uint16)
        C = np.repeat(rgb[s0:s0 + n_chunk], per, axis=0)
        chunks.append({"pos": _b64(P.reshape(-1, 3).astype("<f4")), "nrm": _b64(N.reshape(-1, 3).astype("<f4")),
                       "col": _b64(C.astype("u1")), "idx": _b64(idx.astype("<u2"))})
    return {"offset": [float(x) for x in offset], "chunks": chunks}


def layer_intervals(layer, dest_crs=None, field=None, hole_field=None, groups=None, colours=None, colour_of=None):
    """[(p0, p1, value, hole)] from a LineStringZ layer (first and last vertex of each feature;
    multi-vertex traces are split into their segments). Pass a list as `groups` to get, for each segment,
    the number of the feature it came from (an interval that follows a curved hole has several segments);
    a list as `colours` with colour_of(feature) -> '#rrggbb' to get each segment's colour."""
    from qgis.core import QgsCoordinateTransform, QgsProject
    tr = None
    if dest_crs is not None and layer.crs() != dest_crs:
        tr = QgsCoordinateTransform(layer.crs(), dest_crs, QgsProject.instance())
    names = [f.name() for f in layer.fields()]
    if hole_field is None:
        from .tables import guess
        hole_field = guess([(n, "C") for n in names], "hole", numeric=False)
    out = []
    nf = -1
    for f in layer.getFeatures():
        nf += 1
        g = f.geometry()
        if g is None or g.isEmpty():
            continue
        if tr is not None:
            g.transform(tr)
        val = f[field] if field else None
        if hasattr(val, "isNull") and val.isNull():
            val = None
        hole = f[hole_field] if hole_field else None
        col = colour_of(f) if colours is not None and colour_of is not None else None
        for part in g.constParts():
            pts = [(p.x(), p.y(), p.z() if p.is3D() else 0.0) for p in part.vertices()]
            for i in range(len(pts) - 1):
                out.append((pts[i], pts[i + 1], val, hole))
                if groups is not None:
                    groups.append(nf)
                if colours is not None:
                    colours.append(col)
    return out, hole_field


def label_specs(intervals, field=None, fmt=None, max_grade_labels=4000, groups=None, colours=None):
    """(hole id labels at the top of each hole, grade labels at interval midpoints). With `groups` (from
    layer_intervals) the segments of one interval get one label, half way along the interval. With `colours`
    (one per segment) each label also carries "rc": the colour of its interval (a hole ID: of its top one)."""
    tops, topc = {}, {}
    cols = colours if colours is not None and len(colours) == len(intervals) else None
    for k, (p0, p1, _v, h) in enumerate(intervals):
        if h is None:
            continue
        for p in (p0, p1):
            if h not in tops or p[2] > tops[h][2]:
                tops[h] = p
                if cols is not None:
                    topc[h] = cols[k]
    holes = [{"p": list(p), "text": str(h), "color": "#ffffff"} for h, p in tops.items()]
    if cols is not None:
        for it, h in zip(holes, tops):
            if topc.get(h):
                it["rc"] = topc[h]
    grades = []
    if field:
        if groups is not None and len(groups) == len(intervals):
            chains, ccol = {}, {}
            for k, (g, iv) in enumerate(zip(groups, intervals)):
                chains.setdefault(g, []).append(iv)
                if cols is not None and g not in ccol:
                    ccol[g] = cols[k]
            items = []
            for g, segs in chains.items():
                v = segs[0][2]
                lens = [sum((a - b) ** 2 for a, b in zip(p0, p1)) ** 0.5 for p0, p1, _v, _h in segs]
                half, run, mid = sum(lens) / 2.0, 0.0, None
                for (p0, p1, _v, _h), ln in zip(segs, lens):
                    if run + ln >= half:
                        t = (half - run) / ln if ln else 0.0
                        mid = [a + t * (b - a) for a, b in zip(p0, p1)]
                        break
                    run += ln
                items.append((mid or [(a + b) / 2 for a, b in zip(segs[0][0], segs[0][1])], v, ccol.get(g)))
        else:
            items = [([(a + b) / 2 for a, b in zip(p0, p1)], v, cols[k] if cols is not None else None)
                     for k, (p0, p1, v, _h) in enumerate(intervals)]
        for pos, v, rc in items:
            txt = _label(v, fmt)
            if txt is not None:
                grades.append({"p": pos, "text": txt, "color": "#f2c12e"})
                if rc:
                    grades[-1]["rc"] = rc
                if len(grades) >= max_grade_labels:
                    break
    return holes, grades
