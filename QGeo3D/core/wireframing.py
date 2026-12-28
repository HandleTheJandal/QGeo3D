# -*- coding: utf-8 -*-
"""Wireframing: link strings on successive sections into a triangulated solid.

Pure numpy (no QGIS imports) so it can be unit-tested outside QGIS.

Method (Micromine/Datamine-style "link strings"):
  * Each string is a polyline in 3D. Closed outlines are treated as rings.
  * Successive strings are linked pairwise with the shortest-diagonal rule: walk both
    strings together and, at each step, add the triangle whose new diagonal is shorter.
    Diagonals are compared in centroid/scale-normalised coordinates, so outlines of
    different size or position still link sensibly.
  * Rings are aligned first: same winding (Newell normals agree) and B's start vertex is
    the one nearest A's start in normalised coordinates.
  * End caps: ear clipping of each end ring in its best-fit plane.
  * Finally faces are made consistently wound and outward facing (positive volume).
"""

import numpy as np

from .mesh import Mesh


# ------------------------------------------------------------------ strings
def clean_string(pts, closed=None, close_tol=1e-3):
    """Drop consecutive duplicates. Returns (pts, closed). A string is closed if its
    first and last vertices coincide (then the duplicate is dropped) or closed=True."""
    p = np.asarray(pts, dtype=np.float64).reshape(-1, 3)
    keep = np.ones(len(p), dtype=bool)
    keep[1:] = np.linalg.norm(np.diff(p, axis=0), axis=1) > close_tol
    p = p[keep]
    is_closed = len(p) > 2 and np.linalg.norm(p[0] - p[-1]) <= close_tol
    if is_closed:
        p = p[:-1]
    if closed is not None:
        is_closed = bool(closed) and len(p) >= 3
    return p, is_closed


def newell_normal(ring):
    """Area-weighted normal of a (closed) ring; length = 2 x area."""
    r = ring - ring.mean(axis=0)
    nxt = np.roll(r, -1, axis=0)
    return np.array([
        np.sum((r[:, 1] - nxt[:, 1]) * (r[:, 2] + nxt[:, 2])),
        np.sum((r[:, 2] - nxt[:, 2]) * (r[:, 0] + nxt[:, 0])),
        np.sum((r[:, 0] - nxt[:, 0]) * (r[:, 1] + nxt[:, 1])),
    ])


def _normalised(p):
    c = p.mean(axis=0)
    s = np.sqrt(((p - c) ** 2).sum(axis=1).mean()) or 1.0
    return (p - c) / s


def align_rings(a, b):
    """Return b re-ordered to match a: same winding and nearest start vertex."""
    if np.dot(newell_normal(a), newell_normal(b)) < 0:
        b = b[::-1].copy()
    na, nb = _normalised(a), _normalised(b)
    start = int(np.argmin(np.linalg.norm(nb - na[0], axis=1)))
    return np.roll(b, -start, axis=0)


def align_open(a, b):
    """Return b possibly reversed so that its ends match a's ends."""
    same = np.linalg.norm(a[0] - b[0]) + np.linalg.norm(a[-1] - b[-1])
    flip = np.linalg.norm(a[0] - b[-1]) + np.linalg.norm(a[-1] - b[0])
    return b[::-1].copy() if flip < same else b


# ------------------------------------------------------------------- linking
def link_pair(a, b, closed, ia0=0, ib0=0):
    """Shortest-diagonal triangulation between strings a (n,3) and b (m,3).
    Vertex indices are offset by ia0 / ib0. Returns list of (i, j, k) triangles."""
    n, m = len(a), len(b)
    na, nb = _normalised(a), _normalised(b)
    # walk index sequences (rings repeat their first vertex at the end)
    sa = list(range(n)) + ([0] if closed else [])
    sb = list(range(m)) + ([0] if closed else [])
    i = j = 0
    tris = []
    while i < len(sa) - 1 or j < len(sb) - 1:
        if i == len(sa) - 1:
            adv_a = False
        elif j == len(sb) - 1:
            adv_a = True
        else:
            d_a = np.linalg.norm(na[sa[i + 1]] - nb[sb[j]])     # diagonal if we advance on A
            d_b = np.linalg.norm(na[sa[i]] - nb[sb[j + 1]])     # diagonal if we advance on B
            adv_a = d_a <= d_b
        if adv_a:
            tris.append((ia0 + sa[i], ia0 + sa[i + 1], ib0 + sb[j]))
            i += 1
        else:
            tris.append((ia0 + sa[i], ib0 + sb[j + 1], ib0 + sb[j]))
            j += 1
    return tris


# ---------------------------------------------------------------------- caps
def _plane_basis(ring, normal=None):
    n = newell_normal(ring) if normal is None else np.asarray(normal, float).copy()
    nn = np.linalg.norm(n)
    if nn == 0:
        raise ValueError("Degenerate (zero-area) outline - cannot cap")
    n /= nn
    u = np.cross(n, [0, 0, 1.0]) if abs(n[2]) < 0.9 else np.cross(n, [1.0, 0, 0])
    u /= np.linalg.norm(u)
    v = np.cross(n, u)
    return u, v


def _area2(p):
    x, y = p[:, 0], p[:, 1]
    return np.sum(x * np.roll(y, -1) - np.roll(x, -1) * y)


def _same(p, q, eps=1e-9):
    return abs(p[0] - q[0]) <= eps and abs(p[1] - q[1]) <= eps


def ear_clip(ring, normal=None, strict=False):
    """Triangulate a simple polygon (3D ring, roughly planar), seen along normal (default: its own). Returns
    list of local index triples, wound the same way as the ring. strict: raise ValueError when the outline,
    seen that way, crosses itself (instead of fanning the rest, which overlaps)."""
    n = len(ring)
    if n < 3:
        return []
    u, v = _plane_basis(ring, normal)
    c = ring.mean(axis=0)
    p2 = np.column_stack([(ring - c) @ u, (ring - c) @ v])
    ccw = _area2(p2) > 0
    idx = list(range(n))
    if not ccw:
        idx.reverse()

    def cross(o, a, b):
        return (a[0] - o[0]) * (b[1] - o[1]) - (a[1] - o[1]) * (b[0] - o[0])

    def inside(pt, a, b, c_):
        return cross(a, b, pt) >= 0 and cross(b, c_, pt) >= 0 and cross(c_, a, pt) >= 0

    tris = []
    guard = 0
    while len(idx) > 3 and guard < 10 * n * n:
        guard += 1
        k = len(idx)
        clipped = False
        for t in range(k):
            i0, i1, i2 = idx[(t - 1) % k], idx[t], idx[(t + 1) % k]
            a, b, c_ = p2[i0], p2[i1], p2[i2]
            if cross(a, b, c_) <= 1e-12:          # reflex or collinear
                continue
            if any(inside(p2[q], a, b, c_) for q in idx if q not in (i0, i1, i2) and
                   not (_same(p2[q], a) or _same(p2[q], b) or _same(p2[q], c_))):
                continue
            tris.append((i0, i1, i2))
            idx.pop(t)
            clipped = True
            break
        if not clipped and strict:
            raise ValueError("the outline crosses itself seen from this side")
        if not clipped:            # self-intersecting / numerically awkward: fan the rest
            for t in range(1, len(idx) - 1):
                tris.append((idx[0], idx[t], idx[t + 1]))
            idx = []
            break
    if len(idx) == 3:
        tris.append(tuple(idx))
    if not ccw:                    # restore the ring's own winding
        tris = [(a, c_, b) for a, b, c_ in tris]
    return tris


