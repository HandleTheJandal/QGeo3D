# -*- coding: utf-8 -*-
"""Crossing (self-intersecting) triangles of a wireframe.

Two triangles cross when they meet anywhere other than along the vertices / edge they share: one passes
through the other, or (in one plane) they overlap. A solid with crossing triangles can still look closed -
every edge on two triangles - but its volume counts the overlapping parts more than once, so it isn't valid.

Pure numpy (no QGIS imports). Method:
  * broad phase: triangles binned on a uniform grid; only triangles sharing a cell with overlapping boxes
    are compared;
  * narrow phase, by how much of the pair is shared:
      - nothing or one corner shared: where the two planes meet, the stretches of that line inside each
        triangle overlap by more than a point (the interval test);
      - an edge shared: the two triangles folded flat onto each other (same plane, same side of the edge);
      - in one plane: edges crossing in that plane, or a corner inside the other triangle.
Touching along edges or at corners does not count."""

import numpy as np

EPS = 1e-7          # relative to the mesh size (coordinates are scaled to about 1 first)


def _cells(lo, hi, cell, origin):
    a = np.floor((lo - origin) / cell).astype(np.int64)
    b = np.floor((hi - origin) / cell).astype(np.int64)
    return a, b


def candidate_pairs(v, f, max_pairs=20_000_000):
    """Pairs (i, j), i < j, of triangles whose boxes overlap (grid broad phase)."""
    T = v[f]                                            # (m,3,3)
    lo, hi = T.min(axis=1), T.max(axis=1)
    ext = (hi - lo).max(axis=1)
    span = float((v.max(axis=0) - v.min(axis=0)).max()) or 1.0
    cell = max(float(np.median(ext)) * 1.5, span / 256.0, 1e-12)
    origin = v.min(axis=0)
    a, b = _cells(lo, hi, cell, origin)
    n = b - a + 1
    while int(np.prod(n, axis=1).max()) > 4096:         # a huge triangle: coarser cells
        cell *= 2
        a, b = _cells(lo, hi, cell, origin)
        n = b - a + 1
    cnt = np.prod(n, axis=1)
    tri = np.repeat(np.arange(len(f)), cnt)
    k = np.arange(len(tri)) - np.repeat(np.cumsum(cnt) - cnt, cnt)       # index within the triangle's cells
    nx, ny = n[tri, 0], n[tri, 1]
    cx = a[tri, 0] + k % nx
    cy = a[tri, 1] + (k // nx) % ny
    cz = a[tri, 2] + k // (nx * ny)
    order = np.lexsort((tri, cx, cy, cz))
    cx, cy, cz, tri = cx[order], cy[order], cz[order], tri[order]
    brk = np.flatnonzero((np.diff(cx) != 0) | (np.diff(cy) != 0) | (np.diff(cz) != 0)) + 1
    starts = np.concatenate([[0], brk])
    ends = np.concatenate([brk, [len(tri)]])
    sizes = ends - starts
    pairs = []
    total = 0
    for s, e in zip(starts[sizes > 1], ends[sizes > 1]):
        ids = tri[s:e]
        ii, jj = np.triu_indices(len(ids), 1)
        p = np.column_stack([ids[ii], ids[jj]])
        pairs.append(p)
        total += len(p)
        if total > max_pairs:
            raise MemoryError("too many triangle pairs to check")
    if not pairs:
        return np.zeros((0, 2), np.int64)
    P = np.vstack(pairs)
    P.sort(axis=1)
    P = np.unique(P, axis=0)
    tol = EPS * span
    ok = np.all((lo[P[:, 0]] <= hi[P[:, 1]] + tol) & (lo[P[:, 1]] <= hi[P[:, 0]] + tol), axis=1)
    return P[ok]


def _interval(T, d, D, eps):
    """Stretch (lo, hi) along direction D of where triangle T (k,3,3) meets the other plane; d: its corners'
    distances from that plane."""
    p = np.einsum("ikj,ij->ik", T, D)                    # corners projected on the line
    on = np.abs(d) <= eps
    pts = [np.where(on[:, i], p[:, i], np.nan) for i in range(3)]
    for i in range(3):
        j = (i + 1) % 3
        cr = (d[:, i] * d[:, j] < 0) & ~on[:, i] & ~on[:, j]
        den = np.where(cr, d[:, i] - d[:, j], 1.0)
        pts.append(np.where(cr, p[:, i] + (p[:, j] - p[:, i]) * d[:, i] / den, np.nan))
    P = np.column_stack(pts)
    allnan = np.all(np.isnan(P), axis=1)
    P[allnan] = 0.0
    lo, hi = np.nanmin(P, axis=1), np.nanmax(P, axis=1)
    lo[allnan], hi[allnan] = np.nan, np.nan
    return lo, hi


def _orient2(a, b, c):
    return (b[..., 0] - a[..., 0]) * (c[..., 1] - a[..., 1]) - (b[..., 1] - a[..., 1]) * (c[..., 0] - a[..., 0])


def _coplanar_overlap(TA, TB, shared, eps=EPS):
    """Triangles in one plane (rows): their insides overlap. shared: (k,3,3) bool, TA vertex i == TB vertex j."""
    nrm = np.cross(TA[:, 1] - TA[:, 0], TA[:, 2] - TA[:, 0])
    ax = np.argmax(np.abs(nrm), axis=1)
    keep = np.array([[1, 2], [0, 2], [0, 1]])[ax]                 # drop the dominant axis
    r = np.arange(len(TA))
    A2 = np.stack([TA[r, :, keep[:, 0]], TA[r, :, keep[:, 1]]], axis=2)
    B2 = np.stack([TB[r, :, keep[:, 0]], TB[r, :, keep[:, 1]]], axis=2)
    scale = np.abs(_orient2(A2[:, 0], A2[:, 1], A2[:, 2])) + np.abs(_orient2(B2[:, 0], B2[:, 1], B2[:, 2])) + 1e-300
    tol = eps * scale
    hit = np.zeros(len(TA), bool)
    # edges crossing properly (no shared end)
    for i in range(3):
        p, q = A2[:, i], A2[:, (i + 1) % 3]
        for j in range(3):
            s, t = B2[:, j], B2[:, (j + 1) % 3]
            touch = shared[:, i, j] | shared[:, i, (j + 1) % 3] | shared[:, (i + 1) % 3, j] | \
                shared[:, (i + 1) % 3, (j + 1) % 3]
            d1, d2 = _orient2(p, q, s), _orient2(p, q, t)
            d3, d4 = _orient2(s, t, p), _orient2(s, t, q)
            hit |= ~touch & (((d1 > tol) & (d2 < -tol)) | ((d1 < -tol) & (d2 > tol))) & \
                (((d3 > tol) & (d4 < -tol)) | ((d3 < -tol) & (d4 > tol)))

    def inside(P, T2, own_shared):
        o = np.sign(_orient2(T2[:, 0], T2[:, 1], T2[:, 2]))
        a = _orient2(T2[:, 0], T2[:, 1], P) * o
        b = _orient2(T2[:, 1], T2[:, 2], P) * o
        c = _orient2(T2[:, 2], T2[:, 0], P) * o
        return ~own_shared & (a > tol) & (b > tol) & (c > tol)
    for i in range(3):
        hit |= inside(A2[:, i], B2, shared[:, i, :].any(axis=1))
        hit |= inside(B2[:, i], A2, shared[:, :, i].any(axis=1))
    # (an edge shared, both triangles on the same side of it: folded onto each other)
    return hit


def crossing_pairs(vertices, triangles, eps=EPS):
    """Pairs of triangle indices (i, j) that cross. Degenerate (zero-area) triangles are left out."""
    v = np.asarray(vertices, float).reshape(-1, 3)
    f = np.asarray(triangles, np.int64).reshape(-1, 3)
    if len(f) < 2:
        return np.zeros((0, 2), np.int64)
    c = v.mean(axis=0)
    span = float((v.max(axis=0) - v.min(axis=0)).max()) or 1.0
    v = (v - c) / span                                   # about unit size: eps is relative
    # corners at the same point (unjoined, e.g. a string picked twice) count as one: touching there is no crossing
    _u, first, inv = np.unique(np.round(v / 1e-9).astype(np.int64), axis=0, return_index=True, return_inverse=True)
    f = inv.reshape(-1)[f]
    v = v[first]
    T = v[f]
    area2 = np.linalg.norm(np.cross(T[:, 1] - T[:, 0], T[:, 2] - T[:, 0]), axis=1)
    good = (area2 > 1e-14) & (f[:, 0] != f[:, 1]) & (f[:, 1] != f[:, 2]) & (f[:, 0] != f[:, 2])
    idx = np.flatnonzero(good)
    if len(idx) < 2:
        return np.zeros((0, 2), np.int64)
    P = candidate_pairs(v, f[idx])
    if not len(P):
        return np.zeros((0, 2), np.int64)
    P = idx[P]
    out = []
    CH = 400_000
    for s in range(0, len(P), CH):
        out.append(_narrow(v, f, P[s:s + CH], eps))
    hit = np.concatenate(out)
    return P[hit]


def _narrow(v, f, P, eps):
    FA, FB = f[P[:, 0]], f[P[:, 1]]
    TA, TB = v[FA], v[FB]
    shared = FA[:, :, None] == FB[:, None, :]            # (k,3,3)
    ns = shared.sum(axis=(1, 2))
    hit = np.zeros(len(P), bool)
    nA = np.cross(TA[:, 1] - TA[:, 0], TA[:, 2] - TA[:, 0])
    nA /= np.linalg.norm(nA, axis=1)[:, None]
    nB = np.cross(TB[:, 1] - TB[:, 0], TB[:, 2] - TB[:, 0])
    nB /= np.linalg.norm(nB, axis=1)[:, None]
    dB = np.einsum("ikj,ij->ik", TB - TA[:, :1], nA)      # B's corners from A's plane
    dA = np.einsum("ikj,ij->ik", TA - TB[:, :1], nB)
    sz = np.maximum(np.abs(TA - TA.mean(axis=1, keepdims=True)).max(axis=(1, 2)),
                    np.abs(TB - TB.mean(axis=1, keepdims=True)).max(axis=(1, 2)))
    planar = (np.abs(dB).max(axis=1) <= 1e-6 * sz) & (np.abs(dA).max(axis=1) <= 1e-6 * sz)

    # --- an edge shared: folded flat onto each other (same plane, opposite corners on the same side)
    hit[ns >= 3] = True                      # the same three corners: one triangle lying on the other
    m2 = ns == 2
    if m2.any():
        k = np.flatnonzero(m2)
        oa = (~shared[k].any(axis=2)).argmax(axis=1)                     # A's corner not shared
        ob = (~shared[k].any(axis=1)).argmax(axis=1)
        pa, pb = TA[k, oa], TB[k, ob]
        # folded: the far corners lie on the same side of the shared edge, in (nearly) the same plane
        sa = np.sort(FA[k][shared[k].any(axis=2)].reshape(-1, 2), axis=1)
        e0, e1 = v[sa[:, 0]], v[sa[:, 1]]
        ed = e1 - e0
        ed /= np.linalg.norm(ed, axis=1)[:, None]
        wa = (pa - e0) - np.einsum("ij,ij->i", pa - e0, ed)[:, None] * ed
        wb = (pb - e0) - np.einsum("ij,ij->i", pb - e0, ed)[:, None] * ed
        cosw = np.einsum("ij,ij->i", wa, wb) / (np.linalg.norm(wa, axis=1) * np.linalg.norm(wb, axis=1) + 1e-300)
        hit[k] = cosw > np.cos(np.radians(1.0))                           # within 1 degree: folded over

    # --- not in one plane, nothing or one corner shared: the two triangles' stretches of the line where their
    # planes meet overlap by more than a point (interval test)
    mn = ~planar & (ns <= 1)
    if mn.any():
        k = np.flatnonzero(mn)
        # (lengths in units of the pair's own size: small triangles are judged as finely as large ones)
        zk = sz[k][:, None]
        dAk, dBk = dA[k] / zk, dB[k] / zk
        sep = (np.all(dBk > eps, axis=1) | np.all(dBk < -eps, axis=1) |
               np.all(dAk > eps, axis=1) | np.all(dAk < -eps, axis=1))
        k, dAk, dBk = k[~sep], dAk[~sep], dBk[~sep]
        if len(k):
            D = np.cross(nA[k], nB[k])
            Dn = np.linalg.norm(D, axis=1)
            ok = Dn > 1e-9
            k, D, dAk, dBk = k[ok], D[ok] / Dn[ok][:, None], dAk[ok], dBk[ok]
            zk = sz[k][:, None, None]
            ia = _interval(TA[k] / zk, dAk, D, eps)
            ib = _interval(TB[k] / zk, dBk, D, eps)
            ov = np.minimum(ia[1], ib[1]) - np.maximum(ia[0], ib[0])
            hit[k] = np.nan_to_num(ov, nan=-1.0) > 1e-5

    # --- in one plane (nothing or one corner shared): overlapping insides
    mp = planar & (ns <= 1)
    if mp.any():
        k = np.flatnonzero(mp)
        hit[k] = _coplanar_overlap(TA[k], TB[k], shared[k], eps)
    return hit


def crossing_report(vertices, triangles):
    """(number of crossing pairs, indices of the triangles involved)."""
    try:
        P = crossing_pairs(vertices, triangles)
    except MemoryError:
        return None, np.zeros(0, np.int64)
    return len(P), np.unique(P)
