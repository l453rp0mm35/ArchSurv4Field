#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
AS4Field 0.13.0-beta - the ArchSurv field plan in the browser (MIT licence)
https://github.com/l453rp0mm35/ArchSurv4Field

Receives the measurements of a total station (Bluetooth, cable, network),
keeps the raw data and draws the plan the moment a point is measured - by the
same rules and with the same symbols as AS4IMPORT in AS4CAD. Reads the
formats of AS4RAW (Leica GSI and IDX, SDR33, Nikon RAW, RW5, text). Point IDs
and codes can be corrected and wrong measurements discarded on the spot.
Background data (DXF, Shapefile, GeoPackage, GeoJSON, KML, GPX, earlier
days, WFS/WMS) and, if wanted, an online map. The point list goes on to
AS4CAD (AS4IMPORT) or QGIS; the plan can also be saved as a GeoPackage with
the four layers of AS4 Synthesis.

    python AS4Field.py            opens the window
    python AS4Field.py --help     options

Needs Python 3.7 or newer, nothing else. For Bluetooth and cable: pyserial
(python -m pip install pyserial). The window is a local page (127.0.0.1
only), shown in its own Edge/Chrome window or in the default browser.
"""

# --- BEGIN AS4RAW CORE --- copied unchanged from AS4RAW 1.1.1 (AS4RAW.py),
# so AS4Field reads every format exactly like AS4RAW. Not edited here.
import math
import os
import re

AS4RAW_VERSION = "1.1.1"

# GSI unit digit (position 6 of a word) -> divisor for lengths
#   0 = m (last digit 1 mm), 1 = ft (1/1000 ft), 6 = m (1/10 mm),
#   7 = ft (1/10000 ft), 8 = m (1/100 mm)
LENGTH_DIVISOR = {"0": 1000.0, "1": 1000.0, "6": 10000.0, "7": 10000.0, "8": 100000.0}
FEET_UNITS = ("1", "7")

CODE_BLOCK_MODES = ("before", "after", "sticky", "none")

# an ArchSurv ID after the GSI zero padding was stripped:
# up to 6 digits (feature), 1 letter (container/property), 5 to 8 digits
# (2-digit shape type + 3- to 6-digit sequence number)
AS4_STRIPPED = re.compile(r"^(\d{0,6})([A-Za-z])(\d{5,8})$")


class GsiWord(object):
    """One GSI data word, e.g. '81..00+0000000012345678'."""

    __slots__ = ("wi", "info", "sign", "data", "raw")

    def __init__(self, wi, info, sign, data, raw):
        self.wi = wi
        self.info = info
        self.sign = sign
        self.data = data
        self.raw = raw

    @property
    def unit(self):
        return self.info[3] if len(self.info) == 4 else ""

    @property
    def is_gsi8(self):
        return len(self.data) == 8

    def text(self):
        """Alphanumeric value with the GSI zero padding removed."""
        t = self.data.lstrip("0")
        return t

    def length(self):
        """Length/coordinate value in the file's length unit."""
        if not self.data.isdigit():
            raise ValueError("not numeric: %s" % self.raw)
        div = LENGTH_DIVISOR.get(self.unit)
        if div is None:
            raise ValueError("unit '%s' is not a length unit: %s" % (self.unit, self.raw))
        v = int(self.data) / div
        return -v if self.sign == "-" else v

    def angle_rad(self):
        """Angle value in radians."""
        if not self.data.isdigit():
            raise ValueError("not numeric: %s" % self.raw)
        u = self.unit
        d = self.data
        if u == "2":      # 400 gon, 5 decimals
            rad = int(d) / 100000.0 * math.pi / 200.0
        elif u == "3":    # 360 deg decimal, 5 decimals
            rad = math.radians(int(d) / 100000.0)
        elif u == "4":    # 360 deg sexagesimal DDDMMSSs (s = 1/10 second)
            d = d.rjust(8, "0")
            deg = int(d[:-5])
            mins = int(d[-5:-3])
            secs = int(d[-3:]) / 10.0
            rad = math.radians(deg + mins / 60.0 + secs / 3600.0)
        elif u == "5":    # 6400 mil, 4 decimals
            rad = int(d) / 10000.0 * 2.0 * math.pi / 6400.0
        else:
            raise ValueError("unit '%s' is not an angle unit: %s" % (u, self.raw))
        return -rad if self.sign == "-" else rad


def parse_word(token):
    """Parse one whitespace-separated GSI token. Returns GsiWord or None."""
    tok = token.strip()
    if tok.startswith("*"):
        tok = tok[1:]
    if len(tok) < 8:
        return None
    wi, info, sign, data = tok[0:2], tok[2:6], tok[6], tok[7:]
    if not wi.isdigit() or sign not in "+-":
        return None
    return GsiWord(wi, info, sign, data, token)


def parse_line(line):
    """Split a GSI line into a dict {word index: GsiWord} (first one wins)."""
    words = {}
    for tok in line.split():
        w = parse_word(tok)
        if w is not None and w.wi not in words:
            words[w.wi] = w
    return words


def restore_as4_id(pid):
    """'37A03005' -> '0037A03005' if it has the ArchSurv shape, else unchanged.
    Only a feature number shorter than 4 digits is padded; longer IDs
    (feature 4-6 digits, sequence number 3-6 digits) stay as they are."""
    m = AS4_STRIPPED.match(pid)
    if m and len(m.group(1)) < 4:
        return m.group(1).rjust(4, "0") + m.group(2) + m.group(3)
    return pid


class Record(object):
    __slots__ = ("pid", "x", "y", "z", "code", "line_no", "source")

    def __init__(self, pid, x, y, z, code, line_no, source):
        self.pid = pid
        self.x = x
        self.y = y
        self.z = z
        self.code = code
        self.line_no = line_no
        self.source = source   # 'coords' | 'polar' | 'station'


def _f3(v):
    """3 decimals; -0.000 (rounding residue) written as 0.000."""
    t = "%.3f" % v
    return "0.000" if t == "-0.000" else t


class Conversion(object):
    """Result of reading one file: point records, warnings, counters."""

    def __init__(self, fmt="?"):
        self.fmt = fmt
        self.info = []        # notes for the report (e.g. detected code position)
        self.records = []
        self.warnings = []
        self.stats = {"lines": 0, "points": 0, "polar": 0, "stations": 0,
                      "code_blocks": 0, "skipped": 0, "gsi8": 0, "gsi16": 0}

    def _warn(self, line_no, msg):
        self.warnings.append("line %d: %s" % (line_no, msg))

    def add(self, pid, x, y, z, code, line_no, source="coords"):
        self.records.append(Record(pid, x, y, z, code, line_no, source))
        if source == "station":
            self.stats["stations"] += 1
        else:
            self.stats["points"] += 1
            if source == "polar":
                self.stats["polar"] += 1

    def skip(self, line_no, msg):
        self.stats["skipped"] += 1
        self._warn(line_no, msg)

    def rows(self):
        """point_ID, x, y, z, code as text: 3 decimals, '---' for no code
        (the empty code of AS4CAD and AS4QGIS)."""
        for r in self.records:
            yield [_clean(r.pid), _f3(r.x), _f3(r.y), _f3(r.z), _clean(r.code) or "---"]


class GsiConverter(Conversion):
    """
    Reads GSI lines and collects point records.

    code_blocks:  how free code lines (word 41, no word 11) are assigned
                  'before' - to the next measurement only
                  'after'  - to the previous measurement
                  'sticky' - to every following measurement until the next
                             code block
                  'none'   - ignored
                  A point's own word 71 always wins over a code block.
    as4_pad:      restore 10-character ArchSurv IDs (see the manual)
    station:      (E, N, H) fallback station for polar lines, if the file
                  has no 84/85/86 words
    hi, hr:       fallback instrument / reflector height
    """

    def __init__(self, code_blocks="before", as4_pad=True,
                 station=None, hi=0.0, hr=0.0, polar=True):
        if code_blocks not in CODE_BLOCK_MODES:
            raise ValueError("code_blocks must be one of %s" % (CODE_BLOCK_MODES,))
        self.code_blocks = code_blocks
        self.as4_pad = as4_pad
        self.st_e, self.st_n, self.st_h = (station if station else (None, None, None))
        self.hi = hi
        self.hr = hr
        # polar fallback: off for files that carry 81/82/83 themselves - there,
        # lines without coordinates are setup/resection measurements whose
        # Hz is not yet oriented, so computing them would give wrong points
        self.polar = polar
        Conversion.__init__(self, "Leica GSI")
        self._pending_code = ""
        self._sticky_code = ""
        self._feet_warned = False

    # -- helpers -----------------------------------------------------------

    def _len(self, w, line_no):
        if w.unit in FEET_UNITS and not self._feet_warned:
            self._warn(line_no, "values are in feet - written unchanged, not converted to metres")
            self._feet_warned = True
        return w.length()

    # -- main entry ----------------------------------------------------------
    def feed(self, line, line_no):
        line = line.strip()
        if not line:
            return
        self.stats["lines"] += 1
        words = parse_line(line)
        if not words:
            self.stats["skipped"] += 1
            self._warn(line_no, "not a GSI line, skipped: %s" % line[:40])
            return
        if any(len(w.data) == 16 for w in words.values()):
            self.stats["gsi16"] += 1
        else:
            self.stats["gsi8"] += 1

        try:
            # ---- free code block (41 without 11) ----
            if "41" in words and "11" not in words:
                self._code_block(words["41"].text(), line_no)
                return

            if "11" not in words:
                self.stats["skipped"] += 1
                self._warn(line_no, "no point ID (word 11), skipped")
                return

            w11 = words["11"]
            raw_pid = w11.text() or "0"
            # measurement IDs get the ArchSurv padding back; station IDs stay as they are
            pid = restore_as4_id(raw_pid) if self.as4_pad else raw_pid
            truncated = w11.is_gsi8 and not w11.data.startswith("0")

            # ---- station / instrument / reflector heights ----
            is_station_line = False
            if "84" in words and "85" in words:
                self.st_e = self._len(words["84"], line_no)
                self.st_n = self._len(words["85"], line_no)
                is_station_line = True
            if "86" in words:
                self.st_h = self._len(words["86"], line_no)
                is_station_line = True
            if "88" in words:
                self.hi = self._len(words["88"], line_no)
            if "87" in words:
                self.hr = self._len(words["87"], line_no)

            own_code = words["71"].text() if "71" in words else ""

            # ---- coordinates: 81/82/83 first ----
            if "81" in words and "82" in words:
                x = self._len(words["81"], line_no)
                y = self._len(words["82"], line_no)
                if "83" in words:
                    z = self._len(words["83"], line_no)
                else:
                    z = 0.0
                    self._warn(line_no, "no elevation (word 83) for %s, z = 0" % pid)
                self._add_point(pid, x, y, z, own_code, line_no, "coords", truncated, raw_pid)
                return

            # ---- fallback: polar measurement + known station ----
            has_dist = "31" in words or "32" in words
            if "21" in words and "22" in words and has_dist:
                if not self.polar:
                    self.stats["skipped"] += 1
                    self._warn(line_no, "%s has no coordinates (setup/control measurement in a "
                                        "file with 81-83), skipped" % pid)
                    return
                if self.st_e is None or self.st_n is None:
                    self.st_e, self.st_n = 0.0, 0.0
                    self.st_h = self.st_h if self.st_h is not None else 0.0
                    self.info.append("WARNING: no station in the file - points computed from a "
                                     "station at 0/0/0 (local coordinates)")
                hz = words["21"].angle_rad()
                v = words["22"].angle_rad()
                if "31" in words:
                    sd = self._len(words["31"], line_no)
                    hd = sd * math.sin(v)
                    dz = sd * math.cos(v)
                else:
                    hd = self._len(words["32"], line_no)
                    s = math.sin(v)
                    dz = hd * math.cos(v) / s if abs(s) > 1e-12 else 0.0
                x = self.st_e + hd * math.sin(hz)
                y = self.st_n + hd * math.cos(hz)
                z = (self.st_h or 0.0) + self.hi + dz - self.hr
                if self.st_h is None:
                    self.st_h = 0.0
                    self.info.append("WARNING: station height unknown - heights relative to 0")
                self._add_point(pid, x, y, z, own_code, line_no, "polar", truncated, raw_pid)
                return

            # ---- station record without measurement ----
            if is_station_line:
                if self.st_e is not None and self.st_n is not None:
                    self.add(raw_pid, self.st_e, self.st_n, self.st_h if self.st_h is not None else 0.0,
                             own_code or "station", line_no, "station")
                return

            self.stats["skipped"] += 1
            self._warn(line_no, "%s has no coordinates (81/82) and no polar data, skipped" % pid)
        except ValueError as exc:
            self.stats["skipped"] += 1
            self._warn(line_no, "could not read value (%s), skipped" % exc)

    def _code_block(self, code, line_no):
        self.stats["code_blocks"] += 1
        mode = self.code_blocks
        if mode == "before":
            self._pending_code = code
        elif mode == "sticky":
            self._sticky_code = code
        elif mode == "after":
            for rec in reversed(self.records):
                if rec.source != "station":
                    if not rec.code:
                        rec.code = code
                    break

    def _add_point(self, pid, x, y, z, code, line_no, source, truncated, raw_pid):
        if truncated:
            self._warn(line_no, "point ID '%s' uses all 8 GSI8 characters - may be cut off, "
                                "written as '%s' (ArchSurv IDs need GSI16)" % (raw_pid, pid))
        if not code:
            if self.code_blocks == "before" and self._pending_code:
                code = self._pending_code
            elif self.code_blocks == "sticky":
                code = self._sticky_code
        if self.code_blocks == "before":
            self._pending_code = ""
        self.add(pid, x, y, z, code, line_no, source)


def _clean(text):
    """Delimiter characters inside an ID or code would shift the columns of the list."""
    for ch in (",", ";", "|", "\t"):
        text = text.replace(ch, "_")
    return text


def has_coordinate_words(lines):
    """True if any line carries word 81 (target easting)."""
    for line in lines:
        for tok in line.split():
            if tok.lstrip("*").startswith("81"):
                return True
    return False


def _simulate_codes(events, mode):
    """Assign code lines to measurements like GsiConverter does -> [(pid, code)]."""
    out = []
    pending = ""
    sticky = ""
    for ev in events:
        if ev[0] == "C":
            if mode == "before":
                pending = ev[1]
            elif mode == "sticky":
                sticky = ev[1]
            elif mode == "after":
                if out and not out[-1][1]:
                    out[-1] = (out[-1][0], ev[1])
            continue
        pid, own = ev[1], ev[2]
        code = own
        if not code:
            if mode == "before":
                code = pending
            elif mode == "sticky":
                code = sticky
        if mode == "before":
            pending = ""
        out.append((pid, code))
    return out


# a complete ArchSurv ID: 4-6 digits, 1 letter, 2-digit shape type,
# 3- to 6-digit sequence number (0037A03005, 12345A71078453)
AS4_FULL = re.compile(r"^(\d{4,6})[A-Za-z]\d{5,8}$")


def detect_code_mode(lines, as4_pad=True):
    """
    Where do the codes sit? Returns (mode, explanation).
    Code lines (41) are tried as belonging to the next measurement (before),
    the previous one (after) or all following ones (sticky). The mode under
    which each ArchSurv feature (the digits before the letter) gets the fewest different
    codes wins; ties go to 'before'.
    """
    events = []
    own_codes = 0
    for line in lines:
        words = parse_line(line.strip())
        if not words:
            continue
        if "41" in words and "11" not in words:
            events.append(("C", words["41"].text()))
        elif "11" in words and (("81" in words and "82" in words) or
                                ("21" in words and ("31" in words or "32" in words))):
            pid = words["11"].text() or "0"
            if as4_pad:
                pid = restore_as4_id(pid)
            own = words["71"].text() if "71" in words else ""
            if own:
                own_codes += 1
            events.append(("M", pid, own))
    ncode = sum(1 for e in events if e[0] == "C")
    if ncode == 0:
        if own_codes:
            return "before", "codes are in the measurement line itself (word 71)"
        return "before", "no codes in this file"
    order = ("before", "after", "sticky")
    scores = {}
    for mode in order:
        feats = {}
        for pid, code in _simulate_codes(events, mode):
            m = AS4_FULL.match(pid)
            if m:
                feats.setdefault(m.group(1), set()).add(code)
        scores[mode] = sum(len(v) - 1 for v in feats.values())
    best = min(order, key=lambda m: (scores[m], order.index(m)))
    if scores["before"] == scores["after"] == scores["sticky"]:
        return "before", ("code lines (41) found, but their position cannot be decided from the "
                          "IDs - 'before' used; check and choose by hand if needed")
    label = {"before": "code lines (41) stand BEFORE their measurement",
             "after": "code lines (41) stand AFTER their measurement",
             "sticky": "a code line (41) applies to all following measurements"}[best]
    return best, "%s (detected; features with mixed codes: before %d, after %d, sticky %d)" % (
        label, scores["before"], scores["after"], scores["sticky"])


def split_blocks(lines):
    """Some instruments write several GSI blocks into one line. A block starts
    with word 11 or 41 -> [(line number, block text)]."""
    out = []
    for no, line in enumerate(lines, 1):
        cur = []
        for tok in line.split():
            w = parse_word(tok)
            if cur and w is not None and w.wi in ("11", "41"):
                out.append((no, " ".join(cur)))
                cur = []
            cur.append(tok)
        out.append((no, " ".join(cur)))
    return out


def convert_lines(lines, polar="auto", code_blocks="auto", **kwargs):
    """Convert GSI lines. polar: 'auto' (only if the file has no 81-83), True or False.
    code_blocks: 'auto' (detect) or one of CODE_BLOCK_MODES."""
    blocks = split_blocks(lines)
    lines = [b for _, b in blocks]
    if polar == "auto":
        polar = not has_coordinate_words(lines)
    note = None
    if code_blocks == "auto":
        code_blocks, note = detect_code_mode(lines, kwargs.get("as4_pad", True))
    conv = GsiConverter(polar=polar, code_blocks=code_blocks, **kwargs)
    if note:
        conv.info.append("codes: " + note)
    else:
        conv.info.append("codes: code lines (41) assigned as '%s' (set by user)" % code_blocks)
    for no, block in blocks:
        conv.feed(block, no)
    return conv


def write_as4_csv(conv, path):
    """Write the ArchSurv point list with header row. Returns the number of rows."""
    rows = list(conv.rows())
    with open(path, "w", encoding="utf-8", newline="") as fh:
        fh.write("point_ID,x,y,z,code\n")
        fh.writelines(",".join(row) + "\n" for row in rows)
    return len(rows)


# =========================================================================
# further formats - written from the manufacturers' format descriptions
# =========================================================================

def _num(text):
    """float from text with '.' or ',' as decimal sign; None if not a number."""
    t = text.strip().replace(",", ".")
    try:
        return float(t)
    except ValueError:
        return None


def dms_to_rad(value):
    """Packed sexagesimal DDD.MMSSss (e.g. 86.0133 = 86 deg 01' 33") -> radians."""
    neg = value < 0
    v = abs(value)
    deg = int(v)
    rest = round((v - deg) * 100.0, 8)
    mins = int(rest)
    secs = (rest - mins) * 100.0
    r = math.radians(deg + mins / 60.0 + secs / 3600.0)
    return -r if neg else r


def gon_to_rad(value):
    return value * math.pi / 200.0


# ---- Leica IDX (IDEX), POINTS table -----------------------------------------
# Rows of CLASS MEAS are measurements. Rows of CLASS FIX are known points and
# stations; the instrument also writes setup copies there, so per ID only the
# last FIX row counts, and FIX points that were measured are not written twice.
# Sub-tables inside POINTS (THEMINFO, ANNOTATIONS ...) are skipped.
def read_idx(lines):
    conv = Conversion("Leica IDX")
    cols = None
    sub = False
    meas, fix = [], {}
    for no, line in enumerate(lines, 1):
        t = line.strip()
        if not t:
            continue
        conv.stats["lines"] += 1
        up = t.upper()
        if cols is None:
            if up.startswith("POINTS") and "(" in t:
                cols = [c.strip().upper() for c in t[t.index("(") + 1:t.rindex(")")].split(",")]
            continue
        if up.startswith("END POINTS"):
            cols = None
            continue
        if not t[0].isdigit():
            sub = not up.startswith("END ")      # a sub-table starts or ends
            continue
        if sub:
            continue
        rec = dict(zip(cols, [f.strip().strip('"') for f in t.rstrip(";").split(",")]))
        pid = rec.get("POINTID", "")
        e, n, z = (_num(rec.get(k, "")) for k in ("EAST", "NORTH", "ELEVATION"))
        if e is None or n is None:
            conv.skip(no, "%s has no coordinates in the IDX, skipped" % (pid or "?"))
            continue
        row = (pid, e, n, z if z is not None else 0.0, rec.get("CODE", ""), no)
        if rec.get("CLASS", "MEAS").upper() == "FIX":
            fix[pid] = row
        else:
            meas.append(row)
    measured = set(r[0] for r in meas)
    rows = meas + [(p, e, n, z, c or "station", no, "station")
                   for p, e, n, z, c, no in fix.values() if p not in measured]
    for r in sorted(rows, key=lambda r: r[5]):
        conv.add(*r)
    if not rows and not conv.warnings:
        conv.info.append("no POINTS table found")
    return conv


# ---- Sokkia SDR33 -------------------------------------------------------------
# Fixed fields of 16 characters after the 4-character record type (SDR33 =
# "Alpha 14" point names; SDR2x has 4-digit names and narrower fields).
# Layout as listed in the SDR33 record tables of the Nikon DTM-350 manual:
#   00NM header: col 41 angle unit (1 deg, 2 gon, 4 mil), col 45 coordinate
#                order (1 NEZ, 2 ENZ)
#   02xx station: id, N, E, elevation, instrument height, description
#   03NM target height        07xx backsight: stn, bs point, bs azimuth, h. circle
#   08xx coordinates: id, N, E, elevation, code (N/E swapped when col 45 = 2)
#   09xx observation: stn, point, slope dist., vertical angle, h. angle, code
def read_sdr33(lines):
    conv = Conversion("Sokkia SDR33")
    enz = False
    ang_unit = "1"
    va_zenith = True
    station = None        # (id, e, n, z, hi)
    orient = None         # radians to add to the horizontal circle
    bs_point = None
    ht = 0.0
    obs_deg = 0
    f = lambda raw, i: raw[4 + 16 * i:20 + 16 * i].strip()
    for no, line in enumerate(lines, 1):
        raw = line.rstrip("\r\n")
        if not raw.strip():
            continue
        conv.stats["lines"] += 1
        rt = raw[:2]
        if rt == "00":
            ang_unit = raw[40:41] or "1"
            enz = raw[44:45] == "2"
            continue
        if rt == "01":
            va_zenith = raw[50:51] != "2"
            continue
        if rt == "03":
            ht = _num(f(raw, 0)) or 0.0
            continue
        if rt not in ("02", "07", "08", "09"):
            continue
        if rt in ("02", "08") and len(raw.rstrip()) < 52:
            conv.skip(no, "short record - looks like SDR2x (4-digit point IDs); "
                          "set the instrument to SDR33 output, skipped")
            continue
        if rt in ("02", "08"):
            pid = f(raw, 0)
            a1, a2, z = _num(f(raw, 1)), _num(f(raw, 2)), _num(f(raw, 3))
            n, e = (a2, a1) if enz else (a1, a2)
            if n is None or e is None:
                conv.skip(no, "%s: coordinates not readable, skipped" % pid)
                continue
            z = z if z is not None else 0.0
            if rt == "08":
                conv.add(pid, e, n, z, f(raw, 4), no)
            else:
                hi = _num(f(raw, 4)) or 0.0
                station, orient, bs_point = (pid, e, n, z, hi), None, None
                conv.add(pid, e, n, z, f(raw, 5) or "station", no, "station")
            continue
        unit = {"2": gon_to_rad, "4": lambda v: v * math.pi / 3200.0}.get(ang_unit)
        if rt == "07":
            bs_point = f(raw, 1)
            bsaz, circ = _num(f(raw, 2)), _num(f(raw, 3))
            if unit and bsaz is not None and circ is not None:
                orient = unit(bsaz) - unit(circ)
            continue
        # 09: observation
        stn, pt = f(raw, 0), f(raw, 1)
        if unit is None:
            obs_deg += 1
            continue
        if station is None or station[0] != stn:
            conv.skip(no, "%s: observation from station %s without station record, skipped" % (pt, stn))
            continue
        if pt == bs_point:
            conv.skip(no, "%s: backsight observation, not written as a point" % pt)
            continue
        sd, va, ha = _num(f(raw, 2)), _num(f(raw, 3)), _num(f(raw, 4))
        if None in (sd, va, ha):
            conv.skip(no, "%s: incomplete observation, skipped" % pt)
            continue
        v = unit(va) if va_zenith else math.pi / 2.0 - unit(va)
        az = unit(ha) + (orient or 0.0)
        _, e0, n0, z0, hi = station
        hd = sd * math.sin(v)
        conv.add(pt, e0 + hd * math.sin(az), n0 + hd * math.cos(az),
                 z0 + hi + sd * math.cos(v) - ht, f(raw, 5), no, "polar")
    if obs_deg:
        conv.info.append("%d observation(s) (09) in degrees not computed - set the angle unit "
                         "to gon or export coordinates (08 records)" % obs_deg)
    conv.info.append("coordinate order %s" % ("ENZ" if enz else "NEZ"))
    return conv


# ---- Nikon RAW V2.00 ------------------------------------------------------------
def read_nikon_raw(lines):
    conv = Conversion("Nikon RAW")
    order = "NEZ"
    gons = False
    ha_is_azimuth = False
    va_zenith = True
    known = {}            # point number -> (e, n, z)
    st = None             # (e, n, z, hi, orientation offset in rad)
    for no, line in enumerate(lines, 1):
        t = line.strip()
        if not t:
            continue
        conv.stats["lines"] += 1
        f = [x.strip() for x in t.split(",")]
        rt = f[0].upper()
        if rt == "CO":
            txt = ",".join(f[1:]).lower()
            if txt.startswith("coord order:"):
                order = txt.split(":", 1)[1].strip().upper() or "NEZ"
                if order in ("XYZ", "YXZ"):
                    # Nikon label setting: X = north, Y = east (assumed, see manual)
                    conv.info.append("coordinate label %s read as %s (X = north)"
                                     % (order, "NEZ" if order == "XYZ" else "ENZ"))
                    order = "NEZ" if order == "XYZ" else "ENZ"
            elif txt.startswith("angle units:"):
                gons = "gon" in txt or "grad" in txt
            elif txt.startswith("ha raw data:"):
                ha_is_azimuth = "azimuth" in txt
            elif txt.startswith("zero va:"):
                va_zenith = "zenith" in txt
            continue
        ang = (lambda v: gon_to_rad(v)) if gons else (lambda v: dms_to_rad(v))
        if rt in ("UP", "MP", "CC", "RE"):
            vals = [_num(x) for x in f[3:6]] if len(f) >= 6 else [None]
            if None in vals:
                conv.skip(no, "%s record without readable coordinates, skipped" % rt)
                continue
            c = dict(zip(order[:3], vals))
            pt = f[1]
            known[pt] = (c.get("E"), c.get("N"), c.get("Z", 0.0))
            conv.add(pt, c.get("E"), c.get("N"), c.get("Z", 0.0), f[6] if len(f) > 6 else "", no)
            continue
        if rt == "ST":
            # ST,stn,(id),bs,(id),hi,bs azimuth,bs h.angle
            stn = f[1] if len(f) > 1 else ""
            hi = _num(f[5]) if len(f) > 5 else 0.0
            bsaz = _num(f[6]) if len(f) > 6 else None
            bsha = _num(f[7]) if len(f) > 7 else None
            if stn not in known:
                # the instrument itself records a new station as 0/0/0
                known[stn] = (0.0, 0.0, 0.0)
                conv.info.append("WARNING: station %s has no coordinates - set to 0/0/0 like the "
                                 "instrument does (local coordinates)" % stn)
            off = 0.0
            if not ha_is_azimuth and bsaz is not None and bsha is not None:
                off = ang(bsaz) - ang(bsha)
            st = known[stn] + ((hi or 0.0), off)
            conv.add(stn, known[stn][0], known[stn][1], known[stn][2], "station", no, "station")
            continue
        if rt == "F1":
            conv.skip(no, "F1 (station setup shot) not written as a point")
            continue
        if rt in ("SS", "CP"):
            # SS,pt,ht,sd,ha,va,time,code   CP,pt,(id),ht,sd,ha,va,time,code
            # (the time can be missing: SS,pt,ht,sd,ha,va,code)
            g = f if rt == "SS" else f[:2] + f[3:]
            g = g + [""] * (8 - len(g))
            if not g[7] and ":" not in g[6]:
                g[6], g[7] = "", g[6]
            pt = g[1] or "?"
            ht, sd, ha, va = (_num(x) for x in g[2:6])
            if st is None or None in (sd, ha, va):
                conv.skip(no, "%s %s: no station or incomplete values, skipped" % (rt, pt))
                continue
            e0, n0, z0, hi, off = st
            az = ang(ha) + off
            v = ang(va)
            if not va_zenith:
                v = math.pi / 2.0 - v
            hd = sd * math.sin(v)
            p = (e0 + hd * math.sin(az), n0 + hd * math.cos(az), (z0 or 0.0) + hi + sd * math.cos(v) - (ht or 0.0))
            known[pt] = p
            conv.add(pt, p[0], p[1], p[2], g[7], no, "polar")
            continue
    conv.info.append("angles read as %s, coordinate order %s" % ("gon" if gons else "DDD.MMSS", order))
    return conv


# ---- Carlson RW5 (SurvCE / SurvPC, Spectra Survey Pro style) --------------------
_RW5_KEYS = ("--", "OP", "FP", "BP", "BS", "BC", "AR", "AZ", "ZE", "SD", "HD", "HI", "HR",
             "PN", "EL", "UN", "AU", "N", "E")


def _rw5_fields(parts):
    d = {}
    for p in parts:
        p = p.strip()
        for k in _RW5_KEYS:
            if p.upper().startswith(k):
                d[k] = p[len(k):].strip()
                break
    return d


def read_rw5(lines):
    conv = Conversion("Carlson RW5")
    gons = False
    known = {}
    occ = None            # (e, n, z) of the occupied point
    hi = hr = 0.0
    bs_az = bc = 0.0
    sets = 0
    for no, line in enumerate(lines, 1):
        t = line.strip()
        if not t:
            continue
        conv.stats["lines"] += 1
        parts = t.split(",")
        rt = parts[0].strip().upper()
        d = _rw5_fields(parts[1:])
        ang = gon_to_rad if gons else dms_to_rad
        if rt == "MO":
            gons = d.get("AU", "0") == "1"
            if d.get("UN", "1") in ("0", "2"):
                conv.info.append("distances in feet - written unchanged")
        elif rt in ("OC", "SP"):
            pt = d.get("OP") or d.get("PN") or "?"
            n, e, z = _num(d.get("N", "")), _num(d.get("E", "")), _num(d.get("EL", "0"))
            if n is None or e is None:
                conv.skip(no, "%s %s without coordinates, skipped" % (rt, pt))
                continue
            known[pt] = (e, n, z or 0.0)
            if rt == "OC":
                occ = known[pt]
                conv.add(pt, e, n, z or 0.0, d.get("--", "") or "station", no, "station")
            else:
                conv.add(pt, e, n, z or 0.0, d.get("--", ""), no)
        elif rt == "LS":
            if "HI" in d:
                hi = _num(d["HI"]) or 0.0
            if "HR" in d:
                hr = _num(d["HR"]) or 0.0
        elif rt == "BK":
            if d.get("OP") in known:
                occ = known[d["OP"]]
            bp = known.get(d.get("BP", ""))
            if occ is not None and bp is not None and (bp[0], bp[1]) != (occ[0], occ[1]):
                # back point known: azimuth from the coordinates (BS only "when
                # the back point is not defined", Carlson RW5 description)
                bs_az = math.atan2(bp[0] - occ[0], bp[1] - occ[1])
            else:
                bs_az = ang(_num(d.get("BS", "0")) or 0.0)
            bc = ang(_num(d.get("BC", "0")) or 0.0)
        elif rt in ("SS", "TR"):
            pt = d.get("FP", "?")
            if d.get("OP") in known:
                occ = known[d["OP"]]
            if occ is None:
                conv.skip(no, "%s %s: no occupied point with coordinates, skipped" % (rt, pt))
                continue
            if "AZ" in d:
                az = ang(_num(d["AZ"]) or 0.0)
            elif "AR" in d:
                az = bs_az + ang(_num(d["AR"]) or 0.0) - bc
            else:
                conv.skip(no, "%s %s: no AZ/AR angle, skipped" % (rt, pt))
                continue
            ze = _num(d.get("ZE", ""))
            sd = _num(d.get("SD", ""))
            hd = _num(d.get("HD", ""))
            if ze is None or (sd is None and hd is None):
                conv.skip(no, "%s %s: zenith or distance missing, skipped" % (rt, pt))
                continue
            v = ang(ze)
            if sd is not None:
                hd_, dz = sd * math.sin(v), sd * math.cos(v)
            else:
                s = math.sin(v)
                hd_, dz = hd, (hd * math.cos(v) / s if abs(s) > 1e-12 else 0.0)
            e0, n0, z0 = occ
            p = (e0 + hd_ * math.sin(az), n0 + hd_ * math.cos(az), z0 + hi + dz - hr)
            known[pt] = p
            conv.add(pt, p[0], p[1], p[2], d.get("--", ""), no, "polar")
        elif rt in ("BD", "BR", "FD", "FR"):
            sets += 1
    if sets:
        conv.info.append("%d angle-set record(s) (BD/BR/FD/FR) not used" % sets)
    conv.info.append("angles read as %s" % ("gon" if gons else "DDD.MMSS"))
    return conv


# ---- delimited text (CSV/TXT/ASC from Trimble, Topcon, Hilti, Leica ASCII ...) --
_HEAD = {
    "pid": ("point_id", "pointid", "point id", "point", "pt", "pnt", "name", "punkt", "punktnummer",
            "pnr", "id", "number", "nr"),
    "e": ("e", "east", "easting", "ost", "rechtswert", "rw", "x", "lon", "long", "longitude", "lng", "laenge"),
    "n": ("n", "north", "northing", "nord", "hochwert", "hw", "y", "lat", "latitude", "breite"),
    "z": ("z", "h", "elev", "elevation", "height", "hoehe", "alt"),
    "code": ("code", "desc", "description", "beschreibung", "attribut", "attribute", "label", "remark"),
}
COLUMN_ORDERS = ("PENZD", "PNEZD")


def _split_text(line):
    for d in ("\t", ";", "|", ","):
        parts = [p.strip().strip('"') for p in line.split(d)]
        parts = [p for p in parts if p != ""] if d == "\t" else parts
        if len(parts) > 1:
            return parts
    return line.split()


def read_text(lines, order="PENZD"):
    conv = Conversion("delimited text")
    idx = None            # column index per role
    other = 0
    for no, line in enumerate(lines, 1):
        t = line.strip()
        if not t:
            continue
        conv.stats["lines"] += 1
        parts = _split_text(t)
        if idx is None and len(parts) >= 3 and sum(_num(p) is None for p in parts) >= 3:
            low = [p.lower() for p in parts]
            m = {}
            for role, names in _HEAD.items():
                for i, h in enumerate(low):
                    if h in names and i not in m.values():
                        m[role] = i
                        break
            if "e" in m and "n" in m:
                idx = m
                conv.info.append("columns taken from the header row: " +
                                 ", ".join("%s=%s" % (k, parts[v]) for k, v in sorted(m.items())))
                if low[m["e"]] == "x":
                    conv.info.append("header X/Y read as X = easting, Y = northing (GIS convention)")
                continue
        if idx is None:
            pos = {"P": 0, "E": 1, "N": 2, "Z": 3, "D": 4} if order == "PENZD" else \
                  {"P": 0, "N": 1, "E": 2, "Z": 3, "D": 4}
            use = {"pid": pos["P"], "e": pos["E"], "n": pos["N"], "z": pos["Z"], "code": pos["D"]}
        else:
            use = idx
        if len(parts) < 3:
            other += 1
            continue
        get = lambda role: parts[use[role]] if role in use and use[role] < len(parts) else ""
        e, n = _num(get("e")), _num(get("n"))
        z = _num(get("z")) if get("z") else 0.0
        if e is None or n is None:
            other += 1
            continue
        conv.add(get("pid"), e, n, z if z is not None else 0.0, get("code"), no)
    if other:
        conv.info.append("%d line(s) without coordinates ignored (headers, titles)" % other)
    if idx is None:
        conv.info.append("column order %s (P=point, E=east, N=north, Z=height, D=code)" % order)
    return conv


# ---- format detection ---------------------------------------------------------------
FORMATS = ("auto", "gsi", "idx", "sdr33", "nikon", "rw5", "text")
FORMAT_NAMES = {"gsi": "Leica GSI", "idx": "Leica IDX", "sdr33": "Sokkia SDR33",
                "nikon": "Nikon RAW", "rw5": "Carlson RW5", "text": "delimited text"}


# ---- format guide (shared by the manuals of the desktop app and the QGIS tool) ----
FORMAT_GUIDE = (
    {"name": "Leica GSI8 / GSI16", "ext": ".gsi",
     "devices": "Leica TS02-TS16, FlexLine, TPS400-1200, Builder",
     "export": "Export as GSI16 on the instrument - GSI8 cuts IDs to 8 characters.",
     "example": ["*11....+0000020230302_01 84...0-0000000053990286 85...0+0000000363798597 ...",
                 "*410001+00000000000000GN 42....+0000000000000000 ...",
                 "*110002+0000002781A03001 21.322+... 31...0+... 81...0-0000000053991616",
                 "        82...0+0000000363788768 83...0+0000000000194542"],
     "reads": "11 point ID, 81/82/83 east/north/height, 71 or a 41 code line = code, "
              "84/85/86 + 88 station. Lines with only angles and distances are computed "
              "from the station when the file has no 81-83 at all.",
     "source": "Leica Geosystems: GSI ONLINE for Leica TPS (word index table, units); "
               "checked with TS06 exports (GSI16 = TS06 ASC = IDX, within 1 mm) and GSI8/GSI16 "
               "files of other Leica instruments."},
    {"name": "Leica IDX", "ext": ".idx",
     "devices": "Leica TS06 and other FlexLine / Builder instruments",
     "export": "IDX export on the instrument.",
     "example": ["DATABASE",
                 "  POINTS (PointNo, PointID, East, North, Elevation, Code, Date, CLASS)",
                 "    41943071, \"2781A03001\", -53991.615931, 363788.767626, 194.541668, \"GN\", ..."],
     "reads": "the POINTS table; the column list in brackets says which column is what.",
     "source": "TS06 exports (no public Leica description found)."},
    {"name": "Sokkia SDR33", "ext": ".sdr",
     "devices": "Sokkia CX, iM, FX, SET series; SDR33 field book",
     "export": "Output format SDR33 (not SDR2x - 4-digit point names).",
     "example": ["00NMSDR33 V04-04.02 000002-Mar-23 08:00 213111",
                 "02TP20230302_01          363798.5970     -53990.2860        196.1790          1.5000",
                 "07TP20230302_01     PP33                     84.6264        134.1363",
                 "08TP2781A03001           363788.7680     -53991.6160        194.5420GN",
                 "09F120230302_01     2781A03001               10.0873        111.6586        258.0723GN"],
     "reads": "fixed fields of 16 characters: 08 coordinates (N, E, height, code), 02 station, "
              "07 backsight, 03 target height, 09 observations (slope distance, vertical angle, "
              "horizontal angle) computed in gon or mil. Header column 45: 1 = NEZ, 2 = ENZ. "
              "Observations in degrees are reported, not computed.",
     "source": "SDR33 record tables in the Nikon DTM-350 manual; output options in the "
               "Sokkia CX and iM manuals; checked with an SDR33 file of a Sokkia SET5F."},
    {"name": "Nikon RAW V2.00", "ext": ".raw",
     "devices": "Nikon DTM, NPL, Nivo series",
     "export": "Download in Nikon RAW format.",
     "example": ["CO,Angle Units: Gons",
                 "CO,Coord Order: NEZ",
                 "UP,20230302_01,,363798.5970,-53990.2860,196.1790,STN",
                 "ST,20230302_01,,PP33,,1.5000,84.62640,163.21711",
                 "SS,2781A03001,1.3000,10.0873,287.15305,111.65860,08:01:00,GN"],
     "reads": "UP/MP/CC/RE coordinates (order from the CO header), ST station, SS/CP "
              "observations (target height, slope distance, Hz, V, time, code) in gon or "
              "DDD.MMSS. F1 backsight shots are not written.",
     "source": "Nikon DTM-350 and NPL-632 manuals (record descriptions). "
               "Checked with files of a Nikon DTM-330, NPL-350 and NPL-352 (traverses, Quick Station)."},
    {"name": "Carlson RW5", "ext": ".rw5",
     "devices": "Carlson SurvCE / SurvPC, MicroSurvey FieldGenius, Spectra Survey Pro",
     "export": "The raw file the data collector writes.",
     "example": ["MO,AD0,UN1,SF1.00000000,EC0,EO0.0,AU1",
                 "OC,OP20230302_01,N 363798.5970,E -53990.2860,EL196.1790,--STATION",
                 "BK,OP20230302_01,BPPP33,BS84.62640,BC78.59071",
                 "LS,HI1.5000,HR1.3000",
                 "SS,OP20230302_01,FP2781A03001,AR202.52665,ZE111.65860,SD10.0873,--GN"],
     "reads": "SP/OC coordinates, BK backsight, LS heights, SS/TR observations. AU0 = degrees "
              "DDD.MMSS, AU1 = gon. Direction = backsight azimuth + AR - BC. Angle sets "
              "BD/BR/FD/FR are not used.",
     "source": "Carlson: SurvCE / SurvPC raw data file format; TDS raw data specification. "
               "Checked with a Leica TPS1200 RW5 export and a SurvCE traverse file."},
    {"name": "Delimited text", "ext": ".csv .txt .asc",
     "devices": "Trimble Access, Topcon MAGNET / Pocket 3D, Hilti PROFIS Layout (POS total "
                "stations), GeoMax, Leica ASCII, TS06 ASC, GNSS receivers",
     "export": "Point name, coordinates, height, code - in any order with a header row; "
               "without header choose the column order.",
     "example": ["Point,Northing,Easting,Elevation,Code",
                 "2781A03001,363788.768,-53991.616,194.542,GN",
                 "2781A03001 -53991.616 363788.768 194.542 GN",
                 "2781A03001;-53991,616;363788,768;194,542;GN",
                 "      PP26        -54034.38772    363781.81969    206.133   --------"],
     "reads": "delimiter (tab ; | , space), decimal comma and header row are recognised. "
              "Without a header: point, east, north (PENZD) or point, north, east (PNEZD); "
              "Trimble's CSV default is north before east.",
     "source": "Trimble Access help (export and import formats); Topcon and Hilti help pages; "
               "TS06 ASC exports."},
)

def detect_format(lines, path=""):
    ext = os.path.splitext(path)[1].lower()
    sample = [l.strip() for l in lines if l.strip()][:60]
    if not sample:
        return "text"
    if any(l.upper() == "HEADER" for l in sample[:3]) and any("DATABASE" in l.upper() for l in lines):
        return "idx"
    gsi_like = sum(1 for l in sample if all(parse_word(t) for t in l.split()))
    if gsi_like >= max(1, len(sample) * 0.8):
        return "gsi"
    heads = [("--" if l.startswith("--") else l.split(",")[0].strip().upper()) for l in sample]
    if sum(h in ("CO", "ST", "SS", "UP", "MP", "CC", "RE", "CP", "F1", "SO") for h in heads) >= len(sample) * 0.8 \
            and (ext == ".raw" or any(l.upper().startswith("CO,") for l in sample)):
        return "nikon"
    if sum(h in ("MO", "JB", "OC", "BK", "LS", "SS", "SP", "TR", "BD", "BR", "FD", "FR", "--", "GPS", "GS")
           for h in heads) >= len(sample) * 0.8:
        return "rw5"
    if sum(1 for l in sample if re.match(r"^(0\d|1[0-3])[A-Z][A-Z0-9]", l)) >= len(sample) * 0.8 and \
            any(l[:2] in ("08", "09", "02", "00", "10") for l in sample):
        return "sdr33"
    return "text"


def _finish(conv, as4_pad=True, stations=True, as4_only=False):
    """Rules common to every format: restore ArchSurv IDs, empty codes, drop placeholders
    (x = y = z, e.g. 0/0/0), optional station rows, optional ArchSurv-only
    filter, warning for longitude/latitude."""
    keep = []
    filtered = 0
    for r in conv.records:
        is_station = r.source == "station"
        if as4_pad and not is_station:
            r.pid = restore_as4_id(r.pid)
        if not r.code.strip("- "):                 # e.g. '--------' = no code (TS06 ASC)
            r.code = ""
        why = None
        if r.x == r.y == r.z:
            why = "%s has the placeholder coordinates %s/%s/%s, skipped" % (r.pid, r.x, r.y, r.z)
            conv.stats["skipped"] += 1
        elif is_station and not stations:
            pass
        elif as4_only and not is_station and not AS4_FULL.match(_clean(r.pid)):
            why = "%s is not an ArchSurv point ID (such as 0000A00000), left out" % r.pid
            filtered += 1
        else:
            keep.append(r)
            continue
        if why:
            conv._warn(r.line_no, why)
        if is_station:
            conv.stats["stations"] -= 1
        else:
            conv.stats["points"] -= 1
            if r.source == "polar":
                conv.stats["polar"] -= 1
    conv.records = keep
    conv.warnings.sort(key=lambda w: int(w.split(":", 1)[0][5:]))
    if as4_only:
        conv.info.append("only ArchSurv IDs: %d point(s) left out" % filtered)
    pts = [r for r in keep if r.source != "station"]
    if pts and all(abs(r.x) <= 180 and abs(r.y) <= 90 for r in pts) and \
            max(r.x for r in pts) - min(r.x for r in pts) < 1.0 and \
            max(r.y for r in pts) - min(r.y for r in pts) < 1.0:
        conv.info.append("WARNING: all coordinates look like longitude/latitude in degrees. "
                         "ArchSurv needs projected coordinates in metres (e.g. EPSG:31256) - "
                         "export projected coordinates from the device or reproject in QGIS.")
    return conv


def read_any(path, fmt="auto", order="PENZD", as4_pad=True, stations=True,
             as4_only=False, **gsi_options):
    """Read any supported file and apply the common rules (_finish).
    gsi_options (code_blocks, polar, station, hi, hr) go to the GSI reader."""
    with open(path, "r", encoding="latin-1", newline=None) as fh:
        lines = fh.read().splitlines()
    if lines and lines[0].startswith("\u00ef\u00bb\u00bf"):   # UTF-8 byte order mark
        lines[0] = lines[0][3:]
    if fmt == "auto":
        fmt = detect_format(lines, path)
    if fmt == "gsi":
        conv = convert_lines(lines, as4_pad=as4_pad, **gsi_options)
    elif fmt == "idx":
        conv = read_idx(lines)
    elif fmt == "sdr33":
        conv = read_sdr33(lines)
    elif fmt == "nikon":
        conv = read_nikon_raw(lines)
    elif fmt == "rw5":
        conv = read_rw5(lines)
    else:
        conv = read_text(lines, order=order)
    return _finish(conv, as4_pad=as4_pad, stations=stations, as4_only=as4_only)


def summary_text(conv, src_name=""):
    s = conv.stats
    out = []
    head = "%s: %s, %d line(s) read" % (src_name or "file", conv.fmt, s["lines"])
    if conv.fmt == "Leica GSI":
        head += " (%d GSI16, %d GSI8)" % (s["gsi16"], s["gsi8"])
    out.append(head)
    out.append("  points written: %d%s" % (s["points"], " (of which %d computed from angles/distances)"
                                           % s["polar"] if s["polar"] else ""))
    if s["stations"]:
        out.append("  station records: %d" % s["stations"])
    if s["code_blocks"]:
        out.append("  code lines (41): %d" % s["code_blocks"])
    for note in conv.info:
        out.append("  " + note)
    if s["skipped"]:
        out.append("  skipped lines: %d" % s["skipped"])
    if conv.warnings:
        out.append("  warnings:")
        for w in conv.warnings:
            out.append("    " + w)
    return "\n".join(out)

# --- END AS4RAW CORE ---

# =========================================================================
# AS4Field
# =========================================================================
import argparse
import base64
import collections
import datetime
import functools
import hashlib
import importlib
import io
import json
import queue
import secrets
import shutil
import socket
import sqlite3
import struct
import subprocess
import sys
import threading
import time
import traceback
import unicodedata
import urllib.request
import webbrowser
import xml.etree.ElementTree as ET
import zipfile
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, parse_qsl, urlencode, urlparse

AS4FV_VERSION = "0.13.0-beta"
DEFAULT_UI_PORT = 47460


# -------------------------------------------------------------------------
# ArchSurv rules - the same as AS4IMPORT in AS4CAD (AS4:parse-id,
# AS4:category, AS4:split-runs, AS4:free-geom-id, AS4:posthole-radius)
# -------------------------------------------------------------------------
SHAPE_NAMES = {
    "00": "Section nail", "01": "Height point", "02": "Polyline", "03": "Polygon",
    "06": "Posthole", "33": "Closed polyline", "51": "Sample point", "52": "Sample polyline",
    "53": "Sample polygon", "61": "Posthole", "71": "Find point", "72": "Find polyline",
    "73": "Find polygon", "81": "3D marker", "91": "Fixed point", "92": "Trench polyline",
    "93": "Trench polygon",
}
CATEGORY = {}
for _t in ("01", "51", "71", "81", "91"):
    CATEGORY[_t] = "point"
for _t in ("61", "06"):
    CATEGORY[_t] = "posthole"
for _t in ("00", "02", "33", "52", "72", "92"):
    CATEGORY[_t] = "line"
for _t in ("03", "53", "73", "93"):
    CATEGORY[_t] = "polygon"
POINT_KIND = {"01": "height", "51": "sample", "71": "find", "81": "marker", "91": "fixed"}

FIND_MATERIAL = dict(zip("ABCDEFGHIJKLMNO", (
    "undeclared", "metal", "coin", "stone object", "silex", "iron", "glass", "homo",
    "animal bones", "architectural ceramics", "ceramics", "burnt daub", "mortar", "slag",
    "organic")))
FIND_MATERIAL["Z"] = "misc"
SAMPLE_METHOD = dict(zip("ABCDEFGHIJ", (
    "undeclared sample", "brick sample", "C14 sample", "dendro sample", "soil bulk sample",
    "soil block sample", "soil core sample", "soil monolith sample", "soil Kubiena sample",
    "soil waterlogged sample")))


RX_AS4 = re.compile(r"^(\d{4,6})([A-Za-z])(\d{2})(\d{3,6})$")


def parse_as4(pid):
    """-> dict or None. Feature: leading zeros dropped, padded to 4 digits."""
    m = RX_AS4.match(pid or "")
    if not m or m.group(3) not in CATEGORY:
        return None
    feat = str(int(m.group(1))).rjust(4, "0")
    letter, shp, seqs = m.group(2).upper(), m.group(3), m.group(4)
    detail = ""
    if shp == "71":
        detail = FIND_MATERIAL.get(letter, "")
    elif shp == "51":
        detail = SAMPLE_METHOD.get(letter, "")
    return {"feature": feat, "fdigits": m.group(1), "letter": letter, "shape": shp,
            "seq": int(seqs), "seqlen": len(seqs), "category": CATEGORY[shp],
            "shape_name": SHAPE_NAMES.get(shp, "Type " + shp), "detail": detail,
            "key": feat + letter + shp, "prefix": pid[:len(pid) - len(seqs)]}


def station_id(pid):
    """Digits with at least one '.', '-' or '_' (AS4:station-id-p)."""
    return bool(pid) and all(c.isdigit() or c in ".-_" for c in pid) and any(c in ".-_" for c in pid)


def norm_code(code):
    c = (code or "").replace(" ", "")
    return c if c else "---"


def posthole_radius(letter):
    i = ord(letter.upper()) - 65
    if i < 0 or i > 25:
        i = 0
    return (i + 1) / 200.0


def free_geom_id(gid, taken):
    pre, st, own = gid[:-3], gid[-2:], ord(gid[-3]) - 65
    for i in range(1, 26):
        cand = pre + chr(65 + (own + i) % 26) + st
        if cand not in taken:
            return cand
    return None


def _fnum(v):
    try:
        return float(v)
    except (TypeError, ValueError):
        return 0.0


def synthesize(rows, taken=None):
    """ArchSurv rows [pid, x, y, z, code] -> plan in survey coordinates.
    Returns {'items': [...], 'info': [per row], 'bounds': [..], 'counts': {...}}.
    Items: line  {k:'line', g, s, closed, p:[[x,y,z]..], f, rows:[..]}
           hole  {k:'hole', x, y, z, r, g, s, row}
           point {k:'pt', t:kind, x, y, z, row, lab}"""
    taken = set(taken or ())
    items, info = [], []
    elev = {}
    parsed = []
    for i, row in enumerate(rows):
        pid = row[0]
        x, y, z = _fnum(row[1]), _fnum(row[2]), _fnum(row[3])
        st = station_id(pid)
        d = None if st else parse_as4(pid)
        if d:
            e = elev.setdefault(d["feature"], [z, z])
            e[0], e[1] = max(e[0], z), min(e[1], z)
        parsed.append((pid, x, y, z, row[4] if len(row) > 4 else "", st, d))
    groups = collections.OrderedDict()
    runs_last = {}
    counts = collections.Counter()
    for i, (pid, x, y, z, _code, st, d) in enumerate(parsed):
        notes = []
        kind = "other"
        nxt = ""
        if st:
            kind = "station"
            items.append({"k": "pt", "t": "station", "x": x, "y": y, "z": z, "row": i, "lab": pid})
        elif d is None:
            notes.append("no ArchSurv point ID - not drawn by AS4CAD")
            items.append({"k": "pt", "t": "other", "x": x, "y": y, "z": z, "row": i, "lab": pid})
        else:
            kind = d["category"]
            nxt = d["prefix"] + str(d["seq"] + 1).rjust(d["seqlen"], "0")
            if kind == "point":
                t = POINT_KIND[d["shape"]]
                lab = {"height": "%.2f" % z, "sample": "sample_%d" % d["seq"], "find": "find_%d" % d["seq"],
                       "marker": "%d_%d" % (int(d["feature"]), d["seq"]), "fixed": "fix_%d" % d["seq"]}[t]
                items.append({"k": "pt", "t": t, "x": x, "y": y, "z": z, "row": i, "lab": lab})
            elif kind == "posthole":
                items.append({"k": "hole", "x": x, "y": y, "z": z, "r": posthole_radius(d["letter"]),
                              "g": d["feature"] + d["letter"] + d["shape"], "s": d["shape"], "row": i})
                items.append({"k": "pt", "t": "height", "x": x, "y": y, "z": z, "row": i, "lab": "%.2f" % z})
            else:
                items.append({"k": "pt", "t": "vertex", "x": x, "y": y, "z": z, "row": i, "lab": pid})
                if d["shape"] == "00":
                    items.append({"k": "pt", "t": "nail", "x": x, "y": y, "z": z, "row": i,
                                  "lab": "sec_%d_%d" % (int(d["feature"]), d["seq"])})
                key = d["key"]
                groups.setdefault(key, []).append((d["seq"], x, y, z, i, d))
                last = runs_last.get(key)
                word = "polygon" if kind == "polygon" else "line"
                if last is None:
                    notes.append("new %s %s" % (word, key))
                elif d["seq"] <= last:
                    notes.append("%s again: new %s (no. %d after %d)" % (key, word, d["seq"], last))
                elif d["seq"] > last + 1:
                    notes.append("gap: no. %d follows %d" % (d["seq"], last))
                runs_last[key] = d["seq"]
            counts[kind] += 1
        info.append({"kind": kind, "notes": notes, "next": nxt,
                     "id": {k: d[k] for k in ("feature", "letter", "shape", "seq", "seqlen", "shape_name",
                                              "detail", "key", "category")} if d else None})
    # runs and geom_IDs exactly like AS4IMPORT
    plan = []
    for key, pts in groups.items():
        runs, cur, prev = [], [], None
        for p in pts:
            if prev is not None and p[0] <= prev:
                runs.append(cur)
                cur = []
            cur.append(p)
            prev = p[0]
        if cur:
            runs.append(cur)
        for j, run in enumerate(runs):
            if len(run) < 2:
                plan.append([run, "", key])
            elif j == 0 and key not in taken:
                taken.add(key)
                plan.append([run, key, key])
            else:
                plan.append([run, None, key])
    for run, gid, key in plan:
        if gid is None:
            gid = free_geom_id(key, taken) or key
            taken.add(gid)
        if len(run) < 2:
            continue
        run = sorted(run, key=lambda p: p[0])
        d = run[0][5]
        closed = (d["category"] == "polygon" or d["shape"] == "33") and len(run) >= 3
        e = elev.get(d["feature"], [0, 0])
        items.append({"k": "line", "g": gid, "s": d["shape"], "closed": closed,
                      "p": [[p[1], p[2], p[3]] for p in run], "f": d["feature"],
                      "rows": [p[4] for p in run], "maxH": e[0], "minH": e[1], "code": norm_code(parsed[run[0][4]][4])})
        counts["geom"] += 1
        for p in run:
            info[p[4]]["geom"] = gid
    xs = [p[1] for p in parsed]
    ys = [p[2] for p in parsed]
    bounds = [min(xs), min(ys), max(xs), max(ys)] if xs else None
    return {"items": items, "info": info, "bounds": bounds, "counts": dict(counts), "elev": elev, "taken": sorted(taken)}


# -------------------------------------------------------------------------
# Raw data of any instrument -> ArchSurv rows, read by the AS4RAW core
# (convert_lines, read_sdr33, read_nikon_raw, read_rw5, read_text, read_idx)
# and finished with the same rules (_finish), so the list is always what
# AS4RAW makes from the same file.
# -------------------------------------------------------------------------
RAW_EXT = {"gsi": ".gsi", "sdr33": ".sdr", "nikon": ".raw", "rw5": ".rw5", "text": ".txt", "idx": ".idx"}
FORMAT_LABEL = {"gsi": "Leica GSI", "idx": "Leica IDX", "sdr33": "Sokkia/Topcon SDR33", "nikon": "Nikon RAW",
                "rw5": "Carlson RW5", "text": "Text (CSV/TXT)", "list": "ArchSurv point list"}


def read_text_lines(path, with_encoding=False):
    with open(path, "rb") as fh:
        data = fh.read()
    if data.startswith(b"\xef\xbb\xbf"):
        data = data[3:]
    for enc in ("utf-8", "cp1252", "latin-1"):
        try:
            text = data.decode(enc)
            break
        except UnicodeDecodeError:
            continue
    return (text.splitlines(), enc) if with_encoding else text.splitlines()


def is_as4_list(path, lines):
    if os.path.basename(path).lower().endswith("_as4.csv"):
        return True
    for l in lines:
        if l.strip():
            return l.strip().lower().replace(";", ",").startswith("point_id,")
    return False


def format_of(path, lines):
    ext = os.path.splitext(path)[1].lower()
    if ext in (".gsi", ".gs1", ".gs16"):
        return "gsi"
    if ext in (".csv", ".txt", ".asc") and is_as4_list(path, lines):
        return "list"
    if ext == ".sdr":
        return "sdr33"
    if ext == ".rw5":
        return "rw5"
    if ext == ".idx":
        return "idx"
    return detect_format(lines, path) if lines else {".raw": "nikon"}.get(ext, "text")


def convert_raw(fmt, lines, code_blocks="before", polar=False, station=None, hi=0.0,
                stations=True, text_order="PENZD"):
    """-> (rows, notes). rows: [{row: [pid,x,y,z,code], line: raw line number
    (1-based), block: index of the measurement within that line, source}]"""
    if fmt == "gsi":
        if code_blocks == "auto" or polar == "auto":
            conv = convert_lines(lines, polar=polar, code_blocks=code_blocks, station=station, hi=hi)
        else:
            conv = GsiConverter(code_blocks=code_blocks, station=station, hi=hi, polar=polar)
            for no, block in split_blocks(lines):
                conv.feed(block, no)
    elif fmt == "idx":
        conv = read_idx(lines)
    elif fmt == "sdr33":
        conv = read_sdr33(lines)
    elif fmt == "nikon":
        conv = read_nikon_raw(lines)
    elif fmt == "rw5":
        conv = read_rw5(lines)
    else:
        conv = read_text(lines, order=text_order)
    # which measurement of its raw line each record is - counted before
    # placeholders are dropped, so it still points at the right block
    per_line = collections.Counter()
    where = {}
    for r in conv.records:
        where[id(r)] = per_line[r.line_no]
        per_line[r.line_no] += 1
    _finish(conv, as4_pad=True, stations=stations, as4_only=False)
    rows = []
    for r in conv.records:
        rows.append({"row": [_clean(r.pid), _f3(r.x), _f3(r.y), _f3(r.z), _clean(r.code) or "---"],
                     "line": r.line_no, "block": where.get(id(r), 0), "source": r.source})
    notes = []
    for w in conv.warnings:
        notes.append(w.replace("(setup/control measurement in a file with 81-83)",
                               "(angles only: a setup or control measurement)"))
    notes += [i for i in conv.info if not i.startswith("codes:")]
    return rows, notes


def read_as4_csv(path):
    """ArchSurv point list -> rows [pid, x, y, z, code] (separator , ; or tab)."""
    rows = []
    for ln in read_text_lines(path):
        s = ln.strip()
        if not s:
            continue
        sep = "," if s.count(",") >= 3 else (";" if s.count(";") >= 3 else ("\t" if s.count("\t") >= 3 else None))
        parts = [p.strip() for p in (s.split(sep) if sep else s.split())]
        if len(parts) < 4:
            continue
        try:
            float(parts[1]), float(parts[2]), float(parts[3])
        except ValueError:
            continue                      # header
        rows.append([parts[0], parts[1], parts[2], parts[3], parts[4] if len(parts) > 4 else "---"])
    return rows


def _write_atomic(path, text, encoding):
    tmp = path + ".tmp"
    with open(tmp, "w", encoding=encoding, newline="") as fh:
        fh.write(text)
        fh.flush()
        try:
            os.fsync(fh.fileno())
        except OSError:
            pass
    os.replace(tmp, path)


def write_as4_list(path, rows):
    _write_atomic(path, "point_ID,x,y,z,code\n" + "".join(",".join(r) + "\n" for r in rows), "utf-8")


# -------------------------------------------------------------------------
# Corrections in the raw line of each format
# -------------------------------------------------------------------------
def _check_value(v, what):
    v = (v or "").strip()
    if not v or any(c.isspace() for c in v) or "," in v:
        raise ValueError("%s: without spaces or commas" % what)
    return v


def _edit_gsi(line, block, field, value):
    toks = line.split(" ")
    # blocks as split_blocks cuts them: a new one starts at word 11 or 41
    cuts = [0]
    for i, tok in enumerate(toks):
        if i > 0:
            w = parse_word(tok)
            if w is not None and w.wi in ("11", "41"):
                cuts.append(i)
    cuts.append(len(toks))
    segs = [(cuts[k], cuts[k + 1]) for k in range(len(cuts) - 1)]
    with11 = [(a, b) for a, b in segs if any((parse_word(t) or GsiWord("", "", "+", "", "")).wi == "11" for t in toks[a:b])]
    if block >= len(with11):
        raise ValueError("measurement not found in the raw data")
    start, end = with11[block]
    i11 = [i for i in range(start, end) if parse_word(toks[i]) is not None and parse_word(toks[i]).wi == "11"][0]
    width = len(parse_word(toks[i11]).data)
    if field == "id" and len(value) > width:
        # leading zeros of the feature number come back on reading (restore_as4_id)
        short = value.lstrip("0")
        if len(short) <= width and restore_as4_id(short.rjust(width, "0")) == value:
            value = short
    if len(value) > width:
        raise ValueError("%s is longer than the %d characters of this GSI file" % (value, width))
    if field == "id":
        star = "*" if toks[i11].startswith("*") else ""
        core = toks[i11][len(star):]
        toks[i11] = star + core[:7] + value.rjust(width, "0")
        return " ".join(toks)
    for i in range(start, end):
        w = parse_word(toks[i])
        if w is not None and w.wi == "71":
            star = "*" if toks[i].startswith("*") else ""
            core = toks[i][len(star):]
            toks[i] = star + core[:7] + value.rjust(len(w.data), "0")
            return " ".join(toks)
    # the measurement's own code (word 71) always wins over code lines
    j = end
    while j > start and toks[j - 1] == "":
        j -= 1
    toks.insert(j, "71....+" + value.rjust(width, "0"))
    return " ".join(toks)


def _sdr_field(raw, i, value):
    if len(value) > 16:
        raise ValueError("%s is longer than the 16 characters of an SDR33 field" % value)
    raw = raw.ljust(20 + 16 * i)
    return raw[:4 + 16 * i] + value.ljust(16) + raw[20 + 16 * i:]


def _edit_sdr33(line, field, value):
    raw = line.rstrip("\r\n")
    rt = raw[:2]
    if field == "id":
        i = {"02": 0, "08": 0, "09": 1}.get(rt)
    else:
        i = {"02": 5, "08": 4, "09": 5}.get(rt)
    if i is None:
        raise ValueError("this SDR33 record cannot be changed")
    return _sdr_field(raw, i, value).rstrip()


def _edit_nikon(line, field, value):
    f = line.strip().split(",")
    rt = f[0].strip().upper()
    if field == "id":
        if len(f) < 2:
            raise ValueError("no point number in this record")
        f[1] = value
        return ",".join(f)
    if rt in ("UP", "MP", "CC", "RE"):
        k = 6
    elif rt in ("SS", "CP"):
        off = 1 if rt == "CP" else 0
        n = len(f) - off
        if n >= 8:
            k = 7 + off
        elif n == 7 and ":" not in f[6 + off]:
            k = 6 + off
        else:
            k = 7 + off
    else:
        raise ValueError("this Nikon record has no code")
    while len(f) <= k:
        f.append("")
    f[k] = value
    return ",".join(f)


def _edit_rw5(line, field, value):
    parts = line.strip().split(",")
    rt = parts[0].strip().upper()
    if field == "id":
        key = {"SS": "FP", "TR": "FP", "SP": "PN", "OC": "OP"}.get(rt)
        if not key:
            raise ValueError("this RW5 record cannot be changed")
        for i, p in enumerate(parts[1:], 1):
            if p.strip().upper().startswith(key):
                parts[i] = key + value
                return ",".join(parts)
        raise ValueError("point number not found in the RW5 record")
    for i, p in enumerate(parts[1:], 1):
        if p.strip().startswith("--"):
            parts[i] = "--" + value
            return ",".join(parts)
    return ",".join(parts + ["--" + value])


def _text_layout(lines, upto, order):
    """Columns of line number upto (1-based) as read_text takes them: from a
    header row above it, otherwise by the column order (PENZD, PNEZD)."""
    for line in lines[:upto - 1]:
        t = line.strip()
        if not t:
            continue
        parts = _split_text(t)
        if len(parts) >= 3 and sum(_num(p) is None for p in parts) >= 3:
            low = [p.lower() for p in parts]
            m = {}
            for role, names in _HEAD.items():
                for i, h in enumerate(low):
                    if h in names and i not in m.values():
                        m[role] = i
                        break
            if "e" in m and "n" in m:
                return m
    return {"pid": 0, "e": order.index("E"), "n": order.index("N"), "z": 3, "code": 4}


def _edit_text(line, use, field, value):
    col = use.get({"id": "pid", "code": "code"}.get(field, field))
    if col is None:
        raise ValueError("this file has no %s column" % {"id": "point", "e": "east (X)", "n": "north (Y)", "z": "height"}.get(field, field))
    raw = line.rstrip("\r\n")

    def put(old):
        q = old.strip()
        return ('"%s"' % value) if len(q) >= 2 and q[0] == q[-1] == '"' else value
    for d in ("\t", ";", "|", ","):
        parts = raw.split(d)
        # tabs: empty fields do not count (as _split_text reads them)
        real = [i for i, p in enumerate(parts) if p.strip() != ""] if d == "\t" else list(range(len(parts)))
        if len(real) > 1:
            if col < len(real):
                parts[real[col]] = put(parts[real[col]])
            else:
                parts += [""] * (col - len(real)) + [value]
            return d.join(parts)
    toks = list(re.finditer(r"\S+", raw))
    if col < len(toks):
        t = toks[col]
        return raw[:t.start()] + put(t.group()) + raw[t.end():]
    return raw + " " * max(1, col - len(toks) + 1) + value


# -------------------------------------------------------------------------
# The survey being measured or checked. For instrument data the raw file is
# the source; the point list NAME_as4.csv (named as AS4RAW names it) is made
# from it after every change. Corrections change the raw file itself.
# -------------------------------------------------------------------------
class Dataset(object):
    def __init__(self, path, opts, fmt=None):
        self.path = os.path.abspath(path)
        self.opts = opts
        lines, self.enc = read_text_lines(self.path, True) if os.path.exists(self.path) else ([], "latin-1")
        if self.enc == "utf-8" and all(ord(c) < 128 for l in lines for c in l):
            self.enc = "latin-1"           # plain ASCII: written as AS4RAW reads it
        self.fmt = fmt or format_of(self.path, lines)
        base = os.path.splitext(self.path)[0]
        self.csv_path = self.path if self.fmt == "list" else base + "_as4.csv"
        self.name = os.path.basename(base)
        self.folder = os.path.dirname(self.path)
        self.raw = []
        self.rows = []
        self.notes = []
        self.history = []
        self.version = 0
        self.plan = None
        self.others = {}          # find and sample numbers of the other days (see mark_numbers)
        self._raw_fh = None

    @property
    def kind(self):
        return self.fmt

    def load(self):
        if os.path.exists(self.path):
            if self.fmt == "list":
                self.rows = [{"row": r, "line": 0, "block": 0, "source": "list"} for r in read_as4_csv(self.path)]
            else:
                self.raw = [l.rstrip("\r\n") for l in read_text_lines(self.path)]
                self.raw = [l for l in self.raw]
                while self.raw and not self.raw[-1].strip():
                    self.raw.pop()
        self.rebuild(write_csv=self.fmt != "list" and any(l.strip() for l in self.raw))

    def convert_opts(self):
        o = self.opts
        polar = {"coords": False, "polar": True}.get(o.get("output"), "auto")
        station = None
        if polar is True and str(o.get("station_e", "")).strip() and str(o.get("station_n", "")).strip():
            station = (float(str(o["station_e"]).replace(",", ".")), float(str(o["station_n"]).replace(",", ".")),
                       float(str(o.get("station_h") or 0).replace(",", ".")))
        hi = float(str(o.get("station_hi") or 0).replace(",", ".")) if polar is True else 0.0
        return dict(code_blocks=o.get("code_blocks", "before"), polar=polar, station=station, hi=hi,
                    stations=o.get("stations", True), text_order=o.get("text_order", "PENZD"))

    def rebuild(self, write_csv=True):
        if self.fmt != "list":
            self.rows, self.notes = convert_raw(self.fmt, self.raw, **self.convert_opts())
            if write_csv:
                self.write_csv()
        self.replan()

    def replan(self):
        self._mark_manual()
        self.plan = synthesize([r["row"] for r in self.rows])
        mark_numbers(self.rows, self.plan["info"], self.opts.get("num_scope", "all"), self.others)
        self.version += 1

    def write_csv(self):
        write_as4_list(self.csv_path, [r["row"] for r in self.rows])

    def write_raw(self):
        text = "".join(l + "\r\n" for l in self.raw)
        tmp = self.path + ".tmp"
        with open(tmp, "w", encoding=self.enc, errors="replace", newline="") as fh:
            fh.write(text)
            fh.flush()
            try:
                os.fsync(fh.fileno())
            except OSError:
                pass
        os.replace(tmp, self.path)

    # -- live -----------------------------------------------------------------
    def append_raw(self, line):
        """A line from the instrument: kept at once, then converted.
        Returns the rows that are new."""
        if self.fmt == "list":
            raise ValueError("measurements are recorded into instrument data, not into a point list")
        if self._raw_fh is None:
            os.makedirs(self.folder, exist_ok=True)
            self._raw_fh = open(self.path, "a", encoding=self.enc, newline="", errors="replace")
        self._raw_fh.write(line + "\r\n")
        self._raw_fh.flush()
        try:
            os.fsync(self._raw_fh.fileno())
        except OSError:
            pass
        self.raw.append(line)
        before = [r["row"] for r in self.rows]
        self.rows, self.notes = convert_raw(self.fmt, self.raw, **self.convert_opts())
        now = [r["row"] for r in self.rows]
        if now[:len(before)] == before and os.path.exists(self.csv_path) and os.path.getsize(self.csv_path) > 0:
            new = now[len(before):]
            if new:
                with open(self.csv_path, "a", encoding="utf-8", newline="") as fh:
                    fh.write("".join(",".join(r) + "\n" for r in new))
                    fh.flush()
                    try:
                        os.fsync(fh.fileno())
                    except OSError:
                        pass
        else:
            new = now[len(before):] if len(now) > len(before) else []
            self.write_csv()
        self.replan()
        return new

    def close(self):
        if self._raw_fh:
            try:
                self._raw_fh.close()
            except OSError:
                pass
            self._raw_fh = None

    # -- corrections --------------------------------------------------------------
    def _remember(self):
        # state before a correction; the third value (set after it) is how many
        # raw lines there were then - lines measured later survive an undo
        self.history.append([list(self.raw), [dict(r, row=list(r["row"])) for r in self.rows], None])
        del self.history[:-50]

    def _remember_done(self):
        if self.history:
            self.history[-1][2] = len(self.raw)

    def _save(self):
        self.close()
        if self.fmt == "list":
            self.write_csv()
            self.replan()
        else:
            self.write_raw()
            self.rebuild()
        self._remember_done()

    def _edit_line(self, index, field, value):
        """The raw line of measurement index with the new ID or code -> (line number, new line)."""
        r = self.rows[index]
        if self.fmt == "idx":
            raise ValueError("IDX files are read only here - correct the point list or the data in the instrument")
        ln = r["line"] - 1
        line = self.raw[ln]
        if self.fmt == "gsi":
            new = _edit_gsi(line, r["block"], field, value)
        elif self.fmt == "sdr33":
            new = _edit_sdr33(line, field, value)
        elif self.fmt == "nikon":
            new = _edit_nikon(line, field, value)
        elif self.fmt == "rw5":
            new = _edit_rw5(line, field, value)
        else:
            new = _edit_text(line, self._columns(r["line"]), field, value)
        return ln, new

    def _columns(self, line):
        return _text_layout(self.raw, line, self.opts.get("text_order") or "PENZD")

    # -- points entered by hand (GSI): marked as keyboard input in words 81-83 ---------------------
    def _mark_manual(self):
        """row['manual'] = True for GSI points whose coordinates were entered by
        hand (input mode 1 in the GSI word info of 81/82/83)."""
        if self.fmt != "gsi":
            return
        cache = {}
        for r in self.rows:
            ln = r.get("line", 0) - 1
            if not (0 <= ln < len(self.raw)):
                continue
            if ln not in cache:
                cache[ln] = [parse_line(b) for _, b in split_blocks([self.raw[ln]]) if "11" in parse_line(b)]
            blocks = cache[ln]
            w = blocks[r["block"]] if r["block"] < len(blocks) else {}
            r["manual"] = bool(w.get("81") is not None and w["81"].info[2:3] == "1")

    def add_vertex(self, run, pos, x, y, z=None):
        """A vertex entered by hand between run[pos-1] and run[pos] (run: the row
        indices of a line or polygon in vertex order; pos == len(run): after the
        last one). It goes right after the previous vertex, in a GSI file marked as
        keyboard input; the following numbers of the run move up by one where
        needed. Height (if none is given): between the two neighbours. One undo
        step. -> (ID, height, row, how many numbers moved up)"""
        self._can_move()
        if not (1 <= pos <= len(run)):
            raise ValueError("no place for a vertex there")
        prev = self.rows[run[pos - 1]]
        nxt = self.rows[run[pos]] if pos < len(run) else None
        m = RX_AS4.match(prev["row"][0])
        if not m:
            raise ValueError("%s is not an ArchSurv ID" % prev["row"][0])
        width, seq = len(m.group(4)), int(m.group(4))
        if len(str(seq + 1)) > width:
            raise ValueError("the numbers of this line run out")
        new_id = m.group(1) + m.group(2) + m.group(3) + str(seq + 1).rjust(width, "0")
        changes = []
        mn = RX_AS4.match(nxt["row"][0]) if nxt else None
        if mn and int(mn.group(4)) <= seq + 1:          # no gap: the rest of the run moves up by one
            for k in run[pos:]:
                mk = RX_AS4.match(self.rows[k]["row"][0])
                if not mk:
                    continue
                q = str(int(mk.group(4)) + 1)
                if len(q) > len(mk.group(4)):
                    raise ValueError("the numbers of this line run out (%s)" % self.rows[k]["row"][0])
                changes.append((k, "id", mk.group(1) + mk.group(2) + mk.group(3) + q.rjust(len(mk.group(4)), "0")))
        if z is None:                                    # between the neighbours, by distance along the segment
            za = _fnum(prev["row"][3])
            zb = _fnum(nxt["row"][3]) if nxt else 0.0
            z = za or zb
            if za and zb:
                ax, ay, bx, by = float(prev["row"][1]), float(prev["row"][2]), float(nxt["row"][1]), float(nxt["row"][2])
                L = math.hypot(bx - ax, by - ay)
                z += (zb - za) * (0.5 if L == 0 else max(0.0, min(1.0, ((x - ax) * (bx - ax) + (y - ay) * (by - ay)) / (L * L))))
        row = [new_id, "%.3f" % x, "%.3f" % y, "%.3f" % z, prev["row"][4]]
        expect = [list(r["row"]) for r in self.rows]
        for k, f, v in changes:
            expect[k][0] = v
        self._remember()
        try:
            for k, f, v in changes:
                if self.fmt == "list":
                    self.rows[k]["row"][0] = v
                else:
                    ln, line = self._edit_line(k, f, v)
                    self.raw[ln] = line
            if self.fmt == "list":
                at = run[pos - 1] + 1
                self.rows.insert(at, {"row": row, "line": 0, "block": 0, "source": "list"})
            else:
                at = self._insert_raw(prev, row, x, y, z, expect)
        except Exception:
            raw, rows, _ = self.history.pop()
            self.raw, self.rows = raw, rows
            self.replan()
            raise
        self._save()
        return new_id, z, at, len(changes)

    def _insert_raw(self, prev, row, x, y, z, expect):
        """The new measurement as a line right after that of prev; if that takes code lines from their
        measurement (codes 'after' or detected), after those code lines. -> its row"""
        base, spots, j = list(self.raw), [prev["line"]], prev["line"]
        if self.fmt == "gsi":
            line = self._gsi_vertex(prev, row, x, y, z)
        else:
            line, use = base[j - 1], self._columns(j)
            for f, v in zip(("pid", "e", "n", "z"), row):
                line = _edit_text(line, use, f, v)
        while j < len(base) and self.fmt == "gsi" and _code_only(base[j]):
            j += 1
        for at in dict.fromkeys(spots + [j]):
            self.raw = base[:at] + [line] + base[at:]
            rows = [r["row"] for r in convert_raw(self.fmt, self.raw, **self.convert_opts())[0]]
            for i, r in enumerate(rows):
                if r[0] == row[0] and rows[:i] + rows[i + 1:] == expect:
                    return i
        raise ValueError("the point could not be added without changing other measurements "
                         "(check 'The instrument sends' and 'Code lines')")

    def _gsi_vertex(self, prev, row, x, y, z):
        """A GSI line for a vertex entered by hand, shaped like the measurement of prev."""
        blocks = [b for _, b in split_blocks([self.raw[prev["line"] - 1]])]
        w = [parse_line(b) for b in blocks if "11" in parse_line(b)][prev["block"]]
        if not all(k in w for k in ("81", "82", "83")):
            raise ValueError("the neighbouring measurement has no coordinates (81-83) to copy the format from - "
                             "switch the instrument to a mask with coordinates")
        star = "*" if w["11"].raw.startswith("*") else ""
        width = len(w["11"].data)

        def coord(src, v):
            txt = str(int(round(abs(v) * LENGTH_DIVISOR.get(src.unit, 1000.0))))
            if len(txt) > len(src.data):
                raise ValueError("coordinate does not fit into this GSI file")
            return src.wi + src.info[:2] + "1" + src.info[3:] + ("-" if v < 0 else "+") + txt.rjust(len(src.data), "0")      # input mode 1: entered by hand
        pid = row[0]
        if len(pid) > width:
            short = pid.lstrip("0")
            if len(short) <= width and restore_as4_id(short.rjust(width, "0")) == pid:
                pid = short
        if len(pid) > width:
            raise ValueError("%s does not fit into the %d characters of this GSI file" % (pid, width))
        toks = [star + w["11"].wi + w["11"].info + "+" + pid.rjust(width, "0"), coord(w["81"], x), coord(w["82"], y), coord(w["83"], z)]
        if row[4] and row[4].strip("-"):
            toks.append("71....+" + row[4].rjust(width, "0"))
        return " ".join(toks) + " "

    # -- moving points (drag in edit mode) ------------------------------------------------------
    def _gsi_words(self, line, block, values, by_hand):
        """Writes lengths {word: value} into measurement no. block of a GSI line; by_hand marks them
        as keyboard input. -> (line, words found)"""
        toks = line.split(" ")
        cuts = [0]
        for i, tok in enumerate(toks):
            if i > 0:
                w = parse_word(tok)
                if w is not None and w.wi in ("11", "41"):
                    cuts.append(i)
        cuts.append(len(toks))
        segs = [(cuts[k], cuts[k + 1]) for k in range(len(cuts) - 1)]
        with11 = [(a, b) for a, b in segs if any((parse_word(t) or GsiWord("", "", "+", "", "")).wi == "11" for t in toks[a:b])]
        if block >= len(with11):
            raise ValueError("measurement not found in the raw data")
        a, b = with11[block]
        done = set()
        for i in range(a, b):
            w = parse_word(toks[i])
            if w is None or w.wi not in values:
                continue
            v = values[w.wi]
            div = LENGTH_DIVISOR.get(w.unit, 1000.0)
            txt = str(int(round(abs(v) * div)))
            if len(txt) > len(w.data):
                raise ValueError("coordinate does not fit into this GSI file")
            star = "*" if toks[i].startswith("*") else ""
            toks[i] = star + w.wi + w.info[:2] + ("1" if by_hand else w.info[2:3]) + w.info[3:] + ("-" if v < 0 else "+") + txt.rjust(len(w.data), "0")
            done.add(w.wi)
        return " ".join(toks), done

    def _gsi_move(self, line, block, x, y, z):
        line, done = self._gsi_words(line, block, {"81": x, "82": y, "83": z}, True)
        if done != {"81", "82", "83"}:
            raise ValueError("this measurement has no coordinates (words 81-83) - it can only be moved when the "
                             "instrument sends coordinates")
        return line

    def reflector(self, i):
        """The reflector height written with measurement i (GSI word 87), or None."""
        r = self.rows[i]
        if self.fmt != "gsi" or r.get("source") == "station":
            return None
        blocks = [parse_line(b) for _, b in split_blocks([self.raw[r["line"] - 1]]) if "11" in parse_line(b)]
        w = blocks[r["block"]].get("87") if r["block"] < len(blocks) else None
        return w.length() if w is not None else None

    def shift_heights(self, idx, dz, hr=None):
        """Measured with a wrong reflector height: the heights of idx change by dz, as one undo step;
        hr: the right reflector height, written where the file has one (GSI word 87)."""
        if self.fmt not in ("gsi", "list", "text"):
            raise ValueError("heights can be corrected in GSI files, point lists and text coordinate files")
        want = [_fnum(r["row"][3]) for r in self.rows]
        for i in idx:
            want[i] += dz
        values = {} if hr is None else {"87": hr}
        self._remember()
        try:
            for i in idx:
                r, z = self.rows[i], want[i]
                ln = r["line"] - 1
                if self.fmt == "list":
                    r["row"][3] = "%.3f" % z
                elif self.fmt == "gsi":
                    self.raw[ln], _ = self._gsi_words(self.raw[ln], r["block"], dict(values, **{"83": z}), False)
                else:
                    self.raw[ln] = _edit_text(self.raw[ln], self._columns(r["line"]), "z", "%.3f" % z)
        except Exception:
            raw, rows, _ = self.history.pop()
            self.raw, self.rows = raw, rows
            raise
        self._save()
        got = [_fnum(r["row"][3]) for r in self.rows]
        if len(got) != len(want) or any(abs(a - b) > 0.0015 for a, b in zip(got, want)):
            self.undo()
            raise ValueError("these heights are computed from the angles and the file has no reflector height (word 87) - nothing changed")

    def _can_move(self):
        if self.fmt not in ("gsi", "list", "text"):
            raise ValueError("points can be moved or added in GSI files, point lists and text files with coordinates")

    def _move_raw(self, i, x, y, z):
        """New coordinates for measurement i (z None: its height stays). GSI: words 81-83, marked as
        keyboard input; point lists and text files: their columns."""
        r = self.rows[i]
        if r.get("source") == "station":
            raise ValueError("a station cannot be moved")
        z = z if z is not None else _fnum(r["row"][3])
        if self.fmt == "list":
            r["row"][1:4] = ["%.3f" % v for v in (x, y, z)]
            return
        ln = r["line"] - 1
        if self.fmt == "gsi":
            self.raw[ln] = self._gsi_move(self.raw[ln], r["block"], x, y, z)
        else:
            for f, v in (("e", x), ("n", y), ("z", z)):
                self.raw[ln] = _edit_text(self.raw[ln], self._columns(r["line"]), f, "%.3f" % v)

    def edit_point(self, i, values):
        """Several values of one measurement as one undo step: {id, code, x, y, z}."""
        texts = [(f, _check_value(values[f], w)) for f, w in (("id", "point ID"), ("code", "code")) if values.get(f) is not None]
        self.move_many([(i, values["x"], values["y"], values["z"])] if values.get("x") is not None else [], [(i, f, v) for f, v in texts])

    def move_many(self, moves, texts=()):
        """Points moved by hand, one undo step: [(index, x, y, z)]; texts: IDs and codes changed with it."""
        if not moves and not texts:
            return
        if moves:
            self._can_move()
        self._remember()
        try:
            for i, f, v in texts:
                if self.fmt == "list":
                    self.rows[i]["row"][0 if f == "id" else 4] = v
                else:
                    ln, line = self._edit_line(i, f, v)
                    self.raw[ln] = line
            for i, x, y, z in moves:
                self._move_raw(i, x, y, z)
        except Exception:
            raw, rows, _ = self.history.pop()
            self.raw, self.rows = raw, rows
            raise
        self._save()
        for i, x, y, z in moves:
            r = self.rows[i]["row"] if i < len(self.rows) else None
            if r is None or abs(_fnum(r[1]) - x) > 0.002 or abs(_fnum(r[2]) - y) > 0.002 or z is not None and abs(_fnum(r[3]) - z) > 0.002:
                self.undo()
                raise ValueError("this point is computed from its angles ('The instrument sends: Angles + distance') - "
                                 "its coordinates cannot be changed")

    def edit_many(self, changes):
        """Several corrections as one step (one undo): [(index, 'id'|'code', value)]."""
        self.move_many([], [(i, f, _check_value(v, "point ID" if f == "id" else "code")) for i, f, v in changes])

    def delete_many(self, indices):
        """Discards several measurements as one step (one undo): whole layers,
        several lines or polygons. Checks that exactly these go and nothing else."""
        idx = sorted(set(int(i) for i in indices))
        if not idx:
            return
        for i in idx:
            if not (0 <= i < len(self.rows)):
                raise ValueError("measurement not found")
            if self.rows[i].get("source") == "station":
                raise ValueError("a station cannot be discarded - the measurements after it depend on it")
        if self.fmt == "idx":
            raise ValueError("IDX files can be read, not changed")
        keep_rows = [list(r["row"]) for k, r in enumerate(self.rows) if k not in set(idx)]
        self._remember()
        try:
            if self.fmt == "list":
                for i in reversed(idx):
                    del self.rows[i]
            else:
                # from the end of the file backwards, later blocks of a line first: earlier line numbers stay valid
                for i in sorted(idx, key=lambda k: (self.rows[k]["line"], self.rows[k]["block"]), reverse=True):
                    self._delete_raw(self.rows[i])
        except Exception:
            raw, rows, _ = self.history.pop()
            self.raw, self.rows = raw, rows
            raise
        self._save()
        if [list(r["row"]) for r in self.rows] != keep_rows:
            self.undo()
            raise ValueError("the measurements could not be discarded without changing others (code lines?) - nothing changed")
        return len(idx)

    def _delete_raw(self, r):
        ln = r["line"] - 1
        drop = set()
        if self.fmt == "gsi":
            blocks = split_blocks([self.raw[ln]])
            with11 = [b for _, b in blocks if "11" in parse_line(b)]
            if len(blocks) > 1 and len(with11) > 1:
                keep, k = [], -1
                for _, b in blocks:
                    if "11" in parse_line(b):
                        k += 1
                        if k == r["block"]:
                            continue
                    keep.append(b)
                self.raw[ln] = " ".join(keep)
            else:
                drop.add(ln)
                mode = self.opts.get("code_blocks", "before")
                # a code line that belongs only to this measurement goes with it
                if mode in ("before", "auto"):
                    j = ln - 1
                    while j >= 0 and _code_only(self.raw[j]):
                        drop.add(j)
                        j -= 1
                if mode == "after":
                    j = ln + 1
                    while j < len(self.raw) and _code_only(self.raw[j]):
                        drop.add(j)
                        j += 1
        else:
            drop.add(ln)
        self.raw = [l for i, l in enumerate(self.raw) if i not in drop]

    def undo(self):
        if not self.history:
            raise ValueError("nothing to undo")
        raw, rows, n_after = self.history.pop()
        self.close()
        if self.fmt == "list":
            self.rows = rows
            self.write_csv()
            self.replan()
        else:
            later = self.raw[n_after:] if n_after is not None else []
            self.raw = raw + later
            self.write_raw()
            self.rebuild()


def _code_only(line):
    w = parse_line(line)
    return "41" in w and "11" not in w


# -------------------------------------------------------------------------
# Background data: DXF, Shapefile (also zipped), GeoPackage, GeoJSON, KML/KMZ,
# GPX, ArchSurv point lists and GSI files. Everything becomes one "layer":
#   {name, kind, crs, subs:[{name,color,n,on}], f:[feature..], bounds}
#   feature: ["P", sub, [x,y], label] | ["L", sub, [x,y,x,y..]] |
#            ["A", sub, [[ring], [ring]..]] | ["T", sub, [x,y], text, height, rot]
# -------------------------------------------------------------------------
PALETTE = ["#d1495b", "#00798c", "#edae49", "#30638e", "#8f2d56", "#66a182", "#d17a22", "#6a4c93",
           "#2e86ab", "#a23b72", "#3b8b5a", "#c1666b", "#4f6d7a", "#b08401", "#5d4e9e", "#1b998b"]
SUB_ATTRS = ("LAY_TXT", "LAYER_NAME", "LAYER", "Layer", "layer", "CAT_TXT", "CATEGORY", "F_KLASSE",
             "KLASSE", "TYPE", "Type", "type", "CLASS", "class", "NAME", "Name", "name")
LABEL_ATTRS = ("GNR", "TEXT", "Text", "text", "LABEL", "Label", "label", "NAME", "Name", "name", "ID", "id")


def _r(v):
    return round(float(v), 3)


class LayerBuilder(object):
    def __init__(self, name, kind):
        self.name, self.kind = name, kind
        self.subs = collections.OrderedDict()
        self.colors = {}
        self.f = []
        self.minx = self.miny = float("inf")
        self.maxx = self.maxy = float("-inf")
        self.crs = ""
        self.note = ""
        self.zn = self.zh = 0
        self.zmin, self.zmax = float("inf"), float("-inf")

    def sub(self, name, color=None):
        name = str(name) if name not in (None, "") else "(none)"
        if name not in self.subs:
            self.subs[name] = len(self.subs)
            self.colors[name] = color or PALETTE[(len(self.subs) - 1) % len(PALETTE)]
        return self.subs[name]

    def _ext(self, xs, ys):
        if xs:
            self.minx, self.maxx = min(self.minx, min(xs)), max(self.maxx, max(xs))
            self.miny, self.maxy = min(self.miny, min(ys)), max(self.maxy, max(ys))

    # heights: a vertex "has a height" if it carries a Z value other than 0
    def _zs(self, pts):
        zs = [(p[2] if len(p) > 2 else None) for p in pts]
        for z in zs:
            self.zn += 1
            if z is not None and z == z and z != 0:
                self.zh += 1
                self.zmin, self.zmax = min(self.zmin, z), max(self.zmax, z)
        return [None if z is None or z != z else round(float(z), 3) for z in zs] if any(z is not None for z in zs) else None

    def point(self, sub, x, y, label=None, z=None):
        self._ext([x], [y])
        zs = self._zs([(x, y, z)])
        c = [_r(x), _r(y)] if zs is None or zs[0] is None else [_r(x), _r(y), zs[0]]
        self.f.append(["P", sub, c, label] if label else ["P", sub, c])

    def line(self, sub, pts):
        if len(pts) < 2:
            if pts:
                p = pts[0]
                self.point(sub, p[0], p[1], None, p[2] if len(p) > 2 else None)
            return
        xs = [p[0] for p in pts]
        ys = [p[1] for p in pts]
        self._ext(xs, ys)
        flat = []
        for p in pts:
            flat += [_r(p[0]), _r(p[1])]
        zs = self._zs(pts)
        self.f.append(["L", sub, flat, zs] if zs else ["L", sub, flat])

    def polygon(self, sub, rings):
        out, zout = [], []
        for ring in rings:
            if len(ring) < 2:
                continue
            self._ext([p[0] for p in ring], [p[1] for p in ring])
            flat = []
            for p in ring:
                flat += [_r(p[0]), _r(p[1])]
            out.append(flat)
            zout.append(self._zs(ring))
        if out:
            self.f.append(["A", sub, out, zout] if any(zout) else ["A", sub, out])

    def text(self, sub, x, y, text, h, rot):
        text = (text or "").strip()
        if not text:
            return
        self._ext([x], [y])
        self.f.append(["T", sub, [_r(x), _r(y)], text, round(float(h or 0), 3), round(float(rot or 0), 2)])

    def result(self):
        counts = collections.Counter(f[1] for f in self.f)
        subs = [{"name": n, "color": self.colors[n], "n": counts.get(i, 0), "on": True}
                for n, i in self.subs.items()]
        b = [self.minx, self.miny, self.maxx, self.maxy] if self.f else None
        return {"name": self.name, "kind": self.kind, "crs": self.crs, "note": self.note,
                "subs": subs, "f": self.f, "bounds": b,
                "z": {"n": self.zn, "h": self.zh, "min": self.zmin if self.zh else None, "max": self.zmax if self.zh else None}}


# ---- DXF -------------------------------------------------------------------------
ACI_BASE = {1: "#ff0000", 2: "#ffff00", 3: "#00ff00", 4: "#00ffff", 5: "#0000ff", 6: "#ff00ff",
            7: "fg", 8: "#808080", 9: "#c0c0c0"}


def aci_color(n):
    n = abs(int(n or 7))
    if n in ACI_BASE:
        return ACI_BASE[n]
    if 250 <= n <= 255:
        g = int(51 + (n - 250) * 40.8)
        return "#%02x%02x%02x" % (g, g, g)
    if 10 <= n <= 249:
        hue = ((n - 10) // 10) * 15 / 360.0
        sub = (n - 10) % 10
        val = (1.0, 1.0, 0.8, 0.8, 0.6, 0.6, 0.5, 0.5, 0.3, 0.3)[sub]
        sat = 1.0 if sub % 2 == 0 else 0.5
        import colorsys
        r, g, b = colorsys.hsv_to_rgb(hue, sat, val)
        return "#%02x%02x%02x" % (int(r * 255), int(g * 255), int(b * 255))
    return "fg"


def _dxf_tags(path):
    with open(path, "rb") as fh:
        head = fh.read(22)
    if head.startswith(b"AutoCAD Binary DXF"):
        raise ValueError("binary DXF - save it as ASCII DXF")
    lines = read_text_lines(path)
    tags = []
    i = 0
    n = len(lines) - 1
    while i < n:
        try:
            code = int(lines[i].strip())
        except ValueError:
            i += 1
            continue
        tags.append((code, lines[i + 1].strip() if code not in (1, 3) else lines[i + 1].rstrip()))
        i += 2
    return tags


def _affine_mul(a, b):
    # a, b: (a, b, c, d, e, f) for x' = a*x + c*y + e, y' = b*x + d*y + f
    return (a[0] * b[0] + a[2] * b[1], a[1] * b[0] + a[3] * b[1],
            a[0] * b[2] + a[2] * b[3], a[1] * b[2] + a[3] * b[3],
            a[0] * b[4] + a[2] * b[5] + a[4], a[1] * b[4] + a[3] * b[5] + a[5])


def _apply(m, x, y):
    return (m[0] * x + m[2] * y + m[4], m[1] * x + m[3] * y + m[5])


IDENT = (1.0, 0.0, 0.0, 1.0, 0.0, 0.0)


def _arc_pts(cx, cy, r, a0, a1, full=False):
    if full:
        a0, a1 = 0.0, 360.0
    else:
        while a1 <= a0:
            a1 += 360.0
    n = max(4, int(math.ceil((a1 - a0) / 7.5)))
    return [(cx + r * math.cos(math.radians(a0 + (a1 - a0) * i / n)),
             cy + r * math.sin(math.radians(a0 + (a1 - a0) * i / n))) for i in range(n + 1)]


def _bulge_pts(p1, p2, b):
    if abs(b) < 1e-9:
        return [p2]
    th = 4 * math.atan(b)
    dx, dy = p2[0] - p1[0], p2[1] - p1[1]
    c = math.hypot(dx, dy)
    if c < 1e-12:
        return [p2]
    r = c / (2 * math.sin(th / 2))
    mx, my = (p1[0] + p2[0]) / 2, (p1[1] + p2[1]) / 2
    h = r * math.cos(th / 2)
    ux, uy = -dy / c, dx / c
    cx, cy = mx + ux * h, my + uy * h
    a0 = math.atan2(p1[1] - cy, p1[0] - cx)
    n = max(2, int(math.ceil(abs(th) / math.radians(7.5))))
    rr = abs(r)
    out = []
    for i in range(1, n + 1):
        a = a0 + th * i / n
        out.append((cx + rr * math.cos(a), cy + rr * math.sin(a)))
    out[-1] = p2
    return out


_MTEXT_CODES = re.compile(r"\\[ACcFfHhLlOoKkQqTtWw][^;\\{}]*;?|\\[{}\\]|[{}]")


def _mtext_clean(t):
    t = t.replace("\\P", " ").replace("\\~", " ")
    t = re.sub(r"\\S([^;]*);", lambda m: m.group(1).replace("^", "/"), t)
    t = _MTEXT_CODES.sub("", t)
    return t.replace("%%c", "Ø").replace("%%d", "°").replace("%%p", "±").strip()


def _split_entities(tags, start, stop_names):
    """tags from start up to a 0-tag in stop_names -> (entities, index)."""
    ents = []
    i = start
    cur = None
    while i < len(tags):
        code, val = tags[i]
        if code == 0:
            if val in stop_names:
                if cur:
                    ents.append(cur)
                return ents, i
            if cur:
                ents.append(cur)
            cur = [val, []]
        elif cur is not None:
            cur[1].append((code, val))
        i += 1
    if cur:
        ents.append(cur)
    return ents, i


def _g(tags, code, default=None):
    for c, v in tags:
        if c == code:
            return v
    return default


def _gf(tags, code, default=0.0):
    v = _g(tags, code)
    try:
        return float(v) if v is not None else default
    except ValueError:
        return default


def read_dxf(path):
    tags = _dxf_tags(path)
    lb = LayerBuilder(os.path.basename(path), "dxf")
    layer_color, layer_off = {}, set()
    blocks = {}
    entities = []
    i = 0
    while i < len(tags):
        code, val = tags[i]
        if code == 0 and val == "SECTION" and i + 1 < len(tags):
            name = tags[i + 1][1]
            if name == "TABLES":
                ents, i = _split_entities(tags, i + 2, ("ENDSEC",))
                for typ, t in ents:
                    if typ == "LAYER":
                        ln = _g(t, 2, "0")
                        col = int(_gf(t, 62, 7))
                        layer_color[ln] = aci_color(col)
                        if col < 0 or int(_gf(t, 70, 0)) & 1:
                            layer_off.add(ln)
            elif name == "BLOCKS":
                ents, i = _split_entities(tags, i + 2, ("ENDSEC",))
                cur = None
                for typ, t in ents:
                    if typ == "BLOCK":
                        cur = {"base": (_gf(t, 10), _gf(t, 20)), "bz": _gf(t, 30), "ents": []}
                        blocks[_g(t, 2, "")] = cur
                    elif typ == "ENDBLK":
                        cur = None
                    elif cur is not None:
                        cur["ents"].append((typ, t))
            elif name == "ENTITIES":
                entities, i = _split_entities(tags, i + 2, ("ENDSEC",))
        i += 1

    def sub_for(layer):
        return lb.sub(layer, layer_color.get(layer, "fg"))

    def walk(ents, m, inh_layer, depth, zt=(1.0, 0.0)):
        # zt: heights inside blocks, z' = z * zt[0] + zt[1]
        def Z(z):
            return z * zt[0] + zt[1]

        def P3(mat, x, y, z):
            a, b = _apply(mat, x, y)
            return (a, b, Z(z))
        k = 0
        while k < len(ents):
            typ, t = ents[k]
            k += 1
            layer = _g(t, 8, "0")
            if layer == "0" and inh_layer:
                layer = inh_layer
            mm = m
            if _gf(t, 230, 1.0) < 0:
                mm = _affine_mul(m, (-1.0, 0.0, 0.0, 1.0, 0.0, 0.0))
            try:
                if typ == "LINE":
                    a = P3(m, _gf(t, 10), _gf(t, 20), _gf(t, 30))
                    b = P3(m, _gf(t, 11), _gf(t, 21), _gf(t, 31))
                    lb.line(sub_for(layer), [a, b])
                elif typ == "LWPOLYLINE":
                    pts, bul = [], []
                    for c, v in t:
                        if c == 10:
                            pts.append([float(v), 0.0])
                            bul.append(0.0)
                        elif c == 20 and pts:
                            pts[-1][1] = float(v)
                        elif c == 42 and bul:
                            bul[-1] = float(v)
                    closed = int(_gf(t, 70, 0)) & 1
                    el = _gf(t, 38)
                    lb.line(sub_for(layer), [P3(mm, p[0], p[1], el) for p in _poly_with_bulges(pts, bul, closed)])
                elif typ == "POLYLINE":
                    pts, bul, zz = [], [], []
                    flags = int(_gf(t, 70, 0))
                    el = _gf(t, 30)
                    while k < len(ents) and ents[k][0] in ("VERTEX", "SEQEND"):
                        vt, vtags = ents[k]
                        k += 1
                        if vt == "SEQEND":
                            break
                        vf = int(_gf(vtags, 70, 0))
                        if vf & 128 and not vf & 64:
                            continue                  # polyface face record
                        pts.append([_gf(vtags, 10), _gf(vtags, 20)])
                        bul.append(_gf(vtags, 42, 0.0))
                        zz.append(_gf(vtags, 30))
                    if not flags & 16 and not flags & 64:
                        if flags & 8:            # 3D polyline: a height per vertex
                            q = [P3(m, p[0], p[1], zz[j]) for j, p in enumerate(pts)]
                            if flags & 1 and q:
                                q.append(q[0])
                            lb.line(sub_for(layer), q)
                        else:
                            lb.line(sub_for(layer), [P3(mm, p[0], p[1], el) for p in _poly_with_bulges(pts, bul, flags & 1)])
                elif typ in ("CIRCLE", "ARC"):
                    cx, cy, r = _gf(t, 10), _gf(t, 20), _gf(t, 40)
                    pts = _arc_pts(cx, cy, r, _gf(t, 50), _gf(t, 51), typ == "CIRCLE")
                    el = _gf(t, 30)
                    lb.line(sub_for(layer), [P3(mm, p[0], p[1], el) for p in pts])
                elif typ == "ELLIPSE":
                    cx, cy = _gf(t, 10), _gf(t, 20)
                    mx, my = _gf(t, 11), _gf(t, 21)
                    ratio = _gf(t, 40, 1.0)
                    p0, p1 = _gf(t, 41, 0.0), _gf(t, 42, 2 * math.pi)
                    while p1 <= p0:
                        p1 += 2 * math.pi
                    n = max(8, int((p1 - p0) / math.radians(7.5)))
                    pts = []
                    for j in range(n + 1):
                        a = p0 + (p1 - p0) * j / n
                        pts.append((cx + mx * math.cos(a) - my * ratio * math.sin(a),
                                    cy + my * math.cos(a) + mx * ratio * math.sin(a)))
                    el = _gf(t, 30)
                    lb.line(sub_for(layer), [P3(m, p[0], p[1], el) for p in pts])
                elif typ == "SPLINE":
                    fx = [float(v) for c, v in t if c == 11]
                    fy = [float(v) for c, v in t if c == 21]
                    fz = [float(v) for c, v in t if c == 31]
                    if len(fx) >= 2 and len(fy) == len(fx):
                        pts = [(fx[j], fy[j], fz[j] if j < len(fz) else 0.0) for j in range(len(fx))]
                    else:
                        cxs = [float(v) for c, v in t if c == 10]
                        cys = [float(v) for c, v in t if c == 20]
                        czs = [float(v) for c, v in t if c == 30]
                        pts = [(cxs[j], cys[j], czs[j] if j < len(czs) else 0.0) for j in range(min(len(cxs), len(cys)))]
                    lb.line(sub_for(layer), [P3(m, *p) for p in pts])
                elif typ == "POINT":
                    x, y, z = P3(m, _gf(t, 10), _gf(t, 20), _gf(t, 30))
                    lb.point(sub_for(layer), x, y, None, z)
                elif typ in ("TEXT", "ATTRIB"):
                    if typ == "ATTRIB" and int(_gf(t, 70, 0)) & 1:
                        continue
                    al = int(_gf(t, 72, 0)) or int(_gf(t, 73 if typ == "TEXT" else 74, 0))
                    xk, yk = (11, 21) if al and _g(t, 11) is not None else (10, 20)
                    x, y = _apply(mm, _gf(t, xk), _gf(t, yk))
                    sc = math.hypot(m[0], m[1])
                    rot = _gf(t, 50) + math.degrees(math.atan2(m[1], m[0]))
                    lb.text(sub_for(layer), x, y, _mtext_clean(_g(t, 1, "")), _gf(t, 40, 1.0) * sc, rot)
                elif typ == "MTEXT":
                    txt = "".join(v for c, v in t if c == 3) + (_g(t, 1, "") or "")
                    x, y = _apply(mm, _gf(t, 10), _gf(t, 20))
                    rot = _gf(t, 50)
                    if _g(t, 11) is not None:
                        rot = math.degrees(math.atan2(_gf(t, 21), _gf(t, 11)))
                    sc = math.hypot(m[0], m[1])
                    lb.text(sub_for(layer), x, y, _mtext_clean(txt), _gf(t, 40, 1.0) * sc,
                            rot + math.degrees(math.atan2(m[1], m[0])))
                elif typ in ("SOLID", "TRACE", "3DFACE"):
                    pts = [(_gf(t, 10 + j), _gf(t, 20 + j), _gf(t, 30 + j if typ == "3DFACE" else 30)) for j in range(4)]
                    if typ != "3DFACE":
                        pts = [pts[0], pts[1], pts[3], pts[2]]
                    tm = m if typ == "3DFACE" else mm
                    lb.line(sub_for(layer), [P3(tm, *p) for p in pts + [pts[0]]])
                elif typ == "LEADER":
                    xs = [float(v) for c, v in t if c == 10]
                    ys = [float(v) for c, v in t if c == 20]
                    zs = [float(v) for c, v in t if c == 30]
                    lb.line(sub_for(layer), [P3(m, xs[j], ys[j], zs[j] if j < len(zs) else 0.0) for j in range(min(len(xs), len(ys)))])
                elif typ == "INSERT":
                    name = _g(t, 2, "")
                    blk = blocks.get(name)
                    attribs = []
                    if int(_gf(t, 66, 0)):
                        while k < len(ents) and ents[k][0] in ("ATTRIB", "SEQEND"):
                            if ents[k][0] == "SEQEND":
                                k += 1
                                break
                            attribs.append(ents[k])
                            k += 1
                    if blk is not None and depth < 8:
                        sx, sy = _gf(t, 41, 1.0), _gf(t, 42, 1.0)
                        rot = math.radians(_gf(t, 50))
                        ix, iy = _gf(t, 10), _gf(t, 20)
                        bx, by = blk["base"]
                        c, s = math.cos(rot), math.sin(rot)
                        local = (c * sx, s * sx, -s * sy, c * sy,
                                 ix - (c * sx * bx - s * sy * by), iy - (s * sx * bx + c * sy * by))
                        sz, iz, bz = _gf(t, 43, 1.0), _gf(t, 30), blk.get("bz", 0.0)
                        walk(blk["ents"], _affine_mul(mm, local), layer, depth + 1,
                             (zt[0] * sz, zt[0] * (iz - bz * sz) + zt[1]))
                    if attribs:
                        walk(attribs, m, layer, depth + 1, zt)
            except (ValueError, ZeroDivisionError, OverflowError):
                continue

    walk(entities, IDENT, None, 0)
    res = lb.result()
    for s in res["subs"]:
        if s["name"] in layer_off:
            s["on"] = False
    if not res["f"]:
        raise ValueError("no drawable objects found in the DXF")
    return res


def _poly_with_bulges(pts, bul, closed):
    if not pts:
        return []
    out = [tuple(pts[0])]
    n = len(pts)
    segs = n if closed else n - 1
    for j in range(segs):
        p1, p2 = tuple(pts[j]), tuple(pts[(j + 1) % n])
        out += _bulge_pts(p1, p2, bul[j] if j < len(bul) else 0.0)
    return out


# ---- coordinate systems named in .prj / GeoPackage / GeoJSON ----------------------
PRJ_NAMES = {
    "MGI_Austria_GK_West": 31254, "MGI_Austria_GK_Central": 31255, "MGI_Austria_GK_East": 31256,
    "MGI_Austria_GK_M28": 31257, "MGI_Austria_GK_M31": 31258, "MGI_Austria_GK_M34": 31259,
    "MGI_Austria_Lambert": 31287, "ETRS_1989_Austria_Lambert": 3416, "GCS_WGS_1984": 4326,
    "WGS_1984_Web_Mercator_Auxiliary_Sphere": 3857, "DHDN_3_Degree_Gauss_Zone_4": 31468,
    "DHDN_3_Degree_Gauss_Zone_3": 31467, "British_National_Grid": 27700, "RGF_1993_Lambert_93": 2154,
    "CH1903+_LV95": 2056, "CH1903_LV03": 21781, "GCS_ETRS_1989": 4258,
}


def epsg_from_wkt(wkt):
    if not wkt:
        return ""
    m = re.findall(r'AUTHORITY\["EPSG",\s*"?(\d+)"?\]\s*\]\s*$', wkt.strip())
    if m:
        return "EPSG:" + m[-1]
    m = re.search(r'ID\["EPSG",\s*(\d+)\]\s*\]\s*$', wkt.strip())
    if m:
        return "EPSG:" + m.group(1)
    name = re.match(r'\s*(?:PROJCS|GEOGCS|PROJCRS|GEOGCRS)\["([^"]+)"', wkt)
    if name:
        n = name.group(1).replace(" ", "_").replace("/", "")
        n = re.sub(r"_+", "_", n)
        if n in PRJ_NAMES:
            return "EPSG:%d" % PRJ_NAMES[n]
        u = re.match(r"(WGS_1984|ETRS_1989|ETRS89)_UTM_(?:Zone|zone)_(\d+)([NS]?)", n)
        if u:
            z = int(u.group(2))
            if u.group(1) == "WGS_1984":
                return "EPSG:%d" % ((32700 if u.group(3) == "S" else 32600) + z)
            return "EPSG:%d" % (25800 + z)
    return ""


# ---- attribute based sub-layers ------------------------------------------------------
def _pick_attr(records, cands, maxdistinct=80):
    if not records:
        return None
    keys = records[0].keys()
    for c in cands:
        if c in keys:
            vals = set(str(r.get(c)) for r in records)
            if 1 < len(vals) <= maxdistinct:
                return c
    return None


def _pick_label(records):
    if not records:
        return None
    keys = records[0].keys()
    for c in LABEL_ATTRS:
        if c in keys:
            return c
    return None


def _add_geom(lb, sub, gtype, coords, label=None):
    """GeoJSON-like geometry -> builder."""
    if coords is None:
        return
    if gtype == "Point":
        lb.point(sub, coords[0], coords[1], label, coords[2] if len(coords) > 2 else None)
    elif gtype == "MultiPoint":
        for c in coords:
            lb.point(sub, c[0], c[1], label, c[2] if len(c) > 2 else None)
    elif gtype == "LineString":
        lb.line(sub, coords)
    elif gtype == "MultiLineString":
        for c in coords:
            lb.line(sub, c)
    elif gtype == "Polygon":
        lb.polygon(sub, coords)
    elif gtype == "MultiPolygon":
        for c in coords:
            lb.polygon(sub, c)


def _features_to_layer(lb, feats, default_sub):
    """feats: [(props, gtype, coords)]"""
    props = [f[0] for f in feats]
    attr = _pick_attr(props, SUB_ATTRS)
    lab = _pick_label(props)
    if attr:
        lb.note = "grouped by %s" % attr
    for p, gtype, coords in feats:
        sub = lb.sub(p.get(attr) if attr else default_sub)
        label = None
        if lab and gtype in ("Point", "MultiPoint") and p.get(lab) not in (None, ""):
            label = str(p.get(lab))
        if gtype == "GeometryCollection":
            for g in coords or []:
                _add_geom(lb, sub, g.get("type"), g.get("coordinates"), label)
        else:
            _add_geom(lb, sub, gtype, coords, label)


# ---- Shapefile ---------------------------------------------------------------------
def _read_dbf(data, encoding):
    if not data or len(data) < 32:
        return []
    nrec = struct.unpack("<I", data[4:8])[0]
    hlen, rlen = struct.unpack("<HH", data[8:12])
    fields = []
    pos = 32
    while pos + 32 <= hlen and data[pos] != 0x0D:
        name = data[pos:pos + 11].split(b"\x00")[0].decode("latin-1")
        ftype = chr(data[pos + 11])
        flen = data[pos + 16]
        fields.append((name, ftype, flen))
        pos += 32
    out = []
    for r in range(nrec):
        off = hlen + r * rlen
        rec = data[off:off + rlen]
        if not rec or rec[:1] == b"*":
            out.append({})
            continue
        p = 1
        d = {}
        for name, ftype, flen in fields:
            raw = rec[p:p + flen]
            p += flen
            s = raw.decode(encoding, "replace").strip()
            if ftype in "NF" and s:
                try:
                    v = float(s)
                    s = int(v) if v.is_integer() and "." not in s else v
                except ValueError:
                    pass
            d[name] = s
        out.append(d)
    return out


def _read_shp_records(data):
    """-> [(gtype, coords)] in GeoJSON style (2D)."""
    out = []
    pos = 100
    n = len(data)
    while pos + 8 <= n:
        clen = struct.unpack(">i", data[pos + 4:pos + 8])[0] * 2
        rec = data[pos + 8:pos + 8 + clen]
        pos += 8 + clen
        if len(rec) < 4:
            out.append((None, None))
            continue
        st = struct.unpack("<i", rec[:4])[0]
        if st == 0:
            out.append((None, None))
        elif st in (1, 11, 21):
            x, y = struct.unpack("<2d", rec[4:20])
            out.append(("Point", [x, y, struct.unpack("<d", rec[20:28])[0]] if st == 11 else [x, y]))
        elif st in (8, 18, 28):
            npts = struct.unpack("<i", rec[36:40])[0]
            pts = [list(struct.unpack("<2d", rec[40 + 16 * i:56 + 16 * i])) for i in range(npts)]
            if st == 18:
                zb = 40 + 16 * npts + 16
                for i in range(npts):
                    pts[i].append(struct.unpack("<d", rec[zb + 8 * i:zb + 8 + 8 * i])[0])
            out.append(("MultiPoint", pts))
        elif st in (3, 13, 23, 5, 15, 25):
            nparts, npts = struct.unpack("<2i", rec[36:44])
            parts = list(struct.unpack("<%di" % nparts, rec[44:44 + 4 * nparts]))
            base = 44 + 4 * nparts
            pts = [list(struct.unpack("<2d", rec[base + 16 * i:base + 16 + 16 * i])) for i in range(npts)]
            if st in (13, 15):                    # Z values follow the points
                zb = base + 16 * npts + 16
                for i in range(npts):
                    pts[i].append(struct.unpack("<d", rec[zb + 8 * i:zb + 8 + 8 * i])[0])
            rings = [pts[parts[i]:(parts[i + 1] if i + 1 < nparts else npts)] for i in range(nparts)]
            if st in (3, 13, 23):
                out.append(("MultiLineString", rings))
            else:
                out.append(("Polygon", rings))           # outer and holes: drawn as rings
        else:
            out.append((None, None))
    return out


def read_shapefile(name, shp, dbf=None, prj=None, cpg=None):
    enc = "cp1252"
    if cpg:
        c = cpg.decode("latin-1").strip().lower()
        enc = {"utf8": "utf-8", "utf-8": "utf-8", "1252": "cp1252", "ansi 1252": "cp1252"}.get(c, c) or enc
        try:
            "".encode(enc)
        except LookupError:
            enc = "cp1252"
    recs = _read_shp_records(shp)
    attrs = _read_dbf(dbf, enc) if dbf else []
    lb = LayerBuilder(name, "shp")
    lb.crs = epsg_from_wkt(prj.decode("latin-1")) if prj else ""
    feats = []
    for i, (gt, co) in enumerate(recs):
        if gt:
            feats.append((attrs[i] if i < len(attrs) else {}, gt, co))
    _features_to_layer(lb, feats, os.path.splitext(name)[0])
    if not lb.f:
        raise ValueError("no shapes in %s" % name)
    return lb.result()


def read_shp_path(path):
    base = os.path.splitext(path)[0]

    def side(ext):
        for e in (ext, ext.upper()):
            p = base + e
            if os.path.exists(p):
                with open(p, "rb") as fh:
                    return fh.read()
        return None
    with open(path, "rb") as fh:
        shp = fh.read()
    return read_shapefile(os.path.basename(path), shp, side(".dbf"), side(".prj"), side(".cpg"))


def read_zip(path):
    layers = []
    with zipfile.ZipFile(path) as z:
        names = z.namelist()
        low = {n.lower(): n for n in names}
        for n in names:
            ln = n.lower()
            if ln.endswith(".shp"):
                b = ln[:-4]

                def side(ext):
                    k = low.get(b + ext)
                    return z.read(k) if k else None
                try:
                    layers.append(read_shapefile(os.path.basename(n), z.read(n), side(".dbf"), side(".prj"), side(".cpg")))
                except (ValueError, struct.error) as exc:
                    layers.append({"error": "%s: %s" % (n, exc)})
            elif ln.endswith((".dxf", ".geojson", ".json", ".kml", ".gpx", ".gpkg")):
                tmp = os.path.join(_tempdir(), os.path.basename(n))
                with open(tmp, "wb") as fh:
                    fh.write(z.read(n))
                try:
                    layers.extend(read_layers(tmp))
                except ValueError as exc:
                    layers.append({"error": "%s: %s" % (n, exc)})
    if not layers:
        raise ValueError("no Shapefile, DXF, GeoJSON, KML or GPX in the ZIP")
    return layers


_TMP = []


def _tempdir():
    if not _TMP:
        import tempfile
        _TMP.append(tempfile.mkdtemp(prefix="as4fv_"))
    return _TMP[0]


# ---- GeoJSON / KML / GPX ------------------------------------------------------------
def _has_geojson(gj):
    if isinstance(gj, list):
        return False
    return gj.get("type") in ("FeatureCollection", "Feature", "Point", "LineString", "Polygon", "MultiPoint",
                              "MultiLineString", "MultiPolygon", "GeometryCollection")


def read_geojson(path):
    with open(path, "rb") as fh:
        raw = fh.read()
    head = raw[:600].lstrip().lower()
    if not head:
        raise ValueError("the file is empty")
    if head.startswith((b"<!doctype", b"<html", b"<?xml", b"<")):
        raise ValueError("this is a web page (HTML/XML), not GeoJSON - probably the page of the dataset was saved "
                         "instead of the data. Use the download link of the data itself")
    try:
        gj = json.loads(raw.decode("utf-8-sig"))
    except (ValueError, UnicodeDecodeError) as exc:
        raise ValueError("not readable as JSON (%s)" % exc)
    if isinstance(gj, (dict, list)) and not _has_geojson(gj):
        if "@context" in raw[:4000].decode("utf-8", "replace") or "dcat" in raw[:4000].decode("utf-8", "replace").lower():
            raise ValueError("this JSON describes a dataset (Linked Data / DCAT metadata), it holds no map data - "
                             "use the download link of the data itself (GeoPackage, Shapefile, DXF, GeoJSON)")
        raise ValueError("this JSON is not GeoJSON (no Feature, FeatureCollection or geometry)")
    feats = []

    def add(obj, props):
        t = obj.get("type")
        if t == "FeatureCollection":
            for f in obj.get("features", []):
                add(f, None)
        elif t == "Feature":
            g = obj.get("geometry") or {}
            feats.append((obj.get("properties") or {}, g.get("type"),
                          g.get("geometries") if g.get("type") == "GeometryCollection" else g.get("coordinates")))
        elif t:
            feats.append((props or {}, t, obj.get("geometries") if t == "GeometryCollection" else obj.get("coordinates")))
    add(gj, {})
    lb = LayerBuilder(os.path.basename(path), "geojson")
    crs = ((gj.get("crs") or {}).get("properties") or {}).get("name", "")
    m = re.search(r"EPSG:+(\d+)", crs)
    if m:
        lb.crs = "EPSG:" + m.group(1)
    _features_to_layer(lb, feats, os.path.splitext(os.path.basename(path))[0])
    if not lb.f:
        raise ValueError("no geometries in the GeoJSON")
    res = lb.result()
    if not res["crs"]:
        b = res["bounds"]
        res["crs"] = "EPSG:4326" if b and -180 <= b[0] <= 180 and -90 <= b[1] <= 90 and b[2] <= 180 and b[3] <= 90 else ""
    return res


def _ns(tag):
    return tag.split("}", 1)[-1]


def _kml_coords(text):
    out = []
    for tok in (text or "").split():
        p = tok.split(",")
        if len(p) >= 2:
            try:
                out.append([float(p[0]), float(p[1])] + ([float(p[2])] if len(p) > 2 and p[2] else []))
            except ValueError:
                pass
    return out


def read_kml_bytes(data, name):
    root = ET.fromstring(data)
    lb = LayerBuilder(name, "kml")
    lb.crs = "EPSG:4326"

    def geoms(el, sub, label):
        tag = _ns(el.tag)
        if tag == "Point":
            for c in el.iter():
                if _ns(c.tag) == "coordinates":
                    for p in _kml_coords(c.text):
                        lb.point(sub, p[0], p[1], label, p[2] if len(p) > 2 else None)
        elif tag in ("LineString", "LinearRing"):
            for c in el:
                if _ns(c.tag) == "coordinates":
                    lb.line(sub, _kml_coords(c.text))
        elif tag == "Polygon":
            rings = []
            for c in el.iter():
                if _ns(c.tag) == "LinearRing":
                    for cc in c:
                        if _ns(cc.tag) == "coordinates":
                            rings.append(_kml_coords(cc.text))
            lb.polygon(sub, rings)
        else:
            for c in el:
                geoms(c, sub, label)

    def walk(el, folder):
        for c in el:
            tag = _ns(c.tag)
            if tag in ("Folder", "Document"):
                nm = folder
                for cc in c:
                    if _ns(cc.tag) == "name":
                        nm = (cc.text or "").strip() or folder
                        break
                walk(c, nm)
            elif tag == "Placemark":
                label = None
                for cc in c:
                    if _ns(cc.tag) == "name":
                        label = (cc.text or "").strip() or None
                sub = lb.sub(folder)
                for cc in c:
                    if _ns(cc.tag) in ("Point", "LineString", "LinearRing", "Polygon", "MultiGeometry"):
                        geoms(cc, sub, label)
    walk(root, os.path.splitext(name)[0])
    if not lb.f:
        raise ValueError("no placemarks in the KML")
    return lb.result()


def read_kml(path):
    with open(path, "rb") as fh:
        data = fh.read()
    if path.lower().endswith(".kmz") or data[:2] == b"PK":
        with zipfile.ZipFile(io.BytesIO(data)) as z:
            kmls = [n for n in z.namelist() if n.lower().endswith(".kml")]
            if not kmls:
                raise ValueError("no KML inside the KMZ")
            data = z.read(kmls[0])
    return read_kml_bytes(data, os.path.basename(path))


def read_gpx(path):
    root = ET.parse(path).getroot()
    lb = LayerBuilder(os.path.basename(path), "gpx")
    lb.crs = "EPSG:4326"

    def pt(el):
        p = [float(el.get("lon")), float(el.get("lat"))]
        for c in el:
            if _ns(c.tag) == "ele" and c.text:
                try:
                    p.append(float(c.text))
                except ValueError:
                    pass
        return p
    for el in root.iter():
        tag = _ns(el.tag)
        if tag == "wpt":
            name = None
            for c in el:
                if _ns(c.tag) == "name":
                    name = c.text
            q = pt(el)
            lb.point(lb.sub("waypoints"), q[0], q[1], name, q[2] if len(q) > 2 else None)
        elif tag == "trkseg":
            lb.line(lb.sub("tracks"), [pt(c) for c in el if _ns(c.tag) == "trkpt"])
        elif tag == "rte":
            lb.line(lb.sub("routes"), [pt(c) for c in el if _ns(c.tag) == "rtept"])
    if not lb.f:
        raise ValueError("no waypoints or tracks in the GPX")
    return lb.result()


# ---- GeoPackage ------------------------------------------------------------------------
def _wkb(buf, pos=0):
    """-> (gtype, coords, newpos) GeoJSON style."""
    bo = "<" if buf[pos] == 1 else ">"
    t = struct.unpack(bo + "I", buf[pos + 1:pos + 5])[0]
    pos += 5
    hasz = hasm = False
    if t & 0x80000000:
        hasz = True
    if t & 0x40000000:
        hasm = True
    if t & 0x20000000:
        pos += 4                                  # EWKB srid
    t &= 0x0FFFFFFF
    if t >= 3000:
        hasz = hasm = True
        t -= 3000
    elif t >= 2000:
        hasm = True
        t -= 2000
    elif t >= 1000:
        hasz = True
        t -= 1000
    dim = 2 + hasz + hasm
    fmt = bo + "%dd" % dim

    def pts(p):
        n = struct.unpack(bo + "I", buf[p:p + 4])[0]
        p += 4
        out = []
        for _ in range(n):
            v = struct.unpack(fmt, buf[p:p + 8 * dim])
            out.append([v[0], v[1], v[2]] if hasz else [v[0], v[1]])
            p += 8 * dim
        return out, p
    if t == 1:
        v = struct.unpack(fmt, buf[pos:pos + 8 * dim])
        return "Point", ([v[0], v[1], v[2]] if hasz else [v[0], v[1]]), pos + 8 * dim
    if t == 2:
        c, pos = pts(pos)
        return "LineString", c, pos
    if t == 3:
        n = struct.unpack(bo + "I", buf[pos:pos + 4])[0]
        pos += 4
        rings = []
        for _ in range(n):
            c, pos = pts(pos)
            rings.append(c)
        return "Polygon", rings, pos
    if t in (4, 5, 6, 7):
        n = struct.unpack(bo + "I", buf[pos:pos + 4])[0]
        pos += 4
        parts = []
        for _ in range(n):
            gt, c, pos = _wkb(buf, pos)
            parts.append((gt, c))
        if t == 7:
            return "GeometryCollection", [{"type": g, "coordinates": c} for g, c in parts], pos
        return {4: "MultiPoint", 5: "MultiLineString", 6: "MultiPolygon"}[t], [c for _, c in parts], pos
    raise ValueError("WKB type %d" % t)


def _gpkg_geom(blob):
    if blob is None or len(blob) < 8:
        return None, None
    b = bytes(blob)
    if b[:2] != b"GP":
        gt, c, _ = _wkb(b, 0)
        return gt, c
    flags = b[3]
    env = (flags >> 1) & 7
    size = 8 + {0: 0, 1: 32, 2: 48, 3: 48, 4: 64}.get(env, 0)
    if flags & 0x10:
        return None, None                          # empty
    gt, c, _ = _wkb(b, size)
    return gt, c


def read_gpkg(path):
    con = sqlite3.connect("file:%s?mode=ro" % path.replace("?", "%3f"), uri=True)
    try:
        cur = con.cursor()
        tables = cur.execute("SELECT c.table_name, g.column_name, g.srs_id FROM gpkg_contents c "
                             "JOIN gpkg_geometry_columns g ON g.table_name = c.table_name "
                             "WHERE c.data_type = 'features'").fetchall()
        if not tables:
            raise ValueError("no feature tables in the GeoPackage")
        lb = LayerBuilder(os.path.basename(path), "gpkg")
        crs = ""
        for tname, gcol, srs in tables:
            row = cur.execute("SELECT organization, organization_coordsys_id FROM gpkg_spatial_ref_sys WHERE srs_id=?",
                              (srs,)).fetchone()
            if row and row[0] and row[0].upper() == "EPSG" and not crs:
                crs = "EPSG:%d" % row[1]
            q = cur.execute('SELECT * FROM "%s"' % tname.replace('"', '""'))
            cols = [d[0] for d in q.description]
            gi = cols.index(gcol)
            feats = []
            for rec in q:
                gt, co = _gpkg_geom(rec[gi])
                if gt:
                    feats.append(({cols[i]: rec[i] for i in range(len(cols)) if i != gi}, gt, co))
            props = [f[0] for f in feats]
            attr = _pick_attr(props, SUB_ATTRS, 40)
            lab = _pick_label(props)
            for p, gt, co in feats:
                sub = lb.sub("%s: %s" % (tname, p.get(attr)) if attr else tname)
                label = str(p.get(lab)) if lab and gt in ("Point", "MultiPoint") and p.get(lab) not in (None, "") else None
                if gt == "GeometryCollection":
                    for g in co:
                        _add_geom(lb, sub, g["type"], g["coordinates"], label)
                else:
                    _add_geom(lb, sub, gt, co, label)
        lb.crs = crs
        if not lb.f:
            raise ValueError("the GeoPackage has no geometries")
        return lb.result()
    finally:
        con.close()


# ---- earlier ArchSurv data -------------------------------------------------------------------
def read_as4(path, opts=None):
    """Earlier survey data (any instrument format or an ArchSurv list) as a
    grey background plan."""
    lines = read_text_lines(path)
    fmt = format_of(path, lines)
    if fmt == "list":
        rows = read_as4_csv(path)
    else:
        rows = [r["row"] for r in convert_raw(fmt, lines, code_blocks="auto", polar="auto")[0]]
    if not rows:
        raise ValueError("no points found")
    plan = synthesize(rows)
    zs = [float(r[3]) for r in rows if _fnum(r[3]) != 0]
    return {"name": os.path.basename(path), "kind": "as4", "crs": "", "note": "%d points, %s" % (len(rows), FORMAT_LABEL.get(fmt, fmt)),
            "z": {"n": len(rows), "h": len(zs), "min": min(zs) if zs else None, "max": max(zs) if zs else None},
            "subs": [{"name": "ArchSurv plan", "color": "#7a8796", "n": len(plan["items"]), "on": True}],
            "f": [], "plan": {"items": plan["items"]}, "rows": rows, "bounds": plan["bounds"]}


def read_layers(path):
    """-> list of layers."""
    ext = os.path.splitext(path)[1].lower()
    if ext == ".dxf":
        return [read_dxf(path)]
    if ext == ".shp":
        return [read_shp_path(path)]
    if ext == ".zip":
        return read_zip(path)
    if ext in (".geojson", ".json"):
        return [read_geojson(path)]
    if ext in (".kml", ".kmz"):
        return [read_kml(path)]
    if ext == ".gpx":
        return [read_gpx(path)]
    if ext == ".gpkg":
        return [read_gpkg(path)]
    if ext in (".csv", ".txt", ".asc", ".gsi", ".gs1", ".gs16", ".sdr", ".raw", ".rw5", ".idx"):
        return [read_as4(path)]
    if ext == ".dwg":
        raise ValueError("DWG cannot be read - save it as DXF in your CAD")
    raise ValueError("unknown file type %s" % ext)


# ---- export: the four layers of AS4 Synthesis (AS4QGIS), same fields -------------------
POINTDATA_FIELDS = ["ID", "code", "shptype_n", "shptype", "point_prop", "find-nr.", "sample-nr.", "f_ma/s_me",
                    "contin-nr.", "point-ID", "x", "y", "z", "maxH", "minH", "maxHtemp", "minHtemp", "originfile",
                    "of_epsg", "IDstring", "ID_code", "code_ID"]
GEOM_FIELDS = ["ID", "code", "shptype", "maxH", "minH", "maxHtemp", "minHtemp", "originfile", "of_epsg",
               "IDstring", "ID_code", "code_ID", "geom_ID"]
VERTEX_FIELDS = ["point-ID", "x", "y", "z", "code", "ID", "shptype", "maxH", "minH", "maxHtemp", "minHtemp",
                 "originfile", "of_epsg", "IDstring", "ID_code", "code_ID"]
FIELD_TYPES = {"ID": "INTEGER", "shptype": "INTEGER", "find-nr.": "INTEGER", "sample-nr.": "INTEGER",
               "contin-nr.": "INTEGER", "x": "REAL", "y": "REAL", "z": "REAL", "maxH": "REAL", "minH": "REAL",
               "maxHtemp": "DATE", "minHtemp": "DATE"}
SHPTYPE_N = {"01": "height", "61": "height", "06": "height", "51": "sample", "71": "find", "81": "photogrammetry",
             "00": "section", "91": "fixed_point"}


def pseudo_date(h):
    """maxHtemp/minHtemp as in AS4CAD (AS4:pseudo-date): year = metres + 1000,
    month = 10-cm step + 1 (rounded to millimetres first), day 1."""
    if h is None:
        return None
    yr = 1000 + int(h)
    frac = int(math.floor((h - int(h)) * 1000.0 + 0.5))
    frac = min(max(frac, 0), 999)
    mo = min(frac // 100 + 1, 10)
    return "%d-%02d-01" % (yr, mo)


def _code3(code):
    c = (code or "").replace(" ", "")
    return "---" if c.strip("-") == "" else c


def extra_columns(cols, values, short=False):
    """Columns of the feature sheet or a database for an export -> (names, {feature: {name: text}},
    {column: name, where another was needed}). short: for Shapefiles, at most 10 plain letters."""
    taken, names = {f[:10].lower() if short else f.lower() for f in POINTDATA_FIELDS + GEOM_FIELDS + VERTEX_FIELDS + ["fid", "geom", "layer"]}, {}
    for c in cols:
        base = c.strip().replace('"', "'")
        if short:
            for a, b in zip("äöüÄÖÜß", ("ae", "oe", "ue", "Ae", "Oe", "Ue", "ss")):
                base = base.replace(a, b)
            base = re.sub(r"\W+", "_", unicodedata.normalize("NFKD", base).encode("ascii", "ignore").decode("ascii")).strip("_")[:10].strip("_") or "field"
        n, k = base, 2
        while n.lower() in taken:
            n, k = (base[:10 - len(str(k)) - 1] if short else base) + "_%d" % k, k + 1
        taken.add(n.lower())
        names[c] = n
    return list(names.values()), {f: {names[c]: v for c, v in e.items() if c in names and v} for f, e in values.items()}, {c: n for c, n in names.items() if c != n}


def synthesis_features(rows, plan, originfile, epsg, extra=None):
    """-> [(table, geometry type, coordinates xyz, properties)] in the order and
    with the fields of AS4 Synthesis: polygons (with the postholes), polylines,
    pointdata (with the posthole centres and stations), vertices.
    extra: {feature: {column: text}}, added to everything of the feature."""
    elev = plan.get("elev") or {}
    out = []

    def common(feat, code):
        e = elev.get(feat)
        mx, mn = (round(e[0], 3), round(e[1], 3)) if e else (None, None)
        return dict((extra or {}).get(int(feat), {}), **{
            "ID": int(feat), "code": code, "maxH": mx, "minH": mn, "maxHtemp": pseudo_date(mx),
            "minHtemp": pseudo_date(mn), "originfile": originfile, "of_epsg": epsg, "IDstring": feat,
            "ID_code": feat + "_" + code, "code_ID": code + "_" + feat})
    for it in plan["items"]:
        if it["k"] == "line":
            code = _code3(it.get("code"))
            p = dict(common(it["f"], code), shptype=int(it["s"]), geom_ID=it["g"])
            if it["closed"] and CATEGORY.get(it["s"]) == "polygon":
                out.append(("polygons", "Polygon", [it["p"] + [it["p"][0]]], p))
            elif it["closed"]:                       # 33: closed polyline
                out.append(("polylines", "LineString", it["p"] + [it["p"][0]], p))
            else:
                out.append(("polylines", "LineString", it["p"], p))
        elif it["k"] == "hole":
            row = rows[it["row"]]
            d = parse_as4(row[0])
            ring = [[it["x"] + it["r"] * math.cos(2 * math.pi * i / 32), it["y"] + it["r"] * math.sin(2 * math.pi * i / 32), it["z"]]
                    for i in range(32)]
            out.append(("polygons", "Polygon", [ring + [ring[0]]],
                        dict(common(d["feature"], _code3(row[4])), shptype=int(d["shape"]), geom_ID=it["g"])))
    for it in plan["items"]:
        if it["k"] != "pt" or it["t"] == "other":
            continue
        row = rows[it["row"]]
        d = parse_as4(row[0])
        code = _code3(row[4])
        if it["t"] == "station":
            p = {f: None for f in POINTDATA_FIELDS}
            p.update({"code": code, "shptype_n": "station_setup", "point-ID": row[0], "x": it["x"], "y": it["y"],
                      "z": it["z"], "originfile": originfile, "of_epsg": epsg})
            out.append(("pointdata", "Point", [it["x"], it["y"], it["z"]], p))
            continue
        base = common(d["feature"], code)
        if it["t"] == "vertex":
            if d["shape"] == "00":
                continue                              # section nails are point data
            p = {"point-ID": row[0], "x": it["x"], "y": it["y"], "z": it["z"], "shptype": int(d["shape"])}
            p.update(base)
            out.append(("vertices", "Point", [it["x"], it["y"], it["z"]], p))
            continue
        shp = d["shape"]
        p = dict(base)
        p.update({"shptype_n": SHPTYPE_N.get(shp, SHAPE_NAMES.get(shp, "")), "shptype": int(shp),
                  "point_prop": d["letter"] + shp,
                  "find-nr.": d["seq"] if shp == "71" else None, "sample-nr.": d["seq"] if shp == "51" else None,
                  "f_ma/s_me": d["detail"] if shp in ("51", "71") else "", "contin-nr.": d["seq"],
                  "point-ID": row[0], "x": it["x"], "y": it["y"], "z": it["z"]})
        out.append(("pointdata", "Point", [it["x"], it["y"], it["z"]], p))
    return out


def _tables(rows, plan, crs, originfile, extra):
    """{table: (geometry type, fields, [(coordinates, properties)])}, and the number of objects. extra: (columns, {feature: {column: text}})"""
    cols, values = extra or ([], {})
    feats = synthesis_features(rows, plan, originfile, crs or "", values)
    out = collections.OrderedDict((t, (gt, fields + cols, [])) for t, gt, fields in (
        ("polygons", "Polygon", GEOM_FIELDS), ("polylines", "LineString", GEOM_FIELDS), ("pointdata", "Point", POINTDATA_FIELDS), ("vertices", "Point", VERTEX_FIELDS)))
    for table, _, co, props in feats:
        out[table][2].append((co, props))
    return out, len(feats)


def export_geojson(path, rows, plan, crs, originfile="", extra=None):
    feats, cols = [], dict.fromkeys(extra[0] if extra else [], "")
    for table, gt, co, props in synthesis_features(rows, plan, originfile, crs or "", extra and extra[1]):
        p = dict({"layer": table}, **cols)
        p.update(props)
        feats.append({"type": "Feature", "properties": p, "geometry": {"type": gt, "coordinates": co}})
    gj = {"type": "FeatureCollection", "name": os.path.splitext(os.path.basename(path))[0], "features": feats}
    m = re.match(r"EPSG:(\d+)$", crs or "")
    if m:
        gj["crs"] = {"type": "name", "properties": {"name": "urn:ogc:def:crs:EPSG::%s" % m.group(1)}}
    with open(path, "w", encoding="utf-8") as fh:
        json.dump(gj, fh)
    return len(feats)


def _wkb_write(gt, co):
    if gt == "Point":
        return struct.pack("<BI3d", 1, 1001, *co[:3])
    if gt == "LineString":
        return struct.pack("<BII", 1, 1002, len(co)) + b"".join(struct.pack("<3d", *p[:3]) for p in co)
    if gt == "Polygon":
        b = struct.pack("<BII", 1, 1003, len(co))
        for ring in co:
            b += struct.pack("<I", len(ring)) + b"".join(struct.pack("<3d", *p[:3]) for p in ring)
        return b
    raise ValueError(gt)


def _qml_rules(kind, rules):
    """A QGIS style (rule based) for polygons ('fill') or polylines ('line'):
    one rule per layer colour, by geom_ID; everything else in grey."""
    from xml.sax.saxutils import quoteattr

    def rgb(c, a=255):
        return "%d,%d,%d,%d" % (int(c[1:3], 16), int(c[3:5], 16), int(c[5:7], 16), a)

    def sym(name, c):
        if kind == "fill":
            props = [("color", rgb(c, 70)), ("style", "solid"), ("outline_color", rgb(c)), ("outline_style", "solid"),
                     ("outline_width", "0.5"), ("outline_width_unit", "MM"), ("joinstyle", "round")]
            cls = "SimpleFill"
        else:
            props = [("line_color", rgb(c)), ("line_style", "solid"), ("line_width", "0.5"), ("line_width_unit", "MM"),
                     ("joinstyle", "round"), ("capstyle", "round")]
            cls = "SimpleLine"
        opts = "".join('<Option type="QString" name="%s" value="%s"/>' % (k, v) for k, v in props)
        pr = "".join('<prop k="%s" v="%s"/>' % (k, v) for k, v in props)
        return ('<symbol type="%s" name="%s" alpha="1" clip_to_extent="1" force_rhr="0"><layer class="%s" enabled="1" pass="0" '
                'locked="0"><Option type="Map">%s</Option>%s</layer></symbol>' % (kind, name, cls, opts, pr))
    rl, sy = [], []
    for i, (label, c, gids) in enumerate(rules):
        flt = '"geom_ID" IN (%s)' % ", ".join("'%s'" % g.replace("'", "''") for g in gids)
        rl.append('<rule key="r%d" symbol="%d" label=%s filter=%s/>' % (i, i, quoteattr(label), quoteattr(flt)))
        sy.append(sym(str(i), c))
    n = len(rules)
    rl.append('<rule key="else" symbol="%d" label="other" filter="ELSE"/>' % n)
    sy.append(sym(str(n), "#808080"))
    return ("<!DOCTYPE qgis PUBLIC 'http://mrcc.com/qgis.dtd' 'SYMBOLOGY-NG'>\n<qgis version=\"3.22.0\" styleCategories=\"Symbology\">"
            '<renderer-v2 type="RuleRenderer" symbollevels="0" enableorderby="0" forceraster="0"><rules key="root">%s</rules>'
            "<symbols>%s</symbols></renderer-v2></qgis>" % ("".join(rl), "".join(sy)))


def export_gpkg(path, rows, plan, crs, originfile="", styles=None, extra=None):
    """The four layers of AS4 Synthesis as one GeoPackage (3D geometries). extra: more columns, see _tables.
    styles: [(layer, '#rrggbb', [geom_ID])] -> QGIS default styles (layer_styles)
    for polygons and polylines, so the colours come along."""
    if os.path.exists(path):
        os.remove(path)
    m = re.match(r"EPSG:(\d+)$", crs or "")
    srs = int(m.group(1)) if m else -1
    tables, n = _tables(rows, plan, crs, originfile, extra)
    con = sqlite3.connect(path)
    try:
        c = con.cursor()
        c.execute("PRAGMA application_id = 1196444487")
        c.execute("PRAGMA user_version = 10200")
        c.execute("CREATE TABLE gpkg_spatial_ref_sys (srs_name TEXT NOT NULL, srs_id INTEGER PRIMARY KEY, "
                  "organization TEXT NOT NULL, organization_coordsys_id INTEGER NOT NULL, definition TEXT NOT NULL, description TEXT)")
        c.executemany("INSERT INTO gpkg_spatial_ref_sys VALUES (?,?,?,?,?,?)", [
            ("Undefined cartesian SRS", -1, "NONE", -1, "undefined", "undefined cartesian coordinate reference system"),
            ("Undefined geographic SRS", 0, "NONE", 0, "undefined", "undefined geographic coordinate reference system"),
            ("WGS 84 geodetic", 4326, "EPSG", 4326, 'GEOGCS["WGS 84",DATUM["WGS_1984",SPHEROID["WGS 84",6378137,298.257223563]],PRIMEM["Greenwich",0],UNIT["degree",0.0174532925199433],AUTHORITY["EPSG","4326"]]', "")])
        if srs > 0 and srs != 4326:
            c.execute("INSERT INTO gpkg_spatial_ref_sys VALUES (?,?,?,?,?,?)",
                      ("EPSG:%d" % srs, srs, "EPSG", srs, "undefined", "survey coordinate system"))
        c.execute("CREATE TABLE gpkg_contents (table_name TEXT NOT NULL PRIMARY KEY, data_type TEXT NOT NULL, "
                  "identifier TEXT UNIQUE, description TEXT DEFAULT '', last_change DATETIME NOT NULL DEFAULT "
                  "(strftime('%Y-%m-%dT%H:%M:%fZ','now')), min_x DOUBLE, min_y DOUBLE, max_x DOUBLE, max_y DOUBLE, srs_id INTEGER)")
        c.execute("CREATE TABLE gpkg_geometry_columns (table_name TEXT NOT NULL, column_name TEXT NOT NULL, "
                  "geometry_type_name TEXT NOT NULL, srs_id INTEGER NOT NULL, z TINYINT NOT NULL, m TINYINT NOT NULL, "
                  "CONSTRAINT pk_geom_cols PRIMARY KEY (table_name, column_name))")
        for table, (gt, fields, items) in tables.items():
            coldef = ", ".join('"%s" %s' % (f, FIELD_TYPES.get(f, "TEXT")) for f in fields)
            c.execute('CREATE TABLE "%s" (fid INTEGER PRIMARY KEY AUTOINCREMENT, geom %s, %s)' % (table, gt.upper(), coldef))
            xs, ys = [], []
            for co, p in items:
                blob = b"GP" + bytes([0, 1]) + struct.pack("<i", srs) + _wkb_write(gt, co)
                flat = [co] if gt == "Point" else (co if gt == "LineString" else co[0])
                xs += [q[0] for q in flat]
                ys += [q[1] for q in flat]
                c.execute('INSERT INTO "%s" (geom, %s) VALUES (?, %s)' % (table, ", ".join('"%s"' % f for f in fields),
                                                                       ", ".join("?" for _ in fields)),
                          [sqlite3.Binary(blob)] + [p.get(f) for f in fields])
            c.execute("INSERT INTO gpkg_contents (table_name, data_type, identifier, min_x, min_y, max_x, max_y, srs_id) "
                      "VALUES (?, 'features', ?, ?, ?, ?, ?, ?)",
                      (table, table, min(xs) if xs else None, min(ys) if ys else None, max(xs) if xs else None,
                       max(ys) if ys else None, srs))
            c.execute("INSERT INTO gpkg_geometry_columns VALUES (?, 'geom', ?, ?, 1, 0)", (table, gt.upper(), srs))
        if styles:
            have = {t: set(p.get("geom_ID") for _, p in tables[t][2]) for t in ("polygons", "polylines")}
            c.execute("CREATE TABLE layer_styles (id INTEGER PRIMARY KEY AUTOINCREMENT, f_table_catalog TEXT(256), "
                      "f_table_schema TEXT(256), f_table_name TEXT(256), f_geometry_column TEXT(256), styleName TEXT(30), "
                      "styleQML TEXT, styleSLD TEXT, useAsDefault BOOLEAN, description TEXT, owner TEXT(30), ui TEXT(30), "
                      "update_time DATETIME DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now')))")
            c.execute("INSERT INTO gpkg_contents (table_name, data_type, identifier) VALUES ('layer_styles', 'attributes', 'layer_styles')")
            for t, kind in (("polygons", "fill"), ("polylines", "line")):
                rules = [(L, col_, [g for g in gids if g in have[t]]) for L, col_, gids in styles]
                rules = [r for r in rules if r[2]]
                if rules:
                    c.execute("INSERT INTO layer_styles (f_table_catalog, f_table_schema, f_table_name, f_geometry_column, "
                              "styleName, styleQML, styleSLD, useAsDefault, description, owner, ui) VALUES "
                              "('', '', ?, 'geom', ?, ?, '', 1, 'colours from AS4Field', '', '')",
                              (t, t + "_AS4Field", _qml_rules(kind, rules)))
        con.commit()
    finally:
        con.close()
    return n


# ---- export: the same four layers as Shapefiles (one set of .shp .shx .dbf .cpg .prj each) ----
SHP_TYPE = {"Point": 11, "LineString": 13, "Polygon": 15}       # PointZ, PolyLineZ, PolygonZ
_M_NONE = -1.0e39                                                   # "no measure" for the M values


def _ring_cw(ring):
    a = 0.0
    for i in range(len(ring) - 1):
        a += ring[i][0] * ring[i + 1][1] - ring[i + 1][0] * ring[i][1]
    return ring if a <= 0 else ring[::-1]                          # outer rings run clockwise


def _shp_record(gt, co):
    if gt == "Point":
        z = co[2] if len(co) > 2 and co[2] is not None else 0.0
        return struct.pack("<i4d", 11, co[0], co[1], z, _M_NONE)
    parts = [co] if gt == "LineString" else [_ring_cw(r) for r in co]
    pts = [p for part in parts for p in part]
    xs, ys = [p[0] for p in pts], [p[1] for p in pts]
    zs = [(p[2] if len(p) > 2 and p[2] is not None else 0.0) for p in pts]
    out = struct.pack("<i4d2i", SHP_TYPE[gt], min(xs), min(ys), max(xs), max(ys), len(parts), len(pts))
    starts, k = [], 0
    for part in parts:
        starts.append(k)
        k += len(part)
    out += struct.pack("<%di" % len(parts), *starts)
    out += b"".join(struct.pack("<2d", p[0], p[1]) for p in pts)
    out += struct.pack("<2d", min(zs), max(zs)) + struct.pack("<%dd" % len(zs), *zs)
    out += struct.pack("<2d", _M_NONE, _M_NONE) + struct.pack("<%dd" % len(pts), *([_M_NONE] * len(pts)))
    return out


def _shp_header(code, words, gt, box):
    return (struct.pack(">7i", 9994, 0, 0, 0, 0, 0, words) + struct.pack("<2i", 1000, code) +
            struct.pack("<8d", box[0], box[1], box[2], box[3], box[4], box[5], 0.0, 0.0))


def _dbf_fields(fields, recs):
    """Field descriptors as AS4 Synthesis has them: numbers, dates, text."""
    out = []
    for f in fields:
        t = FIELD_TYPES.get(f, "TEXT")
        if t == "INTEGER":
            out.append((f, "N", 10, 0))
        elif t == "REAL":
            out.append((f, "N", 19, 3))
        elif t == "DATE":
            out.append((f, "D", 8, 0))
        else:
            w = max([1] + [len(str(p.get(f)).encode("utf-8")) for p in recs if p.get(f) is not None])
            out.append((f, "C", min(254, max(w, 10)), 0))
    return out


def _dbf_value(v, typ, length, dec):
    if v is None or v == "":
        return b" " * length
    if typ == "N":
        s = ("%.*f" % (dec, float(v))) if dec else str(int(round(float(v))))
        return s.rjust(length)[:length].encode("ascii")
    if typ == "D":
        return str(v).replace("-", "")[:8].ljust(8).encode("ascii")
    b = str(v).encode("utf-8")[:length]
    while True:                                   # do not cut a character in half
        try:
            b.decode("utf-8")
            break
        except UnicodeDecodeError:
            b = b[:-1]
    return b + b" " * (length - len(b))


def _write_dbf(path, fields, recs):
    desc = _dbf_fields(fields, recs)
    today = datetime.date.today()
    hlen = 32 + 32 * len(desc) + 1
    rlen = 1 + sum(d[2] for d in desc)
    with open(path, "wb") as fh:
        fh.write(struct.pack("<4BIHH20x", 3, today.year - 1900, today.month, today.day, len(recs), hlen, rlen))
        for name, typ, length, dec in desc:
            fh.write(struct.pack("<11sc4xBB14x", name.encode("ascii")[:10], typ.encode("ascii"), length, dec))
        fh.write(b"\r")
        for p in recs:
            fh.write(b" " + b"".join(_dbf_value(p.get(n), t, l, d) for n, t, l, d in desc))
        fh.write(b"\x1a")


def export_shp(folder, rows, plan, crs, originfile="", prj=None, extra=None):
    """polygons, polylines, pointdata, vertices as Shapefiles in folder.
    prj: the coordinate system as WKT (written as .prj when given); extra: more columns, see _tables."""
    os.makedirs(folder, exist_ok=True)
    tables, n = _tables(rows, plan, crs, originfile, extra)
    for table, (gt, fields, items) in tables.items():
        base = os.path.join(folder, table)
        recs = [_shp_record(gt, co) for co, _ in items]
        pts = []
        for co, _ in items:
            pts += [co] if gt == "Point" else (co if gt == "LineString" else [p for r in co for p in r])
        if pts:
            zs = [(p[2] if len(p) > 2 and p[2] is not None else 0.0) for p in pts]
            box = (min(p[0] for p in pts), min(p[1] for p in pts), max(p[0] for p in pts), max(p[1] for p in pts), min(zs), max(zs))
        else:
            box = (0.0,) * 6
        shp_words = 50 + sum(4 + len(r) // 2 for r in recs)
        with open(base + ".shp", "wb") as fh, open(base + ".shx", "wb") as fx:
            fh.write(_shp_header(SHP_TYPE[gt], shp_words, gt, box))
            fx.write(_shp_header(SHP_TYPE[gt], 50 + 4 * len(recs), gt, box))
            off = 50
            for i, r in enumerate(recs):
                fh.write(struct.pack(">2i", i + 1, len(r) // 2) + r)
                fx.write(struct.pack(">2i", off, len(r) // 2))
                off += 4 + len(r) // 2
        _write_dbf(base + ".dbf", fields, [p for _, p in items])
        with open(base + ".cpg", "w", encoding="ascii") as fh:
            fh.write("UTF-8")
        if prj:
            with open(base + ".prj", "w", encoding="ascii", errors="replace") as fh:
                fh.write(prj)
        elif os.path.exists(base + ".prj"):
            os.remove(base + ".prj")
    return n


# ---- layer names as AS4IMPORT gives them (AS4:layer-value, AS4:point-layer) -----------------------
def _norm_code_layer(c):
    c = re.sub(r"\s+", "", c or "")
    return c if c.replace("-", "") else "---"


def _tpl_parse(tpl):
    """As AS4:tbl-name-parse: the first of _-. /|:; outside *...* (and outside
    [...], a database column) separates the parts."""
    tpl = (tpl or "").replace("{", "").replace("}", "")
    sep, q = None, None
    for i, ch in enumerate(tpl):
        if q:
            if ch == q:
                q = None
        elif ch == "*" and tpl.find("*", i + 1) >= 0:
            q = "*"
        elif ch == "[" and tpl.find("]", i + 1) >= 0:
            q = "]"
        elif sep is None and ch in "_-. /|:;":
            sep = ch
    toks, tok, q = [], "", None
    for i, ch in enumerate(tpl):
        if q:
            tok += ch
            if ch == q:
                q = None
        elif ch == "*" and tpl.find("*", i + 1) >= 0:
            q = "*"
            tok += ch
        elif ch == "[" and tpl.find("]", i + 1) >= 0:
            q = "]"
            tok += ch
        elif sep and ch == sep:
            toks.append(tok)
            tok = ""
        else:
            tok += ch
    toks.append(tok)
    return sep or "_", toks


def _tpl_kind(p):
    if len(p) >= 3 and p.startswith("*") and p.endswith("*"):
        return "TEXT"
    if len(p) >= 3 and p.startswith("[") and p.endswith("]"):
        return "DB"
    return {"ID": "ID", "IDSTR": "IDSTR", "CODE": "CODE", "POINTTYPE": "POINTTYPE", "NR": "NR"}.get(p.upper(), "TEXT")


def _clean_layer_name(s):
    return re.sub(r'[<>/\\":;?*|,=`]', "-", s).strip()


def _tpl_layer(tpl, n, f, code, db=None, ptype=None, seq=None):
    """A layer name from a template: ID, IDstr, Code, *text*, [database column];
    for point symbols (mode T) also PointType and Nr. db(n, column) -> value."""
    sep, parts = _tpl_parse(tpl)
    out = []
    for p in parts:
        k = _tpl_kind(p)
        if k == "POINTTYPE" and ptype is None or k == "NR" and seq is None:
            k = "TEXT"
        v = (str(n) if k == "ID" else f if k == "IDSTR" else code if k == "CODE" else ptype if k == "POINTTYPE"
             else str(seq) if k == "NR" else _clean_layer_name(str(db(n, p[1:-1]) or "")) if k == "DB" and db
             else "" if k == "DB" else (p[1:-1] if len(p) >= 3 and p[0] == p[-1] == "*" else p))
        if v:
            out.append(v)
    name = _clean_layer_name(sep.join(out))
    return name or (f if ptype is None else f + "_" + ptype)


def _feature_layer(n, f, code, LY, db=None):
    fld = LY.get("field", "ID")
    return {"ID": str(n), "IDstring": f, "ID_code": f + "_" + code, "code_ID": code + "_" + f,
            "IDnumcode": "%d_%s" % (n, code), "codeIDnum": "%s_%d" % (code, n)}.get(fld) or \
        (_tpl_layer(LY.get("tpl", "ID_Code"), n, f, code, db) if fld == "Template" else f)


_PLY = {"fixed": ("fixed", "fixed_", "_fixed", "as4_fixed-points", "fixed"), "sample": ("samples", "samples_", "_sample", "as4_samples", "sample"),
        "find": ("finds", "finds_", "_find", "as4_finds", "find"), "height": ("heights", "heights_", "_heights", "as4_heights", "height"),
        "marker": ("markers", "3d-markers_", "_3D-marker", "as4_3d-markers", "3d-marker"), "nail": ("sections", "sections_", "_section", "as4_section-nails", "section")}


def as4_layer(it, rows, LY, db=None):
    if it["k"] == "pt" and it["t"] == "station":
        return "as4_station"
    if it["k"] == "pt" and it["t"] == "vertex":
        return "as4_vertices"
    row = rows[it["rows"][0] if it["k"] == "line" else it["row"]]
    d = parse_as4(row[0])
    if not d:
        return "0"
    n = int(d["feature"])
    code = _norm_code_layer(row[4])
    lname = _feature_layer(n, d["feature"], code, LY, db)
    if it["k"] != "pt" or it["t"] not in _PLY:
        return lname
    P = _PLY[it["t"]]
    mode = LY.get("modes", {}).get(P[0], "C")
    fld = LY.get("field", "ID")
    clean = str(n) if (fld in ("ID", "IDnumcode", "codeIDnum") or (fld == "Template" and not any(_tpl_kind(p) == "IDSTR" for p in _tpl_parse(LY.get("tpl"))[1]))) else d["feature"]
    if mode == "T":     # AS4CAD 1.3.9: a template of its own per category (AS4:sym-layer-from-tpl)
        return _tpl_layer((LY.get("ptpl") or {}).get(P[0]) or "ID_PointType", n, d["feature"], code, db, P[2][1:], d["seq"])
    return {"A": "as4_" + P[1] + clean, "B": clean + P[2], "E": "as4_%s-%d_%s" % (P[4], d["seq"], clean), "D": P[3]}.get(mode, lname)


# ---- export: a DXF (R12, 3D) drawn as AS4IMPORT draws: layers, 3D polylines, symbol blocks, labels ----
def _nearest_aci(css):
    if not css or not css.startswith("#"):
        return 7
    r, g, b = int(css[1:3], 16), int(css[3:5], 16), int(css[5:7], 16)
    best, bd = 7, 1e9
    for n in range(1, 256):
        if n == 7:
            continue
        h = aci_color(n)
        d = (int(h[1:3], 16) - r) ** 2 + (int(h[3:5], 16) - g) ** 2 + (int(h[5:7], 16) - b) ** 2
        if d < bd:
            best, bd = n, d
    return best


def export_dxf(path, rows, plan, style, manual=(), colorize=None, db=None):
    """colorize(item, layer) -> '#rrggbb' or None: the colour chosen for a line or
    polygon; it becomes the colour of its layer (nearest of the 255 DXF colours)."""
    st = style or cad_style("", "cad")
    LY = st.get("layers") or {"field": "ID", "tpl": "ID_Code", "modes": {}}
    sc = st.get("scale", 0.4)
    col = lambda c, d=256: 7 if c == "fg" else (_nearest_aci(c) if c else d)      # 256 = ByLayer
    manual = set(manual)
    out = []
    w = lambda *pairs: out.extend("%s\n%s" % (pairs[i], pairs[i + 1]) for i in range(0, len(pairs), 2))
    f3 = lambda v: "%.4f" % (v or 0.0)
    # symbol blocks (unit size; inserted at SYMBOLSCALE)
    blocks = {}

    def poly2(ents, pts, c, closed=False):
        ents.append(("PL", pts, c, closed))

    for key, t in (("fixed", "fixed"), ("station", "station"), ("sample", "sample"), ("find", "find"), ("marker3d", "marker")):
        d = st["sym"][key]
        ents, c, cc = [], col(d["color"], 7), col(d["cross"], 7)
        nv = {"Triangle": 3, "Square": 4, "Hexagon": 6}.get(d["shape"])
        if nv:
            poly2(ents, [(0.1 * math.cos(2 * math.pi * i / nv), 0.1 * math.sin(2 * math.pi * i / nv)) for i in range(nv)], c, True)
        else:
            ents.append(("C", (0, 0), 0.1, c))
        if d["marker"] == "X":
            ents += [("L", (-.06, -.06), (.06, .06), cc), ("L", (-.06, .06), (.06, -.06), cc)]
        elif d["marker"] == "Dot":
            ents.append(("C", (0, 0), .02, cc))
        elif d["marker"] == "Circle":
            ents.append(("C", (0, 0), .03, cc))
        else:
            ents += [("L", (-.14, 0), (.14, 0), cc), ("L", (0, -.14), (0, .14), cc)]
        blocks["AS4FV_" + t] = ents
    hc = col(st["height"]["color"], 250)
    blocks["AS4FV_height"] = [("PL", [(-.016, .036), (.016, .036), (0, 0)], hc, True), ("L", (-.009, 0), (.009, 0), hc)]
    nc = col(st["section"]["color"], 8)
    blocks["AS4FV_nail"] = [("L", (-.12, -.12), (.12, .12), nc), ("L", (-.12, .12), (.12, -.12), nc)]
    blocks["AS4FV_vertex"] = [("C", (0, 0), 1.0, col(st["vertex"]["color"], 3))]
    blocks["AS4FV_manual"] = [("C", (0, 0), 1.0, 30), ("L", (-1.4, 0), (1.4, 0), 30), ("L", (0, -1.4), (0, 1.4), 30)]
    # entities
    ents, layers = [], collections.OrderedDict([("0", 7)])
    vgroup = {"52": "sample", "53": "sample", "72": "find", "73": "find", "92": "trench", "93": "trench", "00": "section"}
    flabel = {}
    for it in plan["items"]:
        L = as4_layer(it, rows, LY, db)
        layers.setdefault(L, 3 if L == "as4_vertices" else 2 if L == "as4_station" else 7)
        own = colorize(it, L) if colorize else None
        if own:
            layers[L] = _nearest_aci(own)
        if it["k"] == "line":
            v = st["vec"].get(vgroup.get(it["s"], "feature"), {})
            ents.append(("POLY3", L, it["p"], it["closed"], 256 if own else col(v.get("color"))))
            r0 = it["rows"][0]
        elif it["k"] == "hole":
            ring = [[it["x"] + it["r"] * math.cos(2 * math.pi * i / 32), it["y"] + it["r"] * math.sin(2 * math.pi * i / 32), it["z"]] for i in range(32)]
            ents.append(("POLY3", L, ring, True, 256 if own else col(st["vec"]["feature"].get("color"))))
            r0 = it["row"]
        else:
            if it["t"] == "other":
                continue
            r0 = it["row"]
            if it["t"] == "vertex":
                if it["row"] in manual:
                    layers.setdefault("as4_manual", 30)
                    ents.append(("INS", "as4_manual", "AS4FV_manual", it, st["vertex_r"]))
                else:
                    ents.append(("INS", L, "AS4FV_vertex", it, st["vertex_r"]))
                continue
            ents.append(("INS", L, "AS4FV_" + it["t"], it, sc))
            tk = {"marker": "marker3d", "nail": "section"}.get(it["t"], it["t"])
            ts = st["text"].get(tk, {"size": 0.08, "color": None})
            if it.get("lab"):
                if it["t"] == "height":
                    ents.append(("TXT", L, it["x"], it["y"] + 0.05 * sc, it["z"], ts["size"], it["lab"], col(ts["color"]), True))
                else:
                    ents.append(("TXT", L, it["x"] + 0.15 * sc, it["y"] + 0.15 * sc, it["z"], ts["size"], it["lab"], col(ts["color"]), False))
        if not L.startswith("as4_") and L not in flabel and (it["k"] != "pt" or it["t"] == "height"):
            d = parse_as4(rows[r0][0])
            if d:
                flabel[L] = (r0, int(d["feature"]))
        elif L in flabel and (it["k"] != "pt" or it["t"] == "height") and r0 < flabel[L][0]:
            d = parse_as4(rows[r0][0])
            flabel[L] = (r0, int(d["feature"]))
    for L, (r0, n) in flabel.items():
        row = rows[r0]
        ents.append(("TXT", L, float(row[1]), float(row[2]), _fnum(row[3]) or 0.0, 0.08, str(n), 256, False))
    # write
    w(0, "SECTION", 2, "HEADER", 9, "$ACADVER", 1, "AC1009", 9, "$DWGCODEPAGE", 3, "ANSI_1252", 0, "ENDSEC")
    w(0, "SECTION", 2, "TABLES")
    w(0, "TABLE", 2, "LTYPE", 70, 1, 0, "LTYPE", 2, "CONTINUOUS", 70, 0, 3, "Solid line", 72, 65, 73, 0, 40, "0.0", 0, "ENDTAB")
    w(0, "TABLE", 2, "LAYER", 70, len(layers))
    for name, c in layers.items():
        w(0, "LAYER", 2, name, 70, 0, 62, c, 6, "CONTINUOUS")
    w(0, "ENDTAB")
    w(0, "TABLE", 2, "STYLE", 70, 1, 0, "STYLE", 2, "STANDARD", 70, 0, 40, "0.0", 41, "1.0", 50, "0.0", 71, 0, 42, "0.2", 3, "txt", 4, "", 0, "ENDTAB")
    w(0, "ENDSEC")
    w(0, "SECTION", 2, "BLOCKS")
    for name, be in blocks.items():
        w(0, "BLOCK", 8, "0", 2, name, 70, 0, 10, "0.0", 20, "0.0", 30, "0.0", 3, name)
        for e in be:
            if e[0] == "C":
                w(0, "CIRCLE", 8, "0", 62, e[3], 10, f3(e[1][0]), 20, f3(e[1][1]), 30, "0.0", 40, f3(e[2]))
            elif e[0] == "L":
                w(0, "LINE", 8, "0", 62, e[3], 10, f3(e[1][0]), 20, f3(e[1][1]), 30, "0.0", 11, f3(e[2][0]), 21, f3(e[2][1]), 31, "0.0")
            else:
                w(0, "POLYLINE", 8, "0", 62, e[2], 66, 1, 10, "0.0", 20, "0.0", 30, "0.0", 70, 1 if e[3] else 0)
                for q in e[1]:
                    w(0, "VERTEX", 8, "0", 10, f3(q[0]), 20, f3(q[1]), 30, "0.0")
                w(0, "SEQEND", 8, "0")
        w(0, "ENDBLK", 8, "0")
    w(0, "ENDSEC")
    w(0, "SECTION", 2, "ENTITIES")
    n = 0
    for e in ents:
        n += 1
        if e[0] == "POLY3":
            _, L, pts, closed, c = e
            w(0, "POLYLINE", 8, L, 62, c, 66, 1, 10, "0.0", 20, "0.0", 30, "0.0", 70, 8 + (1 if closed else 0))
            for q in pts:
                w(0, "VERTEX", 8, L, 10, f3(q[0]), 20, f3(q[1]), 30, f3(q[2] if len(q) > 2 else 0.0), 70, 32)
            w(0, "SEQEND", 8, L)
        elif e[0] == "INS":
            _, L, blk, it, s_ = e
            w(0, "INSERT", 8, L, 2, blk, 10, f3(it["x"]), 20, f3(it["y"]), 30, f3(it["z"]), 41, f3(s_), 42, f3(s_), 43, f3(s_))
        else:
            _, L, x, y, z, h, txt, c, centre = e
            if centre:
                w(0, "TEXT", 8, L, 62, c, 10, f3(x), 20, f3(y), 30, f3(z), 40, f3(h), 1, txt, 72, 1, 73, 1, 11, f3(x), 21, f3(y), 31, f3(z))
            else:
                w(0, "TEXT", 8, L, 62, c, 10, f3(x), 20, f3(y), 30, f3(z), 40, f3(h), 1, txt)
    w(0, "ENDSEC", 0, "EOF")
    with open(path, "w", encoding="cp1252", errors="replace", newline="\r\n") as fh:
        fh.write("\n".join(out) + "\n")
    return n


def _hash_rows(rows):
    return hashlib.sha1("\n".join(rows).encode("utf-8")).hexdigest()


# -------------------------------------------------------------------------
# Symbols as AS4CAD draws them: its defaults (AS4:set-default), or what its
# settings file as4cad_settings.dat holds (AS4:save-settings-to).
# -------------------------------------------------------------------------
CAD_DEFAULTS = {
    "SYMBOLSCALE": "0.4", "VERTEXRADIUS": "0.02", "TEXTHEIGHT": "0.08",
    "SHAPE-FIXED": "Circle", "MARKER-FIXED": "Crosshair", "COLOR-FIXED": "62:1", "CROSSCOLOR-FIXED": "62:8",
    "SHAPE-STATION": "Circle", "MARKER-STATION": "Crosshair", "COLOR-STATION": "62:2", "CROSSCOLOR-STATION": "62:8",
    "SHAPE-SAMPLE": "Circle", "MARKER-SAMPLE": "X", "COLOR-SAMPLE": "420:9127187", "CROSSCOLOR-SAMPLE": "62:7",
    "SHAPE-FIND": "Circle", "MARKER-FIND": "X", "COLOR-FIND": "420:11393254", "CROSSCOLOR-FIND": "62:7",
    "SHAPE-MARKER3D": "Circle", "MARKER-MARKER3D": "X", "COLOR-MARKER3D": "62:6", "CROSSCOLOR-MARKER3D": "62:7",
    "VCOLOR-FEATURE": "NIL", "VLW-FEATURE": "25", "VCOLOR-SAMPLE": "420:9127187", "VLW-SAMPLE": "NIL",
    "VCOLOR-FIND": "420:11393254", "VLW-FIND": "NIL", "VCOLOR-TRENCH": "62:8", "VLW-TRENCH": "20",
    "VCOLOR-SECTION": "NIL", "VLW-SECTION": "NIL",
    "TEXTSIZE-FIXED": "0.08", "TEXTCOLOR-FIXED": "62:1", "TEXTSIZE-STATION": "0.08", "TEXTCOLOR-STATION": "62:2",
    "TEXTSIZE-SAMPLE": "0.08", "TEXTCOLOR-SAMPLE": "420:9127187", "TEXTSIZE-FIND": "0.08",
    "TEXTCOLOR-FIND": "420:11393254", "TEXTSIZE-HEIGHT": "0.04", "TEXTCOLOR-HEIGHT": "62:250",
    "TEXTSIZE-MARKER3D": "0.08", "TEXTCOLOR-MARKER3D": "62:6", "TEXTSIZE-SECTION": "0.08", "TEXTCOLOR-SECTION": "62:8",
    "LAYERFIELD": "ID", "LAYERTPL": "ID_Code", "MODE-HEIGHTS": "C", "MODE-SAMPLES": "B", "MODE-FINDS": "B",
    "MODE-MARKERS": "B", "MODE-SECTIONS": "B", "MODE-FIXED": "D",
    "TPL-HEIGHTS": "ID_PointType", "TPL-SAMPLES": "ID_PointType", "TPL-FINDS": "ID_PointType",
    "TPL-MARKERS": "ID_PointType", "TPL-SECTIONS": "ID_PointType", "TPL-FIXED": "ID_PointType",
}


def _cad_color(s):
    """'62:n' (ACI), '420:int' (true colour) or 'NIL' (ByLayer) -> CSS colour,
    'fg' (white/black, follows the background) or None."""
    s = (s or "").strip().upper()
    if s in ("", "NIL"):
        return None
    try:
        grp, val = s.split(":", 1)
        val = int(val)
    except ValueError:
        return None
    if grp == "420":
        return "#%02x%02x%02x" % ((val >> 16) & 255, (val >> 8) & 255, val & 255)
    if val in (0, 256):
        return None                         # ByBlock / ByLayer
    return aci_color(val)


def read_cad_settings(path):
    vals = dict(CAD_DEFAULTS)
    if path and os.path.isfile(path):
        for ln in read_text_lines(path):
            if "=" in ln:
                k, v = ln.split("=", 1)
                vals[k.strip().upper()] = v.strip()
    return vals


def cad_style(path, mode="cad"):
    v = read_cad_settings(path)

    def num(k, d):
        try:
            return float(v.get(k, d))
        except (TypeError, ValueError):
            return d

    def lw(k):
        x = (v.get(k) or "NIL").upper()
        return None if x == "NIL" else int(x) / 100.0
    sym = {}
    for t in ("FIXED", "STATION", "SAMPLE", "FIND", "MARKER3D"):
        sym[t.lower()] = {"shape": v.get("SHAPE-" + t, "Circle"), "marker": v.get("MARKER-" + t, "X"),
                          "color": _cad_color(v.get("COLOR-" + t)), "cross": _cad_color(v.get("CROSSCOLOR-" + t))}
    text = {}
    for t in ("FIXED", "STATION", "SAMPLE", "FIND", "HEIGHT", "MARKER3D", "SECTION"):
        text[t.lower()] = {"size": num("TEXTSIZE-" + t, 0.08), "color": _cad_color(v.get("TEXTCOLOR-" + t))}
    vec = {}
    for t in ("FEATURE", "SAMPLE", "FIND", "TRENCH", "SECTION"):
        vec[t.lower()] = {"color": _cad_color(v.get("VCOLOR-" + t)), "lw": lw("VLW-" + t)}
    return {"mode": mode if mode in ("cad", "field") else "cad",
            "source": path if path and os.path.isfile(path) else "",
            "scale": num("SYMBOLSCALE", 0.4), "vertex_r": num("VERTEXRADIUS", 0.02),
            "sym": sym, "text": text, "vec": vec,
            "height": {"color": aci_color(250)}, "section": {"color": aci_color(8)}, "vertex": {"color": aci_color(3)},
            # layer names as AS4IMPORT gives them (AS4SETTINGS > Layerstructure)
            "layers": {"field": v.get("LAYERFIELD") or "ID", "tpl": v.get("LAYERTPL") or "ID_Code",
                       "modes": {k.lower(): (v.get("MODE-" + k) or "C").upper()
                                 for k in ("HEIGHTS", "SAMPLES", "FINDS", "MARKERS", "SECTIONS", "FIXED")},
                       "ptpl": {k.lower(): v.get("TPL-" + k) or "ID_PointType"
                                for k in ("HEIGHTS", "SAMPLES", "FINDS", "MARKERS", "SECTIONS", "FIXED")}}}


# -------------------------------------------------------------------------
# Data from the web: WFS (as GeoJSON), WMS (drawn by the page), any file by
# its address. Only fetched when asked; kept in a local copy.
# -------------------------------------------------------------------------
WEB_TIMEOUT = 30
WFS_LIMIT = 20000       # objects per WFS layer and request (more would make the plan slow)


def web_cache_dir():
    d = os.path.join(config_dir(), "web")
    os.makedirs(d, exist_ok=True)
    return d


def _http_get(url, limit=200 * 1024 * 1024):
    req = urllib.request.Request(url, headers={"User-Agent": "AS4Field/%s" % AS4FV_VERSION})
    with urllib.request.urlopen(req, timeout=WEB_TIMEOUT) as r:
        data = r.read(limit + 1)
        ctype = r.headers.get("Content-Type", "")
    if len(data) > limit:
        raise ValueError("more than %d MB - download it and load the file" % (limit // (1024 * 1024)))
    return data, ctype


def _with_params(url, params):
    """Adds query parameters; parameters already in the address win over ours
    only where ours are not essential."""
    u = urlparse(url)
    q = [(k, v) for k, v in parse_qsl(u.query, keep_blank_values=True)
         if k.lower() not in {p.lower() for p in params}]
    q += list(params.items())
    return u._replace(query=urlencode(q)).geturl()


def _strip_ns(tag):
    return tag.split("}", 1)[-1]


def _caps(url, service):
    data, _ = _http_get(_with_params(url, {"SERVICE": service, "REQUEST": "GetCapabilities"}))
    try:
        root = ET.fromstring(data)
    except ET.ParseError:
        raise ValueError("the address does not answer like a %s service" % service)
    if _strip_ns(root.tag) in ("ServiceExceptionReport", "ExceptionReport"):
        msg = " ".join(t.strip() for t in root.itertext() if t.strip())
        raise ValueError("%s: %s" % (service, msg[:200]))
    return root


def web_inspect(url, kind="auto"):
    """What the address offers: {kind, names: [{name, title, crs}]}."""
    url = (url or "").strip()
    if not re.match(r"https?://", url, re.I):
        raise ValueError("the address must start with http:// or https://")
    low = url.lower()
    if kind == "auto":
        if "service=wms" in low:
            kind = "wms"
        elif "service=wfs" in low or "/wfs" in low:
            kind = "wfs"
        elif re.search(r"\.(dxf|shp|zip|gpkg|geojson|json|kml|kmz|gpx|csv)(\?|$)", low):
            kind = "file"
    if kind in ("auto", "wfs"):
        try:
            root = _caps(url, "WFS")
            names = []
            for el in root.iter():
                if _strip_ns(el.tag) == "FeatureType":
                    d = {_strip_ns(c.tag): (c.text or "").strip() for c in el}
                    if d.get("Name"):
                        crs = d.get("DefaultCRS") or d.get("DefaultSRS") or d.get("SRS") or ""
                        names.append({"name": d["Name"], "title": d.get("Title") or d["Name"], "crs": crs})
            if names:
                return {"kind": "wfs", "url": url.split("?")[0] if "service=" in low else url, "names": names}
        except Exception:
            if kind == "wfs":
                raise
    if kind in ("auto", "wms"):
        try:
            root = _caps(url, "WMS")
            names = []
            for el in root.iter():
                if _strip_ns(el.tag) == "Layer":
                    nm = tt = None
                    for c in el:
                        if _strip_ns(c.tag) == "Name":
                            nm = (c.text or "").strip()
                        elif _strip_ns(c.tag) == "Title":
                            tt = (c.text or "").strip()
                    if nm:
                        names.append({"name": nm, "title": tt or nm})
            if names:
                return {"kind": "wms", "url": url.split("?")[0] if "service=" in low else url, "names": names}
        except Exception:
            if kind == "wms":
                raise
    if kind in ("auto", "file"):
        name = os.path.basename(urlparse(url).path) or "download"
        return {"kind": "file", "url": url, "names": [{"name": url, "title": name}]}
    raise ValueError("nothing found at this address")


def _crs_urn(crs):
    m = re.match(r"(?:EPSG:|urn:ogc:def:crs:EPSG::?)(\d+)$", crs or "", re.I)
    return m.group(1) if m else None


def wfs_fetch(url, typename, crs, bbox=None, native_crs=None):
    """GetFeature as GeoJSON in the survey's coordinate system (or the layer's
    own one); bbox = [minx, miny, maxx, maxy] in that system.
    -> (local file, EPSG code of the coordinates)."""
    code = _crs_urn(crs) or _crs_urn(native_crs)
    params = {"SERVICE": "WFS", "REQUEST": "GetFeature", "VERSION": "2.0.0", "TYPENAMES": typename,
              "TYPENAME": typename, "OUTPUTFORMAT": "application/json",
              "COUNT": str(WFS_LIMIT), "MAXFEATURES": str(WFS_LIMIT)}
    if code:
        params["SRSNAME"] = "EPSG:%s" % code
    if bbox:
        params["BBOX"] = "%s,%s,%s,%s%s" % (bbox[0], bbox[1], bbox[2], bbox[3], (",EPSG:%s" % code) if code else "")
    data = None
    last = None
    for fmt in ("application/json", "json", "geojson"):
        params["OUTPUTFORMAT"] = fmt
        try:
            data, _ = _http_get(_with_params(url, params))
        except Exception as exc:
            last = exc
            continue
        if data.lstrip()[:1] in (b"{", b"["):
            break
        last = ValueError((data[:300].decode("utf-8", "replace")).strip())
        data = None
    if data is None:
        raise ValueError("the WFS gives no GeoJSON for %s (%s)" % (typename, last))
    gj = json.loads(data.decode("utf-8", "replace"))
    feats = gj.get("features") or []
    if code and feats and bbox:
        # axis order: some servers answer y,x for EPSG codes with northing first
        xs, ys = [], []
        for f in feats[:200]:
            for c in _iter_coords((f.get("geometry") or {}).get("coordinates")):
                xs.append(c[0])
                ys.append(c[1])
        if xs:
            mx, my = sum(xs) / len(xs), sum(ys) / len(ys)
            inside = bbox[0] - (bbox[2] - bbox[0]) <= mx <= bbox[2] + (bbox[2] - bbox[0]) and \
                bbox[1] - (bbox[3] - bbox[1]) <= my <= bbox[3] + (bbox[3] - bbox[1])
            swapped = bbox[0] - (bbox[2] - bbox[0]) <= my <= bbox[2] + (bbox[2] - bbox[0]) and \
                bbox[1] - (bbox[3] - bbox[1]) <= mx <= bbox[3] + (bbox[3] - bbox[1])
            if swapped and not inside:
                for f in feats:
                    g = f.get("geometry")
                    if g:
                        g["coordinates"] = _swap_xy(g.get("coordinates"))
    gj["crs"] = {"type": "name", "properties": {"name": "urn:ogc:def:crs:EPSG::%s" % code}} if code else gj.get("crs")
    safe = re.sub(r"[^A-Za-z0-9_.-]+", "_", typename)[:60]
    path = os.path.join(web_cache_dir(), "%s_%s.geojson" % (safe, hashlib.sha1(url.encode()).hexdigest()[:8]))
    with open(path, "w", encoding="utf-8") as fh:
        json.dump(gj, fh)
    return path, ("EPSG:%s" % code) if code else ""


def _iter_coords(c):
    if isinstance(c, (list, tuple)) and c and isinstance(c[0], (int, float)):
        yield c
    elif isinstance(c, (list, tuple)):
        for x in c:
            for y in _iter_coords(x):
                yield y


def _swap_xy(c):
    if isinstance(c, (list, tuple)) and c and isinstance(c[0], (int, float)):
        return [c[1], c[0]] + list(c[2:])
    if isinstance(c, (list, tuple)):
        return [_swap_xy(x) for x in c]
    return c


def web_download(url):
    data, ctype = _http_get(url)
    name = os.path.basename(urlparse(url).path) or "download"
    if not os.path.splitext(name)[1]:
        ext = {"application/json": ".geojson", "application/geo+json": ".geojson", "application/zip": ".zip",
               "application/vnd.google-earth.kml+xml": ".kml"}.get(ctype.split(";")[0].strip(), "")
        name += ext
    folder = os.path.join(web_cache_dir(), hashlib.sha1(url.encode()).hexdigest()[:10])
    os.makedirs(folder, exist_ok=True)
    path = os.path.join(folder, re.sub(r"[^A-Za-z0-9_.-]+", "_", name))
    with open(path, "wb") as fh:
        fh.write(data)
    return path, ""


# -------------------------------------------------------------------------
# Sources: Bluetooth/cable (pyserial), network (TCP), replay of a GSI file
# -------------------------------------------------------------------------
class LineFramer(object):
    """Bytes in, complete lines out (CR, LF or CR/LF)."""

    def __init__(self):
        self.buf = b""

    def push(self, data):
        self.buf += data
        out = []
        while True:
            cut = [i for i in (self.buf.find(b"\r"), self.buf.find(b"\n")) if i >= 0]
            if not cut:
                break
            i = min(cut)
            line, self.buf = self.buf[:i], self.buf[i + 1:]
            text = "".join(ch for ch in line.decode("latin-1") if ch >= " " or ch == "\t")
            if text.strip():
                out.append(text)          # as received, only the line end removed
        if len(self.buf) > 65536:          # no line end in sight: not GSI
            self.buf = b""
        return out


class NoAnswer(ValueError):
    """The instrument did not answer (off, out of reach, busy)."""


class NotKnown(ValueError):
    """The instrument does not know the command."""


def transaction(text):
    """The transaction number of a GeoCOM command or answer: %R1Q,2011,3: and %R1P,0,3:0,1.5 -> 3 (0: none)."""
    m = re.match(r"%R1[QP],\d+,(\d+):", text)
    return int(m.group(1)) if m else 0


class Source(threading.Thread):
    label = "source"

    def __init__(self, on_line, on_status):
        threading.Thread.__init__(self, daemon=True)
        self.on_line = on_line
        self.on_status = on_status
        self.halt = threading.Event()

    def stop(self):
        self.halt.set()

    def status(self, state, msg):
        self.on_status(state, msg)

    def partial(self, framer):
        """The connection broke in the middle of a line: that line is lost."""
        if framer is not None and framer.buf.strip():
            self.on_status("warn", "connection broke inside a line, not used: %s"
                           % framer.buf.decode("latin-1").strip()[:60])
            framer.buf = b""


GSI_ERRORS = {"@W127": " (command not known to this instrument)", "@E139": " (EDM error - no distance)",
              "@E158": " (no measurement possible)", "@W100": " (instrument busy)", "@E112": " (battery low)"}


class SerialSource(Source):
    def __init__(self, on_line, on_status, port, baud=115200, parity="N", bytesize=8, stopbits=1, ack=False, on_talk=None):
        Source.__init__(self, on_line, on_status)
        self.on_talk = on_talk or (lambda text: None)   # commands and answers, for the Raw data tab
        self.ack = ack          # answer every line with '?' (instruments that wait for the receiver, e.g. TPS1200 GSI output)
        self.cmds = queue.Queue()   # commands from AS4Field: [command, event, answer, timeout, until, quiet]
        self.waiting = None         # the command that waits for its answer
        self.port, self.baud, self.parity = mac_port(port), int(baud), parity
        self.bytesize, self.stopbits = int(bytesize), float(stopbits)
        self.label = self.port

    def ask(self, cmd, timeout=20.0, quiet=False):
        """A command to the instrument (GSI Online or GeoCOM) -> its answer line. quiet: not shown in Raw data.
        Measurements the instrument sends on its own still go to on_line."""
        if not self.is_alive():
            raise NoAnswer("not connected to the instrument")
        item = [cmd, threading.Event(), [], timeout, time.time() + timeout, quiet]
        self.cmds.put(item)
        item[1].wait(timeout + 2)
        if not item[2]:
            raise NoAnswer("no answer from the instrument to %s - check that it is switched on and connected" % cmd)
        ans = item[2][0].strip()
        if ans.startswith("%R1P"):
            return ans
        if ans.startswith("@E") or ans.startswith("@W"):
            raise {"@W100": NoAnswer, "@W127": NotKnown}.get(ans[:5], ValueError)("the instrument answers %s to %s%s" % (ans, cmd, GSI_ERRORS.get(ans[:5], "")))
        return ans

    def busy(self):
        return self.waiting is not None or not self.cmds.empty()

    @staticmethod
    def is_answer(line, cmd=None):
        """Is this line an answer (to cmd), and not a measurement the instrument sent by itself?"""
        t = line.strip().lstrip("*")
        if cmd is None:
            return t.startswith(("%R1P", "@", "?"))
        if cmd.startswith("%R1Q"):               # the number of another command: its answer, too late
            return t.startswith("%R1P") and transaction(t) in (0, transaction(cmd))
        return t.startswith(("@", "?")) or not t.startswith("11") or "/WI11" in cmd

    def run(self):
        importlib.invalidate_caches()
        try:
            import serial  # pyserial
        except ImportError:
            self.status("error", "pyserial is missing - Instrument card: Install pyserial")
            return
        wait = 1.0
        while not self.halt.is_set():
            ser = framer = None
            try:
                self.status("connecting", "opening %s" % self.port)
                ser = serial.Serial(self.port, self.baud, timeout=0.3, write_timeout=5, parity=self.parity,
                                    bytesize=self.bytesize,
                                    stopbits=1 if self.stopbits == 1 else self.stopbits)
                self.status("listening", "%s open - waiting for measurements" % self.port)
                wait = 1.0
                framer = LineFramer()
                self.waiting, deadline = None, 0
                while not self.halt.is_set():
                    if self.waiting is None and not self.cmds.empty():
                        self.waiting = self.cmds.get()
                        if time.time() > self.waiting[4]:      # asked while the port was away: nobody waits for it any more
                            self.waiting = None
                            continue
                        ser.write((self.waiting[0] + "\r\n").encode("ascii"))
                        if not self.waiting[5]:
                            self.on_talk("-> " + self.waiting[0])
                        deadline = time.time() + self.waiting[3]
                    data = ser.read(ser.in_waiting or 1)
                    if data:
                        for line in framer.push(data):
                            if self.waiting is not None and self.is_answer(line, self.waiting[0]):
                                if not self.waiting[5]:
                                    self.on_talk("<- " + line)
                                self.waiting[2].append(line)
                                self.waiting[1].set()
                                self.waiting = None
                                continue
                            if self.is_answer(line):     # too late: not a measurement
                                self.on_talk("<- %s (too late, not used)" % line)
                                continue
                            if self.ack:
                                ser.write(b"?\r\n")
                            self.on_line(line)
                    if self.waiting is not None and time.time() > deadline:
                        if not self.waiting[5]:
                            self.on_talk("<- (no answer within %g s)" % self.waiting[3])
                        self.waiting[1].set()
                        self.waiting = None
            except Exception as exc:   # port gone (Bluetooth out of range), busy, ...
                self.partial(framer)
                if self.halt.is_set():
                    break
                self.status("reconnecting", "%s: %s - trying again in %d s" % (self.port, exc, wait))
                self.halt.wait(wait)
                wait = min(wait * 2, 10.0)
            finally:
                if ser is not None:
                    try:
                        ser.close()
                    except Exception:
                        pass
        self.status("stopped", "%s closed" % self.port)


class TcpSource(Source):
    def __init__(self, on_line, on_status, host, port):
        Source.__init__(self, on_line, on_status)
        self.host, self.port = host, int(port)
        self.label = "%s:%d" % (host, self.port)

    def run(self):
        wait = 1.0
        while not self.halt.is_set():
            sock = framer = None
            try:
                self.status("connecting", "connecting to %s" % self.label)
                sock = socket.create_connection((self.host, self.port), timeout=5)
                sock.settimeout(0.3)
                self.status("listening", "connected to %s - waiting for measurements" % self.label)
                wait = 1.0
                framer = LineFramer()
                while not self.halt.is_set():
                    try:
                        data = sock.recv(4096)
                    except socket.timeout:
                        continue
                    if not data:
                        raise ConnectionError("connection closed")
                    for line in framer.push(data):
                        self.on_line(line)
            except Exception as exc:
                self.partial(framer)
                if self.halt.is_set():
                    break
                self.status("reconnecting", "%s: %s - trying again in %d s" % (self.label, exc, wait))
                self.halt.wait(wait)
                wait = min(wait * 2, 10.0)
            finally:
                if sock is not None:
                    try:
                        sock.close()
                    except Exception:
                        pass
        self.status("stopped", "%s closed" % self.label)


class ReplaySource(Source):
    """Sends the lines of a file of instrument data as if they were measured
    now - for trying AS4Field without an instrument. In GSI, code lines
    (41) go together with the measurement that follows them."""

    def __init__(self, on_line, on_status, path, interval=1.0, start_at=0):
        Source.__init__(self, on_line, on_status)
        self.path, self.interval = path, max(0.0, float(interval))
        self.start_at = int(start_at)
        self.label = os.path.basename(path)

    def run(self):
        try:
            with open(self.path, "r", encoding="latin-1") as fh:
                lines = [l for l in fh.read().splitlines() if l.strip()]
        except OSError as exc:
            self.status("error", "cannot read %s: %s" % (self.path, exc))
            return
        self.status("listening", "replaying %s (%d lines, every %g s)" % (self.label, len(lines), self.interval))
        held = []
        gsi = self.path.lower().endswith((".gsi", ".gs1", ".gs16"))
        for line in lines[self.start_at:]:
            words = parse_line(line) if gsi else {}
            if gsi and "41" in words and "11" not in words:
                held.append(line)
                continue
            if self.interval and self.halt.wait(self.interval):
                break
            if self.halt.is_set():
                break
            for l in held + [line]:
                self.on_line(l)
            held = []
        if not self.halt.is_set():
            for l in held:
                self.on_line(l)
            self.status("finished", "replay of %s finished" % self.label)
        else:
            self.status("stopped", "replay stopped")


def mac_port(dev):
    """macOS lists every port twice, /dev/tty.X and /dev/cu.X. For a connection
    that the computer opens (as to an instrument) /dev/cu.X is the right one:
    /dev/tty.X waits for the other side to signal and can hang on opening."""
    if sys.platform == "darwin" and dev and dev.startswith("/dev/tty."):
        return "/dev/cu." + dev[len("/dev/tty."):]
    return dev


def port_kind(dev, desc, hwid):
    """'bluetooth', 'bluetooth-in' (a port the computer only listens on), 'usb',
    'system' (never an instrument) or ''."""
    d, h = (desc or "").lower(), (hwid or "").upper()
    if any(x in dev for x in ("debug-console", "Bluetooth-Incoming-Port", "wlan-debug")):
        return "system"
    if "BTHENUM" in h or "bluetooth" in d or "rfcomm" in dev.lower():
        # Windows: the incoming port of a paired device carries no device address
        return "bluetooth-in" if re.search(r"&0{12}_", h) else "bluetooth"
    if "USB" in h or "usb" in d or "usbserial" in dev or "usbmodem" in dev:
        return "usb"
    return ""


def list_serial_ports():
    importlib.invalidate_caches()
    try:
        from serial.tools import list_ports
    except ImportError:
        return None
    out, seen = [], set()
    for p in list_ports.comports():
        dev = mac_port(p.device)
        if dev in seen:
            continue
        seen.add(dev)
        desc = p.description if p.description and p.description != "n/a" else ""
        out.append({"device": dev, "description": desc, "kind": port_kind(dev, desc, getattr(p, "hwid", ""))})
    rank = {"usb": 0, "bluetooth": 1, "": 2, "bluetooth-in": 3, "system": 4}
    out.sort(key=lambda p: (rank.get(p["kind"], 2), p["device"]))
    return out


# -------------------------------------------------------------------------
# Finding the instrument: first ask every port (GSI Online "GET/I/WI11" only
# reads the current point number, nothing is measured), then listen on all of
# them until a measurement comes in.
# -------------------------------------------------------------------------
GSI_SEEN = re.compile(r"(?:^|[\s*])\d{2}[.\d]{4}[+-][0-9A-Za-z.]|@[WE]\d{2,3}")
BAUDS = (115200, 9600, 19200, 38400, 57600, 4800, 2400, 1200)


def looks_gsi(text):
    return bool(GSI_SEEN.search(text or ""))


def find_instrument(ports, baud, progress, halt, listen=30):
    """ports: [{device, kind}] -> {port, baud, how, reply} or None.
    progress(phase, text) reports what happens."""
    import serial
    cands = [p for p in ports if p.get("kind") not in ("system", "bluetooth-in")]
    if not cands:
        progress("done", "no port to try")
        return None
    bauds = [int(baud)] + [b for b in BAUDS if b != int(baud)]
    usable = []
    for p in cands:
        dev, bt = p["device"], p.get("kind") == "bluetooth"
        for b in (bauds[:1] if bt else bauds):
            if halt.is_set():
                return None
            progress("ask", "%s: asking at %d baud%s" % (dev, b, " (Bluetooth: connecting can take a few seconds)" if bt else ""))
            try:
                ser = serial.Serial(dev, b, timeout=0.2, write_timeout=2)
            except Exception as exc:
                progress("ask", "%s: cannot be opened (%s)%s" % (dev, str(exc).split("\n")[0][:90],
                         " - is the instrument on, Bluetooth active and in reach?" if bt else ""))
                break
            if dev not in usable:
                usable.append(dev)
            buf = b""
            try:
                try:
                    ser.reset_input_buffer()
                except Exception:
                    pass
                ser.write(b"\r\nGET/I/WI11\r\n")
                t0 = time.time()
                while time.time() - t0 < (3.0 if bt else 0.8) and not halt.is_set():
                    buf += ser.read(256)
                    if looks_gsi(buf.decode("latin-1", "replace")):
                        break
            except Exception as exc:
                progress("ask", "%s: %s" % (dev, str(exc)[:90]))
            finally:
                try:
                    ser.close()
                except Exception:
                    pass
            txt = buf.decode("latin-1", "replace").strip()
            if looks_gsi(txt):
                return {"port": dev, "baud": b, "how": "answered", "reply": txt[:80]}
    if not usable:
        progress("done", "no port could be opened")
        return None
    # nobody answered: listen on every port at the chosen baud rate
    progress("listen", "Trigger a measurement on the instrument now (ALL / REC). Listening on %s." % ", ".join(usable))
    open_ = {}
    for dev in usable:
        try:
            open_[dev] = serial.Serial(dev, bauds[0], timeout=0)
        except Exception:
            pass
    bufs = {dev: b"" for dev in open_}
    t0 = time.time()
    try:
        while time.time() - t0 < listen and not halt.is_set():
            for dev, ser in open_.items():
                try:
                    data = ser.read(ser.in_waiting or 0)
                except Exception:
                    data = b""
                if data:
                    bufs[dev] += data
                    txt = bufs[dev].decode("latin-1", "replace")
                    if looks_gsi(txt):
                        return {"port": dev, "baud": bauds[0], "how": "measurement", "reply": txt.strip()[:80]}
                    if len(bufs[dev]) > 40:
                        progress("listen", "%s: data arrives, but not readable at %d baud - set the baud rate of the instrument here"
                                 % (dev, bauds[0]))
                        bufs[dev] = b""
            time.sleep(0.05)
    finally:
        for ser in open_.values():
            try:
                ser.close()
            except Exception:
                pass
    progress("done", "no instrument found")
    return None


# -------------------------------------------------------------------------
# Native file/folder dialogs (tkinter, in a separate process)
# -------------------------------------------------------------------------
DIALOG_TYPES = {
    "replay": [("Instrument data", "*.gsi *.GSI *.sdr *.SDR *.raw *.RAW *.rw5 *.RW5 *.txt *.TXT *.csv *.CSV"),
               ("All files", "*.*")],
    "dataset": [("Measurements", "*.gsi *.GSI *.sdr *.SDR *.raw *.RAW *.rw5 *.RW5 *.idx *.IDX *.txt *.TXT *.csv *.CSV *.asc"),
                ("All files", "*.*")],
    "master": [("ArchSurv point list", "*.csv *.CSV"), ("All files", "*.*")],
    "project": [("AS4Field project", "*.as4project"), ("All files", "*.*")],
    "zip": [("Backup of a project", "*.zip"), ("All files", "*.*")],
    "instrument": [("AS4Field instrument", "*.as4instrument"), ("All files", "*.*")],
    "cad": [("AS4CAD settings", "*.dat"), ("All files", "*.*")],
    "table": [("Tables and databases", "*.csv *.CSV *.txt *.tsv *.xlsx *.xlsm *.xls *.ods *.dbf *.DBF *.accdb *.mdb *.odb "
               "*.sqlite *.sqlite3 *.db *.gpkg"), ("All files", "*.*")],
    "data": [("Data", "*.dxf *.DXF *.shp *.SHP *.zip *.ZIP *.gpkg *.geojson *.json *.kml *.kmz *.gpx "
              "*.csv *.CSV *.gsi *.GSI *.sdr *.raw *.rw5 *.txt"), ("All files", "*.*")],
}


def native_dialog(kind, start=""):
    """Folder or file dialog of the system (tkinter, separate process)."""
    code = (
        "import os, sys, json, tkinter as tk\n"
        "from tkinter import filedialog\n"
        "r = tk.Tk(); r.withdraw(); r.attributes('-topmost', True)\n"
        "k, s, ft = sys.argv[1], sys.argv[2], json.loads(sys.argv[3])\n"
        "if k == 'folder':\n"
        "    p = filedialog.askdirectory(initialdir=s or None, title='AS4Field - folder')\n"
        "elif k in ('csvsave', 'inssave'):\n"
        "    p = filedialog.asksaveasfilename(initialdir=os.path.dirname(s) or None, initialfile=os.path.basename(s), title='AS4Field - save as', defaultextension=os.path.splitext(s)[1], filetypes=ft)\n"
        "elif k == 'save':\n"
        "    p = filedialog.asksaveasfilename(initialdir=s or None, title='AS4Field - master file', defaultextension='.csv', filetypes=ft)\n"
        "elif k == 'data':\n"
        "    p = filedialog.askopenfilenames(initialdir=s or None, title='AS4Field - add data', filetypes=ft)\n"
        "    p = '\\n'.join(p)\n"
        "else:\n"
        "    p = filedialog.askopenfilename(initialdir=s or None, title='AS4Field - choose a file', filetypes=ft)\n"
        "sys.stdout.write(p or '')\n")
    try:
        r = subprocess.run([sys.executable, "-c", code, kind, start or "", json.dumps(DIALOG_TYPES.get({"save": "master", "csvsave": "master", "inssave": "instrument"}.get(kind, kind), []))],
                           capture_output=True, text=True, timeout=900)
    except Exception:
        return None
    if r.returncode != 0:
        return None
    out = [os.path.normpath(p) for p in r.stdout.strip().split("\n") if p.strip()]
    return out


def open_in_explorer(path):
    try:
        if sys.platform.startswith("win"):
            os.startfile(path)
        elif sys.platform == "darwin":
            subprocess.Popen(["open", path])
        else:
            subprocess.Popen(["xdg-open", path])
    except Exception:
        pass


# -------------------------------------------------------------------------
# The window: an app window of Edge/Chrome if there is one, else the browser
# -------------------------------------------------------------------------
def open_window(url):
    cands = []
    if sys.platform.startswith("win"):
        for env in ("PROGRAMFILES(X86)", "PROGRAMFILES", "LOCALAPPDATA"):
            base = os.environ.get(env)
            if base:
                cands.append(os.path.join(base, "Microsoft", "Edge", "Application", "msedge.exe"))
                cands.append(os.path.join(base, "Google", "Chrome", "Application", "chrome.exe"))
        for exe in cands:
            if os.path.isfile(exe):
                try:
                    subprocess.Popen([exe, "--app=" + url, "--window-size=1320,880"])
                    return True
                except OSError:
                    pass
    elif sys.platform == "darwin":
        for app in ("Google Chrome", "Microsoft Edge", "Chromium"):
            if os.path.isdir("/Applications/%s.app" % app):
                try:
                    subprocess.Popen(["open", "-na", app, "--args", "--app=" + url, "--window-size=1320,880"])
                    return True
                except OSError:
                    pass
    else:
        for exe in ("google-chrome", "chromium", "chromium-browser", "microsoft-edge"):
            p = shutil.which(exe)
            if p:
                try:
                    subprocess.Popen([p, "--app=" + url, "--window-size=1320,880"],
                                     stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                    return True
                except OSError:
                    pass
    return webbrowser.open(url)



# -------------------------------------------------------------------------
# Database and table access, taken over from HMA (Harris Matrix Adapter)
# v1.0.2, same author, MIT licence: tables in files (CSV, Excel, LibreOffice
# Calc, dBase, Access, LibreOffice Base, SQLite) and online sources
# (Airtable, PostgreSQL, MySQL/MariaDB, FileMaker, Google Sheets). Read only:
# nothing is ever written into a database. The code below is HMA's own,
# unchanged apart from this header; its messages are German in the source
# and shown in English (HMA's own translations).
# -------------------------------------------------------------------------
import csv
from collections import Counter
from pathlib import Path
import xml.etree.ElementTree as ET
_HMA_EN = {
    "\n\nDie Access-Datenbank-Engine (OLE DB) wurde nicht gefunden bzw. passt nicht zur Version von Office/Python (32 oder 64 Bit). Mit installiertem Microsoft Office ist sie normalerweise vorhanden; sonst 'Microsoft Access Database Engine 2016 Redistributable' installieren. Alternativ die Tabelle in Access als CSV exportieren (Externe Daten > Exportieren > Textdatei).": "\n\nThe Access database engine (OLE DB) was not found or does not match the version of Office/Python (32 or 64 bit). It is normally present when Microsoft Office is installed; otherwise install 'Microsoft Access Database Engine 2016 Redistributable'. Alternatively, export the table from Access as CSV (External Data > Export > Text file).",
    '\n  Antwort von Airtable: {0}': '\n  Airtable response: {0}',
    '\nBenutzername oder Passwort stimmen nicht (oder der Benutzer darf sich von diesem Computer nicht anmelden).': '\nUsername or password is incorrect (or the user may not log in from this computer).',
    '\nBenutzername oder Passwort stimmen nicht (oder der Server erlaubt diesen Zugang nicht, pg_hba.conf).': '\nUsername or password is incorrect (or the server does not allow this access, pg_hba.conf).',
    '\nDem Benutzer fehlt die Leseberechtigung für diese Tabelle.': '\nThe user lacks read permission for this table.',
    '\nDie Tabelle/View wurde nicht gefunden.': '\nThe table/view was not found.',
    '\nDie angegebene Datenbank existiert nicht.': '\nThe specified database does not exist.',
    '  {0} Datensätze abgerufen …': '  {0} records retrieved …',
    " – Achtung: Verknüpfte Datensätze (recXXXX) konnten nicht aufgelöst werden. Bitte Spalten zuordnen (ID) bzw. unter 'Datenbank' eine Auflösungs-Spalte wählen.": " – Warning: linked records (recXXXX) could not be resolved. Please map the columns (ID) or choose a resolution column under 'Database'.",
    ', Verknüpfungen: {0} aufgelöst': ', links: {0} resolved',
    ', {0} nicht auflösbar (Verweis in andere Tabelle)': ', {0} not resolvable (link to another table)',
    '; ohne Werte in Airtable (als leere Spalte ergänzt): ': '; without values in Airtable (added as an empty column): ',
    'API-Schlüssel': 'API key',
    'Access-Dateien können nur unter Windows gelesen werden. Bitte die Tabelle in Access als CSV exportieren.': 'Access files can only be read on Windows. Please export the table from Access as CSV.',
    'Airtable hat die Anfragen begrenzt (Rate Limit). Bitte später erneut versuchen.': 'Airtable has rate-limited the requests. Please try again later.',
    'Airtable lehnt die Anfrage ab (z. B. unbekannter Feldname oder View).': 'Airtable rejects the request (e.g. unknown field name or view).',
    'Airtable meldet einen Fehler (HTTP {0}).': 'Airtable reports an error (HTTP {0}).',
    'Airtable-Rate-Limit erreicht – warte 30 Sekunden …': 'Airtable rate limit reached – waiting 30 seconds …',
    'Airtable: {0} Datensätze': 'Airtable: {0} records',
    'Aus dem Link konnte keine Google-Tabelle erkannt werden. Bitte die Adresse aus dem Browser kopieren (…/spreadsheets/d/…).': 'No Google spreadsheet could be recognised from the link. Please copy the address from the browser (…/spreadsheets/d/…).',
    "Base ID und Table ID sind erforderlich. Bitte im Tab 'Datenbank' eintragen.": "Base ID and table ID are required. Please enter them in the 'Database' tab.",
    'Base oder Tabelle nicht gefunden. Bitte Base ID (app…) und Table ID (tbl…) prüfen.': 'Base or table not found. Please check base ID (app…) and table ID (tbl…).',
    'Benutzer': 'User',
    'Benutzername oder Passwort stimmen nicht.': 'Username or password is incorrect.',
    "Bitte Server und Benutzer eintragen (Tab 'Datenbank').": "Please enter server and user (tab 'Database').",
    'Bitte den Benutzer eintragen.': 'Please enter the user.',
    'Bitte den Datenbanknamen eintragen (Name der FileMaker-Datei ohne .fmp12).': 'Please enter the database name (name of the FileMaker file without .fmp12).',
    'Bitte den Link zur Google-Tabelle eintragen.': 'Please enter the link to the Google spreadsheet.',
    'Bitte die Serveradresse eintragen (z. B. fm.beispiel.at).': 'Please enter the server address (e.g. fm.example.org).',
    "Bitte ein Layout wählen (Tab 'Datenbank', Knopf 'Layouts laden').": "Please choose a layout (tab 'Database', button 'Load layouts').",
    "Bitte eine Tabelle oder View wählen (Tab 'Datenbank', Knopf 'Tabellen laden').": "Please choose a table or view (tab 'Database', button 'Load tables').",
    'DBF-Datei konnte nicht gelesen werden: {0}': 'The DBF file could not be read: {0}',
    'DPAPI-Fehler': 'DPAPI error',
    'Das Layout wurde nicht gefunden.': 'The layout was not found.',
    'Das Lesen der Access-Datei hat zu lange gedauert (Zeitüberschreitung).': 'Reading the Access file took too long (timeout).',
    'Das Sicherheitszertifikat von Airtable konnte nicht geprüft werden: {0}': 'The security certificate of Airtable could not be verified: {0}',
    "Das Zertifikat des Servers wird nicht als vertrauenswürdig erkannt (z. B. selbstsigniert). Wenn du dem Server vertraust, 'Zertifikat nicht prüfen' aktivieren.": "The server's certificate is not recognised as trustworthy (e.g. self-signed). If you trust the server, enable 'Do not verify certificate'.",
    'Das ist kein Excel-Dokument im Format .xls (OLE2). Sehr alte Excel-Versionen (vor 5.0) werden nicht unterstützt – bitte in Excel als .xlsx oder .csv speichern.': 'This is not an Excel document in .xls format (OLE2). Very old Excel versions (before 5.0) are not supported – please save as .xlsx or .csv in Excel.',
    'Datei ist leer: {0}': 'File is empty: {0}',
    'Datenbank': 'Database',
    "Der API-Schlüssel ist ungültig oder abgelaufen. Bitte im Tab 'Datenbank' einen gültigen Personal Access Token eintragen.": "The API key is invalid or expired. Please enter a valid personal access token in the 'Database' tab.",
    "Der Server bietet keine verschlüsselte Verbindung (SSL) an, die Einstellung verlangt sie aber. Verschlüsselung auf 'bevorzugt' oder 'aus' stellen.": "The server does not offer an encrypted connection (SSL), but the setting requires it. Set encryption to 'preferred' or 'off'.",
    'Der Server hat keine gültige FileMaker-Antwort geliefert (HTTP {0}). Stimmen Adresse und Datenbankname, und ist die Data API am Server aktiviert?': 'The server did not return a valid FileMaker response (HTTP {0}). Are address and database name correct, and is the Data API enabled on the server?',
    'Der Server konnte sich bei der Anmeldung nicht ausweisen (SCRAM-Prüfung).': 'The server could not identify itself during login (SCRAM check).',
    "Der Server unterstützt keine verschlüsselte Verbindung (SSL), die Einstellung verlangt sie aber. Verschlüsselung auf 'bevorzugt' oder 'aus' stellen.": "The server does not support an encrypted connection (SSL), but the setting requires it. Set encryption to 'preferred' or 'off'.",
    "Der Server verlangt das Anmeldeverfahren '{0}', das HMA nicht unterstützt. Bitte einen Benutzer mit 'mysql_native_password' oder 'caching_sha2_password' verwenden.": "The server requires the authentication method '{0}', which HMA does not support. Please use a user with 'mysql_native_password' or 'caching_sha2_password'.",
    'Der Server verlangt ein Anmeldeverfahren (SCRAM-SHA-256-PLUS), das HMA nicht kann.': 'The server requires an authentication method (SCRAM-SHA-256-PLUS) that HMA cannot do.',
    'Der Server verlangt ein Anmeldeverfahren, das HMA nicht unterstützt (Code {0}; z. B. Kerberos/SSPI). Bitte einen Benutzer mit Passwort verwenden.': 'The server requires an authentication method that HMA does not support (code {0}; e.g. Kerberos/SSPI). Please use a user with a password.',
    "Der Server verlangt für diese Anmeldung eine verschlüsselte Verbindung (caching_sha2_password), sie ist aber nicht möglich. SSL am Server aktivieren oder einen Benutzer mit 'mysql_native_password' verwenden.": "For this login the server requires an encrypted connection (caching_sha2_password), but it is not possible. Enable SSL on the server or use a user with 'mysql_native_password'.",
    "Der Servername '{0}' wurde nicht gefunden. Bitte Adresse prüfen (und ggf. VPN/Netzwerk).": "The server name '{0}' was not found. Please check the address (and VPN/network if applicable).",
    'Die Abfrage hat keine Datensätze geliefert (leere Tabelle?).': 'The query returned no records (empty table?).',
    'Die Abfrage hat keine Datensätze geliefert. Bitte Base, Tabelle und View prüfen.': 'The query returned no records. Please check base, table and view.',
    'Die Access-Datei konnte nicht gelesen werden ({0}):\n{1}{2}': 'The Access file could not be read ({0}):\n{1}{2}',
    'Die Base-Datei konnte nicht geöffnet werden ({0}): {1}': 'The Base file could not be opened ({0}): {1}',
    'Die DBF-Datei enthält keine Spalten: {0}': 'The DBF file contains no columns: {0}',
    'Die DBF-Datei ist leer oder beschädigt: {0}': 'The DBF file is empty or damaged: {0}',
    "Die Data API ist für diese Datenbank/diesen Benutzer nicht aktiviert (Erweiterte Zugriffsrechte 'fmrest' im Rechtesatz des Benutzers).": "The Data API is not enabled for this database/user (extended privilege 'fmrest' in the user's privilege set).",
    'Die Datei enthält keine Tabellen.': 'The file contains no tables.',
    'Die Datei konnte nicht gelesen werden ({0}): {1}': 'The file could not be read ({0}): {1}',
    'Die Datei konnte nicht gelesen werden: {0}': 'The file could not be read: {0}',
    'Die Datenbank konnte nicht gelesen werden ({0}): {1}': 'The database could not be read ({0}): {1}',
    'Die Datenbank konnte nicht geöffnet werden (Name prüfen).': 'The database could not be opened (check the name).',
    'Die Excel-Datei (.xls) ist beschädigt oder hat einen nicht lesbaren Aufbau. Bitte in Excel oder LibreOffice öffnen und als .xlsx oder .csv speichern.': 'The Excel file (.xls) is damaged or has an unreadable structure. Please open it in Excel or LibreOffice and save as .xlsx or .csv.',
    'Die Excel-Datei enthält keine Tabellenblätter.': 'The Excel file contains no sheets.',
    'Die Excel-Datei ist passwortgeschützt/verschlüsselt und kann nicht gelesen werden.': 'The Excel file is password-protected/encrypted and cannot be read.',
    "Die Google-Tabelle ist nicht öffentlich lesbar. In Google Sheets 'Teilen' → Allgemeiner Zugriff → 'Jeder, der den Link hat' → 'Betrachter' einstellen (oder 'Datei → Im Web veröffentlichen'). Private Tabellen kann HMA nicht abrufen; dort bitte als .xlsx/.csv herunterladen.": "The Google spreadsheet is not publicly readable. In Google Sheets set 'Share' → General access → 'Anyone with the link' → 'Viewer' (or 'File → Share → Publish to web'). HMA cannot fetch private spreadsheets; download those as .xlsx/.csv instead.",
    'Die Google-Tabelle wurde nicht gefunden. Bitte den Link prüfen.': 'The Google spreadsheet was not found. Please check the link.',
    'Die ODS-Datei enthält keine Tabellenblätter.': 'The ODS file contains no sheets.',
    'Die ODS-Datei ist passwortgeschützt und kann nicht gelesen werden.': 'The ODS file is password-protected and cannot be read.',
    'Die ODS-Datei konnte nicht gelesen werden: {0}': 'The ODS file could not be read: {0}',
    'Die ODS-Tabelle ist ungewöhnlich groß (über 20 Millionen Zellen) und wird nicht gelesen. Bitte als .csv oder .xlsx speichern.': 'The ODS table is unusually large (over 20 million cells) and will not be read. Please save as .csv or .xlsx.',
    'Die Sitzung ist ungültig geworden.': 'The session has become invalid.',
    'Die Verbindung zu {0} wurde unterbrochen oder lieferte eine unerwartete Antwort ({1}).': 'The connection to {0} was interrupted or returned an unexpected response ({1}).',
    'Die verschlüsselte Verbindung (SSL/TLS) zu {0} ist fehlgeschlagen: {1}': 'The encrypted connection (SSL/TLS) to {0} failed: {1}',
    'Diese Base-Datei ist nur eine Verknüpfung auf eine externe Datenbank. Bitte die zugrunde liegende Datenbank-Datei (z. B. Access oder SQLite) direkt auswählen.': 'This Base file is only a link to an external database. Please select the underlying database file (e.g. Access or SQLite) directly.',
    'Diese Base-Datei speichert die Daten in einem Format, das ohne Zusatzsoftware nicht gelesen werden kann (CACHED-Tabellen). Bitte die Tabelle als CSV exportieren.': 'This Base file stores its data in a format that cannot be read without additional software (CACHED tables). Please export the table as CSV.',
    'Diese Base-Datei verwendet die eingebettete Firebird-Datenbank, die ohne Zusatzsoftware nicht gelesen werden kann. Bitte die Tabelle in LibreOffice als CSV exportieren (Tabelle öffnen, Daten kopieren in Calc, als CSV speichern) oder in Base unter Extras > SQL die Daten als Textdatei exportieren.': 'This Base file uses the embedded Firebird database, which cannot be read without additional software. Please export the table from LibreOffice as CSV (open the table, copy the data into Calc, save as CSV) or export the data as a text file in Base under Tools > SQL.',
    'Diese Excel-Datei ist zu alt (vor Excel 5.0). Bitte als .xlsx oder .csv speichern.': 'This Excel file is too old (before Excel 5.0). Please save as .xlsx or .csv.',
    "Eine unverschlüsselte Verbindung (http://) ist nicht erlaubt, weil dabei das Passwort im Klartext übertragen würde. Bitte die Adresse ohne 'http://' angeben (FileMaker verwendet https).": "An unencrypted connection (http://) is not allowed because the password would be sent in clear text. Please enter the address without 'http://' (FileMaker uses https).",
    "Es ist kein API-Schlüssel (Personal Access Token) eingetragen. Bitte im Tab 'Datenbank' eintragen.": "No API key (personal access token) has been entered. Please enter it in the 'Database' tab.",
    'Exit-Code {0}': 'Exit code {0}',
    'Fehler bei der Abfrage von Airtable: {0}': 'Error querying Airtable: {0}',
    'Fehler bei der Abfrage: {0}': 'Error during the query: {0}',
    'FileMaker (Fehler {0}): {1}': 'FileMaker (error {0}): {1}',
    'FileMaker, Layout {0}': 'FileMaker, layout {0}',
    'FileMaker: lese {0}, ab Datensatz {1} …': 'FileMaker: reading {0}, from record {1} …',
    'Google Sheets antwortet mit Fehler {0}.': 'Google Sheets responded with error {0}.',
    'Google Sheets: lade Tabelle …': 'Google Sheets: loading table …',
    'In der .xls-Datei wurde kein Tabellenstream gefunden (evtl. ältere Excel-Version oder verschlüsselt). Bitte als .xlsx oder .csv speichern.': 'No table stream was found in the .xls file (possibly an older Excel version or encrypted). Please save as .xlsx or .csv.',
    'In dieser Base-Datei wurde keine lesbare eingebettete Datenbank gefunden.': 'No readable embedded database was found in this Base file.',
    'In dieser Base-Datei wurden keine Tabellen gefunden.': 'No tables were found in this Base file.',
    'In {0} wurde keine Tabelle gefunden.': 'No table was found in {0}.',
    "Keine Berechtigung. Der Token braucht das Recht 'data.records:read' und muss Zugriff auf diese Base haben (airtable.com/create/tokens).": "No permission. The token needs the scope 'data.records:read' and must have access to this base (airtable.com/create/tokens).",
    'Keine Datensätze gefunden.': 'No records found.',
    'Keine Verbindung möglich: {0}\nBitte Adresse, Internetverbindung, VPN, Proxy/Firewall prüfen.': 'Connection not possible: {0}\nPlease check address, internet connection, VPN, proxy/firewall.',
    'Keine Verbindung zu Airtable möglich: {0}\nBitte Internetverbindung, Proxy/Firewall prüfen.': 'No connection to Airtable possible: {0}\nPlease check internet connection, proxy/firewall.',
    'MySQL/MariaDB, Tabelle {0}': 'MySQL/MariaDB, table {0}',
    'MySQL/MariaDB: lese {0} …': 'MySQL/MariaDB: reading {0} …',
    'MySQL/MariaDB: {0}{1}': 'MySQL/MariaDB: {0}{1}',
    'Mögliche Ursachen: Firmen-Proxy oder Virenschutz, der verschlüsselte Verbindungen untersucht, oder eine falsch gehende Systemuhr.': 'Possible causes: a company proxy or antivirus program that inspects encrypted connections, or a wrong system clock.',
    'PostgreSQL, Tabelle {0}': 'PostgreSQL, table {0}',
    'PostgreSQL: lese {0} …': 'PostgreSQL: reading {0} …',
    'Tabelle': 'Table',
    "Tabelle '{0}' ist leer.": "Table '{0}' is empty.",
    "Tabelle '{0}' konnte nicht gelesen werden: {1}": "Table '{0}' could not be read: {1}",
    'Tabelle ist leer: {0}': 'Table is empty: {0}',
    "Tipp (macOS): Im Ordner 'Programme/Python 3.x' die Datei 'Install Certificates.command' doppelklicken und HMA danach neu starten.": "Tip (macOS): In the folder 'Applications/Python 3.x' double-click the file 'Install Certificates.command', then restart HMA.",
    'Trennzeichen: ': 'Delimiter: ',
    'Unbekannte Datenquelle: {0}': 'Unknown data source: {0}',
    'Unbekannter Fehler': 'Unknown error',
    'Unerwartete Antwort bei der Anmeldung.': 'Unexpected response during login.',
    'Unerwartete Antwort des Servers ({0}). Ist das wirklich ein MySQL/MariaDB-Server?': 'Unexpected response from the server ({0}). Is this really a MySQL/MariaDB server?',
    'Unerwartete Antwort des Servers ({0}). Ist das wirklich ein PostgreSQL-Server?': 'Unexpected response from the server ({0}). Is this really a PostgreSQL server?',
    'Unerwartete Antwort des Servers. Ist das wirklich ein MySQL/MariaDB-Server?': 'Unexpected response from the server. Is this really a MySQL/MariaDB server?',
    'Unerwartete Antwort des Servers. Ist das wirklich ein PostgreSQL-Server?': 'Unexpected response from the server. Is this really a PostgreSQL server?',
    'Ungültige Antwort des Servers bei der Anmeldung.': 'Invalid response from the server during login.',
    "Ungültiger Port: '{0}'.": "Invalid port: '{0}'.",
    'Verbindung vom Server beendet': 'Connection closed by the server',
    'Verbindung zu {0} ({1}:{2}) fehlgeschlagen: {3}': 'Connection to {0} ({1}:{2}) failed: {3}',
    'Zeitüberschreitung bei der Verbindung zu {0} ({1}:{2}). Server nicht erreichbar, Adresse/Port oder Firewall/VPN prüfen.': 'Timeout while connecting to {0} ({1}:{2}). Server unreachable; check address/port or firewall/VPN.',
    '{0} auf {1}:{2} lehnt die Verbindung ab. Läuft der Server, stimmen Adresse und Port, und erlaubt er Verbindungen von diesem Computer?': '{0} at {1}:{2} refuses the connection. Is the server running, are address and port correct, and does it allow connections from this computer?',
    '{0} ist keine echte Excel-Datei, sondern eine Webseite (HTML) mit der Endung .xls. Bitte in Excel öffnen und als .xlsx oder .csv speichern.': '{0} is not a real Excel file but a web page (HTML) with the extension .xls. Please open it in Excel and save as .xlsx or .csv.',
    '{0}, Tabelle {1}': '{0}, table {1}',
}


def tr(text):
    return _HMA_EN.get(text, text)


DEFAULT_SETTINGS = {"delimiter": "auto", "encoding": "auto"}


def used_columns(schema):
    return []


class HMAError(Exception):
    """Fehler, der den Export abbricht."""


def _dpapi(data, encrypt):
    import ctypes
    from ctypes import wintypes

    class BLOB(ctypes.Structure):
        _fields_ = [("cbData", wintypes.DWORD), ("pbData", ctypes.POINTER(ctypes.c_char))]

    buf = ctypes.create_string_buffer(data, len(data))
    inb = BLOB(len(data), ctypes.cast(buf, ctypes.POINTER(ctypes.c_char)))
    outb = BLOB()
    crypt32, kernel32 = ctypes.windll.crypt32, ctypes.windll.kernel32
    fn = crypt32.CryptProtectData if encrypt else crypt32.CryptUnprotectData
    if not fn(ctypes.byref(inb), None, None, None, None, 0, ctypes.byref(outb)):
        raise OSError(tr("DPAPI-Fehler"))
    try:
        return ctypes.string_at(outb.pbData, outb.cbData)
    finally:
        kernel32.LocalFree(ctypes.cast(outb.pbData, ctypes.c_void_p))



def secret_available():
    return os.name == "nt"


def secret_encode(text):
    if not secret_available() or not text:
        return ""
    try:
        return "dpapi:" + base64.b64encode(_dpapi(text.encode("utf-8"), True)).decode("ascii")
    except Exception:
        return ""


def secret_decode(token):
    if not token or not str(token).startswith("dpapi:") or not secret_available():
        return ""
    try:
        return _dpapi(base64.b64decode(token[6:]), False).decode("utf-8")
    except Exception:
        return ""


# ---------------------------------------------------------------------------
# Datenbank-Anbindung (Airtable-API)
# ---------------------------------------------------------------------------

REC_RE = re.compile(r"^rec[A-Za-z0-9]{14}$")


def parse_airtable_url(text):
    """Liest Base-, Tabellen- und View-ID aus einer Airtable-Adresse."""
    out = {}
    for key, pat in (("base_id", r"\b(app[A-Za-z0-9]{14})\b"), ("table_id", r"\b(tbl[A-Za-z0-9]{14})\b"),
                     ("view_id", r"\b(viw[A-Za-z0-9]{14})\b")):
        mm = re.search(pat, text or "")
        if mm:
            out[key] = mm.group(1)
    return out


def _airtable_error(code, body):
    msg = ""
    try:
        j = json.loads(body)
        e = j.get("error")
        msg = (e.get("message") or e.get("type") or "") if isinstance(e, dict) else str(e or "")
    except Exception:
        msg = (body or "")[:200]
    base = {
        401: tr("Der API-Schlüssel ist ungültig oder abgelaufen. Bitte im Tab 'Datenbank' einen gültigen "
             "Personal Access Token eintragen."),
        403: tr("Keine Berechtigung. Der Token braucht das Recht 'data.records:read' und muss Zugriff auf diese "
             "Base haben (airtable.com/create/tokens)."),
        404: tr("Base oder Tabelle nicht gefunden. Bitte Base ID (app…) und Table ID (tbl…) prüfen."),
        422: tr("Airtable lehnt die Anfrage ab (z. B. unbekannter Feldname oder View)."),
        429: tr("Airtable hat die Anfragen begrenzt (Rate Limit). Bitte später erneut versuchen."),
    }.get(code, tr('Airtable meldet einen Fehler (HTTP {0}).').format(code))
    return base + (tr('\n  Antwort von Airtable: {0}').format(msg) if msg else "")


_SECURITY_BIN = "/usr/bin/security"


def _ssl_ctx():
    """Standard-SSL-Kontext. Auf dem Mac hat Python von python.org oft keine Zertifikate installiert
    ('Install Certificates.command' nicht ausgeführt); dann werden die Wurzelzertifikate des Systems
    (Schlüsselbund) nachgeladen. Nur Standardbibliothek, nur lesend."""
    import ssl
    ctx = ssl.create_default_context()
    if sys.platform == "darwin" and not os.environ.get("SSL_CERT_FILE"):
        try:
            if ctx.cert_store_stats().get("x509_ca", 0) == 0:
                import subprocess
                pem = ""
                for kc in (["/System/Library/Keychains/SystemRootCertificates.keychain"], ["/Library/Keychains/System.keychain"]):
                    r = subprocess.run([_SECURITY_BIN, "find-certificate", "-a", "-p"] + kc, capture_output=True,
                                       text=True, timeout=30)
                    if "BEGIN CERTIFICATE" in r.stdout:
                        pem += r.stdout
                if pem:
                    ctx.load_verify_locations(cadata=pem)
        except Exception:
            pass
    return ctx


def _cert_hint():
    """Zusatzhinweis bei Zertifikatsfehlern (je nach System)."""
    if sys.platform == "darwin":
        return "\n" + tr("Tipp (macOS): Im Ordner 'Programme/Python 3.x' die Datei 'Install Certificates.command' doppelklicken "
                         "und HMA danach neu starten.")
    return "\n" + tr("Mögliche Ursachen: Firmen-Proxy oder Virenschutz, der verschlüsselte Verbindungen untersucht, "
                     "oder eine falsch gehende Systemuhr.")


def airtable_fetch(db, api_key, log=None, timeout=30):
    """Holt alle Datensätze einer Tabelle/eines Views über die Airtable-REST-API (nur Standardbibliothek)."""
    import time
    import urllib.error
    import urllib.parse
    import urllib.request
    api_key = (api_key or "").strip()
    base, table = (db.get("base_id") or "").strip(), (db.get("table_id") or "").strip()
    if not api_key:
        raise HMAError(tr("Es ist kein API-Schlüssel (Personal Access Token) eingetragen. Bitte im Tab 'Datenbank' "
                        "eintragen."))
    if not base or not table:
        raise HMAError(tr("Base ID und Table ID sind erforderlich. Bitte im Tab 'Datenbank' eintragen."))
    url = f"https://api.airtable.com/v0/{urllib.parse.quote(base, safe='')}/{urllib.parse.quote(table, safe='')}"
    params0 = [("fields[]", f.strip()) for f in (db.get("fields") or "").split(",") if f.strip()]
    if (db.get("view_id") or "").strip():
        params0.append(("view", db["view_id"].strip()))
    if db.get("as_text", "1") == "1":  # Verknüpfungen als Text (Primärfeld der Zieltabelle) statt recXXXX
        params0 += [("cellFormat", "string"), ("timeZone", "UTC"), ("userLocale", "de")]
    records, offset, waits = [], None, 0
    while True:
        params = list(params0) + ([("offset", offset)] if offset else [])
        req = urllib.request.Request(url + ("?" + urllib.parse.urlencode(params) if params else ""),
                                     headers={"Authorization": f"Bearer {api_key}", "User-Agent": "HMA"})
        try:
            with urllib.request.urlopen(req, timeout=timeout, context=_ssl_ctx()) as resp:
                data = json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as e:
            try:
                body = e.read().decode("utf-8", errors="replace")
            except Exception:
                body = ""
            if e.code == 429 and waits < 5:
                waits += 1
                if log:
                    log(tr("Airtable-Rate-Limit erreicht – warte 30 Sekunden …"))
                time.sleep(30)
                continue
            raise HMAError(_airtable_error(e.code, body))
        except urllib.error.URLError as e:
            import ssl
            if isinstance(getattr(e, "reason", None), ssl.SSLCertVerificationError):
                raise HMAError(tr("Das Sicherheitszertifikat von Airtable konnte nicht geprüft werden: {0}").format(e.reason) + _cert_hint())
            raise HMAError(tr('Keine Verbindung zu Airtable möglich: {0}\nBitte Internetverbindung, Proxy/Firewall prüfen.').format(getattr(e, 'reason', e)))
        except (OSError, ValueError) as e:
            raise HMAError(tr('Fehler bei der Abfrage von Airtable: {0}').format(e))
        records.extend(data.get("records", []))
        offset = data.get("offset")
        if log:
            log(tr('  {0} Datensätze abgerufen …').format(len(records)))
        if not offset:
            break
        time.sleep(0.22)  # Airtable erlaubt höchstens 5 Anfragen pro Sekunde
    return records


def _flat_value(v):
    """Airtable-Wert -> Text bzw. Liste von Texten."""
    if v is None:
        return ""
    if isinstance(v, bool):
        return "True" if v else ""
    if isinstance(v, float):
        return str(int(v)) if v == int(v) else str(v)
    if isinstance(v, (int, str)):
        return str(v)
    if isinstance(v, dict):
        for k in ("name", "text", "url", "email", "label", "value", "error"):
            if k in v and isinstance(v[k], (str, int, float)):
                return str(v[k])
        return json.dumps(v, ensure_ascii=False)
    if isinstance(v, list):
        out = []
        for x in v:
            fx = _flat_value(x)
            out.extend(fx if isinstance(fx, list) else [fx])
        return out
    return str(v)


def records_to_table(records, db, schema):
    """Airtable-Datensätze -> (headers, rows, info) im gleichen Format wie load_table."""
    if not records:
        raise HMAError(tr("Die Abfrage hat keine Datensätze geliefert. Bitte Base, Tabelle und View prüfen."))
    cols = [f.strip() for f in (db.get("fields") or "").split(",") if f.strip()]
    if not cols:
        for r in records:
            for k in (r.get("fields") or {}):
                if k not in cols:
                    cols.append(k)
    absent = []
    if not (db.get("fields") or "").strip():
        # Airtable liefert Felder, die in KEINEM Datensatz einen Wert haben, gar nicht mit. Zugeordnete Spalten, die
        # deshalb fehlen, werden als leere Spalten ergänzt (sonst gäbe es einen Zuordnungsfehler, obwohl das Feld existiert).
        for _k, c in used_columns(schema):
            if c not in cols and c not in absent:
                absent.append(c)
        cols = cols + absent
    flat = [{c: _flat_value((r.get("fields") or {}).get(c, "")) for c in cols} for r in records]
    m, st = schema["mapping"], schema["settings"]
    resolve = (db.get("resolve_col") or "").strip()
    if resolve:
        label_cols = [resolve]
    elif st.get("ref_key_col"):
        label_cols = [st["ref_key_col"]]
    else:
        label_cols = [m[k] for k in ("id1", "id2", "id3", "id4") if m.get(k)]
    label_cols = [c for c in label_cols if c in cols]
    has_rec = any(isinstance(v, list) and any(REC_RE.match(x) for x in v) for row in flat for v in row.values())
    n_ok = n_open = 0
    labels = {}
    if has_rec and label_cols:
        for r, row in zip(records, flat):
            parts = [", ".join(v) if isinstance(v, list) else v for v in (row[c] for c in label_cols)]
            labels[r.get("id", "")] = "_".join(p for p in parts if p)
    rows = []
    for i, row in enumerate(flat):
        vals = []
        for c in cols:
            v = row[c]
            if isinstance(v, list):
                items = []
                for x in v:
                    if REC_RE.match(x):
                        if x in labels and labels[x]:
                            items.append(labels[x])
                            n_ok += 1
                        else:
                            items.append(x)
                            n_open += 1
                    else:
                        items.append(x)
                v = ", ".join(items)
            vals.append(v)
        rows.append((i + 2, vals))
    info = tr('Airtable: {0} Datensätze').format(len(records))
    if absent:
        info += (tr("; ohne Werte in Airtable (als leere Spalte ergänzt): ") + ", ".join(absent))
    if has_rec:
        if label_cols:
            info += tr(', Verknüpfungen: {0} aufgelöst').format(n_ok)
            if n_open:
                info += tr(', {0} nicht auflösbar (Verweis in andere Tabelle)').format(n_open)
        else:
            info += (tr(" – Achtung: Verknüpfte Datensätze (recXXXX) konnten nicht aufgelöst werden. "
                     "Bitte Spalten zuordnen (ID) bzw. unter 'Datenbank' eine Auflösungs-Spalte wählen."))
    return cols, rows, info



def _decode(raw: bytes, encoding: str) -> str:
    if encoding == "auto":
        if raw.startswith(b"\xff\xfe") or raw.startswith(b"\xfe\xff"):
            return raw.decode("utf-16")
        try:
            return raw.decode("utf-8-sig")
        except UnicodeDecodeError:
            return raw.decode("cp1252", errors="replace")
    return raw.decode(encoding, errors="replace")


def _detect_delimiter(text: str) -> str:
    first = text.split("\n", 1)[0]
    counts = {",": first.count(","), ";": first.count(";"), "\t": first.count("\t"), "|": first.count("|")}
    best = max(counts, key=counts.get)
    return best if counts[best] > 0 else ","


def _unique_headers(headers):
    seen = Counter()
    out = []
    for h in headers:
        seen[h] += 1
        out.append(h if seen[h] == 1 else f"{h} [{seen[h]}]")
    return out


_NS_MAIN = "{http://schemas.openxmlformats.org/spreadsheetml/2006/main}"
_NS_REL = "{http://schemas.openxmlformats.org/officeDocument/2006/relationships}"


def xlsx_sheet_names(path):
    with zipfile.ZipFile(path) as zf:
        wb = ET.fromstring(zf.read("xl/workbook.xml"))
        return [s.get("name") for s in wb.iter(_NS_MAIN + "sheet")]


def _xlsx_read(path, sheet):
    with zipfile.ZipFile(path) as zf:
        wb = ET.fromstring(zf.read("xl/workbook.xml"))
        rels = ET.fromstring(zf.read("xl/_rels/workbook.xml.rels"))
        targets = {r.get("Id"): r.get("Target") for r in rels}
        sheets = [(s.get("name"), s.get(_NS_REL + "id")) for s in wb.iter(_NS_MAIN + "sheet")]
        if not sheets:
            raise HMAError(tr("Die Excel-Datei enthält keine Tabellenblätter."))
        rid = next((r for n, r in sheets if n == sheet), sheets[0][1])
        target = targets[rid].lstrip("/")
        sheet_path = target if target.startswith("xl/") else "xl/" + target
        shared = []
        if "xl/sharedStrings.xml" in zf.namelist():
            for si in ET.fromstring(zf.read("xl/sharedStrings.xml")).iter(_NS_MAIN + "si"):
                shared.append("".join(t.text or "" for t in si.iter(_NS_MAIN + "t")))
        root = ET.fromstring(zf.read(sheet_path))
        datexf, date1904 = set(), False
        try:
            pr = wb.find(_NS_MAIN + "workbookPr")
            date1904 = pr is not None and pr.get("date1904") in ("1", "true")
            if "xl/styles.xml" in zf.namelist():
                st = ET.fromstring(zf.read("xl/styles.xml"))
                codes = {int(n.get("numFmtId")): n.get("formatCode", "") for n in st.iter(_NS_MAIN + "numFmt")}
                cx = st.find(_NS_MAIN + "cellXfs")
                for i, xf in enumerate(cx.findall(_NS_MAIN + "xf") if cx is not None else []):
                    fid = int(xf.get("numFmtId", "0"))
                    if fid in _BUILTIN_DATE_FMT or (fid in codes and _is_date_fmt(codes[fid])):
                        datexf.add(i)
        except (ET.ParseError, ValueError, KeyError):
            datexf = set()

    def col_index(ref):
        letters = re.match(r"[A-Z]+", ref).group(0)
        n = 0
        for ch in letters:
            n = n * 26 + (ord(ch) - 64)
        return n - 1

    table = []
    for row in root.iter(_NS_MAIN + "row"):
        vals = {}
        for c in row.findall(_NS_MAIN + "c"):
            t = c.get("t")
            v = c.find(_NS_MAIN + "v")
            if t == "inlineStr":
                txt = "".join(x.text or "" for x in c.iter(_NS_MAIN + "t"))
            elif v is None or v.text is None:
                txt = ""
            elif t == "s":
                txt = shared[int(v.text)]
            elif t in ("str", "e", "d"):
                txt = v.text
            elif t == "b":
                txt = "TRUE" if v.text == "1" else "FALSE"
            else:
                try:
                    f = float(v.text)
                    if c.get("s", "").isdigit() and int(c.get("s")) in datexf:
                        txt = _excel_date(f, date1904)
                    else:
                        txt = str(int(f)) if f.is_integer() else format(f, ".15g")
                except ValueError:
                    txt = v.text
            vals[col_index(c.get("r"))] = txt
        width = (max(vals) + 1) if vals else 0
        table.append((int(row.get("r", len(table) + 1)), [vals.get(i, "") for i in range(width)]))
    return table


# ---------------------------------------------------------------------------
# Datenbank-Server (nur lesend, nur Standardbibliothek): PostgreSQL, MySQL/MariaDB, FileMaker, Google Sheets
# ---------------------------------------------------------------------------
DB_PROVIDERS = [("airtable", "Airtable"), ("postgres", "PostgreSQL"), ("mysql", "MySQL / MariaDB"),
                ("filemaker", "FileMaker (Data API)"), ("gsheets", "Google Sheets")]
DB_PROVIDER_NAME = dict(DB_PROVIDERS)
DB_DEFAULT_PORT = {"postgres": "5432", "mysql": "3306"}


def _net_error(e, what, host, port):
    import socket
    import ssl
    if isinstance(e, socket.timeout) or isinstance(e, TimeoutError):
        return HMAError(tr('Zeitüberschreitung bei der Verbindung zu {0} ({1}:{2}). Server nicht erreichbar, Adresse/Port oder '
                           'Firewall/VPN prüfen.').format(what, host, port))
    if isinstance(e, socket.gaierror):
        return HMAError(tr("Der Servername '{0}' wurde nicht gefunden. Bitte Adresse prüfen (und ggf. VPN/Netzwerk).").format(host))
    if isinstance(e, ConnectionRefusedError):
        return HMAError(tr('{0} auf {1}:{2} lehnt die Verbindung ab. Läuft der Server, stimmen Adresse und Port, und erlaubt er '
                           'Verbindungen von diesem Computer?').format(what, host, port))
    if isinstance(e, ssl.SSLError):
        return HMAError(tr('Die verschlüsselte Verbindung (SSL/TLS) zu {0} ist fehlgeschlagen: {1}').format(what, e))
    return HMAError(tr('Verbindung zu {0} ({1}:{2}) fehlgeschlagen: {3}').format(what, host, port, e))


def _db_port(db, prov):
    p = (db.get("port") or "").strip() or DB_DEFAULT_PORT.get(prov, "")
    if not p.isdigit() or not 0 < int(p) < 65536:
        raise HMAError(tr("Ungültiger Port: '{0}'.").format(p))
    return int(p)


# --- PostgreSQL ---
def _pg_array(s):
    """PostgreSQL-Array-Literal '{a,"b c",NULL}' -> 'a, b c' (leer bei NULL-Elementen)."""
    if not (s.startswith("{") and s.endswith("}")):
        return s
    items, cur, q, esc, depth, was_q = [], [], False, False, 0, False
    for ch in s[1:-1]:
        if esc:
            cur.append(ch)
            esc = False
        elif ch == "\\" and q:
            esc = True
        elif ch == '"':
            q = not q
            was_q = True
        elif not q and ch == "{":
            depth += 1
            cur.append(ch)
        elif not q and ch == "}":
            depth -= 1
            cur.append(ch)
        elif ch == "," and not q and depth == 0:
            items.append(("".join(cur), was_q))
            cur, was_q = [], False
        else:
            cur.append(ch)
    if cur or was_q or items:
        items.append(("".join(cur), was_q))
    return ", ".join("" if (t == "NULL" and not w) else t for t, w in items)


_PG_ARRAY_OIDS = {1000, 1001, 1005, 1006, 1007, 1009, 1014, 1015, 1016, 1021, 1022, 1115, 1182, 1183, 1231, 1270}
_PG_FLOAT_OIDS = {700, 701, 1700}


class _SslFallback(Exception):
    """Interner Hinweis: Verschlüsselung ließ sich nicht aushandeln; bei 'bevorzugt' ohne SSL weitermachen."""


def _guard_query(name):
    """Wandelt Verbindungsabbrüche und Protokollfehler beim Abfragen in verständliche Meldungen um."""
    import functools
    import struct as _st

    def deco(fn):
        @functools.wraps(fn)
        def wrapper(self, *a, **k):
            try:
                return fn(self, *a, **k)
            except HMAError:
                raise
            except OSError as e:
                raise _net_error(e, name, getattr(self, "host", "?"), getattr(self, "port", "?"))
            except (EOFError, ValueError, IndexError, _st.error) as e:
                raise HMAError(tr('Die Verbindung zu {0} wurde unterbrochen oder lieferte eine unerwartete Antwort ({1}).').format(name, e))
        return wrapper
    return deco


class PgConnection:
    """Minimaler PostgreSQL-Client (Protokoll 3.0, Simple Query). Nur lesender Zugriff."""

    def __init__(self, host, port, user, password, database, sslmode="prefer", timeout=20):
        import socket
        self.sock = None
        self.timeout = timeout
        self.host, self.port = host, port
        if sslmode not in ("disable", "prefer", "require", "verify-full"):
            sslmode = "prefer"
        for mode in (["prefer", "disable"] if sslmode == "prefer" else [sslmode]):
            try:
                self.sock = socket.create_connection((host, port), timeout=timeout)
            except OSError as e:
                raise _net_error(e, "PostgreSQL", host, port)
            try:
                self._negotiate_ssl(mode)
                self._startup(user, password, database)
                return
            except _SslFallback:  # "bevorzugt": TLS-Aushandlung scheiterte -> wie libpq ohne Verschlüsselung erneut versuchen
                self.close()
            except HMAError:
                self.close()
                raise
            except OSError as e:
                self.close()
                raise _net_error(e, "PostgreSQL", host, port)
            except (EOFError, ValueError, IndexError) as e:
                self.close()
                raise HMAError(tr('Unerwartete Antwort des Servers ({0}). Ist das wirklich ein PostgreSQL-Server?').format(e))

    # -- Grundfunktionen --
    def _recv(self, n):
        buf = bytearray()
        while len(buf) < n:
            chunk = self.sock.recv(n - len(buf))
            if not chunk:
                raise EOFError(tr("Verbindung vom Server beendet"))
            buf += chunk
        return bytes(buf)

    def _read_msg(self):
        import struct
        t = self._recv(1)
        ln = struct.unpack(">I", self._recv(4))[0]
        return t, self._recv(ln - 4) if ln > 4 else b""

    def _send(self, t, payload=b""):
        import struct
        self.sock.sendall(t + struct.pack(">I", len(payload) + 4) + payload)

    def _negotiate_ssl(self, mode):
        import ssl
        import struct
        if mode == "disable":
            return
        self.sock.sendall(struct.pack(">II", 8, 80877103))
        ans = self._recv(1)
        if ans == b"S":
            if mode == "verify-full":
                ctx = _ssl_ctx()
            else:
                ctx = ssl.create_default_context()
                ctx.check_hostname = False
                ctx.verify_mode = ssl.CERT_NONE
            try:
                self.sock = ctx.wrap_socket(self.sock, server_hostname=self.host)
            except ssl.SSLError as e:
                if mode == "prefer":
                    raise _SslFallback()
                raise _net_error(e, "PostgreSQL", self.host, self.port)
        elif mode in ("require", "verify-full"):
            raise HMAError(tr("Der Server unterstützt keine verschlüsselte Verbindung (SSL), die Einstellung verlangt "
                           "sie aber. Verschlüsselung auf 'bevorzugt' oder 'aus' stellen."))
        elif ans != b"N":
            raise HMAError(tr("Unerwartete Antwort des Servers. Ist das wirklich ein PostgreSQL-Server?"))

    @staticmethod
    def _err(payload):
        f = {}
        for part in payload.split(b"\0"):
            if part:
                f[chr(part[0])] = part[1:].decode("utf-8", errors="replace")
        return f

    def _raise_server_error(self, payload):
        f = self._err(payload)
        code, msg = f.get("C", ""), f.get("M", tr("Unbekannter Fehler"))
        hint = ""
        if code in ("28P01", "28000"):
            hint = tr("\nBenutzername oder Passwort stimmen nicht (oder der Server erlaubt diesen Zugang nicht, pg_hba.conf).")
        elif code == "3D000":
            hint = tr("\nDie angegebene Datenbank existiert nicht.")
        elif code == "42501":
            hint = tr("\nDem Benutzer fehlt die Leseberechtigung für diese Tabelle.")
        elif code == "42P01":
            hint = tr("\nDie Tabelle/View wurde nicht gefunden.")
        raise HMAError(f"PostgreSQL: {msg}{hint}")

    def _startup(self, user, password, database):
        import base64
        import hashlib
        import hmac
        import os
        import struct
        params = b"".join(k.encode() + b"\0" + v.encode("utf-8") + b"\0" for k, v in
                          (("user", user), ("database", database or user), ("client_encoding", "UTF8"),
                           ("application_name", "HMA")))
        body = struct.pack(">I", 196608) + params + b"\0"
        self.sock.sendall(struct.pack(">I", len(body) + 4) + body)
        scram = None
        while True:
            t, p = self._read_msg()
            if t == b"E":
                self._raise_server_error(p)
            elif t == b"R":
                code = struct.unpack(">I", p[:4])[0]
                if code == 0:
                    continue
                if code == 3:
                    self._send(b"p", password.encode("utf-8") + b"\0")
                elif code == 5:
                    inner = hashlib.md5(password.encode("utf-8") + user.encode("utf-8")).hexdigest()
                    self._send(b"p", b"md5" + hashlib.md5(inner.encode() + p[4:8]).hexdigest().encode() + b"\0")
                elif code == 10:
                    if b"SCRAM-SHA-256\0" not in p[4:] and b"SCRAM-SHA-256" not in p[4:]:
                        raise HMAError(tr("Der Server verlangt ein Anmeldeverfahren (SCRAM-SHA-256-PLUS), das HMA nicht kann."))
                    import unicodedata
                    pw = unicodedata.normalize("NFKC", password).encode("utf-8")
                    nonce = base64.b64encode(os.urandom(18)).decode()
                    bare = f"n=,r={nonce}"
                    first = ("n,," + bare).encode()
                    self._send(b"p", b"SCRAM-SHA-256\0" + struct.pack(">I", len(first)) + first)
                    scram = {"pw": pw, "nonce": nonce, "bare": bare}
                elif code == 11 and scram:
                    srv = p[4:].decode()
                    kv = dict(x.split("=", 1) for x in srv.split(","))
                    if not kv["r"].startswith(scram["nonce"]):
                        raise HMAError(tr("Ungültige Antwort des Servers bei der Anmeldung."))
                    salted = hashlib.pbkdf2_hmac("sha256", scram["pw"], base64.b64decode(kv["s"]), int(kv["i"]))
                    ck = hmac.new(salted, b"Client Key", "sha256").digest()
                    final0 = f"c=biws,r={kv['r']}"
                    auth = f"{scram['bare']},{srv},{final0}".encode()
                    sig = hmac.new(hashlib.sha256(ck).digest(), auth, "sha256").digest()
                    proof = base64.b64encode(bytes(a ^ b for a, b in zip(ck, sig))).decode()
                    scram["server_sig"] = hmac.new(hmac.new(salted, b"Server Key", "sha256").digest(), auth,
                                                   "sha256").digest()
                    self._send(b"p", f"{final0},p={proof}".encode())
                elif code == 12 and scram:
                    v = dict(x.split("=", 1) for x in p[4:].decode().split(",")).get("v", "")
                    if base64.b64decode(v) != scram["server_sig"]:
                        raise HMAError(tr("Der Server konnte sich bei der Anmeldung nicht ausweisen (SCRAM-Prüfung)."))
                else:
                    raise HMAError(tr('Der Server verlangt ein Anmeldeverfahren, das HMA nicht unterstützt (Code {0}; z. B. '
                                      'Kerberos/SSPI). Bitte einen Benutzer mit Passwort verwenden.').format(code))
            elif t == b"Z":
                return

    @_guard_query("PostgreSQL")
    def query(self, sql):
        """Führt EINE Abfrage innerhalb einer READ-ONLY-Transaktion aus. Gibt (Spalten, Zeilen) zurück."""
        import struct
        self.sock.sendall(self._msg(b"Q", b"BEGIN READ ONLY\0"))
        self._drain()
        try:
            self._send(b"Q", sql.encode("utf-8") + b"\0")
            cols, oids, rows = [], [], []
            err = None
            while True:
                t, p = self._read_msg()
                if t == b"T":
                    n = struct.unpack(">H", p[:2])[0]
                    off, cols, oids = 2, [], []
                    for _ in range(n):
                        end = p.index(b"\0", off)
                        cols.append(p[off:end].decode("utf-8", errors="replace"))
                        oids.append(struct.unpack(">I", p[end + 7:end + 11])[0])
                        off = end + 19
                elif t == b"D":
                    n = struct.unpack(">H", p[:2])[0]
                    off, vals = 2, []
                    for i in range(n):
                        ln = struct.unpack(">i", p[off:off + 4])[0]
                        off += 4
                        if ln < 0:
                            vals.append("")
                            continue
                        raw = p[off:off + ln].decode("utf-8", errors="replace")
                        off += ln
                        oid = oids[i] if i < len(oids) else 0
                        if oid == 16:
                            raw = "TRUE" if raw == "t" else "FALSE"
                        elif oid in _PG_ARRAY_OIDS:
                            raw = _pg_array(raw)
                        elif oid in _PG_FLOAT_OIDS:
                            try:
                                from decimal import Decimal
                                raw = format(Decimal(raw).normalize(), "f") if raw[-1:].isdigit() else raw
                            except Exception:
                                pass
                        vals.append(raw)
                    rows.append(vals)
                elif t == b"E":
                    err = p
                elif t == b"Z":
                    break
            if err:
                self._raise_server_error(err)
            return cols, rows
        finally:
            try:
                self.sock.sendall(self._msg(b"Q", b"ROLLBACK\0"))
                self._drain()
            except Exception:
                pass

    @staticmethod
    def _msg(t, payload):
        import struct
        return t + struct.pack(">I", len(payload) + 4) + payload

    def _drain(self):
        while True:
            t, p = self._read_msg()
            if t == b"E":
                self._raise_server_error(p)
            if t == b"Z":
                return

    def close(self):
        try:
            if self.sock:
                try:
                    self._send(b"X")
                except Exception:
                    pass
                self.sock.close()
        finally:
            self.sock = None


def _pg_ident(name):
    return '"' + name.replace('"', '""') + '"'


def _pg_connect(db, password):
    host = (db.get("host") or "").strip()
    user = (db.get("user") or "").strip()
    if not host or not user:
        raise HMAError(tr("Bitte Server und Benutzer eintragen (Tab 'Datenbank')."))
    return PgConnection(host, _db_port(db, "postgres"), user, password or "", (db.get("dbname") or "").strip(),
                        (db.get("sslmode") or "prefer").strip())


def pg_list_tables(db, password):
    conn = _pg_connect(db, password)
    try:
        _c, rows = conn.query(
            "SELECT table_schema, table_name FROM information_schema.tables "
            "WHERE table_schema NOT IN ('pg_catalog','information_schema') AND table_schema NOT LIKE 'pg\\_toast%' "
            "UNION SELECT schemaname, matviewname FROM pg_matviews ORDER BY 1, 2")
    finally:
        conn.close()
    return [(a if a != "public" else "") + ("." if a != "public" else "") + b for a, b in rows]


def pg_read_table(db, password, log=None):
    table = (db.get("table") or "").strip()
    if not table:
        raise HMAError(tr("Bitte eine Tabelle oder View wählen (Tab 'Datenbank', Knopf 'Tabellen laden')."))
    if "." in table:
        sch, name = table.split(".", 1)
        ref = _pg_ident(sch) + "." + _pg_ident(name)
    else:
        ref = _pg_ident(table)
    conn = _pg_connect(db, password)
    try:
        if log:
            log(tr('PostgreSQL: lese {0} …').format(table))
        cols, rows = conn.query("SELECT * FROM " + ref)
    finally:
        conn.close()
    return _server_table(cols, rows, tr('PostgreSQL, Tabelle {0}').format(table))


def _server_table(cols, rows, info):
    headers = _unique_headers([str(c).strip() for c in cols])
    out = [(i, (list(r) + [""] * len(headers))[:len(headers)]) for i, r in enumerate(rows, start=2)
           if any(str(x).strip() for x in r)]
    if not out:
        raise HMAError(tr("Die Abfrage hat keine Datensätze geliefert (leere Tabelle?)."))
    return headers, out, info


# --- MySQL / MariaDB ---
class MySqlConnection:
    """Minimaler MySQL/MariaDB-Client (Textprotokoll). Nur lesender Zugriff (START TRANSACTION READ ONLY)."""
    CAP_LONG_PASSWORD, CAP_CONNECT_WITH_DB, CAP_PROTOCOL_41 = 0x1, 0x8, 0x200
    CAP_SSL, CAP_SECURE_CONNECTION, CAP_PLUGIN_AUTH = 0x800, 0x8000, 0x80000
    CAP_PLUGIN_AUTH_LENENC = 0x200000

    def __init__(self, host, port, user, password, database, sslmode="prefer", timeout=20):
        import socket
        self.sock, self.seq, self.host, self.port = None, 0, host, port
        sslmode = sslmode if sslmode in ("disable", "prefer", "require") else "prefer"
        for mode in (["prefer", "disable"] if sslmode == "prefer" else [sslmode]):
            try:
                self.sock = socket.create_connection((host, port), timeout=timeout)
            except OSError as e:
                raise _net_error(e, "MySQL/MariaDB", host, port)
            try:
                self._handshake(user, password, database, mode)
                return
            except _SslFallback:
                self.close()
            except HMAError:
                self.close()
                raise
            except OSError as e:
                self.close()
                raise _net_error(e, "MySQL/MariaDB", host, port)
            except (EOFError, ValueError, IndexError) as e:
                self.close()
                raise HMAError(tr('Unerwartete Antwort des Servers ({0}). Ist das wirklich ein MySQL/MariaDB-Server?').format(e))

    def _recv(self, n):
        buf = bytearray()
        while len(buf) < n:
            c = self.sock.recv(n - len(buf))
            if not c:
                raise EOFError(tr("Verbindung vom Server beendet"))
            buf += c
        return bytes(buf)

    def _read_packet(self):
        out = b""
        while True:
            h = self._recv(4)
            ln = h[0] | (h[1] << 8) | (h[2] << 16)
            self.seq = (h[3] + 1) & 0xFF
            out += self._recv(ln)
            if ln < 0xFFFFFF:
                return out

    def _send_packet(self, payload):
        while True:
            chunk, payload = payload[:0xFFFFFF], payload[0xFFFFFF:]
            n = len(chunk)
            self.sock.sendall(bytes((n & 0xFF, (n >> 8) & 0xFF, (n >> 16) & 0xFF, self.seq)) + chunk)
            self.seq = (self.seq + 1) & 0xFF
            if n < 0xFFFFFF:
                return

    @staticmethod
    def _lenenc(b, off):
        c = b[off]
        if c < 0xFB:
            return c, off + 1
        if c == 0xFC:
            return int.from_bytes(b[off + 1:off + 3], "little"), off + 3
        if c == 0xFD:
            return int.from_bytes(b[off + 1:off + 4], "little"), off + 4
        if c == 0xFE:
            return int.from_bytes(b[off + 1:off + 9], "little"), off + 9
        return None, off + 1  # 0xFB = NULL

    @staticmethod
    def _raise_err(p):
        code = int.from_bytes(p[1:3], "little")
        msg = p[9:].decode("utf-8", errors="replace") if p[3:4] == b"#" else p[3:].decode("utf-8", errors="replace")
        hint = ""
        if code in (1045, 1044):
            hint = tr("\nBenutzername oder Passwort stimmen nicht (oder der Benutzer darf sich von diesem Computer nicht anmelden).")
        elif code == 1049:
            hint = tr("\nDie angegebene Datenbank existiert nicht.")
        elif code in (1142, 1143):
            hint = tr("\nDem Benutzer fehlt die Leseberechtigung für diese Tabelle.")
        elif code == 1146:
            hint = tr("\nDie Tabelle/View wurde nicht gefunden.")
        raise HMAError(tr('MySQL/MariaDB: {0}{1}').format(msg, hint))

    @staticmethod
    def _scramble(plugin, pw, salt):
        import hashlib
        if not pw:
            return b""
        pw = pw.encode("utf-8")
        if plugin == "mysql_native_password":
            s1 = hashlib.sha1(pw).digest()
            s3 = hashlib.sha1(salt[:20] + hashlib.sha1(s1).digest()).digest()
            return bytes(a ^ b for a, b in zip(s1, s3))
        if plugin == "caching_sha2_password":
            s1 = hashlib.sha256(pw).digest()
            s3 = hashlib.sha256(hashlib.sha256(s1).digest() + salt[:20]).digest()
            return bytes(a ^ b for a, b in zip(s1, s3))
        raise HMAError(tr("Der Server verlangt das Anmeldeverfahren '{0}', das HMA nicht unterstützt. Bitte einen Benutzer mit "
                          "'mysql_native_password' oder 'caching_sha2_password' verwenden.").format(plugin))

    def _handshake(self, user, password, database, sslmode):
        import ssl
        import struct
        p = self._read_packet()
        if p[0] == 0xFF:
            self._raise_err(p)
        if p[0] != 10:
            raise HMAError(tr("Unerwartete Antwort des Servers. Ist das wirklich ein MySQL/MariaDB-Server?"))
        off = p.index(b"\0", 1) + 1
        off += 4
        salt = p[off:off + 8]
        off += 9
        caps = struct.unpack_from("<H", p, off)[0]
        off += 5
        caps |= struct.unpack_from("<H", p, off)[0] << 16
        off += 2
        auth_len = p[off]
        off += 11
        salt += p[off:off + max(13, auth_len - 8) - 1]
        off += max(13, auth_len - 8)
        plugin = p[off:].split(b"\0")[0].decode("ascii", errors="ignore") or "mysql_native_password"
        cf = (self.CAP_LONG_PASSWORD | self.CAP_PROTOCOL_41 | self.CAP_SECURE_CONNECTION | self.CAP_PLUGIN_AUTH
              | self.CAP_PLUGIN_AUTH_LENENC | (self.CAP_CONNECT_WITH_DB if database else 0))
        tls = False
        if sslmode != "disable" and caps & self.CAP_SSL:
            cf |= self.CAP_SSL
            self._send_packet(struct.pack("<IIB", cf, 1 << 24, 45) + b"\0" * 23)
            ctx = ssl.create_default_context()
            ctx.check_hostname = False
            ctx.verify_mode = ssl.CERT_NONE
            try:
                self.sock = ctx.wrap_socket(self.sock, server_hostname=self.host)
            except ssl.SSLError as e:
                if sslmode == "prefer":
                    raise _SslFallback()
                raise _net_error(e, "MySQL/MariaDB", self.host, self.port)
            tls = True
        elif sslmode == "require":
            raise HMAError(tr("Der Server bietet keine verschlüsselte Verbindung (SSL) an, die Einstellung verlangt sie "
                           "aber. Verschlüsselung auf 'bevorzugt' oder 'aus' stellen."))
        tok = self._scramble(plugin, password, salt)
        resp = (struct.pack("<IIB", cf, 1 << 24, 45) + b"\0" * 23 + user.encode("utf-8") + b"\0"
                + bytes([len(tok)]) + tok + ((database or "").encode("utf-8") + b"\0" if database else b"")
                + plugin.encode() + b"\0")
        self._send_packet(resp)
        while True:
            p = self._read_packet()
            if p[0] == 0x00:
                return
            if p[0] == 0xFF:
                self._raise_err(p)
            if p[0] == 0xFE:  # Wechsel des Anmeldeverfahrens
                plugin = p[1:].split(b"\0")[0].decode("ascii", errors="ignore")
                salt = p[1 + len(plugin) + 1:].rstrip(b"\0")
                self._send_packet(self._scramble(plugin, password, salt))
            elif p[0] == 0x01:  # AuthMoreData (caching_sha2_password)
                if p[1:2] == b"\x03":
                    continue  # schnelle Anmeldung ok, es folgt OK-Paket
                if p[1:2] == b"\x04":
                    if not tls:
                        raise HMAError(tr("Der Server verlangt für diese Anmeldung eine verschlüsselte Verbindung "
                                       "(caching_sha2_password), sie ist aber nicht möglich. SSL am Server aktivieren "
                                       "oder einen Benutzer mit 'mysql_native_password' verwenden."))
                    self._send_packet(password.encode("utf-8") + b"\0")
                else:
                    raise HMAError(tr("Unerwartete Antwort bei der Anmeldung."))
            else:
                raise HMAError(tr("Unerwartete Antwort bei der Anmeldung."))

    def _cmd(self, sql):
        self.seq = 0
        self._send_packet(b"\x03" + sql.encode("utf-8"))

    def _exec(self, sql):
        """Befehl ohne Ergebnismenge (BEGIN, ROLLBACK …)."""
        self._cmd(sql)
        p = self._read_packet()
        if p[0] == 0xFF:
            self._raise_err(p)

    @_guard_query("MySQL/MariaDB")
    def query(self, sql):
        self._exec("START TRANSACTION READ ONLY")
        try:
            self._cmd(sql)
            p = self._read_packet()
            if p[0] == 0xFF:
                self._raise_err(p)
            if p[0] == 0x00:
                return [], []
            ncol, _o = self._lenenc(p, 0)
            cols, types = [], []
            for _ in range(ncol):
                d = self._read_packet()
                o = 0
                vals = []
                for _i in range(6):  # catalog, schema, table, org_table, name, org_name
                    ln, o = self._lenenc(d, o)
                    vals.append(d[o:o + ln])
                    o += ln
                o += 1  # 0x0c
                o += 2 + 4  # charset, length
                cols.append(vals[4].decode("utf-8", errors="replace"))
                types.append(d[o])
            p = self._read_packet()  # EOF nach den Spalten
            rows = []
            while True:
                p = self._read_packet()
                if p[0] == 0xFE and len(p) < 9:
                    break
                if p[0] == 0xFF:
                    self._raise_err(p)
                o, vals = 0, []
                for t in types:
                    ln, o = self._lenenc(p, o)
                    if ln is None:
                        vals.append("")
                        continue
                    v = p[o:o + ln].decode("utf-8", errors="replace")
                    o += ln
                    if t in (0, 4, 5, 246) and v and v[-1:].isdigit():  # DECIMAL/FLOAT/DOUBLE
                        try:
                            from decimal import Decimal
                            v = format(Decimal(v).normalize(), "f")
                        except Exception:
                            pass
                    elif v.startswith("0000-00-00"):
                        v = ""
                    vals.append(v)
                rows.append(vals)
            return cols, rows
        finally:
            try:
                self._exec("ROLLBACK")
            except Exception:
                pass

    def close(self):
        try:
            if self.sock:
                try:
                    self.seq = 0
                    self._send_packet(b"\x01")
                except Exception:
                    pass
                self.sock.close()
        finally:
            self.sock = None


def _my_connect(db, password):
    host = (db.get("host") or "").strip()
    user = (db.get("user") or "").strip()
    if not host or not user:
        raise HMAError(tr("Bitte Server und Benutzer eintragen (Tab 'Datenbank')."))
    return MySqlConnection(host, _db_port(db, "mysql"), user, password or "", (db.get("dbname") or "").strip(),
                           (db.get("sslmode") or "prefer").strip())


def mysql_list_tables(db, password):
    conn = _my_connect(db, password)
    try:
        _c, rows = conn.query("SHOW FULL TABLES")
    finally:
        conn.close()
    return sorted(r[0] for r in rows)


def mysql_read_table(db, password, log=None):
    table = (db.get("table") or "").strip()
    if not table:
        raise HMAError(tr("Bitte eine Tabelle oder View wählen (Tab 'Datenbank', Knopf 'Tabellen laden')."))
    conn = _my_connect(db, password)
    try:
        if log:
            log(tr('MySQL/MariaDB: lese {0} …').format(table))
        cols, rows = conn.query("SELECT * FROM `" + table.replace("`", "``") + "`")
    finally:
        conn.close()
    return _server_table(cols, rows, tr('MySQL/MariaDB, Tabelle {0}').format(table))


# --- HTTP-Hilfen (FileMaker, Google Sheets) ---
def _http(url, method="GET", headers=None, data=None, timeout=30, verify=True):
    import ssl
    import urllib.error
    import urllib.request
    h = {"User-Agent": "HMA"}
    h.update(headers or {})
    req = urllib.request.Request(url, data=data, headers=h, method=method)
    ctx = None
    if url.lower().startswith("https"):
        ctx = _ssl_ctx()
        if not verify:
            ctx.check_hostname = False
            ctx.verify_mode = ssl.CERT_NONE
    try:
        with urllib.request.urlopen(req, timeout=timeout, context=ctx) as resp:
            return resp.status, resp.headers.get("Content-Type", ""), resp.read()
    except urllib.error.HTTPError as e:
        try:
            body = e.read()
        except Exception:
            body = b""
        return e.code, e.headers.get("Content-Type", "") if e.headers else "", body
    except urllib.error.URLError as e:
        r = getattr(e, "reason", e)
        if isinstance(r, ssl.SSLCertVerificationError):
            raise HMAError(tr("Das Zertifikat des Servers wird nicht als vertrauenswürdig erkannt (z. B. selbstsigniert). "
                           "Wenn du dem Server vertraust, 'Zertifikat nicht prüfen' aktivieren.") + (_cert_hint() if sys.platform == "darwin" else ""))
        raise HMAError(tr('Keine Verbindung möglich: {0}\nBitte Adresse, Internetverbindung, VPN, Proxy/Firewall prüfen.').format(r))
    except (OSError, ValueError) as e:
        raise HMAError(tr('Fehler bei der Abfrage: {0}').format(e))


# --- FileMaker Data API ---
def _fm_base(db):
    host = (db.get("host") or "").strip().rstrip("/")
    if not host:
        raise HMAError(tr("Bitte die Serveradresse eintragen (z. B. fm.beispiel.at)."))
    if not re.match(r"https?://", host, re.I):
        host = "https://" + host
    if host.lower().startswith("http://") and not re.match(r"http://(localhost|127\.0\.0\.1|\[::1\])(:|/|$)", host, re.I):
        raise HMAError(tr("Eine unverschlüsselte Verbindung (http://) ist nicht erlaubt, weil dabei das Passwort im Klartext "
                       "übertragen würde. Bitte die Adresse ohne 'http://' angeben (FileMaker verwendet https)."))
    port = (db.get("port") or "").strip()
    if port:
        if not port.isdigit():
            raise HMAError(tr("Ungültiger Port: '{0}'.").format(port))
        host += ":" + port
    dbn = (db.get("dbname") or "").strip()
    if not dbn:
        raise HMAError(tr("Bitte den Datenbanknamen eintragen (Name der FileMaker-Datei ohne .fmp12)."))
    import urllib.parse
    return f"{host}/fmi/data/vLatest/databases/{urllib.parse.quote(dbn, safe='')}"


def _fm_json(status, body):
    try:
        j = json.loads(body.decode("utf-8", errors="replace"))
    except ValueError:
        raise HMAError(tr('Der Server hat keine gültige FileMaker-Antwort geliefert (HTTP {0}). Stimmen Adresse und '
                          'Datenbankname, und ist die Data API am Server aktiviert?').format(status))
    msgs = j.get("messages") or [{}]
    code = str(msgs[0].get("code", "0"))
    return j, code, msgs[0].get("message", "")


_FM_HINTS = {"212": tr("Benutzername oder Passwort stimmen nicht."), "105": tr("Das Layout wurde nicht gefunden."),
             "802": tr("Die Datenbank konnte nicht geöffnet werden (Name prüfen)."),
             "954": tr("Die Data API ist für diese Datenbank/diesen Benutzer nicht aktiviert (Erweiterte Zugriffsrechte "
                    "'fmrest' im Rechtesatz des Benutzers)."),
             "952": tr("Die Sitzung ist ungültig geworden."), "401": tr("Keine Datensätze gefunden.")}


def _fm_check(code, msg):
    if code not in ("0", "401"):
        raise HMAError(tr('FileMaker (Fehler {0}): {1}').format(code, msg) + ("\n" + _FM_HINTS[code] if code in _FM_HINTS else ""))


class FmSession:
    def __init__(self, db, password):
        import base64
        self.base = _fm_base(db)
        self.verify = (db.get("tls_verify", "1") != "0")
        user = (db.get("user") or "").strip()
        if not user:
            raise HMAError(tr("Bitte den Benutzer eintragen."))
        auth = base64.b64encode((user + ":" + (password or "")).encode("utf-8")).decode()
        st, _ct, body = _http(self.base + "/sessions", "POST", {"Authorization": "Basic " + auth,
                                                                 "Content-Type": "application/json"}, b"{}",
                              verify=self.verify)
        j, code, msg = _fm_json(st, body)
        _fm_check(code, msg)
        self.token = j["response"]["token"]

    def get(self, path):
        st, _ct, body = _http(self.base + path, "GET", {"Authorization": "Bearer " + self.token}, verify=self.verify)
        j, code, msg = _fm_json(st, body)
        _fm_check(code, msg)
        return j, code

    def close(self):
        try:
            _http(self.base + "/sessions/" + self.token, "DELETE", {"Content-Type": "application/json"},
                  verify=self.verify, timeout=10)
        except Exception:
            pass


def fm_list_layouts(db, password):
    s = FmSession(db, password)
    try:
        j, _c = s.get("/layouts")
    finally:
        s.close()
    out = []

    def walk(items):
        for it in items or []:
            if it.get("isFolder"):
                walk(it.get("folderLayoutNames"))
            elif it.get("name"):
                out.append(it["name"])
    walk(j.get("response", {}).get("layouts"))
    return out


def _fm_value(v):
    if v is None:
        return ""
    if isinstance(v, float):
        return _num_text(v)
    return str(v)


def fm_read_layout(db, password, log=None):
    import urllib.parse
    layout = (db.get("table") or "").strip()
    if not layout:
        raise HMAError(tr("Bitte ein Layout wählen (Tab 'Datenbank', Knopf 'Layouts laden')."))
    s = FmSession(db, password)
    cols, recs, offset, page = [], [], 1, 500
    try:
        while True:
            if log:
                log(tr('FileMaker: lese {0}, ab Datensatz {1} …').format(layout, offset))
            j, code = s.get(f"/layouts/{urllib.parse.quote(layout, safe='')}/records?_offset={offset}&_limit={page}")
            data = (j.get("response") or {}).get("data") or []
            for rec in data:
                fd = rec.get("fieldData") or {}
                for k in fd:
                    if k not in cols:
                        cols.append(k)
                recs.append(fd)
            if code == "401" or len(data) < page:
                break
            offset += page
    finally:
        s.close()
    rows = [[_fm_value(fd.get(c)) for c in cols] for fd in recs]
    return _server_table(cols, rows, tr('FileMaker, Layout {0}').format(layout))


# --- Google Sheets (öffentlich per Link) ---
def gsheets_csv_url(link):
    link = (link or "").strip()
    if not link:
        raise HMAError(tr("Bitte den Link zur Google-Tabelle eintragen."))
    gid = re.search(r"[#&?]gid=(\d+)", link)
    m = re.search(r"/spreadsheets/d/e/([\w-]+)", link)
    if m:  # "Im Web veröffentlicht"
        u = f"https://docs.google.com/spreadsheets/d/e/{m.group(1)}/pub?output=csv"
        return u + (f"&gid={gid.group(1)}&single=true" if gid else "")
    m = re.search(r"/spreadsheets/d/([\w-]+)", link) or re.fullmatch(r"([\w-]{20,})", link)
    if not m:
        raise HMAError(tr("Aus dem Link konnte keine Google-Tabelle erkannt werden. Bitte die Adresse aus dem Browser "
                       "kopieren (…/spreadsheets/d/…)."))
    return f"https://docs.google.com/spreadsheets/d/{m.group(1)}/export?format=csv" + (f"&gid={gid.group(1)}" if gid else "")


def gsheets_read(db, settings=None, log=None):
    url = db.get("gs_url_override") or gsheets_csv_url(db.get("gs_url"))
    if log:
        log(tr("Google Sheets: lade Tabelle …"))
    st, ct, body = _http(url)
    head = body[:400].lstrip().lower()
    if st in (401, 403) or "text/html" in ct.lower() or head.startswith((b"<!doctype", b"<html")):
        raise HMAError(tr("Die Google-Tabelle ist nicht öffentlich lesbar. In Google Sheets 'Teilen' → Allgemeiner Zugriff "
                       "→ 'Jeder, der den Link hat' → 'Betrachter' einstellen (oder 'Datei → Im Web veröffentlichen'). "
                       "Private Tabellen kann HMA nicht abrufen; dort bitte als .xlsx/.csv herunterladen."))
    if st == 404:
        raise HMAError(tr("Die Google-Tabelle wurde nicht gefunden. Bitte den Link prüfen."))
    if st != 200:
        raise HMAError(tr('Google Sheets antwortet mit Fehler {0}.').format(st))
    st2 = dict(settings or DEFAULT_SETTINGS)
    st2["delimiter"] = ","
    st2["encoding"] = "auto"
    headers, rows, _i = parse_csv_bytes(body, st2, "Google Sheets")
    return headers, rows, "Google Sheets"


# --- Zentrale Abfrage für den Tab 'Datenbank' ---
def db_load_table(db, secret, schema, log=None):
    """Liest je nach Anbieter die Tabelle. Gibt (headers, rows, info) zurück."""
    prov = (db.get("provider") or "airtable")
    if prov == "airtable":
        return records_to_table(airtable_fetch(db, secret, log=log), db, schema)
    if prov == "postgres":
        return pg_read_table(db, secret, log)
    if prov == "mysql":
        return mysql_read_table(db, secret, log)
    if prov == "filemaker":
        return fm_read_layout(db, secret, log)
    if prov == "gsheets":
        return gsheets_read(db, schema.get("settings"), log)
    raise HMAError(tr('Unbekannte Datenquelle: {0}').format(prov))


def db_list_tables(db, secret):
    prov = db.get("provider")
    if prov == "postgres":
        return pg_list_tables(db, secret)
    if prov == "mysql":
        return mysql_list_tables(db, secret)
    if prov == "filemaker":
        return fm_list_layouts(db, secret)
    return []


def db_ready(db, secret):
    """Fehlende Pflichtangaben für den gewählten Anbieter (leer = vollständig)."""
    prov = db.get("provider") or "airtable"
    missing = []
    if prov == "airtable":
        if not (secret or "").strip():
            missing.append(tr("API-Schlüssel"))
        for k, n in (("base_id", "Base ID"), ("table_id", "Table ID")):
            if not (db.get(k) or "").strip():
                missing.append(n)
    elif prov in ("postgres", "mysql", "filemaker"):
        for k, n in (("host", "Server"), ("user", tr("Benutzer")), ("table", "Layout" if prov == "filemaker" else tr("Tabelle"))):
            if not (db.get(k) or "").strip():
                missing.append(n)
        if prov == "filemaker" and not (db.get("dbname") or "").strip():
            missing.append(tr("Datenbank"))
    elif prov == "gsheets":
        if not (db.get("gs_url") or "").strip():
            missing.append("Link")
    return missing


# ---------------------------------------------------------------------------
# Weitere Tabellenformate: LibreOffice Calc (.ods), altes Excel (.xls, BIFF5/8), dBase/FoxPro (.dbf)
# ---------------------------------------------------------------------------
def _num_text(f):
    if f != f:  # NaN
        return ""
    return str(int(f)) if f.is_integer() and abs(f) < 1e15 else format(f, ".15g")


_BUILTIN_DATE_FMT = set(range(14, 23)) | set(range(27, 37)) | set(range(45, 48)) | set(range(50, 59))


def _is_date_fmt(code):
    """Erkennt, ob ein Excel-Zahlenformat ein Datum/eine Uhrzeit darstellt."""
    c = re.sub(r'"[^"]*"|\\.|\[[^\]]*\]|_.|\*.', "", code or "")
    c = c.split(";")[0].lower()
    return bool(re.search(r"[ymdhs]", c)) and "general" not in c


def _excel_date(f, mode1904=False):
    """Excel-Seriennummer -> ISO-Datum (mit Uhrzeit, wenn vorhanden)."""
    from datetime import datetime as _dt, timedelta as _td
    try:
        base = _dt(1904, 1, 1) if mode1904 else _dt(1899, 12, 30)
        if not mode1904 and f < 61:
            base = _dt(1899, 12, 31)  # 1900-Schaltjahr-Fehler von Excel
        d = base + _td(days=f)
        if f < 1 and f >= 0:
            return d.strftime("%H:%M:%S")
        return d.strftime("%Y-%m-%d") if abs(f - round(f)) < 1e-9 else d.strftime("%Y-%m-%d %H:%M:%S")
    except (OverflowError, ValueError):
        return _num_text(f)


def _xls_kind(path):
    """Erkennt den tatsächlichen Inhalt einer .xls-Datei: 'xls' (echt), 'xlsx' (falsch benannt), 'text' (CSV/HTML)."""
    try:
        head = Path(path).read_bytes()[:16]
    except OSError as e:
        raise HMAError(tr('Die Datei konnte nicht gelesen werden: {0}').format(e))
    if head[:2] == b"PK":
        return "xlsx"
    if head[:8] == b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1":
        return "xls"
    return "text"


# --- ODS ---
_ODS_NS = {"office": "urn:oasis:names:tc:opendocument:xmlns:office:1.0",
           "table": "urn:oasis:names:tc:opendocument:xmlns:table:1.0",
           "text": "urn:oasis:names:tc:opendocument:xmlns:text:1.0"}


def _oq(ns, name):
    return "{%s}%s" % (_ODS_NS[ns], name)


_T_P, _T_S, _T_TAB, _T_BR = _oq("text", "p"), _oq("text", "s"), _oq("text", "tab"), _oq("text", "line-break")
_T_CELL, _T_COVERED, _T_ROW = _oq("table", "table-cell"), _oq("table", "covered-table-cell"), _oq("table", "table-row")
_A_VT, _A_VAL, _A_DATE = _oq("office", "value-type"), _oq("office", "value"), _oq("office", "date-value")
_A_TIME, _A_BOOL, _A_STR = _oq("office", "time-value"), _oq("office", "boolean-value"), _oq("office", "string-value")
_A_CREP, _A_RREP, _A_SC = _oq("table", "number-columns-repeated"), _oq("table", "number-rows-repeated"), _oq("text", "c")


def _ods_text(el):
    if not len(el):  # häufigster Fall: reiner Text ohne Unterelemente
        return el.text or ""
    parts = []

    def rec(e):
        if e.text:
            parts.append(e.text)
        for ch in e:
            if ch.tag == _T_S:
                parts.append(" " * int(ch.get(_A_SC, "1")))
            elif ch.tag == _T_TAB:
                parts.append("\t")
            elif ch.tag == _T_BR:
                parts.append("\n")
            else:
                rec(ch)
            if ch.tail:
                parts.append(ch.tail)
    rec(el)
    return "".join(parts)


def _ods_cell_value(c):
    vt = c.get(_A_VT)
    if vt is None:
        ps = c.findall(_T_P)
        return ps[0].text or "" if len(ps) == 1 and not len(ps[0]) else "\n".join(_ods_text(p) for p in ps)
    if vt in ("float", "percentage", "currency"):
        try:
            return _num_text(float(c.get(_A_VAL, "")))
        except ValueError:
            return c.get(_A_VAL, "")
    if vt == "date":
        return c.get(_A_DATE, "").replace("T", " ")
    if vt == "time":
        tv = c.get(_A_TIME, "")  # PT05H06M07S
        m = re.fullmatch(r"P(?:(\d+)D)?T(\d+)H(\d+)M(\d+)(?:\.\d+)?S", tv)
        return "%02d:%02d:%02d" % (int(m.group(2)) + 24 * int(m.group(1) or 0), int(m.group(3)), int(m.group(4))) if m else tv
    if vt == "boolean":
        return "TRUE" if c.get(_A_BOOL) == "true" else "FALSE"
    sv = c.get(_A_STR)
    if sv is not None:
        return sv
    return "\n".join(_ods_text(p) for p in c.findall(_T_P))


def _ods_sheets(path):
    try:
        with zipfile.ZipFile(path) as zf:
            names = zf.namelist()
            if "META-INF/manifest.xml" in names and b"encryption-data" in zf.read("META-INF/manifest.xml"):
                raise HMAError(tr("Die ODS-Datei ist passwortgeschützt und kann nicht gelesen werden."))
            root = ET.fromstring(zf.read("content.xml"))
    except HMAError:
        raise
    except Exception as e:
        raise HMAError(tr('Die ODS-Datei konnte nicht gelesen werden: {0}').format(e))
    ss = root.find(_oq("office", "body") + "/" + _oq("office", "spreadsheet"))
    if ss is None:
        raise HMAError(tr("Die Datei enthält keine Tabellen."))
    return [(t.get(_oq("table", "name")), t) for t in ss.findall(_oq("table", "table"))]


def ods_sheet_names(path):
    return [n for n, _t in _ods_sheets(path)]


def _ods_read(path, sheet):
    sheets = _ods_sheets(path)
    if not sheets:
        raise HMAError(tr("Die ODS-Datei enthält keine Tabellenblätter."))
    tbl = next((t for n, t in sheets if n == sheet), sheets[0][1])
    containers = {_oq("table", "table-header-rows"), _oq("table", "table-row-group"), _oq("table", "table-rows")}

    def walk(e):
        for ch in e:
            if ch.tag == _T_ROW:
                yield ch
            elif ch.tag in containers:
                yield from walk(ch)
    table, rowno, budget = [], 0, 20_000_000
    for row in walk(tbl):
        rep = int(row.get(_A_RREP, "1"))
        vals, gap = [], 0
        for c in row:
            tag = c.tag
            if tag != _T_CELL and tag != _T_COVERED:
                continue
            v = _ods_cell_value(c) if tag == _T_CELL else ""
            rc = c.get(_A_CREP)
            n = int(rc) if rc else 1
            if v == "":
                gap += n  # leere Zellen erst anhängen, wenn danach noch etwas kommt (Spalten bis zum Tabellenende)
            else:
                if gap:
                    vals.extend([""] * min(gap, 4096))
                    gap = 0
                vals.extend([v] * min(n, 100000))
        if not vals:  # leere (evtl. millionenfach wiederholte) Zeilen nicht ausbreiten
            rowno += rep
            continue
        for _ in range(min(rep, 10000)):
            rowno += 1
            budget -= len(vals) + 1
            if budget < 0:
                raise HMAError(tr("Die ODS-Tabelle ist ungewöhnlich groß (über 20 Millionen Zellen) und wird nicht gelesen. "
                               "Bitte als .csv oder .xlsx speichern."))
            table.append((rowno, list(vals)))
    return table


# --- XLS (OLE2-Container + BIFF) ---
_ERR_TXT = {0x00: "#NULL!", 0x07: "#DIV/0!", 0x0F: "#VALUE!", 0x17: "#REF!", 0x1D: "#NAME?", 0x24: "#NUM!",
            0x2A: "#N/A"}


def _xls_guard(fn):
    """Technische Lesefehler bei beschädigten .xls-Dateien in eine verständliche Meldung umwandeln."""
    import functools
    import struct as _st

    @functools.wraps(fn)
    def wrapper(*a, **k):
        try:
            return fn(*a, **k)
        except HMAError:
            raise
        except (_st.error, IndexError, ValueError, KeyError, OverflowError, UnicodeError, TypeError):
            raise HMAError(tr("Die Excel-Datei (.xls) ist beschädigt oder hat einen nicht lesbaren Aufbau. Bitte in Excel "
                           "oder LibreOffice öffnen und als .xlsx oder .csv speichern."))
    return wrapper


def _ole_stream(data, names):
    """Liest einen benannten Stream aus einem OLE2-Container (Compound File)."""
    import struct
    if data[:8] != b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1":
        raise HMAError(tr("Das ist kein Excel-Dokument im Format .xls (OLE2). Sehr alte Excel-Versionen (vor 5.0) werden "
                       "nicht unterstützt – bitte in Excel als .xlsx oder .csv speichern."))
    ssz = 1 << struct.unpack_from("<H", data, 30)[0]
    mssz = 1 << struct.unpack_from("<H", data, 32)[0]
    n_fat, dir_start, _t, cutoff, mf_start, n_mf, dif_start, n_dif = struct.unpack_from("<8I", data, 44)
    END = 0xFFFFFFFA
    difat = list(struct.unpack_from("<109I", data, 76))
    s = dif_start
    for _ in range(n_dif):
        if s >= END:
            break
        off = (s + 1) * ssz
        vals = struct.unpack_from("<%dI" % (ssz // 4), data, off)
        difat.extend(vals[:-1])
        s = vals[-1]
    fat = []
    for s in [x for x in difat if x < END][:n_fat]:
        fat.extend(struct.unpack_from("<%dI" % (ssz // 4), data, (s + 1) * ssz))

    def chain(start, table):
        out, s, guard = [], start, 0
        while s < END and guard < len(table) + 10:
            out.append(s)
            s = table[s] if s < len(table) else END
            guard += 1
        return out

    def sectors(ch):
        return b"".join(data[(s + 1) * ssz:(s + 2) * ssz] for s in ch)
    dirs = sectors(chain(dir_start, fat))
    entries = []
    for i in range(len(dirs) // 128):
        e = dirs[i * 128:(i + 1) * 128]
        nlen = struct.unpack_from("<H", e, 64)[0]
        name = e[:max(0, nlen - 2)].decode("utf-16le", errors="replace")
        size = struct.unpack_from("<Q", e, 120)[0] if ssz == 4096 else struct.unpack_from("<I", e, 120)[0]
        entries.append((name, e[66], struct.unpack_from("<I", e, 116)[0], size))
    target = next((e for e in entries if e[1] == 2 and e[0] in names), None)
    if target is None:
        raise HMAError(tr("In der .xls-Datei wurde kein Tabellenstream gefunden (evtl. ältere Excel-Version oder "
                       "verschlüsselt). Bitte als .xlsx oder .csv speichern."))
    _n, _t2, start, size = target
    if size < cutoff:
        root = next(e for e in entries if e[1] == 5)
        ministream = sectors(chain(root[2], fat))[:root[3]]
        minifat = []
        for s in chain(mf_start, fat):
            minifat.extend(struct.unpack_from("<%dI" % (ssz // 4), data, (s + 1) * ssz))
        return b"".join(ministream[s * mssz:(s + 1) * mssz] for s in chain(start, minifat))[:size]
    return sectors(chain(start, fat))[:size]


class _SegReader:
    """Liest Strings über CONTINUE-Grenzen hinweg (Shared String Table)."""

    def __init__(self, segs):
        self.segs, self.i, self.p = segs, 0, 0

    def left(self):
        return len(self.segs[self.i]) - self.p if self.i < len(self.segs) else 0

    def _next(self):
        self.i += 1
        self.p = 0

    def read(self, n):
        out = self.segs[self.i][self.p:self.p + n]
        self.p += n
        return out

    def skip(self, n):
        while n > 0 and self.i < len(self.segs):
            if self.left() == 0:
                self._next()
                continue
            k = min(n, self.left())
            self.p += k
            n -= k

    def string(self):
        import struct
        if self.left() == 0:
            self._next()
        if self.left() < 3:
            return None
        cch, flags = struct.unpack("<HB", self.read(3))
        runs = struct.unpack("<H", self.read(2))[0] if flags & 8 else 0
        ext = struct.unpack("<I", self.read(4))[0] if flags & 4 else 0
        is16, remaining, out = flags & 1, cch, []
        while remaining > 0:
            if self.left() == 0:
                self._next()
                if self.i >= len(self.segs):
                    break
                is16 = self.read(1)[0] & 1
            width = 2 if is16 else 1
            take = min(remaining, self.left() // width)
            if take <= 0:
                break
            raw = self.read(take * width)
            out.append(raw.decode("utf-16le", errors="replace") if is16 else raw.decode("latin-1"))
            remaining -= take
        self.skip(4 * runs + ext)
        return "".join(out)


def _biff_iter(buf, pos=0):
    import struct
    n = len(buf)
    while pos + 4 <= n:
        rid, ln = struct.unpack_from("<HH", buf, pos)
        yield rid, buf[pos + 4:pos + 4 + ln]
        pos += 4 + ln


def _biff8_string(d, off):
    """XLUnicodeString (16-Bit-Länge) ab off; gibt (Text, Folgeposition) zurück."""
    import struct
    cch, flags = struct.unpack_from("<HB", d, off)
    off += 3
    runs = ext = 0
    if flags & 8:
        runs = struct.unpack_from("<H", d, off)[0]
        off += 2
    if flags & 4:
        ext = struct.unpack_from("<I", d, off)[0]
        off += 4
    if flags & 1:
        txt = d[off:off + 2 * cch].decode("utf-16le", errors="replace")
        off += 2 * cch
    else:
        txt = d[off:off + cch].decode("latin-1")
        off += cch
    return txt, off + 4 * runs + ext


def _rk_value(rk):
    import struct
    if rk & 2:
        v = rk >> 2
        if v & 0x20000000:
            v -= 0x40000000
        f = float(v)
    else:
        f = struct.unpack("<d", struct.pack("<Q", (rk & 0xFFFFFFFC) << 32))[0]
    return f / 100.0 if rk & 1 else f


def _xls_workbook(path):
    """Liest Blattliste und Shared Strings. Gibt (buf, biff8, codepage, sheets, sst) zurück."""
    import struct
    try:
        data = Path(path).read_bytes()
    except OSError as e:
        raise HMAError(tr('Die Datei konnte nicht gelesen werden: {0}').format(e))
    buf = _ole_stream(data, ("Workbook", "Book"))
    biff8, cp, sheets, sst, depth = True, "cp1252", [], [], 0
    fmts, xfs, date1904 = {}, [], False
    recs = list(_biff_iter(buf))
    k = 0
    while k < len(recs):
        rid, d = recs[k]
        k += 1
        if rid in (0x0809, 0x0009):
            ver = struct.unpack_from("<H", d, 0)[0]
            if ver < 0x0500:
                raise HMAError(tr("Diese Excel-Datei ist zu alt (vor Excel 5.0). Bitte als .xlsx oder .csv speichern."))
            biff8 = ver >= 0x0600
            depth += 1
        elif rid == 0x000A:
            break
        elif rid == 0x002F:
            raise HMAError(tr("Die Excel-Datei ist passwortgeschützt/verschlüsselt und kann nicht gelesen werden."))
        elif rid == 0x041E:
            fid = struct.unpack_from("<H", d, 0)[0]
            try:
                fmts[fid] = _biff8_string(d, 2)[0] if biff8 else d[3:3 + d[2]].decode(cp, errors="replace")
            except (struct.error, IndexError):
                pass
        elif rid in (0x00E0, 0x0243, 0x0443, 0x0043) and len(d) >= 4:
            xfs.append(struct.unpack_from("<H", d, 2)[0])
        elif rid == 0x0022:
            date1904 = bool(struct.unpack_from("<H", d, 0)[0])
        elif rid == 0x0042:
            c = struct.unpack_from("<H", d, 0)[0]
            cp = "cp%d" % c if c not in (10000, 65001) else ("mac_roman" if c == 10000 else "utf-8")
        elif rid == 0x0085:
            off, vis, typ = struct.unpack_from("<IBB", d, 0)
            cch = d[6]
            if biff8:
                is16 = d[7] & 1
                name = d[8:8 + cch * (2 if is16 else 1)].decode("utf-16le" if is16 else "latin-1", errors="replace")
            else:
                name = d[7:7 + cch].decode(cp, errors="replace")
            sheets.append((name, off, typ))
        elif rid == 0x00FC and biff8:
            segs = [d[8:]]
            while k < len(recs) and recs[k][0] == 0x003C:
                segs.append(recs[k][1])
                k += 1
            rd = _SegReader(segs)
            total = struct.unpack_from("<I", d, 4)[0]
            for _ in range(total):
                s = rd.string()
                if s is None:
                    break
                sst.append(s)
    datexf = {i for i, f in enumerate(xfs) if f in _BUILTIN_DATE_FMT or (f in fmts and _is_date_fmt(fmts[f]))}
    return buf, biff8, cp, [s for s in sheets if s[2] == 0], sst, (datexf, date1904)


@_xls_guard
def xls_sheet_names(path):
    return [s[0] for s in _xls_workbook(path)[3]]


@_xls_guard
def _xls_read(path, sheet):
    import struct
    buf, biff8, cp, sheets, sst, (datexf, date1904) = _xls_workbook(path)
    if not sheets:
        raise HMAError(tr("Die Excel-Datei enthält keine Tabellenblätter."))
    _name, offset, _t = next((s for s in sheets if s[0] == sheet), sheets[0])
    cells, pending, depth = {}, None, 0

    def put(r, c, v):
        cells[(r, c)] = v

    def num(r, c, xf, f):
        put(r, c, _excel_date(f, date1904) if xf in datexf else _num_text(f))

    def text8(d, off):  # Text eines LABEL/STRING-Records
        if biff8:
            return _biff8_string(d, off)[0]
        n = struct.unpack_from("<H", d, off)[0]
        return d[off + 2:off + 2 + n].decode(cp, errors="replace")
    for rid, d in _biff_iter(buf, offset):
        if rid in (0x0809, 0x0009):
            depth += 1
        elif rid == 0x000A:
            depth -= 1
            if depth <= 0:
                break
        elif depth != 1:
            continue
        elif rid == 0x00FD and biff8:
            r, c, _x, i = struct.unpack_from("<HHHI", d, 0)
            put(r, c, sst[i] if i < len(sst) else "")
        elif rid == 0x0203:
            r, c, xf = struct.unpack_from("<HHH", d, 0)
            num(r, c, xf, struct.unpack_from("<d", d, 6)[0])
        elif rid == 0x027E:
            r, c, xf, rk = struct.unpack_from("<HHHI", d, 0)
            num(r, c, xf, _rk_value(rk))
        elif rid == 0x00BD:
            r, c1 = struct.unpack_from("<HH", d, 0)
            last = struct.unpack_from("<H", d, len(d) - 2)[0]
            for j in range(last - c1 + 1):
                xf, rk = struct.unpack_from("<HI", d, 4 + 6 * j)
                num(r, c1 + j, xf, _rk_value(rk))
        elif rid in (0x0204, 0x00D6):
            r, c, _x = struct.unpack_from("<HHH", d, 0)
            put(r, c, text8(d, 6))
        elif rid == 0x0006:
            r, c, xf = struct.unpack_from("<HHH", d, 0)
            res = d[6:14]
            if res[6:8] == b"\xff\xff":
                t = res[0]
                if t == 0:
                    pending = (r, c)
                elif t == 1:
                    put(r, c, "TRUE" if res[2] else "FALSE")
                elif t == 2:
                    put(r, c, _ERR_TXT.get(res[2], "#ERR"))
                else:
                    put(r, c, "")
            else:
                num(r, c, xf, struct.unpack("<d", res)[0])
        elif rid == 0x0207 and pending:
            put(pending[0], pending[1], text8(d, 0))
            pending = None
        elif rid == 0x0205:
            r, c, _x = struct.unpack_from("<HHH", d, 0)
            put(r, c, (_ERR_TXT.get(d[6], "#ERR")) if d[7] else ("TRUE" if d[6] else "FALSE"))
    if not cells:
        return []
    by_row = {}
    for (r, c), v in cells.items():
        by_row.setdefault(r, {})[c] = v
    table = []
    for r in sorted(by_row):
        width = max(by_row[r]) + 1
        table.append((r + 1, [by_row[r].get(i, "") for i in range(width)]))
    return table


# --- DBF (dBase III/IV, FoxPro, Visual FoxPro) ---
_DBF_LANG = {0x01: "cp437", 0x02: "cp850", 0x03: "cp1252", 0x04: "mac_roman", 0x08: "cp865", 0x09: "cp437",
             0x0A: "cp850", 0x0B: "cp437", 0x0D: "cp437", 0x0E: "cp850", 0x0F: "cp437", 0x10: "cp850", 0x11: "cp437",
             0x12: "cp850", 0x13: "cp932", 0x14: "cp850", 0x15: "cp437", 0x16: "cp850", 0x17: "cp865", 0x18: "cp437",
             0x19: "cp437", 0x1A: "cp850", 0x1B: "cp437", 0x1C: "cp863", 0x1D: "cp850", 0x1F: "cp852", 0x22: "cp852",
             0x23: "cp852", 0x24: "cp860", 0x25: "cp850", 0x26: "cp866", 0x37: "cp850", 0x40: "cp852", 0x4D: "cp936",
             0x4E: "cp949", 0x4F: "cp950", 0x50: "cp874", 0x57: "cp1252", 0x58: "cp1252", 0x59: "cp1252",
             0x64: "cp852", 0x65: "cp866", 0x66: "cp865", 0x67: "cp861", 0x6A: "cp737", 0x6B: "cp857", 0x6C: "cp863",
             0x78: "cp950", 0x79: "cp949", 0x7A: "cp936", 0x7B: "cp932", 0x7C: "cp874", 0x86: "cp737", 0x87: "cp852",
             0x88: "cp857", 0xC8: "cp1250", 0xC9: "cp1251", 0xCA: "cp1254", 0xCB: "cp1253", 0xCC: "cp1257"}


def _sibling(path, exts):
    for e in exts:
        for cand in (path.with_suffix(e), path.with_suffix(e.upper())):
            if cand.exists():
                return cand
    return None


def _codec(name):
    import codecs
    n = (name or "").strip().lower().replace("_", "-")
    if n.isdigit():
        n = "cp" + n
    try:
        return codecs.lookup(n).name
    except LookupError:
        return None


def _dbf_memo_reader(path, vfp):
    mf = _sibling(path, (".fpt", ".dbt") if vfp else (".dbt", ".fpt"))
    if not mf:
        return None
    import struct
    raw = mf.read_bytes()
    is_fpt = mf.suffix.lower() == ".fpt"
    if is_fpt:
        bs = struct.unpack_from(">H", raw, 6)[0] or 64
    else:
        bs = struct.unpack_from("<H", raw, 20)[0] if len(raw) > 22 and raw[16:20] != b"\0\0\0\0" else 0
        bs = bs if bs >= 64 and bs % 64 == 0 else 512

    def read(block):
        pos = block * bs
        if block <= 0 or pos >= len(raw):
            return b""
        if is_fpt:
            _typ, ln = struct.unpack_from(">II", raw, pos)
            return raw[pos + 8:pos + 8 + ln]
        if raw[pos:pos + 4] == b"\xff\xff\x08\x00":  # dBase IV
            ln = struct.unpack_from("<I", raw, pos + 4)[0]
            return raw[pos + 8:pos + ln]
        end = raw.find(b"\x1a", pos)
        return raw[pos:end if end >= 0 else len(raw)]
    return read


def _dbf_read(path, encoding="auto"):
    """Liest eine DBF-Datei. Gibt (Spaltennamen, [(Zeilennummer, Werte)]) zurück."""
    import struct
    from datetime import datetime, timedelta
    path = Path(path)
    raw = path.read_bytes()
    if len(raw) < 33:
        raise HMAError(tr('Die DBF-Datei ist leer oder beschädigt: {0}').format(path.name))
    ver, nrec, hlen, rlen, ldid = raw[0], struct.unpack_from("<I", raw, 4)[0], struct.unpack_from("<H", raw, 8)[0], \
        struct.unpack_from("<H", raw, 10)[0], raw[29]
    vfp = ver in (0x30, 0x31, 0x32)
    fields, pos = [], 32
    while pos + 32 <= len(raw) and raw[pos] != 0x0D:
        d = raw[pos:pos + 32]
        ln, dec = d[16], d[17]
        if chr(d[11]) == "C" and dec and not vfp:  # Clipper/FoxPro 2: Zeichenfelder > 255 Byte
            ln, dec = ln + 256 * dec, 0
        fields.append((d[:11].split(b"\0")[0], chr(d[11]), ln, dec))
        pos += 32
    if not fields or rlen < 2:
        raise HMAError(tr('Die DBF-Datei enthält keine Spalten: {0}').format(path.name))
    start = hlen if hlen >= pos + 1 else pos + 1
    avail = (len(raw) - start) // rlen
    n = nrec if 0 < nrec <= avail else avail
    body = raw[start:start + n * rlen]
    enc = None
    if encoding not in ("auto", "", None):
        enc = _codec(encoding)
    if not enc:
        cpg = _sibling(path, (".cpg",))
        if cpg:
            enc = _codec(cpg.read_text(encoding="ascii", errors="ignore"))
    if not enc and ldid in _DBF_LANG:
        enc = _DBF_LANG[ldid]
    if not enc:
        try:
            body.decode("utf-8")
            enc = "utf-8"
        except UnicodeDecodeError:
            enc = "cp1252"
    memo = _dbf_memo_reader(path, vfp) if any(f[1] in "MGPB" and (f[1] == "M" or f[1] != "B") for f in fields) else None
    names, spec, off = [], [], 1
    for nm, typ, ln, dec in fields:
        if typ == "0" or nm.startswith(b"_NullFlags"):
            off += ln
            continue
        names.append(nm.decode(enc, errors="replace").strip())
        spec.append((typ, off, ln, dec))
        off += ln
    rows = []
    for i in range(n):
        rec = body[i * rlen:(i + 1) * rlen]
        if rec[:1] == b"*":  # als gelöscht markiert
            continue
        vals = []
        for typ, o, ln, dec in spec:
            b = rec[o:o + ln]
            v = ""
            try:
                if typ == "C":
                    v = b.decode(enc, errors="replace").rstrip(" \0")
                elif typ in "NF":
                    s = b.decode("ascii", errors="ignore").strip()
                    if s and not set(s) <= {"*", "."}:
                        f = float(s)
                        v = str(int(f)) if (dec == 0 or f.is_integer()) else format(f, ".15g")
                elif typ == "D":
                    s = b.decode("ascii", errors="ignore").strip()
                    v = f"{s[:4]}-{s[4:6]}-{s[6:8]}" if len(s) == 8 and s.isdigit() and s != "00000000" else s
                elif typ == "L":
                    c = b[:1].decode("ascii", errors="ignore").upper()
                    v = "TRUE" if c in "TY" and c else ("FALSE" if c in "FN" and c else "")
                elif typ in "I+" and ln == 4:
                    v = str(struct.unpack("<i", b)[0])
                elif typ == "2" and ln == 2:
                    v = str(struct.unpack("<h", b)[0])
                elif typ in "BO" and ln == 8:
                    v = _num_text(struct.unpack("<d", b)[0])
                elif typ == "Y" and ln == 8:
                    v = _num_text(struct.unpack("<q", b)[0] / 10000.0)
                elif typ in "T@" and ln == 8:
                    jd, ms = struct.unpack("<II", b)
                    if jd:
                        dt = datetime(1970, 1, 1) + timedelta(days=jd - 2440588, milliseconds=ms)
                        v = dt.strftime("%Y-%m-%d %H:%M:%S")
                elif typ in "MGP":
                    blk = 0
                    if ln == 4:
                        blk = struct.unpack("<I", b)[0]
                    else:
                        s = b.decode("ascii", errors="ignore").strip()
                        blk = int(s) if s.isdigit() else 0
                    if memo and blk and typ == "M":
                        v = memo(blk).decode(enc, errors="replace").rstrip("\0\x1a")
                else:
                    v = b.decode(enc, errors="replace").strip()
            except (ValueError, struct.error, OverflowError):
                v = ""
            vals.append(v)
        rows.append((i + 1, vals))
    return _unique_headers(names), rows


# ---------------------------------------------------------------------------
# Lokale Datenbank-Dateien (nur lesend): Access (.accdb/.mdb), LibreOffice Base (.odb), SQLite
# ---------------------------------------------------------------------------
DB_FILE_EXT = {".accdb": "Access", ".mdb": "Access", ".odb": "LibreOffice Base",
               ".sqlite": "SQLite", ".sqlite3": "SQLite", ".db": "SQLite", ".gpkg": "SQLite"}
SHEET_EXT = (".xlsx", ".xlsm", ".xls", ".ods") + tuple(DB_FILE_EXT)


def output_stem(path, sheet="", n_sheets=0):
    """Name der Ausgabedatei ohne Endung: <Datei>; bei Mappen/Datenbanken mit mehreren Blättern/Tabellen
    <Datei>_<Blatt>, damit die Matrizen verschiedener Blätter einander nicht überschreiben."""
    stem = Path(path).stem
    if sheet and n_sheets > 1:
        safe = re.sub(r'[<>:"/\\|?*\x00-\x1f\s]+', "_", sheet).strip("._")
        if safe:
            stem += "_" + safe
    return stem


def sheet_names(path):
    """Blätter einer Excel-Datei bzw. Tabellen einer Datenbank-Datei."""
    path = Path(path)
    ext = path.suffix.lower()
    if ext in (".xlsx", ".xlsm"):
        return xlsx_sheet_names(path)
    if ext == ".xls":
        kind = _xls_kind(path)
        return xlsx_sheet_names(path) if kind == "xlsx" else (xls_sheet_names(path) if kind == "xls" else [])
    if ext == ".ods":
        return ods_sheet_names(path)
    kind = DB_FILE_EXT.get(ext)
    if kind == "SQLite":
        return _sqlite_tables(path)
    if kind == "Access":
        return _access_tables(path)
    if kind == "LibreOffice Base":
        return list(_odb_load(path))
    return []


def db_file_table(path, table=""):
    """Liest eine Tabelle aus einer Datenbank-Datei. Gibt (Spaltennamen, [Zeilen als Listen], Tabellenname) zurück."""
    path = Path(path)
    kind = DB_FILE_EXT.get(path.suffix.lower())
    names = [table] if (kind == "Access" and table) else sheet_names(path)  # Access: nicht erneut auflisten (langsam)
    if not names:
        raise HMAError(tr('In {0} wurde keine Tabelle gefunden.').format(path.name))
    name = table if table in names else names[0]
    if kind == "SQLite":
        cols, rows = _sqlite_read(path, name)
    elif kind == "Access":
        cols, rows = _access_read(path, name)
    else:
        cols, rows = _odb_load(path)[name]
    return cols, rows, name


def _copy_to_temp(path):
    import shutil
    import tempfile
    import atexit
    d = Path(tempfile.mkdtemp(prefix="hma_"))
    atexit.register(shutil.rmtree, str(d), True)  # Datenkopie beim Beenden wieder löschen
    target = d / path.name
    shutil.copy2(path, target)
    return target


def _sqlite_connect(path):
    import sqlite3
    try:
        con = sqlite3.connect(Path(path).resolve().as_uri() + "?mode=ro", uri=True)
        con.execute("SELECT count(*) FROM sqlite_master").fetchone()
        return con
    except Exception:  # z. B. Datei gesperrt oder WAL: Kopie lesen
        return sqlite3.connect(str(_copy_to_temp(Path(path))))


def _sqlite_tables(path):
    try:
        con = _sqlite_connect(path)
        try:
            rows = con.execute("SELECT name FROM sqlite_master WHERE type IN ('table','view') "
                               "AND name NOT LIKE 'sqlite\\_%' ESCAPE '\\' AND name NOT LIKE 'gpkg\\_%' ESCAPE '\\' "
                               "AND name NOT LIKE 'rtree\\_%' ESCAPE '\\' ORDER BY name").fetchall()
        finally:
            con.close()
    except Exception as e:
        raise HMAError(tr('Die Datenbank konnte nicht gelesen werden ({0}): {1}').format(Path(path).name, e))
    return [r[0] for r in rows]


def _sqlite_read(path, table):
    try:
        con = _sqlite_connect(path)
        try:
            cur = con.execute('SELECT * FROM "' + table.replace('"', '""') + '"')
            cols = [d[0] for d in cur.description]
            data = cur.fetchall()
        finally:
            con.close()
    except Exception as e:
        raise HMAError(tr("Tabelle '{0}' konnte nicht gelesen werden: {1}").format(table, e))

    def txt(v):
        if v is None or isinstance(v, (bytes, bytearray)):
            return ""
        if isinstance(v, float):
            return str(int(v)) if v.is_integer() else format(v, ".15g")
        return str(v)
    return cols, [[txt(v) for v in r] for r in data]


# --- Access über PowerShell/OleDb (benötigt Windows und die Access-Datenbank-Engine, z. B. durch Office) ---
_ACCESS_PS = r'''param([string]$Db, [string]$Out, [string]$Table = "")
$ErrorActionPreference = 'Stop'
$conn = $null; $lastErr = ''
foreach ($p in @('Microsoft.ACE.OLEDB.16.0', 'Microsoft.ACE.OLEDB.12.0', 'Microsoft.Jet.OLEDB.4.0')) {
  try {
    $c = New-Object System.Data.OleDb.OleDbConnection("Provider=$p;Data Source=$Db;Mode=Read;Persist Security Info=False")
    $c.Open(); $conn = $c; break
  } catch { $lastErr = $_.Exception.Message }
}
if (-not $conn) { [Console]::Error.WriteLine("NOCONN: " + $lastErr); exit 3 }
$utf8 = New-Object System.Text.UTF8Encoding($false)
try {
  if ($Table -eq '') {
    $s = $conn.GetOleDbSchemaTable([System.Data.OleDb.OleDbSchemaGuid]::Tables, $null)
    $names = New-Object System.Collections.Generic.List[string]
    foreach ($r in $s.Rows) {
      $t = [string]$r['TABLE_TYPE']; $n = [string]$r['TABLE_NAME']
      if (($t -eq 'TABLE' -or $t -eq 'VIEW') -and -not $n.StartsWith('MSys') -and -not $n.StartsWith('~')) { $names.Add($n) }
    }
    [IO.File]::WriteAllText($Out, (($names | Sort-Object) -join "`n"), $utf8)
  } else {
    $cmd = $conn.CreateCommand()
    $cmd.CommandText = 'SELECT * FROM [' + $Table.Replace(']', ']]') + ']'
    $dt = New-Object System.Data.DataTable
    $ad = New-Object System.Data.OleDb.OleDbDataAdapter $cmd
    [void]$ad.Fill($dt)
    $inv = [Globalization.CultureInfo]::InvariantCulture
    $sb = New-Object System.Text.StringBuilder
    function Q($v) {
      if ($v -eq $null -or $v -is [DBNull] -or $v -is [byte[]]) { return '""' }
      if ($v -is [datetime]) { $t = $v.ToString('yyyy-MM-dd HH:mm:ss', $inv) }
      elseif ($v -is [IFormattable]) { $t = $v.ToString($null, $inv) }
      else { $t = [string]$v }
      return '"' + $t.Replace('"', '""') + '"'
    }
    $hdr = @(); foreach ($col in $dt.Columns) { $hdr += (Q $col.ColumnName) }
    [void]$sb.Append(($hdr -join ';') + "`r`n")
    foreach ($row in $dt.Rows) {
      $cells = @(); foreach ($v in $row.ItemArray) { $cells += (Q $v) }
      [void]$sb.Append(($cells -join ';') + "`r`n")
    }
    [IO.File]::WriteAllText($Out, $sb.ToString(), $utf8)
  }
} catch { [Console]::Error.WriteLine("ERR: " + $_.Exception.Message); exit 4 }
finally { $conn.Close() }
'''


def _access_run(path, table=""):
    import subprocess
    import tempfile
    path = Path(path)
    if os.name != "nt":
        raise HMAError(tr("Access-Dateien können nur unter Windows gelesen werden. Bitte die Tabelle in Access als "
                       "CSV exportieren."))
    import atexit
    import shutil
    tmp = Path(tempfile.mkdtemp(prefix="hma_"))
    atexit.register(shutil.rmtree, str(tmp), True)  # ausgelesene Tabelle beim Beenden wieder löschen
    ps1, out = tmp / "read.ps1", tmp / "out.txt"
    ps1.write_text(_ACCESS_PS, encoding="utf-8-sig")
    root = os.environ.get("SystemRoot", r"C:\Windows")
    exes = ["powershell.exe"] + [p for p in (root + r"\SysWOW64\WindowsPowerShell\v1.0\powershell.exe",
                                             root + r"\Sysnative\WindowsPowerShell\v1.0\powershell.exe")
                                 if os.path.exists(p)]
    last = ""
    for exe in exes:
        try:
            cmd = [exe, "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-File", str(ps1),
                   "-Db", str(path), "-Out", str(out)] + (["-Table", table] if table else [])
            r = subprocess.run(cmd, capture_output=True, timeout=180, creationflags=0x08000000)
        except FileNotFoundError:
            continue
        except subprocess.TimeoutExpired:
            raise HMAError(tr("Das Lesen der Access-Datei hat zu lange gedauert (Zeitüberschreitung)."))
        err = (r.stderr or b"").decode("utf-8", errors="replace").strip()
        if r.returncode == 0 and out.exists():
            return out.read_text(encoding="utf-8-sig")
        last = err or tr('Exit-Code {0}').format(r.returncode)
        if r.returncode != 3:  # nur "Datenbank-Engine nicht gefunden" mit der anderen PowerShell-Variante (32/64 Bit) wiederholen
            break
    hint = ""
    if "NOCONN" in last:
        hint = (tr("\n\nDie Access-Datenbank-Engine (OLE DB) wurde nicht gefunden bzw. passt nicht zur Version von "
                "Office/Python (32 oder 64 Bit). Mit installiertem Microsoft Office ist sie normalerweise vorhanden; "
                "sonst 'Microsoft Access Database Engine 2016 Redistributable' installieren. Alternativ die Tabelle in "
                "Access als CSV exportieren (Externe Daten > Exportieren > Textdatei)."))
    raise HMAError(tr('Die Access-Datei konnte nicht gelesen werden ({0}):\n{1}{2}').format(path.name, last, hint))


def _access_tables(path):
    return [n for n in _access_run(path).splitlines() if n.strip()]


def _access_read(path, table):
    text = _access_run(path, table)
    reader = csv.reader(io.StringIO(text, newline=""), delimiter=";", quotechar='"')
    rows = [r for r in reader]
    if not rows:
        raise HMAError(tr("Tabelle '{0}' ist leer.").format(table))
    return rows[0], rows[1:]


# --- LibreOffice Base: eingebettete HSQLDB (Textskript in der .odb); nur Tabellen, keine gespeicherten Abfragen ---
_ODB_CACHE = {}
_SQL_ID = r'(?:"((?:[^"]|"")+)"|([A-Za-z_][\w$]*))'


def _sql_split_top(s):
    parts, depth, cur, q = [], 0, [], None
    for ch in s:
        if q:
            cur.append(ch)
            if ch == q:
                q = None
        elif ch in "'\"":
            q = ch
            cur.append(ch)
        elif ch == "(":
            depth += 1
            cur.append(ch)
        elif ch == ")":
            depth -= 1
            cur.append(ch)
        elif ch == "," and depth == 0:
            parts.append("".join(cur))
            cur = []
        else:
            cur.append(ch)
    if cur:
        parts.append("".join(cur))
    return parts


def _sql_values(s):
    """Werteliste eines HSQLDB-INSERT: 'Text' (mit '' und \\uXXXX), NULL, Zahlen."""
    out, i, n = [], 0, len(s)
    while i < n:
        while i < n and s[i] in " ,":
            i += 1
        if i >= n:
            break
        if s[i] == "'":
            i += 1
            buf = []
            while i < n:
                if s[i] == "'":
                    if i + 1 < n and s[i + 1] == "'":
                        buf.append("'")
                        i += 2
                        continue
                    i += 1
                    break
                buf.append(s[i])
                i += 1
            txt = "".join(buf)
            out.append(re.sub(r"\\u([0-9a-fA-F]{4})", lambda m: chr(int(m.group(1), 16)), txt))
        else:
            j = i
            while j < n and s[j] != ",":
                j += 1
            tok = s[i:j].strip()
            i = j
            if tok.upper() == "NULL":
                out.append("")
            else:
                m = re.match(r"^[A-Za-z]+\s*'(.*)'$", tok)  # z. B. TIMESTAMP'2020-01-01 00:00:00'
                out.append(m.group(1) if m else tok)
    return out


def _odb_load(path):
    path = Path(path)
    st = path.stat()
    key = (str(path), st.st_mtime_ns, st.st_size)
    if key in _ODB_CACHE:
        return _ODB_CACHE[key]
    try:
        zf = zipfile.ZipFile(path)
    except Exception as e:
        raise HMAError(tr('Die Base-Datei konnte nicht geöffnet werden ({0}): {1}').format(path.name, e))
    with zf:
        names = zf.namelist()
        if "database/script" not in names:
            content = zf.read("content.xml").decode("utf-8", "ignore") if "content.xml" in names else ""
            if any("firebird" in n.lower() for n in names):
                raise HMAError(tr("Diese Base-Datei verwendet die eingebettete Firebird-Datenbank, die ohne Zusatzsoftware "
                               "nicht gelesen werden kann. Bitte die Tabelle in LibreOffice als CSV exportieren "
                               "(Tabelle öffnen, Daten kopieren in Calc, als CSV speichern) oder in Base unter "
                               "Extras > SQL die Daten als Textdatei exportieren."))
            if "connection-resource" in content:
                raise HMAError(tr("Diese Base-Datei ist nur eine Verknüpfung auf eine externe Datenbank. Bitte die "
                               "zugrunde liegende Datenbank-Datei (z. B. Access oder SQLite) direkt auswählen."))
            raise HMAError(tr("In dieser Base-Datei wurde keine lesbare eingebettete Datenbank gefunden."))
        script = zf.read("database/script").decode("utf-8", errors="replace")
        has_data = "database/data" in names and zf.getinfo("database/data").file_size > 0
    tables, order, cached = {}, [], set()
    create = re.compile(r'^CREATE\s+(?:(MEMORY|CACHED|TEXT)\s+)?TABLE\s+(?:PUBLIC\.)?' + _SQL_ID + r'\s*\((.*)\)\s*$', re.I)
    insert = re.compile(r'^INSERT\s+INTO\s+(?:PUBLIC\.)?' + _SQL_ID + r'\s+VALUES\s*\((.*)\)\s*$', re.I)
    for line in script.splitlines():
        line = line.strip()
        m = create.match(line)
        if m:
            name = (m.group(2) or "").replace('""', '"') or m.group(3)
            if (m.group(1) or "").upper() in ("CACHED", "TEXT"):
                cached.add(name)
            cols = []
            for d in _sql_split_top(m.group(4)):
                d = d.strip()
                if re.match(r"^(CONSTRAINT|PRIMARY\s+KEY|FOREIGN\s+KEY|UNIQUE|CHECK)\b", d, re.I):
                    continue
                mc = re.match(_SQL_ID, d)
                if mc:
                    cols.append((mc.group(1) or "").replace('""', '"') or mc.group(2))
            tables[name] = (cols, [])
            order.append(name)
            continue
        m = insert.match(line)
        if m:
            name = (m.group(1) or "").replace('""', '"') or m.group(2)
            if name in tables:
                tables[name][1].append(_sql_values(m.group(3)))
    if not tables:
        raise HMAError(tr("In dieser Base-Datei wurden keine Tabellen gefunden."))
    if cached and has_data and any(t in cached and not tables[t][1] for t in tables):
        raise HMAError(tr("Diese Base-Datei speichert die Daten in einem Format, das ohne Zusatzsoftware nicht gelesen "
                       "werden kann (CACHED-Tabellen). Bitte die Tabelle als CSV exportieren."))
    result = {}
    for name in order:
        cols, rows = tables[name]
        result[name] = (cols, [(r + [""] * len(cols))[:len(cols)] for r in rows])
    _ODB_CACHE.clear()
    _ODB_CACHE[key] = result
    return result


def parse_csv_bytes(raw, settings, name):
    """CSV/Text (Bytes) -> (headers, rows, info); rows = [(zeilennummer, [werte])]."""
    text = _decode(raw, settings.get("encoding", "auto"))
    delim = settings.get("delimiter", "auto")
    delim = {"tab": "\t"}.get(delim, delim)
    if delim == "auto":
        delim = _detect_delimiter(text)

    class _Dialect(csv.Dialect):  # RFC 4180
        delimiter = delim
        quotechar = '"'
        doublequote = True
        escapechar = None
        skipinitialspace = False
        lineterminator = "\n"
        quoting = csv.QUOTE_MINIMAL

    reader = csv.reader(io.StringIO(text, newline=""), dialect=_Dialect)
    try:
        headers = _unique_headers(next(reader))
    except StopIteration:
        raise HMAError(tr('Datei ist leer: {0}').format(name))
    rows = [(reader.line_num, row) for row in reader if row]
    return headers, rows, tr("Trennzeichen: ") + ("Tab" if delim == "\t" else delim)



def load_table(path, settings, sheet=""):
    """Liest CSV/TXT/XLSX sowie Tabellen aus Access-/Base-/SQLite-Dateien. Gibt (headers, rows, info) zurück; rows = [(zeilennummer, [werte])]."""
    path = Path(path)
    ext = path.suffix.lower()
    if ext == ".dbf":
        try:
            cols, data = _dbf_read(path, settings.get("encoding", "auto"))
        except HMAError:
            raise
        except Exception as e:
            raise HMAError(tr('DBF-Datei konnte nicht gelesen werden: {0}').format(e))
        rows = [(i, (r + [""] * len(cols))[:len(cols)]) for i, r in data if any(str(x).strip() for x in r)]
        if not rows:
            raise HMAError(tr('Tabelle ist leer: {0}').format(path.name))
        return cols, rows, "dBase (DBF)"
    if ext in DB_FILE_EXT:
        cols, data, tname = db_file_table(path, sheet)
        headers = _unique_headers([str(c).strip() for c in cols])
        rows = [(i, (list(r) + [""] * len(headers))[:len(headers)]) for i, r in enumerate(data, start=2)
                if any(str(x).strip() for x in r)]
        if not rows:
            raise HMAError(tr('Tabelle ist leer: {0}').format(tname))
        return headers, rows, tr('{0}, Tabelle {1}').format(DB_FILE_EXT[ext], tname)
    if ext == ".xls":
        kind = _xls_kind(path)
        if kind == "text":
            raw = path.read_bytes()
            if raw.lstrip()[:1] == b"<":
                raise HMAError(tr('{0} ist keine echte Excel-Datei, sondern eine Webseite (HTML) mit der Endung .xls. Bitte in Excel '
                                  'öffnen und als .xlsx oder .csv speichern.').format(path.name))
            return parse_csv_bytes(raw, settings, path.name)
    if ext in (".xlsx", ".xlsm", ".xls", ".ods"):
        reader = {".xlsx": _xlsx_read, ".xlsm": _xlsx_read, ".xls": _xls_read, ".ods": _ods_read}[ext]
        if ext == ".xls" and kind == "xlsx":
            reader = _xlsx_read
        try:
            table = reader(path, sheet)
        except HMAError:
            raise
        except Exception as e:
            raise HMAError(tr('Die Datei konnte nicht gelesen werden ({0}): {1}').format(path.name, e))
        table = [(n, r) for n, r in table if any(str(x).strip() for x in r)]
        if not table:
            raise HMAError(tr('Tabelle ist leer: {0}').format(path.name))
        headers = _unique_headers([str(h).strip() for h in table[0][1]])
        rows = []
        for n, r in table[1:]:
            r = (r + [""] * len(headers))[:len(headers)]
            rows.append((n, r))
        return headers, rows, {".ods": "LibreOffice Calc", ".xls": "Excel (.xls)"}.get(ext, "Excel")

    return parse_csv_bytes(path.read_bytes(), settings, path.name)


# -------------------------------------------------------------------------
# A database or table joined to the plan by the feature number: its columns
# show in the information on hover, can go into layer names ([column]) and
# can colour lines and polygons. Read only, fetched only when asked (tables
# in local files are read again on start).
# -------------------------------------------------------------------------
DB_PROVIDER_LABELS = [("file", "Table or database file"), ("airtable", "Airtable"), ("postgres", "PostgreSQL"),
                      ("mysql", "MySQL / MariaDB"), ("filemaker", "FileMaker"), ("gsheets", "Google Sheets")]


def _hma_call(fn, *a):
    try:
        return fn(*a)
    except HMAError as e:
        raise ValueError(str(e).strip())
    except (OSError, UnicodeError, KeyError, IndexError, struct.error) as e:
        raise ValueError("%s: %s" % (type(e).__name__, e))


def db_source_tables(cfg, secret):
    prov = cfg.get("provider") or "file"
    if prov == "file":
        path = (cfg.get("path") or "").strip()
        if not path or not os.path.isfile(path):
            raise ValueError("choose the table or database file first")
        return _hma_call(sheet_names, path)
    if prov in ("postgres", "mysql", "filemaker"):
        miss = [m for m in db_ready(dict(cfg, table=cfg.get("table") or "-"), secret)]
        if miss:
            raise ValueError("missing: " + ", ".join(miss))
        return _hma_call(db_list_tables, cfg, secret)
    return []


def db_source_read(cfg, secret):
    """-> (headers, rows as lists of text, info)"""
    prov = cfg.get("provider") or "file"
    if prov == "file":
        path = (cfg.get("path") or "").strip()
        if not path or not os.path.isfile(path):
            raise ValueError("file not found: %s" % path)
        headers, rows, info = _hma_call(load_table, path, {"encoding": cfg.get("encoding") or "auto",
                                                         "delimiter": cfg.get("delimiter") or "auto"}, cfg.get("sheet") or "")
        info = "%s · %s" % (os.path.basename(path), info)
    else:
        miss = db_ready(cfg, secret)
        if miss:
            raise ValueError("missing: " + ", ".join(miss))
        headers, rows, info = _hma_call(db_load_table, cfg, secret, {"mapping": {}, "settings": dict(DEFAULT_SETTINGS)})
    out = []
    for _, r in rows:
        out.append(["" if v is None else (v if isinstance(v, str) else ("%g" % v if isinstance(v, float) else str(v))) for v in r])
    return [str(h) for h in headers], out, info


def db_key_number(v):
    """The feature number in a key cell: its first run of digits ('1186', 'Bef. 1186', '1186_VF')."""
    m = re.search(r"\d+", str(v or ""))
    return int(m.group(0)) if m else None


class DbTable(object):
    def __init__(self, headers, rows, info, key):
        self.headers, self.rows, self.info, self.key = headers, rows, info, key
        self.by = {}
        self.dupes = 0
        k = headers.index(key) if key in headers else -1
        for r in rows:
            n = db_key_number(r[k]) if k >= 0 else None
            if n is None:
                continue
            if n in self.by:
                self.dupes += 1
                continue
            self.by[n] = r

    def value(self, n, col):
        r = self.by.get(int(n)) if n is not None else None
        if r is None or col not in self.headers:
            return ""
        return r[self.headers.index(col)]


def parse_color(v):
    """A colour written in a table cell -> '#rrggbb' or None: #rgb / #rrggbb,
    rgb(r, g, b), 'r,g,b', 'r;g;b', 'r g b' (0-255)."""
    v = (v or "").strip()
    m = re.match(r"^#?([0-9a-fA-F]{6})$", v)
    if m and (v.startswith("#") or re.search(r"[a-fA-F]", v)):
        return "#" + m.group(1).lower()
    m = re.match(r"^#([0-9a-fA-F]{3})$", v)
    if m:
        return "#" + "".join(c * 2 for c in m.group(1)).lower()
    m = re.match(r"^(?:rgba?\s*\()?\s*(\d{1,3})\s*[,; ]\s*(\d{1,3})\s*[,; ]\s*(\d{1,3})\s*(?:[,; ]\s*[\d.]+\s*)?\)?$", v, re.I)
    if m and all(0 <= int(x) <= 255 for x in m.groups()):
        return "#%02x%02x%02x" % tuple(int(x) for x in m.groups())
    return None


# -------------------------------------------------------------------------
# Measuring from AS4Field (GSI Online) and the free station computed here:
# the instrument stays on internal recording, so its own programs (also
# its station setup) keep working; AS4Field asks for each measurement.
# -------------------------------------------------------------------------
# GeoCOM return codes that come with valid values: not all corrections active (compensator off), accuracy not verified
GEOCOM_WARN = (1283, 1284)
# only the angles are valid, there is no distance
GEOCOM_ANGLES = (1285, 1288, 1289)
GEOCOM_RC = {1285: " (no distance - aim at the target)", 1288: " (no distance - aim at the target)",
             1289: " (no distance - aim at the target)", 1290: " (no valid angle - level the instrument)",
             1291: " (wrong EDM settings on the instrument)", 1292: " (no distance - aim at the target)",
             1293: " (instrument busy)", 13: " (instrument busy)", 2: " (value not accepted by this instrument)", 5: " (command not known to this instrument)",
             27: " (command not known to this instrument)", 3081: " (command not known to this instrument)", 25: " (the instrument sleeps)",
             3077: " (no answer in time)", 3108: " (the instrument sleeps)", 3109: " (the instrument is off)"}
GEOCOM_BUSY, GEOCOM_UNKNOWN = (13, 25, 1293, 3077, 3108, 3109), (5, 27, 3081)
# parsing the words of a survey file is most of the work after each measurement; the words never change
parse_word = functools.lru_cache(maxsize=1 << 18)(parse_word)


# EDM modes (TMC_GetEdmMode): 1 on reflector tape, 5 8 11 without a prism, all others on a prism
EDM_TARGET = {1: "tape", 5: "none", 8: "none", 11: "none"}


class NoRemote(ValueError):
    """The instrument takes no commands: measurements have to be released on it."""


class CircleLost(ValueError):
    """The horizontal circle changed in an unknown way: the known points have to be measured again."""


def angle_diff(a, b):
    return (a - b + math.pi) % (2 * math.pi) - math.pi


def gsi_polar(ans):
    """An answer line with 21, 22, 31 -> (hz, v, sd) in radians / metres."""
    w = parse_line(ans)
    if not all(k in w for k in ("21", "22", "31")):
        raise ValueError("the answer has no angles and distance: %s" % ans[:80])
    sd = w["31"].length()
    if sd <= 0:
        raise ValueError("no distance measured (31 = 0) - aim at the target and measure again")
    return w["21"].angle_rad(), w["22"].angle_rad(), sd


def polar_point(st, hz, v, sd, hr):
    """Coordinates of a target from the station st = {E, N, H, hi, ori} (ori in radians,
    added to the horizontal circle reading) and the reflector height hr."""
    hd = sd * math.sin(v)
    az = hz + st["ori"]
    return (st["E"] + hd * math.sin(az), st["N"] + hd * math.cos(az),
            st["H"] + st["hi"] + sd * math.cos(v) - hr)


def free_station(points, hi=0.0):
    """Free station (resection) from at least two known points.
    points: [{name, E, N, H (or None), hz, v, sd, hr}]. hi: instrument height, 0 when the
    station is not over a marked point (the station height is then the height of the axis).
    Position and orientation by a
    least-squares rotation and translation (no scale), the height as the mean over the
    points that have one. Everything that shows the quality comes back unrounded:
    the residual of every point, the standard deviation, and the scale a free fit would
    have needed (only shown, not used)."""
    pts = [p for p in points if p.get("sd")]
    if len(pts) < 2:
        raise ValueError("a free station needs at least two measured known points")
    loc = [complex(p["sd"] * math.sin(p["v"]) * math.sin(p["hz"]), p["sd"] * math.sin(p["v"]) * math.cos(p["hz"])) for p in pts]
    glo = [complex(p["E"], p["N"]) for p in pts]
    cl, cg = sum(loc) / len(loc), sum(glo) / len(glo)
    a = [z - cl for z in loc]
    b = [z - cg for z in glo]
    if min(max(abs(x) for x in a), max(abs(y) for y in b)) < 0.01:
        raise ValueError("a free station needs known points at two different places")
    s = sum(x.conjugate() * y for x, y in zip(a, b))
    rot = s / abs(s)                       # counterclockwise rotation of the local frame
    scale = abs(s) / sum(abs(x) ** 2 for x in a)
    t = cg - rot * cl
    st_e, st_n = t.real, t.imag
    ori = -math.atan2(rot.imag, rot.real)  # azimuth = circle reading + ori
    res, sq = [], 0.0
    for p, z, g in zip(pts, loc, glo):
        d = g - (t + rot * z)
        sq += abs(d) ** 2
        res.append({"name": p.get("name", ""), "dE": d.real, "dN": d.imag, "dL": abs(d)})
    red = 2 * len(pts) - 3
    s0 = math.sqrt(sq / red) if red > 0 else None
    # accuracies as the instrument gives them: from the normal equations of E0, N0 and the orientation
    rl = [rot * z for z in loc]
    n = float(len(pts))
    sx, sy, sxx = sum(z.real for z in rl), sum(z.imag for z in rl), sum(abs(z) ** 2 for z in rl)
    Nm = [[n, 0.0, -sy], [0.0, n, sx], [-sy, sx, sxx]]
    Q = _inv3(Nm)
    acc = {}
    if s0 is not None and Q:
        sE, sN, sw = (s0 * math.sqrt(max(Q[i][i], 0.0)) for i in range(3))
        acc = {"sE": sE, "sN": sN, "sPos": math.hypot(sE, sN), "sOri": sw}
    hs = []
    for p, r in zip(pts, res):
        if p.get("H") is not None:
            h0 = p["H"] - p["sd"] * math.cos(p["v"]) - hi + (p.get("hr") or 0.0)
            hs.append(h0)
            r["h0"] = h0
    st_h = sum(hs) / len(hs) if hs else None
    for r in res:
        if "h0" in r and st_h is not None:
            r["dH"] = r.pop("h0") - st_h
    sH = math.sqrt(sum(r["dH"] ** 2 for r in res if "dH" in r) / (len(hs) - 1)) if len(hs) > 1 else None
    out = {"E": st_e, "N": st_n, "H": st_h, "hi": hi, "ori": ori % (2 * math.pi),
           "s0": s0, "redundancy": red, "sH": sH, "sHmean": sH / math.sqrt(len(hs)) if sH is not None else None,
           "n_height": len(hs), "scale_ppm": (scale - 1.0) * 1e6, "residuals": res}
    out.update(acc)
    return out


def _inv3(m):
    (a, b, c), (d, e, f), (g, h, i) = m
    det = a * (e * i - f * h) - b * (d * i - f * g) + c * (d * h - e * g)
    if abs(det) < 1e-12:
        return None
    return [[(e * i - f * h) / det, (c * h - b * i) / det, (b * f - c * e) / det],
            [(f * g - d * i) / det, (a * i - c * g) / det, (c * d - a * f) / det],
            [(d * h - e * g) / det, (b * g - a * h) / det, (a * e - b * d) / det]]


def gsi_id_word(pid):
    return "*110001+" + pid[-16:].rjust(16, "0")


def gsi_len_word(wi, v):
    """A length/coordinate as a GSI16 word in 1/10 mm (unit 6)."""
    n = int(round(abs(v) * 10000))
    return "%s..06%s%016d" % (wi, "-" if v < 0 else "+", n)


def measurement_line(pid, e, n, h, hz=None, v=None, sd=None, hr=None):
    """The GSI16 line AS4Field writes for a measurement it asked for. Hz is written
    oriented (as azimuth), so the line can be computed again from the station record."""
    toks = [gsi_id_word(pid)]
    if hz is not None:
        toks += ["21.322+%016d" % int(round(math.degrees(hz) % 360 * 1e5 / 0.9)),
                 "22.322+%016d" % int(round(math.degrees(v) * 1e5 / 0.9)), gsi_len_word("31", sd)]
    if hr is not None:
        toks.append(gsi_len_word("87", hr))
    toks += [gsi_len_word("81", e), gsi_len_word("82", n), gsi_len_word("83", h)]
    return " ".join(toks) + " "


def station_line(name, st):
    """A station record (84-86, 88) for the survey file: AS4RAW reads it as a station."""
    return " ".join([gsi_id_word(name), gsi_len_word("84", st["E"]), gsi_len_word("85", st["N"]),
                     gsi_len_word("86", st["H"] or 0.0), gsi_len_word("88", st["hi"])]) + " "


def next_point_id(np_):
    """{f: feature, c: letter, s: shape type, n: running number, w: digits} -> 1186C03011"""
    f = str(np_.get("f") or "").strip()
    c = str(np_.get("c") or "").strip().upper()[:1]
    s = str(np_.get("s") or "").strip().zfill(2)[:2]
    n = int(np_.get("n") or 1)
    w = max(3, min(6, int(np_.get("w") or 3)))
    if not re.match(r"^\d{1,6}$", f) or not re.match(r"^[A-Z]$", c) or not re.match(r"^\d\d$", s):
        raise ValueError("next point: feature number, a letter and a shape type are needed (e.g. 1186 C 03)")
    if len(str(n)) > w:
        raise ValueError("the running number has more than %d digits" % w)
    return f.zfill(4) + c + s + str(n).zfill(w)


# -------------------------------------------------------------------------
# Projects and saved instruments. A project is one small file (JSON) in the
# folder of the excavation: what belongs to the excavation, with paths
# relative to it, so that the folder can be moved or copied to another
# computer. The connection to the instrument belongs to the computer (port
# numbers differ), so instruments are saved there under a name.
# -------------------------------------------------------------------------
PROJECT_EXT = ".as4project"
INSTRUMENT_EXT = ".as4instrument"
PROJECT_KEYS = ("out_dir", "file_name", "dataset", "master", "master_days", "crs", "crs_name", "crs_def",
                "layers", "layer_names", "layer_colors", "sym_zoom", "sym_style", "cad_settings",
                "db", "db_colors", "tile_sources", "map_on", "map_src", "map_opacity", "view",
                "code_blocks", "output", "text_order", "stations", "station_e", "station_n", "station_h", "station_hi",
                "next_pt", "pc_ids", "live_code", "fixed", "num_scope", "check_tol", "warn_dh", "warn_dl", "limit", "limit_buf",
                "sheet", "sheet_fields", "find_fields", "stake", "grids", "export_cols", "day_do", "backup_dir", "print")
INSTRUMENT_KEYS = ("source", "serial_port", "baud", "parity", "bytesize", "stopbits", "gsi_ack", "tcp_host", "tcp_port",
                   "instrument_format", "text_order", "code_blocks", "output", "rproto", "ask_target")


def _into_project(path, base):
    """An absolute path inside the project folder -> relative to it, with / on every system."""
    if not path or re.match(r"^[a-z][a-z0-9+.\-]+://", path, re.I):
        return path
    try:
        rel = os.path.relpath(os.path.abspath(path), base)
    except ValueError:                       # another drive (Windows)
        return path
    return path if rel.startswith("..") else "./" + ("" if rel == "." else rel.replace(os.sep, "/"))


def _out_of_project(path, base):
    return os.path.normpath(os.path.join(base, *path[2:].split("/"))) if str(path).startswith("./") else path


def _project_paths(d, fn):
    """The project values d with fn applied to every path in them."""
    d = json.loads(json.dumps(d))
    for k in ("out_dir", "dataset", "master", "cad_settings", "sheet", "backup_dir"):
        if d.get(k):
            d[k] = fn(d[k])
    if (d.get("db") or {}).get("path"):
        d["db"]["path"] = fn(d["db"]["path"])
    for e in d.get("layers") or []:
        for k in ("path", "cache"):
            if e.get(k):
                e[k] = fn(e[k])
    for k in ("layer_colors", "master_days"):
        if d.get(k):
            d[k] = {fn(p): v for p, v in d[k].items()}
    return d


def project_text(s, path):
    base = os.path.dirname(os.path.abspath(path))
    d = _project_paths({k: s[k] for k in PROJECT_KEYS}, lambda p: _into_project(p, base))
    return json.dumps(dict({"as4field_project": 1}, **d), indent=1, ensure_ascii=False)


def read_project(path):
    try:
        with open(path, "r", encoding="utf-8") as fh:
            d = json.load(fh)
    except (OSError, ValueError) as exc:
        raise ValueError("the project %s cannot be read (%s)" % (os.path.basename(path), exc))
    if not isinstance(d, dict) or "as4field_project" not in d:
        raise ValueError("%s is not an AS4Field project" % os.path.basename(path))
    out = json.loads(json.dumps({k: DEFAULTS[k] for k in PROJECT_KEYS}))
    for k in PROJECT_KEYS:
        dv = DEFAULTS[k]
        num = isinstance(dv, (int, float)) and not isinstance(dv, bool)
        if k in d and (isinstance(d[k], (int, float)) if num else isinstance(d[k], type(dv))):
            out[k] = dict(dv, **d[k]) if k in ("db", "next_pt", "layer_names", "db_colors", "day_do", "print") else d[k]
    base = os.path.dirname(os.path.abspath(path))
    out["out_dir"], out["fixed"], out["stake"], out["limit"] = out["out_dir"] or base, clean_fixed(out["fixed"]), clean_fixed(out["stake"]), clean_limit(out["limit"])
    out["grids"] = clean_grids(out["grids"])
    try:
        out["sheet_fields"] = [[str(n), k if k in FIELD_KINDS else "text"] for n, k in out["sheet_fields"]]
        check_fields([n for n, _ in out["sheet_fields"]])
        check_fields(out["find_fields"])
    except (ValueError, TypeError, AttributeError):
        out["sheet_fields"], out["find_fields"] = json.loads(json.dumps([SHEET_FIELDS, FIND_FIELDS]))
    return _project_paths(out, lambda p: _out_of_project(p, base))


# -------------------------------------------------------------------------
# Fixed points: the list of known points of the excavation. Its coordinates
# count, not those of later measurements of the same point.
# -------------------------------------------------------------------------
def to_number(v):
    v = str(v if v is not None else "").strip().replace(",", ".")
    try:
        f = float(v)
    except ValueError:
        return None
    return f if math.isfinite(f) else None


def clean_fixed(points):
    out, seen = [], set()
    for p in points or []:
        if not isinstance(p, dict):
            continue
        name, e, n, h = str(p.get("name") or "").strip()[:40], to_number(p.get("E")), to_number(p.get("N")), to_number(p.get("H"))
        if not name or e is None or n is None or name in seen:
            continue
        seen.add(name)
        out.append({"name": name, "E": e, "N": n, "H": h, "note": str(p.get("note") or "").strip()[:200]})
        if p.get("grid"):                    # a point to stake out that belongs to a grid
            out[-1]["grid"] = str(p["grid"])[:10]
    return out


def clean_grids(v):
    """The grids to stake out: name -> corner E N H, columns c every dx, rows r every dy, direction a (gon), rotation point pE pN."""
    out = {}
    for name, g in (v.items() if isinstance(v, dict) else ()):
        q = {k: to_number(g.get(k)) for k in ("E", "N", "H", "c", "dx", "r", "dy", "a", "pE", "pN")} if isinstance(g, dict) else {}
        if q and all(q[k] is not None for k in q if k != "H"):
            out[str(name)[:10]] = q
    return out


def clean_limit(v):
    """The limit of the excavation: {"p": [[x, y], ...]}, or {}."""
    p = []
    for q in (v.get("p") or []) if isinstance(v, dict) else []:
        x, y = (to_number(q[0]), to_number(q[1])) if isinstance(q, (list, tuple)) and len(q) >= 2 else (None, None)
        if x is not None and y is not None:
            p.append([x, y])
    return {"p": p} if len(p) > 2 else {}


def read_fixed(path, opts):
    """Fixed points from any file AS4Field reads as measurements, or from a table
    name, east, north, height (height optional; ; , tab or spaces; decimal comma with ; or tab).
    A heading that names north first swaps the two."""
    pts, swap = [], False
    if os.path.splitext(path)[1].lower() in (".csv", ".txt", ".asc", ".tsv", ".koo", ".dat"):
        for ln in read_text_lines(path):
            s = ln.strip()
            sep = ";" if s.count(";") >= 2 else ("\t" if s.count("\t") >= 2 else ("," if s.count(",") >= 2 else None))
            c = [x.strip().strip('"') for x in (s.split(sep) if sep else s.split())]
            e, n = (to_number(c[1]), to_number(c[2])) if len(c) >= 3 else (None, None)
            if c and c[0] and e is not None and n is not None:
                pts.append({"name": c[0], "E": n if swap else e, "N": e if swap else n, "H": to_number(c[3]) if len(c) > 3 else None})
            elif len(c) >= 3 and not pts:
                swap = bool(re.match(r"(n|north.*|hoch.*|hw)$", c[1], re.I) and re.match(r"(e|east.*|rechts.*|rw)$", c[2], re.I))
    else:
        ds = Dataset(path, dict(opts, num_scope="off"))
        ds.load()
        pts = [{"name": r["row"][0], "E": r["row"][1], "N": r["row"][2], "H": r["row"][3]} for r in ds.rows]
    pts = clean_fixed(pts)
    if not pts:
        raise ValueError("no points found in %s - expected: name, east, north, height" % os.path.basename(path))
    return pts


# -------------------------------------------------------------------------
# Find and sample numbers (point types 71 and 51): used once in the whole
# excavation, or once per feature. Lines and polygons are left alone: a wall
# is measured in many pieces, over several days, under one feature number.
# -------------------------------------------------------------------------
NUMBERED = {"71": "find", "51": "sample"}


def _number_key(scope, d):
    return (d["shape"], d["seq"]) if scope == "all" else (d["shape"], d["seq"], d["feature"])


def mark_numbers(rows, info, scope, others):
    """Adds a note to every find or sample whose number was used before, here or in others
    {key: (pid, x, y, file)} (the other days). The same measurement in both is no conflict."""
    if scope not in ("all", "feature"):
        return
    own = {}
    for i, inf in enumerate(info):
        d = inf["id"]
        if not d or d["shape"] not in NUMBERED:
            continue
        row, key = rows[i]["row"], _number_key(scope, d)
        what = "%s no. %d" % (NUMBERED[d["shape"]], d["seq"])
        if key in own:
            j = own[key]
            inf["notes"].append("%s used twice: also %s (measurement %d)" % (what, rows[j]["row"][0], j + 1))
            continue
        own[key] = i
        o = others.get(key)
        if o and not (o[0] == row[0] and abs(o[1] - _fnum(row[1])) < 0.002 and abs(o[2] - _fnum(row[2])) < 0.002):
            inf["notes"].append("%s already used: %s in %s" % (what, o[0], o[3]))


# -------------------------------------------------------------------------
# Station log: a table next to the survey file, one line per station, known
# point and check, to open in a spreadsheet.
# -------------------------------------------------------------------------
STATION_LOG = ("time", "kind", "station", "point", "E", "N", "H", "dE_mm", "dN_mm", "dH_mm", "dL_mm", "reflector_height",
               "instrument_height", "s_position_mm", "s_height_mm", "s_hz_mgon", "remark")


def write_station_log(path, lines):
    new = not os.path.exists(path) or os.path.getsize(path) == 0
    with open(path, "a", encoding="utf-8", newline="") as fh:
        if new:
            fh.write(",".join(STATION_LOG) + "\n")
        for d in lines:
            cells = []
            for k in STATION_LOG:
                v = d.get(k)
                if isinstance(v, float):
                    v = "%.*f" % (4 if k in ("E", "N", "H") else 3 if k.endswith("height") else 1, v)
                    v = v if v.strip("-0.") else v.lstrip("-")          # no -0.0
                cells.append("" if v is None else re.sub(r"[,\r\n]+", " ", str(v)))
            fh.write(",".join(cells) + "\n")


# -------------------------------------------------------------------------
# Feature sheet: a small notebook for the field, one entry per feature, and
# additions to finds and samples. One SQLite file, made with the first entry.
# Its columns work like those of a joined database: layer names, colours,
# information. Nothing in AS4Field needs it.
# -------------------------------------------------------------------------
FIELD_KINDS = ("text", "long", "above", "below", "cuts", "cutby", "same")
RELATIONS = {"above": "below", "below": "above", "cuts": "cutby", "cutby": "cuts", "same": "same"}
SHEET_FIELDS = [["Type", "text"], ["Interpretation", "text"], ["Description", "long"], ["Dating", "text"], ["Author", "text"], ["Above", "above"], ["Below", "below"],
                ["Cuts", "cuts"], ["Cut by", "cutby"], ["Same as", "same"], ["Note", "long"]]
FIND_FIELDS = ["Material", "Count", "Note"]
SHEET_KEYS = {"features": "Feature", "finds": "Point_ID"}


def _numbers(text):
    return {int(x) for x in re.findall(r"\d+", text or "")}


def check_fields(names):
    seen = set()
    for n in names:
        if not n or len(n) > 60 or re.search(r"[\[\]\x00-\x1f]", n):
            raise ValueError("a field needs a name (without [ and ])")
        if n.lower() in seen or n.lower() in ("feature", "point_id"):
            raise ValueError("the field name %s is used twice or reserved" % n)
        seen.add(n.lower())


class Sheet(object):
    def __init__(self, path):
        self.path = path
        self.read()

    def read(self):
        """{table: {key: {column: text}}} and the columns of each table, as they are in the file."""
        self.data, self.cols = {t: {} for t in SHEET_KEYS}, {t: [] for t in SHEET_KEYS}
        if not os.path.exists(self.path):
            return
        try:
            db = sqlite3.connect(self.path)
            try:
                have = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
                for t in have & set(SHEET_KEYS):
                    cur = db.execute("SELECT * FROM %s" % t)
                    cols = [c[0] for c in cur.description]
                    k = cols.index(SHEET_KEYS[t])
                    self.cols[t] = cols[:k] + cols[k + 1:]
                    for r in cur:
                        self.data[t][r[k]] = {c: str(v) for c, v in zip(cols, r) if c != SHEET_KEYS[t] and v not in (None, "")}
            finally:
                db.close()
        except (sqlite3.Error, ValueError) as e:
            raise ValueError("the feature sheet %s cannot be read: %s" % (os.path.basename(self.path), e))

    def change(self, table, columns, fn):
        """Reads the file again, lets fn change the entries {key: {column: text}} of a table, writes it."""
        self.read()
        fn(self.data[table])
        entries = {k: {c: v for c, v in e.items() if v} for k, e in self.data[table].items()}
        self.data[table] = {k: e for k, e in entries.items() if e}
        columns = list(columns) + [c for c in self.cols[table] if c not in columns and any(c in e for e in self.data[table].values())]
        q = lambda c: '"%s"' % c.replace('"', '""')
        key = SHEET_KEYS[table]
        os.makedirs(os.path.dirname(self.path), exist_ok=True)
        try:
            db = sqlite3.connect(self.path)
            try:
                with db:
                    db.execute("BEGIN")
                    db.execute("DROP TABLE IF EXISTS %s" % table)
                    db.execute("CREATE TABLE %s (%s %s PRIMARY KEY%s)" % (table, key, "INTEGER" if table == "features" else "TEXT", "".join(", %s TEXT" % q(c) for c in columns)))
                    db.executemany("INSERT INTO %s VALUES (%s)" % (table, ",".join("?" * (len(columns) + 1))),
                                   [[k] + [e.get(c, "") for c in columns] for k, e in sorted(self.data[table].items())])
            finally:
                db.close()
        except sqlite3.Error as e:
            self.read()
            raise ValueError("the feature sheet could not be written: %s" % e)
        self.cols[table] = columns


def relate(entries, n, values, fields):
    """Writes the values of feature n and keeps the other side of its relations: 12 above 13 -> 13 below 12."""
    col = {}
    for name, kind in fields:
        col.setdefault(kind, name)
    old, new = entries.get(n, {}), dict(entries.get(n, {}), **values)
    entries[n] = new
    for kind, back in RELATIONS.items():
        if kind not in col or back not in col:
            continue
        a, b = _numbers(old.get(col[kind])), _numbers(new.get(col[kind]))
        for m in (a | b) - (a & b) - {n}:
            e = entries.setdefault(m, {})
            cell = e.get(col[back], "")
            if m in b and n not in _numbers(cell):
                cell = (cell + ", " if cell else "") + str(n)
            elif m not in b:
                cell = re.sub(r"\s*(,\s*)?\b0*%d\b" % n, "", cell).strip(" ,")
            e[col[back]] = cell


def contradiction(entries, n, fields):
    """The way from feature n over 'later than' back to itself, or []."""
    get = lambda x, *kinds: set().union(*[_numbers(entries.get(x, {}).get(name)) for name, kind in fields if kind in kinds] or [set()])
    stack, seen = [[n]], set()
    while stack:
        way = stack.pop()
        for x in {way[-1]} | get(way[-1], "same"):
            for m in get(x, "above", "cuts"):
                if m == n:
                    return way + [n]
                if m not in seen:
                    seen.add(m)
                    stack.append(way + [m])
    return []


# -------------------------------------------------------------------------
# Points that look wrong: a height far from the neighbours, a long step within
# a line, outside the limit of the excavation. Only said, nothing is changed.
# -------------------------------------------------------------------------
def outside_by(poly, x, y):
    """How far a point is outside a polygon [[x, y], ...] in metres, 0 inside."""
    inside, best = False, None
    for i in range(len(poly)):
        (x1, y1), (x2, y2) = poly[i - 1], poly[i]
        if (y1 > y) != (y2 > y) and x < (x2 - x1) * (y - y1) / (y2 - y1) + x1:
            inside = not inside
        dx, dy = x2 - x1, y2 - y1
        l = dx * dx + dy * dy
        u = max(0.0, min(1.0, ((x - x1) * dx + (y - y1) * dy) / l)) if l else 0.0
        d = math.hypot(x1 + u * dx - x, y1 + u * dy - y)
        best = d if best is None else min(best, d)
    return 0.0 if inside or best is None else best


def odd_points(rows, info, s, only=None):
    """{row: [what looks wrong]} for all rows, or for one (compared with those before it). Long steps
    are normal between section nails and along the edge of a trench."""
    P = [(_fnum(r["row"][1]), _fnum(r["row"][2]), _fnum(r["row"][3])) if inf["kind"] != "station" else None for r, inf in zip(rows, info)]
    out, dh, dl, lim = {}, s.get("warn_dh") or 0, s.get("warn_dl") or 0, (s.get("limit") or {}).get("p") or []
    near = 3.0                                                       # neighbours: the three nearest within 3 m
    cells = collections.defaultdict(list)
    if dh and only is None:
        for i, p in enumerate(P):
            if p and p[2]:
                cells[(int(p[0] // near), int(p[1] // near))].append(i)
    last = {}
    for i, p in enumerate(P):
        d = info[i]["id"]
        step = None
        if d and d["category"] in ("line", "polygon"):
            q = last.get(d["key"])
            step = P[q] if q is not None and info[q]["id"]["seq"] < d["seq"] else None
            last[d["key"]] = i
        if not p or (only is not None and i != only):
            continue
        t = []
        if dh and p[2]:
            if only is None:
                cx, cy = int(p[0] // near), int(p[1] // near)
                cand = [j for a in (-1, 0, 1) for b in (-1, 0, 1) for j in cells.get((cx + a, cy + b), ()) if j != i]
            else:
                cand = [j for j in range(i) if P[j] and P[j][2]]
            n3 = sorted((math.hypot(P[j][0] - p[0], P[j][1] - p[1]), P[j][2]) for j in cand if abs(P[j][0] - p[0]) < near and abs(P[j][1] - p[1]) < near)[:3]
            if len(n3) == 3:
                dz = p[2] - sorted(z for _, z in n3)[1]
                if abs(dz) > dh:
                    t.append("height %.2f m %s its neighbours" % (abs(dz), "above" if dz > 0 else "below"))
        if dl and step and d["shape"] not in ("00", "92", "93") and math.hypot(step[0] - p[0], step[1] - p[1]) > dl:
            t.append("%.2f m from the point before in this line" % math.hypot(step[0] - p[0], step[1] - p[1]))
        if len(lim) > 2:
            o = outside_by(lim, p[0], p[1])
            if o > (s.get("limit_buf") or 0):
                t.append("%.2f m outside the limit of the excavation" % o)
        if t:
            out[i] = t
    return out


def day_checks(d, s):
    """What to look at before the day ends: [{what, rows}]."""
    info, rows = d.plan["info"], d.rows
    two = {r for it in d.plan["items"] if it["k"] == "line" and len(it["p"]) == 2 and CATEGORY.get(it["s"]) == "polygon" for r in it["rows"]}
    has = lambda txt: [i for i, x in enumerate(info) if any(txt in t for t in x["notes"])]
    codes = [i for i, r in enumerate(rows) if info[i]["kind"] not in ("station", "other") and not str(r["row"][4]).strip("-")]
    odd = odd_points(rows, info, s)
    pick = lambda txt: [i for i, t in sorted(odd.items()) if any(txt in x for x in t)]
    fixed = {p["name"] for p in s["fixed"]}
    out = [("No ArchSurv point ID, not drawn in CAD", [i for i, x in enumerate(info) if x["kind"] == "other" and rows[i]["row"][0] not in fixed]),
           ("Lines or polygons with only one point, not drawn", [i for i, x in enumerate(info) if x["kind"] in ("line", "polygon") and not x.get("geom")]),
           ("Polygons with only two points, drawn as a line", sorted(two)),
           ("Gaps in the numbering", has("gap: ")),
           ("Find or sample numbers used before", has("used")),
           ("Without a code", codes if len(codes) < len([x for x in info if x["kind"] not in ("station", "other")]) else []),
           ("Without a height", [i for i, r in enumerate(rows) if info[i]["kind"] != "station" and not _fnum(r["row"][3])]),
           ("Height far from the neighbours", pick("neighbours")), ("Long step within a line", pick("point before")),
           ("Outside the limit of the excavation", pick("outside"))]
    return [{"what": w, "rows": r} for w, r in out if r]


# -------------------------------------------------------------------------
# Backup: the folder of the project as one ZIP, checked after writing. It can
# be opened again as a project of its own, in a new folder.
# -------------------------------------------------------------------------
PICTURES = (".jpg", ".jpeg", ".png", ".tif", ".tiff", ".heic", ".heif", ".bmp", ".gif", ".webp", ".cr2", ".cr3", ".nef", ".arw", ".dng", ".orf", ".rw2",
            ".raf", ".psd", ".mp4", ".mov", ".avi", ".mts", ".m4v", ".mkv")
BACKUP_NAME = re.compile(r"_\d{4}-\d\d-\d\d_\d{4}\.zip$")


def backup_files(folder, target):
    """-> (files to save, relative; their bytes; pictures left out; their bytes)"""
    files, size, left, lsize = [], 0, 0, 0
    skip = os.path.abspath(target) if target else None
    for base, dirs, names in os.walk(folder):
        dirs[:] = sorted(x for x in dirs if os.path.abspath(os.path.join(base, x)) != skip)
        for n in sorted(names):
            p = os.path.join(base, n)
            if n.endswith(".tmp") or BACKUP_NAME.search(n) or not os.path.isfile(p):
                continue
            b = os.path.getsize(p)
            if n.lower().endswith(PICTURES):
                left, lsize = left + 1, lsize + b
            else:
                files.append(os.path.relpath(p, folder))
                size += b
    return files, size, left, lsize


def write_backup(folder, target, name):
    files, size, left, _ = backup_files(folder, target)
    path = os.path.join(target, "%s_%s.zip" % (name, time.strftime("%Y-%m-%d_%H%M")))
    os.makedirs(target, exist_ok=True)
    tmp = path + ".tmp"
    try:
        with zipfile.ZipFile(tmp, "w", zipfile.ZIP_DEFLATED, allowZip64=True) as z:
            for f in files:
                z.write(os.path.join(folder, f), f.replace(os.sep, "/"))
        with zipfile.ZipFile(tmp) as z:
            bad = z.testzip()
            if bad or len(z.namelist()) != len(files):
                raise ValueError("the backup is damaged (%s) - it was not kept" % (bad or "files missing"))
        os.replace(tmp, path)
    except Exception:
        if os.path.exists(tmp):
            os.remove(tmp)
        raise
    return path, len(files), size, left


def unpack_backup(path, folder):
    """Unpacks a backup into a new folder named like it -> the project file in it."""
    try:
        z = zipfile.ZipFile(path)
    except (OSError, zipfile.BadZipFile) as e:
        raise ValueError("%s cannot be opened: %s" % (os.path.basename(path), e))
    with z:
        proj = [n for n in z.namelist() if "/" not in n and n.lower().endswith(PROJECT_EXT)]
        if not proj:
            raise ValueError("%s is not a backup of an AS4Field project" % os.path.basename(path))
        name = os.path.splitext(os.path.basename(path))[0]
        to = os.path.join(os.path.abspath(folder), name)
        if os.path.exists(to):
            raise ValueError("the folder %s exists already - choose another place" % to)
        for n in z.namelist():
            if n.startswith(("/", "\\")) or ".." in re.split(r"[\\/]", n) or ":" in n:
                raise ValueError("%s has a file with a wrong path (%s)" % (os.path.basename(path), n))
        z.extractall(to)
    main = [n for n in proj if name.startswith(os.path.splitext(n)[0])]      # beside it there may be the version of another computer
    return os.path.join(to, max(main or proj, key=len))

# -------------------------------------------------------------------------
# Coordinate systems known without internet (others: looked up at epsg.io)
# -------------------------------------------------------------------------
_MGI = "+ellps=bessel +towgs84=577.326,90.129,463.919,5.137,1.474,5.297,2.4232 +units=m +no_defs"
BUILTIN_CRS = {
    4326: ("WGS 84", "+proj=longlat +datum=WGS84 +no_defs"),
    4258: ("ETRS89", "+proj=longlat +ellps=GRS80 +towgs84=0,0,0,0,0,0,0 +no_defs"),
    3857: ("WGS 84 / Pseudo-Mercator", "+proj=merc +a=6378137 +b=6378137 +lat_ts=0 +lon_0=0 +x_0=0 +y_0=0 +k=1 +units=m +no_defs"),
    31254: ("MGI / Austria GK West", "+proj=tmerc +lat_0=0 +lon_0=10.3333333333333 +k=1 +x_0=0 +y_0=-5000000 " + _MGI),
    31255: ("MGI / Austria GK Central", "+proj=tmerc +lat_0=0 +lon_0=13.3333333333333 +k=1 +x_0=0 +y_0=-5000000 " + _MGI),
    31256: ("MGI / Austria GK East", "+proj=tmerc +lat_0=0 +lon_0=16.3333333333333 +k=1 +x_0=0 +y_0=-5000000 " + _MGI),
    31257: ("MGI / Austria GK M28", "+proj=tmerc +lat_0=0 +lon_0=10.3333333333333 +k=1 +x_0=150000 +y_0=-5000000 " + _MGI),
    31258: ("MGI / Austria GK M31", "+proj=tmerc +lat_0=0 +lon_0=13.3333333333333 +k=1 +x_0=450000 +y_0=-5000000 " + _MGI),
    31259: ("MGI / Austria GK M34", "+proj=tmerc +lat_0=0 +lon_0=16.3333333333333 +k=1 +x_0=750000 +y_0=-5000000 " + _MGI),
    31287: ("MGI / Austria Lambert", "+proj=lcc +lat_0=47.5 +lon_0=13.3333333333333 +lat_1=49 +lat_2=46 +x_0=400000 +y_0=400000 " + _MGI),
    3416: ("ETRS89 / Austria Lambert", "+proj=lcc +lat_0=47.5 +lon_0=13.3333333333333 +lat_1=49 +lat_2=46 +x_0=400000 +y_0=400000 +ellps=GRS80 +towgs84=0,0,0,0,0,0,0 +units=m +no_defs"),
    31467: ("DHDN / 3-degree Gauss-Kruger zone 3", "+proj=tmerc +lat_0=0 +lon_0=9 +k=1 +x_0=3500000 +y_0=0 +ellps=bessel +towgs84=598.1,73.7,418.2,0.202,0.045,-2.455,6.7 +units=m +no_defs"),
    31468: ("DHDN / 3-degree Gauss-Kruger zone 4", "+proj=tmerc +lat_0=0 +lon_0=12 +k=1 +x_0=4500000 +y_0=0 +ellps=bessel +towgs84=598.1,73.7,418.2,0.202,0.045,-2.455,6.7 +units=m +no_defs"),
    27700: ("OSGB36 / British National Grid", "+proj=tmerc +lat_0=49 +lon_0=-2 +k=0.9996012717 +x_0=400000 +y_0=-100000 +ellps=airy +towgs84=446.448,-125.157,542.06,0.15,0.247,0.842,-20.489 +units=m +no_defs"),
    2154: ("RGF93 v1 / Lambert-93", "+proj=lcc +lat_0=46.5 +lon_0=3 +lat_1=49 +lat_2=44 +x_0=700000 +y_0=6600000 +ellps=GRS80 +towgs84=0,0,0,0,0,0,0 +units=m +no_defs"),
    2056: ("CH1903+ / LV95", "+proj=somerc +lat_0=46.9524055555556 +lon_0=7.43958333333333 +k_0=1 +x_0=2600000 +y_0=1200000 +ellps=bessel +towgs84=674.374,15.056,405.346,0,0,0,0 +units=m +no_defs"),
}
for _z in range(1, 61):
    BUILTIN_CRS[32600 + _z] = ("WGS 84 / UTM zone %dN" % _z, "+proj=utm +zone=%d +datum=WGS84 +units=m +no_defs" % _z)
    BUILTIN_CRS[32700 + _z] = ("WGS 84 / UTM zone %dS" % _z, "+proj=utm +zone=%d +south +datum=WGS84 +units=m +no_defs" % _z)
for _z in range(28, 39):
    BUILTIN_CRS[25800 + _z] = ("ETRS89 / UTM zone %dN" % _z, "+proj=utm +zone=%d +ellps=GRS80 +towgs84=0,0,0,0,0,0,0 +units=m +no_defs" % _z)


def lookup_crs(code, cache):
    """'EPSG:31256' / '31256' -> {code, name, def} or raises ValueError."""
    m = re.match(r"^\s*(?:EPSG:?)?\s*(\d{4,6})\s*$", str(code), re.I)
    if not m:
        raise ValueError("enter an EPSG code, e.g. 32633")
    n = int(m.group(1))
    if n in BUILTIN_CRS:
        return {"code": "EPSG:%d" % n, "name": BUILTIN_CRS[n][0], "def": BUILTIN_CRS[n][1]}
    key = "EPSG:%d" % n
    if key in cache:
        return cache[key]
    name, proj = "EPSG:%d" % n, None
    for url in ("https://epsg.io/%d.proj4" % n, "https://spatialreference.org/ref/epsg/%d/proj4.txt" % n):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "AS4Field/" + AS4FV_VERSION})
            with urllib.request.urlopen(req, timeout=8) as r:
                txt = r.read().decode("utf-8", "replace").strip()
            if txt.startswith("+proj"):
                proj = txt
                break
        except Exception:
            continue
    if not proj:
        raise ValueError("EPSG:%d is not built in and could not be looked up (no internet?)" % n)
    try:
        req = urllib.request.Request("https://epsg.io/%d.json" % n, headers={"User-Agent": "AS4Field"})
        with urllib.request.urlopen(req, timeout=6) as r:
            name = json.loads(r.read().decode("utf-8")).get("name") or name
    except Exception:
        pass
    res = {"code": key, "name": name, "def": proj}
    cache[key] = res
    return res


# -------------------------------------------------------------------------
# Settings: everything from the last use is kept
# -------------------------------------------------------------------------
def _config_dir(name_win, name_unix):
    if sys.platform.startswith("win"):
        return os.path.join(os.environ.get("APPDATA") or os.path.expanduser("~"), name_win)
    if sys.platform == "darwin":
        return os.path.expanduser("~/Library/Application Support/" + name_win)
    return os.path.join(os.environ.get("XDG_CONFIG_HOME") or os.path.expanduser("~/.config"), name_unix)


def _apply_subs(L, ent):
    """Sub-layers switched off and colours chosen, as saved."""
    for sb in L["subs"]:
        if sb["name"] in ent.get("subs", {}):
            sb["on"] = ent["subs"][sb["name"]]
        c = (ent.get("colors") or {}).get(sb["name"])
        if c:
            sb["color0"], sb["color"] = sb.get("color"), c


def config_dir():
    """Settings folder. The program was called AS4FieldView before: its settings
    are copied over once (the old folder stays as it is)."""
    d = _config_dir("AS4Field", "as4field")
    if not os.path.exists(d):
        old = _config_dir("AS4FieldView", "as4fieldview")
        if os.path.isdir(old):
            try:
                shutil.copytree(old, d, ignore=shutil.ignore_patterns("instance.json"))
            except OSError:
                pass
    return d


def default_out_dir():
    docs = os.path.join(os.path.expanduser("~"), "Documents")
    return os.path.join(docs if os.path.isdir(docs) else os.path.expanduser("~"), "AS4Field")


BIG_LAYER = 15000       # background layers with more objects start switched off

DEFAULTS = {
    "source": "serial", "serial_port": "", "baud": 115200, "parity": "N", "bytesize": 8, "stopbits": 1, "gsi_ack": False,
    "tcp_host": "127.0.0.1", "tcp_port": 4444, "replay_path": "", "replay_interval": 1.0,
    "out_dir": "", "file_name": "AS4_{date}", "dataset": "",
    "code_blocks": "before", "output": "coords",
    "station_e": "", "station_n": "", "station_h": "", "station_hi": "", "stations": True,
    "crs": "", "crs_name": "", "crs_def": "", "crs_cache": {},
    "instrument_format": "gsi", "text_order": "PENZD",
    "master": "", "master_days": {},
    "map_on": False, "map_src": "osm", "map_url": "", "map_opacity": 0.85,
    "tile_sources": [],      # tile services added by hand: [{"name", "url"}]
    "sym_style": "cad", "cad_settings": "",
    "layers": [], "view": {}, "ui": {}, "theme": "auto",
    # layer names: field / template of its own ("" = as in the AS4CAD settings)
    "layer_names": {"field": "", "tpl": ""},
    # colours of lines and polygons chosen per layer, per survey file: {path: {layer: "#rrggbb"}}
    "layer_colors": {},
    # point symbols: per type the widest view (m) they are drawn in (0 = always) and a size factor
    "sym_zoom": {},
    # database / table joined by feature number
    "db": {"provider": "file", "path": "", "sheet": "", "encoding": "auto", "delimiter": "auto", "key": "",
           "base_id": "", "table_id": "", "view_id": "", "fields": "", "resolve_col": "", "host": "", "port": "",
           "dbname": "", "user": "", "sslmode": "prefer", "table": "", "tls_verify": "1", "gs_url": "", "as_text": "1"},
    # measuring from AS4Field (GSI Online): the next point, its ID from AS4Field, the station set here
    "next_pt": {"f": "", "c": "A", "s": "03", "n": 1, "w": 3}, "pc_ids": False, "target_h": 0.0, "rstation": {},
    "db_secret": "", "db_colors": {"col": "", "map": {}, "direct": False},
    # code typed in AS4Field for measurements that come without one
    "live_code": "",
    "rproto": "",            # command language the instrument answered last (gsi, geocom)
    "ask_target": True,      # while recording, read reflector height and prism / no prism from it every few seconds
    # known points of the excavation, find and sample numbers (all: used once in the excavation, feature, off),
    # tolerance of a station check in mm
    "fixed": [], "num_scope": "all", "check_tol": 10,
    # points that look wrong: height against the neighbours, step within a line (m, 0: off), limit of the excavation
    "warn_dh": 1.5, "warn_dl": 5.0, "limit": {}, "limit_buf": 1.0,
    # feature sheet (SQLite file, made with the first entry), its fields [name, kind], the additions to finds
    "sheet": "", "sheet_fields": SHEET_FIELDS, "find_fields": FIND_FIELDS,
    # points to stake out (note: when and how well it was done), and the grids some of them belong to
    "stake": [], "grids": {},
    # columns of the feature sheet and the database go into GeoPackage, Shapefiles and GeoJSON too (asked at each export, kept for the end of the day)
    "export_cols": True,
    # end of the day: what is done, where the backup goes
    "day_do": {"transfer": True, "report": True, "gpkg": False, "dxf": False, "shp": False, "backup": True}, "backup_dir": "",
    "print": {"paper": "A4", "land": True, "scale": 50, "title": ""},
    # while measuring: sounds, quick buttons and their shape types, the key that measures
    "sounds": True, "quick": True, "quick_types": "03 02 01 71", "meas_key": "",
    # the open project, the last ones, the values to go back to when it is closed, passwords per project
    "project": "", "projects": [], "base": {}, "db_secrets": {},
    # instruments saved under a name on this computer
    "instruments": {}, "instrument": "",
}
PRIVATE_KEYS = ("base", "db_secret", "db_secrets")            # never sent to the page
# changed by their own functions only, not by the page's settings
LOCKED_KEYS = ("layers", "sheet", "sheet_fields", "find_fields", "crs_cache", "master_days", "project", "projects", "instruments", "instrument", "rproto") + PRIVATE_KEYS


def load_settings(path):
    s = json.loads(json.dumps(DEFAULTS))
    try:
        with open(path, "r", encoding="utf-8") as fh:
            saved = json.load(fh)
        for k in DEFAULTS:
            if k in saved:
                s[k] = saved[k]
        for k in ("wms_url", "wms_layers"):         # from 0.1.x, moved into the data list on start
            if k in saved:
                s[k] = saved[k]
    except (OSError, ValueError):
        pass
    if not s["out_dir"]:
        s["out_dir"] = default_out_dir()
    return s


def save_settings(s, path):
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump({k: s[k] for k in DEFAULTS}, fh, indent=1)
        os.replace(tmp, path)
    except OSError:
        pass


def resolve_name(pattern):
    name = (pattern or "AS4_{date}").replace("{date}", datetime.date.today().isoformat())
    name = re.sub(r'[\\/:*?"<>|]+', "_", name).strip(" .")
    name = re.sub(r"\.(gsi|sdr|raw|rw5|txt|csv)$", "", name, flags=re.I)
    return name or "AS4"


def _has_module(name):
    # installed while AS4Field runs? forget what the import system has
    # cached about the folders, so the new package is found without a restart
    importlib.invalidate_caches()
    try:
        __import__(name)
        return True
    except ImportError:
        return False


def install_pyserial():
    """pip install pyserial for the very Python that runs AS4Field (with
    several Pythons on one computer, 'python -m pip' may mean another one)."""
    cmd = [sys.executable, "-m", "pip", "install", "pyserial"]
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=300)
    except Exception as exc:
        raise ValueError("pip could not be started: %s" % exc)
    if r.returncode != 0 and "ermission" in (r.stderr + r.stdout):
        r = subprocess.run(cmd[:4] + ["--user", "pyserial"], capture_output=True, text=True, timeout=300)
        try:
            import site
            site.addsitedir(site.getusersitepackages())
        except Exception:
            pass
    if not _has_module("serial"):
        tail = (r.stderr or r.stdout or "").strip().splitlines()[-3:]
        raise ValueError("pyserial could not be installed: %s" % " / ".join(tail))
    return "pyserial is installed"


# -------------------------------------------------------------------------
# The application: dataset, recording, background layers, events
# -------------------------------------------------------------------------
class App(object):
    def __init__(self, settings, settings_path):
        self.s = settings
        self.settings_path = settings_path
        self.lock = threading.RLock()
        self.listeners = []
        self.source = None
        self.state, self.state_msg = "off", "not recording"
        self.dataset = None
        self.layers = collections.OrderedDict()     # id -> layer
        self.log = collections.deque(maxlen=300)
        self.raw = collections.deque(maxlen=150)
        self.last = None                            # last measurement info
        self.dbt = None                             # the joined database table (DbTable)
        self.sheet = self.table = None              # the feature sheet; the joined table with the sheet's columns
        self.stake = self.staked = None             # the point being staked out; its last measurement
        self.known = {}                             # features, letters and numbers of the other days
        self.db_error = ""
        self._db_pw = None
        self._save_timer = None
        self._rproto = None                         # command language of the instrument (gsi, geocom, none)
        self._trid = 0                              # number of the last GeoCOM command, the answer carries it too
        self._rc_noted = False
        self._st_wait = False                       # a known point waits for a measurement released on the instrument
        self._project_text = ""                     # the project file as it was read or written last
        self.check = None                           # the last check of the station on a fixed point
        self._chk_n = 0                             # points in the file at the last good check, or when the station was set
        self._hr_own = False                        # the reflector height was typed here, the instrument does not have it yet
        self._ask_hr = self._ask_edm = True         # the instrument tells its reflector height, its EDM mode when asked
        self.target = {"src": "", "t": "", "edm": ""}     # the reflector height: from the instrument, typed, "" as last time; when; measured on a prism, tape, none
        self._edm_at = 0                            # when the EDM mode was heard of last
        self.active = time.time()                   # when somebody last measured or did something in the window
        self._st_ok = False                         # the station in use was set, or confirmed, for this survey file
        if self.s.get("map_src") == "wms":         # 0.1.x: the WMS was a map - now it is a data layer
            if self.s.get("wms_url"):
                self.s["layers"].append({"url": self.s["wms_url"], "kind": "wms", "on": False, "path": self.s["wms_url"],
                                         "names": [{"name": self.s.get("wms_layers", ""), "title": self.s.get("wms_layers") or "WMS"}]})
            self.s["map_src"], self.s["map_on"] = "osm", False
        for k in ("wms_url", "wms_layers"):
            self.s.pop(k, None)
        if self.s.get("map_src") == "xyz":          # up to 0.8.0: one own tile service -> the list
            if self.s.get("map_url"):
                self.s["tile_sources"] = list(self.s.get("tile_sources") or []) + [{"name": "Own tile service", "url": self.s["map_url"]}]
                self.s["map_src"] = "c%d" % (len(self.s["tile_sources"]) - 1)
            else:
                self.s["map_src"] = "osm"
        if self.s.get("map_src") in ("bmgrau", "wfmzk", "wlb"):     # 0.7.2 / 0.8.0 only
            self.s["map_src"] = "osm"
        if self.s["project"]:
            try:
                self.s.update(read_project(self.s["project"]))
                self._project_text = project_text(self.s, self.s["project"])
            except ValueError as exc:
                self.note("error", "%s - going on without a project" % exc)
                self.s.update(dict({k: DEFAULTS[k] for k in PROJECT_KEYS}, **self.s["base"]), project="")
        self._load_content()

    def _load_content(self):
        """The feature sheet, the survey file and the background data of the settings."""
        self.open_sheet()
        if self.s.get("dataset") and os.path.exists(self.s["dataset"]):
            try:
                self.open_dataset(self.s["dataset"], quiet=True)
            except Exception as exc:
                self.note("warn", "could not open %s: %s" % (self.s["dataset"], exc))
        for ent in list(self.s.get("layers", [])):
            try:
                if ent.get("url"):
                    self._load_web_entry(ent)
                else:
                    self._load_layer(ent["path"], ent, announce=False)
            except Exception as exc:
                self.note("warn", "could not load %s: %s" % (ent.get("path") or ent.get("url"), exc))
        # large data stay switched off at start, so that the window opens quickly; switched on by hand
        big = []
        for L in self.layers.values():
            n = len(L.get("f") or []) + len((L.get("plan") or {}).get("items", []))
            if L.get("on") and n > BIG_LAYER:
                L["on"] = False
                for ent in self.s.get("layers", []):
                    if ent.get("path") == L.get("path") and ent.get("part", 0) == L.get("part", 0):
                        ent["on"] = False
                big.append("%s (%d objects)" % (L["name"], n))
        if big:
            self.note("info", "switched off at start, as large: %s - switch on under Map & data" % ", ".join(big))

    # -- events ------------------------------------------------------------------
    def subscribe(self):
        q = queue.Queue(maxsize=2000)
        with self.lock:
            self.listeners.append(q)
        return q

    def unsubscribe(self, q):
        with self.lock:
            if q in self.listeners:
                self.listeners.remove(q)

    def publish(self, kind, data):
        with self.lock:
            for q in list(self.listeners):
                try:
                    q.put_nowait((kind, data))
                except queue.Full:
                    pass

    def note(self, level, text):
        e = {"t": time.strftime("%H:%M:%S"), "level": level, "text": text}
        self.log.appendleft(e)
        self.publish("log", e)
        if level == "error":
            print("[error] %s" % text)

    def save(self, later=False):
        if self._save_timer:
            self._save_timer.cancel()
            self._save_timer = None
        if later:
            self._save_timer = threading.Timer(1.0, self.save)
            self._save_timer.daemon = True
            self._save_timer.start()
            return
        with self.lock:
            ins = self.s["instruments"].get(self.s["instrument"])
            if ins is not None and self.s["source"] != "replay":
                ins.update({k: self.s[k] for k in INSTRUMENT_KEYS})
            save_settings(self.s, self.settings_path)
            if self.s["project"]:
                self._save_project()

    # -- projects ----------------------------------------------------------------------------
    def _save_project(self):
        """Writes the project file if something in it changed. If it was changed by somebody else
        meanwhile, theirs is kept beside it under another name, and said so."""
        path = self.s["project"]
        text = project_text(self.s, path)
        if text == self._project_text:
            return
        try:
            if os.path.exists(path):
                with open(path, "r", encoding="utf-8") as fh:
                    there = fh.read()
                if self._project_text and there != self._project_text and there != text:
                    other = "%s_other_%s%s" % (path[:-len(PROJECT_EXT)], time.strftime("%Y%m%d_%H%M%S"), PROJECT_EXT)
                    os.replace(path, other)
                    self.note("error", "The project was also changed elsewhere (open on two computers?). The other version is kept as %s" % os.path.basename(other))
            _write_atomic(path, text, "utf-8")
            self._project_text = text
        except OSError as exc:
            self.note("error", "the project file could not be written: %s" % exc)

    def _switch(self, path, values):
        """Leaves the open project (or the settings without one) and takes over other values."""
        with self.lock:
            if self.source is not None:
                raise ValueError("stop recording first")
        self.save()
        with self.lock:
            s = self.s
            if s["db_secret"] or s["project"] in s["db_secrets"]:
                s["db_secrets"][s["project"]] = s["db_secret"]
            if not s["project"]:
                s["base"] = json.loads(json.dumps({k: s[k] for k in PROJECT_KEYS}))
            if self.dataset:
                self.dataset.close()
            self.dataset = self.dbt = self.last = self.check = self._db_pw = self.stake = self.staked = None
            self.db_error, self._st_ok, self._project_text = "", False, ""
            self.layers.clear()
            s.update(values)
            s["project"], s["db_secret"] = path, s["db_secrets"].get(path, "")
            if path:
                s["projects"] = ([path] + [p for p in s["projects"] if p != path])[:10]
        self._load_content()
        self.load_db_file()
        self.save()
        self.publish("reload", {})

    def open_project(self, path):
        path = os.path.abspath(path)
        if path == self.s["project"]:
            return
        self._switch(path, read_project(path))
        self.note("info", "project %s opened" % os.path.basename(path)[:-len(PROJECT_EXT)])

    def new_project(self, folder, name, empty=False):
        """NAME.as4project in the folder, with the present settings or empty ones. New survey
        files go into this folder."""
        name = re.sub(r'[\\/:*?"<>|]+', "_", str(name or "")).strip(" .")
        if not name or not str(folder or "").strip():
            raise ValueError("a project needs a name and a folder")
        folder = self.full_folder(folder)
        path = os.path.join(folder, name + PROJECT_EXT)
        if os.path.exists(path):
            raise ValueError("%s exists already - open it instead" % os.path.basename(path))
        os.makedirs(folder, exist_ok=True)
        src = DEFAULTS if empty else self.s
        values = json.loads(json.dumps({k: src[k] for k in PROJECT_KEYS}))
        values["out_dir"] = folder
        if self.s["project"]:                         # every project has its own feature sheet
            values["sheet"] = ""
        elif not empty and self.sheet and os.path.exists(self.sheet.path):      # what was written without a project goes along
            values["sheet"] = self.sheet.path
        self._switch(path, values)
        self.note("info", "project %s created in %s" % (name, folder))

    def close_project(self):
        if self.s["project"]:
            self._switch("", dict({k: DEFAULTS[k] for k in PROJECT_KEYS}, **self.s["base"]))

    # -- instruments saved on this computer ----------------------------------------------------
    def use_instrument(self, name):
        if name and name not in self.s["instruments"]:
            raise ValueError("no instrument %s" % name)
        self.save()                                  # the one in use keeps its last settings
        with self.lock:
            if self.source is not None:
                raise ValueError("stop recording first")
            self.s["instrument"] = name
        self.update_settings({k: v for k, v in self.s["instruments"].get(name, {}).items()})
        self.s["rproto"] = self.s["instruments"].get(name, {}).get("rproto", "")
        self.save()
        self.publish("dataset", self.snapshot())

    def save_instrument(self, name):
        name = str(name or "").strip()[:60]
        if not name:
            raise ValueError("the instrument needs a name")
        with self.lock:
            self.s["instruments"][name] = {k: self.s[k] for k in INSTRUMENT_KEYS}
            self.s["instrument"] = name
        self.save()
        self.publish("dataset", self.snapshot())

    def instrument_file(self, path, write):
        """The instrument in use into a file, or one from a file into the list, for another computer."""
        if write:
            name = self.s["instrument"]
            if name not in self.s["instruments"]:
                raise ValueError("save the instrument under a name first")
            self.save()
            _write_atomic(path, json.dumps({"as4field_instrument": 1, "name": name, "settings": self.s["instruments"][name]}, indent=1, ensure_ascii=False), "utf-8")
            return name
        try:
            with open(path, "r", encoding="utf-8") as fh:
                d = json.load(fh)
            name, new = str(d["name"]).strip()[:60], {k: v for k, v in d["settings"].items() if k in INSTRUMENT_KEYS and isinstance(v, (str, int, float))}
        except (OSError, ValueError, KeyError, TypeError, AttributeError):
            name = ""
        if not name:
            raise ValueError("%s is not an instrument saved by AS4Field" % os.path.basename(path))
        if self.source is not None:
            raise ValueError("stop recording first")
        self.save()                                  # the one in use keeps its last settings
        with self.lock:
            self.s["instrument"] = ""
            self.s["instruments"][name] = dict({k: DEFAULTS[k] for k in INSTRUMENT_KEYS}, **new)
        self.use_instrument(name)
        return name

    def remove_instrument(self, name):
        with self.lock:
            self.s["instruments"].pop(name, None)
            if self.s["instrument"] == name:
                self.s["instrument"] = ""
        self.save()
        self.publish("dataset", self.snapshot())

    # -- numbers of finds and samples ---------------------------------------------------------
    def other_lists(self, d):
        """The point lists of the other days as (name, rows): in the folder of the open project and the
        master file, without the survey file d and its block there."""
        files = []
        if self.s["project"] and os.path.isdir(self.s["out_dir"]):
            files = sorted(os.path.join(self.s["out_dir"], f) for f in os.listdir(self.s["out_dir"]) if f.lower().endswith("_as4.csv"))
        m = self.s.get("master")
        for p in files + ([m] if m and m not in files else []):
            if d and os.path.abspath(p) in (d.csv_path, d.path):
                continue
            try:
                rows = read_as4_csv(p)
            except (OSError, ValueError):
                continue
            rec = self.s["master_days"].get(d.path) if d and p == m else None
            if rec:
                del rows[rec["start"]:rec["start"] + rec["count"]]
            yield re.sub(r"(_as4)?\.csv$", "", os.path.basename(p), flags=re.I), rows

    def other_numbers(self, d):
        """What the other days have used: find and sample numbers {key: (pid, x, y, file)} (returned);
        the features and the letters of their lines go into self.known."""
        scope, out, feats, letters = self.s["num_scope"], {}, set(), collections.defaultdict(set)
        for name, rows in self.other_lists(d):
            for r in rows:
                q = parse_as4(r[0])
                if q:
                    feats.add(int(q["feature"]))
                    if q["category"] in ("line", "polygon"):
                        letters[q["feature"], q["shape"]].add(q["letter"])
                    if q["shape"] in NUMBERED and scope != "off":
                        out.setdefault(_number_key(scope, q), (r[0], _fnum(r[1]), _fnum(r[2]), name))
        self.known = {"feats": feats, "letters": letters}
        return out

    def next_point(self, np_):
        """The next point with the running number that is free: finds and samples by their numbers in
        the excavation, everything else goes on after the last one of the same name in this file.
        new "feature": the next free feature number; "line": the next free letter."""
        new = (np_ or {}).get("new")
        if new:
            np_ = self.free_name(new)
        np_ = dict(self.s["next_pt"], **{k: v for k, v in (np_ or {}).items() if k in ("f", "c", "s")})
        d, f, s = self.dataset, str(np_["f"]).strip(), np_["s"]
        feat = str(int(f)).rjust(4, "0") if f.isdigit() else ""
        scope, last, infos = self.s["num_scope"], 0, [x["id"] for x in d.plan["info"] if x["id"]] if d and d.plan else []
        if s in NUMBERED and scope != "off":
            same = [q["seq"] for q in infos if q["shape"] == s and (scope == "all" or q["feature"] == feat)]
            same += [k[1] for k in d.others if k[0] == s and (scope == "all" or k[2] == feat)] if d else []
            last = max(same or [0])
        else:
            for q in infos:
                if (q["feature"], q["letter"], q["shape"]) == (feat, np_["c"], s):
                    last = q["seq"]
        np_["n"] = last + 1
        np_["w"] = max(int(np_.get("w") or 3), len(str(np_["n"])))
        self.s["next_pt"] = np_
        self.save(later=True)
        self.publish("nextpt", np_)
        return np_

    def public(self):
        return {k: v for k, v in self.s.items() if k not in PRIVATE_KEYS}

    def free_name(self, new):
        """The next free feature number, or the next free letter for a line of the feature."""
        np_, ids = self.s["next_pt"], [x["id"] for x in self.dataset.plan["info"] if x["id"]] if self.dataset and self.dataset.plan else []
        if new == "feature":
            used = sorted({int(q["feature"]) for q in ids} | self.known.get("feats", set()) | set(self.table.by if self.table else ()))
            while len(used) > 1 and used[-1] - used[-2] > 500:            # a number far beyond the others is no running number
                used.pop()
            return {"f": str(used[-1] + 1 if used else 1), "c": "A"}
        feat = str(np_["f"]).strip().lstrip("0").rjust(4, "0")
        used = {q["letter"] for q in ids if q["feature"] == feat and q["shape"] == np_["s"]} | self.known.get("letters", {}).get((feat, np_["s"]), set())
        free = [c for c in "ABCDEFGHIJKLMNOPQRSTUVWXYZ" if c > max(used or ["@"])] or [c for c in "ABCDEFGHIJKLMNOPQRSTUVWXYZ" if c not in used]
        if not free:
            raise ValueError("all letters of feature %s are used for this shape type" % np_["f"])
        return {"c": free[0]}

    # -- feature sheet, additions to finds ---------------------------------------------------------
    def sheet_path(self):
        """NAME_features.sqlite beside the project; without a project AS4_features.sqlite in the folder of the survey file."""
        p, d = self.s["project"], self.dataset
        if p:
            return self.s["sheet"] or p[:-len(PROJECT_EXT)] + "_features.sqlite"
        return os.path.join(d.folder if d else self.s["out_dir"], "AS4_features.sqlite")

    def follow_sheet(self):
        """Another survey file without a project: the feature sheet of its folder."""
        if self.sheet is None or self.sheet.path != self.sheet_path():
            self.open_sheet()
            self.publish("db", {})

    def open_sheet(self):
        try:
            self.sheet = Sheet(self.sheet_path())
        except ValueError as e:
            self.sheet = None
            self.note("error", str(e))
        self.join()

    def join(self):
        """The joined table with the columns of the feature sheet: what layer names, colours and the
        information in the plan use. A cell that the table has filled wins."""
        t, f = self.dbt, self.sheet.data["features"] if self.sheet else {}
        cols = [n for n, _ in self.s["sheet_fields"]] + [c for c in (self.sheet.cols["features"] if self.sheet else []) if c not in {n for n, _ in self.s["sheet_fields"]}]
        if t is None:
            self.table = DbTable(["Feature"] + cols, [[str(n)] + [e.get(c, "") for c in cols] for n, e in sorted(f.items())], "", "Feature")
            return
        more = [c for c in cols if c not in t.headers]
        k = t.headers.index(t.key) if t.key in t.headers else -1
        rows, done = [], set()
        for r in t.rows:
            n = db_key_number(r[k]) if k >= 0 else None
            e = f.get(n, {})
            done.add(n)
            rows.append([v or e.get(h, "") for h, v in zip(t.headers, r)] + [e.get(c, "") for c in more])
        for n in sorted(set(f) - done):
            rows.append([str(n) if i == k else f[n].get(h, "") for i, h in enumerate(t.headers)] + [f[n].get(c, "") for c in more])
        self.table = DbTable(t.headers + more, rows, t.info, t.key)

    def sheet_state(self):
        used = collections.Counter(c for e in self.sheet.data["finds"].values() for c in e) if self.sheet else {}
        return {"fields": self.s["sheet_fields"], "find_fields": self.s["find_fields"], "find_used": used,
                "features": {str(n): e for n, e in self.sheet.data["features"].items()} if self.sheet else {}, "path": self.sheet.path if self.sheet else ""}

    def _sheet_change(self, table, fn):
        with self.lock:
            self.follow_sheet()
            if self.sheet is None:
                raise ValueError("the feature sheet cannot be read - see Messages")
            self.sheet.change(table, [n for n, _ in self.s["sheet_fields"]] if table == "features" else self.s["find_fields"], fn)
            if self.s["project"]:
                self.s["sheet"] = self.sheet.path
            self.join()
        self.save(later=True)
        self.publish("db", {})

    def sheet_save(self, n, values):
        n, fields = int(n), self.s["sheet_fields"]
        names = {f for f, _ in fields}
        values = {k: str(v or "").strip() for k, v in (values or {}).items() if k in names}
        self._sheet_change("features", lambda e: relate(e, n, values, fields))
        way = contradiction(self.sheet.data["features"], n, fields)
        return "Contradiction: " + " later than ".join(str(x) for x in way) if way else ""

    def sheet_fields(self, fields, finds):
        """Other fields: [{name, kind, old}] - old: the name before, so that its entries move along."""
        new = [[str(f.get("name") or "").strip(), f.get("kind") if f.get("kind") in FIELD_KINDS else "text"] for f in fields or []]
        fnew = [str(f.get("name") or "").strip() for f in finds or []]
        check_fields([n for n, _ in new])
        check_fields(fnew)

        def move(spec, names):
            ren = {f["old"]: n for f, n in zip(spec, names) if f.get("old")}

            def fn(entries):
                for k, e in entries.items():
                    entries[k] = {ren[c]: v for c, v in e.items() if c in ren}
            return fn
        if self.sheet and os.path.exists(self.sheet.path):
            a, b = move(fields or [], [n for n, _ in new]), move(finds or [], fnew)
            self.s["sheet_fields"], self.s["find_fields"] = new, fnew
            self._sheet_change("features", a)
            self._sheet_change("finds", b)
        else:
            self.s["sheet_fields"], self.s["find_fields"] = new, fnew
            self.join()
            self.save()
            self.publish("db", {})
        self.publish("dataset", self.snapshot())

    def finds(self):
        """The finds and samples of all days, with what was added to them."""
        d, seen, out = self.dataset, set(), []
        add = self.sheet.data["finds"] if self.sheet else {}
        for name, rows in ([(d.name, [r["row"] for r in d.rows])] if d else []) + list(self.other_lists(d)):
            day = re.search(r"(20\d\d)[-_]?(\d\d)[-_]?(\d\d)", name)
            for i, r in enumerate(rows):
                q = parse_as4(r[0])
                if not q or q["shape"] not in NUMBERED or (r[0], r[1], r[2]) in seen:
                    continue
                seen.add((r[0], r[1], r[2]))
                out.append({"id": r[0], "kind": NUMBERED[q["shape"]], "n": q["seq"], "f": int(q["feature"]), "mat": q["detail"], "e": r[1], "nn": r[2], "h": r[3],
                            "code": norm_code(r[4]), "file": name, "day": "-".join(day.groups()) if day else "", "row": i if d and name == d.name else None, "add": add.get(r[0], {})})
        return sorted(out, key=lambda x: (x["kind"], x["n"], x["f"]))

    def find_save(self, pid, values):
        names = set(self.s["find_fields"])
        values = {k: str(v or "").strip() for k, v in (values or {}).items() if k in names}
        self._sheet_change("finds", lambda e: e.update({pid: dict(e.get(pid, {}), **values)}))

    def feature_columns(self, short):
        """The columns of the features for an export: of the feature sheet and the database, without the empty ones and
        those hidden in the table Features. short: Shapefiles. -> ([name], {feature: {name: text}})"""
        t, hidden = self.table, set((self.s["ui"].get("dbcols") or {}).get("hidden") or [])
        used = {c for r in t.by.values() for c, v in zip(t.headers, r) if v} if t else ()
        cols = [c for c in t.headers if c != t.key and c in used and c not in hidden] if t else []
        names, data, other = extra_columns(cols, {n: dict(zip(t.headers, r)) for n, r in t.by.items()} if t else {}, short)
        if other:
            self.note("info", "column names in the export: " + ", ".join("%s → %s" % x for x in other.items()))
        if short and any(len(v.encode("utf-8")) > 254 for e in data.values() for v in e.values()):
            self.note("warn", "Shapefiles hold at most 254 characters per field: longer texts are cut. The GeoPackage has them whole.")
        return names, data

    def write_table(self, what):
        """The feature sheet or the list of finds and samples as a table for a spreadsheet."""
        if what == "features":
            cols = ["Feature"] + [n for n, _ in self.s["sheet_fields"]]
            rows = [[n] + [e.get(c, "") for c in cols[1:]] for n, e in sorted(self.sheet.data["features"].items())] if self.sheet else []
        else:
            cols = ["Kind", "No", "Feature", "Point_ID", "Letter means", "E", "N", "H", "Code", "Date", "File"] + self.s["find_fields"]
            rows = [[x["kind"], x["n"], x["f"], x["id"], x["mat"], x["e"], x["nn"], x["h"], x["code"], x["day"], x["file"]] + [x["add"].get(c, "") for c in self.s["find_fields"]]
                    for x in self.finds()]
        if not rows:
            raise ValueError("nothing to save yet")
        p = self.s["project"]
        path = (p[:-len(PROJECT_EXT)] if p else os.path.join(self.dataset.folder if self.dataset else self.s["out_dir"], "AS4")) + "_%s.csv" % what
        text = io.StringIO()
        csv.writer(text, delimiter=";", lineterminator="\r\n").writerows([cols] + rows)
        _write_atomic(path, text.getvalue(), "utf-8-sig")
        return path

    # -- end of the day --------------------------------------------------------------------------
    def day_state(self):
        d = self.dataset
        if not d:
            raise ValueError("no survey file open")
        res = {"checks": day_checks(d, self.s), "n": len(d.rows), "backup": None}
        if self.s["project"]:
            root = os.path.dirname(self.s["project"])
            files, size, left, lsize = backup_files(root, self.s["backup_dir"])
            used = [e["path"] for e in self.s["layers"] if e.get("path") and not e.get("url")] + [self.s["cad_settings"], self.s["master"], (self.s["db"] or {}).get("path")]
            res["backup"] = {"n": len(files), "size": size, "left": left, "lsize": lsize,
                             "outside": sorted({os.path.basename(p) for p in used if p and not _into_project(p, root).startswith("./")})}
        return res

    def day_end(self):
        """Does what is chosen for the end of the day -> [[done, text]]"""
        do, out = self.s["day_do"], []
        if not self.dataset or not self.dataset.rows:
            raise ValueError("no measurements in the survey file")

        def step(fn):
            try:
                out.append([True, fn()])
            except (ValueError, OSError) as e:
                out.append([False, str(e)])
        if do.get("transfer") and self.s["master"] and (self.master_status() or {}).get("state") != "self":
            step(lambda: "Master file: " + self.transfer())
        for f in ("gpkg", "dxf", "shp"):
            if do.get(f):
                step(lambda: "Saved: " + os.path.basename(self.export(f)))
        if do.get("report"):
            step(lambda: "Report: " + os.path.basename(self.write_report()))
        if do.get("backup") and self.s["project"]:
            step(self.backup)
        for ok, t in out:
            self.note("info" if ok else "error", t)
        return out

    def backup(self):
        if not self.s["project"]:
            raise ValueError("Backup: only for a project (button with the folder at the top)")
        if not self.s["backup_dir"]:
            raise ValueError("Backup: choose a place for it first")
        if not os.path.isabs(self.s["backup_dir"]):
            raise ValueError("Backup: the place needs its whole path (Browse)")
        self.save()
        path, n, size, left = write_backup(os.path.dirname(self.s["project"]), self.s["backup_dir"], os.path.basename(self.s["project"])[:-len(PROJECT_EXT)])
        return "Backup: %s, %d files, %.1f MB, read again and complete%s" % (os.path.basename(path), n, size / 1e6, "; %d photo%s or video%s of the folder left out" % (left, *["" if left == 1 else "s"] * 2) if left else "")

    def write_report(self):
        d = self.dataset
        ids = [x["id"] for x in d.plan["info"] if x["id"]]
        feats = sorted({int(q["feature"]) for q in ids})
        kinds = collections.Counter(q["shape_name"] for q in ids)
        L = [("Survey file", os.path.basename(d.path)), ("Written", time.strftime("%Y-%m-%d %H:%M")),
             ("Measurements", "%d: %s" % (len(d.rows), ", ".join("%d %s" % (n, k) for k, n in kinds.most_common()))), ("Features", "%d: %s" % (len(feats), ", ".join(map(str, feats))))]
        if self.s["project"]:
            L.insert(0, ("Project", os.path.basename(self.s["project"])[:-len(PROJECT_EXT)]))
        if self.known.get("feats"):
            new = [f for f in feats if f not in self.known["feats"]]
            L.append(("  new today", "%d: %s" % (len(new), ", ".join(map(str, new)))))
        for s, k in NUMBERED.items():
            x = sorted({(q["seq"], int(q["feature"])) for q in ids if q["shape"] == s})
            if x:
                L.append((k.capitalize() + "s", "%d: %s" % (len(x), ", ".join("no. %d (%d)" % p for p in x))))
        out = ["AS4Field - report of the day", ""] + ["%-14s%s" % p for p in L]
        log = os.path.splitext(d.path)[0] + "_stations.csv"
        if os.path.exists(log):
            out += ["", "Stations, checks, staking out (E, N, H; differences in mm, known minus measured)"]
            for r in csv.DictReader(read_text_lines(log)):
                out.append("  %s  %-12s %-8s %-10s %s %s %s  dE %s dN %s dH %s  %s" % (r["time"], r["kind"], r["station"], r["point"], r["E"], r["N"], r["H"], r["dE_mm"] or "-", r["dN_mm"] or "-", r["dH_mm"] or "-", r["remark"]))
        checks = day_checks(d, self.s)
        out += ["", "To look at" if checks else "Nothing to look at was found"]
        for c in checks:
            names = [d.rows[i]["row"][0] for i in c["rows"]]
            out.append("  %s: %d (%s%s)" % (c["what"], len(names), ", ".join(names[:12]), ", ..." if len(names) > 12 else ""))
        path = os.path.splitext(d.path)[0] + "_report.txt"
        _write_atomic(path, "\n".join(out) + "\n", "utf-8")
        return path

    def restore(self, path, folder):
        with self.lock:
            if self.source is not None:
                raise ValueError("stop recording first")
        self.open_project(unpack_backup(path, self.full_folder(folder)))

    # -- staking out -----------------------------------------------------------------------------
    def stake_aim(self, name):
        """Takes a point of the list as the target, or ends it (no name). While there is a target,
        nothing that is measured goes into the survey file."""
        with self.lock:
            if not name:
                self.stake = self.staked = None
                if self._st_wait == "stake":
                    self._st_wait = False
                return None
            if (self.s.get("rstation") or {}).get("E") is None or self.s["rstation"].get("use") is False:
                raise ValueError("set a station in AS4Field first (Station tab)")
            if self._st_wait and self._st_wait != "stake":
                raise ValueError("another point is still being measured")
            t = [p for p in self.s["stake"] if p["name"] == name]
            if not t:
                raise ValueError("%s is not in the list" % name)
            self.stake, self.staked, self._st_wait = t[0], None, "stake"
            return self.stake_info()

    def stake_info(self):
        """Target, where the circle has to read, and how far the last measurement is from it, as seen from the instrument."""
        st, t = self.s.get("rstation") or {}, self.stake
        if not t or st.get("E") is None:
            return None
        de, dn = t["E"] - st["E"], t["N"] - st["N"]
        hd = math.hypot(de, dn)
        r = {"name": t["name"], "E": t["E"], "N": t["N"], "H": t["H"], "hd": hd, "hz": (math.atan2(de, dn) - st["ori"]) % (2 * math.pi)}
        if self.staked and hd:
            e, n, h = self.staked
            ue, un, me, mn = de / hd, dn / hd, e - t["E"], n - t["N"]
            r.update(m=[e, n, h], back=me * ue + mn * un, right=me * un - mn * ue, dl=math.hypot(me, mn), up=None if t["H"] is None else t["H"] - h)
        return r

    def stake_measure(self):
        """Measures while staking out; the point is only compared, not recorded."""
        if not self.stake:
            raise ValueError("choose a point to stake out first")
        try:
            p = self.ask_polar()
        except NoRemote:
            return {"wait": True}
        self.staked = polar_point(self.s["rstation"], *p, hr=float(self.s.get("target_h") or 0.0))
        return self.stake_info()

    def stake_done(self):
        """The point is marked: noted in the list and in the station log -> the next one to do."""
        r = self.stake_info()
        if not r or "m" not in r:
            raise ValueError("measure the point first")
        e, n, h = r["m"]
        self.log_station([{"kind": "stake-out", "station": self.s["rstation"].get("name"), "point": r["name"], "E": e, "N": n, "H": h, "dE_mm": (r["E"] - e) * 1000,
                           "dN_mm": (r["N"] - n) * 1000, "dH_mm": None if r["up"] is None else r["up"] * 1000, "dL_mm": r["dl"] * 1000,
                           "reflector_height": float(self.s.get("target_h") or 0.0)}])
        for p in self.s["stake"]:
            if p["name"] == r["name"]:
                p["note"] = "%s, %d mm off" % (time.strftime("%Y-%m-%d %H:%M"), round(r["dl"] * 1000))
        self.save(later=True)
        left = [p["name"] for p in self.s["stake"] if not p["note"]]
        return {"stake": self.s["stake"], "next": left[0] if left else ""}

    # -- state ---------------------------------------------------------------------------
    def snapshot(self):
        with self.lock:
            d = self.dataset
            return {
                "version": AS4FV_VERSION, "settings": self.public(), "state": self.state, "state_msg": self.state_msg,
                "running": self.source is not None,
                "dataset": {"path": d.path, "csv": d.csv_path, "name": d.name, "kind": d.kind, "folder": d.folder,
                            "fmt_label": FORMAT_LABEL.get(d.fmt, d.fmt), "v": d.version, "n": len(d.rows),
                            "undo": len(d.history), "master": self.master_status()} if d else None,
                "style": self.style(),
                "log": list(self.log)[:120], "raw": list(self.raw)[:80], "last": self.last,
                "layers": self.layer_list(), "remote": isinstance(self.source, SerialSource),
                "target": self.target_state(),
                "old_station": bool(self.old_station()), "check": self.check, "stake": self.stake_info(), "lines": [k for k, v in CATEGORY.items() if v in ("line", "polygon")], "shapes": SHAPE_NAMES, "pyserial": _has_module("serial"), "platform": sys.platform, "python": sys.executable, "settings_path": self.settings_path,
            }

    def plan(self):
        with self.lock:
            d = self.dataset
            if not d:
                return {"v": 0, "rows": [], "items": [], "info": [], "bounds": None}
            p = d.plan
            return {"v": d.version, "name": d.name, "kind": d.kind, "rows": [r["row"] for r in d.rows],
                    "src": [r.get("source", "") for r in d.rows], "editable": d.fmt != "idx", "can_add": d.fmt in ("gsi", "list", "text"),
                    "manual": [i for i, r in enumerate(d.rows) if r.get("manual")],
                    "items": p["items"], "info": p["info"], "bounds": p["bounds"], "counts": p["counts"],
                    "elev": {f: [round(e[0], 3), round(e[1], 3)] for f, e in (p.get("elev") or {}).items() if e},
                    "notes": d.notes[-50:], "undo": len(d.history)}

    def _set_state(self, state, msg):
        if state == "warn":
            self.note("warn", msg)
            return
        with self.lock:
            if self.source is None and state not in ("stopped", "finished", "error"):
                return
            self.state, self.state_msg = state, msg
        self.publish("status", {"state": state, "msg": msg})
        self.note("error" if state == "error" else "info", msg)

    # -- settings -------------------------------------------------------------------------
    def update_settings(self, new):
        with self.lock:
            for k, v in new.items():
                if k not in DEFAULTS or k in LOCKED_KEYS:
                    continue
                dv = DEFAULTS[k]
                if isinstance(dv, list) and k == "tile_sources":
                    if not isinstance(v, list):
                        continue
                    v = [{"name": str(t.get("name") or "Own tile service")[:60], "url": str(t.get("url") or "")}
                         for t in v if isinstance(t, dict) and re.match(r"^https?://", str(t.get("url") or ""))]
                elif k in ("fixed", "stake"):
                    v = clean_fixed(v)
                    if k == "stake" and self.stake:              # the target may have moved with its grid, or be gone
                        t = [p for p in v if p["name"] == self.stake["name"]]
                        if not t or any(t[0][c] != self.stake[c] for c in "ENH"):
                            self.staked = None
                        self.stake = t[0] if t else None
                        self._st_wait = self._st_wait if t or self._st_wait != "stake" else False
                elif k == "grids":
                    v = clean_grids(v)
                elif k == "limit":
                    v = clean_limit(v)
                elif isinstance(dv, dict):
                    if not isinstance(v, dict):
                        continue
                    if k in ("layer_names", "db", "next_pt", "day_do", "print"):
                        v = dict(self.s.get(k) or dv, **{a: b for a, b in v.items() if a in dv})
                    elif k == "rstation":      # from the page only: switch the station off / on, or forget it
                        v = dict(self.s.get(k) or {}, use=bool(v.get("use"))) if v and self.s.get(k) else {}
                elif isinstance(dv, bool):
                    v = bool(v)
                elif isinstance(dv, int):
                    try:
                        v = int(v)
                    except (TypeError, ValueError):
                        continue
                elif isinstance(dv, float):
                    try:
                        v = float(v)
                    except (TypeError, ValueError):
                        continue
                self.s[k] = v
            conv_keys = {"code_blocks", "output", "station_e", "station_n", "station_h", "station_hi", "stations", "text_order"}
            if self.dataset and conv_keys & set(new) and self.dataset.kind != "list":
                self.dataset.opts = self.s
                self.dataset.rebuild()
                self.publish("plan", {"v": self.dataset.version})
        self.save(later=True)
        if "target_h" in new:
            self._hr_own = True
            self.tell_target(src="typed")
            threading.Thread(target=self.push_height, daemon=True).start()
        if "num_scope" in new:
            self.renumber()

    # -- dataset ----------------------------------------------------------------------------
    def open_dataset(self, path, quiet=False):
        with self.lock:
            if self.source is not None:
                raise ValueError("stop recording first")
            if self.dataset:
                self.dataset.close()
            if self.dataset and os.path.abspath(path) != os.path.abspath(self.dataset.path):
                self._st_ok = False
            ds = Dataset(path, self.s)
            ds.others = self.other_numbers(ds)
            ds.load()
            self.dataset, self._chk_n = ds, len(ds.rows)
            self.s["dataset"] = ds.path
            self.last = None
            self.follow_sheet()
        self.save()
        if not quiet:
            self.note("info", "opened %s (%d points)" % (ds.path, len(ds.rows)))
            self.publish("dataset", self.snapshot())

    def close_dataset(self):
        """No survey file is open any more; the file itself stays as it is."""
        with self.lock:
            if self.source is not None:
                raise ValueError("stop recording first")
            if self.dataset:
                self.dataset.close()
            self.dataset = self.last = self.check = None
            self.s["dataset"], self._st_ok = "", False      # a station is asked for again with the next file
            self.follow_sheet()
        self.save()
        self.publish("dataset", self.snapshot())

    def full_folder(self, p):
        """A folder as typed: a mere name lies in the folder of the survey files."""
        return os.path.abspath(os.path.join(self.s["out_dir"], os.path.expanduser(str(p or "").strip())))

    def new_dataset(self, folder, pattern):
        """NAME.gsi (or .sdr, .raw, .rw5, .txt for the instrument's format) in
        the folder - an existing one is continued."""
        folder = self.full_folder(folder)
        if pattern:
            self.s["file_name"] = pattern
        self.s["out_dir"] = folder
        name = resolve_name(self.s["file_name"])
        os.makedirs(folder, exist_ok=True)
        path = os.path.join(folder, name + RAW_EXT.get(self.s.get("instrument_format", "gsi"), ".gsi"))
        if not os.path.exists(path):
            open(path, "a").close()
        self.open_dataset(path)

    # -- recording ----------------------------------------------------------------------------
    def old_station(self):
        """The station still in use from before this start or for another survey file, or None."""
        st = self.s.get("rstation") or {}
        return st if st.get("E") is not None and st.get("use") is not False and not self._st_ok else None

    def start(self):
        with self.lock:
            if self.source is not None:
                return
            if self.old_station() and self.s["source"] != "replay":
                raise ValueError("station %s is from %s - keep it or forget it first" % (self.s["rstation"].get("name"), self.s["rstation"].get("time")))
            self._rc_noted = self._no87 = False
            self._st_wait = "stake" if self.stake else False
            self._ask_hr = self._ask_edm = True
            self.target = {"src": "typed" if self._hr_own else "", "t": "", "edm": ""}
            self._angles_only = self._zero = 0
            if getattr(self, "_finder", None) and self._finder.is_alive():
                raise ValueError("still looking for the instrument - wait or stop the search")
            s = self.s
            fmt = s.get("instrument_format", "gsi")
            d = self.dataset
            if d is not None and d.fmt == "list":
                raise ValueError("a point list cannot take measurements - start a new survey file (New)")
            if d is not None and d.fmt != fmt and (d.raw and any(l.strip() for l in d.raw)):
                raise ValueError("the open survey file is %s, the instrument sends %s - start a new survey file (New)"
                                 % (FORMAT_LABEL.get(d.fmt, d.fmt), FORMAT_LABEL.get(fmt, fmt)))
            if d is not None and d.fmt != fmt:
                d.fmt = fmt
            if s["source"] == "serial" and not s["serial_port"]:
                raise ValueError("choose the port of the instrument (Bluetooth or cable)")
            if s["source"] == "replay" and not os.path.isfile(s["replay_path"]):
                raise ValueError("choose a file to replay")
        if self.dataset is None:
            self.new_dataset(s["out_dir"], s["file_name"])
        with self.lock:
            if s["source"] == "serial":
                src = SerialSource(self.on_line, self._set_state, s["serial_port"], s["baud"], s["parity"],
                                   s["bytesize"], s["stopbits"], bool(s.get("gsi_ack")), on_talk=self._talk)
            elif s["source"] == "tcp":
                src = TcpSource(self.on_line, self._set_state, s["tcp_host"], s["tcp_port"])
            else:
                src = ReplaySource(self.on_line, self._set_state, s["replay_path"], s["replay_interval"])
            self.source, self._rproto = src, None
            self.state, self.state_msg = "connecting", "starting"
        self.note("info", "recording into %s" % self.dataset.path)
        src.start()
        if isinstance(src, SerialSource):
            threading.Thread(target=self.watch, args=(src,), daemon=True).start()
        self.publish("dataset", self.snapshot())

    def stop(self):
        with self.lock:
            src = self.source
            self.source = None
        if src:
            src.stop()
            src.join(timeout=3)
        with self.lock:
            if self.dataset:
                self.dataset.close()
            self.state, self.state_msg, self.stake, self.staked = "off", "not recording", None, None
        self.publish("dataset", self.snapshot())

    def on_line(self, line, own=False):
        with self.lock:
            if self.source is None or self.dataset is None:
                return
            self.active = time.time()
            hint = ""
            if not isinstance(self.source, ReplaySource):
                if not own:
                    self.line_target(line)
                    if self._st_wait and self.take_known_point(line):
                        return
                hr = float(self.s.get("target_h") or 0.0)
                if hr and self.target["edm"] == "none" and time.time() - self._edm_at < 15:
                    hint = "measured without prism, but with reflector height %.3f - right?" % hr
            if not own:
                try:
                    line = self.with_pc_id(line)
                except ValueError as e:              # the measurement itself must never be lost
                    self.note("error", "The point kept the ID of the instrument: %s" % e)
                line = self.with_rstation(line)
                if line is None:
                    return
            n0 = len(self.dataset.rows)
            before = [r["row"] for r in self.dataset.rows]
            line = self.with_live_code(line)
            new = self.dataset.append_raw(line)
            changed = [r["row"] for r in self.dataset.rows][:len(before)] != before
            t = time.strftime("%H:%M:%S")
            self.raw.appendleft({"t": t, "line": line})
            info = None
            if new:
                i = len(self.dataset.rows) - 1
                row = self.dataset.rows[i]["row"]
                inf = self.dataset.plan["info"][i]
                if hint:
                    inf["notes"].append(hint)
                inf["notes"] += odd_points(self.dataset.rows, self.dataset.plan["info"], self.s, only=i).get(i, [])
                info = {"row": i, "pid": row[0], "x": row[1], "y": row[2], "z": row[3], "code": row[4],
                        "time": t, "kind": inf["kind"], "next": inf["next"], "notes": inf["notes"],
                        "id": inf["id"], "geom": inf.get("geom", "")}
                self.last = info
            v = self.dataset.version
        self.publish("raw", {"t": t, "line": line})
        if not new:
            self._check_angles_only(line)
            self._check_zero(line)
        if new:
            self.publish("measurement", {"m": info, "v": v, "n": len(new), "changed": changed})
            for txt in info["notes"]:
                self.note("warn" if txt.startswith("gap") else "hint", "%s: %s" % (info["pid"], txt))
        elif n0 != len(self.dataset.rows) or changed:
            self.publish("plan", {"v": v})

    def find_port(self):
        """Looks for the instrument in the background; the result is set as port."""
        if self.source is not None:
            raise ValueError("stop recording first")
        if getattr(self, "_finder", None) and self._finder.is_alive():
            raise ValueError("already looking")
        ports = list_serial_ports()
        if ports is None:
            raise ValueError("pyserial is missing - see the Instrument card")
        self._finder_halt = threading.Event()

        def progress(phase, text):
            self.publish("finder", {"phase": phase, "msg": text})

        def run():
            try:
                res = find_instrument(ports, self.s.get("baud") or 115200, progress, self._finder_halt)
            except Exception as exc:
                res = None
                progress("done", "error: %s" % exc)
            if res:
                with self.lock:
                    self.s.update(source="serial", serial_port=res["port"], baud=res["baud"])
                self.save()
                self.note("info", "instrument found on %s at %d baud (%s)" % (res["port"], res["baud"],
                          "it answered" if res["how"] == "answered" else "a measurement came in"))
                self.publish("finder", {"phase": "found", "res": res})
                self.publish("dataset", self.snapshot())
            elif self._finder_halt.is_set():
                self.publish("finder", {"phase": "stopped"})
            else:
                self.publish("finder", {"phase": "none"})
        self._finder = threading.Thread(target=run, daemon=True)
        self._finder.start()

    def stop_find(self):
        if getattr(self, "_finder_halt", None):
            self._finder_halt.set()

    def _check_angles_only(self, line):
        """A GSI measurement with angles and distance but no coordinates while
        'Coordinates' is chosen: nothing can be drawn. Said once per recording,
        plainly, with the two ways out."""
        d = self.dataset
        if not d or d.fmt != "gsi" or self.s.get("output") != "coords":
            return
        w = parse_line(line)
        if "11" not in w or not ("21" in w or "31" in w) or ({"81", "82", "83"} & set(w)):
            return
        self._angles_only = getattr(self, "_angles_only", 0) + 1
        if self._angles_only != 1:
            return
        msg = ("The instrument sends angles and distance (words 21, 22, 31) but no coordinates (81, 82, 83), "
               "so nothing can be drawn. Either set a GSI mask with coordinates on the instrument, or choose "
               "'Angles + distance' here and enter the station.")
        self.note("warn", msg)
        self.publish("alert", {"kind": "angles", "msg": msg})

    def _check_zero(self, line):
        """A GSI measurement with coordinates 0 / 0 (AS4RAW leaves it out): the
        instrument had no distance or no station. Said once per recording."""
        if not self.dataset or self.dataset.fmt != "gsi":
            return
        w = parse_line(line)
        if "11" not in w or "81" not in w or "82" not in w:
            return
        try:
            if float(w["81"].data or 0) or float(w["82"].data or 0):
                return
        except ValueError:
            return
        self._zero = getattr(self, "_zero", 0) + 1
        if self._zero != 1:
            return
        msg = ("The instrument sends coordinates 0 / 0 / 0, so the point is left out. The instrument computes "
               "coordinates only when a distance was measured and a station is set up: measure with ALL or DIST "
               "(not REC alone) and set up the station (position and orientation) on the instrument.")
        self.note("warn", msg)
        self.publish("alert", {"kind": "zero", "msg": msg})

    # -- corrections -----------------------------------------------------------------------------
    def _edited(self, msg):
        """The survey file was changed: said in Messages, and the plan is drawn anew."""
        d = self.dataset
        self.note("info", msg + " - %s rewritten" % os.path.basename(d.path))
        self.publish("plan", {"v": d.version})
        self.publish("dataset", self.snapshot())
        return msg

    def _open_file(self):
        if not self.dataset:
            raise ValueError("no survey file open")
        return self.dataset

    def undo(self):
        with self.lock:
            self._open_file().undo()
        return self._edited("last change undone")

    def edit_point(self, row, new, was=None):
        """New values for one measurement, one undo step: {id, code, x, y, z}. was: its values as the
        window shows them - if they are others by now, nothing is changed."""
        with self.lock:
            d = self._open_file()
            row = int(row)
            if not (0 <= row < len(d.rows)) or was and list(was) != d.rows[row]["row"]:
                raise ValueError("the survey file has changed meanwhile - click the point again")
            pid, x, y, z, code = d.rows[row]["row"]
            old, ch, msgs = {"id": pid, "code": code, "x": x, "y": y, "z": z}, {}, []
            for k in ("id", "code"):
                v = str(new.get(k, old[k])).strip() or "---"          # an emptied code: none
                if v != old[k] and (k == "id" or v.strip("-") or old[k].strip("-")):
                    ch[k] = v
            xyz = [to_number(new.get(k, old[k])) for k in "xyz"]
            if None in xyz:
                raise ValueError("east, north and height as numbers")
            if any(abs(a - _fnum(old[k])) > 0.0004 for a, k in zip(xyz, "xyz")):
                ch.update(zip("xyz", xyz))
            if not ch:
                raise ValueError("nothing changed")
            d.edit_point(row, ch)
            if "id" in ch:
                msgs.append("%s corrected to %s" % (pid, ch["id"]))
                if self.sheet and pid in self.sheet.data["finds"]:        # what was added to a find moves along
                    self._sheet_change("finds", lambda e: e.update({ch["id"]: dict(e.pop(pid), **e.get(ch["id"], {}))}))
            if "code" in ch:
                msgs.append("code of %s: %s -> %s" % (ch.get("id", pid), code, ch["code"]))
            if "x" in ch:
                a = [n for n, k in zip(("E", "N", "H"), "xyz") if abs(ch[k] - _fnum(old[k])) > 0.0004]
                msgs.append("%s of %s changed by hand%s" % (", ".join(a), ch.get("id", pid), ": %s -> %.3f" % (z, ch["z"]) if a == ["H"] else ""))
        return self._edited("; ".join(msgs))

    def edit_geom(self, rows, new_name=None, code=None):
        """A whole line, polygon or posthole: new name (feature + container +
        shape type, e.g. 1429F03) and/or code for all its points, as one step."""
        with self.lock:
            d = self._open_file()
            rows = [int(r) for r in rows or []]
            if not rows or any(not (0 <= r < len(d.rows)) for r in rows):
                raise ValueError("measurements not found")
            changes, msgs = [], []
            if new_name:
                new_name = new_name.strip()
                m = re.match(r"^(\d{4,6})([A-Za-z])(\d{2})$", new_name)
                if not m:
                    raise ValueError("a name is feature + letter + shape type, e.g. 1429F03")
                for r in rows:
                    mo = RX_AS4.match(d.rows[r]["row"][0])
                    if not mo:
                        raise ValueError("%s is not an ArchSurv ID" % d.rows[r]["row"][0])
                    nid = new_name + mo.group(4)
                    if nid != d.rows[r]["row"][0]:
                        changes.append((r, "id", nid))
                if changes:
                    msgs.append("%d points renamed to %s…" % (len(changes), new_name))
            if code is not None:
                code, n0 = code.strip() or "---", len(changes)        # emptied: none
                for r in rows:
                    c = d.rows[r]["row"][4]
                    if c != code and (code.strip("-") or c.strip("-")):
                        changes.append((r, "code", code))
                if len(changes) > n0:
                    msgs.append("code %s for %d points" % (code, len(changes) - n0))
            if not changes:
                raise ValueError("nothing changed")
            d.edit_many(changes)
        return self._edited("; ".join(msgs))

    def add_vertex(self, run, pos, x, y, z=None):
        """-> (message, the row of the new point)"""
        with self.lock:
            new_id, z, row, up = self._open_file().add_vertex([int(r) for r in run], int(pos), float(x), float(y), None if z is None else float(z))
        return self._edited("%s added by hand, H %.3f%s" % (new_id, z, "; %d number%s after it moved up by one" % (up, "" if up == 1 else "s") if up else "")), row

    def delete_rows(self, rows, what=""):
        with self.lock:
            d = self._open_file()
            if not rows or any(not (0 <= int(r) < len(d.rows)) for r in rows):
                raise ValueError("measurement not found")
            what = d.rows[int(rows[0])]["row"][0] if len(rows) == 1 else what
            n = d.delete_many(rows)
        return self._edited("%s discarded" % what if n == 1 else "%d measurements discarded%s" % (n, " (%s)" % what if what else ""))

    def codes_from(self, path):
        """Codes from another file of the same measurements (the job exported from the
        instrument): measurements here without a code get the code of the same point ID."""
        src = Dataset(path, dict(self.s))
        src.load()
        codes = {}
        for r in src.rows:
            c = r["row"][4]
            if c and c.strip("-"):
                codes.setdefault(r["row"][0], c)
        with self.lock:
            d = self._open_file()
            if os.path.abspath(path) in (d.path, d.csv_path):
                raise ValueError("this is the survey file itself")
            changes = [(i, "code", codes[r["row"][0]]) for i, r in enumerate(d.rows)
                       if not r["row"][4].strip("-") and r["row"][0] in codes and r.get("source") != "station"]
            if not codes:
                raise ValueError("%s has no codes" % os.path.basename(path))
            if not changes:
                return "no measurement here is without a code and has one in %s (%d codes there)" % (os.path.basename(path), len(codes))
            d.edit_many(changes)
        return self._edited("%d codes taken from %s" % (len(changes), os.path.basename(path)))

    def with_pc_id(self, line):
        """'Point IDs from AS4Field': a measurement from the instrument gets the next ID set here."""
        if not self.s.get("pc_ids") or not self.dataset or self.dataset.fmt != "gsi":
            return line
        toks = line.rstrip().split(" ")
        k = [i for i, t in enumerate(toks) if (parse_word(t) or GsiWord("", "", "+", "", "")).wi == "11"]
        w = parse_line(line)
        if len(k) != 1 or not ({"81", "21", "31"} & set(w)):
            return line
        pid = self.take_next_id()
        star = "*" if toks[k[0]].startswith("*") else ""
        core = toks[k[0]][len(star):]
        width = len(w["11"].data)
        if len(pid) > width:
            raise ValueError("%s is longer than the %d characters of the instrument's GSI format (use GSI16)" % (pid, width))
        toks[k[0]] = star + core[:7] + pid.rjust(width, "0")
        return " ".join(toks) + " "

    def with_rstation(self, line):
        """With a station set in AS4Field, a measurement released on the instrument is computed
        from that station too, never from the station the instrument still has. Without angles
        and distance it cannot be: then it is not taken, so no point lands in the wrong place.
        Called with the lock held."""
        st = self.s.get("rstation") or {}
        if st.get("E") is None or st.get("use") is False or not self.dataset or self.dataset.fmt != "gsi" \
                or isinstance(self.source, ReplaySource):
            return line
        w = parse_line(line)
        if "11" not in w or not ({"81", "82", "83", "21", "31"} & set(w)):
            return line                          # code lines and the like
        t = time.strftime("%H:%M:%S")
        if not all(k in w for k in ("21", "22", "31")) or w["31"].length() <= 0:
            if st.get("on_instrument") and all(k in w for k in ("81", "82", "83")):
                return line                      # the instrument has AS4Field's station: its coordinates fit
            msg = ("A measurement from the instrument was NOT taken: it has no angles and distance, so it cannot be computed "
                   "from the station %s set in AS4Field (the instrument would put it at its own, older station). Choose an "
                   "output mask with Hz, V and slope distance on the instrument, or measure with the Measure button. "
                   "The line is in Raw data." % st.get("name", ""))
            self.raw.appendleft({"t": t, "line": line})
            self.publish("raw", {"t": t, "line": line})
            self.note("error", msg)
            self.publish("alert", {"kind": "station", "msg": msg})
            return None
        hr = float(self.s.get("target_h") or 0.0)
        hz, v, sd = w["21"].angle_rad(), w["22"].angle_rad(), w["31"].length()
        e, n, h = polar_point(st, hz, v, sd, hr)
        if all(k in w for k in ("81", "82", "83")) and (w["81"].length() or w["82"].length()):
            d = max(abs(w["81"].length() - e), abs(w["82"].length() - n), abs(w["83"].length() - h))
            if d > 0.01:
                self.note("warn", "%s: the instrument's own station puts this point %.3f m elsewhere - AS4Field's station %s is used" % (w["11"].data.lstrip("0"), d, st.get("name", "")))
        toks = line.rstrip().split(" ")
        idt = [x for x in toks if x.lstrip("*").startswith("11")][0]
        pid = w["11"].data.lstrip("0") or "0"
        new = measurement_line(pid, e, n, h, hz + st["ori"], v, sd, hr)
        if idt.startswith("*") and len(w["11"].data) == 16:
            new = idt + " " + new.split(" ", 1)[1]      # the ID word exactly as the instrument sent it
        rest = [x for x in toks if x.lstrip("*")[:2] in ("71", "72", "73", "74", "75", "76", "77", "78", "79")]
        return new.rstrip() + (" " + " ".join(rest) if rest else "") + " "

    # -- reflector height: the instrument's counts, as its own records have it too. One typed
    # in AS4Field is sent to the instrument (GeoCOM); after that both have the same.
    def tell_target(self, old=None, **new):
        """Reflector height, where it comes from, and what is measured on: for the window."""
        if "edm" in new:
            self._edm_at = time.time()
        self.target.update(new, t=time.strftime("%H:%M:%S"))
        self.publish("target", dict(self.target_state(), h=self.s["target_h"], old=old))

    def target_state(self):      # asks, sets: the instrument tells the height, takes it
        return dict(self.target, asks=self._rproto in ("gsi", "geocom"), sets=self._rproto == "geocom")

    def take_height(self, h):
        """The reflector height the instrument has: AS4Field follows it."""
        self._hr_own, old = False, float(self.s.get("target_h") or 0.0)
        if abs(h - old) > 0.0005:
            self.s["target_h"] = round(h, 4)
            self.save(later=True)
            self.note("info", "reflector height %.3f taken from the instrument (before: %.3f)" % (h, old))
        else:
            old = None
        self.tell_target(old, src="instrument")

    def line_target(self, line):
        """What a line of the instrument says about the target: the reflector height (GSI word 87) and
        the prism constant (word 51; +34 mm is no prism, or tape)."""
        w = parse_line(line)
        if self.dataset.fmt != "gsi" or "11" not in w or not ({"81", "31"} & set(w)):
            return
        c = re.search(r"(?:^|\s)\*?51\S*[+-](\d{3})(?:\s|$)", line)
        if c and not (c.group(1) == "034" and self.target["edm"] == "tape"):
            self.tell_target(edm="none" if c.group(1) == "034" else "prism")
        if "87" in w:
            self.take_height(w["87"].length())
        elif not self._no87 and not self.target["src"]:
            self._no87 = True
            self.note("warn", "the instrument sends no reflector height (word 87): %.3f of AS4Field is used, as last time" % float(self.s.get("target_h") or 0.0))

    def push_height(self):
        """A reflector height typed here is set on the instrument, if it takes commands (GeoCOM)."""
        if not self._hr_own or self._rproto != "geocom" or not isinstance(self.source, SerialSource):
            return
        h = float(self.s.get("target_h") or 0.0)
        try:
            self._geocom(2012, "%.4f" % h, 5)                            # TMC_SetHeight
            self._hr_own = False
            self.note("info", "reflector height %.3f set on the instrument" % h)
            self.tell_target(src="instrument")
        except ValueError as e:
            self.note("error", "reflector height not set on the instrument: %s" % e)

    def sync_target(self, quiet=False):
        """Before a measurement released here, and every few seconds: both have the same reflector height,
        and AS4Field knows what is measured on. What the instrument cannot tell is not asked again."""
        geo, sec = self.remote_proto() == "geocom", 3 if quiet else 5
        if self._hr_own:
            self.push_height()
        elif self._ask_hr:
            try:
                if geo:
                    h = self._geocom(2011, "", sec, quiet=quiet)                       # TMC_GetHeight
                else:
                    h = [w.length() for k, w in parse_line(self._ask("GET/I/WI87", sec, quiet)).items() if k == "87"]
                self._ask_hr = bool(h)
                if h:
                    self.take_height(h[0])
            except NotKnown:
                self._ask_hr = False
        if geo and self._ask_edm and (quiet or time.time() - self._edm_at > 6):        # heard of a moment ago: Measure does not wait for it
            try:
                m = self._geocom(2021, "", sec, quiet=quiet)                           # TMC_GetEdmMode
                self._ask_edm = bool(m)
                if m:
                    self.tell_target(edm=EDM_TARGET.get(int(m[0]), "prism"))
            except NotKnown:
                self._ask_edm = False

    def watch(self, src):
        """While recording, every few seconds: what reflector height counts, and is it measured on a prism?
        Only with an instrument that has taken commands before, and not while nobody works here."""
        miss, wait = 0, 0.5
        while not src.halt.wait(wait):
            wait = 5.0 if miss < 3 or time.time() - self.active < 10 else 30.0
            if not self.s["ask_target"] or not self.s["rproto"] or self._rproto == "none" or src.busy() or time.time() - self.active > 600:
                continue
            new, self._rproto = self._rproto is None, self._rproto or self.s["rproto"]
            try:
                self.sync_target(quiet=True)
                miss = 0
            except ValueError:
                miss += 1
                if new:                              # not heard of in this recording yet: Measure looks for the language again
                    self._rproto = None

    def renumber(self):
        with self.lock:
            d = self.dataset
            if not d:
                return
            d.others = self.other_numbers(d)
            d.replan()
        self.publish("plan", {"v": d.version})

    def fix_heights(self, first, scope, count, was, should, dry):
        """Measured with a wrong reflector height, from measurement 'first' on: scope one, end, station (up
        to the next station) or n (count measurements). Points whose file has another reflector height
        than 'was' are left alone. dry: only count. -> {"n": changed, "left": left alone, "last": ID}"""
        if was is None:                              # the dialog opens: which height does this point have?
            with self.lock:
                return {"h": self.dataset.reflector(int(first))}
        was, should = to_number(was), to_number(should)
        if was is None or should is None or abs(was - should) < 0.0005:
            raise ValueError("give the reflector height that was used and the right one")
        with self.lock:
            d = self.dataset
            if not d or not (0 <= int(first) < len(d.rows)):
                raise ValueError("measurement not found")
            idx, left, i = [], 0, int(first)
            while i < len(d.rows):
                if d.rows[i].get("source") == "station":
                    if scope == "station" and idx:
                        break
                else:
                    h = d.reflector(i)
                    if h is None or abs(h - was) < 0.0006:
                        idx.append(i)
                    else:
                        left += 1
                    if scope == "one" or (scope == "n" and len(idx) + left >= int(count or 1)):
                        break
                i += 1
            res = {"n": len(idx), "left": left, "last": d.rows[idx[-1]]["row"][0] if idx else ""}
            if dry or not idx:
                return res
            d.shift_heights(idx, was - should, should)
        self._edited("%d points: reflector height %.3f instead of %.3f, heights %+.3f m" % (len(idx), should, was, was - should))
        return res

    def take_next_id(self):
        np_ = dict(self.s.get("next_pt") or {})
        pid = next_point_id(np_)
        np_["n"] = int(np_.get("n") or 1) + 1
        self.s["next_pt"] = np_
        self.save(later=True)
        self.publish("nextpt", np_)
        return pid

    # -- measuring from AS4Field and its free station (GSI Online) --------------------------------------
    def _ask(self, cmd, timeout=20.0, quiet=False):
        src = self.source
        if not isinstance(src, SerialSource):
            if src is None:
                raise ValueError("start recording first")
            raise NoRemote("measuring from AS4Field needs a Bluetooth or cable connection")
        return src.ask(cmd, timeout, quiet)

    def _talk(self, text):
        e = {"t": time.strftime("%H:%M:%S"), "line": text}
        with self.lock:
            self.raw.appendleft(e)
        self.publish("raw", e)

    def remote_proto(self, force=False):
        """Which command language the instrument answers: GSI Online or GeoCOM. Asked once per
        recording, with commands that do not measure; the one that worked last time first."""
        if self._rproto and not force:
            if self._rproto == "none":
                raise NoRemote("the instrument does not answer commands")
            return self._rproto
        self._rproto = None
        for p in ("geocom", "gsi") if self.s.get("rproto") == "geocom" else ("gsi", "geocom"):
            try:
                self._ask("GET/I/WI11" if p == "gsi" else "%R1Q,0:", 3)
                self._rproto = p
            except ValueError as e:
                if "the instrument answers" in str(e):      # an @W / @E answer: it speaks GSI Online
                    self._rproto = p
            if self._rproto:
                self.s["rproto"] = p
                self.save(later=True)
                self.note("info", "the instrument answers %s commands" % ("GSI Online" if p == "gsi" else "GeoCOM"))
                return p
        self._rproto = "none"
        raise NoRemote("the instrument does not answer commands (tried GSI Online and GeoCOM). Measurements released on it "
                       "still arrive. Check on the instrument: the same baud rate, parity and line end as here; GeoCOM mode on, "
                       "if the communication settings have it; the measuring screen open. The Raw data tab shows what was sent.")

    def _geocom(self, rpc, args="", timeout=20.0, angles=False, quiet=False):
        """A GeoCOM call -> its values. angles: an answer with angles only is enough."""
        self._trid = self._trid % 7 + 1
        ans = self._ask("%%R1Q,%d,%d:%s" % (rpc, self._trid, args), timeout, quiet)
        vals = ans.split(":", 1)[1].split(",") if ":" in ans else []
        com = re.match(r"%R1P,(\d+)", ans)
        rc = int(com.group(1)) if com and int(com.group(1)) else int(vals[0]) if vals and vals[0].strip().lstrip("-").isdigit() else -1
        if rc in GEOCOM_WARN and not self._rc_noted:
            self._rc_noted = True
            self.note("warn", "the instrument measures without all corrections (code %d) - is the compensator on and the instrument level?" % rc)
        if rc and rc not in GEOCOM_WARN and not (angles and rc in GEOCOM_ANGLES):
            kind = NoAnswer if rc in GEOCOM_BUSY else NotKnown if rc in GEOCOM_UNKNOWN or rc == 2 and not args else ValueError
            raise kind("the instrument answers %s to GeoCOM %d%s" % (ans, rpc, GEOCOM_RC.get(rc, "")))
        return [float(x) for x in vals[1:] if re.match(r"^\s*[-+]?[\d.]+(e[-+]?\d+)?\s*$", x, re.I)]

    def _angles(self):
        """Hz and V now, without a distance (TMC_GetAngle1)."""
        v = self._geocom(2003, "1", 5, angles=True)
        if len(v) < 2:
            raise ValueError("the instrument gives no angles")
        return v[0], v[1]

    def ask_polar(self):
        """Releases a measurement: Hz, V and slope distance (radians, metres)."""
        self.sync_target()
        if self.remote_proto() == "geocom":
            self._geocom(2008, "1,1")                       # TMC_DoMeasure: distance, automatic inclination
            v = self._geocom(2108, "15000,1", 20)           # TMC_GetSimpleMea: Hz, V, slope distance
            if len(v) < 3 or v[2] <= 0:
                raise ValueError("no distance measured - aim at the target and measure again")
            return v[0], v[1], v[2]
        try:
            return gsi_polar(self._ask("GET/M/WI21/WI22/WI31"))
        except NotKnown:                     # the combined command: one after the other
            ans = self._ask("GET/M/WI31") + " " + self._ask("GET/I/WI21", 5) + " " + self._ask("GET/I/WI22", 5)
            return gsi_polar(ans)

    def ask_coords(self):
        """Releases a measurement: the coordinates the instrument computes from its own station."""
        self.sync_target()
        if self.remote_proto() == "geocom":
            self._geocom(2008, "1,1")
            v = self._geocom(2082, "15000,1", 20)           # TMC_GetCoordinate: E, N, H
            if len(v) < 3:
                raise ValueError("the instrument gives no coordinates")
            return v[0], v[1], v[2]
        try:
            w = parse_line(self._ask("GET/M/WI81/WI82/WI83"))
        except NotKnown:
            w = parse_line(self._ask("GET/M/WI81") + " " + self._ask("GET/I/WI82", 5) + " " + self._ask("GET/I/WI83", 5))
        if not all(k in w for k in ("81", "82", "83")):
            raise ValueError("the instrument's answer has no coordinates")
        return w["81"].length(), w["82"].length(), w["83"].length()

    def remote_test(self):
        """'Test connection': which command language, and what the instrument reads now (no measurement)."""
        p = self.remote_proto(force=True)
        if p == "gsi":
            w = parse_line(self._ask("GET/I/WI21", 5) + " " + self._ask("GET/I/WI22", 5))
            txt = "Hz %.4f gon, V %.4f gon" % (w["21"].angle_rad() * 200 / math.pi, w["22"].angle_rad() * 200 / math.pi) if "21" in w and "22" in w else ""
        else:
            txt = "Hz %.4f gon, V %.4f gon" % tuple(a * 200 / math.pi for a in self._angles())
        self._ask_hr = self._ask_edm = True
        self.sync_target()
        return "The instrument answers %s commands. %s" % ("GSI Online" if p == "gsi" else "GeoCOM", txt)

    def measure_remote(self):
        """'Measure' in AS4Field: the instrument measures, the point gets the next ID set here.
        With a station set in AS4Field the coordinates are computed from it, else the
        instrument's own coordinates (its station) are taken."""
        with self.lock:
            if self.dataset is None or self.source is None:
                raise ValueError("start recording first")
            if self.stake:
                raise ValueError("staking out - end it first")
            pid = next_point_id(self.s.get("next_pt") or {})
        st = self.s.get("rstation") or {}
        if st.get("E") is not None and st.get("use", True):
            hz, v, sd = self.ask_polar()
            hr = float(self.s.get("target_h") or 0.0)
            e, n, h = polar_point(st, hz, v, sd, hr)
            line = measurement_line(pid, e, n, h, hz + st["ori"], v, sd, hr)
        else:
            e, n, h = self.ask_coords()
            if e == 0 and n == 0:
                raise ValueError("the instrument gives coordinates 0 / 0 - set up a station (on the instrument or in AS4Field, Station tab)")
            line = measurement_line(pid, e, n, h, hr=float(self.s.get("target_h") or 0.0) if self._ask_hr else None)
        with self.lock:
            self.take_next_id()
        self.on_line(line, own=True)
        return "%s measured" % pid

    def station_measure(self):
        """A known point: released from here or, if the instrument takes no commands, by the next
        measurement released on it (-> wait; the values follow as event 'stmeas')."""
        if self.stake:
            raise ValueError("staking out - end it first")
        try:
            hz, v, sd = self.ask_polar()
        except NoRemote:
            self._st_wait = "point"
            return {"wait": True}
        return {"hz": hz, "v": v, "sd": sd, "hr": float(self.s.get("target_h") or 0.0)}

    def take_known_point(self, line):
        """While a known point waits: a measurement from the instrument is taken for it. It is not
        written into the survey file - its coordinates still belong to the instrument's old station.
        The same for a check."""
        w = parse_line(line)
        if not ({"21", "22", "31", "81"} & set(w)):
            return False
        self.raw.appendleft({"t": time.strftime("%H:%M:%S"), "line": line})
        self.publish("raw", self.raw[0])
        try:
            if self._st_wait == "check":
                st = self.s.get("rstation") or {}
                if st.get("E") is None or st.get("use") is False:
                    enh = w["81"].length(), w["82"].length(), w["83"].length()
                else:
                    enh = polar_point(st, *gsi_polar(line), hr=float(self.s.get("target_h") or 0.0))
                self._st_wait = False
                self.publish("stmeas", {"check": self.check_point(enh)})
                return True
            hz, v, sd = gsi_polar(line)
            if self._st_wait == "stake":
                self.staked = polar_point(self.s["rstation"], hz, v, sd, float(self.s.get("target_h") or 0.0))
                self.publish("stmeas", {"stake": self.stake_info()})
                return True
        except (ValueError, KeyError):
            self.publish("stmeas", {"error": "This measurement has no angles and slope distance. Choose an output mask with Hz, V "
                                             "and slope distance on the instrument and measure the point again."})
            return True
        self._st_wait = False
        self.publish("stmeas", {"hz": hz, "v": v, "sd": sd, "hr": float(self.s.get("target_h") or 0.0)})
        return True

    def station_check(self):
        """Measures a fixed point again and compares it: does the station still fit?"""
        if self.stake:
            raise ValueError("staking out - end it first")
        st = self.s.get("rstation") or {}
        if not self.s["fixed"] and not st.get("points"):
            raise ValueError("no fixed points to compare with - add them to the list of fixed points first")
        try:
            if st.get("E") is not None and st.get("use") is not False:
                p = self.ask_polar()
                enh = polar_point(st, *p, hr=float(self.s.get("target_h") or 0.0))
            else:
                enh = self.ask_coords()
        except NoRemote:
            self._st_wait = "check"
            return {"wait": True}
        return self.check_point(enh)

    def check_point(self, enh):
        """The measured point against the nearest fixed point, or known point of the station."""
        st = self.s.get("rstation") or {}
        names = {f["name"] for f in self.s["fixed"]}
        known = self.s["fixed"] + [p for p in st.get("points") or [] if p["name"] not in names]
        p = min(known, key=lambda q: math.hypot(q["E"] - enh[0], q["N"] - enh[1]))
        dl, dh, tol = math.hypot(p["E"] - enh[0], p["N"] - enh[1]), None if p.get("H") is None else p["H"] - enh[2], self.s["check_tol"] / 1000.0
        c = {"name": p["name"], "time": time.strftime("%H:%M"), "dE": p["E"] - enh[0], "dN": p["N"] - enh[1], "dH": dh, "dL": dl, "far": dl > 0.5,
             "ok": dl <= tol and abs(dh or 0.0) <= tol, "tol": self.s["check_tol"], "station": st.get("name") or "", "since": 0}
        with self.lock:
            n = len(self.dataset.rows) if self.dataset else 0
            if c["ok"]:
                self._chk_n = n
            c["since"] = max(n - self._chk_n, 0)
            if not c["far"]:
                self.check = c
        self.log_station([{"kind": "check", "station": c["station"], "point": "" if c["far"] else c["name"], "E": enh[0], "N": enh[1], "H": enh[2],
                           "dE_mm": c["dE"] * 1000, "dN_mm": c["dN"] * 1000, "dH_mm": None if dh is None else dh * 1000, "dL_mm": dl * 1000,
                           "reflector_height": float(self.s.get("target_h") or 0.0),
                           "remark": "no fixed point within 0.5 m (nearest: %s)" % c["name"] if c["far"] else ("ok" if c["ok"] else "more than %d mm" % c["tol"])}])
        return c

    def log_station(self, lines):
        d = self.dataset
        if not d:
            return
        t = time.strftime("%Y-%m-%d %H:%M:%S")
        try:
            write_station_log(os.path.splitext(d.path)[0] + "_stations.csv", [dict(x, time=t) for x in lines])
        except OSError as e:
            self.note("warn", "the station log could not be written: %s" % e)

    def station_compute(self, points, hi):
        return free_station(points, float(hi or 0.0))     # no instrument height: the axis is the station

    def push_station(self, st):
        """Gives the instrument the station computed here (GeoCOM), so that its own coordinates, and
        what it records itself, agree with AS4Field. -> (orientation that fits the circle now, problem
        or ""). The angles are read before and after: whatever the instrument took or refused, the
        orientation used here fits its circle. Only when it was turned meanwhile: CircleLost."""
        if self.remote_proto() != "geocom":
            raise ValueError("this instrument does not answer GeoCOM")
        mgon = math.pi / 200e3
        hr = float(self.s.get("target_h") or 0.0)
        self._geocom(2008, "3,1", 5, angles=True)                        # TMC_DoMeasure: clear the distance
        self._geocom(2010, "%.4f,%.4f,%.4f,%.4f" % (st["E"], st["N"], st["H"], st["hi"]), 5)   # TMC_SetStation
        a1 = self._angles()
        for _ in range(8):                                               # wait until nobody touches it
            a0, a1 = a1, self._angles()
            if abs(angle_diff(a0[0], a1[0])) < 1.5 * mgon and abs(a0[1] - a1[1]) < 1.5 * mgon:
                break
        else:
            raise ValueError("the instrument does not stand still")
        az, err = (a1[0] + st["ori"]) % (2 * math.pi), ""
        try:
            self._geocom(2113, "%.9f" % az, 5)                           # TMC_SetOrientation
        except ValueError as e:
            err = str(e)
        try:
            a2 = self._angles()
        except ValueError as e:
            raise CircleLost("no angles after the orientation was sent (%s)" % e)
        if abs(a2[1] - a1[1]) < 5 * mgon and abs(angle_diff(a2[0], az)) < 3 * mgon:
            ori = 0.0                                                    # the circle reads azimuths now
        elif abs(a2[1] - a1[1]) < 5 * mgon and abs(angle_diff(a2[0], a1[0])) < 3 * mgon:
            return st["ori"], err or "it did not take the orientation"
        else:
            raise CircleLost("the instrument was turned while its orientation was set")
        try:
            self._geocom(2012, "%.4f" % hr, 5)                           # TMC_SetHeight: reflector height
            self._hr_own = False
            back = self._geocom(2009, "", 5)                             # TMC_GetStation
            if len(back) < 3 or max(abs(back[0] - st["E"]), abs(back[1] - st["N"]), abs(back[2] - st["H"])) > 0.0005:
                err = "it did not take the station coordinates"
        except ValueError as e:
            err = str(e)
        return ori, err

    def station_set(self, name, st, push=False, points=()):
        """points: the known points it was computed from, with their residuals (for the log and the check)."""
        name = (name or "").strip()
        if not re.match(r"^[A-Za-z0-9_.\-]{1,16}$", name):
            raise ValueError("a station name: up to 16 letters or digits")
        acc = {k: st.get(k) for k in ("sPos", "sHmean", "sOri")}
        st = {k: (float(st[k]) if st.get(k) is not None else None) for k in ("E", "N", "H", "hi", "ori")}
        st["hi"] = st["hi"] or 0.0
        if st["E"] is None or st["N"] is None or st["ori"] is None:
            raise ValueError("compute the station first")
        if st["H"] is None:
            raise ValueError("the station has no height - give a height for a known point, or type the station height")
        ori0, err = st["ori"], ""
        if push:
            try:
                st["ori"], err = self.push_station(st)
            except CircleLost as e:
                with self.lock:                      # no orientation fits the circle any more
                    self.s["rstation"] = {}
                self.save()
                self.publish("dataset", self.snapshot())
                raise ValueError("Station not set: %s. Measure the known points again, or switch 'Set it on the instrument too' off." % e)
            except ValueError as e:
                err = str(e)                         # nothing changed on the circle: set in AS4Field only
            if err:
                self.note("warn", "station not set on the instrument: %s" % err)
        with self.lock:
            st.update(name=name, use=True, time=time.strftime("%Y-%m-%d %H:%M"),
                      on_instrument=time.strftime("%H:%M") if push and not err else None, points=clean_fixed(points))
            self.s["rstation"] = st
            self._st_ok, self.check = True, None
            d = self.dataset
            self._chk_n = len(d.rows) if d else 0
            if d is not None and d.fmt == "gsi":
                d.append_raw(station_line(name, st))
                v = d.version
            else:
                v = None
        self.save()
        mm = lambda v, f=1000.0: None if v is None else v * f
        self.log_station([{"kind": "station", "station": name, "E": st["E"], "N": st["N"], "H": st["H"], "instrument_height": st["hi"],
                           "s_position_mm": mm(acc["sPos"]), "s_height_mm": mm(acc["sHmean"]), "s_hz_mgon": mm(acc["sOri"], 200e3 / math.pi),
                           "remark": "set on the instrument too" if st["on_instrument"] else ""}]
                         + [{"kind": "known point", "station": name, "point": p.get("name"), "E": p.get("E"), "N": p.get("N"), "H": p.get("H"), "dE_mm": mm(p.get("dE")),
                             "dN_mm": mm(p.get("dN")), "dH_mm": mm(p.get("dH")), "dL_mm": mm(p.get("dL")), "reflector_height": p.get("hr")} for p in points])
        self.note("info", "station %s set: E %.4f N %.4f H %.4f, instrument height %.3f" % (name, st["E"], st["N"], st["H"], st["hi"]))
        if v is not None:
            self.publish("plan", {"v": v})
        self.publish("dataset", self.snapshot())
        return dict(st, push_error=err, circle=st["ori"] != ori0)

    def with_live_code(self, line):
        """A GSI measurement from the instrument without a code of its own gets the
        code typed in AS4Field (Next point, Code) as word 71."""
        code = (self.s.get("live_code") or "").strip()
        if not code or not self.dataset or self.dataset.fmt != "gsi":
            return line
        toks = line.rstrip().split(" ")
        words = [parse_word(t) for t in toks]
        w11 = [w for w in words if w is not None and w.wi == "11"]
        if len(w11) != 1 or any(w is not None and w.wi in ("71", "41") for w in words):
            return line
        if not any(w is not None and w.wi in ("81", "21", "31") for w in words):
            return line
        width = len(w11[0].data)
        if len(code) > width:
            return line
        star = "*" if toks[0].startswith("*") else ""
        return line.rstrip() + " " + star + "71....+" + code.rjust(width, "0") + " "

    def move_points(self, moves):
        """Points dragged in edit mode: [{row, x, y, z}] (z None = keep its height)."""
        with self.lock:
            d = self._open_file()
            mv = []
            for m in moves or []:
                i = int(m["row"])
                if not (0 <= i < len(d.rows)):
                    raise ValueError("measurement not found")
                z = m.get("z")
                mv.append((i, float(m["x"]), float(m["y"]), None if z is None else float(z)))
            if not mv:
                raise ValueError("nothing to move")
            names = [d.rows[i]["row"][0] for i, _, _, _ in mv]
            d.move_many(mv)
        return self._edited("%s moved by hand" % (", ".join(names[:3]) + ("…" if len(names) > 3 else "")))

    # -- background layers ------------------------------------------------------------------------
    def layer_list(self):
        out = []
        for lid, L in self.layers.items():
            out.append({"id": lid, "name": L["name"], "path": L["path"], "kind": L["kind"], "crs": L["crs"],
                        "web": L.get("web"), "url": L.get("url"), "wms_layers": L.get("wms_layers"),
                        "crs_file": L.get("crs_file", ""), "note": L.get("note", ""), "on": L["on"],
                        "subs": L["subs"], "bounds": L["bounds"], "z": L.get("z"),
                        "n": len(L["f"]) + len(L.get("plan", {}).get("items", []))})
        return out

    def _load_layer(self, path, ent=None, announce=True):
        res = read_layers(path)
        added = []
        for k, L in enumerate(res):
            if "error" in L:
                self.note("warn", L["error"])
                continue
            lid = "L%d" % (len(self.layers) + 1 + int(time.time() * 1000) % 100000)
            while lid in self.layers:
                lid += "x"
            L["path"] = path
            L["part"] = k
            L["crs_file"] = L["crs"]
            ent = ent or {}
            same = [e for e in self.s["layers"] if e.get("path") == path and e.get("part", 0) == k]
            saved = same[0] if same else None
            if saved:
                L["on"] = saved.get("on", True)
                if saved.get("crs") is not None:
                    L["crs"] = saved["crs"]
                _apply_subs(L, saved)
            else:
                L["on"] = True
                self.s["layers"].append({"path": path, "part": k, "on": True, "crs": None, "subs": {}})
            self.layers[lid] = L
            added.append(lid)
            if announce:
                self.note("info", "loaded %s: %d objects%s" % (L["name"], len(L["f"]) + len(L.get("plan", {}).get("items", [])),
                                                                (" (" + L["note"] + ")") if L.get("note") else ""))
        self.save()
        return added

    def _load_web_entry(self, ent):
        """Web layers from the last time: WFS and downloaded files come from the
        local copy (nothing is fetched); a WMS starts switched off."""
        if ent.get("kind") == "wms":
            nm = ent["names"][0]
            L = {"name": "%s (WMS)" % nm["title"], "kind": "wms", "crs": self.s.get("crs") or "", "note": ent["url"].split("?")[0],
                 "subs": [{"name": nm["title"], "color": "#888888", "n": 0, "on": True}], "f": [], "bounds": None,
                 "url": ent["url"], "wms_layers": nm["name"]}
            ent["on"] = False
        else:
            if not ent.get("cache") or not os.path.exists(ent["cache"]):
                raise ValueError("the local copy is gone - add it again")
            L = read_layers(ent["cache"])[ent.get("part", 0)]
            if ent.get("used_crs"):
                L["crs"] = ent["used_crs"]
            if ent.get("kind") == "wfs":
                L["name"] = "%s (WFS)" % ent["names"][0]["title"]
        lid = "W%d" % (len(self.layers) + 1)
        L["path"] = ent.get("cache") or ent["url"]
        L["part"] = ent.get("part", 0)
        L["crs_file"] = L["crs"]
        if ent.get("crs") is not None:
            L["crs"] = ent["crs"]
        L["on"] = ent.get("on", True)
        L["web"] = {"url": ent["url"], "kind": ent["kind"], "names": ent["names"]}
        _apply_subs(L, ent)
        self.layers[lid] = L

    def add_layers(self, paths):
        added = []
        for p in paths:
            if any(L["path"] == p for L in self.layers.values()):
                self.note("info", "%s is already loaded" % os.path.basename(p))
                continue
            try:
                added += self._load_layer(p)
            except Exception as exc:
                self.note("error", "%s: %s" % (os.path.basename(p), exc))
        self.publish("layers", self.layer_list())
        return added

    def update_layer(self, lid, upd):
        with self.lock:
            L = self.layers.get(lid)
            if not L:
                raise ValueError("layer not found")
            ent = [e for e in self.s["layers"] if e.get("path") == L["path"] and e.get("part", 0) == L.get("part", 0)]
            ent = ent[0] if ent else None
            if upd.get("remove"):
                del self.layers[lid]
                if ent:
                    self.s["layers"].remove(ent)
            else:
                if "on" in upd:
                    L["on"] = bool(upd["on"])
                if "crs" in upd:
                    L["crs"] = upd["crs"] or ""
                for name, on in (upd.get("subs") or {}).items():
                    for sb in L["subs"]:
                        if sb["name"] == name:
                            sb["on"] = bool(on)
                for name, col in (upd.get("colors") or {}).items():      # colour chosen in the data list (None: back)
                    for sb in L["subs"]:
                        if sb["name"] == name:
                            sb.setdefault("color0", sb.get("color"))
                            sb["color"] = col if col and re.match(r"^#[0-9a-fA-F]{6}$", col) else sb["color0"]
                if ent:
                    ent["on"] = L["on"]
                    ent["crs"] = L["crs"] if L["crs"] != L.get("crs_file") else None
                    ent["subs"] = {sb["name"]: sb["on"] for sb in L["subs"]}
                    ent["colors"] = {sb["name"]: sb["color"] for sb in L["subs"] if "color0" in sb and sb["color"] != sb["color0"]}
        self.save(later=True)
        self.publish("layers", self.layer_list())

    def layer_data(self, lid):
        L = self.layers.get(lid)
        if not L:
            raise ValueError("layer not found")
        return {"id": lid, "f": L["f"], "plan": L.get("plan"), "rows": L.get("rows")}

    # -- master file: one ArchSurv list for the whole excavation, fed from the day files -------------
    def master_status(self):
        m = self.s.get("master")
        d = self.dataset
        if not m:
            return None
        st = {"path": m, "name": os.path.basename(m), "exists": os.path.exists(m)}
        if not d:
            return st
        if os.path.abspath(m) in (d.csv_path, d.path):
            st["state"] = "self"
            return st
        rec = self.s["master_days"].get(d.path)
        rows = [",".join(r["row"]) for r in d.rows]
        if not rows:
            st["state"] = "empty"
        elif rec is None:
            st["state"] = "new"
        elif rec.get("hash") == _hash_rows(rows):
            st["state"] = "done"
        else:
            st["state"] = "changed"
        st["n"] = len(rows)
        st["sent"] = rec.get("count", 0) if rec else 0
        return st

    def set_master(self, path, create=False):
        if not path:
            self.s["master"] = ""
        else:
            path = os.path.abspath(path)
            if not path.lower().endswith(".csv"):
                path += ".csv"
            if create and not os.path.exists(path):
                write_as4_list(path, [])
            if not os.path.exists(path):
                raise ValueError("master file not found: %s" % path)
            self.s["master"] = path
        self.renumber()
        self.save()
        self.publish("dataset", self.snapshot())

    def transfer(self):
        """Copies the measurements of the open day file into the master file.
        Transferred again later, the day's block is replaced, not added twice."""
        with self.lock:
            d = self.dataset
            m = self.s.get("master")
            if not m:
                raise ValueError("choose or create a master file first")
            if not d or not d.rows:
                raise ValueError("no measurements to transfer")
            if os.path.abspath(m) in (d.csv_path, d.path):
                raise ValueError("this is the master file itself")
            master = [",".join(r) for r in read_as4_csv(m)] if os.path.exists(m) else []
            day = [",".join(r["row"]) for r in d.rows]
            days = self.s["master_days"]
            rec = days.get(d.path)
            if rec is not None:
                s0, c0 = rec["start"], rec["count"]
                if not (0 <= s0 <= len(master) and _hash_rows(master[s0:s0 + c0]) == rec["hash"]):
                    # the master was changed elsewhere: find the day's block by its content
                    s0 = None
                    for i, line in enumerate(master):
                        if line == rec.get("first") and _hash_rows(master[i:i + rec["count"]]) == rec["hash"]:
                            s0 = i
                            break
                if s0 is None:
                    raise ValueError("the measurements of %s were changed in the master file itself - "
                                     "AS4Field does not overwrite them; correct the master file by hand" % d.name)
                if master[s0:s0 + c0] == day:
                    return "already up to date"
                master[s0:s0 + c0] = day
                delta = len(day) - c0
                for k, r in days.items():
                    if k != d.path and r["start"] > s0:
                        r["start"] += delta
                rec.update(start=s0, count=len(day), hash=_hash_rows(day), first=day[0])
                msg = "%s replaced in %s (%d points)" % (d.name, os.path.basename(m), len(day))
            else:
                days[d.path] = {"start": len(master), "count": len(day), "hash": _hash_rows(day), "first": day[0]}
                master += day
                msg = "%d points of %s added to %s" % (len(day), d.name, os.path.basename(m))
            write_as4_list(m, [l.split(",") for l in master])
        self.save()
        self.note("info", msg)
        self.publish("dataset", self.snapshot())
        return msg

    # -- symbols as in AS4CAD (its defaults, or its settings file) -------------------------------------
    def style(self):
        path = self.s.get("cad_settings") or ""
        if not path:
            g = os.path.join(os.path.expanduser("~"), ".as4cad_settings.dat")
            path = g if os.path.exists(g) else ""
        st = cad_style(path, self.s.get("sym_style", "cad"))
        own = self.s.get("layer_names") or {}
        if own.get("field"):
            st["layers"]["field"] = own["field"]
            st["layers"]["own"] = True
            if own.get("tpl"):
                st["layers"]["tpl"] = own["tpl"]
        st["layers"]["cad_field"] = cad_style(path)["layers"]["field"]
        return st

    # -- colours of lines and polygons: chosen per layer, else from the database ---------------------
    def save_fixed(self):
        """The fixed points as a table next to the survey file (or in its folder), to use elsewhere."""
        if not self.s["fixed"]:
            raise ValueError("no fixed points yet")
        d = self.dataset
        folder = d.folder if d else self.s["out_dir"]
        os.makedirs(folder, exist_ok=True)
        path = os.path.join(folder, "fixed_points_%s.csv" % time.strftime("%Y-%m-%d"))
        cell = lambda t: re.sub(r"[,\r\n]+", " ", t)
        _write_atomic(path, "name,E,N,H,note\n" + "".join("%s,%.4f,%.4f,%s,%s\n" % (cell(p["name"]), p["E"], p["N"], "" if p["H"] is None else "%.4f" % p["H"], cell(p["note"]))
                                                         for p in self.s["fixed"]), "utf-8")
        return path

    def color_rules(self):
        d = self.dataset
        lc = dict((self.s.get("layer_colors") or {}).get(d.path, {})) if d else {}
        dc = self.s.get("db_colors") or {}
        return lc, dc

    def item_colorizer(self):
        """-> f(item, layer) giving '#rrggbb' or None, as the page colours lines and polygons."""
        lc, dc = self.color_rules()
        col, cmap, t, direct = dc.get("col"), dc.get("map") or {}, self.table, bool(dc.get("direct"))
        rows = [r["row"] for r in self.dataset.rows] if self.dataset else []

        def f(it, layer):
            if it["k"] == "pt":
                return None
            if layer in lc:
                return lc[layer]
            if col and t is not None:
                n = it.get("f")
                if n is None and it["k"] == "hole":
                    dd = parse_as4(rows[it["row"]][0])
                    n = dd and dd["feature"]
                v = t.value(int(n), col) if n is not None else ""
                return parse_color(v) if direct else cmap.get(v)
            return None
        return f

    def db_lookup(self):
        t = self.table
        return (lambda n, c: t.value(n, c)) if t is not None else None

    def set_layer_color(self, layer, color):
        with self.lock:
            d = self.dataset
            if not d:
                raise ValueError("no survey file open")
            if color and not re.match(r"^#[0-9a-fA-F]{6}$", color):
                raise ValueError("colour as #rrggbb")
            allc = self.s.setdefault("layer_colors", {})
            m = allc.setdefault(d.path, {})
            if color:
                m[layer] = color.lower()
            else:
                m.pop(layer, None)
            if len(allc) > 40:
                del allc[next(iter(allc))]
        self.save()
        self.publish("colors", {"path": d.path, "colors": m})

    # -- the database ----------------------------------------------------------------------------
    def db_secret(self):
        if getattr(self, "_db_pw", None):
            return self._db_pw
        return secret_decode(self.s.get("db_secret") or "")

    def db_state(self):
        t = self.dbt
        d = self.dataset
        matched = 0
        if t is not None and d:
            feats = set()
            for r in d.rows:
                p = parse_as4(r["row"][0])
                if p:
                    feats.add(int(p["feature"]))
            matched = len(feats & set(t.by))
        return {"cfg": self.s.get("db"), "providers": DB_PROVIDER_LABELS, "has_secret": bool(self.db_secret()),
                "can_store": secret_available(), "colors": self.s.get("db_colors"),
                "loaded": {"headers": t.headers, "n": len(t.rows), "keys": len(t.by), "dupes": t.dupes, "info": t.info,
                           "key": t.key, "matched": matched} if t is not None else None, "error": self.db_error}

    def db_config(self, cfg, password=None, remember=False):
        with self.lock:
            base = dict(self.s.get("db") or DEFAULTS["db"])
            for k, v in (cfg or {}).items():
                if k in DEFAULTS["db"]:
                    base[k] = "" if v is None else str(v).strip()
            if base.get("provider") == "airtable":
                for k in ("base_id", "table_id"):
                    if "/" in base.get(k, ""):
                        base.update(parse_airtable_url(base[k]))
            self.s["db"] = base
            if password is not None:
                self._db_pw = password or None
                self.s["db_secret"] = secret_encode(password) if (password and remember) else ""
        self.save()

    def db_tables(self):
        return db_source_tables(self.s.get("db") or {}, self.db_secret())

    def db_load(self, quiet=False):
        cfg = dict(self.s.get("db") or {})
        try:
            headers, rows, info = db_source_read(cfg, self.db_secret())
            key = cfg.get("key") or ""
            if key not in headers:
                # a column that looks like the feature number
                cand = [h for h in headers if re.search(r"(?i)^(befund|feature|obj|objekt|se|strat|nr|id|nummer|number)", h.strip())]
                key = cand[0] if cand else headers[0]
                with self.lock:
                    self.s["db"]["key"] = key
            t = DbTable(headers, rows, info, key)
            with self.lock:
                self.dbt, self.db_error = t, ""
                self.join()
            self.save(later=True)
            if not quiet:
                self.note("info", "Database: %s - %d rows, %d feature numbers (column %s)" % (info, len(rows), len(t.by), key))
        except ValueError as e:
            with self.lock:
                self.db_error = str(e)
            if quiet:
                self.note("warn", "Database not read: %s" % e)
                return
            raise
        finally:
            self.publish("db", {})

    def load_db_file(self):
        """The joined table, if it is a file: at start and for a project."""
        c = self.s.get("db") or {}
        if c.get("provider") == "file" and c.get("path") and os.path.isfile(c["path"]):
            threading.Thread(target=self.db_load, kwargs={"quiet": True}, daemon=True).start()

    def db_clear(self):
        with self.lock:
            self.dbt = None
            self.db_error = ""
            self.join()
        self.publish("db", {})

    def db_data(self):
        t = self.table
        if t is None:
            return {"headers": [], "rows": {}, "key": ""}
        k = t.headers.index(t.key) if t.key in t.headers else -1
        return {"headers": t.headers, "key": t.key, "rows": {str(n): r for n, r in t.by.items()},
                "all": [[db_key_number(r[k]) if k >= 0 else None, r] for r in t.rows]}

    # -- data from the web: WFS, WMS, a file by its address ----------------------------------------------
    def web_inspect(self, url, kind):
        return web_inspect(url, kind)

    def web_add(self, url, kind, names, bbox=None, crs=None):
        crs = crs or self.s.get("crs") or ""
        added = []
        if kind == "wms":
            for nm in names:
                L = {"name": "%s (WMS)" % nm["title"], "kind": "wms", "crs": crs, "note": url.split("?")[0],
                     "subs": [{"name": nm["title"], "color": "#888888", "n": 0, "on": True}], "f": [], "bounds": None,
                     "url": url, "wms_layers": nm["name"]}
                added.append(self._register_web(L, {"url": url, "kind": "wms", "names": [nm], "on": True}))
        else:
            if kind == "wfs":
                files = [(wfs_fetch(url, nm["name"], crs, bbox, nm.get("crs")), nm) for nm in names]
            else:
                files = [(web_download(url), {"name": url, "title": os.path.basename(urlparse(url).path) or url})]
            for (path, used_crs), nm in files:
                for k, L in enumerate(read_layers(path)):
                    if "error" in L:
                        self.note("warn", L["error"])
                        continue
                    if used_crs:
                        L["crs"] = used_crs
                    if kind == "wfs":
                        L["name"] = "%s (WFS)" % nm["title"]
                    added.append(self._register_web(L, {"url": url, "kind": kind, "names": [nm], "cache": path,
                                                         "part": k, "crs": None, "on": True, "bbox": bbox,
                                                         "used_crs": used_crs}))
        self.save()
        self.publish("layers", self.layer_list())
        return added

    def _register_web(self, L, ent):
        lid = "W%d" % (int(time.time() * 1000) % 10000000)
        while lid in self.layers:
            lid += "x"
        L["path"] = ent.get("cache") or ent["url"]
        L["part"] = ent.get("part", 0)
        L["crs_file"] = L["crs"]
        L["on"] = True
        L["web"] = {"url": ent["url"], "kind": ent["kind"], "names": ent["names"]}
        ent["path"] = L["path"]
        self.s["layers"].append(ent)
        self.layers[lid] = L
        self.note("info", "loaded %s from the web: %d objects" % (L["name"], len(L["f"])))
        if ent.get("kind") == "wfs" and len(L["f"]) >= WFS_LIMIT:
            self.note("warn", "%s: only the first %d objects - the server has more. Zoom in to the area you need and "
                              "use Refresh" % (L["name"], WFS_LIMIT))
        return lid

    def web_refresh(self, lid, bbox=None):
        L = self.layers.get(lid)
        if not L or not L.get("web"):
            raise ValueError("not a web layer")
        w = L["web"]
        ent = [e for e in self.s["layers"] if e.get("path") == L["path"] and e.get("part", 0) == L.get("part", 0)]
        if w["kind"] == "wfs":
            nm = w["names"][0]
            path, used = wfs_fetch(w["url"], nm["name"], self.s.get("crs") or "", bbox, nm.get("crs"))
        elif w["kind"] == "file":
            path, used = web_download(w["url"])
        else:
            return
        new = read_layers(path)[L.get("part", 0)]
        for k in ("f", "bounds", "z", "subs"):
            L[k] = new.get(k)
        if used:
            L["crs"] = L["crs_file"] = used
        if ent:
            ent[0]["cache"] = ent[0]["path"] = L["path"] = path
            ent[0]["bbox"] = bbox
        self.save()
        self.note("info", "%s fetched again: %d objects" % (L["name"], len(L["f"])))
        if w["kind"] == "wfs" and len(L["f"]) >= WFS_LIMIT:
            self.note("warn", "%s: only the first %d objects - zoom in further" % (L["name"], WFS_LIMIT))
        self.publish("layers", self.layer_list())

    # -- export ---------------------------------------------------------------------------------------
    def export(self, fmt):
        with self.lock:
            d = self.dataset
            if not d or not d.rows:
                raise ValueError("nothing to export yet")
            base = os.path.splitext(d.path)[0]
            rows = [r["row"] for r in d.rows]
            origin = os.path.splitext(os.path.basename(d.csv_path))[0]
            extra = self.feature_columns(fmt == "shp") if self.s["export_cols"] and fmt in ("gpkg", "geojson", "shp") else None
            if fmt == "gpkg":
                n = export_gpkg(base + ".gpkg", rows, d.plan, self.s.get("crs"), origin, self.layer_style_rules(), extra)
                path = base + ".gpkg"
            elif fmt == "geojson":
                n = export_geojson(base + ".geojson", rows, d.plan, self.s.get("crs"), origin, extra)
                path = base + ".geojson"
            elif fmt == "shp":
                prj = self.prj_wkt(self.s.get("crs"))
                path = base + "_shp"
                n = export_shp(path, rows, d.plan, self.s.get("crs"), origin, prj, extra)
                if self.s.get("crs") and not prj:
                    self.note("warn", "Shapefiles written without .prj: the description of %s could not be fetched "
                                      "(no internet?). In QGIS, set the layers' coordinate system by hand." % self.s.get("crs"))
            elif fmt == "dxf":
                path = base + ".dxf"
                n = export_dxf(path, rows, d.plan, self.style(), [i for i, r in enumerate(d.rows) if r.get("manual")],
                               colorize=self.item_colorizer(), db=self.db_lookup())
            elif fmt == "csv":
                path = os.path.abspath(self._csv_target)
                if os.path.abspath(path) == os.path.abspath(d.csv_path):
                    raise ValueError("this is the point list itself")
                write_as4_list(path, rows)
                n = len(rows)
            else:
                raise ValueError("unknown format")
        self.note("info", "%s written (%d objects)" % (os.path.basename(path), n))
        return path

    def layer_style_rules(self):
        """Colours for the GeoPackage styles: [(layer name, colour, [geom_ID])] of the lines and polygons."""
        d = self.dataset
        st = self.style()
        LY = st["layers"]
        rows = [r["row"] for r in d.rows]
        f, db = self.item_colorizer(), self.db_lookup()
        groups = collections.OrderedDict()
        for it in d.plan["items"]:
            if it["k"] == "pt":
                continue
            L = as4_layer(it, rows, LY, db)
            c = f(it, L)
            if c:
                groups.setdefault((L, c), []).append(it["g"])
        return [(L, c, g) for (L, c), g in groups.items()]

    def prj_wkt(self, crs):
        """The coordinate system as ESRI WKT for .prj files: fetched once from
        epsg.io, then kept with the settings."""
        m = re.match(r"EPSG:(\d+)$", crs or "")
        if not m:
            return None
        cache = self.s.setdefault("crs_cache", {})
        key = "prj:" + crs
        if key in cache:
            return cache[key]
        for url in ("https://epsg.io/%s.esriwkt" % m.group(1), "https://epsg.io/%s.wkt" % m.group(1)):
            try:
                req = urllib.request.Request(url, headers={"User-Agent": "AS4Field/" + AS4FV_VERSION})
                with urllib.request.urlopen(req, timeout=8) as r:
                    txt = r.read().decode("utf-8", "replace").strip()
                if txt[:6].upper() in ("PROJCS", "GEOGCS", "COMPD_"):
                    cache[key] = txt
                    self.save()
                    return txt
            except Exception:
                continue
        return None


# -------------------------------------------------------------------------
# Local web server (127.0.0.1 only, token per start)
# -------------------------------------------------------------------------
class UiServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = False

    def __init__(self, addr, app, token):
        ThreadingHTTPServer.__init__(self, addr, UiHandler)
        self.app = app
        self.token = token
        self.closing = threading.Event()

    def handle_error(self, request, client_address):
        if not isinstance(sys.exc_info()[1], ConnectionError):      # a window closed or loaded anew is no error
            ThreadingHTTPServer.handle_error(self, request, client_address)


class UiHandler(BaseHTTPRequestHandler):
    server_version = "AS4Field"
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):
        pass

    def _host_ok(self):
        return (self.headers.get("Host") or "").split(":")[0] in ("127.0.0.1", "localhost")

    def _token_ok(self, q):
        t = self.headers.get("X-AS4-Token") or (q.get("t") or [""])[0]
        return secrets.compare_digest(t, self.server.token)

    def _send(self, code, body, ctype="application/json; charset=utf-8"):
        data = body if isinstance(body, bytes) else body.encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        self.wfile.write(data)

    def _json(self, obj, code=200):
        self._send(code, json.dumps(obj, separators=(",", ":")))

    def _unexpected(self, exc):     # a bug: the window says so, the console shows where
        if isinstance(exc, ConnectionError):
            raise exc
        traceback.print_exc()
        return self._json({"error": "unexpected error, nothing was done: %s: %s" % (type(exc).__name__, exc)})

    def do_GET(self):
        u = urlparse(self.path)
        q = parse_qs(u.query)
        if not self._host_ok():
            return self._send(403, "forbidden", "text/plain")
        if u.path in ("/favicon.png", "/favicon.ico"):
            return self._send(200, FAVICON, "image/png")
        if not self._token_ok(q):
            return self._send(403, "<!doctype html><meta charset=utf-8><title>AS4Field</title><p style='font:16px "
                                   "system-ui;padding:2em'>Open AS4Field with the link shown in its console window.</p>",
                              "text/html; charset=utf-8")
        app = self.server.app
        try:
            if u.path == "/":
                return self._send(200, PAGE.replace("__TOKEN__", self.server.token).replace("__VERSION__", AS4FV_VERSION),
                                  "text/html; charset=utf-8")
            if u.path == "/api/state":
                return self._json(app.snapshot())
            if u.path == "/api/plan":
                return self._json(app.plan())
            if u.path == "/api/layer":
                return self._json(app.layer_data(q.get("id", [""])[0]))
            if u.path == "/api/ports":
                ports = list_serial_ports()
                return self._json({"ports": ports or [], "pyserial": ports is not None})
            if u.path == "/api/crs":
                with app.lock:
                    res = lookup_crs(q.get("code", [""])[0], app.s["crs_cache"])
                app.save(later=True)
                return self._json(res)
            if u.path == "/api/db":
                return self._json(app.db_state())
            if u.path == "/api/sheet":
                return self._json(app.sheet_state())
            if u.path == "/api/finds":
                return self._json({"fields": app.s["find_fields"], "rows": app.finds()})
            if u.path == "/api/day":
                return self._json(app.day_state())
            if u.path == "/api/db/data":
                return self._json(app.db_data())
            if u.path == "/api/ping":
                return self._json({"ok": True})
            if u.path == "/api/events":
                return self._events(app)
        except ValueError as exc:
            return self._json({"error": str(exc)})
        except Exception as exc:
            return self._unexpected(exc)
        return self._send(404, "{}")

    def _events(self, app):
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Connection", "close")
        self.end_headers()
        self.close_connection = True
        q = app.subscribe()
        try:
            self._sse("state", app.snapshot())
            while not self.server.closing.is_set():
                try:
                    kind, data = q.get(timeout=10)
                except queue.Empty:
                    self.wfile.write(b": keep-alive\n\n")
                    self.wfile.flush()
                    continue
                self._sse(kind, data)
        except (OSError, ValueError):
            pass
        finally:
            app.unsubscribe(q)

    def _sse(self, kind, data):
        self.wfile.write(("event: %s\ndata: %s\n\n" % (kind, json.dumps(data, separators=(",", ":")))).encode("utf-8"))
        self.wfile.flush()

    def do_POST(self):
        u = urlparse(self.path)
        if not self._host_ok() or not self._token_ok({}):
            return self._json({"error": "forbidden"}, 403)
        try:
            n = int(self.headers.get("Content-Length") or 0)
            body = json.loads(self.rfile.read(n).decode("utf-8") or "{}") if n else {}
        except ValueError:
            return self._json({"error": "bad request"}, 400)
        app = self.server.app
        app.active = time.time()
        act = u.path[len("/api/"):] if u.path.startswith("/api/") else ""
        try:
            if act == "settings":
                app.update_settings(body)
            elif act == "view":
                app.s["view"] = body.get("view", app.s["view"])
                if "ui" in body:
                    app.s["ui"] = body["ui"]
                app.save(later=True)
                return self._json({"ok": True})
            elif act == "crs":
                with app.lock:
                    if body.get("code"):
                        res = lookup_crs(body["code"], app.s["crs_cache"])
                        app.s.update(crs=res["code"], crs_name=res["name"], crs_def=res["def"])
                    else:
                        app.s.update(crs="", crs_name="", crs_def="")
                app.save()
                return self._json({"ok": True, "settings": app.public()})
            elif act == "project/new":
                app.new_project(body.get("folder"), body.get("name"), bool(body.get("empty")))
            elif act == "project/open":
                path = body.get("path")
                if not path:
                    p = native_dialog("project", app.s.get("out_dir"))
                    if p is None:
                        return self._json({"error": "no file dialog here - type the path"})
                    if not p:
                        return self._json({"ok": True, "cancelled": True})
                    path = p[0]
                app.open_project(path)
            elif act == "project/restore":
                app.restore(str(body.get("path") or ""), str(body.get("folder") or ""))
            elif act == "sheet/save":
                return self._json({"ok": True, "warn": app.sheet_save(body.get("n"), body.get("values"))})
            elif act == "sheet/fields":
                app.sheet_fields(body.get("fields"), body.get("finds"))
            elif act == "finds/save":
                app.find_save(str(body.get("id") or ""), body.get("values"))
            elif act == "table/save":
                return self._json({"ok": True, "path": app.write_table("finds" if body.get("what") == "finds" else "features")})
            elif act == "day/end":
                return self._json({"ok": True, "res": app.day_end()})
            elif act == "stake/aim":
                return self._json({"ok": True, "s": app.stake_aim(body.get("name"))})
            elif act == "stake/measure":
                return self._json({"ok": True, "s": app.stake_measure()})
            elif act == "stake/done":
                return self._json(dict(app.stake_done(), ok=True))
            elif act == "project/close":
                app.close_project()
            elif act == "instrument/use":
                app.use_instrument(body.get("name") or "")
            elif act == "instrument/save":
                app.save_instrument(body.get("name"))
            elif act == "instrument/file":
                path, write = body.get("path"), bool(body.get("write"))
                if not path:
                    p = native_dialog("inssave" if write else "instrument", os.path.join(app.s["out_dir"], resolve_name(app.s["instrument"]) + INSTRUMENT_EXT) if write else app.s["out_dir"])
                    if p is None:
                        return self._json({"error": "no file dialog here - type the path"})
                    if not p:
                        return self._json({"ok": True, "cancelled": True})
                    path = p[0]
                return self._json({"ok": True, "name": app.instrument_file(path, write), "path": path})
            elif act == "instrument/remove":
                app.remove_instrument(body.get("name"))
            elif act == "nextpt":
                return self._json({"ok": True, "next_pt": app.next_point(body)})
            elif act == "fixed/import":
                path = body.get("path")
                if not path:
                    p = native_dialog("dataset", app.s.get("out_dir"))
                    if p is None:
                        return self._json({"error": "no file dialog here - type the path"})
                    if not p:
                        return self._json({"ok": True, "cancelled": True})
                    path = p[0]
                return self._json({"ok": True, "points": read_fixed(path, app.s), "name": os.path.basename(path)})
            elif act == "fixed/save":
                return self._json({"ok": True, "path": app.save_fixed()})
            elif act == "heights":
                return self._json({"ok": True, "r": app.fix_heights(body.get("row"), body.get("scope"), body.get("count"), body.get("was"), body.get("should"), bool(body.get("dry")))})
            elif act == "start":
                if body:
                    app.update_settings(body)
                app.start()
            elif act == "stop":
                app.stop()
            elif act == "dataset/open":
                path = body.get("path")
                if not path:
                    p = native_dialog("dataset", app.s.get("out_dir"))
                    if p is None:
                        return self._json({"error": "no file dialog here - type the path"})
                    if not p:
                        return self._json({"ok": True, "cancelled": True})
                    path = p[0]
                app.open_dataset(path)
            elif act == "dataset/close":
                app.close_dataset()
            elif act == "dataset/new":
                app.new_dataset(body.get("folder"), body.get("name"))
            elif act == "edit/geom":
                return self._json({"ok": True, "msg": app.edit_geom(body.get("rows"), body.get("name"), body.get("code"))})
            elif act == "colors/layer":
                app.set_layer_color(body.get("layer"), body.get("color"))
            elif act == "db/config":
                app.db_config(body.get("cfg"), body.get("password"), bool(body.get("remember")))
                return self._json({"ok": True, "db": app.db_state()})
            elif act == "db/browse":
                p = native_dialog("table", os.path.dirname((app.s.get("db") or {}).get("path") or "") or app.s.get("out_dir"))
                if p is None:
                    return self._json({"error": "no file dialog here - type the path"})
                return self._json({"ok": True, "path": p[0] if p else ""})
            elif act == "db/tables":
                return self._json({"ok": True, "tables": app.db_tables()})
            elif act == "db/load":
                app.db_load()
                return self._json({"ok": True, "db": app.db_state()})
            elif act == "db/clear":
                app.db_clear()
            elif act == "edit/delete":
                return self._json({"ok": True, "msg": app.delete_rows(body.get("rows"), body.get("what") or "")})
            elif act == "measure":
                return self._json({"ok": True, "msg": app.measure_remote()})
            elif act == "remote/test":
                return self._json({"ok": True, "msg": app.remote_test()})
            elif act == "station/wait":
                app._st_wait = "stake" if app.stake else False
            elif act == "station/keep":
                app._st_ok = True
            elif act == "station/measure":
                return self._json({"ok": True, "m": app.station_measure()})
            elif act == "station/check":
                return self._json({"ok": True, "c": app.station_check()})
            elif act == "station/compute":
                return self._json({"ok": True, "r": app.station_compute(body.get("points") or [], body.get("hi"))})
            elif act == "station/set":
                return self._json({"ok": True, "st": app.station_set(body.get("name"), body.get("st") or {}, bool(body.get("push")), body.get("points") or [])})
            elif act == "edit/codesfrom":
                path = body.get("path")
                if not path:
                    p = native_dialog("dataset", app.dataset.folder if app.dataset else app.s.get("out_dir"))
                    if p is None:
                        return self._json({"error": "no file dialog here - type the path"})
                    if not p:
                        return self._json({"ok": True, "cancelled": True})
                    path = p[0]
                return self._json({"ok": True, "msg": app.codes_from(path)})
            elif act == "edit/move":
                return self._json({"ok": True, "msg": app.move_points(body.get("moves"))})
            elif act == "edit/addvertex":
                msg, row = app.add_vertex(body.get("run"), body.get("pos"), body.get("x"), body.get("y"), body.get("z"))
                return self._json({"ok": True, "msg": msg, "row": row})
            elif act == "edit":
                return self._json({"ok": True, "msg": app.edit_point(body.get("row"), body, body.get("was"))})
            elif act == "undo":
                return self._json({"ok": True, "msg": app.undo()})
            elif act == "layers/add":
                paths = body.get("paths")
                if not paths:
                    paths = native_dialog("data", app.s.get("out_dir"))
                    if paths is None:
                        return self._json({"error": "no file dialog here - type the path"})
                added = app.add_layers(paths)
                return self._json({"ok": True, "added": added})
            elif act == "layers/update":
                app.update_layer(body.get("id"), body)
            elif act == "browse":
                p = native_dialog(body.get("kind", "folder"), body.get("start", ""))
                if p is None:
                    return self._json({"error": "no file dialog here - type the path"})
                return self._json({"path": p[0] if p else ""})
            elif act == "export":
                if "cols" in body:
                    app.update_settings({"export_cols": body["cols"]})
                if body.get("fmt") == "csv":
                    d = app.dataset
                    if not d:
                        raise ValueError("nothing to export yet")
                    target = body.get("path")
                    if not target:
                        p = native_dialog("csvsave", os.path.join(d.folder, os.path.basename(d.csv_path)))
                        if p is None:
                            return self._json({"error": "no file dialog here - the point list is " + d.csv_path})
                        if not p:
                            return self._json({"ok": True, "cancelled": True})
                        target = p[0]
                    if not target.lower().endswith(".csv"):
                        target += ".csv"
                    app._csv_target = target
                path = app.export(body.get("fmt"))
                return self._json({"ok": True, "path": path})
            elif act == "ports/find":
                app.find_port()
            elif act == "ports/find/stop":
                app.stop_find()
            elif act == "pyserial/install":
                return self._json({"ok": True, "msg": install_pyserial()})
            elif act == "master/set":
                path = body.get("path")
                if path is None:
                    kind = "save" if body.get("create") else "master"
                    p = native_dialog(kind, os.path.dirname(app.s.get("master") or "") or app.s.get("out_dir"))
                    if p is None:
                        return self._json({"error": "no file dialog here - type the path"})
                    if not p:
                        return self._json({"ok": True, "cancelled": True})
                    path = p[0]
                app.set_master(path, create=bool(body.get("create")))
            elif act == "master/transfer":
                return self._json({"ok": True, "msg": app.transfer()})
            elif act == "cad/settings":
                path = body.get("path")
                if path is None:
                    p = native_dialog("cad", os.path.dirname(app.s.get("cad_settings") or "") or app.s.get("out_dir"))
                    if p is None:
                        return self._json({"error": "no file dialog here - type the path"})
                    if not p:
                        return self._json({"ok": True, "cancelled": True})
                    path = p[0]
                if path and not os.path.isfile(path):
                    raise ValueError("file not found: %s" % path)
                app.s["cad_settings"] = path
                app.save()
                app.publish("dataset", app.snapshot())
            elif act == "web/inspect":
                return self._json({"ok": True, "res": app.web_inspect(body.get("url"), body.get("kind", "auto"))})
            elif act == "web/add":
                added = app.web_add(body.get("url"), body.get("kind"), body.get("names") or [], body.get("bbox"))
                return self._json({"ok": True, "added": added})
            elif act == "web/refresh":
                app.web_refresh(body.get("id"), body.get("bbox"))
            elif act == "open":
                d = app.dataset
                open_in_explorer(config_dir() if body.get("what") == "settings" else d.folder if d else app.s["out_dir"])
            elif act == "quit":
                self._json({"ok": True})
                threading.Thread(target=_shutdown, args=(self.server,), daemon=True).start()
                return
            else:
                return self._json({"error": "unknown action"}, 404)
        except ValueError as exc:
            return self._json({"error": str(exc)})
        except Exception as exc:
            if isinstance(exc, OSError) and not isinstance(exc, ConnectionError):
                return self._json({"error": "file problem: %s" % exc})
            return self._unexpected(exc)
        return self._json({"ok": True})


def _shutdown(server):
    time.sleep(0.3)
    server.app.stop()
    server.app.save()
    server.closing.set()
    server.shutdown()


def _instance_file():
    return os.path.join(config_dir(), "instance.json")


def _running_instance():
    try:
        with open(_instance_file(), "r", encoding="utf-8") as fh:
            inst = json.load(fh)
        s = socket.create_connection(("127.0.0.1", inst["port"]), timeout=1)
        s.sendall(("GET /api/ping?t=%s HTTP/1.0\r\nHost: 127.0.0.1\r\n\r\n" % inst["token"]).encode())
        ok = b" 200 " in s.recv(64)
        s.close()
        return "http://127.0.0.1:%d/?t=%s" % (inst["port"], inst["token"]) if ok else None
    except Exception:
        return None


def main(argv=None):
    ap = argparse.ArgumentParser(prog="AS4Field",
                                 description="The ArchSurv field plan in the browser. Without options the window opens.")
    ap.add_argument("--no-window", action="store_true", help="start, but do not open a window")
    ap.add_argument("--ui-port", type=int, default=DEFAULT_UI_PORT, help="local port of the window (default %(default)s)")
    ap.add_argument("--version", action="version", version="AS4Field %s" % AS4FV_VERSION)
    args = ap.parse_args(argv)
    settings_path = os.path.join(config_dir(), "settings.json")
    url = _running_instance()
    if url and not args.no_window:
        print("AS4Field is already running - showing its window.")
        open_window(url)
        return 0
    app = App(load_settings(settings_path), settings_path)
    app.load_db_file()
    token = secrets.token_urlsafe(18)
    server = None
    for port in [args.ui_port] + list(range(args.ui_port + 1, args.ui_port + 20)) + [0]:
        try:
            server = UiServer(("127.0.0.1", port), app, token)
            break
        except OSError:
            continue
    port = server.server_address[1]
    url = "http://127.0.0.1:%d/?t=%s" % (port, token)
    try:
        os.makedirs(config_dir(), exist_ok=True)
        with open(_instance_file(), "w", encoding="utf-8") as fh:
            json.dump({"port": port, "token": token, "pid": os.getpid()}, fh)
    except OSError:
        pass
    print("AS4Field %s" % AS4FV_VERSION)
    print("Window: %s" % url)
    print("Keep this console open while measuring. Ctrl+C or the power button in the window ends AS4Field.")
    if not args.no_window:
        open_window(url)
    try:
        server.serve_forever(poll_interval=0.3)
    except KeyboardInterrupt:
        pass
    finally:
        app.stop()
        app.save()
        server.closing.set()
        try:
            os.remove(_instance_file())
        except OSError:
            pass
    print("AS4Field ended.")
    return 0


# -------------------------------------------------------------------------
# The page: HTML, CSS and JavaScript in one piece, nothing from the internet
# (map tiles excepted, and only if a map is switched on)
# -------------------------------------------------------------------------
FAVICON = base64.b64decode('iVBORw0KGgoAAAANSUhEUgAAAQAAAAEACAYAAABccqhmAABI+klEQVR4Xu2dB5xcVfXHb3tlZnvJpgAJJYAsGIFQAiRsKgaJNJ0lpJBCSEgEAUG67I4VQbCgAgGRXnYQBSIgLVlAehRQFlH4C0pP2z4zr9z7/5z73oQEEzJvZnZ2XnK/nw8fWnZ2XrnnnnvK7yCkUCgUCoVCoVAoFAqFQqFQKBQKhUKhUCgUCoVCoVAoFAqFQqFQKBQKhUKhUCgUCoVCoVAoFAqFQqFQKBQKhUKhUCgUCoVCoVAoFAqFQqFQKBQKhUKhUCgUCoVCoVAoFAqFQqFQKBQKhUKhUCgUCoVCocgSgVFLC8nyDysUisGkpaWFCCEw/FXQhRsTdDCvS6FQFBMwIMDCP++H5q46QP6zMgI7DMrlCxmw88NXnjb/9O9PW7DkqS8vXProlLkLYeHizP8LBPbWP0K179KqnW8kS15bghLYRW3KE9gRUAYgRMRiMRqPx/nUuYvHG5HIJWakbEK0snoaZcZFCCHR0bFvZjUHQcjFftM+PQiJp0ndXtfRhX8+BjVjF7WsZEE+SBE+lAEIEY2NjQIhxIjGfogwFo5tW+n+Pofp+lcnzlxwaCLRzMFIBL6kRLP8EfeDN3+BrN5eXL3HXWj+qi+i+CRHGYHtG2UAQkIs1ubt/vMXzzcikQmubQuMsS4Qwoxpph4xzwUvwDcSwUgkXNQiCLrvpXdQqvM5FK2voDV7PoBmP9UojUCT8gS2V5QBCAc40fi6GDt2rEYpO0cIAZ6ABCNEHNsSVNNmTJ55yhgwEjl5AR3wUXHOU723I6sPYb1iV9qw58P6SY/thdonOSjWFtyzUJQ8ygCEgFgsRlA8zmsaD5yp6Uajv/tnnh2kAgXT9AiLlrXC5eTmBSAOGQH+9ycSIt35GpwIsFEx0h3R+DCa9djuKNHseQmK7Qr1QEsfDAt67IwZUc00LtvS18UYE9e2OGXsGN8LEMG9ACxQ6yqKnj83SayeXyFMKbKSFo7U7U7r90qgpnkmakWioDUHikFHGYASB3Z/cOvr6ndaRjV9tOs4HBb8Z7+2QAi8AJ2aZZdALCCny2qd6CIksL3hgxUouW4dYpqOrB4blzUcSPf7zg0yZdjaCr8ql2yDogRRBqCUaWkhiUSCTzhh9nDCtIsF5xD42+LiwwhR17a5ZugnHjl7/oREIuEG9gIwFqgNEXT3UR8Iu/86xEy4OwTZvS6u3HkOPePt30ojAH9GGYHtAmUASphYRwcsdhGpqvi2bpo1nHPuxf22DMQGKWMsGin/Lvy5nGIBzd4O765753rUv34dIowggQiyeh1cufM8dvrfL/NqBJAKCm4HKFeuVIGKv9ZWcfhxJw+vbKh/jTJWK+T6//xnJpDgGFPR29k56al7bn4avADwBgJdJhQGNWOXLuu4Elfvfh5K97gIw4InDqIa4xveXsKXH7ActQiG4tgJ9NmKkkJ5ACWK3P0xFhV1NRfphlG3rd1/IwIhSgk1y6OXNTU1Md8LCGboX4dPwcjt/PCXKLl+HaIM3hOBEKfIdTip2PlasuivzXLxq2rBUKMMQAkCNf2wazfNOXU01bV5DgT+4CyeBRAgdGyb67oxVdttnymyLqCtLauf3Ugcc9TGKbpzyrsi1XUjIjoYEI4gACBcjAjDpGrn2+ipq09UhULhJtiLoSgqpm5cSplW4Rf+ZL+LYywgUUAQOVMG8RKJ4N/7dT8W0PX2tSi1oVfGApAQYGEQtxEiTMfVI+9ic58bLwuFlCcQSrJ/qRRFIXNmnzzz1DFmZdlquYC9c3+gZyWE4JQyku7v/cpjt97wcE6xACj8iWNOl735U1y589nISUIswQv+QUBCixCR7HrL/c8LR6Lff+1DWS0IBUOK0KA8gBKFRY1vUU1jEJIPuvgzYIIR1vSLNokFBKMjIY0O6VtzC7J6vSPApx9OkJ3kOFo7mu5yyAMo1jZEVQuGD2UASojMLj1l1mlTNV2fB9V9kN/P5StuEguYoI3aM+b1CASs5/fLf+1bxr/G7d4HEDMJEkKmIiSYEGT1ubis/iC60xErUOyhITJ+oKTFQoMyACWELPmFhh9Tu4wQigSU5+YJ7NlUM77p1QW8HvzzZJMQ4rTr/RaU7nYQIVjGAjYaAUyR1ePiaN0hdMQXV6CTV9Yj1IqUEQgHygCUCJl236p99p+uG+YEJ4/d/9O16WUENE0fN3XuaXNy6hQEdaAWQex3n+hATv9jiJoYIfypF+B5AhSlexxcPuwQVjP859IL2LcVDEWguIWi+KgHVCJkyna7KoY8bpiRidIAbKHmPzBCcMIYcSzrP91r/rvfsw880Ot/RvbeQKYwaMFzR+MhX3gIcRcMwJY2DwdRg4mu977rXrdPi/dzMn2Y/e9SFBXlAZQAsPtD3n9dtOarumEUbvHL3RkT13VdzTBHRqqGnQjx+1gsYF2ALP0VxH3tt4+j5LrHkRbBm8UCPoUh13Jx9S6XsWUdLfLnYuodK2WUARh8pNhH08mL63VNvzznTr7PA/r8BRearl2097HHVvixgIDe3yqCVi+3eX/vjYh/nmvPCXLTLqoc2UpOfXmRPEIsflkb/Nus2BLKAAwyGbEPXUcLjEhk7621++YDHCW463ItEtl7ZP2I0/1YQLBnH5/oSkPS/c9HRHLtP5BmbsULgEIhMAK2Q2p3W05OffEktPwgWxmB0iTYS6AoNBvFPgjTTobFn2vOf1tgIQh3HMGodiZ4G9BmHOx3YYESUFXY3CXS3T9DCIoMtnK296oFKcIUkepRv2SnPnuINAJq3kDJoQzAILJR7KNuxDd10zzAdRy5Ww/IV8IYc+5yphu76LpYKGMBQXsEZEBPYN7znzbRv/YdRDSvPHhLQBWSawvEIvWoavcVbP6fD5bHAWUESoqA50BF4YABH3ExPragvqK64hVCyfBs2n3zREDtDnfd99zO/v3/1HbjBq+2L0CUPpMRWPrG5bhmtwugBgDBVr9VhItYlIrUhvfdd588EP3+lE9UyXDpMDC7jWKbxGJyiIeIlBlnabo+Iut23/yQXoCm67uIKDsXYyxiseZg74BsEkJINgn1r+va2CS0VTBFdr+LzZqd2MiJt6Pjb6lD956kBEZLBOUBDA6yv37sjJPrGobVvUYYG1aE3T8DdPRBL0/K6uk84om7b3ulpaUFQ2Aw61uxsUnonzfgql0WgWTY53sBcLXCQWY1Q93/fdh54oLj0Rv3WojzrccRFEUhmPVXFIRYLCZ3/7qGmm8wwxhepN0/AxaCc90wIyxaPhe+x6ostQY2R2A3+dFPUaozhTDdeixg42/FDKU6HVQ+/Ggy5cd3oS//zJBBRVUtOKgoA1BkfLEPftiJs0YRSs6FyHy2Yh+FAiNMbNsShLLZR5548p7t8bgbaLCobPhBGP32yA7h9N6NmPG/5cFbAoyA1euQql1OpHtM/43SFhx8lAEoMh37emf/ssqKb+i6WcE937/YRzEYJsI13WiI1NSAgGjwUl2/VRh3rbkWWX3ZX4P0BLodXDZ0NlnyyqlSVkwVCg0axX7xdmygTTYe50fMiI2sHD7sr4SQGn/K12A8B1j0ApyBdLpvwhM33/AypCUDCYhCLGBVK6Fj5q3C5cOPkJoBWaUxIXVIBciL8d6PF/Lr97tZCYwODsoDKCK+zDcqq6+LM12v5V5v/WAsfgByf4IyajCsXZzTYFHwAtrjDu774NswVdjLBm6lLmAzMtqCFJGK4TeR0/42VwmMDg6D9fLtcPhiH3zy7PkHmGWVL+Qq9VVgfC8AW2k7ffgTN13318DSYX5GgJ3x9p9Q5U5HbbsuYBMEF4gwKS/Gez6Yx68fc4fUFoSJxIqioDyAohGD3ySYZi5jmp6X1FcBgVgADBMxKSbfg88NPExECoYILFJdv4Z8PxJbnly0RaBakDsgMEpJWcONaNZjX5SLXwmMFg3lARSBjVJfs0872CiPPoOEYFvppx8UICBIKCXJ3p5jn7z9Nw/m6gWQM956mFSMmI7svm3XBWzuCXCQGxNWzxvu2o7p6LZp/1HVgsVBeQBFILOrMlO7gDGm+0KfJQUhBOmGAePFcaKtLfuiIMCTDUPYSt6A3LQMLQa6OKhPdlIcmzX70Lp9HkaxFcOUwGhxUAZggIHdNB6Pi6Y586ZTpp1oW7kLfQ4U3nhxm1NNP6Bp1oJjoMsv0GBRaPIRArsbvnu/SHW+iPSyzcVDs8ETGHVwtL6RDdvnJjT955VoX4SVtuDAogzAAOPv/sLUy8+ijAXbGYsMwQRHotHvj54+3Ug0NgaTI5etwgkXpTp/gpxUbrkNqBFI9zioauTRdI+jfykLhaS2YECPQpE1ygAMIP7uzyfNWTSZamwy7LID1u6bLyAg6thQHPSlXYeOOgXqFaRYSbY0Q3WgIO6bf/i9SG54HrGtyoZ9PmAEkl0OrhgxFwaSeNWCKyG/WNLGM6yomzpwgGIOaPLhoxYue94wIwcXTOhzoBBIYEqwa9kff7juvS+8ev/9Xf6vyq5S0G8VJov/MovUjL4DOeksC4O2iIv0cio2vP0999p9L1OFQgND9hZeEQi5e2IsJp2y6CTdMA52HNst2d0/A0ZYSoeZxtAhNcMWeQKiwb0A/ub994n+dS9uXTYsC4Qgso042nAxnf/nL8tCISUmUnCUARgg/LM/MzT9PDmdQ4RDI1+qeXEuKNUuHNs0A6TDYNZftu8JeAoEtcdTwupajjCFC8/tDssv4hDQG8B1e7axRS9PyMwoyO0DFVtC3cwBIDPkY9r802cz3TiwpM/+n8UfACwQ/6dRRdJ+FD77VRxHnnjoe8/eJ3o/+ZfsFBQgJZYDslDIFkgvrxTR+utRrK3c+5RwGNMwoAxA4cGJthhvjMV0xti3Cv/xA4u/0jF3Uj949oEHevz+hewNALQYtK6i6I/LNuB0z08R0TDUG+b8rTPpwbKGfUjtPqfLVuQ29d4WCmUACkzm7L9TtOZ0putjBkLme6CQI8UZg/bAv21Y98lK2Ml99eCArJLioc6Gdx5AyfUff654aHYQxB2BjcrT0LRby1DMEyfN7kcVn4cyAIVFLpimWKycMu1CaPXHcJYNEVwI17Htb61esaI/1iz1AoPv3iAvBrt04qvvo3TXNd48wRyPAQC0GLsWjCLfi+x+wNekHLnyAgqCMgAFxB+5JbSy2vlMN4a5rpyhFwoDIBByma4TN2099cRtNzzhKxdBADA3mkE8FLyAD29E/Ws/zNsLkEFUjLBecS4ad1XEEydVXkC+KANQILwFE+OTZi0cxTTte4JD1i88uz+Gxeo4rpVOQT+A6OjoyNNw+V7A3VM/FnbvTYiCbFieXoCTgjHkY8j+R83e6GUo8kIZgALR0QFSX1hQxubrhlnNBYfdM89FVBzk2V8zCLedx1beedNTEPkPpAy0NWCXhh6Bzv/ehFLrO7ctIb4NwAsgBGG9fKn8k3JQSTjucamiDEAh8Hf/w4+dOYIZ+lLXsXmxhT7zARwV17GTlmP/CBZURrkobyAW0IwIunPa/0m9AFIAL8Du59io2p8uevXrMuPQJtQ7nAfq5hUAb8FgUVFf823diAzl3KsBLsBHDzjy7K/pxLGs+1feuvypwLqA2yIBv0Jgt+dfN6JUZw/CbNsS4p8PjBsjyCw/U/6x13MIUio2ogxAnmRkvifNXrg3oexUx0oXXeY7L8BFd21OOL5xYNxpX0L89uP+Layee2R5cD6xAIQosvsgJTiOLXi2SdYFxNo+ZzSZ4vNQBiBP/GCZYLp2vmYYFXCeHpiFVHgykX87lWp75JZfQ+Qf0pi5R/63hpQQF5j0rfkVSnXaCMEA1FyLg+CjOFQH6qKsIS5/ZWMseKpSIVEGIA8yu//42OxGqhkzS77bb3Okp+LYdn9vXy9E/geORLMLg0TsW454Fdl9f0RaFMqDc1+0UB0IXoBecQRb+MxhygvIHWUA8kdEysou0DU9KryXOixnf840HbuWddeziTvezGgX5H87Pg8snN4PW5HVm/7cgcLZAGqmRgVD0YbLUCxGlReQG8oA5Ii3YFrFlLlLp+pGZJbc/eF8Gg4EjAdz7HRff1/P1WC0AqsBB0WOExME/XbCqyjZ9RDSTHj3cj9uQHWg3c+RWTsdRb85QXkBuaEMQI54kllYMA2fTxlj/oSfUCAQ5P0Zdhz3V88k7uiAyH+g6cC54o8TQ6mPr0TpHvA28n3/BNKiiJWP8DICKhYQmHwfwA6JFMyMx/mRsxZOoprW5JSy1Nf/IggmxEmn+7rWrbu2KLt/BhkLEMS5afxzKNW1QsYC8vECZEYgyZFZeTxduHoKihOuREOCoQxADvjuMo5GzcsoyHznGtAeBARC0PGHOXfveOH+e96ByH9Rdv8MG72ATy6HScH510twiAUQHKk6Q/YtNeYRXNwBUQYgIJlg2dRTTvsqZfqRDsh8ZzUQsyQQBMQ/bWu929P7A9j9414irXh86gW8gNLdTyMtml8sAFKKMJ3YrPwKW/DcoSoWEAxlAIIhh2aMnj7aIEz7HrjSwX58cIGzP2EMO7bz68cTt/3H0/uLD3Dkfwt4XgAXqbXfR05/Ok8vQOqtIb1C55H6b8vfpmIBWROqF3iwyYh9jGyYNFnT9TEgox2a3R/GfxFK7HTqv50f/vtKOQEokQi++GHEua9vCHUQOT0T3wtwbxz3JEpuaEdaBAqDcs8IICFjASRSeSxb9Pw41IqEqg7Mjtwe4I6JTJWNHTtW05nWCqO0woTAMJhUw5yLu1585JHuWFtb7mIfIMiBEMordgBTf5DA3O67GXEbPi6P+gkZSxTIqNKEXr1Afr+YHMaq2AbheosHkUyqrHa/sYu1SOSQ0EX+CSXpZPKdng3dV0mpr9dfD1SJl9ntj4zN/+LRi898+phl57w4bcGyy+GR5OQJyIEfCPPrv3Q36vv4T9IL8MqocwXqAgQ2q2aiOSv38z5fdQpuC2UAsgO3tbXxpuOOq6aafr5w3VBJ0UDkn1CG7XT6yud+f/snUuoLWnUD4OkdIGRWRuNGpGw84uJgqID88oLTrwRPICcjIL0AJES659c5twZsBGMkXI7MmkpWtcv31EzB7FAGIAtA6gtjLGjlkJmaYYx0uZvPxJviAmIfhBA7lXynL9V5d6Z/IciX8MaFN7tTZy88VtOME6xkv805d13bcohunDM+tqARBqAGNgIwTgy6ET98+XGRXP8q0nIcJ/Yp0gtAWmQSevOAYTIjgJQX8HkoA7BtcGPj66Jp3rxqXTfOh6EZgcdfDyKyOYFSbDv2j55PJNZ37Ct38iDu/8bYBzVNGfsQQsDED8qFwIwyWlYZBfnzXGTEPAnxFUv6Rbrzp/lr/IEXwDkyq6pofeMP5W1vGcSbHwKUAdgGmbO/js2leiSyG3ed0ET+fZlvbFvpV7SPjVvk7t/cHGz3b2uTZcLVjWNnaYZ5wKYdj9BN6Dq2oJTNmThzwaHQShxorDgQn+gNEnn71XtF37o3EDNhpmKg77g5giA3LbBeOQctfOYgFEdCxQK2jjIAnwcsGDj7z5kzmmr6t+WEH9nLHh5AmDSdTl3xyCPXpP1zfKDdH4KFkPlgjJ21hTlfkA7gTGOGbpqw19LgTUVYyNHij53SJ9JdV0t9MmgWzhlvthkyqyk1G06RsmFerEGxBUL1MhebGAS+MBY6Kwehzxru1fyG4mXK7P6WZb3Wvf6j+70hHwF3fygUisd53ZhDTtYisPvb4rN1D3AUsC2LM12bftSsefuDtxDYCwBxT/ACPnrpHtG/9h+ImTQvLwBDLCApsF5+Cjr50T3l56uMwBZRBmArgLvc1hbjh89cOIJp2ine7h+y+4Uxtm3nRzkO+ZBVj2PmzCnDhF6SmRm4NaC/AJtlLQjFcvMCQDz0gUU9wuq6ygtceLUGuQGxAIejaF0Vrdl5sfIC1BEgMOAuQ+Q/amotmmHuwoUbqt0fin7sZOpl95037vVlvgOdq2WhEMZiCDYX6qaxF4w421r7LngFUBehmZGvTptf8xXQSYABqYFuesL3At57/k6RXP8PRI38vAAw1g54AZVzUeyBkVKiPNfKxe0Y5QFsAS9V1swnzzx1jGYYc2TDT5jO/t7uiTm3r2pvb3diOUT+IVgIA05101wiIPOxLTAWoIOMMTkNdlzInGzrRzbHjwWsWNKP0z3Lpahyvl4AtzmK1g+l9XueI+se9m0NxfGtmCgDsAU2Cn2WmedpTI/CdIvQnP1B5psxaiVTL6//+19+50f+A9XZe01CSIwor72Qaca+MOJsWz0PEAuAY5KmG0dPnbf4mJxiAf64L6frrXtQakM3IozmLh4qk50EOSmBjYqZaMFTQ1AzcZUXsDnKAHyGTKHMtDkL92OUnujYVqhkvmHEl8u5bVmpS1avXi2L7AMim4QOO2FOg8b0s7nrZH39ECMlYH2YdqlsNpKqSQGAXTqGCLr7+A9EsvvnCDMOjkyAT/iMUwETTyyBIrXDqFF7lix/6FBewKYoA7BlBNUjFzNNL4MW2lDt/p7Q5yMr77jpUTBmQRt2Mrt/WXnkdKbpkPnI+vrBS3BtizPGDmw6ecERsKADZwQgFgCtPe+3XS7SG96TQ0XzUVzxjQA2qpagWNsw+fkqFrARZQA2IbNgjpw59wDM6Ne93R8HC2YNMpwLzB3rt2C0/Kq/rNk45GTWwlGaYZwbZPfPAIclQqluRiKXQwwho56U9Zfwxn1RtCLej6z+BxEzoC4gdy9A1gVALKC2ntZ/8XQvI6C8gAzKAGwBM1LewpimQZHLlv5/KQJ5f8Y0aqdSDz52641/kEM+moOd/TOxD80wv6kZZiWHstqAdQ8bMwKGecSISPV0GQvwWo+zR8YCMHK7/v4D0bfmg/xHiyOCXBthPXoGmv3wcBSD5xqqfq4BI9iD2Y7J7P4T5yw4lOna0VDiGqa8PwTNXcdxrLQFIl+B6/I37v4zT9mXavR0T+Y896pHSKESys6VoqMBW49lLKDlSYbu+NqH2O5ZLsuD8zHG8hhguyg6pI5UjVosswtt6t0HlAHwkC7q9OnTDV2PXEOpFPoMT+RfjvfWieNYj62888a/+Is5UOR/Y+bDjJ6r6UYUJnoG3f0zeF6AJXTTPHLyvMXH5ZQRQKvkLu30f3KnzAhgzZP+yh3wAgTWKr1YgBwtnqOi0XaEMgAIbWz4sep3Oko3zYNDJvYhd3/Hti3k2t/JY/d3m048+QtM105yrEJlPjDSmH7JuHGxSOBYQCYjcPPEf4n+9b9CmgHvau5HMvACuMVxtG44rfviN71Yg4oFKAPw6VQcwnTjXCz7W8ID5P0p0wl3nLsfveXG1bns/hn0qqpWBiPOvIUWIHD3v8iMgGNz3TAOqtizphm8gKaWlmABVSnxLbCb/GQ5SnZ2FmC0uNcpaJTPR7EVw2QswNc33FHZ4Q1Apt136ilLvq4bZpOM/IdI5lsO+HTs/mTnhu9Lme+Ab7Ivcy6+vGDpVF03TnJl1WPhRpxBERXR2RlNTU2sPahhkaO/EUG3THpHpLvvlIIh+XgBGzMCdcNp/R6ny1gAdCLuwOzQF5/Z/cdMm1bGNHZRMJ2MwcdrxdUxd5z7nrrvrn9B5D+o1JcPeD2nU8aQyKv8dnO8ugBbaLpxkL7rXl/36wKCvXO+F0A6P7wOJdf3IUzzGC3uVwe6FkwWXopO+F3Djh4LCPYwtjPAJQXXtGHEbnM1w9wfXNaQ7f7Ysa1kKmVdlcuj8aS+Eu6kWQuPpLr+VRn7KODu/ykYEaZd0tjYqEOHYaDjhe8F2HdO/JtIdf+2IBkBry6ggQzdZ4mMBcR23FjAjmwA8ESEuBS70PTTvKh/XsfeogIVikzXQed/efudN74C3XdBq/4y4h1GJPKdgRpxlokFME1vHHHI+BngdvvVhtmTiQVseP86lOpK5e0FQPbLtQQxKr26gLYdtzpwhzUAmbN/zRcPnsd0/UA3RFJf4MjCVCI7lepOrd/wc+8oE6z7LjPibMqcRbOZrk91bNsdSO8HPptRLQ7HrVy9AHT3lNdFuqsN0TzrAj6NBTSwyl1Ok7GAHbQ6cMc0AKCO09bGD/3qzKGMsTjUz4YpGiwHfGoadhz7lqcfTPw7h/HeGxt1mKafCxmygbx+6QW4jqsZ5n4Nw0c2w4ILnBFACXlyIF0f/xylu6FJCGIB2XsR/4vMCCC9ahma+fhQrzpwx6sL2CENQCyRkGIXlXXVZ+oRc4TLeajO/kTKfKc+THX1/siT+grWdZeR+po4e+ExmmnsV5y6B9D6FELTzMWgHdje2gqFStmfueQ4MU7s9558DTm9T8rR4iKPuoCMF1BWP5RVD/OmCbVM3OHWww53wbJNtTnGD5k+vZIyNofbjsAhygXD2Z9Shl3Huf7p39/xYVNrKw044NOT+Z4xI2ro5uUIYy2fbTRbpF4AKAgbxrippyyWCy5wLACGirbHHdT534tQuteSxT35IHsELCHMqmUo9tAQ1DrR3dF6BHY4A+C9dFhUj9j9Qt0wR8HuDzI2+bxHRUSe/a10qqe/u/s2MGYQyAzy+2HICQQL64aMWqxHI/u5zsCe/T8LrFiqsW9C8DWwgnBmtHjq139FVs+znhcgG5Zyw2sV5jg6ZBdWP3KR5wWsClasFHLys6DhQ5aTTo0tHqnVmqsJwnV+q3ko7oNU+9E0murrv/ixm6/9EUT+YWJPgMcgr3PMmDHR4QdP+Jumabty1xXFNIDQt0Aoxen+5MzHb72+LdbWRgN1LYLWYKLZpYtXT8dVuz7sqwfnY8A5IhpGVvd/nfcfGoMSp3chAX1Q4aoIzZV8blzoiMVicgHgKG7RmF4fROyiBPDO/pb1Ee6zrvfGe8cC7X6w+0MGYegB40DmfDe3yItf3nsp+IsxZTTe2BQrT8TkNWRvgMHgwTix5WP/hJKdKxErwFBRN+0is2YXWn/kuTKwCArFOwg7zIVm2l0PmzVrFNP0Zidk7b5w9oed07HSP3k08Zv1maNM9u8pZD5ifGwsVsV07VzOXSniWXRkRsB1ddP8woiRNcfmFAvwyneF6N/wC3+0eG6A2pHgLqIGQ3oZxnp0PIrFqKwLCGKUQswOYwAy7a6VRuV5mqGXgysamocMw/gIhRbb/3Q7fTd4u39Ame+Yl/moi9aexTRzNw6xjzz6/fNCeCkBZmjfGhfLoVMQhopCk1BP+59EsvONwKPF4dwHC58ZBEVqqeDWu6j3w3OdpHMCgkpFzzAGMK7hZYcwAJkOuabYvP2Jpi/2S15Dc+0CY44JwU46fdWLd9zRndHty/a1k9ffFuNNJ83bFTPtglykvgoJxtDA5IDy0NjySM182SnYFKhTUMgmocS5SdS/7lIp9pHNKUIufOEgqmNk1lLhWu+gvk/Oc9f8fX/n6hFXo+V7dHln/x3j/A+EZhHkg7/7E6O87Duapuv5iF0UHRD7oJTYaeuV91965rpcxnuvWoXk7q9FIrN004jmIvU1EMC8Aca0b0FKcuLEgG53wh8t/pux94nkhpeQHgXx0C3HRDZd+JEaJoTzEUquvdTtfmd/56cjrkK3TOqUOoQ7oEzYdm8AMg0vE5pn7091dpwndVW4dteBRmAk4OzPuXN7R0eHlTnKZPt7wWC0t7e640+au5cGZ38HZL4HP+3p9Qg4gpnG6KraobNy0A7c2MorrM7rEHe2cEsyO76GUaSaCdf+CCXXt7ipd8c4Vw/7AVp+UBdqWcnkwm/G4EVkfV+3F7Z7A5DJNZdVVMVhln0+CtPFRkp9UUbTyf6/vfd/667PZcSXZzCwiEbLL9J0s7aUMh/yqM250PTIpWNnnFwfOCMAi7ZFEP7m/Xeg5NqVUi9AegH+GZ8wDDs+4u4a1LeuxbXWj3GuavguuubANRt3/PgkZ0dc+Bm2awOQaXiZdsriIwnVvgLz7Qay4WUAwOAmu657YUd7ojcmF3P2wSnp/bS18YkzFxzKmH6yY6VLy/vxMgLciERG1dRVLvEyAgEVhNEqAtWBItV1re/CO3LhmzUwW3CDSK2/0un5zwHOT4d9F12z15odfcf/LNu1AYDdH5RoCGWtlDEStt2faRpyLOvpx2++/pGcpb4wFkY0spQZmuGPOCspMEbYtR3BGJt3+LHHVvhdjdknKOOTvLqAj1Y/IvrWvYHK63UkxHqR2nCF0/v+l9yfNJyPrj/g/Y0LP9sdvwURJGJU/n07Zru9uMzuT3beezIz9Eny7B+ekl8JhKNtx/olOMo5Dvlwp86a/0XKtK+V7oBTTLhrg4LwnmV1I872FYSDvJciM1ocWesvE33rljuptV9yr2q4AF37xf/KhQ+9HtkufJmijFEURxzhhCv/vh0T5EaHijZPeYbqpnYBIeG6TDnkQ9Og6u+pj1Y/d78/4DOnF5EYke9TxspLOfOBMcGu4wpGtTNgJiHUOLQE2XkTEMBD2L3+wHvdn9QvQdfs9d5mCz+bsl5Y+CubGCx/WPh1z0wdMeSNqVfXrRx/vGeNt89W4XCtjCxpamphMJjiqAVLT9VNc7LjOAMqdlFopPKly5GTTn8vl8h/Rh1o6vzFJ+qmeawDDT+lnfnAUJnIdL0hWhmd6Umbe2XbAZAKwigmqJz9Bzt+0IU/qd0pf2j8kPq/Tbmc1OFXyRDzHFTGvoOaEEMonvOchFJmuzQA7V5OGVJNp8qQWajafZFLQerLSj/wxG03PJ5JYwZ5idravB4BQthSHBLvB/oDoEBJ141LDp+5cEQi0ZbDEE9Q+cVuVsKom+74/sJveG3yZZHdzFdJjX4BIrier0lbpEI7oO4ikDKDauxAR5NQsN0ZADmNNh7nk+eeGmOGMTZ8Z3+BuesinkpdncsbBNcP3s+UuQsPoJROBFXeEt/9M2BIUWq60VBmaHMgNdcEBUyFJnPGhwUNC39lU329v/BxrRHHlAwX3Y6DHCEQFwwbBONadj6KQe2IFF4J6pmUNIW/wYMJqONA5D8WK9eNyA9D8uJvxDv7g9Cn9ccap/eZXCL/mbqHtGX3CSRsGK0bJHU4mEDBArQnE6YtG3/MMTXt7XEZ4S/Qd/KCe/4Zv+axqVX1r045JzJMX03rzDhmZDjvdhxhy/FjEAuAlmAiUpyTKu2wukVHfAXhOEdt25cXsF0ZgFhzgsDub5bVL9YMY7QbrrM/DCRBrm33plN954Fcdy4vPkTRwXA8c89t/xQuv41oDMrbcgogDgLE5VAXYI4qH7brt8BwSfm2/PAWPiRVcMKteWysXPhsBHqF1ulXY0ZG8i7bEdYmC39TwBxoBKFq7ULpBcRkE1ahjNKgk+/NLSVwItHMRx8yvRJTejbsJGGa7usP+YBxWs+133XLPzLTinO5wR0d+8oX1LKse0AwB3bWXD5nMIBnBiXCCOOFY6fGqhLNMvuRz/eXCx9dNS4y5LUpZ7Kdal6htfrV2KC78i7bFRb/dMffEhgRkeSc1uqH1yw+/OvbWyxguzEAGbGL3RpHzdEMYxdf6SafF6eYgLGSQz7sZN+l8ML7Nf85ASpBYEBW3n7jKiuVesgvgsrJmAwCGFqVNd0YUTuidpn0AgJXB0qksz/0T9PK6v8y+dT6r1S8jGv0X2Cd7sq75cIHKTg4EmTxjgiEKEa0Sj8LXT9W82MB2wXbhwGQMt8xfvDxc+uopp/viV1k8VxLBLn76zpxbee3T95164vwwud6BMjgGxDOrfTVsvU/RMhYgGzX18+eOnPhCJnVgNRe9sDiR6i1UXNr7QfoMPNGopFGsenCD9IJK2MBLseV+rjaPcwZMhbgHStCT5CbWrLEmptlu2tNdfQyXTdGQcdboAc8uAiCMbat9For3XmFF8gMNuRjS0gD0tJC7Pfebnds+ykoLPJFUMIA4dx1mW40CJMthKxGzD/WZIlAKEZQvMMS/e5jIukiYXFb7vhBFv6mQFkmZAQqNIhNoO3FCwi9AfDELtp40+xFOxOmLwLpaRDPyPJFGXSkzLemEdey7lx5553vSmMWjxdky25CiLS3tzvcsa4NUx+EB5QIO0JjxtIJs2cP9/UPA7yvnmKS83/d1/Eu6z2sESgJzr3dF7yApMtJpXZ43aNHHutnBELvBQS4oaWJdHWh4YWSUzVdi3KY8pNf0KiYeCO+0la3zcUvoJItsFT259Aej7tCCPx+f+d9tm29RhnDYfEC/JQg101jhKlXyiGesVhb9obdK9yhXQte7XS77WsQnPYDdFJuESEQNilBVeQC+Y69nsjdoJQIoTYAmd3/qJPnfYGZxre560LDT/YvySDj7/7YsazlK29d/jbo9gUd8LkNRHNzM+lIJCzkuPeAsIh/Og4FGdEQSulpTTNOrvcqHIPUBSQ4BALtN5M3uZ32R0gn0izkfPHSC3CgLuDQmkcnHCUbhdrC7QWE2gBkdn9kRs9mulHGPRcvLAZAEEwxjPjqXt/5E9ipC3H2/yxSPLSlhaztW/crEBahlMFMvYIcMYqAzAjohjlCH1J9howFgLhptshQYIz0Llm9VnQ7v8TUG4KY7Y9v2QuAWAClpJq2yoxALNzVgdnfzBIjs/tPnnnKGErZXK/dNTzXk+n4c23r5hcevPvjZr+IaQBus4BYwOpEoovb7m8JhWNAHrtgkfHqAmzBGF02eebMoRALgGef9ddo9dz09L/SN/JOuxNrBfAC+qUXMK5m9+hRYa8OzP5GlhiZ3V8rKztLM4yoL3YRkt1fgM4fsVLJD7v7N/xK7v6J5vx2pixiAYjjO6xU8gNCqVcZFw4wiJgy3RhCjaqlEAsIVCMBbrpoIX2nvfAxTzl3Ia0AXgC4mTpFpIKcKT1OzwsIJaE0AJka+UmzFo2lTI95Qp+DL3SZLbADyx5412p9PpF4v9krdx2I3T+DgN/x2O3XfeJazo2UMhl/yPb7DjbwbDnoBejGsgknQEZARvizf3db47IQOP1KZ6u73l6DWAG8AMgI1Bhfrl11xPFhzghkfxNLEGawSxnTKkpZ7OJ/EEIQQoltp9d09264F4JafrnrgCIFN6GxhqNfOVbqPfgOofICuMs1XR8Sqa48zasODKAXIFV9YqRv2WufoDRfgaMUYgF5GkAhsEEQNrVF8sGF1AsInwFoaZGR8kkzF+3LNOMoX+Y7NNcBQz4Ipch1nB88n0isj8Wai7MQIYDW7HkBtmPfQZkWpiYhqR0IdQGEkPlNx82r9r2AAEe+Roh8YOu93h/z9dZaRAnJKyOAMBX9riCV7Ki6h4+YGFYvIDQLJ0OL/w9aRPsB01g0ZLs/p4xRx0p39PatXy6r/gKO+MoHP86A+/qTN9jp1HpfIzEk51csOwV1M7KbOaTsPN8LyP79hfLdVU20p/nlN0WvfReOEkiJ5tRx+enBSnBcpjFUq10UVi8g+xtYAmSEPqfMXTRDM4zj3NAN+cBCcM6dVPp7zycSSdm+XNxgHIexYs/ec+vbjuNcE6bCIBl4Q0hWB2KE5zY2NZUH9gImTpR1Ac4GfgvvtNMIywExuRtAjKnocwQpY5Mr/nDooWH0AkJlAPwqOawZ5sUg9JlnRreoZIZ8OLbz2mO333C3t/s357cD5UDmHlr962+201YvjBzPaxEUFYxd6BQ0zJHDd/sCROCDdQqCF5CIka4Zz6wWve5dOEL9QSJ5ACmcMsb0YZHvedWB4coIhMYAZHb/SbMWTiCUjnVtO3Qy34Br21fImBHU/A8CGdnt9nvuecd1rOsJlAcPbAaioHhegCt0TT978ilLdoIu0ECdgn6wzllv/Zz32GlE8qwc9TsFSQWbUvPA4eNkH0eIqgMH5SXMAVkjD2q/eiTyY0qpLrJRfC0RPpX6SrU/fuv19+Qy4LOQZPoNrGTnL23b6g9XLEC2CkvtQIrxLAhuQqFT1vfHk/WiXTOefUX0uPfhKANXMj9PDLyAKCO0np0ftlhA9jduEIm1tcnIvzbqg69ouj7OH+8dmk4s2GO466aFZV8sh3wEHPFVaDKyYeAFcMtuk7GAUHkBMFLMEYSxsybMXjy8Pd4KCzj4u9yZ/qnoLYAXABkB0Auo0o+tfvDwCVJCPCReQPCbVnxw4vXXRWMspjNdvyQrAZcSQoDMt2YQ27ZWPXr7Dc/mIvQ5kHT39f7AsaykX0ade0CsuMgeASNi7hQx2GLZKdgWoFOwOeFCdeC6rzz3kttt3ys7/FCeXgAXApczQmu1U8PUcFXyBgCi1nCuGh6t+6qmGYc4TrjO/lgIzG3bcRznx/lKfRWSjBfwfOL2t1zOH2S6HjIvAMlpQkRqB06tCjxZONEhJcPcNemrRZ8DYiH51QX4egG4msVq7z9knDQyIfACSt0AYBjxNTYWq2IavaQUh1t+HrD7M8MgtmM/8OSty1e2tLRA3j+/82YB8Y8iuK+n64eOZfX4rdRh8QJANYhrpjmybuTos73JwgHqAmCBohbcdezzf+W99oPYgFbpvKoDMXKFIBVaFA2JXBiWWEBJG4CmlhY55KImWrPAMCMHwCjpEA349GS+Lbs71Z/6fim2KYMxAv3BP7fd/qrrOPcyppFwxQKQ7BGglH0DZgrCZgFtFlnbSPACEBL2mvSPRZ/tggBB1j+7RTARva4gFXRqze8O2s/TDiztNVbSBsAP7iDKtJO4yx0IoMGuWvJ/CQEP3tJ0g1rp9K1P3X3TX8GYFVjso0AkYA1ggd3rHMe2wtRSDUZVdgpqxpCyCnMBbBbNQfQC/FhA91eff8ntcf4oYwHw7HJFBqgEJ+V6GR5e7tUFbKxdLU1K2gBkxB+E4I9pus4oYxrTNFryf+k60UzDsNKpd9NW6hcQ+JtYolF2zwtoJo/+5voXbSt1O9MgFpBnQKyIYCRkXYBmRM5pis0bBrMhEAqgF+B7AWi9+0PeZ0MsIF8vADICgpTTGdUPHjKm1KsDWRGfVWC8h4lQd8/aHxGMywhlu7uCO1jk+5AGGCJNP7e7+lueuufmf03yG5gG+LfmC06n0z/TNHM2Rlj3qwPzXAzFAENdgKsZxlC9PHo6iIHHYh0kAY5NNvhewHocf6H+2aaH8IjIcaLfcSG1l82PbxEuOKnQGK6NQLWi1y1YooTgAYccaMENQdFSZhLRUacuvccwo82OXfIjxTdFYIKR67hrrK7uA59ou+UD3NqKs1ZXhmh9c8Kt+v2hE/W9Kp7wvYDc1wb0HVIkkMPd9L/7xnfPeP4lKEH2Ao+lRUl7AJuAIcILFWwQuS6kcm6hyXw/+DsMKoUNqtC/YyBJbUheSuvY0ZiQcl9GO/eFUDygLsDVTbNBcL4UY3wpFI9l6wRkUnZdJyTa656b+Ds63Py66HMgKJibFyD7DAXH5ZrG6swzEUZzSzW3EoaHqygSGS9g+qnfuEePRJptK+3ifFzh4gIqS4hz55P+zp792xO3fNSCEIlnG3vxvYDaR46YRncrexQWcE7VhRk8LwAJy+3n/9d7yPrjXnwD0o4yJlBClHQQUDEo4HQyfYVjWWlfZi0sdQFej4BhDjXKo9+AO9cRZI5AJhbwHFvJ11mP4UgBMgKu4KRSL8MNkdZSrQ5UBkCxEb86EK+888bVjuPez7SwqQZh4tq2oIwtnjpz5gjZKRg0IxBvd/B65yIOPQLQxZGPgnJmpmA5O7r2vkP38eoCAmQoioAyAIrNyCjuctu+0nXcNA5SWDP4YC4E1wyjAYGCMFQHtnmj0rPC9wLWznjmL6LffRGXs8JUB1Zq5XhoxJ8pKIuPSgZlABSbAXUBEAt4/LblLztWeiXT9DANFfXnCDiCadppUkG4uRnmxWS/6DJ1AV1OnPfbfX5GII9jEEwT4gJXsJm1fzikEXnTikpm3ZXMF1GUDhkvIGVZP3Zc18q7Nqa4ZKYJDY3UVC6FegZfdj07Mp2CRz3zhOh0npOxgHwUhCEjwDknlawcN5hny1hAIoCi8QCjDIDif8h4Ae13/GYVt6wVML0Yyq/DcquwEJ5eAKaLvtR0XLUvux7MC4BOwV7n5yINQft8C88wQWkOoiFfr/n9Qbugk7zR7aVwP0viSyhKj4595dkZp2zrVsFhJmcAN3qwwVAdyLlmGsMbdh9xdmAFYb9TsHPaMyvcdak/YBN0E/Moj4ZIgsM5qdFryNDod+SBYt/SiAUoA6DYIonmZhgtjlalulZY6dRDDLyAfBpliowcLw7ThBhbeujMmUOhUzDQruvFApBY61wBtf35d3PKWADH5WyWzAiAF1ACGQFlABRbBUaLo0TCddL25a7rlnoHxmch3kxBvaFSr1ooJwt7UmzZ4ccCNtz27Iuiy1mFI1I7MPciHlkdyAWpgroAY7EXVgzwfQYIZQAUW8XT3Rf4yff+9ZxrWatpyDICCDoFwQswtLOa5kGnYIK3tAR458ELSCDXXZO8TPTZHJHs7ceWAS/AFaiCnVbz4GH7eRmBwY0FlEwvAKSeVq1CpKGhA2a6q2VZEKAaHu5lwl/MgdNZIhZrpolEu5Meudd51Hb+hLHsFAwF0IUlOwV1c6huudCZd0lHB6gGZdklkPECcPyZ+heaVpGhkcl5dQp6PQIurdHLUI97GsLoLLRyFfQb5O5Z5Em+Jq1QSGWWQn2YYqvkdJ839ggsXPaoFolMC1+nIEGuY3/Sta5rzHO/v22NH9XPbtH5PQI1D0/4MhtlPOT/bO7rBioLGUYi6ax13+geu+Hkl/+LwCuRA0yLTwl4ABBdxmLK7PkHa9HKPVzbdgnmud9gxUa4ICCaiZFw028/88Qjb731VtoPZgUytpm6ACuZ+jXV9Wl+i3NY7rT0AnQjMrSiFp2JEP6O7BRsbs7u+3/qBfyp7tmm39Hhka+LZB56AV4swCU1xhCxa1kLakGL0b5QF5ClV1JgBvUpws4C1/N0x7+HG9VVf9ENs4G7oMVQ4Kvc0cEYWanU83Zf6vgJe++8Jh5vFWB0g9yWjBfw5YXLHtIjkekhm80gMHgBtvPBmnc/3nf144luOVcuW52GjBfwyPjpbPfow8gpQKcgeAH9Tm/f6g1fSJ761w8RtAsNghcwqB6A7JlPJNxp85d8Dya9WOmUhRBiWT8YxbbxBEncSFn5OMzR5fF4fEEs1kETiWCFPRu9gHTqOs00jw6fF8BdzTR3qtml9gyE0A9iiQRNZFvclPEClq94oraGrWRDzEki6XApJZ4L4AVAXUClVhHdq+KMJEYXo7YAsYkCMmh77UYFmnmLxjKz7DkkBARDZPFJAa9P4eEJkwjRl+zuPPzIvXd7A/5jQJFS7Muas50PbXpMj0SPlNOZc10ExUeqNHPO19g9fQc8fvdNH268N9ngewHVKw47UtutbKVfHJibAfCeiMAMI550+5y3+vfr/Npz/0GtLdmrGBWI3C+gMFBE9Z8QSjUoOlGLf8CAueSI6XqlHq24EBZ+ZkcPgFQ56ujosJx0ulXw0FQGZ5AKwuBpIlOD1EiwycLNCVlIVP6meIn3OX/zewRyvwmZ6sBqrZwM0U+RPQKtxa8LGJTdFib9gus/efaiE6IVFfe5rhOmnSSsgIUF1Zx0Mtl/DAwqyTyHIBcEntsdL7ygjd5p92c1wzxQxgLC5AXIjIDzQbKr56D2tps/lteebSwAcvY4zmUsYFfzftjD8+rsy2QE+uw14h+dB6w7ufixgMHwAODczxsbG3U9YvxIpf+KBgYvi1Aa0TR2RVNTE/O1FQNtAuAFvPXII2krZX3f99rCBOauyw3T3MmoiC6TegGJRPZrwBf02DD9mUdEp/MyNinMAQhkQDcjEwuoMxrEiLL50guY2JT99ykARf1lQGZ804hDJixmmrE3dG2FaAcJNXCfHcd2dd08SN9tn9lwFAg0TgtKiqA6UAj85B3/etCx7Fco0/IrkS0ykHN2HegUJPP3PvzYCuh5CHb09GcK9jm/RK6Q8wXzvASCLCFwhXZq5Q3jatHEdrcAn5k1xTYAcvcfM21aVGPaZUJwGZhRFBEhZP6PMHrBqKYmMwFNMsECr/6u2e64tnWVjGYV8evnDciGQaegYe6y614jztt0U8oK7M0U3DDlmXvctamH8tcOxFhYLqd1xu5sD3a6px0YYMZhnhTVAEAUGVz+oTuP/jbVtDqY6JKX8qoiMOAFuK7j6oa5z+iRe54GbjCMLQvyQRmVnfdffqbNttIdlLGwdQrCYFGBNbZk/KxZNYlEwE7BVatg3XC3y7lO1u/JRZsPmAiLC1KtnV5xy8F1vmpQUXbGohkAmfZrbRWTZi0cxSg7V3BZpFaUi1RsDowsF5wLputngRvsjy0L8iwEdApCRoC7/IoQPkZPL0DThxq0fAEURcU6AmgHTmp3ICDYmU49wddbq7HJaN6dglAXUGvsou1qLi6mF1A0A9ABNxhjwQz9Embo5SDhHND1VBQKzwvguhnZY9QXdvp2rrEAMOrvv7juLiudelkqCOfTLltkQDWIcy40Q79o8ilLdvIUhAOsB+gUPHZ1v7s+eamwXR7IfG4RjIUN48XZGZVXNdYWywsoigHw0k3N7sS5pzVphrEwZKmj7RLQ/OcQDKPaGU0nzdsVMgKZ0uwsEasQIh0dCYs77nX5y2YVGaka5HLdNOsZRfP9o1D260FWByK8YfrzfxJd9l/y1gsA42O5AlfpI9jBtbOL5QVkf8F5AC8XGAFD1+OUUDhv5nlmUhQATzxT12uMSOTSXIqD2uNxF4KK69e9f5dtp/9OGQuVFwBGS2YEmDZvfGzBkHavLTf7oxDM+4M8YI99pbBcGCWW52MBqyQEKdPOK79+bH0xvIABNwCxtjYKL9c6ozqm6XpTyJpItmtkWtC2ONX1WU1zFx7kCWYE2AWhmq45QVavWNHvpqyfYJjQGSIwQjBanOtGZM9ouflNGCYai7VlvyYyPQJT/tzmdlrtOJJ/XYCwZSxgpPaFqFcXMMAZgewvNjdw4+uvi2NmLa3RDf27YcsY7QBASlBomhGJ6Ob5sKBlrCYAcoQ7NByJ/ntty/MCBlPgIigYQ12ALQihcxqbmsr9kfQB7oFXvov7+E2iIHUBGAREBYmyJejHe1eg1gTkWQN8n2AMqAEAawq7v2WKRXokuqcq+S09MELUsdOcMO2YafOWHAELAI5rAb6piDU3k8duv72P29Y1mBBpVAL8/CCDwQsQmmHsOmK3vWGmIBxXs18X2OsRWNdO7uHrpBeQb2EUQRYXtE4fXTuu4SzZIuwdNQaEAftgcCUhsjrhpJN2YYSd44arZnyHAkp6KWNRwtglsADkWPMAZLQD+9f2JqxU8j+U0vzSYkVGFqdwUBDWl42ZNq3Mu56sd12viSfe7jhrU98VKSnsk+eOjbFwIRbAllb99kvVKCanCeX5mVtmwAwARIjhOiJm7WLNNIdzUQhpZcVA4MUCbFfT9S9PnnPaTP8sHMwLiCXIM3+8c4PL+eXeTM0Q4VcHMk0f2TBs1KycvACBcEWfeI73y05BnHddABQG1egj6O6VAxoLGBADALt/ezzujIvNGU01drZj2dwfNa0oVTzhEKLr+qVjZ8yINja+HkgLP+H/+a4NfW2OZa0jFEZqhcgOyMEnAlHNuPBw6BEI6gWgFvxe8/NJd23qYpHmBakLQBx6BNj5ZXceOlRmBIIoGmfJgBiATK95ZXmFLPrx60MGxIVRFAZZIuw4rh4x962tGXG6VxwUICLuNxa99Ifb1jmOdQ1ke8Ugqt0Gxb9+qAvYvXz08BPAeAUqkfY7BTunP/dH3uO8KDsFeX5zBITFOa01hhs7G16PwAB0ChbcAGR6zI88eeFhTDfmqrN/eJCdcq4LJcLnTI6dspPvBWT9jmR2zd5/bLjCTqX+RYkcqRWa04CMBUCDmk6/DRmB9tbW4J2CEE7odX6GuPSo8nv4slFICFLO5pf/Zv8haOLEgscCsn64WYKh6Ad6/SMR4wpCCA1hz/iODDTJcD0a2ZmVR+aDF9AUsC4Ads3nn08kucMTRNMhIzAoctc54XlBQjci+w0fuVezrA5sCtAoBZ2CooVsuPbpe9116T/iCMkvFgBxNNvlpE7f1di78jLpZRQ4I1BQAwByy/DS7HTQ+GY9Eh3vurarev3DBcRqHMvilOlnjD9x1u5Q7RekOKg9DrumwF3rN/zC6k/+m5CQxQLkFs5hmtDSxlhMnzgxYHUgdArCNKEuezmCSEDe8VA5TYjjam1Bxb2H7pkpPirUW1WwD4LUBxT9jJ0aq6KadplwOTSe5+kDKQYBqEYVmmkOi1ZXXRC8OAh2zVb6woN3f+w46SsoZaHyAvxYgADRlOHRGukFBaoLmASCHi0k8u/043xd+sWCdArKlKBWpg8z5nrvQ+G0AwtmAOAmwc2q26XuAt2M7OlCt194tOIUmwAlsk46zRnT5k8++dRDoJErSHFQe7vXI9Czvvv3Vjr5sYwFhEw3BCIXmqYt20Q6LVsEdAp+uGR1v/uxfa5IOemCzBRMc46rtPPkZGE5U7Awa7cwBgCKfhIJ9/CTTtmDMn2p60Dar0CfrRgMpH4gZZquRYwrULDKQOlFQ4+A5wU43/eqA0MUDJSxABuOQWO03fZull5AW4C6iEyPwLF/foZ3u88XQkEYcS5IuRbBQ40L5LEiAdOE8qcgBiAzdrksGv2BpuvVnBeiGkoxmGQahTTTbJocqToBDHwQL8CrqRe4pm/9cse2QDUoVJ2CckAFRphSrVVqB8akXkD2iw70AuAI3Je+WqRB+yLvlAAVKZeTan1O/UPjm6SRgVkFeZK3Acik/abMWzJR182ToK5cBf62I0A0QzMuH3/MMTUBVYQFVAcmEgkrnU4vBy8gTHVBfkaAa4ax58g9hx4jFYSD9AjAAkUteN2UZx8Qay3ICEBKNHcFYYALhKOMinr2I9TSxFBMlmxnb5S2QL4GQKb9pk8/02CUXgwB3/A4eoptIV1hzrlhRvaIDNnlGzItGCAtlmhrlu3Fqc6Pb7JT6ddBQThMqkHeYUYIqunneNWRARcceAEYIacrfZVIQil8nl4AhoyA49JqbVzNEc6JXvFRfo1CeRkAeBngpXDqksfpMDbacVTabztDBgQdGybqnDnlpLl7rVrVmn1aEHvThJ594IEe13WuzPf9LzaZjIBmmIdU1gz/mh8LyH7NgBfAW0jnV55/infajxagU1COdkGEYFKrX17bMroStTbm1S6c/cX8L7h9IuJQMUUN7SJI+3n11IrtDDi7C6ZrDTRa8SMoTgtyfZk5Av/89xv3OJb1BmVavsUxRUdwIQzDWAoZAVBEDuR2gxeAkHA+ti/kPVYagWZIPmBEIKZAa/Td8IThs6AEOx/RkJwNgKyTjsf5sF33nmdEyvZ3uRrvtb0CXoANaUFdmzF59qIJfm482wCUnCPwbnt7ynGcq2V5a4hulJ8REJquH6bvsc/XA3cK+hmBrhOefUX08Qd8LyC/WAC4UhwJXK99Rw4TkRWIucUCcjQAXrffwccfX6dr+kVS6APlOCpZEQZAwZ0zxjTdNGC8diBg14RYgP3vN263U6lXZEYg29HcJYDcwhESBJFzRo+ebuQwTEXOZ3Y/SX7f7bb6EIgm5VMXAYNFoUS4UhvBGvU53i3KLRbAcrm/sVgHTiQQqq0bcaFumDvZVioNGZOtfpZ/Bzc9A0JEBP48aNTn8h0ybCkMuukOs+mHC9h8Nv19W9qMMv8/j40qu3B3CejmyC+69cBU5tn4940QSkFI9N0cnpdYtQrR9vb21ORd9vylGY3eyF0X3hdnm1Fj/wF+3veEZ7bll8h78eD7y1kI8Hf4hYFdEOxihI2cx1h5wTraeVzitbqVR/wMj668RHTbaSQ+Z81sGxdRQolOdt72H906ORmADK7D12FKkR6JGnIxb+H3eFkB745v9s8QMpCLwF8ImQediZVu+p8zBmRTNhqVfC7fS/Zu6SXMDLv4rDHJ/Lv3az/zy6Gdbouv4v9+Sc/6feaC4OfzvJxt4TVnfXqzM81am60K/5lxIaRoIFSycZen06nkS/0odSUsuAQ4oQG+rawOlG/83LtTyb5ZlLLDmKZHtiYSvem74r073ruSyTJlIl+bNZv5D2fTa5FhePlMBILJwLJBEf5rljfa+0jM7HTK5a77nbfeeiTd0tpK4oGbnBJc5u3ffv/HbllqCtu1bByyA93CT4EvRTFzP0h22W/0X+v9j0Rgs7a1NRuIoxacvlQzI0MFTFng/H+PFBzCgxyyA9jl3BbcO/8I7ia5a9muI9KZX0iIwJxjAcLhHN4++eC9R0UIgd0HjDDEpPz/Bv8KY6kcjpDngMj/l/FF4J/5p0dOgjHhmAsiPPVamE0Ef54Ir2NNziryfy8igkK0FX4eZmpjsFhwdbKkg2CB4VoJIkJgjrGAv2MKH0U0QuA7Z74EvPfkU+8IvoT3ChJEYAfw5lHICakY52WQs0FwxxbYi0QJx7UF5xaMyEAcnhEFfTyIM3FHcFs4ThruN2Y4ih3yZ/fDtzra29sd34Lk8sJlzDYdF5uzW0VZxbG6oVfCA808041gARlIQbi0Q9x23TTCjitc7Aok4DHCC+LC9+YE/h2GHXH5nTCBn4HQncCUMIYpotxxbWZGqhmj5ZhAJDK74y8mhEMpc7K/7+nHb1n+BFS9eoG3HABBjzji5W37DzH3rVtCYPfMvLMBkCuAYmy92Xt/1/HP/VWe//NuOlIosiPLvXOr5Pvzg0eex1Vvhyrw9ef5eXnvOE1NLQxNzOGZrIKfWYUaGhpy2Uk28sknn+BNPwP+PYdvkwefufhc7sVgI5/FZ/H+I9xbuKcTJ07k8XgcnlVez8v/eYxaWnBTlrvwRjb7npt/6a29R5n3wbuORpzr82no6BAJjPOM3vuDROWibco2i/I5TOQyvqBQKBQKhUKhUCgUCoVCoVAoFAqFQqFQKBQKhUKhUCgUCoVCoVAoFAqFQqFQKBQKhUKhUCgUCoVCoVAoFAqFQqFQKBQKhUKhUCgUCoVCoVAoFAqFQqFQKBQKhUKhUCgUCoVCoVAoFAqFQqFQKBQKhWJA+X97TWbocKo/CgAAAABJRU5ErkJggg==')  # the AS4 logo, 256 px square (sharp in the taskbar)

PAGE = r"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>AS4Field</title>
<link rel="icon" href="/favicon.png" type="image/png" sizes="256x256">
<link rel="apple-touch-icon" href="/favicon.png">
<style>
:root{
  --bg:#f3f4f6; --panel:#ffffff; --panel2:#f7f8fa; --line:#e3e6eb; --line2:#d3d8df;
  --text:#111827; --muted:#545c69; --faint:#7b8391;
  --accent:#0d7a6f; --accent-2:#0a6359; --accent-soft:#e3f3f0; --on-accent:#fff;
  --warn:#a85800; --warn-soft:#fdf0d8; --err:#b42318; --err-soft:#fde5e3; --ok:#0f7a3d;
  --violet:#6d3fd6; --violet-soft:#efe9fd; --blue:#1d5fd1; --blue-soft:#e6eefc; --amber:#b56f00; --amber-soft:#fdf0d8;
  --plan-bg:#fbfbf9; --plan-grid:rgba(17,24,39,.07); --plan-fg:#1f2937; --plan-halo:rgba(255,255,255,.85); --plan-hl:#f59e0b;
  --c-feature:#0d7a6f; --c-sample:#1d5fd1; --c-find:#c27c00; --c-trench:#c0392b; --c-section:#7a3fd6; --c-other:#8a94a3;
  --shadow:0 1px 2px rgba(16,24,40,.06),0 2px 8px rgba(16,24,40,.06);
  --sans:"Segoe UI Variable Text","Segoe UI",-apple-system,BlinkMacSystemFont,"Helvetica Neue",Roboto,Arial,sans-serif;
  --mono:"Cascadia Mono","SF Mono",Menlo,Consolas,"Roboto Mono",monospace;
}
[data-theme="dark"]{
  --bg:#0e1114; --panel:#161a1f; --panel2:#1b2026; --line:#262c34; --line2:#333b45;
  --text:#e7e9ec; --muted:#a9b1bb; --faint:#7d8692;
  --accent:#2bc4b0; --accent-2:#5fd8c7; --accent-soft:#11302c; --on-accent:#05211d;
  --warn:#f0b04a; --warn-soft:#2e2412; --err:#ff7a6e; --err-soft:#33171a; --ok:#4ad07f;
  --violet:#b19cff; --violet-soft:#231c3a; --blue:#7fb0ff; --blue-soft:#14223a; --amber:#f0b04a; --amber-soft:#2e2412;
  --plan-bg:#101317; --plan-grid:rgba(231,233,236,.06); --plan-fg:#e7e9ec; --plan-halo:rgba(16,19,23,.85); --plan-hl:#fbbf24;
  --c-feature:#2bc4b0; --c-sample:#7fb0ff; --c-find:#f0b04a; --c-trench:#ff7a6e; --c-section:#b19cff; --c-other:#7d8794;
  --shadow:0 1px 2px rgba(0,0,0,.5),0 4px 14px rgba(0,0,0,.3);
}
*{box-sizing:border-box}
html,body{height:100%;margin:0}
body{background:var(--bg);color:var(--text);font:14px/1.45 var(--sans);-webkit-font-smoothing:antialiased;overflow:hidden}
button,input,select{font:inherit;color:inherit}
button:focus-visible,summary:focus-visible{outline:2px solid var(--accent);outline-offset:-2px}
.mono{font-family:var(--mono);font-variant-numeric:tabular-nums}
.muted{color:var(--muted)}
.hidden{display:none!important}
.wait{pointer-events:none}

.top{height:54px;display:flex;align-items:center;gap:14px;padding:0 14px;background:var(--panel);border-bottom:1px solid var(--line);position:relative;z-index:6}
.brand{display:flex;align-items:center;gap:9px;font-weight:700;font-size:15.5px;white-space:nowrap}
.brand img{height:26px;width:auto;display:block}
.brand small{font-weight:500;color:var(--faint);font-size:12px}
.pill{display:inline-flex;align-items:center;gap:8px;padding:5px 12px;border-radius:999px;background:var(--panel2);border:1px solid var(--line);font-size:13px;min-width:0;max-width:40vw;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.dot{width:9px;height:9px;border-radius:50%;background:var(--faint);flex:none}
.st-listening .dot{background:var(--ok);animation:pulse 1.8s infinite}
.st-connecting .dot,.st-reconnecting .dot{background:var(--warn);animation:blink 1s infinite}
.st-error .dot{background:var(--err)} .st-finished .dot{background:var(--blue)}
@keyframes pulse{0%{box-shadow:0 0 0 0 rgba(34,170,90,.45)}70%{box-shadow:0 0 0 9px rgba(34,170,90,0)}100%{box-shadow:0 0 0 0 rgba(34,170,90,0)}}
@keyframes blink{50%{opacity:.35}}
.file{font-size:13px;color:var(--muted);white-space:nowrap;overflow:hidden;text-overflow:ellipsis;min-width:0}
.file b{color:var(--text);font-weight:600}
.spacer{flex:1}
.iconbtn{width:36px;height:36px;display:grid;place-items:center;border-radius:10px;border:1px solid var(--line);background:var(--panel);cursor:pointer;flex:none}
.iconbtn:hover{background:var(--panel2)}
.iconbtn svg{width:18px;height:18px}
.iconbtn.on{background:var(--accent-soft);border-color:transparent;color:var(--accent)}
.iconbtn:disabled{opacity:.4;cursor:default}

.layout{display:grid;grid-template-columns:360px 1fr;height:calc(100% - 54px)}
.layout.noside{grid-template-columns:0 1fr}
.side{border-right:1px solid var(--line);background:var(--panel);display:flex;flex-direction:column;min-height:0;overflow:hidden}
.tabs{display:flex;gap:4px;padding:10px 12px 0}
.tabs button{flex:1;border:0;background:transparent;padding:8px 2px;border-radius:9px 9px 0 0;cursor:pointer;color:var(--muted);font-weight:600;font-size:13px;border-bottom:2px solid transparent;white-space:nowrap}
.tabs button.on{color:var(--text);border-bottom-color:var(--accent)}
.side-scroll{overflow:auto;padding:10px;display:flex;flex-direction:column;gap:6px;flex:1;border-top:1px solid var(--line)}
.side-scroll>*{flex:none}
.side-foot{padding:10px;border-top:1px solid var(--line)}
.card{background:var(--panel2);border:1px solid var(--line);border-radius:12px}
.card-h{display:flex;align-items:center}
.g-b{flex:1;min-width:0;min-height:42px;display:flex;align-items:center;gap:8px;padding:0 12px 0 9px;border:0;border-radius:11px;background:transparent;cursor:pointer;text-align:left}
.g-b:hover{background:var(--bg)}
.g-b svg{width:16px;height:16px;flex:none;color:var(--faint)}
.card.open .g-b svg{transform:rotate(90deg)}
.g-t{font-weight:650;font-size:13.5px;white-space:nowrap}
.g-s{flex:1;min-width:0;text-align:right;color:var(--muted);font-size:12.5px;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.g-s.warn{color:var(--warn);font-weight:600}
.g-q{flex:none;width:30px;height:30px;margin-right:6px;border:0;border-radius:50%;background:transparent;color:var(--faint);font-weight:700;cursor:pointer}
.g-q:hover,.asked .g-q{background:var(--accent-soft);color:var(--accent)}
.card-b>:empty,#cursor:empty,.card.open .g-s,.card:not(.open)>.card-b,.card:not(.open) .g-q,.card:not(.asked) .help{display:none}
.card-b{padding:2px 12px 12px;display:flex;flex-direction:column;gap:10px}
.help{font-size:12.5px;line-height:1.5;color:var(--text);background:var(--accent-soft);border-radius:9px;padding:8px 11px}
.more summary{list-style:none;display:flex;align-items:center;gap:9px;min-height:30px;padding-left:3px;color:var(--muted);font-size:12.5px;font-weight:600;cursor:pointer}
.more summary::-webkit-details-marker{display:none}
.more summary::before{content:"";width:6px;height:6px;border:solid currentColor;border-width:0 1.8px 1.8px 0;transform:rotate(-45deg);flex:none}
.more[open] summary::before{transform:rotate(45deg)}
.more>.col{padding-top:6px}
label.f{display:flex;flex-direction:column;gap:5px;font-size:12.5px;color:var(--muted);font-weight:550}
.row{display:flex;gap:8px;align-items:flex-end}
.row>*{flex:1;min-width:0}
.row>.iconbtn,.row>.btn{flex:none}
input:not([type]),input[type=text],input[type=search],input[type=number],select{width:100%;height:35px;padding:0 10px;border-radius:9px;border:1px solid var(--line2);background:var(--panel);outline:none}
input:focus,select:focus{border-color:var(--accent);box-shadow:0 0 0 3px var(--accent-soft)}
input:disabled,select:disabled{opacity:.6}
input[type=range]{width:100%;accent-color:var(--accent)}
.seg{display:flex;background:var(--bg);border:1px solid var(--line);border-radius:10px;padding:3px;gap:3px}
.seg button{flex:1;border:0;background:transparent;border-radius:8px;height:29px;padding:0 7px;cursor:pointer;font-size:12.5px;color:var(--muted);font-weight:600;white-space:nowrap}
.seg button.on{background:var(--panel);color:var(--text);box-shadow:var(--shadow)}
.seg button:disabled{cursor:default;opacity:.7}
.hint{font-size:12.5px;color:var(--muted);line-height:1.45}
.code{font-family:var(--mono);font-size:12px;background:var(--bg);border:1px solid var(--line);border-radius:6px;padding:1px 5px}
.alert{border-radius:10px;padding:8px 11px;font-size:12.5px;line-height:1.45}
.alert.warn{background:var(--warn-soft);color:var(--warn)} .alert.info{background:var(--accent-soft);color:var(--accent)}
.toggle{display:flex;align-items:center;justify-content:space-between;gap:10px;font-size:13px;cursor:pointer}
.toggle input{appearance:none;width:36px;height:21px;border-radius:999px;background:var(--line2);position:relative;cursor:pointer;flex:none;margin:0;transition:background .15s}
.toggle input::after{content:"";position:absolute;top:3px;left:3px;width:15px;height:15px;border-radius:50%;background:#fff;transition:left .15s;box-shadow:0 1px 2px rgba(0,0,0,.25)}
.toggle input:checked{background:var(--accent)} .toggle input:checked::after{left:18px}
.btn{height:35px;padding:0 13px;border-radius:10px;border:1px solid var(--line2);background:var(--panel);cursor:pointer;font-weight:600;display:inline-flex;align-items:center;justify-content:center;gap:7px;white-space:nowrap}
.btn:hover{background:var(--panel2)}
.btn svg{width:16px;height:16px}
.btn.primary{background:var(--accent);border-color:var(--accent);color:var(--on-accent)}
.btn.primary:hover{background:var(--accent-2)}
.btn.danger{color:var(--err)}
.btn.big{height:46px;width:100%;font-size:15px;border-radius:12px}
.btn.stop{background:var(--err-soft);border-color:transparent;color:var(--err)}
.btn:disabled{opacity:.5;cursor:default}
.col{display:flex;flex-direction:column;gap:9px}.btns{display:flex;gap:8px;flex-wrap:wrap}
.btns .btn{flex:1}
.btn.dots{flex:none;width:40px;padding:0;font-size:16px}
.chipset{display:flex;flex-wrap:wrap;gap:5px}.chipset span{display:contents}
.chipset button{height:31px;padding:0 11px;border:1px dashed var(--faint);border-radius:999px;background:var(--panel);cursor:pointer;font-size:12.5px;font-weight:600}.chipset span button{font-family:var(--mono)}
.chipset button:hover{border-color:var(--accent);color:var(--accent)}
.acts{display:flex;flex-direction:column;border:1px solid var(--line);border-radius:10px;background:var(--panel);overflow:hidden}
.acts button{display:flex;align-items:center;gap:10px;min-height:38px;padding:0 11px;border:0;background:transparent;cursor:pointer;text-align:left}
.acts button+button{border-top:1px solid var(--line)}
.acts button:hover{background:var(--panel2)}
.acts b{font-weight:600;white-space:nowrap}.acts span{margin-left:auto;color:var(--muted);font-size:12px;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.menu{position:fixed;z-index:25;display:flex;flex-direction:column;min-width:170px;padding:5px;background:var(--panel);border:1px solid var(--line);border-radius:12px;box-shadow:0 10px 30px rgba(0,0,0,.22)}
.menu button{min-height:36px;padding:0 12px;border:0;border-radius:8px;background:transparent;cursor:pointer;text-align:left;font-size:13.5px}
.menu button:hover,.menu button:focus-visible{background:var(--bg);outline:0}
.menu button:disabled{opacity:.45;cursor:default}.menu .danger{color:var(--err)}
.path{display:flex;align-items:center;gap:6px;font-family:var(--mono);font-size:12px;color:var(--muted);background:var(--panel);border:1px solid var(--line);border-radius:8px;padding:5px 6px 5px 9px}
.path b{color:var(--text);font-weight:600;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;flex:1}
.mini{border:0;background:transparent;color:var(--muted);cursor:pointer;border-radius:6px;padding:3px 6px;font-size:12px}
.mini:hover{background:var(--bg);color:var(--text)}
.mini.link{padding:0;color:var(--accent);font-weight:650;background:none}

/* layers list */
.lay{border:1px solid var(--line);border-radius:10px;background:var(--panel);overflow:hidden}
.lay-h{display:flex;align-items:center;gap:8px;padding:7px 8px}
.lay-h input[type=checkbox]{accent-color:var(--accent);width:16px;height:16px;flex:none}
.lay-name{flex:1;min-width:0;font-size:13px;font-weight:600;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.lay-name small{display:block;font-weight:500;color:var(--muted);font-size:11.5px}
.badge{display:inline-block;padding:1px 7px;border-radius:999px;font-size:11px;font-weight:650;background:var(--bg);color:var(--muted);text-transform:uppercase}
.badge.warn{background:var(--warn-soft);color:var(--warn)}
.lay-b{border-top:1px solid var(--line);padding:6px 10px 9px;display:flex;flex-direction:column;gap:6px}
.subs{display:flex;flex-direction:column;gap:2px;max-height:220px;overflow:auto}
.sub{display:flex;align-items:center;gap:7px;font-size:12.5px;padding:2px 0;cursor:pointer}
.sub input{accent-color:var(--accent);margin:0}
.sw{width:11px;height:11px;border-radius:3px;flex:none;border:1px solid rgba(0,0,0,.15)}
.sub .n{margin-left:auto;color:var(--faint);font-size:11.5px}

/* map area */
.mapwrap{position:relative;min-width:0;min-height:0;display:flex;flex-direction:column}
.mapbox{position:relative;flex:1;min-height:0;overflow:hidden;background:var(--plan-bg)}
#plan{position:absolute;inset:0;width:100%;height:100%;touch-action:none;cursor:grab;display:block}
#plan.dragging{cursor:grabbing}
.tools{position:absolute;right:12px;top:12px;bottom:12px;display:flex;flex-flow:column wrap-reverse;align-content:flex-start;gap:8px;z-index:3;pointer-events:none}
.tools>*{pointer-events:auto}
.tgr{display:flex;flex-direction:column;background:var(--panel);border:1px solid var(--line);border-radius:12px;box-shadow:var(--shadow);overflow:hidden}
.tgr .iconbtn{border:0;border-radius:0}.tgr .iconbtn+.iconbtn{border-top:1px solid var(--line)}
.pickbar{position:absolute;left:50%;bottom:52px;transform:translateX(-50%);z-index:6;display:flex;align-items:center;gap:10px;max-width:calc(100% - 24px);padding:8px 8px 8px 14px;border-radius:12px;background:#e0662f;color:#fff;font-weight:650;font-size:14px;box-shadow:0 6px 22px rgba(0,0,0,.35)}
.pickbar button{border:0;border-radius:8px;padding:8px 14px;font-weight:650;background:#fff;color:#a8400f;cursor:pointer}
#plan.picking{cursor:crosshair!important}
.coord{position:absolute;left:12px;bottom:12px;display:flex;gap:8px;align-items:center;z-index:3}
.chipbox{background:var(--panel);border:1px solid var(--line);border-radius:9px;padding:5px 9px;font-size:12px;box-shadow:var(--shadow)}
.scale{display:flex;flex-direction:column;align-items:flex-start;gap:2px}
.scale i{display:block;height:6px;border:2px solid var(--plan-fg);border-top:0}
.attr{position:absolute;right:8px;bottom:6px;font-size:11px;color:var(--muted);background:var(--plan-halo);padding:1px 6px;border-radius:6px;z-index:3;max-width:60%;text-align:right}
.attr a{color:inherit}

.last{position:absolute;left:12px;top:12px;width:min(390px,calc(100% - 76px));max-height:calc(100% - 66px);display:flex;flex-direction:column;overflow:hidden auto;z-index:3;background:var(--panel);border:1px solid var(--line);border-radius:14px;box-shadow:var(--shadow)}
#lastMain{min-height:38px;overflow:hidden auto}     /* scrolls, so that Measure stays in sight */
.last-h{display:flex;align-items:center;gap:7px;padding:8px 8px 0 12px;font-size:12.5px;font-weight:650;color:var(--muted)}
.last-h .muted{font-weight:500}
.last-b{padding:4px 12px 12px;display:flex;flex-direction:column;gap:8px}
.pid{font-family:var(--mono);font-size:30px;line-height:1.1;font-weight:650;letter-spacing:.4px;word-break:break-all}
.pid .f{color:var(--text)} .pid .l{color:#1f9d4a} .pid .s{color:#2f7fe0} .pid .q{color:var(--muted)}
[data-theme=dark] .pid .l{color:#3ccf6e} [data-theme=dark] .pid .s{color:#5aa2ff}
.chips{display:flex;flex-wrap:wrap;gap:5px}
.chip{display:inline-flex;align-items:center;gap:4px;padding:2px 8px;border-radius:999px;font-size:12px;font-weight:600;background:var(--bg);border:1px solid var(--line);color:var(--muted)}
.chip b{color:var(--text)}
.k-point{background:var(--blue-soft);color:var(--blue);border-color:transparent}
.k-line{background:var(--accent-soft);color:var(--accent);border-color:transparent}
.k-polygon{background:var(--violet-soft);color:var(--violet);border-color:transparent}
.k-posthole{background:var(--amber-soft);color:var(--amber);border-color:transparent}
.k-other{background:var(--err-soft);color:var(--err);border-color:transparent}
.xyz{display:grid;grid-template-columns:repeat(3,minmax(0,1fr));gap:6px}
.xyz div{background:var(--panel2);border:1px solid var(--line);border-radius:9px;padding:5px 8px}
.xyz span{display:block;font-size:11px;color:var(--muted);font-weight:600}
.xyz b{font-family:var(--mono);font-size:13.5px;font-weight:600}
.next{display:flex;align-items:center;gap:8px;font-size:12.5px;color:var(--muted)}
.next b{font-family:var(--mono);font-size:17px;color:var(--text)}

/* popover */
.pop{position:absolute;z-index:5;background:var(--panel);border:1px solid var(--line);border-radius:12px;box-shadow:0 10px 30px rgba(0,0,0,.18);padding:11px 12px;min-width:230px;max-width:320px;max-height:calc(100% - 16px);overflow:auto;font-size:13px;display:flex;flex-direction:column;gap:8px}.pop>*{flex-shrink:0}
.pop-h{display:flex;align-items:center;gap:12px;margin-right:24px}.pop-h h4{flex:1;min-width:0;overflow:hidden;text-overflow:ellipsis}.pop-h .toggle{gap:7px;font-size:12.5px;color:var(--muted)}
.pop .kv.ed{gap:5px 10px;align-items:center}.pop .kv input{height:31px;padding:2px 8px;font-weight:600;font-size:13px}.pop .kv i{grid-column:1/-1;font-style:normal;font-size:11.5px;color:var(--muted);margin-bottom:2px}button.chip{font:inherit;font-size:12px;font-weight:600;cursor:pointer}button.chip:hover{border-color:var(--accent);color:var(--accent)}
.pop h4{margin:0;font-family:var(--mono);font-size:16px}.pop h5{margin:0;font-size:13.5px}
.pop .kv{display:grid;grid-template-columns:auto 1fr;gap:2px 10px;font-size:12.5px}
.pop .kv span{color:var(--muted)}
.pop .kv b{font-family:var(--mono);font-weight:600}
.pop .x{position:absolute;right:6px;top:6px}

/* drawer */
.drawer{border-top:1px solid var(--line);background:var(--panel);display:flex;flex-direction:column;height:min(280px,36vh);min-height:0}
.drawer-h{display:flex;align-items:center;gap:10px;padding:8px 12px;border-bottom:1px solid var(--line)}
#rowsInfo{white-space:nowrap;overflow:hidden;text-overflow:ellipsis;min-width:0}
.drawer-h .toggle{white-space:nowrap}
.drawer-h input{max-width:220px;height:31px}
.scroll{overflow:auto;flex:1;min-height:0}
table{width:100%;border-collapse:collapse;font-size:12.5px}
th{position:sticky;top:0;background:var(--panel);text-align:left;font-size:11px;font-weight:650;color:var(--muted);text-transform:uppercase;letter-spacing:.3px;padding:7px 8px;border-bottom:1px solid var(--line);z-index:1}
td{padding:5px 8px;border-bottom:1px solid var(--line);white-space:nowrap}
td.num,th.num{text-align:right;font-family:var(--mono);font-variant-numeric:tabular-nums}
td.idc{font-family:var(--mono);font-weight:600}
table.mt{table-layout:fixed} table.mt td{overflow:hidden;text-overflow:ellipsis}
td.ed{cursor:text;text-decoration:underline dotted var(--faint)}
td input.cell{width:100%;height:24px;padding:1px 4px;font:inherit;text-align:right}
table.dbt td{max-width:260px;overflow:hidden;text-overflow:ellipsis}
table.dbt tr{cursor:pointer} table.dbt th{white-space:nowrap;height:31px;box-sizing:border-box} table.dbt th[draggable]{cursor:grab}
table.dbt tr.dbf th{top:31px;padding:3px 4px} table.dbt tr.dbf input{height:24px;padding:1px 5px;font-size:11.5px;min-width:60px;width:100%} table.dbt tr.off td{color:var(--muted)} table.dbt tr.sel td{background:var(--accent-soft)}
#dDb:focus{outline:none}
.lypane .lylist{flex:1 0 200px;min-height:200px;height:0;overflow:auto;border:1px solid var(--line);border-radius:10px;background:var(--panel)}
.lypane .row{align-items:center}.lypane .row .seg{flex:none}
.lysel{display:flex;align-items:center;gap:5px;height:40px;padding:0 5px 0 11px;border:1px solid var(--line);border-radius:10px;font-size:12.5px;color:var(--muted)}
.lysel.on{border-color:transparent;background:var(--accent-soft);color:var(--text)}
.lysel span{flex:1;min-width:0;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.lysel .btn{height:30px;padding:0 9px;font-size:12.5px;border-radius:8px}.lysel .dots{width:32px;padding:0;font-size:15px}
.ly-g.gs{background:var(--accent-soft);box-shadow:inset 3px 0 0 var(--accent)}
.ly-gbar{display:flex;gap:6px;align-items:center;font-size:12px;padding:3px 6px}
td.idc .sub{font-family:var(--sans);font-weight:500;font-size:11.5px;color:var(--muted);white-space:normal}
td.idc .sub.warn{color:var(--warn)}
tbody tr{cursor:pointer}
tbody tr:hover td{background:var(--panel2)}
tr.sel td{background:var(--accent-soft)!important}
.tag{display:inline-block;padding:1px 7px;border-radius:999px;font-size:11px;font-weight:650}
.log{list-style:none;margin:0;padding:4px 0}
.log li{display:flex;gap:9px;padding:5px 12px;font-size:12.5px;align-items:baseline}
.log time{font-family:var(--mono);color:var(--faint);font-size:11.5px;flex:none}
.log .lv{flex:none;width:7px;height:7px;border-radius:50%;background:var(--faint)}
.log .warn .lv{background:var(--warn)} .log .error .lv{background:var(--err)} .log .hint .lv{background:var(--accent)}
.log .error{color:var(--err)}
.nothing{padding:24px;text-align:center;color:var(--faint);font-size:13px}

.toasts{position:fixed;right:16px;bottom:16px;display:flex;flex-direction:column;gap:8px;z-index:20}
.toast{background:var(--text);color:var(--bg);padding:10px 14px;border-radius:10px;box-shadow:0 8px 24px rgba(0,0,0,.18);font-size:13px;max-width:440px;animation:up .2s ease-out}
.toast.err{background:var(--err);color:#fff}
@keyframes up{from{transform:translateY(8px);opacity:0}}
.veil{position:fixed;inset:0;background:rgba(10,14,20,.45);display:none;place-items:center;z-index:30}
.veil.on{display:grid}
.modal{max-height:calc(100vh - 16px);overflow:auto;background:var(--panel);border-radius:16px;padding:20px;width:min(430px,92vw);display:flex;flex-direction:column;gap:12px;box-shadow:0 20px 50px rgba(0,0,0,.3)}
.modal h3{margin:0}
.lost{display:none;background:var(--err-soft);color:var(--err);text-align:center;padding:5px;font-size:13px;font-weight:600}
.lost.on{display:block}
.bye{position:fixed;inset:0;background:var(--bg);display:none;place-items:center;z-index:40;text-align:center}
.bye.on{display:grid}

/* hover, layers panel, measuring */
.tip{position:absolute;z-index:6;pointer-events:none;background:var(--panel);border:1px solid var(--line);border-radius:10px;box-shadow:0 8px 24px rgba(0,0,0,.16);padding:8px 10px;font-size:12px;max-width:300px;display:flex;flex-direction:column;gap:4px}
.tip h5{margin:0;font-family:var(--mono);font-size:14px;display:flex;align-items:center;gap:6px}
.tip .kv{display:grid;grid-template-columns:auto 1fr;gap:1px 9px}
.tip .kv span{color:var(--muted)}
.tip .kv b{font-family:var(--mono);font-weight:600}
.tip-db{border-top:1px dashed var(--line);padding-top:4px;margin-top:2px}
.tip-db .kv b{font-family:inherit;font-weight:600}
.sw.pick{cursor:pointer;width:14px;height:14px;border-radius:4px;box-shadow:0 0 0 1px var(--line)}
.sw.pick:hover{box-shadow:0 0 0 2px var(--accent)}
.sw.own{box-shadow:0 0 0 2px var(--text)}
.colmap{display:flex;flex-direction:column;gap:3px;max-height:260px;overflow:auto}
.colmap label{display:flex;align-items:center;gap:8px;font-size:12.5px;font-family:var(--mono)}
.colmap input[type=color],.symz input[type=color]{width:26px;height:20px;border:0;padding:0;background:none;cursor:pointer}
.colmap small{color:var(--muted);margin-left:auto}
.symz{display:grid;grid-template-columns:1fr 84px 70px;gap:4px 8px;align-items:center;font-size:12.5px}
.symz input{height:28px;padding:2px 6px}
.symz .h{color:var(--muted);font-size:11px}
.livecode{flex:none;display:flex;flex-direction:column;gap:7px;margin:2px 12px 7px;padding-top:9px;border-top:1px solid var(--line);font-size:12.5px;color:var(--muted)}
.np-h{display:flex;align-items:center;gap:7px;font-weight:650}.np-h label{margin-left:auto;font-weight:500}.mini-seg{border-radius:8px;padding:2px;gap:2px}.mini-seg button{padding:0 8px;font-size:12px;height:24px;border-radius:6px}
.np-row{display:flex;gap:5px;align-items:center}.np-row input,.np-row select{height:32px;padding:2px 6px;font-weight:650;font-size:14px}
#npF{width:70px}#npC{width:34px;text-align:center;color:#1f9d4a}#npS{flex:1;min-width:0;width:auto;color:#2f7fe0;font-size:13px}#npN{width:60px}
.np-go{display:flex;gap:6px;align-items:center}.np-go .btn{flex:1;height:40px}.np-go input{height:40px}
.stpts{display:flex;flex-direction:column;gap:6px}.stpts:empty{display:none}
.stp{border:1px solid var(--line);border-radius:10px;background:var(--panel);padding:6px 5px 6px 9px;display:flex;flex-direction:column;gap:5px}
.stp.off{opacity:.55}.stp .r{display:flex;gap:5px;align-items:center}.stp input[type=checkbox]{width:17px;height:17px;margin:0;accent-color:var(--accent);flex:none}
.stp .nm{flex:1;min-width:0;font-family:var(--mono);font-weight:650;font-size:13.5px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.stp .r .btn{height:30px;padding:0 11px;font-size:12.5px}.stp input.c{flex:1}.stp input.c,.stp input.n{height:30px;padding:2px 6px;min-width:0;font-size:12px}.stp input.n{width:66px}
.stp .m{font-size:12px;color:var(--muted);line-height:1.4}.stp .m.ok::before{content:"✓ ";color:var(--ok);font-weight:700}
#stSetRow{scroll-margin:14px}.stres{display:flex;flex-direction:column;gap:9px}.stres table{width:100%;border-collapse:collapse;font-size:12px}.stres td,.stres th{padding:3px 4px;text-align:right;font-family:var(--mono)}.stres th{font-family:inherit;text-transform:none;position:static;background:none}.stres td:first-child,.stres th:first-child{text-align:left}
.big{color:var(--err);font-weight:700}
.cur{display:flex;align-items:baseline;gap:9px;color:var(--muted);font-size:12.5px}.cur b{font-family:var(--mono);font-size:20px;color:var(--text)}
.livecode #liveCode{width:92px}
.livecode.on #liveCode{border-color:var(--accent);color:var(--text)}
.ly{display:flex;align-items:center;gap:7px;padding:5px 5px 5px 7px;cursor:pointer;user-select:none}
.ly+.ly,.ly-sub+.ly{border-top:1px solid var(--line)}
.ly:hover{background:var(--panel2)}
.ly.hl{background:var(--accent-soft);box-shadow:inset 3px 0 0 var(--accent)}
.ly.off{opacity:.5}
.ly.off .ly-n b{text-decoration:line-through}
.ly .eye{border:0;background:transparent;color:var(--muted);cursor:pointer;padding:2px;border-radius:6px;display:grid;place-items:center;flex:none}
.ly .eye:hover{background:var(--bg);color:var(--text)}
.ly .eye svg{width:17px;height:17px}
.ly-n{flex:1;min-width:0;font-size:13px}
.ly-n b{font-family:var(--mono);font-weight:650;white-space:nowrap;overflow:hidden;text-overflow:ellipsis;display:inline-block;max-width:100%;vertical-align:bottom}
.ly-n small{display:block;color:var(--muted);font-size:11.5px;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.ly .now{display:inline-block;width:7px;height:7px;border-radius:50%;background:var(--accent);margin-left:6px;vertical-align:middle;animation:pulse 1.6s infinite}
.ly-sub{display:flex;flex-direction:column;gap:1px;margin:0 0 4px 30px;padding:3px 0}
.ly-g{display:flex;align-items:center;gap:7px;font-size:12px;padding:3px 6px;border-radius:7px;cursor:pointer}
.ly-g:hover,.ly-g.sel{background:var(--bg)}
.ly-g b{font-family:var(--mono);font-weight:600}
.ly-g small{margin-left:auto;color:var(--muted)}
.ly-sec{font-size:12px;font-weight:650;color:var(--faint);padding:10px 10px 4px;border-top:1px solid var(--line)}
.measbox{position:absolute;left:50%;transform:translateX(-50%);bottom:56px;z-index:4;background:var(--panel);border:1px solid var(--line);border-radius:12px;box-shadow:var(--shadow);padding:8px 8px 8px 14px;font-size:13px;display:flex;flex-wrap:wrap;align-items:center;gap:8px;width:max-content;max-width:calc(100% - 24px)}
.measbox>span{flex:1;min-width:0;white-space:nowrap}.measbox>.btn{height:33px;padding:0 11px;font-size:12.5px}
.tag.pt{display:inline-flex;align-items:center;gap:5px;background:transparent;border:1px solid var(--line);color:var(--text)}
.tag.pt i{width:8px;height:8px;border-radius:50%;background:var(--tc,var(--muted));box-shadow:0 0 0 1px rgba(0,0,0,.15)}
.tag.man{background:#f59e0b22;color:#b45309;border:1px solid #f59e0b66}
#plan.editing{cursor:copy}
.finderlog{font-size:11.5px;line-height:1.5;color:var(--muted);max-height:220px;overflow:auto;background:var(--bg);border:1px solid var(--line);border-radius:8px;padding:8px 10px;min-height:40px}
.measbox b{font-family:var(--mono)}
#plan.measuring{cursor:crosshair}
.modal.wide{width:min(780px,94vw)}.keys{columns:2 300px;column-gap:34px;font-size:13px}
.keys div{display:flex;align-items:center;gap:11px;min-height:31px;break-inside:avoid}.keys i{flex:none;width:20px;font-style:normal;font-weight:750;font-size:12px;color:var(--muted)}.keys svg{width:18px;height:18px;display:block}.keys span{flex:1}
.keys kbd{font-family:var(--mono);font-size:12px;background:var(--bg);border:1px solid var(--line);border-bottom-width:2px;border-radius:6px;padding:1px 6px;white-space:nowrap}

/* 3D */
.leg3d{position:absolute;right:60px;top:12px;z-index:3;background:var(--panel);border:1px solid var(--line);border-radius:12px;box-shadow:var(--shadow);padding:9px 10px 10px;display:flex;flex-direction:column;gap:8px;width:204px;font-size:12px;color:var(--muted)}
.leg3d .ramp{height:9px;margin:4px 6px 0;border-radius:5px;background:var(--line);position:relative}
.ramp .in{position:absolute;top:0;bottom:0;background:linear-gradient(90deg,#2c7bb6,#00a6ca,#00ccbc,#90eb9d,#ffff8c,#f9d057,#f29e2e,#e76818,#d7191c)}
.ramp .rh{position:absolute;top:-4px;width:9px;height:17px;margin-left:-4.5px;border-radius:4px;background:var(--panel);border:2px solid var(--text);cursor:ew-resize;touch-action:none}
.ramp .rh::after{content:"";position:absolute;inset:-9px -8px}.ramp .rh:focus-visible{outline:2px solid var(--accent);outline-offset:1px}
.leg3d .rl{display:flex;justify-content:space-between;align-items:center;gap:4px;margin-top:6px}
.leg3d .rl input{flex:0 0 62px;width:62px;min-width:0;min-height:0;height:22px;padding:0 4px;font-family:var(--mono);font-size:11.5px;border-radius:6px}.leg3d .rl input:last-child{text-align:right}.leg3d .rl .ghost{visibility:hidden}
#more3{display:none}
.tight .leg3d{top:auto;right:112px;bottom:8px;z-index:6}.tight #more3{display:block}
.tight .leg3d:not(.open){width:auto;padding:4px}.tight .leg3d:not(.open)>:not(#more3){display:none}
.exr{display:flex;align-items:center;gap:6px;white-space:nowrap}.exr input{min-width:0;flex:1}.exr>span{width:52px}.exr b{width:44px}
.iconbtn.txt{font-weight:750;font-size:12.5px}
@media (max-width:760px){.side{position:absolute;z-index:8;top:54px;bottom:0;width:min(360px,92vw);box-shadow:var(--shadow)}.layout.noside .side{display:none}.last{width:calc(100% - 70px)}.pid{font-size:24px}.proj span{display:none}.layout.picking .side{display:none}}
/* small screens in the field (e.g. 1024 x 768, or a larger one scaled to 125-150 %) */
.proj{display:flex;align-items:center;gap:7px;height:32px;padding:0 10px;border:1px solid var(--line);border-radius:10px;background:var(--panel);cursor:pointer;font-weight:600;font-size:13px;min-width:0;max-width:230px}
.proj:hover{background:var(--bg)}.proj svg{width:16px;height:16px;flex:none}.proj span{overflow:hidden;text-overflow:ellipsis;white-space:nowrap}.proj.none{color:var(--muted);font-weight:500}
.plist{display:flex;flex-direction:column;gap:4px;max-height:40vh;overflow:auto}
.plist button{display:flex;flex-direction:column;align-items:flex-start;gap:1px;border:1px solid var(--line);background:var(--panel);border-radius:10px;padding:7px 10px;cursor:pointer;text-align:left;min-width:0}
.plist button:hover{background:var(--bg)}.plist small{color:var(--muted);font-size:11.5px;word-break:break-all}
.fixl{display:flex;flex-direction:column;max-height:230px;overflow:auto;border:1px solid var(--line);border-radius:10px;background:var(--panel);font-size:12.5px}.fixl:empty{display:none}
.fixl div{display:flex;align-items:center;gap:6px;min-height:32px;padding:0 5px 0 10px;cursor:pointer}.fixl div+div{border-top:1px solid var(--line)}.fixl div:hover{background:var(--panel2)}
.side .xyz b{font-size:11.5px}.fixl b{font-family:var(--mono);flex:none}.fixl span{flex:1;min-width:0;color:var(--muted);font-family:var(--mono);font-size:11px;white-space:nowrap;overflow:hidden;text-overflow:ellipsis;text-align:right}
.fixl .on{background:var(--accent-soft)}.fixl .gr{background:var(--panel2);position:sticky;top:0}.fixl .gr b{font-family:inherit}
.measbox .gh{display:block;margin-bottom:7px;white-space:normal;color:var(--muted)}.measbox .gh b{color:var(--plan-hl);font-size:15px;line-height:1}.measbox .gf{display:flex;flex-wrap:wrap;gap:7px 11px}.measbox label{display:flex;align-items:center;gap:5px;color:var(--muted)}.measbox label input{height:31px;padding:2px 6px}.measbox input.no{border-color:var(--err);box-shadow:0 0 0 3px var(--err-soft)}
.stk{display:flex;flex-direction:column;gap:2px;font-size:17px}.stk b{font-family:var(--mono)}
.shf{display:grid;grid-template-columns:1fr 1fr;gap:8px}.shf .w{grid-column:span 2}textarea{font:inherit;font-weight:500;resize:vertical;border:1px solid var(--line2);border-radius:9px;padding:6px 9px;background:var(--panel);color:var(--text);width:100%;box-sizing:border-box}
.fldl{display:flex;flex-direction:column;gap:4px}.fldl .row{align-items:center}.fldl select{flex:none!important;width:110px}.fldl .mini{flex:none!important}.modal>*{flex-shrink:0}.printing .last,.placing .last{visibility:hidden}
.np-q{display:flex;flex-wrap:wrap;gap:4px}.np-q button{height:30px;padding:0 8px;border:1px solid var(--line2);border-radius:8px;background:var(--panel);cursor:pointer;font-size:12.5px;font-weight:600;color:var(--text);white-space:nowrap}.np-q button.on{border-color:var(--accent);color:var(--accent);background:var(--accent-soft)}.np-q button:disabled{opacity:.4}.np-q i{flex:1}
.ids{display:flex;flex-wrap:wrap}.ids .mini{padding:2px 5px;color:inherit}.toggle.off{opacity:.5}.unit{display:flex;align-items:center;gap:8px;font-size:13px}.unit span{flex:1}.unit input,.unit select{width:86px!important;height:32px!important;flex:none}.unit input{text-align:right}.unit .wide{width:128px!important;text-align:left}
.dbt .ed{min-width:70px;background:var(--bg);cursor:text}.dbt .ed:focus{outline:2px solid var(--accent);outline-offset:-2px;white-space:normal;max-width:420px;min-width:160px}.dbt td .mini{padding:0 5px;color:var(--faint)}.dbt td.num{text-align:right;font-family:var(--mono)}
.prn{display:flex;gap:6px;align-items:center;flex-wrap:wrap}.prn select,.prn input{width:auto;height:32px}.prn input{width:150px}
#print{display:none}
.tgp{position:relative;width:210mm;height:297mm;page-break-after:always;overflow:hidden}.tag1{position:absolute;box-sizing:border-box;border:.2mm dashed #999;padding:3.5mm 5mm;overflow:hidden;line-height:1.3;color:#000;font-family:Arial,Helvetica,sans-serif}
.t1{display:flex;justify-content:space-between;color:#333}.t2{display:flex;justify-content:space-between;font-size:1.55em;margin:1mm 0}.t3{color:#333;font-size:.85em;margin-top:1mm}.planp{display:block;page-break-after:avoid}
@media print{html,body{height:auto;overflow:visible;background:#fff}body.paper>*:not(#print){display:none!important}#print{display:block}}
#npSt{flex:none;display:flex;flex-wrap:wrap;gap:3px 16px;margin:0 12px 11px;font-size:12.5px;color:var(--muted)}#npSt b,.tgt b{color:var(--text)}.ok{color:var(--ok)}.bad{color:var(--err);font-weight:700}.wrn{color:var(--warn);font-weight:650}
.tgt{border:0;background:none;padding:2px 0;color:var(--muted);font-size:12.5px;text-align:left;cursor:pointer}.tgt:hover,.tgt:hover b{color:var(--accent)}
.last.staking .livecode{display:none!important}
@media (max-width:1150px){.layout{grid-template-columns:310px 1fr}#rowsInfo,.file{display:none}.tabs{padding:8px 6px 0;gap:0}.tabs button{font-size:12px}.side-scroll{padding:8px}.card-b{padding:2px 10px 10px}}
.low .np-q,.low .last:not(.staking) .last-h,.low #lastMain .chips,.low #lastMain .xyz,.low #lastMain .alert.info{display:none!important}.low .last-b{padding-top:9px}
@media (max-width:760px){.layout,.layout.noside{grid-template-columns:1fr}}
@media (max-width:900px){table.mt{table-layout:auto}table.mt td,table.mt th{padding-left:5px;padding-right:5px}}
@media (max-height:760px){.top{height:44px}.layout{height:calc(100% - 44px)}.side{top:44px}.tools{top:8px;right:8px;bottom:8px;gap:6px}.tgr .iconbtn{width:34px;height:34px}.leg3d{top:8px;right:52px}.last{left:8px;top:8px;width:min(350px,calc(100% - 100px));max-height:calc(100% - 58px)}.pid{font-size:22px}.last-b{gap:6px;padding:2px 10px 9px}.livecode{gap:6px;margin:0 10px 6px;padding-top:7px}#npSt{margin:0 10px 8px}.xyz div{padding:3px 6px}.xyz b{font-size:12.5px}.side-foot{padding:8px}.coord{left:8px;bottom:8px}}
/* a finger, or a glove */
@media (any-pointer:coarse){.mini,.iconbtn{min-width:38px;min-height:38px}.g-b{min-height:48px}.g-q{width:40px;height:40px}.tabs button{min-height:44px}.btn,.seg button{min-height:38px}.side input,.side select,.np-row input,.np-row select,.modal input,.modal select,.pop input{min-height:38px}input[type=checkbox],input[type=range],input[type=color]{min-height:0!important}.acts button,.menu button,.ly,.fixl div{min-height:44px}.more summary{min-height:38px}.np-q button,.chipset button{height:38px}#npF{width:62px}#npN{width:52px}#npMeas{height:48px}.lysel{height:46px}td{padding:9px 8px}}
</style><style id="printCss"></style>
</head>
<body class="wait">
<div class="lost" id="lost">Connection to AS4Field lost - is its console window still open?</div>
<header class="top">
  <button class="iconbtn" id="sideBtn" title="Show / hide the panel"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round"><rect x="3" y="4" width="18" height="16" rx="2"/><path d="M9 4v16"/></svg></button>
  <div class="brand"><img src="data:image/png;base64,iVBORw0KGgoAAAANSUhEUgAAAE0AAABACAYAAABfl/puAAAVG0lEQVR4XuWcC5QcZZXH7/dVVderu2cynZkBSUgAozCJRgzkbWYmQGCFGFBr8iK8ZKPEVfEFCgs9zVsk4ur64KEYWBGmD0EUObjoZmaNgWCyKjFj8AUBQiDJPNLTj6ququ/bc7+q7pnJszuZGfacvef0IZn0dFfd+tV9/O8tAN4hSyaTFL+6ecWVaxesuOJ6/LNlWZI4HKsj+O+q11fBqp3zg5/x4Gf/Xy10Dpm9ZMX7LrrmC/z8T3y6//RzLk4A5wQACCS5cCis3nU6/fRbO2DpttPE30s/f4ctOLh3xrhRY95KKQFV12saGus+B4Tw5mRSghRh0MEluP+kHUDon6SJkzbABX+Jwy2E/V9w3Jg7DSlLp9P+LGv5fN0wl3iu6zPP47qhf2ba4mWNXe3tPuCtm04DACdsb+4moqoT6Xvqfg78T5GAuODWfqdszL+8qamJ48lGjfgtsiwDBw7M931NN2sTcfPzgjYACuk2Hyyg8Pgpf+a9PY/ShsQCumb8o4LC7naCDn2nnDamX1yibE7bqvMTifpnmecyIIQC55xIEviel9nbs+uMrevXvwWknYA1lUDaYnD57g/K9foLoNfIfu+e7/HvnLAGklyGFPgARFyEsbQxJS2kjJiGcTulFDgJT5gQwn3fV3WjJh5NfAVps4TD2nxIAoF179rKCs6vwHd8qXb8NeRTb90BKeLB6q3yWDqrZGPmNKQslUqxBcuutHQzOsN1iz4BGCwjCJG8osNUVb96+pKlk9MdFhOxqzu4G1jO/Tr4vgROnyvV1X2VXv36tXD/WS6s3qKMtePGymlEUNbUFFE1tR0j/CFOlHDGmKrrRl08dqOgrRtpI77ImD+asIHlsy+CYsrgDrh0fOJeetVry4Tj8FYdQxsTpzU3JwVlzdNnrdSjsTO8YpENo6xkIW26ZqyadfHSM9LpNhYUwZ1UxK4cvxeITID5BJjDSKL2YVi181xxq46h48bCaaSrBdikSc1aRNNu5MxHyg6XgARtiqapRqzmZiSyG2lLtfpY+LIXetbzbN9fIGLK4LmMUK5IDbVPQtvL04XjxqhrGHWnBcVqik2ee8rVRjR6mue6jGDGPJwRIruOzXRda5vzsWVnIm2WZVFIA4XuaUWe9+4BGgGghIDrMKLQqDSh8RlY/rcp4lYeA8eNttNIFwB779yPxFTduJ75R6SsbJxzrkRUqpvxW5E2EQ/bgAna/uT/Bx/oexVkjQL63i34RNfeJTXW/Qwu+J/6cgwcRRtVp5Uoa5ycuEY3oxOOSllohBDJLTpMN4wL5y5d+SGMh5bVRqEdJHjh5AK3/W+ApBMAxgELPDvjkWjsdDrl5PUwe5MO7ZhoRq/4HU2nUWyJmhYtqtM048u+5+JZVFxMc+BckmVuaLG7AIAK2rCYRdpe7nmID/TsAkWjwBkDQmUo9Hm0tm6+9MFT1wEBIrqJUbJR++BmzHqE8Ib6iZ/XTXO873lB9V+pcfQwVr98H/5Kd3c3+pxDe6cEXdOyvMj+HWQT26mgfBGO63FJotGiV+++NLhNN4xKKVL5SVRlSUHZjPMvOVHT9c/4bpERUtV3cUopKRaLbia7/wasbctfn2oJaHur7wGe7dsHsirasODfCQUvz8CQrocmbO5b8PcqprtSGxWnWR1TBSSx+rrrVMOoYb7PAEjlB8+5L0dUahfyj//uice2W1aHUEZCxwS0/bSphxXc74ESxc8N/w0kcPOcRsc1SXMSS0Rzn9ww4uLlyDstmaRpy2LTz18yWdOM1Z7j4G1ZzYFzQikt2raT6cvejqQ0NW0f3kGkOhkGer7H+R7P9g+AJEuDtKH5nBvkOgAsjAVtI2oj7jQLYw8hPFFffxO2RIyxIxWzB1tIWaFQeHjr0z/ZYVkdFLPn8DemGHQAhScn72ZO8UGIxIfQRiQoZhmN1p4FV11zUVnQHEEbWachZek0m/mRlU2qYazCBvyIhewhXIaUOXahkN/ffydSli5RxjlBBalcSmwPygre69/L8/uzIElSOSmI8MaBmuRGQZt478jZiDrNmjoVrzg3a42bI6qmYEtUVSBGylSMZfaDL/48/YrV0UGxmwicQDgqSGX9TEjiKFJOeJ3lnYcFbbwU24gEzgCjZnwmXPnJ88V7R7BTGDGnCYGxrc2fZa2YoevGx7EVwpaoiuuLQiS18/lMX1//15Cs9PbtvDShmrf08pYLVn9245yPrpgkaMOSpkRbpriW5zM2UDqENkSNADUpZl+AppGjbcScVjJTj6YUJSJhK1SFw/DO8mUlQh3b/u4ff5HeZaXTgrJQuKS6pt9VMy4xTzPN25E2ETtLtD066R9QcB4HtWaQNkw+AW3z4apdi0aSthFxWknGnieGJcaF2AJhK1Sx0zjnVJIkO5/v69+3/xuCsrY21tyclDEJzFt22RLdNGcN9PUUNd1YdvaSFR/A2CkoDGnz+9ld3M46QCU6JLZxkCWghvSVkaRtRJxWGpZoRvw2KRiWVEUZB2CSEiHFQv7bf3g2vbe5vR0dzltagMGMGYqhGilCRB8PETUixeNRIRsJR4h4BRR+ctIOyOd/CmqMlmMbXjg7w6gRbYXL3lwwUrQdt9NKMvY869LzdMNsxrqMYCCu0DjnTJJlWshn9+577e1vImVdqZTfnAwoW3Da1OV6LPY+V3QVJOI6DlN1bQnGTix4g5gXjPv8HLsL7JwPhA49Lw5KBGic/OtI0XbcTivHHCN6azAsqTrgcklWiGMXvrFt4y/6QsqgBYBNam7WVNO8WQiXPGyHOGeKqtKoIWgLDAcwmEnXTfgDKxSeAi2OtHlh1pXA2Y+0nQerds0fCdqOy2llyjDmRM1ZwbCkOspkpCyX27WrZ/d3sQ4TlIXy+MknnfoJwzxAuBQipcNUzVg875KVs8u0IWzYpGb4nWDn0cWD54YuF7RJN40EbcfltJAyydCNFFadFd6RQ41TWSaOk7/nb88+m2kJYhlgLEPh0jiMcClESkUhWswUThDHIVTbDgkeedcWZhd+ASrSxoOetJxJzUUjQdsxOw2baDEsWXr5Ct2IBjFn6EjuKIaxTFYUms/lXt2xbesDWHeFsUx8buPk8Ws0w5zoe65/YFdREilV3finudbyOYFIibHNCmjb738N3KLQlsqHgVlEUYHG6HHHtmN1mmiiJ8yeraumeZNIa6WYU7lxSiViF/J3vf3SSzmxigAAKCmdfc7FCU3Xv4jCJRzmQpRo0/WYcEKZNhz3PXLSRpbPdB5MW8alpnkeXPXGOccT247JaShj49WdfMoZV+imOcULMlvFnzVIWfavr216ZR2O6bpSKU+0TYRw84TEtbph1ofC5SElpcPSVhou56U7oaxIcdTgGCiGAlqMEk1pFdc2ALNqq/hEh5gYljQ1N0d1TbuBeZUNSw4wbMyJY9u37dzZZXd24nEEkhIKl6qufbYS4bJMmxHDAfRw2n7Y8BzL9m+CiElB1iWIRCkU3Q28t2cRr2+4GTYkZdh+bHsgVTutNCypn3DaNUY0NsHD+WM1lAH4SiRCC7nstn1/3PyYoKwr5ZeEy3hD4gZNN+OVCJcl2jTdXDTbWtVcjm2CNsJZjt8GJEK46/2G54oXemtrFvrfGf8ctLcDtKY8SA1RhKuwap1GOtvb/fddeOE4TS3HnMoV2dA4EFIo5G/p7u4uCsqSSWyb/NmLrXerqn4VSkqVCpdIG3YhUVMfThva5t5fw56eFn9t7QL/WzXPCLpENk2x2pc/tCD2/KwpIhYnq/NDVU7DmIPyTGLciZ/VTLORed5Bme1IJihTItTOZbdsfOzh9SFlXikJmLXjvqQZulGNpIS0eY6NtLXMbbusdTCT4jRmWtF7oKErOCYi6Ir/ufmsxF/O+UmkJtYlaZHbAYvxdquqC1+500IZe9rixY2qqn7ed4uHzWxHdhwntl1AKlgwYRo0j7k7UOgVg6gqDLsQ1CANwxBdQqkXDvZ3N8jALal229zp4/967o9VGtks6ZFlvM9lsqlebD5/5vsB0gw6wiXpCqxip4kNHkJ4fc0J12mGWePjsIRUPiwJY5lUyGb/+zePrXsGKSsNS7A+w2PdseeNB+x8bhf2ophhKzj+kCEiYZeg6XrLHOvShWXaOiwKqVYvtvnvZ8uq/ntJi6wAHyjPuD4uYFIjoiha9KuCtiqsMqeJE2xjMy6yTlY19ZPVlhjikuPYzfchXxCU8QMowwVl+e3nnsu5jnMf9qI4Pq/iPARtVNBmDtLWlmYYswZe2/NH5njbuMc8wPIjkK0kPuAx2VA/bv72rGlgifdW5I+K3lSSsePjam5QdcPkYiRX+S3EOfcVVcMe87lNHQ9vGEpZyULaSF/Pru8Xcrk+1NeGT5iObNjzosKiG0bznKWXnxPSRqGzWYK2Nwqenb8LZEDdqmQoNjFqRuSIoQe0pSuLbUd3GlLWZrEzMbNp+uXVZLby0RFCPM/lhUIhKeLzAbEsNLEO/4dnn93rOsX7UV8bMs+syALaZDBVdbBLaOkS2+KZV158wuu1dxBdxp40oJgL2rikq1b0t9NOr5S2ozpNyMpAeG1tbVLVdK3akVyJMjuff2pT+pHnSyrvobzQFdRNJLNv3785hfx+IiZMlcebgDabaeaQTNpmUWjppNAGRd9zvg4REYfDVQZBm09jEUUxar9SKW1HdFrpBGd+xGrSdH2pV7SrKmSFMkgIcYuOm81lBGVHthTDsmbrL5/cbduFh2SkraRUVGhBJpXB0LTB2NbahYGf7M+8+ajXW/gH0Q6ijVFdXR57/gNTKqHtqKThxk58XN3NKPxxBthB4/QXe6ejvoBDEWOZk88/vvmJx146EmUlwwkU0ra/t++bTqGQJxjdq6QNJ2HDaMOlQIxtrTttz7XvBvUA2hhnUkyNSFr0uiCTHjm2Hd5pYUnw/sXWJEVVl+L9L0UUVVYUqaKXrEiKpqqOXbD7BzLt4vPCBy+OaCjzdHTQ3z+zfqfj5B+SI8dAG4SZdChtGNs4kMyunY94vYVXD6QNsh6TNPXS+Mapp4m67QiZ9KhF5AwcbLx7equkSLEwnlVmhHFZikh2Lv/qpice2RJm28rqIZxpplL8zI+uOLkxkdguUWqEE8GjHm/ZMDPKMu3v7T134+Prfi0oX7OHQGuXF98yZ412Yu13eL9bKj/QPFKjyMW9mfv7P7Dxk1gQAykt3Qy3yg/i+Gww+FZoVkeHGD63rLz6uzV1dde4dsGrZvjMgftKRJVyAwNdv153XwuWOan2VHDR/rPRSJx4RrdkaBO542ErjDMFDhIBxn07u2/PNGf+tlfEhSYH14sVTcDxKu3Zs4c0NDRURkpo+DstLS3s4AWWo1tTGNsGcgNrNUO/UqJUDQfQFV3oUt2mGUbzh6wrsEv4L6s7pO38rpy/9bR7JN34FjihU9A9PvekWlU37PiXHAJrgFs0mHRVSloySYNyY2wN+8aSk4O9tDZ/4WWrfxCrqb2qatqColrKZzMbfvWj+xYOo62zyUwkGrYfmjYvn3tz91R74Z9fOxRthyONYEA+2MdjZuJ2DvfSSKa/725V1VZSSiNV0RYqIKputIYKyIYyba1dWXdr/B5J14fTxrgn1WimXhj3ZZvAvxyKtkOQJPaJOWpbxvjEFLdY9CV8knWUzWeMK5GINJDpfw23H0uJo0zbqn/+Yax23JVV0wbcj2Bsy2Y7f/Wj77cO0sYBOqeaifEN2yVdm8iLHoorQ2NbLvfG7qn2ud2vQztCNBjbDiSNJJPt5OmnL9Jj9eN/aUTjp/piqjPqPhOVGK5hKFTOz1xsTXvxZx2vQns7bYKwbuvruTuiaSslSpWqaAsVEFXTW+Z9bGVLKpXqDGhrIdDanfW2xO+V6ox7RWwLHgYvxbaolhh3rU3gC4K21OB9N6xOKw1po+9t/JwRjZ1aLOSLzPMYc93Rf3kucx2nqBmGEa2tvTV4oKybBI13B9369Podrm13yBG1+i4BcIovgx6NDs5Jw7ptv933A683/yZRxeJMSVmReNbnkqp+wtjQdIKo24aou0OdRvEZpvefd0mDZuhf9oOHvhSRjsfoRQhR3KLja4axYtbFg7sa6SCDkVwmd7fr2B5uS1YTLYbEtoXlWQL2pNglzH95wC8W14JOsRcY7El95ku1Wlypqb32QHW3/OVWR4cI/okTxt+s6cY4MdioQmQcIcMHygB7zmhN9I7yZwaLLvSFpx7dZtvOE7j5jZmxmu8s0WYOVXdLtL2950Gvzx5OGwcJsj6XVfVT5vPTGsMuQcQp4bRwi5Hh//JB043VxyL/jJSFEyZfN6OL8LHtwc0gYSSX23+HoK3KC1qeJRiHoO3Df8v4tn2voA1IuK4KhAva9Bo5Ev9c2JMKfw1bSTJqondE1IhSrfwzGkYJhahp4gNlEtZuofMoNv5Owf45CgjAebAZVKGhAiKj3mboYqVUzBJKtL3Re5+gLSLEz7LeJmjT1DVDaKO0pDzM/eiKVt0wL8KYUtUW4ygY7oTgBpJuRs9esPyylWJnpDkcvwGQfDZ3p1ssVvfYUJAYxYNqqqafN/OSlbNFkinFtotfHvDtwjdBH66AcC+gTVFrviho62wuB1TJqInfEyjMo+CFYzFcgWeMa3o0eeKMGQZuEuHKaDKZJM8/+ePfOXbhaSFXVRvbxGORERKNmTeWD6tMW9/3vd5SbCvXZSV1d42+afpJ+F4xEVqw7IrLzWjsg4KyKjZ/RtNwao+POupm9NQp75l+ban0CKVyks1nb8HC+1hiWzi5+vBsa/lMcdsjbWBRQZtX+HqQSUsPqmHdxhh2CZoWE7ME+u6ZF8R102yv9AHWMTaKky/dNK6fvvDCk7APRU0OM+nm9KNb7UL+KRQ5q45tAW3UMGKDtAUaGtn/178/6PfabwzT27DkGhDq7tXGb6ZOpxPfM+EWVdMneq6L0rRIDJiYRup1PIZP4mFS0g0zXj9xwlqR6QdFBJLLOaki3h3i+YFBre5wx14ykaFxTqrpF+FDuMNoa9ubdYuF20AbEtuwr/QYSJqiarHx36ayElnFfE9o+XgFGGPM8zzPLXruoOGfj/7C3yuZ63m+hxPlQcOPrzhiiuMIft93HLvIw3XQUibF2Lb5iYdfKmSzjxAq4QeLjIffgb8nzsH13KLrFvGFfx96AUN1lyuSckLwc9y7QtqSNPP3Fx5yewtbiC4eVAu7BHxmnnNCySn/CwVF5xW39sOnAAAAAElFTkSuQmCC" alt="AS4">AS4Field <small>__VERSION__</small></div>
  <button class="proj none" id="projBtn" title="Project: everything that belongs to one excavation"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M3 6a1 1 0 0 1 1-1h5l2 2h9a1 1 0 0 1 1 1v10a1 1 0 0 1-1 1H4a1 1 0 0 1-1-1z"/></svg><span id="projName">No project</span></button>
  <div class="pill" id="pill"><span class="dot"></span><span id="pillText">not recording</span></div>
  <div class="file" id="fileTop"></div>
  <div class="spacer"></div>
  <button class="iconbtn txt" id="helpBtn" title="Help: buttons and keys (?)">?</button>
  <button class="iconbtn" id="themeBtn" title="Light / dark"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round"><path d="M21 12.8A9 9 0 1 1 11.2 3a7 7 0 0 0 9.8 9.8z"/></svg></button>
  <button class="iconbtn" id="quitBtn" title="Quit AS4Field"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round"><path d="M12 3v9M6.3 6.3a8 8 0 1 0 11.4 0"/></svg></button>
</header>

<div class="layout" id="layout">
<aside class="side" id="side">
  <div class="tabs" id="tabs" role="tablist"><button role="tab" data-tab="survey" class="on">Survey</button><button role="tab" data-tab="station">Station</button><button role="tab" data-tab="layers">Layers</button><button role="tab" data-tab="data">Map &amp; data</button><button role="tab" data-tab="export">Export</button></div>

  <div class="side-scroll" data-pane="survey">
    <section class="card" data-g="file">
      <div class="card-h">Survey file</div>
      <div class="card-b">
        <div class="help">Every day can have its own file: <b>{date}</b> in the name becomes today's date. Corrections (point ID, code, discard) change the survey file itself; undo works until AS4Field is closed.</div>
        <div id="dsInfo"></div>
        <div class="btns"><button class="btn" id="newBtn">New…</button><button class="btn" id="openBtn">Open…</button></div>
        <div id="newForm" class="hidden" style="display:flex;flex-direction:column;gap:8px">
          <div class="row"><label class="f">Folder<input type="text" id="nfFolder"></label><button class="btn" id="nfBrowse">Browse</button></div>
          <label class="f">Name<input type="text" id="nfName"></label>
          <div class="btns"><button class="btn" id="nfCancel">Cancel</button><button class="btn primary" id="nfCreate">Create</button></div>
        </div>
      </div>
    </section>
    <section class="card" data-g="inst">
      <div class="card-h">Instrument</div>
      <div class="card-b">
        <div class="help">Leica: data output to <b>Interface</b>, <b>GSI 16</b>, a mask with <b>coordinates</b> (and Hz, V, slope distance for a station set in AS4Field). Instruments that take commands (GeoCOM, GSI Online) also measure with the <b>Measure</b> button. <b>Replay</b> sends the measurements of a file as if they were measured now, to try everything without an instrument.</div>
        <div class="hint" id="insLock">Stop recording to change the connection.</div>
        <fieldset id="fsRec" style="border:0;margin:0;padding:0;display:flex;flex-direction:column;gap:10px;min-width:0">
        <label class="f" id="insRow">Saved instrument<select id="insSel"></select></label>
        <div class="seg" data-seg="source"><button data-v="serial">Bluetooth / cable</button><button data-v="tcp">Network</button><button data-v="replay">Replay</button></div>
        <div data-show="source=serial" class="col">
          <div class="row"><label class="f">Port<select data-k="serial_port" id="portSel"></select></label>
            <button class="iconbtn" id="portRefresh" title="Look for ports again"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round"><path d="M21 12a9 9 0 1 1-2.6-6.4M21 4v5h-5"/></svg></button></div>
          <button class="btn" id="portFind">Find the instrument</button>
          <div class="alert warn hidden" id="noSerial"><div>pyserial is missing in the Python that runs AS4Field<span id="pyExe"></span>. Bluetooth and cable need it.</div>
            <div class="btns" style="margin-top:8px"><button class="btn" id="pyInstall">Install pyserial</button><button class="btn" id="pyCheck">Check again</button></div>
            <div class="hint" style="margin-top:6px">Or in a terminal: <span class="code" id="pyCmd">python -m pip install pyserial</span><button class="mini" id="pyCopy">Copy</button></div></div>
        </div>
        <div data-show="source=tcp" class="row"><label class="f">Address<input type="text" data-k="tcp_host"></label><label class="f" style="flex:.45">Port<input type="number" data-k="tcp_port"></label></div>
        <div data-show="source=replay" class="col">
          <div class="row"><label class="f">File<input type="text" data-k="replay_path"></label><button class="btn" data-browse="replay" data-key="replay_path">Browse</button></div>
          <label class="unit"><span>Seconds between measurements</span><input type="number" step="0.1" min="0" data-k="replay_interval"></label>
        </div>
        <label class="f">Data format<select data-k="instrument_format"><option value="gsi">Leica GSI</option><option value="sdr33">Sokkia / Topcon SDR33</option><option value="nikon">Nikon RAW</option><option value="rw5">Carlson RW5</option><option value="text">Text (CSV / TXT)</option></select></label>
        <label class="f" data-show="instrument_format=text">Column order<select data-k="text_order"><option value="PENZD">point, east, north, height, code</option><option value="PNEZD">point, north, east, height, code</option></select></label>
        </fieldset>
        <details class="more" id="insMore"><summary>Baud rate, coordinates, codes</summary><div class="col">
          <div data-show="source=serial" class="col">
            <label class="unit"><span>Baud rate (cable)</span><select data-k="baud" data-lock><option>9600</option><option>19200</option><option>38400</option><option>57600</option><option>115200</option></select></label>
            <label class="toggle" title="Some instruments (e.g. Leica TPS1200 with protocol RS232 GSI) wait for an answer after every line and stop with 'no response from external device' without it"><span>Answer every line</span><input type="checkbox" data-k="gsi_ack" data-lock></label>
          </div>
          <div data-show="instrument_format=gsi" class="col">
          <label class="f">The instrument sends
            <div class="seg" data-seg="output"><button data-v="coords">Coordinates</button><button data-v="polar">Angles + distance</button><button data-v="auto">Auto</button></div></label>
          <div data-show="output=polar" class="col">
            <div class="hint">Points are computed from this station. A station the instrument sends (84-86) replaces it.</div>
            <div class="row"><label class="f">Station E<input type="text" data-k="station_e"></label><label class="f">Station N<input type="text" data-k="station_n"></label></div>
            <div class="row"><label class="f">Station H<input type="text" data-k="station_h"></label><label class="f">Instrument height<input type="text" data-k="station_hi"></label></div>
          </div>
          <label class="f">Code lines (41)<select data-k="code_blocks"><option value="before">belong to the next measurement</option><option value="after">belong to the previous measurement</option><option value="sticky">apply until the next code line</option><option value="auto">detect from the file</option><option value="none">ignore</option></select></label>
          <button class="btn" id="codesFrom" type="button" title="If the instrument keeps the codes only in its job: export the job (e.g. as GSI) and take the codes from it. Only measurements without a code get one, matched by point ID.">Codes from an instrument file…</button>
          </div>
          <label class="toggle"><span>Station rows in the list</span><input type="checkbox" data-k="stations"></label>
          <label class="toggle" data-show="source=serial" title="Reflector height, and prism or no prism, every few seconds while recording - if the instrument takes commands (GeoCOM, GSI Online). Off: only before Measure and with each measurement."><span>Watch the reflector height</span><input type="checkbox" data-k="ask_target"></label>
        </div></details>
        <div class="btns"><button class="btn" id="insSave" data-lock title="Keep these settings on this computer, in the list Saved instrument">Save under a name…</button><button class="btn dots" id="insDots" title="More">⋯</button></div>
      </div>
    </section>
    <section class="card" data-g="meas">
      <div class="card-h">While measuring</div>
      <div class="card-b">
        <div class="help"><b>Sounds:</b> one high tone - taken; two low tones - look at it; one long low tone - failed, or connection lost.<br><b>Quick buttons</b> under Next point: the next free feature number, the next free letter for a line, shape types.<br><b>Key:</b> does the same as Measure; also for a Bluetooth button or a foot pedal that sends a key. Click the field and press the key; it measures only after <b>Use this key</b>.</div>
        <label class="toggle"><span>Sounds <button class="mini" id="sndTest" type="button">Listen</button></span><input type="checkbox" data-k="sounds"></label>
        <label class="toggle"><span>Quick buttons</span><input type="checkbox" data-k="quick"></label>
        <label class="unit" data-show="quick=true"><span>Shape types on them</span><input type="text" data-k="quick_types" class="mono wide" placeholder="03 02 01 71"></label>
        <div class="unit"><span>Key that measures</span><input type="text" id="measKey" class="mono wide" readonly placeholder="none - click here"><button class="mini" id="measKeyX" type="button" title="No key">✕</button></div>
        <div class="alert info hidden" id="measKeyNew"><span></span><div class="btns" style="margin-top:8px"><button class="btn" id="measKeyNo">Discard</button><button class="btn primary" id="measKeyOk">Use this key</button></div></div>
      </div>
    </section>
    <section class="card" data-g="warn">
      <div class="card-h">Warnings</div>
      <div class="card-b">
        <div class="help">A point that looks wrong gets a warning, and nothing is changed. 0 switches a warning off. Heights are compared with the three nearest points within 3 m. Numbers of finds and samples are compared with this file, the other days in the project folder and the master file; lines and polygons are not checked, as a wall may be measured in many pieces.</div>
        <label class="f">Numbers of finds and samples<select data-k="num_scope"><option value="all">used once in the whole excavation</option><option value="feature">used once per feature</option><option value="off">not checked</option></select></label>
        <label class="unit"><span>Height differs by (m)</span><input type="number" min="0" step="0.1" data-k="warn_dh"></label>
        <label class="unit"><span>Step within a line over (m)</span><input type="number" min="0" step="0.5" data-k="warn_dl"></label>
        <label class="unit"><span>Outside the limit by (m)</span><input type="number" min="0" step="0.5" data-k="limit_buf"></label>
        <div class="hint" id="limInfo"></div>
        <div class="btns"><button class="btn" id="limDraw">Draw the limit</button><button class="btn" id="limDel">Remove</button></div>
      </div>
    </section>
    <section class="card" data-g="master">
      <div class="card-h">Master file</div>
      <div class="card-b">
        <div class="help">One point list for the whole excavation. Every day keeps its own survey file; at the end of the day its measurements are copied into the master file. Transferred again after a correction, the day's block is replaced.</div>
        <div id="masterInfo"></div>
        <button class="btn primary" id="mfSend">Transfer</button>
        <div class="btns"><button class="btn" id="mfChoose">Choose…</button><button class="btn" id="mfCreate">Create…</button></div>
      </div>
    </section>
  </div>

  <div class="side-scroll hidden" data-pane="station">
    <section class="card" data-g="stcur">
      <div class="card-h">Station in use</div>
      <div class="card-b">
        <div class="help">Every point is computed from this station, also those released on the instrument (they need Hz, V and slope distance in the output mask; without them a point is not taken). Do not orient the instrument again while the station is in use.<br><b>Check:</b> measure a fixed point again. AS4Field takes the nearest one within 0.5 m and shows the difference (known minus measured).</div>
        <div id="stCur" class="col"></div>
      </div>
    </section>
    <section class="card" data-g="stnew">
      <div class="card-h">New station</div>
      <div class="card-b">
        <div class="help">For each known point: choose it, aim at it, <b>Measure</b>. Two points are enough, three or more show errors. If the instrument takes no commands from here, AS4Field waits for the measurement you release on it. The reflector height comes from the instrument; each reading shows the one it was measured with (hr).</div>
        <button class="tgt" id="stTgt" title="Which reflector height counts, and where it comes from"></button>
        <div class="hint">Known points, at least two:</div>
        <div id="stPts" class="stpts"></div><datalist id="stKnown"></datalist>
        <div class="chipset"><span id="stChips"></span><button id="stPick" title="Click a point in the plan">+ in the plan…</button><button id="stAdd" title="Its name or coordinates">+ typed in…</button></div>
        <div id="stRes" class="col"></div>
        <div class="row" id="stSetRow"><label class="f">Station name<input type="text" id="stName" maxlength="16" class="mono" placeholder="e.g. 2026_1"></label><button class="btn primary" id="stSet">Set station</button></div>
        <details class="more"><summary>Instrument height, connection</summary><div class="col">
          <label class="unit" title="Only when the instrument stands over a marked point whose height you want. Empty: the station height is the height of the instrument's axis, and the points come out the same."><span>Instrument height</span><input type="text" inputmode="decimal" id="stHi" class="mono" placeholder="optional"></label>
          <label class="toggle" id="stPushRow" title="Position, orientation and reflector height go to the instrument too (GeoCOM). Its own coordinates and what it records itself then agree with AS4Field. Do not touch the instrument while the station is set."><span>Set it on the instrument too</span><input type="checkbox" id="stPush" checked></label>
          <button class="btn" id="stTest" title="Asks the instrument for its angles, without measuring">Test connection</button>
        </div></details>
      </div>
    </section>
    <section class="card" data-g="fix">
      <div class="card-h">Fixed points</div>
      <div class="card-b">
        <div class="help">The known points of the excavation. For stations and checks their coordinates count, not those of later measurements of the same point. Click one to go to it, change or remove it. <b>From a file:</b> name, east, north, height - or any instrument file.</div>
        <div class="fixl" id="fixList"></div>
        <div class="btns"><button class="btn" id="fixPick" title="Click a measured point or a corner in the plan">Pick in plan</button><button class="btn" id="fixAdd" title="Name and coordinates">Type in</button><button class="btn dots" id="fixMore" title="More">⋯</button></div>
      </div>
    </section>
    <section class="card" data-g="stake">
      <div class="card-h">Stake out</div>
      <div class="card-b">
        <div class="help">Click a point of the list or in the plan: the card says where to aim and how far the prism is off. Needs a station set in AS4Field. While staking out, nothing goes into the survey file.<br><b>Grid:</b> drag it into place, turn it around a point you click, or type its values. Later: click one of its points in the plan, then Move, turn.</div>
        <div class="fixl" id="stkList"></div>
        <div class="btns"><button class="btn" id="stkPick" title="Click a point or a corner in the plan">Pick in plan</button><button class="btn" id="stkGrid">Grid…</button><button class="btn dots" id="stkMore" title="More">⋯</button></div>
      </div>
    </section>
  </div>

  <div class="side-scroll lypane hidden" data-pane="layers">
    <div class="row"><input type="text" id="lyFilter" placeholder="Filter, e.g. 1429 or VF"><div class="seg" id="lySort"><button data-v="name">A-Z</button><button data-v="recent">Recent</button></div></div>
    <div id="lySel" class="lysel"></div>
    <div id="lyList" class="lylist"></div>
    <section class="card" data-g="lnames">
      <div class="card-h">Layer names</div>
      <div class="card-b">
        <div class="help">In the plan, the list and the DXF. <b>Template</b> as in AS4CAD (AS4SETTINGS › Layerstructure): parts separated by the first of <b>_ - . / space | : ;</b> - <b>ID</b> (193), <b>IDstr</b> (0193), <b>Code</b>, <b>*text*</b> (fixed text) and <b>[column]</b>, a field of the feature sheet or a column of the database, e.g. [Dating].</div>
        <label class="f">Named by<select id="lnField">
          <option value="">As in the AS4CAD settings</option><option value="ID">ID (193)</option><option value="IDstring">IDstring (0193)</option>
          <option value="ID_code">ID_code (0193_VF)</option><option value="code_ID">code_ID (VF_0193)</option><option value="IDnumcode">IDnumcode (193_VF)</option>
          <option value="codeIDnum">codeIDnum (VF_193)</option><option value="Template">Template (free)</option></select></label>
        <div id="lnTplBox" class="col"><label class="f">Template<input type="text" id="lnTpl" class="mono" placeholder="*202616*_ID_Code_*RZ*"></label>
          <div class="row" id="lnColBox"><input type="text" id="lnColPick" list="dbColsList" placeholder="Add a column"><button class="btn" id="lnColAdd">Add</button></div></div>
        <datalist id="dbColsList"></datalist>
        <div class="hint" id="lnPreview"></div>
      </div>
    </section>
    <section class="card" data-g="lcol">
      <div class="card-h">Colours</div>
      <div class="card-b">
        <div class="help">Of lines and polygons. One layer: click its colour square in the list; right-click it to go back. A chosen colour wins over the colours from the database. Points keep their symbols. The colours go into the DXF (layer colours) and the GeoPackage (QGIS styles).</div>
        <div id="dbColBox" class="col">
          <label class="f">Colour by a column<input type="text" id="dbColCol" list="dbColsList" placeholder="(not used)"></label>
          <div id="dbColFrom" class="row"><label class="f">Take the colours from the column<input type="text" id="dbColSrc" list="dbRgbList" placeholder="with colour values"></label><button class="btn" id="dbColTake">Take</button></div>
          <datalist id="dbRgbList"></datalist>
          <div id="dbColList" class="colmap"></div>
          <div class="btns" id="dbColBtns"><button class="btn" id="dbColAuto">Colours for all values</button><button class="btn" id="dbColClear">Remove</button></div>
        </div>
        <div class="hint" id="dbColHint"></div>
      </div>
    </section>
    <section class="card" data-g="lsym">
      <div class="card-h">Symbols</div>
      <div class="card-b">
        <div class="help">AS4CAD draws the symbols and colours of AS4CAD, its defaults or those of a settings file (as4cad_settings.dat). Per symbol: drawn while the view is at most this wide (0 = always), and its size.</div>
        <div class="seg" data-seg="sym_style"><button data-v="cad">AS4CAD</button><button data-v="field">Field</button></div>
        <div data-show="sym_style=cad" class="col">
          <div id="cadInfo" class="hint"></div>
          <div class="btns"><button class="btn" id="cadChoose">Settings file…</button><button class="btn" id="cadReset">AS4CAD defaults</button></div>
        </div>
        <details class="more"><summary>Zoom and size per symbol</summary><div class="col"><div id="symZoom" class="symz"></div><button class="btn" id="symZoomReset">Defaults</button></div></details>
      </div>
    </section>
  </div>

  <div class="side-scroll hidden" data-pane="data">
    <section class="card" data-g="dat">
      <div class="card-h">Plans and data</div>
      <div class="card-b">
        <div class="help"><b>Files:</b> DXF, Shapefile (also as ZIP), GeoPackage, GeoJSON, KML/KMZ, GPX, point lists and instrument data of earlier days. <b>From the web:</b> WFS, WMS or the address of a file, fetched only when you ask. Click a corner in the plan to read its coordinates.</div>
        <div id="layerList" class="col"></div>
        <div class="btns"><button class="btn" id="addData">Add file…</button><button class="btn" id="addWeb">From the web…</button></div>
      </div>
    </section>
    <section class="card" data-g="crs">
      <div class="card-h">Coordinate system</div>
      <div class="card-b">
        <div class="help">Needed for a map and for data in another system (KML, GPX). DXF and Shapefiles in the system of the survey need nothing.</div>
        <div id="crsInfo" class="hint"></div>
        <div class="row"><label class="f">EPSG code of the survey<input type="text" id="crsInput" placeholder="e.g. 31256, 32633, 25832"></label><button class="btn" id="crsSet">Set</button></div>
        <button class="btn" id="crsLocal">Local system (no map)</button>
      </div>
    </section>
    <section class="card" data-g="map">
      <div class="card-h">Online map</div>
      <div class="card-b">
        <div class="help">Loaded from the internet while it is switched on. It needs the coordinate system of the survey. A WMS goes into Plans and data (From the web).</div>
        <label class="toggle"><span>Show the map</span><input type="checkbox" data-k="map_on"></label>
        <label class="f" data-show="map_on=true">Background<select id="mapSrc"></select></label>
        <div id="tileAdd" class="hidden"><label class="f">Name<input type="text" id="tileName" placeholder="e.g. City map"></label>
          <label class="f">Tile URL with {z} {x} {y} (any order)<input type="text" id="tileUrl" placeholder="https://.../{z}/{x}/{y}.png"></label>
          <div class="btns"><button class="btn" id="tileCancel">Cancel</button><button class="btn primary" id="tileOk">Add to the list</button></div></div>
        <label class="f" data-show="map_on=true">Opacity<input type="range" min="0.1" max="1" step="0.05" data-k="map_opacity"></label>
        <div class="hint" id="mapHint"></div>
      </div>
    </section>
    <section class="card" data-g="dbase">
      <div class="card-h">Database</div>
      <div class="card-b">
        <div class="help">A table or database joined to the plan by the feature number: its columns show on hover and in the table Features under the plan, can go into layer names ([column]) and can colour lines and polygons. Read only, nothing is written into it. Online sources are read only when you press Load.</div>
        <div class="hint" id="dbInfo"></div>
        <details class="more" id="dbMore"><summary>Source</summary><div class="col">
        <label class="f">Kind<select id="dbProv"></select></label>
        <div data-db="file"><div class="row"><label class="f">File<input type="text" id="dbPath" placeholder="CSV, Excel, Calc, dBase, Access, Base, SQLite"></label><button class="btn" id="dbBrowse">Browse</button></div></div>
        <div data-db="airtable" class="col"><label class="f">Base ID or link<input type="text" id="dbBase" placeholder="appXXXXXXXXXXXXXX or https://airtable.com/…"></label>
          <label class="f">Table ID or name<input type="text" id="dbTableId"></label><label class="f">View (optional)<input type="text" id="dbView"></label></div>
        <div data-db="postgres mysql filemaker" class="col"><div class="row"><label class="f" style="flex:2">Server<input type="text" id="dbHost" placeholder="host or address"></label><label class="f" style="flex:1">Port<input type="text" id="dbPort"></label></div>
          <label class="f">Database<input type="text" id="dbName"></label><label class="f">User<input type="text" id="dbUser" autocomplete="off"></label></div>
        <div data-db="gsheets"><label class="f">Link of the sheet<input type="text" id="dbGs" placeholder="https://docs.google.com/spreadsheets/…"></label></div>
        <div data-db="airtable postgres mysql filemaker" class="col"><label class="f"><span id="dbPwLabel">Password</span><input type="password" id="dbPw" autocomplete="new-password" placeholder="kept for this session"></label>
          <label class="toggle" id="dbRememberBox"><span>Remember (encrypted for your Windows account)</span><input type="checkbox" id="dbRemember"></label></div>
        <div data-db="file postgres mysql filemaker"><div class="row"><label class="f"><span id="dbTblLabel">Table / sheet</span><select id="dbTable"><option value="">(first)</option></select></label><button class="btn" id="dbTables">List</button></div></div>
        <label class="f">Feature number in column<input type="text" id="dbKey" list="dbKeyList" placeholder="(after loading)"></label>
        <datalist id="dbKeyList"></datalist>
        </div></details>
        <div class="btns"><button class="btn" id="dbLoad">Load</button><button class="btn" id="dbClear">Disconnect</button></div>
      </div>
    </section>
  </div>

  <div class="side-scroll hidden" data-pane="export">
    <section class="card" data-g="day">
      <div class="card-h">End of the day</div>
      <div class="card-b">
        <div class="help">Check first: click a number to go to the point. <b>Finish the day</b> then does what is chosen: the day's points into the master file, files for GIS and CAD, a report as text, and a backup of the project folder as ZIP, read again after writing (photos and videos that lie in the folder are left out). A backup can be opened again: folder button at the top, Open a backup.</div>
        <button class="btn" id="dayCheck">Check the measurements</button>
        <div id="dayList" class="col"></div>
        <details class="more" id="dayMore"><summary id="daySum"></summary><div class="col">
          <label class="toggle" id="dayMaster"><span>Transfer into the master file</span><input type="checkbox" data-day="transfer"></label>
          <label class="toggle"><span>GeoPackage</span><input type="checkbox" data-day="gpkg"></label>
          <label class="toggle"><span>DXF</span><input type="checkbox" data-day="dxf"></label>
          <label class="toggle"><span>Shapefiles</span><input type="checkbox" data-day="shp"></label>
          <label class="toggle" id="dayCols" title="Columns of the feature sheet and the database, in GeoPackage and Shapefiles"><span>With the columns of the features</span><input type="checkbox" data-k="export_cols"></label>
          <label class="toggle"><span>Report of the day</span><input type="checkbox" data-day="report"></label>
          <label class="toggle" id="dayBkOn"><span>Backup of the project (ZIP)</span><input type="checkbox" data-day="backup"></label>
          <div class="hint" id="dayNoProj">A backup needs a project (button with the folder at the top).</div>
          <div id="dayBk" class="col">
            <div class="row"><label class="f">Backup goes to<input type="text" data-k="backup_dir" placeholder="another disk, USB stick, network"></label><button class="btn" data-browse="folder" data-key="backup_dir">Browse</button></div>
            <div class="hint" id="dayBkInfo"></div>
          </div>
        </div></details>
        <button class="btn primary" id="dayGo">Finish the day</button>
        <div id="dayRes" class="col"></div>
      </div>
    </section>
    <section class="card" data-g="save">
      <div class="card-h">Save or print</div>
      <div class="card-b">
        <div class="help"><b>Point list:</b> NAME_as4.csv, as AS4RAW writes it, is always up to date next to the survey file; in AS4CAD: AS4IMPORT. Here a copy is saved.<br><b>DXF:</b> the plan as AS4IMPORT draws it: layer names, 3D polylines, symbols as blocks, labels; points entered by hand on the layer as4_manual. For the full AS4CAD drawing with attributes use the point list.<br><b>GeoPackage, Shapefiles, GeoJSON:</b> polygons (with the postholes), polylines, pointdata and vertices as in AS4 Synthesis, in 3D. If the feature sheet is filled in or a database is loaded, you are asked whether these columns go along.<br><b>On paper:</b> print at 100 %, or save as PDF in the print window.</div>
        <div class="acts">
          <button data-export="csv"><b>Point list</b><span>CSV for AS4CAD, QGIS</span></button>
          <button data-export="dxf"><b>DXF</b><span>plan with layers, symbols</span></button>
          <button data-export="gpkg"><b>GeoPackage</b><span>for QGIS, with colours</span></button>
          <button data-export="shp"><b>Shapefiles</b><span>four layers</span></button>
          <button data-export="geojson"><b>GeoJSON</b><span>one file</span></button>
          <button id="exPlan"><b>Plan on paper</b><span>to scale, A4 or A3</span></button>
          <button id="exTags"><b>Find tags</b><span>to print</span></button>
          <button data-table="finds" id="exFinds"><b>Finds and samples</b><span>CSV table</span></button>
          <button data-table="features" id="exSheet"><b>Feature sheet</b><span>CSV table</span></button>
        </div>
        <button class="btn" id="openFolder">Open the folder</button>
      </div>
    </section>
  </div>
  <div class="side-foot" id="sideFoot"><button class="btn primary big" id="runBtn">Start recording</button></div>
</aside>

<div class="mapwrap">
  <div class="mapbox" id="mapbox">
    <canvas id="plan"></canvas>
    <div class="last" id="last"></div>
    <div class="tools">
      <div class="tgr">
        <button class="iconbtn" id="zIn" title="Zoom in (+)"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M12 5v14M5 12h14"/></svg></button>
        <button class="iconbtn" id="zOut" title="Zoom out (−)"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M5 12h14"/></svg></button>
        <button class="iconbtn" id="zFit" title="Whole survey (F)"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M4 9V4h5M15 4h5v5M20 15v5h-5M9 20H4v-5"/></svg></button>
      </div>
      <div class="tgr">
        <button class="iconbtn" id="editBtn" title="Edit: move points, put new points into lines (E)"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M4 20h4L19 9l-4-4L4 16z"/><path d="M13.5 6.5l4 4"/></svg></button>
        <button class="iconbtn" id="measBtn" title="Ruler: distances and areas (M)"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M3 17 17 3l4 4L7 21z"/><path d="M7 13l2 2M10 10l2 2M13 7l2 2"/></svg></button>
        <button class="iconbtn" id="undoBtn" title="Undo the last correction (Ctrl+Z)"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M9 14 4 9l5-5"/><path d="M4 9h10a6 6 0 0 1 0 12h-3"/></svg></button>
      </div>
      <div class="tgr">
        <button class="iconbtn txt" id="btn3d" title="3D view (3)">3D</button>
        <button class="iconbtn" id="tableBtn" title="Table of the measurements, messages (T)"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><rect x="3" y="4" width="18" height="16" rx="2"/><path d="M3 10h18M3 15h18M9 10v10"/></svg></button>
        <button class="iconbtn" id="viewBtn" title="What the plan shows (V)"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M4 7h9M19 7h1M4 17h1M11 17h9"/><circle cx="16" cy="7" r="2.6"/><circle cx="8" cy="17" r="2.6"/></svg></button>
      </div>
    </div>
    <div class="pickbar hidden" id="pickBar"><span id="pickTxt"></span><button id="pickX">Cancel</button></div>
    <div class="tip hidden" id="tip"></div>
    <div class="measbox hidden" id="measBox"></div>
    <div class="coord"><div class="chipbox scale" id="scale"><span id="scaleTxt"></span><i id="scaleBar"></i></div><div class="chipbox mono" id="cursor"></div></div>
    <div class="attr" id="attr"></div>
    <div class="leg3d hidden" id="leg3d">
      <button class="mini" id="more3">3D view…</button>
      <div class="seg" id="col3Seg"><button data-v="z" class="on" title="Colours show the heights. Pink: no height, drawn on the floor">By height</button><button data-v="plan" title="The colours of the plan">As in plan</button></div>
      <div id="rampBox" title="Drag the ends or type the heights: what is lower or higher turns grey. Auto: 2 % to 98 % of all heights, the rest takes the end colours"><div class="ramp" id="ramp"><i class="in" id="rampIn"></i><i class="rh" id="rhLo" tabindex="0" role="slider" aria-label="Lowest colour"></i><i class="rh" id="rhHi" tabindex="0" role="slider" aria-label="Highest colour"></i></div><div class="rl"><input id="zLo" inputmode="decimal" aria-label="Height of the first colour"><button class="mini" id="zAuto">Auto</button><input id="zHi" inputmode="decimal" aria-label="Height of the last colour"></div></div>
      <label class="exr" title="Vertical exaggeration"><span>Heights</span><b id="exTxt">1×</b><input type="range" id="exRange" min="1" max="20" step="1" value="1"></label>
      <label class="exr" title="How far things are drawn. It starts with what the plan showed (double-click: back to that); right end: everything"><span>Distance</span><b id="arTxt"></b><input type="range" id="arRange" min="0" max="100" step="0.5"></label>
      <div class="seg" id="flySeg"><button data-v="orbit" class="on" title="Drag: turn · right button or Shift + drag: move · wheel: zoom">Orbit</button><button data-v="fly" title="W A S D: fly · Q / E: up and down · Shift: faster · drag: look around · wheel: speed">Fly</button></div>
    </div>
  </div>
  <div class="drawer" id="drawer">
    <div class="drawer-h"><div class="seg" id="dtabs" style="width:auto"><button data-d="rows" class="on">Measurements</button><button data-d="db" id="dtabDb">Features</button><button data-d="finds" id="dtabFinds">Finds</button><button data-d="log">Messages</button><button data-d="raw">Raw data</button></div>
      <span class="muted" id="rowsInfo"></span><span class="spacer"></span><button class="mini hidden" id="fdFields" title="Fields that can be filled in">Fields…</button><button class="mini hidden" id="fdTags">Tags…</button><button class="mini hidden" id="dbColsBtn" title="What this table shows">Columns…</button><input type="text" id="search" placeholder="Search point ID or code"></div>
    <div class="scroll" id="dRows"><table class="mt"><colgroup><col style="width:6%"><col style="width:20%"><col style="width:16%"><col style="width:15%"><col style="width:15%"><col style="width:12%"><col style="width:16%"></colgroup><thead><tr><th>#</th><th>Point ID</th><th>Type</th><th class="num">X</th><th class="num">Y</th><th class="num">Z</th><th>Code</th></tr></thead><tbody id="rows"></tbody></table><div class="nothing" id="noRows">No measurements yet.</div></div>
    <div class="scroll hidden" id="dLog"><ul class="log" id="log"></ul></div>
    <div class="scroll hidden" id="dDb" tabindex="0"><table class="dbt"><thead id="dbHead"></thead><tbody id="dbRows"></tbody></table><div class="nothing" id="noDb">No features yet.</div></div>
    <div class="scroll hidden" id="dFinds"><table class="dbt"><thead id="findHead"></thead><tbody id="findRows"></tbody></table><div class="nothing" id="noFinds">No finds (71) or samples (51) yet.</div></div>
    <div class="scroll hidden" id="dRaw"><ul class="log" id="raw" style="font-family:var(--mono);font-size:11.5px"></ul></div>
  </div>
</div>
</div>

<div id="print"></div>
<div class="toasts" id="toasts"></div>
<div class="veil" id="veil"><div class="modal" id="modal"></div></div>
<div class="bye" id="bye"><div><h2>AS4Field has ended.</h2><p class="muted">You can close this window.</p></div></div>

<script>
/* ---------- coordinate systems: PROJ strings, own projection code ---------- */
const Proj = (() => {
  const D2R = Math.PI / 180, R2D = 180 / Math.PI;
  const ELL = {WGS84: [6378137, 298.257223563], GRS80: [6378137, 298.257222101], bessel: [6377397.155, 299.1528128],
    intl: [6378388, 297], clrk66: [6378206.4, 294.978698214], clrk80ign: [6378249.2, 293.4660212936], airy: [6377563.396, 299.3249646],
    krass: [6378245, 298.3], mod_airy: [6377340.189, 299.3249646], WGS72: [6378135, 298.26], aust_SA: [6378160, 298.25], helmert: [6378200, 298.3]};
  const DATUM = {WGS84: ["WGS84", [0, 0, 0]], NAD83: ["GRS80", [0, 0, 0]], ETRS89: ["GRS80", [0, 0, 0]],
    potsdam: ["bessel", [598.1, 73.7, 418.2, 0.202, 0.045, -2.455, 6.7]], hermannskogel: ["bessel", [577.326, 90.129, 463.919, 5.137, 1.474, 5.297, 2.4232]],
    OSGB36: ["airy", [446.448, -125.157, 542.06, 0.15, 0.247, 0.842, -20.489]], nzgd49: ["intl", [59.47, -5.04, 187.44, 0.47, -0.1, 1.024, -4.5993]],
    NAD27: ["clrk66", [-8, 160, 176]], carthage: ["clrk80ign", [-263, 6, 431]], ire65: ["mod_airy", [482.53, -130.596, 564.557, -1.042, -0.214, -0.631, 8.15]]};
  const UNITS = {m: 1, km: 1000, ft: 0.3048, "us-ft": 1200 / 3937, yd: 0.9144, cm: 0.01};

  function parse(def) {
    const p = {};
    for (const tok of String(def).trim().split(/\s+/)) {
      if (!tok.startsWith("+")) continue;
      const i = tok.indexOf("=");
      if (i < 0) p[tok.slice(1)] = true; else p[tok.slice(1, i)] = tok.slice(i + 1);
    }
    const c = {proj: p.proj, lat0: +(p.lat_0 || 0) * D2R, lon0: +(p.lon_0 || 0) * D2R, k0: +(p.k_0 || p.k || 1),
      x0: +(p.x_0 || 0), y0: +(p.y_0 || 0), lat1: p.lat_1 !== undefined ? +p.lat_1 * D2R : null,
      lat2: p.lat_2 !== undefined ? +p.lat_2 * D2R : null, latts: +(p.lat_ts || 0) * D2R, toMeter: 1, towgs84: null};
    let a, rf;
    if (p.datum && DATUM[p.datum]) { [a, rf] = ELL[DATUM[p.datum][0]]; c.towgs84 = DATUM[p.datum][1]; }
    if (p.ellps && ELL[p.ellps]) [a, rf] = ELL[p.ellps];
    if (p.a) { a = +p.a; rf = p.rf ? +p.rf : (p.b ? (+p.b === a ? 0 : a / (a - +p.b)) : (rf || 0)); if (p.R) { a = +p.R; rf = 0; } }
    if (p.R) { a = +p.R; rf = 0; }
    if (!a) { [a, rf] = ELL.WGS84; }
    c.a = a; c.f = rf ? 1 / rf : 0; c.es = c.f * (2 - c.f); c.e = Math.sqrt(c.es);
    if (p.towgs84) c.towgs84 = p.towgs84.split(",").map(Number);
    if (!c.towgs84) c.towgs84 = (c.proj === "merc" && c.f === 0) ? [0, 0, 0] : (p.ellps === "WGS84" || p.ellps === "GRS80" || !p.ellps && !p.datum ? [0, 0, 0] : null);
    if (p.nadgrids && !c.towgs84) c.towgs84 = [0, 0, 0];
    if (p.units && UNITS[p.units]) c.toMeter = UNITS[p.units];
    if (p.to_meter) c.toMeter = +p.to_meter;
    if (c.proj === "utm") {
      c.proj = "tmerc"; c.lon0 = ((+p.zone - 1) * 6 - 180 + 3) * D2R; c.k0 = 0.9996; c.x0 = 500000; c.y0 = p.south ? 10000000 : 0; c.lat0 = 0;
    }
    const make = {longlat: longlat, latlong: longlat, tmerc: tmerc, etmerc: tmerc, merc: merc, lcc: lcc, somerc: somerc}[c.proj];
    if (!make) throw new Error("projection '" + c.proj + "' is not supported yet");
    make(c);
    return c;
  }

  function longlat(c) {
    c.fwd = (lon, lat) => [lon * R2D, lat * R2D];
    c.inv = (x, y) => [x * D2R, y * D2R];
    c.geographic = true;
  }

  // Transverse Mercator, Krueger series to 6th order (Karney 2011)
  function tmerc(c) {
    const n = c.f / (2 - c.f), n2 = n * n, n3 = n2 * n, n4 = n3 * n, n5 = n4 * n, n6 = n5 * n;
    const A = c.a / (1 + n) * (1 + n2 / 4 + n4 / 64 + n6 / 256);
    const al = [0, n / 2 - 2 * n2 / 3 + 5 * n3 / 16 + 41 * n4 / 180 - 127 * n5 / 288 + 7891 * n6 / 37800,
      13 * n2 / 48 - 3 * n3 / 5 + 557 * n4 / 1440 + 281 * n5 / 630 - 1983433 * n6 / 1935360,
      61 * n3 / 240 - 103 * n4 / 140 + 15061 * n5 / 26880 + 167603 * n6 / 181440,
      49561 * n4 / 161280 - 179 * n5 / 168 + 6601661 * n6 / 7257600,
      34729 * n5 / 80640 - 3418889 * n6 / 1995840, 212378941 * n6 / 319334400];
    const be = [0, n / 2 - 2 * n2 / 3 + 37 * n3 / 96 - n4 / 360 - 81 * n5 / 512 + 96199 * n6 / 604800,
      n2 / 48 + n3 / 15 - 437 * n4 / 1440 + 46 * n5 / 105 - 1118711 * n6 / 3870720,
      17 * n3 / 480 - 37 * n4 / 840 - 209 * n5 / 4480 + 5569 * n6 / 90720,
      4397 * n4 / 161280 - 11 * n5 / 504 - 830251 * n6 / 7257600,
      4583 * n5 / 161280 - 108847 * n6 / 3991680, 20648693 * n6 / 638668800];
    const e = c.e, kA = c.k0 * A;
    function xieta(phi, lam) {
      const s = Math.sin(phi);
      const t = Math.sinh(Math.atanh(s) - e * Math.atanh(e * s));
      const xp = Math.atan2(t, Math.cos(lam)), ep = Math.atanh(Math.sin(lam) / Math.sqrt(1 + t * t));
      let xi = xp, eta = ep;
      for (let j = 1; j <= 6; j++) { xi += al[j] * Math.sin(2 * j * xp) * Math.cosh(2 * j * ep); eta += al[j] * Math.cos(2 * j * xp) * Math.sinh(2 * j * ep); }
      return [xi, eta];
    }
    const Y0 = kA * xieta(c.lat0, 0)[0];
    c.fwd = (lam, phi) => { const [xi, eta] = xieta(phi, lam - c.lon0); return [c.x0 + kA * eta, c.y0 + kA * xi - Y0]; };
    c.inv = (x, y) => {
      const xi = (y - c.y0 + Y0) / kA, eta = (x - c.x0) / kA;
      let xp = xi, ep = eta;
      for (let j = 1; j <= 6; j++) { xp -= be[j] * Math.sin(2 * j * xi) * Math.cosh(2 * j * eta); ep -= be[j] * Math.cos(2 * j * xi) * Math.sinh(2 * j * eta); }
      const tp = Math.sin(xp) / Math.sqrt(Math.sinh(ep) ** 2 + Math.cos(xp) ** 2);
      const lam = Math.atan2(Math.sinh(ep), Math.cos(xp));
      let tau = tp;
      for (let i = 0; i < 8; i++) {
        const sig = Math.sinh(e * Math.atanh(e * tau / Math.sqrt(1 + tau * tau)));
        const ti = tau * Math.sqrt(1 + sig * sig) - sig * Math.sqrt(1 + tau * tau);
        const d = (tp - ti) / Math.sqrt(1 + ti * ti) * (1 + (1 - c.es) * tau * tau) / ((1 - c.es) * Math.sqrt(1 + tau * tau));
        tau += d;
        if (Math.abs(d) < 1e-13) break;
      }
      return [lam + c.lon0, Math.atan(tau)];
    };
  }

  function tsfn(phi, e) { const s = e * Math.sin(phi); return Math.tan(Math.PI / 4 - phi / 2) / Math.pow((1 - s) / (1 + s), e / 2); }
  function msfn(phi, es) { const s = Math.sin(phi); return Math.cos(phi) / Math.sqrt(1 - es * s * s); }
  function phi2(ts, e) {
    let phi = Math.PI / 2 - 2 * Math.atan(ts);
    for (let i = 0; i < 20; i++) {
      const s = e * Math.sin(phi), np = Math.PI / 2 - 2 * Math.atan(ts * Math.pow((1 - s) / (1 + s), e / 2));
      if (Math.abs(np - phi) < 1e-14) return np;
      phi = np;
    }
    return phi;
  }

  function merc(c) {
    let k = c.k0;
    if (c.latts) k = msfn(c.latts, c.es);
    const ak = c.a * k;
    c.fwd = (lam, phi) => [c.x0 + ak * (lam - c.lon0), c.y0 - ak * Math.log(tsfn(phi, c.e))];
    c.inv = (x, y) => [(x - c.x0) / ak + c.lon0, phi2(Math.exp(-(y - c.y0) / ak), c.e)];
  }

  function lcc(c) {
    const e = c.e, es = c.es;
    let l1 = c.lat1 !== null ? c.lat1 : c.lat0, l2 = c.lat2 !== null ? c.lat2 : l1;
    const m1 = msfn(l1, es), t1 = tsfn(l1, e);
    let n;
    if (Math.abs(l1 - l2) > 1e-10) n = Math.log(m1 / msfn(l2, es)) / Math.log(t1 / tsfn(l2, e)); else n = Math.sin(l1);
    const F = m1 / (n * Math.pow(t1, n)), aF = c.a * F * c.k0;
    const rho0 = Math.abs(Math.abs(c.lat0) - Math.PI / 2) < 1e-10 ? 0 : aF * Math.pow(tsfn(c.lat0, e), n);
    c.fwd = (lam, phi) => {
      const rho = Math.abs(Math.abs(phi) - Math.PI / 2) < 1e-10 ? 0 : aF * Math.pow(tsfn(phi, e), n);
      const th = n * (lam - c.lon0);
      return [c.x0 + rho * Math.sin(th), c.y0 + rho0 - rho * Math.cos(th)];
    };
    c.inv = (x, y) => {
      let dx = x - c.x0, dy = rho0 - (y - c.y0);
      let rho = Math.hypot(dx, dy);
      if (n < 0) { rho = -rho; dx = -dx; dy = -dy; }
      const th = Math.atan2(dx, dy);
      const phi = rho === 0 ? (n > 0 ? 1 : -1) * Math.PI / 2 : phi2(Math.pow(rho / aF, 1 / n), e);
      return [th / n + c.lon0, phi];
    };
  }

  // Swiss oblique Mercator (as PROJ somerc)
  function somerc(c) {
    const e = c.e, es = c.es, hlfE = e / 2, roneEs = 1 / (1 - es);
    let cp = Math.cos(c.lat0); cp *= cp;
    const C = Math.sqrt(1 + es * cp * cp * roneEs);
    let sp = Math.sin(c.lat0);
    const sinp0 = sp / C, phip0 = Math.asin(sinp0), cosp0 = Math.cos(phip0);
    sp *= e;
    const K = Math.log(Math.tan(Math.PI / 4 + phip0 / 2)) - C * (Math.log(Math.tan(Math.PI / 4 + c.lat0 / 2)) - hlfE * Math.log((1 + sp) / (1 - sp)));
    const kR = c.k0 * Math.sqrt(1 - es) / (1 - sp * sp) * c.a;
    c.fwd = (lam, phi) => {
      const s = e * Math.sin(phi);
      const phip = 2 * Math.atan(Math.exp(C * (Math.log(Math.tan(Math.PI / 4 + phi / 2)) - hlfE * Math.log((1 + s) / (1 - s))) + K)) - Math.PI / 2;
      const lamp = C * (lam - c.lon0), cpp = Math.cos(phip);
      const phipp = Math.asin(cosp0 * Math.sin(phip) - sinp0 * cpp * Math.cos(lamp));
      const lampp = Math.asin(cpp * Math.sin(lamp) / Math.cos(phipp));
      return [c.x0 + kR * lampp, c.y0 + kR * Math.log(Math.tan(Math.PI / 4 + phipp / 2))];
    };
    c.inv = (x, y) => {
      const phipp = 2 * (Math.atan(Math.exp((y - c.y0) / kR)) - Math.PI / 4), lampp = (x - c.x0) / kR;
      const cpp = Math.cos(phipp);
      let phip = Math.asin(cosp0 * Math.sin(phipp) + sinp0 * cpp * Math.cos(lampp));
      const lamp = Math.asin(cpp * Math.sin(lampp) / Math.cos(phip));
      const con = (K - Math.log(Math.tan(Math.PI / 4 + phip / 2))) / C;
      for (let i = 0; i < 20; i++) {
        const esp = e * Math.sin(phip);
        const delp = (con + Math.log(Math.tan(Math.PI / 4 + phip / 2)) - hlfE * Math.log((1 + esp) / (1 - esp))) * (1 - esp * esp) * Math.cos(phip) * roneEs;
        phip -= delp;
        if (Math.abs(delp) < 1e-12) break;
      }
      return [lamp / C + c.lon0, phip];
    };
  }

  // geodetic <-> geocentric, Helmert (position vector, as PROJ +towgs84)
  function toGeocentric(c, lam, phi, h) {
    const s = Math.sin(phi), N = c.a / Math.sqrt(1 - c.es * s * s);
    return [(N + h) * Math.cos(phi) * Math.cos(lam), (N + h) * Math.cos(phi) * Math.sin(lam), (N * (1 - c.es) + h) * s];
  }
  function fromGeocentric(c, X, Y, Z) {
    const p = Math.hypot(X, Y), lam = Math.atan2(Y, X);
    let phi = Math.atan2(Z, p * (1 - c.es)), h = 0;
    for (let i = 0; i < 10; i++) {
      const s = Math.sin(phi), N = c.a / Math.sqrt(1 - c.es * s * s);
      h = p / Math.cos(phi) - N;
      const np = Math.atan2(Z, p * (1 - c.es * N / (N + h)));
      if (Math.abs(np - phi) < 1e-14) { phi = np; break; }
      phi = np;
    }
    return [lam, phi, h];
  }
  function helmert(t, X, Y, Z, inverse) {
    const tx = t[0] || 0, ty = t[1] || 0, tz = t[2] || 0;
    const rx = (t[3] || 0) / 206264.80624709636, ry = (t[4] || 0) / 206264.80624709636, rz = (t[5] || 0) / 206264.80624709636;
    const m = 1 + (t[6] || 0) * 1e-6;
    if (!inverse) return [tx + m * (X - rz * Y + ry * Z), ty + m * (rz * X + Y - rx * Z), tz + m * (-ry * X + rx * Y + Z)];
    const x = (X - tx) / m, y = (Y - ty) / m, z = (Z - tz) / m;
    return [x + rz * y - ry * z, -rz * x + y + rx * z, ry * x - rx * y + z];
  }
  const WGS = parse("+proj=longlat +datum=WGS84");

  function sameDatum(a, b) {
    return a.a === b.a && a.f === b.f && JSON.stringify(a.towgs84) === JSON.stringify(b.towgs84);
  }
  // returns f(x, y) -> [x, y] from src to dst (CRS objects from parse)
  function transformer(src, dst) {
    const zero = (t) => t && t.every((v) => !v);
    // WGS84-like on both sides (e.g. Web Mercator on its sphere): no datum shift
    const shift = !sameDatum(src, dst) && src.towgs84 && dst.towgs84 && !(zero(src.towgs84) && zero(dst.towgs84));
    return (x, y) => {
      let [lam, phi] = src.inv(x * src.toMeter, y * src.toMeter);
      if (shift) {
        let g = toGeocentric(src, lam, phi, 0);
        g = helmert(src.towgs84, g[0], g[1], g[2], false);
        g = helmert(dst.towgs84, g[0], g[1], g[2], true);
        [lam, phi] = fromGeocentric(dst, g[0], g[1], g[2]);
      }
      const r = dst.fwd(lam, phi);
      return [r[0] / dst.toMeter, r[1] / dst.toMeter];
    };
  }
  return {parse, transformer, WGS, toGeocentric, fromGeocentric, helmert, D2R, R2D};
})();
if (typeof module !== "undefined") module.exports = Proj;

</script>
<script>
"use strict";
const TOKEN = "__TOKEN__";
const $ = (id) => document.getElementById(id);
const esc = (t) => String(t == null ? "" : t).replace(/[&<>"']/g, c => ({"&":"&amp;","<":"&lt;",">":"&gt;","\"":"&quot;","'":"&#39;"}[c]));
let S = null, PLAN = {v: 0, rows: [], items: [], info: []}, LAYERS = [], LDATA = {}, CRS = null;
let V = {cx: 0, cy: 0, s: 20};
let sel = null, pick = null, lastAt = 0, hover = null, pulseT = 0;
const UI = {tips: true, labels: true, flabels: true, glabels: false, vertices: true, grid: true, follow: true, tab: "survey", drawer: true, dtab: "rows", side: true, lysort: "name", hidden: {}};

async function api(path, body) {
  const get = body === undefined;
  const r = await fetch(path + (get ? (path.includes("?") ? "&" : "?") + "t=" + encodeURIComponent(TOKEN) : ""),
    get ? {headers: {"X-AS4-Token": TOKEN}} : {method: "POST", headers: {"X-AS4-Token": TOKEN, "Content-Type": "application/json"}, body: JSON.stringify(body)}).catch(() => { throw new Error("AS4Field does not answer - is its console window still open?"); });
  const j = await r.json();
  if (j.error) throw new Error(j.error);
  return j;
}
function toast(t, err) { const d = document.createElement("div"); d.className = "toast" + (err ? " err" : ""); d.textContent = t; $("toasts").appendChild(d); setTimeout(() => d.remove(), err ? 7000 : 3200); }
async function copy(t) { try { await navigator.clipboard.writeText(t); } catch (e) { const a = document.createElement("textarea"); a.value = t; document.body.appendChild(a); a.select(); document.execCommand("copy"); a.remove(); } toast("Copied: " + t); }
const fmt = (v, d = 3) => (Math.round(v * 10 ** d) / 10 ** d).toFixed(d);

/* ======================= settings form ======================= */
function setForm() {
  const s = S.settings;
  document.querySelectorAll("[data-k]").forEach(el => {
    const k = el.dataset.k; if (!(k in s) || el === document.activeElement || k === "serial_port") return;
    if (el.type === "checkbox") el.checked = !!s[k]; else el.value = s[k];
  });
  document.querySelectorAll("[data-seg]").forEach(sg => sg.querySelectorAll("button").forEach(b => b.classList.toggle("on", b.dataset.v === String(s[sg.dataset.seg]))));
  document.querySelectorAll("[data-show]").forEach(el => { const [k, v] = el.dataset.show.split("="); el.style.display = String(s[k]) === v ? "" : "none"; });
  applyTheme(); renderGroups(); renderDay();
}
/* ======================= groups of the panel ======================= */
const GRP = {}, CHEV = '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.6" stroke-linecap="round" stroke-linejoin="round"><path d="M9 5l7 7-7 7"/></svg>';
document.querySelectorAll(".card[data-g]").forEach(c => {
  const h = c.querySelector(".card-h"), n = c.dataset.g; GRP[n] = c;
  h.innerHTML = '<button class="g-b">' + CHEV + '<span class="g-t">' + h.innerHTML + '</span><span class="g-s"></span></button>' + (c.querySelector(".help") ? '<button class="g-q" title="What is this?">?</button>' : "");
  h.firstChild.onclick = () => openGroup(n, !c.classList.contains("open"));
  if (h.children[1]) h.children[1].onclick = () => c.classList.toggle("asked");
});
let instBusy = false;      // somebody is choosing the instrument: its group stays open until recording starts
for (const e of ["pointerdown", "focusin"]) GRP.inst.querySelector(".card-b").addEventListener(e, () => { instBusy = true; });
const FMT_NAMES = {gsi: "GSI", sdr33: "SDR33", nikon: "Nikon", rw5: "RW5", text: "text"};
// name: [open as long as nobody touched it, what a closed one says, is that a warning]
function groupState() {
  const s = S.settings, d = S.dataset, m = d && d.master, st = s.rstation || {}, set = st.E != null, own = set && st.use !== false, ck = S.check, L = s.stake || [], f = layerSettings().field, db = DBST && DBST.loaded, col = (s.db_colors || {}).col;
  const ready = s.source === "serial" ? s.serial_port && S.pyserial : s.source === "tcp" ? s.tcp_host : s.replay_path;
  const on = [s.num_scope !== "off", s.warn_dh > 0, s.warn_dl > 0].filter(Boolean).length, n = STN.pts.filter(p => p.sd).length;
  return {
    file: [true, d ? d.name : "none"],
    inst: [!ready || instBusy, !ready ? s.source === "serial" && !S.pyserial ? "pyserial is missing" : "not chosen" : s.instrument || (s.source === "serial" ? s.serial_port + " · " + FMT_NAMES[s.instrument_format] : s.source === "tcp" ? s.tcp_host : "replay"), !ready],
    meas: [false, [s.sounds && "sounds", s.quick && "buttons", s.meas_key && keyName(s.meas_key)].filter(Boolean).join(" · ") || "off"],
    warn: [false, on === 3 ? "on" : on ? "partly on" : "off"],
    master: [false, !m ? s.master ? baseName(s.master) : "none" : MSTATE[m.state] || m.name, m && m.state === "changed"],
    stcur: [set, own ? st.name + (ck ? ck.ok ? " ✓" : " ✗" : "") : "the instrument's own", own && ck && !ck.ok],
    stnew: [!set, n ? n + " measured" : ""],
    fix: [false, (s.fixed || []).length || "none"],
    stake: [false, L.length ? L.filter(p => p.note).length + " / " + L.length : ""],
    lnames: [false, f], lcol: [false, col ? "by " + col : ""], lsym: [false, s.sym_style === "cad" ? "AS4CAD" : "Field"],
    dat: [true, LAYERS.length ? LAYERS.filter(l => l.on).length + " / " + LAYERS.length + " on" : "none"],
    crs: [false, s.crs || "local"], map: [false, !s.map_on ? "off" : CRS ? SRC_NAMES[s.map_src] || mapSource().attr : "needs a coordinate system", s.map_on && !CRS],
    dbase: [false, db ? db.matched + " / " + db.keys + " features" : DBST && DBST.error ? "not loaded" : "none", DBST && DBST.error],
    day: [true, ""], save: [true, ""],
  };
}
function renderGroups() {
  if (!S) return;
  const G = groupState(), U = UI.groups || {};
  for (const n in GRP) {
    const [def, txt, bad] = G[n], on = U[n] == null ? !!def : U[n], b = GRP[n].querySelector(".g-b"), t = b.lastChild;
    GRP[n].classList.toggle("open", on); b.setAttribute("aria-expanded", on); t.textContent = txt; t.classList.toggle("warn", !!bad);
  }
}
function openGroup(n, on = true) { UI.groups = Object.assign({}, UI.groups, {[n]: on}); saveView(); renderGroups(); if (on) GRP[n].scrollIntoView({block: "nearest"}); }
function goTo(tab, group) { if (!UI.side) { UI.side = true; renderTools(); } setTab(tab); if (group) openGroup(group); saveView(); }
/* ---- what is needed rarely: a menu behind ⋯ ---- */
let menuEl = null;
function closeMenu() { if (menuEl) menuEl.remove(); menuEl = null; }
function openMenu(btn, items) {     // [text, function, {a: name, off, danger}]
  const same = menuEl && menuEl.btn === btn; closeMenu(); if (same) return;
  const d = menuEl = document.createElement("div"); d.className = "menu"; d.btn = btn; d.setAttribute("role", "menu");
  for (const [t, f, o = {}] of items.filter(Boolean)) {
    const b = document.createElement("button"); b.textContent = t; b.setAttribute("role", "menuitem"); b.disabled = !!o.off; b.className = o.danger ? "danger" : ""; if (o.a) b.dataset.a = o.a;
    b.onclick = () => { closeMenu(); f(); }; d.appendChild(b);
  }
  document.body.appendChild(d);
  const q = btn.getBoundingClientRect();
  d.style.left = Math.max(8, Math.min(q.right - d.offsetWidth, innerWidth - d.offsetWidth - 8)) + "px";
  d.style.top = Math.max(8, q.bottom + 4 + d.offsetHeight > innerHeight - 4 ? q.top - 4 - d.offsetHeight : q.bottom + 4) + "px";
  const first = d.querySelector("button:not(:disabled)"); if (first) first.focus({preventScroll: true});
  d.onkeydown = e => {
    if (e.key !== "ArrowDown" && e.key !== "ArrowUp") return; e.preventDefault(); e.stopPropagation();
    const L = [...d.querySelectorAll("button:not(:disabled)")], i = L.indexOf(document.activeElement); L[(i + (e.key === "ArrowDown" ? 1 : L.length - 1)) % L.length].focus();
  };
}
document.addEventListener("pointerdown", e => { if (menuEl && !menuEl.contains(e.target) && !menuEl.btn.contains(e.target)) closeMenu(); }, true);
/* ======================= project ======================= */
const baseName = p => String(p || "").split(/[\\/]/).pop(), folderOf = p => String(p || "").replace(/[\\/][^\\/]*$/, "");
const projTitle = p => baseName(p).replace(/\.as4project$/i, "");
function renderProject() {
  const p = S.settings.project;
  $("projName").textContent = p ? projTitle(p) : "No project"; $("projBtn").classList.toggle("none", !p); $("projBtn").disabled = S.running;
  $("projBtn").title = S.running ? "Stop recording to change the project" : p ? "Project " + p : "Project: everything that belongs to one excavation";
}
async function projDo(act, body) {
  try { const j = await api("/api/project/" + act, body || {}); if (!j.cancelled) closeModal(); } catch (e) { toast(e.message, true); }
}
$("projBtn").onclick = () => {
  const p = S.settings.project, old = (S.settings.projects || []).filter(x => x !== p);
  modal("<h3>" + (p ? "Project " + esc(projTitle(p)) : "Projects") + "</h3>" +
    (p ? '<div class="path" title="' + esc(p) + '"><b>' + esc(folderOf(p)) + "</b></div>" : "") +
    '<div class="hint">One project per excavation. It keeps the coordinate system, plans and data, layer names and colours, database, fixed points and the master file. The whole folder can be moved or copied; instruments and passwords stay on this computer.</div>' +
    (old.length ? '<div class="plist">' + old.map((x, i) => '<button data-i="' + i + '"><b>' + esc(projTitle(x)) + "</b><small>" + esc(folderOf(x)) + "</small></button>").join("") + "</div>" : "") +
    '<div class="btns">' + (p ? '<button class="btn" id="pjClose">Close project</button>' : "") + '<button class="btn" id="pjOpen">Open…</button><button class="btn primary" id="pjNew">New project…</button></div><button class="mini" id="pjZip" style="align-self:flex-start">Open a backup (ZIP)…</button>');
  $("pjZip").onclick = projRestore;
  $("modal").querySelectorAll(".plist button").forEach(b => b.onclick = () => projDo("open", {path: old[+b.dataset.i]}));
  if (p) $("pjClose").onclick = () => projDo("close");
  $("pjOpen").onclick = () => projDo("open");
  $("pjNew").onclick = projNew;
};
function projNew() {
  modal('<h3>New project</h3><label class="f">Name<input type="text" id="pjName" placeholder="e.g. 202616_Main square"></label>' +
    '<div class="row"><label class="f">Folder of the excavation<input type="text" id="pjFolder"></label><button class="btn" id="pjBrowse">Browse</button></div>' +
    '<label class="f">Start with<select id="pjEmpty"><option value="">the settings as they are now</option><option value="1">empty settings</option></select></label>' +
    '<div class="hint">The project file and new survey files go into this folder.</div><div class="btns"><button class="btn" id="mCancel">Cancel</button><button class="btn primary" id="mOk">Create</button></div>');
  $("pjFolder").value = S.dataset ? S.dataset.folder : S.settings.out_dir; $("pjName").focus();
  $("pjBrowse").onclick = async () => { try { const j = await api("/api/browse", {kind: "folder", start: $("pjFolder").value}); if (j.path) $("pjFolder").value = j.path; } catch (e) { toast(e.message, true); } };
  $("mCancel").onclick = closeModal;
  $("mOk").onclick = () => projDo("new", {name: $("pjName").value, folder: $("pjFolder").value, empty: !!$("pjEmpty").value});
}
/* ======================= saved instruments ======================= */
function renderInstruments() {
  const s = S.settings, names = Object.keys(s.instruments || {}).sort((a, b) => a.localeCompare(b));
  $("insSel").innerHTML = '<option value="">(none)</option>' + names.map(n => '<option value="' + esc(n) + '">' + esc(n) + "</option>").join("");
  $("insSel").value = s.instrument || ""; $("insRow").style.display = names.length ? "" : "none"; $("insLock").classList.toggle("hidden", !S.running);
}
$("insSel").onchange = async e => { try { await api("/api/instrument/use", {name: e.target.value}); } catch (er) { toast(er.message, true); renderInstruments(); } };
$("insSave").onclick = () => {
  modal('<h3>Save instrument</h3><label class="f">Name<input type="text" id="insName" maxlength="60" placeholder="e.g. TS02 Bluetooth"></label><div class="hint">Connection, data format, output and code lines are kept under this name, later changes too. You choose it again at the top of this group: <b>Saved instrument</b>.</div>' +
    '<div class="hint">Kept on this computer only, in</div>' + fileHtml(S.settings_path, '<button class="mini" id="insFolder" title="Open the folder">Folder</button>', true) + '<div class="hint">For another computer: ⋯ › Copy to a file.</div>' +
    '<div class="btns"><button class="btn" id="mCancel">Cancel</button><button class="btn primary" id="mOk">Save</button></div>');
  const inp = $("insName"), hint = () => { $("mOk").textContent = (S.settings.instruments || {})[inp.value.trim()] ? "Replace" : "Save"; };
  inp.value = S.settings.instrument || ""; inp.focus(); inp.oninput = hint; hint(); inp.onkeydown = e => { if (e.key === "Enter") $("mOk").click(); };
  $("mCancel").onclick = closeModal; $("insFolder").onclick = () => openFolder("settings");
  $("mOk").onclick = async () => { const n = inp.value.trim(); try { await api("/api/instrument/save", {name: n}); closeModal(); toast(n + " is in the list Saved instrument"); GRP.inst.scrollIntoView({block: "nearest"}); } catch (e) { toast(e.message, true); } };
};
async function insFile(write) {
  try { const j = await api("/api/instrument/file", {write}); if (!j.cancelled) toast(write ? "Saved: " + j.path : j.name + " taken from the file" + (S.settings.source === "serial" ? " - check the port" : "")); } catch (e) { toast(e.message, true); }
}
$("insDots").onclick = e => {
  const n = S.settings.instrument;
  openMenu(e.currentTarget, [["Copy to a file…", () => insFile(true), {a: "out", off: !n}], ["Take from a file…", () => insFile(false), {a: "in", off: S.running}], ["Show where they are kept", () => openFolder("settings"), {a: "dir"}],
    ["Remove " + (n || "from the list"), async () => { try { await api("/api/instrument/remove", {name: n}); } catch (er) { toast(er.message, true); } }, {a: "del", danger: true, off: !n || S.running}]]);
};

let saveT = null, pending = {};
function saveSetting(k, v) {
  pending[k] = v; S.settings[k] = v; setForm(); renderMapHint(); draw(); if (!PLAN.rows.length) renderLast();
  clearTimeout(saveT);
  saveT = setTimeout(async () => { const b = pending; pending = {}; try { await api("/api/settings", b); } catch (e) { toast(e.message, true); } }, 300);
}
document.querySelectorAll("[data-k]").forEach(el => {
  el.addEventListener((el.type === "text" || el.type === "number" || el.type === "range") ? "input" : "change", () => {
    let v = el.type === "checkbox" ? el.checked : el.value;
    if (el.type === "number" || el.type === "range" || el.dataset.k === "baud") v = v === "" ? "" : Number(v);
    saveSetting(el.dataset.k, v);
  });
});
document.querySelectorAll("[data-seg]").forEach(sg => sg.addEventListener("click", e => { const b = e.target.closest("button"); if (b && !b.disabled) saveSetting(sg.dataset.seg, b.dataset.v); }));
document.querySelectorAll("[data-browse]").forEach(b => b.addEventListener("click", async () => {
  try { const j = await api("/api/browse", {kind: b.dataset.browse, start: S.settings[b.dataset.key]}); if (j.path) saveSetting(b.dataset.key, j.path); } catch (e) { toast(e.message, true); }
}));
async function ports() {
  try {
    const j = await api("/api/ports"), sel = $("portSel"), cur = S ? S.settings.serial_port : "";
    let h = '<option value="">' + (j.ports.length ? "choose a port" : "no port found") + "</option>", seen = false;
    const KT = {bluetooth: "  ·  Bluetooth", "bluetooth-in": "  ·  Bluetooth, incoming (not this one)", usb: "  ·  USB / cable", system: "  ·  system"};
    for (const p of j.ports) { if (p.device === cur) seen = true; h += '<option value="' + esc(p.device) + '">' + esc(p.device + (p.description && p.description !== p.device ? "  -  " + p.description : "") + (KT[p.kind] || "")) + "</option>"; }
    if (cur && !seen) h += '<option value="' + esc(cur) + '">' + esc(cur + "  (not found now)") + "</option>";
    sel.innerHTML = h; sel.value = cur || ""; $("noSerial").classList.toggle("hidden", j.pyserial);
  } catch (e) { toast(e.message, true); }
}
$("portRefresh").addEventListener("click", ports);
/* ---- finding the instrument ---- */
let finderLog = [];
$("portFind").onclick = async () => {
  finderLog = [];
  modal('<h3>Finding the instrument</h3><div class="hint" id="fPhase">Every port is asked for the current point number (GSI Online, nothing is measured). If no instrument answers, AS4Field listens on all ports for a measurement.</div>' +
    '<div class="finderlog mono" id="fLog"></div><div class="btns"><button class="btn" id="mCancel">Stop</button></div>');
  $("mCancel").onclick = async () => { try { await api("/api/ports/find/stop", {}); } catch (e) {} closeModal(); };
  try { await api("/api/ports/find", {}); } catch (e) { if ($("fPhase")) $("fPhase").innerHTML = '<div class="alert warn">' + esc(e.message) + "</div>"; else toast(e.message, true); }
};
function finderEvent(d) {
  const ph = $("fPhase"), lg = $("fLog");
  if (d.phase === "found") {
    closeModal(); ports(); toast("Instrument found: " + d.res.port + " at " + d.res.baud + " baud" + (d.res.how === "answered" ? "" : " (from a measurement)"));
    return;
  }
  if (!ph) return;
  if (d.phase === "listen") ph.innerHTML = '<div class="alert">' + esc(d.msg) + "</div>";
  if (d.phase === "none" || d.phase === "done" && !d.msg) ph.innerHTML = '<div class="alert warn">No instrument found. Is it on, is the cable plugged in or Bluetooth active and paired, and is the interface set to the cable or Bluetooth?</div>';
  if (d.phase === "stopped") { closeModal(); return; }
  if (d.msg) { finderLog.push(d.msg); lg.innerHTML = finderLog.slice(-12).map(esc).join("<br>"); lg.scrollTop = 1e6; }
  if (d.phase === "none") $("mCancel").textContent = "Close";
}
/* ---- the instrument sends angles but no coordinates ---- */
function anglesAlert(d) {
  if (d.kind === "station") { modal("<h3>Measurement not taken</h3><div class=\"hint\">" + esc(d.msg) + '</div><div class="btns"><button class="btn primary" id="mOk">OK</button></div>'); $("mOk").onclick = closeModal; return; }
  if (d.kind === "zero") { modal("<h3>Coordinates 0 / 0 / 0</h3><div class=\"hint\">" + esc(d.msg) + '</div><div class="btns"><button class="btn primary" id="mOk">OK</button></div>'); $("mOk").onclick = closeModal; return; }
  modal('<h3>No coordinates from the instrument</h3><div class="hint">It sends angles and distance (words 21, 22, 31) only, so nothing can be drawn.</div>' +
    '<div class="hint"><b>Better:</b> on the instrument, choose a GSI mask with coordinates (words 81, 82, 83).<br><b>Or:</b> type its station here; AS4Field then computes the points.</div>' +
    '<div class="btns"><button class="btn" id="mCancel">Change the mask</button><button class="btn primary" id="mOk">Type the station…</button></div>');
  $("mCancel").onclick = closeModal;
  $("mOk").onclick = () => { closeModal(); saveSetting("output", "polar"); goTo("survey", "inst"); $("insMore").open = true; setTimeout(() => { const el = document.querySelector('[data-k="station_e"]'); if (el) { el.scrollIntoView({block: "center"}); el.focus(); } }, 120); };
}
$("pyCopy").onclick = () => copy($("pyCmd").textContent);
$("pyCheck").onclick = async () => { await ports(); S = await api("/api/state"); applyState(); if (S.pyserial) toast("pyserial found"); else toast("pyserial is still missing in " + S.python, true); };
$("pyInstall").onclick = async () => {
  const b = $("pyInstall"); b.disabled = true; b.textContent = "Installing…";
  try { const j = await api("/api/pyserial/install", {}); toast(j.msg); await ports(); S = await api("/api/state"); applyState(); }
  catch (e) { toast(e.message, true); }
  b.disabled = false; b.textContent = "Install pyserial";
};
function applyTheme() {
  const t = S ? S.settings.theme : "auto";
  document.documentElement.dataset.theme = (t === "dark" || (t !== "light" && matchMedia("(prefers-color-scheme: dark)").matches)) ? "dark" : "light";
  COL = null;
}
$("themeBtn").addEventListener("click", () => saveSetting("theme", document.documentElement.dataset.theme === "dark" ? "light" : "dark"));

/* ======================= tabs, drawer, side ======================= */
function setTab(t) {
  UI.tab = t;
  document.querySelectorAll("#tabs button").forEach(b => { b.classList.toggle("on", b.dataset.tab === t); b.setAttribute("aria-selected", b.dataset.tab === t); });
  document.querySelectorAll("[data-pane]").forEach(p => p.classList.toggle("hidden", p.dataset.pane !== t));
  $("sideFoot").classList.toggle("hidden", t !== "survey" && t !== "station");
  if (t === "layers") renderLayerPanel();
  if (t === "station") renderStation(); else if (STN.pick >= 0) stPick(-1);
  draw();
}
document.querySelectorAll("#tabs button").forEach(b => b.addEventListener("click", () => { setTab(b.dataset.tab); saveView(); }));
function setDTab(t) {
  UI.dtab = t;
  document.querySelectorAll("#dtabs button").forEach(b => b.classList.toggle("on", b.dataset.d === t));
  $("dRows").classList.toggle("hidden", t !== "rows"); $("dLog").classList.toggle("hidden", t !== "log"); $("dRaw").classList.toggle("hidden", t !== "raw");
  $("dDb").classList.toggle("hidden", t !== "db"); $("dbColsBtn").classList.toggle("hidden", t !== "db");
  $("dFinds").classList.toggle("hidden", t !== "finds"); $("fdFields").classList.toggle("hidden", t !== "finds"); $("fdTags").classList.toggle("hidden", t !== "finds");
  $("search").classList.toggle("hidden", t === "log" || t === "raw");
  $("search").placeholder = t === "db" ? "Search features" : t === "finds" ? "Search finds and samples" : "Search point ID or code";
  if (t === "finds") loadFinds();
  if (t === "db") renderDbTable();
  if (t === "rows" && rowsOld) renderRows();
  drawerInfo();
}
function drawerInfo() {     // beside the tabs: how many, and where the entries are written
  const t = UI.dtab, n = PLAN.rows.length, i = $("rowsInfo"), file = SH.path && (Object.keys(SH.features).length || Object.keys(SH.find_used).length) ? " · entries in " + baseName(SH.path) : "";
  i.textContent = t === "rows" ? (n ? n + " points · " + ((PLAN.counts && PLAN.counts.geom) || 0) + " lines & polygons" : "") : t === "db" ? (FT.info || "") + file : t === "finds" ? FND.rows.length + " finds and samples" + file : "";
  i.title = file && (t === "db" || t === "finds") ? SH.path : "";
}
document.querySelectorAll("#dtabs button").forEach(b => b.addEventListener("click", () => { setDTab(b.dataset.d); saveView(); }));
function renderDTabs() {     // features, finds: only when there are any
  const f = !!S.settings.project || PLAN.items.some(i => i.k === "pt" && (i.t === "find" || i.t === "sample")), d = !!(DBD.all || []).length || Object.keys(PLAN.elev || {}).length > 0;
  ["dtabFinds", "exTags", "exFinds"].forEach(i => $(i).classList.toggle("hidden", !f)); $("dtabDb").classList.toggle("hidden", !d); $("exSheet").classList.toggle("hidden", !Object.keys(SH.features).length);
  if (UI.dtab === "finds" && !f && PLAN.v || UI.dtab === "db" && !d && DBST) setDTab("rows");
}
function renderTools() {
  $("drawer").classList.toggle("hidden", !UI.drawer); $("tableBtn").classList.toggle("on", UI.drawer);
  $("layout").classList.toggle("noside", !UI.side);
  $("undoBtn").disabled = !(PLAN.undo > 0);
  setTimeout(resize, 0);
}
$("tableBtn").addEventListener("click", () => { UI.drawer = !UI.drawer; renderTools(); if (UI.drawer && rowsOld) renderRows(); saveView(); });
$("sideBtn").addEventListener("click", () => { UI.side = !UI.side; renderTools(); saveView(); });

/* ======================= status, file ======================= */
const ST_TXT = {listening: "Recording", connecting: "Connecting…", reconnecting: "Connection lost - trying again", finished: "Replay finished"};
const fileHtml = (p, act, whole) => '<div class="path" title="' + esc(p) + '"><b>' + esc(whole ? p : baseName(p)) + "</b>" + (act || "") + "</div>";
function renderStatus() {
  const st = S.running ? S.state : (S.state === "error" ? "error" : "off");
  $("pill").className = "pill st-" + st;
  $("pillText").textContent = st === "off" ? "not recording" : ST_TXT[st] || S.state_msg; $("pill").title = st === "off" ? "" : S.state_msg;
  const b = $("runBtn"); b.textContent = S.running ? "Stop recording" : "Start recording"; b.className = "btn big " + (S.running ? "stop" : "primary");
  $("fsRec").disabled = S.running; renderProject(); renderInstruments(); renderMeasuring();
  document.querySelectorAll("[data-lock]").forEach(x => { x.disabled = S.running; });
  ["newBtn", "openBtn"].forEach(id => $(id).disabled = S.running);
  const d = S.dataset;
  $("fileTop").innerHTML = d ? "<b>" + esc(d.name) + "</b> · " + d.n + " points" : "no survey file";
  $("dsInfo").innerHTML = d ? fileHtml(d.path, '<button class="mini" id="dsFolder" title="Open the folder">Folder</button><button class="mini" id="dsClose" title="' + (S.running ? "Stop recording to close the file" : "Close this file - nothing is deleted") + '"' + (S.running ? " disabled" : "") + ">✕</button>") + '<div class="hint" style="margin-top:5px">' + d.n + " points · " + esc(d.fmt_label) + (d.kind === "list" ? " (no raw data)" : d.kind === "idx" ? " (read only)" : "") + "</div>"
    : '<div class="hint">None yet. Recording creates one, or open instrument data or a point list.</div>';
  if (d) { $("dsFolder").onclick = () => openFolder(); $("dsClose").onclick = async () => { try { await api("/api/dataset/close", {}); } catch (e) { toast(e.message, true); } }; }
  renderMaster(); renderCad();
  $("noSerial").classList.toggle("hidden", !!S.pyserial);
  if (S.python) { const q = /\s/.test(S.python) ? '"' + S.python + '"' : S.python; $("pyCmd").textContent = (S.platform === "win32" ? "& " + q : q) + " -m pip install pyserial"; $("pyExe").textContent = " (" + S.python + ")"; }
}
function renderCrs() {
  const s = S.settings;
  $("crsLocal").classList.toggle("hidden", !s.crs);
  $("crsInfo").innerHTML = s.crs ? "<b>" + esc(s.crs) + "</b> · " + esc(s.crs_name) : "<b>Local system</b> - the plan uses the coordinates as measured; no map.";
  try { CRS = s.crs_def ? Proj.parse(s.crs_def) : null; } catch (e) { CRS = null; toast(s.crs + ": " + e.message, true); }
  TF = {};
  prepareLayers(); renderMapHint();
}
$("crsSet").addEventListener("click", async () => {
  const code = $("crsInput").value.trim(); if (!code) return;
  try { const j = await api("/api/crs", {code}); S.settings = j.settings; renderCrs(); draw(); toast(S.settings.crs + " · " + S.settings.crs_name); } catch (e) { toast(e.message, true); }
});
$("crsInput").addEventListener("keydown", e => { if (e.key === "Enter") $("crsSet").click(); });
$("crsLocal").addEventListener("click", async () => { try { const j = await api("/api/crs", {}); S.settings = j.settings; renderCrs(); draw(); } catch (e) { toast(e.message, true); } });

/* ======================= survey file ======================= */
$("newBtn").addEventListener("click", () => { $("newForm").classList.toggle("hidden"); $("nfFolder").value = S.settings.out_dir; $("nfName").value = S.settings.file_name; });
$("nfCancel").addEventListener("click", () => $("newForm").classList.add("hidden"));
$("nfBrowse").addEventListener("click", async () => { try { const j = await api("/api/browse", {kind: "folder", start: $("nfFolder").value}); if (j.path) $("nfFolder").value = j.path; } catch (e) { toast(e.message, true); } });
$("nfCreate").addEventListener("click", async () => {
  try { await api("/api/dataset/new", {folder: $("nfFolder").value, name: $("nfName").value}); $("newForm").classList.add("hidden"); fitWhenLoaded = true; } catch (e) { toast(e.message, true); }
});
$("openBtn").addEventListener("click", async () => { try { const j = await api("/api/dataset/open", {}); if (!j.cancelled) fitWhenLoaded = true; } catch (e) { toast(e.message, true); } });
$("runBtn").addEventListener("click", async () => {
  const b = $("runBtn"); b.disabled = true;
  try {
    if (S.running) { await api("/api/stop", {}); S = await api("/api/state"); applyState(); offerTransfer(); }
    else if (!S.old_station || await askOldStation()) { clearTimeout(saveT); const p = pending; pending = {}; await api("/api/start", p); instBusy = false; renderGroups(); }
  } catch (e) { toast(e.message, true); }
  b.disabled = false;
});

// a station from yesterday or another file must not be used without being asked for
function askOldStation() {
  const c = S.settings.rstation, inUse = S.settings.source !== "replay"; if (!inUse) return Promise.resolve(true);
  return new Promise(ok => {
    modal("<h3>Is the instrument still at station " + esc(c.name) + "?</h3><div class=\"hint\">Station <b>" + esc(c.name) + "</b> was set in AS4Field on " + esc(c.time || "?") +
      ". If the instrument was moved, turned off or set up again since then, forget it - otherwise every point lands in the wrong place.</div>" +
      '<div class="btns"><button class="btn" id="osKeep">Not moved - keep it</button><button class="btn primary" id="osForget">Forget it</button></div>');
    const end = async (f) => { OSDONE = null; closeModal(); try { await f(); ok(true); } catch (e) { toast(e.message, true); ok(false); } };
    $("osKeep").onclick = () => end(() => api("/api/station/keep", {}));
    $("osForget").onclick = () => end(async () => { await api("/api/settings", {rstation: {}}); S.settings.rstation = {}; });
    OSDONE = () => ok(false);
  });
}
let OSDONE = null;

/* ======================= master file ======================= */
const MSTATE = {new: "not transferred yet", changed: "changed since the transfer", done: "up to date", empty: "nothing measured yet", self: "open as the survey"};
function masterState() { return S && S.dataset && S.dataset.master; }
function renderMaster() {
  const m = S.dataset ? S.dataset.master : (S.settings.master ? {path: S.settings.master, name: S.settings.master.split(/[\\/]/).pop(), exists: true} : null);
  $("masterInfo").innerHTML = m ? fileHtml(m.path) + (m.state ? '<div class="hint" style="margin-top:5px">' + (m.exists ? "" : "<b>not found</b> · ") + esc(MSTATE[m.state] || "") + (m.state === "changed" || m.state === "done" ? " · " + m.sent + " points sent" : "") + "</div>" : "")
    : '<div class="hint">None: every day keeps its own file.</div>';
  $("mfSend").classList.toggle("hidden", !m);
  $("mfSend").disabled = !m || !S.dataset || !(m.state === "new" || m.state === "changed");
  $("mfSend").classList.toggle("primary", !!(m && (m.state === "new" || m.state === "changed")));
}
async function transfer() { try { const j = await api("/api/master/transfer", {}); toast(j.msg); return true; } catch (e) { toast(e.message, true); return false; } }
$("mfSend").onclick = transfer;
$("mfChoose").onclick = async () => { try { await api("/api/master/set", {}); } catch (e) { toast(e.message, true); } };
$("mfCreate").onclick = async () => { try { await api("/api/master/set", {create: true}); } catch (e) { toast(e.message, true); } };
// at the end of the day: offer the transfer (never done without asking)
function offerTransfer(then) {
  const m = masterState();
  if (!m || !(m.state === "new" || m.state === "changed")) { if (then) then(); return false; }
  modal("<h3>Transfer to the master file?</h3><div class=\"hint\">" + esc(S.dataset.name) + ": " + S.dataset.n + " points " + (m.state === "changed" ? "(changed since the last transfer - the day's block in the master file is replaced)" : "") +
    " → <b>" + esc(m.name) + "</b>. The day file stays as it is.</div>" +
    '<div class="btns"><button class="btn" id="mCancel">Not now</button><button class="btn" id="mDay">End of the day…</button><button class="btn primary" id="mOk">Transfer</button></div>');
  $("mCancel").onclick = () => { closeModal(); if (then) then(); };
  $("mDay").onclick = () => { closeModal(); goTo("export", "day"); };
  $("mOk").onclick = async () => { const ok = await transfer(); closeModal(); if (ok && then) then(); };
  return true;
}

/* ======================= symbols: AS4CAD settings ======================= */
function renderCad() {
  const st = S.style || {};
  $("cadInfo").innerHTML = st.source ? 'From <span class="path" title="' + esc(st.source) + '"><b>' + esc(st.source.split(/[\\/]/).pop()) + "</b></span>" +
    (S.settings.cad_settings ? "" : " (global AS4CAD settings)") : "AS4CAD default symbols and colours.";
  $("cadReset").classList.toggle("hidden", !S.settings.cad_settings);
}
$("cadChoose").onclick = async () => { try { await api("/api/cad/settings", {}); } catch (e) { toast(e.message, true); } };
$("cadReset").onclick = async () => { try { await api("/api/cad/settings", {path: ""}); } catch (e) { toast(e.message, true); } };

/* ======================= plan data ======================= */
let fitWhenLoaded = false;
async function loadPlan() {
  try {
    const p = await api("/api/plan");
    const old = PLAN.path; PLAN = p; PLAN.path = S && S.dataset && S.dataset.path; buildIndex();
    if (PLAN.path !== old) $("dayList").innerHTML = $("dayRes").innerHTML = "";     // of another survey file
    if (sel && (sel.line ? !(sel.line = p.items.find(x => x.k === sel.line.k && x.g === sel.line.g)) : sel.row >= p.rows.length)) sel = null;
    if (popEl && popEl.again && !(popEl.dirty && popEl.dirty())) popEl.again();
    renderRows(); renderLast(); findsSoon(); renderTools(); renderDTabs(); if (UI.dtab === "db") renderDbTable(false);
    if (fitWhenLoaded && p.bounds) { fit(p.bounds); fitWhenLoaded = false; }
    draw();
  } catch (e) { toast(e.message, true); }
}
let IDX = {pts: [], lines: [], holes: []}, SUBLAST = {}, MANUAL = new Set();
function buildIndex() {
  IDX = {pts: [], lines: [], holes: []}; MANUAL = new Set(PLAN.manual || []);
  for (const it of PLAN.items) {
    if (it.k === "pt") IDX.pts.push(it); else if (it.k === "line") IDX.lines.push(it); else if (it.k === "hole") IDX.holes.push(it);
    if (it.k === "line") { // bounds, length, area once per plan
      let x0 = Infinity, y0 = Infinity, x1 = -Infinity, y1 = -Infinity, len = 0, a = 0, z0 = Infinity, z1 = -Infinity;
      const n = it.p.length;
      for (let i = 0; i < n; i++) {
        const q = it.p[i]; x0 = Math.min(x0, q[0]); x1 = Math.max(x1, q[0]); y0 = Math.min(y0, q[1]); y1 = Math.max(y1, q[1]);
        if (hasZ(q[2])) { z0 = Math.min(z0, q[2]); z1 = Math.max(z1, q[2]); }
        if (i) len += Math.hypot(q[0] - it.p[i - 1][0], q[1] - it.p[i - 1][1]);
        const r = it.p[(i + 1) % n]; a += q[0] * r[1] - r[0] * q[1];
      }
      if (it.closed && n > 2) len += Math.hypot(it.p[0][0] - it.p[n - 1][0], it.p[0][1] - it.p[n - 1][1]);
      it.b = [x0, y0, x1, y1]; it.len = len; it.area = it.closed && n > 2 ? Math.abs(a) / 2 : 0; it.zr = z0 <= z1 ? [z0, z1] : null;
    }
  }
  buildLayers();
}

/* ======================= layers, named as AS4IMPORT names them ======================= */
const RX_ID = /^(\d{4,6})([A-Za-z])(\d{2})(\d{3,6})$/;
function parseId(p) { const m = RX_ID.exec(p || ""); if (!m) return null; const n = parseInt(m[1], 10); return {n, f: String(n).padStart(4, "0"), c: m[2], s: m[3], q: parseInt(m[4], 10)}; }
function normCode(c) { c = String(c || "").replace(/\s+/g, ""); return c.replace(/-/g, "") ? c : "---"; }
function tplParse(tpl) {   // as AS4:tbl-name-parse: the first of _-. /|:; outside *...* (and [column]) separates the parts
  tpl = String(tpl || "").replace(/[{}]/g, "");
  const opener = (ch, i) => ch === "*" && tpl.indexOf("*", i + 1) >= 0 ? "*" : ch === "[" && tpl.indexOf("]", i + 1) >= 0 ? "]" : null;
  let sep = null, q = null;
  for (let i = 0; i < tpl.length; i++) { const ch = tpl[i]; if (q) { if (ch === q) q = null; } else if (opener(ch, i)) q = opener(ch, i); else if (!sep && "_-. /|:;".includes(ch)) sep = ch; }
  const toks = []; let tok = ""; q = null;
  for (let i = 0; i < tpl.length; i++) { const ch = tpl[i]; if (q) { tok += ch; if (ch === q) q = null; } else if (opener(ch, i)) { q = opener(ch, i); tok += ch; } else if (sep && ch === sep) { toks.push(tok); tok = ""; } else tok += ch; }
  toks.push(tok);
  return [sep || "_", toks];
}
const tplKind = (p) => /^\*.+\*$/.test(p) ? "TEXT" : /^\[.+\]$/.test(p) ? "DB" : ({ID: "ID", IDSTR: "IDSTR", CODE: "CODE", POINTTYPE: "POINTTYPE", NR: "NR"})[p.toUpperCase()] || "TEXT";
const cleanName = (s) => s.replace(/[<>\/\\":;?*|,=`]/g, "-").trim();
// the joined database: {headers, key, rows: {feature number: [values]}}
let DBD = {headers: [], key: "", rows: {}};
function dbVal(n, col) { const r = DBD.rows[String(n)], i = DBD.headers.indexOf(col); return r && i >= 0 ? (r[i] == null ? "" : String(r[i])) : ""; }
function tplLayer(tpl, n, f, code, ptype, seq) {
  const [sep, parts] = tplParse(tpl); const out = [];
  for (const p of parts) {
    let k = tplKind(p); if ((k === "POINTTYPE" && ptype == null) || (k === "NR" && seq == null)) k = "TEXT";
    const v = k === "ID" ? String(n) : k === "IDSTR" ? f : k === "CODE" ? code : k === "POINTTYPE" ? ptype : k === "NR" ? String(seq) :
      k === "DB" ? cleanName(dbVal(n, p.slice(1, -1))) : (/^\*.+\*$/.test(p) ? p.slice(1, -1) : p);
    if (v) out.push(v);
  }
  const name = cleanName(out.join(sep));
  return name || (ptype == null ? f : f + "_" + ptype);
}
function layerSettings() { return (S && S.style && S.style.layers) || {field: "ID", tpl: "ID_Code", modes: {heights: "C", samples: "B", finds: "B", markers: "B", sections: "B", fixed: "D"}}; }
function featureLayer(d, code, LY) {
  switch (LY.field) {
    case "ID": return String(d.n);
    case "IDstring": return d.f;
    case "ID_code": return d.f + "_" + code;
    case "code_ID": return code + "_" + d.f;
    case "IDnumcode": return d.n + "_" + code;
    case "codeIDnum": return code + "_" + d.n;
    case "Template": return tplLayer(LY.tpl, d.n, d.f, code);
    default: return d.f;
  }
}
// point symbols: own layer (A, B, E), the feature layer (C), one collective layer (D) or a template of their own (T) - AS4:point-layer
const PLY = {fixed: ["fixed", "fixed_", "_fixed", "as4_fixed-points", "fixed"], sample: ["samples", "samples_", "_sample", "as4_samples", "sample"],
  find: ["finds", "finds_", "_find", "as4_finds", "find"], height: ["heights", "heights_", "_heights", "as4_heights", "height"],
  marker: ["markers", "3d-markers_", "_3D-marker", "as4_3d-markers", "3d-marker"], nail: ["sections", "sections_", "_section", "as4_section-nails", "section"]};
function layerOfItem(it, LY) {
  if (it.k === "pt" && it.t === "station") return "as4_station";
  if (it.k === "pt" && it.t === "vertex") return "as4_vertices";
  const row = PLAN.rows[it.k === "line" ? it.rows[0] : it.row]; if (!row) return "";
  const d = parseId(row[0]); if (!d) return it.k === "pt" ? "(not ArchSurv)" : "";
  const code = normCode(row[4]), lname = featureLayer(d, code, LY);
  if (it.k !== "pt") return lname;
  const P = PLY[it.t]; if (!P) return lname;
  const mode = LY.modes[P[0]] || "C";
  if (mode === "T") return tplLayer((LY.ptpl || {})[P[0]] || "ID_PointType", d.n, d.f, code, P[2].slice(1), d.q);
  const clean = (["ID", "IDnumcode", "codeIDnum"].includes(LY.field) || (LY.field === "Template" && !tplParse(LY.tpl)[1].some(p => tplKind(p) === "IDSTR"))) ? String(d.n) : d.f;
  return mode === "A" ? "as4_" + P[1] + clean : mode === "B" ? clean + P[2] : mode === "E" ? "as4_" + P[4] + "-" + d.q + "_" + clean : mode === "D" ? P[3] : lname;
}
let LYR = new Map(), HIDDEN = new Set(), HL = new Set(), LYOPEN = new Set();
const GKIND = (it) => it.k === "hole" ? "posthole" : it.s === "33" ? "closed line" : it.closed && ["03", "53", "73", "93"].includes(it.s) ? "polygon" : "line";
function buildLayers() {
  const LY = layerSettings(); LYR = new Map(); ROWLY = null; ROWVIS = null;
  const add = (name, it, row) => {
    let L = LYR.get(name);
    if (!L) LYR.set(name, L = {name, items: [], geoms: [], n: {}, first: Infinity, last: -1, b: [Infinity, Infinity, -Infinity, -Infinity], z: [Infinity, -Infinity], feature: null, special: /^as4_|^\(/.test(name)});
    L.items.push(it); it.L = name;
    const kind = it.k === "pt" ? it.t : GKIND(it); L.n[kind] = (L.n[kind] || 0) + 1;
    if (it.k !== "pt") L.geoms.push(it);
    const rows = it.k === "line" ? it.rows : [it.row];
    for (const r of rows) { L.first = Math.min(L.first, r); L.last = Math.max(L.last, r); }
    const pts = it.k === "line" ? it.p : [[it.x, it.y, it.z]];
    for (const q of pts) { L.b[0] = Math.min(L.b[0], q[0]); L.b[1] = Math.min(L.b[1], q[1]); L.b[2] = Math.max(L.b[2], q[0]); L.b[3] = Math.max(L.b[3], q[1]); if (hasZ(q[2])) { L.z[0] = Math.min(L.z[0], q[2]); L.z[1] = Math.max(L.z[1], q[2]); } }
    if (!L.feature && it.k !== "pt" && it.f) L.feature = it.f;
  };
  for (const it of PLAN.items) { const name = layerOfItem(it, LY); if (name) add(name, it); }
  // where AS4IMPORT writes the feature number once (AS4:label-layer-once): first height or line point of the layer
  for (const L of LYR.values()) {
    if (L.special) continue;
    let best = null;
    for (const it of L.items) { const r = it.k === "line" ? it.rows[0] : it.row; if ((it.k !== "pt" || it.t === "height") && (!best || r < best.r)) best = {r, it}; }
    if (best) { const row = PLAN.rows[best.r], d = parseId(row[0]); L.flabel = d ? {t: String(d.n), x: +row[1], y: +row[2]} : null; }
  }
  const keep = (UI.hidden || {})[PLAN.path] || [];
  HIDDEN = new Set(keep); for (const h of [...HL]) if (!LYR.has(h)) HL.delete(h);
  const gk = new Set([...GSEL].map(it => it.g)); GSEL = new Set(PLAN.items.filter(it => it.k !== "pt" && gk.has(it.g)));
  renderLayerPanel();
}
const visible = (it) => !HIDDEN.size || ((!it.L || !HIDDEN.has(it.L)) && (it.t !== "vertex" || !HIDDEN.has(rowLayer(it.row))));     // vertices go with their line
// the layer of a measured point: of its symbol, else of the line or polygon it belongs to
let ROWLY = null;
function rowLayer(i) {
  if (!ROWLY || ROWLY.v !== PLAN.v || ROWLY.n !== PLAN.items.length) {
    const a = []; for (const it of PLAN.items) { if (!it.L) continue; if (it.k === "pt" && it.t !== "vertex") a[it.row] = it.L; }
    for (const it of PLAN.items) { if (!it.L || it.k === "pt") continue; for (const r of it.k === "line" ? it.rows : [it.row]) if (!a[r]) a[r] = it.L; }
    for (const it of PLAN.items) { if (it.L && it.k === "pt" && !a[it.row]) a[it.row] = it.L; }
    ROWLY = {v: PLAN.v, n: PLAN.items.length, a};
  }
  return ROWLY.a[i] || "";
}
function saveHidden() {
  UI.hidden = UI.hidden || {}; UI.hidden[PLAN.path] = [...HIDDEN];
  const keys = Object.keys(UI.hidden); if (keys.length > 30) delete UI.hidden[keys[0]];
  saveView();
}
const NAMES = {polygon: ["polygon", "polygons"], line: ["line", "lines"], "closed line": ["closed line", "closed lines"], posthole: ["posthole", "postholes"],
  height: ["height", "heights"], find: ["find", "finds"], sample: ["sample", "samples"], marker: ["3D marker", "3D markers"], fixed: ["fixed point", "fixed points"],
  nail: ["section nail", "section nails"], station: ["station", "stations"], vertex: ["vertex", "vertices"], other: ["other point", "other points"]};
const countText = (n) => Object.keys(NAMES).filter(k => n[k]).map(k => n[k] + " " + NAMES[k][n[k] > 1 ? 1 : 0]).join(" · ");
const natCmp = (a, b) => a.localeCompare(b, undefined, {numeric: true, sensitivity: "base"});
// colour of a line, polygon or posthole: chosen for its layer, else from the database, else by its kind
function ownColors() { const m = S && S.settings.layer_colors; return (m && PLAN.path && m[PLAN.path]) || {}; }
function dbColor(it) {
  const dc = S && S.settings.db_colors; if (!dc || !dc.col || !DBD.headers.length) return null;
  let n = it.f != null ? parseInt(it.f, 10) : null;
  if (n == null) { const r = PLAN.rows[it.k === "line" ? it.rows[0] : it.row], d = r && parseId(r[0]); n = d && d.n; }
  if (n == null) return null;
  const v = dbVal(n, dc.col);
  return dc.direct ? parseColor(v) : (dc.map || {})[v] || null;
}
function geomColor(it) { return ownColors()[it.L] || dbColor(it) || lineStyle(it.s).c; }
function itemColor(it) {
  const C = colors();
  if (it.k !== "pt") return geomColor(it);
  if (cadOn()) { const k = SYMKEY[it.t]; if (k) return cadCol(S.style.sym[k].color, C.fg); if (it.t === "height") return cadCol(S.style.height.color, C.fg); if (it.t === "nail") return cadCol(S.style.section.color, C.section); if (it.t === "vertex") return cadCol(S.style.vertex.color, C.feature); }
  return ({height: C.fg, find: C.find, sample: C.sample, fixed: C.fg, marker: C.section, nail: C.section, station: C.trench, other: C.other, vertex: C.feature})[it.t] || C.fg;
}
const EYE_ON = '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round"><path d="M2 12s3.6-7 10-7 10 7 10 7-3.6 7-10 7S2 12 2 12z"/><circle cx="12" cy="12" r="3"/></svg>';
const EYE_OFF = '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round"><path d="M3 3l18 18M10.6 5.1A10.8 10.8 0 0 1 12 5c6.4 0 10 7 10 7a17 17 0 0 1-3.2 4M6.6 6.6C3.8 8.4 2 12 2 12s3.6 7 10 7c1.6 0 3-.4 4.3-1"/></svg>';
function renderLayerPanel() {
  const box = $("lyList"); if (!box) return;
  const q = $("lyFilter").value.trim().toLowerCase(), order = UI.lysort || "name", lastRow = PLAN.rows.length - 1;
  let list = [...LYR.values()];
  if (q) list = list.filter(L => L.name.toLowerCase().includes(q) || L.items.some(it => it.k === "line" && it.g.toLowerCase().includes(q)) || (L.items[0] && PLAN.rows[L.first] && normCode(PLAN.rows[L.first][4]).toLowerCase() === q));
  const sorter = order === "recent" ? (a, b) => b.last - a.last : (a, b) => natCmp(a.name, b.name);
  const main = list.filter(L => !L.special).sort(sorter), special = list.filter(L => L.special).sort(sorter);
  document.querySelectorAll("#lySort button").forEach(b => b.classList.toggle("on", b.dataset.v === order));
  const row = (L) => {
    const col = L.geoms.length ? itemColor(L.geoms[0]) : itemColor(L.items[0]);
    const zt = L.z[0] <= L.z[1] ? " · Z " + L.z[0].toFixed(2) + (L.z[1] - L.z[0] > .005 ? "–" + L.z[1].toFixed(2) : "") : "";
    const gsel = L.geoms.filter(it => GSEL.has(it));
    const sub = LYOPEN.has(L.name) && L.geoms.length ? '<div class="ly-sub">' + (gsel.length ? '<div class="ly-gbar"><b>' + gsel.length + ' selected</b><button class="mini" data-gz="' + esc(L.name) + '">Zoom</button><button class="mini" data-gd="' + esc(L.name) + '">Delete…</button><button class="mini" data-gc="' + esc(L.name) + '">✕</button></div>' : "") + L.geoms.slice().sort((a, b) => natCmp(a.g, b.g)).map(it =>
      '<div class="ly-g' + (sel && sel.line === it ? " sel" : "") + (GSEL.has(it) ? " gs" : "") + '" data-gi="' + PLAN.items.indexOf(it) + '"><b>' + esc(it.g) + "</b><span>" + esc(GKIND(it)) + "</span><small>" + (it.k === "hole" ? "Ø " + Math.round(it.r * 200) + " cm" : it.p.length + " pts") + "</small></div>").join("") + "</div>" : "";
    return '<div class="ly' + (HL.has(L.name) ? " hl" : "") + (HIDDEN.has(L.name) ? " off" : "") + '" data-ly="' + esc(L.name) + '" title="Click: select · Ctrl/Cmd + click: one more · Shift + click: a range · double click: zoom">' +
      '<button class="eye" data-eye title="Show / hide">' + (HIDDEN.has(L.name) ? EYE_OFF : EYE_ON) + "</button>" +
      (L.geoms.length ? '<span class="sw pick' + (ownColors()[L.name] ? " own" : "") + '" data-sw title="Colour of its lines and polygons (right-click: back)" style="background:' + esc(col) + '"></span>'
                      : '<span class="sw" style="background:' + esc(col) + '"></span>') + '<div class="ly-n"><b>' + esc(L.name) + "</b>" + (L.last === lastRow && S && S.running ? '<i class="now" title="last measurement"></i>' : "") +
      '<small title="' + esc(countText(L.n) + zt) + '">' + esc(countText(L.n)) + "</small></div>" +
      (L.geoms.length ? '<button class="mini" data-lyx title="Lines and polygons">' + (LYOPEN.has(L.name) ? "▾" : "▸") + "</button>" : "") + "</div>" + sub;
  };
  box.innerHTML = (main.length ? main.map(row).join("") : '<div class="nothing">' + (PLAN.rows.length ? "No layer fits the filter." : "No measurements yet.") + "</div>") +
    (special.length ? '<div class="ly-sec">Other layers</div>' + special.map(row).join("") : "");
  renderLySel();
}
let HLANCHOR = null, GSEL = new Set(), GANCHOR = null;
function itemsBounds(its, pad) {
  const b = [Infinity, Infinity, -Infinity, -Infinity];
  for (const it of its) {
    const q = it.k === "line" ? it.b : it.k === "hole" ? [it.x - it.r, it.y - it.r, it.x + it.r, it.y + it.r] : [it.x, it.y, it.x, it.y];
    b[0] = Math.min(b[0], q[0]); b[1] = Math.min(b[1], q[1]); b[2] = Math.max(b[2], q[2]); b[3] = Math.max(b[3], q[3]);
  }
  const p = pad == null ? 0 : Math.max(b[2] - b[0], b[3] - b[1]) * .3 + pad;
  return [b[0] - p, b[1] - p, b[2] + p, b[3] + p];
}
// the measurements of items (lines, polygons, postholes, points); stations stay
function rowsOf(its) {
  const out = new Set();
  for (const it of its) for (const r of it.k === "line" ? it.rows : [it.row]) if (!(PLAN.src && PLAN.src[r] === "station")) out.add(r);
  return [...out].sort((a, b) => a - b);
}
function deleteAsk(its, what) {
  const rows = rowsOf(its); if (!rows.length) { toast("Nothing to delete (stations stay)", true); return; }
  const ids = rows.map(r => PLAN.rows[r][0]);
  modal("<h3>Delete " + esc(what) + "?</h3><div class=\"hint\"><b>" + rows.length + " measurement" + (rows.length > 1 ? "s" : "") + "</b> are removed from the survey file (" + esc(ids.slice(0, 6).join(", ")) + (ids.length > 6 ? " …" : "") +
    "). " + UNDO + "</div>" +
    '<div class="btns"><button class="btn" id="mCancel">Cancel</button><button class="btn danger" id="mOk">Delete ' + rows.length + "</button></div>");
  $("mCancel").onclick = closeModal;
  $("mOk").onclick = async () => {
    try { const j = await api("/api/edit/delete", {rows, what}); closeModal(); GSEL.clear(); sel = null; toast(j.msg + " · Ctrl+Z undoes it"); } catch (e) { toast(e.message, true); }
  };
}
function renderLySel() {     // one line, always there: what can be done with the selected layers
  const names = [...HL].filter(n => LYR.has(n)), off = [...HIDDEN].filter(n => LYR.has(n)).length, box = $("lySel"), all = names.every(n => HIDDEN.has(n)), n = [...LYR.values()].filter(L => !L.special).length;
  const bt = (a, t, title, c) => '<button class="btn' + (c || "") + '" data-ls="' + a + '"' + (title ? ' title="' + title + '"' : "") + ">" + t + "</button>";
  box.classList.toggle("on", !!names.length);
  box.innerHTML = names.length ? "<span><b>" + names.length + "</b> selected</span>" + bt(all ? "show" : "hide", all ? "Show" : "Hide") + bt("only", "Only", "Hide all others") + bt("zoom", "Zoom") + bt("more", "⋯", "More", " dots")
    : "<span>" + (off ? off + " of " + LYR.size + " hidden" : n ? n + (n === 1 ? " layer" : " layers") + " · click to select" : "") + "</span>" + (off ? bt("all", "Show all") : "");
}
function showAllLayers() { HIDDEN.clear(); saveHidden(); renderLayerPanel(); draw(); }
function clearHL() { HL.clear(); if (!M3.on) $("cursor").textContent = ""; renderLayerPanel(); draw(); }
$("lySel").addEventListener("click", e => {
  const b = e.target.closest("[data-ls]"); if (!b) return;
  const names = [...HL].filter(n => LYR.has(n)), a = b.dataset.ls;
  if (a === "all") { showAllLayers(); return; }
  if (a === "zoom") { fit(itemsBounds(names.flatMap(n => LYR.get(n).items), 1)); return; }
  if (a === "more") { openMenu(b, [["Clear the selection", clearHL], ["Show all layers", showAllLayers, {off: !HIDDEN.size}], ["Delete…", () => delLayers(names), {a: "del", danger: true}]]); return; }
  if (a === "only") HIDDEN = new Set([...LYR.keys()].filter(n => !HL.has(n) && n !== "as4_vertices"));
  else for (const n of names) a === "hide" ? HIDDEN.add(n) : HIDDEN.delete(n);
  saveHidden(); renderLayerPanel(); draw();
});
function delLayers(names) {
  const special = names.find(n => LYR.get(n).special);
  if (special) { toast("Layers such as " + special + " cannot be deleted as a whole - delete the features", true); return; }
  deleteAsk(names.flatMap(n => LYR.get(n).items), names.length === 1 ? "layer " + names[0] : names.length + " layers (" + names.slice(0, 4).join(", ") + (names.length > 4 ? " …" : "") + ")");
}
function toggleHL(name, add, range) {
  if (range && HLANCHOR && LYR.has(HLANCHOR)) {    // Shift: all layers between the last one clicked and this one, as listed
    const order = [...document.querySelectorAll("#lyList [data-ly]")].map(x => x.dataset.ly);
    let a = order.indexOf(HLANCHOR), b = order.indexOf(name); if (a < 0) a = b; if (a > b) [a, b] = [b, a];
    if (!add) HL.clear();
    for (const n of order.slice(a, b + 1)) HL.add(n);
  } else if (add) { HL.has(name) ? HL.delete(name) : HL.add(name); HLANCHOR = name; }
  else { if (HL.size === 1 && HL.has(name)) HL.clear(); else { HL.clear(); HL.add(name); } HLANCHOR = name; }
  renderLayerPanel(); draw();
}
function cssHex(c) { const x = document.createElement("canvas").getContext("2d"); x.fillStyle = "#000"; x.fillStyle = c; const v = x.fillStyle; return /^#[0-9a-f]{6}$/i.test(v) ? v : "#808080"; }
let colorPick = null;
// the system colour picker: live(colour) while choosing, done(colour) at the end
function pickColor(cur, live, done) {
  if (colorPick) colorPick.remove();
  const inp = colorPick = document.createElement("input"); inp.type = "color"; inp.value = cssHex(cur);
  inp.style.cssText = "position:fixed;left:40%;top:30%;width:1px;height:1px;opacity:0"; document.body.appendChild(inp);
  inp.addEventListener("input", () => live(inp.value));
  inp.addEventListener("change", () => { done(inp.value); inp.remove(); colorPick = null; });
  inp.click();
}
async function setOwnColor(name, c, live) {
  const all = S.settings.layer_colors = S.settings.layer_colors || {}, m = all[PLAN.path] = all[PLAN.path] || {};
  if (c) m[name] = c; else delete m[name];
  renderLayerPanel(); draw();
  if (!live) { try { await api("/api/colors/layer", {layer: name, color: c || ""}); } catch (e) { toast(e.message, true); } }
}
function zoomLayer(name) { const L = LYR.get(name); if (L) fit(L.b); }
$("lyList").addEventListener("click", e => {
  const gb = e.target.closest("[data-gz],[data-gd],[data-gc]");
  if (gb) {
    const L = LYR.get(gb.dataset.gz || gb.dataset.gd || gb.dataset.gc), its = L ? L.geoms.filter(it => GSEL.has(it)) : [];
    if (gb.dataset.gz) fit(itemsBounds(its, 1));
    else if (gb.dataset.gd) deleteAsk(its, its.length + " line" + (its.length > 1 ? "s / polygons" : " / polygon") + " of " + L.name);
    else { for (const it of its) GSEL.delete(it); renderLayerPanel(); draw(); }
    return;
  }
  const g = e.target.closest("[data-gi]");
  if (g) {
    const it = PLAN.items[+g.dataset.gi]; if (!it) return;
    if (e.ctrlKey || e.metaKey) { GSEL.has(it) ? GSEL.delete(it) : GSEL.add(it); GANCHOR = it; renderLayerPanel(); draw(); return; }
    if (e.shiftKey && GANCHOR && GANCHOR.L === it.L) {
      const list = [...g.parentNode.querySelectorAll("[data-gi]")].map(x => PLAN.items[+x.dataset.gi]);
      let a = list.indexOf(GANCHOR), b = list.indexOf(it); if (a > b) [a, b] = [b, a];
      for (const x of list.slice(a, b + 1)) GSEL.add(x); renderLayerPanel(); draw(); return;
    }
    GSEL.clear(); GSEL.add(it); GANCHOR = it; selectGeom(it, true); return;
  }
  const r = e.target.closest("[data-ly]"); if (!r) return; const name = r.dataset.ly;
  if (e.target.closest("[data-eye]")) {
    const off = !HIDDEN.has(name), names = HL.has(name) && HL.size > 1 ? [...HL] : [name];   // a highlighted layer: all highlighted ones
    for (const n of names) off ? HIDDEN.add(n) : HIDDEN.delete(n);
    saveHidden(); renderLayerPanel(); draw(); return;
  }
  if (e.target.closest("[data-lyx]")) { LYOPEN.has(name) ? LYOPEN.delete(name) : LYOPEN.add(name); renderLayerPanel(); return; }
  if (e.target.closest("[data-sw]")) { const L = LYR.get(name); if (L) pickColor(geomColor(L.geoms[0]), c => setOwnColor(name, c, true), c => setOwnColor(name, c)); return; }
  toggleHL(name, e.ctrlKey || e.metaKey, e.shiftKey);
});
$("lyList").addEventListener("contextmenu", e => { const sw = e.target.closest("[data-sw]"), r = e.target.closest("[data-ly]"); if (sw && r) { e.preventDefault(); setOwnColor(r.dataset.ly, null); } });
$("lyList").addEventListener("dblclick", e => { const r = e.target.closest("[data-ly]"); if (r && !e.target.closest("button")) { HL.clear(); HL.add(r.dataset.ly); renderLayerPanel(); zoomLayer(r.dataset.ly); } });
$("lyFilter").addEventListener("input", renderLayerPanel);
$("lySort").addEventListener("click", e => { const b = e.target.closest("button"); if (!b) return; UI.lysort = b.dataset.v; saveView(); renderLayerPanel(); });
function showLayerInPanel(name) {
  if (!name || UI.tab !== "layers") return;
  const r = [...document.querySelectorAll("#lyList [data-ly]")].find(x => x.dataset.ly === name); if (r) r.scrollIntoView({block: "nearest"});
}

/* ======================= background layers ======================= */
let TF = {};
async function crsFor(code) {
  if (!code) return null;
  if (CRSDEF[code]) return CRSDEF[code];
  const j = await api("/api/crs?code=" + encodeURIComponent(code));
  CRSDEF[code] = Proj.parse(j.def); return CRSDEF[code];
}
const CRSDEF = {};
function renderLayers() {
  const box = $("layerList"); renderGroups();
  if (!LAYERS.length) { box.innerHTML = '<div class="hint">No data loaded.</div>'; return; }
  box.innerHTML = LAYERS.map(L => {
    const P = PREP[L.id], prob = P && P.problem;
    const subs = L.kind !== "wms" && (L.subs.length > 1 || L.kind === "dxf") ? '<div class="btns" style="margin:2px 0 4px"><button class="mini" data-lall="' + L.id + '" data-v="1">All on</button><button class="mini" data-lall="' + L.id + '" data-v="0">All off</button><span class="hint" style="margin-left:auto">Shift-click: a whole range</span></div><div class="subs">' + L.subs.map((s, i) =>
      '<label class="sub"><input type="checkbox" data-lsub="' + L.id + '" data-si="' + i + '" data-name="' + esc(s.name) + '"' + (s.on ? " checked" : "") + '><span class="sw pick' + (s.color0 ? " own" : "") + '" data-lsw="' + L.id + '" data-name="' + esc(s.name) + '" title="Colour (right-click: back)" style="background:' + (s.color === "fg" ? "var(--plan-fg)" : esc(readable(s.color))) + '"></span>' + esc(s.name) + '<span class="n">' + s.n + "</span></label>").join("") + "</div>" : "";
    return '<div class="lay"><div class="lay-h"><input type="checkbox" data-lon="' + L.id + '"' + (L.on ? " checked" : "") + '><div class="lay-name">' + esc(L.name) +
      "<small>" + esc((L.crs || "survey system") + (L.note ? " · " + L.note : "")) + (L.kind === "wms" ? "" : " · " + heightInfo(L)) + "</small></div>" +
      (prob ? '<span class="badge warn" title="' + esc(prob) + '">!</span>' : '<span class="badge">' + esc(L.web ? L.web.kind : L.kind) + "</span>") +
      '<button class="mini" data-lzoom="' + L.id + '" title="Zoom to">⤢</button><button class="mini" data-lmore="' + L.id + '" title="More">⋯</button></div>' +
      '<div class="lay-b' + (OPEN[L.id] ? "" : " hidden") + '" id="lb_' + L.id + '">' + (prob ? '<div class="alert warn">' + esc(prob) + "</div>" : "") +
      '<div class="row"><label class="f">Coordinate system of this data<input type="text" data-lcrs="' + L.id + '" value="' + esc(L.crs) + '" placeholder="same as the survey"></label></div>' +
      (L.web ? '<div class="hint">From ' + esc(L.web.url.replace(/^https?:\/\//, "").split("?")[0]) + (L.kind === "wms" ? " - images are asked for while it is switched on." : " - local copy.") + "</div>" : "") +
      subs + '<div class="btns">' + (L.web && L.kind !== "wms" ? '<button class="btn" data-lref="' + L.id + '">Refresh</button>' : "") + '<button class="btn danger" data-ldel="' + L.id + '">Remove</button></div></div></div>';
  }).join("");
  box.querySelectorAll("[data-lon]").forEach(x => x.onchange = () => updLayer(x.dataset.lon, {on: x.checked}));
  box.querySelectorAll("[data-lsw]").forEach(x => {
    const L = LAYERS.find(l => l.id === x.dataset.lsw), sb = L && L.subs.find(q => q.name === x.dataset.name); if (!sb) return;
    const set = (c, live) => { if (!sb.color0 && c) sb.color0 = sb.color; sb.color = c || sb.color0 || sb.color; if (!c) delete sb.color0; draw(); if (!live) updLayer(L.id, {colors: {[sb.name]: c}}); };
    x.addEventListener("click", e => { e.preventDefault(); e.stopPropagation(); pickColor(sb.color === "fg" ? colors().fg : sb.color, c => set(c, true), c => set(c)); });
    x.addEventListener("contextmenu", e => { e.preventDefault(); set(null); });
  });
  box.querySelectorAll("[data-lsub]").forEach(x => x.addEventListener("click", e => {
    const id = x.dataset.lsub, i = +x.dataset.si, last = SUBLAST[id], L = LAYERS.find(l => l.id === id);
    const upd = {};
    if (e.shiftKey && last != null && L) {        // shift: everything between the last click and this one
      for (let k = Math.min(last, i); k <= Math.max(last, i); k++) upd[L.subs[k].name] = x.checked;
      box.querySelectorAll('[data-lsub="' + id + '"]').forEach(c => { const k = +c.dataset.si; if (k >= Math.min(last, i) && k <= Math.max(last, i)) c.checked = x.checked; });
    } else upd[x.dataset.name] = x.checked;
    SUBLAST[id] = i; updLayer(id, {subs: upd});
  }));
  box.querySelectorAll("[data-lall]").forEach(x => x.onclick = () => { const L = LAYERS.find(l => l.id === x.dataset.lall); if (!L) return; const upd = {}; L.subs.forEach(sb => upd[sb.name] = x.dataset.v === "1"); updLayer(L.id, {subs: upd}); });
  box.querySelectorAll("[data-lcrs]").forEach(x => x.onchange = () => updLayer(x.dataset.lcrs, {crs: x.value.trim() ? (/^\d+$/.test(x.value.trim()) ? "EPSG:" + x.value.trim() : x.value.trim().toUpperCase()) : ""}));
  box.querySelectorAll("[data-ldel]").forEach(x => x.onclick = () => updLayer(x.dataset.ldel, {remove: true}));
  box.querySelectorAll("[data-lref]").forEach(x => x.onclick = async () => { x.disabled = true; try { await api("/api/web/refresh", {id: x.dataset.lref, bbox: viewBox()}); delete LDATA[x.dataset.lref]; delete PREP[x.dataset.lref]; prepareLayers(); } catch (e) { toast(e.message, true); } x.disabled = false; });
  box.querySelectorAll("[data-lzoom]").forEach(x => x.onclick = () => { const P = PREP[x.dataset.lzoom]; if (P && P.bounds) fit(P.bounds); });
  box.querySelectorAll("[data-lmore]").forEach(x => x.onclick = () => { OPEN[x.dataset.lmore] = !OPEN[x.dataset.lmore]; $("lb_" + x.dataset.lmore).classList.toggle("hidden"); });
}
const OPEN = {};
function heightInfo(L) {
  const z = L.z; if (!z || !z.n) return "no vertices";
  if (!z.h) return "no heights";
  const pc = Math.round(z.h / z.n * 100);
  return "heights " + z.min.toFixed(2) + "–" + z.max.toFixed(2) + (pc < 100 ? " (" + pc + " %)" : "");
}
async function updLayer(id, upd) {
  const L = LAYERS.find(l => l.id === id);
  if (L) {
    if ("on" in upd) { L.on = upd.on; if (upd.on && !PREP[id]) setTimeout(prepareLayers, 0); }
    if (upd.subs) for (const [n, on] of Object.entries(upd.subs)) { const s = L.subs.find(s => s.name === n); if (s) s.on = on; }
    if ("crs" in upd) { L.crs = upd.crs; delete PREP[id]; }
    draw();
  }
  try { await api("/api/layers/update", Object.assign({id}, upd)); } catch (e) { toast(e.message, true); }
}
/* ======================= data from the web ======================= */
$("addWeb").onclick = () => {
  modal("<h3>Data from the web</h3>" +
    '<label class="f">Address<input type="text" id="wUrl" placeholder="https://.../wfs  ·  https://.../wms  ·  https://.../plan.zip" value="' + esc(UI.lastWeb || "") + '"></label>' +
    '<div class="seg" id="wKind"><button data-v="auto" class="on">Detect</button><button data-v="wfs">WFS</button><button data-v="wms">WMS</button><button data-v="file">File</button></div>' +
    '<div id="wRes" class="hint">WFS: vector data of the present view, kept as a copy. WMS: images, asked for while they are switched on. File: downloaded once.</div>' +
    '<div class="btns"><button class="btn" id="mCancel">Cancel</button><button class="btn" id="wLook">Look</button><button class="btn primary" id="mOk" disabled>Add</button></div>');
  let kind = "auto", res = null;
  $("wKind").onclick = e => { const b = e.target.closest("button"); if (!b) return; kind = b.dataset.v; $("wKind").querySelectorAll("button").forEach(x => x.classList.toggle("on", x === b)); };
  $("mCancel").onclick = closeModal;
  $("wUrl").focus();
  $("wUrl").onkeydown = e => { if (e.key === "Enter") $("wLook").click(); };
  $("wLook").onclick = async () => {
    const url = $("wUrl").value.trim(); if (!url) return;
    $("wRes").textContent = "asking " + url.replace(/^https?:\/\//, "").split(/[/?]/)[0] + " …"; $("mOk").disabled = true;
    try {
      res = (await api("/api/web/inspect", {url, kind})).res; UI.lastWeb = url; saveView();
      const many = res.names.length > 1;
      const order = res.names.map((n, i) => i).sort((a, b) => natCmp(res.names[a].title, res.names[b].title));
      $("wRes").innerHTML = "<b>" + res.kind.toUpperCase() + "</b> · " + res.names.length + (res.kind === "file" ? " file" : " layer" + (many ? "s" : "")) + ' <span class="muted" id="wSel"></span>' +
        (res.names.length > 6 ? '<input type="text" id="wFilter" placeholder="Filter, e.g. Bau or OGD" style="margin-top:6px;width:100%">' : "") +
        '<div class="subs wsubs" style="max-height:260px;overflow:auto;margin-top:6px">' + order.map(i => { const n = res.names[i]; return '<label class="sub"><input type="checkbox" data-wn="' + i + '"' + (many ? "" : " checked") + ">" + esc(n.title) +
        (n.title !== n.name ? ' <span class="n">' + esc(n.name) + "</span>" : "") + "</label>"; }).join("") + "</div>" +
        (res.kind === "wfs" ? '<div class="hint">Fetched for the area you see now' + (S.settings.crs ? ", in " + esc(S.settings.crs) : "") + ".</div>" : "") +
        (res.kind === "wms" && !S.settings.crs ? '<div class="alert warn">A WMS needs the coordinate system of the survey (above).</div>' : "");
      const upd = () => { const n = $("wRes").querySelectorAll("[data-wn]:checked").length; $("mOk").disabled = !n; $("wSel").textContent = n ? "· " + n + " chosen" : ""; };
      $("wRes").querySelectorAll("[data-wn]").forEach(x => x.onchange = upd); upd();
      if ($("wFilter")) {
        $("wFilter").oninput = () => { const q = $("wFilter").value.trim().toLowerCase(); $("wRes").querySelectorAll(".wsubs label").forEach(l => { l.style.display = !q || l.textContent.toLowerCase().includes(q) || l.querySelector("input").checked ? "" : "none"; }); };
        $("wFilter").focus();
      }
    } catch (e) { $("wRes").innerHTML = '<div class="alert warn">' + esc(e.message) + "</div>"; }
  };
  $("mOk").onclick = async () => {
    const names = [...$("wRes").querySelectorAll("[data-wn]:checked")].map(x => res.names[+x.dataset.wn]);
    $("mOk").disabled = true; $("wRes").insertAdjacentHTML("beforeend", '<div class="hint">loading …</div>');
    try { const j = await api("/api/web/add", {url: res.url, kind: res.kind, names, bbox: res.kind === "wfs" && PLAN.rows.length + LAYERS.length ? viewBox() : null}); closeModal(); if (res.kind !== "wms") fitLayersWhenLoaded = j.added; toast(names.length + " layer" + (names.length > 1 ? "s" : "") + " added"); }
    catch (e) { toast(e.message, true); $("mOk").disabled = false; }
  };
};
$("addData").addEventListener("click", async () => { try { const j = await api("/api/layers/add", {}); if (j.added && j.added.length) fitLayersWhenLoaded = j.added; } catch (e) { toast(e.message, true); } });
let fitLayersWhenLoaded = null;

// prepared layers: coordinates in the survey system, bounding boxes per feature
const PREP = {};
async function prepareLayers() {
  for (const L of LAYERS) {
    if (!L.on && !PREP[L.id]) continue;      // switched off: fetched and prepared only when switched on
    if (!LDATA[L.id]) { try { LDATA[L.id] = await api("/api/layer?id=" + L.id); } catch (e) { continue; } }
    const key = (L.crs || "") + "|" + (S.settings.crs || "");
    if (PREP[L.id] && PREP[L.id].key === key) continue;
    PREP[L.id] = await prepLayer(L, LDATA[L.id], key);
  }
  for (const id of Object.keys(PREP)) if (!LAYERS.find(l => l.id === id)) delete PREP[id];
  renderLayers();
  if (fitLayersWhenLoaded) { const bb = unionBounds(fitLayersWhenLoaded.map(id => PREP[id] && PREP[id].bounds)); if (bb) fit(bb); fitLayersWhenLoaded = null; }
  if (M3.on) renderArea();
  draw();
}
async function prepLayer(L, D, key) {
  let tf = null, problem = "";
  if (L.kind === "wms") return {key, problem: S.settings.crs ? "" : "A WMS needs the coordinate system of the survey (Coordinate system, above).", feats: [], plan: null, bounds: null};
  const geographic = L.crs === "EPSG:4326" || L.crs === "EPSG:4258";
  if (L.crs && L.crs !== S.settings.crs && (CRS || geographic)) {
    if (!CRS) problem = "This data is in geographic coordinates (" + L.crs + "). Set the coordinate system of the survey (Map & data) to show it.";
    else { try { const src = await crsFor(L.crs); tf = Proj.transformer(src, CRS); } catch (e) { problem = L.crs + ": " + e.message; } }
  }
  const P = {key, problem, feats: [], plan: null, bounds: null};
  if (problem) return P;
  let bx0 = Infinity, by0 = Infinity, bx1 = -Infinity, by1 = -Infinity;
  const conv = (a) => { if (!tf) return a; const o = new Array(a.length); for (let i = 0; i < a.length; i += 2) { const r = tf(a[i], a[i + 1]); o[i] = r[0]; o[i + 1] = r[1]; } return o; };
  const bb = (a) => { let x0 = Infinity, y0 = Infinity, x1 = -Infinity, y1 = -Infinity; for (let i = 0; i < a.length; i += 2) { if (a[i] < x0) x0 = a[i]; if (a[i] > x1) x1 = a[i]; if (a[i + 1] < y0) y0 = a[i + 1]; if (a[i + 1] > y1) y1 = a[i + 1]; } return [x0, y0, x1, y1]; };
  for (const f of D.f || []) {
    let g;
    if (f[0] === "A") { const rings = f[2].map(conv); const b = bb([].concat(...rings)); g = {t: "A", s: f[1], c: rings, z: f[3] || null, b}; }
    else if (f[0] === "L") { const c = conv(f[2]); g = {t: "L", s: f[1], c, z: f[3] || null, b: bb(c)}; }
    else { const c = conv(f[2].slice(0, 2)); g = {t: f[0], s: f[1], c, z: f[2].length > 2 ? f[2][2] : null, b: [c[0], c[1], c[0], c[1]], text: f[0] === "T" ? f[3] : f[3] || "", h: f[4] || 0, r: f[5] || 0}; }
    if (g.b[0] < bx0) bx0 = g.b[0]; if (g.b[1] < by0) by0 = g.b[1]; if (g.b[2] > bx1) bx1 = g.b[2]; if (g.b[3] > by1) by1 = g.b[3];
    P.feats.push(g);
  }
  if (D.plan) {
    P.plan = D.plan.items.map(it => {
      const o = Object.assign({}, it);
      if (tf) { if (it.k === "line") o.p = it.p.map(q => tf(q[0], q[1]).concat([q[2]])); else { const r = tf(it.x, it.y); o.x = r[0]; o.y = r[1]; } }
      return o;
    });
    for (const it of P.plan) { const pts = it.k === "line" ? it.p : [[it.x, it.y]]; for (const q of pts) { bx0 = Math.min(bx0, q[0]); by0 = Math.min(by0, q[1]); bx1 = Math.max(bx1, q[0]); by1 = Math.max(by1, q[1]); } }
  }
  if (bx0 <= bx1) P.bounds = [bx0, by0, bx1, by1];
  return P;
}
function unionBounds(list) {
  let b = null;
  for (const x of list) if (x) b = b ? [Math.min(b[0], x[0]), Math.min(b[1], x[1]), Math.max(b[2], x[2]), Math.max(b[3], x[3])] : x.slice();
  return b;
}

/* ======================= canvas plan ======================= */
const cv = $("plan"), ctx = cv.getContext("2d");
let W = 0, H = 0, DPR = 1, raf = 0, COL = null;
function colors() {
  if (COL) return COL;
  const cs = getComputedStyle(document.documentElement), g = (n) => cs.getPropertyValue(n).trim();
  COL = {bg: g("--plan-bg"), grid: g("--plan-grid"), fg: g("--plan-fg"), halo: g("--plan-halo"), feature: g("--c-feature"), sample: g("--c-sample"),
    find: g("--c-find"), trench: g("--c-trench"), section: g("--c-section"), other: g("--c-other"), accent: g("--accent"), muted: g("--muted"), hl: g("--plan-hl")};
  return COL;
}
function resize() {
  DPR = window.devicePixelRatio || 1;
  const r = $("mapbox").getBoundingClientRect(), t = document.querySelector(".tools"); W = r.width; H = r.height;
  $("mapbox").classList.toggle("low", H < 340);
  $("mapbox").classList.toggle("tight", W < 640 || t.lastElementChild.offsetLeft < t.firstElementChild.offsetLeft);     // no room beside the toolbar
  cv.width = Math.round(W * DPR); cv.height = Math.round(H * DPR); draw();
}
window.addEventListener("resize", resize);
const sx = (x) => (x - V.cx) * V.s + W / 2, sy = (y) => H / 2 - (y - V.cy) * V.s;
const wx = (px) => (px - W / 2) / V.s + V.cx, wy = (py) => V.cy - (py - H / 2) / V.s;
function draw() { if (!raf) raf = requestAnimationFrame(render); }
function viewBox(m = 0) { return [wx(-m), wy(H + m), wx(W + m), wy(-m)]; }
const inter = (b, v) => !(b[2] < v[0] || b[0] > v[2] || b[3] < v[1] || b[1] > v[3]);

function shapeColor(s) {
  const C = colors();
  if (s === "52" || s === "53" || s === "51") return C.sample;
  if (s === "72" || s === "73" || s === "71") return C.find;
  if (s === "92" || s === "93") return C.trench;
  if (s === "00") return C.section;
  return C.feature;
}
function render() {
  raf = 0;
  const C = colors();
  ctx.setTransform(DPR, 0, 0, DPR, 0, 0);
  ctx.fillStyle = C.bg; ctx.fillRect(0, 0, W, H);
  if (!W || !H) return;
  LBOX = [];
  if (M3.on) { render3d(); return; }
  if (S && S.settings.map_on && CRS) drawMap();
  if (UI.grid) drawGrid();
  drawLayers();
  drawPlan(PLAN.items, false);
  drawMarks();
  drawLimit(); drawMeas(); drawFixed(); drawStake(); if (!PRN || !PRN.busy) drawStation();
  drawEdit(); drawPrint();
  updateScale();
  if (Date.now() - lastAt < 4000 && !pulseT) pulseT = setTimeout(() => { pulseT = 0; draw(); }, 160);   // the ring around the new point; slow devices redraw the whole plan for it
}
function drawGrid() {
  const C = colors(), target = 110 / V.s, p = Math.pow(10, Math.floor(Math.log10(target)));
  const step = [1, 2, 5, 10].map(m => m * p).find(v => v >= target) || p * 10;
  const vb = viewBox();
  ctx.strokeStyle = C.grid; ctx.lineWidth = 1; ctx.beginPath();
  for (let x = Math.ceil(vb[0] / step) * step; x <= vb[2]; x += step) { const X = Math.round(sx(x)) + .5; ctx.moveTo(X, 0); ctx.lineTo(X, H); }
  for (let y = Math.ceil(vb[1] / step) * step; y <= vb[3]; y += step) { const Y = Math.round(sy(y)) + .5; ctx.moveTo(0, Y); ctx.lineTo(W, Y); }
  ctx.stroke();
}
function drawLayers() {
  const C = colors(), vb = viewBox(20), px = 1.5 / V.s;
  for (const L of LAYERS) if (L.on && L.kind === "wms") drawWmsLayer(L);
  for (const L of LAYERS) {
    if (!L.on || L.kind === "wms") continue;
    const P = PREP[L.id]; if (!P || P.problem) continue;
    if (P.plan) { ctx.globalAlpha = .55; drawPlan(P.plan, true); ctx.globalAlpha = 1; continue; }
    const ns = L.subs.length, on = L.subs.map(s => s.on), cols = L.subs.map(s => s.color === "fg" ? C.fg : readable(s.color));
    const lines = [], fills = [], pts = [], txt = [];
    for (let i = 0; i < ns; i++) { lines.push([]); fills.push([]); pts.push([]); txt.push([]); }
    for (const f of P.feats) {              // one pass: only what is in view, too small things left out
      const si = f.s; if (!on[si]) continue;
      const b = f.b; if (b[2] < vb[0] || b[0] > vb[2] || b[3] < vb[1] || b[1] > vb[3]) continue;
      if (f.t === "L" || f.t === "A") {
        if (b[2] - b[0] < px && b[3] - b[1] < px) continue;
        lines[si].push(f); if (f.t === "A" && (b[2] - b[0]) * V.s > 6) fills[si].push(f);
      }
      else if (f.t === "P") pts[si].push(f);
      else if (f.t === "T") txt[si].push(f);
    }
    ctx.lineWidth = 1.2; ctx.lineJoin = "miter";
    for (let si = 0; si < ns; si++) {
      if (!on[si]) continue;
      ctx.strokeStyle = cols[si]; ctx.fillStyle = cols[si];
      if (fills[si].length && fills[si].length < 20000) {
        ctx.globalAlpha = .07; ctx.beginPath(); for (const f of fills[si]) for (const r of f.c) cpath(r, true); ctx.fill("evenodd"); ctx.globalAlpha = 1;
      }
      // the canvas path itself, in parts (one very long path is slow to build and to stroke)
      const L_ = lines[si];
      for (let k = 0; k < L_.length; k += 4000) {
        ctx.beginPath();
        for (let j = k; j < Math.min(k + 4000, L_.length); j++) { const f = L_[j]; if (f.t === "L") cpath(f.c, false); else for (const r of f.c) cpath(r, true); }
        ctx.stroke();
      }
      if (pts[si].length) {
        const lab = V.s > 3 && pts[si].length < 3000;
        ctx.beginPath(); for (const f of pts[si]) { const X = sx(f.c[0]), Y = sy(f.c[1]); ctx.moveTo(X + 2.5, Y); ctx.arc(X, Y, 2.5, 0, 6.3); } ctx.fill();
        if (lab) for (const f of pts[si]) if (f.text) label(f.text, sx(f.c[0]) + 5, sy(f.c[1]) - 4, cols[si], 11, 0, "left");
      }
      if (txt[si].length < 4000) for (const f of txt[si]) {
        const hpx = f.h * V.s; if (hpx < 5 && !(f.h === 0 && V.s > 2)) continue;
        label(f.text, sx(f.c[0]), sy(f.c[1]), cols[si], Math.min(Math.max(hpx, 9), 60), f.r, "left", true);
      }
    }
  }
}
// a flat coordinate list into the current canvas path, leaving out vertices closer than about half a pixel
function cpath(c, close) {
  let X = sx(c[0]), Y = sy(c[1]); ctx.moveTo(X, Y);
  const n = c.length;
  for (let i = 2; i < n; i += 2) { const x = sx(c[i]), y = sy(c[i + 1]); if (i + 2 < n && Math.abs(x - X) < .6 && Math.abs(y - Y) < .6) continue; ctx.lineTo(x, y); X = x; Y = y; }
  // closing by a line back to the start: closePath() on thousands of subpaths is very slow in Chrome
  if (close && (c[n - 2] !== c[0] || c[n - 1] !== c[1])) ctx.lineTo(sx(c[0]), sy(c[1]));
}
// CAD colours like yellow or light green are hard to read on a light plan: darker there
function readable(hex) {
  if (!/^#[0-9a-f]{6}$/i.test(hex)) return hex;
  const r = parseInt(hex.slice(1, 3), 16), g = parseInt(hex.slice(3, 5), 16), b = parseInt(hex.slice(5, 7), 16);
  const lum = (0.299 * r + 0.587 * g + 0.114 * b) / 255;
  if (document.documentElement.dataset.theme === "dark") {
    // and dark ones (grey 250, dark blue) lighter on the dark plan
    if (lum >= 0.32) return hex;
    const t = 0.55 * (1 - lum / 0.32);
    return "#" + [r, g, b].map(v => Math.round(v + (255 - v) * t).toString(16).padStart(2, "0")).join("");
  }
  if (lum < 0.5) return hex;
  const k = 0.45 / lum;
  return "#" + [r, g, b].map(v => Math.round(v * k).toString(16).padStart(2, "0")).join("");
}
/* ---- AS4CAD look: its symbols, colours and lineweights (defaults or its settings file) ---- */
const cadOn = () => !!(S && S.style && S.settings.sym_style !== "field");
// vertices: invisible below 12 px per metre, fading in up to 30 px per metre (in 3D always shown)
const vertexAlpha = () => M3.on ? 1 : V.s < 12 ? 0 : Math.min(1, (V.s - 12) / 18) * .8;
function soften(hex) {   // half way to the plan background
  if (!/^#[0-9a-f]{6}$/i.test(hex)) return hex;
  const bg = colors().bg, b = /^#[0-9a-f]{6}$/i.test(bg) ? bg : (document.documentElement.dataset.theme === "dark" ? "#101317" : "#fbfbf9");
  return "#" + [1, 3, 5].map(i => Math.round((parseInt(hex.substr(i, 2), 16) * .55 + parseInt(b.substr(i, 2), 16) * .45)).toString(16).padStart(2, "0")).join("");
}
function cadCol(c, fallback) { return !c ? fallback : c === "fg" ? colors().fg : readable(c); }
const VGROUP = {"52": "sample", "53": "sample", "72": "find", "73": "find", "92": "trench", "93": "trench", "00": "section"};
function lineStyle(s) {
  if (!cadOn()) return {c: shapeColor(s), w: 1.8, dash: s === "92" || s === "93" ? [8, 5] : s === "00" ? [3, 4] : []};
  const v = S.style.vec[VGROUP[s] || "feature"] || {};
  return {c: cadCol(v.color, shapeColor(s)), w: v.lw ? Math.max(1, v.lw * 7.2) : 1.8, dash: []};
}
const SYMKEY = {fixed: "fixed", station: "station", sample: "sample", find: "find", marker: "marker3d"};
const TEXTKEY = {fixed: "fixed", station: "station", sample: "sample", find: "find", marker: "marker3d", height: "height", nail: "section"};
function cadSym(t, X, Y, muted) {
  const st = S.style, C = colors(), M = muted ? C.muted : null;
  ctx.lineWidth = 1.4; ctx.beginPath();
  if (t === "vertex") {         // softer than the CAD green, real size, gone when zoomed far out
    const a = vertexAlpha(); if (!a) return true;
    ctx.save(); ctx.globalAlpha *= a; ctx.strokeStyle = M || soften(cadCol(st.vertex.color, C.feature)); ctx.lineWidth = 1;
    ctx.arc(X, Y, Math.min(Math.max(st.vertex_r * V.s, 1.6), 6), 0, 6.3); ctx.stroke(); ctx.restore(); return true;
  }
  if (t === "height") {           // AS4_Height: triangle on its tip and a short base line
    const k = Math.max(V.s * st.scale, 10 / 0.036);
    ctx.strokeStyle = M || cadCol(st.height.color, C.fg);
    ctx.moveTo(X - .016 * k, Y - .036 * k); ctx.lineTo(X + .016 * k, Y - .036 * k); ctx.lineTo(X, Y); ctx.closePath();
    ctx.moveTo(X - .009 * k, Y); ctx.lineTo(X + .009 * k, Y); ctx.stroke(); return true;
  }
  if (t === "nail") {             // AS4_SectionNail seen from above: the grey X
    const k = Math.max(V.s * st.scale, 5 / 0.12);
    ctx.strokeStyle = M || cadCol(st.section.color, C.section);
    ctx.moveTo(X - .12 * k, Y - .12 * k); ctx.lineTo(X + .12 * k, Y + .12 * k); ctx.moveTo(X - .12 * k, Y + .12 * k); ctx.lineTo(X + .12 * k, Y - .12 * k); ctx.stroke(); return true;
  }
  const key = SYMKEY[t]; if (!key) return false;
  const d = st.sym[key], k = Math.max(V.s * st.scale, 6.5 / 0.1), r = .1 * k;
  ctx.strokeStyle = M || cadCol(d.color, C.fg);
  const n = {Triangle: 3, Square: 4, Hexagon: 6}[d.shape];
  if (n) { for (let i = 0; i <= n; i++) { const a = 2 * Math.PI * i / n; i ? ctx.lineTo(X + r * Math.cos(a), Y - r * Math.sin(a)) : ctx.moveTo(X + r, Y); } }
  else ctx.arc(X, Y, r, 0, 6.3);
  ctx.stroke(); ctx.beginPath();
  const cc = M || cadCol(d.cross, C.fg); ctx.strokeStyle = cc; ctx.fillStyle = cc;
  if (d.marker === "X") { const q = .06 * k; ctx.moveTo(X - q, Y - q); ctx.lineTo(X + q, Y + q); ctx.moveTo(X - q, Y + q); ctx.lineTo(X + q, Y - q); ctx.stroke(); }
  else if (d.marker === "Dot") { const q = Math.max(.02 * k, 1.5); ctx.fillRect(X - q, Y - q, 2 * q, 2 * q); }
  else if (d.marker === "Circle") { ctx.arc(X, Y, .03 * k, 0, 6.3); ctx.stroke(); }
  else { const q = .14 * k; ctx.moveTo(X - q, Y); ctx.lineTo(X + q, Y); ctx.moveTo(X, Y - q); ctx.lineTo(X, Y + q); ctx.stroke(); }
  return true;
}
function cadLabel(it, muted) {
  const st = S.style, C = colors(), tk = st.text[TEXTKEY[it.t]] || {}, col = muted ? C.muted : cadCol(tk.color, C.fg);
  const size = Math.min(Math.max((tk.size || .08) * V.s, 10.5), 42), X = sx(it.x), Y = sy(it.y);
  if (it.t === "height") {        // centred above the triangle
    const k = Math.max(V.s * st.scale, 10 / 0.036);
    label(it.lab, X, Y - Math.max(.05 * V.s * st.scale, .036 * k + 3) - size / 2, col, size, 0, "center");
  } else {
    const o = Math.max(.15 * st.scale * V.s, 8);
    label(it.lab, X + o, Y - o, col, size, 0, "left");
  }
}
let LBOX = [];
function label(t, x, y, color, size, rot, align, nohalo, must) {     // must: drawn even where other names are
  const C = colors();
  if (!nohalo) {
    const w = t.length * size * 0.62, x0 = align === "center" ? x - w / 2 : x, b = [x0 - 2, y - size / 2 - 2, x0 + w + 2, y + size / 2 + 2];
    if (!must) for (const o of LBOX) if (!(b[2] < o[0] || b[0] > o[2] || b[3] < o[1] || b[1] > o[3])) return;
    LBOX.push(b);
  }
  ctx.save(); ctx.translate(x, y); if (rot) ctx.rotate(-rot * Math.PI / 180);
  ctx.font = "600 " + size + "px " + getComputedStyle(document.body).fontFamily;
  ctx.textAlign = align || "left"; ctx.textBaseline = nohalo ? "alphabetic" : "middle";
  if (!nohalo) { ctx.lineWidth = 3; ctx.strokeStyle = C.halo; ctx.strokeText(t, 0, 0); }
  ctx.fillStyle = color; ctx.fillText(t, 0, 0); ctx.restore();
}
// a point entered or moved by hand: the vertex circle, in yellow
const MANUAL_COL = "#e0b000";
function manualMark(X, Y) {
  const st = S && S.style, r = Math.min(Math.max(((st && st.vertex_r) || .02) * V.s, 2.2), 5.5);
  ctx.save(); ctx.strokeStyle = MANUAL_COL; ctx.lineWidth = 1.4; ctx.beginPath(); ctx.arc(X, Y, r, 0, 6.3); ctx.stroke(); ctx.restore();
}
function drawPlan(items, muted) {
  const C = colors(), vb = viewBox(30), hl = !muted && HL.size > 0, base = muted ? .55 : 1;
  const dim = (it) => hl && !HL.has(it.L);
  const show = (it) => muted || visible(it);
  const hot = (it) => !muted && ((HOV && HOV.it === it) || (sel && sel.line === it) || GSEL.has(it));
  // polygons and lines
  for (const it of items) {
    if (it.k !== "line" || !show(it)) continue;
    if (!it.b) { let x0 = Infinity, y0 = Infinity, x1 = -Infinity, y1 = -Infinity; for (const q of it.p) { x0 = Math.min(x0, q[0]); x1 = Math.max(x1, q[0]); y0 = Math.min(y0, q[1]); y1 = Math.max(y1, q[1]); } it.b = [x0, y0, x1, y1]; }
    if (!inter(it.b, vb)) continue;
    const ls = lineStyle(it.s), col = muted ? C.muted : geomColor(it), a = dim(it) ? .16 : base;
    ctx.beginPath(); ctx.moveTo(sx(it.p[0][0]), sy(it.p[0][1]));
    for (let i = 1; i < it.p.length; i++) ctx.lineTo(sx(it.p[i][0]), sy(it.p[i][1]));
    if (it.closed) ctx.closePath();
    if (it.closed) { ctx.globalAlpha = a * (muted ? .09 : hot(it) ? .24 : .13); ctx.fillStyle = hot(it) ? C.hl : col; ctx.fill(); }
    if (hot(it) || (hl && HL.has(it.L))) { ctx.globalAlpha = hot(it) ? .55 : .4; ctx.strokeStyle = C.hl; ctx.lineWidth = ls.w + (hot(it) ? 7 : 5); ctx.lineJoin = "round"; ctx.stroke(); }
    ctx.globalAlpha = a; ctx.setLineDash(ls.dash);
    ctx.strokeStyle = col; ctx.lineWidth = hot(it) ? ls.w + 1.2 : ls.w; ctx.stroke(); ctx.setLineDash([]);
  }
  for (const it of items) {
    if (it.k !== "hole" || !show(it)) continue;
    if (!inter([it.x - it.r, it.y - it.r, it.x + it.r, it.y + it.r], vb)) continue;
    ctx.beginPath(); ctx.arc(sx(it.x), sy(it.y), Math.max(it.r * V.s, 2), 0, 6.3);
    const hs = lineStyle(it.s);
    if (hot(it) || (hl && HL.has(it.L))) { ctx.globalAlpha = .5; ctx.strokeStyle = C.hl; ctx.lineWidth = 6; ctx.stroke(); }
    ctx.globalAlpha = dim(it) ? .16 : base; ctx.strokeStyle = muted ? C.muted : geomColor(it); ctx.lineWidth = Math.min(hs.w, 1.8); ctx.stroke();
  }
  // points
  for (const it of items) {
    if (it.k !== "pt" || it.x < vb[0] || it.x > vb[2] || it.y < vb[1] || it.y > vb[3] || !show(it)) continue;
    if (it.t === "vertex" && !UI.vertices) continue;
    if (!symShown(it.t)) continue;
    ctx.globalAlpha = dim(it) ? .16 : base;
    if (hl && HL.has(it.L) && it.t !== "vertex") { ctx.strokeStyle = C.hl; ctx.globalAlpha = .75; ctx.lineWidth = 2; ctx.beginPath(); ctx.arc(sx(it.x), sy(it.y), 9, 0, 6.3); ctx.stroke(); ctx.globalAlpha = 1; }
    sym(it.t, sx(it.x), sy(it.y), muted);
    if (!muted && MANUAL.has(it.row)) manualMark(sx(it.x), sy(it.y));
  }
  if (!muted) for (const it of IDX.pts) {      // points entered by hand stay marked even when vertices are hidden
    if (it.t !== "vertex" || !MANUAL.has(it.row) || (UI.vertices && vertexAlpha()) || !visible(it) || it.x < vb[0] || it.x > vb[2] || it.y < vb[1] || it.y > vb[3]) continue;
    ctx.globalAlpha = dim(it) ? .16 : 1; manualMark(sx(it.x), sy(it.y));
  }
  ctx.globalAlpha = 1;
  // labels: feature numbers first (as AS4CAD), then geom_IDs, then point labels where there is room
  if (!muted && UI.flabels !== false) {
    for (const L of LYR.values()) {
      const f = L.flabel; if (!f || HIDDEN.has(L.name) || (hl && !HL.has(L.name)) || f.x < vb[0] || f.x > vb[2] || f.y < vb[1] || f.y > vb[3]) continue;
      const size = Math.min(Math.max(.08 * V.s, 12.5), 30);   // TEXTHEIGHT 0.08 m
      label(f.t, sx(f.x) + 5, sy(f.y) - size / 2 - 3, C.fg, size, 0, "left");
    }
  }
  const showG = UI.glabels, showPts = UI.labels && V.s > 25;
  if (showG) for (const it of items) {
    if (it.k !== "line" || !show(it) || dim(it) || !inter(it.b, vb)) continue;
    const w = (it.b[2] - it.b[0]) * V.s, h = (it.b[3] - it.b[1]) * V.s;
    if (Math.max(w, h) < 40 && V.s < 40) continue;
    let cx = 0, cy = 0; for (const q of it.p) { cx += q[0]; cy += q[1]; } cx /= it.p.length; cy /= it.p.length;
    if (!it.closed) { const m = it.p[Math.floor(it.p.length / 2)]; cx = m[0]; cy = m[1]; }
    label(it.g, sx(cx), sy(cy), muted ? C.muted : lineStyle(it.s).c, 11.5, 0, "center");
  }
  if (showPts) for (const it of items) {
    if (it.k !== "pt" || it.t === "vertex" || it.t === "other" || !show(it) || dim(it) || !symShown(it.t) || it.x < vb[0] || it.x > vb[2] || it.y < vb[1] || it.y > vb[3]) continue;
    if (cadOn()) cadLabel(it, muted);
    else label(it.lab, sx(it.x) + 7, sy(it.y) - 6, muted ? C.muted : C.fg, 10.5, 0, "left");
  }
}
// point symbols per type: drawn while the view is at most w metres wide (0 = always), at f times their size
const SYMZ_DEF = {height: {w: 40, f: 1}, marker: {w: 40, f: 1}, find: {w: 150, f: 1}, sample: {w: 150, f: 1}, nail: {w: 150, f: 1}, fixed: {w: 0, f: 1}, station: {w: 0, f: 1}, other: {w: 150, f: 1}};
const SYMZ_NAMES = {height: "Heights", marker: "3D markers", find: "Finds", sample: "Samples", nail: "Section nails", fixed: "Fixed points", station: "Stations", other: "Other points"};
function symZ(t) { const d = SYMZ_DEF[t] || {w: 0, f: 1}, o = ((S && S.settings.sym_zoom) || {})[t] || {}; return {w: o.w != null && o.w !== "" ? +o.w : d.w, f: o.f ? +o.f : d.f}; }
// pxm: pixels per metre where the symbol stands (2D: the plan scale; 3D: by its distance)
function symShown(t, pxm) { if (t === "vertex") return true; const z = symZ(t); return !z.w || W / (pxm || V.s) <= z.w; }
function sym(t, X, Y, muted) {
  const f = t === "vertex" ? 1 : symZ(t).f;
  if (f !== 1) { ctx.save(); ctx.translate(X, Y); ctx.scale(f, f); ctx.translate(-X, -Y); symDraw(t, X, Y, muted); ctx.restore(); return; }
  symDraw(t, X, Y, muted);
}
function symDraw(t, X, Y, muted) {
  if (cadOn() && cadSym(t, X, Y, muted)) return;
  const C = colors(), c = muted ? C.muted : ({height: C.fg, find: C.find, sample: C.sample, fixed: C.fg, marker: C.section, nail: C.section, station: C.trench, other: C.other, vertex: C.feature})[t] || C.fg;
  ctx.fillStyle = c; ctx.strokeStyle = c; ctx.lineWidth = 1.5; ctx.beginPath();
  switch (t) {
    case "vertex": { const a = vertexAlpha(); if (!a) return; ctx.save(); ctx.globalAlpha *= a; ctx.arc(X, Y, Math.min(Math.max(.012 * V.s, 1.3), 2.4), 0, 6.3); ctx.fill(); ctx.restore(); return; }
    case "height": ctx.moveTo(X - 4, Y); ctx.lineTo(X + 4, Y); ctx.moveTo(X, Y - 4); ctx.lineTo(X, Y + 4); ctx.stroke(); return;
    case "find": ctx.moveTo(X, Y - 5.5); ctx.lineTo(X + 5.5, Y); ctx.lineTo(X, Y + 5.5); ctx.lineTo(X - 5.5, Y); ctx.closePath(); ctx.fill(); return;
    case "sample": ctx.rect(X - 4.5, Y - 4.5, 9, 9); ctx.fill(); return;
    case "fixed": ctx.moveTo(X, Y - 6); ctx.lineTo(X + 5.5, Y + 4); ctx.lineTo(X - 5.5, Y + 4); ctx.closePath(); ctx.stroke(); ctx.beginPath(); ctx.arc(X, Y, 1.5, 0, 6.3); ctx.fill(); return;
    case "marker": ctx.arc(X, Y, 5, 0, 6.3); ctx.stroke(); ctx.beginPath(); ctx.arc(X, Y, 1.6, 0, 6.3); ctx.fill(); return;
    case "nail": ctx.moveTo(X - 4.5, Y - 4.5); ctx.lineTo(X + 4.5, Y + 4.5); ctx.moveTo(X + 4.5, Y - 4.5); ctx.lineTo(X - 4.5, Y + 4.5); ctx.stroke(); return;
    case "station": ctx.moveTo(X, Y - 8); ctx.lineTo(X + 7, Y + 5); ctx.lineTo(X - 7, Y + 5); ctx.closePath(); ctx.lineWidth = 2; ctx.stroke(); ctx.beginPath(); ctx.arc(X, Y, 1.8, 0, 6.3); ctx.fill(); return;
    default: ctx.moveTo(X - 3.5, Y - 3.5); ctx.lineTo(X + 3.5, Y + 3.5); ctx.moveTo(X + 3.5, Y - 3.5); ctx.lineTo(X - 3.5, Y + 3.5); ctx.stroke();
  }
}
function drawMarks() {
  const C = colors();
  const last = PLAN.rows.length ? lastPoint() : null;
  if (last) {
    const X = sx(last.x), Y = sy(last.y), age = Date.now() - lastAt;
    if (age < 4000) { const r = 8 + (age % 1300) / 1300 * 22; ctx.globalAlpha = 1 - (age % 1300) / 1300; ctx.strokeStyle = C.accent; ctx.lineWidth = 2.5; ctx.beginPath(); ctx.arc(X, Y, r, 0, 6.3); ctx.stroke(); ctx.globalAlpha = 1; }
    ctx.strokeStyle = C.accent; ctx.lineWidth = 2; ctx.beginPath(); ctx.arc(X, Y, 7, 0, 6.3); ctx.stroke();
  }
  if (sel && sel.row != null) { const it = rowPoint(sel.row); if (it) { ctx.strokeStyle = C.fg; ctx.lineWidth = 2; ctx.setLineDash([3, 3]); ctx.beginPath(); ctx.arc(sx(it.x), sy(it.y), 10, 0, 6.3); ctx.stroke(); ctx.setLineDash([]); } }
  if (hover) { ctx.strokeStyle = C.accent; ctx.lineWidth = 2; ctx.strokeRect(sx(hover[0]) - 5, sy(hover[1]) - 5, 10, 10); }
  if (HOVROW != null) { const q = rowPoint(HOVROW); if (q) { ctx.strokeStyle = C.hl; ctx.lineWidth = 2.5; ctx.beginPath(); ctx.arc(sx(q.x), sy(q.y), 12, 0, 6.3); ctx.stroke(); ctx.globalAlpha = .2; ctx.fillStyle = C.hl; ctx.fill(); ctx.globalAlpha = 1; } }
  if (pick) { ctx.fillStyle = C.accent; ctx.beginPath(); ctx.arc(sx(pick.x), sy(pick.y), 4, 0, 6.3); ctx.fill(); }
}
function rowPoint(i) { const r = PLAN.rows[i]; return r ? {x: +r[1], y: +r[2], z: +r[3]} : null; }
function lastPoint() { return rowPoint(PLAN.rows.length - 1); }
function updateScale() {
  const target = 90 / V.s, p = Math.pow(10, Math.floor(Math.log10(target)));
  const len = [1, 2, 5].map(m => m * p).reverse().find(v => v <= target) || p;
  $("scaleBar").style.width = (len * V.s) + "px";
  $("scaleTxt").textContent = len >= 1000 ? len / 1000 + " km" : len >= 1 ? len + " m" : len * 100 + " cm";
}

/* ======================= map tiles and WMS ======================= */
const SRC = {
  osm: {url: "https://tile.openstreetmap.org/{z}/{x}/{y}.png", max: 19, attr: '© <a href="https://www.openstreetmap.org/copyright" target="_blank">OpenStreetMap</a> contributors'},
  otm: {url: "https://tile.opentopomap.org/{z}/{x}/{y}.png", max: 17, attr: "© OpenStreetMap contributors, SRTM · © OpenTopoMap (CC-BY-SA)"},
  basemap: {url: "https://mapsneu.wien.gv.at/basemap/geolandbasemap/normal/google3857/{z}/{y}/{x}.png", max: 19, attr: "Grundkarte: basemap.at (CC BY 4.0)"},
  bmortho: {url: "https://mapsneu.wien.gv.at/basemap/bmaporthofoto30cm/normal/google3857/{z}/{y}/{x}.jpeg", max: 19, attr: "Orthofoto: basemap.at (CC BY 4.0)"},
};
const SRC_NAMES = {osm: "OpenStreetMap", otm: "OpenTopoMap", basemap: "basemap.at (Austria)", bmortho: "basemap.at orthophoto (Austria)"};
// the map in use: a built-in one or a tile service added by hand ("c0", "c1" …)
function mapSource() {
  const s = S.settings, m = /^c(\d+)$/.exec(s.map_src || ""), own = m && (s.tile_sources || [])[+m[1]];
  return own ? {url: own.url, max: 21, attr: own.name} : SRC[s.map_src] || SRC.osm;
}
function renderMapSrc() {
  const s = S.settings, own = s.tile_sources || [], sel = $("mapSrc"), m = /^c(\d+)$/.exec(s.map_src || "");
  sel.innerHTML = Object.entries(SRC_NAMES).map(([v, n]) => '<option value="' + v + '">' + esc(n) + "</option>").join("") +
    own.map((t, i) => '<option value="c' + i + '">' + esc(t.name) + "</option>").join("") +
    '<option value="add">Add a tile service…</option>' + (m && own[+m[1]] ? '<option value="del">Remove “' + esc(own[+m[1]].name) + '” from the list</option>' : "");
  sel.value = SRC_NAMES[s.map_src] || (m && own[+m[1]]) ? s.map_src : "osm";
}
$("mapSrc").addEventListener("change", () => {
  const v = $("mapSrc").value, s = S.settings;
  if (v === "add") { $("tileAdd").classList.remove("hidden"); $("tileName").focus(); renderMapSrc(); return; }
  if (v === "del") {
    const i = +/^c(\d+)$/.exec(s.map_src)[1], list = (s.tile_sources || []).slice(); list.splice(i, 1);
    saveSetting("tile_sources", list); saveSetting("map_src", "osm"); renderMapSrc(); return;
  }
  saveSetting("map_src", v); renderMapSrc();
});
$("tileCancel").onclick = () => $("tileAdd").classList.add("hidden");
$("tileOk").onclick = () => {
  const name = $("tileName").value.trim() || "Own tile service", url = $("tileUrl").value.trim();
  if (!/^https?:\/\//.test(url) || !/\{z\}/.test(url) || !/\{x\}/.test(url) || !/\{y\}/.test(url)) { toast("An address with http(s):// and {z}, {x}, {y}", true); return; }
  const list = (S.settings.tile_sources || []).concat([{name, url}]);
  saveSetting("tile_sources", list); saveSetting("map_src", "c" + (list.length - 1));
  $("tileAdd").classList.add("hidden"); $("tileName").value = $("tileUrl").value = ""; renderMapSrc();
};
const TILES = new Map();
function renderMapHint() {
  const s = S.settings;
  $("mapHint").innerHTML = CRS ? "" : 'A map needs the coordinate system of the survey. <button class="mini link" id="mapCrs">Choose it…</button>';
  if (!CRS) $("mapCrs").onclick = () => { openGroup("crs"); $("crsInput").focus(); };
  const src = mapSource();
  const wms = LAYERS.filter(L => L.kind === "wms" && L.on).map(L => "WMS: " + esc((L.url || "").replace(/^https?:\/\//, "").split("/")[0]));
  $("attr").innerHTML = [s.map_on && CRS ? esc(src.attr) : ""].concat(CRS ? wms : []).filter(Boolean).join(" · ");
}
function toWGS() { return TF.w || (TF.w = Proj.transformer(CRS, Proj.WGS)); }
function fromWGS() { return TF.f || (TF.f = Proj.transformer(Proj.WGS, CRS)); }
function drawMap() {
  const s = S.settings;
  ctx.globalAlpha = +s.map_opacity || .85;
  try { drawTiles(); } catch (e) {}
  ctx.globalAlpha = 1;
}
function drawTiles() {
  const src = mapSource();
  if (!src.url || !/\{z\}/.test(src.url)) return;
  const T = toWGS(), F = fromWGS();
  const cs = [[0, 0], [W, 0], [0, H], [W, H], [W / 2, H / 2]].map(p => T(wx(p[0]), wy(p[1])));
  const lat = cs[4][1];
  let lon0 = Math.min(...cs.map(c => c[0])), lon1 = Math.max(...cs.map(c => c[0])), la0 = Math.min(...cs.map(c => c[1])), la1 = Math.max(...cs.map(c => c[1]));
  const z = Math.max(0, Math.min(src.max, Math.round(Math.log2(156543.034 * Math.cos(lat * Math.PI / 180) * V.s))));
  const n = 2 ** z;
  const tx = (lon) => Math.floor((lon + 180) / 360 * n), ty = (la) => Math.floor((1 - Math.asinh(Math.tan(la * Math.PI / 180)) / Math.PI) / 2 * n);
  const x0 = tx(lon0), x1 = tx(lon1), y0 = ty(la1), y1 = ty(la0);
  if ((x1 - x0 + 1) * (y1 - y0 + 1) > 140) return;
  for (let x = x0; x <= x1; x++) for (let y = y0; y <= y1; y++) {
    if (y < 0 || y >= n) continue;
    const xx = ((x % n) + n) % n, key = src.url + "|" + z + "/" + xx + "/" + y;
    let t = TILES.get(key);
    if (!t) {
      t = {img: new Image(), ok: false}; t.img.crossOrigin = "anonymous";
      t.img.onload = () => { t.ok = true; draw(); }; t.img.onerror = () => { t.bad = true; };
      t.img.src = src.url.replace("{z}", z).replace("{x}", xx).replace("{y}", y).replace("{s}", "a");
      TILES.set(key, t); if (TILES.size > 600) TILES.delete(TILES.keys().next().value);
    }
    if (!t.ok) continue;
    drawTileWarped(t.img, x, y, n, F, (x1 - x0 + 1) * (y1 - y0 + 1));
  }
  ctx.setTransform(DPR, 0, 0, DPR, 0, 0);
}
// a web-map tile in the survey's system: one affine piece when it is small, else a grid of
// triangles (zoomed far out the survey projection bends the tiles; one piece left gaps)
function drawTileWarped(img, x, y, n, F, count) {
  const lonOf = (u) => u / n * 360 - 180, latOf = (v) => Math.atan(Math.sinh(Math.PI * (1 - 2 * v / n))) * 180 / Math.PI;
  const P = (u, v) => { const q = F(lonOf(x + u), latOf(y + v)); return [sx(q[0]), sy(q[1])]; };
  const c00 = P(0, 0), c10 = P(1, 0), c01 = P(0, 1), c11 = P(1, 1), m = P(.5, .5);
  if (![c00, c10, c01, c11, m].every(q => isFinite(q[0]) && isFinite(q[1]))) return;
  const err = Math.hypot(c10[0] + c01[0] - c00[0] - c11[0], c10[1] + c01[1] - c00[1] - c11[1]) + Math.hypot((c00[0] + c11[0]) / 2 - m[0], (c00[1] + c11[1]) / 2 - m[1]);
  if (err < 0.8) {
    ctx.setTransform(DPR * (c10[0] - c00[0]) / 256, DPR * (c10[1] - c00[1]) / 256, DPR * (c01[0] - c00[0]) / 256, DPR * (c01[1] - c00[1]) / 256, DPR * c00[0], DPR * c00[1]);
    ctx.drawImage(img, 0, 0, 256.6, 256.6); return;
  }
  const k = Math.min(err < 6 ? 2 : err < 40 ? 4 : 8, count > 60 ? 4 : 8), G = [];
  for (let j = 0; j <= k; j++) { G.push([]); for (let i = 0; i <= k; i++) G[j].push(P(i / k, j / k)); }
  const st = 256 / k;
  for (let j = 0; j < k; j++) for (let i = 0; i < k; i++) {
    const a = G[j][i], b = G[j][i + 1], c = G[j + 1][i], d = G[j + 1][i + 1];
    tri(img, a, b, c, [i * st, j * st], [(i + 1) * st, j * st], [i * st, (j + 1) * st]);
    tri(img, b, d, c, [(i + 1) * st, j * st], [(i + 1) * st, (j + 1) * st], [i * st, (j + 1) * st]);
  }
  ctx.setTransform(DPR, 0, 0, DPR, 0, 0);
}
function tri(img, d0, d1, d2, s0, s1, s2) {     // image triangle s0 s1 s2 onto the screen triangle d0 d1 d2
  const den = (s1[0] - s0[0]) * (s2[1] - s0[1]) - (s2[0] - s0[0]) * (s1[1] - s0[1]); if (!den) return;
  const a = ((d1[0] - d0[0]) * (s2[1] - s0[1]) - (d2[0] - d0[0]) * (s1[1] - s0[1])) / den, b = ((d1[1] - d0[1]) * (s2[1] - s0[1]) - (d2[1] - d0[1]) * (s1[1] - s0[1])) / den;
  const c = ((d2[0] - d0[0]) * (s1[0] - s0[0]) - (d1[0] - d0[0]) * (s2[0] - s0[0])) / den, d = ((d2[1] - d0[1]) * (s1[0] - s0[0]) - (d1[1] - d0[1]) * (s2[0] - s0[0])) / den;
  const e = d0[0] - a * s0[0] - c * s0[1], f = d0[1] - b * s0[0] - d * s0[1];
  // clip slightly larger than the triangle, so that no hairline seams show
  const cx = (d0[0] + d1[0] + d2[0]) / 3, cy = (d0[1] + d1[1] + d2[1]) / 3, g = (q) => { const dx = q[0] - cx, dy = q[1] - cy, l = Math.hypot(dx, dy) || 1; return [q[0] + dx / l * .7, q[1] + dy / l * .7]; };
  const e0 = g(d0), e1 = g(d1), e2 = g(d2);
  ctx.save(); ctx.setTransform(DPR, 0, 0, DPR, 0, 0);
  ctx.beginPath(); ctx.moveTo(e0[0], e0[1]); ctx.lineTo(e1[0], e1[1]); ctx.lineTo(e2[0], e2[1]); ctx.closePath(); ctx.clip();
  ctx.setTransform(DPR * a, DPR * b, DPR * c, DPR * d, DPR * e, DPR * f);
  ctx.drawImage(img, 0, 0); ctx.restore();
}
// WMS layers of the data list: one image for the view, asked for in the survey's system
const WMS = {};
function drawWmsLayer(L) {
  const crs = S.settings.crs; if (!L.url || !crs) return;
  const st = WMS[L.id] || (WMS[L.id] = {img: null, key: "", t: null});
  const vb = viewBox(), w = Math.round(W), h = Math.round(H);
  const key = [L.url, L.wms_layers, crs, vb.map(v => v.toFixed(2)).join(","), w, h].join("|");
  if (st.img && st.img.ok) { const b = st.img.bb; ctx.globalAlpha = .9; ctx.drawImage(st.img.img, sx(b[0]), sy(b[3]), (b[2] - b[0]) * V.s, (b[3] - b[1]) * V.s); ctx.globalAlpha = 1; }
  if (key !== st.key) {
    st.key = key; clearTimeout(st.t);
    st.t = setTimeout(() => {
      const u = L.url + (L.url.includes("?") ? "&" : "?") + "SERVICE=WMS&VERSION=1.1.1&REQUEST=GetMap&STYLES=&FORMAT=image/png&TRANSPARENT=TRUE" +
        "&LAYERS=" + encodeURIComponent(L.wms_layers || "") + "&SRS=" + encodeURIComponent(crs) + "&BBOX=" + vb.join(",") + "&WIDTH=" + w + "&HEIGHT=" + h;
      const im = {img: new Image(), ok: false, bb: vb};
      im.img.onload = () => { im.ok = true; st.img = im; draw(); }; im.img.onerror = () => toast(L.name + ": the WMS did not answer with an image (does it offer " + crs + "?)", true);
      im.img.src = u;
    }, 350);
  }
}


/* ======================= 3D view: heights at a glance ======================= */
const M3 = {on: false, yaw: 0.5, pitch: 0.6, dist: 60, t: [0, 0, 0], ex: 1, O: [0, 0], z0: 0, z1: 1, fov: 45 * Math.PI / 180,
  fly: false, eye: [0, 0, 0], speed: 0, w: 20,
  view: null, k: 1, area: null,       // what the plan showed; k times that is drawn (Infinity: everything): area
  c0: 0, c1: 1, own: false, zz: [0, 1]};     // heights of the first and last colour; own: chosen by hand; zz: lowest and highest
const RAMP = ["#2c7bb6", "#00a6ca", "#00ccbc", "#90eb9d", "#ffff8c", "#f9d057", "#f29e2e", "#e76818", "#d7191c"], NOZ = "#e0218a";
const RAMPS = Array.from({length: 33}, (_, i) => { const t = i / 32 * (RAMP.length - 1), k = Math.min(RAMP.length - 2, Math.floor(t)), h = (c, j) => parseInt(c.substr(j, 2), 16); return "#" + [1, 3, 5].map(j => Math.round(h(RAMP[k], j) + (t - k) * (h(RAMP[k + 1], j) - h(RAMP[k], j))).toString(16).padStart(2, "0")).join(""); });
const hasZ = (z) => z !== null && z !== undefined && z === z && z !== 0;
// height range for the colours: 2 % to 98 % of all heights, so that a single
// far-off point (a station, a control point) does not flatten everything else
function heightRange(box) {
  const zs = [], inb = (x, y) => !box || (x >= box[0] && x <= box[2] && y >= box[1] && y <= box[3]);
  for (const r of PLAN.rows) { const z = +r[3]; if (hasZ(z) && inb(+r[1], +r[2])) zs.push(z); }
  for (const L of LAYERS) {
    if (!L.on) continue; const P = PREP[L.id]; if (!P || P.problem) continue;
    if (box && P.bounds && !inter(P.bounds, box)) continue;
    if (P.plan) for (const it of P.plan) { if (it.k === "pt" && hasZ(it.z) && inb(it.x, it.y)) zs.push(it.z); }
    for (const f of P.feats) {
      if (!f.z) continue;
      if (f.t === "P") { if (hasZ(f.z) && inb(f.c[0], f.c[1])) zs.push(f.z); }
      else if (!box || inb(f.c[0][0] !== undefined ? f.c[0][0] : f.c[0], f.c[0][1] !== undefined ? f.c[0][1] : f.c[1])) for (const z of (f.t === "A" ? [].concat(...f.z.filter(Boolean)) : f.z)) if (hasZ(z)) zs.push(z);
      if (zs.length > 60000) break;
    }
  }
  if (!zs.length) return box ? heightRange(null) : [0, 1, 0, 1];
  zs.sort((a, b) => a - b);
  let lo = zs[Math.floor(zs.length * 0.02)], hi = zs[Math.min(zs.length - 1, Math.floor(zs.length * 0.98))];
  if (hi - lo < 0.05) { lo = zs[0]; hi = zs[zs.length - 1]; }
  if (hi - lo < 0.01) hi = lo + 0.01;
  return [lo, hi, Math.max(zs[0], lo - 3 * (hi - lo)), Math.min(zs[zs.length - 1], hi + 3 * (hi - lo))];
}
// the 3D view starts on what the plan shows (two excavations 40 km apart: only the one in view);
// b: an area to show instead (whole survey)
// bounds of the survey points and visible layer points inside box v (null: nothing there)
function contentIn(v) {
  let x0 = Infinity, y0 = Infinity, x1 = -Infinity, y1 = -Infinity;
  const add = (x, y) => { if (x >= v[0] && x <= v[2] && y >= v[1] && y <= v[3]) { if (x < x0) x0 = x; if (x > x1) x1 = x; if (y < y0) y0 = y; if (y > y1) y1 = y; } };
  for (const r of PLAN.rows) add(+r[1], +r[2]);
  for (const L of LAYERS) {
    if (!L.on) continue; const P = PREP[L.id]; if (!P || P.problem || (P.bounds && !inter(P.bounds, v))) continue;
    let n = 0;
    const walk = (c) => { if (n > 200000) return; if (typeof c[0] === "number") { n++; add(c[0], c[1]); } else for (const q of c) walk(q); };
    for (const f of P.feats || []) walk(f.c);
    if (P.plan) for (const it of P.plan) if (it.k === "pt") add(it.x, it.y);
  }
  return x0 <= x1 ? [x0, y0, x1, y1] : null;
}
function reset3d(b) {
  const pad = b && 0.1 * Math.max(b[2] - b[0], b[3] - b[1], 2);
  M3.view = b ? [b[0] - pad, b[1] - pad, b[2] + pad, b[3] + pad] : viewBox();
  if (!b) {
    // what is drawn inside the 2D view, with a margin - the 2D centre stays the 3D centre
    const v = viewBox(), cb = contentIn(v);
    if (cb) {
      const pad = Math.max(2, 0.15 * Math.max(cb[2] - cb[0], cb[3] - cb[1]));
      const cx = (v[0] + v[2]) / 2, cy = (v[1] + v[3]) / 2;
      // around the view centre, wide enough for the content (never wider than the view)
      const hx = Math.min((v[2] - v[0]) / 2, Math.max(cx - cb[0], cb[2] - cx) + pad), hy = Math.min((v[3] - v[1]) / 2, Math.max(cy - cb[1], cb[3] - cy) + pad);
      b = [cx - hx, cy - hy, cx + hx, cy + hy];
    } else b = v;
  }
  const [lo, hi, z0, z1] = heightRange(b);
  M3.z0 = lo; M3.zz = [z0, z1, lo, hi];
  if (!M3.own || M3.c1 < z0 || M3.c0 > z1) { M3.own = false; M3.c0 = lo; M3.c1 = hi; }
  M3.O = [(b[0] + b[2]) / 2, (b[1] + b[3]) / 2];
  const w = Math.max(b[2] - b[0], b[3] - b[1], 2);
  M3.t = [0, 0, (hi - lo) * M3.ex / 2];
  M3.dist = Math.max(w, (hi - lo) * M3.ex) / (2 * Math.tan(M3.fov / 2)) * 1.25;
  M3.yaw = 0.5; M3.pitch = 0.6; M3.w = w;
  if (M3.fly) flyMode(false);
  setArea(1); renderRamp();
}
// how far things are drawn: k times what the plan showed
function setArea(k) {
  const v = M3.view, cx = (v[0] + v[2]) / 2, cy = (v[1] + v[3]) / 2, hx = (v[2] - v[0]) / 2, hy = (v[3] - v[1]) / 2;
  M3.k = k; M3.area = k === Infinity ? null : [cx - hx * k, cy - hy * k, cx + hx * k, cy + hy * k]; renderArea();
}
const in3 = (x, y) => !M3.area || (x >= M3.area[0] && x <= M3.area[2] && y >= M3.area[1] && y <= M3.area[3]);
function show3(x, y) {     // a point just measured or chosen is always drawn: the area grows as far as it takes
  if (!M3.on || in3(x, y)) return;
  const v = M3.view; setArea(1.05 * Math.max(Math.abs(2 * x - v[0] - v[2]) / (v[2] - v[0]), Math.abs(2 * y - v[1] - v[3]) / (v[3] - v[1])));
}
function areaMax() {     // times the view until everything is in
  const b = unionBounds([PLAN.bounds].concat(LAYERS.filter(l => l.on).map(l => PREP[l.id] && PREP[l.id].bounds))), v = M3.view; if (!b) return 4;
  const f = i => Math.max(Math.abs(2 * b[i] - v[i] - v[i + 2]), Math.abs(2 * b[i + 2] - v[i] - v[i + 2])) / (v[i + 2] - v[i]);
  return Math.max(4, f(0), f(1));
}
function renderArea() {     // slider: 0.25 to all in equal factors, 100 = everything
  if (!M3.on) return;
  const w = Math.max(M3.view[2] - M3.view[0], M3.view[3] - M3.view[1]) * M3.k; $("arRange").value = M3.k === Infinity ? 100 : Math.min(99, 99 * Math.log(M3.k * 4) / Math.log(areaMax() * 4));
  $("arTxt").textContent = M3.k === Infinity ? "all" : w >= 1000 ? (w / 1000).toFixed(w < 10000 ? 1 : 0) + " km" : w.toFixed(w < 10 ? 1 : 0) + " m";
}
function renderRamp() {
  const z = UI.col3 !== "plan", [a, b] = rampEnds(), p = v => Math.max(0, Math.min(100, (v - a) / (b - a) * 100)), l = p(M3.c0), h = p(M3.c1);
  $("col3Seg").querySelectorAll("button").forEach(q => q.classList.toggle("on", (q.dataset.v === "z") === z)); $("rampBox").classList.toggle("hidden", !z);
  $("rampIn").style.left = l + "%"; $("rampIn").style.width = Math.max(h - l, 1) + "%"; $("rhLo").style.left = l + "%"; $("rhHi").style.left = h + "%";
  for (const [id, v] of [["zLo", M3.c0], ["zHi", M3.c1]]) if (document.activeElement !== $(id)) $(id).value = v.toFixed(2);
  $("zAuto").classList.toggle("ghost", !M3.own);
}
const rampEnds = () => [Math.min(M3.zz[0], M3.c0), Math.max(M3.zz[1], M3.c1)];
function setRamp(lo, hi) { M3.own = true; M3.c0 = lo; M3.c1 = hi; renderRamp(); draw(); }
function camera() {
  if (M3.fly) {    // flying: the camera stands at eye and looks along yaw/pitch
    const cp = Math.cos(M3.pitch), f = [-cp * Math.sin(M3.yaw), cp * Math.cos(M3.yaw), -Math.sin(M3.pitch)];
    let r = [f[1], -f[0], 0]; const rl = Math.hypot(...r) || 1; r = r.map(v => v / rl);
    const u = [r[1] * f[2] - r[2] * f[1], r[2] * f[0] - r[0] * f[2], r[0] * f[1] - r[1] * f[0]];
    return {eye: M3.eye, f, r, u, foc: (H / 2) / Math.tan(M3.fov / 2)};
  }
  const cp = Math.cos(M3.pitch), eye = [M3.t[0] + M3.dist * cp * Math.sin(M3.yaw), M3.t[1] - M3.dist * cp * Math.cos(M3.yaw), M3.t[2] + M3.dist * Math.sin(M3.pitch)];
  let f = [M3.t[0] - eye[0], M3.t[1] - eye[1], M3.t[2] - eye[2]]; const fl = Math.hypot(...f); f = f.map(v => v / fl);
  let r = [f[1], -f[0], 0]; const rl = Math.hypot(...r) || 1; r = r.map(v => v / rl);
  const u = [r[1] * f[2] - r[2] * f[1], r[2] * f[0] - r[0] * f[2], r[0] * f[1] - r[1] * f[0]];
  return {eye, f, r, u, foc: (H / 2) / Math.tan(M3.fov / 2)};
}
let CAM = null;
// survey coordinates -> screen; z === null: no height (drawn on the floor)
function p3(x, y, z) {
  const c = CAM, X = x - M3.O[0], Y = y - M3.O[1], Z = (hasZ(z) ? z - M3.z0 : 0) * M3.ex;
  const vx = X - c.eye[0], vy = Y - c.eye[1], vz = Z - c.eye[2];
  const d = vx * c.f[0] + vy * c.f[1] + vz * c.f[2];
  if (d < 0.05) return null;
  return [W / 2 + c.foc * (vx * c.r[0] + vy * c.r[1] + vz * c.r[2]) / d, H / 2 - c.foc * (vx * c.u[0] + vy * c.u[1] + vz * c.u[2]) / d, d];
}
const zOut = (z) => M3.own && (z < M3.c0 - 5e-4 || z > M3.c1 + 5e-4);     // outside a range chosen by hand: grey
const zCol = (z) => RAMPS[Math.max(0, Math.min(32, Math.round((z - M3.c0) / (M3.c1 - M3.c0) * 32)))];
function render3d() {
  const C = colors();
  CAM = camera();
  const plan = UI.col3 === "plan", A = M3.area, O = M3.O, e = CAM.eye, f = CAM.f, rr = CAM.r, u = CAM.u, foc = CAM.foc, NEAR = .05, grey = C.muted, far = document.documentElement.dataset.theme === "dark" ? "#6b747f" : "#a7adb6";     // far: heights beyond the colours
  // paths by colour, in parts (one very long path is slow to stroke)
  let paths = new Map(), dots = new Map();
  const line = (col, x1, y1, x2, y2) => {
    if ((x1 < -9 && x2 < -9) || (y1 < -9 && y2 < -9) || (x1 > W + 9 && x2 > W + 9) || (y1 > H + 9 && y2 > H + 9)) return;
    let q = paths.get(col); if (!q) paths.set(col, q = {l: [new Path2D()], n: 0, x: NaN, y: NaN});
    if (q.n > 4000) { q.l.push(new Path2D()); q.n = 0; q.x = NaN; }
    const p = q.l[q.l.length - 1]; if (q.x !== x1 || q.y !== y1) p.moveTo(x1, y1); p.lineTo(x2, y2); q.x = x2; q.y = y2; q.n++;
  };
  // a line of n corners, at(i) -> [x, y, z]; col: null = by height. Only what is in the area and in front of the camera; corners that fall on the same pixel are left out
  const poly = (n, closed, at, col) => {
    let a = null, ax = 0, ay = 0, ad = 0, au = 0, av = 0;
    for (let i = 0, m = n + (closed ? 1 : 0); i < m; i++) {
      const b = at(i % n), z = hasZ(b[2]), X = b[0] - O[0] - e[0], Y = b[1] - O[1] - e[1], Z = (z ? b[2] - M3.z0 : 0) * M3.ex - e[2];
      const bd = X * f[0] + Y * f[1] + Z * f[2], bu = X * rr[0] + Y * rr[1] + Z * rr[2], bv = X * u[0] + Y * u[1] + Z * u[2]; let bx = 0, by = 0;
      if (bd >= NEAR) { bx = W / 2 + foc * bu / bd; by = H / 2 - foc * bv / bd; }
      if (a) {
        if (ad >= NEAR && bd >= NEAR && i < m - 1 && Math.abs(bx - ax) < .7 && Math.abs(by - ay) < .7) continue;
        if ((ad >= NEAR || bd >= NEAR) && (!A || !(Math.max(a[0], b[0]) < A[0] || Math.min(a[0], b[0]) > A[2] || Math.max(a[1], b[1]) < A[1] || Math.min(a[1], b[1]) > A[3]))) {
          let x1 = ax, y1 = ay, x2 = bx, y2 = by;
          if (ad < NEAR || bd < NEAR) {     // through the camera plane: cut there
            const t = (NEAR - ad) / (bd - ad), qx = W / 2 + foc * (au + t * (bu - au)) / NEAR, qy = H / 2 - foc * (av + t * (bv - av)) / NEAR;
            if (ad < NEAR) { x1 = qx; y1 = qy; } else { x2 = qx; y2 = qy; }
          }
          const zm = (a[2] + b[2]) / 2; line(col || (hasZ(a[2]) && z ? (zOut(zm) ? far : zCol(zm)) : NOZ), x1, y1, x2, y2);
        }
      }
      a = b; ax = bx; ay = by; ad = bd; au = bu; av = bv;
    }
  };
  const dot = (x, y, z, r, col) => { if (!in3(x, y)) return; const a = p3(x, y, z); if (!a || a[0] < -5 || a[1] < -5 || a[0] > W + 5 || a[1] > H + 5) return; col = col || (hasZ(z) ? (zOut(z) ? far : zCol(z)) : NOZ); let q = dots.get(col); if (!q) dots.set(col, q = []); q.push(a[0], a[1], r); };
  const flush = (w, alpha) => {
    ctx.lineWidth = w; ctx.lineJoin = ctx.lineCap = "round"; ctx.globalAlpha = alpha;
    for (const [c, q] of paths) { ctx.strokeStyle = c; for (const p of q.l) ctx.stroke(p); }
    for (const [c, d] of dots) { ctx.fillStyle = c; for (let i = 0; i < d.length; i += 9000) { ctx.beginPath(); for (let j = i; j < Math.min(i + 9000, d.length); j += 3) { ctx.moveTo(d[j] + d[j + 2], d[j + 1]); ctx.arc(d[j], d[j + 1], d[j + 2], 0, 6.3); } ctx.fill(); } }
    ctx.globalAlpha = 1; paths = new Map(); dots = new Map();
  };
  const near = b => !A || inter(b, A), tiny = b => {     // smaller than a pixel, however it is turned
    const X = (b[0] + b[2]) / 2 - O[0] - e[0], Y = (b[1] + b[3]) / 2 - O[1] - e[1], s = Math.hypot(b[2] - b[0], b[3] - b[1]), d = Math.hypot(X, Y) - s; return d > 0 && s * foc < .7 * d; };
  const ring = (it) => (i) => [it.x + it.r * Math.cos(i / 24 * 6.2832), it.y + it.r * Math.sin(i / 24 * 6.2832), it.z];
  // the grid on the floor: where things are drawn, its step from what the plan showed
  if (UI.grid) {
    const v = M3.view, k = Math.min(M3.k, 5), w = Math.max(v[2] - v[0], v[3] - v[1]), p = Math.pow(10, Math.floor(Math.log10(w / 8))), st = [1, 2, 5, 10].map(m => m * p).find(q => w / q <= 12) || p * 10;
    const cx = (v[0] + v[2]) / 2, cy = (v[1] + v[3]) / 2, x0 = Math.floor((cx - (cx - v[0]) * k) / st), x1 = Math.ceil((cx + (v[2] - cx) * k) / st), y0 = Math.floor((cy - (cy - v[1]) * k) / st), y1 = Math.ceil((cy + (v[3] - cy) * k) / st);
    for (let x = x0; x <= x1; x++) poly(2, false, i => [x * st, (i ? y1 : y0) * st, null], C.grid);
    for (let y = y0; y <= y1; y++) poly(2, false, i => [(i ? x1 : x0) * st, y * st, null], C.grid);
    flush(1, 1);
  }
  // background data
  for (const L of LAYERS) {
    const P = L.on && PREP[L.id]; if (!P || P.problem || (P.bounds && !near(P.bounds))) continue;
    if (P.plan) {
      for (const it of P.plan) {
        if (it.k === "line") poly(it.p.length, it.closed, i => it.p[i], plan ? grey : null);
        else if (it.k === "pt") dot(it.x, it.y, it.z, 1.5, plan ? grey : null);
      }
      continue;
    }
    const cols = L.subs.map(q => q.color === "fg" ? C.fg : readable(q.color));
    for (const g of P.feats) {
      if (!L.subs[g.s] || !L.subs[g.s].on || !near(g.b)) continue;
      const col = plan ? cols[g.s] : null;
      if (g.t === "P") dot(g.c[0], g.c[1], g.z, 2, col);
      else if ((g.t === "L" || g.t === "A") && !tiny(g.b)) (g.t === "A" ? g.c : [g.c]).forEach((c, k) => { const z = g.t === "A" ? g.z && g.z[k] : g.z; poly(c.length / 2, g.t === "A", i => [c[2 * i], c[2 * i + 1], z ? z[i] : null], col); });
    }
  }
  flush(plan ? 1.2 : 2, 1);
  // the survey: hidden layers left out, highlighted layers in colour and the rest grey
  const syms = [], dim = (it) => HL.size && !HL.has(it.L), items = PLAN.items.filter(it => visible(it) && (it.k === "line" ? near(it.b) : in3(it.x, it.y)));
  for (const D of [true, false]) {
    if (D && !HL.size) continue;
    for (const it of items) {
      if (!!dim(it) !== D) continue;
      const col = D ? grey : plan && it.k !== "pt" ? geomColor(it) : null;
      if (it.k === "line") { if (!tiny(it.b)) poly(it.p.length, it.closed, i => it.p[i], col); }
      else if (it.k === "hole") poly(24, true, ring(it), col);
      else if (it.k === "pt" && it.t === "vertex") { if (UI.vertices) dot(it.x, it.y, it.z, 1.8, col || (plan ? C.feature : null)); }
      else if (it.k === "pt") { if (D) dot(it.x, it.y, it.z, 3, col); else { const a = p3(it.x, it.y, it.z); if (a && a[0] > -60 && a[1] > -60 && a[0] < W + 60 && a[1] < H + 60) syms.push([a, it]); } }
    }
    flush(D ? 1.5 : 2, D ? .35 : 1);
  }
  // point symbols as in the plan, at their size in the view (near: larger); no height: magenta ring
  const vs = V.s;
  syms.sort((p, q) => q[0][2] - p[0][2]);
  for (const [a, it] of syms) {
    if (!symShown(it.t, CAM.foc / a[2])) continue;
    V.s = Math.min(CAM.foc / a[2], 250); sym(it.t, a[0], a[1], false);
    if (!hasZ(it.z)) { ctx.strokeStyle = NOZ; ctx.lineWidth = 1.5; ctx.beginPath(); ctx.arc(a[0], a[1], 9, 0, 6.3); ctx.stroke(); }
  }
  V.s = vs;
  if (HOV3 && HOV3.k === "geom") {
    const it = HOV3.it, pts = it.k === "hole" ? Array.from({length: 25}, (_, i) => [it.x + it.r * Math.cos(i / 24 * 6.2832), it.y + it.r * Math.sin(i / 24 * 6.2832), it.z]) : it.p.concat(it.closed ? [it.p[0]] : []);
    ctx.strokeStyle = C.hl; ctx.lineWidth = 5; ctx.globalAlpha = .7; ctx.lineJoin = "round"; ctx.beginPath(); let on = false;
    for (const q of pts) { const a = p3(q[0], q[1], q[2]); if (!a) { on = false; continue; } on ? ctx.lineTo(a[0], a[1]) : ctx.moveTo(a[0], a[1]); on = true; }
    ctx.stroke(); ctx.globalAlpha = 1;
  }
  // last measurement, selection, hover
  const lp = lastPoint();
  if (lp) { const a = p3(lp.x, lp.y, lp.z); if (a) { ctx.strokeStyle = C.fg; ctx.lineWidth = 2; ctx.beginPath(); ctx.arc(a[0], a[1], 7, 0, 6.3); ctx.stroke(); } }
  if (sel && sel.row != null) { const q = rowPoint(sel.row), a = q && p3(q.x, q.y, q.z); if (a) { ctx.strokeStyle = C.fg; ctx.setLineDash([3, 3]); ctx.lineWidth = 2; ctx.beginPath(); ctx.arc(a[0], a[1], 10, 0, 6.3); ctx.stroke(); ctx.setLineDash([]); } }
  if (hover3) { const a = p3(hover3.x, hover3.y, hover3.z); if (a) { ctx.strokeStyle = C.accent; ctx.lineWidth = 2; ctx.strokeRect(a[0] - 5, a[1] - 5, 10, 10); } }
  drawEdit();
  // north arrow
  const o = p3(M3.O[0], M3.O[1], null), n = p3(M3.O[0], M3.O[1] + 1, null);
  if (o && n) { const ang = Math.atan2(n[0] - o[0], o[1] - n[1]); ctx.save(); ctx.translate(W - 80, H - 40); ctx.rotate(ang); ctx.fillStyle = C.fg; ctx.beginPath(); ctx.moveTo(0, -14); ctx.lineTo(6, 8); ctx.lineTo(0, 4); ctx.lineTo(-6, 8); ctx.closePath(); ctx.fill(); ctx.restore(); label("N", W - 80, H - 62, C.fg, 11, 0, "center"); }
}
let hover3 = null, HOV3 = null;
// 3D: the line, polygon or posthole under the mouse (on the screen, 6 px)
function hit3(px, py) {
  let best = null, bd = 36;
  const test = (it, pts) => { let a = null; for (const q of pts) { const b = p3(q[0], q[1], q[2]); if (a && b) { const d = segD2(px, py, a, b); if (d < bd) { bd = d; best = it; } } a = b; } };
  for (const it of IDX.lines) { if (visible(it) && (!M3.area || inter(it.b, M3.area)) && (!HL.size || HL.has(it.L))) test(it, it.p.concat(it.closed ? [it.p[0]] : [])); }
  for (const it of IDX.holes) { if (visible(it) && in3(it.x, it.y) && (!HL.size || HL.has(it.L))) test(it, Array.from({length: 25}, (_, i) => [it.x + it.r * Math.cos(i / 24 * 6.2832), it.y + it.r * Math.sin(i / 24 * 6.2832), it.z])); }
  return best ? {k: "geom", it: best} : null;
}
function nearest3(px, py, tol) {
  let best = -1, bd = tol * tol; const vis = rowsVisible();
  PLAN.rows.forEach((r, i) => { if (!vis(i) || !in3(+r[1], +r[2])) return; const a = p3(+r[1], +r[2], +r[3]); if (!a) return; const d = (a[0] - px) ** 2 + (a[1] - py) ** 2; if (d < bd) { bd = d; best = i; } });
  return best;
}
function set3d(on) {
  if (on && MEAS) measOn(false); if (GRID) gridEnd();
  EDRAG = null; if (EDIT) EDIT.ghost = null;
  if (!on && M3.fly) { M3.fly = false; FLY.keys.clear(); FLY.v = [0, 0, 0]; }
  M3.on = on; UI.m3 = on;
  $("btn3d").classList.toggle("on", on); $("leg3d").classList.toggle("hidden", !on);
  $("scale").classList.toggle("hidden", on);
  closePop(); hover = null; hover3 = null;
  if (on) { reset3d(); flyHud(); } else $("cursor").textContent = "";
  $("attr").classList.toggle("hidden", on);
  draw(); saveView();
}
$("btn3d").onclick = () => set3d(!M3.on);
$("exRange").addEventListener("input", () => { const e = +$("exRange").value; M3.t[2] = M3.t[2] / M3.ex * e; M3.eye[2] = M3.eye[2] / M3.ex * e; M3.ex = e; $("exTxt").textContent = e + "×"; draw(); });
$("arRange").addEventListener("input", () => { const p = +$("arRange").value, k = p >= 100 ? Infinity : Math.exp(p / 99 * Math.log(areaMax() * 4)) / 4; setArea(Math.abs(k - 1) < .06 ? 1 : k); draw(); });
$("more3").onclick = () => { $("more3").textContent = $("leg3d").classList.toggle("open") ? "Close" : "3D view…"; };
$("arRange").addEventListener("dblclick", () => { setArea(1); draw(); });
for (const id of ["exRange", "arRange"]) $(id).addEventListener("change", () => $(id).blur());     // the keys fly again
$("col3Seg").onclick = e => { const b = e.target.closest("button"); if (b) { UI.col3 = b.dataset.v; renderRamp(); draw(); saveView(); } };
$("zAuto").onclick = () => { M3.own = false; M3.c0 = M3.zz[2]; M3.c1 = M3.zz[3]; renderRamp(); draw(); };
for (const id of ["rhLo", "rhHi"]) {     // the ends of the colours: drag, arrow keys, or type the height below
  const h = $(id), lo = id === "rhLo", put = z => { const g = .01; lo ? setRamp(Math.min(z, M3.c1 - g), M3.c1) : setRamp(M3.c0, Math.max(z, M3.c0 + g)); }; let q = null;
  h.addEventListener("pointerdown", e => { const b = $("ramp").getBoundingClientRect(); q = {b, e: rampEnds()}; h.setPointerCapture(e.pointerId); e.preventDefault(); });
  h.addEventListener("pointermove", e => { if (q) put(q.e[0] + Math.max(0, Math.min(1, (e.clientX - q.b.left) / q.b.width)) * (q.e[1] - q.e[0])); });
  for (const n of ["pointerup", "pointercancel"]) h.addEventListener(n, () => { q = null; });
  h.addEventListener("keydown", e => { const d = {ArrowLeft: -1, ArrowDown: -1, ArrowRight: 1, ArrowUp: 1}[e.key]; if (d) { e.preventDefault(); e.stopPropagation(); put((lo ? M3.c0 : M3.c1) + d * (M3.zz[1] - M3.zz[0]) / 100); } });
  const inp = $(lo ? "zLo" : "zHi"); inp.onkeydown = e => { if (e.key === "Enter") inp.blur(); };
  inp.onchange = () => { const v = parseFloat(inp.value.replace(",", ".")); if (isFinite(v) && (lo ? v < M3.c1 : v > M3.c0)) put(v); else toast("The left height has to be below the right one", true); inp.blur(); renderRamp(); };
}

/* ---- flying through the 3D view: W A S D, Q up, E down, with a little inertia ---- */
const FLY = {keys: new Set(), v: [0, 0, 0], last: 0, raf: 0, MIN: 0.05, MAX: 100};
const flyFmt = (v) => v < 1 ? v.toFixed(2) : v < 10 ? v.toFixed(1) : Math.round(v);
const hint3 = () => matchMedia("(pointer:coarse)").matches ? "Drag: turn · two fingers: zoom" : M3.fly ? "W A S D · Q E · " + flyFmt(M3.speed) + " m/s (wheel) · Esc: orbit" : "Drag: turn · Shift + drag: move · wheel: zoom";
function flyHud() {
  $("flySeg").querySelectorAll("button").forEach(b => b.classList.toggle("on", (b.dataset.v === "fly") === M3.fly));
  $("cursor").textContent = hint3();
}
function flyMode(on) {
  if (on === M3.fly) return;
  if (on) {
    const c = camera(); M3.eye = c.eye.slice(); M3.fly = true;
    if (!M3.speed) M3.speed = Math.min(Math.max(M3.w / 12, 0.5), 10);
  } else {
    // back to orbiting a point a little ahead of the camera
    const c = camera(); M3.fly = false; FLY.keys.clear(); FLY.v = [0, 0, 0];
    M3.pitch = Math.min(1.55, Math.max(0.02, M3.pitch));
    M3.t = [c.eye[0] + c.f[0] * M3.dist, c.eye[1] + c.f[1] * M3.dist, c.eye[2] + c.f[2] * M3.dist];
    const c2 = camera(); M3.t = [M3.t[0] + c.eye[0] - c2.eye[0], M3.t[1] + c.eye[1] - c2.eye[1], M3.t[2] + c.eye[2] - c2.eye[2]];
  }
  flyHud(); draw();
}
function flySpeed(f) { M3.speed = Math.min(FLY.MAX, Math.max(FLY.MIN, M3.speed * f)); flyHud(); }
function flyKick() { if (!FLY.raf) { FLY.last = 0; FLY.raf = requestAnimationFrame(flyStep); } }
function flyStep(t) {
  FLY.raf = 0;
  if (!M3.on || !M3.fly) { FLY.v = [0, 0, 0]; return; }
  const dt = FLY.last ? Math.min(0.05, (t - FLY.last) / 1000) : 1 / 60; FLY.last = t;
  const k = FLY.keys, sp = M3.speed * (k.has("shift") ? 3 : 1);
  const fx = -Math.sin(M3.yaw), fy = Math.cos(M3.yaw), rx = fy, ry = -fx;     // forward and right, level
  const ia = (k.has("w") ? 1 : 0) - (k.has("s") ? 1 : 0), ib = (k.has("d") ? 1 : 0) - (k.has("a") ? 1 : 0), ic = (k.has("q") ? 1 : 0) - (k.has("e") ? 1 : 0);
  const n = Math.hypot(ia, ib) || 1, go = ia || ib || ic;
  const tv = [(fx * ia + rx * ib) / n * sp, (fy * ia + ry * ib) / n * sp, ic * sp];
  const a = 1 - Math.exp(-dt / (go ? 0.25 : 0.35));       // speeding up ~0.75 s, coming to rest ~1 s
  for (let i = 0; i < 3; i++) { FLY.v[i] += (tv[i] - FLY.v[i]) * a; M3.eye[i] += FLY.v[i] * dt; }
  draw();
  if (go || Math.hypot(...FLY.v) > M3.speed * 0.002) FLY.raf = requestAnimationFrame(flyStep);
  else FLY.v = [0, 0, 0];
}
$("flySeg").addEventListener("click", e => { const b = e.target.closest("button"); if (b) flyMode(b.dataset.v === "fly"); });
document.addEventListener("keyup", e => { const k = e.key.toLowerCase(); FLY.keys.delete(k === "shift" ? "shift" : k); });
window.addEventListener("blur", () => FLY.keys.clear());
cv.addEventListener("mousedown", e => { if (e.button === 1) e.preventDefault(); });   // no auto-scroll on the pressed wheel
let marked = "";      // the text marked before the click: some systems mark the word under a right click
document.addEventListener("pointerdown", () => { marked = String(getSelection()); }, true);
document.addEventListener("contextmenu", e => { if (!marked && !e.target.closest("input, textarea")) e.preventDefault(); });     // the browser's menu only for copying and pasting

/* ======================= view: pan, zoom, pick ======================= */
function fit(b) {
  if (!b) return;
  if (M3.on) { reset3d(b); draw(); return; }
  const w = Math.max(b[2] - b[0], 1), h = Math.max(b[3] - b[1], 1);
  V.cx = (b[0] + b[2]) / 2; V.cy = (b[1] + b[3]) / 2; V.s = Math.min((W - 80) / w, (H - 80) / h, Math.max(w, h) < 8 ? 40 : 400);
  if (!isFinite(V.s) || V.s <= 0) V.s = 20;
  saveView(); draw();
}
function zoomAt(f, px, py) {
  if (M3.on && M3.fly) { flySpeed(f); return; }
  if (M3.on) { M3.dist = Math.min(Math.max(M3.dist / f, 0.5), 1e6); draw(); return; }
  const x = wx(px), y = wy(py);
  V.s = Math.min(Math.max(V.s * f, 1e-4), 5000);
  V.cx = x - (px - W / 2) / V.s; V.cy = y + (py - H / 2) / V.s; saveView(); draw();
}
$("zIn").onclick = () => zoomAt(1.6, W / 2, H / 2);
$("zOut").onclick = () => zoomAt(1 / 1.6, W / 2, H / 2);
$("zFit").onclick = () => fit(PLAN.bounds || unionBounds(Object.values(PREP).map(p => p.bounds)));
const zoomAll = () => fit(unionBounds([PLAN.bounds].concat(LAYERS.filter(l => l.on).map(l => PREP[l.id] && PREP[l.id].bounds))));
$("undoBtn").onclick = async () => { try { const j = await api("/api/undo", {}); toast(j.msg); } catch (e) { toast(e.message, true); } };
let viewT = null;
function saveView() { clearTimeout(viewT); viewT = setTimeout(() => api("/api/view", {view: V, ui: UI}).catch(() => {}), 600); }
cv.addEventListener("wheel", e => {
  e.preventDefault(); const r = cv.getBoundingClientRect();
  if (M3.on && M3.fly) { flySpeed(Math.exp(-Math.sign(e.deltaY) * Math.min(Math.abs(e.deltaY) * (e.deltaMode ? 0.05 : 0.0018), 0.4))); return; }
  zoomAt(Math.exp(-e.deltaY * (e.deltaMode ? 0.05 : 0.0015)), e.clientX - r.left, e.clientY - r.top);
}, {passive: false});
const ptrs = new Map(); let drag = null, moved = false, pinch = null;
cv.addEventListener("pointerdown", e => {
  cv.setPointerCapture(e.pointerId); ptrs.set(e.pointerId, [e.clientX, e.clientY]); if (ptrs.size === 1) moved = false;
  if (e.button === 1) e.preventDefault();
  if (GRID && e.button === 0 && ptrs.size === 1 && !e.shiftKey) {
    const r = cv.getBoundingClientRect(); if (gridDown(e.clientX - r.left, e.clientY - r.top, e.pointerType === "mouse" ? 14 : 26)) { drag = null; return; }
  }
  if (ptrs.size === 2 && GRID) GRID.drag = null;
  if (EDIT && STN.pick < 0 && e.button === 0 && ptrs.size === 1 && !e.shiftKey && !popEl) {
    const r = cv.getBoundingClientRect(), px = e.clientX - r.left, py = e.clientY - r.top, m = e.pointerType === "mouse", i = editPick(px, py, m ? 9 : 20), g = i < 0 && editGhost(px, py, m ? 9 : 18), q = i >= 0 ? PLAN.rows[i] : g && ["", g.x, g.y, g.z || 0];
    if (q) { EDRAG = {row: i, ghost: g || null, x0: +q[1], y0: +q[2], z0: +q[3], sx: px, sy: py, on: false, cur: null}; drag = null; hideTip(); return; }
  }
  if (ptrs.size === 2 && EDRAG) { EDRAG = null; draw(); }
  if (ptrs.size === 1) drag = {x: e.clientX, y: e.clientY, cx: V.cx, cy: V.cy, yaw: M3.yaw, pitch: M3.pitch, t: M3.t.slice(), pan: e.button === 2 || e.shiftKey};
  if (ptrs.size === 2) { const [a, b] = [...ptrs.values()]; pinch = {d: Math.hypot(a[0] - b[0], a[1] - b[1]), s: V.s, dist: M3.dist}; drag = null; }
});
cv.addEventListener("pointermove", e => {
  const r = cv.getBoundingClientRect(), px = e.clientX - r.left, py = e.clientY - r.top;
  if (ptrs.has(e.pointerId)) ptrs.set(e.pointerId, [e.clientX, e.clientY]);
  if (GRID && GRID.drag && ptrs.has(e.pointerId)) { gridMove(px, py, e.altKey); return; }
  if (EDRAG && ptrs.has(e.pointerId)) {
    if (!EDRAG.on && Math.abs(px - EDRAG.sx) + Math.abs(py - EDRAG.sy) > (e.pointerType === "mouse" ? 4 : 14)) { if (!PLAN.can_add) return; EDRAG.on = true; cv.classList.add("dragging"); closePop(); }
    if (EDRAG.on) editDragMove(px, py, e.altKey);
    return;
  }
  if (pinch && ptrs.size === 2 && M3.on && M3.fly) return;
  if (pinch && ptrs.size === 2 && M3.on) {
    const [a, b] = [...ptrs.values()], d = Math.hypot(a[0] - b[0], a[1] - b[1]);
    M3.dist = Math.max(0.5, pinch.dist * pinch.d / d); moved = true; draw(); return;
  }
  if (pinch && ptrs.size === 2) {
    const [a, b] = [...ptrs.values()], d = Math.hypot(a[0] - b[0], a[1] - b[1]);
    zoomAt(pinch.s * d / pinch.d / V.s, (a[0] + b[0]) / 2 - r.left, (a[1] + b[1]) / 2 - r.top); moved = true; return;
  }
  if (drag) {
    const dx = e.clientX - drag.x, dy = e.clientY - drag.y;
    if (!moved && Math.hypot(dx, dy) <= (e.pointerType === "mouse" ? 4 : 14) + (STN.pick >= 0 ? 6 : 0)) return;
    moved = true; cv.classList.add("dragging");
    if (M3.on && M3.fly) {    // look around: right = turn right, up = look up
      M3.yaw = drag.yaw - dx * 0.004; M3.pitch = Math.min(1.5, Math.max(-1.5, drag.pitch + dy * 0.004)); draw(); return;
    }
    if (M3.on) {
      if (drag.pan) {
        const c = camera(), k = M3.dist * 2 * Math.tan(M3.fov / 2) / H;
        M3.t = [drag.t[0] - (c.r[0] * dx - c.u[0] * dy) * k, drag.t[1] - (c.r[1] * dx - c.u[1] * dy) * k, drag.t[2] - (c.r[2] * dx - c.u[2] * dy) * k];
      } else {
        M3.yaw = drag.yaw - dx * 0.008; M3.pitch = Math.min(1.55, Math.max(0.02, drag.pitch + dy * 0.006));
      }
      draw(); return;
    }
    V.cx = drag.cx - dx / V.s; V.cy = drag.cy + dy / V.s; draw(); return;
  }
  if (STN.pick >= 0) {      // the point that a click would take
    if (M3.on) CAM = camera();
    const g = editSnap(px, py, -1, PICK_R), a = STN.ghost; STN.ghost = g && g.snap === "point" ? g : null;
    if ((a && a.x) !== (STN.ghost && STN.ghost.x) || (a && a.y) !== (STN.ghost && STN.ghost.y)) draw();
    return;
  }
  if (EDIT && !popEl) {
    const g = editGhost(px, py), h = EDIT.ghost; EDIT.ghost = g; if (g ? !h || g.x !== h.x || g.y !== h.y : h) draw();
    if (g) { $("tip").classList.add("hidden"); $("cursor").textContent = "Click: a new point in " + g.it.g + (g.z == null ? "" : "  ·  Z " + g.z.toFixed(3)); return; }
  }
  if (M3.on) {
    CAM = camera(); const i = nearest3(px, py, 9), q = i >= 0 ? rowPoint(i) : null;
    $("cursor").textContent = i >= 0 ? PLAN.rows[i][0] + "  ·  Z " + PLAN.rows[i][3] : hint3();
    let ch = (q && (!hover3 || hover3.i !== i)) || (!q && hover3); hover3 = q ? Object.assign(q, {i}) : null;
    if (e.pointerType === "mouse" && UI.tips !== false) {
      const h = i >= 0 ? {k: "pt", it: {L: rowLayer(i)}, row: i} : hit3(px, py);
      if ((h && h.it) !== (HOV3 && HOV3.it) || (h && h.row) !== (HOV3 && HOV3.row)) ch = true;
      HOV3 = h; showTip(h, px, py);
    }
    if (ch) draw();
    return;
  }
  $("cursor").textContent = "E " + fmt(wx(px), 2) + "   N " + fmt(wy(py), 2);
  if (GRID) { cv.style.cursor = {turn: "grab", move: "move"}[gridHit(px, py, 14)] || ""; return; }
  if (MEAS) { MEAS.cur = measSnap(px, py); if (!MEAS.done) renderMeas(); draw(); return; }
  if (e.pointerType === "mouse" && UI.tips !== false) {
    const t = hitPlan(px, py, true), changed = (t && t.it) !== (HOV && HOV.it);
    HOV = t; showTip(t, px, py); if (changed) draw();
    cv.style.cursor = t ? "pointer" : "";
  }
  const h = HOV ? null : snapBg(px, py, 9); const changed = (h && (!hover || h[0] !== hover[0] || h[1] !== hover[1])) || (!h && hover);
  hover = h; if (changed) draw();
});
cv.addEventListener("pointerup", e => {
  const hadPtr = ptrs.has(e.pointerId);
  ptrs.delete(e.pointerId); cv.classList.remove("dragging");
  if (GRID && hadPtr && e.button === 0 && (GRID.drag || drag && !moved)) {
    const r = cv.getBoundingClientRect(), d = GRID.drag; GRID.drag = GRID.snap = null; drag = null;
    if (d && d.on) draw(); else gridClick(e.clientX - r.left, e.clientY - r.top);
    return;
  }
  if (EDRAG && hadPtr) {
    if (EDRAG.on) { editDragDone(); drag = null; return; }
    const g = EDRAG; EDRAG = null; drag = null; if (g.ghost) insertVertex(g.ghost); else selectRow(g.row, false, "z"); return;
  }
  if (ptrs.size < 2) pinch = null;
  if (drag && !moved && STN.pick >= 0) {
    const r = cv.getBoundingClientRect(); drag = null; if (M3.on) CAM = camera();
    if (e.button === 0) stPickAt(e.clientX - r.left, e.clientY - r.top, e.pointerType === "mouse" ? PICK_R : 30); return;
  }
  if (drag && !moved && MEAS && !M3.on && e.button === 0) {
    const r = cv.getBoundingClientRect(), c = measSnap(e.clientX - r.left, e.clientY - r.top);
    if (MEAS.done) MEAS = {pts: [], cur: c, done: false};
    const a = MEAS.pts[0]; drag = null;
    if (MEAS.limit && MEAS.pts.length > 2 && Math.hypot(sx(a.x) - sx(c.x), sy(a.y) - sy(c.y)) < 10) { measEnd(); return; }     // on the first corner again: closed
    MEAS.pts.push(c); renderMeas(); draw(); return;
  }
  if (drag && !moved) {
    const r = cv.getBoundingClientRect(), px = e.clientX - r.left, py = e.clientY - r.top;
    if (popStays()) { drag = null; return; }
    const m = e.pointerType === "mouse", i = EDIT ? editPick(px, py, m ? 9 : 20) : -1, g = EDIT && i < 0 && !e.button && editGhost(px, py, m ? 9 : 18);     // a pop-up was open: the next point at once
    if (i >= 0) selectRow(i, false, "z"); else if (g) { closePop(); insertVertex(g); } else clickAt(px, py);
  }
  if (drag && moved) saveView();
  drag = null;
});
cv.addEventListener("pointercancel", e => { ptrs.delete(e.pointerId); drag = pinch = null; cv.classList.remove("dragging"); });
cv.addEventListener("pointerleave", () => { hideTip(); HOV3 = null; if (hover) { hover = null; draw(); } });
cv.addEventListener("pointerdown", () => $("tip").classList.add("hidden"));

function snapBg(px, py, tol) {
  const x = wx(px), y = wy(py), t = tol / V.s, vb = [x - t, y - t, x + t, y + t];
  let best = null, bd = t * t;
  for (const L of LAYERS) {
    if (!L.on) continue; const P = PREP[L.id]; if (!P || P.problem) continue;
    for (const f of P.feats) {
      if (!L.subs[f.s] || !L.subs[f.s].on || !inter(f.b, vb)) continue;
      const A = f.t === "A";
      (A ? f.c : [f.c]).forEach((c, k) => { for (let i = 0; i < c.length; i += 2) { const d = (c[i] - x) ** 2 + (c[i + 1] - y) ** 2; if (d < bd) { const z = f.t === "P" ? f.z : ((A ? (f.z || [])[k] : f.z) || [])[i / 2]; bd = d; best = [c[i], c[i + 1], L.name + (L.subs.length > 1 ? " · " + L.subs[f.s].name : ""), hasZ(z) ? z : null]; } } });
    }
    if (P.plan) for (const it of P.plan) { const pts = it.k === "line" ? it.p : [[it.x, it.y]]; for (const q of pts) { const d = (q[0] - x) ** 2 + (q[1] - y) ** 2; if (d < bd) { bd = d; best = [q[0], q[1], L.name, hasZ(it.k === "line" ? q[2] : it.z) ? (it.k === "line" ? q[2] : it.z) : null]; } } }
  }
  return best;
}
function clickAt(px, py) {
  closePop(); hideTip();
  if (M3.on) {
    CAM = camera(); const i = nearest3(px, py, 10), h = i < 0 && hit3(px, py);
    if (i >= 0) selectRow(i, false); else if (h) selectGeom(h.it, false, px, py); else { sel = null; draw(); }
    return;
  }
  const g = hitPlan(px, py, false);
  if (g && g.k === "pt") { selectRow(g.row, false); return; }
  const at = L => (L || []).find(f => Math.hypot(sx(f.E) - px, sy(f.N) - py) < 9), fx = at(S.settings.fixed), sk = fx ? null : at(S.settings.stake);
  if (fx || sk) { const f = fx || sk; pick = {x: f.E, y: f.N}; (fx ? showFixPop : showStakePop)(f, px, py); draw(); return; }
  if (g) { selectGeom(g.it, false, px, py); return; }
  const h = snapBg(px, py, 10);
  if (h) { pick = {x: h[0], y: h[1]}; showPickPop(h, px, py); draw(); return; }
  const inside = hitPlan(px, py, true);
  if (inside) { selectGeom(inside.it, false, px, py); return; }
  sel = null; pick = null; draw(); highlightRow(); renderLayerPanel();
}
// a measured point counts as visible when one of its symbols is on a visible layer (or it has none)
let ROWVIS = null;
function rowsVisible() {     // -> a test for rows
  if (!HIDDEN.size && !HL.size) return () => true;
  const h = [...HIDDEN].join("|") + "#" + [...HL].join("|");
  if (!ROWVIS || ROWVIS.v !== PLAN.v || ROWVIS.h !== h) {
    const ok = new Uint8Array(PLAN.rows.length), has = new Uint8Array(PLAN.rows.length);
    for (const it of PLAN.items) {
      const rows = it.k === "line" ? it.rows : [it.row], on = visible(it) && (!HL.size || HL.has(it.L)) && !(it.k === "pt" && it.t === "vertex" && !UI.vertices && it.L === "as4_vertices");
      for (const r of rows) { has[r] = 1; if (on) ok[r] = 1; }
    }
    ROWVIS = {v: PLAN.v, h, ok, has};
  }
  return i => !ROWVIS.has[i] || !!ROWVIS.ok[i];
}
function segD2(x, y, a, b) {
  const dx = b[0] - a[0], dy = b[1] - a[1], l = dx * dx + dy * dy;
  let t = l ? ((x - a[0]) * dx + (y - a[1]) * dy) / l : 0; t = Math.max(0, Math.min(1, t));
  return (a[0] + t * dx - x) ** 2 + (a[1] + t * dy - y) ** 2;
}
function inPoly(x, y, p) {
  let c = false;
  for (let i = 0, j = p.length - 1; i < p.length; j = i++) { const a = p[i], b = p[j]; if ((a[1] > y) !== (b[1] > y) && x < (b[0] - a[0]) * (y - a[1]) / (b[1] - a[1]) + a[0]) c = !c; }
  return c;
}
// what is under the mouse: a measured point, the edge of a line or polygon, a posthole, the inside of a polygon
function hitPlan(px, py, interior) {
  const x = wx(px), y = wy(py);
  let best = null, bd = (8 / V.s) ** 2;
  for (const it of IDX.pts) {
    if (!visible(it) || (it.t === "vertex" && (!UI.vertices || !vertexAlpha())) || (HL.size && !HL.has(it.L))) continue;
    const d = (it.x - x) ** 2 + (it.y - y) ** 2; if (d < bd) { bd = d; best = it; }
  }
  if (best) return {k: "pt", it: best, row: best.row};
  let line = null, ld = (6 / V.s) ** 2;
  const vb = [x - 6 / V.s, y - 6 / V.s, x + 6 / V.s, y + 6 / V.s];
  for (const it of IDX.lines) {
    if (!visible(it) || (HL.size && !HL.has(it.L)) || !inter(it.b, vb)) continue;
    for (let i = 1; i < it.p.length + (it.closed ? 1 : 0); i++) { const d = segD2(x, y, it.p[i - 1], it.p[i % it.p.length]); if (d < ld) { ld = d; line = it; } }
  }
  if (line) return {k: "geom", it: line};
  for (const it of IDX.holes) { if (visible(it) && (!HL.size || HL.has(it.L)) && Math.hypot(it.x - x, it.y - y) <= it.r + 6 / V.s) return {k: "geom", it}; }
  if (!interior) return null;
  let poly = null;
  for (const it of IDX.lines) {
    if (!it.closed || !visible(it) || (HL.size && !HL.has(it.L)) || x < it.b[0] || x > it.b[2] || y < it.b[1] || y > it.b[3]) continue;
    if (inPoly(x, y, it.p) && (!poly || it.area < poly.area)) poly = it;
  }
  return poly ? {k: "geom", it: poly} : null;
}
let HOV = null, HOVROW = null;
const m2 = (v) => v >= 100 ? v.toFixed(1) : v.toFixed(2);
function featRange(f) { const e = PLAN.elev && PLAN.elev[f]; return e ? [e[0], e[1]] : null; }
function geomFacts(it) {
  const rows = it.k === "line" ? it.rows : [it.row], r0 = PLAN.rows[rows[0]], d = r0 ? parseId(r0[0]) : null, fr = d ? featRange(d.f) : null, z = it.k === "hole" ? hasZ(it.z) && [it.z, it.z] : it.zr, kv = [];
  if (it.k === "hole") kv.push(["Diameter", Math.round(it.r * 200) + " cm"]);
  else { kv.push(["Points", String(it.p.length)], [it.closed ? "Perimeter" : "Length", m2(it.len) + " m"]); if (it.area) kv.push(["Area", m2(it.area) + " m²"]); }
  kv.push(["Max H", z ? z[1].toFixed(3) : "–"]); if (it.k !== "hole") kv.push(["Min H", z ? z[0].toFixed(3) : "–"]);
  if (fr && z && (Math.abs(fr[0] - z[1]) > .0005 || Math.abs(fr[1] - z[0]) > .0005)) kv.push(["Feature " + d.n + ", H", fr[1].toFixed(3) + " – " + fr[0].toFixed(3)]);
  kv.push(["No.", (rows[0] + 1) + (rows.length > 1 ? " – " + (rows[rows.length - 1] + 1) : "")]);
  return {kind: GKIND(it), kv, code: r0 ? normCode(r0[4]) : "", db: d ? dbFacts(d.n) : []};
}
const kvHtml = (kv) => '<div class="kv">' + kv.map(([k, v]) => "<span>" + esc(k) + "</span><b>" + esc(v) + "</b>").join("") + "</div>";
function tipHtml(h) {
  if (h.k === "geom") { const f = geomFacts(h.it); return '<h5>' + esc(h.it.g) + '<span class="chip">' + esc(f.kind) + "</span></h5>" + kvHtml([["Layer", h.it.L || "-"], ["Code", f.code]].concat(f.kv)) + (f.db.length ? '<div class="tip-db">' + kvHtml(f.db.slice(0, 8)) + "</div>" : ""); }
  const r = PLAN.rows[h.row], inf = PLAN.info[h.row] || {}, d = inf.id;
  return '<h5>' + esc(r[0]) + '<span class="chip k-' + esc(inf.kind) + '">' + esc(d ? d.shape_name : KIND[inf.kind] || inf.kind) + "</span></h5>" +
    kvHtml([["Layer", h.it.L || "-"], ["Z", r[3]], ["Code", r[4]]].concat(inf.geom ? [["Line / polygon", inf.geom]] : []).concat(MANUAL.has(h.row) ? [["Entered", "by hand"]] : []).concat([["No.", String(h.row + 1)]])) +
    (d && dbFacts(+d.feature).length ? '<div class="tip-db">' + kvHtml(dbFacts(+d.feature, 6)) + "</div>" : "");
}
function showTip(h, px, py) {
  const tip = $("tip");
  if (!h || popEl || MEAS || UI.tips === false) { tip.classList.add("hidden"); return; }
  tip.innerHTML = tipHtml(h); tip.classList.remove("hidden");
  const w = tip.offsetWidth, hh = tip.offsetHeight;
  tip.style.left = (px + 18 + w > W - 8 ? px - w - 14 : px + 18) + "px";
  tip.style.top = Math.min(Math.max(8, py + 16), H - hh - 8) + "px";
}
function hideTip() { $("tip").classList.add("hidden"); if (HOV) { HOV = null; draw(); } }
function selectGeom(it, zoom, px, py) {     // px, py: where it was clicked, else beside it
  closePop(); sel = {line: it}; pick = null;
  if (zoom) { const b = it.k === "hole" ? [it.x - it.r, it.y - it.r, it.x + it.r, it.y + it.r] : it.b; const pad = Math.max(b[2] - b[0], b[3] - b[1]) * .6 + 1; fit([b[0] - pad, b[1] - pad, b[2] + pad, b[3] + pad]); }
  if (px == null) [px, py] = it.k === "hole" ? [sx(it.x), sy(it.y)] : [sx((it.b[0] + it.b[2]) / 2), sy(it.b[3])];
  showLinePop(it, px, py); showLayerInPanel(it.L); renderLayerPanel(); highlightRow(true); draw();
}

/* ======================= editing: vertices by hand, whole lines and polygons ======================= */
let EDIT = null;     // {ghost: {it, pos, x, y}}
function editOn(on) {
  if (on && !PLAN.can_add && !(PLAN.rows || []).length) { toast("Open a survey file first", true); return; }
  if (on && MEAS) measOn(false); if (GRID) gridEnd(); if (on) freePlan();
  EDIT = on ? {ghost: null} : null; EDRAG = null;
  $("editBtn").classList.toggle("on", !!EDIT); cv.classList.toggle("editing", !!EDIT); renderRows();
  closePop(); hideTip(); draw();
  if (on) toast((PLAN.can_add ? "Edit: drag a point to move it, click it to change its values. A click on a line puts a new point there." : "Edit: click a point or a line to change ID and code. In this file format coordinates cannot be changed.") +
                 (HL.size ? " Only the selected layers." : "") + " Alt: no snapping. Esc ends.");
}
$("editBtn").onclick = () => editOn(!EDIT);
const project = () => M3.on ? (CAM = camera(), q => p3(q[0], q[1], q[2])) : q => [sx(q[0]), sy(q[1])];     // survey coordinates -> screen, in the plan and in 3D
// the place on a line or polygon edge where a new point would go (not on a point: that one is moved or changed)
function editGhost(px, py, r = 9) {
  if (!PLAN.can_add || editPick(px, py) >= 0) return null;
  const pr = project(), x = wx(px), y = wy(py), t9 = (r + 1) / V.s; let best = null, bd = r * r;
  for (const it of IDX.lines) {
    if (!visible(it) || (HL.size && !HL.has(it.L)) || (!M3.on && (x < it.b[0] - t9 || x > it.b[2] + t9 || y < it.b[1] - t9 || y > it.b[3] + t9))) continue;
    const n = it.p.length;
    for (let i = 0; i < n - (it.closed ? 0 : 1); i++) {
      const a = it.p[i], b = it.p[(i + 1) % n], A = pr(a), B = pr(b); if (!A || !B) continue;
      const dx = B[0] - A[0], dy = B[1] - A[1], l = dx * dx + dy * dy; let u = l ? ((px - A[0]) * dx + (py - A[1]) * dy) / l : 0; u = Math.max(0, Math.min(1, u));
      const d = (A[0] + u * dx - px) ** 2 + (A[1] + u * dy - py) ** 2; if (d >= bd) continue;
      let t = M3.on ? u * A[2] / ((1 - u) * B[2] + u * A[2]) : u; t = Math.max(.03, Math.min(.97, t)); bd = d;     // 3D: the middle on the screen is not the middle of the line
      best = {it, pos: i + 1, x: a[0] + t * (b[0] - a[0]), y: a[1] + t * (b[1] - a[1]), z: hasZ(a[2]) && hasZ(b[2]) ? a[2] + t * (b[2] - a[2]) : null, a, b};
    }
  }
  return best;
}
function drawEdit() {
  const pr = project(), g = EDIT && EDIT.ghost; if (EDRAG) { dragPreview(pr); return; }
  const A = g && pr(g.a), B = g && pr(g.b), G = g && pr([g.x, g.y, g.z]); if (!A || !B || !G) return;
  const C = colors(), [X, Y] = G;
  ctx.strokeStyle = C.hl; ctx.lineWidth = 4; ctx.globalAlpha = .5; ctx.beginPath(); ctx.moveTo(A[0], A[1]); ctx.lineTo(B[0], B[1]); ctx.stroke(); ctx.globalAlpha = 1;
  ctx.fillStyle = C.bg; ctx.strokeStyle = C.hl; ctx.lineWidth = 2; ctx.beginPath(); ctx.arc(X, Y, 6, 0, 6.3); ctx.fill(); ctx.stroke();
  ctx.beginPath(); ctx.moveTo(X - 3, Y); ctx.lineTo(X + 3, Y); ctx.moveTo(X, Y - 3); ctx.lineTo(X, Y + 3); ctx.stroke();
}
/* --- moving points by drag & drop (2D and 3D); snapping to points and lines of every layer --- */
let EDRAG = null;   // {row (-1: a new point, drawn out of the line: ghost), x0, y0, z0, sx, sy, on, cur: {x, y, z, snap, lab}}
function editPick(px, py, r = 9) {     // the survey point to move: visible, of a highlighted layer if any, not a station
  let best = -1, bd = r * r; const vis = rowsVisible(), pr = project();
  PLAN.rows.forEach((q, i) => {
    if (M3.on && !in3(+q[1], +q[2])) return; const a = pr([+q[1], +q[2], +q[3]]); if (!a) return;
    const d = (a[0] - px) ** 2 + (a[1] - py) ** 2; if (d < bd && vis(i) && !(PLAN.src && PLAN.src[i] === "station")) { bd = d; best = i; }
  });
  return best;
}
// every snap target near the mouse: points {x,y,z} first, then the nearest place on a line
function bgEach(vb, fn) {   // background data: fn(kind "p"|"s", a, b) with a, b = [x, y, z|null]
  for (const L of LAYERS) {
    if (!L.on) continue; const P = PREP[L.id]; if (!P || P.problem) continue;
    for (const f of P.feats || []) {
      if (!L.subs[f.s] || !L.subs[f.s].on || (vb && f.b && !inter(f.b, vb))) continue;
      if (f.t === "P") { fn("p", [f.c[0], f.c[1], hasZ(f.z) ? f.z : null], null, L.name); continue; }
      const rings = f.t === "A" ? f.c : [f.c], zs = f.t === "A" ? (f.z || []) : [f.z];
      rings.forEach((c, k) => {
        const z = zs[k], n = c.length / 2, closed = f.t === "A";
        const q = (i) => [c[2 * i], c[2 * i + 1], z && hasZ(z[i]) ? z[i] : null];
        for (let i = 0; i < n; i++) { fn("p", q(i), null, L.name); if (i + 1 < n || closed) fn("s", q(i), q((i + 1) % n), L.name); }
      });
    }
    if (P.plan) for (const it of P.plan) {
      if (it.k === "pt") { fn("p", [it.x, it.y, hasZ(it.z) ? it.z : null], null, L.name); continue; }
      if (it.k !== "line") continue;
      const n = it.p.length; for (let i = 0; i < n; i++) { const a = it.p[i]; fn("p", [a[0], a[1], hasZ(a[2]) ? a[2] : null], null, L.name); if (i + 1 < n || it.closed) { const b = it.p[(i + 1) % n]; fn("s", [a[0], a[1], hasZ(a[2]) ? a[2] : null], [b[0], b[1], hasZ(b[2]) ? b[2] : null], L.name); } }
    }
  }
}
const PICK_R = 16;
function editSnap(px, py, skip, radius) {     // radius: only given when a known point is picked - then own vertices count too
  const scr = M3.on ? (q) => p3(q[0], q[1], q[2]) : (q) => [sx(q[0]), sy(q[1])];
  let bp = null, bpd = radius ? radius * radius : 100, bs = null, bsd = 64;
  const x = M3.on ? null : wx(px), y = M3.on ? null : wy(py), t = Math.max(12, radius || 0) / V.s, vb = M3.on ? M3.area : [x - t, y - t, x + t, y + t];
  const tryP = (q, lab, fix) => { const a = scr(q); if (!a) return; const d = (a[0] - px) ** 2 + (a[1] - py) ** 2 - (fix ? 36 : 0); if (d < bpd) { bpd = d; bp = {x: q[0], y: q[1], z: q[2], snap: "point", lab, fix}; } };
  if (radius) for (const f of S.settings.fixed || []) tryP([f.E, f.N, f.H], f.name, true);     // the list wins over measurements of the same point
  const tryS = (qa, qb, lab) => {
    const a = scr(qa), b = scr(qb); if (!a || !b) return;
    const dx = b[0] - a[0], dy = b[1] - a[1], l = dx * dx + dy * dy; let u = l ? ((px - a[0]) * dx + (py - a[1]) * dy) / l : 0; u = Math.max(0, Math.min(1, u));
    const d = (a[0] + u * dx - px) ** 2 + (a[1] + u * dy - py) ** 2;
    if (d < bsd) { bsd = d; bs = {x: qa[0] + u * (qb[0] - qa[0]), y: qa[1] + u * (qb[1] - qa[1]), z: qa[2] != null && qb[2] != null ? qa[2] + u * (qb[2] - qa[2]) : null, snap: "line", lab}; }
  };
  for (const it of IDX.pts) { if (it.row === skip || !visible(it) || (M3.on && !in3(it.x, it.y))) continue; tryP([it.x, it.y, hasZ(it.z) ? it.z : null], PLAN.rows[it.row][0]); }
  for (const it of IDX.lines) {
    if (!visible(it)) continue;
    const n = it.p.length;
    if (radius) for (let i = 0; i < n; i++) tryP([it.p[i][0], it.p[i][1], hasZ(it.p[i][2]) ? it.p[i][2] : null], (PLAN.rows[it.rows[i]] || [])[0]);
    for (let i = 0; i < n; i++) {
      if (i + 1 >= n && !it.closed) break;
      const j = (i + 1) % n, h = EDRAG && EDRAG.ghost; if (it.rows[i] === skip || it.rows[j] === skip || h && h.it === it && h.pos === i + 1) continue;
      const a = it.p[i], b = it.p[j]; tryS([a[0], a[1], hasZ(a[2]) ? a[2] : null], [b[0], b[1], hasZ(b[2]) ? b[2] : null], it.g);
    }
  }
  bgEach(vb, (k, a, b, name) => k === "p" ? tryP(a, name) : tryS(a, b, name));
  return bp || bs;
}
function rayFloor(px, py, z) {    // 3D: where the mouse ray meets the level of height z
  const c = CAM, a = (px - W / 2) / c.foc, b = -(py - H / 2) / c.foc;
  const d = [c.f[0] + a * c.r[0] + b * c.u[0], c.f[1] + a * c.r[1] + b * c.u[1], c.f[2] + a * c.r[2] + b * c.u[2]];
  const Z = (hasZ(z) ? z - M3.z0 : 0) * M3.ex;
  if (Math.abs(d[2]) < 1e-9) return null;
  const t = (Z - c.eye[2]) / d[2]; if (t <= 0) return null;
  return [c.eye[0] + t * d[0] + M3.O[0], c.eye[1] + t * d[1] + M3.O[1]];
}
function editDragMove(px, py, alt) {
  const g = EDRAG; if (M3.on) CAM = camera();
  const sn = alt ? null : editSnap(px, py, g.row);
  if (sn) g.cur = sn;
  else if (M3.on) { const q = rayFloor(px, py, g.z0); g.cur = q ? {x: q[0], y: q[1], z: null, snap: null} : g.cur; }
  else g.cur = {x: wx(px), y: wy(py), z: null, snap: null};
  const c = g.cur, zt = c.snap ? (c.z != null ? "Z " + c.z.toFixed(3) + " from " + c.lab : c.lab + " (no height there - Z stays)") : "Z stays " + (hasZ(g.z0) ? g.z0.toFixed(3) : "-");
  $("cursor").textContent = (g.ghost ? "new point" : PLAN.rows[g.row][0]) + " → E " + fmt(c.x, 3) + "  N " + fmt(c.y, 3) + "  ·  " + zt;
  draw();
}
async function editDragDone() {
  const g = EDRAG; EDRAG = null; draw();
  if (!g || !g.cur) return;
  if (g.ghost) { insertVertex(g.ghost, g.cur); return; }
  try { const j = await api("/api/edit/move", {moves: [{row: g.row, x: g.cur.x, y: g.cur.y, z: g.cur.snap && g.cur.z != null ? g.cur.z : null}]}); toast(j.msg + " · Ctrl+Z undoes it"); }
  catch (e) { toast(e.message, true); }
}
function dragPreview(project, lineTo) {     // the lines and polygons of the point, with the point at its new place
  const g = EDRAG; if (!g || !g.on || !g.cur) return;
  const C = colors(), q = (it, i) => it.rows[i] === g.row ? [g.cur.x, g.cur.y, g.cur.z != null ? g.cur.z : g.z0] : it.p[i];
  ctx.save(); ctx.strokeStyle = C.hl; ctx.lineWidth = 2; ctx.setLineDash([5, 4]); ctx.beginPath();
  if (g.ghost) { const c = project([g.cur.x, g.cur.y, g.cur.z != null ? g.cur.z : g.z0]); for (const q of [g.ghost.a, g.ghost.b]) { const A = project(q); if (A && c) { ctx.moveTo(A[0], A[1]); ctx.lineTo(c[0], c[1]); } } }
  else for (const it of IDX.lines) {
    const k = it.rows.indexOf(g.row); if (k < 0) continue;
    const n = it.p.length;
    for (const i of [k - 1, k]) {
      const a = i < 0 ? (it.closed ? n - 1 : -1) : i, b = (a + 1) % n; if (a < 0 || (!it.closed && a + 1 >= n)) continue;
      const A = project(q(it, a)), B = project(q(it, b)); if (A && B) { ctx.moveTo(A[0], A[1]); ctx.lineTo(B[0], B[1]); }
    }
  }
  const O = project([g.x0, g.y0, g.z0]), N = project([g.cur.x, g.cur.y, g.cur.z != null ? g.cur.z : g.z0]);
  if (O && N) { ctx.moveTo(O[0], O[1]); ctx.lineTo(N[0], N[1]); }
  ctx.stroke(); ctx.setLineDash([]);
  if (N) {
    ctx.fillStyle = C.bg; ctx.lineWidth = 2; ctx.beginPath(); ctx.arc(N[0], N[1], 6, 0, 6.3); ctx.fill(); ctx.stroke();
    if (g.cur.snap === "point") { ctx.strokeRect(N[0] - 9, N[1] - 9, 18, 18); }
    else if (g.cur.snap === "line") { ctx.beginPath(); ctx.moveTo(N[0], N[1] - 11); ctx.lineTo(N[0] + 11, N[1]); ctx.lineTo(N[0], N[1] + 11); ctx.lineTo(N[0] - 11, N[1]); ctx.closePath(); ctx.stroke(); }
  }
  ctx.restore();
}
/* --- a new point in a line or polygon: a click on the line, or drawn out of it --- */
async function insertVertex(g, at) {     // at: where it was dropped (with the height of what it snapped to), else on the line
  const q = at || g; if (EDIT) EDIT.ghost = null; $("cursor").textContent = "";
  try {
    const j = await api("/api/edit/addvertex", {run: g.it.rows, pos: g.pos, x: q.x, y: q.y, z: at ? (at.snap && at.z != null ? at.z : null) : g.z});
    toast(j.msg + " · Ctrl+Z undoes it"); await loadPlan(); if (EDIT) selectRow(j.row, false, "z");
  } catch (e) { toast(e.message, true); }
}

/* ======================= measuring: distances, heights, areas ======================= */
let MEAS = null;
function measSnap(px, py) {
  const x = wx(px), y = wy(py);
  let best = null, bd = (9 / V.s) ** 2;
  PLAN.rows.forEach((r, i) => { const d = (+r[1] - x) ** 2 + (+r[2] - y) ** 2; if (d < bd) { bd = d; best = {x: +r[1], y: +r[2], z: hasZ(+r[3]) ? +r[3] : null, lab: r[0]}; } });
  if (best) return best;
  const h = snapBg(px, py, 9);
  return h ? {x: h[0], y: h[1], z: h[3], lab: h[2]} : {x, y, z: null, lab: null};
}
function measOn(on, limit) {     // limit: the corners of the limit of the excavation are drawn, else the ruler
  if (PRN) printBar(false); if (GRID) gridEnd(); if (on) freePlan();
  if (on && M3.on) set3d(false);
  if (on && EDIT) editOn(false);
  MEAS = on ? {pts: [], cur: null, done: false, limit: !!limit} : null; cv.style.cursor = "";
  $("measBtn").classList.toggle("on", !!MEAS && !limit); cv.classList.toggle("measuring", !!MEAS); $("mapbox").classList.toggle("placing", !!MEAS && !!limit);
  closePop(); hideTip(); renderMeas(); draw();
}
function measUndo() { MEAS.pts.pop(); MEAS.done = false; renderMeas(); draw(); }
function measEnd() {     // the last point is there: the ruler shows the result, the limit is set
  if (MEAS.limit) { const p = MEAS.pts.map(q => [q.x, q.y]); if (p.length < 3) { toast("The limit needs at least three corners", true); return; } measOn(false); setLimit(p); return; }
  MEAS.done = true; renderMeas(); draw();
}
function measStats() {
  const p = MEAS.pts.slice(); if (!MEAS.done && MEAS.cur && p.length) p.push(MEAS.cur);
  let d2 = 0, d3 = 0, all3 = true;
  for (let i = 1; i < p.length; i++) {
    const a = p[i - 1], b = p[i], h = Math.hypot(b.x - a.x, b.y - a.y); d2 += h;
    if (a.z != null && b.z != null) d3 += Math.hypot(h, b.z - a.z); else all3 = false;
  }
  let area = 0; if (p.length > 2) { for (let i = 0; i < p.length; i++) { const a = p[i], b = p[(i + 1) % p.length]; area += a.x * b.y - b.x * a.y; } area = Math.abs(area) / 2; }
  const dz = p.length > 1 && p[0].z != null && p[p.length - 1].z != null ? p[p.length - 1].z - p[0].z : null;
  return {p, d2, d3: all3 && p.length > 1 ? d3 : null, area, dz};
}
function toolBar(html, btns) {     // the bar at the bottom of the plan: [text, function, {a: name, primary, off, title}]
  const box = $("measBox"); box.classList.toggle("hidden", !html); box.innerHTML = html ? "<span>" + html + "</span>" : "";
  for (const [t, f, o = {}] of (btns || []).filter(Boolean)) {
    const b = document.createElement("button"); b.className = "btn" + (o.primary ? " primary" : ""); b.textContent = t; b.disabled = !!o.off; b.title = o.title || ""; b.onclick = f; if (o.a) b.dataset.a = o.a; box.appendChild(b);
  }
}
function renderMeas() {
  if (!MEAS) { toolBar(""); return; }
  const st = measStats(), n = MEAS.pts.length, undo = ["Undo point", measUndo, {a: "undo", off: !n, title: "Backspace"}];
  if (MEAS.limit) {
    toolBar(n ? "Limit: <b>" + n + "</b> corner" + (n > 1 ? "s" : "") + (n < 3 ? ", at least three" : " · double-click also ends") : "Limit: click its corners", [undo, ["Cancel", () => measOn(false), {a: "x", title: "Esc"}], ["Done", measEnd, {a: "ok", primary: true, off: n < 3, title: "Enter or double-click"}]]);
    return;
  }
  const end = ["End ruler", () => measOn(false), {a: "x", title: "Esc"}];
  if (st.p.length < 2) { toolBar(n ? "Ruler: click the next point" : "Ruler: click the first point", [end]); return; }
  const parts = ["Distance <b>" + st.d2.toFixed(3) + " m</b>" + (st.p.length > 2 ? " (" + (st.p.length - 1) + " segments)" : "")];
  if (st.d3 != null && Math.abs(st.d3 - st.d2) > .0005) parts.push("slope <b>" + st.d3.toFixed(3) + " m</b>");
  if (st.dz != null) parts.push("ΔZ <b>" + (st.dz >= 0 ? "+" : "") + st.dz.toFixed(3) + " m</b>");
  if (st.p.length > 2) parts.push("area (closed) <b>" + m2(st.area) + " m²</b>");
  toolBar(parts.join(" · "), MEAS.done ? [["New", () => measOn(true), {a: "new"}], end] : [undo, ["Finish", measEnd, {a: "ok", off: n < 2, title: "Enter or double-click"}], end]);
}
function drawMeas() {
  if (!MEAS) return;
  const C = colors(), st = measStats(), p = st.p; if (!p.length && !MEAS.cur) return;
  ctx.save();
  if (p.length > 2) { ctx.beginPath(); p.forEach((q, i) => i ? ctx.lineTo(sx(q.x), sy(q.y)) : ctx.moveTo(sx(q.x), sy(q.y))); ctx.closePath(); ctx.globalAlpha = .1; ctx.fillStyle = C.accent; ctx.fill(); ctx.globalAlpha = .5; ctx.setLineDash([2, 5]); ctx.strokeStyle = C.accent; ctx.lineWidth = 1.2; ctx.stroke(); ctx.globalAlpha = 1; }
  ctx.setLineDash([7, 4]); ctx.strokeStyle = C.accent; ctx.lineWidth = 2.2; ctx.beginPath();
  p.forEach((q, i) => i ? ctx.lineTo(sx(q.x), sy(q.y)) : ctx.moveTo(sx(q.x), sy(q.y))); ctx.stroke(); ctx.setLineDash([]);
  for (const q of p) { ctx.fillStyle = C.bg; ctx.strokeStyle = C.accent; ctx.lineWidth = 2; ctx.beginPath(); ctx.arc(sx(q.x), sy(q.y), 4, 0, 6.3); ctx.fill(); ctx.stroke(); }
  ctx.font = "650 12px " + getComputedStyle(document.body).fontFamily; ctx.textAlign = "center"; ctx.textBaseline = "middle";
  for (let i = 1; i < p.length; i++) {      // segment lengths on small tags, always on top
    const a = p[i - 1], b = p[i], d = Math.hypot(b.x - a.x, b.y - a.y); if (d * V.s < 36) continue;
    const t = d.toFixed(3) + " m", w = ctx.measureText(t).width + 12, X = (sx(a.x) + sx(b.x)) / 2, Y = (sy(a.y) + sy(b.y)) / 2;
    ctx.fillStyle = C.accent; ctx.beginPath(); if (ctx.roundRect) ctx.roundRect(X - w / 2, Y - 10, w, 20, 6); else ctx.rect(X - w / 2, Y - 10, w, 20); ctx.fill();
    ctx.fillStyle = C.bg; ctx.fillText(t, X, Y + .5);
  }
  if (!MEAS.done && MEAS.cur) { const c = MEAS.cur; ctx.strokeStyle = C.accent; ctx.lineWidth = 2; if (c.lab) ctx.strokeRect(sx(c.x) - 6, sy(c.y) - 6, 12, 12); else { ctx.beginPath(); ctx.arc(sx(c.x), sy(c.y), 3, 0, 6.3); ctx.stroke(); } }
  ctx.restore();
}
$("measBtn").onclick = () => measOn(!MEAS);
function setTips(on) { UI.tips = on; if (!on) { $("tip").classList.add("hidden"); HOV = null; HOV3 = null; } saveView(); draw(); }
/* ---- what the plan shows ---- */
const VIEWS = [["flabels", "Feature numbers"], ["glabels", "Names of lines and polygons"], ["labels", "Point labels"], ["vertices", "Vertices"], ["grid", "Grid"], ["tips", "Information on hover"], ["follow", "Follow the last measurement"]];
function viewPop() {
  if (popEl && popEl.view) { closePop(); return; }
  const q = $("viewBtn").getBoundingClientRect(), m = $("mapbox").getBoundingClientRect();
  const pop = placePop('<h5>Show</h5>' + VIEWS.map(([k, t]) => '<label class="toggle"><span>' + t + '</span><input type="checkbox" data-ui="' + k + '"' + (UI[k] === false || !UI[k] ? "" : " checked") + "></label>").join("") + '<button class="btn" data-a="all">Zoom to survey and all data</button>', q.left - m.left - 278, q.top - m.top);
  pop.view = true; pop.style.width = "256px";
  pop.onchange = e => { const k = e.target.dataset.ui, on = e.target.checked; if (k === "tips") setTips(on); else { UI[k] = on; saveView(); draw(); } };
  pop.querySelector('[data-a="all"]').onclick = zoomAll;
}
$("viewBtn").onclick = viewPop;
cv.addEventListener("dblclick", e => {
  if (!MEAS) return; e.preventDefault();
  const p = MEAS.pts; if (p.length > 1 && p[p.length - 1].x === p[p.length - 2].x && p[p.length - 1].y === p[p.length - 2].y) p.pop();
  measEnd();
});

/* ======================= popovers and editing ======================= */
let popEl = null;
function closePop() { closeMenu(); if (popEl) { popEl.remove(); popEl = null; } }
function freePlan() { if (UI.side && matchMedia("(max-width:760px)").matches) { UI.side = false; renderTools(); } }     // there the panel lies over the plan
function placePop(html, px, py) {
  closePop(); freePlan();
  const d = document.createElement("div"); d.className = "pop"; d.innerHTML = '<button class="mini x" title="Close">✕</button>' + html;
  $("mapbox").appendChild(d);
  const w = d.offsetWidth, h = d.offsetHeight;
  d.style.left = Math.min(Math.max(8, px + 14), W - w - 8) + "px"; d.style.top = Math.min(Math.max(8, py - 20), H - h - 8) + "px";
  d.querySelector(".x").onclick = () => { closePop(); sel = null; pick = null; draw(); highlightRow(); };
  popEl = d; return d;
}
const DOTS = '<button class="btn dots" data-a="more" title="More">⋯</button>';
function popDo(pop, acts) { for (const a in acts) { const b = pop.querySelector('[data-a="' + a + '"]'); if (b) b.onclick = () => acts[a](b); } }
const KIND = {point: "Point", line: "Line vertex", polygon: "Polygon vertex", posthole: "Posthole", station: "Station", other: "Not ArchSurv"};
const PTYPE = {height: "Height", find: "Find", sample: "Sample", marker: "3D marker", fixed: "Fixed point", nail: "Section nail", station: "Station", other: "Not ArchSurv"};
// the type of a measured point, named and coloured as its symbol (AS4CAD colours when chosen)
let ROWPT = null;
function rowSymbol(i) {
  if (!ROWPT || ROWPT.v !== PLAN.v || ROWPT.n !== PLAN.items.length) {
    const a = []; for (const it of PLAN.items) if (it.k === "pt" && it.t !== "vertex") a[it.row] = it;
    ROWPT = {v: PLAN.v, n: PLAN.items.length, a};
  }
  return ROWPT.a[i];
}
function typeTag(i, inf) {
  const it = rowSymbol(i), man = MANUAL.has(i) ? ' <span class="tag man" title="entered by hand">hand</span>' : "";
  if (it && PTYPE[it.t]) {
    const c = it.t === "other" ? "" : itemColor(it), lab = (inf.kind === "posthole" ? "Posthole" : PTYPE[it.t]);
    return '<span class="tag pt" style="--tc:' + esc(c) + '"><i></i>' + esc(lab) + "</span>" + man;
  }
  return '<span class="tag k-' + esc(inf.kind) + '">' + esc(KIND[inf.kind] || inf.kind || "") + "</span>" + man;
}
/* ---- one pop-up for everything that is measured: what it is, and with the switch on fields to change it ----
   o: title, chips, rows [name, value, key of what can be changed, value to change, placeholder], more, first (field), idText, save(changes), btns, acts, again (drawn anew when the plan has changed) */
function infoPop(o, px, py, field, on) {
  const ed = !!o.save && (on != null ? on : !!(field || EDIT || UI.popedit)), was = {};
  const kv = o.rows.map(([name, v, key, val, ph]) => {
    if (!ed || !key) return key === "id" ? "" : "<span>" + esc(name) + "</span><b>" + esc(v) + "</b>";
    was[key] = String(val == null ? v : val);
    return "<span>" + esc(name) + '</span><input type="text" class="mono" data-e="' + key + '" autocomplete="off" spellcheck="false"' + (/^[xyz]$/.test(key) ? ' inputmode="decimal"' : "") + ' value="' + esc(was[key]) + '" placeholder="' + esc(ph || "") + '">' + (key === "id" ? '<i data-a="idh">' + esc(o.idText(was.id)) + "</i>" : "");
  }).join("");
  const pop = placePop('<div class="pop-h"><h4>' + esc(o.title) + "</h4>" + (o.save ? '<label class="toggle" title="Change the values"><span>Edit</span><input type="checkbox" data-a="sw"' + (ed ? " checked" : "") + "></label>" : "") + '</div><div class="chips">' + o.chips + '</div><div class="kv' + (ed ? " ed" : "") + '">' + kv + "</div>" + (o.more || "") +
    (ed ? '<button class="btn primary" data-a="save" disabled>Save</button>' : "") + '<div class="btns">' + o.btns + DOTS + "</div>", px, py);
  popDo(pop, o.acts); pop.again = o.again;
  if (!o.save) return;
  const F = [...pop.querySelectorAll("[data-e]")], sv = pop.querySelector('[data-a="save"]'), idh = pop.querySelector('[data-a="idh"]'), sw = pop.querySelector('[data-a="sw"]');
  const changes = () => Object.fromEntries(F.filter(x => x.value.trim() !== was[x.dataset.e]).map(x => [x.dataset.e, x.value.trim()]));
  sw.onchange = () => { UI.popedit = sw.checked; saveView(); infoPop(o, px, py, null, sw.checked); };
  if (!ed) return;
  const look = () => { if (idh) idh.textContent = o.idText(F[0].value.trim()); sv.disabled = !pop.dirty(); };
  pop.dirty = () => Object.keys(changes()).length > 0; pop.oninput = look; look();
  sv.onclick = async () => { sv.disabled = true; try { const j = await o.save(changes()); closePop(); toast(j.msg + " · Ctrl+Z undoes it"); } catch (e) { toast(e.message, true); look(); } };
  pop.onkeydown = e => { if (e.key === "Enter" && e.target.dataset.e && !sv.disabled) sv.click(); };
  const f = F.find(x => x.dataset.e === (field || o.first)); if (f && !matchMedia("(pointer:coarse)").matches) { f.focus({preventScroll: true}); f.select(); }
}
// a pop-up with values that are not saved stays when somebody clicks beside it
function popStays() {
  if (!popEl || !popEl.dirty || !popEl.dirty()) return false;
  toast("Save the changes first, or close them with ✕", true); popEl.querySelector('[data-a="save"]').focus(); return true;
}
function selectRow(i, center, field, scroll = true) {     // field: open with the fields, this one first
  const r = PLAN.rows[i]; if (!r) return;
  sel = {row: i}; pick = null;
  const inf = PLAN.info[i] || {}, d = inf.id, ro = PLAN.editable === false, own = inf.kind !== "station", mv = own && PLAN.can_add, L = rowLayer(i), line = inf.geom && IDX.lines.find(x => x.g === inf.geom);
  show3(+r[1], +r[2]);
  if (center && !M3.on) { V.cx = +r[1]; V.cy = +r[2]; if (V.s < 30) V.s = 60; saveView(); }
  draw(); highlightRow(scroll);
  let px = sx(+r[1]), py = sy(+r[2]);
  if (M3.on) { CAM = camera(); const a = p3(+r[1], +r[2], +r[3]); if (a) { px = a[0]; py = a[1]; } }
  infoPop({title: r[0], first: mv ? "z" : "id", idText: describeId, again: () => { const q = PLAN.rows[i]; if (!q || q[0] !== r[0]) closePop(); else if (q.join() !== r.join()) selectRow(i, false, "", false); },
    chips: '<span class="chip k-' + esc(inf.kind) + '">' + esc(d ? d.shape_name : KIND[inf.kind] || inf.kind) + "</span>" + (line ? '<button class="chip" data-a="line" title="The whole ' + GKIND(line) + '">' + esc(inf.geom) + " ›</button>" : "") + (L && L !== "as4_vertices" ? '<span class="chip">Layer <b>' + esc(L) + "</b></span>" : "") + (MANUAL.has(i) ? '<span class="tag man" title="entered by hand">hand</span>' : ""),
    rows: [["Point ID", r[0], "id"], ["X / E", r[1], mv && "x"], ["Y / N", r[2], mv && "y"], ["Z / H", r[3], mv && "z"], ["Code", r[4], "code", r[4].replace(/-/g, "") ? r[4] : "", "no code"], ["No.", i + 1]],
    more: (inf.notes && inf.notes.length ? '<div class="hint">' + esc(inf.notes.join(" · ")) + "</div>" : "") + (ro ? '<div class="hint">IDX files are read only here.</div>' : !mv && own ? '<div class="hint">Coordinates can be changed in GSI files, point lists and text files only.</div>' : ""),
    save: ro ? null : c => api("/api/edit", Object.assign({row: i, was: r}, c)),
    btns: (d ? '<button class="btn" data-a="sh">Feature sheet</button>' : "") + (!ro && own ? '<button class="btn danger" data-a="del">Discard</button>' : ""),
    acts: {line: () => selectGeom(line, false, px, py), sh: () => openSheet(d.feature), del: () => discard(i), more: b => openMenu(b, [["Copy coordinates", () => copy(r[1] + " " + r[2] + " " + r[3])], !ro && own && ["Reflector height…", () => heightDialog(i), {a: "hr"}],
      ["Stake out", () => stakeAdd({name: r[0], E: +r[1], N: +r[2], H: +r[3]}, true), {a: "stk"}], ["Fixed point…", () => fixDialog({name: r[0], E: +r[1], N: +r[2], H: hasZ(+r[3]) ? +r[3] : null}), {a: "fix"}]])}}, px, py, field);
}
function showLinePop(it, px, py, field) {
  const f = geomFacts(it), rows = it.k === "hole" ? [it.row] : it.rows, m = RX_ID.exec(PLAN.rows[rows[0]][0]), name = m ? m[1] + m[2] + m[3] : it.g, key = L => L.map(r => PLAN.rows[r].join()).join(), was = key(rows), codes = [...new Set(rows.map(r => normCode(PLAN.rows[r][4])))], one = codes.length === 1, ro = PLAN.editable === false || !m;
  infoPop({title: it.g, first: "id", idText: v => describeId(v + "001").replace(/ · no\.? ?1\b.*$/, ""), again: () => { const q = PLAN.items.find(x => x.k === it.k && x.g === it.g && (x.k === "line" || x.row === it.row)); if (!q) closePop(); else if (key(q.rows || [q.row]) !== was) showLinePop(q, px, py); },
    chips: '<span class="chip k-' + (it.k === "hole" ? "posthole" : it.closed ? "polygon" : "line") + '">' + esc(f.kind[0].toUpperCase() + f.kind.slice(1)) + "</span>" + (it.L ? '<span class="chip">Layer <b>' + esc(it.L) + "</b></span>" : ""),
    rows: [["Name", name, "id"], ["Code", codes.join(", "), "code", one && codes[0] !== "---" ? codes[0] : "", one ? "no code" : "now " + codes.join(", ")]].concat(f.kv),
    more: (it.k !== "hole" && it.g !== name ? '<div class="hint">Its points are ' + esc(name) + "…: the name was used before, so in the plan this one is called " + esc(it.g) + ".</div>" : "") + (f.db.length ? '<div class="tip-db">' + kvHtml(f.db) + "</div>" : ""),
    save: ro ? null : c => api("/api/edit/geom", Object.assign({rows}, "id" in c ? {name: c.id} : {}, "code" in c ? {code: c.code} : {})),
    btns: '<button class="btn" data-a="sh">Feature sheet</button>' + (ro ? "" : '<button class="btn danger" data-a="del">Delete…</button>'),
    acts: {sh: () => openSheet(m ? m[1] : it.f), del: () => deleteAsk([it], f.kind + " " + it.g), more: b => openMenu(b, [["Zoom to it", () => selectGeom(it, true)], ["Select its layer", () => { HL.clear(); HL.add(it.L); renderLayerPanel(); draw(); }, {a: "hl"}], ["Copy its name", () => copy(it.g)],
      it.closed && ["Limit of the excavation", () => { closePop(); setLimit(it.p); }, {a: "lim"}]])}}, px, py, field);
}
function showPickPop(h, px, py) {
  const all = [h[0], h[1]].concat(h[3] == null ? [] : [h[3]]).map(v => fmt(v)).join(" ");
  const pop = placePop('<div class="pop-h"><h5>Point of a plan</h5></div><div class="chips"><span class="chip">' + esc(h[2]) + "</span></div>" + kvHtml([["X / E", fmt(h[0])], ["Y / N", fmt(h[1])], ["Z / H", h[3] == null ? "–" : fmt(h[3])]]) +
    '<div class="btns"><button class="btn" data-a="fix">Fixed point…</button><button class="btn" data-a="stk">Stake out</button>' + DOTS + "</div>", px, py);
  popDo(pop, {fix: () => fixDialog({name: "", E: h[0], N: h[1], H: h[3]}), stk: () => stakeAdd({name: "", E: h[0], N: h[1], H: h[3]}, true), more: b => openMenu(b, [["Copy coordinates", () => copy(all), {a: "b"}], ["Copy E", () => copy(fmt(h[0]))], ["Copy N", () => copy(fmt(h[1]))]])});
}
/* ======================= fixed points ======================= */
const FIXPICK = 1e6;     // STN.pick while a fixed point is picked in the plan
const fixTxt = f => fmt(f.E) + " " + fmt(f.N) + (f.H == null ? "" : " " + fmt(f.H));
function renderFixed() {
  const L = S.settings.fixed || [];
  $("fixList").innerHTML = L.map((f, i) => '<div data-i="' + i + '" title="' + esc((f.note ? f.note + " · " : "") + fixTxt(f)) + '"><b>' + esc(f.name) + "</b><span>" + fixTxt(f) + "</span></div>").join("");
}
function setFixed(L) { saveSetting("fixed", L); if (UI.tab === "station") renderStation(); }
$("fixList").onclick = e => {
  const d = e.target.closest("[data-i]"); if (!d) return; const f = S.settings.fixed[+d.dataset.i];
  if (M3.on) { fixDialog(f); return; }
  pick = {x: f.E, y: f.N}; V.cx = f.E; V.cy = f.N; if (V.s < 30) V.s = 60; saveView(); draw(); showFixPop(f, W / 2, H / 2);
};
function fixDialog(f) {     // a point of the list to change, or a new one
  closePop();
  const L = S.settings.fixed || [], old = L.includes(f) ? f : null, v = x => x == null ? "" : typeof x === "number" ? String(+x.toFixed(4)) : esc(x);
  modal("<h3>" + (old ? "Fixed point" : "New fixed point") + '</h3><label class="f">Name<input type="text" id="fxName" class="mono" maxlength="40" value="' + v(f.name) + '"></label>' +
    '<div class="row"><label class="f">E<input type="text" inputmode="decimal" id="fxE" class="mono" value="' + v(f.E) + '"></label><label class="f">N<input type="text" inputmode="decimal" id="fxN" class="mono" value="' + v(f.N) + '"></label></div>' +
    '<div class="row"><label class="f">H<input type="text" inputmode="decimal" id="fxH" class="mono" placeholder="none" value="' + v(f.H) + '"></label><label class="f" style="flex:2">Note<input type="text" id="fxNote" value="' + v(f.note) + '"></label></div>' +
    '<div class="hint" id="fxHint"></div><div class="btns"><button class="btn" id="mCancel">Cancel</button><button class="btn primary" id="mOk">Save</button></div>');
  const same = () => L.find(x => x !== old && x.name === $("fxName").value.trim());
  const hint = () => {
    const s = same(), E = stNum($("fxE").value), N = stNum($("fxN").value);
    $("fxHint").textContent = s ? s.name + " is in the list already: " + fixTxt(s) + (E != null && N != null && !Number.isNaN(E + N) ? " (" + Math.hypot(s.E - E, s.N - N).toFixed(3) + " m away)" : "") + ". It is replaced." : "";
    $("mOk").textContent = s ? "Replace" : "Save";
  };
  $("modal").querySelectorAll("input").forEach(x => { x.oninput = hint; x.onkeydown = e => { if (e.key === "Enter") $("mOk").click(); }; });
  hint(); if (!f.name) $("fxName").focus();
  $("mCancel").onclick = closeModal;
  $("mOk").onclick = () => {
    const n = {name: $("fxName").value.trim(), E: stNum($("fxE").value), N: stNum($("fxN").value), H: stNum($("fxH").value), note: $("fxNote").value.trim()};
    if (!n.name) { toast("The point needs a name", true); return; }
    if (n.E == null || n.N == null || Number.isNaN(n.E) || Number.isNaN(n.N) || Number.isNaN(n.H)) { toast("E and N as numbers, H as a number or empty", true); return; }
    const s = same(), M = L.filter(x => x !== s); if (old) M[M.indexOf(old)] = n; else M.push(n);
    setFixed(M); closeModal(); toast(n.name + " is a fixed point");
  };
}
function showFixPop(f, px, py) {
  const pop = placePop("<h4>" + esc(f.name) + '</h4><div class="chips"><span class="chip">Fixed point</span></div><div class="kv"><span>X / E</span><b>' + fmt(f.E) + "</b><span>Y / N</span><b>" + fmt(f.N) + "</b><span>Z / H</span><b>" + (f.H == null ? "–" : fmt(f.H)) + "</b></div>" +
    (f.note ? '<div class="hint">' + esc(f.note) + "</div>" : "") + '<div class="btns"><button class="btn" data-a="ed">Change</button><button class="btn" data-a="stk">Stake out</button>' + DOTS + "</div>", px, py);
  popDo(pop, {ed: () => fixDialog(f), stk: () => stakeAdd(f, true), more: b => openMenu(b, [["Copy coordinates", () => copy(fixTxt(f))],
    ["Remove", () => { setFixed(S.settings.fixed.filter(x => x.name !== f.name)); closePop(); pick = null; draw(); toast(f.name + " removed from the list"); }, {a: "del", danger: true}]])});
}
$("fixAdd").onclick = () => fixDialog({});
$("fixPick").onclick = () => stPick(STN.pick === FIXPICK ? -1 : FIXPICK);
$("fixMore").onclick = e => openMenu(e.currentTarget, [["From a file…", fixImport, {a: "file"}], ["Save as CSV", async () => { try { toast("Saved: " + (await api("/api/fixed/save", {})).path); } catch (er) { toast(er.message, true); } }, {a: "save", off: !(S.settings.fixed || []).length}]]);
async function fixImport() {
  let j; try { j = await api("/api/fixed/import", {}); } catch (e) { toast(e.message, true); return; }
  if (j.cancelled) return;
  const L = S.settings.fixed || [], by = new Map(L.map(f => [f.name, f]));
  const b = PLAN.bounds || (L.length ? [L[0].E, L[0].N, L[0].E, L[0].N] : null);
  modal("<h3>Fixed points from " + esc(j.name) + '</h3><div class="fixl" id="fxPrev"></div><label class="toggle"><span>Swap east and north</span><input type="checkbox" id="fxSwap"></label><div id="fxInfo"></div>' +
    '<label class="toggle" id="fxRepBox"><span>Replace points that are in the list</span><input type="checkbox" id="fxRep"></label><div class="btns"><button class="btn" id="mCancel">Cancel</button><button class="btn primary" id="mOk"></button></div>');
  let P;
  const show = () => {
    P = j.points.map(p => $("fxSwap").checked ? Object.assign({}, p, {E: p.N, N: p.E}) : p);
    const dup = P.filter(p => by.has(p.name)), dif = dup.map(p => Math.hypot(p.E - by.get(p.name).E, p.N - by.get(p.name).N)), n = P.length - ($("fxRep").checked ? 0 : dup.length);
    const far = b && P.length ? Math.min(...P.map(p => Math.hypot(Math.max(b[0] - p.E, 0, p.E - b[2]), Math.max(b[1] - p.N, 0, p.N - b[3])))) : 0;
    $("fxPrev").innerHTML = P.slice(0, 5).map(p => "<div><b>" + esc(p.name) + "</b><span>E " + fmt(p.E) + "  N " + fmt(p.N) + (p.H == null ? "" : "  H " + fmt(p.H)) + "</span></div>").join("");
    $("fxInfo").innerHTML = '<div class="hint">' + P.length + " points" + (dup.length ? ", " + dup.length + " of them in the list already (up to " + Math.max(...dif).toFixed(3) + " m different)" : "") + "</div>" +
      (far > 5000 ? '<div class="alert warn">The nearest one is ' + (far / 1000).toFixed(0) + " km away from the survey: east and north swapped, or another coordinate system?</div>" : "");
    $("fxRepBox").style.display = dup.length ? "" : "none"; $("mOk").textContent = "Take " + n + " points"; $("mOk").disabled = !n;
  };
  $("fxSwap").onchange = $("fxRep").onchange = show; show();
  $("mCancel").onclick = closeModal;
  $("mOk").onclick = () => {
    if ($("fxRep").checked) { const m = new Map(P.map(p => [p.name, p])); setFixed(L.filter(f => !m.has(f.name)).concat(P)); } else setFixed(L.concat(P.filter(p => !by.has(p.name))));
    closeModal(); toast((S.settings.fixed || []).length + " fixed points in the list");
  };
}
function drawFixed() {     // triangle with a dot
  const L = S && S.settings.fixed; if (!L || !L.length || M3.on) return;
  const col = document.documentElement.dataset.theme === "dark" ? "#3fd0b0" : "#0f8a6d", names = UI.labels && (V.s > 3 || L.length < 40);
  const known = f => UI.tab === "station" && STN.pts.some(p => p.name === f.name && Math.abs(stNum(p.E) - f.E) < .01 && Math.abs(stNum(p.N) - f.N) < .01);     // chosen for the new station: named by drawStation
  ctx.save(); ctx.strokeStyle = ctx.fillStyle = col; ctx.lineWidth = 1.8;
  for (const f of L) {
    const x = sx(f.E), y = sy(f.N); if (x < -60 || y < -20 || x > W + 20 || y > H + 20) continue;
    ctx.beginPath(); ctx.moveTo(x, y - 9); ctx.lineTo(x + 8, y + 5); ctx.lineTo(x - 8, y + 5); ctx.closePath(); ctx.stroke(); ctx.beginPath(); ctx.arc(x, y, 1.6, 0, 7); ctx.fill();
    if (names && !known(f)) label(f.name, x + 11, y, col, 11);
  }
  ctx.restore();
}
/* ======================= measured with a wrong reflector height ======================= */
async function heightDialog(i) {
  const r = PLAN.rows[i]; let h0 = null;
  try { h0 = (await api("/api/heights", {row: i, dry: true})).r.h; } catch (e) { toast(e.message, true); return; }
  closePop();
  modal('<h3>Correct the reflector height</h3><div class="hint">From <b class="mono">' + esc(r[0]) + "</b> (measurement " + (i + 1) + ') on. The heights change by the difference; east and north stay.</div>' +
    '<label class="f">Which measurements<select id="hrScope"><option value="end">this and all later ones</option><option value="station">up to the next station</option><option value="n">this and the following…</option><option value="one">only this one</option></select></label>' +
    '<label class="f" id="hrNBox">Number of measurements<input type="number" min="1" id="hrN" value="10"></label>' +
    '<div class="row"><label class="f">Measured with<input type="text" inputmode="decimal" id="hrWas" class="mono" value="' + (h0 != null ? h0 : S.settings.target_h || 0) + '"></label><label class="f">Right would be<input type="text" inputmode="decimal" id="hrNew" class="mono"></label></div>' +
    '<div class="hint" id="hrInfo"></div><label class="toggle" id="hrOnBox"><span id="hrOnT"></span><input type="checkbox" id="hrOn" checked></label>' +
    '<div class="btns"><button class="btn" id="mCancel">Cancel</button><button class="btn primary" id="mOk" disabled>Correct</button></div>');
  const body = dry => ({row: i, scope: $("hrScope").value, count: +$("hrN").value || 1, was: $("hrWas").value, should: $("hrNew").value, dry});
  const goesOn = () => $("hrScope").value === "end" && Math.abs((S.settings.target_h || 0) - stNum($("hrWas").value)) < .0006;
  let q = 0;
  const show = async () => {
    const k = ++q, a = stNum($("hrWas").value), b = stNum($("hrNew").value), ok = a != null && b != null && !Number.isNaN(a + b) && Math.abs(a - b) > .0004;
    $("hrNBox").style.display = $("hrScope").value === "n" ? "" : "none"; $("hrOnBox").style.display = ok && goesOn() ? "" : "none"; $("mOk").disabled = true; $("hrInfo").textContent = "";
    if (!ok) return;
    $("hrOnT").textContent = "Go on with reflector height " + fmt(b);
    try {
      const x = (await api("/api/heights", body(true))).r; if (k !== q || !$("hrInfo")) return;
      $("hrInfo").innerHTML = "<b>" + x.n + (x.n === 1 ? " measurement" : " measurements") + "</b>, heights " + (a - b > 0 ? "+" : "−") + Math.abs(a - b).toFixed(3) + " m" + (x.last && x.n > 1 ? ", last one " + esc(x.last) : "") + (x.left ? "<br>" + x.left + (x.left === 1 ? " in between was measured with another reflector height: it stays as it is." : " in between were measured with another reflector height: they stay as they are.") : "");
      $("mOk").disabled = !x.n;
    } catch (e) { if (k === q) $("hrInfo").textContent = e.message; }
  };
  $("modal").querySelectorAll("input[type=text],input[type=number]").forEach(x => x.oninput = show); $("hrScope").onchange = show; show(); $("hrNew").focus();
  $("mCancel").onclick = closeModal;
  $("mOk").onclick = async () => {
    const on = goesOn() && $("hrOn").checked, b = stNum($("hrNew").value);
    try { const x = (await api("/api/heights", body(false))).r; if (on) saveSetting("target_h", b); closeModal(); toast(x.n + " heights corrected. Undo is possible."); } catch (e) { toast(e.message, true); }
  };
}
function modal(html, cls) { closeMenu(); $("modal").innerHTML = html; $("modal").className = "modal " + (cls || ""); $("veil").classList.add("on"); }
function closeModal() { $("veil").classList.remove("on"); const f = OSDONE; OSDONE = null; if (f) setTimeout(f, 0); }
$("veil").addEventListener("click", e => { if (e.target === $("veil")) closeModal(); });
const UNDO = "Undo (Ctrl+Z) works until AS4Field is closed.";
function describeId(p) {
  const m = /^(\d{4,6})([A-Za-z])(\d{2})(\d{3,6})$/.exec(p);
  const names = {"00": "Section nail", "01": "Height point", "02": "Polyline", "03": "Polygon", "06": "Posthole", "33": "Closed polyline", "51": "Sample point", "52": "Sample polyline", "53": "Sample polygon", "61": "Posthole", "71": "Find point", "72": "Find polyline", "73": "Find polygon", "81": "3D marker", "91": "Fixed point", "92": "Trench polyline", "93": "Trench polygon"};
  if (!m) return /^[\d._-]+$/.test(p) && /[._-]/.test(p) ? "Station" : "Not an ArchSurv point ID - kept, but not drawn by AS4CAD.";
  if (!names[m[3]]) return "Unknown shape type " + m[3];
  return "Feature " + (+m[1]) + " · container " + m[2].toUpperCase() + " · " + names[m[3]] + " · no. " + (+m[4]);
}
function discard(i) {
  const r = PLAN.rows[i];
  modal("<h3>Discard " + esc(r[0]) + "?</h3><div class=\"hint\">The measurement is removed from the survey file. " + UNDO + "</div>" +
    '<div class="btns"><button class="btn" id="mCancel">Cancel</button><button class="btn primary" id="mOk" style="background:var(--err);border-color:var(--err);color:#fff">Discard</button></div>');
  $("mCancel").onclick = closeModal;
  $("mOk").onclick = async () => { try { const j = await api("/api/edit/delete", {rows: [i]}); closeModal(); closePop(); sel = null; toast(j.msg); } catch (e) { toast(e.message, true); } };
}

/* ======================= last measurement card ======================= */
function pidHtml(p, d) {
  if (!d) return esc(p);
  const sl = d.seqlen;
  return '<span class="f">' + esc(p.slice(0, p.length - sl - 3)) + '</span><span class="l">' + esc(p.charAt(p.length - sl - 3)) + '</span><span class="s">' + esc(p.substr(p.length - sl - 2, 2)) + '</span><span class="q">' + esc(p.slice(p.length - sl)) + "</span>";
}
let lastOpen = null, lastSet = false;     // lastSet: opened or closed by the user, then it stays so
function renderLast() {
  if (!$("lastMain")) {
    $("last").innerHTML = '<div id="lastMain"></div><div id="liveCodeBox" class="livecode"><div class="np-h">Next point<label title="Which point ID a measurement released on the instrument gets. The Measure button always takes the ID set here.">IDs from</label><span class="seg mini-seg" id="pcIds"><button data-v="0">Total station</button><button data-v="1">AS4Field</button></span></div>' +
      '<div class="np-row" id="npRow"><input id="npF" class="mono" maxlength="6" placeholder="Feature" title="Feature number" inputmode="numeric"><input id="npC" class="mono" maxlength="1" title="Container letter"><select id="npS" class="mono" title="Shape type"></select><input id="npN" class="mono" type="number" min="1" title="Running number - goes up by one with every point"><button class="mini" id="npLast" title="Go on with the ID of the last measurement">↺</button></div><div class="np-q" id="npQ"></div>' +
      '<div class="np-go"><input type="search" id="liveCode" class="mono" maxlength="16" placeholder="Code" autocomplete="off" title="Measurements without a code get this code. Empty: none."><button class="btn primary" id="npMeas">Measure</button></div>' +
      '</div><div id="npSt"><span id="npStn"></span><button class="tgt" id="npTgt" title="Which reflector height counts, and where it comes from"></button></div>';
    // another feature, letter or type: the running number that is free comes from the server
    const npSet = o => { if (!o.new) Object.assign(S.settings.next_pt, o); renderLiveCode(); api("/api/nextpt", o).catch(e => toast(e.message, true)); };
    $("npF").addEventListener("change", e => { const v = e.target.value.trim(); if (v && !/^\d{1,6}$/.test(v)) { toast("The feature as a number", true); return; } npSet({f: v}); });
    $("npC").addEventListener("input", e => { const v = e.target.value.toUpperCase().replace(/[^A-Z]/g, ""); e.target.value = v; if (v) npSet({c: v}); });
    $("npS").addEventListener("change", e => npSet({s: e.target.value}));
    $("npN").addEventListener("change", e => { const v = parseInt(e.target.value, 10); if (v >= 1) { S.settings.next_pt.n = v; renderLiveCode(); api("/api/settings", {next_pt: {n: v}}).catch(er => toast(er.message, true)); } });
    $("npLast").onclick = () => {
      const n = PLAN.rows.length, d = n && PLAN.info[n - 1] && PLAN.info[n - 1].id;
      if (!d) { toast("The last measurement has no ArchSurv point ID", true); return; }
      npSet({f: String(+d.feature), c: d.letter, s: d.shape, w: d.seqlen || 3});
    };
    $("pcIds").onclick = e => { const b = e.target.closest("button"); if (b) { saveSetting("pc_ids", b.dataset.v === "1"); renderLast(); } };
    $("npMeas").onclick = measureNow;
    $("npQ").onclick = e => {
      const b = e.target.closest("button"); if (!b) return;
      if (b.dataset.s) npSet({s: b.dataset.s}); else if (b.dataset.new) npSet({new: b.dataset.new}); else openSheet((S.settings.next_pt || {}).f);
    };
    $("npTgt").onclick = targetDialog;
    const lc = $("liveCode");
    lc.addEventListener("change", () => { const v = lc.value.trim(); if (/[\s,]/.test(v)) { toast("A code without spaces or commas", true); return; } saveSetting("live_code", v); renderLiveCode(); });
    lc.addEventListener("keydown", e => { if (e.key === "Enter") lc.blur(); });
    lc.addEventListener("search", () => { if (!lc.value) { saveSetting("live_code", ""); renderLiveCode(); } });     // its ✕
  }
  renderLiveCode();
  const box = $("lastMain"), n = PLAN.rows.length;
  $("last").classList.toggle("staking", !!(S && S.stake));
  if (S && S.stake) { box.innerHTML = stakeHtml(S.stake); bindStake(); return; }
  if (lastOpen === null && S) lastOpen = !!S.running && innerHeight >= 700;
  if (!n) {
    const run = S && S.running, go = S && groupState().inst[0];
    box.innerHTML = '<div class="last-h">' + (run ? "Waiting for the first measurement" : "Ready") + '</div><div class="last-b"><div class="hint">' +
      (run ? "Measure a point on the instrument." : go ? "Choose the instrument, or open a survey file." : "Start recording, or open a survey file.") + "</div>" + (run ? "" : '<div class="btns"><button class="btn primary" id="rdGo">' + (go ? "Instrument…" : "Start recording") + '</button><button class="btn" id="rdOpen">Open a file…</button></div>') + "</div>";
    if (!run) { $("rdGo").onclick = () => go ? goTo("survey", "inst") : $("runBtn").click(); $("rdOpen").onclick = () => $("openBtn").click(); }
    return;
  }
  const i = n - 1, r = PLAN.rows[i], inf = PLAN.info[i] || {}, d = inf.id;
  let chips = '<span class="chip k-' + esc(inf.kind) + '">' + esc(d ? d.shape_name : KIND[inf.kind] || inf.kind) + "</span>";
  if (r[4] && r[4].replace(/-/g, "")) chips += '<span class="chip">Code <b>' + esc(r[4]) + "</b></span>";
  if (rowLayer(i) && rowLayer(i) !== "as4_vertices") chips += '<span class="chip">Layer <b>' + esc(rowLayer(i)) + "</b></span>";
  const note = t => '<div class="alert ' + (isWarn(t) ? "warn" : "info") + '">' + esc(t) + (/^gap/.test(t) || !isWarn(t) || PLAN.editable === false ? "" : ' <button class="mini lastDel">Discard</button>') + "</div>";
  const N = inf.notes || [], warn = N.filter(isWarn).map(note).join(""), info = lastOpen ? N.filter(t => !isWarn(t)).map(note).join("") : "";     // warnings first, also while the card is small
  box.innerHTML = '<div class="last-h">Last measurement <span class="muted" id="lastAgo"></span><span class="spacer"></span><button class="mini" id="lastTog">' + (lastOpen ? "Less" : "More") + "</button></div>" +
    '<div class="last-b"><div class="pid" style="cursor:pointer" id="lastPid" title="Select">' + pidHtml(r[0], d) + "</div>" + warn +
    (lastOpen ? '<div class="chips">' + chips + '</div><div class="xyz"><div><span>X / E</span><b>' + esc(r[1]) + "</b></div><div><span>Y / N</span><b>" + esc(r[2]) + "</b></div><div><span>Z / H</span><b>" + esc(r[3]) + "</b></div></div>" : "") + info +
    (inf.next && S && S.running && !nextHere() ? '<div class="next">Next <b>' + esc(inf.next) + "</b></div>" : "") + "</div>";
  $("lastTog").onclick = () => { lastOpen = !lastOpen; lastSet = true; renderLast(); };
  $("lastPid").onclick = () => selectRow(i, true);
  box.querySelectorAll(".lastDel").forEach(b => b.onclick = () => discard(i));
}

function nextId(o) {
  if (!o || !/^\d{1,6}$/.test(o.f || "") || !/^[A-Z]$/.test(o.c || "") || !/^\d\d$/.test(o.s || "")) return "";
  return o.f.padStart(4, "0") + o.c + o.s + String(o.n || 1).padStart(Math.max(3, Math.min(6, o.w || 3)), "0");
}
const nextHere = () => S.remote || S.settings.pc_ids;     // the ID set in AS4Field is used at all
function renderLiveCode() {
  const b = $("liveCodeBox"); if (!b || !S) return;
  const st = S.settings, id = nextHere();
  b.style.display = $("npSt").style.display = S.running && S.dataset && S.dataset.kind === "gsi" ? "" : "none"; $("npRow").style.display = id ? "" : "none";
  if (document.activeElement !== $("liveCode")) $("liveCode").value = st.live_code || "";
  b.classList.toggle("on", !!st.live_code);
  const o = st.next_pt || {}, sel = $("npS");
  if (!sel.options.length) sel.innerHTML = Object.entries(S.shapes || {}).map(([k, v]) => '<option value="' + k + '">' + k + " " + esc(v) + "</option>").join("");
  const set = (id, v) => { if (document.activeElement !== $(id)) $(id).value = v; };
  set("npF", o.f || ""); set("npC", o.c || ""); set("npN", o.n || 1); sel.value = o.s || "03";
  $("pcIds").querySelectorAll("button").forEach(b => b.classList.toggle("on", (b.dataset.v === "1") === !!st.pc_ids));
  const qt = String(st.quick_types || "").split(/[\s,;]+/).filter(t => (S.shapes || {})[t]), qk = JSON.stringify([st.quick, qt, o.s]);
  if ($("npQ").dataset.k !== qk) {
    $("npQ").dataset.k = qk;
    $("npQ").innerHTML = '<button data-new="feature" title="The next free feature number">+ Feature</button><button data-new="line" title="The next free letter: another line or polygon of this feature"' + ((S.lines || []).includes(o.s) ? "" : " disabled") + ">+ Line</button><i></i>" +
      qt.map(t => '<button class="mono' + (t === o.s ? " on" : "") + '" data-s="' + t + '" title="' + esc(S.shapes[t]) + '">' + t + "</button>").join("") + '<button title="Feature sheet">✎</button>';
  }
  $("npQ").style.display = st.quick && id ? "" : "none";
  const rs = st.rstation || {}, on = rs.E != null && rs.use !== false;
  const ck = S.check;
  $("npStn").innerHTML = "Station <b>" + (on ? esc(rs.name) : "of the instrument") + "</b>" + (ck ? ' <span class="' + (ck.ok ? "ok" : "bad") + '">' + (ck.ok ? "✓" : "✗") + " " + esc(ck.time) + "</span>" : "");
  $("npStn").title = (on ? "Set in AS4Field, " + (rs.time || "") : "Coordinates as the instrument computes them") + (ck ? "; checked on " + ck.name + ", " + ck.time : "");
  renderTarget();
  $("npMeas").style.display = S.remote ? "" : "none"; $("npMeas").title = "The instrument measures; the point gets the ID " + (nextId(o) || "set above");
}
/* ---- the reflector height that counts, who says so, and what is measured on ---- */
const EDM = {prism: "with prism", tape: "on tape", none: "no prism"}, HRSRC = {instrument: "from the instrument", typed: "typed here"};
function renderTarget() {
  const t = S.target || {}, h = +S.settings.target_h || 0, bad = t.edm === "none" && h > 0, live = S.running && S.settings.source !== "replay";
  const html = 'Reflector <b class="mono">' + fmt(h) + " m</b>" + (t.edm ? ' · <span class="' + (bad ? "wrn" : "") + '">' + EDM[t.edm] + (bad ? "!" : "") + "</span>" : "") + ' · <span class="' + (t.src ? "" : "wrn") + '">' + (HRSRC[t.src] || "as last time, not confirmed") + "</span>";
  for (const id of ["npTgt", "stTgt"]) { const b = $(id); if (!b) continue; b.classList.toggle("hidden", !live); if (b.dataset.h !== html) { b.innerHTML = html; b.dataset.h = html; } }
}
function targetDialog() {
  const t = S.target || {}, bad = t.edm === "none" && +S.settings.target_h > 0;
  modal('<h3>Reflector height</h3><div class="hint">' + (t.src === "instrument" ? "Read from the instrument, last at " + esc(t.t) + ". When it is changed there, it changes here." : t.src === "typed" ? "Typed here at " + esc(t.t) + ". A height the instrument sends replaces it." : "The one of last time. It is replaced by the first height the instrument sends (with a measurement, or when asked).") + "</div>" +
    (bad ? '<div class="alert warn">The instrument measures without a prism (directly on the surface). Then the reflector height has to be 0, else all heights come out ' + fmt(+S.settings.target_h) + " m too low.</div>" : "") +
    '<label class="f">Height (m)<input type="text" inputmode="decimal" id="tgH" class="mono" value="' + fmt(+S.settings.target_h || 0) + '"></label><div class="hint">' +
    (t.sets ? "It is set on the instrument too." : "This instrument does not take it from here: enter it there as well.") + '</div><div class="btns"><button class="btn" id="mCancel">Cancel</button>' + (S.remote && !t.asks ? '<button class="btn" id="tgAsk">Ask the instrument</button>' : "") + '<button class="btn primary" id="mOk">Use it</button></div>');
  const inp = $("tgH"); inp.focus(); inp.select(); inp.onkeydown = e => { if (e.key === "Enter") $("mOk").click(); };
  $("mCancel").onclick = closeModal;
  if ($("tgAsk")) $("tgAsk").onclick = async e => { const b = e.currentTarget; b.disabled = true; b.textContent = "Asking…"; try { toast((await api("/api/remote/test", {})).msg); closeModal(); } catch (er) { toast(er.message, true); b.disabled = false; b.textContent = "Ask the instrument"; } };
  $("mOk").onclick = () => { const v = stNum(inp.value); if (v == null || Number.isNaN(v)) { toast("The reflector height as a number", true); return; } saveSetting("target_h", v); renderTarget(); closeModal(); };
}
let measuring = false;
async function measureNow() {
  if (measuring) return;
  measuring = true; $("npMeas").disabled = true; $("npMeas").textContent = "Measuring…";
  try { const j = await api("/api/measure", {}); toast(j.msg); }
  catch (e) { toast(e.message, true); sound(SND.err); }
  finally { measuring = false; if ($("npMeas")) { $("npMeas").disabled = false; $("npMeas").textContent = "Measure"; } }
}

/* ======================= station (free station computed in AS4Field) ======================= */
const STN = {pts: [], res: null, pick: -1, wait: null, ghost: null, H: ""};
const gon = r => fmt(((r * 200 / Math.PI) % 400 + 400) % 400, 4);
const mm = v => v == null ? "–" : (v * 1000).toFixed(1).replace(/^-(0\.0)$/, "$1");
function stNum(v) { v = String(v == null ? "" : v).trim().replace(",", "."); return v === "" ? null : (isFinite(+v) ? +v : NaN); }
const stFocus = () => { const a = document.activeElement; return !!a && a.tagName === "INPUT" && $("stPts").contains(a); };
const stMeas = p => p.sd ? "Hz " + gon(p.hz) + "  V " + gon(p.v) + "  SD " + fmt(p.sd) + "  hr " + fmt(p.hr) : p.ed || p.E == null || p.E === "" ? "" : "E " + fmt(stNum(p.E)) + "  N " + fmt(stNum(p.N)) + (stNum(p.H) == null ? "" : "  H " + fmt(stNum(p.H)));
function stName() {     // the next free name of the year: 2026_1, 2026_2 ...
  const y = new Date().getFullYear(), used = new Set(PLAN.rows.map(r => r[0])); let k = 1; while (used.has(y + "_" + k)) k++; return y + "_" + k;
}
function renderStation() {
  if (!S) return;
  const st = S.settings;
  if (document.activeElement !== $("stHi")) $("stHi").value = STN.hi != null ? STN.hi : (st.rstation && st.rstation.hi ? st.rstation.hi : "");
  renderTarget(); renderFixed(); renderStake();
  if (!$("stName").value && document.activeElement !== $("stName")) $("stName").value = stName();
  $("stPushRow").style.display = S.remote ? "flex" : "none";
  if (stFocus() && $("stPts").querySelectorAll(".stp").length === STN.pts.length) stStatus();     // somebody types there: leave the fields alone
  else $("stPts").innerHTML = STN.pts.map((p, i) => '<div class="stp" data-i="' + i + '"><div class="r"><input type="checkbox" data-f="use" title="Use this point"' + (p.use === false ? "" : " checked") + ">" +
    (p.ed ? '<input class="c mono" data-f="name" list="stKnown" placeholder="Point" autocomplete="off" title="The name of a known point fills in its coordinates" value="' + esc(p.name || "") + '">' : '<span class="nm">' + esc(p.name) + "</span>") +
    '<button class="btn" data-a="meas"></button><button class="mini" data-a="ed" title="Name and coordinates">✎</button><button class="mini" data-a="del" title="Remove">✕</button></div>' +
    (p.ed ? '<div class="r"><input class="c mono" data-f="E" inputmode="decimal" placeholder="E" value="' + esc(p.E ?? "") + '"><input class="c mono" data-f="N" inputmode="decimal" placeholder="N" value="' + esc(p.N ?? "") + '"><input class="n mono" data-f="H" inputmode="decimal" placeholder="H" title="Height - empty: the point does not count for the height" value="' + esc(p.H ?? "") + '"></div>' : "") +
    '<div class="m"></div></div>').join("");
  const free = (st.fixed || []).filter(f => !STN.pts.some(p => p.name === f.name)), b = PLAN.bounds, d2 = f => b ? Math.hypot(f.E - (b[0] + b[2]) / 2, f.N - (b[1] + b[3]) / 2) : 0;     // many: the nearest ones
  const near = new Set(free.length > 12 ? free.slice().sort((p, q) => d2(p) - d2(q)).slice(0, 12) : free);
  $("stChips").innerHTML = free.filter(f => near.has(f)).map(f => '<button data-n="' + esc(f.name) + '" title="' + esc(fixTxt(f)) + '">+ ' + esc(f.name) + "</button>").join("");
  stStatus(); renderStRes(); renderStCur();
}
function stStatus() {     // everything of the point list that is no input field
  $("stPts").querySelectorAll(".stp").forEach((d, i) => {
    const p = STN.pts[i]; if (!p) return;
    const m = d.querySelector(".m"), b = d.querySelector('[data-a="meas"]'), t = stMeas(p);
    d.classList.toggle("off", p.use === false); d.querySelector('[data-f="use"]').classList.toggle("hidden", !p.sd);
    m.textContent = t; m.classList.toggle("ok", !!p.sd); m.classList.toggle("hidden", !t);
    b.textContent = STN.wait === p ? "…" : p.sd ? "Again" : "Measure"; b.disabled = STN.wait === p;
  });
}
function knownPoints() {     // points that can be known points: the list of fixed points, then stations and names that are no ArchSurv IDs. The first of each name: later ones are checks
  const m = new Map((S.settings.fixed || []).map(f => [f.name, [f.name, f.E, f.N, f.H]])); PLAN.rows.forEach((r, i) => { const d = (PLAN.info[i] || {}).id; if ((!d || d.shape === "91") && !m.has(r[0])) m.set(r[0], r); }); return m;
}
function pickBar(txt) { $("pickTxt").textContent = txt || ""; $("pickBar").classList.toggle("hidden", !txt); }
function stPick(i) {
  STN.pick = i; STN.ghost = null; cv.classList.toggle("picking", i >= 0); $("layout").classList.toggle("picking", i >= 0);
  if (i >= 0) { hideTip(); closePop(); }
  pickBar(i === FIXPICK || i === STKPICK ? "Click the point in the plan" : i >= 0 ? "Click the known point in the plan" : STN.wait && STN.key ? KEYTXT : "");
  setTimeout(resize, 0);
}
const KEYTXT = "Aim at the known point and release the measurement on the instrument";
const MM = v => v == null ? "no height" : Math.round(v * 1000) + " mm";
function stWaitEnd() { STN.wait = null; STN.key = false; if (STN.pick < 0) pickBar(""); }
$("pickX").onclick = () => { if (STN.pick >= 0) { stPick(-1); return; } stWaitEnd(); api("/api/station/wait", {}).catch(() => {}); stStatus(); };
function stTake(p, m) { sound(SND.ok); Object.assign(p, {hz: m.hz, v: m.v, sd: m.sd, hr: m.hr}); stWaitEnd(); if (stNum(p.E) != null && stNum(p.N) != null && !stFocus()) p.ed = false; renderStation(); stCompute().then(() => { if (STN.res) $("stSetRow").scrollIntoView({block: "nearest"}); }); }
function renderStRes() {
  const n = stPoints().length, r = STN.res, box = $("stRes"); renderGroups();
  $("stSetRow").style.display = STN.pts.length ? "" : "none"; $("stSet").disabled = n < 2;
  if (document.activeElement && document.activeElement.id === "stHtyped" && r) return;
  if (!r) { box.innerHTML = STN.err ? '<div class="alert warn">' + esc(STN.err) + "</div>" : n === 1 ? '<div class="hint">One more known point, at least.</div>' : ""; return; }
  const lim = Math.max(0.01, 3 * (r.s0 || 0)), pm = v => v == null ? "–" : "± " + (v * 1000).toFixed(1), tile = (t, b, u) => "<div><span>" + t + "</span><b>" + b + (u && b !== "–" ? " " + u : "") + "</b></div>", more = box.querySelector(".more");
  box.innerHTML = '<div class="stres"><div class="xyz" title="Accuracy (standard deviation)">' + tile("Position", pm(r.sPos), "mm") + tile("Height", pm(r.sHmean), "mm") + tile("Hz", pm(r.sOri == null ? null : r.sOri * 200 / Math.PI), "mgon") + "</div>" +
    (Math.abs(r.scale_ppm) > 2000 ? '<div class="alert warn">The measured distances do not fit the coordinates: wrong point aimed at, or wrong coordinates?</div>' : "") +
    '<table><tr><th>mm</th><th>dE</th><th>dN</th><th>dL</th><th>dH</th></tr>' +
    r.residuals.map(x => "<tr><td>" + esc(x.name) + "</td><td>" + mm(x.dE) + "</td><td>" + mm(x.dN) + '</td><td class="' + (x.dL > lim ? "big" : "") + '">' + mm(x.dL) + '</td><td class="' + (x.dH != null && Math.abs(x.dH) > lim ? "big" : "") + '">' + mm(x.dH) + "</td></tr>").join("") + "</table>" +
    (r.redundancy < 3 ? '<div class="hint">Two points check each other only weakly: a third one helps.</div>' : "") +
    (r.H == null ? '<label class="f">Station height - no known point has a height: type the height of the instrument\'s axis' + (r.hi ? " minus the instrument height" : "") + '<input type="text" inputmode="decimal" id="stHtyped" class="mono" value="' + esc(STN.H) + '"></label>' : "") +
    '<details class="more"' + (more && more.open ? " open" : "") + '><summary>Coordinates and details</summary><div class="col"><div class="xyz">' + tile("E", fmt(r.E)) + tile("N", fmt(r.N)) + tile(r.hi ? "H ground" : "H axis", r.H == null ? "–" : fmt(r.H)) + "</div>" +
    '<div class="hint">E ' + pm(r.sE) + " mm · N " + pm(r.sN) + " mm · s0 " + (r.s0 == null ? "–" : mm(r.s0) + " mm") + " · " + r.redundancy + " redundant<br>Height from " + r.n_height + (r.n_height === 1 ? " point, no check" : " points" + (r.n_height > 1 ? ", spread " + pm(r.sH) + " mm" : "")) +
    "<br>Orientation " + gon(r.ori) + " gon · a free scale would be " + (Math.round(r.scale_ppm) || 0) + " ppm (not used)</div></div></details></div>";
  if ($("stHtyped")) $("stHtyped").oninput = e => { STN.H = e.target.value; };
}
const today = t => esc(String(t || "").replace(new Date().toLocaleDateString("sv") + " ", ""));
function renderStCur() {
  const c = S.settings.rstation || {}, set = c.E != null, box = $("stCur"), more = box.querySelector(".more"); renderGroups();
  if (box.contains(document.activeElement) && document.activeElement.id === "ckTol") return;
  box.innerHTML = (set ? '<div class="cur"><b>' + esc(c.name) + "</b><span>" + today(c.time) + "</span></div>" + (c.use === false ? '<div class="alert warn">Not used: every point takes the coordinates the instrument computes from its own station.</div>' : "") +
      '<div class="xyz"><div><span>E</span><b>' + fmt(c.E) + "</b></div><div><span>N</span><b>" + fmt(c.N) + "</b></div><div><span>H</span><b>" + fmt(c.H) + "</b></div></div>"
      : '<div class="hint">None set here: points take the coordinates the instrument computes from its own station.</div>') +
    '<button class="btn" id="stCheck" title="Measure a fixed point again: does the station still fit?">Check on a fixed point</button><div id="stChk">' + checkHtml(S.check) + "</div>" +
    '<details class="more"' + (more && more.open ? " open" : "") + "><summary>" + (set ? "Tolerance, use, forget" : "Tolerance") + '</summary><div class="col"><label class="unit"><span>Tolerance of the check (mm)</span><input type="number" min="1" id="ckTol" value="' + (S.settings.check_tol || 10) + '"></label>' +
    (set ? '<label class="toggle"><span>Use for all measurements</span><input type="checkbox" id="stUse"' + (c.use === false ? "" : " checked") + '></label><div class="hint">' + (c.hi ? "Instrument height " + fmt(c.hi) : "Height of the axis") + " · " + (c.on_instrument ? "set on the instrument too (" + esc(c.on_instrument) + ")" : "orientation " + gon(c.ori) + " gon") + '</div><button class="btn danger" id="stForget">Forget this station</button>' : "") + "</div></details>";
  $("stCheck").onclick = stCheck; $("ckTol").onchange = e => { const v = parseInt(e.target.value, 10); if (v >= 1) saveSetting("check_tol", v); };
  if (!set) return;
  $("stUse").onchange = e => { c.use = e.target.checked; api("/api/settings", {rstation: {use: c.use}}).catch(er => toast(er.message, true)); renderStCur(); renderLiveCode(); draw(); };
  $("stForget").onclick = () => { saveSetting("rstation", {}); S.settings.rstation = {}; stGroups(); renderStCur(); renderLiveCode(); draw(); };
}
function stGroups() { const g = Object.assign({}, UI.groups); delete g.stcur; delete g.stnew; UI.groups = g; saveView(); renderGroups(); }     // open again what fits: the station in use, or a new one
function checkHtml(k) {
  if (!k) return "";
  if (k.far) return '<div class="alert warn">No fixed point within 0.5 m of the measured point. The nearest is ' + esc(k.name) + ", " + k.dL.toFixed(2) + " m away.</div>";
  return '<div class="alert ' + (k.ok ? "info" : "warn") + '">' + (k.ok ? "✓" : "✗") + " <b>" + esc(k.name) + "</b>, " + esc(k.time) + ": position " + MM(k.dL) + ", height " + MM(k.dH) +
    (k.ok ? "" : "<br>More than " + k.tol + " mm. " + (k.since ? k.since + (k.since === 1 ? " point was" : " points were") + " measured since the last good check or since the station was set. " : "") + (k.dL * 1000 <= k.tol ? "Only the height is off: is the reflector height right?" : "If the instrument was moved, set the station again.")) + "</div>";
}
function checkDone(k) { sound(k.ok ? SND.ok : SND.warn); if (!k.far) S.check = k; renderLiveCode(); if (UI.tab === "station") renderStCur(); else renderGroups(); if (k.far && $("stChk")) $("stChk").innerHTML = checkHtml(k); if (UI.tab !== "station" || !k.ok) toast(k.far ? "No fixed point near the measured point" : k.name + ": position " + MM(k.dL) + ", height " + MM(k.dH), !k.ok); }
async function stCheck() {
  if (!S.running) { toast("Start recording first", true); return; }
  if (STN.wait) { toast("Another point is still being measured", true); return; }
  const b = $("stCheck"); STN.wait = "check"; b.disabled = true; b.textContent = "Measuring…";
  try {
    const k = (await api("/api/station/check", {})).c;
    if (k.wait) { STN.key = true; pickBar("Aim at a fixed point and release the measurement on the instrument"); } else { stWaitEnd(); checkDone(k); }
  } catch (e) { stWaitEnd(); toast(e.message, true); }
  if ($("stCheck")) { $("stCheck").disabled = false; $("stCheck").textContent = "Check on a fixed point"; }
}
function stPoints() {
  return STN.pts.filter(p => p.use !== false && p.sd).map(p => ({name: p.name || "P" + (STN.pts.indexOf(p) + 1), E: stNum(p.E), N: stNum(p.N), H: stNum(p.H), hz: p.hz, v: p.v, sd: p.sd, hr: p.hr}));
}
async function stCompute() {
  clearTimeout(STN.t); STN.res = null; STN.err = ""; const q = STN.q = (STN.q || 0) + 1;     // only the latest call counts
  const pts = stPoints(), hi = stNum($("stHi").value) ?? 0;
  if (pts.some(p => p.E == null || p.N == null || Number.isNaN(p.E) || Number.isNaN(p.N) || Number.isNaN(p.H))) STN.err = "Every measured point needs its E and N as numbers.";
  else if (Number.isNaN(hi)) STN.err = "The instrument height as a number, or empty.";
  else if (pts.length >= 2) {
    let r = null, err = ""; try { r = (await api("/api/station/compute", {points: pts, hi})).r; } catch (e) { err = e.message; }
    if (q !== STN.q) return; STN.res = r; STN.err = err;
  }
  renderStRes(); draw();
}
// typed values are kept at once and the fields are never rebuilt while typing: a click on Measure right after it must arrive
$("stPts").addEventListener("input", e => {
  const el = e.target, d = el.closest(".stp"), f = el.dataset.f; if (!d || !f) return;
  const p = STN.pts[+d.dataset.i]; p[f] = f === "use" ? el.checked : el.value.trim();
  const k = f === "name" && knownPoints().get(p.name);
  if (k) [["E", 1], ["N", 2], ["H", 3]].forEach(([c, q]) => { p[c] = c === "H" && !hasZ(+k[q]) ? "" : k[q]; d.querySelector('[data-f="' + c + '"]').value = p[c]; });
  if (f === "use") stStatus();
  clearTimeout(STN.t); STN.t = setTimeout(stCompute, 250);
});
$("stPts").addEventListener("focusin", e => { if (e.target.dataset.f === "name") $("stKnown").innerHTML = [...knownPoints().keys()].slice(-400).map(n => '<option value="' + esc(n) + '">').join(""); });
$("stPts").addEventListener("click", async e => {
  const b = e.target.closest("button"), d = e.target.closest(".stp"); if (!b || !d) return; const i = +d.dataset.i, p = STN.pts[i];
  if (b.dataset.a === "del") { STN.pts.splice(i, 1); renderStation(); stCompute(); }
  else if (b.dataset.a === "ed") { p.ed = !p.ed; renderStation(); }
  else if (b.dataset.a === "meas") {
    if (!S.running) { toast("Start recording first", true); return; }
    if (STN.wait) { toast("Another known point is still being measured", true); return; }
    STN.wait = p; stStatus();
    try {
      const m = (await api("/api/station/measure", {})).m;
      if (m.wait) { STN.key = true; if (STN.pick < 0) pickBar(KEYTXT); } else stTake(p, m);
    } catch (er) { stWaitEnd(); stStatus(); toast(er.message, true); }
  }
});
$("stTest").onclick = async () => {
  const b = $("stTest"); b.disabled = true; b.textContent = "Asking…";
  try { toast((await api("/api/remote/test", {})).msg); } catch (e) { toast(e.message, true); }
  b.disabled = false; b.textContent = "Test connection";
};
function stAdd(p) { STN.pts.push(Object.assign({use: true}, p)); renderStation(); }
$("stAdd").onclick = () => { stAdd({ed: true}); $("stPts").lastChild.querySelector('[data-f="name"]').focus(); };
$("stChips").onclick = e => { const b = e.target.closest("button"), f = b && S.settings.fixed.find(x => x.name === b.dataset.n); if (f) stAdd({name: f.name, E: f.E, N: f.N, H: f.H == null ? "" : f.H}); };
$("stPick").onclick = () => stPick(STN.pick >= 0 ? -1 : STN.pts.length);     // the point is made by the click
$("stHi").addEventListener("change", e => { STN.hi = e.target.value; stCompute(); });
$("stTgt").onclick = targetDialog;
$("stSet").onclick = async () => {
  await stCompute();     // from the values as they are now, also those typed or measured a moment ago
  const r = STN.res; if (!r) { toast("Compute the station first: at least two measured known points", true); return; }
  const st = {E: r.E, N: r.N, H: r.H, hi: r.hi, ori: r.ori, sPos: r.sPos, sHmean: r.sHmean, sOri: r.sOri};
  const points = stPoints().map((p, i) => Object.assign({}, r.residuals[i], {name: p.name, E: p.E, N: p.N, H: p.H, hr: p.hr}));
  if (st.H == null) { const t = stNum(STN.H); if (t == null || Number.isNaN(t)) { toast("Type the station height", true); return; } st.H = t; }
  const push = S.remote && $("stPush").checked;
  if (push) { $("stSet").disabled = true; $("stSet").textContent = "Do not touch the instrument…"; }
  try {
    const n = (await api("/api/station/set", {name: $("stName").value, st, push, points})).st;
    STN.res = null; STN.pts.forEach(p => { delete p.sd; });     // the next station starts with readings of its own
    S.settings.rstation = n; S.check = null; STN.H = ""; $("stName").value = "";
    toast("Station " + n.name + " set" + (n.on_instrument ? ", also on the instrument" : n.push_error ? " in AS4Field; not on the instrument: " + n.push_error : ""), !!n.push_error);
  } catch (e) { toast(e.message, true); }
  $("stSet").textContent = "Set station"; if (!STN.res) stGroups();
  renderStation(); renderLiveCode(); draw();
};
function stPickAt(px, py, radius) {
  const s = editSnap(px, py, -1, radius), fix = STN.pick === FIXPICK, stk = STN.pick === STKPICK;
  if (!s || s.snap !== "point") { toast("No point here - click nearer to a point or a corner, or zoom in", true); return; }
  if (stk) { stPick(-1); stakeAdd({name: PLAN.rows.some(r => r[0] === s.lab) || s.fix ? s.lab : "", E: s.x, N: s.y, H: s.z}); return; }
  if (fix) { stPick(-1); fixDialog((s.fix && S.settings.fixed.find(f => f.name === s.lab)) || {name: PLAN.rows.some(r => r[0] === s.lab) ? s.lab : "", E: s.x, N: s.y, H: hasZ(s.z) ? s.z : null}); return; }
  const own = s.fix || s.lab && PLAN.rows.some(r => r[0] === s.lab);
  const p = {name: own ? s.lab : "P" + (STN.pick + 1), E: s.x.toFixed(4), N: s.y.toFixed(4), H: hasZ(s.z) ? s.z.toFixed(4) : ""};
  stPick(-1); if (stFocus()) document.activeElement.blur(); stAdd(p);
}
function drawStation() {
  if (M3.on || !S) return;
  const tri = (x, y, r) => { ctx.beginPath(); ctx.moveTo(x, y - r); ctx.lineTo(x + r * .87, y + r / 2); ctx.lineTo(x - r * .87, y + r / 2); ctx.closePath(); };
  ctx.save(); ctx.lineWidth = 2; ctx.strokeStyle = "#e0662f"; ctx.fillStyle = "#e0662f"; ctx.font = "600 11px system-ui,sans-serif";
  if (STN.pick >= 0 && STN.ghost) { const x = sx(STN.ghost.x), y = sy(STN.ghost.y); ctx.beginPath(); ctx.arc(x, y, 11, 0, 7); ctx.stroke(); if (STN.ghost.lab) ctx.fillText(STN.ghost.lab, x + 14, y + 4); }
  if (UI.tab === "station") STN.pts.forEach((p, i) => {
    const E = stNum(p.E), N = stNum(p.N); if (E == null || N == null || Number.isNaN(E) || Number.isNaN(N)) return;
    const x = sx(E), y = sy(N); tri(x, y, 9); ctx.stroke(); label(p.name || "P" + (i + 1), x + 11, y, "#e0662f", 12, 0, "left", false, true);
    const used = STN.pts.filter(q => q.use !== false && q.sd), rr = STN.res && used.includes(p) && STN.res.residuals[used.indexOf(p)];
    if (rr && rr.dL > 0) { const k = Math.min(40, rr.dL * 2000) / rr.dL; ctx.beginPath(); ctx.moveTo(x, y); ctx.lineTo(x + rr.dE * k, y - rr.dN * k); ctx.stroke(); }   // residual: 2 px per mm
  });
  const c = UI.tab === "station" && STN.res ? STN.res : (S.settings.rstation && S.settings.rstation.E != null && S.settings.rstation.use !== false ? S.settings.rstation : null);
  if (c) { const x = sx(c.E), y = sy(c.N); tri(x, y, 11); ctx.globalAlpha = .25; ctx.fill(); ctx.globalAlpha = 1; ctx.stroke(); ctx.beginPath(); ctx.arc(x, y, 2.5, 0, 7); ctx.fill(); if (c.name) label(c.name, x + 12, y, "#e0662f", 11); }     // the setup point of the file may name it already
  ctx.restore();
}
/* ======================= drawer: rows, log, raw ======================= */
let ROWL = [], ROWN = 0, rowsOld = true;     // rows that fit the search (newest first), how many are in the page
function rowHtml(i) {
  const r = PLAN.rows[i], inf = PLAN.info[i] || {}, notes = (inf.notes || []).filter(t => !/^no ArchSurv/.test(t));
  return '<tr data-i="' + i + '"><td class="muted">' + (i + 1) + '</td><td class="idc">' + esc(r[0]) +
    (notes.length ? '<div class="sub' + (notes.some(t => /^gap|used/.test(t)) ? " warn" : "") + '">' + esc(notes.join(" · ")) + "</div>" : "") +
    '</td><td>' + typeTag(i, inf) + "</td>" + [1, 2, 3].map(c => '<td class="num' + (EDIT && PLAN.editable ? ' ed" data-c="' + c + '" title="Double-click: change' : "") + '">' + esc(r[c]) + "</td>").join("") + '<td class="cd">' + esc(r[4]) + "</td></tr>";
}
function moreRows(upto) {
  if (ROWN >= ROWL.length) return;
  const to = Math.min(ROWL.length, Math.max(upto || 0, ROWN + 150));
  $("rows").insertAdjacentHTML("beforeend", ROWL.slice(ROWN, to).map(rowHtml).join("")); ROWN = to; if (sel) highlightRow();
}
function renderRows() {
  const n = PLAN.rows.length;
  $("noRows").style.display = n ? "none" : "";
  drawerInfo(); rowsOld = !UI.drawer || UI.dtab !== "rows"; if (rowsOld) return;     // drawn when it is opened
  const q = $("search").value.trim().toLowerCase(); ROWL = [];
  for (let i = n - 1; i >= 0; i--) { const r = PLAN.rows[i]; if (!q || r[0].toLowerCase().includes(q) || r[4].toLowerCase().includes(q)) ROWL.push(i); }
  $("rows").innerHTML = ""; ROWN = 0; moreRows();
}
$("dRows").addEventListener("scroll", () => { const b = $("dRows"); if (b.scrollTop + b.clientHeight > b.scrollHeight - 600) moreRows(); }, {passive: true});
$("rows").addEventListener("click", e => { const tr = e.target.closest("tr"); if (tr && !e.target.closest("input") && !popStays()) selectRow(+tr.dataset.i, true, "", false); });
$("rows").addEventListener("dblclick", e => {
  const tr = e.target.closest("tr"); if (!tr) return;
  const td = e.target.closest("td.ed"); if (td && EDIT) { cellEdit(td, +tr.dataset.i, +td.dataset.c); return; }
  const c = e.target.closest("td"); selectRow(+tr.dataset.i, true, ["id", "id", "id", "x", "y", "z", "code"][c ? c.cellIndex : 0], false);
});
// edit mode: a coordinate typed into the table (the height above all); written like a moved point
function cellEdit(td, i, c) {
  if (td.querySelector("input")) return;
  const old = PLAN.rows[i][c], inp = document.createElement("input"); inp.className = "cell mono"; inp.value = old;
  td.textContent = ""; td.appendChild(inp); inp.focus(); inp.select();
  let done = false;
  const finish = async (save) => {
    if (done) return; done = true;
    const v = inp.value.trim().replace(",", ".");
    if (!save || v === old || v === "") { td.textContent = old; return; }
    if (!/^-?\d+(\.\d+)?$/.test(v)) { toast("A number, e.g. 16.981", true); td.textContent = old; return; }
    const r = PLAN.rows[i], m = {row: i, x: +r[1], y: +r[2], z: c === 3 ? +v : null}; if (c === 1) m.x = +v; if (c === 2) m.y = +v;
    td.textContent = v;
    try { const j = await api("/api/edit/move", {moves: [m]}); toast(j.msg + " · Ctrl+Z undoes it"); } catch (e) { toast(e.message, true); td.textContent = old; }
  };
  inp.addEventListener("keydown", e => { if (e.key === "Enter") { e.preventDefault(); finish(true); } else if (e.key === "Escape") { e.stopPropagation(); finish(false); } else if (e.key === "Tab") { e.preventDefault(); finish(true).then(() => { const nx = td.parentNode.querySelector('td.ed[data-c="' + (c % 3 + 1) + '"]'); if (nx) cellEdit(nx, i, c % 3 + 1); }); } });
  inp.addEventListener("blur", () => finish(true));
}
$("search").addEventListener("input", () => UI.dtab === "db" ? renderDbRows() : UI.dtab === "finds" ? renderFinds() : renderRows());
function highlightRow(scroll) {
  document.querySelectorAll("#rows tr.sel").forEach(t => t.classList.remove("sel"));
  const L = !sel ? [] : sel.row != null ? [sel.row] : sel.line ? rowsOf([sel.line]).reverse() : []; if (!L.length || rowsOld) return;     // as in the list: the newest first
  if (scroll) { const k = ROWL.indexOf(L[0]); if (k >= ROWN) moreRows(k + 20); }
  L.forEach((i, k) => {
    const tr = document.querySelector('#rows tr[data-i="' + i + '"]'); if (!tr) return; tr.classList.add("sel");
    if (scroll && !k) { const b = $("dRows"), y = tr.offsetTop - b.scrollTop; if (y < 34 || y + tr.offsetHeight > b.clientHeight) b.scrollTop = tr.offsetTop - b.clientHeight / 2; }     // jump to it, if it is not in sight
  });
}
const logHtml = (e) => '<li class="' + esc(e.level) + '"><span class="lv"></span><time>' + esc(e.t) + "</time><span>" + esc(e.text) + "</span></li>";
const rawHtml = (e) => "<li><time>" + esc(e.t) + '</time><span style="overflow-wrap:anywhere">' + esc(e.line) + "</span></li>";
function renderLog() {
  $("log").innerHTML = S.log.length ? S.log.map(logHtml).join("") : '<div class="nothing">Nothing yet.</div>';
  $("raw").innerHTML = S.raw.length ? S.raw.map(rawHtml).join("") : '<div class="nothing">No data received yet.</div>';
}

/* ======================= layer names, colours, point symbols ======================= */
function renderLayerNames() {
  const own = S.settings.layer_names || {}, LY = layerSettings();
  if (document.activeElement !== $("lnField")) $("lnField").value = own.field || "";
  if (document.activeElement !== $("lnTpl")) $("lnTpl").value = own.field === "Template" ? (own.tpl || LY.tpl || "") : (own.tpl || "");
  $("lnTplBox").style.display = $("lnField").value === "Template" ? "" : "none";
  $("lnColBox").style.display = DBD.headers.length ? "" : "none";
  $("dbColsList").innerHTML = dbSorted().map(h => '<option value="' + esc(h) + '">').join("");
  const ex = [...LYR.values()].filter(L => !L.special).slice(0, 3).map(L => L.name);
  $("lnPreview").innerHTML = (own.field ? "" : "<b>" + esc(LY.field === "Template" ? LY.tpl : LY.field) + "</b>" + (ex.length ? ": " : "")) + ex.map(n => "<code>" + esc(n) + "</code>").join(", ") + (LYR.size > 3 ? " …" : "");
}
let lnT = null;
async function saveLayerNames() {
  const field = $("lnField").value, tpl = $("lnTpl").value.trim();
  S.settings.layer_names = {field, tpl: field === "Template" ? tpl : ""};
  $("lnTplBox").style.display = field === "Template" ? "" : "none";
  try { await api("/api/settings", {layer_names: S.settings.layer_names}); S = await api("/api/state"); applyState(); renderLayerNames(); } catch (e) { toast(e.message, true); }
}
$("lnField").addEventListener("change", () => { if ($("lnField").value === "Template" && !$("lnTpl").value.trim()) $("lnTpl").value = layerSettings().tpl || "ID_Code"; saveLayerNames(); });
$("lnTpl").addEventListener("input", () => { clearTimeout(lnT); lnT = setTimeout(saveLayerNames, 500); });
function addTplCol() {
  const c = $("lnColPick").value.trim(); if (!c) return; if (!DBD.headers.includes(c)) { toast("No such column: " + c, true); return; }
  const t = $("lnTpl"), [sep] = tplParse(t.value || "ID"); t.value = (t.value.trim() ? t.value.trim() + sep : "") + "[" + c + "]"; $("lnColPick").value = ""; saveLayerNames();
}
$("lnColAdd").onclick = addTplCol;
$("lnColPick").addEventListener("change", () => { if (DBD.headers.includes($("lnColPick").value.trim())) addTplCol(); });
$("lnColPick").addEventListener("keydown", e => { if (e.key === "Enter") addTplCol(); });
// the columns of the database, alphabetically (for the lists that filter while typing)
const dbSorted = () => DBD.headers.slice().sort(natCmp);
// a colour written in a cell: #rgb, #rrggbb, rgb(r,g,b), "r,g,b", "r;g;b", "r g b"
function parseColor(v) {
  v = String(v == null ? "" : v).trim(); let m = /^#?([0-9a-f]{6})$/i.exec(v);
  if (m && (v[0] === "#" || /[a-f]/i.test(v))) return "#" + m[1].toLowerCase();
  if ((m = /^#([0-9a-f]{3})$/i.exec(v))) return "#" + m[1].split("").map(c => c + c).join("").toLowerCase();
  m = /^(?:rgba?\s*\()?\s*(\d{1,3})\s*[,; ]\s*(\d{1,3})\s*[,; ]\s*(\d{1,3})\s*(?:[,; ]\s*[\d.]+\s*)?\)?$/i.exec(v);
  if (m && m.slice(1, 4).every(x => +x <= 255)) return "#" + m.slice(1, 4).map(x => (+x).toString(16).padStart(2, "0")).join("");
  return null;
}
function colorColumn(col) {     // most filled cells of the column are colours
  const i = DBD.headers.indexOf(col); if (i < 0) return false;
  let n = 0, c = 0; for (const r of Object.values(DBD.rows)) { const v = r[i]; if (v == null || !String(v).trim()) continue; n++; if (parseColor(v)) c++; }
  return n > 0 && c / n >= 0.8;
}

const PALETTE = ["#e6194b", "#3cb44b", "#4363d8", "#f58231", "#911eb4", "#42d4f4", "#f032e6", "#9a6324", "#469990", "#800000", "#808000", "#000075", "#bfef45", "#fabed4", "#ffd8b1", "#aaffc3", "#dcbeff", "#a9a9a9"];
function dbValues(col) {
  const i = DBD.headers.indexOf(col), cnt = new Map(); if (i < 0) return [];
  for (const r of Object.values(DBD.rows)) { const v = r[i] == null ? "" : String(r[i]); cnt.set(v, (cnt.get(v) || 0) + 1); }
  return [...cnt.entries()].sort((a, b) => natCmp(a[0], b[0]));
}
function renderDbColors() {
  const dc = S.settings.db_colors || {col: "", map: {}};
  $("dbColBox").style.display = DBD.headers.length ? "" : "none";
  $("dbColHint").textContent = DBD.headers.length ? "" : "Colours from the database: load a table in Map & data › Database.";
  const col = DBD.headers.includes(dc.col) ? dc.col : "";
  if (document.activeElement !== $("dbColCol")) $("dbColCol").value = col;
  const rgbCols = dbSorted().filter(colorColumn);
  $("dbRgbList").innerHTML = rgbCols.map(h => '<option value="' + esc(h) + '">').join("");
  $("dbColFrom").style.display = col && !dc.direct && rgbCols.length ? "" : "none";
  const vals = col ? dbValues(col) : [];
  if (col && dc.direct) {
    $("dbColList").innerHTML = '<div class="hint">The column holds colour values: each line or polygon takes the colour written for its feature.</div>' +
      vals.slice(0, 200).map(([v, n]) => { const c = parseColor(v); return '<label><span class="sw" style="background:' + esc(c || "transparent") + '"></span>' + esc(v || "(empty)") + "<small>" + n + "</small></label>"; }).join("");
  } else {
    $("dbColList").innerHTML = vals.slice(0, 200).map(([v, n]) => '<label><input type="color" data-v="' + esc(v) + '" value="' + esc((dc.map || {})[v] || "#808080") + '"' + ((dc.map || {})[v] ? "" : ' style="opacity:.35"') + ">" + esc(v || "(empty)") + "<small>" + n + "</small></label>").join("");
  }
  $("dbColBtns").style.display = col ? "" : "none";
  $("dbColAuto").style.display = col && !dc.direct ? "" : "none";
}
let dcT = null;
function saveDbColors(dc) {
  S.settings.db_colors = dc; draw(); renderLayerPanel();
  clearTimeout(dcT); dcT = setTimeout(() => api("/api/settings", {db_colors: dc}).catch(e => toast(e.message, true)), 250);
}
$("dbColCol").addEventListener("change", () => {
  const col = $("dbColCol").value.trim(); if (col && !DBD.headers.includes(col)) { toast("No such column: " + col, true); return; }
  const dc = Object.assign({map: {}}, S.settings.db_colors, {col, direct: !!col && colorColumn(col)}); saveDbColors(dc); renderDbColors();
});
$("dbColTake").onclick = () => {     // colour of each value: the colour in that column on the first row with the value
  const dc = Object.assign({map: {}}, S.settings.db_colors), src = $("dbColSrc").value.trim(), i = DBD.headers.indexOf(dc.col), j = DBD.headers.indexOf(src);
  if (i < 0 || j < 0) { toast("Choose a column with colour values", true); return; }
  const map = Object.assign({}, dc.map), seen = new Set();
  for (const r of Object.values(DBD.rows)) { const v = r[i] == null ? "" : String(r[i]), c = parseColor(r[j]); if (c && !seen.has(v)) { seen.add(v); map[v] = c; } }
  saveDbColors(Object.assign(dc, {map, direct: false})); renderDbColors(); toast(seen.size + " colours taken from " + src);
};
$("dbColList").addEventListener("input", e => { const i = e.target.closest("[data-v]"); if (!i) return; const dc = Object.assign({}, S.settings.db_colors); dc.map = Object.assign({}, dc.map, {[i.dataset.v]: i.value}); i.style.opacity = 1; saveDbColors(dc); });
$("dbColAuto").onclick = () => { const col = $("dbColCol").value; if (!col) return; const map = {}; dbValues(col).forEach(([v], k) => map[v] = PALETTE[k % PALETTE.length]); saveDbColors({col, map}); renderDbColors(); };
$("dbColClear").onclick = () => { saveDbColors({col: "", map: {}}); renderDbColors(); };

function renderSymZoom() {
  const box = $("symZoom"); if (box.contains(document.activeElement)) return;
  box.innerHTML = '<span class="h">Symbol</span><span class="h">up to … m wide</span><span class="h">size ×</span>' + Object.keys(SYMZ_DEF).map(t => {
    const z = symZ(t);
    return "<span>" + esc(SYMZ_NAMES[t]) + '</span><input type="number" min="0" step="5" data-sz="' + t + '" data-p="w" value="' + z.w + '"><input type="number" min="0.2" max="5" step="0.1" data-sz="' + t + '" data-p="f" value="' + z.f + '">';
  }).join("");
}
let szT = null;
$("symZoom").addEventListener("input", e => {
  const i = e.target.closest("[data-sz]"); if (!i || i.value === "") return;
  const m = Object.assign({}, S.settings.sym_zoom), t = i.dataset.sz; m[t] = Object.assign({}, m[t], {[i.dataset.p]: +i.value});
  S.settings.sym_zoom = m; draw();
  clearTimeout(szT); szT = setTimeout(() => api("/api/settings", {sym_zoom: m}).catch(er => toast(er.message, true)), 400);
});
$("symZoomReset").onclick = () => { S.settings.sym_zoom = {}; api("/api/settings", {sym_zoom: {}}).catch(e => toast(e.message, true)); renderSymZoom(); draw(); };

$("codesFrom").addEventListener("click", async () => {
  try { const j = await api("/api/edit/codesfrom", {}); if (!j.cancelled) toast(j.msg); } catch (e) { toast(e.message, true); }
});
/* ======================= the table of features (drawer): what is measured, the feature sheet, the database ======================= */
let FSEL = null, FEATS = null, FT = {headers: [], key: "", all: []};     // FT.all: [feature number, cells]
function itemFeature(it) {
  if (it.f != null && it.f !== "") return parseInt(it.f, 10);
  const r = PLAN.rows[it.k === "line" ? it.rows[0] : it.row], d = r && parseId(r[0]); return d ? d.n : null;
}
function featIndex() {      // feature number -> its items in the plan
  if (FEATS && FEATS.v === PLAN.v && FEATS.n === PLAN.items.length) return FEATS.m;
  const m = new Map();
  for (const it of PLAN.items) { if (it.k === "pt" && (it.t === "station" || it.t === "vertex" && PLAN.info[it.row].geom)) continue; const n = itemFeature(it); if (n == null) continue; if (!m.has(n)) m.set(n, []); m.get(n).push(it); }
  FEATS = {v: PLAN.v, n: PLAN.items.length, m}; return m;
}
function featFacts(n) {     // what is measured of a feature in this file: [how many of what, max H, min H]
  const c = {}, its = featIndex().get(n) || [], e = its.length && featRange(String(n).padStart(4, "0"));
  for (const it of its) if (!(it.k === "pt" && PLAN.info[it.row].kind === "posthole")) { const g = it.k === "pt" ? it.t : GKIND(it); c[g] = (c[g] || 0) + 1; }
  return [countText(c), e ? fmt(e[0]) : "", e ? fmt(e[1]) : ""];
}
function buildFeatures() {
  const H = DBD.headers, k = H.indexOf(DBD.key), rest = H.map((h, i) => i).filter(i => i !== k), have = new Set();
  const all = (DBD.all || []).map(([n, r]) => { have.add(n); return [n, [k >= 0 ? r[k] : ""].concat(featFacts(n), rest.map(i => r[i]))]; });
  for (const n of featIndex().keys()) if (!have.has(n)) all.push([n, [String(n)].concat(featFacts(n), rest.map(() => ""))]);
  all.sort((a, b) => (a[0] == null) - (b[0] == null) || a[0] - b[0]);
  const key = DBD.key || "Feature"; FT = {key, all, headers: [key].concat(["Measured", "Max H", "Min H"].map(h => H.includes(h) ? h + " (survey)" : h), rest.map(i => H[i]))};
}
// order of the columns and hidden ones are kept (UI.dbcols), a filter per column
let DBFILT = {};
function dbCols() {
  const st = UI.dbcols || {}, H = FT.headers, order = (st.order || []).filter(h => H.includes(h));
  H.forEach((h, i) => { if (!order.includes(h)) order.splice(i < 4 ? i : order.length, 0, h); });
  return order.filter(h => !(st.hidden || []).includes(h)).map(h => H.indexOf(h));
}
function saveDbCols(st) { UI.dbcols = st; saveView(); renderDbTable(true); }
const cellText = v => String(v == null ? "" : v);
function ownCell(n, h, v) { return n != null && SH.fields.some(f => f[0] === h) && (v === "" || v === ((SH.features[n] || {})[h] || "")); }     // written in the feature sheet, not in the database
function renderDbTable(head) {
  if (UI.dtab !== "db") return;
  buildFeatures(); const cols = dbCols(), body = $("dbRows");
  if (body.contains(document.activeElement)) {     // somebody writes there: only the other cells
    const by = new Map(FT.all.map(x => [String(x[0]), x[1]]));
    body.querySelectorAll("tr").forEach(tr => { const r = by.get(tr.dataset.n); if (r) cols.forEach((i, c) => { const td = tr.children[c], v = cellText(r[i]); if (c && td && td !== document.activeElement && td.textContent !== v) td.textContent = v; }); });
    return;
  }
  $("noDb").style.display = FT.all.length ? "none" : "";
  if (head !== false || !$("dbHead").children.length) {
    $("dbHead").innerHTML = FT.all.length ? "<tr>" + cols.map(i => '<th draggable="true" data-col="' + esc(FT.headers[i]) + '" title="Drag to move the column">' + esc(FT.headers[i]) + "</th>").join("") + "</tr>" +
      '<tr class="dbf">' + cols.map(i => '<th><input type="text" data-f="' + esc(FT.headers[i]) + '" value="' + esc(DBFILT[FT.headers[i]] || "") + '" placeholder="filter"></th>').join("") + "</tr>" : "";
  }
  renderDbRows();
}
function renderDbRows() {
  const fi = featIndex(), cols = dbCols(), q = $("search").value.trim().toLowerCase(), own = !UI.ftall && fi.size > 0, out = []; let n = 0, left = 0;
  const fl = Object.entries(DBFILT).filter(([h, v]) => v && FT.headers.includes(h)).map(([h, v]) => [FT.headers.indexOf(h), v.toLowerCase()]);
  for (const [f, r] of FT.all) {
    const here = fi.has(f), txt = v => cellText(v).toLowerCase(); if (own && !here) { left++; continue; }
    if (q && !r.some(v => txt(v).includes(q)) || fl.some(([i, v]) => !txt(r[i]).includes(v))) continue;
    if (++n > 2000) continue;
    out.push("<tr" + (f == null ? "" : ' data-n="' + f + '"') + ' class="' + (here ? "" : "off") + (f != null && f === FSEL ? " sel" : "") + '"' + (here ? "" : ' title="not in this survey file"') + ">" + cols.map((i, c) => {
      const v = cellText(r[i]), h = FT.headers[i];
      return c === 0 && f != null ? "<td><b>" + esc(v) + '</b> <button class="mini" data-sh title="Feature sheet">✎</button></td>' : ownCell(f, h, v) ? '<td class="ed" data-h="' + esc(h) + '">' + esc(v) + "</td>" : '<td title="' + esc(v) + '">' + esc(v.slice(0, 120)) + "</td>";
    }).join("") + "</tr>");
  }
  $("dbRows").innerHTML = out.join(""); FT.info = n + (n === 1 ? " feature" : " features") + (left ? " · " + left + " more, not in this file" : "") + (n > 2000 ? " · the first 2000 are shown" : ""); drawerInfo();
}
$("dbHead").addEventListener("input", e => { const f = e.target.closest("[data-f]"); if (f) { DBFILT[f.dataset.f] = f.value; renderDbRows(); } });
let dbDrag = null;
$("dbHead").addEventListener("dragstart", e => { const th = e.target.closest("[data-col]"); if (th) { dbDrag = th.dataset.col; e.dataTransfer.effectAllowed = "move"; } });
$("dbHead").addEventListener("dragover", e => { if (dbDrag && e.target.closest("[data-col]")) e.preventDefault(); });
$("dbHead").addEventListener("drop", e => {
  const th = e.target.closest("[data-col]"); if (!th || !dbDrag || th.dataset.col === dbDrag) return; e.preventDefault();
  const order = dbCols().map(i => FT.headers[i]), st = Object.assign({}, UI.dbcols), hidden = (st.hidden || []).filter(h => FT.headers.includes(h));
  const from = order.indexOf(dbDrag); order.splice(from, 1);
  const r = th.getBoundingClientRect(), to = order.indexOf(th.dataset.col) + (e.clientX > r.left + r.width / 2 ? 1 : 0);
  order.splice(to, 0, dbDrag); st.order = order.concat(hidden); dbDrag = null; saveDbCols(st);
});
$("dbColsBtn").onclick = () => {
  const st = UI.dbcols || {}, hidden = st.hidden || [], shown = dbCols().map(i => FT.headers[i]), list = shown.concat(FT.headers.filter(h => !shown.includes(h)));
  const tg = (a, t, on) => '<label class="toggle"><span>' + t + '</span><input type="checkbox" data-t="' + a + '"' + (on ? " checked" : "") + "></label>";
  const pop = placePop("<h5>Table of features</h5>" + tg("own", "Only those of this file", !UI.ftall) + tg("zoom", "Zoom to the clicked feature", UI.dbzoom) + '<div class="subs" style="max-height:min(230px,34vh)">' + list.map(h => '<label class="sub"><input type="checkbox" data-hc="' + esc(h) + '"' + (hidden.includes(h) ? "" : " checked") + ">" + esc(h) + "</label>").join("") + "</div>" +
    '<div class="btns"><button class="btn" data-a="all">Show all</button><button class="btn" data-a="reset">Original order</button></div><button class="btn" data-a="fields">Fields of the feature sheet…</button>', W - 290, H - 40);
  pop.addEventListener("change", e => {
    const c = e.target, t = c.dataset.t; if (t === "own") { UI.ftall = !c.checked; saveView(); renderDbRows(); return; } if (t === "zoom") { UI.dbzoom = c.checked; saveView(); if (c.checked && FSEL != null) dbSelect(FSEL); return; }
    const s2 = Object.assign({}, UI.dbcols), hd = new Set(s2.hidden || []); c.checked ? hd.delete(c.dataset.hc) : hd.add(c.dataset.hc); s2.hidden = [...hd]; saveDbCols(s2);
  });
  popDo(pop, {all: () => { saveDbCols(Object.assign({}, UI.dbcols, {hidden: []})); closePop(); }, reset: () => { saveDbCols(Object.assign({}, UI.dbcols, {order: []})); closePop(); }, fields: () => { closePop(); fieldsDialog(); }});
};
function dbSelect(n, scroll) {
  FSEL = n; const its = featIndex().get(n) || [];
  document.querySelectorAll("#dbRows tr").forEach(t => { const on = t.dataset.n === String(n); t.classList.toggle("sel", on); if (on && scroll) t.scrollIntoView({block: "nearest"}); });
  HL.clear(); for (const it of its) if (it.L && it.t !== "vertex") HL.add(it.L);
  if (its.length && UI.dbzoom) fit(itemsBounds(its, 1));
  $("cursor").textContent = its.length ? "Feature " + n + " · " + [...HL].join(", ") : "Feature " + n + " is not in this survey";
  renderLayerPanel(); draw();
}
$("dbRows").addEventListener("click", e => {
  const tr = e.target.closest("tr[data-n]"); if (!tr) return; const n = +tr.dataset.n;
  if (e.target.closest("[data-sh]")) { openSheet(n); return; }
  dbSelect(n); if (!e.target.closest(".ed")) $("dDb").focus({preventScroll: true});
});
$("dbRows").addEventListener("dblclick", e => { const tr = e.target.closest("tr[data-n]"); if (tr && !e.target.closest(".ed")) openSheet(+tr.dataset.n); });
$("dDb").addEventListener("keydown", e => {
  if (e.key !== "ArrowDown" && e.key !== "ArrowUp" || e.target !== $("dDb")) return; e.preventDefault();
  const trs = [...document.querySelectorAll("#dbRows tr[data-n]")]; if (!trs.length) return;
  let i = trs.findIndex(t => +t.dataset.n === FSEL); i = i < 0 ? 0 : Math.max(0, Math.min(trs.length - 1, i + (e.key === "ArrowDown" ? 1 : -1)));
  dbSelect(+trs[i].dataset.n, true);
});
/* ---- cells to write in (class ed): a click, Tab, Enter and the arrows; written when the cell is left ---- */
function cellTable(body, save, after) {
  const into = td => { if (!td) return; open(td); td.focus(); getSelection().selectAllChildren(td); };
  const open = td => { if (!td.isContentEditable) { td.contentEditable = "true"; td.dataset.was = td.textContent; } };
  body.addEventListener("mousedown", e => { const td = e.target.closest(".ed"); if (td) open(td); });
  body.addEventListener("keydown", e => {
    const td = e.target.closest(".ed"), k = e.key; if (!td) return;
    if (k === "Escape") { e.stopPropagation(); td.textContent = td.dataset.was; td.blur(); return; }
    if (k !== "Enter" && k !== "Tab" && k !== "ArrowDown" && k !== "ArrowUp") return; e.preventDefault();
    let to; if (k === "Tab") { const L = [...body.querySelectorAll(".ed")]; to = L[L.indexOf(td) + (e.shiftKey ? -1 : 1)]; } else { const tr = td.parentElement[k === "ArrowUp" ? "previousElementSibling" : "nextElementSibling"]; to = tr && tr.children[td.cellIndex]; }
    if (to && to.classList.contains("ed")) into(to); else td.blur();
  });
  body.addEventListener("focusout", async e => {
    const td = e.target.closest(".ed"); if (!td) return; td.removeAttribute("contenteditable");
    const v = td.textContent.trim(), was = td.dataset.was || ""; td.textContent = v;
    if (v !== was) { try { await save(td, v); } catch (er) { toast(er.message, true); td.textContent = was; } }
    if (!body.contains(e.relatedTarget)) after();
  });
}
cellTable($("dbRows"), async (td, v) => { const j = await api("/api/sheet/save", {n: +td.parentElement.dataset.n, values: {[td.dataset.h]: v}}); if (j.warn) toast(j.warn, true); }, () => renderDbTable(false));

/* ======================= sounds: high = taken, two low = look at it, long low = lost or failed ======================= */
let AC = null;
const SND = {ok: [[1320, .11]], warn: [[440, .16], [440, .16]], err: [[220, .7]]};
const isWarn = t => /^gap|used|without prism|its neighbours|point before|outside the limit/.test(t);
function sound(seq) {
  if (!S || !S.settings.sounds) return;
  try {
    AC = AC || new (window.AudioContext || window.webkitAudioContext)(); if (AC.state === "suspended") AC.resume();
    let t = AC.currentTime + .02;
    for (const [f, d] of seq) {
      const o = AC.createOscillator(), g = AC.createGain(); o.frequency.value = f; o.connect(g); g.connect(AC.destination);
      g.gain.setValueAtTime(0, t); g.gain.linearRampToValueAtTime(.4, t + .01); g.gain.setValueAtTime(.4, t + d - .03); g.gain.linearRampToValueAtTime(0, t + d);
      o.start(t); o.stop(t + d); t += d + .06;
    }
  } catch (e) {}
}
$("sndTest").onclick = () => { sound(SND.ok); setTimeout(() => sound(SND.warn), 700); setTimeout(() => sound(SND.err), 1600); };
/* ---- the key that measures (a Bluetooth button or foot pedal sends one) ---- */
const keyName = k => k === " " ? "Space" : k;
function renderMeasuring() {
  const s = S.settings, n = ((s.limit || {}).p || []).length;
  $("measKey").value = s.meas_key ? keyName(s.meas_key) : ""; $("measKeyX").classList.toggle("hidden", !s.meas_key);
  $("limInfo").textContent = n ? "The limit of the excavation has " + n + " corners." : "No limit of the excavation yet. Draw it, or take a polygon of the plan (click it, ⋯).";
  $("limDraw").textContent = n ? "Draw it anew" : "Draw the limit"; $("limDel").classList.toggle("hidden", !n);
}
// a key pressed in the field is only proposed; it measures after "Use this key", and never while it is chosen
let newKey = "";
function proposeKey(k) {
  newKey = k; $("measKeyNew").classList.toggle("hidden", !k);
  $("measKeyNew").firstChild.innerHTML = 'Use the key <b class="mono">' + esc(keyName(k)) + "</b> to measure?";
}
$("measKey").onkeydown = e => {
  if (e.key === "Tab" || /^(Shift|Control|Alt|Meta|Escape)$/.test(e.key)) return;
  e.preventDefault(); e.stopPropagation(); if (!e.repeat) proposeKey(e.key);
};
$("measKey").onfocus = e => { e.target.value = "press a key…"; };
$("measKey").onblur = renderMeasuring;
$("measKeyOk").onclick = e => { e.currentTarget.blur(); saveSetting("meas_key", newKey); proposeKey(""); renderMeasuring(); };
$("measKeyNo").onclick = () => proposeKey("");
$("measKeyX").onclick = () => { saveSetting("meas_key", ""); proposeKey(""); renderMeasuring(); };
/* ---- limit of the excavation ---- */
function setLimit(p) { saveSetting("limit", p ? {p: p.map(q => [+(+q[0]).toFixed(3), +(+q[1]).toFixed(3)])} : {}); renderMeasuring(); draw(); toast(p ? "Limit of the excavation set: a point outside it gives a warning" : "Limit removed"); }
$("limDraw").onclick = () => measOn(true, true);
$("limDel").onclick = () => setLimit(null);
function drawLimit() {
  const p = S && (S.settings.limit || {}).p; if (!p || M3.on) return;
  ctx.save(); ctx.strokeStyle = "#c2255c"; ctx.lineWidth = 1.4; ctx.setLineDash([10, 4, 2, 4]); ctx.beginPath(); p.forEach((q, i) => i ? ctx.lineTo(sx(q[0]), sy(q[1])) : ctx.moveTo(sx(q[0]), sy(q[1]))); ctx.closePath(); ctx.stroke(); ctx.restore();
}
/* ======================= feature sheet ======================= */
let SH = {fields: [], find_fields: [], find_used: {}, features: {}};
const SHK = {text: "Text", long: "Long text", above: "Above", below: "Below", cuts: "Cuts", cutby: "Cut by", same: "Same as"};
function openSheet(n) {
  n = parseInt(n, 10); if (!(n >= 0)) { toast("Which feature? Give a feature number first", true); return; }
  closePop();
  const e = SH.features[n] || {}, rel = k => !["text", "long"].includes(k);
  const vals = f => [...new Set(Object.values(SH.features).map(x => x[f]).filter(Boolean))].sort(natCmp).slice(0, 200);
  const m = featFacts(n);
  modal('<h3>Feature ' + n + "</h3>" + (m[0] ? '<div class="hint">' + esc(m[0]) + (m[1] ? " · H " + m[2] + " – " + m[1] : "") + "</div>" : "") + '<div class="shf">' + SH.fields.map(([f, k], i) => '<label class="f' + (k === "long" ? " w" : "") + '">' + esc(f) +
    (k === "long" ? '<textarea rows="2" data-i="' + i + '">' + esc(e[f]) + "</textarea>" : '<input type="text" data-i="' + i + '" autocomplete="off" value="' + esc(e[f]) + '"' + (rel(k) ? ' placeholder="numbers"' : ' list="shl' + i + '"') + ">" +
      (rel(k) ? "" : '<datalist id="shl' + i + '">' + vals(f).map(v => '<option value="' + esc(v) + '">').join("") + "</datalist>")) + "</label>").join("") + "</div>" +
    '<div class="hint">Nothing has to be filled in. The fields work in layer names, e.g. [' + esc((SH.fields.find(x => x[0] === "Dating") || SH.fields[0] || ["field"])[0]) + "], as colours, and go into GeoPackage and Shapefiles. All features at once: table under the plan, Features.</div>" +
    (SH.path ? '<div class="hint" title="' + esc(SH.path) + '">Written into <b>' + esc(baseName(SH.path)) + "</b> in " + esc(folderOf(SH.path)) + "</div>" : "") +
    '<div class="btns"><button class="btn" id="shFields">Fields…</button><button class="btn" id="mCancel">Cancel</button><button class="btn primary" id="mOk">Save</button></div>');
  $("shFields").onclick = fieldsDialog; $("mCancel").onclick = closeModal;
  $("mOk").onclick = async () => {
    const values = {}; $("modal").querySelectorAll("[data-i]").forEach(x => { values[SH.fields[+x.dataset.i][0]] = x.value; });
    try { const j = await api("/api/sheet/save", {n, values}); closeModal(); toast(j.warn || "Feature " + n + " saved", !!j.warn); } catch (er) { toast(er.message, true); }
  };
}
function fieldsDialog() {
  let F = SH.fields.map(([name, kind]) => ({name, kind, old: name})), G = SH.find_fields.map(name => ({name, old: name}));
  const show = () => {
    const row = (x, i, t) => '<div class="row" data-t="' + t + '" data-i="' + i + '"><input type="text" value="' + esc(x.name) + '" style="flex:1">' +
      (t === "f" ? "<select>" + Object.entries(SHK).map(([k, v]) => '<option value="' + k + '"' + (k === x.kind ? " selected" : "") + ">" + v + "</option>").join("") + "</select>" : "") + '<button class="mini" data-a="up" title="Up">↑</button><button class="mini" data-a="del" title="Remove">✕</button></div>';
    modal('<h3>Fields</h3><div class="hint">Of the feature sheet. Relations take feature numbers; the other side is filled in by itself.</div><div class="fldl">' + F.map((x, i) => row(x, i, "f")).join("") + '</div><button class="btn" id="fAdd">+ Field</button>' +
      '<div class="hint">Of finds and samples</div><div class="fldl">' + G.map((x, i) => row(x, i, "g")).join("") + '</div><button class="btn" id="gAdd">+ Field</button><div id="fldWarn"></div>' +
      '<div class="btns"><button class="btn" id="mCancel">Cancel</button><button class="btn primary" id="mOk">Save</button></div>');
    $("modal").querySelectorAll(".fldl .row").forEach(d => {
      const L = d.dataset.t === "f" ? F : G, i = +d.dataset.i;
      d.querySelector("input").oninput = e => { L[i].name = e.target.value.trim(); };
      if (d.querySelector("select")) d.querySelector("select").onchange = e => { L[i].kind = e.target.value; };
      d.querySelector('[data-a="up"]').onclick = () => { if (i) { [L[i - 1], L[i]] = [L[i], L[i - 1]]; show(); } };
      d.querySelector('[data-a="del"]').onclick = () => { L.splice(i, 1); show(); };
    });
    $("fAdd").onclick = () => { F.push({name: "", kind: "text"}); show(); }; $("gAdd").onclick = () => { G.push({name: ""}); show(); };
    const lost = SH.fields.map(x => x[0]).filter(n => !F.some(f => f.old === n)).map(n => [n, Object.values(SH.features).filter(x => x[n]).length]).concat(SH.find_fields.filter(n => !G.some(f => f.old === n)).map(n => [n, SH.find_used[n] || 0])).filter(x => x[1]);
    if (lost.length) { $("fldWarn").innerHTML = '<div class="alert warn">' + lost.map(x => esc(x[0]) + ": " + x[1] + (x[1] === 1 ? " entry is" : " entries are")).join(", ") + " deleted.</div>"; $("mOk").textContent = "Delete and save"; }
    $("mCancel").onclick = closeModal;
    $("mOk").onclick = async () => { try { await api("/api/sheet/fields", {fields: F, finds: G}); closeModal(); toast("Fields saved"); } catch (e) { toast(e.message, true); } };
  };
  show();
}
/* ======================= finds and samples ======================= */
let FND = {fields: [], rows: []}, fndT = 0;
async function loadFinds() { try { FND = await api("/api/finds"); } catch (e) { return; } if (UI.dtab === "finds") renderFinds(); }
function findsSoon() { if (UI.dtab !== "finds" || $("dFinds").contains(document.activeElement)) return; clearTimeout(fndT); fndT = setTimeout(loadFinds, 400); }
function renderFinds() {
  const q = $("search").value.trim().toLowerCase(), F = FND.fields;
  $("noFinds").style.display = FND.rows.length ? "none" : "";
  $("findHead").innerHTML = FND.rows.length ? "<tr>" + ["No.", "", "Feature", "Letter means"].concat(F, ["E", "N", "H", "Code", "File"]).map(h => "<th>" + esc(h) + "</th>").join("") + "</tr>" : "";
  $("findRows").innerHTML = FND.rows.map((r, i) => {
    const add = F.map(f => r.add[f] || ""), txt = [r.n, r.kind, r.f, r.mat, r.id, r.code, r.file].concat(add).join(" ").toLowerCase();
    return q && !txt.includes(q) ? "" : '<tr data-i="' + i + '" title="' + esc(r.id) + '"><td><b>' + r.n + "</b></td><td>" + r.kind + "</td><td>" + r.f + "</td><td>" + esc(r.mat) + "</td>" +
      add.map((v, k) => '<td class="ed" data-f="' + k + '">' + esc(v) + "</td>").join("") + '<td class="num">' + esc(r.e) + '</td><td class="num">' + esc(r.nn) + '</td><td class="num">' + esc(r.h) + "</td><td>" + esc(r.code.replace(/^-+$/, "")) + "</td><td>" + esc(r.file) + "</td></tr>";
  }).join("");
  drawerInfo();
}
$("findRows").addEventListener("click", e => { const tr = e.target.closest("tr"); if (!tr || e.target.closest(".ed")) return; const r = FND.rows[+tr.dataset.i]; if (r.row != null) selectRow(r.row, true); else { pick = {x: +r.e, y: +r.nn}; V.cx = +r.e; V.cy = +r.nn; if (V.s < 30) V.s = 60; saveView(); draw(); } });
cellTable($("findRows"), async (td, v) => { const r = FND.rows[+td.parentElement.dataset.i], f = FND.fields[+td.dataset.f]; await api("/api/finds/save", {id: r.id, values: {[f]: v}}); r.add[f] = v; }, findsSoon);
$("fdFields").onclick = fieldsDialog;
$("fdTags").onclick = $("exTags").onclick = tagsDialog;
document.querySelectorAll("[data-table]").forEach(b => b.onclick = async () => { try { toast("Saved: " + (await api("/api/table/save", {what: b.dataset.table})).path); } catch (e) { toast(e.message, true); } });
/* ---- tags on paper ---- */
async function tagsDialog() {
  await loadFinds(); if (!FND.rows.length) { toast("No finds or samples yet", true); return; }
  modal('<h3>Tags for finds and samples</h3><div class="row"><label class="f">Which<select id="tgKind"><option value="find">finds</option><option value="sample">samples</option></select></label>' +
    '<label class="f">From no.<input type="number" id="tgA" min="0"></label><label class="f">to<input type="number" id="tgB" min="0"></label></div>' +
    '<label class="f">On an A4 page<select id="tgSize"><option value="2x4">8 tags (105 × 74 mm)</option><option value="2x7">14 tags (105 × 42 mm)</option><option value="3x8">24 tags (70 × 37 mm)</option></select></label>' +
    '<div class="hint" id="tgInfo"></div><div class="btns"><button class="btn" id="mCancel">Cancel</button><button class="btn primary" id="mOk">Print…</button></div>');
  const kind = () => FND.rows.filter(r => r.kind === $("tgKind").value), pick_ = () => kind().filter(r => r.n >= +$("tgA").value && r.n <= +$("tgB").value);
  const range = () => { const L = kind(); $("tgA").value = L.length ? L[0].n : 0; $("tgB").value = L.length ? L[L.length - 1].n : 0; info(); };
  const info = () => { const n = pick_().length, [c, r] = $("tgSize").value.split("x"); $("tgInfo").textContent = n + (n === 1 ? " tag, " : " tags, ") + Math.ceil(n / (c * r)) + (n > c * r ? " pages" : " page") + ". Print at 100 % (actual size)."; $("mOk").disabled = !n; };
  if (!kind().length) $("tgKind").value = "sample";
  $("tgKind").onchange = range; $("tgA").oninput = $("tgB").oninput = $("tgSize").onchange = info; range();
  $("mCancel").onclick = closeModal;
  $("mOk").onclick = () => { const L = pick_(), z = $("tgSize").value; closeModal(); printOut(tagsHtml(L, z), "A4 portrait"); };
}
function tagsHtml(L, size) {
  const [c, r] = size.split("x").map(Number), per = c * r, proj = S.settings.project ? projTitle(S.settings.project) : "", w = 210 / c, h = Math.floor(2970 / r) / 10, big = h > 60;
  let out = "";
  for (let p = 0; p < L.length; p += per) out += '<div class="tgp">' + L.slice(p, p + per).map((x, i) =>
    '<div class="tag1" style="left:' + (i % c) * w + "mm;top:" + Math.floor(i / c) * h + "mm;width:" + w + "mm;height:" + h + "mm;font-size:" + (big ? 11 : 8) + 'pt"><div class="t1"><span>' + esc(proj) + "</span><span>" + esc(x.day) + '</span></div><div class="t2"><b>' + (x.kind === "find" ? "Find " : "Sample ") + x.n + "</b><b>Feature " + x.f + "</b></div>" +
    "<div>" + [x.mat].concat(FND.fields.map(f => x.add[f] ? f + ": " + x.add[f] : "")).filter(Boolean).map(esc).join(" · ") + '</div><div class="t3">' + esc(x.id) + " · E " + esc(x.e) + " N " + esc(x.nn) + " H " + esc(x.h) + "</div></div>").join("") + "</div>";
  return out;
}
/* ======================= on paper ======================= */
function printOut(html, page) {
  $("print").innerHTML = html; document.body.classList.add("paper");
  $("printCss").textContent = "@page{size:" + page + ";margin:0}";
  setTimeout(() => window.print(), 150);
}
addEventListener("afterprint", () => { $("print").innerHTML = $("printCss").textContent = ""; document.body.classList.remove("paper"); });
let PRN = null;
const PAPER = {A4: [297, 210], A3: [420, 297]};
function prnSize() { const [a, b] = PAPER[PRN.paper], w = PRN.land ? a : b, h = PRN.land ? b : a; return {w, h, iw: w - 20, ih: h - 36}; }     // mm: page, picture (10 mm margins, title below)
function printBar(on) {
  $("mapbox").classList.toggle("printing", on);
  if (!on) { PRN = null; $("measBox").classList.add("hidden"); draw(); return; }
  freePlan(); if (M3.on) set3d(false); if (MEAS) measOn(false); if (EDIT) editOn(false); if (GRID) gridEnd();
  PRN = Object.assign({paper: "A4", land: true, scale: 50, title: ""}, S.settings.print);
  const box = $("measBox"), opt = (L, v) => L.map(([k, t]) => '<option value="' + k + '"' + (String(k) === String(v) ? " selected" : "") + ">" + t + "</option>").join("");
  box.classList.remove("hidden");
  box.innerHTML = '<div class="prn"><select id="prP">' + opt([["A4", "A4"], ["A3", "A3"]], PRN.paper) + '</select><select id="prL">' + opt([["1", "landscape"], ["", "portrait"]], PRN.land ? "1" : "") + '</select><select id="prS">' + opt([10, 20, 25, 50, 100, 200, 250, 500, 1000].map(x => [x, "1:" + x]), PRN.scale) +
    '</select><input type="text" id="prT" placeholder="Title" maxlength="80" value="' + esc(PRN.title) + '"><button class="btn primary" id="prGo">Print…</button><button class="mini" id="prX">Close</button></div>';
  const upd = () => { Object.assign(PRN, {paper: $("prP").value, land: !!$("prL").value, scale: +$("prS").value, title: $("prT").value}); saveSetting("print", Object.assign({}, PRN)); prnFit(); };
  ["prP", "prL", "prS"].forEach(i => $(i).onchange = upd); $("prT").oninput = upd; $("prX").onclick = () => printBar(false); $("prGo").onclick = printPlan; prnFit();
}
function prnFit() { const z = prnSize(), m = PRN.scale / 1000, k = Math.min(W / (z.iw * m), H / (z.ih * m)) * .86; if (V.s > k || V.s < k / 4) V.s = k; draw(); }
function drawPrint() {     // the page, always in the middle: move the plan under it
  if (!PRN || PRN.busy) return;
  const z = prnSize(), w = z.iw * PRN.scale / 1000 * V.s, h = z.ih * PRN.scale / 1000 * V.s, x = (W - w) / 2, y = (H - h) / 2;
  ctx.save(); ctx.fillStyle = "rgba(20,24,30,.35)"; ctx.beginPath(); ctx.rect(0, 0, W, H); ctx.rect(x, y, w, h); ctx.fill("evenodd"); ctx.strokeStyle = colors().accent; ctx.lineWidth = 1.5; ctx.strokeRect(x, y, w, h); ctx.restore();
}
async function printPlan() {     // the plan drawn once more at the size of the paper, by the same code as on the screen
  const z = prnSize(), k = 96 / 25.4, keep = {V: Object.assign({}, V), sel, pick, grid: UI.grid, HOV, HL}, th = document.documentElement.dataset.theme, m = PRN.scale / 1000;
  const vb = [V.cx - z.iw * m / 2, V.cy - z.ih * m / 2, V.cx + z.iw * m / 2, V.cy + z.ih * m / 2];
  PRN.busy = true; $("prGo").disabled = true; $("prGo").textContent = "…";
  const frame = () => { DPR = PRN.paper === "A3" ? 2.5 : 3.1; W = z.iw * k; H = z.ih * k; cv.width = Math.round(W * DPR); cv.height = Math.round(H * DPR); V.s = k / m; render(); };
  document.documentElement.dataset.theme = "light"; COL = null; colors().bg = "#fff"; sel = pick = HOV = null; HL = new Set(); UI.grid = false;
  let url = "";
  try {
    frame();
    if ((S.settings.map_on && CRS) || LAYERS.some(L => L.on && L.kind === "wms")) { await new Promise(r => setTimeout(r, 4500)); frame(); }     // map pictures come over the net
    url = cv.toDataURL("image/jpeg", .93);
  } catch (e) { toast("The map cannot be printed: its server does not allow it. Switch the map off and print again.", true); }
  document.documentElement.dataset.theme = th; COL = null; sel = keep.sel; pick = keep.pick; HOV = keep.HOV; HL = keep.HL; UI.grid = keep.grid; Object.assign(V, keep.V); PRN.busy = false; $("prGo").disabled = false; $("prGo").textContent = "Print…"; resize();
  if (url) printOut(planPage(url, z, vb, m), PRN.paper + (PRN.land ? " landscape" : " portrait"));
}
function planPage(url, z, vb, m) {     // everything around the picture, in millimetres of the paper
  const st = [.1, .2, .5, 1, 2, 5, 10, 20, 50, 100, 200].find(s => s / m >= 38) || 500, X = x => 10 + (x - vb[0]) / m, Y = y => 10 + (vb[3] - y) / m, o = [], bot = 10 + z.ih, T = (x, y, s, t, a) => '<text x="' + x + '" y="' + y + '" font-size="' + s + '"' + (a || "") + ">" + esc(t) + "</text>";
  const n = v => String(+v.toFixed(1));
  for (let x = Math.ceil(vb[0] / st) * st; x <= vb[2]; x += st) {
    if (X(x) > 14 && X(x) < 6 + z.iw) o.push(T(X(x) + .8, 13, 2.2, "E " + n(x)));
    for (let y = Math.ceil(vb[1] / st) * st; y <= vb[3]; y += st) o.push('<path d="M' + (X(x) - 2) + " " + Y(y) + "h4M" + X(x) + " " + (Y(y) - 2) + 'v4"/>');
  }
  for (let y = Math.ceil(vb[1] / st) * st; y <= vb[3]; y += st) if (Y(y) > 18 && Y(y) < bot - 3) o.push(T(11, Y(y) - .8, 2.2, "N " + n(y)));
  const bar = [.1, .2, .5, 1, 2, 5, 10, 20, 50, 100].filter(s => s / m <= 60).pop() || .1, bw = bar / m, bx = z.w - 28 - bw, s = S.settings, L = z.w - 10;
  const north = '<g transform="translate(' + (L - 7) + "," + (bot + 11) + ')"><path d="M0 -6L2.6 5L0 3.2L-2.6 5Z" fill="#000" stroke="none"/>' + T(0, -6.6, 2.6, "N", ' text-anchor="middle"') + "</g>";
  const scale = '<path d="M' + bx + " " + (bot + 9) + "h" + bw + "v1.6h-" + bw + 'z"/><path d="M' + bx + " " + (bot + 9) + "h" + bw / 2 + "v1.6h-" + bw / 2 + 'z" fill="#000"/>' + T(bx, bot + 7.8, 2.4, "0") + T(bx + bw, bot + 7.8, 2.4, bar + " m", ' text-anchor="middle"') + T(bx, bot + 14, 2.2, "1:" + PRN.scale + " · on paper " + n(bw) + " mm - print at 100 %");
  const who = [s.project ? projTitle(s.project) : "", S.dataset ? S.dataset.name : "", s.crs ? s.crs + " " + s.crs_name : "local system"].filter(Boolean).join(" · ");
  return '<svg class="planp" xmlns="http://www.w3.org/2000/svg" width="' + z.w + 'mm" height="' + z.h + 'mm" viewBox="0 0 ' + z.w + " " + z.h + '" font-family="Arial,Helvetica,sans-serif" fill="none" stroke="#000" stroke-width=".18"><image href="' + url + '" x="10" y="10" width="' + z.iw + '" height="' + z.ih + '" preserveAspectRatio="none"/>' +
    '<g stroke="#555">' + o.filter(x => x[1] === "p").join("") + '</g><g fill="#333" stroke="#fff" stroke-width=".7" paint-order="stroke">' + o.filter(x => x[1] === "t").join("") + '</g><rect x="10" y="10" width="' + z.iw + '" height="' + z.ih + '" stroke-width=".35"/><g fill="#000" stroke="none">' +
    T(10, bot + 6.5, 4.6, PRN.title || (s.project ? projTitle(s.project) : S.dataset ? S.dataset.name : ""), ' font-weight="bold"') + T(10, bot + 11, 2.7, who) + T(10, bot + 14.6, 2.7, "Printed " + new Date().toLocaleDateString("sv") + " with AS4Field " + S.version) + "</g>" + north + '<g>' + scale.replace(/<text/g, '<text fill="#000" stroke="none"') + "</g></svg>";
}
$("exPlan").onclick = () => printBar(true);
/* ======================= end of the day ======================= */
const mb = b => b > 1e9 ? (b / 1e9).toFixed(1) + " GB" : (b / 1e6).toFixed(1) + " MB";
const DAY = [["transfer", "master file"], ["gpkg", "GeoPackage"], ["dxf", "DXF"], ["shp", "Shapefiles"], ["report", "report"], ["backup", "backup"]];
let dayAsked = false;     // the place for the backup: the fields are opened once, until it is chosen
function renderDay() {
  const s = S.settings, d = s.day_do || {}, p = !!s.project;
  document.querySelectorAll("[data-day]").forEach(x => { x.checked = !!d[x.dataset.day]; });
  $("dayMaster").classList.toggle("hidden", !s.master); $("dayBkOn").classList.toggle("hidden", !p); $("dayBk").style.display = p && d.backup ? "" : "none";
  $("dayNoProj").style.display = p ? "none" : ""; $("dayCols").classList.toggle("hidden", !(d.gpkg || d.shp) || !featureCols().some(L => L.length));
  const where = p && d.backup && !s.backup_dir, t = DAY.filter(([k]) => d[k] && (k !== "transfer" || s.master) && (k !== "backup" || p)).map(x => x[1]).join(", ") + (where ? " (where to?)" : "");
  if (where && !dayAsked) $("dayMore").open = dayAsked = true;
  $("daySum").textContent = t ? t[0].toUpperCase() + t.slice(1) : "Choose what is done";
  ["dayCheck", "dayGo"].forEach(i => $(i).disabled = !S.dataset);
}
document.querySelectorAll("[data-day]").forEach(x => x.onchange = () => { saveSetting("day_do", Object.assign({}, S.settings.day_do, {[x.dataset.day]: x.checked})); });
function rowNear(id, i) {     // the row of a point listed a while ago: others may have been discarded or added since then
  for (let k = 0, n = PLAN.rows.length; k < n; k++) for (const j of [i - k, i + k]) if (PLAN.rows[j] && PLAN.rows[j][0] === id) return j;
  return -1;
}
async function dayCheck() {
  let j; $("dayCheck").disabled = true; $("dayCheck").textContent = "Checking…";
  try { j = await api("/api/day"); } catch (e) { toast(e.message, true); }
  $("dayCheck").disabled = false; $("dayCheck").textContent = "Check the measurements"; if (!j) return;
  for (const c of j.checks) c.rows = c.rows.map(i => [i, (PLAN.rows[i] || [""])[0]]);
  const L = (c, all) => c.rows.slice(0, all ? 400 : 6).map(([i, id]) => '<button class="mini mono" data-r="' + i + '">' + esc(id) + "</button>").join("") + (!all && c.rows.length > 6 ? '<button class="mini" data-more="1">… all</button>' : "");
  $("dayList").innerHTML = j.checks.length ? j.checks.map((c, k) => '<div class="alert warn" data-k="' + k + '"><b>' + c.rows.length + "</b> " + esc(c.what) + '<div class="ids">' + L(c) + "</div></div>").join("") : '<div class="alert info">✓ Nothing to look at was found in ' + j.n + " measurements.</div>";
  $("dayList").onclick = e => {
    const b = e.target.closest("button"); if (!b) return;
    if (b.dataset.more) { const d = b.closest("[data-k]"); d.querySelector(".ids").innerHTML = L(j.checks[+d.dataset.k], true); return; }
    const id = b.textContent, i = rowNear(id, +b.dataset.r); if (i < 0) { b.remove(); toast(id + " is not in the survey file any more"); } else selectRow(i, true);
  };
  const b = j.backup;
  $("dayBkInfo").textContent = b ? b.n + " files, " + mb(b.size) + (b.left ? "; left out: " + b.left + (b.left === 1 ? " photo or video" : " photos and videos") + " in the folder, " + mb(b.lsize) : "") + (b.outside.length ? ". Not in the project folder, so not in the backup: " + b.outside.join(", ") : "") : "";
}
$("dayCheck").onclick = dayCheck;
$("dayGo").onclick = async () => {
  const b = $("dayGo"); b.disabled = true; b.textContent = "Working…"; $("dayRes").innerHTML = "";
  if (saveT) { clearTimeout(saveT); const p = pending; pending = {}; await api("/api/settings", p).catch(() => {}); }
  try { const j = await api("/api/day/end", {}); $("dayRes").innerHTML = j.res.length ? j.res.map(([ok, t]) => '<div class="alert ' + (ok ? "info" : "warn") + '">' + (ok ? "✓ " : "✗ ") + esc(t) + "</div>").join("") : '<div class="hint">Nothing was chosen.</div>'; } catch (e) { toast(e.message, true); }
  b.disabled = false; b.textContent = "Finish the day";
};
async function projRestore() {
  let j; try { j = await api("/api/browse", {kind: "zip", start: S.settings.backup_dir}); } catch (e) { toast(e.message, true); return; }
  if (!j.path) return;
  modal('<h3>Open a backup</h3><div class="path"><b>' + esc(baseName(j.path)) + '</b></div><div class="hint">It is unpacked into a new folder with this name and opened as a project of its own. The present project stays as it is.</div>' +
    '<div class="row"><label class="f">Put the new folder into<input type="text" id="rsF"></label><button class="btn" id="rsB">Browse</button></div><div class="btns"><button class="btn" id="mCancel">Cancel</button><button class="btn primary" id="mOk">Open</button></div>');
  $("rsF").value = S.settings.project ? folderOf(folderOf(S.settings.project)) : S.settings.out_dir;
  $("rsB").onclick = async () => { try { const k = await api("/api/browse", {kind: "folder", start: $("rsF").value}); if (k.path) $("rsF").value = k.path; } catch (e) { toast(e.message, true); } };
  $("mCancel").onclick = closeModal; $("mOk").onclick = () => projDo("restore", {path: j.path, folder: $("rsF").value});
}
/* ======================= staking out ======================= */
const STKPICK = 2e6;     // STN.pick while a point to stake out is picked in the plan
let stkBusy = false;
function renderStake() {     // the points; before those of a grid a line for the grid
  const L = S.settings.stake || [], G = S.settings.grids || {}; let last = ""; renderGroups();
  $("stkList").innerHTML = L.map((f, i) => {
    const g = f.grid !== last && G[f.grid]; last = f.grid;
    return (g ? '<div class="gr" data-g="' + esc(f.grid) + '" title="Move, turn or change the grid"><b>Grid ' + esc(f.grid) + "</b><span>" + g.c + " × " + g.r + " · " + +g.dx.toFixed(3) + (g.dx === g.dy ? "" : " × " + +g.dy.toFixed(3)) + ' m</span><button class="mini" data-a="ed">Move, turn…</button><button class="mini" data-a="del" title="Remove the grid">✕</button></div>' : "") +
      '<div data-i="' + i + '" class="' + (S.stake && S.stake.name === f.name ? "on" : "") + '" title="' + esc(fixTxt(f)) + '"><b>' + esc(f.name) + "</b><span>" + (f.note ? "✓ " + esc(f.note.replace(/^\S+ /, "")) : fixTxt(f)) + '</span><button class="mini" data-a="del" title="Remove from the list">✕</button></div>';
  }).join("");
}
function setStake(L, grids) {
  const left = new Set(L.map(p => p.grid)), G = Object.fromEntries(Object.entries(grids || S.settings.grids || {}).filter(([n]) => left.has(n)));     // a grid without points is gone
  S.settings.stake = L; S.settings.grids = G; renderStake(); draw(); return api("/api/settings", {stake: L, grids: G}).catch(e => toast(e.message, true));
}
async function stakeAdd(p, aim) {     // {name, E, N, H}: into the list, and at once the target
  const L = S.settings.stake || []; let n = p.name || "S1"; if (!p.name) { let k = 1; while (L.some(x => x.name === "S" + k)) k++; n = "S" + k; }
  await setStake(L.filter(x => x.name !== n).concat([{name: n, E: p.E, N: p.N, H: hasZ(p.H) ? p.H : null, note: ""}]));
  if (aim) stakeAim(n); else toast(n + " is in the list of points to stake out");
}
async function stakeAim(name) {
  closePop();
  try { S.stake = (await api("/api/stake/aim", {name})).s; } catch (e) { toast(e.message, true); return; }
  if (S.stake) { freePlan(); V.cx = S.stake.E; V.cy = S.stake.N; saveView(); if (!S.running) toast("Start recording to measure (nothing is written while staking out)"); }
  renderStake(); renderLast(); draw();
}
function stakeGot(s) {
  S.stake = s; renderLast(); draw(); const d = s.dl;
  sound(d <= (S.settings.check_tol || 10) / 1000 ? [[1500, .1], [1500, .1], [1500, .1]] : [[d < .05 ? 1050 : d < .25 ? 700 : 420, .18]]);
}
async function stakeMeasure() {
  if (stkBusy || !S.stake) return; stkBusy = true; renderLast();
  try { const s = (await api("/api/stake/measure", {})).s; if (s.wait) pickBar("Release the measurement on the instrument"); else stakeGot(s); } catch (e) { toast(e.message, true); sound(SND.err); }
  stkBusy = false; renderLast();
}
function stakeHtml(s) {
  const cm = v => Math.abs(v) >= 1 ? Math.abs(v).toFixed(2) + " m" : (Math.abs(v) * 100).toFixed(1) + " cm", go = (v, a, b) => Math.abs(v) < .0005 ? "✓" : (v > 0 ? a : b) + " <b>" + cm(v) + "</b>";
  return '<div class="last-h">Staking out <span class="muted">nothing is recorded</span></div><div class="last-b"><div class="pid">' + esc(s.name) + "</div>" +
    '<div class="hint">Turn the instrument to Hz <b class="mono">' + gon(s.hz) + '</b> gon, distance <b class="mono">' + s.hd.toFixed(2) + " m</b></div>" +
    (s.m ? '<div class="stk"><div>' + go(s.right, "← left", "→ right") + "</div><div>" + go(s.back, "↓ towards the instrument", "↑ away from it") + "</div><div>" + (s.up == null ? '<span class="muted">no height</span>' : go(s.up, "⤒ up", "⤓ down")) + '</div></div><div class="hint">Where the prism has to go, seen from the instrument. Off by ' + cm(s.dl) + ".</div>" : "") +
    '<div class="btns">' + (S.remote ? '<button class="btn primary" id="skM"' + (stkBusy ? " disabled" : "") + ">" + (stkBusy ? "Measuring…" : "Measure") + "</button>" : "") + '<button class="btn" id="skD"' + (s.m ? "" : " disabled") + ' title="The point is marked in the field: note it and go to the next">Marked</button><button class="btn" id="skX">End</button></div></div>';
}
function bindStake() {
  if ($("skM")) $("skM").onclick = stakeMeasure;
  $("skX").onclick = () => { pickBar(""); stakeAim(""); };
  $("skD").onclick = async () => { try { const j = await api("/api/stake/done", {}); S.settings.stake = j.stake; toast(S.stake.name + " marked"); pickBar(""); stakeAim(j.next); } catch (e) { toast(e.message, true); } };
}
$("stkList").onclick = e => {
  const d = e.target.closest("[data-i],[data-g]"), del = e.target.closest('[data-a="del"]'); if (!d) return;
  if (d.dataset.g) { if (del) gridRemove(d.dataset.g); else gridTool(d.dataset.g); return; }
  const L = S.settings.stake, f = L[+d.dataset.i]; if (del) setStake(L.filter(x => x !== f)); else stakeAim(f.name);
};
$("stkPick").onclick = () => stPick(STN.pick === STKPICK ? -1 : STKPICK);
$("stkMore").onclick = e => openMenu(e.currentTarget, [["Empty the list…", stakeEmpty, {a: "empty", danger: true, off: !(S.settings.stake || []).length}]]);
function stakeEmpty() {
  const L = S.settings.stake || []; modal("<h3>Empty the list?</h3><div class=\"hint\">" + L.length + ' points to stake out. What was marked stays in the station log.</div><div class="btns"><button class="btn" id="mCancel">Cancel</button><button class="btn primary" id="mOk">Empty</button></div>');
  $("mCancel").onclick = closeModal; $("mOk").onclick = () => { closeModal(); setStake([]); if (S.stake) stakeAim(""); };
}
/* ---- a grid: moved, and turned around a point of choice; its points are points to stake out ---- */
let GRID = null;     // while it is placed: {g: {E, N, H (corner), c, dx, r, dy, a, pE, pN (rotation point)}, name, old: its name before, drag, snap}
const stakeCol = () => document.documentElement.dataset.theme === "dark" ? "#c79bff" : "#7a3fc4";
function gridNodes(g) {     // [E, N, column, row]; a: direction of the columns in gon, 0 = north
  const w = g.a * Math.PI / 200, c = Math.cos(w), s = Math.sin(w), P = [];
  for (let j = 0; j < g.r; j++) for (let i = 0; i < g.c; i++) P.push([g.E + i * g.dx * c + j * g.dy * s, g.N - i * g.dx * s + j * g.dy * c, i + 1, j + 1]);
  return P;
}
const gridFrame = (g, P) => [P[0], P[g.c - 1], P[P.length - 1], P[P.length - g.c]];
function gridTool(name) {
  if (M3.on) set3d(false); if (MEAS) measOn(false); if (PRN) printBar(false); if (EDIT) editOn(false); if (STN.pick >= 0) stPick(-1); closePop(); freePlan();
  const G = S.settings.grids || {}, d = UI.grid0 || {c: 4, dx: 5, r: 4, dy: 5}; let g = G[name];
  if (g) g = Object.assign({}, g);
  else {
    name = [..."GHIJKLMNOPQRSTUVWXYZABCDEF"].find(x => !G[x]) || "G";
    g = {E: pick ? pick.x : V.cx - (d.c - 1) * d.dx / 2, N: pick ? pick.y : V.cy - (d.r - 1) * d.dy / 2, H: null, c: d.c, dx: d.dx, r: d.r, dy: d.dy, a: 0}; g.pE = g.E; g.pN = g.N;
  }
  GRID = {g, name, old: G[name] ? name : "", drag: null, snap: null}; pick = null; cv.classList.add("measuring"); $("mapbox").classList.add("placing");
  const F = gridNodes(g), xs = F.map(p => sx(p[0])), ys = F.map(p => sy(p[1])), x0 = Math.min(...xs), x1 = Math.max(...xs), y0 = Math.min(...ys), y1 = Math.max(...ys);
  if (x0 < 0 || y0 < 0 || x1 > W || y1 > H || x1 - x0 + y1 - y0 < 100) { const e = F.map(p => p[0]), n = F.map(p => p[1]), k = Math.max(g.dx, g.dy); fit([Math.min(...e) - k, Math.min(...n) - k, Math.max(...e) + k, Math.max(...n) + k]); }
  gridBar(); draw();
}
function gridEnd() { GRID = null; toolBar(""); $("mapbox").classList.remove("placing"); cv.classList.remove("measuring"); cv.style.cursor = ""; draw(); }
function gridBar() {
  const f = (k, t, w, after) => "<label>" + t + '<input class="mono" data-g="' + k + '" style="width:' + w + 'px"' + (k === "name" ? ' maxlength="10"' : ' inputmode="decimal"') + ">" + (after || "") + "</label>";
  toolBar('<span class="gh">Drag the grid to move it, <b>●</b> to turn it around <b>⊕</b>. Click a point to put <b>⊕</b> there.</span><span class="gf">' + f("name", "Name", 44) + f("c", "Columns", 38) + f("dx", "every", 50, "m") + f("r", "Rows", 38) + f("dy", "every", 50, "m") + f("a", "Direction", 64, "gon") + f("E", "Corner E", 98) + f("N", "N", 98) + f("H", "H", 58) + "</span>",
    [GRID.old && ["Remove…", () => gridRemove(GRID.old), {a: "del"}], ["Cancel", gridEnd, {a: "x", title: "Esc"}], ["Done", () => gridDone(), {a: "ok", primary: true}]]);
  $("measBox").querySelector(".gf").oninput = e => gridTyped(e.target); gridFill();
}
function gridFill() {     // the fields, except the one somebody types in
  const g = GRID.g, v = {name: GRID.name, c: g.c, r: g.r, dx: +g.dx.toFixed(4), dy: +g.dy.toFixed(4), a: +(((g.a % 400) + 400) % 400).toFixed(4), E: fmt(g.E), N: fmt(g.N), H: g.H == null ? "" : fmt(g.H)};
  $("measBox").querySelectorAll("[data-g]").forEach(i => { if (i !== document.activeElement) i.value = v[i.dataset.g]; });
}
function gridTyped(inp) {
  const g = GRID.g, k = inp.dataset.g, v = stNum(inp.value); let ok = true;
  if (k === "name") { GRID.name = inp.value.trim(); ok = /^[^\s,;]{1,10}$/.test(GRID.name) && (GRID.name === GRID.old || !(S.settings.grids || {})[GRID.name]); }
  else if (k === "H") { ok = !Number.isNaN(v); if (ok) g.H = v; }
  else if (v == null || Number.isNaN(v)) ok = false;
  else if (k === "a") gridTurn(v);
  else if (k === "E") gridShift(v - g.E, 0); else if (k === "N") gridShift(0, v - g.N);
  else if (k === "c" || k === "r") { ok = v >= 1 && v % 1 === 0 && v * (k === "c" ? g.r : g.c) <= 600; if (ok) g[k] = v; }
  else { ok = v > 0; if (ok) g[k] = v; }
  inp.classList.toggle("no", !ok); $("measBox").querySelector('[data-a="ok"]').disabled = !!$("measBox").querySelector(".no"); draw();
}
function gridShift(dE, dN) {     // a rotation point that lies on the grid goes along
  const g = GRID.g, on = gridNodes(g).some(p => Math.hypot(p[0] - g.pE, p[1] - g.pN) < .002);
  g.E += dE; g.N += dN; if (on) { g.pE += dE; g.pN += dN; }
}
function gridTurn(a) {
  const g = GRID.g, w = (a - g.a) * Math.PI / 200, c = Math.cos(w), s = Math.sin(w), x = g.E - g.pE, y = g.N - g.pN;
  g.E = g.pE + x * c + y * s; g.N = g.pN - x * s + y * c; g.a = a;
}
const gridHandle = () => { const g = GRID.g, w = g.a * Math.PI / 200; return [sx(g.pE) + 96 * Math.sin(w), sy(g.pN) - 96 * Math.cos(w)]; };
function gridHit(px, py, r) {     // turn, move or nothing
  const h = gridHandle(); if (Math.hypot(h[0] - px, h[1] - py) < r) return "turn";
  const P = gridNodes(GRID.g); if (P.some(p => Math.hypot(sx(p[0]) - px, sy(p[1]) - py) < r)) return "move";
  return inPoly(px, py, gridFrame(GRID.g, P).map(p => [sx(p[0]), sy(p[1])])) ? "move" : "";
}
function gridDown(px, py, r) {
  const m = gridHit(px, py, r), g = GRID.g; if (!m) return false;
  let ref = null, bd = Infinity; for (const p of gridNodes(g)) { const d = Math.hypot(sx(p[0]) - px, sy(p[1]) - py); if (d < bd) { bd = d; ref = p; } }     // the node nearest to the mouse snaps
  GRID.drag = {m, px, py, on: false, x: wx(px), y: wy(py), E: g.E, N: g.N, ref, off: g.a - gridAngle(px, py)}; return true;
}
const gridAngle = (px, py) => Math.atan2(wx(px) - GRID.g.pE, wy(py) - GRID.g.pN) * 200 / Math.PI;
function gridMove(px, py, alt) {
  const d = GRID.drag, g = GRID.g; if (!d.on && Math.hypot(px - d.px, py - d.py) < 5) return; d.on = true; GRID.snap = null;
  const near = (x, y) => { const q = alt ? null : editSnap(x, y, -1, 12); return q && q.snap === "point" ? q : null; };
  if (d.m === "turn") {
    const q = near(px, py); if (q && Math.hypot(q.x - g.pE, q.y - g.pN) > .01) { GRID.snap = q; gridTurn(Math.atan2(q.x - g.pE, q.y - g.pN) * 200 / Math.PI); } else { const a = gridAngle(px, py) + d.off; gridTurn(alt ? a : Math.round(a)); }
  } else {
    let e = wx(px) - d.x, n = wy(py) - d.y; const q = near(sx(d.ref[0] + e), sy(d.ref[1] + n)); if (q) { GRID.snap = q; e = q.x - d.ref[0]; n = q.y - d.ref[1]; }
    gridShift(d.E + e - g.E, d.N + n - g.N);
  }
  gridFill(); draw();
}
function gridClick(px, py) {     // the rotation point: a point of the plan or of the grid, else where the click was
  const g = GRID.g, q = editSnap(px, py, -1, PICK_R), n = gridNodes(g).find(p => Math.hypot(sx(p[0]) - px, sy(p[1]) - py) < PICK_R);
  const t = n || (q && q.snap === "point" ? [q.x, q.y] : [wx(px), wy(py)]); g.pE = t[0]; g.pN = t[1]; draw();
}
async function gridDone(sure) {
  const q = GRID, g = q.g, n = q.name, L = S.settings.stake || [], G = Object.assign({}, S.settings.grids), at = L.findIndex(p => p.grid && p.grid === q.old);
  const was = new Map(L.filter(p => p.grid && p.grid === q.old).map(p => [p.name.slice(q.old.length), p]));
  const pts = gridNodes(g).map(([E, N, i, j]) => { const o = was.get(i + "-" + j), p = {name: n + i + "-" + j, E: +E.toFixed(4), N: +N.toFixed(4), H: g.H, note: "", grid: n}; if (o && o.note && Math.hypot(o.E - p.E, o.N - p.N) < .0015) p.note = o.note; return p; });
  const lost = [...was.values()].filter(p => p.note).length - pts.filter(p => p.note).length;
  if (lost && !sure) {
    modal("<h3>Move points that are marked?</h3><div class=\"hint\">" + lost + (lost === 1 ? " point of this grid is" : " points of this grid are") + " marked in the field already. " + (lost === 1 ? "It gets" : "They get") + ' a new place and count as not marked. What was marked stays in the station log.</div><div class="btns"><button class="btn" id="mCancel">Cancel</button><button class="btn primary" id="mOk">Go on</button></div>');
    $("mCancel").onclick = closeModal; $("mOk").onclick = () => { closeModal(); gridDone(true); }; return;
  }
  const nm = new Set(pts.map(p => p.name)), M = L.filter(p => !(p.grid && p.grid === q.old) && !nm.has(p.name)); M.splice(at < 0 ? M.length : at, 0, ...pts);
  delete G[q.old]; G[n] = g; UI.grid0 = {c: g.c, dx: g.dx, r: g.r, dy: g.dy}; saveView(); gridEnd(); await setStake(M, G);
  if (S.stake) stakeAim(M.some(p => p.name === S.stake.name) ? S.stake.name : "");
}
function gridRemove(n) {
  const L = S.settings.stake || [], k = L.filter(p => p.grid === n).length;
  modal("<h3>Remove the grid " + esc(n) + '?</h3><div class="hint">' + k + ' points to stake out. What was marked stays in the station log.</div><div class="btns"><button class="btn" id="mCancel">Cancel</button><button class="btn primary" id="mOk">Remove</button></div>');
  $("mCancel").onclick = closeModal;
  $("mOk").onclick = async () => { const G = Object.assign({}, S.settings.grids); delete G[n]; closeModal(); closePop(); if (GRID) gridEnd(); await setStake(L.filter(p => p.grid !== n), G); if (S.stake && !S.settings.stake.some(p => p.name === S.stake.name)) stakeAim(""); };
}
$("stkGrid").onclick = () => GRID ? gridEnd() : gridTool();
function showStakePop(f, px, py) {
  const pop = placePop("<h4>" + esc(f.name) + '</h4><div class="chips"><span class="chip">To stake out</span>' + (f.grid ? '<span class="chip">Grid <b>' + esc(f.grid) + "</b></span>" : "") + "</div>" + kvHtml([["X / E", fmt(f.E)], ["Y / N", fmt(f.N)], ["Z / H", f.H == null ? "–" : fmt(f.H)]]) + (f.note ? '<div class="hint">✓ ' + esc(f.note) + "</div>" : "") +
    '<div class="btns"><button class="btn" data-a="aim">Stake out</button>' + (f.grid ? '<button class="btn" data-a="grid">Move, turn…</button>' : "") + DOTS + "</div>", px, py);
  popDo(pop, {aim: () => stakeAim(f.name), grid: () => gridTool(f.grid), more: b => openMenu(b, [["Copy coordinates", () => copy(fixTxt(f))], ["Remove the point", () => { closePop(); setStake(S.settings.stake.filter(p => p.name !== f.name)); }, {a: "del", danger: true}], f.grid && ["Remove the grid…", () => gridRemove(f.grid), {a: "delg", danger: true}]])});
}
function drawStake() {
  const L = (S && S.settings.stake) || [], G = (S && S.settings.grids) || {}; if ((!L.length && !GRID) || M3.on) return;
  const col = stakeCol(), old = GRID && GRID.old, lines = (g, P) => { ctx.beginPath(); for (let i = 0; i < g.c; i++) { const a = P[i], b = P[P.length - g.c + i]; ctx.moveTo(sx(a[0]), sy(a[1])); ctx.lineTo(sx(b[0]), sy(b[1])); } for (let j = 0; j < g.r; j++) { const a = P[j * g.c], b = P[j * g.c + g.c - 1]; ctx.moveTo(sx(a[0]), sy(a[1])); ctx.lineTo(sx(b[0]), sy(b[1])); } ctx.stroke(); };
  ctx.save(); ctx.strokeStyle = col; ctx.lineWidth = 1; ctx.globalAlpha = .35;
  for (const n in G) if (n !== old) lines(G[n], gridNodes(G[n]));
  ctx.globalAlpha = 1; ctx.lineWidth = 1.8;
  const cross = (x, y, done) => { ctx.beginPath(); ctx.moveTo(x - 7, y); ctx.lineTo(x + 7, y); ctx.moveTo(x, y - 7); ctx.lineTo(x, y + 7); if (done) ctx.arc(x, y, 5, 0, 7); ctx.stroke(); };
  for (const f of L) {
    const x = sx(f.E), y = sy(f.N); if ((f.grid && f.grid === old) || x < -60 || y < -20 || x > W + 20 || y > H + 20) continue;
    const aim = S.stake && S.stake.name === f.name; cross(x, y, f.note); if (aim || V.s > 6 || L.length < 40) label(f.name, x + 10, y - 8, col, 11, 0, "left", false, aim);
  }
  const s = S.stake;
  if (s) { const x = sx(s.E), y = sy(s.N); ctx.lineWidth = 2.4; ctx.beginPath(); ctx.arc(x, y, 14, 0, 7); ctx.stroke(); if (s.m) { const a = sx(s.m[0]), b = sy(s.m[1]); ctx.setLineDash([5, 4]); ctx.beginPath(); ctx.moveTo(a, b); ctx.lineTo(x, y); ctx.stroke(); ctx.setLineDash([]); ctx.beginPath(); ctx.arc(a, b, 4, 0, 7); ctx.fillStyle = col; ctx.fill(); } }
  if (GRID) {
    const g = GRID.g, N = gridNodes(g), F = gridFrame(g, N), h = gridHandle(), X = sx(g.pE), Y = sy(g.pN), hl = colors().hl;
    ctx.fillStyle = col; ctx.globalAlpha = .1; ctx.beginPath(); F.forEach((p, i) => i ? ctx.lineTo(sx(p[0]), sy(p[1])) : ctx.moveTo(sx(p[0]), sy(p[1]))); ctx.fill(); ctx.globalAlpha = .8; ctx.lineWidth = 1.4; lines(g, N); ctx.globalAlpha = 1; ctx.lineWidth = 2;
    for (const p of N) cross(sx(p[0]), sy(p[1])); label(GRID.name + "1-1", sx(N[0][0]) + 10, sy(N[0][1]) + 12, col, 12, 0, "left", false, true);
    ctx.strokeStyle = ctx.fillStyle = hl; ctx.lineWidth = 2.4; ctx.beginPath(); ctx.moveTo(X, Y); ctx.lineTo(h[0], h[1]); ctx.stroke();
    ctx.beginPath(); ctx.arc(h[0], h[1], 9, 0, 7); ctx.fill(); ctx.fillStyle = colors().bg; ctx.beginPath(); ctx.arc(X, Y, 10, 0, 7); ctx.fill(); ctx.stroke(); ctx.beginPath(); ctx.moveTo(X - 10, Y); ctx.lineTo(X + 10, Y); ctx.moveTo(X, Y - 10); ctx.lineTo(X, Y + 10); ctx.stroke();
    if (GRID.snap) { const q = GRID.snap; ctx.strokeRect(sx(q.x) - 9, sy(q.y) - 9, 18, 18); if (q.lab) label(q.lab, sx(q.x) + 14, sy(q.y), hl, 12, 0, "left", false, true); }
  }
  ctx.restore();
}
/* ======================= the database ======================= */
let DBST = null;
const DBF = {path: "dbPath", base_id: "dbBase", table_id: "dbTableId", view_id: "dbView", host: "dbHost", port: "dbPort", dbname: "dbName", user: "dbUser", gs_url: "dbGs"};
async function loadDb(rebuild) {
  try { DBST = await api("/api/db"); DBD = await api("/api/db/data"); SH = await api("/api/sheet"); } catch (e) { return; }
  renderDb(); renderDbColors(); renderLayerNames(); renderDTabs(); renderDbTable(); drawerInfo(); renderDay(); renderGroups(); if (!$("dbMore").contains(document.activeElement)) $("dbMore").open = !DBST.loaded;
  if (rebuild && PLAN.items.length) { buildLayers(); draw(); }
}
function renderDb() {
  if (!DBST) return;
  const c = DBST.cfg || {}, prov = $("dbProv");
  if (!prov.options.length) prov.innerHTML = DBST.providers.map(([v, n]) => '<option value="' + v + '">' + esc(n) + "</option>").join("");
  if (document.activeElement !== prov) prov.value = c.provider || "file";
  const p = prov.value;
  document.querySelectorAll("[data-db]").forEach(el => el.style.display = el.dataset.db.split(" ").includes(p) ? "" : "none");
  for (const [k, id] of Object.entries(DBF)) if (document.activeElement !== $(id)) $(id).value = c[k] || "";
  $("dbPwLabel").textContent = p === "airtable" ? "Personal access token" : "Password";
  $("dbPw").placeholder = DBST.has_secret ? "•••••• (set)" : "kept for this session";
  $("dbRememberBox").style.display = DBST.can_store ? "" : "none";
  $("dbTblLabel").textContent = p === "file" ? "Table / sheet" : p === "filemaker" ? "Layout" : "Table or view";
  const tv = p === "file" ? c.sheet : c.table, ts = $("dbTable");
  if (tv && ![...ts.options].some(o => o.value === tv)) ts.insertAdjacentHTML("beforeend", '<option value="' + esc(tv) + '">' + esc(tv) + "</option>");
  ts.value = tv || "";
  const L = DBST.loaded, ks = $("dbKey"); $("dbClear").classList.toggle("hidden", !L && !DBST.error);
  $("dbKeyList").innerHTML = L ? L.headers.slice().sort(natCmp).map(h => '<option value="' + esc(h) + '">').join("") : "";
  if (document.activeElement !== ks) ks.value = L ? L.key : "";
  $("dbInfo").innerHTML = DBST.error ? '<span style="color:var(--err)">' + esc(DBST.error) + "</span>" :
    L ? esc(L.info) + " · " + L.n + " rows, " + L.keys + " feature numbers in <b>" + esc(L.key) + "</b>" + (PLAN.rows.length ? ", " + L.matched + " of them in this survey" : "") + (L.dupes ? " · " + L.dupes + " rows with a number already used (only the first counts)" : "") + "." : "Not loaded.";
}
function dbCfg() {
  const c = {provider: $("dbProv").value};
  for (const [k, id] of Object.entries(DBF)) c[k] = $(id).value.trim();
  if (c.provider === "file") c.sheet = $("dbTable").value; else c.table = $("dbTable").value;
  if (DBST && DBST.loaded) { const k = $("dbKey").value.trim(); if (DBST.loaded.headers.includes(k)) c.key = k; }
  return c;
}
async function saveDbCfg(extra) {
  const body = Object.assign({cfg: dbCfg()}, extra || {});
  const pw = $("dbPw").value; if (pw) { body.password = pw; body.remember = $("dbRemember").checked; }
  const j = await api("/api/db/config", body); DBST = j.db; if (pw) $("dbPw").value = ""; renderDb(); return j;
}
$("dbProv").addEventListener("change", async () => { $("dbTable").innerHTML = '<option value="">(first)</option>'; try { await saveDbCfg(); } catch (e) { toast(e.message, true); } });
Object.values(DBF).concat(["dbPw"]).forEach(id => $(id).addEventListener("change", () => saveDbCfg().catch(e => toast(e.message, true))));
$("dbTable").addEventListener("change", () => saveDbCfg().catch(e => toast(e.message, true)));
$("dbKey").addEventListener("change", async () => { if (!$("dbKey").value.trim()) return; if (DBST && DBST.loaded && !DBST.loaded.headers.includes($("dbKey").value.trim())) { toast("No such column: " + $("dbKey").value, true); return; } try { await saveDbCfg(); const j = await api("/api/db/load", {}); DBST = j.db; await loadDb(true); } catch (e) { toast(e.message, true); } });
$("dbBrowse").onclick = async () => { try { const j = await api("/api/db/browse", {}); if (j.path) { $("dbPath").value = j.path; $("dbTable").innerHTML = '<option value="">(first)</option>'; await saveDbCfg(); } } catch (e) { toast(e.message, true); } };
$("dbTables").onclick = async () => {
  try { await saveDbCfg(); const j = await api("/api/db/tables", {}), cur = $("dbTable").value;
    $("dbTable").innerHTML = '<option value="">(first)</option>' + (j.tables || []).map(t => '<option value="' + esc(t) + '">' + esc(t) + "</option>").join("");
    $("dbTable").value = (j.tables || []).includes(cur) ? cur : ""; if (!(j.tables || []).length) toast("No tables to choose - the file is one table"); else toast((j.tables || []).length + " found");
  } catch (e) { toast(e.message, true); }
};
$("dbLoad").onclick = async () => { const b = $("dbLoad"); b.disabled = true; b.textContent = "Loading…"; try { await saveDbCfg(); const j = await api("/api/db/load", {}); DBST = j.db; await loadDb(true); toast("Database loaded"); } catch (e) { toast(e.message, true); await loadDb(); } b.disabled = false; b.textContent = "Load"; };
$("dbClear").onclick = async () => { try { await api("/api/db/clear", {}); await loadDb(true); } catch (e) { toast(e.message, true); } };
// the database row of a feature, for hover and pop-ups
function dbFacts(n, max) {
  const r = n != null && DBD.rows[String(n)]; if (!r) return [];
  const out = []; DBD.headers.forEach((h, i) => { const v = r[i] == null ? "" : String(r[i]); if (h !== DBD.key && v.trim() && out.length < (max || 99)) out.push([h, v.length > 80 ? v.slice(0, 78) + "…" : v]); });
  return out;
}

/* ======================= events ======================= */
function connect() {
  const es = new EventSource("/api/events?t=" + encodeURIComponent(TOKEN));
  es.addEventListener("open", () => $("lost").classList.remove("on"));
  es.addEventListener("error", () => $("lost").classList.add("on"));
  es.addEventListener("state", e => { S = JSON.parse(e.data); applyState(); });
  es.addEventListener("dataset", e => { S = JSON.parse(e.data); applyState(); });
  es.addEventListener("status", e => { const d = JSON.parse(e.data); if (S.state !== d.state && (d.state === "error" || d.state === "reconnecting")) sound(SND.err); S.state = d.state; S.state_msg = d.msg; renderStatus(); renderLast(); });
  es.addEventListener("plan", () => loadPlan());
  es.addEventListener("stmeas", e => { const m = JSON.parse(e.data); if (m.error) toast(m.error, true); else if (m.stake) { pickBar(""); stakeGot(m.stake); } else if (m.check) { stWaitEnd(); checkDone(m.check); } else if (STN.wait) stTake(STN.wait, m); });
  es.addEventListener("nextpt", e => { S.settings.next_pt = JSON.parse(e.data); renderLiveCode(); });
  es.addEventListener("target", e => { const d = JSON.parse(e.data); S.target = d; if (pending.target_h == null) S.settings.target_h = d.h; renderTarget(); if (d.old != null) toast("Reflector height " + fmt(d.h) + " taken from the instrument (before: " + fmt(d.old) + ")"); });
  es.addEventListener("reload", () => { clearTimeout(viewT); clearTimeout(saveT); location.reload(); });     // another project
  es.addEventListener("db", () => loadDb(true));
  es.addEventListener("colors", e => { const d = JSON.parse(e.data); S.settings.layer_colors = S.settings.layer_colors || {}; S.settings.layer_colors[d.path] = d.colors; renderLayerPanel(); draw(); });
  es.addEventListener("measurement", async e => {
    const d = JSON.parse(e.data); lastAt = Date.now(); sound((d.m.notes || []).some(isWarn) ? SND.warn : SND.ok); if (!lastSet) lastOpen = innerHeight >= 700;
    await loadPlan();
    if (S.dataset) { S.dataset.n = PLAN.rows.length; renderStatus(); }
    const p = lastPoint();
    if (p) show3(p.x, p.y);
    if (UI.follow && p) { const X = sx(p.x), Y = sy(p.y); if (X < W * .15 || X > W * .85 || Y < H * .15 || Y > H * .85) { V.cx = p.x; V.cy = p.y; saveView(); } }
    draw();
  });
  es.addEventListener("log", e => { const d = JSON.parse(e.data); S.log.unshift(d); const ul = $("log"); if (ul.querySelector(".nothing")) ul.innerHTML = ""; ul.insertAdjacentHTML("afterbegin", logHtml(d)); if (d.level === "error") toast(d.text, true); });
  es.addEventListener("raw", e => { const d = JSON.parse(e.data); S.raw.unshift(d); const ul = $("raw"); if (ul.querySelector(".nothing")) ul.innerHTML = ""; ul.insertAdjacentHTML("afterbegin", rawHtml(d)); });
  es.addEventListener("layers", e => { LAYERS = JSON.parse(e.data); prepareLayers(); });
  es.addEventListener("finder", e => finderEvent(JSON.parse(e.data)));
  es.addEventListener("alert", e => { const d = JSON.parse(e.data); sound(SND.err); if (d.kind === "angles" || d.kind === "zero" || d.kind === "station") anglesAlert(d); });
}
let firstState = true, lastLayerKey = null;
function applyState() {
  if (firstState) {
    Object.assign(UI, S.settings.ui || {});
    if (S.settings.view && S.settings.view.s) V = Object.assign(V, S.settings.view); else fitWhenLoaded = true;
    if ((S.settings.ui || {}).drawer === undefined && innerHeight < 760) UI.drawer = false;
    setTab(UI.tab); setDTab(UI.dtab); renderTools(); firstState = false; document.body.classList.remove("wait");
    if (UI.m3) setTimeout(() => set3d(true), 900);
    loadDb(true);
  }
  $("crsInput").value = (S.settings.crs || "").replace("EPSG:", "");
  setForm(); renderMapSrc(); renderStatus(); renderLog(); renderCrs(); renderSymZoom(); renderLayerNames(); renderDbColors(); renderLast(); if (UI.tab === "station") renderStation();
  LAYERS = S.layers; prepareLayers();
  const lk = JSON.stringify(S.style && [S.style.layers, S.style.mode, S.style.source]);
  if (lk !== lastLayerKey) { lastLayerKey = lk; if (PLAN.items.length) { buildLayers(); draw(); } }
  const path = S.dataset ? S.dataset.path : null;
  if (path !== (PLAN.path || null)) { sel = pick = null; closePop(); }     // another file, or none
  if (!path || S.dataset.v !== PLAN.v || path !== PLAN.path) { PLAN.path = path; loadPlan(); }
}

/* ======================= misc buttons ======================= */
async function exportAs(fmt, cols) { try { const j = await api("/api/export", Object.assign({fmt}, cols == null ? {} : {cols})); if (!j.cancelled) toast("Saved: " + j.path); } catch (e) { toast(e.message, true); } }
// the columns that can go along: [of the feature sheet, of the database], without empty ones and those hidden in the table Features
function featureCols() {
  const hid = (UI.dbcols || {}).hidden || [], used = DBD.headers.filter((h, i) => h !== DBD.key && !hid.includes(h) && Object.values(DBD.rows).some(r => r[i])), db = DBST && DBST.loaded ? DBST.loaded.headers : [];
  return [used.filter(h => !db.includes(h)), used.filter(h => db.includes(h))];
}
document.querySelectorAll("[data-export]").forEach(b => b.addEventListener("click", () => {
  const fmt = b.dataset.export, [a, d] = featureCols(); if (!["gpkg", "shp", "geojson"].includes(fmt) || !a.length && !d.length) { exportAs(fmt); return; }
  const list = (L, t) => L.length ? "<div><b>" + t + ":</b> " + esc(L.slice(0, 12).join(", ")) + (L.length > 12 ? " … (" + L.length + ")" : "") + "</div>" : "", y = S.settings.export_cols;
  modal("<h3>" + b.querySelector("b").textContent + ': take the columns of the features along?</h3><div class="hint">' + list(a, "Feature sheet") + list(d, "Database") + '</div><div class="hint">Every polygon, line and point gets those of its feature. Columns hidden in the table Features stay out.</div><div class="btns"><button class="btn" id="mCancel">Cancel</button><button class="btn' + (y ? "" : " primary") + '" id="mNo">Without</button><button class="btn' + (y ? " primary" : "") + '" id="mOk">With the columns</button></div>');
  const go = cols => { closeModal(); S.settings.export_cols = cols; exportAs(fmt, cols); }; $("mCancel").onclick = closeModal; $("mNo").onclick = () => go(false); $("mOk").onclick = () => go(true); $(y ? "mOk" : "mNo").focus();
}));
function openFolder(what) { api("/api/open", {what}).catch(e => toast(e.message, true)); }
$("openFolder").onclick = () => openFolder();
$("quitBtn").onclick = async () => { try { S = await api("/api/state"); applyState(); } catch (e) {} if (!offerTransfer(quitAsk)) quitAsk(); };
function quitAsk() {
  modal("<h3>Quit AS4Field?</h3><div class=\"hint\">" + (S && S.running ? "Recording stops. Everything received so far is saved." : "Everything is saved.") + '</div><div class="btns"><button class="btn" id="mCancel">Cancel</button><button class="btn primary" id="mOk">Quit</button></div>');
  $("mCancel").onclick = closeModal;
  $("mOk").onclick = async () => { try { await api("/api/quit", {}); } catch (e) {} closeModal(); $("bye").classList.add("on"); };
}
const KEYS = [["A", "Survey and all data"], ["L", "Layers"], ["P", "Panel on / off"], ["H", "Clear the selection of layers"], ["I", "Information on hover on / off"], ["Alt", "Edit: while dragging, no snapping"],
  ["Enter / Backspace", "Ruler, limit: finish / undo a point"], ["your key", "Measure (Survey tab, While measuring)"], ["W A S D  Q E", "3D: fly (Shift: faster, wheel: speed)"], ["Esc", "Close, cancel"]];
function showKeys() {
  const row = (k, t, i) => "<div><i>" + (i || "") + "</i><span>" + esc(t) + "</span><kbd>" + esc(k) + "</kbd></div>";
  modal('<h3>Help</h3><div class="hint">Click a point, line or polygon to see its values; the switch Edit in the pop-up makes them fields. Drag moves the plan, the wheel zooms. The ? in the panel explains a group.</div><div class="keys">' +
    [...document.querySelectorAll(".tgr .iconbtn")].map(b => { const m = /^(.*) \((.+)\)$/.exec(b.title); return row(m[2], m[1], b.innerHTML); }).join("") + KEYS.map(k => row(k[0], k[1])).join("") + "</div>" +
    '<div class="btns"><button class="btn primary" id="mOk">OK</button></div>', "wide");
  $("mOk").onclick = closeModal;
}
$("helpBtn").onclick = showKeys;
document.addEventListener("keydown", e => {
  if (!S) return;
  const act0 = document.activeElement || {}, typing = /^(INPUT|TEXTAREA|SELECT)$/.test(act0.tagName || "") || act0.isContentEditable, modalOn = $("veil").classList.contains("on");
  if (e.key === S.settings.meas_key && !typing && !modalOn && S.running && S.remote) {
    e.preventDefault(); if (act0.blur) act0.blur(); if (!e.repeat) { if (S.stake) stakeMeasure(); else measureNow(); } return;
  }
  if (e.key === "Escape") {
    if (menuEl) { closeMenu(); return; }
    if (EDRAG) { EDRAG = null; cv.classList.remove("dragging"); draw(); return; }
    if (STN.pick >= 0) { stPick(-1); return; }
    if (modalOn) { closeModal(); return; }
    if (M3.on && M3.fly) { flyMode(false); return; }
    if (EDIT && !popEl) { editOn(false); return; }
    if (PRN) { printBar(false); return; }
    if (GRID) { gridEnd(); return; }
    if (MEAS) { measOn(false); return; }
    closePop(); hideTip(); sel = null; pick = null; if (HL.size) { HL.clear(); renderLayerPanel(); } draw(); return;
  }
  if (typing || modalOn || e.altKey) return;
  if ((e.ctrlKey || e.metaKey) && e.key.toLowerCase() === "z") { e.preventDefault(); $("undoBtn").click(); return; }
  if (e.ctrlKey || e.metaKey) return;
  if (M3.on && /^[wasdqe]$/i.test(e.key)) {
    e.preventDefault(); if (!M3.fly) flyMode(true);
    FLY.keys.add(e.key.toLowerCase()); if (e.shiftKey) FLY.keys.add("shift"); flyKick(); return;
  }
  if (M3.on && M3.fly && e.key === "Shift") { FLY.keys.add("shift"); return; }
  if (MEAS && e.key === "Enter") { e.preventDefault(); measEnd(); return; }
  if (MEAS && e.key === "Backspace") { e.preventDefault(); measUndo(); return; }
  const k = e.key;
  const act = {"+": () => zoomAt(1.6, W / 2, H / 2), "=": () => zoomAt(1.6, W / 2, H / 2), "-": () => zoomAt(1 / 1.6, W / 2, H / 2),
    f: () => $("zFit").click(), a: zoomAll, v: viewPop, m: () => measOn(!MEAS), "3": () => set3d(!M3.on), t: () => $("tableBtn").click(),
    e: () => editOn(!EDIT), i: () => { setTips(UI.tips === false); toast("Information on hover: " + (UI.tips ? "on" : "off")); }, p: () => $("sideBtn").click(), h: clearHL, "?": showKeys,
    l: () => { if (!UI.side) $("sideBtn").click(); setTab("layers"); saveView(); setTimeout(() => $("lyFilter").focus(), 50); }}[k.length === 1 ? k.toLowerCase() : k];
  if (act) { e.preventDefault(); act(); }
});
$("rows").addEventListener("mouseover", e => { const tr = e.target.closest("tr"); const i = tr ? +tr.dataset.i : null; if (i !== HOVROW) { HOVROW = i; draw(); } });
$("rows").addEventListener("mouseleave", () => { HOVROW = null; draw(); });
setInterval(() => { const a = $("lastAgo"); if (a && lastAt) { const s = Math.round((Date.now() - lastAt) / 1000); a.textContent = "· " + (s < 60 ? s + " s" : Math.floor(s / 60) + " min") + " ago"; } }, 1000);
matchMedia("(prefers-color-scheme: dark)").addEventListener("change", () => { applyTheme(); draw(); });
new ResizeObserver(resize).observe($("mapbox"));
(async () => {
  try { S = await api("/api/state"); applyState(); } catch (e) { toast(e.message, true); }
  resize(); ports(); connect();
})();
</script>
</body>
</html>
"""


if __name__ == "__main__":
    sys.exit(main())
