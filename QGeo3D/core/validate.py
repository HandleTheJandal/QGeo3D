# -*- coding: utf-8 -*-
"""Wireframe validation and safe repairs.

validate(mesh) reports what would stop a wireframe being a clean solid (or a clean surface):
open edges, edges shared by more than two triangles, triangles that cross or overlap each other
(self-intersection), inconsistent winding, an inside-out solid, zero-area and duplicate triangles, corners
that sit on the same point but aren't joined, and unused vertices. repair(mesh) fixes the safe ones (it never invents triangles, so holes stay)."""

import numpy as np

from .mesh import Mesh


def _coincident_groups(v, tol):
    """Map each vertex to the first vertex within tol of it (grid hashing on tol cells)."""
    n = len(v)
    rep = np.arange(n)
    if n == 0 or tol <= 0:
        return rep
    cells = {}
    keys = np.floor(v / tol).astype(np.int64)
    for i in range(n):
        k = tuple(keys[i])
        hit = None
        for dx in (-1, 0, 1):
            for dy in (-1, 0, 1):
                for dz in (-1, 0, 1):
                    for j in cells.get((k[0] + dx, k[1] + dy, k[2] + dz), ()):
                        if np.linalg.norm(v[i] - v[j]) <= tol:
                            hit = j
                            break
                    if hit is not None:
                        break
                if hit is not None:
                    break
            if hit is not None:
                break
        if hit is None:
            cells.setdefault(k, []).append(i)
        else:
            rep[i] = rep[hit]
    return rep


CROSS_MAX = 3_000_000   # triangles: above this the crossing check is skipped (and said so)
GAP_TOL = 0.5    # m: corners along open edges this close to each other (and nearest to each other) are one


def _gap_pairs(v, f, gap_tol=GAP_TOL):
    """Pairs (keep, drop) of corners on open edges that are each other's nearest open corner, closer than gap_tol
    and not already joined by an edge - a crack, e.g. after the string under part of the triangles was moved."""
    e = np.vstack([f[:, [0, 1]], f[:, [1, 2]], f[:, [2, 0]]])
    es = np.sort(e, axis=1)
    uniq, cnt = np.unique(es, axis=0, return_counts=True)
    open_e = uniq[cnt == 1]
    if not len(open_e):
        return []
    ov = np.unique(open_e)
    edges = {tuple(x) for x in uniq.tolist()}
    P = v[ov]
    D = np.linalg.norm(P[:, None, :] - P[None, :, :], axis=2)
    np.fill_diagonal(D, np.inf)
    near = D.argmin(axis=1)
    out = []
    for i, j in enumerate(near):
        if near[j] != i or i > j or D[i, j] > gap_tol or D[i, j] <= 0:
            continue
        a, b = int(ov[i]), int(ov[j])
        if (min(a, b), max(a, b)) in edges:
            continue
        out.append((min(a, b), max(a, b)))
    return out


def fmt_tonnes(t):
    """Tonnes for people: 850 t, 12.3 kt, 2.57 Mt."""
    t = float(t)
    if abs(t) >= 1e6:
        return f"{t / 1e6:,.2f} Mt"
    if abs(t) >= 1e3:
        return f"{t / 1e3:,.1f} kt"
    return f"{t:,.0f} t"


def pieces(mesh, tol=0.001):
    """Separate pieces of a mesh: triangles joined by shared corners (corners at the same point count as shared)
    are one piece. Returns (number of pieces, label per triangle - 0 = the piece with the most triangles)."""
    v = np.asarray(mesh.vertices, float).reshape(-1, 3)
    f = np.asarray(mesh.triangles, np.int64).reshape(-1, 3)
    if not len(f):
        return 0, np.zeros(0, np.int64)
    rep = np.asarray(_coincident_groups(v, tol))
    g = rep[f]                                            # welded corners
    parent = np.arange(len(v))

    def find(x):
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x
    for a, b, c in g:
        ra, rb, rc = find(a), find(b), find(c)
        parent[rb] = ra
        parent[find(rc)] = ra
    roots = np.array([find(int(t[0])) for t in g])
    uniq, lab, cnt = np.unique(roots, return_inverse=True, return_counts=True)
    order = np.argsort(-cnt)                              # biggest first
    rank = np.empty(len(uniq), np.int64)
    rank[order] = np.arange(len(uniq))
    return len(uniq), rank[lab.reshape(-1)]


