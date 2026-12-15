# -*- coding: utf-8 -*-
"""More open formats, read and written (no external packages: numpy only).

GOCAD (ASCII):
- TSurf  .ts   triangulated surfaces / solids   -> wireframes   (read, write)
- PLine  .pl   polylines                        -> strings      (read, write)
- VSet   .vs   points with properties           -> points       (read, write)
- Voxet  .vo   regular grid + raw property files -> block model (read)
  A file may hold several objects (one GOCAD ... END block each). "ZPOSITIVE Depth" turns Z over. ATOM / PATOM
  re-use an earlier vertex. Properties (PROPERTIES + PVRTX values) are kept.
Meshes:
- STL  .stl  ASCII or binary                     (read, write ASCII)
- PLY  .ply  ASCII or binary little / big endian (read, write ASCII)
- OFF  .off  ASCII                               (read, write)
Points:
- XYZ  .xyz / .txt / .pts  columns of numbers, with or without a header line (read, write)

Readers return plain tuples so the caller decides what each becomes:
  ("mesh",   name, vertices (n,3), triangles (m,3) int, props {name: (n,) array})
  ("lines",  name, [ (k,3) arrays ], props {name: [ (k,) arrays ]})
  ("points", name, xyz (n,3), props {name: (n,) array})
  ("grid",   name, dict(origin, u, v, w, n (nu,nv,nw), props {name: (nu,nv,nw) array}))
"""
import os
import re
import struct

import numpy as np


# ------------------------------------------------------------------ GOCAD
GOCAD_KINDS = {"TSURF": "mesh", "PLINE": "lines", "VSET": "points", "VOXET": "grid"}


def _unquote(s):
    s = s.strip()
    return s[1:-1] if len(s) >= 2 and s[0] == s[-1] == '"' else s


def _tokens(line):
    return re.findall(r'"[^"]*"|\S+', line)


def gocad_objects(path):
    """Every object in a GOCAD ASCII file (one or more GOCAD ... END blocks), as reader tuples."""
    with open(path, "r", encoding="utf-8", errors="replace") as f:
        lines = f.read().splitlines()
    out, i, n = [], 0, len(lines)
    stem = os.path.splitext(os.path.basename(path))[0]
    while i < n:
        t = lines[i].strip().split()
        if len(t) >= 2 and t[0].upper() == "GOCAD":
            kind = t[1].upper()
            j = i + 1
            while j < n and lines[j].strip().upper() != "END":
                j += 1
            block = lines[i + 1:j]
            obj = _gocad_object(kind, block, stem, os.path.dirname(path), len(out))
            if obj is not None:
                out.append(obj)
            i = j + 1
        else:
            i += 1
    if not out:
        raise ValueError(f"{os.path.basename(path)}: no GOCAD object found (TSurf, PLine, VSet or Voxet)")
    return out


def _header(block):
    """name and key/values of the HEADER {...} part, the ZPOSITIVE sign, property names."""
    head, zsign, props = {}, 1.0, []
    in_head = in_cs = False
    for line in block:
        s = line.strip()
        u = s.upper()
        if u.startswith("HEADER") and "{" in s:
            in_head = not s.rstrip().endswith("}")
            inner = s[s.index("{") + 1:].rstrip("}").strip()
            if ":" in inner:
                a, b = inner.split(":", 1)
                head[a.strip().lower()] = _unquote(b)
            continue
        if in_head:
            if s.startswith("}"):
                in_head = False
            elif ":" in s:
                a, b = s.split(":", 1)
                head[a.strip().lower().lstrip("*")] = _unquote(b.rstrip("}"))
                if s.endswith("}"):
                    in_head = False
            continue
        if u.startswith("GOCAD_ORIGINAL_COORDINATE_SYSTEM"):
            in_cs = True
            continue
        if in_cs:
            if u.startswith("END_ORIGINAL_COORDINATE_SYSTEM"):
                in_cs = False
            elif u.startswith("ZPOSITIVE") and "DEPTH" in u:
                zsign = -1.0
            continue
        if u.startswith("PROPERTIES "):
            props = [_unquote(x) for x in _tokens(s)[1:]]
    return head, zsign, props


