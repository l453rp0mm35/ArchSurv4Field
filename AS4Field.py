#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
AS4Field 0.9.4-beta - the ArchSurv field plan in the browser (MIT licence)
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
import urllib.request
import webbrowser
import xml.etree.ElementTree as ET
import zipfile
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, parse_qsl, urlencode, urlparse

AS4FV_VERSION = "0.9.4-beta"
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


def parse_as4(pid):
    """-> dict or None. Feature: leading zeros dropped, padded to 4 digits."""
    m = re.match(r"^(\d{4,6})([A-Za-z])(\d{2})(\d{3,6})$", pid or "")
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


def _text_layout(lines, upto):
    """Columns of line number upto (1-based) as read_text takes them: from a
    header row above it, otherwise point = column 1, code = column 5."""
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
    return {"pid": 0, "e": 1, "n": 2, "z": 3, "code": 4}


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
            new = _edit_text(line, _text_layout(self.raw, r["line"]), field, value)
        return ln, new

    def edit(self, index, field, value):
        """field 'id' or 'code': the new value goes into the raw line."""
        self.edit_many([(index, field, value)])

    def edit_many(self, changes):
        """Several corrections as one step (one undo): [(index, 'id'|'code', value)]."""
        changes = [(i, f, _check_value(v, "point ID" if f == "id" else "code")) for i, f, v in changes]
        if not changes:
            return
        self._remember()
        try:
            if self.fmt == "list":
                for i, f, v in changes:
                    self.rows[i]["row"][0 if f == "id" else 4] = v
            else:
                for i, f, v in changes:
                    ln, new = self._edit_line(i, f, v)
                    self.raw[ln] = new
        except Exception:
            raw, rows, _ = self.history.pop()
            self.raw, self.rows = raw, rows
            raise
        self._save()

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

    def add_vertex(self, run, pos, x, y):
        """A vertex entered by hand between run[pos-1] and run[pos] (run: the row
        indices of a line or polygon in vertex order; pos == len(run): after the
        last one). The new GSI line goes right after the previous vertex, marked as
        keyboard input; the following numbers of the run move up by one where
        needed. Height: between the two neighbours. One undo step."""
        if self.fmt != "gsi":
            raise ValueError("points can be added by hand in GSI survey files only")
        if not (1 <= pos <= len(run)):
            raise ValueError("no place for a vertex there")
        prev = self.rows[run[pos - 1]]
        nxt = self.rows[run[pos]] if pos < len(run) else None
        m = re.match(r"^(\d{4,6})([A-Za-z])(\d{2})(\d{3,6})$", prev["row"][0])
        if not m:
            raise ValueError("%s is not an ArchSurv ID" % prev["row"][0])
        width, seq = len(m.group(4)), int(m.group(4))
        new_id = m.group(1) + m.group(2) + m.group(3) + str(seq + 1).rjust(width, "0")
        changes = []
        if nxt is not None:
            mn = re.match(r"^(\d{4,6})([A-Za-z])(\d{2})(\d{3,6})$", nxt["row"][0])
            if mn and int(mn.group(4)) <= seq + 1:      # no gap: the rest of the run moves up by one
                for k in run[pos:]:
                    mk = re.match(r"^(\d{4,6})([A-Za-z])(\d{2})(\d{3,6})$", self.rows[k]["row"][0])
                    if not mk:
                        continue
                    q = int(mk.group(4)) + 1
                    if len(str(q)) > len(mk.group(4)):
                        raise ValueError("the numbers of this line run out (%s)" % self.rows[k]["row"][0])
                    changes.append((k, "id", mk.group(1) + mk.group(2) + mk.group(3) + str(q).rjust(len(mk.group(4)), "0")))
        if len(str(seq + 1)) > width:
            raise ValueError("the numbers of this line run out")
        # height between the neighbours, by distance along the segment
        za = _fnum(prev["row"][3])
        zb = _fnum(nxt["row"][3]) if nxt else None
        if nxt and za and zb:
            ax, ay, bx, by = float(prev["row"][1]), float(prev["row"][2]), float(nxt["row"][1]), float(nxt["row"][2])
            L = math.hypot(bx - ax, by - ay)
            t = 0.5 if L == 0 else max(0.0, min(1.0, ((x - ax) * (bx - ax) + (y - ay) * (by - ay)) / (L * L)))
            z = za + (zb - za) * t
        else:
            z = za or zb or 0.0
        # the new line, shaped like the previous vertex's measurement
        blocks = [b for _, b in split_blocks([self.raw[prev["line"] - 1]])]
        w = [parse_line(b) for b in blocks if "11" in parse_line(b)][prev["block"]]
        if not all(k in w for k in ("81", "82", "83")):
            raise ValueError("the neighbouring measurement has no coordinates (81-83) to copy the format from - "
                             "switch the instrument to a mask with coordinates")
        star = "*" if w["11"].raw.startswith("*") else ""

        def word(src, value_text):
            if len(value_text) > len(src.data):
                raise ValueError("%s does not fit into the %d characters of this GSI file" % (value_text, len(src.data)))
            return star + src.wi + src.info + "+" + value_text.rjust(len(src.data), "0")

        def coord(src, v):
            div = LENGTH_DIVISOR.get(src.unit, 1000.0)
            n = int(round(abs(v) * div))
            info = src.info[:2] + "1" + src.info[3:]           # input mode 1: entered by hand
            txt = str(n)
            if len(txt) > len(src.data):
                raise ValueError("coordinate does not fit into this GSI file")
            return src.wi + info + ("-" if v < 0 else "+") + txt.rjust(len(src.data), "0")
        id_txt = new_id
        if len(id_txt) > len(w["11"].data):
            short = id_txt.lstrip("0")
            if len(short) <= len(w["11"].data) and restore_as4_id(short.rjust(len(w["11"].data), "0")) == id_txt:
                id_txt = short
        toks = [word(w["11"], id_txt), coord(w["81"], x), coord(w["82"], y), coord(w["83"], z)]
        code = prev["row"][4]
        if code and code.strip("-"):
            toks.append("71....+" + code.rjust(len(w["11"].data), "0"))
        new_line = " ".join(toks) + " "
        before_rows = [list(r["row"]) for r in self.rows]
        self._remember()
        try:
            for k, f, v in changes:
                ln, nl = self._edit_line(k, f, v)
                self.raw[ln] = nl
            base = list(self.raw)
            # right after the previous vertex; if that takes code lines from their
            # measurement (codes 'after' or detected), after those code lines
            spots = [prev["line"]]
            j = prev["line"]
            while j < len(base) and _code_only(base[j]):
                j += 1
            if j != prev["line"]:
                spots.append(j)
            ok = False
            for at in spots:
                self.raw = base[:at] + [new_line] + base[at:]
                rows, _ = convert_raw(self.fmt, self.raw, **self.convert_opts())
                ids = [r["row"][0] for r in rows]
                others = [r["row"] for r in rows if r["row"][0] != new_id]
                expect = [list(r) for r in before_rows]
                for k, f, v in changes:
                    expect[k][0] = v
                if new_id in ids and len(rows) == len(before_rows) + 1 and others == expect:
                    ok = True
                    break
            if not ok:
                raise ValueError("the point could not be added without changing other measurements "
                                 "(check 'The instrument sends' and 'Code lines')")
        except Exception:
            raw, rows, _ = self.history.pop()
            self.raw, self.rows = raw, rows
            self.replan()
            raise
        self._save()
        return new_id, z

    # -- moving points (drag in edit mode) ------------------------------------------------------
    def _gsi_move(self, line, block, x, y, z):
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
            if w is None or w.wi not in ("81", "82", "83"):
                continue
            v = {"81": x, "82": y, "83": z}[w.wi]
            div = LENGTH_DIVISOR.get(w.unit, 1000.0)
            txt = str(int(round(abs(v) * div)))
            if len(txt) > len(w.data):
                raise ValueError("coordinate does not fit into this GSI file")
            star = "*" if toks[i].startswith("*") else ""
            toks[i] = star + w.wi + w.info[:2] + "1" + w.info[3:] + ("-" if v < 0 else "+") + txt.rjust(len(w.data), "0")
            done.add(w.wi)
        if done != {"81", "82", "83"}:
            raise ValueError("this measurement has no coordinates (words 81-83) - it can only be moved when the "
                             "instrument sends coordinates")
        return " ".join(toks)

    def move_many(self, moves):
        """Points moved by hand, one undo step: [(index, x, y, z)]. GSI: the new
        coordinates go into words 81-83, marked as keyboard input; point lists
        and text files: into their columns."""
        if not moves:
            return
        if self.fmt not in ("gsi", "list", "text"):
            raise ValueError("points can be moved in GSI files, point lists and text coordinate files")
        for i, x, y, z in moves:
            if self.rows[i].get("source") == "station":
                raise ValueError("a station cannot be moved")
        self._remember()
        try:
            if self.fmt == "list":
                for i, x, y, z in moves:
                    r = self.rows[i]["row"]
                    r[1], r[2] = "%.3f" % x, "%.3f" % y
                    if z is not None:
                        r[3] = "%.3f" % z
            else:
                for i, x, y, z in moves:
                    r = self.rows[i]
                    ln = r["line"] - 1
                    zz = z if z is not None else (_fnum(r["row"][3]) or 0.0)
                    if self.fmt == "gsi":
                        self.raw[ln] = self._gsi_move(self.raw[ln], r["block"], x, y, zz)
                    else:
                        use = _text_layout(self.raw, r["line"])
                        line = self.raw[ln]
                        for f, v in (("e", x), ("n", y), ("z", zz)):
                            line = _edit_text(line, use, f, "%.3f" % v)
                        self.raw[ln] = line
        except Exception:
            raw, rows, _ = self.history.pop()
            self.raw, self.rows = raw, rows
            raise
        self._save()
        for i, x, y, z in moves:
            r = self.rows[i]["row"] if i < len(self.rows) else None
            if r is None or abs((_fnum(r[1]) or 0) - x) > 0.002 or abs((_fnum(r[2]) or 0) - y) > 0.002:
                self.undo()
                raise ValueError("the moved point is computed from its angles here ('The instrument sends: polar') - "
                                 "it cannot be moved")

    def set_id(self, index, new_id):
        self.edit(index, "id", new_id)

    def set_code(self, index, code):
        self.edit(index, "code", code)

    def delete(self, index):
        self.delete_many([index])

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


def synthesis_features(rows, plan, originfile, epsg):
    """-> [(table, geometry type, coordinates xyz, properties)] in the order and
    with the fields of AS4 Synthesis: polygons (with the postholes), polylines,
    pointdata (with the posthole centres and stations), vertices."""
    elev = plan.get("elev") or {}
    out = []

    def common(feat, code):
        e = elev.get(feat)
        mx, mn = (round(e[0], 3), round(e[1], 3)) if e else (None, None)
        return {"ID": int(feat), "code": code, "maxH": mx, "minH": mn, "maxHtemp": pseudo_date(mx),
                "minHtemp": pseudo_date(mn), "originfile": originfile, "of_epsg": epsg, "IDstring": feat,
                "ID_code": feat + "_" + code, "code_ID": code + "_" + feat}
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


def _plan_features(rows, plan, originfile="", epsg=""):
    return synthesis_features(rows, plan, originfile, epsg)


def export_geojson(path, rows, plan, crs, originfile=""):
    feats = []
    for table, gt, co, props in _plan_features(rows, plan, originfile, crs or ""):
        p = {"layer": table}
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


def export_gpkg(path, rows, plan, crs, originfile="", styles=None):
    """The four layers of AS4 Synthesis as one GeoPackage (3D geometries).
    styles: [(layer, '#rrggbb', [geom_ID])] -> QGIS default styles (layer_styles)
    for polygons and polylines, so the colours come along."""
    if os.path.exists(path):
        os.remove(path)
    m = re.match(r"EPSG:(\d+)$", crs or "")
    srs = int(m.group(1)) if m else -1
    feats = _plan_features(rows, plan, originfile, crs or "")
    tables = collections.OrderedDict([("polygons", ("Polygon", GEOM_FIELDS, [])), ("polylines", ("LineString", GEOM_FIELDS, [])),
                                      ("pointdata", ("Point", POINTDATA_FIELDS, [])), ("vertices", ("Point", VERTEX_FIELDS, []))])
    for table, gt, co, props in feats:
        tables[table][2].append((co, props))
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
    return len(feats)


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


