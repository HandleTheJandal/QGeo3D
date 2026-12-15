"""What the 3D view holds, kept with the QGIS project.

- Read-only imports (wireframes from .tridb / DXF / OBJ / Datamine / Surpac files, block models read from their
  file) are recorded in the project - file, coordinate system, name, look - and read again from their files when
  the project's 3D window opens.
- Each wireframe's colour, opacity, triangle edges and on / off, keyed by where it comes from (also the ones
  saved in a GeoPackage, which come back from there).
- Qgis2threejs keeps its 3D settings (layers drawn, Draw as, sizes ...) in `<project>.qto3settings`, written
  only when its window closes: they are now also written whenever the project is saved, and follow a
  "Save As" to the new name.

The record is kept up to date in the project (checked every 2 s), so a QGIS save always has it. Nothing is
written before the project's own record has been read back, so opening a project and saving it without opening
the 3D view keeps what was there.
"""
import contextlib
import json
import os

OBJLIST_EXT = (".omf", ".dxf", ".ts", ".pl", ".vs", ".vo", ".so", ".stl", ".ply", ".off", ".xyz", ".pts")   # (opened through the object list: one read a file)
import shutil

from qgis.core import QgsCoordinateReferenceSystem, QgsProject
from qgis.PyQt.QtCore import QObject, QTimer

from ..core.q2thook import log

KEY = ("QGeo3D", "imports")
BM_EXT = (".dat", ".dm", ".bmf", ".mdl")


def _crs_str(c):
    if c is None:
        return ""
    if isinstance(c, str):
        return c
    try:
        return c.authid() or c.toWkt()
    except Exception:
        return ""


def _crs(s):
    if not s:
        return None
    c = QgsCoordinateReferenceSystem(s)
    if not c.isValid():
        c = QgsCoordinateReferenceSystem.fromWkt(s)
    return c if c.isValid() else None


def _norm(p):
    return os.path.normcase(os.path.abspath(p)) if p else ""


def _store(p):
    """As QGIS stores layer paths: relative to the project file when the project is saved that way."""
    try:
        return QgsProject.instance().pathResolver().writePath(p) or p
    except Exception:
        return p


def _load(p):
    try:
        return QgsProject.instance().pathResolver().readPath(p) or p
    except Exception:
        return p