def _gocad_object(kind, block, stem, folder, k):
    head, zsign, props = _header(block)
    name = head.get("name") or (stem if k == 0 else f"{stem} {k + 1}")
    if kind == "VOXET":
        return ("grid", name, _voxet(block, folder, zsign))
    verts, pvals, ids = [], [], {}
    tris, segs, parts = [], [], []
    np_ = len(props)
    for line in block:
        t = line.split()
        if not t:
            continue
        key = t[0].upper()
        if key in ("VRTX", "PVRTX"):
            ids[t[1]] = len(verts)
            verts.append((float(t[2]), float(t[3]), float(t[4]) * zsign))
            pv = [float(x) if _isnum(x) else np.nan for x in t[5:5 + np_]] if key == "PVRTX" else []
            pvals.append(pv + [np.nan] * (np_ - len(pv)))
        elif key in ("ATOM", "PATOM"):
            src = ids.get(t[2])
            if src is not None:
                ids[t[1]] = src
        elif key == "TRGL" and len(t) >= 4:
            tris.append((t[1], t[2], t[3]))
        elif key == "SEG" and len(t) >= 3:
            segs.append((t[1], t[2]))
        elif key in ("TFACE", "ILINE") and (tris or segs or verts):
            parts.append(len(segs))
    xyz = np.asarray(verts, dtype=np.float64).reshape(-1, 3)
    pv = np.asarray(pvals, dtype=np.float64).reshape(len(verts), np_) if np_ else None
    propd = {p: pv[:, c] for c, p in enumerate(props)} if np_ else {}
    if kind in ("TSURF", "TSOLID") or tris:
        tri = np.array([[ids[a], ids[b], ids[c]] for a, b, c in tris if a in ids and b in ids and c in ids],
                       dtype=np.int64).reshape(-1, 3)
        return ("mesh", name, xyz, tri, propd)
    if kind == "PLINE" or segs:
        lines = _chain([(ids[a], ids[b]) for a, b in segs if a in ids and b in ids])
        return ("lines", name, [xyz[ix] for ix in lines], {p: [v[ix] for ix in lines] for p, v in propd.items()})
    if kind == "VSET" or len(xyz):
        return ("points", name, xyz, propd)
    return None


def _isnum(s):
    try:
        float(s)
        return True
    except ValueError:
        return False


def _chain(segs):
    """Index lists of the polylines a set of segments makes (segments joined end to end, in file order)."""
    out, cur = [], []
    for a, b in segs:
        if cur and cur[-1] == a:
            cur.append(b)
        else:
            if len(cur) >= 2:
                out.append(cur)
            cur = [a, b]
    if len(cur) >= 2:
        out.append(cur)
    return out


def _voxet(block, folder, zsign):
    """A voxet: its axes and every property read from its raw file(s)."""
    v = {"O": np.zeros(3), "U": np.array([1.0, 0, 0]), "V": np.array([0, 1.0, 0]), "W": np.array([0, 0, 1.0]),
         "N": [1, 1, 1], "MIN": np.zeros(3), "MAX": np.ones(3)}
    pnames, pfiles, pesize, petype, pnodata, poffset = {}, {}, {}, {}, {}, {}
    for line in block:
        t = _tokens(line.strip())
        if not t:
            continue
        key = t[0].upper()
        if key.startswith("AXIS_") and len(t) >= 4:
            ax = key[5:]
            if ax in ("O", "U", "V", "W", "MIN", "MAX"):
                v[ax] = np.array([float(x) for x in t[1:4]])
            elif ax == "N":
                v["N"] = [int(float(x)) for x in t[1:4]]
        elif key == "PROPERTY" and len(t) >= 3:
            pnames[t[1]] = _unquote(t[2])
        elif key == "PROP_FILE" and len(t) >= 3:
            pfiles[t[1]] = _unquote(" ".join(t[2:]))
        elif key == "PROP_ESIZE" and len(t) >= 3:
            pesize[t[1]] = int(t[2])
        elif key == "PROP_ETYPE" and len(t) >= 3:
            petype[t[1]] = t[2].upper()
        elif key == "PROP_NO_DATA_VALUE" and len(t) >= 3:
            pnodata[t[1]] = float(t[2])
        elif key == "PROP_OFFSET" and len(t) >= 3:
            poffset[t[1]] = int(t[2])
    nu, nv, nw = v["N"]
    # node positions: O + (MIN + i/(n-1)*(MAX-MIN)) * axis, per axis
    du = (v["MAX"][0] - v["MIN"][0]) / max(1, nu - 1)
    dv = (v["MAX"][1] - v["MIN"][1]) / max(1, nv - 1)
    dw = (v["MAX"][2] - v["MIN"][2]) / max(1, nw - 1)
    origin = v["O"] + v["MIN"][0] * v["U"] + v["MIN"][1] * v["V"] + v["MIN"][2] * v["W"]
    props = {}
    for pid, pname in pnames.items():
        fn = pfiles.get(pid)
        if not fn:
            continue
        p = fn if os.path.isabs(fn) else os.path.join(folder, fn)
        if not os.path.exists(p):
            continue
        es = pesize.get(pid, 4)
        et = petype.get(pid, "IEEE")
        dt = {(4, "IEEE"): ">f4", (8, "IEEE"): ">f8", (1, "OCTET"): "u1", (2, "OCTET"): ">i2",
              (4, "OCTET"): ">i4", (1, "IEEE"): "u1"}.get((es, et), ">f4")
        a = np.fromfile(p, dtype=dt, count=nu * nv * nw, offset=poffset.get(pid, 0)).astype(np.float64)
        if a.size != nu * nv * nw:
            continue
        if pid in pnodata:
            a[a == pnodata[pid]] = np.nan
        props[pname] = a.reshape(nw, nv, nu).transpose(2, 1, 0)        # u fastest in the file -> [i, j, k]
    u, vv, w = v["U"] * du, v["V"] * dv, v["W"] * dw
    if zsign < 0:
        origin = origin * np.array([1, 1, -1.0])
        u, vv, w = u * np.array([1, 1, -1.0]), vv * np.array([1, 1, -1.0]), w * np.array([1, 1, -1.0])
    return {"origin": origin, "u": u, "v": vv, "w": w, "n": (nu, nv, nw), "props": props}


