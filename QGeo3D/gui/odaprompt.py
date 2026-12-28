# -*- coding: utf-8 -*-
"""Finding the ODA File Converter (DWG <-> DXF; free from ODA for non-commercial use) and, when it isn't there, asking the user to get it."""
import os

from qgis.PyQt.QtCore import QSettings, QUrl
from qgis.PyQt.QtGui import QDesktopServices
from qgis.PyQt.QtWidgets import QFileDialog, QMessageBox

ODA_URL = "https://www.opendesign.com/guestfiles/oda_file_converter"
KEY = "/QGeo3D/odaConverter"


def find():
    """The converter's path (one chosen before, or a standard install), or None."""
    from ..core import asciiformats as AF
    AF.ODA_PATH = QSettings().value(KEY, "") or None
    return AF.oda_converter()


def ensure(parent):
    """The converter's path; if it isn't installed, a box that sends the user to the download page (or lets
    them point at the program). None when there's still no converter."""
    exe = find()
    while exe is None:
        mb = QMessageBox(parent)
        mb.setIcon(QMessageBox.Icon.Information)
        mb.setWindowTitle("DWG needs the ODA File Converter")
        mb.setText("<b>Opening and writing .dwg files needs the ODA File Converter.</b>")
        mb.setInformativeText(
            "1. Click <b>Go to the download page</b>. On the page, find the row for your system "
            "(Windows: <b>Windows 10 or later (x64)</b>, near the top) and click its <b>Download</b> button "
            "(Linux and macOS have their own rows further down).<br>"
            "2. Run it, then come back here and click <b>I've installed it</b>.<br><br>"
            "Installed somewhere unusual? Use <b>Find it…</b> to point at ODAFileConverter.exe.<br><br>"
            "<b>Licence:</b> the converter comes from the Open Design Alliance (ODA), not QGeo 3D, and is under "
            "ODA's own terms. ODA allows its free use for <b>non-commercial work only</b>; using it for company "
            "work needs an ODA membership. If that's you, ask for the drawing as <b>DXF</b> instead: QGeo 3D "
            "reads and writes DXF without the converter.")
        bGo = mb.addButton("Go to the download page", QMessageBox.ButtonRole.ActionRole)
        bDone = mb.addButton("I've installed it", QMessageBox.ButtonRole.AcceptRole)
        bFind = mb.addButton("Find it…", QMessageBox.ButtonRole.ActionRole)
        mb.addButton(QMessageBox.StandardButton.Cancel)
        mb.setDefaultButton(bGo)
        mb.exec()
        b = mb.clickedButton()
        if b is bGo:
            QDesktopServices.openUrl(QUrl(ODA_URL))
            continue                                  # the box stays until they've installed it or cancel
        if b is bFind:
            start = os.environ.get("ProgramFiles", "") if os.name == "nt" else "/"
            p, _ = QFileDialog.getOpenFileName(parent, "Find the ODA File Converter", start,
                                               "ODA File Converter (ODAFileConverter*);;All files (*)")
            if p and os.path.isfile(p):
                QSettings().setValue(KEY, p)
        elif b is not bDone:
            return None
        exe = find()
        if exe is None and b is bDone:
            QMessageBox.warning(parent, "DWG", "QGeo 3D still can't find ODAFileConverter.exe - if the install "
                                "finished, use Find it… to point at it.")
    return exe
