# AS4Field manual

The full description of AS4Field 0.9.4-beta. For a short overview, the tested instruments and the beta status, see the [README](../README.md).

AS4Field was called AS4FieldView up to version 0.7; its settings are taken over on the first start.

## What you need

- **Python 3.7 or newer.** No other packages are needed.
- **For Bluetooth or cable:** pyserial. Install it with
  ```
  python -m pip install pyserial
  ```

**Find the instrument** (Instrument card) looks for it by itself:

1. Every port is asked for the current point number with the GSI Online command `GET/I/WI11`, at the chosen baud rate and, for cable ports, at the other usual rates. Nothing is measured.
2. If no instrument answers, AS4Field listens on all ports and asks you to trigger a measurement on the instrument.

The port and baud rate it finds are set. Bluetooth ports are marked in the list; opening one connects to the instrument, so a Bluetooth port that cannot be opened usually means that the instrument is off, its Bluetooth is not active, or it is out of reach.

If the instrument sends only angles and distance (no coordinates), AS4Field says so at the first such measurement: set a GSI mask with coordinates on the instrument, or choose **Angles + distance** and enter the station.

If the Instrument card says that pyserial is missing although you installed it, the computer has more than one Python and pip installed it into another one. **Install pyserial** on the card installs it into the Python that runs AS4Field, and **Check again** looks for it without a restart. The card also shows the exact command for a terminal.

**Bluetooth on a Mac:** after pairing, macOS lists each port twice, as `/dev/tty.NAME` and `/dev/cu.NAME`. AS4Field shows and uses only `/dev/cu.NAME`; that is the right one for a connection the computer opens.

To start AS4Field:

- **Windows:** double-click `AS4Field.bat`, or `AS4Field.py` itself.
- **Mac:** double-click `AS4Field.command`. The first time, macOS may refuse to open it: right-click it, choose **Open**, then **Open** again. Double-clicking the `.py` file on a Mac usually opens an editor instead. If macOS says the file cannot be opened because of permissions (files downloaded from GitHub lose their execute permission), run `chmod +x AS4Field.command` once in Terminal, in the AS4Field folder.
- **Anywhere:** run `python3 AS4Field.py` in a terminal.

The start files look for Python and say if pyserial is missing. AS4Field opens in its own Edge or Chrome app window, or in your default browser. It is a local page that only this computer can open. Keep the small console window open while you work: closing it ends AS4Field. Every setting, loaded file and view is remembered for next time.

## Survey

<img src="../media/panel_survey.png" alt="Survey tab: survey file, master file, instrument" width="300">

1. **Survey file.** Click **New** to choose a folder and a name; `AS4_{date}` gives you one file per day. The file gets the extension of the instrument's format (`.gsi`, `.sdr`, `.raw`, `.rw5`, `.txt`). Or click **Open** to load a job file from the instrument in any of the formats above, or an ArchSurv point list. Pressing **Start recording** without a file creates a new one.
2. **Instrument.** Choose **Bluetooth / cable** and the port, the **data format** the instrument sends, then **Start recording**. On Leica FlexLine instruments (for example the TS06):
   - data output: Interface
   - GSI 16
   - a mask with coordinates (E, N, H)
   - Bluetooth active
   
   For text, choose the column order: point, east, north, height, code, or with north first. The options for code lines (41) and for angles + distance appear only for GSI.
3. **Measure.** The plan follows the measurement. For the last point you see:
   - its ID, broken down into feature, container, shape type and number
   - its coordinates and code
   - the next ID
   - hints such as *new polygon*, *gap in the numbering* or *not an ArchSurv ID*

**Replay** sends the measurements of a file as if they were being measured now, so you can try everything without an instrument.

**Instruments that wait for a reply.** Some instruments (for example a Leica TPS1200 whose GSI output uses the protocol "RS232 GSI") wait for an answer after every line and stop with "no response from the external device". Switch on **Answer every line** in the Survey tab: AS4Field then answers each line with `?`.

## Codes from the instrument

<img src="../media/card_last.png" alt="Last measurement card with the next point and the Measure button" width="360">