def voxet_table(grid):
    """A voxet as block-model columns {X, Y, Z, DX, DY, DZ, <props>} (cell centres = the voxet's nodes).
    Only axis-aligned voxets: a rotated one raises ValueError."""
    u, v, w = grid["u"], grid["v"], grid["w"]
    for vec, ax in ((u, 0), (v, 1), (w, 2)):
        off = [abs(vec[k]) for k in range(3) if k != ax]
        if max(off) > 1e-6 * max(1.0, abs(vec[ax])):
            raise ValueError("the voxet is rotated - only voxets along X, Y and Z are read as block models")
    nu, nv, nw = grid["n"]
    i, j, k = np.meshgrid(np.arange(nu), np.arange(nv), np.arange(nw), indexing="ij")
    o = grid["origin"]
    cols = {"X": (o[0] + i * u[0]).ravel(), "Y": (o[1] + j * v[1]).ravel(), "Z": (o[2] + k * w[2]).ravel()}
    cols["DX"] = np.full(cols["X"].size, abs(u[0]))
    cols["DY"] = np.full(cols["X"].size, abs(v[1]))
    cols["DZ"] = np.full(cols["X"].size, abs(w[2]))
    keep = np.zeros(cols["X"].size, bool)
    for name, a in grid["props"].items():
        cols[name] = a.ravel()
        keep |= np.isfinite(cols[name])
    if grid["props"]:
        cols = {c: a[keep] for c, a in cols.items()}         # no-data everywhere: no block
    return cols


def _fmt(x):
    return f"{x:.6f}".rstrip("0").rstrip(".") if np.isfinite(x) else "-99999"


def _gocad_head(f, kind, name, props=()):
    f.write(f"GOCAD {kind} 1\nHEADER {{\nname:{name}\n}}\n")
    f.write("GOCAD_ORIGINAL_COORDINATE_SYSTEM\nNAME Default\nAXIS_NAME \"X\" \"Y\" \"Z\"\nAXIS_UNIT \"m\" \"m\" \"m\"\n"
            "ZPOSITIVE Elevation\nEND_ORIGINAL_COORDINATE_SYSTEM\n")
    if props:
        names = [re.sub(r"\s+", "_", p) for p in props]
        f.write("PROPERTIES " + " ".join(names) + "\n")
        f.write("NO_DATA_VALUES " + " ".join("-99999" for _ in names) + "\n")


def write_tsurf(path, meshes):
    """meshes: [(name, vertices (n,3), triangles (m,3))] - one TSurf object each, in one .ts file."""
    with open(path, "w", encoding="utf-8", newline="\n") as f:
        for name, v, t in meshes:
            _gocad_head(f, "TSurf", name)
            f.write("TFACE\n")
            for i, p in enumerate(np.asarray(v, float), 1):
                f.write(f"VRTX {i} {_fmt(p[0])} {_fmt(p[1])} {_fmt(p[2])}\n")
            for a, b, c in np.asarray(t, np.int64) + 1:
                f.write(f"TRGL {a} {b} {c}\n")
            f.write("END\n")


def write_pline(path, objects):
    """objects: [(name, [ (k,3) arrays ])] - one PLine object each (one ILINE per line), in one .pl file."""
    with open(path, "w", encoding="utf-8", newline="\n") as f:
        for name, lines in objects:
            _gocad_head(f, "PLine", name)
            n = 0
            for ln in lines:
                ln = np.asarray(ln, float).reshape(-1, 3)
                if len(ln) < 2:
                    continue
                f.write("ILINE\n")
                for p in ln:
                    n += 1
                    f.write(f"VRTX {n} {_fmt(p[0])} {_fmt(p[1])} {_fmt(p[2])}\n")
                for k in range(n - len(ln) + 1, n):
                    f.write(f"SEG {k} {k + 1}\n")
            f.write("END\n")


def write_vset(path, name, xyz, props=None):
    """Points (and their numeric properties) as one VSet object."""
    props = {k: np.asarray(v, float) for k, v in (props or {}).items()}
    with open(path, "w", encoding="utf-8", newline="\n") as f:
        _gocad_head(f, "VSet", name, list(props))
        for i, p in enumerate(np.asarray(xyz, float).reshape(-1, 3)):
            vals = "".join(f" {_fmt(props[k][i])}" for k in props)
            f.write(f"{'PVRTX' if props else 'VRTX'} {i + 1} {_fmt(p[0])} {_fmt(p[1])} {_fmt(p[2])}{vals}\n")
        f.write("END\n")


