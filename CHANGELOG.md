# Changelog

All notable changes to AS4Field are listed here. The format follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/); versions follow [Semantic Versioning](https://semver.org/).

## [0.13.0-beta] - 2026-12-24

### Added
- **Projects:** one file in the folder of the excavation keeps its coordinate system, background data, layer names, colours, database, fixed points, master file and next point. Paths inside the folder are relative, so it can be moved or copied. Without a project everything works as before.
- **Reflector height always in sight,** with its source and whether the instrument measures with or without a prism. AS4Field reads both from the instrument every few seconds.
- **Wrong reflector height:** the heights can be corrected afterwards, for one point or a whole series, with a preview.
- **Fixed points** as a list: picked in the plan, taken from the pop-up of a point, typed or read from a file. For stations and checks its coordinates count.
- **Check on a fixed point:** measures a fixed point again and shows the difference; the last-measurement card shows the last check.
- **Station log** `NAME_stations.csv` with every station, its known points and residuals, every check and every point staked out.
- **Warnings** for a height far from its neighbours, a long step within a line, a point outside the limit of the excavation, and a point measured without a prism although there is a reflector height, with **Discard** beside them.
- **Find and sample numbers** that were used before are marked, in the whole excavation or per feature (setting). The next free number is suggested.
- **Sounds** while measuring; quick buttons for the next free feature, the next line and the types you use most; a key of your choice that measures.
- **Table of features** under the plan: what was measured, highest and lowest point, and the columns of the feature sheet and the database, to fill in directly.
- **Feature sheet** with fields of your own and relations that keep both sides. Its fields can be used in layer names, colours and the information on hover.
- **Columns of the features in exports:** GeoPackage, Shapefiles and GeoJSON take the fields of the feature sheet and the database along, if you want.
- **Finds and samples** of all days as a list with fields to fill in, tags to print, and CSV.
- **Staking out** points of the plan or a grid, with a tone that rises towards the point. A grid can be dragged, turned around any point, typed in, and changed later.
- **End of the day:** checks with a click to every point, transfer, exports, a report, and a backup of the project folder as ZIP that is read again after writing. A backup can be opened as a project of its own.
- **Plan on paper** to scale, A4 or A3, with grid, north arrow and scale bar.
- **Saved instruments:** connection and data format under a name, also as a file for another computer.
- Known points by name, and released on the instrument if it takes no commands from the computer.
- ✕ beside the survey file closes it.
- `examples/example_day.gsi`, a small invented trench to try AS4Field without an instrument.

### Changed
- **A simpler window.** The tabs hold groups that open and close with a click; a closed one says what is set. Explanations are behind **?**, rarely needed commands behind **⋯**. What the plan shows is in one menu of the toolbar. **Measure** stays in sight on every window size.
- **One pop-up for every point,** from the plan and from the table, with a switch **Edit** for ID, coordinates, height and code; the table goes to its row. Lines and polygons have the same one, with highest and lowest point, length and area.
- **New points on a line** in edit mode: a **+** shows where, a click or a drag puts one there. It works in 3D too, and in point lists and text files.
- **3D view:** it draws the area the plan showed, with a slider for the distance, and stays smooth when other data lie far away. The two ends of the colour scale can be moved, what lies beyond them turns grey. The colours of the plan can be used instead.
- **The reflector height on the instrument counts.** AS4Field takes it over from the measurement or asks for it. Before, points computed from a station of AS4Field always got the one typed there.
- The card of the last measurement shows the station in use. A station from an earlier start or another survey file is asked about before recording. After **Set station** the next one starts with readings of its own, and a name is suggested.
- The points chosen for a new station have their names in the plan.
- The ruler has **Undo point**, **Finish** and **End ruler**; **Copy** is gone.
- The tab **Database** under the plan is now part of **Features**.
- In the plan, the right mouse button only moves the view and shows information. The menu of the browser is gone, except in text fields and on marked text, for copying and pasting.
- Hiding a layer also hides the vertices of its lines.
- Small, scaled and touch screens: all buttons stay reachable, larger targets, darker text for daylight.
- Much less work after each measurement, for computers with little power.
- New README and manual.

### Fixed
- Known points could not be picked while editing or the ruler was on, with a slightly moving mouse or finger, or in 3D. Values typed for a known point were lost, and a click on **Measure** right after typing did nothing.
- Setting the station failed altogether if the instrument refused one of the commands or measured with the compensator off.
- **Set station** right after a value was typed or a point measured could use the values from before.
- Two known points at the same place, or an error the program did not expect: the window now says what is wrong instead of only "Failed to fetch".
- **Use for all measurements** switched off: the Station tab showed no station at first, so it could not be switched on again at once.
- A late answer of the instrument could be written into the survey file or be taken for the answer to the next question, and a measurement released at the same moment could be taken for an answer.
- A measurement was lost if **IDs from AS4Field** was on without a feature number; it now keeps the ID of the instrument.
- An instrument that sends only angles and distance: the coordinates of its station could not be typed while recording.
- Points in a text file with north first could not be moved.
- A point could not be added to a line if its point IDs were used twice in the file.
- Web data: the address of a file without an extension ended with an error.
- The 3D button and others were cut off on low screens.
- 3D: flying and turning stuttered as soon as data far away came into view, and lines that passed the camera vanished.

## [0.9.4-beta] - 2026-12-14

First public release, a beta.

### Added
- Live plan from a total station over Bluetooth, cable or the network: ArchSurv points, lines, polygons and postholes drawn as they are measured, with the rules and symbols of AS4CAD's `AS4IMPORT`; 2D and 3D view.
- Survey files in the formats of AS4RAW (Leica GSI, Sokkia SDR33, Nikon RAW, Carlson RW5, text); the point list is the one AS4RAW makes.
- Corrections in the survey file itself: point ID, code, discard, move, add vertices, rename and recode lines and polygons; Undo.
- Next point set in AS4Field (feature, letter, shape type, running number, code); switch **IDs from: Total station / AS4Field**.
- Measuring from AS4Field over GSI Online or GeoCOM, detected automatically; **Test connection**; commands and answers in the Raw data tab.
- Station tab: free station from known points picked in the plan or typed, with position, height and Hz accuracy and the residuals of every point; the station can be set on the instrument (GeoCOM). With a station set in AS4Field every measurement is computed from it; a measurement that cannot be is not taken.
- Background data (DXF, Shapefile, GeoPackage, GeoJSON, KML, GPX, WFS/WMS, earlier days), optional online map and own tile services, an excavation table or database joined by feature number for layer names and colours.
- Export: ArchSurv point list, GeoPackage and Shapefiles with the four AS4 Synthesis layers, DXF, GeoJSON; master file over several days.

[0.13.0-beta]: https://github.com/l453rp0mm35/ArchSurv4Field/releases/tag/v0.13.0-beta
[0.9.4-beta]: https://github.com/l453rp0mm35/ArchSurv4Field/releases/tag/v0.9.4-beta