A code reaches AS4Field in two ways: as word 71 in the measurement line (if the instrument's output mask has it), or as a code line (word 41) before or after the measurement, as Leica instruments record codes chosen from a code list (**Code record: before / after measurement** in the instrument's settings; set **Code lines** in AS4Field to match). The **Raw data** tab shows exactly what arrived.

If code lines arrive (lines starting with `*41` in Raw data), choose **apply until the next code line** when the instrument keeps the code (Code: Permanent), **belong to the next measurement** when it clears it after each measurement.

If the instrument keeps the codes only in its job, export the job afterwards (for example as GSI) and use **Codes from an instrument file…** (Survey tab): every measurement without a code takes the code of the same point ID from that file, as one step that Undo takes back.

If the instrument sends no code, type it in the **Code** field under **Next point** in the last-measurement card: every measurement that arrives without a code gets it, written as word 71 into the survey file. It stays until you change or clear it.

## Measuring from AS4Field and the free station

<img src="../media/panel_station.png" alt="Station tab: known points, accuracy and residuals" width="300">

Some instruments (for example the Leica TS02 and TS03) refuse their own station programs while the data output is set to Interface. For them, leave the data output on **internal** and connect by Bluetooth or cable as usual. AS4Field then asks the instrument for each measurement, and the instrument's own programs keep working.

AS4Field first tries GSI Online commands (`GET/M/WI21/WI22/WI31`), then GeoCOM (`%R1Q,…`), and keeps the one the instrument answers until recording stops. **Test connection** (Station tab) checks this without measuring and shows the angles the instrument reads. Every command and answer appears in the **Raw data** tab (`->` sent, `<-` received). If the instrument answers neither, check on it: the same baud rate, parity and line end as in AS4Field, GeoCOM mode on if its communication settings have it, and the measuring screen open.

![Raw data tab: commands sent to the instrument (->) and its answers (<-)](../media/drawer_raw.png)

**Next point** (last-measurement card, Leica GSI only):

- feature number, container letter, shape type and running number make the ID of the next point; ↺ takes them from the last measurement
- the running number goes up by one with every point
- **Measure** (shown while recording over Bluetooth or cable) lets the instrument measure. The point gets this ID and the code
- **IDs from: Total station / AS4Field**: which ID measurements released on the instrument (data output Interface, as before) get. Points measured with **Measure** always get the ID set in AS4Field.

**Station tab** (free station computed in AS4Field):

1. Give the reflector height. The instrument height is needed only when the instrument stands over a marked point whose height you want; left empty, the station height is the height of the instrument's axis, and the measured points come out the same.
2. Add the known points: **Pick in plan** and click a point (its height comes along if it has one), or **+ Point** and type the coordinates. A height can be typed or left empty; a point without a height does not count for the station height. If no point has a height, type the station height.
3. Aim at each point and press its **Measure**.
4. With two or more measured points AS4Field computes the position and orientation by least squares (rotation and shift, no scale) and the height as the mean.

The result shows, unrounded:

- **position, height and Hz accuracy** (standard deviations, as on the instrument)
- the residual of every point in E, N, position and height in millimetres (large ones in red, and drawn as a line from the point in the plan)
- the standard deviation of the position and the redundancy
- the scale a free fit would have needed (shown only, not applied); far from 0 it warns that the distances do not fit the coordinates

Untick a point to leave it out. **Set station** writes a station record with the name you give into the survey file. From then on **every** measurement is computed from this station:

- points measured with **Measure**
- points released on the instrument too, from their Hz, V and slope distance, whatever station the instrument itself still has. Their output mask needs these values; a measurement that brings only coordinates is not taken, with a message, so that no point lands at the instrument's old station.

**Set it on the instrument too** (shown while recording over Bluetooth or cable; for instruments that answer GeoCOM): the station also goes to the instrument - position, instrument height, orientation and reflector height. Its own coordinates, its display and whatever it records itself then agree with AS4Field, and measurements that bring only coordinates are taken again. The orientation is set for the direction the telescope points at that moment, so do not touch the instrument while the station is set. AS4Field reads the angles before and after; if the instrument was turned, the station is refused and forgotten, and the known points have to be measured again. After the station is set, measure a known point as a check. A new reflector height in AS4Field goes to the instrument as well. If the instrument cannot take the station, it is set in AS4Field only, with a message.