# ------------------------------------------------------------------ STL
def read_stl(path):
    """Triangle corners (m, 3, 3) and the solid's name from an ASCII or binary STL."""
    with open(path, "rb") as f:
        data = f.read()
    name = os.path.splitext(os.path.basename(path))[0]
    if len(data) >= 84:
        n = struct.unpack("<I", data[80:84])[0]
        if 84 + 50 * n == len(data):                       # binary: the size says so (some start with "solid")
            rec = np.frombuffer(data, dtype=np.dtype([("n", "<f4", 3), ("v", "<f4", (3, 3)), ("a", "<u2")]),
                                count=n, offset=84)
            return rec["v"].astype(np.float64), name
    txt = data.decode("ascii", "replace")
    m = re.match(r"\s*solid[ \t]*([^\r\n]*)", txt)
    if m and m.group(1).strip():
        name = m.group(1).strip()
    nums = re.findall(r"vertex\s+(\S+)\s+(\S+)\s+(\S+)", txt)
    v = np.array(nums, dtype=np.float64)
    if len(v) % 3:
        raise ValueError(f"{os.path.basename(path)}: not a complete STL (vertices not in threes)")
    return v.reshape(-1, 3, 3), name


def write_stl(path, name, vertices, triangles):
    v = np.asarray(vertices, float)
    t = np.asarray(triangles, np.int64)
    a, b, c = v[t[:, 0]], v[t[:, 1]], v[t[:, 2]]
    nrm = np.cross(b - a, c - a)
    ln = np.linalg.norm(nrm, axis=1)
    nrm = nrm / np.where(ln > 0, ln, 1.0)[:, None]
    nm = re.sub(r"\s+", "_", name) or "solid"
    with open(path, "w", encoding="ascii", errors="replace", newline="\n") as f:
        f.write(f"solid {nm}\n")
        for k in range(len(t)):
            f.write(f"facet normal {nrm[k, 0]:.6e} {nrm[k, 1]:.6e} {nrm[k, 2]:.6e}\n outer loop\n")
            for p in (a[k], b[k], c[k]):
                f.write(f"  vertex {p[0]:.6f} {p[1]:.6f} {p[2]:.6f}\n")
            f.write(" endloop\nendfacet\n")
        f.write(f"endsolid {nm}\n")


# ------------------------------------------------------------------ PLY
_PLY_T = {"char": "i1", "int8": "i1", "uchar": "u1", "uint8": "u1", "short": "i2", "int16": "i2", "ushort": "u2",
          "uint16": "u2", "int": "i4", "int32": "i4", "uint": "u4", "uint32": "u4", "float": "f4",
          "float32": "f4", "double": "f8", "float64": "f8"}


def read_ply(path):
    """(vertices (n,3), faces triangulated (m,3), vertex properties {name: array}) from a PLY file."""
    with open(path, "rb") as f:
        data = f.read()
    end = data.find(b"end_header")
    if not data.startswith(b"ply") or end < 0:
        raise ValueError(f"{os.path.basename(path)}: not a PLY file")
    hdr = data[:end].decode("ascii", "replace").splitlines()
    body = data[data.index(b"\n", end) + 1:]
    fmt, elems = "ascii", []
    for line in hdr:
        t = line.split()
        if not t:
            continue
        if t[0] == "format":
            fmt = t[1]
        elif t[0] == "element":
            elems.append([t[1], int(t[2]), []])
        elif t[0] == "property" and elems:
            if t[1] == "list":
                elems[-1][2].append(("list", t[2], t[3], t[4]))
            else:
                elems[-1][2].append((t[1], t[2]))
    verts, faces, vprops = None, [], {}
    if fmt == "ascii":
        rows = body.decode("ascii", "replace").split("\n")
        r = 0
        for name, count, props in elems:
            if name == "vertex":
                arr = np.array([rows[r + k].split()[:len(props)] for k in range(count)], dtype=np.float64)
                names = [p[1] for p in props]
                verts = arr[:, [names.index(c) for c in ("x", "y", "z")]]
                vprops = {nm: arr[:, k] for k, nm in enumerate(names) if nm not in ("x", "y", "z")}
            elif name == "face":
                for k in range(count):
                    t = rows[r + k].split()
                    nidx = int(t[0])
                    faces.append([int(x) for x in t[1:1 + nidx]])
            r += count
    else:
        end_ = "<" if "little" in fmt else ">"
        pos = 0
        for name, count, props in elems:
            if all(p[0] != "list" for p in props):
                dt = np.dtype([(p[1], end_ + _PLY_T[p[0]]) for p in props])
                arr = np.frombuffer(body, dtype=dt, count=count, offset=pos)
                pos += dt.itemsize * count
                if name == "vertex":
                    verts = np.column_stack([arr[c].astype(np.float64) for c in ("x", "y", "z")])
                    vprops = {p[1]: arr[p[1]].astype(np.float64) for p in props if p[1] not in ("x", "y", "z")}
            else:
                for _k in range(count):
                    row = []
                    for p in props:
                        if p[0] == "list":
                            ct, it = np.dtype(end_ + _PLY_T[p[1]]), np.dtype(end_ + _PLY_T[p[2]])
                            nidx = int(np.frombuffer(body, ct, 1, pos)[0])
                            pos += ct.itemsize
                            vals = np.frombuffer(body, it, nidx, pos)
                            pos += it.itemsize * nidx
                            if name == "face" and not row:
                                row = [int(x) for x in vals]
                        else:
                            pos += np.dtype(_PLY_T[p[0]]).itemsize
                    if name == "face":
                        faces.append(row)
    if verts is None:
        raise ValueError(f"{os.path.basename(path)}: no vertices")
    return verts, _fan(faces), vprops