# --------------------------------------------------------------- orientation
def orient_consistently(tris):
    """Flip triangles so that neighbours share edges in opposite directions (BFS per
    connected component). Returns new (k,3) array."""
    f = np.asarray(tris, dtype=np.int64).copy()
    edge_faces = {}
    for fi, (a, b, c) in enumerate(f):
        for e in ((a, b), (b, c), (c, a)):
            edge_faces.setdefault(frozenset(e), []).append(fi)
    seen = np.zeros(len(f), dtype=bool)
    for start in range(len(f)):
        if seen[start]:
            continue
        seen[start] = True
        stack = [start]
        while stack:
            fi = stack.pop()
            a, b, c = f[fi]
            for e in ((a, b), (b, c), (c, a)):
                for fj in edge_faces[frozenset(e)]:
                    if fj == fi or seen[fj]:
                        continue
                    x, y, z = f[fj]
                    directed = {(x, y), (y, z), (z, x)}
                    if e in directed:            # same direction -> flip neighbour
                        f[fj] = (x, z, y)
                    seen[fj] = True
                    stack.append(fj)
    return f


def signed_volume(vertices, tris):
    v = np.asarray(vertices)
    f = np.asarray(tris)
    c = v.mean(axis=0)
    a, b, d = v[f[:, 0]] - c, v[f[:, 1]] - c, v[f[:, 2]] - c
    return float(np.einsum("ij,ij->i", a, np.cross(b, d)).sum() / 6.0)


# ---------------------------------------------------------------------- build
def order_strings(strings):
    """Sort closed outlines along their mean normal (i.e. section by section)."""
    if len(strings) < 3:
        return strings
    normals = []
    for s in strings:
        nrm = newell_normal(s)
        if normals and np.dot(nrm, normals[0]) < 0:
            nrm = -nrm
        normals.append(nrm)
    mean_n = np.sum(normals, axis=0)
    if np.linalg.norm(mean_n) == 0:
        return strings
    keys = [float(np.dot(s.mean(axis=0), mean_n)) for s in strings]
    return [s for _, s in sorted(zip(keys, strings), key=lambda t: t[0])]


def build_wireframe(strings, closed=True, cap=True, sort=True, name="wireframe"):
    """strings: list of (n,3) arrays (map coords, in linking order unless sort=True).
    Returns Mesh (closed solid when closed outlines are capped)."""
    rings = []
    for s in strings:
        p, is_closed = clean_string(s, closed=closed if closed else None)
        if closed and not is_closed:
            raise ValueError("String has fewer than 3 points - cannot be a closed outline")
        if len(p) < 2:
            raise ValueError("String has fewer than 2 points")
        rings.append(p)
    if len(rings) < 2:
        raise ValueError("Select at least two strings to link")
    if closed and sort:
        rings = order_strings(rings)

    # align each ring to its predecessor
    for k in range(1, len(rings)):
        rings[k] = align_rings(rings[k - 1], rings[k]) if closed else align_open(rings[k - 1], rings[k])

    verts, tris, base = [], [], []
    off = 0
    for r in rings:
        base.append(off)
        verts.append(r)
        off += len(r)
    verts = np.vstack(verts)

    notes = []
    tris = _link_and_cap(rings, closed, closed and cap, base, verts, notes)

    f = orient_consistently(tris)
    if closed and cap and signed_volume(verts, f) < 0:
        f = f[:, [0, 2, 1]]
    mesh = Mesh(verts, f, name=name)
    mesh.build_notes = notes
    return mesh


def _link_and_cap(rings, closed, cap, base, V, notes, labels=None, ties=None, chords=None):
    """End caps first (each clean in itself), then the links, each kept clear of the caps and the links before
    it - so the walls are chosen to fit the ends. Then up to two more passes: a link or cap still crossing is
    chosen again with everything else in place. Notes say what still crosses at the end."""
    from .crossings import crossing_pairs
    lab = labels or [str(k + 1) for k in range(len(rings))]
    nb_of = {0: 1, len(rings) - 1: len(rings) - 2}
    ties = ties or {}
    chords = chords or {}
    caps = {}
    if cap:
        for k in (0, len(rings) - 1):
            loc, _u, _s, _c = cap_best(rings[k], chords.get(k, ()), toward=rings[nb_of[k]].mean(axis=0))
            caps[k] = [(base[k] + a, base[k] + b, base[k] + c) for a, b, c in loc]
    links, tied = [], set()
    for k in range(len(rings) - 1):
        if ties.get(k):                                       # tie lines decide this link
            t, note = link_tied(rings[k], rings[k + 1], ties[k], closed, base[k], base[k + 1])
            if t is not None:
                links.append(t)
                tied.add(k)
                continue
            notes.append(f"strings {lab[k]} - {lab[k + 1]}: {note}")
        done = [t for L in links for t in L] + [t for c in caps.values() for t in c]
        t, _clean = link_best(rings[k], rings[k + 1], closed, base[k], base[k + 1], V, done)
        links.append(t)

    def parts():
        out = [("link", k, links[k]) for k in range(len(links))] + [("cap", k, caps[k]) for k in caps]
        return out

    def crossing_parts():
        ps = parts()
        F, owner = [], []
        for pi, (_kind, _k, tt) in enumerate(ps):
            F += tt
            owner += [pi] * len(tt)
        if not F:
            return set()
        P = crossing_pairs(V, np.array(F, np.int64))
        own = np.array(owner)
        return {int(x) for x in own[P.ravel()]} if len(P) else set()

    for _pass in range(2):
        bad = crossing_parts()
        if not bad:
            break
        ps = parts()
        for pi in sorted(bad):
            kind, k, _tt = ps[pi]
            if kind == "link" and k in tied:                  # the user's ties stand
                continue
            rest = [t for qi, (_kd, _kk, tt) in enumerate(parts()) if qi != pi for t in tt]
            if kind == "link":
                t, _c = link_best(rings[k], rings[k + 1], closed, base[k], base[k + 1], V, rest)
                links[k] = t
            else:
                loc, _u, _s, _c = cap_best(rings[k], chords.get(k, ()), V, rest, toward=rings[nb_of[k]].mean(axis=0))
                caps[k] = [(base[k] + a, base[k] + b, base[k] + c) for a, b, c in loc]
    ps = parts()
    for pi in sorted(crossing_parts()):
        kind, k, _tt = ps[pi]
        if kind == "link":
            notes.append(f"the link between strings {lab[k]} and {lab[k + 1]} has crossing triangles "
                         + ("(as the tie lines make it - check them)" if k in tied else
                            "(no clean way to join them was found - add a string between them, or tie lines)"))
        else:
            notes.append(f"the end at string {lab[k]} could not be closed without crossing triangles")
    return [t for _kd, _k, tt in ps for t in tt]