All points are written with the oriented angles, distance and AS4Field's reflector height (if the instrument sends another, a message says so). Do not orient the instrument again while the station is in use. **Use for all measurements** switched off, or **Forget**: every point takes the coordinates the instrument computes from its own station.

## Corrections

<img src="../media/popup_point.png" alt="A measured point clicked in the plan: Correct or Discard" width="300">

Tap a point in the plan or a row in the list. Then:

- **Correct** changes the point ID, the code, or both, in the survey file:

  | Format | Point ID | Code |
  |---|---|---|
  | GSI | word 11 of the measurement | word 71 of the measurement; added if it has none |
  | SDR33 | the point field of the record | the code field of the record |
  | Nikon RAW, RW5, text | the point field of the line | the code field of the line |

- **Discard** removes the measurement. In GSI, a code line that belongs only to it goes with it. A station cannot be discarded, because the measurements after it depend on it.

The plan and the point list are rebuilt immediately. If a correction changes the numbering, lines and polygons are re-split exactly as AS4IMPORT would split them. **Undo** (the arrow on the right of the plan) takes back corrections for as long as AS4Field is open; measurements that arrived after a correction are kept.

## Editing (the pencil button or E)

Edit mode works in the plan and in the 3D view, also while flying.

- **Move a point:** drag it. Lines and polygons follow.
  - It keeps its height, unless it snaps.
  - It **snaps** to points (measured points, vertices, points of background data) and along lines of every layer, highlighted or not. Then it takes the height of that point, or the height of the line at that place. The bar at the bottom shows what it snaps to. Hold **Alt** to move without snapping.
  - When layers are highlighted, only points of those layers can be picked up.
  - In 3D a point moves at its own height level.
  - GSI: the new coordinates go into words 81, 82 and 83, **marked as entered by hand** (input mode 1). Point lists and text files: into their columns. A point whose coordinates are computed from its angles (The instrument sends: polar) cannot be moved. Esc while dragging puts it back; Undo takes a move back.
- **Type coordinates:** in edit mode, double-click X, Y or Z in the measurement table (Enter saves, Esc cancels, Tab goes to the next value). Handy for the height. Written like a moved point.
- **Correct a whole line, polygon or posthole:** click it (or choose **Correct** in its pop-up) and give it a new name (feature, letter, shape type, e.g. `1429F03`) and/or a new code. All its points change in the survey file, as one step that Undo takes back; their numbers stay.
- **Add a vertex by hand** (GSI survey files, in the plan): move the mouse along a line or polygon edge and click where the vertex should go. AS4Field shows the new point number, its height (between the two neighbours) and its code, and adds it after **Add**:
  - The new GSI line goes right after the previous vertex, marked as entered by hand.
  - If the numbers have no gap, the following points of that line or polygon move up by one number.
- Points entered or moved by hand are shown with a yellow circle the size of a vertex, as "hand" in the table and in the hover information, and in the DXF on the layer `as4_manual`.

## Master file

A master file is one ArchSurv point list for the whole excavation. Every day keeps its own survey file and its own list. Choose or create the master file in the **Survey** tab.

When you stop recording or quit, AS4Field asks whether to transfer the day's measurements into the master file. You can also do it any time with **Transfer**. Nothing is transferred without asking.

If you correct a day that is already in the master file, the next transfer replaces that day's block in place, so nothing is added twice. If the day's block was edited by hand in the master file, AS4Field does not overwrite it and tells you so.

Earlier ArchSurv data go into the master file the same way: open the file (an instrument file of any AS4RAW format or an ArchSurv point list), check it, and **Transfer**. To see the whole excavation while measuring, add the master file (or earlier days) as background data.

## Symbols

The plan draws the AS4CAD symbols:

- fixed point, station, sample, find and 3D marker, with their shape, centre mark and colours
- the height triangle
- the section nail
- the green vertex circles

Lines take the AS4CAD colours and lineweights for features, samples, finds, trenches and sections. They come from AS4CAD's defaults or from its settings file:

- **Plan → Settings file** chooses an `as4cad_settings.dat`.
- Without one, the global `~/.as4cad_settings.dat` is used if it exists.