def _fan(faces):
    """Polygons (vertex index lists) as triangles (fans)."""
    out = [(f[0], f[k], f[k + 1]) for f in faces for k in range(1, len(f) - 1)]
    return np.array(out, dtype=np.int64).reshape(-1, 3)


def write_ply(path, vertices, triangles, comment="QGeo 3D"):
    v = np.asarray(vertices, float)
    t = np.asarray(triangles, np.int64)
    with open(path, "w", encoding="ascii", newline="\n") as f:
        f.write(f"ply\nformat ascii 1.0\ncomment {comment}\nelement vertex {len(v)}\nproperty double x\n"
                f"property double y\nproperty double z\nelement face {len(t)}\n"
                "property list uchar int vertex_indices\nend_header\n")
        for p in v:
            f.write(f"{p[0]:.6f} {p[1]:.6f} {p[2]:.6f}\n")
        for a, b, c in t:
            f.write(f"3 {a} {b} {c}\n")


# ------------------------------------------------------------------ OFF
def read_off(path):
    with open(path, "r", encoding="ascii", errors="replace") as f:
        words = []
        for line in f:
            line = line.split("#", 1)[0]
            words.extend(line.split())
    if not words or not words[0].upper().endswith("OFF"):
        raise ValueError(f"{os.path.basename(path)}: not an OFF file")
    k = 1
    nv, nf = int(words[k]), int(words[k + 1])
    k += 3
    v = np.array(words[k:k + 3 * nv], dtype=np.float64).reshape(nv, 3)
    k += 3 * nv
    faces = []
    for _i in range(nf):
        n = int(words[k])
        faces.append([int(x) for x in words[k + 1:k + 1 + n]])
        k += 1 + n
        while k < len(words) and not _isint_face(words, k, nf - len(faces)):
            k += 1                                            # (colour values after a face)
    return v, _fan(faces)


def _isint_face(words, k, left):
    """True when words[k] can start the next face (an integer count) - skips per-face colours."""
    if left <= 0:
        return True
    try:
        n = int(words[k])
    except ValueError:
        return False
    return n >= 3


def write_off(path, vertices, triangles):
    v = np.asarray(vertices, float)
    t = np.asarray(triangles, np.int64)
    with open(path, "w", encoding="ascii", newline="\n") as f:
        f.write(f"OFF\n{len(v)} {len(t)} 0\n")
        for p in v:
            f.write(f"{p[0]:.6f} {p[1]:.6f} {p[2]:.6f}\n")
        for a, b, c in t:
            f.write(f"3 {a} {b} {c}\n")


# ------------------------------------------------------------------ XYZ columns
def read_xyz(path):
    """Points from a file of columns (space, tab, comma or semicolon separated). A first line that isn't all
    numbers is taken as the column names; lines starting # or / are skipped. X, Y, Z are the columns named so
    (east / north / rl ...) or else the first three. Returns (xyz (n,3), {other column: array})."""
    rows, names = [], None
    with open(path, "r", encoding="utf-8", errors="replace") as f:
        for line in f:
            s = line.strip()
            if not s or s[0] in "#/!":
                continue
            t = re.split(r"[,\t; ]+", s)
            if names is None and not rows and not all(_isnum(x) for x in t):
                names = [x.strip('"') for x in t]
                continue
            if all(_isnum(x) for x in t):
                rows.append([float(x) for x in t])
    if not rows:
        raise ValueError(f"{os.path.basename(path)}: no rows of numbers")
    w = min(len(r) for r in rows)
    if w < 3:
        raise ValueError(f"{os.path.basename(path)}: fewer than three columns")
    a = np.array([r[:w] for r in rows], dtype=np.float64)
    names = (names or [])[:w] + [f"C{k + 1}" for k in range(len(names or []), w)]
    up = [re.sub(r"[^A-Z]", "", n.upper()) for n in names]

    def col(cands, default):
        return next((k for k, n in enumerate(up) if n in cands), default)
    ix = col(("X", "EAST", "EASTING", "E"), 0)
    iy = col(("Y", "NORTH", "NORTHING", "N"), 1 if ix != 1 else 0)
    iz = col(("Z", "RL", "ELEV", "ELEVATION", "HEIGHT", "H"), 2)
    if len({ix, iy, iz}) < 3:
        ix, iy, iz = 0, 1, 2
    props = {names[k]: a[:, k] for k in range(w) if k not in (ix, iy, iz)}
    return a[:, [ix, iy, iz]], props


