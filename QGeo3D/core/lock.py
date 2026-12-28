"""Editing follows QGIS's own edit mode (the pencil).

A layer is locked unless it is being edited in QGIS: QGeo 3D's edit tools work on a layer only while its
QGIS edit mode is on, and their changes go into QGIS's edit buffer, so QGIS shows them as unsaved and Save /
Discard in QGIS (or Save in QGeo 3D) decides. Switching editing on or off in QGIS or in QGeo 3D (layer menu ▸
Editable) is the same switch. Read-only imports (nothing written, rebuilt from their source) are set read-only
in QGIS, so editing can't be switched on for them.

Before 0.16.6 QGeo 3D had its own lock (custom property qgeo3d/locked + QGIS read-only); a project saved then is
moved over when it is read: the property goes, and only read-only imports stay read-only.
"""
from .q2thook import log

PROP = "qgeo3d/locked"          # (old lock: removed when a project is read)


def _vector(ml):
    from qgis.core import QgsVectorLayer
    return isinstance(ml, QgsVectorLayer)


def is_locked(ml):
    """Not editable now: not in QGIS edit mode (or not a vector layer)."""
    try:
        return not (_vector(ml) and ml.isEditable())
    except Exception:
        return True


def is_drillholes(ml):
    """A layer of a drillhole GeoPackage QGeo 3D built (collars, traces, interval tables: it holds the table
    qgeo3d_source, or q2t4_source before 0.17.2). Real drillholes are never edited in QGeo 3D - only planned holes are."""
    import sqlite3
    try:
        src = ml.source().split("|")
        path = src[0]
        lname = next((q.split("=", 1)[1] for q in src[1:] if q.lower().startswith("layername=")), "")
        if not path.lower().endswith(".gpkg") or lname == "planned_holes":
            return False
        con = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
        try:
            return con.execute("select 1 from gpkg_contents where table_name in ('qgeo3d_source', 'q2t4_source')").fetchone() is not None
        finally:
            con.close()
    except Exception:
        return False


def can_unlock(ml):
    """Editing can be switched on: a vector layer whose data can be written (not a read-only import, not a
    read-only provider, not drillholes) and not in a protected folder."""
    from .readonly import is_ro
    from .q2thook import is_protected
    try:
        if not _vector(ml) or is_ro(ml.source()) or ml.readOnly() or is_drillholes(ml):
            return False
        if is_protected(ml.source().split("|")[0]):
            return False
        if not file_writable(ml):
            return False
        return bool(ml.supportsEditing())
    except Exception:
        return False


def file_writable(ml):
    """The layer's file can be written now (a GeoPackage or shapefile made read-only after it was opened can't:
    QGIS would let editing start and fail at the save, and every edit in between would be lost)."""
    import os
    try:
        if ml.providerType() != "ogr":
            return True
        path = ml.source().split("|")[0]
        if not os.path.isfile(path):
            return True
        return os.access(path, os.W_OK)
    except Exception:
        return True


def why_not(ml):
    """Why editing can't be switched on, for a tooltip ('' if it can)."""
    from .readonly import is_ro
    from .q2thook import is_protected
    try:
        if not _vector(ml):
            return "Not a vector layer."
        if is_ro(ml.source()):
            return "Read-only import: read from its source file, nothing is written. Save it as a GeoPackage to edit it."
        if is_protected(ml.source().split("|")[0]):
            return "In a protected folder: QGeo 3D writes nothing there."
        if is_drillholes(ml):
            return "Drillholes: QGeo 3D never edits real drillholes (only planned holes)."
        if not file_writable(ml):
            return "Its file is read-only (or open in another program): edits couldn't be saved. Make the file " \
                   "writable, then switch the pencil on."
        if ml.readOnly() or not ml.supportsEditing():
            return "This layer can't be edited."
    except Exception:  # nosec B110 - no reason found: editing isn't blocked
        pass
    return ""


def set_locked(ml, on, iface=None):
    """on: stop editing (QGIS asks to save / discard unsaved changes); off: start editing.
    Returns the new state (True = not editable)."""
    try:
        if on and ml.isEditable():
            tools = iface.vectorLayerTools() if iface is not None else None
            if tools is not None:
                tools.stopEditing(ml, True)            # QGIS's own Save / Discard / Cancel question
            elif not ml.isModified():
                ml.rollBack()
        elif not on and not ml.isEditable() and can_unlock(ml):
            ml.startEditing()
    except Exception as e:
        log(f"Edit mode {getattr(ml, 'name', lambda: '?')()}: {e}")
    return is_locked(ml)


def lock_file_layers(path, on=True):
    """Every project layer reading `path`: read-only imports become read-only in QGIS (no editing at all).
    Returns how many layers read it."""
    from qgis.core import QgsProject
    from .readonly import is_ro
    import os
    key = path.split("|")[0].replace("\\", "/")
    key = key if key.startswith("/vsimem/") else os.path.normcase(os.path.abspath(key)).replace("\\", "/")
    n = 0
    for ml in QgsProject.instance().mapLayers().values():
        if not _vector(ml):
            continue
        src = ml.source().split("|")[0].replace("\\", "/")
        src = src if src.startswith("/vsimem/") else os.path.normcase(os.path.abspath(src)).replace("\\", "/")
        if src == key:
            if is_ro(src):
                try:
                    if ml.isEditable():
                        ml.rollBack()
                    ml.setReadOnly(bool(on))
                except Exception as e:
                    log(f"Read-only {ml.name()}: {e}")
            n += 1
    return n


def reapply():
    """After a project is read: read-only imports read-only; the old QGeo 3D lock moved over to QGIS's edit mode."""
    from qgis.core import QgsProject
    from .readonly import is_ro
    for ml in QgsProject.instance().mapLayers().values():
        if not _vector(ml):
            continue
        try:
            if is_ro(ml.source()):
                if not ml.readOnly():
                    ml.setReadOnly(True)
            elif str(ml.customProperty(PROP, "")) in ("0", "1"):
                if str(ml.customProperty(PROP)) == "1" and ml.readOnly():
                    ml.setReadOnly(False)                  # locked = simply not being edited now
                ml.removeCustomProperty(PROP)
        except Exception as e:
            log(f"Edit mode {ml.name()}: {e}")


_CONN = None


def install():
    global _CONN
    from qgis.core import QgsProject
    if _CONN is None:
        _CONN = QgsProject.instance().readProject.connect(lambda *_a: reapply())


def uninstall():
    global _CONN
    from qgis.core import QgsProject
    if _CONN is not None:
        try:
            QgsProject.instance().readProject.disconnect(_CONN)
        except Exception as e:
            log(f"Edit mode: {e}")
        _CONN = None