def export_shp(folder, rows, plan, crs, originfile="", prj=None):
    """polygons, polylines, pointdata, vertices as Shapefiles in folder.
    prj: the coordinate system as WKT (written as .prj when given)."""
    os.makedirs(folder, exist_ok=True)
    feats = _plan_features(rows, plan, originfile, crs or "")
    tables = collections.OrderedDict([("polygons", ("Polygon", GEOM_FIELDS, [])), ("polylines", ("LineString", GEOM_FIELDS, [])),
                                      ("pointdata", ("Point", POINTDATA_FIELDS, [])), ("vertices", ("Point", VERTEX_FIELDS, []))])
    for table, gt, co, props in feats:
        tables[table][2].append((co, props))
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
    return len(feats)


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
    data, _ = _http_get(url)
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
        self.cmds = queue.Queue()   # GSI Online commands from AS4Field: [command, event, answer]
        self.port, self.baud, self.parity = mac_port(port), int(baud), parity
        self.bytesize, self.stopbits = int(bytesize), float(stopbits)
        self.label = self.port

    def ask(self, cmd, timeout=20.0):
        """A command to the instrument (GSI Online or GeoCOM) -> its answer line.
        Measurements the instrument sends on its own still go to on_line."""
        if not self.is_alive():
            raise ValueError("not connected to the instrument")
        item = [cmd, threading.Event(), [], timeout]
        self.cmds.put(item)
        item[1].wait(timeout + 2)
        if not item[2]:
            raise ValueError("no answer from the instrument to %s - check that it is switched on and connected" % cmd)
        ans = item[2][0].strip()
        if ans.startswith("%R1P"):
            return ans
        if ans.startswith("@E") or ans.startswith("@W"):
            raise ValueError("the instrument answers %s to %s%s" % (ans, cmd, GSI_ERRORS.get(ans[:5], "")))
        return ans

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
                ser = serial.Serial(self.port, self.baud, timeout=0.3, parity=self.parity,
                                    bytesize=self.bytesize,
                                    stopbits=1 if self.stopbits == 1 else self.stopbits)
                self.status("listening", "%s open - waiting for measurements" % self.port)
                wait = 1.0
                framer = LineFramer()
                waiting, deadline = None, 0
                while not self.halt.is_set():
                    if waiting is None and not self.cmds.empty():
                        waiting = self.cmds.get()
                        ser.write((waiting[0] + "\r\n").encode("ascii"))
                        self.on_talk("-> " + waiting[0])
                        deadline = time.time() + waiting[3]
                    data = ser.read(ser.in_waiting or 1)
                    if data:
                        for line in framer.push(data):
                            if waiting is not None:          # the answer to AS4Field's command
                                self.on_talk("<- " + line)
                                waiting[2].append(line)
                                waiting[1].set()
                                waiting = None
                                continue
                            if self.ack:
                                ser.write(b"?\r\n")
                            self.on_line(line)
                    if waiting is not None and time.time() > deadline:
                        self.on_talk("<- (no answer within %g s)" % waiting[3])
                        waiting[1].set()
                        waiting = None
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
        "elif k == 'csvsave':\n"
        "    p = filedialog.asksaveasfilename(initialdir=os.path.dirname(s) or None, initialfile=os.path.basename(s), title='AS4Field - save the point list as', defaultextension='.csv', filetypes=ft)\n"
        "elif k == 'save':\n"
        "    p = filedialog.asksaveasfilename(initialdir=s or None, title='AS4Field - master file', defaultextension='.csv', filetypes=ft)\n"
        "elif k == 'data':\n"
        "    p = filedialog.askopenfilenames(initialdir=s or None, title='AS4Field - add data', filetypes=ft)\n"
        "    p = '\\n'.join(p)\n"
        "else:\n"
        "    p = filedialog.askopenfilename(initialdir=s or None, title='AS4Field - choose a file', filetypes=ft)\n"
        "sys.stdout.write(p or '')\n")
    try:
        r = subprocess.run([sys.executable, "-c", code, kind, start or "", json.dumps(DIALOG_TYPES.get("master" if kind in ("save", "csvsave") else kind, []))],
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
GEOCOM_RC = {1283: " (measurement without distance)", 1284: "", 1285: "", 1288: " (no distance - aim at the target)",
             1290: " (distance measurement not started)", 1292: " (no distance measured yet)", 3077: " (no answer from the instrument's system)",
             13: " (instrument busy)", 2: " (command not known to this instrument)"}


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
                 "22.322+%016d" % int(round(math.degrees(v) * 1e5 / 0.9)), gsi_len_word("31", sd), gsi_len_word("87", hr or 0.0)]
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
}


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
        self.db_error = ""
        self._db_pw = None
        self._save_timer = None
        if self.s.get("dataset") and os.path.exists(self.s["dataset"]):
            try:
                self.open_dataset(self.s["dataset"], quiet=True)
            except Exception as exc:
                self.note("warn", "could not open %s: %s" % (self.s["dataset"], exc))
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
        if later:
            if self._save_timer:
                self._save_timer.cancel()
            self._save_timer = threading.Timer(1.0, lambda: save_settings(self.s, self.settings_path))
            self._save_timer.daemon = True
            self._save_timer.start()
        else:
            save_settings(self.s, self.settings_path)

    # -- state ---------------------------------------------------------------------------
    def snapshot(self):
        with self.lock:
            d = self.dataset
            return {
                "version": AS4FV_VERSION, "settings": self.s, "state": self.state, "state_msg": self.state_msg,
                "running": self.source is not None,
                "dataset": {"path": d.path, "csv": d.csv_path, "name": d.name, "kind": d.kind, "folder": d.folder,
                            "fmt_label": FORMAT_LABEL.get(d.fmt, d.fmt), "v": d.version, "n": len(d.rows),
                            "undo": len(d.history), "master": self.master_status()} if d else None,
                "style": self.style(),
                "log": list(self.log)[:120], "raw": list(self.raw)[:80], "last": self.last,
                "layers": self.layer_list(), "remote": isinstance(self.source, SerialSource), "shapes": SHAPE_NAMES, "pyserial": _has_module("serial"), "platform": sys.platform, "python": sys.executable,
            }

    def plan(self):
        with self.lock:
            d = self.dataset
            if not d:
                return {"v": 0, "rows": [], "items": [], "info": [], "bounds": None}
            p = d.plan
            return {"v": d.version, "name": d.name, "kind": d.kind, "rows": [r["row"] for r in d.rows],
                    "src": [r.get("source", "") for r in d.rows], "editable": d.fmt != "idx", "can_add": d.fmt == "gsi",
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
                if k not in DEFAULTS or k in ("layers", "crs_cache", "master_days"):
                    continue
                dv = DEFAULTS[k]
                if isinstance(dv, list) and k == "tile_sources":
                    if not isinstance(v, list):
                        continue
                    v = [{"name": str(t.get("name") or "Own tile service")[:60], "url": str(t.get("url") or "")}
                         for t in v if isinstance(t, dict) and re.match(r"^https?://", str(t.get("url") or ""))]
                elif isinstance(dv, dict):
                    if not isinstance(v, dict):
                        continue
                    if k in ("layer_names", "db", "next_pt"):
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
            self.push_height()

    # -- dataset ----------------------------------------------------------------------------
    def open_dataset(self, path, quiet=False):
        with self.lock:
            if self.source is not None:
                raise ValueError("stop recording first")
            if self.dataset:
                self.dataset.close()
            ds = Dataset(path, self.s)
            ds.load()
            self.dataset = ds
            self.s["dataset"] = ds.path
            self.last = None
        self.save()
        if not quiet:
            self.note("info", "opened %s (%d points)" % (ds.path, len(ds.rows)))
            self.publish("dataset", self.snapshot())

    def new_dataset(self, folder, pattern):
        """NAME.gsi (or .sdr, .raw, .rw5, .txt for the instrument's format) in
        the folder - an existing one is continued."""
        folder = folder or self.s["out_dir"]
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
    def start(self):
        with self.lock:
            if self.source is not None:
                return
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
                self._rproto = None
                src = SerialSource(self.on_line, self._set_state, s["serial_port"], s["baud"], s["parity"],
                                   s["bytesize"], s["stopbits"], bool(s.get("gsi_ack")), on_talk=self._talk)
            elif s["source"] == "tcp":
                src = TcpSource(self.on_line, self._set_state, s["tcp_host"], s["tcp_port"])
            else:
                src = ReplaySource(self.on_line, self._set_state, s["replay_path"], s["replay_interval"])
            self.source = src
            self.state, self.state_msg = "connecting", "starting"
        self.note("info", "recording into %s" % self.dataset.path)
        src.start()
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
            self.state, self.state_msg = "off", "not recording"
        self.publish("dataset", self.snapshot())

    def on_line(self, line, own=False):
        with self.lock:
            if self.source is None or self.dataset is None:
                return
            if not own:
                line = self.with_pc_id(line)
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
    def edit(self, action, row=None, new_id=None, code=None):
        with self.lock:
            d = self.dataset
            if not d:
                raise ValueError("no survey file open")
            if action == "undo":
                d.undo()
                msg = "last change undone"
            else:
                if row is None or not (0 <= int(row) < len(d.rows)):
                    raise ValueError("measurement not found")
                row = int(row)
                old = d.rows[row]["row"][0]
                if action == "id":
                    old_code = d.rows[row]["row"][4]
                    msgs = []
                    if new_id is not None and new_id.strip() != old:
                        d.set_id(row, new_id)
                        msgs.append("%s corrected to %s" % (old, new_id.strip()))
                    if code is not None and code.strip() and code.strip() != old_code:
                        d.set_code(row, code)
                        msgs.append("code of %s: %s -> %s" % (d.rows[row]["row"][0], old_code, code.strip()))
                    if not msgs:
                        raise ValueError("nothing changed")
                    msg = "; ".join(msgs)
                else:
                    d.delete(row)
                    msg = "%s discarded" % old
            v = d.version
        self.note("info", msg + " - %s rewritten" % os.path.basename(d.path))
        self.publish("plan", {"v": v})
        self.publish("dataset", self.snapshot())
        return msg

    def edit_geom(self, rows, new_name=None, code=None):
        """A whole line, polygon or posthole: new name (feature + container +
        shape type, e.g. 1429F03) and/or code for all its points, as one step."""
        with self.lock:
            d = self.dataset
            if not d:
                raise ValueError("no survey file open")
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
                    mo = re.match(r"^(\d{4,6})([A-Za-z])(\d{2})(\d{3,6})$", d.rows[r]["row"][0])
                    if not mo:
                        raise ValueError("%s is not an ArchSurv ID" % d.rows[r]["row"][0])
                    nid = new_name + mo.group(4)
                    if nid != d.rows[r]["row"][0]:
                        changes.append((r, "id", nid))
                if changes:
                    msgs.append("%d points renamed to %s…" % (len(changes), new_name))
            if code is not None and code.strip():
                n0 = len(changes)
                for r in rows:
                    if d.rows[r]["row"][4] != code.strip():
                        changes.append((r, "code", code.strip()))
                if len(changes) > n0:
                    msgs.append("code %s for %d points" % (code.strip(), len(changes) - n0))
            if not changes:
                raise ValueError("nothing changed")
            d.edit_many(changes)
            v = d.version
        msg = "; ".join(msgs)
        self.note("info", msg + " - %s rewritten" % os.path.basename(d.path))
        self.publish("plan", {"v": v})
        self.publish("dataset", self.snapshot())
        return msg

    def add_vertex(self, run, pos, x, y):
        with self.lock:
            d = self.dataset
            if not d:
                raise ValueError("no survey file open")
            new_id, z = d.add_vertex([int(r) for r in run], int(pos), float(x), float(y))
            v = d.version
        msg = "%s added by hand (Z %.3f) - %s rewritten" % (new_id, z, os.path.basename(d.path))
        self.note("info", msg)
        self.publish("plan", {"v": v})
        self.publish("dataset", self.snapshot())
        return msg

    def delete_rows(self, rows, what=""):
        with self.lock:
            d = self.dataset
            if not d:
                raise ValueError("no survey file open")
            n = d.delete_many(rows or [])
            v = d.version
        msg = "%d measurement%s discarded%s - %s rewritten" % (n, "" if n == 1 else "s", (" (%s)" % what) if what else "", os.path.basename(d.path))
        self.note("info", msg)
        self.publish("plan", {"v": v})
        self.publish("dataset", self.snapshot())
        return msg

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
            d = self.dataset
            if not d:
                raise ValueError("no survey file open")
            if os.path.abspath(path) in (d.path, d.csv_path):
                raise ValueError("this is the survey file itself")
            changes = [(i, "code", codes[r["row"][0]]) for i, r in enumerate(d.rows)
                       if not r["row"][4].strip("-") and r["row"][0] in codes and r.get("source") != "station"]
            if not codes:
                raise ValueError("%s has no codes" % os.path.basename(path))
            if not changes:
                return "no measurement here is without a code and has one in %s (%d codes there)" % (os.path.basename(path), len(codes))
            d.edit_many(changes)
            v = d.version
        msg = "%d codes taken from %s - %s rewritten" % (len(changes), os.path.basename(path), os.path.basename(d.path))
        self.note("info", msg)
        self.publish("plan", {"v": v})
        self.publish("dataset", self.snapshot())
        return msg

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
        if "87" in w and abs(w["87"].length() - hr) > 0.0005:
            self.note("warn", "the instrument has reflector height %.3f, AS4Field %.3f - AS4Field's is used (Station tab)" % (w["87"].length(), hr))
        hz, v, sd = w["21"].angle_rad(), w["22"].angle_rad(), w["31"].length()
        e, n, h = polar_point(st, hz, v, sd, hr)
        if all(k in w for k in ("81", "82", "83")) and (w["81"].length() or w["82"].length()):
            hr_i = w["87"].length() if "87" in w else hr
            d = max(abs(w["81"].length() - e), abs(w["82"].length() - n), abs(w["83"].length() - (h + hr - hr_i)))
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

    def push_height(self):
        """A new reflector height while the instrument has AS4Field's station: it gets it too."""
        st = self.s.get("rstation") or {}
        if not st.get("on_instrument") or not isinstance(self.source, SerialSource):
            return
        def run():
            try:
                self._geocom(2012, "%.4f" % float(self.s.get("target_h") or 0.0), 5)
                self.note("info", "reflector height %.3f set on the instrument" % float(self.s.get("target_h") or 0.0))
            except ValueError as e:
                self.note("error", "reflector height not set on the instrument: %s" % e)
        threading.Thread(target=run, daemon=True).start()

    def take_next_id(self):
        np_ = dict(self.s.get("next_pt") or {})
        pid = next_point_id(np_)
        np_["n"] = int(np_.get("n") or 1) + 1
        self.s["next_pt"] = np_
        self.save(later=True)
        self.publish("nextpt", np_)
        return pid

    # -- measuring from AS4Field and its free station (GSI Online) --------------------------------------
    def _ask(self, cmd, timeout=20.0):
        src = self.source
        if not isinstance(src, SerialSource):
            raise ValueError("measuring from AS4Field needs a Bluetooth or cable connection - start recording first")
        return src.ask(cmd, timeout)

    def _talk(self, text):
        e = {"t": time.strftime("%H:%M:%S"), "line": text}
        with self.lock:
            self.raw.appendleft(e)
        self.publish("raw", e)

    def remote_proto(self, force=False):
        """Which command language the instrument answers: GSI Online, else GeoCOM.
        Asked once per recording, with commands that do not measure."""
        if getattr(self, "_rproto", None) and not force:
            return self._rproto
        tried, self._rproto = [], None
        try:
            self._ask("GET/I/WI11", 4)
            self._rproto = "gsi"
        except ValueError as e:
            if "answers" in str(e):           # an @W / @E answer: it speaks GSI Online
                self._rproto = "gsi"
            else:
                tried.append("GSI Online")
                try:
                    if self._ask("%R1Q,0:", 4).startswith("%R1P"):
                        self._rproto = "geocom"
                except ValueError:
                    tried.append("GeoCOM")
        if not getattr(self, "_rproto", None):
            raise ValueError("the instrument does not answer commands (tried %s). Measurements it sends by itself still arrive. "
                             "Check on the instrument: the same baud rate, parity and line end as here; GeoCOM mode on, if the "
                             "communication settings have it; the measuring screen open. The Raw data tab shows what was sent." % " and ".join(tried))
        self.note("info", "the instrument answers %s commands" % ("GSI Online" if self._rproto == "gsi" else "GeoCOM"))
        return self._rproto

    def _geocom(self, rpc, args="", timeout=20.0):
        ans = self._ask("%%R1Q,%d:%s" % (rpc, args), timeout)
        vals = ans.split(":", 1)[1].split(",") if ":" in ans else []
        rc = int(vals[0]) if vals and vals[0].strip().lstrip("-").isdigit() else -1
        if rc not in (0, 1284, 1285):        # 1284/1285: values come, accuracy not guaranteed
            raise ValueError("the instrument answers %s to GeoCOM %d%s" % (ans, rpc, GEOCOM_RC.get(rc, "")))
        return [float(x) for x in vals[1:] if re.match(r"^\s*[-+]?[\d.]+(e[-+]?\d+)?\s*$", x, re.I)]

    def ask_polar(self):
        """Releases a measurement: Hz, V and slope distance (radians, metres)."""
        if self.remote_proto() == "geocom":
            self._geocom(2008, "1,1")                       # TMC_DoMeasure: distance, automatic inclination
            v = self._geocom(2108, "15000,1", 20)           # TMC_GetSimpleMea: Hz, V, slope distance
            if len(v) < 3 or v[2] <= 0:
                raise ValueError("no distance measured - aim at the target and measure again")
            return v[0], v[1], v[2]
        try:
            return gsi_polar(self._ask("GET/M/WI21/WI22/WI31"))
        except ValueError as e:
            if "@W127" not in str(e):        # only if the combined command is unknown to the instrument
                raise
            ans = self._ask("GET/M/WI31") + " " + self._ask("GET/I/WI21", 5) + " " + self._ask("GET/I/WI22", 5)
            return gsi_polar(ans)

    def ask_coords(self):
        """Releases a measurement: the coordinates the instrument computes from its own station."""
        if self.remote_proto() == "geocom":
            self._geocom(2008, "1,1")
            v = self._geocom(2082, "15000,1", 20)           # TMC_GetCoordinate: E, N, H
            if len(v) < 3:
                raise ValueError("the instrument gives no coordinates")
            return v[0], v[1], v[2]
        try:
            w = parse_line(self._ask("GET/M/WI81/WI82/WI83"))
        except ValueError as e:
            if "@W127" not in str(e):
                raise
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
            v = self._geocom(2003, "1", 5)                  # TMC_GetAngle1: Hz, V, ...
            txt = "Hz %.4f gon, V %.4f gon" % (v[0] * 200 / math.pi, v[1] * 200 / math.pi) if len(v) >= 2 else ""
        return "The instrument answers %s commands. %s" % ("GSI Online" if p == "gsi" else "GeoCOM", txt)

    def measure_remote(self):
        """'Measure' in AS4Field: the instrument measures, the point gets the next ID set here.
        With a station set in AS4Field the coordinates are computed from it, else the
        instrument's own coordinates (its station) are taken."""
        with self.lock:
            if self.dataset is None or self.source is None:
                raise ValueError("start recording first")
            pid = next_point_id(self.s.get("next_pt") or {})
        st = self.s.get("rstation") or {}
        hr = float(self.s.get("target_h") or 0.0)
        if st.get("E") is not None and st.get("use", True):
            hz, v, sd = self.ask_polar()
            e, n, h = polar_point(st, hz, v, sd, hr)
            line = measurement_line(pid, e, n, h, hz + st["ori"], v, sd, hr)
        else:
            e, n, h = self.ask_coords()
            if e == 0 and n == 0:
                raise ValueError("the instrument gives coordinates 0 / 0 - set up a station (on the instrument or in AS4Field, Station tab)")
            line = measurement_line(pid, e, n, h)
        with self.lock:
            self.take_next_id()
        self.on_line(line, own=True)
        return "%s measured" % pid

    def station_measure(self):
        hz, v, sd = self.ask_polar()
        return {"hz": hz, "v": v, "sd": sd}

    def station_compute(self, points, hi):
        return free_station(points, float(hi or 0.0))     # no instrument height: the axis is the station

    def push_station(self, st):
        """Gives the instrument the station computed here (GeoCOM): position, instrument
        height, orientation and reflector height. Its own coordinates, and what it records
        itself, then agree with AS4Field. The orientation is set for the direction the
        telescope points at that moment, so the instrument must not be turned meanwhile.
        Returns the orientation correction that is left (0: the circle now reads azimuths)."""
        if self.remote_proto() != "geocom":
            raise ValueError("this instrument does not answer GeoCOM, so AS4Field cannot set its station. "
                             "Set it on the instrument, or keep measuring from AS4Field.")
        hr = float(self.s.get("target_h") or 0.0)
        self._geocom(2008, "3,1", 5)                                     # TMC_DoMeasure: clear the distance
        self._geocom(2010, "%.4f,%.4f,%.4f,%.4f" % (st["E"], st["N"], st["H"], st["hi"]), 5)   # TMC_SetStation
        a1 = self._geocom(2003, "1", 5)                                  # Hz, V now
        az = (a1[0] + st["ori"]) % (2 * math.pi)
        self._geocom(2113, "%.9f" % az, 5)                               # TMC_SetOrientation
        a2 = self._geocom(2003, "1", 5)
        self._geocom(2012, "%.4f" % hr, 5)                               # TMC_SetHeight: reflector height
        back = self._geocom(2009, "", 5)                                 # TMC_GetStation
        dhz = (a2[0] - az + math.pi) % (2 * math.pi) - math.pi
        dv = abs(a2[1] - a1[1])
        lim = 0.5e-3 * math.pi / 200                                     # 0.5 mgon
        if abs(dhz) > lim or dv > lim:
            raise ValueError("the instrument was turned while its orientation was set (Hz %.1f mgon, V %.1f mgon off). "
                             "Its circle has changed: measure the known points again and set the station again, "
                             "without touching the instrument." % (dhz * 200e3 / math.pi, dv * 200e3 / math.pi))
        if len(back) < 4 or max(abs(back[0] - st["E"]), abs(back[1] - st["N"]), abs(back[2] - st["H"])) > 0.0005:
            raise ValueError("the instrument did not take the station coordinates (it reads %s)" % ", ".join("%.4f" % x for x in back[:4]))
        return 0.0

    def station_set(self, name, st, push=False):
        name = (name or "").strip()
        if not re.match(r"^[A-Za-z0-9_.\-]{1,16}$", name):
            raise ValueError("a station name: up to 16 letters or digits")
        st = {k: (float(st[k]) if st.get(k) is not None else None) for k in ("E", "N", "H", "hi", "ori")}
        st["hi"] = st["hi"] or 0.0
        if st["E"] is None or st["N"] is None or st["ori"] is None:
            raise ValueError("compute the station first")
        if st["H"] is None:
            raise ValueError("the station has no height - give a height for a known point, or type the station height")
        pushed = push_err = None
        if push:
            try:
                st["ori"] = self.push_station(st)    # the circle now reads azimuths
                pushed = time.strftime("%H:%M")
            except ValueError as e:
                if "turned while" in str(e):
                    with self.lock:                  # the old orientation no longer fits the circle
                        self.s["rstation"] = {}
                    self.save()
                    self.publish("dataset", self.snapshot())
                    raise
                if "set its station" not in str(e) and "did not take" not in str(e):
                    raise
                push_err = str(e)                    # set in AS4Field only; the instrument keeps its own
                self.note("warn", "station not set on the instrument: %s" % e)
        with self.lock:
            st.update(name=name, use=True, time=time.strftime("%Y-%m-%d %H:%M"), on_instrument=pushed)
            self.s["rstation"] = st
            d = self.dataset
            if d is not None and d.fmt == "gsi":
                d.append_raw(station_line(name, st))
                v = d.version
            else:
                v = None
        self.save()
        self.note("info", "station %s set: E %.4f N %.4f H %.4f, instrument height %.3f" % (name, st["E"], st["N"], st["H"], st["hi"]))
        if v is not None:
            self.publish("plan", {"v": v})
        self.publish("dataset", self.snapshot())
        return dict(st, push_error=push_err) if push_err else st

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
            d = self.dataset
            if not d:
                raise ValueError("no survey file open")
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
            v = d.version
        msg = "%s moved by hand - %s rewritten" % (", ".join(names[:3]) + ("…" if len(names) > 3 else ""), os.path.basename(d.path))
        self.note("info", msg)
        self.publish("plan", {"v": v})
        self.publish("dataset", self.snapshot())
        return msg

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
    def color_rules(self):
        d = self.dataset
        lc = dict((self.s.get("layer_colors") or {}).get(d.path, {})) if d else {}
        dc = self.s.get("db_colors") or {}
        return lc, dc

    def item_colorizer(self):
        """-> f(item, layer) giving '#rrggbb' or None, as the page colours lines and polygons."""
        lc, dc = self.color_rules()
        col, cmap, t, direct = dc.get("col"), dc.get("map") or {}, self.dbt, bool(dc.get("direct"))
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
        t = self.dbt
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

    def db_clear(self):
        with self.lock:
            self.dbt = None
            self.db_error = ""
        self.publish("db", {})

    def db_data(self):
        t = self.dbt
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
            if fmt == "gpkg":
                n = export_gpkg(base + ".gpkg", rows, d.plan, self.s.get("crs"), origin,
                                styles=self.layer_style_rules())
                path = base + ".gpkg"
            elif fmt == "geojson":
                n = export_geojson(base + ".geojson", rows, d.plan, self.s.get("crs"), origin)
                path = base + ".geojson"
            elif fmt == "shp":
                prj = self.prj_wkt(self.s.get("crs"))
                path = base + "_shp"
                n = export_shp(path, rows, d.plan, self.s.get("crs"), origin, prj)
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
            if u.path == "/api/db/data":
                return self._json(app.db_data())
            if u.path == "/api/ping":
                return self._json({"ok": True})
            if u.path == "/api/events":
                return self._events(app)
        except ValueError as exc:
            return self._json({"error": str(exc)})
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
                return self._json({"ok": True, "settings": app.s})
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
            elif act == "station/measure":
                return self._json({"ok": True, "m": app.station_measure()})
            elif act == "station/compute":
                return self._json({"ok": True, "r": app.station_compute(body.get("points") or [], body.get("hi"))})
            elif act == "station/set":
                return self._json({"ok": True, "st": app.station_set(body.get("name"), body.get("st") or {}, bool(body.get("push")))})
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
                return self._json({"ok": True, "msg": app.add_vertex(body.get("run"), body.get("pos"), body.get("x"), body.get("y"))})
            elif act in ("edit", "delete", "undo"):
                msg = app.edit({"edit": "id", "delete": "delete", "undo": "undo"}[act], body.get("row"), body.get("id"),
                               body.get("code"))
                return self._json({"ok": True, "msg": msg})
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
                open_in_explorer(d.folder if d else app.s["out_dir"])
            elif act == "quit":
                self._json({"ok": True})
                threading.Thread(target=_shutdown, args=(self.server,), daemon=True).start()
                return
            else:
                return self._json({"error": "unknown action"}, 404)
        except ValueError as exc:
            return self._json({"error": str(exc)})
        except OSError as exc:
            return self._json({"error": "file problem: %s" % exc})
        return self._json({"ok": True})


def _shutdown(server):
    time.sleep(0.3)
    server.app.stop()
    save_settings(server.app.s, server.app.settings_path)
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
    dbc = app.s.get("db") or {}
    if dbc.get("provider") == "file" and dbc.get("path") and os.path.isfile(dbc["path"]):
        threading.Thread(target=app.db_load, kwargs={"quiet": True}, daemon=True).start()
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
        save_settings(app.s, settings_path)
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
FAVICON = base64.b64decode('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')  # the AS4 logo, 256 px square (sharp in the taskbar)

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
  --text:#111827; --muted:#6b7280; --faint:#9aa1ad;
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
  --text:#e7e9ec; --muted:#9aa3ae; --faint:#69727e;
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
.mono{font-family:var(--mono);font-variant-numeric:tabular-nums}
.muted{color:var(--muted)}
.hidden{display:none!important}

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
.side-scroll{overflow:auto;padding:12px;display:flex;flex-direction:column;gap:12px;flex:1;border-top:1px solid var(--line)}
.side-foot{padding:12px;border-top:1px solid var(--line)}
.card{background:var(--panel2);border:1px solid var(--line);border-radius:13px}
.card-h{display:flex;align-items:center;gap:8px;padding:11px 13px 3px;font-weight:650;font-size:12px;letter-spacing:.35px;text-transform:uppercase;color:var(--muted)}
.card-h .spacer{flex:1}
.card-b{padding:8px 13px 13px;display:flex;flex-direction:column;gap:10px}
label.f{display:flex;flex-direction:column;gap:5px;font-size:12.5px;color:var(--muted);font-weight:550}
.row{display:flex;gap:8px;align-items:flex-end}
.row>*{flex:1;min-width:0}
.row>.iconbtn,.row>.btn{flex:none}
input:not([type]),input[type=text],input[type=number],select{width:100%;height:35px;padding:0 10px;border-radius:9px;border:1px solid var(--line2);background:var(--panel);outline:none}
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
.btns{display:flex;gap:8px;flex-wrap:wrap}
.btns .btn{flex:1}
.path{display:flex;align-items:center;gap:6px;font-family:var(--mono);font-size:12px;color:var(--muted);background:var(--panel);border:1px solid var(--line);border-radius:8px;padding:5px 6px 5px 9px}
.path b{color:var(--text);font-weight:600;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;flex:1}
.mini{border:0;background:transparent;color:var(--muted);cursor:pointer;border-radius:6px;padding:3px 6px;font-size:12px}
.mini:hover{background:var(--bg);color:var(--text)}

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
.tools{position:absolute;right:12px;top:12px;display:flex;flex-direction:column;gap:6px;z-index:3}
.tools .iconbtn{box-shadow:var(--shadow)}
.tools .sep{height:6px}
.coord{position:absolute;left:12px;bottom:12px;display:flex;gap:8px;align-items:center;z-index:3}
.chipbox{background:var(--panel);border:1px solid var(--line);border-radius:9px;padding:5px 9px;font-size:12px;box-shadow:var(--shadow)}
.scale{display:flex;flex-direction:column;align-items:flex-start;gap:2px}
.scale i{display:block;height:6px;border:2px solid var(--plan-fg);border-top:0}
.attr{position:absolute;right:8px;bottom:6px;font-size:11px;color:var(--muted);background:var(--plan-halo);padding:1px 6px;border-radius:6px;z-index:3;max-width:60%;text-align:right}
.attr a{color:inherit}

.last{position:absolute;left:12px;top:12px;width:min(390px,calc(100% - 80px));z-index:3;background:var(--panel);border:1px solid var(--line);border-radius:14px;box-shadow:var(--shadow);overflow:hidden}
.last-h{display:flex;align-items:center;gap:8px;padding:9px 12px 0;font-size:11.5px;font-weight:650;letter-spacing:.35px;text-transform:uppercase;color:var(--muted)}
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
.pop{position:absolute;z-index:5;background:var(--panel);border:1px solid var(--line);border-radius:12px;box-shadow:0 10px 30px rgba(0,0,0,.18);padding:11px 12px;min-width:230px;max-width:320px;font-size:13px;display:flex;flex-direction:column;gap:8px}
.pop h4{margin:0;font-family:var(--mono);font-size:16px}
.pop .kv{display:grid;grid-template-columns:auto 1fr;gap:2px 10px;font-size:12.5px}
.pop .kv span{color:var(--muted)}
.pop .kv b{font-family:var(--mono);font-weight:600}
.pop .x{position:absolute;right:6px;top:6px}

/* drawer */
.drawer{border-top:1px solid var(--line);background:var(--panel);display:flex;flex-direction:column;height:280px;min-height:0}
.drawer-h{display:flex;align-items:center;gap:10px;padding:8px 12px;border-bottom:1px solid var(--line)}
.drawer-h h3{margin:0;font-size:14px}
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
.lysel{display:grid;grid-template-columns:repeat(4,1fr);gap:5px;align-items:center;padding:6px;border:1px solid var(--line);border-radius:9px;font-size:12px}
.lysel.on{border-color:var(--accent);background:var(--accent-soft)}
.lysel-t{grid-column:1/-1;color:var(--muted);font-weight:600}
.lysel .btn{height:30px;padding:0 4px;font-size:12px}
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
.modal{background:var(--panel);border-radius:16px;padding:20px;width:min(430px,92vw);display:flex;flex-direction:column;gap:12px;box-shadow:0 20px 50px rgba(0,0,0,.3)}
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
.lylist{display:flex;flex-direction:column;gap:3px}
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
.livecode{display:flex;flex-direction:column;gap:6px;margin:4px 12px 10px;padding-top:8px;border-top:1px dashed var(--line);font-size:12px;color:var(--muted)}
#last:has(#liveCodeBox:not([style*="none"])) #lastMain .next{display:none}
.np-h{display:flex;align-items:center;gap:8px;flex-wrap:wrap}.mini-seg{display:inline-flex;width:auto;margin-left:4px}.mini-seg button{padding:2px 8px;font-size:11.5px;height:24px}.np-h .tg{margin-left:auto;display:flex;align-items:center;gap:4px;cursor:pointer}
.np-row{display:flex;gap:4px;align-items:center;flex-wrap:wrap}.np-row input,.np-row select{height:28px;padding:2px 5px;font-weight:650}
#npF{width:62px}#npC{width:30px;text-align:center;color:#1f9d4a}#npS{flex:1;min-width:0;width:auto;color:#2f7fe0}#npN{width:58px}
.np-id{font-weight:700;color:var(--text);font-size:13px}.np-go{display:flex;gap:6px;align-items:center}
.stpts{display:flex;flex-direction:column;gap:6px}.stp{border:1px solid var(--line);border-radius:8px;padding:6px;display:flex;flex-direction:column;gap:4px;font-size:12px}
.stp.off{opacity:.55}.stp .r{display:flex;gap:4px;align-items:center}.stp input{height:26px;padding:2px 5px;min-width:0}.stp input.n{width:70px}.stp input.c{flex:1}
.stp .m{color:var(--muted)}.stp .m.ok{color:var(--text)}
.stres table{width:100%;border-collapse:collapse;font-size:12px}.stres td,.stres th{padding:2px 4px;text-align:right}.stres td:first-child,.stres th:first-child{text-align:left}
.stres .big{color:#c0392b;font-weight:700}
.stacc{display:flex;flex-direction:column;border:1px solid var(--line);border-radius:8px;margin:2px 0 8px}.stacc div{display:grid;grid-template-columns:1fr auto;padding:6px 8px;border-top:1px solid var(--line);font-size:12.5px}.stacc div:first-child{border-top:0}
.stacc b{font-family:var(--mono);font-size:13px}.stacc small{grid-column:1/3;color:var(--muted);font-size:11px}
.livecode #liveCode{width:80px}
.livecode.on input{border-color:var(--accent);color:var(--text)}
.ly{display:flex;align-items:center;gap:7px;padding:5px 6px;border:1px solid var(--line);border-radius:9px;background:var(--panel);cursor:pointer;user-select:none}
.ly:hover{border-color:var(--faint)}
.ly.hl{border-color:var(--accent);box-shadow:0 0 0 2px var(--accent-soft)}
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
.ly-sec{font-size:11px;font-weight:650;letter-spacing:.3px;text-transform:uppercase;color:var(--faint);margin:8px 0 2px}
.measbox{position:absolute;left:50%;transform:translateX(-50%);bottom:56px;z-index:4;background:var(--panel);border:1px solid var(--line);border-radius:12px;box-shadow:var(--shadow);padding:8px 10px 8px 12px;font-size:12.5px;display:flex;align-items:center;gap:6px;width:max-content;max-width:calc(100% - 120px)}
.measbox span{flex:1;min-width:0}
.tag.pt{display:inline-flex;align-items:center;gap:5px;background:transparent;border:1px solid var(--line);color:var(--text)}
.tag.pt i{width:8px;height:8px;border-radius:50%;background:var(--tc,var(--muted));box-shadow:0 0 0 1px rgba(0,0,0,.15)}
.tag.man{background:#f59e0b22;color:#b45309;border:1px solid #f59e0b66}
#plan.editing{cursor:copy}
.finderlog{font-size:11.5px;line-height:1.5;color:var(--muted);max-height:220px;overflow:auto;background:var(--bg);border:1px solid var(--line);border-radius:8px;padding:8px 10px;min-height:40px}
.measbox b{font-family:var(--mono)}
#plan.measuring{cursor:crosshair}
.keys{display:grid;grid-template-columns:auto 1fr;gap:5px 14px;font-size:13px}
.keys kbd{font-family:var(--mono);font-size:12px;background:var(--bg);border:1px solid var(--line);border-bottom-width:2px;border-radius:6px;padding:1px 6px;justify-self:start}

/* 3D */
.leg3d{position:absolute;left:12px;bottom:56px;z-index:3;background:var(--panel);border:1px solid var(--line);border-radius:12px;box-shadow:var(--shadow);padding:9px 11px;display:flex;flex-direction:column;gap:7px;width:250px;font-size:12px}
.leg3d .ramp{height:10px;border-radius:5px;background:linear-gradient(90deg,#2c7bb6,#00a6ca,#00ccbc,#90eb9d,#ffff8c,#f9d057,#f29e2e,#e76818,#d7191c)}
.leg3d .rl{display:flex;justify-content:space-between;font-family:var(--mono);font-size:11.5px;color:var(--muted)}
.leg3d .nz{display:flex;align-items:center;gap:7px}
.leg3d .nz i{width:22px;height:3px;border-radius:2px;background:#e0218a;display:inline-block}
.leg3d .row{align-items:center}
.iconbtn.txt{font-weight:750;font-size:12.5px}
@media (max-width:900px){.layout,.layout.noside{grid-template-columns:1fr}.side{position:absolute;z-index:8;top:54px;bottom:0;width:min(360px,92vw);box-shadow:var(--shadow)}.layout.noside .side{display:none}.last{width:calc(100% - 70px)}.pid{font-size:24px}.drawer{height:220px}}
</style>
</head>
<body>
<div class="lost" id="lost">Connection to AS4Field lost - is its console window still open?</div>
<header class="top">
  <button class="iconbtn" id="sideBtn" title="Show / hide the panel"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round"><rect x="3" y="4" width="18" height="16" rx="2"/><path d="M9 4v16"/></svg></button>
  <div class="brand"><img src="data:image/png;base64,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" alt="AS4">AS4Field <small>__VERSION__</small></div>
  <div class="pill" id="pill"><span class="dot"></span><span id="pillText">not recording</span></div>
  <div class="file" id="fileTop"></div>
  <div class="spacer"></div>
  <button class="iconbtn txt" id="helpBtn" title="Keyboard shortcuts (?)">?</button>
  <button class="iconbtn" id="themeBtn" title="Light / dark"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round"><path d="M21 12.8A9 9 0 1 1 11.2 3a7 7 0 0 0 9.8 9.8z"/></svg></button>
  <button class="iconbtn" id="quitBtn" title="Quit AS4Field"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round"><path d="M12 3v9M6.3 6.3a8 8 0 1 0 11.4 0"/></svg></button>
</header>

<div class="layout" id="layout">
<aside class="side" id="side">
  <div class="tabs" id="tabs"><button data-tab="survey" class="on">Survey</button><button data-tab="station">Station</button><button data-tab="layers">Layers</button><button data-tab="data">Map &amp; data</button><button data-tab="export">Export</button></div>

  <div class="side-scroll" data-pane="survey">
    <section class="card">
      <div class="card-h">Survey file</div>
      <div class="card-b">
        <div id="dsInfo" class="hint"></div>
        <div class="btns"><button class="btn" id="newBtn">New</button><button class="btn" id="openBtn">Open</button></div>
        <div id="newForm" class="hidden" style="display:flex;flex-direction:column;gap:8px">
          <div class="row"><label class="f">Folder<input type="text" id="nfFolder"></label><button class="btn" id="nfBrowse">Browse</button></div>
          <label class="f">Name <span class="muted" style="font-weight:400">- {date} = today</span><input type="text" id="nfName"></label>
          <div class="btns"><button class="btn" id="nfCancel">Cancel</button><button class="btn primary" id="nfCreate">Create</button></div>
        </div>
        <div class="hint">Corrections (point ID, code, discard) change the survey file itself. Undo works as long as AS4Field is open.</div>
      </div>
    </section>
    <section class="card">
      <div class="card-h">Master file</div>
      <div class="card-b">
        <div id="masterInfo" class="hint"></div>
        <div class="btns"><button class="btn" id="mfChoose">Choose</button><button class="btn" id="mfCreate">Create</button><button class="btn primary" id="mfSend">Transfer</button></div>
        <div class="hint">One point list for the whole excavation. Every day keeps its own survey file; at the end of the day its measurements are copied into the master file. Transferred again after a correction, the day's block is replaced.</div>
      </div>
    </section>
    <section class="card">
      <div class="card-h">Instrument</div>
      <div class="card-b">
        <fieldset id="fsRec" style="border:0;margin:0;padding:0;display:flex;flex-direction:column;gap:10px;min-width:0">
        <div class="seg" data-seg="source"><button data-v="serial">Bluetooth / cable</button><button data-v="tcp">Network</button><button data-v="replay">Replay</button></div>
        <label class="f">Data format<select data-k="instrument_format"><option value="gsi">Leica GSI</option><option value="sdr33">Sokkia / Topcon SDR33</option><option value="nikon">Nikon RAW</option><option value="rw5">Carlson RW5</option><option value="text">Text (CSV / TXT)</option></select></label>
        <div data-show="instrument_format=text"><label class="f">Column order<select data-k="text_order"><option value="PENZD">point, east, north, height, code</option><option value="PNEZD">point, north, east, height, code</option></select></label></div>
        <div data-show="source=serial" style="display:flex;flex-direction:column;gap:10px">
          <div class="row"><label class="f">Port<select data-k="serial_port" id="portSel"></select></label>
            <button class="iconbtn" id="portRefresh" title="Look for ports again"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round"><path d="M21 12a9 9 0 1 1-2.6-6.4M21 4v5h-5"/></svg></button></div>
          <button class="btn" id="portFind">Find the instrument</button>
          <label class="toggle" title="Some instruments (e.g. Leica TPS1200 with protocol RS232 GSI) wait for an answer after every line and stop with 'no response from external device' without it"><span>Answer every line (instrument waits for a reply)</span><input type="checkbox" data-k="gsi_ack"></label>
          <label class="f">Baud rate (cable only)<select data-k="baud"><option>9600</option><option>19200</option><option>38400</option><option>57600</option><option>115200</option></select></label>
          <div class="alert warn hidden" id="noSerial"><div>pyserial is missing in the Python that runs AS4Field<span id="pyExe"></span>. Bluetooth and cable need it.</div>
            <div class="btns" style="margin-top:8px"><button class="btn" id="pyInstall">Install pyserial</button><button class="btn" id="pyCheck">Check again</button></div>
            <div class="hint" style="margin-top:6px">Or in a terminal: <span class="code" id="pyCmd">python -m pip install pyserial</span><button class="mini" id="pyCopy">Copy</button></div></div>
        </div>
        <div data-show="source=tcp" class="row"><label class="f">Address<input type="text" data-k="tcp_host"></label><label class="f" style="flex:.45">Port<input type="number" data-k="tcp_port"></label></div>
        <div data-show="source=replay" style="display:flex;flex-direction:column;gap:8px">
          <div class="row"><label class="f">File<input type="text" data-k="replay_path"></label><button class="btn" data-browse="replay" data-key="replay_path">Browse</button></div>
          <label class="f">Seconds between measurements<input type="number" step="0.1" min="0" data-k="replay_interval"></label>
          <div class="hint">Sends the measurements of a job file as if they were measured now - to try everything without an instrument.</div>
        </div>
        <div data-show="instrument_format=gsi" style="display:flex;flex-direction:column;gap:10px">
        <label class="f">The instrument sends
          <div class="seg" data-seg="output"><button data-v="coords">Coordinates</button><button data-v="polar">Angles + distance</button><button data-v="auto">Auto</button></div></label>
        <div data-show="output=polar" style="display:flex;flex-direction:column;gap:8px">
          <div class="hint">Points are computed from this station. A station the instrument sends (84-86) replaces it.</div>
          <div class="row"><label class="f">Station E<input type="text" data-k="station_e"></label><label class="f">Station N<input type="text" data-k="station_n"></label></div>
          <div class="row"><label class="f">Station H<input type="text" data-k="station_h"></label><label class="f">Instrument height<input type="text" data-k="station_hi"></label></div>
        </div>
        <label class="f">Code lines (41)<select data-k="code_blocks"><option value="before">belong to the next measurement</option><option value="after">belong to the previous measurement</option><option value="sticky">apply until the next code line</option><option value="auto">detect from the file</option><option value="none">ignore</option></select></label>
        <button class="btn" id="codesFrom" type="button" title="Codes from the job exported from the instrument (GSI and the other formats), by point ID">Codes from an instrument file…</button>
        <div class="hint">If the instrument keeps the codes only in its job: export the job (e.g. as GSI) and take the codes from it. Only measurements without a code get one; matched by point ID.</div>
        </div>
        <label class="toggle"><span>Station rows in the list</span><input type="checkbox" data-k="stations"></label>
        </fieldset>
      </div>
    </section>
  </div>

  <div class="side-scroll hidden" data-pane="layers">
    <section class="card">
      <div class="card-h">Layers<span class="spacer"></span><span class="badge" id="lyCount"></span></div>
      <div class="card-b">
        <div class="row"><input type="text" id="lyFilter" placeholder="Filter, e.g. 1429 or VF" style="flex:1"><div class="seg" id="lySort" style="width:auto;flex:none"><button data-v="name">A-Z</button><button data-v="recent">Recent</button></div></div>
        <div class="btns"><button class="btn" id="lyShowAll">Show all</button><button class="btn" id="lyHlOff">Clear highlight</button></div>
        <div id="lySel" class="lysel"></div>
        <div id="lyList" class="lylist"></div>
        <div class="hint" id="lyInfo"></div>
      </div>
    </section>
    <section class="card">
      <div class="card-h">Layer names</div>
      <div class="card-b">
        <label class="f">Named by<select id="lnField">
          <option value="">As in the AS4CAD settings</option><option value="ID">ID (193)</option><option value="IDstring">IDstring (0193)</option>
          <option value="ID_code">ID_code (0193_VF)</option><option value="code_ID">code_ID (VF_0193)</option><option value="IDnumcode">IDnumcode (193_VF)</option>
          <option value="codeIDnum">codeIDnum (VF_193)</option><option value="Template">Template (free)</option></select></label>
        <div id="lnTplBox"><label class="f">Template<input type="text" id="lnTpl" class="mono" placeholder="*202616*_ID_Code_*RZ*"></label>
          <div class="hint">As in AS4CAD (AS4SETTINGS › Layerstructure › Template): parts separated by the first of <b>_ - . / space | : ;</b> - <b>ID</b> (193), <b>IDstr</b> (0193), <b>Code</b>, <b>*text*</b> (fixed text) and <b>[column]</b>, a column of the database (e.g. [Datierung]).</div>
          <div class="row" id="lnColBox"><input type="text" id="lnColPick" list="dbColsList" placeholder="Add a column - type to filter" style="flex:1"><button class="btn" id="lnColAdd">Add</button></div></div>
        <datalist id="dbColsList"></datalist>
        <div class="hint" id="lnPreview"></div>
      </div>
    </section>
    <section class="card">
      <div class="card-h">Colours of lines and polygons</div>
      <div class="card-b">
        <div class="hint">Click the colour square of a layer to choose its colour; right-click it to go back. A chosen colour wins over the colours from the database. Points keep their symbols. The colours go into the DXF (layer colours) and the GeoPackage (QGIS styles).</div>
        <div id="dbColBox">
          <label class="f">From the database: colour by<input type="text" id="dbColCol" list="dbColsList" placeholder="(not used) - type to filter"></label>
          <div id="dbColFrom" class="row"><label class="f" style="flex:1">Take the colours from a column with colour values<input type="text" id="dbColSrc" list="dbRgbList" placeholder="e.g. a column with RGB codes"></label><button class="btn" id="dbColTake">Take</button></div>
          <datalist id="dbRgbList"></datalist>
          <div id="dbColList" class="colmap"></div>
          <div class="btns" id="dbColBtns"><button class="btn" id="dbColAuto">Colours for all values</button><button class="btn" id="dbColClear">Remove</button></div>
        </div>
        <div class="hint" id="dbColHint"></div>
      </div>
    </section>
    <section class="card">
      <div class="card-h">Point symbols</div>
      <div class="card-b">
        <div class="hint">Per symbol: drawn while the view is at most this wide (0 = always), and its size.</div>
        <div id="symZoom" class="symz"></div>
        <button class="btn" id="symZoomReset">Defaults</button>
      </div>
    </section>
  </div>

  <div class="side-scroll hidden" data-pane="data">
    <section class="card">
      <div class="card-h">Coordinate system</div>
      <div class="card-b">
        <div id="crsInfo" class="hint"></div>
        <div class="row"><label class="f">EPSG code of the survey<input type="text" id="crsInput" placeholder="e.g. 31256, 32633, 25832"></label><button class="btn" id="crsSet">Set</button></div>
        <button class="btn" id="crsLocal">Local system (no map)</button>
        <div class="hint">Needed for a map and for data in another system (KML, GPX). DXF and Shapefiles in the survey's system need nothing.</div>
      </div>
    </section>
    <section class="card">
      <div class="card-h">Map<span class="spacer"></span><label class="toggle" style="text-transform:none;letter-spacing:0"><input type="checkbox" data-k="map_on"></label></div>
      <div class="card-b">
        <label class="f">Background<select id="mapSrc"></select></label>
        <div id="tileAdd" class="hidden"><label class="f">Name<input type="text" id="tileName" placeholder="e.g. City map"></label>
          <label class="f">Tile URL with {z} {x} {y} (any order)<input type="text" id="tileUrl" placeholder="https://.../{z}/{x}/{y}.png"></label>
          <div class="btns"><button class="btn" id="tileCancel">Cancel</button><button class="btn primary" id="tileOk">Add to the list</button></div></div>
        <div class="hint">A WMS goes into Data (From the web).</div>
        <label class="f">Opacity<input type="range" min="0.1" max="1" step="0.05" data-k="map_opacity"></label>
        <div class="hint" id="mapHint"></div>
      </div>
    </section>
    <section class="card">
      <div class="card-h">Data</div>
      <div class="card-b">
        <div class="btns"><button class="btn" id="addData">Add file</button><button class="btn" id="addWeb">From the web</button></div>
        <div id="layerList"></div>
        <div class="hint">Files: DXF, Shapefile (also as ZIP), GeoPackage, GeoJSON, KML/KMZ, GPX, point lists and instrument data of earlier days. From the web: WFS, WMS or the address of a file - fetched only when you ask. Tap a corner in the plan to read its coordinates.</div>
      </div>
    </section>
    <section class="card">
      <div class="card-h">Database<span class="spacer"></span><span class="badge" id="dbBadge"></span></div>
      <div class="card-b">
        <div class="hint">A table or database joined to the plan by the feature number: its columns show on hover, can go into layer names ([column]) and can colour lines and polygons. Read only - nothing is written into it. Online sources are read only when you press Load.</div>
        <label class="f">Source<select id="dbProv"></select></label>
        <div data-db="file"><div class="row"><label class="f" style="flex:1">File<input type="text" id="dbPath" placeholder="CSV, Excel, Calc, dBase, Access, Base, SQLite"></label><button class="btn" id="dbBrowse">…</button></div></div>
        <div data-db="airtable"><label class="f">Base ID or link<input type="text" id="dbBase" placeholder="appXXXXXXXXXXXXXX or https://airtable.com/…"></label>
          <label class="f">Table ID or name<input type="text" id="dbTableId"></label><label class="f">View (optional)<input type="text" id="dbView"></label></div>
        <div data-db="postgres mysql filemaker"><div class="row"><label class="f" style="flex:2">Server<input type="text" id="dbHost" placeholder="host or address"></label><label class="f" style="flex:1">Port<input type="text" id="dbPort"></label></div>
          <label class="f">Database<input type="text" id="dbName"></label><label class="f">User<input type="text" id="dbUser" autocomplete="off"></label></div>
        <div data-db="gsheets"><label class="f">Link of the sheet<input type="text" id="dbGs" placeholder="https://docs.google.com/spreadsheets/…"></label></div>
        <div data-db="airtable postgres mysql filemaker"><label class="f"><span id="dbPwLabel">Password</span><input type="password" id="dbPw" autocomplete="new-password" placeholder="kept for this session"></label>
          <label class="toggle" id="dbRememberBox"><span>Remember (encrypted for your Windows account)</span><input type="checkbox" id="dbRemember"></label></div>
        <div data-db="file postgres mysql filemaker"><div class="row"><label class="f" style="flex:1"><span id="dbTblLabel">Table / sheet</span><select id="dbTable"><option value="">(first)</option></select></label><button class="btn" id="dbTables">List</button></div></div>
        <label class="f">Feature number in column<input type="text" id="dbKey" list="dbKeyList" placeholder="(after loading) - type to filter"></label>
        <datalist id="dbKeyList"></datalist>
        <div class="btns"><button class="btn primary" id="dbLoad">Load</button><button class="btn" id="dbClear">Disconnect</button></div>
        <div class="hint" id="dbInfo"></div>
      </div>
    </section>
    <section class="card">
      <div class="card-h">Plan</div>
      <div class="card-b">
        <label class="f">Symbols and colours<div class="seg" data-seg="sym_style"><button data-v="cad">AS4CAD</button><button data-v="field">Field</button></div></label>
        <div data-show="sym_style=cad" style="display:flex;flex-direction:column;gap:8px">
          <div id="cadInfo" class="hint"></div>
          <div class="btns"><button class="btn" id="cadChoose">Settings file</button><button class="btn" id="cadReset">AS4CAD defaults</button></div>
        </div>
        <label class="toggle"><span>Feature numbers (once per layer, as AS4CAD)</span><input type="checkbox" data-ui="flabels"></label>
        <label class="toggle"><span>Names of lines and polygons (geom_ID)</span><input type="checkbox" data-ui="glabels"></label>
        <label class="toggle"><span>Point labels</span><input type="checkbox" data-ui="labels"></label>
        <div class="hint">Hover a line, polygon or point to see its attributes.</div>
        <label class="toggle"><span>Vertices of lines and polygons</span><input type="checkbox" data-ui="vertices"></label>
        <label class="toggle"><span>Coordinate grid</span><input type="checkbox" data-ui="grid"></label>
        <label class="toggle"><span>Follow the last measurement</span><input type="checkbox" data-ui="follow"></label>
      </div>
    </section>
  </div>

  <div class="side-scroll hidden" data-pane="station">
    <section class="card">
      <div class="card-h">Free station</div>
      <div class="card-b">
        <div class="hint">For instruments whose own station programs only work with data output <b>internal</b>: leave it on internal, connect by Bluetooth or cable and start recording. AS4Field then asks the instrument for each measurement. Pick known points in the plan or type their coordinates, aim at each and press <b>Measure</b>.</div>
        <div class="btns"><button class="btn" id="stTest" title="Asks the instrument for its angles, without measuring">Test connection</button></div>
        <div class="row"><label class="f" title="Only when the instrument stands over a marked point whose height you want. Empty: the station height is the height of the instrument's axis, and the points come out the same.">Instrument height<input type="number" step="0.001" id="stHi" class="mono" placeholder="optional"></label><label class="f">Reflector height<input type="number" step="0.001" id="stHr" class="mono" title="Also used for the points measured from AS4Field"></label></div>
        <div id="stPts" class="stpts"></div>
        <div class="btns"><button class="btn" id="stAdd">+ Point</button><button class="btn" id="stPick" title="Click a point in the plan">Pick in plan</button></div>
        <div id="stRes"></div>
        <div class="row"><label class="f">Station name<input type="text" id="stName" maxlength="16" class="mono" placeholder="e.g. 2026_1"></label><button class="btn primary" id="stSet">Set station</button></div>
        <label class="tg" id="stPushRow" style="display:flex;gap:6px;align-items:center;font-size:12px" title="Position, orientation and reflector height go to the instrument too (GeoCOM). Its own coordinates and what it records itself then agree with AS4Field. Do not touch the instrument while the station is set."><input type="checkbox" id="stPush" checked>Set it on the instrument too</label>
      </div>
    </section>
    <section class="card">
      <div class="card-h">Current station</div>
      <div class="card-b" id="stCur"></div>
    </section>
  </div>

  <div class="side-scroll hidden" data-pane="export">
    <section class="card">
      <div class="card-h">For CAD</div>
      <div class="card-b">
        <div class="hint">The point list (NAME_as4.csv, as AS4RAW names it) is always up to date next to the survey file. In AS4CAD: <b>AS4IMPORT</b> and choose it.</div>
        <div id="csvPath"></div>
        <div class="btns"><button class="btn" data-export="csv">Save a copy as CSV…</button></div>
      </div>
    </section>
    <section class="card">
      <div class="card-h">For GIS</div>
      <div class="card-b">
        <div class="hint">The four layers of AS4 Synthesis with the same fields: <b>polygons</b> (with the postholes), <b>polylines</b>, <b>pointdata</b> and <b>vertices</b> - in 3D, with maxH/minH, maxHtemp/minHtemp and geom_ID.</div>
        <div class="btns"><button class="btn" data-export="gpkg">GeoPackage</button><button class="btn" data-export="shp">Shapefiles</button><button class="btn" data-export="dxf">DXF</button><button class="btn" data-export="geojson">GeoJSON</button></div>
        <div class="hint">DXF: the plan as AS4IMPORT draws it - its layer names, 3D polylines, the symbols as blocks and the labels; points entered by hand on the layer as4_manual. For the full AS4CAD drawing (attributes, Xdata) use the point list with AS4IMPORT.</div>
        <div class="hint">Shapefiles: one set per layer (polygons, polylines, pointdata, vertices) in the folder NAME_shp, 3D (PointZ, PolyLineZ, PolygonZ), UTF-8. The .prj is fetched once from epsg.io.</div>
        <button class="btn" id="openFolder">Open folder</button>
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
      <button class="iconbtn" id="zIn" title="Zoom in"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round"><path d="M12 5v14M5 12h14"/></svg></button>
      <button class="iconbtn" id="zOut" title="Zoom out"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round"><path d="M5 12h14"/></svg></button>
      <button class="iconbtn" id="zFit" title="Whole survey"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round"><path d="M4 9V4h5M15 4h5v5M20 15v5h-5M9 20H4v-5"/></svg></button>
      <button class="iconbtn" id="zAll" title="Survey and all data"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round"><rect x="3" y="3" width="18" height="18" rx="2"/><path d="M3 9h18M9 21V9"/></svg></button>
      <div class="sep"></div>
      <button class="iconbtn" id="followBtn" title="Follow the last measurement"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round"><circle cx="12" cy="12" r="3"/><path d="M12 2v4M12 18v4M2 12h4M18 12h4"/></svg></button>
      <button class="iconbtn" id="tipBtn" title="Information when the mouse is over a line, polygon or point (I)"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round"><path d="M4 5h16v11H9l-5 4z"/><path d="M12 8.5v.01M12 11v3"/></svg></button>
      <button class="iconbtn" id="editBtn" title="Edit: move points (drag), add vertices by hand, correct lines and polygons (E)"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M4 20h4L19 9l-4-4L4 16z"/><path d="M13.5 6.5l4 4"/></svg></button>
      <button class="iconbtn" id="measBtn" title="Measure distances and areas (M)"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M3 17 17 3l4 4L7 21z"/><path d="M7 13l2 2M10 10l2 2M13 7l2 2"/></svg></button>
      <button class="iconbtn" id="undoBtn" title="Undo the last correction"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round"><path d="M9 14 4 9l5-5"/><path d="M4 9h10a6 6 0 0 1 0 12h-3"/></svg></button>
      <button class="iconbtn txt" id="btn3d" title="3D view: heights of measurements and data">3D</button>
      <button class="iconbtn" id="tableBtn" title="Measurements and messages"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round"><rect x="3" y="4" width="18" height="16" rx="2"/><path d="M3 10h18M3 15h18M9 10v10"/></svg></button>
    </div>
    <div class="tip hidden" id="tip"></div>
    <div class="measbox hidden" id="measBox"></div>
    <div class="coord"><div class="chipbox scale" id="scale"><span id="scaleTxt"></span><i id="scaleBar"></i></div><div class="chipbox mono" id="cursor">-</div></div>
    <div class="attr" id="attr"></div>
    <div class="leg3d hidden" id="leg3d">
      <div style="font-weight:650">Heights</div>
      <div class="ramp"></div><div class="rl"><span id="zLo"></span><span id="zHi"></span></div>
      <div class="hint" style="margin-top:-4px">Colours from 2 % to 98 % of all heights; higher and lower points take the end colours.</div>
      <div class="nz"><i></i><span>no height (Z missing or 0) - on the floor</span></div>
      <div class="row"><label class="f" style="flex:1">Vertical exaggeration <b id="exTxt">1×</b><input type="range" id="exRange" min="1" max="20" step="1" value="1"></label></div>
      <div class="seg" id="flySeg"><button data-v="orbit" class="on">Orbit</button><button data-v="fly">Fly (W A S D)</button></div>
      <div class="hint" id="hint3d">Drag: turn · right-drag or Shift: move · wheel: zoom · W A S D: fly</div>
    </div>
  </div>
  <div class="drawer" id="drawer">
    <div class="drawer-h"><div class="seg" id="dtabs" style="width:auto"><button data-d="rows" class="on">Measurements</button><button data-d="log">Messages</button><button data-d="raw">Raw data</button><button data-d="db" id="dtabDb">Database</button></div>
      <span class="muted" id="rowsInfo"></span><span class="spacer"></span><button class="mini hidden" id="dbColsBtn" title="Show, hide and order the columns">Columns</button><label class="toggle hidden" id="dbZoomBox" title="Zoom to the feature of the row"><span>Zoom to feature</span><input type="checkbox" id="dbZoom"></label><input type="text" id="search" placeholder="Search point ID or code"></div>
    <div class="scroll" id="dRows"><table class="mt"><colgroup><col style="width:6%"><col style="width:20%"><col style="width:16%"><col style="width:15%"><col style="width:15%"><col style="width:12%"><col style="width:16%"></colgroup><thead><tr><th>#</th><th>Point ID</th><th>Type</th><th class="num">X</th><th class="num">Y</th><th class="num">Z</th><th>Code</th></tr></thead><tbody id="rows"></tbody></table><div class="nothing" id="noRows">No measurements yet.</div></div>
    <div class="scroll hidden" id="dLog"><ul class="log" id="log"></ul></div>
    <div class="scroll hidden" id="dDb" tabindex="0"><table class="dbt"><thead id="dbHead"></thead><tbody id="dbRows"></tbody></table><div class="nothing" id="noDb">No database loaded (Map &amp; data › Database).</div></div>
    <div class="scroll hidden" id="dRaw"><ul class="log" id="raw" style="font-family:var(--mono);font-size:11.5px"></ul></div>
  </div>
</div>
</div>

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
let sel = null, pick = null, lastAt = 0, hover = null;
const UI = {tips: true, labels: true, flabels: true, glabels: false, vertices: true, grid: true, follow: true, tab: "survey", drawer: true, dtab: "rows", side: true, lysort: "name", hidden: {}};

async function api(path, body) {
  const get = body === undefined;
  const r = await fetch(path + (get ? (path.includes("?") ? "&" : "?") + "t=" + encodeURIComponent(TOKEN) : ""),
    get ? {headers: {"X-AS4-Token": TOKEN}} : {method: "POST", headers: {"X-AS4-Token": TOKEN, "Content-Type": "application/json"}, body: JSON.stringify(body)});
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
  document.querySelectorAll("[data-ui]").forEach(el => el.checked = !!UI[el.dataset.ui]);
  applyTheme();
}
let saveT = null, pending = {};
function saveSetting(k, v) {
  pending[k] = v; S.settings[k] = v; setForm(); renderMapHint(); draw();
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
document.querySelectorAll("[data-ui]").forEach(el => el.addEventListener("change", () => { UI[el.dataset.ui] = el.checked; saveView(); renderTools(); draw(); }));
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
  try { await api("/api/ports/find", {}); } catch (e) { $("fPhase").innerHTML = '<div class="alert warn">' + esc(e.message) + "</div>"; }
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
  modal("<h3>No coordinates from the instrument</h3><div class=\"hint\">" + esc(d.msg) + "</div>" +
    '<div class="hint"><b>Better:</b> on the instrument, choose a GSI mask with coordinates (E, N, H - words 81, 82, 83); the instrument then computes them from its own station.<br><b>Or:</b> switch to "Angles + distance" and type the station coordinates and the instrument height here.</div>' +
    '<div class="btns"><button class="btn" id="mCancel">OK, I will change the mask</button><button class="btn primary" id="mOk">Angles + distance</button></div>');
  $("mCancel").onclick = closeModal;
  $("mOk").onclick = () => { closeModal(); saveSetting("output", "polar"); setTab("survey"); if (!UI.side) $("sideBtn").click(); setTimeout(() => { const el = document.querySelector('[data-k="station_e"]'); if (el) { el.scrollIntoView({block: "center"}); el.focus(); } }, 120); };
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
  document.querySelectorAll("#tabs button").forEach(b => b.classList.toggle("on", b.dataset.tab === t));
  document.querySelectorAll("[data-pane]").forEach(p => p.classList.toggle("hidden", p.dataset.pane !== t));
  $("sideFoot").classList.toggle("hidden", t !== "survey");
  if (t === "layers") renderLayerPanel();
  if (t === "station") renderStation();
  draw();
}
document.querySelectorAll("#tabs button").forEach(b => b.addEventListener("click", () => { setTab(b.dataset.tab); saveView(); }));
function setDTab(t) {
  UI.dtab = t;
  document.querySelectorAll("#dtabs button").forEach(b => b.classList.toggle("on", b.dataset.d === t));
  $("dRows").classList.toggle("hidden", t !== "rows"); $("dLog").classList.toggle("hidden", t !== "log"); $("dRaw").classList.toggle("hidden", t !== "raw");
  $("dDb").classList.toggle("hidden", t !== "db"); $("dbZoomBox").classList.toggle("hidden", t !== "db");
  $("search").classList.toggle("hidden", t !== "rows" && t !== "db");
  $("search").placeholder = t === "db" ? "Search the database" : "Search point ID or code";
  if (t === "db") renderDbTable();
}
document.querySelectorAll("#dtabs button").forEach(b => b.addEventListener("click", () => { setDTab(b.dataset.d); saveView(); }));
function renderTools() {
  $("drawer").classList.toggle("hidden", !UI.drawer); $("tableBtn").classList.toggle("on", UI.drawer);
  $("followBtn").classList.toggle("on", UI.follow); $("tipBtn").classList.toggle("on", UI.tips !== false);
  $("layout").classList.toggle("noside", !UI.side);
  $("undoBtn").disabled = !(PLAN.undo > 0);
  setTimeout(resize, 0);
}
$("tableBtn").addEventListener("click", () => { UI.drawer = !UI.drawer; renderTools(); saveView(); });
$("followBtn").addEventListener("click", () => { UI.follow = !UI.follow; setForm(); renderTools(); saveView(); });
$("sideBtn").addEventListener("click", () => { UI.side = !UI.side; renderTools(); saveView(); });

/* ======================= status, file ======================= */
function renderStatus() {
  const st = S.running ? S.state : (S.state === "error" ? "error" : "off");
  $("pill").className = "pill st-" + st;
  $("pillText").textContent = S.running ? S.state_msg : (S.state === "error" ? S.state_msg : "not recording");
  const b = $("runBtn"); b.textContent = S.running ? "Stop recording" : "Start recording"; b.className = "btn big " + (S.running ? "stop" : "primary");
  $("fsRec").disabled = S.running;
  document.querySelectorAll('[data-seg="source"] button,[data-seg="output"] button').forEach(x => x.disabled = S.running);
  ["newBtn", "openBtn"].forEach(id => $(id).disabled = S.running);
  const d = S.dataset;
  $("fileTop").innerHTML = d ? "<b>" + esc(d.name) + "</b> · " + d.n + " points" : "no survey file";
  $("dsInfo").innerHTML = d ? '<div class="path" title="' + esc(d.path) + '"><b>' + esc(d.path.split(/[\\/]/).pop()) + '</b><button class="mini" data-copy="' + esc(d.path) + '">Copy path</button></div>' +
    '<div style="margin-top:6px">' + d.n + " points · " + esc(d.fmt_label) + (d.kind === "list" ? " (no raw data)" : d.kind === "idx" ? " (read only)" : "") + "</div>"
    : "No survey file yet. Start recording to create one, or open instrument data or a point list.";
  renderMaster(); renderCad();
  $("csvPath").innerHTML = d ? '<div class="path" title="' + esc(d.csv) + '"><b>' + esc(d.csv.split(/[\\/]/).pop()) + '</b><button class="mini" data-copy="' + esc(d.csv) + '">Copy path</button></div>' : '<div class="hint">No survey file open.</div>';
  document.querySelectorAll("[data-copy]").forEach(x => x.onclick = () => copy(x.dataset.copy));
  $("noSerial").classList.toggle("hidden", !!S.pyserial);
  if (S.python) { const q = /\s/.test(S.python) ? '"' + S.python + '"' : S.python; $("pyCmd").textContent = (S.platform === "win32" ? "& " + q : q) + " -m pip install pyserial"; $("pyExe").textContent = " (" + S.python + ")"; }
}
function renderCrs() {
  const s = S.settings;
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
    else { clearTimeout(saveT); const p = pending; pending = {}; await api("/api/start", p); }
  } catch (e) { toast(e.message, true); }
  b.disabled = false;
});

/* ======================= master file ======================= */
function masterState() { return S && S.dataset && S.dataset.master; }
function renderMaster() {
  const m = S.dataset ? S.dataset.master : (S.settings.master ? {path: S.settings.master, name: S.settings.master.split(/[\\/]/).pop(), exists: true} : null);
  const txt = {new: "today's measurements are not in it yet", changed: "changed since the last transfer", done: "up to date", empty: "nothing measured yet", self: "this is the master file itself"};
  $("masterInfo").innerHTML = m ? '<div class="path" title="' + esc(m.path) + '"><b>' + esc(m.name) + '</b><button class="mini" data-copy="' + esc(m.path) + '">Copy path</button></div>' +
    (m.state ? '<div style="margin-top:6px">' + (m.exists ? "" : "<b>not found</b> · ") + esc(txt[m.state] || "") + (m.state === "changed" || m.state === "done" ? " · " + m.sent + " points sent" : "") + "</div>" : "")
    : "No master file chosen - the day files stand on their own.";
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
    '<div class="btns"><button class="btn" id="mCancel">Not now</button><button class="btn primary" id="mOk">Transfer</button></div>');
  $("mCancel").onclick = () => { closeModal(); if (then) then(); };
  $("mOk").onclick = async () => { const ok = await transfer(); closeModal(); if (ok && then) then(); };
  return true;
}

/* ======================= symbols: AS4CAD settings ======================= */
function renderCad() {
  const st = S.style || {};
  $("cadInfo").innerHTML = st.source ? 'From <span class="path" title="' + esc(st.source) + '"><b>' + esc(st.source.split(/[\\/]/).pop()) + "</b></span>" +
    (S.settings.cad_settings ? "" : " (global AS4CAD settings)") : "AS4CAD default symbols and colours.";
  $("cadReset").disabled = !S.settings.cad_settings;
}
$("cadChoose").onclick = async () => { try { await api("/api/cad/settings", {}); } catch (e) { toast(e.message, true); } };
$("cadReset").onclick = async () => { try { await api("/api/cad/settings", {path: ""}); } catch (e) { toast(e.message, true); } };

/* ======================= plan data ======================= */
let fitWhenLoaded = false;
async function loadPlan() {
  try {
    const p = await api("/api/plan");
    PLAN = p; PLAN.path = S && S.dataset && S.dataset.path; buildIndex(); renderRows(); renderLast(); renderTools(); if (UI.dtab === "db") renderDbTable(false);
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
const visible = (it) => !it.L || !HIDDEN.has(it.L);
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
  $("lyCount").textContent = list.filter(L => !L.special).length || "";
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
    return '<div class="ly' + (HL.has(L.name) ? " hl" : "") + (HIDDEN.has(L.name) ? " off" : "") + '" data-ly="' + esc(L.name) + '" title="Click: highlight · Ctrl/Cmd-click: add or remove · Shift-click: a range · double-click: zoom">' +
      '<button class="eye" data-eye title="Show / hide">' + (HIDDEN.has(L.name) ? EYE_OFF : EYE_ON) + "</button>" +
      (L.geoms.length ? '<span class="sw pick' + (ownColors()[L.name] ? " own" : "") + '" data-sw title="Colour of its lines and polygons (right-click: back)" style="background:' + esc(col) + '"></span>'
                      : '<span class="sw" style="background:' + esc(col) + '"></span>') + '<div class="ly-n"><b>' + esc(L.name) + "</b>" + (L.last === lastRow && S && S.running ? '<i class="now" title="last measurement"></i>' : "") +
      '<small title="' + esc(countText(L.n) + zt) + '">' + esc(countText(L.n)) + "</small></div>" +
      '<button class="mini" data-lyz title="Zoom to">⤢</button>' + (L.geoms.length ? '<button class="mini" data-lyx title="Lines and polygons">' + (LYOPEN.has(L.name) ? "▾" : "▸") + "</button>" : '<span style="width:22px"></span>') + "</div>" + sub;
  };
  box.innerHTML = (main.length ? main.map(row).join("") : '<div class="hint">' + (PLAN.rows.length ? "No layer fits the filter." : "No measurements yet.") + "</div>") +
    (special.length ? '<div class="ly-sec">Other layers</div>' + special.map(row).join("") : "");
  renderLySel();
  const LY = layerSettings();
  $("lyInfo").innerHTML = "Named as AS4IMPORT names them: layer field <b>" + esc(LY.field === "Template" ? "Template " + LY.tpl : LY.field) + "</b>" +
    (S && S.style && S.style.source ? " (from " + esc(S.style.source.split(/[\\/]/).pop()) + ")" : " (AS4CAD defaults)") +
    ". Click a layer to highlight it, Ctrl/Cmd-click to add or remove one, Shift-click for all layers in between, double-click to zoom to it. The eye hides it in the plan and in 3D. In edit mode only points of highlighted layers can be moved.";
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
    "). Undo (Ctrl+Z) brings them back as long as AS4Field is open.</div>" +
    '<div class="btns"><button class="btn" id="mCancel">Cancel</button><button class="btn danger" id="mOk">Delete ' + rows.length + "</button></div>");
  $("mCancel").onclick = closeModal;
  $("mOk").onclick = async () => {
    try { const j = await api("/api/edit/delete", {rows, what}); closeModal(); GSEL.clear(); sel = null; toast(j.msg + " · Ctrl+Z undoes it"); } catch (e) { toast(e.message, true); }
  };
}
function renderLySel() {
  const box = $("lySel"), names = [...HL].filter(n => LYR.has(n)), none = names.length ? "" : " disabled";
  const allOff = names.length && names.every(n => HIDDEN.has(n));
  box.classList.toggle("on", !!names.length);
  box.innerHTML = '<span class="lysel-t">' + (names.length ? names.length + " selected" : "Selected layers:") + "</span>" +
    '<button class="btn" data-ls="' + (allOff ? "show" : "hide") + '"' + none + ">" + (allOff ? "Show" : "Hide") + '</button><button class="btn" data-ls="only"' + none + '>Only these</button><button class="btn" data-ls="zoom"' + none + '>Zoom</button><button class="btn danger" data-ls="del"' + none + ">Delete…</button>";
}
$("lySel").addEventListener("click", e => {
  const b = e.target.closest("[data-ls]"); if (!b) return;
  const names = [...HL].filter(n => LYR.has(n)), a = b.dataset.ls;
  if (a === "hide") names.forEach(n => HIDDEN.add(n));
  else if (a === "show") names.forEach(n => HIDDEN.delete(n));
  else if (a === "only") { HIDDEN = new Set([...LYR.keys()].filter(n => !HL.has(n))); }
  else if (a === "zoom") { fit(itemsBounds(names.flatMap(n => LYR.get(n).items), 1)); return; }
  else if (a === "del") {
    const special = names.filter(n => LYR.get(n).special);
    if (special.length) { toast("Layers such as " + special[0] + " cannot be deleted as a whole - delete the features", true); return; }
    deleteAsk(names.flatMap(n => LYR.get(n).items), names.length === 1 ? "layer " + names[0] : names.length + " layers (" + names.slice(0, 4).join(", ") + (names.length > 4 ? " …" : "") + ")"); return;
  }
  saveHidden(); renderLayerPanel(); draw();
});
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
  if (e.target.closest("[data-lyz]")) { zoomLayer(name); return; }
  if (e.target.closest("[data-lyx]")) { LYOPEN.has(name) ? LYOPEN.delete(name) : LYOPEN.add(name); renderLayerPanel(); return; }
  if (e.target.closest("[data-sw]")) { const L = LYR.get(name); if (L) pickColor(geomColor(L.geoms[0]), c => setOwnColor(name, c, true), c => setOwnColor(name, c)); return; }
  toggleHL(name, e.ctrlKey || e.metaKey, e.shiftKey);
});
$("lyList").addEventListener("contextmenu", e => { const sw = e.target.closest("[data-sw]"), r = e.target.closest("[data-ly]"); if (sw && r) { e.preventDefault(); setOwnColor(r.dataset.ly, null); } });
$("lyList").addEventListener("dblclick", e => { const r = e.target.closest("[data-ly]"); if (r && !e.target.closest("button")) { HL.clear(); HL.add(r.dataset.ly); renderLayerPanel(); zoomLayer(r.dataset.ly); } });
$("lyFilter").addEventListener("input", renderLayerPanel);
$("lySort").addEventListener("click", e => { const b = e.target.closest("button"); if (!b) return; UI.lysort = b.dataset.v; saveView(); renderLayerPanel(); });
$("lyShowAll").onclick = () => { HIDDEN.clear(); saveHidden(); renderLayerPanel(); draw(); };
$("lyHlOff").onclick = () => { HL.clear(); renderLayerPanel(); draw(); };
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
  const box = $("layerList");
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
    '<div id="wRes" class="hint">WFS: vector data, fetched once for the current view and kept as a local copy (Refresh fetches again). WMS: images, asked for while the layer is switched on. File: downloaded once. After a restart nothing is fetched by itself.</div>' +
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
  const r = $("mapbox").getBoundingClientRect(); W = r.width; H = r.height;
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
  drawMeas(); drawStation();
  drawEdit();
  updateScale();
  if (Date.now() - lastAt < 4000) draw();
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
function label(t, x, y, color, size, rot, align, nohalo) {
  const C = colors();
  if (!nohalo) {
    const w = t.length * size * 0.62, x0 = align === "center" ? x - w / 2 : x, b = [x0 - 2, y - size / 2 - 2, x0 + w + 2, y + size / 2 + 2];
    for (const o of LBOX) if (!(b[2] < o[0] || b[0] > o[2] || b[3] < o[1] || b[1] > o[3])) return;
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
  $("mapHint").textContent = !CRS ? "A map needs the coordinate system of the survey (above)." : s.map_on ? "" : "Switched off - the plan works without a map.";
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
  fly: false, eye: [0, 0, 0], speed: 0, w: 20};
const RAMP = ["#2c7bb6", "#00a6ca", "#00ccbc", "#90eb9d", "#ffff8c", "#f9d057", "#f29e2e", "#e76818", "#d7191c"], NOZ = "#e0218a";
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
  if (!zs.length) return box ? heightRange(null) : [0, 1];
  zs.sort((a, b) => a - b);
  let lo = zs[Math.floor(zs.length * 0.02)], hi = zs[Math.min(zs.length - 1, Math.floor(zs.length * 0.98))];
  if (hi - lo < 0.05) { lo = zs[0]; hi = zs[zs.length - 1]; }
  if (hi - lo < 0.01) hi = lo + 0.01;
  return [lo, hi];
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
  M3.box = b;
  const [lo, hi] = heightRange(b);
  M3.z0 = lo; M3.z1 = hi;
  M3.O = [(b[0] + b[2]) / 2, (b[1] + b[3]) / 2];
  const w = Math.max(b[2] - b[0], b[3] - b[1], 2);
  M3.t = [0, 0, (hi - lo) * M3.ex / 2];
  M3.dist = Math.max(w, (hi - lo) * M3.ex) / (2 * Math.tan(M3.fov / 2)) * 1.25;
  M3.yaw = 0.5; M3.pitch = 0.6; M3.w = w;
  if (M3.fly) flyMode(false, true);
  $("zLo").textContent = lo.toFixed(2); $("zHi").textContent = hi.toFixed(2);
}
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
function zBin(z) { return Math.max(0, Math.min(RAMP.length - 1, Math.round((z - M3.z0) / (M3.z1 - M3.z0) * (RAMP.length - 1)))); }
function render3d() {
  const C = colors();
  CAM = camera();
  const bins = RAMP.map(() => new Path2D()), noz = new Path2D(), dots = RAMP.map(() => []), nodots = [];
  const seg = (x1, y1, z1, x2, y2, z2) => {
    const a = p3(x1, y1, z1), b = p3(x2, y2, z2); if (!a || !b) return;
    const ok = hasZ(z1) && hasZ(z2), P = ok ? bins[zBin((z1 + z2) / 2)] : noz;
    P.moveTo(a[0], a[1]); P.lineTo(b[0], b[1]);
  };
  const dot = (x, y, z, r) => { const a = p3(x, y, z); if (!a) return; (hasZ(z) ? dots[zBin(z)] : nodots).push([a[0], a[1], r]); };
  const dimP = new Path2D(), dimD = [], syms = [];
  const segD = (x1, y1, z1, x2, y2, z2) => { const a = p3(x1, y1, z1), b = p3(x2, y2, z2); if (a && b) { dimP.moveTo(a[0], a[1]); dimP.lineTo(b[0], b[1]); } };
  const dotD = (x, y, z, r) => { const a = p3(x, y, z); if (a) dimD.push([a[0], a[1], r]); };
  // floor grid
  const b = M3.box || unionBounds([PLAN.bounds].concat(LAYERS.filter(l => l.on).map(l => PREP[l.id] && PREP[l.id].bounds)));
  if (b && UI.grid) {
    const w = Math.max(b[2] - b[0], b[3] - b[1]), p = Math.pow(10, Math.floor(Math.log10(w / 8))), st = [1, 2, 5, 10].map(m => m * p).find(v => w / v <= 12) || p * 10;
    ctx.strokeStyle = C.grid; ctx.lineWidth = 1; ctx.beginPath();
    const x0 = Math.floor(b[0] / st) * st, x1 = Math.ceil(b[2] / st) * st, y0 = Math.floor(b[1] / st) * st, y1 = Math.ceil(b[3] / st) * st;
    for (let x = x0; x <= x1 + 1e-9; x += st) { const a = p3(x, y0, null), c = p3(x, y1, null); if (a && c) { ctx.moveTo(a[0], a[1]); ctx.lineTo(c[0], c[1]); } }
    for (let y = y0; y <= y1 + 1e-9; y += st) { const a = p3(x0, y, null), c = p3(x1, y, null); if (a && c) { ctx.moveTo(a[0], a[1]); ctx.lineTo(c[0], c[1]); } }
    ctx.stroke();
  }
  // background data
  for (const L of LAYERS) {
    if (!L.on) continue; const P = PREP[L.id]; if (!P || P.problem) continue;
    if (P.plan) {
      for (const it of P.plan) {
        if (it.k === "line") { const n = it.p.length + (it.closed ? 1 : 0); for (let i = 1; i < n; i++) { const a = it.p[i - 1], c = it.p[i % it.p.length]; seg(a[0], a[1], a[2], c[0], c[1], c[2]); } }
        else if (it.k === "pt") dot(it.x, it.y, it.z, 1.5);
      }
      continue;
    }
    for (const f of P.feats) {
      if (!L.subs[f.s] || !L.subs[f.s].on) continue;
      if (f.t === "L") { const c = f.c, z = f.z; for (let i = 2; i < c.length; i += 2) seg(c[i - 2], c[i - 1], z ? z[i / 2 - 1] : null, c[i], c[i + 1], z ? z[i / 2] : null); }
      else if (f.t === "A") f.c.forEach((c, k) => { const z = f.z && f.z[k]; const n = c.length / 2; for (let i = 1; i <= n; i++) { const j = i % n; seg(c[2 * i - 2], c[2 * i - 1], z ? z[i - 1] : null, c[2 * j], c[2 * j + 1], z ? z[j] : null); } });
      else if (f.t === "P") dot(f.c[0], f.c[1], f.z, 2);
    }
  }
  // the survey: hidden layers left out, highlighted layers in colour and the rest grey
  for (const it of PLAN.items) {
    if (!visible(it)) continue;
    const dm = HL.size && !HL.has(it.L), sg = dm ? segD : seg, dt = dm ? dotD : dot;
    if (it.k === "line") { const n = it.p.length + (it.closed ? 1 : 0); for (let i = 1; i < n; i++) { const a = it.p[i - 1], c = it.p[i % it.p.length]; sg(a[0], a[1], a[2], c[0], c[1], c[2]); } }
    else if (it.k === "hole") { for (let i = 0; i < 24; i++) { const a = i / 24 * 6.2832, c = (i + 1) / 24 * 6.2832; sg(it.x + it.r * Math.cos(a), it.y + it.r * Math.sin(a), it.z, it.x + it.r * Math.cos(c), it.y + it.r * Math.sin(c), it.z); } }
    else if (it.k === "pt" && it.t === "vertex") { if (UI.vertices) dt(it.x, it.y, it.z, 1.8); }
    else if (it.k === "pt") { if (dm) dotD(it.x, it.y, it.z, 3); else { const a = p3(it.x, it.y, it.z); if (a) syms.push([a, it]); } }
  }
  ctx.lineWidth = 1.5; ctx.strokeStyle = C.muted; ctx.globalAlpha = .35; ctx.stroke(dimP);
  ctx.fillStyle = C.muted; ctx.beginPath(); for (const d of dimD) { ctx.moveTo(d[0] + d[2], d[1]); ctx.arc(d[0], d[1], d[2], 0, 6.3); } ctx.fill(); ctx.globalAlpha = 1;
  ctx.lineWidth = 2; ctx.lineCap = "round";
  ctx.strokeStyle = NOZ; ctx.globalAlpha = .75; ctx.stroke(noz); ctx.globalAlpha = 1;
  bins.forEach((P, i) => { ctx.strokeStyle = RAMP[i]; ctx.stroke(P); });
  const drawDots = (arr, col) => { ctx.fillStyle = col; ctx.beginPath(); for (const d of arr) { ctx.moveTo(d[0] + d[2], d[1]); ctx.arc(d[0], d[1], d[2], 0, 6.3); } ctx.fill(); };
  drawDots(nodots, NOZ); dots.forEach((arr, i) => drawDots(arr, RAMP[i]));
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
  if (EDRAG) dragPreview(q => p3(q[0], q[1], q[2]));
  // north arrow
  const o = p3(M3.O[0], M3.O[1], null), n = p3(M3.O[0], M3.O[1] + 1, null);
  if (o && n) { const ang = Math.atan2(n[0] - o[0], o[1] - n[1]); ctx.save(); ctx.translate(W - 80, H - 40); ctx.rotate(ang); ctx.fillStyle = C.fg; ctx.beginPath(); ctx.moveTo(0, -14); ctx.lineTo(6, 8); ctx.lineTo(0, 4); ctx.lineTo(-6, 8); ctx.closePath(); ctx.fill(); ctx.restore(); label("N", W - 80, H - 62, C.fg, 11, 0, "center"); }
}
let hover3 = null, HOV3 = null;
// 3D: the line, polygon or posthole under the mouse (on the screen, 6 px)
function hit3(px, py) {
  let best = null, bd = 36;
  const test = (it, pts) => { let a = null; for (const q of pts) { const b = p3(q[0], q[1], q[2]); if (a && b) { const d = segD2(px, py, a, b); if (d < bd) { bd = d; best = it; } } a = b; } };
  for (const it of IDX.lines) { if (visible(it) && (!HL.size || HL.has(it.L))) test(it, it.p.concat(it.closed ? [it.p[0]] : [])); }
  for (const it of IDX.holes) { if (visible(it) && (!HL.size || HL.has(it.L))) test(it, Array.from({length: 25}, (_, i) => [it.x + it.r * Math.cos(i / 24 * 6.2832), it.y + it.r * Math.sin(i / 24 * 6.2832), it.z])); }
  return best ? {k: "geom", it: best} : null;
}
function nearest3(px, py, tol) {
  let best = -1, bd = tol * tol;
  PLAN.rows.forEach((r, i) => { if (!rowVisible(i)) return; const a = p3(+r[1], +r[2], +r[3]); if (!a) return; const d = (a[0] - px) ** 2 + (a[1] - py) ** 2; if (d < bd) { bd = d; best = i; } });
  return best;
}
function set3d(on) {
  if (on && MEAS) measOn(false);
  EDRAG = null; if (EDIT) EDIT.ghost = null;
  if (!on && M3.fly) { M3.fly = false; FLY.keys.clear(); FLY.v = [0, 0, 0]; }
  M3.on = on; UI.m3 = on;
  $("btn3d").classList.toggle("on", on); $("leg3d").classList.toggle("hidden", !on);
  $("scale").classList.toggle("hidden", on);
  closePop(); hover = null; hover3 = null;
  if (on) { reset3d(); flyHud(); $("cursor").textContent = "3D view"; }
  $("attr").classList.toggle("hidden", on);
  draw(); saveView();
}
$("btn3d").onclick = () => set3d(!M3.on);
$("exRange").addEventListener("input", () => { const e = +$("exRange").value; M3.t[2] = M3.t[2] / M3.ex * e; M3.eye[2] = M3.eye[2] / M3.ex * e; M3.ex = e; $("exTxt").textContent = e + "×"; draw(); });