def _link_all(rings, closed, base, V, notes, labels=None, others=()):
    """Link consecutive strings with the optimal, crossing-free tiling (each also kept clear of the links
    before it). Links that can't be made clean are noted."""
    tris = []
    for k in range(len(rings) - 1):
        t, clean = link_best(rings[k], rings[k + 1], closed, base[k], base[k + 1], V, tris + list(others))
        if not clean:
            la = labels[k] if labels else k + 1
            lb = labels[k + 1] if labels else k + 2
            notes.append(f"the link between strings {la} and {lb} has crossing triangles (no clean way to join "
                         "them was found - add a string between them or tie lines)")
        tris += t
    return tris


# ------------------------------------------------------------------- slicing
# ====================================================================== general solids
# Several outlines per section (branching), outlines inside outlines (holes) and tie lines.

def _plane2d(rings):
    """Common 2D basis for rings of one section: (origin, u, v)."""
    n = np.sum([newell_normal(r) for r in rings], axis=0)
    if np.linalg.norm(n) == 0:
        n = np.array([0, 0, 1.0])
    n = n / np.linalg.norm(n)
    u = np.cross(n, [0, 0, 1.0]) if abs(n[2]) < 0.9 else np.cross(n, [1.0, 0, 0])
    u /= np.linalg.norm(u)
    v = np.cross(n, u)
    return np.vstack(rings).mean(axis=0), u, v


def _in_poly(pt, poly):
    x, y = pt
    inside = False
    n = len(poly)
    for i in range(n):
        x1, y1 = poly[i]
        x2, y2 = poly[(i + 1) % n]
        if (y1 > y) != (y2 > y) and x < (x2 - x1) * (y - y1) / ((y2 - y1) or 1e-300) + x1:
            inside = not inside
    return inside


def group_sections(rings, tol=None):
    """Closed rings -> [[ring, ...] per section], sections in order along the mean normal."""
    normals = []
    for r in rings:
        nrm = newell_normal(r)
        if normals and np.dot(nrm, normals[0]) < 0:
            nrm = -nrm
        normals.append(nrm)
    mean_n = np.sum(normals, axis=0)
    mean_n = mean_n / (np.linalg.norm(mean_n) or 1.0)
    keys = np.array([float(np.dot(r.mean(axis=0), mean_n)) for r in rings])
    span = keys.max() - keys.min() if len(keys) else 0
    tol = tol if tol is not None else max(0.05, 0.002 * span)
    order = np.argsort(keys)
    groups, last = [], None
    for i in order:
        if last is None or keys[i] - last > tol:
            groups.append([])
        groups[-1].append(rings[i])
        last = keys[i]
    return groups


def nest(section_rings):
    """[(outer ring, [hole rings])] for one section: a ring inside another ring is its hole."""
    o, u, v = _plane2d(section_rings)
    p2 = [np.column_stack([(r - o) @ u, (r - o) @ v]) for r in section_rings]
    parent = [None] * len(section_rings)
    area = [abs(_area2(p)) for p in p2]
    for i in range(len(section_rings)):
        best = None
        for j in range(len(section_rings)):
            if i != j and area[j] > area[i] and _in_poly(p2[i].mean(axis=0), p2[j]):
                if best is None or area[j] < area[best]:
                    best = j
        parent[i] = best
    out = []
    for i, r in enumerate(section_rings):
        if parent[i] is None:
            out.append((r, [section_rings[k] for k in range(len(section_rings)) if parent[k] == i]))
        elif parent[parent[i]] is not None:
            raise ValueError("Islands inside holes are not supported - link those outlines separately")
    return out


def _insert_at(ring, p, tol):
    """Index of ring vertex at p, inserting p on the nearest edge when no vertex is within tol."""
    d = np.linalg.norm(ring - p, axis=1)
    k = int(np.argmin(d))
    if d[k] <= tol:
        return ring, k
    n = len(ring)
    best, bt, bk = None, 0.0, 0
    for i in range(n):
        a, b = ring[i], ring[(i + 1) % n]
        ab = b - a
        t = float(np.clip(np.dot(p - a, ab) / (np.dot(ab, ab) or 1e-300), 0, 1))
        dd = np.linalg.norm(a + t * ab - p)
        if best is None or dd < best:
            best, bt, bk = dd, t, i
    q = ring[bk] + bt * (ring[(bk + 1) % n] - ring[bk])
    return np.insert(ring, bk + 1, q, axis=0), bk + 1


def link_with_ties(a, b, ties, ia0, ib0):
    """Link rings a, b (aligned) through tie point pairs [(ia, ib)]: each stretch between consecutive
    ties is linked on its own, so every tie becomes an edge of the wireframe."""
    if not ties:
        return None                                      # (caller links it the optimal way)
    n, m = len(a), len(b)
    ties = sorted(set(ties))
    tris = []
    for k in range(len(ties)):
        i0, j0 = ties[k]
        i1, j1 = ties[(k + 1) % len(ties)]
        la = (i1 - i0) % n or n
        lb = (j1 - j0) % m or m
        sa = [(i0 + t) % n for t in range(la + 1)]
        sb = [(j0 + t) % m for t in range(lb + 1)]
        tris += _link_index_paths(a, b, sa, sb, ia0, ib0)
    return tris


def _link_index_paths(a, b, sa, sb, ia0, ib0):
    """Shortest-diagonal walk along index paths sa (into a) and sb (into b)."""
    na, nb = _normalised(a), _normalised(b)
    i = j = 0
    tris = []
    while i < len(sa) - 1 or j < len(sb) - 1:
        if i == len(sa) - 1:
            adv_a = False
        elif j == len(sb) - 1:
            adv_a = True
        else:
            adv_a = np.linalg.norm(na[sa[i + 1]] - nb[sb[j]]) <= np.linalg.norm(na[sa[i]] - nb[sb[j + 1]])
        if adv_a:
            tris.append((ia0 + sa[i], ia0 + sa[i + 1], ib0 + sb[j]))
            i += 1
        else:
            tris.append((ia0 + sa[i], ib0 + sb[j + 1], ib0 + sb[j]))
            j += 1
    return [t for t in tris if len(set(t)) == 3]


