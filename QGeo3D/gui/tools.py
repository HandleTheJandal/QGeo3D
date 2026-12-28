# -*- coding: utf-8 -*-
"""Panel tools added in 0.9.3, kept out of dock.py: measuring, 3D vertex editing, saved views and
the section plot PDF. Mixed into Q2T4Dock."""

import contextlib
import json
import os
import time

from qgis.PyQt.QtCore import QSettings, Qt, QTimer
from qgis.PyQt.QtWidgets import (QApplication, QCheckBox, QComboBox, QDialog, QDialogButtonBox, QFileDialog,
                                 QFormLayout, QInputDialog, QLineEdit, QListWidget,
                                 QListWidgetItem, QMessageBox, QPushButton, QVBoxLayout, QWidget)
from qgis.core import Qgis, QgsProject

from ..core.q2thook import is_protected, log

VIEWS_SCOPE, VIEWS_KEY = "QGeo3D", "views"
OLD_VIEWS_SCOPE = "QGIS2Three4"          # saved views written before the rename


class ToolsMixin:

    # ------------------------------------------------------------ events
    def _toolEvent(self, ev):
        t = ev.get("type")
        vt = self._vtb()
        if t == "measureMode":
            if vt is not None and hasattr(vt, "aMeasure"):
                vt._mirror(vt.aMeasure, bool(ev.get("active")))
        elif t == "pathMeasureMode":
            if vt is not None and hasattr(vt, "aPathMeasure"):
                vt._mirror(vt.aPathMeasure, bool(ev.get("active")))
        elif t == "pathMeasure":
            r = ev.get("result") or {}
            if (r.get("n") or 0) >= 2:
                txt = (f"Path: {r.get('length', 0):.2f} m over {r['n']} points (horizontal "
                       f"{r.get('horizontal', 0):.2f} m, ΔRL {r.get('dz', 0):+.2f} m)")
                self.lastPathMeasure = dict(r, pts=ev.get("pts"))
                QApplication.clipboard().setText(txt)
                self.plugin._msg(txt + "  (copied)", Qgis.MessageLevel.Info, 6)
        elif t == "editMode":
            if vt is not None and hasattr(vt, "aEdit"):
                vt._mirror(vt.aEdit, bool(ev.get("active")))
            if not ev.get("active"):
                self._editIds = None
                self._syncToolButtons(None)
                self._mirrorCheck(getattr(self, "bCap", None), False)
                if getattr(self, "_linkChain", None) is not None:
                    self._linkFinish()
        elif t == "measure":
            r = ev.get("result") or {}
            txt = (f"Measure: {r.get('length', 0):.2f} m (horizontal {r.get('horizontal', 0):.2f}, "
                   f"ΔRL {r.get('dz', 0):+.2f}) · bearing {r.get('bearing', 0):.1f}° · plunge {r.get('plunge', 0):.1f}°")
            if "dip" in r:
                txt += f" · plane dip {r['dip']:.1f}° → {r['dipDirection']:.1f}°"
            self.lastMeasure = dict(r, pts=ev.get("pts"))
            QApplication.clipboard().setText(txt)
            self.plugin._msg(txt + "  (copied)", Qgis.MessageLevel.Info, 8)
            log(txt)
        elif t == "editTool":
            self.editToolKey(ev.get("tool"))
        elif t in ("vertexMoved", "vertexDeleted"):
            self._applyVertexEdit(ev)
        elif t == "stringMoved":
            self._moveWhole(ev.get("ids") or [], ev.get("d") or [0, 0, 0])
        elif t in ("vertexInserted", "stringCut", "stringCopy"):
            self._applyStringTool(ev)
        elif t == "stringsSelected":
            self._stringsSelected(ev.get("ids") or [])
        elif t == "stringsDelete":
            self._deleteStrings(ev.get("ids") or [])
        elif t == "pointsDelete":
            self._deletePoints(ev.get("points") or [])
        elif t == "snapToggled":
            self._mirrorCheck(getattr(self, "cbSnapOn", None), ev.get("on"))
            if vt is not None and hasattr(vt, "aSnap"):
                vt._mirror(vt.aSnap, bool(ev.get("on")))
            cb = getattr(self, "cbSnapMode", None)
            if cb is not None and ev.get("mode") and cb.currentData() != ev["mode"]:
                cb.blockSignals(True)
                cb.setCurrentIndex(max(0, cb.findData(ev["mode"])))
                cb.blockSignals(False)
            if hasattr(self, "_snapUi"):
                self._snapUi()
        elif t == "traceToggled":
            self._mirrorCheck(getattr(self, "cbTrace", None), ev.get("on"))
            if vt is not None and hasattr(vt, "aTrace"):
                vt._mirror(vt.aTrace, bool(ev.get("on")))
        elif t == "triMode":
            self._mirrorCheck(getattr(self, "bTri", None), ev.get("active"))
            if not ev.get("active"):
                self._validateEdited()
        elif t == "triangle":
            self._addTriangle(ev.get("pts"))
        elif t == "triDelMode":
            obj = ev.get("mode") == "object"
            self._mirrorCheck(getattr(self, "bObjDel" if obj else "bTriDel", None), ev.get("active"))
            if ev.get("active"):
                self._mirrorCheck(getattr(self, "bTriDel" if obj else "bObjDel", None), False)
            else:
                self._validateEdited()
        elif t == "objectDelete":
            self._deleteObject(ev.get("id"))
        elif t == "triangleDelete":
            self._deleteTriangle(ev)
        elif t == "trianglesDelete":
            self._deleteTriangles(ev.get("tris") or [])
        elif t == "trianglesSelected":
            self._triSelCount = int(ev.get("n") or 0)
            self._toolsSoon()
        elif t == "linkPick":
            self._linkPick(ev)
        elif t == "linkUndo":
            self._linkUndo()
        elif t == "undo":
            self.undoAny()
        elif t == "redo":
            self.redoAny()
        elif t == "renameSelected":
            self.renameSelected3D()
        elif t == "capPick":
            self._capPick(ev)
        elif t == "capUndo":
            self.undoAny()

    @staticmethod
    def _mirrorCheck(w, on):
        if w is not None and w.isChecked() != bool(on):
            w.blockSignals(True)
            w.setChecked(bool(on))
            w.blockSignals(False)

    # ------------------------------------------------------------ measure
    def setMeasure(self, on):
        if on:
            self.hook.js("window.Q2T4 && Q2T4.startMeasure(%s)" % json.dumps(None))
            self.hook.js(f"Q2T4.setSnap({json.dumps(self._snapOpts())})")
        else:
            self.hook.js("window.Q2T4 && Q2T4.stopMeasure()")

    def setPathMeasure(self, on):
        """Toolbar: QGeo 3D's path measure (multi-point distance)."""
        if on:
            self.hook.window(open_if_needed=True)
            self.hook.inject()
            self.hook.js(f"window.Q2T4 && Q2T4.setSnap({json.dumps(self._snapOpts())})")
            self.hook.js("window.Q2T4 && Q2T4.startPathMeasure()")
        else:
            self.hook.js("window.Q2T4 && Q2T4.stopPathMeasure()")

    # ------------------------------------------------------------ editing
    def setEditVertices(self, on, mode="move"):
        if not on:
            self.hook.js("window.Q2T4 && Q2T4.stopEdit()")
            return
        items = self._editItems()
        if not items:
            act = self.activeEdit() if hasattr(self, "activeEdit") else "store"
            el = self._editLayerObj()
            self.plugin._msg("Nothing to edit: no active layer - switch on the pencil of the layer to edit." if act is None
                             else f"Nothing to edit: the active layer ({el.name()}) has nothing in it yet." if el is not None
                             else "Nothing to edit: digitise strings, or select a wireframe in Objects first.",
                             Qgis.MessageLevel.Warning, 8)
            vt = self._vtb()
            if vt is not None and hasattr(vt, "aEdit"):
                vt._mirror(vt.aEdit, False)
            self._syncToolButtons(None)
            return
        self.hook.js(f"Q2T4.setSnap({json.dumps(self._snapOpts())})")
        spec = {'items': items, 'mode': mode}
        pk = getattr(self, "_pickTarget", None)
        if pk:                                           # (the view may have been reloaded)
            self.hook.js(f"window.Q2T4 && Q2T4.setPickTarget && Q2T4.setPickTarget({json.dumps(pk)})")
        self.hook.js(f"Q2T4.startEdit({json.dumps(spec)}); Q2T4.setEditMode({json.dumps(mode)})")
        self._editMode = mode
        self._syncToolButtons(mode)
        vt = self._vtb()
        if vt is not None and hasattr(vt, "aEdit"):
            vt._mirror(vt.aEdit, True)

    def _visibleStringItems(self):
        from ..core import editing as E
        if "strings" in self.hook.hiddenOverlays:
            return []
        hidden = self.hiddenStrings()
        fn = self._fidNo()
        return [it for it in E.string_items(self.store) if fn.get(int(it["id"][2:])) not in hidden]

    def _editLayerUsable(self):
        """The GeoPackage layer picked in the layer list, when it has something to edit (an empty one is passed
        over: the tools then work on the strings shown, as when nothing is picked)."""
        el = self._editLayerObj()
        if el is None:
            return None
        try:
            return el if el.featureCount() != 0 else None
        except Exception:
            return el

    def _editItems(self):
        from ..core import editing as E
        el = self._editLayerObj()
        if el is not None:                               # the active layer is a GeoPackage layer: its features only
            return self._pointItems()
        # what the tools work on follows the row picked in the layer list: a wireframe -> its corners, strings ->
        # strings; a hidden wireframe is never edited
        pk = getattr(self, "_pickTarget", None) or {"pick": "all"}
        if pk.get("pick") == "triangles" and pk.get("mesh") not in self.hook.meshes:
            # the wireframe picked in the layer list has gone (removed, another project opened): back to everything,
            # or the edit tools found nothing to work on with strings in plain view
            pk = {"pick": "all"}
            self._pickTarget = None
            self.hook.js("window.Q2T4 && Q2T4.setPickTarget && Q2T4.setPickTarget({pick: 'all'})")
        items = []
        if pk.get("pick") != "triangles":
            try:
                self.ensureStore(create=False)          # editing a wireframe adds no strings table
                items += self._visibleStringItems()
            except Exception as e:
                log(f"Edit: strings not available: {e}")
        if pk.get("pick") == "strings":
            return items
        sel = [pk["mesh"]] if pk.get("pick") == "triangles" and pk.get("mesh") else []
        for it in (self.lstWf.selectedItems() if hasattr(self, "lstWf") and not sel else []):
            d = it.data(Qt.ItemDataRole.UserRole)
            if isinstance(d, (tuple, list)) and d[0] == "mesh" and not str(d[1]).startswith("bm:"):
                sel.append(d[1])
        sel = [m for m in sel if m in self.hook.meshes and m not in self.hook.hiddenMeshes and not self._meshReadOnly(m)]
        if sel:
            items += E.mesh_items(self.hook, sel)
        return items

    # ------------------------------------------------------------ which tools can work now
    # A tool with nothing to act on is greyed out (with the reason in its tooltip) rather than letting a click
    # end in "Nothing to edit": the string tools need strings shown in 3D; Move / Edit vertices also work on a
    # wireframe selected in the layer list; Link selected needs two strings selected; Delete triangles needs a
    # wireframe in the view. A tool that is on stays clickable, so it can always be switched off.
    WHY_STRINGS = ("Greyed out: there are no strings to work on - none are shown in 3D (the strings file is empty, "
                   "can't be opened, or its strings are hidden). Digitise or import strings, or show them.")
    WHY_MOVE = ("Greyed out: nothing to move - pick a wireframe or a GeoPackage layer in the layer list (other "
                "QGIS layers can't be edited here), or show strings.")
    WHY_LINK = "Greyed out: select at least two strings in the list to link them."
    WHY_TRIDEL = "Greyed out: there is no wireframe in the 3D view."
    WHY_LAYER = "Greyed out: not for this kind of layer (Cut and Close work on lines)."
    WHY_POINTS = "Greyed out: a point layer has no lines to work on - Digitise adds points, Move / Select edit them."
    WHY_LOCKED = ("Greyed out: the layer picked in the layer list is not being edited. Switch editing on (the pencil: "
                  "Toggle Editing in QGIS, or right-click it ▸ Editable). Read-only imports can't be edited.")
    WHY_STR_LOCKED = ("Greyed out: the strings layer is not being edited. Switch editing on (the pencil: Toggle "
                      "Editing in QGIS, or right-click the strings file ▸ Editable) - Digitise switches it on itself.")
    WHY_NO_ACTIVE = ("Greyed out: there is no active layer. Switch on the pencil of the layer to edit (right-click it ▸ "
                     "Editable, or Toggle Editing in QGIS) - or pick the row of a layer whose pencil is on. The edit "
                     "tools change the active layer only.")
    WHY_EMPTY = ("Greyed out: the active layer ({name}) has nothing in it yet - digitise into it first, or make "
                 "another layer active (pick the row of a layer whose pencil is on).")
    WHY_WF_LOCKED = ("Greyed out: no wireframe can be edited now. Wireframes saved in the strings file are edited with it: "
                     "switch on its pencil (right-click the strings file ▸ Editable) so it is the active layer. A "
                     "wireframe kept as a QGIS layer: switch on that layer's pencil.")
    WHY_NO_TRISEL = "Greyed out: no triangles are selected - pick them with Select first (Shift+click adds)."
    WHY_RO_WF = ("Greyed out: the wireframe picked is a read-only import (read from its file). Right-click it ▸ Save "
                 "as / Add to a GeoPackage… to edit it.")

    def _storeLocked(self):
        from ..core import lock
        lyr = getattr(self.store, "layer", None)
        return lyr is not None and lock.is_locked(lyr)

    def _meshEditable(self, mid):
        """A wireframe may be changed now: a saved one when the strings file it is kept with is being edited and
        is the active layer; one kept as a QGIS layer when that layer is (pencil on, active); pending / preview
        triangles always; imports never."""
        mid = str(mid)
        if mid.startswith("bm:"):
            return False
        if mid.startswith(("manual", "linking")):
            return True
        act = self.activeEdit() if hasattr(self, "activeEdit") else None
        from . import hostedwf
        p = hostedwf.parse(mid)
        if p is not None:
            from ..core import lock
            ml = QgsProject.instance().mapLayer(p[0])
            return ml is not None and not lock.is_locked(ml) and act == p[0]
        if mid.startswith("built"):
            return act == "store" and not self._storeLocked()
        return False

    def _editableMeshes(self):
        return [k for k in self.hook.meshes if k not in ("linking",) and k not in self.hook.hiddenMeshes
                and self._meshEditable(k)]

    def _refuseMesh(self, mid):
        """True (and says why) when wireframe mid can't be changed now."""
        if mid is None or getattr(self, "_gateBypass", False) or self._meshEditable(mid):
            return False
        m = self.hook.meshes.get(mid)
        self.plugin._msg(f"{m.name if m is not None else mid} isn't being edited - nothing changed. "
                         + self.WHY_WF_LOCKED.replace("Greyed out: no wireframe can be edited now. ", ""),
                         Qgis.MessageLevel.Warning, 10)
        return True

    def _meshReadOnly(self, mid):
        """An imported wireframe (read from its file each time, never written): not edited. A wireframe kept as a
        QGIS layer follows that layer's lock."""
        from . import hostedwf
        p = hostedwf.parse(mid)
        if p is not None:
            from ..core import lock
            ml = QgsProject.instance().mapLayer(p[0])
            return ml is None or lock.is_locked(ml)
        info = getattr(self, "imports", {}).get(mid) or {}
        return info.get("kind") == "mesh" and not str(mid).startswith(("built", "manual", "linking"))

    def _toolsSoon(self, *_):
        """Work out which edit tools can be used, once the current change has settled."""
        t = self.__dict__.get("_toolsTimer")
        if t is None:
            t = QTimer(self)
            t.setSingleShot(True)
            t.setInterval(0)
            t.timeout.connect(self._updateToolAvailability)
            self._toolsTimer = t
        t.start()

    def _stringsShown(self):
        """At least one string of the strings file is shown in 3D."""
        from qgis.core import QgsFeatureRequest
        lyr = getattr(self.store, "layer", None)
        if lyr is None or "strings" in self.hook.hiddenOverlays:
            return False
        try:
            if lyr.featureCount() <= 0:
                return False
            hidden = self.hiddenStrings()
            if not hidden:
                return True
            from ..core.compat import enum
            req = QgsFeatureRequest().setFlags(enum("Qgis.FeatureRequestFlag.NoGeometry",
                                                    "QgsFeatureRequest.Flag.NoGeometry", "QgsFeatureRequest.NoGeometry"))
            return any(f["string_no"] not in hidden for f in lyr.getFeatures(req))
        except (RuntimeError, KeyError):
            return False

    def _wireframeSelected(self):
        for it in (self.lstWf.selectedItems() if hasattr(self, "lstWf") else []):
            d = it.data(Qt.ItemDataRole.UserRole)
            if isinstance(d, (tuple, list)) and d[0] == "mesh" and not str(d[1]).startswith("bm:") \
                    and d[1] in self.hook.meshes and d[1] not in self.hook.hiddenMeshes and not self._meshReadOnly(d[1]):
                return True
        pk = getattr(self, "_pickTarget", None) or {}
        return pk.get("pick") == "triangles" and pk.get("mesh") in self.hook.meshes \
            and pk.get("mesh") not in self.hook.hiddenMeshes and not self._meshReadOnly(pk.get("mesh"))

    def _wireframeShown(self):
        return any(not str(k).startswith("bm:") and k not in ("linking",) and k not in self.hook.hiddenMeshes
                   for k in self.hook.meshes)

    @staticmethod
    def _setAvailable(b, ok, why):
        """Enable / grey out a button or toolbar action; the reason goes at the top of its tooltip."""
        if b is None:
            return
        try:
            base = b.property("qgeoTip")
            if base is None:
                base = b.toolTip()
                b.setProperty("qgeoTip", base)
            on = bool(ok) or (b.isCheckable() and b.isChecked())
            b.setEnabled(on)
            b.setToolTip(base if on else f"{why}\n\n{base}")
        except RuntimeError:                 # deleted with its window
            pass

    def _updateToolAvailability(self):
        try:
            strs, wsel, wany = self._stringsShown(), self._wireframeSelected(), self._wireframeShown()
            why_str = self.WHY_STRINGS
            if strs and self._storeLocked():
                strs = False                             # the strings layer is not in QGIS edit mode
                why_str = self.WHY_STR_LOCKED
            nsel = len(self.selectedStringNos()) if strs else 0
        except Exception as e:
            log(f"Edit tools: {e}")
            return
        el = self._editLayerObj()                        # the active layer, when it is a GeoPackage layer
        pk = getattr(self, "_pickTarget", None) or {}
        act = self.activeEdit() if hasattr(self, "activeEdit") else "store"
        why_all = None
        if act is None:
            why_all = self.WHY_NO_ACTIVE                 # nothing is the active layer: nothing is changed
        elif el is not None and el.featureCount() == 0:
            why_all = self.WHY_EMPTY.format(name=el.name())
        elif pk.get("pick") == "triangles" and self._meshReadOnly(pk.get("mesh")):
            why_all = self.WHY_RO_WF
        if why_all:
            bs = list(getattr(self, "strToolButtons", {}).values()) + [getattr(self, n, None) for n in (
                "bStrClose", "bLink", "bLinkPick", "bCap", "bTri", "bTriDel", "bObjDel", "bSelDel")]
            vt = self._vtb()
            if vt is not None:
                bs += [getattr(vt, "aEdit", None), getattr(vt, "aLink", None)]
            for b in bs:
                self._setAvailable(b, False, why_all)
            return
        if el is not None:                               # a GeoPackage layer picked: the tools work on it
            kind = el.geometryType()
            pts, line = kind == Qgis.GeometryType.Point, kind == Qgis.GeometryType.Line
            nl = len(getattr(self, "_layerSel", []) or [])
            ok = {"move": True, "select": True, "insert": not pts, "cut": line, "copy": not pts, "delnode": not pts}
            rules = [(b, ok.get(m, False), self.WHY_POINTS if pts else self.WHY_LAYER)
                     for m, b in getattr(self, "strToolButtons", {}).items()]
            rules += [(getattr(self, "bStrClose", None), line, self.WHY_LAYER),
                      (getattr(self, "bLink", None), not pts and nl >= 2, self.WHY_LINK),
                      (getattr(self, "bLinkPick", None), not pts, self.WHY_POINTS),
                      (getattr(self, "bCap", None), not pts, self.WHY_POINTS),
                      ] + self._wfDeleteRules()
            vt = self._vtb()
            if vt is not None:
                rules += [(getattr(vt, "aEdit", None), True, ""),
                          (getattr(vt, "aLink", None), not pts and nl >= 2, self.WHY_LINK)]
            for b, ok, why in rules:
                self._setAvailable(b, ok, why)
            return
        rules = [(b, strs or (m == "move" and wsel) or (m == "select" and wany),     # Select picks triangles too
                  self.WHY_MOVE if m == "move" else why_str)
                 for m, b in getattr(self, "strToolButtons", {}).items()]
        rules += [(getattr(self, "bStrClose", None), strs, why_str),
                  (getattr(self, "bLink", None), nsel >= 2, self.WHY_LINK),
                  (getattr(self, "bLinkPick", None), strs, why_str),
                  (getattr(self, "bCap", None), strs, why_str),
                  ] + self._wfDeleteRules()
        vt = self._vtb()
        if vt is not None:
            rules += [(getattr(vt, "aEdit", None), strs or wsel, self.WHY_MOVE),
                      (getattr(vt, "aLink", None), nsel >= 2, self.WHY_LINK)]
        for b, ok, why in rules:
            self._setAvailable(b, ok, why)

    def _wfDeleteRules(self):
        """Add / delete triangles, delete object, delete selected: only on wireframes that can be edited."""
        ed = bool(self._editableMeshes())
        tgt = self.wfTarget() if hasattr(self, "wfTarget") else None
        add_ok = (tgt is None and getattr(self.store, "layer", None) is not None and not self._storeLocked()
                  and self.activeEdit() == "store") or (tgt is not None and self._meshEditable(tgt))
        return [(getattr(self, "bTri", None), add_ok, self.WHY_WF_LOCKED),
                (getattr(self, "bTriDel", None), ed, self.WHY_WF_LOCKED if self._wireframeShown() else self.WHY_TRIDEL),
                (getattr(self, "bObjDel", None), ed, self.WHY_WF_LOCKED if self._wireframeShown() else self.WHY_TRIDEL),
                (getattr(self, "bSelDel", None), ed and int(getattr(self, "_triSelCount", 0) or 0) > 0,
                 self.WHY_NO_TRISEL if ed else self.WHY_WF_LOCKED)]

    def _hookToolAvailability(self):
        """Recheck the edit tools whenever what they could work on changes."""
        self.store.changed.connect(self._toolsSoon)
        for lst in (getattr(self, "lstWf", None), getattr(self, "lstStrings", None)):
            if lst is not None:
                lst.itemSelectionChanged.connect(self._toolsSoon)
        for b in list(getattr(self, "strToolButtons", {}).values()) + \
                [getattr(self, n, None) for n in ("bLinkPick", "bCap", "bTri", "bTriDel", "bObjDel")]:
            if b is not None and b.isCheckable():
                b.toggled.connect(self._toolsSoon)        # a tool switched off may now grey out
        self._toolsSoon()

    # ------------------------------------------------------------ string tools
    def setStringTool(self, mode, sender=None):
        """Move / Insert / Cut / Copy on the Strings tab (one at a time; None ends editing)."""
        if mode != "link" and getattr(self, "_linkChain", None) is not None:
            self._linkFinish()                          # another tool ends linking one by one
        if mode != "cap":
            self._mirrorCheck(getattr(self, "bCap", None), False)
        if mode is None:
            if sender is not None and getattr(self, "_editMode", None) not in (None, sender):
                return                                  # another tool took over
            self._editMode = None
            self.hook.js("window.Q2T4 && Q2T4.stopEdit()")
            return
        if self.hook.js("!!(window.Q2T4 && Q2T4.edit && Q2T4.edit.active)", wait=True):
            self.hook.js(f"Q2T4.setEditMode({json.dumps(mode)})")      # (the 3D selection stays as it is)
            self._editMode = mode
            self._syncToolButtons(mode)
        else:
            self.setEditVertices(True, mode)
            self._listSelectionTo3D()                   # starting: the strings selected in the list

    # ------------------------------------------------------------ selecting strings
    def _fidNo(self):
        """{feature id: string_no} of the strings layer."""
        lyr = getattr(self.store, "layer", None)
        if lyr is None:
            return {}
        return {f.id(): f["string_no"] for f in lyr.getFeatures()}

    def _stringsSelected(self, ids):
        """3D selection -> the Wireframing list and the QGIS strings layer."""
        el = self._editLayerObj()
        if el is not None and (not ids or any(str(i)[:2] in ("p:", "g:") for i in ids)):
            # GeoPackage features picked: QGIS selects them too
            fids = {int(str(i)[2:].split(":")[0]) for i in ids if str(i)[:2] in ("p:", "g:")}
            self._layerSel = sorted(fids)
            el.selectByIds(list(fids))
            self._toolsSoon()
            return
        fids = [int(i[2:]) for i in ids if str(i).startswith("s:")]
        fn = self._fidNo()
        nos = {fn.get(f) for f in fids}
        self._selSync = True
        try:
            lst = self.lstStrings
            lst.blockSignals(True)
            first = None
            for i in range(lst.count()):
                it = lst.item(i)
                d = it.data(Qt.ItemDataRole.UserRole)
                if not isinstance(d, int):
                    continue                                  # wireframe / header rows keep their selection
                on = d in nos
                it.setSelected(on)
                if on and first is None:
                    first = it
            lst.blockSignals(False)
            if first is not None:
                lst.scrollToItem(first)
            lyr = getattr(self.store, "layer", None)
            if lyr is not None:
                lyr.selectByIds(fids)
        finally:
            self._selSync = False
        rows = getattr(self.plugin, "objRows", None)         # the same selection in the 3D window's layer list
        if rows is not None:
            rows.selectFromList()
        n = len(fids)
        self.plugin.iface.statusBarIface().showMessage(f"{n} string(s) selected" if n else "No strings selected", 3000)

    def unselectAll(self):
        """'Unselect all': nothing selected in the 3D view (strings, triangles), the Wireframing list and QGIS."""
        self.hook.js("window.Q2T4 && Q2T4.setSelectedStrings([]); window.Q2T4 && Q2T4.clearTriSel && Q2T4.clearTriSel()")
        el = self._editLayerObj()
        if el is not None:
            el.removeSelection()
            self._layerSel = []
        lst = getattr(self, "lstStrings", None)
        if lst is not None:
            lst.blockSignals(True)
            for i in range(lst.count()):
                it = lst.item(i)
                if isinstance(it.data(Qt.ItemDataRole.UserRole), int):
                    it.setSelected(False)
            lst.blockSignals(False)
        lyr = getattr(self.store, "layer", None)
        if lyr is not None:
            lyr.removeSelection()
        rows = getattr(self.plugin, "objRows", None)
        if rows is not None:
            rows.selectFromList()
        self._toolsSoon()

    def _listSelectionTo3D(self):
        if getattr(self, "_selSync", False):
            return
        # strings picked one by one in the list - a picked layer row (all its strings) is not a 3D selection, or the
        # first Move / Copy would take every string of that layer
        nos = {d for d in (self._key(it) for it in self.lstStrings.selectedItems()) if isinstance(d, int)}
        ids = [f"s:{fid}" for fid, no in self._fidNo().items() if no in nos]
        self.hook.js(f"window.Q2T4 && Q2T4.setSelectedStrings && Q2T4.setSelectedStrings({json.dumps(ids)})")
        lyr = getattr(self.store, "layer", None)
        if lyr is not None:
            lyr.selectByIds([int(i[2:]) for i in ids])

    def _deleteStrings(self, ids):
        from qgis.PyQt.QtWidgets import QMessageBox
        from qgis.core import QgsFeature
        from ..core.q2thook import is_protected
        el = self._editLayerObj()
        lf = sorted({int(str(i)[2:].split(":")[0]) for i in ids if str(i)[:2] in ("p:", "g:")})
        if el is not None and lf:                        # GeoPackage features, as strings are deleted
            if QMessageBox.question(self, "Delete features", f"Delete {len(lf)} selected feature(s) from "
                                    f"{el.name()}?") != QMessageBox.StandardButton.Yes:
                return
            try:
                feats = [QgsFeature(el.getFeature(f)) for f in lf]
                self._ptWrite(el, delete=lf)
                for f in feats:
                    self._pushTriUndo(("point", el.id(), "delete", f))
            except Exception as e:
                self.plugin._msg(f"Not deleted: {e}", Qgis.MessageLevel.Critical, 8)
                return
            self._layerSel = []
            self.hook.js("window.Q2T4 && Q2T4.setSelectedStrings([])")
            self._refreshEditItems()
            self.plugin._msg(f"{len(lf)} feature(s) deleted from {el.name()} (Ctrl+Z brings them back)",
                             Qgis.MessageLevel.Info, 5)
            return
        fids = [int(i[2:]) for i in ids if str(i).startswith("s:")]
        lyr = getattr(self.store, "layer", None)
        if not fids or lyr is None:
            return
        if is_protected(self.store.path):
            self.plugin._msg("Protected folder - strings not deleted.", Qgis.MessageLevel.Warning, 6)
            return
        if QMessageBox.question(self, "Delete strings", f"Delete {len(fids)} selected string(s)?") != \
                QMessageBox.StandardButton.Yes:
            return
        if lyr.isEditable():
            lyr.deleteFeatures(fids)
        else:
            lyr.dataProvider().deleteFeatures(fids)
            lyr.reload()
        lyr.triggerRepaint()
        self.store.changed.emit()
        self.hook.js("window.Q2T4 && Q2T4.setSelectedStrings([])")
        self._refreshEditItems()
        self.plugin._msg(f"{len(fids)} string(s) deleted", Qgis.MessageLevel.Info, 4)

    def _selectedFids(self):
        nos = set(self.selectedStringNos())
        return [fid for fid, no in self._fidNo().items() if no in nos]

    def closeSelectedStrings(self):
        from ..core import editing as E
        if self._editLayerObj() is not None:
            self._geomClose()
            return
        fids = self._selectedFids()
        if not fids:
            self.plugin._msg("Select the open strings to close first (Select tool, or the Wireframing list).",
                             Qgis.MessageLevel.Warning, 6)
            return
        done = 0
        try:
            for fid in fids:
                done += bool(E.close_string(self.store, fid))
        except Exception as e:
            self.plugin._msg(f"Strings not closed: {e}", Qgis.MessageLevel.Critical, 8)
        skipped = len(fids) - done
        self.plugin._msg(f"{done} string(s) closed" + (f", {skipped} already closed or under 3 points" if skipped else ""),
                         Qgis.MessageLevel.Info, 5)
        self._refreshEditItems()

    def _deletePoints(self, points):
        from ..core import editing as E
        total = asked = 0
        try:
            for p in points:
                oid = str(p.get("id"))
                idx = sorted({int(i) for i in (p.get("idx") or [])}, reverse=True)   # (from the end: numbers hold)
                if oid.startswith("g:"):                 # a line / polygon of a QGIS layer: node by node
                    asked += len(idx)
                    total += self._geomDeleteNodes(oid, idx)
                    continue
                if not oid.startswith("s:"):
                    continue
                asked += len(idx)
                total += E.delete_string_vertices(self.store, int(oid[2:]), idx)
        except Exception as e:
            self.plugin._msg(f"Points not deleted: {e}", Qgis.MessageLevel.Critical, 8)
        msg = f"{total} point(s) deleted"
        if total < asked:
            msg += f" - {asked - total} kept (a string keeps 2 points, a polygon 3)"
        self.plugin._msg(msg, Qgis.MessageLevel.Info, 5)
        self._refreshEditItems()

    def _geomDeleteNodes(self, oid, idx):
        """Delete nodes idx (highest first) of a QGIS layer's line part / polygon ring 'g:fid:part:ring', keeping
        2 points on a line (a closed one down to 2 opens) and 3 corners on a ring. One undo step a node. Returns how many went."""
        ml = self._ptLayer()
        if ml is None:
            return 0
        _g, fid, part, ring = oid.split(":")
        poly = ml.geometryType() == Qgis.GeometryType.Polygon
        done = 0
        for i in idx:
            vs = self._rings(ml.getFeature(int(fid)).geometry()).get((int(part), int(ring))) or []
            if len(vs) <= (4 if poly else 2) or i >= len(vs):
                continue
            before = len(vs)
            self._geomVertexEdit(oid, "delete", i)
            after = len(self._rings(ml.getFeature(int(fid)).geometry()).get((int(part), int(ring))) or [])
            if after < before:
                done += 1
        return done

    def _syncToolButtons(self, mode):
        for m, b in getattr(self, "strToolButtons", {}).items():
            self._mirrorCheck(b, m == mode)
        if mode is None:
            self._editMode = None

    def _refreshEditItems(self):
        self.hook.js(f"window.Q2T4 && Q2T4.setEditItems({json.dumps({'items': self._editItems()})})")
        self._sendTraceItems()

    def _sendTraceItems(self):
        try:
            items = self._visibleStringItems()
        except Exception:
            items = []
        self.hook.js(f"window.Q2T4 && Q2T4.setTraceItems && Q2T4.setTraceItems({json.dumps({'items': items})})")

    def _applyStringTool(self, ev):
        from ..core import editing as E
        oid = str(ev.get("id"))
        if oid.startswith("g:"):                        # a GeoPackage line / polygon
            if ev["type"] == "vertexInserted":
                self._geomVertexEdit(oid, "insert", int(ev["seg"]), ev["p"])
            elif ev["type"] == "stringCut":
                self._geomCut(oid, ev.get("i"), ev.get("seg"), ev.get("p"))
            elif ev["type"] == "stringCopy":
                for gid in [i for i in (ev.get("ids") or [oid]) if str(i).startswith("g:")]:
                    self._geomCopy(gid)                  # (the selected ones, when the clicked one is selected)
            return
        if not oid.startswith("s:"):
            return
        fid = int(oid[2:])
        t = ev["type"]
        try:
            if t == "vertexInserted":
                n = E.insert_string_vertex(self.store, fid, int(ev["seg"]), ev["p"])
                self.plugin._msg(f"Point inserted ({n} points now)", Qgis.MessageLevel.Info, 3)
            elif t == "stringCut":
                kind, no = E.cut_string(self.store, fid, at_vertex=ev.get("i"), seg=ev.get("seg"), p=ev.get("p"))
                self.plugin._msg("Closed outline opened - the clicked segment was removed" if kind == "opened"
                                 else f"String cut in two - the second part is string {no}", Qgis.MessageLevel.Info, 5)
            elif t == "stringCopy":
                last = getattr(self, "_copyOffset", "0, 0, 0")
                txt, ok = QInputDialog.getText(self, "Copy string", "Offset of the copy: dX, dY, dZ (m)", text=last)
                if not ok:
                    return
                try:
                    off = [float(v) for v in txt.replace(";", ",").split(",")]
                    if len(off) != 3:
                        raise ValueError
                except ValueError:
                    self.plugin._msg("Give three numbers: dX, dY, dZ", Qgis.MessageLevel.Warning, 6)
                    return
                self._copyOffset = txt
                lay = self.activeLayer()
                fids = [int(str(i)[2:]) for i in (ev.get("ids") or [oid]) if str(i).startswith("s:")]
                before = self._strSnapshot()
                self._strRestoring = True                # all the copies are one undo step
                nos = []
                try:
                    for f_ in fids:
                        nos.append(E.copy_string(self.store, f_, off, layer=lay))
                finally:
                    self._strRestoring = False
                    self._strLast = self._strSnapshot()
                if before is not None and nos:
                    self._pushTriUndo(("strings", before))
                self.plugin._msg((f"Copied as string {nos[0]}" if len(nos) == 1 else
                                  f"{len(nos)} strings copied (strings {', '.join(str(n) for n in nos)})")
                                 + f" into layer '{lay}' - they are selected now", Qgis.MessageLevel.Info, 5)
                fn = {v: k for k, v in self._fidNo().items()}     # the copies become the selection (Move takes them)
                ids = [f"s:{fn[n]}" for n in nos if n in fn]
                self._refreshEditItems()
                self.hook.js(f"window.Q2T4 && Q2T4.setSelectedStrings({json.dumps(ids)})")
                self._stringsSelected(ids)
                return
        except Exception as e:
            self.plugin._msg(f"String not changed: {e}", Qgis.MessageLevel.Critical, 8)
        self._refreshEditItems()

    # ------------------------------------------------------------ link strings one by one
    def setLinkPick(self, on):
        if on:
            if self._editLayerObj() is None:
                self.ensureStore()
            self._linkChain = []
            self._linkTarget = self.wfTarget()
            self.setStringTool("link")
            if not self.hook.js("!!(window.Q2T4 && Q2T4.edit && Q2T4.edit.active)", wait=True):
                self._linkChain = None
                self._mirrorCheck(self.bLinkPick, False)
                return
            self.hook.js("Q2T4.setSelectedStrings([])")
            tgt = self._linkTarget
            self.lblWf.setText("Click the strings in the 3D view in linking order"
                               + (f" - into {self.hook.meshes[tgt].name}" if tgt else "")
                               + " · Backspace undoes · Enter / Esc finishes")
        elif getattr(self, "_linkChain", None) is not None:
            if getattr(self, "_editMode", None) == "link":
                self.hook.js("window.Q2T4 && Q2T4.stopEdit()")
            self._linkFinish()

    def _linkPick(self, ev):
        if getattr(self, "_linkChain", None) is None:
            return
        oid = str(ev.get("id"))
        if oid.startswith("g:") and self._editLayerObj() is not None:
            no = ("g", oid)                              # a GeoPackage line / ring
        elif not oid.startswith("s:"):
            return
        else:
            no = self._fidNo().get(int(oid[2:]))
        if no is None:
            return
        if self._linkChain and self._linkChain[-1] == no:
            self.plugin._msg(f"String {no} is already the last one picked - click the next string.",
                             Qgis.MessageLevel.Info, 3)
            return
        self._linkChain.append(no)
        if not self._linkPreview():
            self._linkChain.pop()
            self._linkPreview()

    def _linkUndo(self):
        if getattr(self, "_linkChain", None):
            self._linkChain.pop()
            self._linkPreview()

    def _buildNotes(self, m):
        """Warn about what a build could not make clean (crossing triangles)."""
        notes = getattr(m, "build_notes", None)
        if notes:
            self.plugin._msg(f"{m.name}: " + "; ".join(notes) + ". Validate marks them.", Qgis.MessageLevel.Warning, 15)
        info = getattr(m, "build_info", None)
        if info:
            self.plugin._msg(f"{m.name}: " + "; ".join(info) + ".", Qgis.MessageLevel.Info, 12)

    def _linkMesh(self, chain, name="linking"):
        from ..core import wireframing
        from ..core.strings import string_records
        recs = {r[0]: r for r in string_records(self.store)} if getattr(self.store, "layer", None) is not None else {}
        pts, closed = [], []
        for n in chain:
            if isinstance(n, tuple):                     # a GeoPackage line / ring
                got = self._gPts(n[1])
                if got is None:
                    continue
                pts.append(got[0])
                closed.append(got[1])
            elif n in recs:
                pts.append(recs[n][2])
                closed.append(recs[n][3])
        # open strings of the strings file whose points sit on these outlines' vertices are tie lines
        chosen = {n for n in chain if not isinstance(n, tuple)}
        ties = [r[2] for no, r in recs.items() if not r[3] and no not in chosen and len(r[2]) >= 2]
        labels = [self._chainLabel(n) for n in chain]
        return wireframing.link_chain(pts, closed, cap=False, name=name, tie_lines=ties, labels=labels)

    @staticmethod
    def _chainLabel(n):
        return f"#{n[1].split(':')[1]}" if isinstance(n, tuple) else str(n)

    def _linkPreview(self):
        chain = self._linkChain or []
        nf = {v: k for k, v in self._fidNo().items()}
        ids = [n[1] if isinstance(n, tuple) else f's:{nf[n]}' for n in chain if isinstance(n, tuple) or n in nf]
        self.hook.js(f"window.Q2T4 && Q2T4.setSelectedStrings({json.dumps(ids)})")
        if len(chain) < 2:
            if "linking" in self.hook.meshes:
                self.hook.removeMesh("linking")
            self.lblWf.setText(f"String {self._chainLabel(chain[0])} picked - click the next one" if chain else
                               "Click the strings in the 3D view in linking order")
            return True
        try:
            m = self._linkMesh(chain)
        except Exception as e:
            self.plugin._msg(f"Can't link string {self._chainLabel(chain[-1])}: {e}", Qgis.MessageLevel.Warning, 8)
            return False
        self.hook.addMesh(m, color="#f0a030", opacity=0.6, mid="linking", zoom=False)
        st = m.stats()
        warn = getattr(m, "build_notes", None)
        self.lblWf.setText(" → ".join(self._chainLabel(n) for n in chain) + f" · {st['triangles']} triangles"
                           + (" · closed" if st.get("closed") else "")
                           + (" · ⚠ crossing triangles" if warn else "") + " · Enter / Esc finishes")
        return True

    def _linkFinish(self):
        import copy
        from ..core.strings import save_wireframe
        chain, self._linkChain = (getattr(self, "_linkChain", None) or []), None
        self._mirrorCheck(getattr(self, "bLinkPick", None), False)
        if "linking" in self.hook.meshes:
            self.hook.removeMesh("linking")
        self.hook.js("window.Q2T4 && Q2T4.setSelectedStrings([])")
        if len(chain) < 2:
            self.lblWf.setText("")
            return
        sg = self._metricSG()
        try:
            tgt = getattr(self, "_linkTarget", None)
            if tgt is not None and tgt in self.hook.meshes:
                m = self._linkMesh(chain)
                self._buildNotes(m)
                V = m.vertices
                self.mergeTriangles(tgt, [[V[a], V[b], V[c]] for a, b, c in m.triangles], "strings linked into it")
                getattr(self, "_editedWfs", set()).discard(tgt)
                self._validateIfClosed(tgt)
                self.lblWf.setText("")
                return
            name = self._askWfName(self._newWfDefault())
            if name is None:
                self.lblWf.setText("Linking discarded")
                return
            m = self._linkMesh(chain, name=name)
            self._buildNotes(m)
            st = m.stats()
            disk = copy.copy(m)
            wfp = self.wireframeGpkg()
            if not wfp:
                raise ValueError("no wireframes file - choose one under Wireframing ▸ Saved in")
            if self.store.layer is not None:
                disk.vertices = self.store.to_layer_crs(m.vertices)
            wf_no = save_wireframe(wfp, disk, name, [n for n in chain if not isinstance(n, tuple)], sg, st,
                                   crs=self.store.layer.crs() if self.store.layer is not None else self.projectCrs())
            m.name = f"{name} #{wf_no}"
            self.hook.addMesh(m, color="#e0503c", opacity=0.75, mid=f"built{wf_no}", zoom=False)
            self._hostedOwnLoaded(f"built{wf_no}")
        except Exception as e:
            self.plugin._msg(f"Wireframing failed: {e}", Qgis.MessageLevel.Critical, 10)
            return
        self._reportBuilt(st, wf_no, sg)

    # ------------------------------------------------------------ close an end (cap) of a wireframe
    def setCapPick(self, on):
        if on:
            if getattr(self, "_linkChain", None) is not None:
                self._linkFinish()
            if self._editLayerObj() is None:
                self.ensureStore()
            self.setStringTool("cap")
            if not self.hook.js("!!(window.Q2T4 && Q2T4.edit && Q2T4.edit.active)", wait=True):
                self._mirrorCheck(self.bCap, False)
        elif getattr(self, "_editMode", None) == "cap":
            self.hook.js("window.Q2T4 && Q2T4.stopEdit()")

    def _capTarget(self, ring):
        """Wireframe to cap: the active one if it uses the outline's points, else the one that does."""
        import numpy as np
        tgt = self.wfTarget()
        best = []
        for mid, m in self.hook.meshes.items():
            if str(mid).startswith("bm:") or mid == "linking" or len(m.vertices) > 2000000:
                continue
            V = np.asarray(m.vertices, float)
            lo, hi = ring.min(axis=0) - 0.01, ring.max(axis=0) + 0.01
            V = V[np.all((V >= lo) & (V <= hi), axis=1)]
            if not len(V):
                continue
            hits = sum(1 for p in ring if np.min(np.linalg.norm(V - p, axis=1)) <= 0.005)
            if hits == len(ring):
                best.append(mid)
        if tgt is not None and (tgt in best or not best):
            return tgt
        if not best:
            return None
        built = sorted((b for b in best if str(b).startswith("built")), key=lambda b: int(str(b)[5:]))
        return built[-1] if built else best[-1]

    def _capPick(self, ev):
        """Close the end of a wireframe at a closed outline. Tie lines (any open string) with a step across the
        outline between two of its vertices make those steps edges of the cap. An existing cap on that outline is
        replaced, so an end can be redone."""
        import numpy as np
        from ..core import wireframing, editing as E
        from ..core.mesh import Mesh
        from ..core.strings import string_records
        oid = str(ev.get("id"))
        recs = string_records(self.store) if getattr(self.store, "layer", None) is not None else []
        if oid.startswith("g:") and self._editLayerObj() is not None:      # a GeoPackage ring / closed line
            got = self._gPts(oid)
            if got is None:
                return
            no = self._chainLabel(("g", oid))
            rec = (no, "", got[0], got[1])
        elif not oid.startswith("s:"):
            return
        else:
            no = self._fidNo().get(int(oid[2:]))
            rec = {r[0]: r for r in recs}.get(no)
        if rec is None:
            return
        if not rec[3]:
            self.plugin._msg(f"String {no} is open - close it first (Close in Edit strings), then cap it.",
                             Qgis.MessageLevel.Warning, 6)
            return
        ring, _ok = wireframing.clean_string(rec[2], closed=True)
        mid = self._capTarget(ring)
        if mid is None:
            self.plugin._msg(f"No wireframe uses the points of string {no} - select the wireframe in the list "
                             "(Wireframing) to cap it.", Qgis.MessageLevel.Warning, 8)
            return
        # tie lines across this outline
        n = len(ring)
        span = float(np.ptp(ring, axis=0).max()) or 1.0
        tol = max(0.02, 0.001 * span)
        chords, off_vertex = [], 0
        for r in recs:                         # tie lines of any length: each step between two of its vertices
            if r[3] or len(r[2]) < 2:
                continue
            hits = []
            for p in np.asarray(r[2], float):
                dv = np.linalg.norm(ring - p, axis=1)
                k = int(np.argmin(dv))
                if dv[k] <= tol:
                    hits.append(k)
                else:
                    seg = min(np.linalg.norm(np.cross(ring[(q + 1) % n] - ring[q], ring[q] - p)) /
                              (np.linalg.norm(ring[(q + 1) % n] - ring[q]) or 1e-300) for q in range(n))
                    if seg <= tol and len(r[2]) == 2:
                        off_vertex += 1
                    hits.append(None)
            for e0, e1 in zip(hits[:-1], hits[1:]):
                if e0 is not None and e1 is not None and e0 != e1 and (e1 - e0) % n not in (1, n - 1):
                    chords.append((e0, e1))
        m = self.hook.meshes[mid]
        V0 = np.asarray(m.vertices, float)
        T0 = np.asarray(m.triangles, np.int64).reshape(-1, 3)
        # an existing cap on this outline (triangles with all corners on it) is replaced
        on = np.zeros(len(V0), bool)
        for p in ring:
            d = np.linalg.norm(V0 - p, axis=1)
            k = int(np.argmin(d))
            if d[k] <= 0.005:
                on[k] = True
        keep = ~on[T0].all(axis=1) if len(T0) else np.zeros(0, bool)
        walls = T0[keep]
        touch = walls[on[walls].any(axis=1)] if len(walls) else walls       # the walls running away from it
        far = [i for i in np.unique(touch) if not on[i]] if len(touch) else []
        toward = V0[far].mean(axis=0) if far else None
        try:
            tri, used, skipped, clean = wireframing.cap_best(ring, chords, V0, walls, toward=toward)
        except ValueError as e:
            self.plugin._msg(f"String {no} can't be capped: {e}", Qgis.MessageLevel.Warning, 6)
            return
        cap = [[ring[a], ring[b], ring[c]] for a, b, c in tri]
        replaced = int((~keep).sum())
        V, T = E.append_triangles(V0, T0[keep], cap)
        F = wireframing.orient_consistently(T)                   # cap wound like the walls, outward when closed
        st = Mesh(V, F).stats()
        if st.get("closed") and wireframing.signed_volume(V, F) < 0:
            F = F[:, [0, 2, 1]]
        self._pushTriUndo(("mesh", mid, m))
        what = f"end {'re-' if replaced else ''}closed at string {no}"
        if used:
            what += f" along {len(used)} tie line{'s' if len(used) > 1 else ''}"
        self._replaceMesh(mid, m, F, what, vertices=V)
        getattr(self, "_editedWfs", set()).discard(mid)
        notes = []
        if not clean:
            notes.append("the cap crosses the walls or itself from every side it was tried - Validate marks the "
                         "crossing triangles; a tie line across the outline can guide the cap")
        if skipped:
            notes.append(f"{len(skipped)} tie line(s) not used (they cross another tie or run along the outline)")
        if off_vertex:
            notes.append(f"{off_vertex} tie end(s) lie between outline points - a tie must end on outline "
                         "vertices (snap: Nodes) to guide the cap")
        if notes:
            self.plugin._msg(f"String {no}: " + "; ".join(notes) + ".", Qgis.MessageLevel.Warning, 10)

    # ------------------------------------------------------------ manual triangles
    def setTriangles(self, on):
        if on:
            mid = self.wfTarget()
            self.lblTri.setText(f"Adding triangles to: {self.hook.meshes[mid].name}" if mid else
                                "Adding triangles to a new wireframe (blue until saved) - select a wireframe "
                                "in the list to add to it instead")
            self.hook.js(f"Q2T4.setSnap({json.dumps(self._snapOpts())})")
            if not self.hook.js("!!(window.Q2T4 && Q2T4.startTriangles())", wait=True):
                self._mirrorCheck(self.bTri, False)
        else:
            self.hook.js("window.Q2T4 && Q2T4.stopTriangles()")
            self.lblTri.setText("")

    def _addTriangle(self, pts):
        if not pts or len(pts) != 3:
            return
        tgt = self.wfTarget()
        if tgt is not None:
            self.mergeTriangles(tgt, [pts], "triangle added")
            return
        if not hasattr(self, "_manualTris"):
            self._manualTris = []
        self._manualTris.append(pts)
        self._showTriangles()

    def _showTriangles(self):
        from ..core import editing as E
        tris = getattr(self, "_manualTris", [])
        if not tris:
            if "manual" in self.hook.meshes:
                self.hook.removeMesh("manual")
            self.lblTri.setText("")
            return
        m = E.triangles_mesh(tris)
        self.hook.addMesh(m, color="#00b4d8", opacity=0.8, mid="manual", zoom=False)
        st = m.stats()
        self.lblTri.setText(f"{len(m.triangles)} triangle(s), {len(m.vertices)} corners - "
                            + ("closed" if st.get("closed") else f"{st.get('open_edges', 0)} open edges"))

    def mergeTriangles(self, mid, tris, what):
        """Add triangles (corner coordinates) to wireframe mid; undoable."""
        from ..core import editing as E
        m = self.hook.meshes.get(mid)
        if m is None:
            return
        nt, nv = len(m.triangles), len(m.vertices)
        V, T = E.append_triangles(m.vertices, m.triangles, tris)
        import numpy as np
        T = np.asarray(T, np.int64).reshape(-1, 3)
        seen = {tuple(sorted(t)) for t in T[:nt].tolist()}            # triangles already in it are not added again
        new = []
        for t in T[nt:].tolist():
            k = tuple(sorted(t))
            if k not in seen:
                seen.add(k)
                new.append(t)
        dup = len(T) - nt - len(new)
        T = np.vstack([T[:nt], np.asarray(new, np.int64).reshape(-1, 3)])
        if len(T) == nt:
            self.plugin._msg("Nothing added - " + ("those triangles are already in the wireframe." if dup else
                             "the triangle would have two corners on one vertex."), Qgis.MessageLevel.Warning, 5)
            return
        if dup:
            what += f" ({dup} already there, not added again)"
        self._pushTriUndo(("add", mid, nt, nv))
        self._replaceMesh(mid, m, T, what, vertices=V)
        if not str(mid).startswith(("built", "qwf:")) and mid != "manual" and not getattr(self, "_toldViewOnly", False):
            self._toldViewOnly = True
            self.plugin._msg(f"{m.name} isn't saved in the strings GeoPackage: the change is in the 3D view only - "
                             "Export writes it to a file.", Qgis.MessageLevel.Info, 8)

    def _undoSameFile(self):
        """Another strings file in use since the last undo step: the steps on the old file's strings and saved
        wireframes go (its built1 is not this file's built1). Steps on QGIS layers stay."""
        p = self.wireframeGpkg() or getattr(self.store, "path", None)
        now = os.path.normcase(os.path.abspath(p)) if p else None
        was = getattr(self, "_undoFile", None)
        self._undoFile = now
        if was is None or was == now:
            return

        def keep(e):
            return e[0] == "point" or (e[0] != "strings" and not str(e[1]).startswith("built"))
        self._triUndo = [e for e in getattr(self, "_triUndo", None) or [] if keep(e)]
        self._redo = [e for e in getattr(self, "_redo", None) or [] if keep(e)]

    def _pushTriUndo(self, entry, keep_redo=False):
        """One undo step: a wireframe change ('add' / 'del' / 'mesh') or a strings change ('strings')."""
        if not hasattr(self, "_triUndo"):
            self._triUndo = []
        self._undoSameFile()
        self._triUndo.append(entry)
        del self._triUndo[:-50]
        if not keep_redo:
            self._redo = []

    # ------------------------------------------------------------ undo / redo (Ctrl+Z / Ctrl+Y)
    def _strSnapshot(self):
        """The whole strings layer (attributes + geometry) - a strings undo step."""
        lyr = getattr(self.store, "layer", None)
        if lyr is None:
            return None
        names = [n for n in lyr.fields().names() if n.lower() != "fid"]
        feats, keys = [], []
        for f in lyr.getFeatures():
            attrs = [f[n] for n in names]
            wkb = f.geometry().asWkb()
            feats.append((attrs, wkb))
            keys.append((repr(attrs), bytes(wkb)))
        keys.sort()
        return {"path": self.store.path, "names": names, "feats": feats, "key": hash(tuple(keys))}

    def _strChanged(self, *_):
        """Strings changed (here, in the 3D view or in QGIS): the state before becomes an undo step."""
        try:
            cur = self._strSnapshot()
        except Exception as e:
            log(f"Strings undo snapshot failed: {e}")
            return
        last = getattr(self, "_strLast", None)
        self._strLast = cur
        if getattr(self, "_strRestoring", False) or cur is None or last is None or last["path"] != cur["path"]:
            return
        if cur["key"] != last["key"]:
            self._pushTriUndo(("strings", last))
            # the edits made since the wireframes were last relinked: the next relink belongs to all of them
            if getattr(self, "_strBurstDone", True):
                self._strBurst, self._strBurstDone = [], False
            self._strBurst.append(self._triUndo[-1])
            self._strFresh = (self._triUndo[-1], time.monotonic())

    def _strRestore(self, snap):
        from qgis.core import QgsFeature, QgsGeometry
        from ..core.q2thook import is_protected
        lyr = self.store.layer
        if lyr is None or snap is None or snap["path"] != self.store.path:
            raise RuntimeError("the strings file has changed since")
        if is_protected(self.store.path):
            raise PermissionError("Protected folder")
        fields = lyr.fields()
        feats = []
        for attrs, wkb in snap["feats"]:
            f = QgsFeature(fields)
            for n, v in zip(snap["names"], attrs):
                if fields.indexOf(n) >= 0:
                    f[n] = v
            g = QgsGeometry()
            g.fromWkb(wkb)
            f.setGeometry(g)
            feats.append(f)
        ids = [f.id() for f in lyr.getFeatures()]
        self._strRestoring = True
        try:
            if lyr.isEditable():
                lyr.deleteFeatures(ids)
                lyr.addFeatures(feats)
            else:
                pr = lyr.dataProvider()
                pr.deleteFeatures(ids)
                pr.addFeatures(feats)
                lyr.reload()
            lyr.triggerRepaint()
            self.store.changed.emit()
        finally:
            self._strRestoring = False
            self._strLast = self._strSnapshot()
        self.hook.js("window.Q2T4 && Q2T4.setSelectedStrings([])")
        self._refreshEditItems()

    def _editFollowsMesh(self):
        """After an undo / redo of a wireframe: while vertices are being edited, the red vertices in the 3D view
        move back with the wireframe."""
        try:
            if self.hook.js("!!(window.Q2T4 && Q2T4.edit && Q2T4.edit.active)", wait=True):
                self._refreshEditItems()
        except Exception as e:
            log(f"Edit vertices after undo: {e}")

    def _meshCopy(self, mid):
        import numpy as np
        from ..core.mesh import Mesh
        m = self.hook.meshes.get(mid)
        if m is None:
            return None
        return Mesh(np.array(m.vertices, float), np.array(m.triangles, np.int64).reshape(-1, 3), name=m.name)

    def undoAny(self):
        """Ctrl+Z: undo the last string or wireframe edit."""
        self._undoSameFile()
        st = getattr(self, "_triUndo", None)
        if st and st[-1][0] == "point":
            self._pointUndo(st.pop())
            return
        if st and st[-1][0] == "strings":
            entry = st.pop()
            try:
                self._strUndoStep(entry, self._redoPush, "undone")
            except Exception as e:
                self.plugin._msg(f"Can't undo: {e}", Qgis.MessageLevel.Warning, 6)
                return
            n = len(entry[2]) if len(entry) > 2 and entry[2] else 0
            self.plugin._msg("Undone: string edit" + (f" and {n} wireframe(s) linked from it" if n else "")
                             + " (Ctrl+Y redoes)", Qgis.MessageLevel.Info, 3)
            return
        if st and st[-1][0] == "mesh" and len(st[-1]) > 4 and st[-1][4]:
            self._redoPush(("split", st[-1][1]))          # (redo: split it again)
        elif st:
            snap = self._meshCopy(st[-1][1])
            if snap is not None:
                self._redoPush(("mesh", st[-1][1], snap))
        elif getattr(self, "_manualTris", None):
            self._redoPush(("manualtri", self._manualTris[-1]))
        else:
            self.plugin._msg("Nothing to undo.", Qgis.MessageLevel.Info, 3)
            return
        self.undoTriangle()

    def _attachToStringsUndo(self, mid, m):
        """A wireframe relinked by itself after its strings moved: its shape before goes into the string edit's
        undo step, so Ctrl+Z puts back the strings and the wireframe together (before, the relink was a step of its
        own: the first Ctrl+Z took back only the wireframe, and the redo list was cleared). Several quick edits
        are relinked once, 0.7 s after the last: the shape belongs to the first of them - undoing the later ones
        relinks to the strings as they then are. True when attached."""
        st = getattr(self, "_triUndo", None)
        fresh, burst = getattr(self, "_strFresh", None), getattr(self, "_strBurst", None)
        # only edits made moments ago, still on top: never an older step (it would put back the wrong shape)
        if not st or not fresh or not burst or fresh[0] is not st[-1] or time.monotonic() - fresh[1] > 10:
            return False
        k = next((i for i, e in enumerate(st) if e is burst[0]), None)
        if k is None or any(e[0] != "strings" for e in st[k:]):
            return False
        e = st[k]
        meshes = dict(e[2]) if len(e) > 2 and e[2] else {}
        meshes.setdefault(mid, m)
        st[k] = burst[0] = (e[0], e[1], meshes)
        if k == len(st) - 1:
            self._strFresh = (st[k], fresh[1])        # (the step was replaced: keep it recognised)
        self._strBurstDone = True                      # (the next string edit starts another)
        return True

    def _strUndoStep(self, entry, push, label):
        """Undo or redo one strings step: the strings, then the wireframes relinked with it (as they were);
        push(entry) records the opposite step. The relinked wireframes are marked as up to date with the
        restored strings, so the auto relink doesn't run again (and clear the redo list)."""
        meshes = entry[2] if len(entry) > 2 and entry[2] else {}
        cur = self._strSnapshot()
        cur_meshes = {}
        for mid in meshes:
            if mid in self.hook.meshes:
                cur_meshes[mid] = self._meshCopy(mid)
        self._strRestore(entry[1])
        self._gateBypass = True
        try:
            for mid, old in meshes.items():
                m = self.hook.meshes.get(mid)
                if m is not None and old is not None:
                    self._replaceMesh(mid, m, old.triangles, f"{label} with its strings", vertices=old.vertices)
        finally:
            self._gateBypass = False
        if meshes:
            self._wfResync(list(meshes))
            self._editFollowsMesh()
        self._quietRelink = True                       # any other wireframe of these strings follows, with no step
        self._strBurst, self._strBurstDone = [], True
        push(("strings", cur, {k: v for k, v in cur_meshes.items() if v is not None}))

    def _wfResync(self, mids):
        """Saved wireframes mids taken as up to date with the strings as they are now (no auto relink)."""
        from ..core.strings import string_records
        try:
            recs = {r[0]: r for r in string_records(self.store)}
            ssig = self.__dict__.setdefault("_wfStrSigs", {})
            tsig = self.__dict__.setdefault("_wfTieSigs", {})
            for mid in mids:
                info = self._wfInfo(mid)
                if info and len(info[0]) >= 2 and all(n in recs for n in info[0]):
                    ssig[self._wfKey(mid)] = self._strSig(recs, info[0])
                    tsig[self._wfKey(mid)] = self._tieSig(recs, info[0])
        except Exception as e:
            log(f"Wireframe fingerprints after undo: {e}")

    def _redoPush(self, entry):
        if not hasattr(self, "_redo"):
            self._redo = []
        self._redo.append(entry)
        del self._redo[:-50]

    def redoAny(self):
        """Ctrl+Y / Ctrl+Shift+Z: redo what Ctrl+Z undid."""
        self._undoSameFile()
        r = getattr(self, "_redo", None)
        if not r:
            self.plugin._msg("Nothing to redo.", Qgis.MessageLevel.Info, 3)
            return
        entry = r.pop()
        try:
            if entry[0] == "strings":
                self._strUndoStep(entry, lambda e: self._pushTriUndo(e, keep_redo=True), "redone")
                self.plugin._msg("Redone: string edit", Qgis.MessageLevel.Info, 3)
            elif entry[0] == "mesh":
                mid, snap = entry[1], entry[2]
                m = self.hook.meshes.get(mid)
                if m is None:
                    raise RuntimeError("that wireframe is no longer in the 3D view")
                self._pushTriUndo(("mesh", mid, self._meshCopy(mid)), keep_redo=True)
                self._replaceMesh(mid, m, snap.triangles, "redone", vertices=snap.vertices)
                self._editFollowsMesh()
            elif entry[0] == "split":
                from ..core.validate import pieces
                m = self.hook.meshes.get(entry[1])
                if m is None:
                    raise RuntimeError("that wireframe is no longer in the 3D view")
                n, lab = pieces(m)
                if n < 2:
                    raise RuntimeError(f"{m.name} is one piece now")
                keep = self._redo
                self.splitWireframe(entry[1], lab)
                self._redo = keep                            # (splitting again clears redo: keep the rest)
            elif entry[0] == "manualtri":
                self._manualTris = getattr(self, "_manualTris", []) + [entry[1]]
                self._showTriangles()
        except Exception as e:
            self.plugin._msg(f"Can't redo: {e}", Qgis.MessageLevel.Warning, 6)

    def undoTriangle(self):
        import numpy as np
        if getattr(self, "_triUndo", None):
            entry = self._triUndo.pop()
            m = self.hook.meshes.get(entry[1])
            if m is None:
                self.plugin._msg("That wireframe is no longer in the 3D view.", Qgis.MessageLevel.Warning, 5)
                return
            if entry[0] == "mesh":
                mid, old = entry[1], entry[2]
                what = entry[3] if len(entry) > 3 else "repair undone"
                self._replaceMesh(mid, m, old.triangles, what, vertices=old.vertices)
                extra = [x for x in (entry[4] if len(entry) > 4 else ()) if x in self.hook.meshes]
                if extra:                                   # undoing a split: take back the pieces it saved
                    self.deleteWireframesFromGpkg(extra, confirm=False)
                self._editFollowsMesh()
                return
            if entry[0] == "del":
                _, mid, face, tri = entry
                tris = np.insert(np.asarray(m.triangles), min(face, len(m.triangles)), tri, axis=0)
                self._replaceMesh(mid, m, tris, "triangle put back")
            else:
                _, mid, nt, nv = entry
                self._replaceMesh(mid, m, np.asarray(m.triangles)[:nt], "added triangles undone",
                                  vertices=np.asarray(m.vertices)[:nv])
            return
        if getattr(self, "_manualTris", None):
            self._manualTris.pop()
            self._showTriangles()

    # ------------------------------------------------------------ delete triangles
    def setTriDelete(self, on, mode="tri"):
        """Delete triangle (mode 'tri') / Delete object (mode 'object'): click in the 3D view. Only wireframes
        that can be edited are picked."""
        b = getattr(self, "bObjDel" if mode == "object" else "bTriDel", None)
        if on:
            allowed = self._editableMeshes()
            if not allowed:
                self.plugin._msg(self.WHY_WF_LOCKED.replace("Greyed out: no", "No"), Qgis.MessageLevel.Warning, 10)
                self._mirrorCheck(b, False)
                return
            if not self.hook.js(f"!!(window.Q2T4 && Q2T4.startTriDelete({json.dumps(mode)}, {json.dumps(allowed)}))",
                                wait=True):
                self._mirrorCheck(b, False)
        else:
            self.hook.js(f"window.Q2T4 && Q2T4.tdel && Q2T4.tdel.mode === {json.dumps(mode)} && Q2T4.stopTriDelete()")

    def setObjDelete(self, on):
        self.setTriDelete(on, mode="object")

    def deleteSelectedTriangles(self):
        """Delete selected: the triangles picked with the Select tool."""
        n = self.hook.js("window.Q2T4 && Q2T4.deleteSelectedTriangles ? Q2T4.deleteSelectedTriangles() : 0", wait=True)
        if not n:
            self.plugin._msg("No triangles selected - pick them with Select first (Shift+click adds).",
                             Qgis.MessageLevel.Info, 6)

    def _deleteObject(self, mid):
        """Delete object: a whole wireframe (asks first)."""
        if mid is None or mid not in self.hook.meshes or self._refuseMesh(mid):
            return
        from . import hostedwf
        if str(mid).startswith("built"):
            self.deleteWireframesFromGpkg([mid])
        elif hostedwf.parse(mid) is not None:
            from qgis.PyQt.QtWidgets import QMessageBox
            lid, fid = hostedwf.parse(mid)[:2]
            ml = QgsProject.instance().mapLayer(lid)
            m = self.hook.meshes[mid]
            if ml is None or QMessageBox.question(self, "Delete object", f"Delete {m.name} from {ml.name()}?\n\n"  # nosec B608 - a message, not SQL
                                                  "(Undo in QGIS, or don't save the layer's edits, to keep it.)") \
                    != QMessageBox.StandardButton.Yes:
                return
            ml.deleteFeature(int(fid))
            ml.triggerRepaint()
        elif str(mid).startswith("manual"):
            self.discardPendingTriangles()

    def _deleteTriangle(self, ev):
        import numpy as np
        mid, face = ev.get("id"), int(ev.get("face", -1))
        m = self.hook.meshes.get(mid)
        if m is None or self._refuseMesh(mid):
            return
        T = np.asarray(m.triangles)
        V = np.asarray(m.vertices, float)
        pts = np.asarray(ev.get("pts") or [], float)
        if not (0 <= face < len(T)) or (len(pts) == 3 and
                                        np.abs(np.sort(V[T[face]], axis=0) - np.sort(pts, axis=0)).max() > 0.01):
            # the view's face number doesn't match (mesh changed meanwhile): find the triangle by its corners
            if len(pts) != 3:
                return
            d = np.array([np.abs(np.sort(V[t], axis=0) - np.sort(pts, axis=0)).max() for t in T])
            face = int(np.argmin(d))
            if d[face] > 0.01:
                self.plugin._msg("Triangle not found - try again.", Qgis.MessageLevel.Warning, 4)
                return
        if len(T) <= 1:                                  # the last triangle: the whole wireframe goes (asks first)
            self._deleteObject(mid)
            return
        self._pushTriUndo(("del", mid, face, T[face].copy()))
        self._replaceMesh(mid, m, np.delete(T, face, axis=0), "triangle deleted")

    def _deleteTriangles(self, tris):
        """Delete with triangles selected by the Select tool: all of them, one undo step per wireframe."""
        import numpy as np
        by = {}
        for t in tris:
            by.setdefault(t.get("id"), []).append(t)
        n = 0
        for mid, lst in by.items():
            m = self.hook.meshes.get(mid)
            if m is None or self._refuseMesh(mid):
                continue
            T = np.asarray(m.triangles)
            V = np.asarray(m.vertices, float)
            S = np.sort(V[T], axis=1)                    # each triangle's corners, sorted, for matching
            drop = set()
            for t in lst:
                face, pts = int(t.get("face", -1)), np.sort(np.asarray(t.get("pts") or [], float), axis=0)
                if len(pts) != 3:
                    continue
                if 0 <= face < len(T) and np.abs(S[face] - pts).max() <= 0.01:
                    drop.add(face)
                    continue
                d = np.abs(S - pts[None]).reshape(len(T), -1).max(axis=1)     # face number changed: by corners
                k = int(np.argmin(d))
                if d[k] <= 0.01:
                    drop.add(k)
            if not drop:
                continue
            if len(drop) >= len(T):                      # all of it: the whole wireframe goes (asks first)
                self._deleteObject(mid)
                continue
            self._pushTriUndo(("mesh", mid, m))
            self._replaceMesh(mid, m, np.delete(T, sorted(drop), axis=0), f"{len(drop)} triangle(s) deleted")
            n += len(drop)
        self._triSelCount = 0
        if n:
            self.plugin._msg(f"{n} triangle(s) deleted (Ctrl+Z brings them back)", Qgis.MessageLevel.Info, 5)
        self._refreshEditItems()

    # ------------------------------------------------------------ validation
    def _validateEdited(self):
        """An edit tool was switched off. Wireframes are only checked when asked (Validate)."""
        self._editedWfs = set()

    def validateSelected(self):
        """Validate button: the wireframe picked in Into - only that one (never every wireframe in the view)."""
        tgt = self.wfTarget() if hasattr(self, "wfTarget") else None
        if tgt is None:
            self.plugin._msg("Pick the wireframe to check in Into (under Wireframing), then Validate.",
                             Qgis.MessageLevel.Info, 6)
            return
        self.validateWireframes([tgt], quiet_if_clean=False)

    def _markProblems(self, reports):
        """Open edges red, edges shared by 3+ triangles magenta, bad triangles yellow (3D overlays)."""
        import numpy as np
        from ..core.strings import polyline_payload
        oe = [np.asarray(e) for r in reports for e in r.get("open_edge_xyz", [])]
        nm = [np.asarray(e) for r in reports for e in r.get("nonmanifold_edge_xyz", [])]
        bt = [np.vstack([t, t[:1]]) for r in reports for t in map(np.asarray, r.get("bad_triangle_xyz", []))]
        ct = [np.vstack([t, t[:1]]) for r in reports for t in map(np.asarray, r.get("crossing_triangle_xyz", []))]
        for key, polys, col in (("check:open", oe, "#ff2020"), ("check:nonmanifold", nm, "#ff2bd6"),
                                ("check:bad", bt, "#ffe000"), ("check:cross", ct, "#ff8c00")):
            spec = polyline_payload(polys, col, snap="ends", point_size=0) if polys else None
            if spec:
                spec["snap"] = ""            # marks only: nothing to snap to
                spec["onTop"] = True
            self.hook.setOverlay(key, spec)
            if spec and key in self.hook.hiddenOverlays:     # 'Show problems': the check layer is turned on
                self.hook.setOverlayVisible(key, True)
        self._fillWfList()

    def clearProblemMarks(self):
        for key in ("check:open", "check:nonmanifold", "check:bad", "check:cross"):
            if key in self.hook.overlays:
                self.hook.setOverlay(key, None)

    def splitWireframe(self, mid, labels):
        """Split saved wireframe mid by piece label (0 stays in mid; each other piece is saved as a new
        wireframe). Returns the new wireframes' ids. Undo (Ctrl+Z) puts mid back as it was and deletes the
        new pieces again (one step); Redo splits it again."""
        import copy
        import numpy as np
        from ..core.mesh import Mesh
        from ..core.strings import save_wireframe
        m = self.hook.meshes[mid]
        V = np.asarray(m.vertices, float)
        T = np.asarray(m.triangles, np.int64).reshape(-1, 3)
        labels = np.asarray(labels)
        base = str(m.name).rsplit(" #", 1)[0]
        new = []
        for k in range(1, int(labels.max()) + 1):
            tk = T[labels == k]
            used = np.unique(tk)
            remap = np.full(len(V), -1, np.int64)
            remap[used] = np.arange(len(used))
            part = Mesh(V[used], remap[tk], name=f"{base} part {k + 1}")
            disk = copy.copy(part)
            disk.vertices = self.store.to_layer_crs(part.vertices)
            try:
                wf_no = save_wireframe(self.wireframeGpkg(), disk, part.name, (), self._metricSG(), part.stats(),
                                       crs=self.store.layer.crs() if self.store.layer is not None else None)
            except Exception as e:
                self.plugin._msg(f"{part.name}: not saved - {e}", Qgis.MessageLevel.Critical, 10)
                continue
            part.name = f"{part.name} #{wf_no}"
            st = self.hook.meshStyle(mid) if hasattr(self.hook, "meshStyle") else {}
            self.hook.addMesh(part, color=st.get("color", "#e0503c"), opacity=st.get("opacity", 0.75),
                              mid=f"built{wf_no}", zoom=False)
            self._hostedOwnLoaded(f"built{wf_no}")
            new.append(f"built{wf_no}")
        self._pushTriUndo(("mesh", mid, Mesh(V.copy(), T.copy(), name=m.name), "split undone", list(new)))
        self._replaceMesh(mid, m, T[labels == 0], f"split - {len(new)} piece(s) saved as new wireframes")
        self.plugin._msg(f"{m.name}: split into {len(new) + 1} wireframes", Qgis.MessageLevel.Success, 8)
        return new

    def validateWireframes(self, mids, quiet_if_clean=False):
        """Check wireframes; clean ones get a short message, problems a prompt with Show / Repair."""
        from qgis.PyQt.QtWidgets import QMessageBox
        from ..core.validate import validate, repair, pieces
        mids = list(mids)
        for mid in list(mids):                    # separate pieces in one wireframe: offer one wireframe each
            m = self.hook.meshes.get(mid)
            if m is None or not str(mid).startswith("built"):
                continue
            n, lab = pieces(m)
            if n < 2:
                continue
            sizes = ", ".join(str(int((lab == k).sum())) for k in range(min(n, 8))) + (" …" if n > 8 else "")
            if QMessageBox.question(self, "Wireframe check",
                                    f"{m.name} is made of {n} separate pieces ({sizes} triangles).\n\n"
                                    f"Split it into {n} wireframes? The biggest piece stays in {m.name}; "
                                    "the others are saved as new wireframes.") == QMessageBox.StandardButton.Yes:
                mids += self.splitWireframe(mid, lab)
        reports = {mid: validate(self.hook.meshes[mid]) for mid in mids if mid in self.hook.meshes}
        bad = {mid: r for mid, r in reports.items() if r["issues"]}
        if not bad:
            self.clearProblemMarks()
            names = ", ".join(self.hook.meshes[m].name for m in reports)
            txt = []
            from ..core import units as U
            for m, r in reports.items():
                txt.append(f"{self.hook.meshes[m].name}: " + (
                    f"closed solid, {U.vol_text(r['volume'])} {U.mass_text(r['volume'])}" if r.get("closed") else "OK"))
            if quiet_if_clean:
                self.plugin._msg("Wireframe check passed - " + "; ".join(txt), Qgis.MessageLevel.Success, 6)
            else:
                QMessageBox.information(self, "Wireframe check", "No problems found.\n\n" + "\n".join(txt))
            return reports
        lines = []
        for mid, r in bad.items():
            lines.append(f"{self.hook.meshes[mid].name}  ({r['triangles']:,} triangles):")
            lines += [f"   • {i}" for i in r["issues"]]
        clean = [self.hook.meshes[m].name for m in reports if m not in bad]
        if clean:
            lines.append("No problems: " + ", ".join(clean))
        mb = QMessageBox(QMessageBox.Icon.Warning, "Wireframe check", "\n".join(lines), parent=self)
        bShow = mb.addButton("Show problems", QMessageBox.ButtonRole.ActionRole)
        fixable = any(r.get("coincident") or r.get("degenerate") or r.get("duplicates") or r.get("inconsistent_edges")
                      or r.get("inside_out") or r.get("gaps") for r in bad.values())
        bFix = mb.addButton("Repair", QMessageBox.ButtonRole.AcceptRole) if fixable else None
        mb.addButton(QMessageBox.StandardButton.Close)
        mb.exec()
        if mb.clickedButton() is bShow:
            self._markProblems(list(bad.values()))
            self.plugin._msg("Problems marked in 3D: open edges red, edges on 3+ triangles magenta, bad triangles "
                             "yellow, crossing triangles orange. Remove the marks in Objects (Wireframe check) or with a clean check.",
                             Qgis.MessageLevel.Info, 10)
        elif bFix is not None and mb.clickedButton() is bFix:
            keep = None                              # a crack is closed onto the strings as they are now
            try:
                from ..core.strings import string_records
                if getattr(self.store, "layer", None) is not None:
                    import numpy as np
                    pts = [r[2] for r in string_records(self.store)]
                    keep = np.vstack(pts) if pts else None
            except Exception as e:
                log(f"Repair: string nodes: {e}")
            for mid in bad:
                m = self.hook.meshes[mid]
                new, done = repair(m, keep_on=keep)
                if done:
                    self._pushTriUndo(("mesh", mid, m))
                    self._replaceMesh(mid, m, new.triangles, "repaired: " + ", ".join(done), vertices=new.vertices)
            self._editedWfs = set()
            left = {mid: validate(self.hook.meshes[mid]) for mid in bad}
            rest = [i for r in left.values() for i in r["issues"]]
            if rest:
                self._markProblems(list(left.values()))
                QMessageBox.information(self, "Wireframe check", "Repaired what could be fixed automatically. "
                                        "Still to do by hand (marked in 3D):\n\n" + "\n".join(f"• {i}" for i in rest))
            else:
                self.clearProblemMarks()
                self.plugin._msg("Repaired - the wireframe check now passes.", Qgis.MessageLevel.Success, 6)
        return reports

    def _replaceMesh(self, mid, m, tris, what, vertices=None):
        """Show (and for saved wireframes, save) mesh mid with new triangles; unused vertices are kept. Nothing
        happens to a wireframe that isn't being edited (see _meshEditable)."""
        import numpy as np
        if self._refuseMesh(mid):
            if getattr(self, "_triUndo", None) and self._triUndo and self._triUndo[-1][1] == mid:
                self._triUndo.pop()                  # (the undo step pushed for this change)
            return False
        from ..core import editing as E
        from ..core.mesh import Mesh
        V = np.asarray(m.vertices if vertices is None else vertices, float)
        if not hasattr(self, "_editedWfs"):
            self._editedWfs = set()
        if mid != "manual":
            self._editedWfs.add(mid)
        if str(mid).startswith("built") and not getattr(self, "_rebuildingWf", False):
            self.__dict__.setdefault("_handEdits", set()).add(mid)     # changed by hand since it was linked
        new = Mesh(V, np.asarray(tris, np.int64).reshape(-1, 3), name=m.name,
                   source=getattr(m, "source", ""))
        spec = json.loads(self.hook.payloads[mid])
        self.hook.addMesh(new, color=spec.get("color"), edgeColor=spec.get("edgeColor", "#1a1a1a"),
                          opacity=spec.get("opacity", 1.0), mid=mid, zoom=False)
        if mid == "manual":                                    # keep the manual triangle list in step
            V = new.vertices
            self._manualTris = [[V[a].tolist(), V[b].tolist(), V[c].tolist()] for a, b, c in new.triangles]
        elif str(mid).startswith("built") and self.wireframeGpkg():
            try:
                E.update_saved_wireframe(self.wireframeGpkg(), int(str(mid)[5:]), new,
                                         self.store.layer.crs() if self.store.layer is not None else None)
            except Exception as e:
                self.plugin._msg(f"Shown, but not saved to the GeoPackage: {e}", Qgis.MessageLevel.Warning, 8)
        elif str(mid).startswith("qwf:"):                     # a wireframe kept as a QGIS layer: its feature
            try:
                self.hostedWf.save(mid, new)
            except Exception as e:
                self.plugin._msg(f"Shown, but not saved to the layer: {e}", Qgis.MessageLevel.Warning, 8)
        st = new.stats()
        from ..core import units as U
        self.plugin._msg(f"{new.name}: {what} - {len(new.triangles):,} triangles, " +
                         (f"closed, volume {U.vol_text(st['volume'])}" if st.get("closed")
                          else f"{st.get('open_edges', 0)} open edges"), Qgis.MessageLevel.Info, 5)

    def clearTriangles(self):
        self._manualTris = []
        self._showTriangles()

    def saveTriangles(self):
        from ..core import editing as E
        from ..core.strings import save_wireframe
        import copy
        tris = getattr(self, "_manualTris", [])
        if not tris:
            self.plugin._msg("No triangles yet: Add triangles, then click three corners per triangle.",
                             Qgis.MessageLevel.Warning, 6)
            return
        try:
            self.ensureStore()
            name = self._askWfName(self._newWfDefault())
            if name is None:
                return
            import numpy as np
            others = [np.asarray(mm.vertices, float) for k, mm in self.hook.meshes.items()
                      if k != "manual" and len(mm.vertices) <= 300000]
            if others:
                tris = E.snap_corners(tris, np.vstack(others))       # exact wireframe vertex positions
            m = E.triangles_mesh(tris, name=name)
            disk = copy.copy(m)
            disk.vertices = self.store.to_layer_crs(m.vertices)
            wf_no = save_wireframe(self.wireframeGpkg(), disk, name, (), self._metricSG(), m.stats(),
                                   crs=self.store.layer.crs() if self.store.layer is not None else None)
        except Exception as e:
            self.plugin._msg(f"Triangles not saved: {e}", Qgis.MessageLevel.Critical, 10)
            return
        m.name = f"{name} #{wf_no}"
        self.hook.addMesh(m, color="#e0503c", opacity=0.75, mid=f"built{wf_no}", zoom=False)
        self._hostedOwnLoaded(f"built{wf_no}")
        self.clearTriangles()
        self._setActiveWf(f"built{wf_no}")
        self.plugin._msg(f"Saved as wireframe #{wf_no} ({len(m.triangles)} triangles)", Qgis.MessageLevel.Success, 6)

    def addTrianglesToWireframe(self):
        """Move the pending (blue) triangles into a wireframe chosen from a list."""
        tris = getattr(self, "_manualTris", [])
        if not tris:
            self.plugin._msg("No pending (blue) triangles to move.", Qgis.MessageLevel.Warning, 6)
            return
        mid = self.wfTarget()
        if mid is None:
            self.plugin._msg("Select the wireframe to put them into in the Wireframing list first.",
                             Qgis.MessageLevel.Warning, 6)
            return
        self.mergeTriangles(mid, [list(t) for t in tris], f"{len(tris)} triangle(s) added")
        self.clearTriangles()

    def _moveWhole(self, ids, d):
        """Move tool, a string dragged by its line: the whole string (or all the selected strings / GeoPackage
        features with it) shifted by d (project units) - one undo step."""
        import numpy as np
        from qgis.core import QgsGeometry, QgsLineString, QgsPoint, QgsPointXY
        from ..core import editing as E
        d = np.asarray(d, float).reshape(3)
        sf = [int(str(i)[2:]) for i in ids if str(i).startswith("s:")]
        gf = sorted({int(str(i).split(":")[1]) for i in ids if str(i).startswith("g:")})
        try:
            if sf and getattr(self.store, "layer", None) is not None:
                if is_protected(self.store.path):
                    raise PermissionError("protected folder")
                lyr = self.store.layer
                geoms = {}
                for fid in sf:
                    pts = self.store.to_layer_crs(E.string_points(self.store, fid) + d)
                    geoms[fid] = QgsGeometry(QgsLineString([QgsPoint(float(x), float(y), float(z)) for x, y, z in pts]))
                if lyr.isEditable():
                    for fid, g in geoms.items():
                        lyr.changeGeometry(fid, g)
                else:
                    lyr.dataProvider().changeGeometryValues(geoms)
                    lyr.reload()
                lyr.triggerRepaint()
                self.store.changed.emit()                # one undo step for them all
            ml = self._editLayerObj()
            if gf and ml is not None:
                xf = self._ptXform(ml, True)
                geoms, undo = {}, []
                for fid in gf:
                    g = QgsGeometry(ml.getFeature(fid).geometry())
                    undo.append(("move", fid, QgsGeometry(g), {}))
                    v = g.vertexAt(0)
                    dx, dy = d[0], d[1]
                    if xf is not None:                   # the shift in the layer's own units
                        pa = self._ptXform(ml, False).transform(QgsPointXY(v.x(), v.y()))
                        b = xf.transform(QgsPointXY(pa.x() + d[0], pa.y() + d[1]))
                        dx, dy = b.x() - v.x(), b.y() - v.y()
                    g.translate(float(dx), float(dy), float(d[2]) if v.is3D() else 0.0)
                    geoms[fid] = g
                self._ptWrite(ml, geoms=geoms)
                self._pushTriUndo(("point", ml.id(), "multi", undo))
        except Exception as e:
            self.plugin._msg(f"Not moved: {e}", Qgis.MessageLevel.Critical, 8)
        n = len(sf) + len(gf)
        if n:
            self.plugin._msg(f"{n} {'string' if sf else 'feature'}{'s' if n > 1 else ''} moved "
                             f"{d[0]:+.2f}, {d[1]:+.2f}, {d[2]:+.2f} (Ctrl+Z undoes)", Qgis.MessageLevel.Info, 5)
        self._refreshEditItems()

    def _applyVertexEdit(self, ev):
        from ..core import editing as E
        oid, i = str(ev.get("id")), int(ev.get("i"))
        try:
            if oid.startswith("n:"):
                self._tinNodeEdit(ev)
                return
            if oid.startswith("g:"):
                self._geomVertexEdit(oid, "move" if ev["type"] == "vertexMoved" else "delete", i, ev.get("p"))
                return
            if oid.startswith("p:"):
                if ev["type"] == "vertexMoved":
                    self._pointMove(int(oid[2:]), ev["p"])
                else:
                    self._pointDelete(int(oid[2:]))
                return
            if oid.startswith("s:"):
                fid = int(oid[2:])
                if ev["type"] == "vertexMoved":
                    E.move_string_vertex(self.store, fid, i, ev["p"])
                else:
                    E.delete_string_vertex(self.store, fid, i)
                self._refreshEditItems()          # the view shows exactly what was saved (no stale points)
            elif oid.startswith("m:"):
                mid = oid[2:]
                if ev["type"] != "vertexMoved":
                    self.plugin._msg("Wireframe vertices can be moved, not deleted (the triangles need them).",
                                     Qgis.MessageLevel.Warning, 6)
                    return
                snap = self._meshCopy(mid)                    # the wireframe before the move: an undo step
                m = E.move_mesh_vertex(self.hook, mid, i, ev["p"])
                if snap is not None:
                    self._pushTriUndo(("mesh", mid, snap, "vertex move undone"))
                if mid.startswith("built") and self.wireframeGpkg():
                    E.update_saved_wireframe(self.wireframeGpkg(), int(mid[5:]), m,
                                             self.store.layer.crs() if self.store.layer is not None else None)
                elif mid.startswith("qwf:"):
                    self.hostedWf.save(mid, m)
                st = m.stats()
                from ..core import units as U
                self.plugin._msg(f"{m.name}: vertex {i} moved" +
                                 (f" - volume now {U.vol_text(st['volume'])}" if st.get("closed") else " - mesh is open"),
                                 Qgis.MessageLevel.Info, 5)
        except Exception as e:
            self.plugin._msg(f"Edit not saved: {e}", Qgis.MessageLevel.Critical, 10)

    # ------------------------------------------------------------ points of a QGIS point layer
    # Every GeoPackage layer is edited like QGeo 3D's own strings: pick it in the 3D layer list and the same tools
    # work on it - Move (drag a vertex / point; Delete removes the one under the cursor), Insert (a vertex on a
    # segment), Select (click / box; Delete deletes the features, F2 opens the feature's form), Digitise (a new
    # line, polygon or points into it). Written straight into its GeoPackage (never a QGIS edit session); EAST /
    # NORTH / RL style fields follow a moved point; Ctrl+Z undoes.
    XYZ_FIELDS = (("east", "easting", "x", "x_coord", "xcoord"), ("north", "northing", "y", "y_coord", "ycoord"),
                  ("rl", "z", "elev", "elevation", "z_coord", "zcoord", "height"))

    @staticmethod
    def gpkgEditable(ml):
        """A GeoPackage layer of points, lines or polygons whose file can be written: editable in 3D."""
        from qgis.core import QgsVectorDataProvider, QgsVectorLayer
        if not isinstance(ml, QgsVectorLayer) or ml.geometryType() not in (
                Qgis.GeometryType.Point, Qgis.GeometryType.Line, Qgis.GeometryType.Polygon):
            return False
        if ml.providerType() != "ogr" or not ml.source().split("|")[0].lower().endswith(".gpkg"):
            return False                                  # only points kept in their own GeoPackage
        flag = getattr(getattr(Qgis, "VectorProviderCapability", None), "ChangeGeometries", None)
        if flag is None:                                  # QGIS before 3.40
            flag = getattr(QgsVectorDataProvider, "ChangeGeometries", None)
        from ..core import lock
        if lock.is_locked(ml):                            # not in QGIS edit mode (the pencil): not edited from here
            return False
        caps = ml.dataProvider().capabilities()
        return bool(caps & flag) and not is_protected(
            ml.source().split("|")[0])

    def setEditLayer(self, layer_id):
        """The row picked in the 3D layer list: a GeoPackage layer (any - points, lines, polygons) becomes what the
        edit tools work on, as picking a string or a wireframe does; anything else hands them back to QGeo 3D's
        strings and wireframes."""
        ml = QgsProject.instance().mapLayer(layer_id) if layer_id else None
        own = getattr(self.store, "layer", None)
        from ..core import lock
        locked = ml is not None and (own is None or own.id() != ml.id()) and lock.is_locked(ml)
        if locked != bool(getattr(self, "_lockedPick", None)) or (locked and self._lockedPick != ml.id()):
            self._lockedPick = ml.id() if locked else None
            self._toolsSoon()
        if ml is None or not self.gpkgEditable(ml) or (own is not None and own.id() == ml.id()):
            layer_id = None
        if layer_id == getattr(self, "_ptEdit", None):
            return
        self._ptEdit = layer_id
        self._layerSel = []
        if self.hook.js("!!(window.Q2T4 && Q2T4.edit && Q2T4.edit.active)", wait=True):
            self._refreshEditItems()                     # the tool on now works on what was picked
        self._toolsSoon()

    def setPickTarget(self, kind, val):
        """The row picked in the layer list decides what Select picks: a wireframe -> its triangles, strings ->
        strings, a GeoPackage layer -> its features, anything else -> strings and triangles."""
        self._listPick = (kind, tuple(val) if isinstance(val, (tuple, list)) else val)
        self._pushQueryScope()                           # Query 'only the selected layer' follows the pick
        spec = {"pick": "all"}
        if kind == "obj" and isinstance(val, (tuple, list)) and len(val) == 2:
            if val[0] in ("wf", "mesh") and val[1] in self.hook.meshes:
                spec = {"pick": "triangles", "mesh": val[1]}
            elif val[0] in ("slayer", "string", "sfile"):
                spec = {"pick": "strings"}
        elif kind == "layer" and self._editLayerObj() is not None:
            spec = {"pick": "features"}
        changed = spec != getattr(self, "_pickTarget", None)
        self._pickTarget = spec
        self.hook.js(f"window.Q2T4 && Q2T4.setPickTarget && Q2T4.setPickTarget({json.dumps(spec)})")
        if changed and self.hook.js("!!(window.Q2T4 && Q2T4.edit && Q2T4.edit.active)", wait=True):
            self._refreshEditItems()                     # the tool on now works on what was picked
        self._toolsSoon()

    def _editLayerObj(self):
        """The GeoPackage layer the edit tools work on (picked in the layer list and shown in 3D), or None."""
        lid = getattr(self, "_ptEdit", None)
        ml = QgsProject.instance().mapLayer(lid) if lid else None
        if ml is None:
            return None
        from ..core import lock
        if lock.is_locked(ml) or lock.is_drillholes(ml):  # only while it is being edited (QGIS's pencil); never
            return None                                   # real drillholes
        bt = getattr(self.plugin, "blockTree", None)
        if bt is not None and not bt.isLayerShown(lid):
            return None
        return ml

    def _ptLayer(self):
        return self._editLayerObj()

    def _ptXform(self, ml, to_layer):
        from qgis.core import QgsCoordinateTransform
        prj = QgsProject.instance()
        a, b = (prj.crs(), ml.crs()) if to_layer else (ml.crs(), prj.crs())
        return QgsCoordinateTransform(a, b, prj) if a.isValid() and b.isValid() and a != b else None

    @staticmethod
    def _rings(g):
        """{(part, ring): [(vertex number, QgsPoint)]} of a geometry, in order (a TIN: a part a triangle)."""
        out = {}
        from ..core import tinwkb
        P = tinwkb.points(g)
        if P is not None:
            from qgis.core import QgsPoint
            return {(i, 0): [(4 * i + j, QgsPoint(*q)) for j, q in enumerate(t)] for i, t in enumerate(P.tolist())}
        try:
            n = g.constGet().nCoordinates()
        except AttributeError:
            return out
        for k in range(n):
            r = g.vertexIdFromVertexNr(k)
            ok, vid = (r if isinstance(r, tuple) else (True, r))
            if not ok:
                continue
            out.setdefault((vid.part, vid.ring), []).append((k, g.vertexAt(k)))
        if not out and n:
            # TIN / polyhedral surface: QGIS 3.44 can't number their vertices (vertexIdFromVertexNr is false), so
            # each triangle (patch) is read itself - one ring per patch, numbered on through the patches
            surf = g.constGet()
            if hasattr(surf, "numPatches"):
                k = 0
                for pi in range(surf.numPatches()):
                    patch = surf.patchN(pi)
                    ring = patch.exteriorRing() if patch is not None else None
                    pts = list(ring.points()) if ring is not None else []
                    if pts:
                        out[(pi, 0)] = [(k + j, q) for j, q in enumerate(pts)]
                    k += len(pts)
        return out

    def _tinItems(self, ml, fid, g):
        """The edit item of one wireframe feature: 'n:fid', every node once (a node is shared by the triangles that
        meet there). The string tools leave these alone, as they do a saved wireframe's corners; Move takes them.
        None: not a TIN of plain triangles."""
        import base64
        import numpy as np
        from ..core import tinwkb
        P = tinwkb.points(g)
        if P is None:
            return None
        nodes = tinwkb.unique_nodes(P[:, :3, :])
        self.__dict__.setdefault("_tinNodes", {})[(ml.id(), int(fid))] = nodes
        if self._ptXform(ml, False) is not None:
            from ..core.crs import transform_xyz
            nodes = transform_xyz(nodes, ml.crs(), QgsProject.instance().crs())
        b64 = base64.b64encode(np.asarray(nodes, "<f8").tobytes()).decode("ascii")
        return [{"id": f"n:{fid}", "b64": b64, "closed": False}]

    def _tinNodeEdit(self, ev):
        """A node of a QGIS wireframe layer dragged: every triangle that meets there follows. One undo step."""
        from qgis.core import QgsGeometry, QgsPointXY
        from ..core import tinwkb
        ml = self._ptLayer()
        if ml is None:
            return
        if ev["type"] != "vertexMoved":
            self.plugin._msg("Wireframe nodes can be moved, not deleted (the triangles need them).",
                             Qgis.MessageLevel.Warning, 6)
            self._refreshEditItems()
            return
        fid, i = int(str(ev["id"])[2:]), int(ev["i"])
        nodes = getattr(self, "_tinNodes", {}).get((ml.id(), fid))
        x, y, z = (float(v) for v in ev["p"])
        xf = self._ptXform(ml, True)
        if xf is not None:
            q = xf.transform(QgsPointXY(x, y))
            x, y = q.x(), q.y()
        try:
            old = QgsGeometry(ml.getFeature(fid).geometry())
            g = QgsGeometry(old)
            if nodes is None or i >= len(nodes) or not tinwkb.move_node(g, nodes[i], (x, y, z)):
                raise ValueError("that node has changed since - try again")
            self._ptWrite(ml, geoms={fid: g})
            nodes[i] = (x, y, z)                             # (the 3D view has it there already)
            self._pushTriUndo(("point", ml.id(), "move", fid, old, {}))
        except Exception as e:
            self.plugin._msg(f"Edit not saved: {e}", Qgis.MessageLevel.Critical, 10)
            self._refreshEditItems()

    def _pointItems(self):
        ml = self._ptLayer()
        if ml is None:
            return []
        xf = self._ptXform(ml, False)
        if ml.geometryType() != Qgis.GeometryType.Point:     # lines / polygons: one item per part / ring
            from qgis.core import QgsPointXY
            poly = ml.geometryType() == Qgis.GeometryType.Polygon
            out = []
            for f in ml.getFeatures():
                g = f.geometry()
                if g is None or g.isNull():
                    continue
                tin = self._tinItems(ml, f.id(), g)
                if tin is not None:
                    out += tin
                    continue
                for (part, ring), vs in self._rings(g).items():
                    pts = []
                    for _k, v in vs:
                        x, y = v.x(), v.y()
                        if xf is not None:
                            q = xf.transform(QgsPointXY(x, y))
                            x, y = q.x(), q.y()
                        pts.append([x, y, v.z() if v.is3D() else 0.0])
                    if len(pts) >= 2:
                        out.append({"id": f"g:{f.id()}:{part}:{ring}", "pts": pts, "closed": poly})
            return out
        out = []
        for f in ml.getFeatures():
            g = f.geometry()
            if g is None or g.isNull():
                continue
            v = next(iter(g.vertices()), None)
            if v is None:
                continue
            x, y, z = v.x(), v.y(), (v.z() if v.is3D() else 0.0)
            if xf is not None:
                from qgis.core import QgsPointXY
                q = xf.transform(QgsPointXY(x, y))
                x, y = q.x(), q.y()
            out.append({"id": f"p:{f.id()}", "pts": [[x, y, z]], "closed": False})
        return out

    def _ptGeom(self, ml, p):
        """Project-CRS point -> geometry in the layer's CRS (and its Z-ness)."""
        from qgis.core import QgsGeometry, QgsPoint, QgsPointXY, QgsWkbTypes
        x, y, z = float(p[0]), float(p[1]), float(p[2])
        xf = self._ptXform(ml, True)
        if xf is not None:
            q = xf.transform(QgsPointXY(x, y))
            x, y = q.x(), q.y()
        pt = QgsPoint(x, y, z) if QgsWkbTypes.hasZ(ml.wkbType()) else QgsPoint(x, y)
        g = QgsGeometry(pt)
        if QgsWkbTypes.isMultiType(ml.wkbType()):
            g.convertToMultiType()
        return g, (x, y, z)

    def _ptXyzFields(self, ml):
        """Field index for x / y / z columns (EAST, NORTH, RL ...) that are numbers, else -1."""
        out = []
        names = {n.lower(): i for i, n in enumerate(ml.fields().names())}
        for alts in self.XYZ_FIELDS:
            idx = next((names[a] for a in alts if a in names), -1)
            if idx >= 0 and not ml.fields().at(idx).isNumeric():
                idx = -1
            out.append(idx)
        return out

    def _ptWrite(self, ml, geoms=None, attrs=None, add=None, delete=None):
        """Into the layer's QGIS edit session (its pencil is on): unsaved until saved in QGIS or with Save here."""
        if not ml.isEditable():
            raise IOError("the layer is not being edited - switch editing on (the pencil) first")
        ml.beginEditCommand("QGeo 3D edit")
        try:
            for fid, g in (geoms or {}).items():
                ml.changeGeometry(fid, g)
            for fid, vals in (attrs or {}).items():
                for idx, v in vals.items():
                    ml.changeAttributeValue(fid, idx, v)
            new = []
            if add:
                feats = list(add)
                if not ml.addFeatures(feats):
                    raise IOError("the layer would not take the new point")
                new = [f.id() for f in feats]
            if delete:
                ml.deleteFeatures(list(delete))
        except Exception:
            ml.destroyEditCommand()
            raise
        ml.endEditCommand()
        ml.triggerRepaint()
        self._ptRebuild(ml)
        return new

    def _ptRebuild(self, ml):
        """Qgis2threejs draws the layer again (it doesn't follow edits by itself); a wireframe layer that QGeo 3D
        draws itself (Qgis2threejs can't draw triangles) is redrawn from its edited triangles."""
        hw = getattr(self, "hostedWf", None)
        if hw is not None:
            with contextlib.suppress(Exception):
                if hw.isShown(ml.id()):
                    hw.soon(ml.id())
        try:
            w = self.hook.window()
            L = w.settings.getLayer(ml.id()) if w is not None else None
            if L is not None and L.visible:
                w.controller.taskManager.addBuildLayerTask(L)
        except Exception as e:
            log(f"3D redraw of {ml.name()}: {e}")

    def _ptXyzChanges(self, ml, xyz):
        ch = {}
        for i, val in zip(self._ptXyzFields(ml), xyz):
            if i >= 0:
                ch[i] = round(float(val), 3)
        return ch

    def _pointMove(self, fid, p):
        ml = self._ptLayer()
        if ml is None:
            return
        f = ml.getFeature(fid)
        g, xyz = self._ptGeom(ml, p)
        ch = self._ptXyzChanges(ml, xyz)
        self._pushTriUndo(("point", ml.id(), "move", fid, f.geometry(), {i: f.attributes()[i] for i in ch}))
        self._ptWrite(ml, geoms={fid: g}, attrs={fid: ch} if ch else None)
        self._refreshEditItems()
        self.plugin._msg(f"{ml.name()}: point moved to {xyz[0]:.2f}, {xyz[1]:.2f}, RL {xyz[2]:.2f}"
                         + (" (coordinates in its fields too)" if ch else ""), Qgis.MessageLevel.Info, 5)

    @staticmethod
    def _deleteNode(g, vs, i, poly):
        """Node i of a line part / ring (its vertices vs: [(number, point)]) taken out of g. A closed line stays
        closed when its first node goes, and with only 2 nodes left it opens into a plain line."""
        a, b = vs[0][1], vs[-1][1]
        if poly or len(vs) < 4 or a.x() != b.x() or a.y() != b.y() or (a.is3D() and a.z() != b.z()):
            return g.deleteVertex(vs[i][0])
        last = len(vs) - 1
        if last == 3:                                    # 3 nodes: this one and the repeated end go
            out = {i, last} if 0 < i < last else {0, last}
            return all([g.deleteVertex(vs[k][0]) for k in sorted(out, reverse=True)])
        if 0 < i < last:
            return g.deleteVertex(vs[i][0])
        return g.moveVertex(vs[1][1], vs[last][0]) and g.deleteVertex(vs[0][0])

    def _geomVertexEdit(self, oid, op, i, p=None):
        """A vertex of a line / polygon layer moved, inserted (after segment i) or deleted."""
        from qgis.core import QgsGeometry, QgsPoint, QgsPointXY, QgsWkbTypes
        ml = self._ptLayer()
        if ml is None:
            return
        try:
            _g, fid, part, ring = oid.split(":")
            fid, key = int(fid), (int(part), int(ring))
            f = ml.getFeature(fid)
            old = QgsGeometry(f.geometry())
            g = QgsGeometry(f.geometry())
            vs = self._rings(g).get(key) or []
            poly = ml.geometryType() == Qgis.GeometryType.Polygon
            if op == "delete":
                if len(vs) <= (4 if poly else 2):
                    self.plugin._msg("That vertex can't go - the " + ("ring needs three corners." if poly else
                                     "line needs two points."), Qgis.MessageLevel.Warning, 6)
                    self._refreshEditItems()
                    return
                done = self._deleteNode(g, vs, int(i), poly)
            else:
                x, y, z = float(p[0]), float(p[1]), float(p[2])
                xf = self._ptXform(ml, True)
                if xf is not None:
                    q = xf.transform(QgsPointXY(x, y))
                    x, y = q.x(), q.y()
                pt = QgsPoint(x, y, z) if QgsWkbTypes.hasZ(ml.wkbType()) else QgsPoint(x, y)
                if op == "move":
                    k = int(i)
                    if self._isTinLayer(ml):
                        # a wireframe node is shared by every triangle that meets there: all of their corners at
                        # that point move together, or the triangles come apart
                        done = self._moveSharedNode(g, vs[k][1], pt)
                    else:
                        done = g.moveVertex(pt, vs[k][0])
                        if done and poly and k in (0, len(vs) - 1):      # a ring's first / closing point: both
                            vs2 = self._rings(g).get(key) or []
                            other = vs2[-1][0] if k == 0 else vs2[0][0]
                            g.moveVertex(pt, other)
                else:
                    done = g.insertVertex(pt, vs[int(i) + 1][0])
            if not done:
                raise ValueError("QGIS could not change that vertex")
            self._ptWrite(ml, geoms={fid: g})
            self._pushTriUndo(("point", ml.id(), "move", fid, old, {}))
        except Exception as e:
            self.plugin._msg(f"Edit not saved: {e}", Qgis.MessageLevel.Critical, 10)
        self._refreshEditItems()

    @staticmethod
    def _isTinLayer(ml):
        """A wireframe layer: triangles (TIN / polyhedral surface), whose corners are shared nodes."""
        from qgis.core import QgsWkbTypes
        try:
            flat = QgsWkbTypes.flatType(ml.wkbType())
            W = getattr(Qgis, "WkbType", QgsWkbTypes)
            return flat in (W.TIN, W.PolyhedralSurface, W.Triangle)
        except Exception:
            return False

    @staticmethod
    def _moveSharedNode(g, old, pt, tol=1e-6):
        """Move every vertex of geometry g at the position of `old` (x, y and z, within tol) to pt. True if any."""
        from ..core import tinwkb
        if pt.is3D() and old.is3D():
            done = tinwkb.move_node(g, (old.x(), old.y(), old.z()), (pt.x(), pt.y(), pt.z()), tol)
            if done is not None:
                return done
        hits = []
        n = g.constGet().nCoordinates()
        for k in range(n):
            v = g.vertexAt(k)
            if abs(v.x() - old.x()) <= tol and abs(v.y() - old.y()) <= tol and \
                    (not (v.is3D() and old.is3D()) or abs(v.z() - old.z()) <= tol):
                hits.append(k)
        done = False
        for k in hits:
            done = g.moveVertex(pt, k) or done
        if done:
            return True
        # QGIS 3.44 can't number a TIN's vertices (vertexAt / moveVertex fail): rebuild it patch by patch
        return ToolsMixin._moveSharedNodePatches(g, old, pt, tol)

    @staticmethod
    def _moveSharedNodePatches(g, old, pt, tol=1e-6):
        from qgis.core import QgsPolyhedralSurface, QgsTriangle, QgsTriangulatedSurface
        surf = g.constGet()
        if not hasattr(surf, "numPatches"):
            return False
        tin = isinstance(surf, QgsTriangulatedSurface)
        out = QgsTriangulatedSurface() if tin else QgsPolyhedralSurface()
        moved = False
        for pi in range(surf.numPatches()):
            patch = surf.patchN(pi)
            ring = patch.exteriorRing() if patch is not None else None
            pts = [q.clone() for q in ring.points()] if ring is not None else []
            for j, v in enumerate(pts):
                if abs(v.x() - old.x()) <= tol and abs(v.y() - old.y()) <= tol and \
                        (not (v.is3D() and old.is3D()) or abs(v.z() - old.z()) <= tol):
                    pts[j] = pt.clone()
                    moved = True
            if tin and len(pts) >= 3:
                out.addPatch(QgsTriangle(pts[0], pts[1], pts[2]))
            else:
                np_ = patch.clone()
                if ring is not None:
                    from qgis.core import QgsLineString
                    np_.setExteriorRing(QgsLineString(pts))
                out.addPatch(np_)
        if moved:
            g.set(out)
        return moved

    def _gPts(self, oid):
        """(points in the project CRS (n, 3), closed) of a GeoPackage line part / polygon ring 'g:fid:part:ring'."""
        import numpy as np
        from qgis.core import QgsPointXY
        ml = self._editLayerObj()
        if ml is None:
            return None
        try:
            _g, fid, part, ring = str(oid).split(":")
            vs = self._rings(ml.getFeature(int(fid)).geometry()).get((int(part), int(ring))) or []
        except (ValueError, TypeError):
            return None
        if len(vs) < 2:
            return None
        xf = self._ptXform(ml, False)
        out = []
        for _k, v in vs:
            x, y = v.x(), v.y()
            if xf is not None:
                q = xf.transform(QgsPointXY(x, y))
                x, y = q.x(), q.y()
            out.append((x, y, v.z() if v.is3D() else 0.0))
        P = np.array(out, float)
        closed = ml.geometryType() == Qgis.GeometryType.Polygon or (len(P) > 3 and np.linalg.norm(P[0] - P[-1]) < 1e-3)
        return P, bool(closed)

    def _gLine(self, ml, pts):
        """A line geometry in the layer's CRS from project-CRS points."""
        from qgis.core import QgsGeometry, QgsLineString, QgsPoint, QgsPointXY, QgsWkbTypes
        xf = self._ptXform(ml, True)
        z3 = QgsWkbTypes.hasZ(ml.wkbType())
        conv = []
        for x, y, z in pts:
            if xf is not None:
                q = xf.transform(QgsPointXY(float(x), float(y)))
                x, y = q.x(), q.y()
            conv.append(QgsPoint(float(x), float(y), float(z)) if z3 else QgsPoint(float(x), float(y)))
        g = QgsGeometry(QgsLineString(conv))
        if QgsWkbTypes.isMultiType(ml.wkbType()):
            g.convertToMultiType()
        return g

    def _gNewLike(self, ml, fid, geom):
        """A new feature with fid's attributes (its key left for the file to number) and geometry geom."""
        from qgis.core import QgsFeature
        src = ml.getFeature(fid)
        f = QgsFeature(ml.fields())
        f.setAttributes(src.attributes())
        for i in ml.dataProvider().pkAttributeIndexes():
            f.setAttribute(i, None)
        f.setGeometry(geom)
        return f

    def _geomCut(self, oid, i=None, seg=None, p=None):
        """Cut tool on a GeoPackage line: an open line becomes two features (both keep its attributes), a closed
        one opens (without the clicked segment)."""
        import numpy as np
        from qgis.core import QgsGeometry
        ml = self._editLayerObj()
        got = self._gPts(oid)
        if ml is None or got is None or ml.geometryType() != Qgis.GeometryType.Line:
            return
        pts, closed = got
        fid = int(str(oid).split(":")[1])
        old = QgsGeometry(ml.getFeature(fid).geometry())
        try:
            if closed:
                ring = pts[:-1]
                n = len(ring)
                k = int(i) % n if i is not None else (int(seg) + 1) % n
                self._ptWrite(ml, geoms={fid: self._gLine(ml, np.vstack([ring[k:], ring[:k]]))})
                self._pushTriUndo(("point", ml.id(), "move", fid, old, {}))
                self.plugin._msg(f"{ml.name()}: line opened", Qgis.MessageLevel.Info, 4)
            else:
                if i is not None:
                    i = int(i)
                    if i <= 0 or i >= len(pts) - 1:
                        raise ValueError("cut at an end vertex does nothing - pick an inside vertex or a segment")
                    a, b = pts[:i + 1], pts[i:]
                else:
                    seg = int(seg)
                    q = (pts[seg] + pts[seg + 1]) / 2.0 if p is None else np.asarray(p, float).reshape(3)
                    a, b = np.vstack([pts[:seg + 1], [q]]), np.vstack([[q], pts[seg + 1:]])
                new = self._ptWrite(ml, geoms={fid: self._gLine(ml, a)},
                                    add=[self._gNewLike(ml, fid, self._gLine(ml, b))])
                self._pushTriUndo(("point", ml.id(), "multi", [("move", fid, old, {})] + [("add", n_) for n_ in new]))
                self.plugin._msg(f"{ml.name()}: line cut in two", Qgis.MessageLevel.Info, 4)
        except Exception as e:
            self.plugin._msg(f"Not cut: {e}", Qgis.MessageLevel.Warning, 8)
        self._refreshEditItems()

    def _geomCopy(self, oid):
        """Copy tool on a GeoPackage line / polygon: the feature duplicated (same attributes)."""
        from qgis.core import QgsGeometry
        ml = self._editLayerObj()
        if ml is None:
            return
        fid = int(str(oid).split(":")[1])
        try:
            new = self._ptWrite(ml, add=[self._gNewLike(ml, fid, QgsGeometry(ml.getFeature(fid).geometry()))])
            for n_ in new:
                self._pushTriUndo(("point", ml.id(), "add", n_))
            self.plugin._msg(f"{ml.name()}: feature copied", Qgis.MessageLevel.Info, 4)
        except Exception as e:
            self.plugin._msg(f"Not copied: {e}", Qgis.MessageLevel.Warning, 8)
        self._refreshEditItems()

    def _geomClose(self):
        """Close on the selected GeoPackage lines: each open one gets its first point again at the end."""
        import numpy as np
        from qgis.core import QgsGeometry
        ml = self._editLayerObj()
        fids = list(getattr(self, "_layerSel", []) or [])
        if ml is None or ml.geometryType() != Qgis.GeometryType.Line or not fids:
            self.plugin._msg("Select the open lines to close first (Select tool).", Qgis.MessageLevel.Warning, 6)
            return
        geoms, undo = {}, []
        for fid in fids:
            got = self._gPts(f"g:{fid}:0:0")
            if got is None or got[1] or len(got[0]) < 3:
                continue
            undo.append(("move", fid, QgsGeometry(ml.getFeature(fid).geometry()), {}))
            geoms[fid] = self._gLine(ml, np.vstack([got[0], got[0][:1]]))
        if geoms:
            try:
                self._ptWrite(ml, geoms=geoms)
                self._pushTriUndo(("point", ml.id(), "multi", undo))
            except Exception as e:
                self.plugin._msg(f"Not closed: {e}", Qgis.MessageLevel.Warning, 8)
                return
        skipped = len(fids) - len(geoms)
        self.plugin._msg(f"{len(geoms)} line(s) closed" + (f", {skipped} already closed or under 3 points"
                                                             if skipped else ""), Qgis.MessageLevel.Info, 5)
        self._refreshEditItems()

    def _digitisedInto(self, ev):
        """Digitise with a GeoPackage layer picked: the new line / polygon (closed) / points go into it."""
        from qgis.core import QgsFeature, QgsGeometry, QgsLineString, QgsPoint, QgsPointXY, QgsPolygon, QgsWkbTypes
        ml = self._editLayerObj()
        pts = list(ev.get("pts") or [])
        if ml is None or not pts:
            return
        xf = self._ptXform(ml, True)
        z3 = QgsWkbTypes.hasZ(ml.wkbType())
        conv = []
        for x, y, z in pts:
            if xf is not None:
                q = xf.transform(QgsPointXY(float(x), float(y)))
                x, y = q.x(), q.y()
            conv.append(QgsPoint(float(x), float(y), float(z)) if z3 else QgsPoint(float(x), float(y)))
        kind = ml.geometryType()
        geoms = []
        if kind == Qgis.GeometryType.Point:
            geoms = [QgsGeometry(p.clone()) for p in conv]
        elif kind == Qgis.GeometryType.Line:
            if len(conv) >= 2:
                if self.cbClosed.isChecked() and len(conv) >= 3:
                    conv.append(conv[0].clone())
                geoms = [QgsGeometry(QgsLineString(conv))]
        elif len(conv) >= 3:
            ring = QgsLineString(conv + [conv[0].clone()])
            poly = QgsPolygon()
            poly.setExteriorRing(ring)
            geoms = [QgsGeometry(poly)]
        if not geoms:
            self.plugin._msg(f"Not enough points for a {'line' if kind == Qgis.GeometryType.Line else 'polygon'}.",
                             Qgis.MessageLevel.Warning, 5)
            return
        feats = []
        for g in geoms:
            if QgsWkbTypes.isMultiType(ml.wkbType()):
                g.convertToMultiType()
            f = QgsFeature(ml.fields())
            f.setGeometry(g)
            if kind == Qgis.GeometryType.Point:
                v = g.vertexAt(0)
                for i, val in self._ptXyzChanges(ml, (v.x(), v.y(), v.z() if v.is3D() else 0.0)).items():
                    f.setAttribute(i, val)
            for i in ml.dataProvider().pkAttributeIndexes():
                f.setAttribute(i, None)
            feats.append(f)
        try:
            new = self._ptWrite(ml, add=feats)
        except Exception as e:
            self.plugin._msg(f"Not added to {ml.name()}: {e}", Qgis.MessageLevel.Critical, 10)
            return
        for fid in new:
            self._pushTriUndo(("point", ml.id(), "add", fid))
        self._refreshEditItems()
        self.plugin._msg(f"{len(new)} feature(s) added to {ml.name()}", Qgis.MessageLevel.Info, 4)

    def _pointDelete(self, fid):
        from qgis.core import QgsFeature
        ml = self._ptLayer()
        if ml is None:
            return
        f = QgsFeature(ml.getFeature(fid))
        self._ptWrite(ml, delete=[fid])
        self._pushTriUndo(("point", ml.id(), "delete", f))
        self._refreshEditItems()
        self.plugin._msg(f"{ml.name()}: point deleted (Ctrl+Z brings it back)", Qgis.MessageLevel.Info, 5)

    def _pointForm(self, fid, added=False):
        """A point's attributes in QGIS's own form (the layer is opened for editing for it, then saved)."""
        ml = self._ptLayer()
        if ml is None:
            return
        try:
            fid = int(fid)
        except (TypeError, ValueError):
            return
        f = ml.getFeature(fid)
        if not f.isValid():
            return
        if ml.isEditable() and ml.isModified():
            self.plugin._msg(f"{ml.name()} has unsaved edits in QGIS - save or discard them first.",
                             Qgis.MessageLevel.Warning, 8)
            return
        was = ml.isEditable()
        if not was:
            ml.startEditing()
        ok = self.plugin.iface.openFeatureForm(ml, f, False, False)
        if ok:
            if not ml.commitChanges():
                self.plugin._msg(f"{ml.name()}: attributes not saved - {'; '.join(ml.commitErrors())}",
                                 Qgis.MessageLevel.Warning, 10)
        else:
            ml.rollBack()
        if ok:
            self._ptRebuild(ml)
            self._refreshEditItems()
            if added:
                self.plugin._msg(f"{ml.name()}: point added", Qgis.MessageLevel.Success, 4)

    def _pointUndo(self, entry, quiet=False):
        _p, lid, kind = entry[:3]
        ml = QgsProject.instance().mapLayer(lid)
        if ml is None:
            self.plugin._msg("Can't undo: that layer is gone.", Qgis.MessageLevel.Warning, 6)
            return
        try:
            if kind == "move":
                fid, geom, attrs = entry[3:]
                self._ptWrite(ml, geoms={fid: geom}, attrs={fid: attrs} if attrs else None)
            elif kind == "delete":
                self._ptWrite(ml, add=[entry[3]])
            elif kind == "add":
                self._ptWrite(ml, delete=[entry[3]])
            elif kind == "multi":                        # several steps of one edit (a cut: shortened + added)
                for step in reversed(entry[3]):
                    self._pointUndo(("point", lid) + tuple(step), quiet=True)
        except Exception as e:
            self.plugin._msg(f"Can't undo: {e}", Qgis.MessageLevel.Warning, 6)
            return
        if quiet:
            return
        if getattr(self, "_ptEdit", None) == lid:
            self._refreshEditItems()
        self.plugin._msg(f"Undone: {'delete' if kind == 'delete' else 'add' if kind == 'add' else 'edit'} "
                         f"in {ml.name()}", Qgis.MessageLevel.Info, 4)

    # ------------------------------------------------------------ saved views
    def _views(self):
        raw, ok = QgsProject.instance().readEntry(VIEWS_SCOPE, VIEWS_KEY, "[]")
        if not ok or raw in ("", "[]"):
            raw, ok = QgsProject.instance().readEntry(OLD_VIEWS_SCOPE, VIEWS_KEY, "[]")
        try:
            return json.loads(raw) if raw else []
        except ValueError:
            return []

    def _setViews(self, views):
        QgsProject.instance().writeEntry(VIEWS_SCOPE, VIEWS_KEY, json.dumps(views))
        self._fillViews()

    def _readProjectViews(self, *_a):
        from qgis.PyQt import sip
        if not getattr(self, "_dead", False) and not sip.isdeleted(self.lstViews):
            self._fillViews()

    def _buildViews(self):
        from . import panelwidgets as P
        w = QWidget()
        v = QVBoxLayout(w)
        v.setContentsMargins(0, 0, 0, 0)
        v.setSpacing(5)
        self.lstViews = QListWidget()
        self.lstViews.setMinimumHeight(90)
        self.lstViews.setMaximumHeight(160)
        self.lstViews.setAlternatingRowColors(True)
        self.lstViews.setToolTip("Camera positions (and sections) saved in the project. Double-click to go to one.")
        self.lstViews.itemDoubleClicked.connect(lambda it: self.goView(self.lstViews.row(it)))
        v.addWidget(self.lstViews)
        bSave = QPushButton(P.icon("save"), "Save view…")
        bSave.setToolTip("Remember the camera (and section) as a named view")
        bSave.clicked.connect(self.saveView)
        v.addLayout(P.hrow(bSave, None,
                           P.tool("back", "Previous view", lambda: self.stepView(-1)),
                           P.tool("fwd", "Next view", lambda: self.stepView(+1)),
                           P.tool("look", "Go to the selected view", lambda: self.goView(self.lstViews.currentRow())),
                           P.tool("/mActionDeleteSelected.svg", "Forget the selected view", self.deleteView)))
        self._fillViews()
        with contextlib.suppress(Exception):
            QgsProject.instance().readProject.connect(self._readProjectViews)
        return w

    def _fillViews(self):
        if not hasattr(self, "lstViews"):
            return
        cur = self.lstViews.currentRow()
        self.lstViews.clear()
        for vw in self._views():
            self.lstViews.addItem(QListWidgetItem(vw.get("name", "view")))
        if 0 <= cur < self.lstViews.count():
            self.lstViews.setCurrentRow(cur)

    def saveView(self):
        raw = self.hook.js("window.Q2T4 && Q2T4.getView ? Q2T4.getView() : ''", wait=True)
        if not raw:
            self.plugin._msg("Open the 3D view first.", Qgis.MessageLevel.Warning, 5)
            return
        vw = json.loads(raw)
        views = self._views()
        name, ok = QInputDialog.getText(self, "Save view", "Name:", text=f"View {len(views) + 1}")
        if not ok:
            return
        vw["name"] = name or f"View {len(views) + 1}"
        vw["offset"] = getattr(self, "offset", 0.0)
        s = self.currentSection()
        if s is not None and self.baseSection is not None:
            vw["sec"] = {"a": list(self.baseSection.a), "b": list(self.baseSection.b), "width": s.width,
                         "offset": self.offset}
        lv = self.levelSpec() if hasattr(self, "levelSpec") else None
        if lv:
            vw["level"] = {"rl": lv["rl"], "width": lv["width"]}
        views.append(vw)
        self._setViews(views)
        self.lstViews.setCurrentRow(len(views) - 1)

    def goView(self, i):
        views = self._views()
        if not (0 <= i < len(views)):
            return
        vw = views[i]
        if vw.get("sec"):
            try:
                sc = vw["sec"]
                self.spWidth.setValue(sc["width"])
                self.setSection(tuple(sc["a"]), tuple(sc["b"]), look=False)
                self.offset = sc.get("offset", 0.0)
                self._update()
            except Exception as e:
                log(f"View section not restored: {e}")
        if vw.get("level"):
            try:
                self.spWidth.setValue(vw["level"]["width"])
                self.setLevel(vw["level"]["rl"])
            except Exception as e:
                log(f"View level not restored: {e}")
        self.hook.js(f"window.Q2T4 && Q2T4.setViewState({json.dumps(vw)})")
        self.lstViews.setCurrentRow(i)

    def stepView(self, d):
        n = self.lstViews.count()
        if n:
            self.goView((self.lstViews.currentRow() + d) % n if self.lstViews.currentRow() >= 0 else 0)

    def deleteView(self):
        i = self.lstViews.currentRow()
        views = self._views()
        if 0 <= i < len(views):
            views.pop(i)
            self._setViews(views)

    # ------------------------------------------------------------ section plot PDF
    def sectionPlotDialog(self):
        w = self.hook.window()
        if w is None:
            self.plugin._msg("Open the 3D view first.", Qgis.MessageLevel.Warning, 5)
            return
        dlg = QDialog(self)
        dlg.setWindowTitle("Section plot (PDF)")
        f = QFormLayout(dlg)
        s = self.currentSection()
        prj = QgsProject.instance()
        leTitle = QLineEdit(prj.baseName() or "Section")
        f.addRow("Title", leTitle)
        leSub = QLineEdit(self._plotSubtitle())
        f.addRow("Subtitle", leSub)
        cbPage = QComboBox()
        for k in ("A3 landscape", "A4 landscape", "A3 portrait", "A4 portrait", "A2 landscape"):
            cbPage.addItem(k)
        cbPage.setCurrentText(QSettings().value("/QGeo3D/plotPage", "A3 landscape"))
        f.addRow("Page", cbPage)
        leBy = QLineEdit(QSettings().value("/QGeo3D/plotBy", ""))
        f.addRow("Drawn by", leBy)
        cbKeep = QCheckBox("Keep the layout in the project (edit it in Layout Manager)")
        f.addRow("", cbKeep)
        bb = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel)
        bb.accepted.connect(dlg.accept)
        bb.rejected.connect(dlg.reject)
        f.addRow(bb)
        if not dlg.exec():
            return
        QSettings().setValue("/QGeo3D/plotPage", cbPage.currentText())
        QSettings().setValue("/QGeo3D/plotBy", leBy.text())
        start = QSettings().value("/QGeo3D/plotDir", "")
        name = (leTitle.text() or "section").replace(" ", "_")
        path, _ = QFileDialog.getSaveFileName(self, "Save section plot", os.path.join(start, name + ".pdf"),
                                              "PDF (*.pdf)")
        if not path:
            return
        if is_protected(path):
            QMessageBox.warning(self, "Section plot", "That folder is protected - choose another.")
            return
        QSettings().setValue("/QGeo3D/plotDir", os.path.dirname(path))
        try:
            from ..core.plot import section_pdf
            img = grab_view(w, self.hook)
            legend = self._plotLegend()
            section_pdf(path, img, leTitle.text(), leSub.text(), cbPage.currentText(), legend, leBy.text(),
                        keep=cbKeep.isChecked())
        except Exception as e:
            self.plugin._msg(f"Section plot failed: {e}", Qgis.MessageLevel.Critical, 10)
            return
        self.plugin._msg(f"Section plot saved: {path}", Qgis.MessageLevel.Success, 8)

    def _plotSubtitle(self):
        s = self.currentSection()
        prj = QgsProject.instance().crs()
        parts = []
        if s is not None:
            cx, cy = s.centre
            parts.append(f"Section {s.azimuth:.1f}° looking {s.view_azimuth:.1f}° · width {s.width:g} m · "
                         f"centre {cx:,.1f} E {cy:,.1f} N · offset {self.offset:+.1f} m")
        lv = self.levelSpec() if hasattr(self, "levelSpec") else None
        if lv:
            parts.append(f"Level {lv['rl']:,.1f} RL · {lv['width']:g} m thick")
        parts.append(prj.description() or prj.authid())
        return "  ·  ".join(parts)

    def _plotLegend(self):
        out = []
        bm = getattr(self, "bm", None)
        if bm is not None and getattr(self, "bmId", None) in self.hook.blockModels:
            out.append((f"Block model {bm.name}: {bm.colorField}", [(lab, col) for lab, col, _n in bm.legend()]))
        txt = self.lblDhLegend.text() if hasattr(self, "lblDhLegend") else ""
        if txt and any(str(k).startswith("drill:") for k in self.hook.tubes):
            import re
            pairs = re.findall(r"color:(#[0-9a-fA-F]{6})'>■</span> ([^<]+?)(?=\s*<span|$)", txt)
            if pairs:
                import html as _h
                out.append((f"Drillholes: {self.cbDhField.currentText()}", [(_h.unescape(l.strip()), c) for c, l in pairs]))
        wf = [(m.name, None) for mid, m in self.hook.meshes.items() if mid not in self.hook.hiddenMeshes
              and not str(mid).startswith("bm:")]
        if wf:
            out.append(("Wireframes", wf[:12]))
        return out