Symbols keep a minimum size on screen. **Layers → Point symbols** sets, for each kind of symbol, how wide the view may be for it to be drawn, and its size. By default heights and 3D markers appear only when you zoom in close (a view up to 40 m wide), finds, samples and section nails up to 150 m, and fixed points and stations always. The same holds in 3D, by the distance of each symbol. **Field** switches to the simpler field colours.

Labels, under **Plan**:

- **Vertices** are drawn softer than in CAD and at their real size; they fade out when you zoom out, so they do not cover the plan.
- **Feature numbers:** as AS4IMPORT writes them, once per layer, at the first height or line point. On by default.
- **Names of lines and polygons** (geom_ID): off by default.
- **Point labels:** heights, find and sample numbers and so on.


## Hover and click

Move the mouse over a line, polygon, posthole or point to see its attributes (the speech-bubble button or the I key switches this off and on):

- name (geom_ID) and type
- layer and code
- number of points, length or perimeter, area
- its heights and the feature's maxH/minH
- the numbers of its measurements

Click it to keep that information open. From there you can **Correct** it, **Highlight layer**, **Zoom** or copy the name. A click inside a polygon selects it, so this also works on a touch screen. Hovering a row in the measurement table marks the point in the plan. The table names the type of every point (height, find, sample, 3D marker, fixed point, section nail, station, line or polygon vertex) with the colour of its symbol.


## Layers

<img src="../media/panel_layers.png" alt="Layers tab: one layer per feature, coloured from the database" width="300">

The **Layers** tab lists the layers that have been measured. They are named as AS4IMPORT names them: by default the feature number, and point layers such as `1459_find` or `as4_fixed-points`. The layer field, template and point-layer modes (A to E, and T with a template of its own per kind of point, as in AS4CAD 1.3.9) come from the AS4CAD settings, the same as the symbols. For each layer the list shows what it holds (polygons, lines, heights, finds …). Hover its line to see the height range as well.

- **Click** a layer to highlight it in the plan and in the 3D view; everything else is dimmed. **Ctrl-click** (Cmd on a Mac) adds or removes one layer, **Shift-click** highlights all layers between the last one clicked and this one (with Ctrl as well: adds them). **Clear highlight** (or the H key) ends the highlight.
- The highlighted layers form a selection. The bar under **Show all / Clear highlight** hides or shows them all, shows **only these**, zooms to them or **deletes** them with all their measurements, after a confirmation (Undo brings them back). The eye of a highlighted layer switches all highlighted layers.
- **Double-click** or **⤢** zooms to the layer.
- The **eye** hides a layer in the plan and in 3D. Hidden layers are remembered for each survey file. **Show all** brings them back.
- The **colour square** of a layer with lines or polygons chooses their colour; right-click it to go back to the colour of its kind. Points keep their symbols.
- **▸** lists its lines and polygons. Click one to zoom to it; Ctrl/Cmd-click and Shift-click select several, which can then be zoomed to or deleted (after a confirmation).
- **Filter** finds layers by name, geom_ID or code. **Recent** sorts by the last measurement; while recording, a dot marks the layer being measured.

**Layer names** (below the list) can be set here instead of in the AS4CAD settings: ID, IDstring, ID_code, code_ID, IDnumcode, codeIDnum, or a **template** written as in AS4CAD: the parts are separated by the first of `_ - . / space | : ;`, and each part is `ID` (193), `IDstr` (0193), `Code`, `*text*` (fixed text) or `[column]`, a column of the joined database. For example `*202616*_ID_Code_*RZ*` gives `202616_193_VF_RZ`, and `*202616*_ID_[Datierung]` gives `202616_193_MA`. The names are used in the layer panel and in the DXF.

**Colours of lines and polygons:** chosen per layer (the colour square), or from the database: choose a column (the list filters while you type). If the column holds colour values (`#rrggbb`, `r,g,b`, `rgb(r,g,b)` …), they are used as they are. Otherwise each value gets a colour of its own: **Colours for all values** fills them in, **Take** copies them from a column with colour values, and each can be changed. A colour chosen for a layer wins. The colours go into the DXF as layer colours (the nearest of the 255 DXF colours) and into the GeoPackage as QGIS styles of `polygons` and `polylines`, used when the layers are opened in QGIS. Shapefiles carry no colours. The 3D view colours by height.


## Database