def write_xyz(path, xyz, props=None):
    props = {k: np.asarray(v) for k, v in (props or {}).items()}
    xyz = np.asarray(xyz, float).reshape(-1, 3)
    names = [re.sub(r"\s+", "_", k) for k in props]
    with open(path, "w", encoding="utf-8", newline="\n") as f:
        f.write("X Y Z" + "".join(" " + n for n in names) + "\n")
        for i, p in enumerate(xyz):
            f.write(f"{p[0]:.4f} {p[1]:.4f} {p[2]:.4f}" + "".join(f" {props[k][i]}" for k in props) + "\n")


# ------------------------------------------------------------------ one entry point
MESH_EXT = (".stl", ".ply", ".off")
GOCAD_EXT = (".ts", ".pl", ".vs", ".vo", ".so", ".gp")
POINT_EXT = (".xyz", ".pts")


def is_gocad(path):
    try:
        with open(path, "rb") as f:
            return f.read(64).lstrip().upper().startswith(b"GOCAD ")
    except OSError:
        return False


def _dxf_objects(path):
    """A DXF's contents by CAD layer: its faces as wireframes (one a layer; one in all when only one layer has
    faces), its 3D polylines / lines as lines and its points as points (labels / text left out). Heights as drawn."""
    from osgeo import ogr
    from .mesh import read_ogr
    ds = ogr.Open(path)
    if ds is None:
        raise IOError(f"can't open {os.path.basename(path)}")
    lines, pts, face_layers = {}, {}, set()
    for lyr in ds:
        defn = lyr.GetLayerDefn()
        il = defn.GetFieldIndex("Layer")
        it = defn.GetFieldIndex("Text")
        lyr.ResetReading()
        for f in lyr:
            g = f.GetGeometryRef()
            if g is None:
                continue
            ly = (f.GetField(il) if il >= 0 else None) or "0"
            gt = ogr.GT_Flatten(g.GetGeometryType())
            if gt in (ogr.wkbPoint, ogr.wkbMultiPoint):
                if it >= 0 and f.GetField(it):
                    continue                              # a label
                parts = [g] if gt == ogr.wkbPoint else [g.GetGeometryRef(k) for k in range(g.GetGeometryCount())]
                pts.setdefault(ly, []).extend(q.GetPoint() for q in parts)
            elif gt in (ogr.wkbLineString, ogr.wkbMultiLineString):
                parts = [g] if gt == ogr.wkbLineString else [g.GetGeometryRef(k) for k in range(g.GetGeometryCount())]
                for q in parts:
                    xyz = np.array([q.GetPoint(k) for k in range(q.GetPointCount())], float).reshape(-1, 3)
                    if len(xyz) >= 2:
                        lines.setdefault(ly, []).append(xyz)
            else:
                face_layers.add(ly)
    ds = None
    stem = os.path.splitext(os.path.basename(path))[0]
    out = []
    try:
        whole = read_ogr(path)
    except Exception:
        whole = None
    if whole is not None and len(whole.triangles):
        if len(face_layers) > 1:
            for ly in sorted(face_layers):
                try:
                    m = read_ogr(path, {ly})
                except Exception:  # nosec B112 - a layer whose faces can't be read is left out; the rest still opens
                    continue
                if len(m.triangles):
                    out.append(("mesh", ly, m.vertices, m.triangles, {}))
        if not out:
            one = next(iter(face_layers)) if len(face_layers) == 1 else None
            out.append(("mesh", one if one and one != "0" else stem, whole.vertices, whole.triangles, {}))
    for ly in sorted(lines):
        out.append(("lines", ly, lines[ly], {}))
    for ly in sorted(pts):                    # (named apart from the same layer's lines: each needs its own name)
        out.append(("points", f"{ly} points" if ly in lines else ly, np.array(pts[ly], float).reshape(-1, 3), {}))
    if not out:
        raise ValueError(f"{os.path.basename(path)}: no faces, lines or points")
    return out


def dxf_has_vectors(path):
    """True when a DXF holds lines or points (not only faces)."""
    try:
        return any(o[0] in ("lines", "points") for o in _objects(path))
    except Exception:
        return False