def cap_with_holes(outer, holes, base_outer, base_holes):
    """Triangles of a planar cap with holes: each hole is bridged into the outer ring (nearest vertex
    pair) and the merged ring ear-clipped. Returns triangles in global indices."""
    ring = [(base_outer + i, outer[i]) for i in range(len(outer))]
    for h, bh in sorted(zip(holes, base_holes), key=lambda t: -float(np.max(t[0][:, 0]))):
        if np.dot(newell_normal(h), newell_normal(outer)) > 0:      # holes run the other way round
            h = h[::-1]
            idx_h = [bh + (len(h) - 1 - i) for i in range(len(h))]
        else:
            idx_h = [bh + i for i in range(len(h))]
        pts = np.array([p for _i, p in ring])
        best = None
        for hi, hp in enumerate(h):
            d = np.linalg.norm(pts - hp, axis=1)
            k = int(np.argmin(d))
            if best is None or d[k] < best[0]:
                best = (d[k], k, hi)
        _d, k, hi = best
        hole_seq = [(idx_h[(hi + t) % len(h)], h[(hi + t) % len(h)]) for t in range(len(h) + 1)]
        ring = ring[:k + 1] + hole_seq + ring[k:]
    pts = np.array([p for _i, p in ring])
    ids = [i for i, _p in ring]
    # tiny inward nudge of duplicated bridge vertices keeps the ear clipper's inside test honest
    local = ear_clip(pts)
    return [(ids[a], ids[b], ids[c]) for a, b, c in local if len({ids[a], ids[b], ids[c]}) == 3]


def branch_cut(parent, kids):
    """Where the parent outline is cut for a 1 -> 2 branch: the two points where the line half way
    between the children (perpendicular to the line joining their centres, in the section plane)
    crosses the parent. Returns (parent with those points inserted, index a, index b)."""
    if len(kids) != 2:
        raise ValueError("Branching into more than two outlines: link it in steps (one split at a time)")
    o, u, v = _plane2d([parent] + list(kids))
    def to2(P):
        return np.column_stack([(P - o) @ u, (P - o) @ v])
    c1, c2 = to2(kids[0]).mean(axis=0), to2(kids[1]).mean(axis=0)
    d = c2 - c1
    if np.linalg.norm(d) == 0:
        raise ValueError("Branch: the two outlines have the same centre")
    mid = (c1 + c2) / 2
    p2 = to2(parent)
    f = (p2 - mid) @ d                      # signed side of the dividing line
    n = len(parent)
    cross = []
    for k in range(n):
        a, b = f[k], f[(k + 1) % n]
        if a == 0:
            cross.append((k, 0.0))
        elif a * b < 0:
            cross.append((k, a / (a - b)))
    if len(cross) != 2:
        raise ValueError(f"Branch: the dividing line crosses the parent outline {len(cross)} times - "
                         "add tie lines or link in steps")
    pts = []
    for k, t in cross:
        pts.append((k, parent[k] + t * (parent[(k + 1) % n] - parent[k]), t))
    out = parent.copy()
    idx = []
    for k, q, t in sorted(pts, key=lambda x: -x[0]):    # insert from the back so indices stay valid
        if t == 0.0:
            idx.append(k)
            continue
        out = np.insert(out, k + 1, q, axis=0)
        idx = [x + 1 if x > k else x for x in idx]
        idx.append(k + 1)
    ia, ib = sorted(idx)
    return out, ia, ib


def branch(parent, kids, pbase, kbases, verts, ia, ib, n_chord=3):
    """Link a parent outline (already cut at ia, ib by branch_cut) to two child outlines. Each half of the
    parent is closed by a chord (its middle points raised half way to the children) and linked to the
    child on its side; the chord is shared by both halves, so the crotch is watertight."""
    n = len(parent)
    kc = np.vstack(kids).mean(axis=0)
    pc = parent.mean(axis=0)
    nrm = newell_normal(parent)
    nrm = nrm / (np.linalg.norm(nrm) or 1.0)
    lift = float(np.dot(kc - pc, nrm)) / 2.0
    qa, qb = parent[ia], parent[ib]
    chord = []
    for t in np.linspace(0, 1, n_chord + 2)[1:-1]:
        q = qa + t * (qb - qa) + lift * nrm
        chord.append(len(verts))
        verts.append(q)
    path1 = [(ia + t) % n for t in range(((ib - ia) % n) + 1)]       # ia -> ib
    path2 = [(ib + t) % n for t in range(((ia - ib) % n) + 1)]       # ib -> ia
    def V(gi):
        return np.asarray(verts[gi], float)
    pieces = [([pbase + i for i in path1] + chord[::-1]),             # closes ib -> ... -> ia
              ([pbase + i for i in path2] + chord)]                   # closes ia -> ... -> ib
    cents = [np.mean([V(g) for g in pc_], axis=0) for pc_ in pieces]
    k0 = int(np.argmin([np.linalg.norm(cents[0] - k.mean(axis=0)) for k in kids]))
    order = [k0, 1 - k0]
    tris = []
    for piece, ki in zip(pieces, order):
        P = np.array([V(g) for g in piece])
        child = kids[ki]
        c = align_rings(P, child)
        cidx = [kbases[ki] + int(np.argmin(np.linalg.norm(child - q, axis=1))) for q in c]
        sa = list(range(len(P))) + [0]
        sb = list(range(len(c))) + [0]
        for t in _link_index_paths(P, c, sa, sb, 0, 10 ** 6):
            tris.append(tuple(piece[x] if x < 10 ** 6 else cidx[x - 10 ** 6] for x in t))
    return tris