![Database tab under the plan: the joined excavation table, filter per column](../media/drawer_db.png)

**Map & data → Database** joins a table to the plan by the feature number: the first run of digits in the chosen column (`1186`, `Bef. 1186` and `1186_VF` all count as 1186). Its columns then show in the hover information and the pop-ups, can go into layer names and can colour lines and polygons.

Sources (the same as in HMA):

- a file: CSV/text, Excel (.xlsx, .xls), LibreOffice Calc (.ods), dBase (.dbf), Access (.accdb, .mdb; Windows), LibreOffice Base (.odb), SQLite
- online: Airtable, PostgreSQL, MySQL/MariaDB, FileMaker (Data API), Google Sheets (shared by link)

The column lists filter while you type and are sorted alphabetically. The table itself is shown in the **Database** tab next to Raw data. Drag a column heading to move the column, type into the field under it to filter by that column, and use **Columns** to hide columns or bring back the original order (kept for the next start). Then click a row, or go up and down with the arrow keys, to highlight the layers of that feature; with **Zoom to feature** on, the plan zooms to it. Rows of features not in the survey are grey.

It only reads: nothing is ever written into the database. A file is read again on start; an online source only when you press **Load**. Passwords and tokens are kept for the session; on Windows they can be remembered, encrypted for your Windows account.

## Measuring

The ruler button (or M) measures in the plan. Click points; they snap to measured points and to corners of background plans. The bar at the bottom shows:

- the horizontal distance, with each segment labelled in the plan
- the slope distance and the height difference when the snapped points have heights
- the area of the closed figure

Double-click or Enter ends a measurement, Backspace removes the last point, and Esc closes the tool. **Copy** puts the result on the clipboard.

## Keyboard

| Key | |
|---|---|
| + / − | zoom in / out |
| F / A | whole survey / survey and all data |
| L | layers |
| M | measure |
| 3 | 3D view |
| T / P | table / panel on or off |
| E | edit: move points, add vertices by hand, correct lines and polygons (in 3D: the pencil button, as E flies down there) |
| Alt while dragging | move without snapping |
| H | clear the highlight |
| I | information on hover on / off |
| Ctrl + Z | undo the last correction |
| Esc | close, cancel |
| ? | the list of shortcuts |

## Background data and map

<img src="../media/panel_data.png" alt="Map & data tab: coordinate system, map, background data" width="300">

Under **Map & data** → **Add file** you can load:

- In the data list, the colour square of each layer (also of WFS data) chooses its colour; right-click it to go back.
- DXF files: layers are switched on or off one by one (**Shift-click** switches a whole range, **All on / All off** every layer), and layer colours are kept
- Shapefiles, also inside a ZIP; sub-layers come from an attribute such as `LAYER` or `LAY_TXT`
- GeoPackages
- GeoJSON, KML/KMZ and GPX files
- point lists and instrument data from earlier days

DWG files cannot be read; save them as DXF in your CAD program first.

**From the web** takes an address and shows what it offers:

- **WFS:** choose the layers. They are fetched once for the area you see, in the coordinate system of the survey, and kept as a local copy. **Refresh** fetches them again.
- **WMS:** choose the layers. The images are requested in the coordinate system of the survey while the layer is switched on.
- **File:** a DXF, ZIP, GeoJSON and so on, downloaded once. The address must lead to the data itself (it usually ends in .zip, .gpkg, .dxf …); the page of a dataset or its "Linked Data" description (JSON-LD, RDF) holds no map data.

A filter field above the list of layers finds them by name (a WFS such as the one of the City of Vienna offers several hundred). A WFS layer is fetched with at most 20 000 objects; if a layer has more, a message says so: zoom in to the area you need and use **Refresh**.

Nothing is fetched by itself. After a restart, WFS layers and files come from the local copy, and WMS layers start switched off. Background data with more than 15 000 objects also start switched off, so that the window opens quickly; switch them on under Map & data when you need them.

**Tap a corner** of a background plan (for example a building corner in a cadastral plan) to read its coordinates and copy them. You can then use them on the instrument for a free station.