/* ---- flying through the 3D view: W A S D, Q up, E down, with a little inertia ---- */
const FLY = {keys: new Set(), v: [0, 0, 0], last: 0, raf: 0, MIN: 0.05, MAX: 100};
const flyFmt = (v) => v < 1 ? v.toFixed(2) : v < 10 ? v.toFixed(1) : Math.round(v);
function flyHud() {
  $("flySeg").querySelectorAll("button").forEach(b => b.classList.toggle("on", (b.dataset.v === "fly") === M3.fly));
  $("hint3d").innerHTML = M3.fly
    ? "<b>Speed " + flyFmt(M3.speed) + " m/s</b> · W A S D: fly · Q / E: up / down · Shift: faster · drag (wheel pressed or left): look · wheel: speed · Esc: back to orbit"
    : "Drag: turn · right-drag or Shift: move · wheel: zoom · W A S D: fly";
}
function flyMode(on, quiet) {
  if (on === M3.fly) return;
  if (on) {
    const c = camera(); M3.eye = c.eye.slice(); M3.fly = true;
    if (!M3.speed) M3.speed = Math.min(Math.max(M3.w / 12, 0.5), 10);
    if (!quiet) toast("Fly: W A S D, Q / E up and down. The mouse wheel sets the speed, drag to look. Esc returns to orbit.");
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
cv.addEventListener("contextmenu", e => { if (M3.on) e.preventDefault(); });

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
$("zAll").onclick = () => fit(unionBounds([PLAN.bounds].concat(LAYERS.filter(l => l.on).map(l => PREP[l.id] && PREP[l.id].bounds))));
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
  cv.setPointerCapture(e.pointerId); ptrs.set(e.pointerId, [e.clientX, e.clientY]); moved = false;
  if (e.button === 1) e.preventDefault();
  if (EDIT && e.button === 0 && ptrs.size === 1 && !e.shiftKey && !popEl) {
    const r = cv.getBoundingClientRect(), px = e.clientX - r.left, py = e.clientY - r.top, i = editPick(px, py);
    if (i >= 0) { const q = PLAN.rows[i]; EDRAG = {row: i, x0: +q[1], y0: +q[2], z0: +q[3], sx: px, sy: py, on: false, cur: null}; drag = null; hideTip(); return; }
  }
  if (ptrs.size === 2 && EDRAG) { EDRAG = null; draw(); }
  if (ptrs.size === 1) drag = {x: e.clientX, y: e.clientY, cx: V.cx, cy: V.cy, yaw: M3.yaw, pitch: M3.pitch, t: M3.t.slice(), pan: e.button === 2 || e.shiftKey};
  if (ptrs.size === 2) { const [a, b] = [...ptrs.values()]; pinch = {d: Math.hypot(a[0] - b[0], a[1] - b[1]), s: V.s, dist: M3.dist}; drag = null; }
});
cv.addEventListener("pointermove", e => {
  const r = cv.getBoundingClientRect(), px = e.clientX - r.left, py = e.clientY - r.top;
  if (ptrs.has(e.pointerId)) ptrs.set(e.pointerId, [e.clientX, e.clientY]);
  if (EDRAG && ptrs.has(e.pointerId)) {
    if (!EDRAG.on && Math.abs(px - EDRAG.sx) + Math.abs(py - EDRAG.sy) > 4) { EDRAG.on = true; cv.classList.add("dragging"); closePop(); }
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
    if (Math.abs(dx) + Math.abs(dy) > 3) { moved = true; cv.classList.add("dragging"); }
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
  if (M3.on) {
    CAM = camera(); const i = nearest3(px, py, 9), q = i >= 0 ? rowPoint(i) : null;
    $("cursor").textContent = i >= 0 ? PLAN.rows[i][0] + "  ·  Z " + PLAN.rows[i][3] : "3D view";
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
  if (MEAS) { MEAS.cur = measSnap(px, py); if (!MEAS.done) renderMeas(); draw(); return; }
  if (EDIT && !popEl) { const g = PLAN.can_add ? editGhost(px, py) : null; if ((g && g.it) !== (EDIT.ghost && EDIT.ghost.it) || (g && EDIT.ghost && (g.x !== EDIT.ghost.x))) { EDIT.ghost = g; draw(); } if (g) { $("tip").classList.add("hidden"); return; } }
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
  if (EDRAG && hadPtr) {
    if (EDRAG.on) { editDragDone(); drag = null; return; }
    const i = EDRAG.row; EDRAG = null; drag = null; closePop(); editId(i); return;
  }
  if (ptrs.size < 2) pinch = null;
  if (drag && !moved && MEAS && !M3.on && e.button === 0) {
    const r = cv.getBoundingClientRect(), c = measSnap(e.clientX - r.left, e.clientY - r.top);
    if (MEAS.done) MEAS = {pts: [], cur: c, done: false};
    MEAS.pts.push(c); renderMeas(); draw(); drag = null; return;
  }
  if (drag && !moved) {
    const r = cv.getBoundingClientRect(), px = e.clientX - r.left, py = e.clientY - r.top;
    if (M3.on && EDIT) { CAM = camera(); closePop(); const h = hit3(px, py); if (h) editGeom(h.it); }
    else if (M3.on) { CAM = camera(); const i = nearest3(px, py, 10); closePop(); if (i >= 0) selectRow(i, false); else { sel = null; draw(); } }
    else if (EDIT) {
      closePop(); const g = PLAN.can_add ? editGhost(px, py) : null;
      if (g) { EDIT.ghost = g; draw(); addVertexAsk(g, px, py); }
      else { const h = hitPlan(px, py, true); if (h && h.k === "pt") editId(h.row); else if (h) editGeom(h.it); }
    }
    else if (STN.pick >= 0) stPickAt(px, py);
    else clickAt(px, py);
  }
  if (drag && moved) saveView();
  drag = null;
});
cv.addEventListener("pointerleave", () => { hideTip(); HOV3 = null; if (hover) { hover = null; draw(); } });
cv.addEventListener("pointerdown", () => $("tip").classList.add("hidden"));
cv.addEventListener("contextmenu", e => { if (MEAS) { e.preventDefault(); measOn(false); } });

function snapBg(px, py, tol) {
  const x = wx(px), y = wy(py), t = tol / V.s, vb = [x - t, y - t, x + t, y + t];
  let best = null, bd = t * t;
  for (const L of LAYERS) {
    if (!L.on) continue; const P = PREP[L.id]; if (!P || P.problem) continue;
    for (const f of P.feats) {
      if (!L.subs[f.s] || !L.subs[f.s].on || !inter(f.b, vb)) continue;
      const arrs = f.t === "A" ? f.c : [f.c];
      for (const c of arrs) for (let i = 0; i < c.length; i += 2) { const d = (c[i] - x) ** 2 + (c[i + 1] - y) ** 2; if (d < bd) { bd = d; best = [c[i], c[i + 1], L.name + (L.subs.length > 1 ? " · " + L.subs[f.s].name : "")]; } }
    }
    if (P.plan) for (const it of P.plan) { const pts = it.k === "line" ? it.p : [[it.x, it.y]]; for (const q of pts) { const d = (q[0] - x) ** 2 + (q[1] - y) ** 2; if (d < bd) { bd = d; best = [q[0], q[1], L.name]; } } }
  }
  return best;
}
function clickAt(px, py) {
  closePop(); hideTip();
  const x = wx(px), y = wy(py), t = 9 / V.s;
  let best = -1, bd = t * t;
  PLAN.rows.forEach((r, i) => {
    const d = (+r[1] - x) ** 2 + (+r[2] - y) ** 2; if (d < bd && rowVisible(i)) { bd = d; best = i; }
  });
  if (best >= 0) { selectRow(best, false); return; }
  const g = hitPlan(px, py, false);
  if (g && g.k === "geom") { sel = {line: g.it}; showLinePop(g.it, px, py); showLayerInPanel(g.it.L); renderLayerPanel(); draw(); return; }
  const h = snapBg(px, py, 10);
  if (h) { pick = {x: h[0], y: h[1]}; showPickPop(h, px, py); draw(); return; }
  const inside = hitPlan(px, py, true);
  if (inside) { sel = {line: inside.it}; showLinePop(inside.it, px, py); showLayerInPanel(inside.it.L); renderLayerPanel(); draw(); return; }
  sel = null; pick = null; draw(); highlightRow(); renderLayerPanel();
}
// a measured point counts as visible when one of its symbols is on a visible layer (or it has none)
let ROWVIS = null;
function rowVisible(i) {
  if (!HIDDEN.size && !HL.size) return true;
  if (!ROWVIS || ROWVIS.v !== PLAN.v || ROWVIS.h !== [...HIDDEN].join("|") + "#" + [...HL].join("|")) {
    const ok = new Uint8Array(PLAN.rows.length), has = new Uint8Array(PLAN.rows.length);
    for (const it of PLAN.items) {
      const rows = it.k === "line" ? it.rows : [it.row], on = visible(it) && (!HL.size || HL.has(it.L)) && !(it.k === "pt" && it.t === "vertex" && !UI.vertices && it.L === "as4_vertices");
      for (const r of rows) { has[r] = 1; if (on) ok[r] = 1; }
    }
    ROWVIS = {v: PLAN.v, h: [...HIDDEN].join("|") + "#" + [...HL].join("|"), ok, has};
  }
  return !ROWVIS.has[i] || !!ROWVIS.ok[i];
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
  const kind = GKIND(it), rows = it.k === "line" ? it.rows : [it.row], r0 = PLAN.rows[rows[0]];
  const d = r0 ? parseId(r0[0]) : null, code = r0 ? normCode(r0[4]) : "", fr = d ? featRange(d.f) : null, kv = [];
  kv.push(["Layer", it.L || "-"]);
  if (d && String(d.n) !== it.L) kv.push(["Feature", String(d.n)]);
  kv.push(["Code", code]);
  if (it.k === "hole") { kv.push(["Diameter", Math.round(it.r * 200) + " cm"]); kv.push(["Z", hasZ(it.z) ? it.z.toFixed(3) : "-"]); }
  else {
    kv.push(["Points", String(it.p.length)]);
    kv.push([it.closed ? "Perimeter" : "Length", m2(it.len) + " m"]);
    if (it.area) kv.push(["Area", m2(it.area) + " m²"]);
    kv.push(["Z", it.zr ? it.zr[0].toFixed(3) + (it.zr[1] - it.zr[0] > .0005 ? " – " + it.zr[1].toFixed(3) : "") : "no heights"]);
  }
  if (fr) kv.push(["maxH / minH", fr[0].toFixed(3) + " / " + fr[1].toFixed(3)]);
  kv.push(["No.", (rows[0] + 1) + (rows.length > 1 ? " – " + (rows[rows.length - 1] + 1) : "")]);
  return {kind, kv, db: d ? dbFacts(d.n) : []};
}
const kvHtml = (kv) => '<div class="kv">' + kv.map(([k, v]) => "<span>" + esc(k) + "</span><b>" + esc(v) + "</b>").join("") + "</div>";
function tipHtml(h) {
  if (h.k === "geom") { const f = geomFacts(h.it); return '<h5>' + esc(h.it.g) + '<span class="chip">' + esc(f.kind) + "</span></h5>" + kvHtml(f.kv) + (f.db.length ? '<div class="tip-db">' + kvHtml(f.db.slice(0, 8)) + "</div>" : ""); }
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
function selectGeom(it, zoom) {
  closePop(); sel = {line: it}; pick = null;
  if (zoom) { const b = it.k === "hole" ? [it.x - it.r, it.y - it.r, it.x + it.r, it.y + it.r] : it.b; const pad = Math.max(b[2] - b[0], b[3] - b[1]) * .6 + 1; fit([b[0] - pad, b[1] - pad, b[2] + pad, b[3] + pad]); }
  showLinePop(it, it.k === "hole" ? sx(it.x) : sx((it.b[0] + it.b[2]) / 2), it.k === "hole" ? sy(it.y) : sy(it.b[3]));
  renderLayerPanel(); draw();
}

/* ======================= editing: vertices by hand, whole lines and polygons ======================= */
let EDIT = null;     // {ghost: {it, pos, x, y}}
function editOn(on) {
  if (on && !PLAN.can_add && !(PLAN.rows || []).length) { toast("Open a survey file first", true); return; }
  if (on && MEAS) measOn(false);
  EDIT = on ? {ghost: null} : null; EDRAG = null;
  $("editBtn").classList.toggle("on", !!EDIT); cv.classList.toggle("editing", !!EDIT); renderRows();
  closePop(); hideTip(); draw();
  if (on) toast((M3.on ? "Edit in 3D: drag a point to move it (it stays at its height unless it snaps). Click a point or a line to correct it."
                        : PLAN.can_add ? "Edit: drag a point to move it, click on a line or polygon to add a vertex there. Click a point or the inside of a polygon to correct it."
                                       : "Edit: drag a point to move it, click a point or a line to correct it. Adding vertices works in GSI survey files only.") +
                 " Snaps to points and lines (Alt: no snapping)." + (HL.size ? " Only points of the highlighted layers." : "") + " Esc ends.");
}
$("editBtn").onclick = () => editOn(!EDIT);
// the place on a line or polygon edge where a vertex would go
function editGhost(px, py) {
  const x = wx(px), y = wy(py);
  for (const it of IDX.pts) { if (visible(it) && (it.x - x) ** 2 + (it.y - y) ** 2 < (8 / V.s) ** 2) return null; }   // on a point: correct it instead
  let best = null, bd = (10 / V.s) ** 2;
  for (const it of IDX.lines) {
    if (!visible(it) || (HL.size && !HL.has(it.L))) continue;
    const n = it.p.length, segs = n - 1 + (it.closed ? 1 : 0);
    for (let i = 0; i < segs; i++) {
      const a = it.p[i], b = it.p[(i + 1) % n], dx = b[0] - a[0], dy = b[1] - a[1], l = dx * dx + dy * dy;
      let t = l ? ((x - a[0]) * dx + (y - a[1]) * dy) / l : 0; t = Math.max(0.05, Math.min(0.95, t));
      const qx = a[0] + t * dx, qy = a[1] + t * dy, d = (qx - x) ** 2 + (qy - y) ** 2;
      if (d < bd) { bd = d; best = {it, pos: i + 1, x: qx, y: qy, a, b, t}; }
    }
  }
  return best;
}
function drawEdit() {
  if (EDRAG && !M3.on) { dragPreview(q => [sx(q[0]), sy(q[1])]); return; }
  if (!EDIT || !EDIT.ghost || M3.on) return;
  const C = colors(), g = EDIT.ghost;
  ctx.strokeStyle = C.hl; ctx.lineWidth = 4; ctx.globalAlpha = .5; ctx.beginPath(); ctx.moveTo(sx(g.a[0]), sy(g.a[1])); ctx.lineTo(sx(g.b[0]), sy(g.b[1])); ctx.stroke(); ctx.globalAlpha = 1;
  const X = sx(g.x), Y = sy(g.y);
  ctx.fillStyle = C.bg; ctx.strokeStyle = C.hl; ctx.lineWidth = 2; ctx.beginPath(); ctx.arc(X, Y, 6, 0, 6.3); ctx.fill(); ctx.stroke();
  ctx.beginPath(); ctx.moveTo(X - 3, Y); ctx.lineTo(X + 3, Y); ctx.moveTo(X, Y - 3); ctx.lineTo(X, Y + 3); ctx.stroke();
}
/* --- moving points by drag & drop (2D and 3D); snapping to points and lines of every layer --- */
let EDRAG = null;   // {row, x0, y0, z0, sx, sy, on, cur: {x, y, z, snap, lab}}
function editPick(px, py) {     // the survey point to move: visible, of a highlighted layer if any, not a station
  let best = -1, bd = 81;
  if (M3.on) CAM = camera();
  PLAN.rows.forEach((r, i) => {
    if (!rowVisible(i) || (PLAN.src && PLAN.src[i] === "station")) return;
    const a = M3.on ? p3(+r[1], +r[2], +r[3]) : [sx(+r[1]), sy(+r[2])]; if (!a) return;
    const d = (a[0] - px) ** 2 + (a[1] - py) ** 2; if (d < bd) { bd = d; best = i; }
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
function editSnap(px, py, skip) {
  const scr = M3.on ? (q) => p3(q[0], q[1], q[2]) : (q) => [sx(q[0]), sy(q[1])];
  let bp = null, bpd = 100, bs = null, bsd = 64;
  const x = M3.on ? null : wx(px), y = M3.on ? null : wy(py), t = 12 / V.s, vb = M3.on ? null : [x - t, y - t, x + t, y + t];
  const tryP = (q, lab) => { const a = scr(q); if (!a) return; const d = (a[0] - px) ** 2 + (a[1] - py) ** 2; if (d < bpd) { bpd = d; bp = {x: q[0], y: q[1], z: q[2], snap: "point", lab}; } };
  const tryS = (qa, qb, lab) => {
    const a = scr(qa), b = scr(qb); if (!a || !b) return;
    const dx = b[0] - a[0], dy = b[1] - a[1], l = dx * dx + dy * dy; let u = l ? ((px - a[0]) * dx + (py - a[1]) * dy) / l : 0; u = Math.max(0, Math.min(1, u));
    const d = (a[0] + u * dx - px) ** 2 + (a[1] + u * dy - py) ** 2;
    if (d < bsd) { bsd = d; bs = {x: qa[0] + u * (qb[0] - qa[0]), y: qa[1] + u * (qb[1] - qa[1]), z: qa[2] != null && qb[2] != null ? qa[2] + u * (qb[2] - qa[2]) : null, snap: "line", lab}; }
  };
  for (const it of IDX.pts) { if (it.row === skip || !visible(it)) continue; tryP([it.x, it.y, hasZ(it.z) ? it.z : null], PLAN.rows[it.row][0]); }
  for (const it of IDX.lines) {
    if (!visible(it)) continue;
    const n = it.p.length;
    for (let i = 0; i < n; i++) {
      if (i + 1 >= n && !it.closed) break;
      const j = (i + 1) % n; if (it.rows[i] === skip || it.rows[j] === skip) continue;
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
  $("cursor").textContent = PLAN.rows[g.row][0] + " → E " + fmt(c.x, 3) + "  N " + fmt(c.y, 3) + "  ·  " + zt;
  draw();
}
async function editDragDone() {
  const g = EDRAG; EDRAG = null; draw();
  if (!g || !g.cur) return;
  try { const j = await api("/api/edit/move", {moves: [{row: g.row, x: g.cur.x, y: g.cur.y, z: g.cur.snap && g.cur.z != null ? g.cur.z : null}]}); toast(j.msg + " · Ctrl+Z undoes it"); }
  catch (e) { toast(e.message, true); }
}
function dragPreview(project, lineTo) {     // the lines and polygons of the point, with the point at its new place
  const g = EDRAG; if (!g || !g.on || !g.cur) return;
  const C = colors(), q = (it, i) => it.rows[i] === g.row ? [g.cur.x, g.cur.y, g.cur.z != null ? g.cur.z : g.z0] : it.p[i];
  ctx.save(); ctx.strokeStyle = C.hl; ctx.lineWidth = 2; ctx.setLineDash([5, 4]); ctx.beginPath();
  for (const it of IDX.lines) {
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
const RXID = /^(\d{4,6})([A-Za-z])(\d{2})(\d{3,6})$/;
function addVertexAsk(g, px, py) {
  if (!PLAN.can_add) { toast("Adding vertices works in GSI survey files only", true); return; }
  const run = g.it.rows, prev = PLAN.rows[run[g.pos - 1]], next = g.pos < run.length ? PLAN.rows[run[g.pos]] : null, m = RXID.exec(prev[0]);
  if (!m) { toast(prev[0] + " is not an ArchSurv ID", true); return; }
  const w = m[4].length, seq = +m[4], nid = m[1] + m[2] + m[3] + String(seq + 1).padStart(w, "0");
  const mn = next && RXID.exec(next[0]), shift = mn && +mn[4] <= seq + 1 ? run.length - g.pos : 0;
  const za = +prev[3], zb = next ? +next[3] : NaN, z = hasZ(za) && hasZ(zb) ? za + (zb - za) * g.t : (hasZ(za) ? za : zb);
  const pop = placePop("<h4>Add a vertex</h4>" + kvHtml([["New point", nid], ["Between", prev[0] + (next ? " and " + next[0] : " and the start")], ["E / N", g.x.toFixed(3) + " / " + g.y.toFixed(3)], ["Z", isFinite(z) ? z.toFixed(3) + " (between the neighbours)" : "-"], ["Code", prev[4]]]) +
    '<div class="hint">Written into the GSI file after ' + esc(prev[0]) + ', marked as entered by hand (input mode 1 in words 81-83).' + (shift ? " The " + shift + " following point" + (shift > 1 ? "s" : "") + " of this " + (g.it.closed ? "polygon" : "line") + " move up by one number." : "") + " Undo takes it back.</div>" +
    '<div class="btns"><button class="btn" data-a="x">Cancel</button><button class="btn primary" data-a="ok">Add</button></div>', px, py);
  pop.querySelector('[data-a="x"]').onclick = () => { closePop(); EDIT.ghost = null; draw(); };
  pop.querySelector('[data-a="ok"]').onclick = async () => {
    try { const j = await api("/api/edit/addvertex", {run, pos: g.pos, x: g.x, y: g.y}); closePop(); toast(j.msg); EDIT && (EDIT.ghost = null); } catch (e) { toast(e.message, true); }
  };
}
function editGeom(it) {
  const rows = it.k === "hole" ? [it.row] : it.rows, r0 = PLAN.rows[rows[0]], m = RXID.exec(r0[0]);
  if (!m) { toast(r0[0] + " is not an ArchSurv ID", true); return; }
  const name = m[1] + m[2] + m[3], codes = [...new Set(rows.map(r => PLAN.rows[r][4]))];
  modal("<h3>Correct " + esc(GKIND(it)) + " " + esc(it.g) + "</h3>" +
    '<label class="f">Name (feature, letter, shape type)<input type="text" id="gName" class="mono" style="font-size:18px;height:42px" value="' + esc(name) + '"></label><div class="hint" id="gHint"></div>' +
    '<label class="f">Code<input type="text" id="gCode" class="mono" style="font-size:16px;height:38px" value="' + esc(codes.length === 1 && codes[0].replace(/-/g, "") ? codes[0] : "") + '" placeholder="' + esc(codes.length > 1 ? "now: " + codes.join(", ") : "no code") + '"></label>' +
    '<div class="hint">For all ' + rows.length + " point" + (rows.length > 1 ? "s" : "") + " of this " + esc(GKIND(it)) + ", in the survey file; their numbers stay." + (it.g !== name && it.k !== "hole" ? " In the plan this run is called " + esc(it.g) + " (the next free letter), its points are " + esc(name) + "…" : "") + " Undo takes it back as one step.</div>" +
    '<div class="btns"><button class="btn" id="mCancel">Cancel</button><button class="btn primary" id="mOk">Save</button></div>');
  const inp = $("gName"), hint = () => { $("gHint").textContent = describeId(inp.value.trim() + "001").replace(/ · no\.? ?1\b.*$/, ""); };
  inp.oninput = hint; hint(); inp.focus(); inp.select();
  [inp, $("gCode")].forEach(x => x.onkeydown = e => { if (e.key === "Enter") $("mOk").click(); if (e.key === "Escape") closeModal(); });
  $("mCancel").onclick = closeModal;
  $("mOk").onclick = async () => {
    const body = {rows}, nn = inp.value.trim(), cc = $("gCode").value.trim();
    if (nn && nn !== name) body.name = nn;
    if (cc && !(codes.length === 1 && codes[0] === cc)) body.code = cc;
    if (!body.name && !body.code) { closeModal(); return; }
    try { const j = await api("/api/edit/geom", body); closeModal(); closePop(); toast(j.msg); } catch (e) { toast(e.message, true); }
  };
}

/* ======================= measuring: distances, heights, areas ======================= */
let MEAS = null;
function measSnap(px, py) {
  const x = wx(px), y = wy(py);
  let best = null, bd = (9 / V.s) ** 2;
  PLAN.rows.forEach((r, i) => { const d = (+r[1] - x) ** 2 + (+r[2] - y) ** 2; if (d < bd) { bd = d; best = {x: +r[1], y: +r[2], z: hasZ(+r[3]) ? +r[3] : null, lab: r[0]}; } });
  if (best) return best;
  const h = snapBg(px, py, 9);
  return h ? {x: h[0], y: h[1], z: null, lab: h[2]} : {x, y, z: null, lab: null};
}
function measOn(on) {
  if (on && M3.on) set3d(false);
  if (on && EDIT) editOn(false);
  MEAS = on ? {pts: [], cur: null, done: false} : null; cv.style.cursor = "";
  $("measBtn").classList.toggle("on", !!MEAS); cv.classList.toggle("measuring", !!MEAS);
  closePop(); hideTip(); renderMeas(); draw();
  if (on) toast("Measure: click points (they snap to measured points and plan corners). Double-click or Enter ends, Backspace removes the last point, Esc closes.");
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
function renderMeas() {
  const box = $("measBox");
  if (!MEAS) { box.classList.add("hidden"); return; }
  box.classList.remove("hidden");
  const st = measStats();
  if (st.p.length < 2) { box.innerHTML = "<span>Click the first point" + (st.p.length ? ", then the next" : "") + '.</span><button class="mini" id="measX">Close</button>'; $("measX").onclick = () => measOn(false); return; }
  const parts = ["Distance <b>" + st.d2.toFixed(3) + " m</b>" + (st.p.length > 2 ? " (" + (st.p.length - 1) + " segments)" : "")];
  if (st.d3 != null && Math.abs(st.d3 - st.d2) > .0005) parts.push("slope <b>" + st.d3.toFixed(3) + " m</b>");
  if (st.dz != null) parts.push("ΔZ <b>" + (st.dz >= 0 ? "+" : "") + st.dz.toFixed(3) + " m</b>");
  if (st.p.length > 2) parts.push("area (closed) <b>" + m2(st.area) + " m²</b>");
  box.innerHTML = "<span>" + parts.join(" · ") + '</span><button class="mini" id="measCopy">Copy</button><button class="mini" id="measNew">New</button><button class="mini" id="measX">Close</button>';
  $("measCopy").onclick = () => copy(box.querySelector("span").textContent);
  $("measNew").onclick = () => { MEAS = {pts: [], cur: null, done: false}; renderMeas(); draw(); };
  $("measX").onclick = () => measOn(false);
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
function setTips(on) { UI.tips = on; $("tipBtn").classList.toggle("on", on); if (!on) { $("tip").classList.add("hidden"); HOV = null; HOV3 = null; } saveView(); draw(); toast(on ? "Information on hover: on" : "Information on hover: off"); }
$("tipBtn").onclick = () => setTips(UI.tips === false);
cv.addEventListener("dblclick", e => {
  if (!MEAS) return; e.preventDefault();
  const p = MEAS.pts; if (p.length > 1 && p[p.length - 1].x === p[p.length - 2].x && p[p.length - 1].y === p[p.length - 2].y) p.pop();
  MEAS.done = true; renderMeas(); draw();
});

/* ======================= popovers and editing ======================= */
let popEl = null;
function closePop() { if (popEl) { popEl.remove(); popEl = null; } }
function placePop(html, px, py) {
  closePop();
  const d = document.createElement("div"); d.className = "pop"; d.innerHTML = '<button class="mini x" title="Close">✕</button>' + html;
  $("mapbox").appendChild(d);
  const w = d.offsetWidth, h = d.offsetHeight;
  d.style.left = Math.min(Math.max(8, px + 14), W - w - 8) + "px"; d.style.top = Math.min(Math.max(8, py - 20), H - h - 8) + "px";
  d.querySelector(".x").onclick = () => { closePop(); sel = null; pick = null; draw(); highlightRow(); };
  popEl = d; return d;
}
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
function selectRow(i, center) {
  sel = {row: i}; pick = null;
  const r = PLAN.rows[i], inf = PLAN.info[i] || {}, d = inf.id;
  if (center && !M3.on) { V.cx = +r[1]; V.cy = +r[2]; if (V.s < 30) V.s = 60; saveView(); }
  draw(); highlightRow(true);
  let px = sx(+r[1]), py = sy(+r[2]);
  if (M3.on) { CAM = camera(); const a = p3(+r[1], +r[2], +r[3]); if (a) { px = a[0]; py = a[1]; } }
  const pop = placePop("<h4>" + esc(r[0]) + "</h4>" +
    '<div class="chips"><span class="chip k-' + esc(inf.kind) + '">' + esc(d ? d.shape_name : KIND[inf.kind] || inf.kind) + "</span>" + (inf.geom ? '<span class="chip">' + esc(inf.geom) + "</span>" : "") + (rowLayer(i) ? '<span class="chip">Layer <b>' + esc(rowLayer(i)) + "</b></span>" : "") + "</div>" +
    '<div class="kv"><span>X / E</span><b>' + esc(r[1]) + "</b><span>Y / N</span><b>" + esc(r[2]) + "</b><span>Z / H</span><b>" + esc(r[3]) + "</b><span>Code</span><b>" + esc(r[4]) + "</b><span>No.</span><b>" + (i + 1) + "</b></div>" +
    (inf.notes && inf.notes.length ? '<div class="hint">' + esc(inf.notes.join(" · ")) + "</div>" : "") +
    (PLAN.editable === false ? '<div class="hint">IDX files are read only here.</div>' :
    '<div class="btns"><button class="btn" data-a="edit">Correct</button>' + (inf.kind === "station" ? "" : '<button class="btn danger" data-a="del">Discard</button>') + "</div>") +
    '<button class="mini" data-a="copy" style="align-self:flex-start">Copy coordinates</button>', px, py);
  const be = pop.querySelector('[data-a="edit"]'), bd = pop.querySelector('[data-a="del"]');
  if (be) be.onclick = () => editId(i);
  if (bd) bd.onclick = () => discard(i);
  pop.querySelector('[data-a="copy"]').onclick = () => copy(r[1] + " " + r[2] + " " + r[3]);
}
function showLinePop(it, px, py) {
  const f = geomFacts(it);
  const pop = placePop("<h4>" + esc(it.g) + '</h4><div class="chips"><span class="chip">' + esc(f.kind) + "</span></div>" + kvHtml(f.kv) + (f.db.length ? '<div class="tip-db">' + kvHtml(f.db) + "</div>" : "") +
    '<div class="btns"><button class="btn" data-a="ed">Correct</button><button class="btn" data-a="hl">Highlight layer</button><button class="btn" data-a="z">Zoom</button></div>' +
    '<div class="hint">' + (it.k === "hole" ? "Tap its centre to correct the point." : "Tap a vertex to correct its point ID or code.") + "</div>" +
    '<button class="mini" data-a="c" style="align-self:flex-start">Copy name</button>', px, py);
  pop.querySelector('[data-a="hl"]').onclick = () => { HL.clear(); HL.add(it.L); renderLayerPanel(); draw(); };
  pop.querySelector('[data-a="ed"]').onclick = () => editGeom(it);
  pop.querySelector('[data-a="z"]').onclick = () => selectGeom(it, true);
  pop.querySelector('[data-a="c"]').onclick = () => copy(it.g);
}
function showPickPop(h, px, py) {
  const pop = placePop('<div class="hint" style="margin-right:18px">' + esc(h[2]) + "</div>" + '<div class="kv"><span>E</span><b>' + fmt(h[0]) + "</b><span>N</span><b>" + fmt(h[1]) + "</b></div>" +
    '<div class="btns"><button class="btn" data-a="e">Copy E</button><button class="btn" data-a="n">Copy N</button><button class="btn" data-a="b">Copy both</button></div>', px, py);
  pop.querySelector('[data-a="e"]').onclick = () => copy(fmt(h[0]));
  pop.querySelector('[data-a="n"]').onclick = () => copy(fmt(h[1]));
  pop.querySelector('[data-a="b"]').onclick = () => copy(fmt(h[0]) + " " + fmt(h[1]));
}
function modal(html) { $("modal").innerHTML = html; $("veil").classList.add("on"); }
function closeModal() { $("veil").classList.remove("on"); }
$("veil").addEventListener("click", e => { if (e.target === $("veil")) closeModal(); });
function editId(i, focusCode) {
  const r = PLAN.rows[i];
  if (PLAN.editable === false) { toast("This file is read only here (IDX)", true); return; }
  modal("<h3>Correct measurement</h3><div class=\"hint\">Measurement no. " + (i + 1) + " · " + esc(r[1]) + " / " + esc(r[2]) + " / " + esc(r[3]) + "</div>" +
    '<label class="f">Point ID<input type="text" id="newId" class="mono" style="font-size:18px;height:42px" value="' + esc(r[0]) + '"></label><div class="hint" id="idHint"></div>' +
    '<label class="f">Code<input type="text" id="newCode" class="mono" style="font-size:16px;height:38px" value="' + esc(r[4].replace(/-/g, "") ? r[4] : "") + '" placeholder="no code"></label>' +
    '<div class="hint">The survey file is changed' + (S.dataset && S.dataset.kind === "gsi" ? " (point ID in word 11, code in word 71 of the measurement)" : "") + '. Undo is possible as long as AS4Field is open.</div>' +
    '<div class="btns"><button class="btn" id="mCancel">Cancel</button><button class="btn primary" id="mOk">Save</button></div>');
  const inp = $("newId"), cod = $("newCode"), f = focusCode ? cod : inp; f.focus(); f.select();
  const hint = () => { $("idHint").textContent = describeId(inp.value.trim()); };
  inp.oninput = hint; hint();
  [inp, cod].forEach(x => x.onkeydown = e => { if (e.key === "Enter") $("mOk").click(); if (e.key === "Escape") closeModal(); });
  $("mCancel").onclick = closeModal;
  $("mOk").onclick = async () => {
    const id = inp.value.trim(), code = cod.value.trim(), body = {row: i};
    if (id !== r[0]) body.id = id;
    if (code && code !== r[4]) body.code = code;
    if (!("id" in body) && !("code" in body)) { closeModal(); return; }
    try { const j = await api("/api/edit", body); closeModal(); closePop(); toast(j.msg); } catch (e) { toast(e.message, true); }
  };
}
function describeId(p) {
  const m = /^(\d{4,6})([A-Za-z])(\d{2})(\d{3,6})$/.exec(p);
  const names = {"00": "Section nail", "01": "Height point", "02": "Polyline", "03": "Polygon", "06": "Posthole", "33": "Closed polyline", "51": "Sample point", "52": "Sample polyline", "53": "Sample polygon", "61": "Posthole", "71": "Find point", "72": "Find polyline", "73": "Find polygon", "81": "3D marker", "91": "Fixed point", "92": "Trench polyline", "93": "Trench polygon"};
  if (!m) return /^[\d._-]+$/.test(p) && /[._-]/.test(p) ? "Station" : "Not an ArchSurv point ID - kept, but not drawn by AS4CAD.";
  if (!names[m[3]]) return "Unknown shape type " + m[3];
  return "Feature " + (+m[1]) + " · container " + m[2].toUpperCase() + " · " + names[m[3]] + " · no. " + (+m[4]);
}
function discard(i) {
  const r = PLAN.rows[i];
  modal("<h3>Discard " + esc(r[0]) + "?</h3><div class=\"hint\">The measurement is removed from the survey file" + (S.dataset && S.dataset.kind === "gsi" ? " (with a code line that belongs only to it)" : "") + ". Undo is possible as long as AS4Field is open.</div>" +
    '<div class="btns"><button class="btn" id="mCancel">Cancel</button><button class="btn primary" id="mOk" style="background:var(--err);border-color:var(--err);color:#fff">Discard</button></div>');
  $("mCancel").onclick = closeModal;
  $("mOk").onclick = async () => { try { const j = await api("/api/delete", {row: i}); closeModal(); closePop(); sel = null; toast(j.msg); } catch (e) { toast(e.message, true); } };
}

/* ======================= last measurement card ======================= */
function pidHtml(p, d) {
  if (!d) return esc(p);
  const sl = d.seqlen;
  return '<span class="f">' + esc(p.slice(0, p.length - sl - 3)) + '</span><span class="l">' + esc(p.charAt(p.length - sl - 3)) + '</span><span class="s">' + esc(p.substr(p.length - sl - 2, 2)) + '</span><span class="q">' + esc(p.slice(p.length - sl)) + "</span>";
}
let lastOpen = null;
function renderLast() {
  if (!$("lastMain")) {
    $("last").innerHTML = '<div id="lastMain"></div><div id="liveCodeBox" class="livecode">' +
      '<div class="np-h">Next point<span class="np-id mono" id="npId"></span><span class="tg">IDs from<span class="seg mini-seg" id="pcIds" title="Which point ID measurements released on the instrument get. Points measured with the Measure button always get the ID set here."><button data-v="0">Total station</button><button data-v="1">AS4Field</button></span></span></div>' +
      '<div class="np-row"><input id="npF" class="mono" maxlength="6" placeholder="Feature" title="Feature number" inputmode="numeric"><input id="npC" class="mono" maxlength="1" title="Container letter"><select id="npS" class="mono" title="Shape type"></select><input id="npN" class="mono" type="number" min="1" title="Running number - goes up by one with every point"><button class="mini" id="npLast" title="From the last measurement (next number)">↺</button></div>' +
      '<div class="np-go"><input type="text" id="liveCode" class="mono" maxlength="16" placeholder="Code" autocomplete="off" title="Measurements without a code get this code (word 71 in the survey file). Empty: off."><button class="mini" id="liveCodeX" title="No code">✕</button><span class="spacer" style="flex:1"></span><button class="btn primary" id="measBtn" title="The instrument measures (GSI Online); the point gets the ID above">Measure</button></div></div>';
    const npSet = (k, v) => { const o = Object.assign({}, S.settings.next_pt || {}); o[k] = v; saveSetting("next_pt", o); renderLiveCode(); };
    $("npF").addEventListener("change", e => { const v = e.target.value.trim(); if (v && !/^\d{1,6}$/.test(v)) { toast("The feature as a number", true); return; } npSet("f", v); });
    $("npC").addEventListener("input", e => { const v = e.target.value.toUpperCase().replace(/[^A-Z]/g, ""); e.target.value = v; if (v) npSet("c", v); });
    $("npS").addEventListener("change", e => npSet("s", e.target.value));
    $("npN").addEventListener("change", e => { const v = parseInt(e.target.value, 10); if (v >= 1) npSet("n", v); });
    $("npLast").onclick = () => {
      const n = PLAN.rows.length, d = n && PLAN.info[n - 1] && PLAN.info[n - 1].id;
      if (!d) { toast("The last measurement has no ArchSurv point ID", true); return; }
      saveSetting("next_pt", {f: String(+d.feature), c: d.letter, s: d.shape, n: d.seq + 1, w: d.seqlen || 3}); renderLiveCode();
    };
    $("pcIds").onclick = e => { const b = e.target.closest("button"); if (b) { saveSetting("pc_ids", b.dataset.v === "1"); renderLiveCode(); } };
    $("measBtn").onclick = measureNow;
    const lc = $("liveCode");
    lc.addEventListener("change", () => { const v = lc.value.trim(); if (/[\s,]/.test(v)) { toast("A code without spaces or commas", true); return; } saveSetting("live_code", v); renderLiveCode(); });
    lc.addEventListener("keydown", e => { if (e.key === "Enter") lc.blur(); });
    $("liveCodeX").onclick = () => { lc.value = ""; saveSetting("live_code", ""); renderLiveCode(); };
  }
  renderLiveCode();
  const box = $("lastMain"), n = PLAN.rows.length;
  if (lastOpen === null && S) lastOpen = !!S.running;
  if (!n) {
    box.innerHTML = '<div class="last-h">' + (S && S.running ? "Waiting for the first measurement" : "Ready") + '</div><div class="last-b hint">' +
      (S && S.running ? "Measure a point on the instrument." : "Open a survey file or start recording." + (S && S.settings.instrument_format === "gsi" ? " Leica: data output to <b>Interface</b>, <b>GSI 16</b>, a mask with <b>coordinates</b>." : "")) + "</div>";
    return;
  }
  const i = n - 1, r = PLAN.rows[i], inf = PLAN.info[i] || {}, d = inf.id;
  let chips = '<span class="chip k-' + esc(inf.kind) + '">' + esc(d ? d.shape_name + " (" + d.shape + ")" : KIND[inf.kind] || inf.kind) + "</span>";
  if (d) chips += '<span class="chip">Feature <b>' + esc(+d.feature) + '</b></span><span class="chip">' + (d.category === "posthole" ? "Ø" : "Container") + " <b>" + esc(d.letter) + '</b></span><span class="chip">No. <b>' + d.seq + "</b></span>";
  if (r[4] && r[4].replace(/-/g, "")) chips += '<span class="chip">Code <b>' + esc(r[4]) + "</b></span>";
  if (rowLayer(i)) chips += '<span class="chip">Layer <b>' + esc(rowLayer(i)) + "</b></span>";
  const notes = (inf.notes || []).map(t => '<div class="alert ' + (/^gap/.test(t) ? "warn" : "info") + '">' + esc(t) + "</div>").join("");
  box.innerHTML = '<div class="last-h">Last measurement <span class="muted" id="lastAgo" style="text-transform:none;letter-spacing:0;font-weight:500"></span><span class="spacer" style="flex:1"></span><button class="mini" id="lastTog">' + (lastOpen ? "−" : "+") + "</button></div>" +
    '<div class="last-b"><div class="pid" style="cursor:pointer" id="lastPid" title="Select">' + pidHtml(r[0], d) + "</div>" +
    (lastOpen ? '<div class="chips">' + chips + '</div><div class="xyz"><div><span>X / E</span><b>' + esc(r[1]) + "</b></div><div><span>Y / N</span><b>" + esc(r[2]) + "</b></div><div><span>Z / H</span><b>" + esc(r[3]) + "</b></div></div>" + notes : "") +
    (inf.next ? '<div class="next">Next <b>' + esc(inf.next) + '</b><button class="mini" id="nextCopy">Copy</button></div>' : "") + "</div>";
  $("lastTog").onclick = () => { lastOpen = !lastOpen; renderLast(); };
  $("lastPid").onclick = () => selectRow(i, true);
  if ($("nextCopy")) $("nextCopy").onclick = () => copy(inf.next);
}

function nextId(o) {
  if (!o || !/^\d{1,6}$/.test(o.f || "") || !/^[A-Z]$/.test(o.c || "") || !/^\d\d$/.test(o.s || "")) return "";
  return o.f.padStart(4, "0") + o.c + o.s + String(o.n || 1).padStart(Math.max(3, Math.min(6, o.w || 3)), "0");
}
function renderLiveCode() {
  const b = $("liveCodeBox"); if (!b || !S) return;
  const gsi = S.dataset && S.dataset.kind === "gsi", st = S.settings;
  b.style.display = gsi && (S.running || st.live_code || st.pc_ids) ? "" : "none";
  if (document.activeElement !== $("liveCode")) $("liveCode").value = st.live_code || "";
  b.classList.toggle("on", !!st.live_code);
  const o = st.next_pt || {}, sel = $("npS");
  if (!sel.options.length) sel.innerHTML = Object.entries(S.shapes || {}).map(([k, v]) => '<option value="' + k + '">' + k + " " + esc(v) + "</option>").join("");
  const set = (id, v) => { if (document.activeElement !== $(id)) $(id).value = v; };
  set("npF", o.f || ""); set("npC", o.c || ""); set("npN", o.n || 1); sel.value = o.s || "03";
  $("pcIds").querySelectorAll("button").forEach(b => b.classList.toggle("on", (b.dataset.v === "1") === !!st.pc_ids));
  const id = nextId(o);
  $("npId").innerHTML = id ? pidHtml(id, {seqlen: Math.max(3, Math.min(6, o.w || 3))}) : '<span class="muted" style="font-weight:500">feature?</span>';
  $("measBtn").style.display = S.remote ? "" : "none";
  $("npId").style.opacity = (st.pc_ids || S.remote) ? 1 : .45;
}
let measuring = false;
async function measureNow() {
  if (measuring) return;
  measuring = true; $("measBtn").disabled = true; $("measBtn").textContent = "Measuring…";
  try { const j = await api("/api/measure", {}); toast(j.msg); }
  catch (e) { toast(e.message, true); }
  finally { measuring = false; if ($("measBtn")) { $("measBtn").disabled = false; $("measBtn").textContent = "Measure"; } }
}

/* ======================= station (free station computed in AS4Field) ======================= */
const STN = {pts: [], res: null, pick: -1};
const gon = r => fmt(((r * 200 / Math.PI) % 400 + 400) % 400, 4);
const mm = v => v == null ? "–" : (v * 1000).toFixed(1);
function stNum(v) { v = String(v == null ? "" : v).trim().replace(",", "."); return v === "" ? null : (isFinite(+v) ? +v : NaN); }
function renderStation() {
  if (!S) return;
  const st = S.settings;
  if (document.activeElement !== $("stHi")) $("stHi").value = STN.hi != null ? STN.hi : (st.rstation && st.rstation.hi ? st.rstation.hi : "");
  if (document.activeElement !== $("stHr")) $("stHr").value = st.target_h || 0;
  $("stPushRow").style.display = S.remote ? "flex" : "none";
  $("stPts").innerHTML = STN.pts.map((p, i) => '<div class="stp' + (p.use === false ? " off" : "") + '" data-i="' + i + '">' +
    '<div class="r"><input type="checkbox" data-f="use" title="Use this point"' + (p.use === false ? "" : " checked") + '><input class="c mono" data-f="name" placeholder="Point" value="' + esc(p.name || "") + '">' +
    '<button class="mini" data-a="pick" title="Pick in the plan"' + (STN.pick === i ? ' style="background:var(--accent);color:#fff"' : "") + '>◎</button><button class="mini" data-a="meas">Measure</button><button class="mini" data-a="del" title="Remove">✕</button></div>' +
    '<div class="r"><input class="c mono" data-f="E" placeholder="E" value="' + (p.E ?? "") + '"><input class="c mono" data-f="N" placeholder="N" value="' + (p.N ?? "") + '"><input class="n mono" data-f="H" placeholder="H" title="Height - empty: the point does not count for the height" value="' + (p.H ?? "") + '"></div>' +
    '<div class="m' + (p.sd ? " ok" : "") + '">' + (p.sd ? "Hz " + gon(p.hz) + "  V " + gon(p.v) + "  SD " + fmt(p.sd, 4) + " m  hr " + fmt(p.hr, 3) : "not measured") + "</div></div>").join("") ||
    '<div class="hint">No known points yet.</div>';
  renderStRes(); renderStCur();
}
function renderStRes() {
  const r = STN.res, box = $("stRes");
  if (!r) { box.innerHTML = STN.err ? '<div class="alert warn">' + esc(STN.err) + "</div>" : ""; return; }
  const lim = Math.max(0.01, 3 * (r.s0 || 0)), pm = v => v == null ? "–" : "± " + (v * 1000).toFixed(1) + " mm";
  const acc = [["Position accuracy", pm(r.sPos), r.sE != null ? "E " + pm(r.sE) + " · N " + pm(r.sN) : ""],
    ["Height accuracy", r.sHmean != null ? pm(r.sHmean) : "–", r.n_height < 2 ? (r.n_height ? "one point with a height - no check" : "no point with a height") : "from " + r.n_height + " points, spread " + pm(r.sH)],
    ["Hz accuracy", r.sOri != null ? "± " + (r.sOri * 200 / Math.PI * 1000).toFixed(1) + " mgon" : "–", "orientation " + gon(r.ori) + " gon"]];
  box.innerHTML = '<div class="stres"><div class="stacc">' + acc.map(a => '<div><span>' + a[0] + '</span><b>' + a[1] + '</b><small>' + esc(a[2]) + "</small></div>").join("") + "</div>" +
    '<div class="xyz"><div><span>E</span><b>' + fmt(r.E, 4) + "</b></div><div><span>N</span><b>" + fmt(r.N, 4) + "</b></div><div><span>" + (r.hi ? "H ground" : "H axis") + "</span><b>" + (r.H == null ? "–" : fmt(r.H, 4)) + "</b></div></div>" +
    '<div class="hint">s0 ' + (r.s0 == null ? "–" : mm(r.s0) + " mm") + ", " + r.redundancy + " redundant" + (r.redundancy < 3 ? " - weak check, a third point helps" : "") + " · a free scale would be " + r.scale_ppm.toFixed(0) + " ppm (not used)" + (Math.abs(r.scale_ppm) > 2000 ? ' - <b class="big">the measured distances do not fit the coordinates: wrong point aimed at, or wrong coordinates?</b>' : "") + "</div>" +
    '<table><tr><th>Point</th><th>dE mm</th><th>dN mm</th><th>dL mm</th><th>dH mm</th></tr>' +
    r.residuals.map(x => "<tr><td>" + esc(x.name) + "</td><td>" + mm(x.dE) + "</td><td>" + mm(x.dN) + '</td><td class="' + (x.dL > lim ? "big" : "") + '">' + mm(x.dL) + '</td><td class="' + (x.dH != null && Math.abs(x.dH) > lim ? "big" : "") + '">' + mm(x.dH) + "</td></tr>").join("") + "</table>" +
    (r.H == null ? '<label class="f">Station height - no known point has a height: type the height of the instrument\'s axis' + (r.hi ? " minus the instrument height" : "") + '<input type="number" step="0.001" id="stHtyped" class="mono"></label>' : "") + "</div>";
}
function renderStCur() {
  const c = S.settings.rstation || {}, box = $("stCur");
  if (c.E == null) { box.innerHTML = '<div class="hint">None. The Measure button then takes the coordinates the instrument computes from its own station.</div>'; return; }
  box.innerHTML = '<div class="pid mono">' + esc(c.name) + '</div><div class="xyz"><div><span>E</span><b>' + fmt(c.E, 4) + "</b></div><div><span>N</span><b>" + fmt(c.N, 4) + "</b></div><div><span>H</span><b>" + fmt(c.H, 4) + "</b></div></div>" +
    '<div class="hint">' + (c.hi ? "Instrument height " + fmt(c.hi, 3) + " · " : "Height of the axis · ") + (c.on_instrument ? "set on the instrument too (" + esc(c.on_instrument) + ")" : "orientation " + gon(c.ori) + " gon") + " · " + esc(c.time || "") + "</div>" +
    '<label class="tg" style="display:flex;gap:6px;align-items:center;font-size:12px"><input type="checkbox" id="stUse"' + (c.use === false ? "" : " checked") + '>Use for all measurements</label>' +
    '<div class="hint">' + (c.use === false ? "Off: every point takes the coordinates the instrument computes from its own station." : "Every point is computed from this station, also those released on the instrument (they need Hz, V and slope distance in the output mask; without them a point is not taken). Do not orient the instrument again while this station is in use.") + '</div><div class="btns"><button class="btn" id="stForget">Forget</button></div>';
  $("stUse").onchange = e => saveSetting("rstation", {use: e.target.checked});
  $("stForget").onclick = () => { saveSetting("rstation", {}); S.settings.rstation = {}; renderStCur(); draw(); };
}
function stPoints() {
  return STN.pts.filter(p => p.use !== false && p.sd).map(p => ({name: p.name || "P" + (STN.pts.indexOf(p) + 1), E: stNum(p.E), N: stNum(p.N), H: stNum(p.H), hz: p.hz, v: p.v, sd: p.sd, hr: p.hr}));
}
async function stCompute() {
  STN.res = null; STN.err = "";
  const pts = stPoints(), hi = stNum($("stHi").value) ?? 0;
  if (pts.some(p => p.E == null || p.N == null || Number.isNaN(p.E) || Number.isNaN(p.N) || Number.isNaN(p.H))) STN.err = "Every measured point needs its E and N as numbers.";
  else if (Number.isNaN(hi)) STN.err = "The instrument height as a number, or empty.";
  else if (pts.length >= 2) {
    try { STN.res = (await api("/api/station/compute", {points: pts, hi})).r; } catch (e) { STN.err = e.message; }
  } else if (pts.length) STN.err = "Measure at least two known points.";
  renderStRes(); draw();
}
$("stPts").addEventListener("change", e => {
  const el = e.target, d = el.closest(".stp"); if (!d) return; const p = STN.pts[+d.dataset.i], f = el.dataset.f;
  if (f === "use") p.use = el.checked; else if (f) p[f] = el.value.trim();
  renderStation(); stCompute();
});
$("stPts").addEventListener("click", async e => {
  const b = e.target.closest("button"), d = e.target.closest(".stp"); if (!b || !d) return; const i = +d.dataset.i, p = STN.pts[i];
  if (b.dataset.a === "del") { STN.pts.splice(i, 1); STN.pick = -1; renderStation(); stCompute(); }
  else if (b.dataset.a === "pick") { STN.pick = STN.pick === i ? -1 : i; cv.style.cursor = STN.pick >= 0 ? "crosshair" : ""; renderStation(); if (STN.pick >= 0) toast("Click the known point in the plan"); }
  else if (b.dataset.a === "meas") {
    b.disabled = true; b.textContent = "…";
    try { const m = (await api("/api/station/measure", {})).m; Object.assign(p, m, {hr: +S.settings.target_h || 0}); } catch (er) { toast(er.message, true); }
    renderStation(); stCompute();
  }
});
$("stTest").onclick = async () => {
  const b = $("stTest"); b.disabled = true; b.textContent = "Asking…";
  try { toast((await api("/api/remote/test", {})).msg); } catch (e) { toast(e.message, true); }
  b.disabled = false; b.textContent = "Test connection";
};
$("stAdd").onclick = () => { STN.pts.push({use: true}); renderStation(); };
$("stPick").onclick = () => { STN.pts.push({use: true}); STN.pick = STN.pts.length - 1; cv.style.cursor = "crosshair"; renderStation(); toast("Click the known point in the plan"); };
$("stHi").addEventListener("change", e => { STN.hi = e.target.value; stCompute(); });
$("stHr").addEventListener("change", e => { const v = stNum(e.target.value); if (v == null || Number.isNaN(v)) return; saveSetting("target_h", v); });
$("stSet").onclick = async () => {
  const r = STN.res; if (!r) { toast("Compute the station first: at least two measured known points", true); return; }
  const st = {E: r.E, N: r.N, H: r.H, hi: r.hi, ori: r.ori};
  if (st.H == null) { const t = stNum($("stHtyped") && $("stHtyped").value); if (t == null || Number.isNaN(t)) { toast("Type the station height", true); return; } st.H = t; }
  const push = S.remote && $("stPush").checked;
  if (push) { $("stSet").disabled = true; $("stSet").textContent = "Do not touch the instrument…"; }
  try { const j = await api("/api/station/set", {name: $("stName").value, st, push}); if (j.st.on_instrument) { STN.res = null; STN.pts.forEach(p => { delete p.sd; }); } /* its circle reads azimuths now */ S.settings.rstation = j.st; toast("Station " + j.st.name + " set" + (j.st.on_instrument ? ", also on the instrument" : j.st.push_error ? " in AS4Field only - " + j.st.push_error : ""), !!j.st.push_error); renderStation(); draw(); } catch (e) { toast(e.message, true); }
  $("stSet").disabled = false; $("stSet").textContent = "Set station";
};
function stPickAt(px, py) {
  const s = editSnap(px, py);
  if (!s || s.snap !== "point") { toast("No point here - zoom in or type the coordinates", true); return; }
  const p = STN.pts[STN.pick]; if (!p) return;
  const own = s.lab && PLAN.rows.some(r => r[0] === s.lab);
  Object.assign(p, {name: own ? s.lab : (p.name || "P" + (STN.pick + 1)), E: fmt(s.x, 4), N: fmt(s.y, 4), H: hasZ(s.z) ? fmt(s.z, 4) : ""});
  STN.pick = -1; cv.style.cursor = ""; renderStation(); stCompute();
}
function drawStation() {
  if (M3.on || !S) return;
  const tri = (x, y, r) => { ctx.beginPath(); ctx.moveTo(x, y - r); ctx.lineTo(x + r * .87, y + r / 2); ctx.lineTo(x - r * .87, y + r / 2); ctx.closePath(); };
  ctx.save(); ctx.lineWidth = 2; ctx.strokeStyle = "#e0662f"; ctx.fillStyle = "#e0662f"; ctx.font = "600 11px system-ui,sans-serif";
  if (UI.tab === "station") STN.pts.forEach((p, i) => {
    const E = stNum(p.E), N = stNum(p.N); if (E == null || N == null || Number.isNaN(E) || Number.isNaN(N)) return;
    const x = sx(E), y = sy(N); tri(x, y, 9); ctx.stroke(); ctx.fillText(String(i + 1), x + 9, y - 7);
    const used = STN.pts.filter(q => q.use !== false && q.sd), rr = STN.res && used.includes(p) && STN.res.residuals[used.indexOf(p)];
    if (rr && rr.dL > 0) { const k = Math.min(40, rr.dL * 2000) / rr.dL; ctx.beginPath(); ctx.moveTo(x, y); ctx.lineTo(x + rr.dE * k, y - rr.dN * k); ctx.stroke(); }   // residual: 2 px per mm
  });
  const c = UI.tab === "station" && STN.res ? STN.res : (S.settings.rstation && S.settings.rstation.E != null && S.settings.rstation.use !== false ? S.settings.rstation : null);
  if (c) { const x = sx(c.E), y = sy(c.N); tri(x, y, 11); ctx.globalAlpha = .25; ctx.fill(); ctx.globalAlpha = 1; ctx.stroke(); ctx.beginPath(); ctx.arc(x, y, 2.5, 0, 7); ctx.fill(); if (c.name) ctx.fillText(c.name, x + 12, y + 4); }
  ctx.restore();
}
/* ======================= drawer: rows, log, raw ======================= */
function renderRows() {
  const q = $("search").value.trim().toLowerCase(), out = [];
  const n = PLAN.rows.length;
  for (let i = n - 1; i >= 0; i--) {
    const r = PLAN.rows[i]; if (q && !r[0].toLowerCase().includes(q) && !r[4].toLowerCase().includes(q)) continue;
    const inf = PLAN.info[i] || {}, notes = (inf.notes || []).filter(t => !/^no ArchSurv/.test(t));
    out.push('<tr data-i="' + i + '"' + (sel && sel.row === i ? ' class="sel"' : "") + '><td class="muted">' + (i + 1) + '</td><td class="idc">' + esc(r[0]) +
      (notes.length ? '<div class="sub' + (notes.some(t => /^gap/.test(t)) ? " warn" : "") + '">' + esc(notes.join(" · ")) + "</div>" : "") +
      '</td><td>' + typeTag(i, inf) + "</td>" + [1, 2, 3].map(c => '<td class="num' + (EDIT && PLAN.editable ? ' ed" data-c="' + c + '" title="Double-click: change' : "") + '">' + esc(r[c]) + "</td>").join("") + '<td class="cd">' + esc(r[4]) + "</td></tr>");
    if (out.length >= 3000) break;
  }
  $("rows").innerHTML = out.join("");
  $("noRows").style.display = n ? "none" : "";
  $("rowsInfo").textContent = n ? n + " points · " + ((PLAN.counts && PLAN.counts.geom) || 0) + " lines & polygons" : "";
}
$("rows").addEventListener("click", e => { const tr = e.target.closest("tr"); if (tr) selectRow(+tr.dataset.i, true); });
$("rows").addEventListener("dblclick", e => {
  const tr = e.target.closest("tr"); if (!tr) return;
  const td = e.target.closest("td.ed"); if (td && EDIT) { cellEdit(td, +tr.dataset.i, +td.dataset.c); return; }
  editId(+tr.dataset.i, !!e.target.closest("td.cd"));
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
$("search").addEventListener("input", () => UI.dtab === "db" ? renderDbRows() : renderRows());
function highlightRow(scroll) {
  document.querySelectorAll("#rows tr.sel").forEach(t => t.classList.remove("sel"));
  if (sel && sel.row != null) { const tr = document.querySelector('#rows tr[data-i="' + sel.row + '"]'); if (tr) { tr.classList.add("sel"); if (scroll) tr.scrollIntoView({block: "nearest"}); } }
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
  $("lnPreview").innerHTML = (own.field ? "Own naming (the AS4CAD settings say <b>" + esc(LY.cad_field || "ID") + "</b>)." : "As AS4CAD: <b>" + esc(LY.field === "Template" ? "Template " + LY.tpl : LY.field) + "</b>.") +
    (ex.length ? " Now: " + ex.map(n => "<code>" + esc(n) + "</code>").join(", ") + (LYR.size > 3 ? " …" : "") : "") + " Used in the layer panel and the DXF.";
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
/* ======================= the database as a table (drawer) ======================= */
let DBSEL = -1, FEATS = null;
function itemFeature(it) {
  if (it.f != null && it.f !== "") return parseInt(it.f, 10);
  const r = PLAN.rows[it.k === "line" ? it.rows[0] : it.row], d = r && parseId(r[0]); return d ? d.n : null;
}
function featIndex() {      // feature number -> its items in the plan
  if (FEATS && FEATS.v === PLAN.v && FEATS.n === PLAN.items.length) return FEATS.m;
  const m = new Map();
  for (const it of PLAN.items) { if (it.k === "pt" && (it.t === "vertex" || it.t === "station")) continue; const n = itemFeature(it); if (n == null) continue; if (!m.has(n)) m.set(n, []); m.get(n).push(it); }
  FEATS = {v: PLAN.v, n: PLAN.items.length, m}; return m;
}
// columns of the database table: order and hidden ones kept (UI.dbcols), a filter per column
let DBFILT = {};
function dbCols() {
  const st = UI.dbcols || {}, H = DBD.headers, key = H.indexOf(DBD.key);
  const order = (st.order || []).filter(h => H.includes(h));
  const base = key >= 0 ? [DBD.key].concat(H.filter(h => h !== DBD.key)) : H.slice();
  for (const h of base) if (!order.includes(h)) order.push(h);
  return order.filter(h => !(st.hidden || []).includes(h)).map(h => H.indexOf(h));
}
function saveDbCols(st) { UI.dbcols = st; saveView(); renderDbTable(true); }
function renderDbTable(head) {
  if (UI.dtab !== "db") return;
  const all = DBD.all || [], cols = dbCols();
  $("dtabDb").textContent = all.length ? "Database (" + all.length + ")" : "Database";
  $("noDb").style.display = all.length ? "none" : "";
  $("dbColsBtn").classList.toggle("hidden", !all.length);
  if (head !== false || !$("dbHead").children.length) {
    $("dbHead").innerHTML = all.length ? "<tr>" + cols.map(i => '<th draggable="true" data-col="' + esc(DBD.headers[i]) + '" title="Drag to move the column">' + esc(DBD.headers[i]) + "</th>").join("") + "</tr>" +
      '<tr class="dbf">' + cols.map(i => '<th><input type="text" data-f="' + esc(DBD.headers[i]) + '" value="' + esc(DBFILT[DBD.headers[i]] || "") + '" placeholder="filter"></th>').join("") + "</tr>" : "";
  }
  renderDbRows();
}
function renderDbRows() {
  const all = DBD.all || [], fi = featIndex(), cols = dbCols(), q = $("search").value.trim().toLowerCase();
  const fl = Object.entries(DBFILT).filter(([h, v]) => v && DBD.headers.includes(h)).map(([h, v]) => [DBD.headers.indexOf(h), v.toLowerCase()]);
  const out = [];
  for (let k = 0; k < all.length && out.length < 3000; k++) {
    const [n, r] = all[k], txt = (v) => String(v == null ? "" : v).toLowerCase();
    if (q && !r.some(v => txt(v).includes(q))) continue;
    if (fl.some(([i, v]) => !txt(r[i]).includes(v))) continue;
    out.push('<tr data-k="' + k + '" class="' + (fi.has(n) ? "" : "off") + (k === DBSEL ? " sel" : "") + '" title="' + (fi.has(n) ? "Feature " + n + " in this survey" : "not in this survey") + '">' +
      cols.map(i => "<td>" + esc(r[i] == null ? "" : String(r[i]).slice(0, 120)) + "</td>").join("") + "</tr>");
  }
  $("dbRows").innerHTML = out.join("");
}
$("dbHead").addEventListener("input", e => { const f = e.target.closest("[data-f]"); if (f) { DBFILT[f.dataset.f] = f.value; renderDbRows(); } });
let dbDrag = null;
$("dbHead").addEventListener("dragstart", e => { const th = e.target.closest("[data-col]"); if (th) { dbDrag = th.dataset.col; e.dataTransfer.effectAllowed = "move"; } });
$("dbHead").addEventListener("dragover", e => { if (dbDrag && e.target.closest("[data-col]")) e.preventDefault(); });
$("dbHead").addEventListener("drop", e => {
  const th = e.target.closest("[data-col]"); if (!th || !dbDrag || th.dataset.col === dbDrag) return; e.preventDefault();
  const order = dbCols().map(i => DBD.headers[i]), st = Object.assign({}, UI.dbcols);
  const hidden = (st.hidden || []).filter(h => DBD.headers.includes(h));
  const from = order.indexOf(dbDrag); order.splice(from, 1);
  const r = th.getBoundingClientRect(), to = order.indexOf(th.dataset.col) + (e.clientX > r.left + r.width / 2 ? 1 : 0);
  order.splice(to, 0, dbDrag); st.order = order.concat(hidden); dbDrag = null; saveDbCols(st);
});
$("dbColsBtn").onclick = () => {
  const st = UI.dbcols || {}, hidden = st.hidden || [], shown = dbCols().map(i => DBD.headers[i]);
  const list = shown.concat(DBD.headers.filter(h => !shown.includes(h)));
  const pop = placePop('<h4>Columns</h4><div class="subs" style="max-height:300px;overflow:auto">' + list.map(h => '<label class="sub"><input type="checkbox" data-hc="' + esc(h) + '"' + (hidden.includes(h) ? "" : " checked") + ">" + esc(h) + (h === DBD.key ? ' <span class="n">feature no.</span>' : "") + "</label>").join("") + "</div>" +
    '<div class="btns"><button class="btn" data-a="all">Show all</button><button class="btn" data-a="reset">Original order</button></div>', W - 260, H - 40);
  pop.addEventListener("change", e => { const c = e.target.closest("[data-hc]"); if (!c) return; const s2 = Object.assign({}, UI.dbcols); const hd = new Set(s2.hidden || []); c.checked ? hd.delete(c.dataset.hc) : hd.add(c.dataset.hc); s2.hidden = [...hd]; saveDbCols(s2); });
  pop.querySelector('[data-a="all"]').onclick = () => { saveDbCols(Object.assign({}, UI.dbcols, {hidden: []})); closePop(); };
  pop.querySelector('[data-a="reset"]').onclick = () => { saveDbCols(Object.assign({}, UI.dbcols, {order: []})); closePop(); };
};
function dbSelect(k, scroll) {
  const all = DBD.all || []; if (!all[k]) return;
  DBSEL = k; const n = all[k][0], its = featIndex().get(n) || [];
  document.querySelectorAll("#dbRows tr.sel").forEach(t => t.classList.remove("sel"));
  const tr = document.querySelector('#dbRows tr[data-k="' + k + '"]'); if (tr) { tr.classList.add("sel"); if (scroll) tr.scrollIntoView({block: "nearest"}); }
  HL.clear(); for (const it of its) if (it.L) HL.add(it.L);
  if (its.length && $("dbZoom").checked) fit(itemsBounds(its, 1));
  $("cursor").textContent = its.length ? "Feature " + n + " · " + [...HL].join(", ") : "Feature " + (n == null ? "?" : n) + " is not in this survey";
  renderLayerPanel(); draw();
}
$("dbRows").addEventListener("click", e => { const tr = e.target.closest("tr"); if (tr) { dbSelect(+tr.dataset.k); $("dDb").focus({preventScroll: true}); } });
$("dDb").addEventListener("keydown", e => {
  if (e.key !== "ArrowDown" && e.key !== "ArrowUp") return; e.preventDefault();
  const trs = [...document.querySelectorAll("#dbRows tr")]; if (!trs.length) return;
  let i = trs.findIndex(t => +t.dataset.k === DBSEL); i = i < 0 ? 0 : Math.max(0, Math.min(trs.length - 1, i + (e.key === "ArrowDown" ? 1 : -1)));
  dbSelect(+trs[i].dataset.k, true);
});
$("dbZoom").addEventListener("change", () => { UI.dbzoom = $("dbZoom").checked; saveView(); if (UI.dbzoom && DBSEL >= 0) dbSelect(DBSEL); });

/* ======================= the database ======================= */
let DBST = null;
const DBF = {path: "dbPath", base_id: "dbBase", table_id: "dbTableId", view_id: "dbView", host: "dbHost", port: "dbPort", dbname: "dbName", user: "dbUser", gs_url: "dbGs"};
async function loadDb(rebuild) {
  try { DBST = await api("/api/db"); DBD = await api("/api/db/data"); } catch (e) { return; }
  renderDb(); renderDbColors(); renderLayerNames(); DBSEL = -1; renderDbTable();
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
  const L = DBST.loaded, ks = $("dbKey");
  $("dbKeyList").innerHTML = L ? L.headers.slice().sort(natCmp).map(h => '<option value="' + esc(h) + '">').join("") : "";
  if (document.activeElement !== ks) ks.value = L ? L.key : "";
  $("dbBadge").textContent = L ? L.matched + " / " + L.keys : "";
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
  es.addEventListener("status", e => { const d = JSON.parse(e.data); S.state = d.state; S.state_msg = d.msg; renderStatus(); renderLast(); });
  es.addEventListener("plan", () => loadPlan());
  es.addEventListener("nextpt", e => { S.settings.next_pt = JSON.parse(e.data); renderLiveCode(); });
  es.addEventListener("db", () => loadDb(true));
  es.addEventListener("colors", e => { const d = JSON.parse(e.data); S.settings.layer_colors = S.settings.layer_colors || {}; S.settings.layer_colors[d.path] = d.colors; renderLayerPanel(); draw(); });
  es.addEventListener("measurement", async e => {
    const d = JSON.parse(e.data); lastAt = Date.now(); lastOpen = true;
    await loadPlan();
    if (S.dataset) { S.dataset.n = PLAN.rows.length; renderStatus(); }
    const p = lastPoint();
    if (UI.follow && p) { const X = sx(p.x), Y = sy(p.y); if (X < W * .15 || X > W * .85 || Y < H * .15 || Y > H * .85) { V.cx = p.x; V.cy = p.y; saveView(); } }
    draw();
  });
  es.addEventListener("log", e => { const d = JSON.parse(e.data); S.log.unshift(d); const ul = $("log"); if (ul.querySelector(".nothing")) ul.innerHTML = ""; ul.insertAdjacentHTML("afterbegin", logHtml(d)); if (d.level === "error") toast(d.text, true); });
  es.addEventListener("raw", e => { const d = JSON.parse(e.data); S.raw.unshift(d); const ul = $("raw"); if (ul.querySelector(".nothing")) ul.innerHTML = ""; ul.insertAdjacentHTML("afterbegin", rawHtml(d)); });
  es.addEventListener("layers", e => { LAYERS = JSON.parse(e.data); prepareLayers(); });
  es.addEventListener("finder", e => finderEvent(JSON.parse(e.data)));
  es.addEventListener("alert", e => { const d = JSON.parse(e.data); if (d.kind === "angles" || d.kind === "zero" || d.kind === "station") anglesAlert(d); });
}
let firstState = true, lastLayerKey = null;
function applyState() {
  if (firstState) {
    Object.assign(UI, S.settings.ui || {});
    if (S.settings.view && S.settings.view.s) V = Object.assign(V, S.settings.view); else fitWhenLoaded = true;
    $("dbZoom").checked = !!UI.dbzoom;
    setTab(UI.tab); setDTab(UI.dtab); renderTools(); firstState = false;
    if (UI.m3) setTimeout(() => set3d(true), 900);
    loadDb(true);
  }
  $("crsInput").value = (S.settings.crs || "").replace("EPSG:", "");
  setForm(); renderMapSrc(); renderStatus(); renderLog(); renderCrs(); renderSymZoom(); renderLayerNames(); renderDbColors(); renderLiveCode(); if (UI.tab === "station") renderStation();
  LAYERS = S.layers; prepareLayers();
  const lk = JSON.stringify(S.style && [S.style.layers, S.style.mode, S.style.source]);
  if (lk !== lastLayerKey) { lastLayerKey = lk; if (PLAN.items.length) { buildLayers(); draw(); } }
  if (!S.dataset || S.dataset.v !== PLAN.v || S.dataset.path !== PLAN.path) { PLAN.path = S.dataset && S.dataset.path; loadPlan(); }
}

/* ======================= misc buttons ======================= */
document.querySelectorAll("[data-export]").forEach(b => b.addEventListener("click", async () => {
  try { const j = await api("/api/export", {fmt: b.dataset.export}); if (!j.cancelled) toast("Saved: " + j.path); } catch (e) { toast(e.message, true); }
}));
$("openFolder").onclick = () => api("/api/open", {}).catch(e => toast(e.message, true));
$("quitBtn").onclick = async () => { try { S = await api("/api/state"); applyState(); } catch (e) {} if (!offerTransfer(quitAsk)) quitAsk(); };
function quitAsk() {
  modal("<h3>Quit AS4Field?</h3><div class=\"hint\">" + (S && S.running ? "Recording stops. Everything received so far is saved." : "Everything is saved.") + '</div><div class="btns"><button class="btn" id="mCancel">Cancel</button><button class="btn primary" id="mOk">Quit</button></div>');
  $("mCancel").onclick = closeModal;
  $("mOk").onclick = async () => { try { await api("/api/quit", {}); } catch (e) {} closeModal(); $("bye").classList.add("on"); };
}
const KEYS = [["+  /  −", "zoom in / out"], ["F", "whole survey"], ["A", "survey and all data"], ["L", "layers"], ["M", "measure distances and areas"],
  ["3", "3D view on / off (Esc while flying: back to orbit)"], ["T", "table on / off"], ["P", "panel on / off"], ["E", "edit: move points (drag), add vertices by hand, correct lines and polygons"], ["Alt while dragging", "edit: no snapping"], ["H", "clear the highlight"], ["I", "information on hover on / off"], ["Ctrl + Z", "undo the last correction"],
  ["Enter / Backspace", "while measuring: end / remove the last point"],
  ["W A S D", "3D: fly forward, left, back, right"], ["Q / E", "3D: fly up / down"], ["Shift", "3D: fly faster"],
  ["Wheel", "3D flying: speed (no zoom)"], ["Wheel pressed + drag", "3D flying: look around"], ["Esc", "close, cancel"], ["?", "this list"]];
function showKeys() {
  modal("<h3>Keyboard shortcuts</h3><div class=\"keys\">" + KEYS.map(k => "<kbd>" + esc(k[0]) + "</kbd><span>" + esc(k[1]) + "</span>").join("") + "</div>" +
    '<div class="hint">With the mouse: hover a line, polygon or point to see its attributes; click it for more. Drag moves the plan, the wheel zooms.</div>' +
    '<div class="btns"><button class="btn primary" id="mOk">OK</button></div>');
  $("mOk").onclick = closeModal;
}
$("helpBtn").onclick = showKeys;
document.addEventListener("keydown", e => {
  const typing = /^(INPUT|TEXTAREA|SELECT)$/.test((document.activeElement || {}).tagName || ""), modalOn = $("veil").classList.contains("on");
  if (e.key === "Escape") {
    if (EDRAG) { EDRAG = null; cv.classList.remove("dragging"); draw(); return; }
    if (modalOn) { closeModal(); return; }
    if (M3.on && M3.fly) { flyMode(false); return; }
    if (EDIT && !popEl) { editOn(false); return; }
    if (MEAS) { if (MEAS.pts.length && !MEAS.done) { MEAS = {pts: [], cur: MEAS.cur, done: false}; renderMeas(); draw(); } else measOn(false); return; }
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
  if (MEAS && e.key === "Enter") { MEAS.done = true; renderMeas(); draw(); return; }
  if (MEAS && e.key === "Backspace") { e.preventDefault(); MEAS.pts.pop(); MEAS.done = false; renderMeas(); draw(); return; }
  const k = e.key;
  const act = {"+": () => zoomAt(1.6, W / 2, H / 2), "=": () => zoomAt(1.6, W / 2, H / 2), "-": () => zoomAt(1 / 1.6, W / 2, H / 2),
    f: () => $("zFit").click(), a: () => $("zAll").click(), m: () => measOn(!MEAS), "3": () => set3d(!M3.on), t: () => $("tableBtn").click(),
    e: () => editOn(!EDIT), i: () => setTips(UI.tips === false), p: () => $("sideBtn").click(), h: () => { HL.clear(); renderLayerPanel(); draw(); }, "?": showKeys,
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