def build_solid(strings, ties=(), name="wireframe", cap=True, tie_tol=None):
    """General solid from closed outlines: several per section (branching 1 -> n), holes (outlines
    inside outlines) and tie lines (2-point strings joining outlines on neighbouring sections)."""
    rings = []
    for st in strings:
        p, ok = clean_string(st, closed=True)
        if not ok:
            raise ValueError("Outlines must be closed (3 or more points)")
        rings.append(p)
    groups = group_sections(rings)
    if len(groups) < 2:
        raise ValueError("The outlines all lie on one section - nothing to link")
    secs = [[[o, list(hs)] for o, hs in nest(g)] for g in groups]     # mutable: [outer, holes]
    span = np.ptp(np.vstack(rings), axis=0).max() or 1.0
    tol = tie_tol or 0.02 * span

    # 1. tie lines: put their end points into the outlines (as vertices) before anything is linked
    tie_pts = []                               # [(sec, outer idx, point), (sec, outer idx, point)]
    for t in ties:
        t = np.asarray(t, float).reshape(-1, 3)
        ends = []
        for p in (t[0], t[-1]):
            best = None
            for si, sec in enumerate(secs):
                for oi, (o, _h) in enumerate(sec):
                    d = float(np.min(np.linalg.norm(o - p, axis=1)))
                    e = float(min(np.linalg.norm(np.cross(o[(k + 1) % len(o)] - o[k], o[k] - p)) /
                                  (np.linalg.norm(o[(k + 1) % len(o)] - o[k]) or 1e-300) for k in range(len(o))))
                    d = min(d, e)
                    if best is None or d < best[0]:
                        best = (d, si, oi)
            if best is not None and best[0] <= tol:
                ends.append((best[1], best[2], p))
        if len(ends) == 2 and abs(ends[0][0] - ends[1][0]) == 1:
            for si, oi, p in ends:
                o, h = secs[si][oi]
                o, _k = _insert_at(o, p, tol * 0.02)
                secs[si][oi] = [o, h]
            tie_pts.append(tuple(sorted(ends, key=lambda e: e[0])))

    # 2. branches: cut each parent outline where its two children divide (before anything is linked)
    cuts = {}
    for s_ in range(len(secs) - 1):
        A, B = secs[s_], secs[s_ + 1]
        if (len(A) == 1) != (len(B) == 1):
            if any(h for _o, h in A) or any(h for _o, h in B):
                raise ValueError("Branching outlines with holes are not supported")
            ps, kids = (s_, [o for o, _h in B]) if len(A) == 1 else (s_ + 1, [o for o, _h in A])
            if ps in cuts.values() or any(c[0] == ps for c in cuts.values()):
                raise ValueError("An outline branches on both sides - link it in steps")
            out, ia, ib = branch_cut(secs[ps][0][0], kids)
            secs[ps][0][0] = out
            cuts[s_] = (ps, ia, ib)

    verts, base = [], {}

    def add(r):
        k = id(r)
        if k not in base:
            base[k] = len(verts)
            verts.extend(list(r))
        return base[k]

    tris, linked, notes = [], set(), []
    for s in range(len(secs) - 1):
        A, B = secs[s], secs[s + 1]
        if s in cuts:                                           # 1 -> 2 or 2 -> 1: branch
            ps, ia, ib = cuts[s]
            parent = secs[ps][0][0]
            kids = [o for o, _h in (B if ps == s else A)]
            pb = add(parent)
            kb = [add(k) for k in kids]
            tris += branch(parent, kids, pb, kb, verts, ia, ib)
            linked |= {(s, i, +1) for i in range(len(A))} | {(s + 1, j, -1) for j in range(len(B))}
            continue
        ca = [o.mean(axis=0) for o, _h in A]
        cb = [o.mean(axis=0) for o, _h in B]
        pairs, used = [], set()
        for i in np.argsort([min(np.linalg.norm(c - d) for d in cb) for c in ca]):
            j = min((j for j in range(len(B)) if j not in used), key=lambda j: np.linalg.norm(ca[i] - cb[j]),
                    default=None)
            if j is not None:
                used.add(j)
                pairs.append((int(i), j))
        for i, j in pairs:
            oa, ha = A[i]
            ob, hb = B[j]
            if id(ob) not in base:                    # not linked yet: free to re-order
                ob = align_rings(oa, ob)
                B[j] = [ob, hb]
            a0, b0 = add(oa), add(ob)
            tie_idx = []
            for (s1, o1, p1), (s2, o2, p2) in tie_pts:
                if s1 == s and o1 == i and s2 == s + 1 and o2 == j:
                    tie_idx.append((int(np.argmin(np.linalg.norm(oa - p1, axis=1))),
                                    int(np.argmin(np.linalg.norm(ob - p2, axis=1)))))
            lt = link_with_ties(oa, ob, tie_idx, a0, b0)
            if lt is None:
                lt, clean = link_best(oa, ob, True, a0, b0, np.array(verts, float), tris)
                if not clean:
                    notes.append(f"outlines on sections {s + 1} and {s + 2} could not be linked without crossing "
                                 "triangles - add tie lines or a string between them")
            tris += lt
            used_h = set()
            for h in ha:
                k = min((k for k in range(len(hb)) if k not in used_h),
                        key=lambda k: np.linalg.norm(h.mean(axis=0) - hb[k].mean(axis=0)), default=None)
                if k is None:
                    continue
                used_h.add(k)
                if id(hb[k]) not in base:
                    hb[k] = align_rings(h, hb[k])
                ha0, hb0 = add(h), add(hb[k])
                lt, clean = link_best(h, hb[k], True, ha0, hb0, np.array(verts, float), tris)
                if not clean:
                    notes.append(f"holes on sections {s + 1} and {s + 2} could not be linked without crossing triangles")
                tris += lt
                linked |= {("h", id(h), +1), ("h", id(hb[k]), -1)}
            linked |= {(s, i, +1), (s + 1, j, -1)}
    if cap:
        for s, sec in enumerate(secs):
            for i, (o, hs) in enumerate(sec):
                if (s, i, -1) not in linked and (s, i, +1) not in linked:
                    continue                           # an outline linked to nothing: leave it out
                for side in (-1, +1):
                    if (s, i, side) not in linked:
                        tris += cap_with_holes(o, hs, add(o), [add(h) for h in hs])
                    else:                              # a hole that stops inside the solid is closed off
                        for h in hs:
                            if ("h", id(h), side) not in linked:
                                hb_ = add(h)
                                tris += [(hb_ + a, hb_ + b, hb_ + c) for a, b, c in ear_clip(h)]
    V = np.array(verts, float)
    f = orient_consistently(tris)
    if signed_volume(V, f) < 0:
        f = f[:, [0, 2, 1]]
    mesh = Mesh(V, f, name=name)
    mesh.build_notes = notes
    return mesh


# ================================================================ link strings one by one
# Strings picked in order, each linked to the one before. Triangles follow both strings at the same
# proportion of their length ("equal proportion" linking), so they fan along each string instead of
# jumping to whichever vertex happens to be nearest.

def arc_fractions(p, closed):
    """Cumulative length along a string as a fraction of its total (len(p)+1 values for a ring)."""
    q = np.vstack([p, p[:1]]) if closed else p
    d = np.concatenate([[0.0], np.cumsum(np.linalg.norm(np.diff(q, axis=0), axis=1))])
    return d / (d[-1] or 1.0)


def points_at(p, t, closed):
    """Points at length fractions t along string p."""
    q = np.vstack([p, p[:1]]) if closed else p
    f = arc_fractions(p, closed)
    return np.column_stack([np.interp(t, f, q[:, k]) for k in range(3)])


def align_proportional(a, b, closed):
    """b re-started / reversed so that points at the same fraction of length on a and b correspond best
    (compared about each string's own centre, so an offset between them does not matter)."""
    A = a - a.mean(axis=0)
    ta = arc_fractions(a, closed)[:len(a)]
    if closed:
        cands = [np.roll(bb, -s, axis=0) for bb in (b, b[::-1]) for s in range(len(b))]
    else:
        cands = [b, b[::-1]]
    best, bc = None, None
    for c in cands:
        cost = float(np.sum((points_at(c - c.mean(axis=0), ta, closed) - A) ** 2))
        if best is None or cost < best - 1e-12:
            best, bc = cost, c
    return np.ascontiguousarray(bc)