def read_any(path):
    """Reader tuples for any of the formats above (by content where the suffix is shared)."""
    low = path.lower()
    if low.endswith(".dxf"):
        return _dxf_objects(path)
    if low.endswith(GOCAD_EXT) or is_gocad(path):
        return gocad_objects(path)
    name = os.path.splitext(os.path.basename(path))[0]
    if low.endswith(".stl"):
        tris, nm = read_stl(path)
        v, t = soup_to_mesh(tris)
        return [("mesh", nm, v, t, {})]
    if low.endswith(".ply"):
        v, t, p = read_ply(path)
        return [("mesh", name, v, t, p)] if len(t) else [("points", name, v, p)]
    if low.endswith(".off"):
        v, t = read_off(path)
        return [("mesh", name, v, t, {})]
    if low.endswith(POINT_EXT + (".txt",)):
        xyz, p = read_xyz(path)
        return [("points", name, xyz, p)]
    raise ValueError(f"{os.path.basename(path)}: format not recognised")


def soup_to_mesh(tris, tol=1e-4):
    """Shared vertices for a triangle soup (m,3,3): (vertices, triangles); corners closer than tol merge."""
    pts = np.asarray(tris, float).reshape(-1, 3)
    if not len(pts):
        return np.zeros((0, 3)), np.zeros((0, 3), np.int64)
    key = np.round(pts / tol).astype(np.int64)
    _u, first, inv = np.unique(key, axis=0, return_index=True, return_inverse=True)
    faces = np.asarray(inv).reshape(-1, 3)
    ok = (faces[:, 0] != faces[:, 1]) & (faces[:, 1] != faces[:, 2]) & (faces[:, 0] != faces[:, 2])
    return pts[first], faces[ok]


# ------------------------------------------------------------------ DWG through the ODA File Converter
ODA_PATH = None          # set by the GUI: a converter the user pointed at


def oda_converter():
    """Path of the ODA File Converter (free, from the Open Design Alliance), or None."""
    import glob
    if ODA_PATH and os.path.isfile(ODA_PATH):
        return ODA_PATH
    cands = []
    for root in (os.environ.get("ProgramFiles", r"C:\Program Files"), os.environ.get("ProgramFiles(x86)", ""),
                 os.path.expanduser("~")):
        if root:
            cands += glob.glob(os.path.join(root, "ODA", "ODAFileConverter*", "ODAFileConverter.exe"))
    cands += glob.glob("/usr/bin/ODAFileConverter") + glob.glob("/Applications/ODAFileConverter.app/Contents/MacOS/*")
    return sorted(cands)[-1] if cands else None


def dwg_to_dxf(dwg, out_dir, version="ACAD2018", timeout_s=300):
    """Convert one .dwg to .dxf with the ODA File Converter; the .dxf's path. (It converts folders, so the file is
    copied into a folder of its own first.)"""
    import shutil
    import subprocess  # nosec B404 - runs the converter the user installed, with fixed arguments
    exe = oda_converter()
    if exe is None:
        raise RuntimeError("DWG needs the free ODA File Converter (opendesign.com ▸ Guestfiles ▸ ODA File "
                           "Converter). Install it, or save the drawing as DXF in AutoCAD")
    src = os.path.join(out_dir, "dwg_in")
    dst = os.path.join(out_dir, "dxf_out")
    os.makedirs(src, exist_ok=True)
    os.makedirs(dst, exist_ok=True)
    shutil.copy2(dwg, os.path.join(src, os.path.basename(dwg)))
    flags = 0x08000000 if os.name == "nt" else 0                 # (no console window on Windows)
    subprocess.run([exe, src, dst, version, "DXF", "0", "1", "*.DWG"], check=False, timeout=timeout_s,  # nosec B603
                   creationflags=flags)
    out = os.path.join(dst, os.path.splitext(os.path.basename(dwg))[0] + ".dxf")
    if not os.path.exists(out):
        hits = [os.path.join(dst, f) for f in os.listdir(dst) if f.lower().endswith(".dxf")]
        if not hits:
            raise RuntimeError("the ODA File Converter didn't write a DXF")
        out = hits[0]
    return out


def dxf_to_dwg(dxf, out_path, version="ACAD2018", timeout_s=300):
    """Convert a .dxf (written by QGeo 3D's DXF export) to .dwg with the ODA File Converter."""
    import shutil
    import subprocess  # nosec B404
    import tempfile
    exe = oda_converter()
    if exe is None:
        raise RuntimeError("DWG needs the free ODA File Converter (opendesign.com ▸ Guestfiles ▸ ODA File "
                           "Converter)")
    work = tempfile.mkdtemp(prefix="qgeo_dwg_")
    src, dst = os.path.join(work, "in"), os.path.join(work, "out")
    os.makedirs(src)
    os.makedirs(dst)
    base = os.path.splitext(os.path.basename(out_path))[0]
    shutil.copy2(dxf, os.path.join(src, base + ".dxf"))
    flags = 0x08000000 if os.name == "nt" else 0
    subprocess.run([exe, src, dst, version, "DWG", "0", "1", "*.DXF"], check=False, timeout=timeout_s,  # nosec B603
                   creationflags=flags)
    res = os.path.join(dst, base + ".dwg")
    if not os.path.exists(res):
        raise RuntimeError("the ODA File Converter didn't write a DWG")
    shutil.move(res, out_path)
    return out_path