class ProjectState(QObject):
    def __init__(self, plugin):
        super().__init__(plugin.iface.mainWindow())
        self.plugin = plugin
        self._ready = False              # the project's record has been read back (or it had none)
        self._restoring = False
        self._gen = 0                    # one per project read: a late "settled" from an earlier one is ignored
        self._settle = None              # the record just restored, while its looks are being put back
        self._file = QgsProject.instance().fileName()
        self._timer = QTimer(self)
        self._timer.setInterval(2000)
        self._timer.timeout.connect(self.sync)
        self._timer.start()
        prj = QgsProject.instance()
        prj.projectSaved.connect(self._saved)
        prj.writeProject.connect(self._writing)      # a save straight after an import still has it
        prj.readProject.connect(self._read)
        prj.cleared.connect(self._cleared)
        raw, _ok = prj.readEntry(*KEY, "")
        self._ready = not raw

    def stop(self):
        self._timer.stop()
        prj = QgsProject.instance()
        for sig, slot in ((prj.projectSaved, self._saved), (prj.writeProject, self._writing), (prj.readProject, self._read),
                          (prj.cleared, self._cleared)):
            try:
                sig.disconnect(slot)
            except (TypeError, RuntimeError):
                pass

    # ------------------------------------------------------------------ project signals
    def _cleared(self):
        self._ready = False
        self._gen += 1
        self._settle = None
        self._file = ""
        QTimer.singleShot(0, self._blankReady)

    def _blankReady(self):
        """A new, empty project (not one being opened - that has its file name by now, and _read follows): it has
        no record to read back, so what is made in it is recorded from the start."""
        prj = QgsProject.instance()
        if not self._ready and not prj.fileName():
            raw, _ok = prj.readEntry(*KEY, "")
            self._ready = not raw

    def _read(self, *_a):
        self._file = QgsProject.instance().fileName()
        raw, _ok = QgsProject.instance().readEntry(*KEY, "")
        self._ready = not raw
        self._gen += 1
        self._settle = None
        w = self.plugin._q2tAlive()
        if w is not None:                                 # a 3D window is open: bring the project's things in
            st = QgsProject.instance().fileName() + ".qto3settings"
            if os.path.exists(st) and hasattr(w, "loadSettings"):
                # Qgis2threejs keeps the layers of the project it opened with: the opened project's own 3D
                # settings (which layers are drawn, and how) replace them
                QTimer.singleShot(300, lambda: self._loadQ2T(w, st))
            QTimer.singleShot(2500, self.restore)

    def _loadQ2T(self, w, path):
        # Qgis2threejs unticks every layer of its list, then ticks those of the settings. That is the saved 3D
        # view coming back, not the user switching layers: with the two-way link it must not switch the same
        # layers off in the QGIS Layers panel (the map's own visibility would change, and the project with it)
        ls = getattr(self.plugin, "layerSync", None)
        two_way = getattr(ls, "twoWay", None)
        try:
            if self.plugin._q2tAlive() is w:
                if two_way:
                    ls.twoWay = False
                w.loadSettings(path)
        except Exception as e:
            log(f"3D settings of the project: {e}")
        finally:
            if two_way:
                ls.twoWay = two_way

    def _writing(self, *_a):
        """QGIS is writing the project: bring the record up to date first (the timer may not have run yet)."""
        try:
            self.sync()
        except Exception as e:
            log(f"3D record on save: {e}")

    def _saved(self):
        """QGIS saved the project: Qgis2threejs' 3D settings go with it (and with a Save As to the new name)."""
        new = QgsProject.instance().fileName()
        old, self._file = self._file, new
        w = self.plugin._q2tAlive()
        try:
            if w is not None:
                try:
                    w.settings.setAnimationData(w.ui.animationPanel.data())
                except Exception as e:
                    log(f"3D settings (animation): {e}")
                w.settings.saveSettings()
            elif old and new and _norm(old) != _norm(new) and os.path.exists(old + ".qto3settings") \
                    and not os.path.exists(new + ".qto3settings"):
                shutil.copy2(old + ".qto3settings", new + ".qto3settings")
        except Exception as e:
            log(f"Could not save the 3D settings with the project: {e}")

    # ------------------------------------------------------------------ the record
    @staticmethod
    def _look(h, mid):
        try:
            sp = json.loads(h.payloads[mid])
        except (KeyError, ValueError, TypeError):
            sp = {}
        return {"color": sp.get("color"), "opacity": float(sp.get("opacity", 1.0)), "edges": not sp.get("noEdges"),
                "hidden": mid in h.hiddenMeshes}

    def _lookSource(self, mid, m):
        """The file a wireframe's look is recorded under. A saved wireframe: the GeoPackage the saved wireframes
        are kept in (one made in this session has no source of its own until it is read from there again)."""
        src = getattr(m, "source", "") or ""
        if str(mid).startswith("built"):
            try:
                src = self.plugin.dock.wireframeGpkg() or src
            except Exception:  # nosec B110 - no wireframe file: the strings file is kept
                pass
        return src

    def _lookKey(self, mid, m):
        """Where a wireframe's look is kept in the record: its file - and, for the saved wireframes of a strings
        GeoPackage (several in one file), its number there."""
        src = self._lookSource(mid, m)
        if not src:
            return ""
        return _store(src) + (f"|#{str(mid)[5:]}" if str(mid).startswith("built") else "")

    def _lookOf(self, looks, mid, m):
        """A wireframe's look from the record (a record from before 12 Dec 2026 has one per file)."""
        lk = looks.get(self._lookKey(mid, m))
        if lk is None:
            lk = looks.get(_store(self._lookSource(mid, m)))
        return lk

    def snapshot(self):
        d = self.plugin.dock
        h = d.hook
        imports = getattr(d, "imports", {}) or {}
        try:
            wfgp = _norm(d.wireframeGpkg())
        except Exception:
            wfgp = ""
        items, looks = [], {}
        for mid, m in h.meshes.items():
            if str(mid).startswith("qwf:"):      # a wireframe layer's: its look is the layer's QGIS style
                continue
            k = self._lookKey(mid, m)
            if k:
                looks[k] = self._look(h, mid)
        for key, info in imports.items():
            kind, path = info.get("kind"), info.get("path") or ""
            if not path or not os.path.isfile(path):
                continue
            if kind == "mesh" and key in h.meshes:
                if path.lower().endswith(".gpkg"):        # GeoPackage wireframes come back from their GeoPackage
                    continue
                if wfgp and _norm(path) == wfgp:
                    continue
                m = h.meshes[key]
                items.append({"kind": "mesh", "path": _store(path), "crs": _crs_str(info.get("crs")), "name": m.name,
                              "look": self._look(h, key)})
            elif kind == "blocks" and key in h.blockModels and (os.path.splitext(path)[1].lower() in BM_EXT or
                                                               getattr(h.blockModels[key], "table_cfg", None)):
                bm = h.blockModels[key]
                e = {"kind": "blocks", "path": _store(path), "crs": _crs_str(info.get("crs")), "name": bm.name,
                     "hidden": key in h.hiddenMeshes}
                cfg = getattr(bm, "table_cfg", None)
                if cfg and os.path.splitext(path)[1].lower() not in BM_EXT:   # read from a CSV / Excel table
                    e["table"] = {k: v for k, v in cfg.items() if k != "path"}
                if key == getattr(d, "bmId", None):
                    e["view"] = {"field": d.cbBmField.currentText(), "filters": [list(f) for f in d._bmFilters()],
                                 "hide": d.leBmHide.text(), "air": d.cbBmAir.isChecked(),
                                 "display": d.cbBmDisplay.currentData(), "shrink": d.spBmShrink.value(),
                                 "opacity": d.spBmOp.value()}
                items.append(e)
            elif kind == "overlay" and str(key).startswith("cloud:") and key in h.overlays:
                ci = getattr(d, "_clouds", {}).get(key) or {}
                items.append({"kind": "cloud", "path": _store(path), "crs": _crs_str(info.get("crs")),
                               "name": ci.get("name") or str(key)[6:], "opts": ci.get("opts") or {},
                               "hidden": key in h.hiddenOverlays})
            elif kind == "overlay" and str(key).startswith("omf:") and key in h.overlays and \
                    key not in getattr(h, "ghostOverlays", ()):
                items.append({"kind": "omf", "path": _store(path), "crs": _crs_str(info.get("crs")),
                              "name": str(key).split(":", 2)[2], "hidden": key in h.hiddenOverlays})
        return {"items": items, "looks": looks}

    def sync(self):
        """Keep the project's record up to date (a QGIS save then always has it)."""
        if not self._ready or self._restoring or getattr(self.plugin, "dock", None) is None:
            return
        try:
            snap = self.snapshot()
            if getattr(self, "_settle", None):
                snap = self._savedLooks(snap, self._settle)
            data = json.dumps(snap, sort_keys=True)
        except Exception as e:
            log(f"3D record: {e}")
            return
        prj = QgsProject.instance()
        cur, _ok = prj.readEntry(*KEY, "")
        if cur == data or (not cur and data == json.dumps({"items": [], "looks": {}}, sort_keys=True)):
            return                               # nothing to keep: a project without QGeo 3D things isn't touched
        dirty = prj.isDirty()
        prj.writeEntry(*KEY, data)
        if not dirty and not self._changedByUser(cur, data):
            prj.setDirty(False)                  # only QGeo 3D's bookkeeping changed: no "save?" question for it

    @staticmethod
    def _changedByUser(old, new):
        """Imports added or removed, or a look changed - something worth saving. Not: the same things written
        again in another form (an older record, paths written relative)."""
        try:
            a, b = json.loads(old or "{}"), json.loads(new or "{}")
        except ValueError:
            return True

        def full(p):                             # the same file, written absolute or relative to the project
            return os.path.normcase(os.path.abspath(_load(p))) if p else p

        def items(r):
            return sorted(json.dumps(dict(i, path=full(i.get("path"))), sort_keys=True) for i in (r.get("items") or []))

        def looks(r):
            out = {}
            for k, v in (r.get("looks") or {}).items():
                path, sep, name = k.partition("|")
                out[full(path) + sep + name] = v
            return out
        la, lb = looks(a), looks(b)
        for k in [k for k in la if "|#" not in k and k not in lb]:
            # an older record: one look for all the saved wireframes of a file, now one each - the same looks
            mine = [v for kb, v in lb.items() if kb.startswith(k + "|#")]
            if mine and all(v == la[k] for v in mine):
                lb = {kb: v for kb, v in lb.items() if not kb.startswith(k + "|#")}
                lb[k] = la[k]
        return items(a) != items(b) or la != lb

    # ------------------------------------------------------------------ bring it back
    def restore(self):
        """The project's 3D window is open: read its read-only imports again and give every wireframe its look."""
        d = getattr(self.plugin, "dock", None)
        if d is None or self._restoring:
            return
        raw, _ok = QgsProject.instance().readEntry(*KEY, "")
        try:
            rec = json.loads(raw) if raw else {}
        except ValueError:
            rec = {}
        self._restoring = True
        missing = []
        try:
            h = d.hook
            have = {(_norm(i.get("path")), getattr(h.meshes.get(k) or h.blockModels.get(k), "name", None))
                    for k, i in (getattr(d, "imports", {}) or {}).items()}
            have |= {(_norm(i.get("path")), str(k).split(":", 2)[-1] if str(k).startswith("omf:") else
                      (getattr(d, "_clouds", {}).get(k) or {}).get("name"))
                     for k, i in (getattr(d, "imports", {}) or {}).items() if k in h.overlays}
            tridb, omf = {}, {}
            for it in rec.get("items", []):
                p = it["path"] = _load(it.get("path", ""))
                if (_norm(p), it.get("name")) in have:
                    continue
                if not os.path.isfile(p):
                    missing.append(os.path.basename(p) or "?")
                    continue
                if it.get("kind") == "mesh" and p.lower().endswith(".tridb"):
                    tridb.setdefault(p, []).append(it)
                elif (it.get("kind") == "mesh" and p.lower().endswith(OBJLIST_EXT)) or it.get("kind") == "omf":
                    omf.setdefault(p, []).append(it)            # one read per file, no element picker
                elif it.get("kind") == "cloud":
                    self._cloud(d, it)
                elif it.get("kind") == "mesh":
                    self._mesh(d, it)
                elif it.get("kind") == "blocks":
                    self._blocks(d, it)
            for p, its in omf.items():
                try:
                    from ..core import asciiformats, omf1
                    R = omf1 if p.lower().endswith(".omf") else asciiformats
                    names = {i.get("name") for i in its}
                    summ = R.summary(p)
                    uids = [u for u, nm, _k, _i in summ if nm in names]
                    found = {nm for _u, nm, _k, _i in summ}
                    for i in its:                    # (a mesh read whole, e.g. a faces-only DXF: as before)
                        if i.get("kind") == "mesh" and i.get("name") not in found:
                            self._mesh(d, i)
                    if uids:
                        d._reloading = True
                        try:
                            d.openOmf(p, _crs(its[0].get("crs")) or d.projectCrs(), uids=uids)
                        finally:
                            d._reloading = False
                    for i in its:
                        if i.get("hidden") and i.get("kind") == "omf":
                            from .tools import omf_key
                            d.setObjectShown("overlay", omf_key(p, i["name"]), False)
                except Exception as e:
                    log(f"Could not read {p} again: {e}")
            for p, its in tridb.items():
                try:
                    d.loadTridb(p, _crs(its[0].get("crs")) or d.projectCrs(), names=[i["name"] for i in its], reload=True)
                except Exception as e:
                    log(f"Could not read {p} again: {e}")
            QTimer.singleShot(300, lambda: self.applyLooks(rec))
            QTimer.singleShot(4000, lambda: self.applyLooks(rec))     # GeoPackage wireframes come in later
        finally:
            self._restoring = False
            self._ready = True
        # Until every look is back (300 ms / 4 s) the wireframes still carry their first colours: the record keeps
        # the saved looks for them meanwhile, so it doesn't change (and ask "save?") for nothing - while anything
        # imported or removed in that time is still recorded
        self._settle = rec
        gen = self._gen
        QTimer.singleShot(4300, lambda: self._settled(gen))
        try:                                     # wireframe layers that were drawn in 3D: ticked again
            d.hostedWf.reapply()
        except Exception as e:
            log(f"Wireframe layers: {e}")
        try:                                     # point cloud layers that were drawn in 3D
            QTimer.singleShot(1500, d.hostedPc.reapply)
        except Exception as e:
            log(f"Point cloud layers: {e}")
        n = len(rec.get("items", []))
        if missing:
            from qgis.core import Qgis
            self.plugin._msg(f"Not found, so not shown in 3D: {', '.join(missing[:5])}"
                             + (" ..." if len(missing) > 5 else ""), Qgis.MessageLevel.Warning, 10)
        elif n:
            log(f"{n} read-only import(s) brought back from the project")

    def _settled(self, gen):
        if gen == self._gen:
            self._settle = None

    @staticmethod
    def _savedLooks(snap, rec):
        """The snapshot with the looks of what the record already had (the same file and name) put back."""
        saved = {(_norm(_load(i.get("path", ""))), i.get("name")): i.get("look") for i in rec.get("items", [])
                 if i.get("look") is not None}
        for it in snap.get("items", []):
            lk = saved.get((_norm(_load(it.get("path", ""))), it.get("name")))
            if lk is not None and "look" in it:
                it["look"] = lk
        old = rec.get("looks") or {}
        looks = snap.get("looks") or {}
        for k in looks:
            if k in old:
                looks[k] = old[k]
            elif "|#" in k and k.rsplit("|#", 1)[0] in old:      # (an older record: one look per file)
                looks[k] = old[k.rsplit("|#", 1)[0]]
        return snap

    def _mesh(self, d, it):
        try:
            self.plugin.addFile(it["path"], _crs(it.get("crs")) or d.projectCrs())
        except Exception as e:
            log(f"Could not read {it['path']} again: {e}")

    def _cloud(self, d, it):
        """An imported LAS / LAZ point cloud (QGeo 3D's dots, not a QGIS layer), with its style."""
        try:
            d.loadPointCloud(it["path"], _crs(it.get("crs")) or d.projectCrs(), it.get("name"), it.get("opts") or {},
                             ask=False)
            if it.get("hidden"):
                d.setObjectShown("overlay", f"cloud:{it.get('name')}", False)
        except Exception as e:
            log(f"Could not read point cloud {it['path']} again: {e}")

    def _blocks(self, d, it):
        from ..core.blockmodel import BlockModel
        try:
            if it.get("table"):                            # a CSV / Excel table: read with the same spec
                bm = d._tableBlockModel(dict(it["table"], path=it["path"]))
            else:
                bm = BlockModel.load(it["path"])
        except Exception as e:
            log(f"Could not read block model {it['path']} again: {e}")
            return
        bm.name = it.get("name") or bm.name
        d._addBlockModel(bm, it["path"], add_to_qgis=False, crs=_crs(it.get("crs")) or d.projectCrs(), ask_name=False)
        v = it.get("view")
        if v and getattr(d, "bmId", None) == "bm:" + bm.name:
            try:
                for w in (d.cbBmField, d.leBmHide, d.cbBmAir, d.cbBmDisplay, d.spBmShrink, d.spBmOp):
                    w.blockSignals(True)
                if v.get("field"):
                    d.cbBmField.setCurrentText(v["field"])
                d.leBmHide.setText(v.get("hide", d.leBmHide.text()))
                d.cbBmAir.setChecked(bool(v.get("air", d.cbBmAir.isChecked())))
                i = d.cbBmDisplay.findData(v.get("display"))
                if i >= 0:
                    d.cbBmDisplay.setCurrentIndex(i)
                d.spBmShrink.setValue(int(v.get("shrink", d.spBmShrink.value())))
                d.spBmOp.setValue(float(v.get("opacity", d.spBmOp.value())))
                bm.filters = [tuple(f) for f in v.get("filters", [])]
                d._bmResetFilters(bm)
            finally:
                for w in (d.cbBmField, d.leBmHide, d.cbBmAir, d.cbBmDisplay, d.spBmShrink, d.spBmOp):
                    w.blockSignals(False)
            d._bmUpdate()
        if it.get("hidden"):
            d.hook.setMeshVisible("bm:" + bm.name, False)

    def applyLooks(self, rec):
        d = getattr(self.plugin, "dock", None)
        if d is None:
            return
        h = d.hook
        looks = rec.get("looks", {})
        by_name = {(_norm(i.get("path")), i.get("name")): i.get("look") for i in rec.get("items", []) if i.get("look")}
        imports = getattr(d, "imports", {}) or {}
        try:                                     # saved wireframes moved into QGIS: their look is the QGIS style
            inq = d._ownWfQgisLayer() is not None
        except Exception:
            inq = False
        for mid, m in list(h.meshes.items()):
            if inq and str(mid).startswith("built"):    # (only whether it was hidden)
                lk = self._lookOf(looks, mid, m) or {}
                if lk.get("hidden") and mid not in h.hiddenMeshes:
                    with contextlib.suppress(Exception):
                        h.setMeshVisible(mid, False)
                continue
            lk = self._lookOf(looks, mid, m)
            if lk is None and mid in imports:
                lk = by_name.get((_norm(imports[mid].get("path")), m.name))
            if not lk:
                continue
            try:
                h.setMeshStyle(mid, color=lk.get("color"), opacity=lk.get("opacity"), edges=lk.get("edges"))
                if lk.get("hidden") and mid not in h.hiddenMeshes:
                    h.setMeshVisible(mid, False)
            except Exception as e:
                log(f"Wireframe look for {m.name}: {e}")
        try:
            d._fillWfList()
        except Exception as e:
            log(f"Wireframe list: {e}")
