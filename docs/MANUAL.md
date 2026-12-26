# AS4Field manual

The full description of AS4Field 0.13.0-beta. If you are new here, start with the [README](../README.md): what AS4Field is for, the first steps, a try without an instrument, and the instruments that were tried.

**Contents:** [Install and start](#install-and-start) · [The window](#the-window) · [Projects](#projects) · [Survey](#survey) (file, instrument, measuring, warnings, codes) · [Station](#station) (free station, reflector height, fixed points, check, staking out) · [Correcting and editing](#correcting-and-editing) · [Layers](#layers) · [Symbols and labels](#symbols-and-labels) · [Features, finds and samples](#features-finds-and-samples) · [Database](#database) · [Plans, data and map](#plans-data-and-map) · [Ruler](#ruler) · [3D view](#3d-view-do-the-data-have-heights) · [Master file](#master-file) · [End of the day](#end-of-the-day) · [On paper](#on-paper) · [Files](#files) · [Keyboard](#keyboard)

## Install and start

You need **Python 3.7 or newer**, and for Bluetooth or a cable also **pyserial**. Nothing else.

- **Windows:** double-click `AS4Field.bat`, or `AS4Field.py` itself.
- **Mac:** open the program *Terminal*, type `python3` and a space, drag the file `AS4Field.py` into the Terminal window, and press Enter. (Double-clicking the `.py` file usually opens an editor instead.)

  If you prefer a double-click: files downloaded from GitHub lose the permission to run. Type `chmod +x` and a space in Terminal, drag `AS4Field.command` into the window and press Enter. After that, a double-click on `AS4Field.command` starts AS4Field. The first time macOS may refuse: right-click the file, choose **Open**, then **Open** again.
- **Linux:** `python3 AS4Field.py`. The file dialogs need the package `python3-tk` (its name on Debian and Ubuntu). For Bluetooth or a cable your user usually has to be in the group that may use serial ports, often `dialout`.

AS4Field opens in a window of its own (Edge or Chrome), otherwise in your default browser. It is a local page that only this computer can open. Beside it there is a small text window. Keep it open while you work: closing it ends AS4Field. If you close only the plan, AS4Field goes on recording; start it again, and the window comes back. The button at the top right ends AS4Field.

Settings, loaded files and the view are remembered. They are kept in the file `settings.json`:

| | Folder |
|---|---|
| Windows | `%APPDATA%\AS4Field` |
| Mac | `~/Library/Application Support/AS4Field` |
| Linux | `~/.config/as4field` |

**pyserial.** If it is missing, **Survey › Instrument** says so, and **Install pyserial** installs it; this needs the internet once. By hand: `python -m pip install pyserial`. If AS4Field says that it is missing although you installed it, the computer has more than one Python and it went into another one. The button installs it into the one that runs AS4Field, and **Check again** looks for it without a restart.

## The window

![The window: panel, plan with the last-measurement card, toolbar](../media/as4field_main.png)

- **The panel** on the left has five tabs. Each holds a few groups: click the heading to open or close one. A closed group says what is set, for example the instrument or the coordinate system. AS4Field remembers which groups are open. **?** in the heading of an open group explains it.
- **The last-measurement card** in the plan shows the point just measured (**More** / **Less** for its code, layer and coordinates). While recording it also has the next point, **Measure**, the station in use and the reflector height.
- **The toolbar** on the right of the plan: zoom in, zoom out, whole survey – edit, ruler, undo – 3D, table, and **what the plan shows** (feature numbers, names of lines and polygons, point labels, vertices, grid, information on hover, follow the last measurement).
- **Under the plan** are the tables: **Measurements**, **Features**, **Finds** (in a project, or as soon as there are any), **Messages** and **Raw data**.
- **Click a point, line or polygon** in the plan, or a row in a table, for its values and for what can be done with it. The most used commands are buttons, the others are behind **⋯**.
- **?** at the top lists all buttons and keys.

On a touch screen, buttons and fields are larger. In a low or narrow window the card and the toolbar take less room; **Measure** always stays in sight.

## Projects

A project keeps everything that belongs to one excavation in one small file, `NAME.as4project`, in the folder of the excavation:

- the survey file last opened, the folder for new ones and the master file
- coordinate system, map, background data
- layer names, colours, symbols, the joined database
- fixed points, points and grids to stake out, the next point, how numbers are checked, limit of the excavation
- the fields of the feature sheet, what is done at the end of the day and where the backup goes

The button with the folder in the top bar creates, opens and closes projects and lists the last ones. A new project starts with the settings as they are, or empty. Changes are saved by themselves.

Paths inside the project folder are stored relative to it: the folder can be renamed, moved or copied to another computer, and everything in it is found again. Data outside the folder keep their full path. If a project is open on two computers at the same time and both change it, the second version is kept beside the first under another name, with a message.

Not in the project file, because they belong to the computer: the instruments, the station in use, the theme, and passwords (these are remembered per project on the computer).

**Open a backup (ZIP)…** in the same dialog unpacks a backup (see [End of the day](#end-of-the-day)) into a new folder with its name and opens it as a project of its own. The present project stays as it is.

A project is not needed: without one AS4Field works as before and remembers its settings on the computer. Projects can be changed only while nothing is being recorded.

## Survey

<img src="../media/panel_survey.png" alt="Survey tab: closed groups say what is set" width="300"> <img src="../media/panel_instrument.png" alt="Survey tab with the group Instrument open" width="300">

### The survey file

- **New…** makes a new file: choose a folder and a name. `AS4_{date}` gives you one file per day. It gets the extension of the instrument's format (`.gsi`, `.sdr`, `.raw`, `.rw5`, `.txt`).
- **Open…** loads an existing one: a job file from the instrument in one of these formats, or an ArchSurv point list.
- **Folder** shows the file on your computer. **✕** closes it; nothing is deleted.
- **Start recording** without a file makes a new one.

### The instrument

1. Choose **Bluetooth / cable** and the port. **Find the instrument** looks for it by itself (see below).
2. Choose the **data format** the instrument sends. For text, also the column order: point, east, north, height, code, or with north first.
3. Set the instrument itself. A Leica FlexLine (TS06, for example) needs:
   - data output: *Interface*
   - *GSI 16*
   - an output mask with coordinates (E, N, H). For a station set in AS4Field also Hz, V and slope distance
   - Bluetooth active

   To measure with the button in AS4Field, leave the data output on *internal memory* (see [Who presses the button](#who-presses-the-button)).
4. **Start recording** (the button is in the Survey and the Station tab).

**Baud rate, coordinates, codes** opens the rest: the baud rate, what the instrument sends (coordinates, or angles and distance), code lines (41), station rows, and **Watch the reflector height**. The options for GSI appear only for GSI.

**Find the instrument** asks every port for the current point number (GSI Online command `GET/I/WI11`; nothing is measured), at the chosen baud rate and, for cable ports, at the other usual rates. If no instrument answers, it listens on all ports and asks you to trigger a measurement on the instrument. Port and baud rate are then set. Bluetooth ports are marked in the list. Opening one connects to the instrument, so a Bluetooth port that cannot be opened usually means that the instrument is off, its Bluetooth is not active, or it is out of reach.

**Bluetooth on a Mac:** after pairing, macOS lists each port twice, as `/dev/tty.NAME` and `/dev/cu.NAME`. AS4Field shows and uses only `/dev/cu.NAME`; that is the right one for a connection the computer opens.

**Only angles and distance?** If the instrument sends no coordinates, AS4Field says so at the first such measurement: choose an output mask with coordinates on the instrument, set a station in AS4Field, or choose **Type the station…** and enter its coordinates.

**Instruments that wait for a reply.** Some instruments (for example a Leica TPS1200 whose GSI output uses the protocol "RS232 GSI") wait for an answer after every line and stop with "no response from the external device". Switch on **Answer every line** (**Baud rate, coordinates, codes**): AS4Field then answers each line with `?`.

**Replay** sends the measurements of a file as if they were being measured now, so you can try everything without an instrument. `examples/example_day.gsi` is made for it.

**Saved instruments.** **Save under a name…** keeps connection, format, output and code lines under a name. The list **Saved instrument** at the top of the group switches between them, and later changes are kept under the name that is chosen. They are kept on this computer only, in the file `settings.json`; the dialog shows where that is. For another computer, **⋯ › Copy to a file…** writes the chosen instrument into a small file (`.as4instrument`), and **⋯ › Take from a file…** reads it there. The port usually has a different name on another computer, so check it.

### Who presses the button

| | You release on the **instrument** | You press **Measure** in AS4Field |
|---|---|---|
| Works with | every instrument that sends its measurements | Leica instruments that take commands (GSI Online or GeoCOM), over Bluetooth or cable |
| Data output on the instrument | *Interface* | *internal memory* |
| Point ID | the one of the instrument, or the one set in AS4Field (**IDs from**) | the one set in AS4Field |
| Station | set on the instrument, or in AS4Field (then the output mask needs Hz, V and slope distance) | set on the instrument, or in AS4Field |

Some instruments (for example the Leica TS02 and TS03) refuse their own station programs while the data output is set to *Interface*. With the data output on *internal memory* these programs keep working, and AS4Field asks the instrument for each measurement.

AS4Field first tries GSI Online commands (`GET/M/WI21/WI22/WI31`), then GeoCOM (`%R1Q,…`), and keeps the one the instrument answers. **Test connection** (Station tab, **New station › Instrument height, connection**) checks this without measuring and shows the angles the instrument reads. If the instrument answers neither, check on it: the same baud rate, parity and line end as in AS4Field, GeoCOM mode on if its communication settings have it, and the measuring screen open.

The tab **Raw data** under the plan shows every line as it arrived, and every command and answer (`->` sent, `<-` received).

![Raw data: commands sent to the instrument (->) and its answers (<-)](../media/drawer_raw.png)

### The next point

<img src="../media/card_last.png" alt="Last measurement card with the next point, Measure, the station in use and the reflector height" width="360">

The card shows the last point: its ID with feature, container letter, type and number in different colours, a warning if something looks wrong, and with **More** its type, code, layer and coordinates. While recording Leica GSI, the next point is below:

- Feature number, letter, type and running number make its ID; ↺ takes them from the last measurement.
- The running number goes up by one with every point. After another feature, letter or type is chosen, AS4Field suggests the number that follows: for finds and samples the next free one, otherwise the one after the last point of the same name in the survey file, or 1.
- **+ Feature** takes the next free feature number: the highest one in the survey file, the other days, the feature sheet and the joined database, plus one. Single numbers far beyond the others do not count.
- **+ Line** takes the next free letter for another line or polygon of the feature.
- Beside them are the types you use most (**While measuring › Shape types on them**), and ✎ opens the feature sheet.
- **Code** is written with every measurement that arrives without one, until you change or clear it.
- **Measure** lets the instrument measure. The point gets this ID and code.
- **IDs from: Total station / AS4Field** decides which ID a measurement released on the instrument gets.

If the IDs come from the instrument and it takes no commands, only the ID that would follow is shown.

### Sounds and a key that measures

**Sounds.** One high tone: the point is taken. Two low tones: it is taken, but look at it (a warning). One long low tone: it failed, or the connection is lost. **Listen** plays them.

**Key that measures.** Click the field and press a key, then **Use this key**. Only from then on does it measure, and only while you are not typing somewhere. A Bluetooth button or a foot pedal that sends a key works too. **✕** removes it.

### Warnings

A point that looks wrong gets a warning in the last-measurement card, with **Discard** beside it. Nothing is changed by itself. AS4Field warns if

- its height differs from the three nearest points (within 3 m) by more than 1.5 m
- the step from the point before in the same line is longer than 5 m (section nails and the edge of the trench are left out)
- it lies outside the limit of the excavation by more than 1 m
- there is a gap in the numbering of a line
- a find or sample number was used before
- it was measured without a prism although there is a reflector height

The values can be changed under **Warnings**; 0 switches a warning off.

**The limit of the excavation.** Click **Draw the limit**, then the corners in the plan; they snap to points. The bar at the bottom counts them. **Undo point** takes the last corner back, **Cancel** leaves everything as it was, and **Done**, a double-click or Enter closes the limit. You can also take a measured polygon: click it, then **⋯ › Limit of the excavation**.

**Numbers of finds and samples.** A find (71) or sample (51) whose number was used before gets a mark in the card and in the table, with the point and the file that has it. **Used once in the whole excavation** compares the numbers in the open survey file, in the point lists (`*_as4.csv`) in the folder of the project and in the master file. **Used once per feature** compares only within the same feature. **Not checked** switches it off. Nothing is renamed by itself. Lines and polygons are never checked: a wall may be measured in many pieces, over several days, under one feature number.

### Codes from the instrument

A code reaches AS4Field in two ways: as word 71 in the measurement line (if the instrument's output mask has it), or as a code line (word 41) before or after the measurement, as Leica instruments record codes chosen from a code list (**Code record: before / after measurement** in the instrument's settings; set **Code lines** in AS4Field to match). The **Raw data** tab shows exactly what arrived.

If code lines arrive (lines starting with `*41` in Raw data), choose **apply until the next code line** when the instrument keeps the code (Code: Permanent), **belong to the next measurement** when it clears it after each measurement.

If the instrument keeps the codes only in its job, export the job afterwards (for example as GSI) and use **Codes from an instrument file…** (**Instrument › Baud rate, coordinates, codes**): every measurement without a code takes the code of the same point ID from that file, as one step that Undo takes back.

If the instrument sends no code, type it in the **Code** field under **Next point** in the last-measurement card: every measurement that arrives without a code gets it, written as word 71 into the survey file. It stays until you change or clear it.

## Station

<img src="../media/panel_station.png" alt="Station tab: known points, accuracy and residuals" width="300"> <img src="../media/panel_check.png" alt="Station in use with a check, and the list of fixed points" width="300">

If you set the station on the instrument as usual, you need nothing here except perhaps the check. **New station** calculates a free station in AS4Field: the instrument stands anywhere, and its position comes from measurements to points whose coordinates are known.

### New station

1. **Choose the known points**, at least two; three or more show errors. One click takes a fixed point (they are listed as buttons, of many the nearest ones). **+ in the plan…** and a click takes any point, with its height if it has one. **+ typed in…** takes a name or coordinates. The chosen points are orange in the plan, with their names.
2. **Aim at each one and press its Measure.** If the instrument takes no commands from the computer, AS4Field waits for the measurement you release on it (output mask with Hz, V and slope distance). These measurements only serve the station and are not written into the survey file.
3. **Look at the result.** AS4Field shows, unrounded:
   - the accuracy of position, height and direction (standard deviations, as on the instrument)
   - how far each point is off, in millimetres (known minus measured): east, north, distance, height. Large ones are red, and drawn as a line from the point in the plan
   - a warning if the distances do not fit the coordinates

   Untick a point to leave it out, or measure it **Again**.
4. **Set station** writes a station record with the name you give into the survey file. From then on **every** measurement is computed from this station:
   - points measured with **Measure**
   - points released on the instrument too, from their Hz, V and slope distance, whatever station the instrument itself still has. A measurement that brings only coordinates is not taken, with a message, so that no point lands at the old station.

The known points stay in the list for the next station, without their readings.

Good to know:

- A name from the list of fixed points or of a point of the survey fills in its coordinates. The list comes first; of several measurements with the same name the first one counts. **✎** shows and changes the coordinates.
- Picking in the plan works in 2D and 3D, with the mouse or a finger, also while editing or the ruler is on. Esc or **Cancel** ends it.
- A point without a height does not count for the height of the station. If no point has one, type the height of the station.
- AS4Field computes position and direction by least squares (rotation and shift, no scale) and the height as the mean. **Coordinates and details** shows the coordinates of the station, the standard deviation of the position, the redundancy, the orientation, and the scale a free fit would have needed (shown only, not applied).
- **Instrument height** (under **Instrument height, connection**) is needed only when the instrument stands over a marked point whose height you want. Left empty, the height of the station is that of the instrument's axis, and the measured points come out the same.

**Set it on the instrument too** (**Instrument height, connection**; on by default, for instruments that answer GeoCOM): position, instrument height, direction and reflector height also go to the instrument. Its display and whatever it records itself then agree with AS4Field. The direction is set for where the telescope points at that moment, so do not touch the instrument meanwhile. AS4Field reads the angles before and after; if the instrument was turned, the station is refused and the known points have to be measured again. If the instrument refuses the station or a part of it, the station is set in AS4Field all the same, with a message. Afterwards, check it on a fixed point.

The last-measurement card always names the station in use. When recording starts with a station from an earlier start of AS4Field or from another survey file, AS4Field asks if the instrument is still there: keep it or forget it.

All points are written with the oriented angles, distance and reflector height. Do not orient the instrument again while the station is in use. To go back to the station of the instrument, switch off **Use for all measurements** or choose **Forget this station** (both under **Station in use › Tolerance, use, forget**).

### Reflector height

**Enter it on the instrument, as always.** That height counts, and AS4Field follows it. The line at the bottom of the last-measurement card (and in **New station**) always shows which height is in use, whether the instrument measures with or without a prism, and where the height comes from:

| The line says | It means |
|---|---|
| *from the instrument* | read from the instrument, or sent with the last measurement (GSI word 87) |
| *typed here* | typed in AS4Field; the instrument has not told its own |
| *as last time, not confirmed* | left over from the last recording. The first height the instrument sends replaces it |
| *no prism!* | the instrument measures without a prism, but the reflector height is not 0. All heights would come out too low |

- An instrument that takes commands is asked every few seconds and before each **Measure**. **Survey › Instrument › Baud rate, coordinates, codes › Watch the reflector height** switches the asking in between off. (Over GSI Online only the height can be asked for; prism or no prism then comes with each measurement, GSI word 51.)
- When the height changes on the instrument, a message shows the new and the old one.
- **Click the line** to type a height. An instrument that answers GeoCOM gets it set at once. For others it is used for the points measured with **Measure**, until the instrument sends its own.
- **Ask the instrument** appears there as long as it has not told its height in this recording.
- If the instrument does not answer although it did before, **Measure** stops with a message instead of using a height that may be wrong.
- A point measured without a prism (word 51 with the constant +34 mm; Leica's reflective tape has the same) although there is a reflector height gets a warning.

Heights that were measured with a wrong reflector height can be corrected afterwards, see [Wrong reflector height](#wrong-reflector-height).

### Fixed points

The Station tab keeps a list of the known points of the excavation. Its coordinates count for stations and checks, not those of later measurements of the same point. Points get into the list in four ways:

- **Pick in plan**, then click a measured point, a vertex or a corner of a background plan
- click a point in the plan and choose **⋯ › Fixed point…**
- **Type in**: name, east, north, height (optional) and a note
- **⋯ › From a file…**: a table with name, east, north and height (`;`, `,`, tab or spaces; a heading that names north first is recognised), or any instrument file. A preview shows the first points, warns if they are far away from the survey, can swap east and north, and asks what to do with names that are in the list already.

Fixed points are drawn as a triangle with a dot. Click a point of the list to go to it, change, stake out or remove it. **⋯ › Save as CSV** writes the list next to the survey file.

### Check

**Check on a fixed point** (**Station in use**) measures a fixed point again and compares it with the list. You need not say which one: AS4Field takes the nearest within 0.5 m. Without a list, the known points of the station are used. The result shows the difference in position and height, green within the tolerance (10 mm, can be changed under **Tolerance, use, forget**), otherwise with the number of points measured since the last good check. The last-measurement card shows the last check beside the name of the station. It also works with the instrument's own station, and with the key of an instrument that takes no commands. The checked point is not written into the survey file.

### Staking out

<img src="../media/card_stake.png" alt="Staking out: where the prism has to go" width="330">

Staking out needs a station set in AS4Field. The points come from the plan (**Pick in plan**, or **⋯ › Stake out** after a click on a point), or from a grid.

Click a point of the list. The last-measurement card then shows the horizontal angle the instrument has to read and the distance. After **Measure** (or a measurement released on the instrument) it shows where the prism has to go, seen from the instrument: left or right, towards or away, up or down. The tone gets higher the closer you are, and three high tones mean within the tolerance of the check. **Marked** notes the point with its difference in the list and in the station log and goes to the next one; **End** goes back to measuring.

While staking out, nothing goes into the survey file, not even measurements released on the instrument.

**A grid.** Click **Grid…**: it appears in the plan, and the bar at the bottom has its values.

![A grid in the plan: drag it, turn it at the dot, or type its values](../media/grid.png)

- **Drag** the grid to move it. The nearest corner snaps to points of the survey and of plans.
- **Turn** it at the dot **●**. It turns around the point **⊕**; click any point in the plan to put **⊕** there. The direction snaps to whole gon and to points (hold Alt to turn freely).
- **Type** name, number and spacing of columns and rows, direction in gon, and the coordinates of the first corner.
- **Done** puts its points into the list: `G1-1`, `G1-2` … To change it later, click **Move, turn…** at the grid in the list, or one of its points in the plan. If some of its points were marked already, AS4Field asks first. **Remove…** takes the whole grid away.

### Station log

`NAME_stations.csv` next to the survey file gets a line for every station, for each of its known points, for every check and every point staked out: coordinates, differences in millimetres (known minus measured), reflector and instrument height, accuracies. For a check and a point staked out, E, N and H are the measured ones. It opens in any spreadsheet.

## Correcting and editing

### Click a point

<img src="../media/popup_point.png" alt="A point clicked in the plan, with the switch Edit on: every value can be changed" width="380">

Click a point in the plan (in 2D or 3D) or a row in the table **Measurements**. The same window opens, and the table goes to its row. Switch on **Edit** to change the values: point ID, east, north, height and code. **Save** or Enter writes them into the survey file, as one step that **Undo** takes back. AS4Field remembers whether **Edit** was on.

| Format | Point ID | Code | Coordinates |
|---|---|---|---|
| GSI | word 11 | word 71, added if there is none | words 81, 82, 83, marked as entered by hand |
| SDR33 | the point field of the record | the code field of the record | not changed |
| Nikon RAW, RW5 | the point field of the line | the code field of the line | not changed |
| point lists, text files | their column | their column | their columns |

A point whose coordinates are computed from its angles (**The instrument sends: Angles + distance**) cannot be moved.

- **Feature sheet** opens the notes on its feature.
- **Discard** removes the measurement. In GSI, a code line that belongs only to it goes with it. A station cannot be discarded, because the measurements after it depend on it.
- **⋯** has **Copy coordinates**, **Reflector height…**, **Stake out** and **Fixed point…** (puts it into the list of fixed points).

Plan and point list are rebuilt at once. If a correction changes the numbering, lines and polygons are split exactly as AS4IMPORT would split them. **Undo** (the arrow in the toolbar, or Ctrl + Z) takes corrections back for as long as AS4Field is open; measurements that arrived after a correction are kept.

### Click a line or polygon

Click a line, or anywhere inside a polygon. The window shows its name (feature, letter, type), code, number of points, highest and lowest point (**Max H**, **Min H**), length or perimeter, area, and the fields of its feature. With **Edit** on, name and code can be changed: all its points get them in the survey file, as one step; their numbers stay. **Delete…** removes it with all its measurements, after a confirmation. **⋯** zooms to it, selects its layer, copies its name, or makes a polygon the limit of the excavation.

The key **I** (or **Information on hover** in the menu at the end of the toolbar) shows the same information while the mouse is over something, without a click.

### Edit mode: move and add points

Switch it on with the pencil in the toolbar or the key **E**. It works in the plan and in the 3D view.

- **Move a point:** drag it. Lines and polygons follow. It keeps its height, unless it **snaps** to another point or along a line; then it takes the height there. The bar at the bottom shows what it snaps to. Hold **Alt** to move without snapping. Esc while dragging puts it back.
- **Add a point to a line or polygon:** move the mouse along the line. A **+** shows where the new point would be; click to add it there, or press and drag it to where it belongs. Its window opens, so you can type its exact height (first it has the height between its two neighbours).

  <img src="../media/edit_line.png" alt="Edit mode: a new point is offered where the mouse is on the line" width="360">

  The points after it move up by one number, if the numbers have no gap; the message says so. In GSI files the new line goes right after the point before, marked as entered by hand. It also works in point lists and text files.
- **Type values:** in edit mode, double-click a value in the table **Measurements** (Enter saves, Esc cancels, Tab goes to the next one).
- When layers are selected, only their points can be picked up.
- In 3D a point moves at its own height.

Points entered or moved by hand have a yellow circle in the plan, are marked "hand" in the table, and go to the layer `as4_manual` in the DXF.

### Wrong reflector height

<img src="../media/dialog_height.png" alt="Correcting the reflector height for many measurements, with a preview" width="330">

The prism was put on 70 cm higher, and nobody changed the entry on the instrument? Click the first wrong point, **⋯ › Reflector height…**, and choose from which measurement on: this and all later ones, up to the next station, a number of measurements, or only this one. Give the height that was used (filled in from the survey file) and the right one. A preview shows how many heights change and by how much. Measurements in between with another reflector height are left as they are.

It is one step for **Undo**. In GSI files the height (word 83) and the reflector height (word 87) are changed, in point lists and text files the height. SDR33, Nikon and RW5 files are not changed.

## Layers

<img src="../media/panel_layers.png" alt="Layers tab: one layer per feature, coloured by a column of the database" width="300">

The **Layers** tab lists the layers that have been measured. They are named as AS4IMPORT names them: by default the feature number, and point layers such as `1459_find` or `as4_fixed-points`. The layer field, template and point-layer modes (A to E, and T with a template of its own per kind of point, as in AS4CAD 1.3.9) come from the AS4CAD settings, the same as the symbols. For each layer the list shows what it holds (polygons, lines, heights, finds …). Hover its line to see the height range as well.

- **Click** a layer to select it. In the plan and in the 3D view everything else is dimmed. **Ctrl-click** (Cmd on a Mac) adds or removes one layer, **Shift-click** selects all layers between the last one clicked and this one (with Ctrl as well: adds them). The H key, or **⋯ › Clear the selection**, ends it.
- The bar above the list works on the selected layers: **Hide** or **Show**, **Only** (hides all others), **Zoom**, and behind **⋯** **Delete…** with all their measurements, after a confirmation (Undo brings them back). With nothing selected it says how many layers there are, or how many are hidden, with **Show all**.
- **Double-click** zooms to a layer.
- The **eye** hides a layer in the plan and in 3D, with the vertices of its lines. The eye of a selected layer switches all selected ones. Hidden layers are remembered for each survey file.
- The **colour square** of a layer with lines or polygons chooses their colour; right-click it to go back to the colour of its kind. Points keep their symbols.
- **▸** lists its lines and polygons. Click one to zoom to it; Ctrl/Cmd-click and Shift-click select several, which can then be zoomed to or deleted (after a confirmation).
- **Filter** finds layers by name, geom_ID or code. **Recent** sorts by the last measurement; while recording, a dot marks the layer being measured.

**Layer names** (group below the list) can be set here instead of in the AS4CAD settings: ID, IDstring, ID_code, code_ID, IDnumcode, codeIDnum, or a **template** written as in AS4CAD: the parts are separated by the first of `_ - . / space | : ;`, and each part is `ID` (193), `IDstr` (0193), `Code`, `*text*` (fixed text) or `[column]`, a field of the feature sheet or a column of the joined database. For example `*202616*_ID_Code_*RZ*` gives `202616_193_VF_RZ`, and `*202616*_ID_[Datierung]` gives `202616_193_MA`. The names are used in the plan, in the list and in the DXF.

**Colours** of lines and polygons are chosen per layer (the colour square in the list), or by a column of the feature sheet or the database (group **Colours**): choose the column (the list filters while you type). If the column holds colour values (`#rrggbb`, `r,g,b`, `rgb(r,g,b)` …), they are used as they are. Otherwise each value gets a colour of its own: **Colours for all values** fills them in, **Take** copies them from a column with colour values, and each can be changed. A colour chosen for a layer wins. The colours go into the DXF as layer colours (the nearest of the 255 DXF colours) and into the GeoPackage as QGIS styles of `polygons` and `polylines`, used when the layers are opened in QGIS. Shapefiles carry no colours. The 3D view colours by height.

## Symbols and labels

The plan draws the AS4CAD symbols:

- fixed point, station, sample, find and 3D marker, with their shape, centre mark and colours
- the height triangle
- the section nail
- the green vertex circles

Lines take the AS4CAD colours and lineweights for features, samples, finds, trenches and sections. They come from AS4CAD's defaults or from its settings file:

- **Layers › Symbols › Settings file…** chooses an `as4cad_settings.dat`.
- Without one, the global `~/.as4cad_settings.dat` is used if it exists.

Symbols keep a minimum size on screen. **Symbols › Zoom and size per symbol** sets, for each kind of symbol, how wide the view may be for it to be drawn, and its size. By default heights and 3D markers appear only when you zoom in close (a view up to 40 m wide), finds, samples and section nails up to 150 m, and fixed points and stations always. The same holds in 3D, by the distance of each symbol. **Field** switches to the simpler field colours.

Labels, in the menu at the end of the toolbar (V):

<img src="../media/menu_view.png" alt="Menu: what the plan shows" width="260">

- **Vertices** are drawn softer than in CAD and at their real size; they fade out when you zoom out, so they do not cover the plan.
- **Feature numbers:** as AS4IMPORT writes them, once per layer, at the first height or line point. On by default.
- **Names of lines and polygons** (geom_ID): off by default.
- **Point labels:** heights, find and sample numbers and so on.

## Features, finds and samples

### The table of features

![The table Features: what was measured, highest and lowest point, and the fields of the feature sheet and the database](../media/drawer_db.png)

The tab **Features** under the plan has one row per feature: what was measured, its highest and lowest point, and beside it the columns of the feature sheet and of a joined database.

- **Click a row** (or go up and down with the arrow keys) to select the layers of that feature in the plan.
- **Click a shaded cell** to write into it; Tab goes to the next cell, Enter to the next row, Esc leaves it. These are the fields of the feature sheet. The columns of a database are only shown.
- Type into the field under a heading to filter by that column. Drag a heading to move the column.
- **Columns…** hides and shows columns, brings back the original order, zooms to the clicked feature, and switches **Only those of this file** off to see all features of the sheet and the database. Features that are not in the survey file are grey.

### The feature sheet

<img src="../media/dialog_sheet.png" alt="Feature sheet" width="330">

The same entries, one feature at a time: click ✎ in the table or in the last-measurement card, or **Feature sheet** after a click on a point, line or polygon. Nothing has to be filled in, and nothing in AS4Field needs it.

- **Fields…** changes, adds, removes and orders the fields, also those of finds and samples. Renamed fields keep their entries.
- Fields for relations (above, below, cuts, cut by, same as) take feature numbers. The other side is filled in by itself: 12 above 13 gives 13 below 12. A contradiction (12 later than 13 later than 12) is said when you save.
- The fields work like the columns of a joined database: in the information on hover, for colours, in **layer names** and in the **exports**. With the template `*202410*_ID_Code_[Dating]`, feature 10 with the code VF and the dating RZ gets the layer `202410_10_VF_RZ`, in the plan and in the DXF.
- If a database is joined too, its filled cells count and the sheet fills the gaps. Nothing is written into the database.

**Where it is written.** Into one SQLite file, made with the first entry: `NAME_features.sqlite` beside the project file, or, without a project, `AS4_features.sqlite` in the folder of the survey file. The name stands above the table and at the bottom of the sheet. A new project takes the entries along. The tables are called `features` and `finds`; HMA and other programs can read them.

**In exports.** For GeoPackage, Shapefiles and GeoJSON, AS4Field asks whether the columns of the features go along (see [Files](#files)).

### Finds and samples

**Finds** (tab under the plan) lists the finds and samples of all days in the project folder and the master file. Click a row to go to the point, type into the shaded cells. **Tags…** prints tags for a range of numbers on A4 (8, 14 or 24 per page). **Export › Save or print › Finds and samples** saves the list as CSV (semicolon, UTF-8) for a spreadsheet.

## Database

**Map & data › Database** joins a table to the plan by the feature number: the first run of digits in the chosen column (`1186`, `Bef. 1186` and `1186_VF` all count as 1186). Its columns then show in the table **Features**, in the information on hover and in the window of a line or polygon. They can go into layer names, colour lines and polygons, and go along into exports.

Sources (the same as in HMA):

- a file: CSV/text, Excel (.xlsx, .xls), LibreOffice Calc (.ods), dBase (.dbf), Access (.accdb, .mdb; Windows), LibreOffice Base (.odb), SQLite
- online: Airtable, PostgreSQL, MySQL/MariaDB, FileMaker (Data API), Google Sheets (shared by link)

It only reads: nothing is ever written into the database. A file is read again on start; an online source only when you press **Load**. Passwords and tokens are kept for the session; on Windows they can be remembered, encrypted for your Windows account.

## Plans, data and map

<img src="../media/panel_data.png" alt="Map & data tab: coordinate system, map, background data" width="300">

**Map & data › Plans and data › Add file…** loads:

- DXF files: layers are switched on or off one by one (**Shift-click** switches a whole range, **All on / All off** every layer), and layer colours are kept
- Shapefiles, also inside a ZIP; sub-layers come from an attribute such as `LAYER` or `LAY_TXT`
- GeoPackages
- GeoJSON, KML/KMZ and GPX files
- point lists and instrument data from earlier days

**⋯** beside a file opens its details: coordinate system, layers and their colours (the colour square; right-click it to go back), **Remove**.

DWG files cannot be read; save them as DXF in your CAD program first.

**From the web…** takes an address and shows what it offers:

- **WFS:** choose the layers. They are fetched once for the area you see, in the coordinate system of the survey, and kept as a local copy. **Refresh** fetches them again.
- **WMS:** choose the layers. The images are requested in the coordinate system of the survey while the layer is switched on.
- **File:** a DXF, ZIP, GeoJSON and so on, downloaded once. The address must lead to the data itself (it usually ends in .zip, .gpkg, .dxf …); the page of a dataset or its "Linked Data" description (JSON-LD, RDF) holds no map data.

A filter field above the list of layers finds them by name (a WFS such as the one of the City of Vienna offers several hundred). A WFS layer is fetched with at most 20 000 objects; if a layer has more, a message says so: zoom in to the area you need and use **Refresh**.

Nothing is fetched by itself. After a restart, WFS layers and files come from the local copy, and WMS layers start switched off. Background data with more than 15 000 objects also start switched off, so that the window opens quickly; switch them on under **Plans and data** when you need them.

**Click a corner** of a background plan (for example a building corner in a cadastral plan) to read its coordinates and height, copy them, keep it as a fixed point or stake it out.

**Coordinate system.** Without one, the plan works in the measured coordinates, which is fine for a local system. Enter an EPSG code to add a map (group **Online map**: OpenStreetMap, OpenTopoMap, basemap.at, or tile services of your own: **Add a tile service…** in the list takes a name and an address with {z}, {x} and {y} in any order; it then stays in the list until you choose it and **Remove** it there), to use a WMS, or to show data that is in another system. Many codes are built in; others are looked up online at epsg.io.

## Ruler

The ruler in the toolbar (or **M**) measures in the plan. Click points; they snap to measured points and to corners of plans. The bar at the bottom shows:

- the horizontal distance, with each segment labelled in the plan
- the slope distance and the height difference, if the points have heights
- the area of the closed figure

**Finish** (or a double-click, or Enter) ends the line, so you can read the result; **New** starts another one. **Undo point** (Backspace) takes the last point back, **End ruler** (Esc) closes the tool.

## 3D view: do the data have heights?

![3D view](../media/as4field_3d.png)

The **3D** button in the toolbar shows the survey and the background data in 3D. It starts with the area the plan shows, and the grid on the floor covers the same area.

- Everything that has a height is coloured by that height.
- Anything without one (no Z, or Z = 0) is drawn in magenta, on the floor.

This shows at a glance whether a DXF or Shapefile carries heights and whether the measured points sit where they should. The layer list also says, for each dataset, whether it has heights, their range, and the share of vertices that have one.

To move around (**Orbit**):

- **Drag** to turn the view.
- **Right-drag** or **Shift-drag** to move it.
- Use the **wheel** to zoom.

Measured points carry their symbols in 3D too, larger when near. Hover a line, polygon or point to see its attributes, as in the plan. **Whole survey** in the toolbar shows the whole survey.

**The panel beside the toolbar** (in small windows behind the button **3D view…**):

- **By height / As in plan:** colours by height, or the colours of the plan, including those chosen for layers or taken from the database.
- **The colour scale:** drag its two ends, or type the heights below it. Whatever is lower or higher turns grey, so small differences inside the range stand out. **Auto** goes back to the range AS4Field chose: 2 % to 98 % of all heights, the few beyond it take the colours of the ends.
- **Heights** stretches small height differences, up to 20 times.
- **Distance** sets how far things are drawn, from a quarter of the area the plan showed up to everything (right end). A double-click goes back to that area. What is not drawn cannot be clicked either. A new measurement, or a point you choose in the table, is always drawn: the area grows to it.

**Fly** (or simply press W, A, S or D in the 3D view):

- **W A S D** fly forward, left, back and right, level with the ground; **Q** climbs, **E** descends. Hold **Shift** to fly three times as fast.
- Flying starts and stops smoothly, with a little inertia.
- **Drag with the wheel pressed** (or the left button) to look around.
- The **wheel** sets the speed, from 0.05 to 100 m/s; it is shown at the bottom left. There is no zoom while flying: fly to the feature.
- **Esc** returns to orbiting.
- Click a point, line or polygon to open it, just as in the plan. Edit mode works too: the pencil button.

## Master file

A master file is one ArchSurv point list for the whole excavation. Every day keeps its own survey file and its own list. Choose or create it in the Survey tab under **Master file**; the closed group says whether the day has been transferred.

When you stop recording or quit, AS4Field asks whether to transfer the day's measurements into the master file. You can also do it any time with **Transfer**. Nothing is transferred without asking.

If you correct a day that is already in the master file, the next transfer replaces that day's block in place, so nothing is added twice. If the day's block was edited by hand in the master file, AS4Field does not overwrite it and tells you so.

Earlier ArchSurv data go into the master file the same way: open the file (an instrument file of any AS4RAW format or an ArchSurv point list), check it, and **Transfer**. To see the whole excavation while measuring, add the master file (or earlier days) as background data.

## End of the day

<img src="../media/panel_day.png" alt="Export tab: end of the day" width="300">

**Export › End of the day.** **Check the measurements** lists what to look at; click a point to go to it:

- points without an ArchSurv ID (except those in the list of fixed points)
- lines and polygons with only one point, polygons with two
- gaps in the numbering, find and sample numbers used before
- points without a code (if others have one) or without a height
- the warnings described under [Warnings](#warnings)

**Finish the day** then does what is chosen (the line above the button says what; click it to change it): transfer into the master file, GeoPackage, DXF, Shapefiles (**With the columns of the features**, if you like), a report as text (`NAME_report.txt`: measurements, features, new features, finds, stations and checks, what to look at) and the backup.

The **backup** is the whole project folder as `PROJECT_date_time.zip` in a place you choose there, for example a USB stick or a network folder. It needs a project. It is read again after writing. Photos and videos that lie in the folder are left out. AS4Field says how many files it is and how much, and which background files lie outside the project folder and are therefore not in it. Older backups are never deleted.

## On paper

**Export › Save or print › Plan on paper** shows the page over the plan: choose A4 or A3, landscape or portrait, a scale from 1:10 to 1:1000 and a title, and move the plan under the page. **Print…** opens the print window, where it can also be saved as PDF. The page has a grid with coordinates, a north arrow, a scale bar and the names of project, survey file and coordinate system. Print at 100 % (actual size); the scale bar says how long it has to be on paper.

What is visible in the plan is printed, also background data. A map from the internet can be printed only if its server allows it.

## Files

<img src="../media/panel_export.png" alt="Export tab" width="300">

| File | What |
|---|---|
| `NAME.gsi` (`.sdr`, `.raw`, `.rw5`, `.txt`) | The survey file. Measurements are written into it as they arrive, and corrections change it. |
| copy of the list | **Export › Save or print › Point list** writes the point list wherever you want it, for example into the CAD project folder. |
| `NAME_as4.csv` | The ArchSurv point list, named as AS4RAW names it. It is made again from the survey file after every change, and is the same list that AS4RAW would make from it. It is read by AS4IMPORT and by QGIS. |
| `NAME_stations.csv` | The station log: stations set in AS4Field, their known points with residuals, checks, points staked out. |
| `NAME_report.txt` | The report of the day. |
| `NAME_features.sqlite` | The feature sheet and the additions to finds and samples, made with the first entry. Without a project: `AS4_features.sqlite` in the folder of the survey file. |
| `NAME.as4instrument` | Optional: a saved instrument, to take to another computer. |
| `PROJECT_date_time.zip` | A backup of the project folder, in the place chosen under **End of the day**. |
| `NAME.as4project` | Optional: the project file, in the folder of the excavation. |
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

**The columns of the features** (feature sheet and database) can go along into GeoPackage, Shapefiles and GeoJSON. AS4Field asks at each export; at the end of the day the switch **With the columns of the features** decides. Every polygon, line and point gets the values of its feature. Empty columns, and those hidden in the table **Features**, stay out. A column that has the name of one of the fields above gets `_2` at its end. In Shapefiles, names are shortened to 10 plain letters and long texts are cut (254 bytes); the tab **Messages** says which.

## Keyboard

| Key | |
|---|---|
| + / − | zoom in / out |
| F / A | whole survey / survey and all data |
| L | layers |
| M | ruler |
| V | what the plan shows |
| 3 | 3D view |
| T / P | table / panel on or off |
| E | edit mode: move and add points (in 3D: the pencil button, as E flies down there) |
| Alt while dragging | no snapping |
| H | clear the selection of layers |
| I | information on hover on / off |
| Enter / Backspace | ruler and limit: finish / undo a point |
| Ctrl + Z | undo the last correction |
| a key of your choice | measures (**Survey › While measuring**) |
| Esc | close, cancel |
| ? | all buttons and keys |
