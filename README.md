# QGeo 3D

Mining 3D for QGIS: wireframes, block models, drillholes and drillhole planning, sections, strings, point
clouds and the file formats of
Micromine, Datamine, Surpac, Vulcan and Leapfrog - inside the 3D window of the
[Qgis2threejs](https://plugins.qgis.org/plugins/Qgis2threejs/) plugin.

QGeo 3D is a **companion plugin**: Qgis2threejs supplies the 3D window and three.js, QGeo 3D
adds the mining tools to it. Qgis2threejs itself is not modified.

## Install

1. In QGIS: **Plugins ▸ Manage and Install Plugins ▸ All** - install **Qgis2threejs**.
2. Install QGeo 3D from the same list, or download a release zip and use **Install from ZIP**.
3. Its **3D viewer** button opens the Qgis2threejs window with the QGeo 3D toolbar and panel.

Tested on QGIS 3.44 LTR with Qgis2threejs 2.10, and on QGIS 4.4 with Qgis2threejs 3.3 (see *QGIS 4* below).

## Handbook

The [QGeo 3D handbook](QGeo3D/docs/QGeo3D-handbook.pdf) (PDF, 19 pages) covers installing, bringing data in, sections, strings and wireframes, drillholes and drillhole planning, block models, exporting and the shortcut keys. It also comes with the plugin: **Help ▸ Handbook** in the QGeo 3D menu.

## What it does

**3D view**
- Wireframes with triangle edges; plan / N / E / S / W views, recentre, centre on the QGIS map, orbit point, saved views
- The view buttons across the top of the 3D view (or on the toolbar); a legend window
- Coordinate grid (mE / mN / mRL), scale bar with the CRS name, view coordinate
- Vertical or horizontal (RL slab) sections with stepping and clipping, a section label and a plan window of the section
- Query any object; measure length, bearing, plunge and the dip of a plane through three points
- Section plot to PDF (title block, legend) through a QGIS print layout
- QGIS 4: one layer list in the 3D window with QGeo 3D menus, linked to the QGIS Layers panel (manual, QGIS to 3D or two-way)
- Point clouds (LAS / LAZ / COPC) coloured by any of their values; a DEM from the web for the project area
  (Copernicus, SRTM, USGS 3DEP including 1 m lidar, Canada HRDEM / MRDEM, GA 5 m lidar), heights in the local
  datum; each source's cover of the area is checked, and gaps are filled from the next source

**Block models** - Micromine .DAT, Datamine .dm, Vulcan .bmf, Surpac .mdl, Leapfrog / CSV / Excel, OMF
- Sub-blocked and rotated models (Datamine angles about any axes, Vulcan / Surpac bearing, dip, plunge)
- Colour by grade (Au classes, quantiles) or resource category; hide air / mined-out blocks by rule
- Grade-tonnage report by cut-off and category - for the blocks shown, all blocks, blocks inside
  wireframes or in the section slab - with a curve and CSV / Excel export

**Drillholes** - Micromine .DHDB, Datamine, CSV / Excel collars, surveys and interval tables
- Minimum-curvature desurvey; either dip sign convention
- Intervals as tubes coloured by grade (colour editor, or the layer's QGIS style), hole ID and value labels
- **Drillhole planning**: plan from a target on a wireframe or string, or from a collar; collar on a DEM, a wireframe,
  a fixed RL or a fixed length; lift and drift; hole prefix and spacing; collar and survey CSV export

**Strings and wireframes**
- Digitise 3D strings with snapping (drillhole interval ends, strings, surfaces, section plane)
- Link outlines into solids: branching (one outline into two), holes, tie lines; volume and tonnes
- Validate finds crossing triangles, cracks and separate pieces; Repair, split, delete triangles or whole wireframes
- Edit in 3D when the layer is being edited in QGIS (the pencil): select, move, copy, insert and delete on strings,
  wireframes and any GeoPackage layer; wireframes follow their strings

**Files** (read and write unless noted)

| Data | Formats |
|---|---|
| Wireframes | Micromine .tridb and pt/tr .DAT pairs, Datamine pt/tr .dm, Surpac .dtm, Leapfrog .msh, DXF, DWG, OBJ, OMF, GOCAD .ts, STL, PLY, OFF, Shapefile and ArcGIS File Geodatabase (MultiPatch), GeoPackage; MapInfo .tab / .mif as plan outlines with RL fields (write) |
| Strings / points | Micromine .STR / .DAT, Datamine .dm, Surpac .str, DXF, DWG, CSV, OMF, GOCAD .pl / .vs, XYZ, Shapefile, ArcGIS File Geodatabase, MapInfo .tab / .mif (heights in RL fields) |
| Block models | Micromine .DAT, Datamine .dm, Leapfrog CSV (with header), CSV, OMF; Vulcan .bmf, Surpac .mdl and GOCAD voxets .vo read only |
| Drillholes | Micromine .DHDB, Datamine, CSV / Excel (read) |
| Grids and models | .grd and .asc grids, .gdb line databases, UBC-GIF .msh / .mod inversion models (read) |
| Point clouds | LAS / LAZ, QGIS point cloud layers (read) |

DWG is read and written through the [ODA File Converter](https://www.opendesign.com/guestfiles/oda_file_converter)
(QGeo 3D points to the download if it isn't installed). The converter is not part of QGeo 3D: you install it from the
Open Design Alliance under ODA's terms, which allow free use for non-commercial work only; company use needs an ODA
membership. DWG is optional - DXF works without the converter. DXF and DWG open by CAD layer: faces as wireframes, 3D
polylines as strings, points as points; a file holding several objects opens from a pick list.

Files that don't record a coordinate system ask for one on import (changeable afterwards). Drag and
drop works on the 3D window and the panel; on the QGIS map, QGIS keeps its own drag and drop and a small
QGeo 3D box in the map's corner takes files for QGeo 3D.

**Local mine grids and flat drawings** - a drawing on a local grid is tied to real coordinates from pairs of
points picked in both (shift, rotation, optional scale, the error of each pair); flat lines and points are
draped onto a DEM or wireframe. Both are kept per file in the project; the file itself is never changed.

**Column names in any convention** - centres and sizes (EAST + _EAST, X + XINC, X_Centre + X_Size …),
grades for any element or oxide with units (Au_OK, AUppm, Cu_pct, CuEq, Li2O_%, U3O8_ppm …), density /
SG / BD, tonnes, in-situ %, resource category (RESCAT, CLASS, JORC_Class …), and coordinate names with
grid or datum words (X_MGA94, MGA_E, RL_AHD, Depth (m)).

**Metre and feet projects** - lengths, volumes and areas are in the project's unit (ft³ shown with m³). Tonnage as
SG to tonnes, SG to short tons, or a tonnage factor (ft³/ton) to short tons. The measure tools show m, km, ft, yd
or mi. Feet projects use US spelling (color, center, meter, gray).

## Protected folders

**QGeo 3D ▸ Protected folders…** lists folders the plugin must never write to (imports,
exports, saved wireframes and Qgis2threejs settings go elsewhere). The list is kept in your QGIS
settings on your computer and is empty in a new install.

## Graphics

**QGeo 3D ▸ Automatic GPU settings** (on by default): on Windows laptops with two graphics chips,
QGIS and the 3D view are set to the high-performance one (after a QGIS restart); the 3D view's drawing
resolution is set for the graphics chip in use. Turning it off undoes what the plugin set.

## QGIS 4

The code runs under Qt5 and Qt6: QAction and field types come through a small compatibility module,
QGIS enums use their scoped names, and the three.js calls work with three.js r110 and later. The hook
finds the Qgis2threejs web page through its `webPage` attribute or the window's web view; the 3D view
must be shown in the QGIS window (Qgis2threejs 3.x's embedded view, not its external browser mode).
Qgis2threejs 3.x draws the view in a separate process: QGeo 3D's calls to it are short and status
polling is asynchronous, so a view busy building layers can't freeze QGIS.

Some OSGeo4W installs have a `share/proj/proj.db` older than the PROJ that GDAL uses (QGIS logs
"proj.db ... comes from another PROJ installation"). QGeo 3D works around it, but QGIS itself then
falls back to approximate datum shifts (e.g. GDA94 to GDA2020): upgrade `proj` and `proj-data` with
the OSGeo4W setup.

## Building

    python scripts/build_zip.py        # dist/QGeo3D-<version>.zip

Tagging a release `vX.Y.Z` on GitHub builds the zip and attaches it to the release
(`.github/workflows/release.yml`).

## Licence

GNU General Public License v2 or later (see LICENSE), like QGIS and Qgis2threejs.

## Trademarks and independence

Micromine, Datamine, Surpac, Vulcan, Leapfrog, Seequent, Geosoft, Oasis montaj, GOCAD, AutoCAD, DWG, ArcGIS and MapInfo are trademarks of
their owners. They are named here only to say which files QGeo 3D reads and writes. QGeo 3D is an independent open-source
project and is not affiliated with, endorsed by or supported by any of these companies. File formats are read from published
descriptions and from the files themselves; no third-party software is included or decompiled.