def validate(mesh, tol=0.001):
    """Problems of a mesh: dict with counts, the problem edges / triangles (for display) and
    'issues' - a list of plain-language lines (empty when the wireframe is clean)."""
    v = np.asarray(mesh.vertices, float).reshape(-1, 3)
    f = np.asarray(mesh.triangles, np.int64).reshape(-1, 3)
    out = {"triangles": len(f), "vertices": len(v), "issues": []}
    if not len(f):
        out["issues"].append("no triangles")
        return out
    rep_idx = (f[:, 0] == f[:, 1]) | (f[:, 1] == f[:, 2]) | (f[:, 0] == f[:, 2])
    area = 0.5 * np.linalg.norm(np.cross(v[f[:, 1]] - v[f[:, 0]], v[f[:, 2]] - v[f[:, 0]]), axis=1)
    degenerate = rep_idx | (area < 1e-9)
    srt = np.sort(f, axis=1)
    _, first, counts = np.unique(srt, axis=0, return_index=True, return_counts=True)
    dup_mask = np.ones(len(f), bool)
    dup_mask[first] = False
    rep = _coincident_groups(v, tol)
    used = np.unique(f)
    coincident = int(sum(1 for i in used if rep[i] != i and rep[i] in set(used.tolist())))
    good = f[~degenerate & ~dup_mask]
    e = np.vstack([good[:, [0, 1]], good[:, [1, 2]], good[:, [2, 0]]])
    es = np.sort(e, axis=1)
    uniq, ecount = np.unique(es, axis=0, return_counts=True)
    d_uniq, dcount = np.unique(e, axis=0, return_counts=True)
    open_e = uniq[ecount == 1]
    nonman = uniq[ecount > 2]
    inconsistent = int((dcount > 1).sum())
    closed = len(open_e) == 0 and len(nonman) == 0
    vol = None
    inside_out = None
    if closed and len(good):
        c = v[used].mean(axis=0)
        a, b, cc = v[good[:, 0]] - c, v[good[:, 1]] - c, v[good[:, 2]] - c
        sv = float(np.einsum("ij,ij->i", a, np.cross(b, cc)).sum() / 6.0)
        vol, inside_out = abs(sv), sv < 0
    from .crossings import crossing_report
    n_cross, cross_t = crossing_report(v, good) if len(good) <= CROSS_MAX else (None, np.zeros(0, np.int64))
    if n_cross:
        closed = False                       # crossing triangles: not a valid solid, whatever its edges say
        vol = inside_out = None
    gaps = _gap_pairs(v, good) if len(open_e) else []
    gap_d = [float(np.linalg.norm(v[a] - v[b])) for a, b in gaps]
    out.update({
        "gaps": len(gaps), "gap_max": max(gap_d) if gap_d else 0.0,
        "open_edges": len(open_e), "nonmanifold_edges": len(nonman), "inconsistent_edges": inconsistent,
        "degenerate": int(degenerate.sum()), "duplicates": int(dup_mask.sum()), "coincident": coincident,
        "unused_vertices": int(len(v) - len(used)), "closed": closed, "volume": vol, "inside_out": inside_out,
        "open_edge_xyz": v[open_e].tolist(), "nonmanifold_edge_xyz": v[nonman].tolist(),
        "bad_triangle_xyz": v[f[degenerate | dup_mask]].tolist(),
        "crossings": n_cross, "crossing_triangles": int(len(cross_t)),
        "crossing_triangle_xyz": v[good[cross_t]].tolist() if len(cross_t) else [],
    })
    issues = out["issues"]
    if n_cross:
        issues.append(f"{len(cross_t)} triangle(s) cross or overlap other triangles ({n_cross} crossing pair(s), "
                      "shown orange) - not a valid solid: its volume would count the overlap twice. Repair can't fix "
                      "this: delete those triangles and link / add them again")
    elif n_cross is None:
        issues.append(f"too many triangles ({len(good):,}) to check for crossing triangles")
    if out["coincident"]:
        issues.append(f"{coincident} corner(s) sit on another vertex but aren't joined to it (cracks) - Repair joins them")
    if out["degenerate"]:
        issues.append(f"{out['degenerate']} zero-area triangle(s) - Repair removes them")
    if out["duplicates"]:
        issues.append(f"{out['duplicates']} duplicate triangle(s) - Repair removes them")
    if gaps:
        issues.append(f"{len(gaps)} pair(s) of corners up to {out['gap_max']:.2f} m apart along the open edges - a crack "
                      "(e.g. a string moved after its triangles were made) - Repair joins them")
    if len(open_e):
        issues.append(f"{len(open_e)} open edge(s): holes or a surface, so no volume (shown red) - "
                      + ("Repair may close them by joining the crack" if gaps else "fill them with Add triangles"))
    if len(nonman):
        issues.append(f"{len(nonman)} edge(s) shared by more than two triangles (shown magenta) - delete the extra triangles")
    if inconsistent:
        issues.append(f"{inconsistent} edge(s) where neighbouring triangles face opposite ways - Repair re-orients them")
    if inside_out:
        issues.append("the solid is inside out (normals point in) - Repair turns it the right way")
    return out


