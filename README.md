<p align="center">
  <img src="media/as4_logo.png" alt="AS4 logo" width="160">
</p>

# AS4Field

**The ArchSurv field plan, live from the total station.**

> [!WARNING]
> **Beta (0.9.4-beta).** This is an early, rough release. It works in the field, but it has been tried with only a few instruments (see [Tested with](#tested-with)). Check every result against the instrument, keep the instrument's own job as a backup, and expect bugs. Reports are welcome as [issues](https://github.com/l453rp0mm35/ArchSurv4Field/issues).

AS4Field receives the measurements of a total station over Bluetooth, cable or the network and draws each one in the plan as it arrives, with the same rules and symbols as AS4CAD's `AS4IMPORT`. The raw data stay as the instrument sent them; point IDs and codes can be corrected and wrong measurements discarded on the spot. At the end of the day the point list goes to [AS4CAD](https://github.com/l453rp0mm35/ArchSurv4CAD) or [AS4QGIS](https://github.com/l453rp0mm35/ArchSurv4QGIS).

![AS4Field: the live plan with the last measurement and the next point ID; layers coloured by period from the excavation database](media/as4field_main.png)

## What it does

- **Live plan:** points, lines, polygons and postholes by the [ArchSurv point-ID scheme](https://github.com/l453rp0mm35/ArchSurv4CAD#archsurv-code-guide), drawn as they are measured; 2D and 3D.
- **Raw data first:** reads and writes the formats of [AS4RAW](https://github.com/l453rp0mm35/AS4RAW) (Leica GSI, Sokkia SDR33, Nikon RAW, Carlson RW5, text). Its point list is the same one AS4RAW makes.
- **Corrections in the field:** point ID, code, discard, move, add vertices – written into the survey file, with Undo.
- **Point ID and code from the laptop:** set feature, letter, shape type, running number and code in AS4Field; measurements get them.
- **Measure from the laptop and free station:** for instruments whose own station programs do not work with data output to the interface (e.g. Leica TS02/TS03). AS4Field triggers the measurement (GSI Online or GeoCOM), computes a free station from known points picked in the plan, shows its accuracy and residuals unrounded, and can set the station on the instrument.
- **Background data:** DXF, Shapefile, GeoPackage, GeoJSON, KML, GPX, earlier days, WFS/WMS, optional online map; an excavation table or database joined by feature number.
- **Export:** ArchSurv point list (CSV), GeoPackage and Shapefiles with the four AS4 Synthesis layers, DXF, GeoJSON.

![Station tab: known points picked in the plan, accuracy and residuals](media/as4field_station.png)

## The panels

| | | |
|:---:|:---:|:---:|
| <img src="media/panel_survey.png" alt="Survey tab" width="240"> | <img src="media/panel_station.png" alt="Station tab" width="240"> | <img src="media/panel_layers.png" alt="Layers tab" width="240"> |
| **Survey** – survey file, master file over several days, instrument and connection | **Station** – free station from known points, accuracy and residuals, measuring from the laptop | **Layers** – one layer per feature; show, hide, zoom, colour, delete |
| <img src="media/panel_data.png" alt="Map and data tab" width="240"> | <img src="media/panel_export.png" alt="Export tab" width="240"> | <img src="media/card_last.png" alt="Last measurement card" width="240"> |
| **Map & data** – coordinate system, optional map, background files and web data | **Export** – point list for AS4CAD, GeoPackage, Shapefiles, DXF, GeoJSON | **Last measurement** – the point just measured; ID and code of the next point; Measure |

**Under the plan:** the measurements as a table (edit cells in edit mode), messages, the raw data as received – including every command sent to the instrument – and the joined excavation database with a filter for every column.

![Raw data tab](media/drawer_raw.png)
![Database tab](media/drawer_db.png)

**In the plan:** click a measurement to see it, correct its ID or code, or discard it.

<img src="media/popup_point.png" alt="A measured point clicked in the plan" width="300">

## Start

1. Install **[Python 3.7 or newer](https://www.python.org/downloads/)**. Nothing else is needed; for Bluetooth and cable also `python -m pip install pyserial`.
2. Download this repository (**Code → Download ZIP**) and unpack it.
3. Start it:
   - **Windows:** double-click `AS4Field.bat`.
   - **Mac:** double-click `AS4Field.command` (first time: right-click → **Open**).
   - **Anywhere:** `python3 AS4Field.py`

AS4Field opens as a local page (127.0.0.1 only) in its own browser window. Keep the console window open while you work. Nothing is loaded from the internet unless you switch on a map or add web data.

The full description is in the **[manual](docs/MANUAL.md)**.

## Tested with

| Instrument | Connection | Tried |
|---|---|---|
| Leica TS02, TS03 (FlexLine) | Bluetooth; TS03 also USB cable | measurements sent by the instrument (data output Interface); measuring from AS4Field over GeoCOM, with IDs and codes set in AS4Field |
| Leica TCR1203 | Bluetooth | connects, but the data arrived without coordinates – **not usable yet** |
| Leica TS06 | recorded GSI16 files | replay and comparison with AS4CAD and AS4RAW |

**Not yet tried in the field:** the free station on real known points, setting the station on the instrument, other makes than Leica, macOS with a real instrument. Much else (file formats, exports, the station computation, GSI Online and GeoCOM) was tested only against recorded data and a simulated instrument.

![3D view of a survey day](media/as4field_3d.png)

## The ArchSurv universe

All ArchSurv tools read the same point-ID scheme and give the same result.

| Tool | What it does |
|---|---|
| **[AS4QGIS](https://github.com/l453rp0mm35/ArchSurv4QGIS)** · [archsurv4qgis.com](https://www.archsurv4qgis.com/home) | the original: QGIS models *Synthesis* (point data → classified geometry) and *Psyche* |
| **[AS4CAD](https://github.com/l453rp0mm35/ArchSurv4CAD)** | the same in AutoCAD and BricsCAD (AutoLISP) |
| **[AS4RAW](https://github.com/l453rp0mm35/AS4RAW)** | raw total-station and GNSS files → ArchSurv point lists |
| **AS4Field** | this repository: the live field plan |

## About

AS4Field is a single Python file using only the standard library (pyserial optional). The AS4RAW core is included unchanged (AS4RAW 1.1.1), so AS4Field reads every format exactly like AS4RAW. The database connectors come from [HMA – Harris Matrix Adapter](https://github.com/l453rp0mm35/HMA_Harris-Matrix-Adapter).

The code was written by Claude (Anthropic) through iterative, requirement-by-requirement dialogue with the author, an archaeologist and the domain expert behind every design decision. Disclosed here in the interest of methodological transparency.

## License

MIT – see [`LICENSE`](LICENSE).
