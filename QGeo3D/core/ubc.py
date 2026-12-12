# -*- coding: utf-8 -*-
"""UBC-GIF 3D mesh (.msh) and model files - geophysical inversion voxels (MAG3D, MVI, GRAV3D, DCIP3D ...).

Mesh (.msh), text:
    nx ny nz
    x0 y0 z0            top south-west corner of the mesh (z0 = the top's elevation)
    dx ... (nx widths, west -> east)     "n*w" means n cells of width w
    dy ... (ny widths, south -> north)
    dz ... (nz thicknesses, top -> down)
Model (.mod / .sus / .den / .con / .chg / .amp ...), text: one value per cell (or 3 columns for a vector model:
the amplitude is used), z changing fastest (top -> down), then x (west -> east), then y (south -> north).

Cells marked inactive (air, topography: -100, -1, -99999 ... for models that can't be negative, or a value
given) are left out, so a 3 M cell inversion loads as the blocks it really has. Each model file of the same mesh
(same cell count, beside it) becomes a field. Read only; nothing is written."""
import glob
import os
import re

import numpy as np

MODEL_EXTS = (".mod", ".sus", ".den", ".con", ".chg", ".amp", ".mag", ".kap", ".res", ".ip")
INACTIVE = (-100.0, -99999.0, -9999.0, -1e-08, 1e-08, -1.0, 99999.0)


def _tokens(text):
    """Numbers of a mesh line block, with n*w expanded."""
    out = []
    for t in text.replace(",", " ").split():
        if "*" in t:
            n, w = t.split("*", 1)
            out += [float(w)] * int(float(n))
        else:
            out.append(float(t))
    return out


def is_msh(path):
    """A UBC mesh (not a Leapfrog .msh): 3 whole numbers, then 3 numbers."""
    try:
        with open(path, "r", errors="replace") as f:
            a = f.readline().split()
            b = f.readline().split()
        return len(a) == 3 and all(re.fullmatch(r"\d+", t) for t in a) and len(b) >= 3 and \
            all(re.fullmatch(r"[-+]?\d*\.?\d+([eE][-+]?\d+)?", t) for t in b[:3])
    except (OSError, UnicodeDecodeError):
        return False


def read_msh(path):
    """{n: (nx, ny, nz), origin: (x0, y0, z0 top), dx, dy, dz (arrays)}."""
    with open(path, "r", errors="replace") as f:
        lines = [ln for ln in f.read().splitlines() if ln.strip() and not ln.lstrip().startswith("!")]
    nx, ny, nz = (int(float(t)) for t in lines[0].split()[:3])
    x0, y0, z0 = (float(t) for t in lines[1].split()[:3])
    rest = _tokens(" ".join(lines[2:]))
    if len(rest) < nx + ny + nz:
        raise ValueError(f"{os.path.basename(path)}: {len(rest)} cell sizes for {nx}+{ny}+{nz} cells")
    dx = np.array(rest[:nx])
    dy = np.array(rest[nx:nx + ny])
    dz = np.array(rest[nx + ny:nx + ny + nz])
    return {"n": (nx, ny, nz), "origin": (x0, y0, z0), "dx": dx, "dy": dy, "dz": dz}


def read_model(path, ncells):
    """Cell values in file order (z fastest, then x, then y); the amplitude of a 3-column vector model."""
    with open(path, "r", errors="replace") as f:
        txt = f.read()
    v = np.array(txt.split(), dtype=float)
    if len(v) == ncells:
        return v
    if len(v) == 3 * ncells:
        v = v.reshape(ncells, 3)
        return np.sqrt((v ** 2).sum(axis=1))
    raise ValueError(f"{os.path.basename(path)}: {len(v)} values for {ncells} cells")


def models_for(msh_path):
    """Model files beside a mesh that fit it: same name first, then any other model file in the folder."""
    d = os.path.dirname(msh_path) or "."
    stem = os.path.splitext(os.path.basename(msh_path))[0].lower()
    files = [p for p in glob.glob(os.path.join(d, "*")) if os.path.splitext(p)[1].lower() in MODEL_EXTS]
    files.sort(key=lambda p: (os.path.splitext(os.path.basename(p))[0].lower() != stem, p.lower()))
    return files