class LeapfrogMixin:
    """Open Mining Format (.omf) and Leapfrog files in the panel."""

    def openOmfDialog(self):
        path, _ = QFileDialog.getOpenFileName(self, "Open Mining Format file", QSettings().value("/QGeo3D/omfDir", ""),
                                              "Open Mining Format (*.omf);;Leapfrog mesh (*.msh)")
        if path:
            QSettings().setValue("/QGeo3D/omfDir", os.path.dirname(path))
            if path.lower().endswith(".msh"):
                return self.plugin.addFile(path)
            return self.openOmf(path)

    def openOmf(self, path, crs=None, uids=None):
        """An .omf file, or one of the other files that can hold several objects (.ts .pl .vs .vo .stl .ply .off
        .xyz .pts .dxf): surfaces, lines, points and block models, picked from a list when there are several."""
        import numpy as np
        from ..core import omf1, asciiformats
        from ..core.crs import transform_xyz
        from .pickdialog import pick_items
        is_omf = path.lower().endswith(".omf")
        R = omf1 if is_omf else asciiformats
        title = "Open Mining Format" if is_omf else os.path.basename(path)
        try:
            items = R.summary(path)
        except Exception as e:
            self.plugin._msg(f"{os.path.basename(path)}: {e}", Qgis.MessageLevel.Critical, 12)
            return None
        if not items:
            self.plugin._msg(f"{os.path.basename(path)} holds no elements.", Qgis.MessageLevel.Warning, 8)
            return None
        if uids is None:
            rows = [(f"{nm}  ·  {kind}" + (f"  ·  {info}" if info else ""), kind != "grid surface", "")
                    for _u, nm, kind, info in items]
            sel = pick_items(self, title, f"<b>{os.path.basename(path)}</b>: tick the elements to open.",
                             rows) if len(items) > 1 else [0]
            if not sel:
                return None
            uids = [items[i][0] for i in sel]
        els = []
        for u in uids:
            try:
                els.append(R.read_element(path, u))
            except Exception as e:
                self.plugin._msg(str(e), Qgis.MessageLevel.Warning, 8)
        if not els:
            return None
        fresh = crs is None and not getattr(self, "_reloading", False)     # (a reload passes the CRS)
        from . import placement as PLC
        raw_els = [dict(e) for e in els] if fresh else None   # (before a tie: for the local-grid hint)
        els, tie_crs = PLC.place_elements(path, els)             # a local grid tied to real coordinates
        if tie_crs is not None and tie_crs.isValid():
            crs = tie_crs
        if crs is None:
            from .crsdialog import ask_source_crs
            pts = [e.get("vertices") if e["kind"] != "blocks" else e["xyz"] @ e["rot"].T + e["origin"] for e in els]
            crs = ask_source_crs(self, path, np.vstack([p for p in pts if p is not None and len(p)]))
            if crs is None:
                return None
        prj = self.projectCrs()
        name0 = os.path.splitext(os.path.basename(path))[0]
        # the one import question for the surfaces, lines and points (block models ask their own, as any block model)
        tgt = None
        if fresh and any(e["kind"] in ("surface", "lines", "points") for e in els):
            keep = self._storageChoice(f"{name0} (surfaces, lines and points)", path, folder=False)
            if keep is None:
                return None
            if keep != "readonly":
                tgt = keep[1] if keep[0] == "add" else self._pickSave(
                    f"Save {name0} as a GeoPackage",
                    os.path.join(self._defaultSaveDir(path), f"{name0}.gpkg"), keep=True)
                if not tgt:
                    return None
        mids, geo = [], []
        done = 0
        for e in els:
            k = e["kind"]
            if k == "surface":
                from ..core.mesh import Mesh
                m = Mesh(e["vertices"], e["triangles"], e["name"], path)
                m.src_vertices, m.src_crs = m.vertices.copy(), crs
                m.vertices = transform_xyz(m.src_vertices, crs, prj)
                res = self.plugin.addMesh(m, **({"color": e["color"]} if e.get("color") else {}))
                if res:
                    self.registerImport(res[0], "mesh", path, crs)
                    mids.append(res[0])
                    done += 1
            elif k in ("lines", "points"):
                from ..core.strings import mixed_payload
                v = transform_xyz(e["vertices"], crs, prj)
                if k == "lines":
                    polys, cur = [], None
                    for a, b in e["segments"]:
                        if cur is not None and cur[-1] == a:
                            cur.append(int(b))
                        else:
                            cur = [int(a), int(b)]
                            polys.append(cur)
                    pl = [v[c] for c in polys]
                else:
                    pl = [v[i:i + 1] for i in range(len(v))]
                pl, dr = PLC.drape_polys(self, path, pl)                # flat lines / points onto a surface
                if dr and dr[0]:
                    self.plugin._msg(f"{e['name']}: {dr[0]:,} of {dr[1]:,} points are off the drape surface "
                                     "(heights kept)", Qgis.MessageLevel.Warning, 8)
                key = omf_key(path, e["name"])
                self.hook.setOverlay(key, mixed_payload(pl, e.get("color") or "#00c8ff", point_size=4))
                uid = e.get("uid") or next((u for u, nm, _k, _i in items if nm == e["name"]), None)
                self.registerImport(key, "overlay", path, crs,             # a CRS change reads it again
                                    reload=(lambda c, p=path, u=uid: self.openOmf(p, c, uids=[u])) if uid else None)
                geo.append((key, k, e["name"], pl, e.get("props") if k == "points" else None))
                done += 1
            elif k == "blocks":
                from ..core.blockmodel import BlockModel
                d = {"name": e["name"], "fields": [], "data": {}, "xyz": e["xyz"], "size": e["size"],
                     "rot": e["rot"], "origin": e["origin"], "notes": []}
                n = len(e["xyz"])
                for nm, loc, arr, legend in e["data"]:
                    if len(arr) != n:
                        continue
                    if legend is not None:
                        d["data"][nm] = np.array([legend[int(i)] if 0 <= int(i) < len(legend) else None for i in arr],
                                                 object)
                    else:
                        d["data"][nm] = np.asarray(arr, float)
                    d["fields"].append(nm)
                keep = np.ones(n, bool)
                num = [f for f in d["fields"] if d["data"][f].dtype != object]
                if num:                                  # cells with no value at all are empty (outside the model)
                    keep = np.any([np.isfinite(d["data"][f]) for f in num], axis=0)
                d["xyz"], d["size"] = d["xyz"][keep], d["size"][keep]
                d["data"] = {k2: v2[keep] for k2, v2 in d["data"].items()}
                bm = BlockModel.from_dict(d, path)
                self._addBlockModel(bm, path, crs=crs)
                done += 1
        self.plugin._msg(f"{done} element(s) from {os.path.basename(path)}", Qgis.MessageLevel.Success, 6)
        if raw_els is not None:
            with contextlib.suppress(Exception):
                PLC.hint(self, path, raw_els)
        if tgt:
            if geo:
                self._omfToGpkg(tgt, name0, geo)
            if mids:                                   # surfaces: saved as editable wireframes, as any import
                QTimer.singleShot(0, lambda: self.meshesToGpkg(mids, tgt))
        return done

    def _omfToGpkg(self, gpkg, name0, geo):
        """OMF lines and points (already shown, in the project CRS) written to a GeoPackage - a new file or one the
        user has (tables added, nothing replaced) - and opened in QGIS in a group of the file's name; QGeo 3D's
        copies then follow those layers (asQgisLayers)."""
        import re
        from osgeo import ogr, osr
        from ..core.crs import open_gpkg_layer
        prj = self.projectCrs()
        srs = osr.SpatialReference()
        srs.ImportFromWkt(prj.toWkt())
        try:
            ds = ogr.Open(gpkg, 1) if os.path.exists(gpkg) else ogr.GetDriverByName("GPKG").CreateDataSource(gpkg)
            if ds is None:
                raise IOError(f"can't open {gpkg} for writing")
            have = {ds.GetLayer(i).GetName().lower() for i in range(ds.GetLayerCount())}
            made = []
            for g in geo:
                key, kind, name, pl = g[:4]
                props = {k2: v2 for k2, v2 in (g[4] or {}).items()} if len(g) > 4 and g[4] else {}
                t = base = re.sub(r"[^A-Za-z0-9_]+", "_", f"{name0}_{name}").strip("_") or "omf"
                i = 2
                while t.lower() in have:
                    t = f"{base}_{i}"
                    i += 1
                have.add(t.lower())
                lyr = ds.CreateLayer(t, srs, ogr.wkbLineString25D if kind == "lines" else ogr.wkbPoint25D)
                lyr.CreateField(ogr.FieldDefn("name", ogr.OFTString))
                pnames = {}
                for pn in props:                           # point values (Au, ...) as number fields
                    fn = re.sub(r"[^A-Za-z0-9_]+", "_", str(pn)).strip("_") or "value"
                    while fn.lower() in [x.lower() for x in pnames.values()] + ["name", "fid"]:
                        fn += "_"
                    pnames[pn] = fn
                    lyr.CreateField(ogr.FieldDefn(fn, ogr.OFTReal))
                lyr.StartTransaction()
                for ip, pts in enumerate(pl):
                    g = ogr.Geometry(ogr.wkbLineString25D if kind == "lines" else ogr.wkbPoint25D)
                    if kind == "lines":
                        if len(pts) < 2:
                            continue
                        for x, y, z in pts:
                            g.AddPoint(float(x), float(y), float(z))
                    else:
                        g.AddPoint(*(float(c) for c in pts[0]))
                    f = ogr.Feature(lyr.GetLayerDefn())
                    f.SetField("name", name)
                    for pn, fn in pnames.items():
                        val = float(props[pn][ip]) if kind == "points" and ip < len(props[pn]) else float("nan")
                        if val == val:
                            f.SetField(fn, val)
                    f.SetGeometry(g)
                    lyr.CreateFeature(f)
                lyr.CommitTransaction()
                made.append((key, t))
            ds = None
        except Exception as e:
            self.plugin._msg(f"{name0}: lines / points not written to {gpkg}: {e}", Qgis.MessageLevel.Critical, 10)
            return
        prj_ = QgsProject.instance()
        root = prj_.layerTreeRoot()
        grp = root.findGroup(name0) or root.insertGroup(0, name0)
        added = self.__dict__.setdefault("_addedTo", {})
        for key, t in made:
            ql = open_gpkg_layer(gpkg, t, t)
            if ql.isValid():
                prj_.addMapLayer(ql, False)
                grp.addLayer(ql)
            added[(key, gpkg)] = {t: t}                  # this element is this table only (not the whole file)
            QTimer.singleShot(0, lambda k=key: self.asQgisLayers(k))   # QGeo 3D's copy follows the layer
        self.plugin._msg(f"{name0}: {len(made)} line / point table(s) saved in {gpkg} and opened in QGIS.",
                         Qgis.MessageLevel.Success, 10)


