# Changelog


## 0.18.0
- ArcGIS and MapInfo: Shapefile (3D, MultiPatch wireframes), File Geodatabase and MapInfo .tab / .mif open and export; MapInfo coordinate systems are matched to EPSG codes
- Handbook: Help > Handbook opens the full guide (PDF) that comes with the plugin
- Strings: Delete node tool (N), or pick nodes with Select and press Delete; a closed string down to its last 2 nodes opens into a line
- Snapping: anywhere along strings and QGIS line layers (Lines); a moved node is snapped to at its new place
- Sections: Look along section and stepping keep the zoom, camera and orbit point; click again for the other side
- Wireframes: moving a node moves every triangle that meets there; layer opacity works; Validate checks only the wireframe picked in Into, which is remembered while you edit
- Large wireframes: much faster editing of QGIS wireframe layers, and linking of large outlines no longer freezes QGIS
- Undo: several quick string edits undo one at a time with their wireframe; undo history no longer carries over into the next project
- Wireframes keep their hand edits and end caps when an unrelated open string is drawn; a wireframe with an opened outline is left as it was
- QGIS 4: files dropped on the 3D window open and are drawn; the drop box shows for every drag from Explorer
- A strings GeoPackage opened in QGIS stays an ordinary QGIS layer; a layer whose file is read-only says so instead of failing at the save
- The panel fits narrow windows; the view no longer jumps to the whole scene after an edit; a crash from an expired error message is fixed

## 0.17.2
- More files: GOCAD (.ts .pl .vs .vo voxets as block models), STL / PLY / OFF, XYZ points, .asc grids; DWG through the ODA File Converter (QGeo 3D points you to the download if it isn't installed)
- DXF and DWG open by CAD layer: faces as wireframes, 3D polylines as strings, points as points; files holding several objects open from a pick list
- Export to GOCAD (.ts .pl .vs), STL, PLY, OFF, XYZ and DWG
- Local mine grids: tie a drawing to real coordinates from pairs of points (shift, rotation, optional scale, the error of each pair); drape flat lines and points onto a DEM or wireframe; both kept per file in the project
- Micromine wireframes as points + triangles .DAT pairs (fast reading; closed solids come in the right way out)
- DEM from the web: USGS 3DEP best available and 1 m lidar, Canada HRDEM and MRDEM; each source's cover of the area is checked in the background; gaps filled from the next sources
- Save RL from a surface: also into a new layer of an existing GeoPackage
- Drag and drop on the QGIS map is left to QGIS; drop on the small QGeo 3D box in the map's corner to open files in QGeo 3D
- 3D window: buttons in the view (Centre on QGIS, Plan, N / E / S / W, Query, Orbit point) or on the toolbar; Legend button; grade-tonnage report on the block model's menu; several rows removed at once
- Feet projects: US spelling throughout (center, meter, gray ...)
- Fixes: the 3D window keeps its QGeo 3D title and menus after a reload; ticking a layer under unticked groups shows it; reopening a project no longer asks which objects of a file to open; objects from DXF / OMF files can be removed; the in-view buttons no longer come back by themselves; the drillhole marker table is now qgeo3d_source (older files still read)

## 0.17.1
- Passes the plugins.qgis.org security and Qt6 scan (0.17.0 was held back by it); no change in behaviour

## 0.17.0
- Drillhole planning (Section tab): plan from a target on a wireframe or string, or from a collar; collar on a DEM, a wireframe, a fixed RL or a fixed length; lift and drift; hole prefix and spacing; new GeoPackage by default; collar and survey CSV export
- Wireframing: tie lines guide links and caps; crossing-free linking; Validate finds crossing triangles and cracks (Repair) and splits separate pieces; wireframes follow their strings; delete triangle / selected / object; undo and redo
- Editing in 3D follows QGIS's edit mode (the pencil): select, move, copy, insert and delete on strings, wireframes and any GeoPackage layer; points of QGIS point layers; snapping to wireframe corners and drillhole interval ends; Ctrl + left-drag rotates
- QGIS 4: one layer list in the 3D window with QGeo 3D menus (GeoPackages, strings, wireframes, block models, drillholes, clouds), Active in 3D / Recently used, and Link to QGIS (manual, QGIS to 3D, two-way)
- Strings and saved wireframes load into QGIS as layers, their QGIS style drives the 3D view; legend window; projects remember the strings GeoPackage, planned holes and each object's look
- Sections: vertical or horizontal (RL slab), drawn in 3D, stepped, remembered width
- Add ▸ Elevation (DEM): Copernicus, SRTM, USGS 3DEP and GA 5 m lidar for the project area, clipped to polygons, heights to the local datum and units
- More files: .gdb line databases and .grd grids, UBC-GIF inversion models, QGIS point cloud layers (LAS / LAZ / COPC), polygons with Z (EM plates), geophysics grids at an RL, older .tridb / .dm / .DAT / .DHDB / .str variants
- Imports: read-only, or saved to a GeoPackage you choose (append or overwrite); one question per file; Import settings with a default location
- Drillholes: colour editor for ranges and categories (or the layer's QGIS style), value labels as written ('<x', '-'), query card with every field, trace and snap tools, multi-point measure
- US / feet projects: lengths, volumes and areas in the project's unit (ft³ with m³); tonnage as SG to tonnes, SG to short tons, or tonnage factor (ft³/ton) to short tons; measure tool units (m, km, ft, yd, mi); "color" in feet projects, "colour" in metre projects
- 3D view: batched drawing, the high-performance GPU on laptops with two (can be turned off), orthographic / perspective switch that keeps the view, wheel zoom speed, no late zoom after opening; new logo
- QGIS 3.44 brought in line with QGIS 4 where Qgis2threejs 2.10 allows; busy indicator and crash record; many fixes

## 0.16.5
- Point clouds (LAS / LAZ) in the 3D view
- Name drillholes, block models and point clouds on import; several drillhole sets at once
- Shortcut keys for string editing (D E M I U C O), Backspace = undo, Help menu
- Qgis2threejs measure button, layout fixes
- Drillhole colours: numbers stored as text colour in ranges ('-' and '<x' below detection, '>x' read as x); every interval table of an import can be styled
- Facing-south button shows S

## 0.16.4
- First public release (experimental)