def mesh_for(model_path):
    """The mesh of a model file: same name .msh, else the only .msh in the folder."""
    d = os.path.dirname(model_path) or "."
    same = os.path.splitext(model_path)[0] + ".msh"
    if os.path.exists(same) and is_msh(same):
        return same
    cands = [p for p in glob.glob(os.path.join(d, "*.msh")) if is_msh(p)]
    return cands[0] if len(cands) == 1 else None


def _field_name(path, stem_mesh):
    s = os.path.splitext(os.path.basename(path))[0]
    low = s.lower()
    for key, name in (("ampl", "amplitude"), ("sus", "susceptibility"), ("den", "density"),
                      ("res", "resistivity"), ("con", "conductivity"), ("chg", "chargeability")):
        if key in low or path.lower().endswith("." + key[:3]):
            return name if s.lower() == stem_mesh.lower() else f"{name}_{s}"
    return re.sub(r"[^A-Za-z0-9_]", "_", s)


def read_blockmodel(path, inactive=None, keep_padding=True):
    """A UBC mesh with its model file(s) -> BlockModel.from_dict input. `path` is the .msh or a model file.
    inactive: cell value meaning 'no cell' (default: the usual air / topography flags)."""
    msh = path if path.lower().endswith(".msh") else mesh_for(path)
    if msh is None:
        raise ValueError("no UBC mesh (.msh) found beside the model file")
    m = read_msh(msh)
    nx, ny, nz = m["n"]
    n = nx * ny * nz
    files = [path] if not path.lower().endswith(".msh") else models_for(msh)
    stem = os.path.splitext(os.path.basename(msh))[0]
    data, notes = {}, []
    for p in files:
        try:
            v = read_model(p, n)
        except ValueError as e:
            if p == files[0] and not path.lower().endswith(".msh"):
                raise
            notes.append(f"{os.path.basename(p)} skipped: {e}")
            continue
        name = _field_name(p, stem)
        while name in data:
            name += "_2"
        data[name] = v
    if not data:
        raise ValueError(f"no model file for {os.path.basename(msh)} (.mod / .sus / .den ...) beside it")

    # cell centres and sizes, in file order: z fastest (top down), then x, then y
    x0, y0, z0 = m["origin"]
    xc = x0 + np.cumsum(m["dx"]) - m["dx"] / 2
    yc = y0 + np.cumsum(m["dy"]) - m["dy"] / 2
    zc = z0 - (np.cumsum(m["dz"]) - m["dz"] / 2)
    J, I, K = np.meshgrid(np.arange(ny), np.arange(nx), np.arange(nz), indexing="ij")    # y, x, z order
    I, J, K = I.ravel(), J.ravel(), K.ravel()

    # active cells: a value that isn't an inactive flag in any field
    first = next(iter(data.values()))
    flags = INACTIVE if inactive is None else (float(inactive),)
    act = np.isfinite(first)
    for fl in flags:
        act &= ~np.isclose(first, fl, rtol=0, atol=abs(fl) * 1e-9 + 1e-12)
    dropped = int((~act).sum())
    if not keep_padding:
        core = lambda w: w <= np.median(w) * 1.0001          # noqa: E731
        act &= core(m["dx"])[I] & core(m["dy"])[J]
    I, J, K = I[act], J[act], K[act]
    xyz = np.column_stack([xc[I], yc[J], zc[K]])
    size = np.column_stack([m["dx"][I], m["dy"][J], m["dz"][K]])
    data = {k: v[act] for k, v in data.items()}
    if dropped:
        notes.append(f"{dropped:,} of {n:,} cells are air / inactive and were left out")
    core_dx, core_dy = float(np.median(m["dx"])), float(np.median(m["dy"]))
    desc = {k: f"from {os.path.basename(p)}" for k, p in zip(data, files)}
    return {"name": stem, "fields": list(data), "data": data, "xyz": xyz, "size": size, "notes": notes,
            "descriptions": desc, "mesh": {"n": (nx, ny, nz), "origin": m["origin"],
                                           "core": (core_dx, core_dy, float(m["dz"][0]))}}