def link_proportional(a, b, closed, ia0=0, ib0=0):
    """Triangles between aligned strings a and b advancing along each by proportion of length."""
    n, m = len(a), len(b)
    fa, fb = arc_fractions(a, closed), arc_fractions(b, closed)
    sa = list(range(n)) + ([0] if closed else [])
    sb = list(range(m)) + ([0] if closed else [])
    i = j = 0
    tris = []
    while i < len(sa) - 1 or j < len(sb) - 1:
        if i == len(sa) - 1:
            adv_a = False
        elif j == len(sb) - 1:
            adv_a = True
        elif abs(fa[i + 1] - fb[j + 1]) < 1e-9:               # level: take the shorter diagonal
            adv_a = np.linalg.norm(a[sa[i + 1]] - b[sb[j]]) <= np.linalg.norm(a[sa[i]] - b[sb[j + 1]])
        else:
            adv_a = fa[i + 1] < fb[j + 1]
        if adv_a:
            tris.append((ia0 + sa[i], ia0 + sa[i + 1], ib0 + sb[j]))
            i += 1
        else:
            tris.append((ia0 + sa[i], ib0 + sb[j + 1], ib0 + sb[j]))
            j += 1
    return tris


def link_chain(strings, closed_flags, cap=True, name="wireframe", tie_lines=(), labels=None):
    """Link strings in the given order (each to the one before) with the optimal crossing-free tiling.
    strings: list of (n,3) arrays; closed_flags: bool per string (all must agree)."""
    if len(strings) < 2:
        raise ValueError("Pick at least two strings")
    if len(set(bool(c) for c in closed_flags)) > 1:
        raise ValueError("Closed outlines and open strings can't be linked to each other")
    closed = bool(closed_flags[0])
    ss = []
    for st in strings:
        p, ok = clean_string(st, closed=closed)
        if closed and not ok:
            raise ValueError("Outlines need 3 or more points")
        if len(p) < 2:
            raise ValueError("A string has fewer than 2 points")
        ss.append(p)
    for k in range(1, len(ss)):
        ss[k] = align_proportional(ss[k - 1], ss[k], closed)
    verts, base, off = [], [], 0
    for p in ss:
        base.append(off)
        verts.append(p)
        off += len(p)
    V = np.vstack(verts)
    notes = []
    ties, chords, tnotes = match_ties(ss, tie_lines, labels=labels) if len(tie_lines) else ({}, {}, [])
    tris = _link_and_cap(ss, closed, closed and cap, base, V, notes, labels=labels, ties=ties, chords=chords)
    # merge coincident corners (a string picked twice, strings sharing points)
    key, idx, newV = {}, [], []
    for p in V:
        t = tuple(np.round(p, 4))
        if t not in key:
            key[t] = len(newV)
            newV.append(p)
        idx.append(key[t])
    idx = np.array(idx)
    T = [tuple(idx[list(t)]) for t in tris]
    T = [t for t in T if len(set(t)) == 3]
    f = orient_consistently(T)
    V2 = np.array(newV, float)
    if closed and cap and signed_volume(V2, f) < 0:
        f = f[:, [0, 2, 1]]
    mesh = Mesh(V2, f, name=name)
    mesh.build_notes = notes            # warnings: what could not be made clean
    mesh.build_info = tnotes            # how the tie lines were read
    return mesh


def cap_with_chords(ring, chords, normal=None, strict=False):
    """Triangulate a closed outline so that each chord (i, j) - a tie line across the outline between two
    of its vertices - is an edge: the outline is split along the chords and each piece ear-clipped.
    Returns (triangles as local index triples, chords used, chords skipped)."""
    pieces = [list(range(len(ring)))]
    used, skipped = [], []
    for i, j in chords:
        for k, pc in enumerate(pieces):
            if i in pc and j in pc:
                a, b = pc.index(i), pc.index(j)
                if a > b:
                    a, b = b, a
                if b - a < 2 or (a == 0 and b == len(pc) - 1):        # an edge of this piece already
                    skipped.append((i, j))
                    break
                pieces[k:k + 1] = [pc[a:b + 1], pc[b:] + pc[:a + 1]]
                used.append((i, j))
                break
        else:
            skipped.append((i, j))                                    # crosses an earlier chord
    tris = []
    for pc in pieces:
        if len(pc) == 3:
            loc = [(0, 1, 2)]
        else:
            loc = ear_clip(ring[pc], normal, strict)
        tris += [(pc[a], pc[b], pc[c]) for a, b, c in loc]
    return tris, used, skipped


# ================================================================ optimal linking (no crossings)
# The tiling between two strings is chosen as a whole, not triangle by triangle: of all the ways to walk both
# strings together (every start point, both directions), the one with the least triangle area (Fuchs, Kedem &
# Uselton's optimal tiling, found by dynamic programming). The cheapest few are then checked for triangles
# crossing each other or the wireframe built so far, and the cheapest clean one is kept.

def _tri_area(P, Q, R):
    return 0.5 * np.linalg.norm(np.cross(Q - P, R - P), axis=-1)


def _tile_dp(a, b, closed):
    """Minimum-area tiling of a (n,3) and b (m,3), both walked from index 0 (rings wrap back to 0).
    Returns (cost, [(kind, i, j)]) where kind 'a' adds triangle (a_i, a_i+1, b_j), 'b' adds (a_i, b_j+1, b_j)."""
    A = np.vstack([a, a[:1]]) if closed else a
    B = np.vstack([b, b[:1]]) if closed else b
    n, m = len(A), len(B)
    # cost of stepping along a at column j: triangle (A[i-1], A[i], B[j]); along b at row i: (A[i], B[j-1], B[j])
    ca = _tri_area(A[:-1, None, :], A[1:, None, :], B[None, :, :])          # (n-1, m)
    cb = _tri_area(A[:, None, :], B[None, :-1, :], B[None, 1:, :])          # (n, m-1)
    C = np.empty((n, m))
    C[0, 0] = 0.0
    C[0, 1:] = np.cumsum(cb[0])
    for i in range(1, n):
        top = C[i - 1] + ca[i - 1]                       # come down from the row above
        S = np.concatenate([[0.0], np.cumsum(cb[i])])
        C[i] = S + np.minimum.accumulate(top - S)
    # trace back
    i, j, steps = n - 1, m - 1, []
    while i > 0 or j > 0:
        if i > 0 and (j == 0 or abs(C[i, j] - (C[i - 1, j] + ca[i - 1, j])) <= 1e-9 * max(1.0, C[i, j])):
            steps.append(("a", i - 1, j))
            i -= 1
        else:
            steps.append(("b", i, j - 1))
            j -= 1
    steps.reverse()
    return float(C[-1, -1]), steps


def _steps_to_tris(steps, ia, ib, n, m, closed):
    """Triangles in global indices; ia / ib map local walk positions to global vertex numbers."""
    out = []
    for kind, i, j in steps:
        if kind == "a":
            t = (ia[i % n if closed else i], ia[(i + 1) % n if closed else i + 1], ib[j % m if closed else j])
        else:
            t = (ia[i % n if closed else i], ib[(j + 1) % m if closed else j + 1], ib[j % m if closed else j])
        if len(set(t)) == 3:
            out.append(t)
    return out