def repair(mesh, tol=0.001, keep_on=None):
    """Safe fixes: join coincident corners, drop zero-area and duplicate triangles, wind every
    triangle consistently, turn an inside-out solid the right way, drop unused vertices.
    Returns (new Mesh, list of what was done)."""
    from .wireframing import orient_consistently
    v = np.asarray(mesh.vertices, float).reshape(-1, 3)
    f = np.asarray(mesh.triangles, np.int64).reshape(-1, 3)
    done = []
    rep = _coincident_groups(v, tol)
    f2 = rep[f]
    n_join = int((f2 != f).any(axis=1).sum())
    if n_join:
        done.append(f"joined corners on {n_join} triangle(s)")
    gaps = _gap_pairs(v, f2)                 # a crack along open edges: the two corners become one - the one on a
    if gaps:                                 # string (keep_on: string nodes) when only one is, else the earlier
        K = np.asarray(keep_on, float).reshape(-1, 3) if keep_on is not None and len(keep_on) else None

        def on(i):
            return K is not None and float(np.min(np.linalg.norm(K - v[i], axis=1))) < tol

        g = np.arange(len(v))
        for a, b in gaps:
            if on(b) and not on(a):
                g[a] = b
            else:
                g[b] = a
        f2 = g[f2]
        done.append(f"joined {len(gaps)} corner pair(s) across a crack (up to "
                    f"{max(float(np.linalg.norm(v[a] - v[b])) for a, b in gaps):.2f} m)")
    bad = (f2[:, 0] == f2[:, 1]) | (f2[:, 1] == f2[:, 2]) | (f2[:, 0] == f2[:, 2])
    area = 0.5 * np.linalg.norm(np.cross(v[f2[:, 1]] - v[f2[:, 0]], v[f2[:, 2]] - v[f2[:, 0]]), axis=1)
    bad |= area < 1e-9
    if bad.any():
        done.append(f"removed {int(bad.sum())} zero-area triangle(s)")
    f2 = f2[~bad]
    _, first = np.unique(np.sort(f2, axis=1), axis=0, return_index=True)
    if len(first) < len(f2):
        done.append(f"removed {len(f2) - len(first)} duplicate triangle(s)")
    f2 = f2[np.sort(first)]
    before = f2.copy()
    f2 = orient_consistently(f2)
    if (f2 != before).any():
        done.append(f"re-oriented {int((f2 != before).any(axis=1).sum())} triangle(s)")
    used = np.unique(f2)
    remap = -np.ones(len(v), np.int64)
    remap[used] = np.arange(len(used))
    v2, f2 = v[used], remap[f2]
    if len(used) < len(v):
        done.append(f"dropped {len(v) - len(used)} unused vertex(es)")
    new = Mesh(v2, f2, name=mesh.name, source=getattr(mesh, "source", ""))
    st = new.stats()
    if st.get("closed") and st.get("inside_out"):
        new = Mesh(v2, f2[:, ::-1].copy(), name=mesh.name, source=getattr(mesh, "source", ""))
        done.append("turned the solid the right way out")
    return new, done