def omf_key(path, name):
    """The 3D overlay key of a file's lines / points object. An .omf file keeps the name it always had (file name
    without .omf); the other files keep their suffix, so pts.vs and pts.xyz in one project don't share a key."""
    base = os.path.basename(path)
    return f"omf:{os.path.splitext(base)[0] if base.lower().endswith('.omf') else base}:{name}"


def grab_view(w, hook=None):
    """Image of the 3D view with its HTML overlays (grid, scale bar, labels). Qgis2threejs 2.x: grab
    the web view widget. 3.x: the view is a native window of another process, so the screen area it
    covers is captured (the window must be on screen); failing that, the bare canvas from JavaScript."""
    view = getattr(w.ui, "webView", None)
    if view is not None:
        return view.grab().toImage()
    from qgis.PyQt.QtCore import QPoint
    area = getattr(w.ui, "webViewContainer", None) or w.centralWidget()
    if area is not None and area.isVisible() and not w.isMinimized():
        w.raise_()
        w.activateWindow()
        QApplication.processEvents()
        tl = area.mapToGlobal(QPoint(0, 0))
        scr = area.screen() if hasattr(area, "screen") else QApplication.primaryScreen()
        g = scr.geometry()
        pm = scr.grabWindow(0, tl.x() - g.x(), tl.y() - g.y(), area.width(), area.height())
        if not pm.isNull():
            return pm.toImage()
    if hook is not None:
        import base64
        from qgis.PyQt.QtGui import QImage
        url = hook.js("(function(){app.render(true); return app.renderer.domElement.toDataURL('image/png');})()",
                      wait=True) or ""
        if url.startswith("data:image"):
            img = QImage()
            img.loadFromData(base64.b64decode(url.split(",", 1)[1]))
            return img
    raise RuntimeError("could not capture the 3D view - bring its window on screen and try again")