# ------------------------------------------------------------------ elements (the shape the OMF opener uses)
_CACHE = {}


def _objects(path):
    key = (os.path.abspath(path), os.path.getmtime(path), os.path.getsize(path))
    if key not in _CACHE:
        _CACHE.clear()
        _CACHE[key] = read_any(path)
    return _CACHE[key]


_KIND = {"mesh": "surface", "lines": "lines", "points": "points", "grid": "blocks"}


def summary(path):
    """[(uid, name, kind, info)] for the file's objects (kind: surface, lines, points, blocks)."""
    out = []
    for i, o in enumerate(_objects(path)):
        k = o[0]
        if k == "mesh":
            info = f"{len(o[3]):,} triangles"
        elif k == "lines":
            info = f"{len(o[2]):,} lines"
        elif k == "points":
            info = f"{len(o[2]):,} points"
        else:
            nu, nv, nw = o[2]["n"]
            info = f"{nu}×{nv}×{nw} cells"
        out.append((str(i), o[1], _KIND[k], info))
    return out


def read_element(path, uid):
    """One object as an element dict: surface (vertices, triangles), lines (vertices, segments), points
    (vertices, props) or blocks (xyz in model coordinates, size, rot, origin, data)."""
    o = _objects(path)[int(uid)]
    k, name = o[0], o[1]
    if k == "mesh":
        return {"kind": "surface", "name": name, "uid": uid, "vertices": o[2], "triangles": o[3]}
    if k == "lines":
        verts, segs, n = [], [], 0
        for ln in o[2]:
            verts.append(ln)
            segs += [(n + j, n + j + 1) for j in range(len(ln) - 1)]
            n += len(ln)
        return {"kind": "lines", "name": name, "uid": uid,
                "vertices": np.vstack(verts) if verts else np.zeros((0, 3)), "segments": segs}
    if k == "points":
        return {"kind": "points", "name": name, "uid": uid, "vertices": o[2], "props": o[3]}
    g = o[2]
    u, v, w = (np.asarray(g[a], float) for a in ("u", "v", "w"))
    size = np.array([np.linalg.norm(u), np.linalg.norm(v), np.linalg.norm(w)])
    rot = np.column_stack([u / size[0], v / size[1], w / size[2]])      # model axes (columns) in the world
    nu, nv, nw = g["n"]
    i, j, kk = np.meshgrid(np.arange(nu), np.arange(nv), np.arange(nw), indexing="ij")
    xyz = np.column_stack([i.ravel() * size[0], j.ravel() * size[1], kk.ravel() * size[2]])
    data = [(nm, "cells", a.ravel(), None) for nm, a in g["props"].items()]
    return {"kind": "blocks", "name": name, "uid": uid, "xyz": xyz, "size": np.tile(size, (len(xyz), 1)),
            "rot": rot, "origin": np.asarray(g["origin"], float), "data": data}


# ------------------------------------------------------------------ export helpers (QGeo 3D objects)
def _each(path, items, ext):
    """(path, item) for each item: the path itself for one, <stem>_<name><ext> beside it for several."""
    if len(items) == 1:
        return [(path, items[0])]
    stem = os.path.splitext(path)[0]
    return [(f"{stem}_{re.sub(r'[^A-Za-z0-9]', '', getattr(m, 'name', '') or str(k))}{ext}", m)
            for k, m in enumerate(items, 1)]


def export_meshes(fmt, path, meshes):
    if fmt == "gc_ts":
        write_tsurf(path, [(m.name or "surface", m.vertices, m.triangles) for m in meshes])
        return f"{len(meshes)} TSurf object(s) -> {path}"
    fn = {"stl": lambda p, m: write_stl(p, m.name or "solid", m.vertices, m.triangles),
          "ply": lambda p, m: write_ply(p, m.vertices, m.triangles),
          "off": lambda p, m: write_off(p, m.vertices, m.triangles)}[fmt]
    outs = _each(path, list(meshes), "." + fmt)
    for p, m in outs:
        fn(p, m)
    return path if len(outs) == 1 else f"{len(outs)} files next to {path}"


def _numeric(rows, name):
    out = np.full(len(rows), np.nan)
    for i, r in enumerate(rows):
        try:
            out[i] = float(r.get(name))
        except (TypeError, ValueError):
            pass
    return out


def export_points(fmt, path, xyz, fields, rows, name):
    names = [f[0] for f in fields if f[0].upper() not in ("EAST", "NORTH", "RL", "X", "Y", "Z")]
    props = {n: _numeric(rows, n) for n in names}
    props = {n: a for n, a in props.items() if np.isfinite(a).any()}     # numbers only
    if fmt == "gc_vs":
        write_vset(path, name, xyz, props)
    else:
        write_xyz(path, xyz, props)
    return f"{len(xyz):,} points -> {path}"


def export_strings(path, strings, name):
    write_pline(path, [(name, [np.asarray(s["pts"], float) for s in strings])])
    return f"{len(strings)} lines -> {path}"
