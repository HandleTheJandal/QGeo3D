# Changelog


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
- More files: .gdb line databases and .grd grids, UBC-GIF inversion models, QGIS point cloud layers (LAS / LAZ / COPC), polygons with Z (EM plates), geophysics grids at an RL, older .tridb / .dm / .DAT / .DHDB / Surpac variants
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