**Coordinate system.** Without one, the plan works in the measured coordinates, which is fine for a local system. Enter an EPSG code to add a map (OpenStreetMap, OpenTopoMap, basemap.at, or tile services of your own: **Add a tile service…** in the list takes a name and an address with {z}, {x} and {y} in any order; it then stays in the list until you choose it and **Remove** it there), to use a WMS, or to show data that is in another system. Many codes are built in; others are looked up online at epsg.io.

## 3D view: do the data have heights?

![3D view](../media/as4field_3d.png)

The **3D** button on the right of the plan shows the survey and all background data in 3D:

- Everything that has a height is coloured by that height.
- Anything without one (no Z, or Z = 0) is drawn in magenta, on the floor.

This shows at a glance whether a DXF or Shapefile carries heights and whether the measured points sit where they should. The layer list also says, for each dataset, whether it has heights, their range, and the share of vertices that have one.

To move around (**Orbit**):

- **Drag** to turn the view.
- **Right-drag** or **Shift-drag** to move it.
- Use the **wheel** to zoom.

Measured points carry their symbols in 3D too, larger when near. Hover a line, polygon or point to see its attributes, as in the plan. The 3D view opens on the area the plan shows, so a second excavation far away does not shrink the first; **Whole survey** shows everything.

**Fly** (or simply press W, A, S or D in the 3D view):

- **W A S D** fly forward, left, back and right, level with the ground; **Q** climbs, **E** descends. Hold **Shift** to fly three times as fast.
- Flying starts and stops smoothly, with a little inertia.
- **Drag with the wheel pressed** (or the left button) to look around.
- The **wheel** sets the speed, from 0.05 to 100 m/s; the legend shows it. There is no zoom while flying: fly to the feature.
- **Esc** returns to orbiting.
- Use the **vertical exaggeration** slider to stretch small height differences.
- Tap a measured point to open it, just as in the plan.


## Files

<img src="../media/panel_export.png" alt="Export tab" width="300">

| File | What |
|---|---|
| `NAME.gsi` (`.sdr`, `.raw`, `.rw5`, `.txt`) | The survey file. Measurements are written into it as they arrive, and corrections change it. |
| copy of the list | **Export → Save a copy as CSV…** writes the point list wherever you want it, for example into the CAD project folder. |
| `NAME_as4.csv` | The ArchSurv point list, named as AS4RAW names it. It is made again from the survey file after every change, and is the same list that AS4RAW would make from it. It is read by AS4IMPORT and by QGIS. |
| master file (`.csv`) | Optional: the point lists of all days, one block per day. |
| `NAME.gpkg` | Written under **Export**: the four layers of AS4 Synthesis, with its field names, in 3D; with QGIS styles for the colours of lines and polygons, if any were chosen. |
| `NAME.dxf` | Written under **Export**: the plan as AS4IMPORT draws it (R12, 3D): its layer names (also your own, see Layers), the layer colours, 3D polylines, the symbols as blocks, the labels and the feature numbers; points entered by hand on the layer `as4_manual`. For the full AS4CAD drawing with attributes and Xdata, use the point list with AS4IMPORT. |
| `NAME_shp/` | Written under **Export**: the same four layers as Shapefiles (`polygons`, `polylines`, `pointdata`, `vertices`; PointZ, PolyLineZ, PolygonZ; UTF-8). The `.prj` is fetched once from epsg.io and then kept; without internet the files have no `.prj`. |
| `NAME.geojson` | The same objects; the property `layer` names the layer. |

The four GeoPackage layers:

- **polygons**: 03, 53, 73, 93, and the postholes (61/06) as circles with 32 vertices
- **polylines**: 00, 02, 33 (closed), 52, 72, 92
- **pointdata**: heights, samples, finds, 3D markers, fixed points, section nails, the centres of the postholes, and stations as `station_setup`
- **vertices**: the vertices of all lines and polygons

The fields are those of AS4QGIS:

- `ID`, `code`, `shptype`
- `maxH`/`minH` for the feature
- `maxHtemp`/`minHtemp` as a pseudo-date
- `originfile`, `of_epsg`
- `IDstring`, `ID_code`, `code_ID`
- `geom_ID` for lines and polygons
- in pointdata also `shptype_n`, `point_prop`, `find-nr.`, `sample-nr.`, `f_ma/s_me`, `contin-nr.`, `point-ID`, `x`, `y`, `z`
