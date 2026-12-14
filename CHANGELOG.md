# Changelog

All notable changes to AS4Field are listed here. The format follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/); versions follow [Semantic Versioning](https://semver.org/).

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

[0.9.4-beta]: https://github.com/l453rp0mm35/ArchSurv4Field/releases/tag/v0.9.4-beta
