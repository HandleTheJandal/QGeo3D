# -*- coding: utf-8 -*-
"""A record of hard crashes (QGIS closing with no message).

Python's faulthandler writes the Python stack of every thread to <QGIS profile>/QGeo3D/crash.log when the
process dies of an access violation, a stack overflow or a fatal Python error. Each QGIS session adds a
"=== session" line; the next session finds what the last one left and offers it (QGeo 3D ▸ Report a problem
can attach it). The file is kept short (the last 200 kB)."""
import datetime
import faulthandler
import os

KEEP = 200_000
SIGNS = ("Windows fatal exception: access violation", "Windows fatal exception: stack overflow",
         "Fatal Python error", "Segmentation fault", "Windows fatal exception: code 0xc0000")
_fh = None


def path():
    from qgis.core import QgsApplication
    d = os.path.join(QgsApplication.qgisSettingsDirPath(), "QGeo3D")
    os.makedirs(d, exist_ok=True)
    return os.path.join(d, "crash.log")


def last_crash():
    """The previous session's crash report (text), or None."""
    try:
        with open(path(), "r", encoding="utf-8", errors="replace") as f:
            txt = f.read()
    except OSError:
        return None
    parts = txt.split("\n=== session ")
    if len(parts) < 2:
        return None
    last = parts[-1]
    if "=== clean exit" in last:
        return None
    if not any(s in last for s in SIGNS):
        return None
    return "=== session " + last.strip()


def start():
    """Begin recording this session (call once, early). Returns the previous session's crash report or None."""
    global _fh
    prev = last_crash()
    p = path()
    try:
        if os.path.exists(p) and os.path.getsize(p) > KEEP:
            with open(p, "rb") as f:
                f.seek(-KEEP, 2)
                tail = f.read()
            with open(p, "wb") as f:
                f.write(tail)
        _fh = open(p, "a", encoding="utf-8")
        _fh.write(f"\n=== session {datetime.datetime.now():%Y-%m-%d %H:%M:%S}\n")
        _fh.flush()
        faulthandler.enable(file=_fh, all_threads=True)
    except Exception:
        _fh = None
    return prev


def note(text):
    """A line in the record (what QGeo 3D was doing), cheap enough to call before risky steps."""
    if _fh is not None:
        try:
            _fh.write(f"{datetime.datetime.now():%H:%M:%S} {text}\n")
            _fh.flush()
        except Exception:  # nosec B110 - the crash record must never fail
            pass


def stop():
    global _fh
    if _fh is None:
        return
    try:
        _fh.write("=== clean exit\n")
        _fh.flush()
        faulthandler.disable()
        _fh.close()
    except Exception:  # nosec B110 - closing the crash record must never fail
        pass
    _fh = None