def tilings(a, b, closed, ia0=0, ib0=0, limit=None):
    """Candidate tilings between strings a and b, cheapest first: [(area, triangles)]. For rings every start
    point of b and both directions are tried; for open strings both directions. Two measures of 'cheapest':
    the real triangle area, then the area with both strings centred and scaled onto each other (matches
    shapes rather than positions - for strings offset or of different size)."""
    cands = _tilings(a, b, closed, ia0, ib0)
    na, nb = _normalised(a), _normalised(b)
    seen = {tuple(sorted(t)) for _c, t in cands}
    for _c, t in _tilings(na, nb, closed, ia0, ib0):
        k = tuple(sorted(t))
        if k not in seen:
            seen.add(k)
            cands.append((_area_of(a, b, ia0, ib0, t), t))
    cands.sort(key=lambda x: x[0])
    return cands[:limit] if limit else cands


def _area_of(a, b, ia0, ib0, tris):
    P = np.vstack([a, b])
    off = {**{ia0 + k: k for k in range(len(a))}, **{ib0 + k: len(a) + k for k in range(len(b))}}
    T = np.array([[off[i] for i in t] for t in tris])
    return float(_tri_area(P[T[:, 0]], P[T[:, 1]], P[T[:, 2]]).sum()) if len(T) else 0.0


def _tilings(a, b, closed, ia0, ib0):
    n, m = len(a), len(b)
    ia = [ia0 + k for k in range(n)]
    cands = []
    for rev in (False, True):
        order = list(range(m))[::-1] if rev else list(range(m))
        starts = range(m) if closed else [0]
        for s in starts:
            idx = order[s:] + order[:s] if closed else order
            bb = b[idx]
            cost, steps = _tile_dp(a, bb, closed)
            ib = [ib0 + k for k in idx]
            cands.append((cost, _steps_to_tris(steps, ia, ib, n, m, closed)))
    return cands


def _ring_costs(a, b, rev):
    """The least tiling area between rings a and b for every start point of b (as _tile_dp gives, without the
    tiling itself), all starts at once. rev: b walked backwards."""
    from numpy.lib.stride_tricks import sliding_window_view
    if rev:
        b = b[::-1]
    n, m = len(a), len(b)
    A, B = np.vstack([a, a[:1]]), np.vstack([b, b[:1]])
    ca = _tri_area(A[:-1, None, :], A[1:, None, :], b[None, :, :])          # (n, m): step along a at b_j
    cb = _tri_area(A[:, None, :], B[None, :-1, :], B[None, 1:, :])          # (n + 1, m): b_j -> b_j+1 at a_i
    cols = np.arange(2 * m) % m
    K = np.zeros((n + 1, 2 * m + 1))
    np.cumsum(cb[:, cols], axis=1, out=K[:, 1:])
    C = None
    for i in range(n + 1):
        S = sliding_window_view(K[i], m + 1)[:m] - K[i, :m, None]           # (starts, m + 1)
        if i == 0:
            C = S
            continue
        top = C + sliding_window_view(ca[i - 1][cols], m + 1)[:m] - S if m > 1 else C + ca[i - 1][0] - S
        C = S + np.minimum.accumulate(top, axis=1)
    return C[:, -1]


def iter_tilings(a, b, closed, ia0=0, ib0=0):
    """tilings() one at a time, cheapest first, each worked out only when it is asked for (the first is nearly
    always the one used; two outlines of 200 points have 800). Same order: a tiling chosen by shape (the centred
    and scaled measure) can't have less real area than the best one from the same start point, so it is measured
    when that one's turn comes."""
    if not closed:
        yield from tilings(a, b, closed, ia0, ib0)
        return
    import heapq
    n, m = len(a), len(b)
    ia = [ia0 + k for k in range(n)]
    na, nb = _normalised(a), _normalised(b)

    def build(p, q, rev, s):
        order = list(range(m))[::-1] if rev else list(range(m))
        idx = order[s:] + order[:s]
        cost, steps = _tile_dp(p, q[idx], True)
        return cost, _steps_to_tris(steps, ia, [ib0 + k for k in idx], n, m, True)
    heap, seen, c = [], set(), 0
    for rev in (False, True):
        for s, cost in enumerate(_ring_costs(a, b, rev).tolist()):
            heap.append((cost, 0, c, rev, s, None))
            heap.append((cost, 1, c, rev, s, None))
            c += 1
    heapq.heapify(heap)
    while heap:
        cost, shape, c, rev, s, tris = heapq.heappop(heap)
        if tris is None:
            if shape:
                tris = build(na, nb, rev, s)[1]
                heapq.heappush(heap, (max(cost, _area_of(a, b, ia0, ib0, tris)), 1, c, rev, s, tris))
                continue
            cost, tris = build(a, b, rev, s)
        k = tuple(sorted(tris))
        if k not in seen:
            seen.add(k)
            yield cost, tris


def link_best(a, b, closed, ia0, ib0, V, others=(), tries=None):
    """The cheapest tiling between a and b whose triangles cross neither each other nor the triangles in
    'others' (the wireframe so far). V: all vertices (global indices). Returns (triangles, clean)."""
    from .crossings import crossing_pairs
    first = None
    others = [tuple(t) for t in others]
    if others:                                   # only what is near this link can cross it
        lo, hi = np.minimum(a.min(axis=0), b.min(axis=0)), np.maximum(a.max(axis=0), b.max(axis=0))
        pad = 1e-6 * float((hi - lo).max() or 1.0)
        Ot = np.asarray(V, float)[np.array(others, np.int64)]
        near = np.all((Ot.max(axis=1) >= lo - pad) & (Ot.min(axis=1) <= hi + pad), axis=1)
        others = [t for t, k in zip(others, near) if k]
    for k, (_cost, tris) in enumerate(iter_tilings(a, b, closed, ia0, ib0)):
        if tries and k >= tries:
            break
        if first is None:
            first = tris
        if not tris:
            continue
        F = np.array(tris + others, np.int64)
        P = crossing_pairs(V, F)
        if not len(P) or not (P < len(tris)).any():      # nothing crossing that involves the new link
            return tris, True
    return (first or []), False


def cap_normals(ring, toward=None):
    """Directions to look at an outline from when capping it: its own (Newell) normal, its best-fit plane's
    normal and, when given, the direction the wireframe runs away from it (toward: a point on the walls)."""
    out = [newell_normal(ring)]
    c = ring.mean(axis=0)
    _u, _s, vt = np.linalg.svd(ring - c)
    out.append(vt[2])
    if toward is not None:
        out.append(np.asarray(toward, float) - c)
    res = []
    for nrm in out:
        L = np.linalg.norm(nrm)
        if L > 0 and not any(abs(np.dot(nrm / L, r)) > 0.9999 for r in res):
            res.append(nrm / L)
    return res


