<p align="center">
  <img src="media/as4_logo.png" alt="AS4 logo" width="160">
</p>

# AS4Field

**The excavation plan draws itself while you measure.**

AS4Field runs on a laptop beside the total station. Every point you measure appears in the plan the moment it arrives: a pit becomes a polygon, a wall gets its second face, a find lies where it was found. If something is missing or wrong, you see it while the instrument is still standing, not in the evening at your desk.

![AS4Field while recording: settings on the left, the point just measured in the middle, the plan of the trench on the right](media/as4field_main.png)

*The point just measured lies 1.77 m above everything around it. AS4Field says so at once.*

> [!WARNING]
> **This is a beta (0.13.0-beta).** It has been used with only a few Leica instruments (see [Tested with](#tested-with)), and it has bugs. Compare some points with the display of the instrument, and copy your files to a second place every evening. If something does not work, please open an [issue](https://github.com/l453rp0mm35/ArchSurv4Field/issues).

**On this page:** [A day with AS4Field](#a-day-with-as4field) · [What you need](#what-you-need) · [Start](#start) · [Try it without an instrument](#try-it-without-an-instrument) · [Your first day](#your-first-day-with-the-instrument) · [Point IDs](#point-ids-how-as4field-knows-what-to-draw) · [Your files](#your-files) · [If something does not work](#if-something-does-not-work)

Everything in detail: **[the manual](docs/MANUAL.md)**. What is new: [CHANGELOG](CHANGELOG.md).

## A day with AS4Field

### In the morning: where does the instrument stand?

Set up the total station where it suits you, aim at two or more points whose coordinates you know, and AS4Field calculates its position. You see how accurate the result is and how well each point fits before you accept it. Later, one button checks on a fixed point whether the instrument has moved.

![Station tab: four known points, the accuracy of the station, and how far each point is off in millimetres](media/as4field_station.png)

### While you measure

Choose the feature and what you are measuring (a line, a polygon, a height, a find …). The numbers count up by themselves.

- **One high tone:** the point is taken.
- **Two low tones:** it is taken, but look at the screen. A height does not fit its neighbours, a find number was used before, or the point lies outside the trench.
- **The reflector height**, and whether the instrument measures with or without a prism, is always on the screen. AS4Field reads both from the instrument.

### Something went wrong? Click it

Change the ID, code, coordinates or height of a point, move it, add a missing point to a line, or discard it. If the reflector height was wrong for the last forty points, one command corrects them all and shows the result first. Every correction can be undone.

<img src="media/popup_point.png" alt="A point clicked in the plan: all its values can be changed" width="380"> <img src="media/dialog_height.png" alt="Correcting a wrong reflector height for many points at once" width="330">

### Notes, if you like

Every feature has a sheet for what it is, how it is dated and what it cuts, with the fields you want. Nothing has to be filled in. Finds and samples are listed by themselves, and their tags can be printed.

![Table of all features: what was measured, highest and lowest point, and your notes](media/drawer_db.png)

### Everything else around the trench

- Lay older plans under the new one: DXF, Shapefile, GeoPackage, KML, earlier days, or an online map.
- Join your excavation table or database, and colour the plan by period, for example.
- Stake out points, or a whole grid that you move and turn in the plan with the mouse.
- Look at the trench in 3D.

<img src="media/grid.png" alt="A grid for staking out, being turned around one of its corners" width="405"> <img src="media/as4field_3d.png" alt="3D view of a survey day" width="405">

### In the evening

AS4Field shows which points to look at again, adds the day to the point list of the whole excavation, writes a report, and saves a backup where you want it, for example on a USB stick. The plan goes on paper to scale, to GIS and CAD as GeoPackage, Shapefile, GeoJSON or DXF, and as a point list to [AS4CAD](https://github.com/l453rp0mm35/ArchSurv4CAD) and [AS4QGIS](https://github.com/l453rp0mm35/ArchSurv4QGIS).

<img src="media/panel_day.png" alt="End of the day: what to look at, what is written, where the backup goes" width="260"> <img src="media/plan_paper.png" alt="The plan on paper, to scale" width="560">

AS4Field does not replace your CAD or GIS program. It is made for the trench; the finished drawing comes afterwards, from the same points.

## What you need

- **A laptop** with Windows, macOS or Linux, with or without a touch screen.
- **Python 3.7 or newer**, free from [python.org](https://www.python.org/downloads/). AS4Field itself is a single file.
- **A total station** that sends its measurements over Bluetooth, a cable or the network. AS4Field reads Leica GSI, Sokkia/Topcon SDR33, Nikon RAW, Carlson RW5 and plain text; so far only Leica instruments have been tried.
- **pyserial**, a small addition to Python for Bluetooth and cable. If it is missing, AS4Field shows a button that installs it.

There is no account and no licence key, and you can work without internet. AS4Field goes online only for things you ask for, such as a map in the background.

## Start

1. **Install Python.** On Windows, tick **Add python.exe to PATH** in the first window of the installer.
2. **Download AS4Field:** the green button **Code** at the top of this page, then **Download ZIP**. Unpack it.
3. **Start it:**
   - **Windows:** double-click `AS4Field.bat`.
   - **Mac:** open the program *Terminal*, type `python3` and a space, drag the file `AS4Field.py` into the Terminal window, and press Enter.
   - **Linux:** `python3 AS4Field.py`

The plan opens in a window of its own (Edge or Chrome, otherwise your browser). The small text window beside it has to stay open: closing it ends AS4Field.

## Try it without an instrument

The folder `examples` holds a small invented trench with two pits, a wall, four postholes and a few finds.

1. In the tab **Survey**, open **Instrument** and choose **Replay**. Click **Browse** and choose `example_day.gsi` in the folder `examples`.
2. Click **Start recording**. The 74 measurements arrive one after the other, as if somebody were measuring.
3. Near the end you hear two low tones: one height is wrong on purpose. Click that point in the plan (173.21), switch on **Edit** and correct it.
4. Click **Stop recording** and look around: **3D**, the tab **Features** under the plan, the tab **Export**.

The points go into a new file in `Documents/AS4Field`. The example stays as it is.

## Your first day with the instrument

**1. Make a project.** Click **No project** at the top, then **New project…**, and choose the folder of your excavation. The project remembers everything that belongs to this excavation. It also works without one.

**2. Connect the instrument.** Switch on its Bluetooth and pair it with the laptop, or plug in the cable. Then **Survey › Instrument › Find the instrument**.

**3. Decide where you press the button.** There are two ways:

| | You release on the **instrument** | You press **Measure** in AS4Field |
|---|---|---|
| Works with | every instrument that sends its measurements | Leica instruments that take commands (GeoCOM or GSI Online) |
| Set on the instrument | data output *Interface*, *GSI 16*, a mask with coordinates | data output *internal memory* |
| Point IDs come from | the instrument, or AS4Field | AS4Field |

Some instruments (Leica TS02 and TS03, for example) refuse their own station programs while the data output is set to *Interface*. With the second way, these programs keep working.

**4. Set the station.** Either on the instrument, as you always do, or in AS4Field (tab **Station**, **New station**). If you set it in AS4Field and release on the instrument, the mask also needs Hz, V and slope distance.

**5. Click Start recording** and measure a point you know. Compare its coordinates before you go on.

**6. Measure.** In the evening, **Export › End of the day**.

> [!TIP]
> **Reflector height:** enter it on the instrument, as always. AS4Field follows within a few seconds. If you type it in AS4Field instead, a Leica instrument that takes commands gets it too.

## Point IDs: how AS4Field knows what to draw

AS4Field draws by the *name* of a point. The name says which feature the point belongs to and what it is:

**`0101A03005`** is the fifth point of a polygon around feature 101.

| Part of the name | Here | What it means |
|---|---|---|
| 4 to 6 digits | `0101` | the number of the feature (stratigraphic unit) |
| a letter | `A` | its first line or polygon; a second one gets `B`. For finds the letter is the material, for postholes the diameter |
| 2 digits | `03` | what to draw, here a polygon |
| 3 to 6 digits | `005` | the running number |

The most common ones: `01` height · `02` line · `03` polygon · `51` sample · `61` posthole · `71` find · `81` marker for photographs · `91` fixed point · `93` edge of the trench. All of them, with all letters, are in the [ArchSurv code guide](https://github.com/l453rp0mm35/ArchSurv4CAD#archsurv-code-guide).

You do not have to type such names. Points with other names are recorded and shown too, but AS4CAD does not draw them.

## Your files

Everything is in ordinary files in the folder you choose. `NAME` is the name of your survey file or project.

| File | What is in it |
|---|---|
| `NAME.gsi` | **The survey file, the original.** Every measurement is written here as soon as it arrives. (`.sdr`, `.raw`, `.rw5` or `.txt`, if your instrument writes one of these.) |
| `NAME_as4.csv` | The point list for AS4CAD and AS4QGIS. AS4Field writes it again after every change. |
| `NAME_stations.csv` | Every station, every check, every point staked out. |
| `NAME_features.sqlite` | Your notes on features and finds. |
| `NAME.as4project` | The settings of the excavation. |
| `NAME.gpkg`, `.dxf`, `_shp`, `.geojson`, `_report.txt` | What you export. |
| `NAME_date_time.zip` | A backup of the project folder. |

Plan, point list and exports can be made again from the survey file at any time.

## If something does not work

**No measurement arrives.** Look at the tab **Raw data** under the plan: it shows every line the instrument sends. If nothing appears there, check that Bluetooth is on, that the data output is set to *Interface*, and that no other program uses the connection. **Find the instrument** tries all ports.

**Measure gets no answer.** Open the measuring screen on the instrument. **Test connection** (tab **Station**, **New station › Instrument height, connection**) tells you whether the instrument takes commands at all. If it does not, release the measurements on the instrument.

**AS4Field says that pyserial is missing.** Click **Install pyserial** in **Survey › Instrument**. This needs the internet once.

**The points arrive without coordinates.** The instrument sends only angles and distance. Choose an output mask with east, north and height on the instrument, or set the station in AS4Field.

**All heights are off by the same amount.** The reflector height was wrong. Click the first wrong point, then **⋯ › Reflector height…**.

**I closed the window.** Nothing is lost, AS4Field keeps recording. Start it again, and the window comes back. Only the button at the top right, or closing the small text window, ends it.

**Windows warns about an unknown file.** Click **More info**, then **Run anyway** (or **Run**).

**Windows does not find Python.** Run the Python installer again and tick **Add python.exe to PATH**.

**I changed the wrong thing.** The arrow in the toolbar (or Ctrl + Z) takes corrections back until you close AS4Field.

## The window, tab by tab

A closed group says what is set, a click opens it, and **?** explains it. Rarely needed commands are behind **⋯**.

<table>
<tr>
<td valign="top" width="33%"><b>Survey:</b> the file you measure into, the instrument, sounds, warnings<br><br><img src="media/panel_survey.png" alt="Survey tab" width="250"></td>
<td valign="top" width="33%"><b>Station:</b> where the instrument stands, checks, fixed points, staking out<br><br><img src="media/panel_station.png" alt="Station tab" width="250"></td>
<td valign="top" width="33%"><b>Layers:</b> one per feature. Hide, zoom, colour, delete<br><br><img src="media/panel_layers.png" alt="Layers tab" width="250"></td>
</tr>
<tr>
<td valign="top" width="33%"><b>Map &amp; data:</b> plans under yours, coordinate system, map, database<br><br><img src="media/panel_data.png" alt="Map and data tab" width="250"></td>
<td valign="top" width="33%"><b>Export:</b> end of the day, files for CAD and GIS, paper<br><br><img src="media/panel_export.png" alt="Export tab" width="250"></td>
<td valign="top" width="33%"><b>Staking out:</b> where the prism has to go, seen from the instrument<br><br><img src="media/card_stake.png" alt="Staking out: how far the prism is off" width="250"></td>
</tr>
</table>

## Tested with

| Instrument | Connection | What was tried |
|---|---|---|
| Leica TS02, TS03 (FlexLine) | Bluetooth; TS03 also USB cable | Measurements released on the instrument (data output *Interface*). Measuring from AS4Field over GeoCOM, with IDs and codes from AS4Field |
| Leica TCR1203 | Bluetooth | Connects, but the data arrived without coordinates: **not usable** |
| Leica TS06 | recorded GSI16 files | Replayed and compared with AS4CAD and AS4RAW |

**Not tried with a real instrument:** everything that is new since 0.9.4, the station from real known points, setting the station on the instrument, other makes than Leica, a Mac with an instrument. These parts were tested with recorded data and a simulated instrument.

## The ArchSurv universe

All ArchSurv tools read the same point IDs and come to the same result.

| Tool | What it does |
|---|---|
| **[AS4QGIS](https://github.com/l453rp0mm35/ArchSurv4QGIS)** · [archsurv4qgis.com](https://www.archsurv4qgis.com/home) | The original: QGIS models that turn points into lines, polygons and symbols (*Synthesis*) and give lines and polygons from other sources the same attributes (*Psyche*) |
| **[AS4CAD](https://github.com/l453rp0mm35/ArchSurv4CAD)** | The same in AutoCAD and BricsCAD |
| **[AS4RAW](https://github.com/l453rp0mm35/AS4RAW)** | Turns raw files of total stations and GNSS receivers into ArchSurv point lists |
| **AS4Field** | This one: the plan in the field |

## About

AS4Field is one Python file that needs only the standard library (and pyserial for Bluetooth and cable). It contains the core of AS4RAW 1.1.1 unchanged, so it reads every format exactly as AS4RAW does. The database connections come from [HMA – Harris Matrix Adapter](https://github.com/l453rp0mm35/HMA_Harris-Matrix-Adapter).

The code was written by Claude (Anthropic) through iterative, requirement-by-requirement dialogue with the author, an archaeologist and the domain expert behind every design decision. Disclosed here in the interest of methodological transparency.

## License

MIT, see [`LICENSE`](LICENSE).