def cap_best(ring, chords=(), V=None, T=None, toward=None):
    """A cap for a closed outline (local index triples) whose triangles cross neither each other nor the
    triangles T (vertices V, global; the cap's corners must be found in V within 1 mm - its ring points are
    matched to V). Tries several viewing directions. Returns (triangles, chords used, chords skipped, clean)."""
    from .crossings import crossing_pairs
    gid = None
    if V is not None and T is not None and len(T):
        V = np.asarray(V, float)
        gid = []
        for p in ring:
            d = np.linalg.norm(V - p, axis=1)
            k = int(np.argmin(d))
            gid.append(k if d[k] <= 1e-3 else None)
    first = None
    for nrm in cap_normals(ring, toward):
        try:
            tri, used, skipped = cap_with_chords(ring, list(chords), nrm, strict=True)
        except ValueError:
            continue
        if first is None:
            first = (tri, used, skipped)
        if gid is None or any(g is None for g in gid):
            P = crossing_pairs(ring, np.array(tri))
        else:
            G = [(gid[a], gid[b], gid[c]) for a, b, c in tri]
            P = crossing_pairs(V, np.array(G + [tuple(t) for t in np.asarray(T).tolist()]))
            P = P[(P < len(G)).any(axis=1)] if len(P) else P
        if not len(P):
            return tri, used, skipped, True
    if first is None:
        tri, used, skipped = cap_with_chords(ring, list(chords))
        return tri, used, skipped, False
    return first[0], first[1], first[2], False


# ================================================================ tie lines (guide lines)
# A tie line is an open string whose points sit on outline vertices: each step from a vertex of one outline to a
# vertex of the next outline in the chain says "these two points face each other" and becomes an edge of the
# wireframe; a step between two vertices of the same end outline is a chord that guides its cap. A tie line can
# be 2 points or run through every section (and back).

def match_ties(rings, polylines, tol=1e-3, labels=None):
    """(ties, chords, notes): ties[k] = [(i on ring k, j on ring k+1)], chords[k] = [(i, j) on ring k]."""
    def _lab(k):
        return labels[k] if labels else k + 1
    ties = {k: [] for k in range(len(rings) - 1)}
    chords = {k: [] for k in range(len(rings))}
    notes = []
    for no, pl in enumerate(polylines):
        P = np.asarray(pl, float).reshape(-1, 3)
        hit = []
        for p in P:
            best = None
            for k, r in enumerate(rings):
                d = np.linalg.norm(r - p, axis=1)
                i = int(np.argmin(d))
                if d[i] <= tol and (best is None or d[i] < best[0]):
                    best = (d[i], k, i)
            hit.append(best[1:] if best else None)
        if sum(h is not None for h in hit) < 2:
            continue                                     # not a tie line of these outlines
        for h0, h1 in zip(hit[:-1], hit[1:]):
            if h0 is None or h1 is None:
                continue
            (k0, i0), (k1, i1) = h0, h1
            if k0 == k1:
                if i0 != i1:
                    chords[k0].append((i0, i1))
                continue
            path = [(k0, i0)]
            if abs(k0 - k1) > 1:                         # steps past outlines in between: through their nearest
                A, B = rings[k0][i0], rings[k1][i1]      # point to the tie line
                sgn = 1 if k1 > k0 else -1
                for kk in range(k0 + sgn, k1, sgn):
                    r = rings[kk]
                    ab = B - A
                    t = np.clip((r - A) @ ab / (ab @ ab or 1e-300), 0, 1)
                    dd = np.linalg.norm(A + t[:, None] * ab - r, axis=1)
                    ii = int(np.argmin(dd))
                    path.append((kk, ii))
                    notes.append(f"a tie line passes string {_lab(kk)} away from its points - tied to its nearest "
                                 f"point there ({dd[ii]:.1f} m off the line)")
            path.append((k1, i1))
            for (ka, ia), (kb, ib) in zip(path[:-1], path[1:]):
                ties[min(ka, kb)].append((ia, ib) if ka < kb else (ib, ia))
        off = [t for t, h in enumerate(hit) if h is None]
        if off and len(off) < len(hit):
            notes.append(f"a tie line has {len(off)} point(s) that are not on an outline vertex (snap to Nodes) - "
                         "those steps are not used")
    for k in ties:
        ties[k] = sorted(set(ties[k]))
    return ties, chords, notes


def _tie_direction(ties, n, m):
    """+1 / -1: the way round b that follows a's order through the ties; None when the ties cross each other."""
    if len(ties) < 2:
        return None
    for d in (1, -1):
        tot_a = tot_b = 0
        for k in range(len(ties)):
            i0, j0 = ties[k]
            i1, j1 = ties[(k + 1) % len(ties)]
            tot_a += (i1 - i0) % n
            tot_b += (d * (j1 - j0)) % m
        if tot_a == n and tot_b == m:
            return d
    return 0


def link_tied(a, b, ties, closed, ia0, ib0):
    """Triangles between rings a and b with every tie (i, j) an edge; the stretch between two ties gets the
    least-area tiling. Returns (triangles, note or None). Open strings: ties split them the same way."""
    n, m = len(a), len(b)
    ties = sorted(set(ties))
    if closed:
        ties = sorted(ties, key=lambda t: (t[0], t[1]))
        d = _tie_direction(ties, n, m) if len(ties) > 1 else None
        if d == 0:
            return None, "tie lines cross each other between these outlines - the ties were not used"
        dirs = [d] if d else [1, -1]
        best = None
        for d in dirs:
            tris = []
            segs = ties if len(ties) > 1 else ties * 2
            for k in range(len(ties) if len(ties) > 1 else 1):
                i0, j0 = segs[k]
                i1, j1 = segs[(k + 1) % len(segs)] if len(ties) > 1 else segs[1]
                la = (i1 - i0) % n or (n if len(ties) == 1 else 0)
                lb = (d * (j1 - j0)) % m or (m if len(ties) == 1 else 0)
                sa = [(i0 + t) % n for t in range(la + 1)]
                sb = [(j0 + d * t) % m for t in range(lb + 1)]
                tris += _tile_open(a, b, sa, sb, ia0, ib0)
            area = _area_of(a, b, ia0, ib0, tris)
            if best is None or area < best[0]:
                best = (area, tris)
        return best[1], None
    # open strings: ends tie to ends, plus the given ties (in order along both)
    pts = sorted(set([(0, 0), (n - 1, m - 1)] + ties))
    if any(pts[k + 1][1] < pts[k][1] for k in range(len(pts) - 1)):
        return None, "tie lines cross each other between these strings - the ties were not used"
    tris = []
    for (i0, j0), (i1, j1) in zip(pts[:-1], pts[1:]):
        tris += _tile_open(a, b, list(range(i0, i1 + 1)), list(range(j0, j1 + 1)), ia0, ib0)
    return tris, None


def _tile_open(a, b, sa, sb, ia0, ib0):
    """Least-area tiling between index paths sa (into a) and sb (into b), walked end to end."""
    if len(sa) == 1 and len(sb) == 1:
        return []
    _c, steps = _tile_dp(a[sa], b[sb], False)
    out = []
    for kind, i, j in steps:
        if kind == "a":
            t = (ia0 + sa[i], ia0 + sa[i + 1], ib0 + sb[j])
        else:
            t = (ia0 + sa[i], ib0 + sb[j + 1], ib0 + sb[j])
        if len(set(t)) == 3:
            out.append(t)
    return out
