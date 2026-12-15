"""The "latest activation" card: kn0ble.com/field/latest.png.

A 1200x630 PNG for the newest published Field Report, made for places
that can show an image but can't run scripts (Josh's QRZ bio). It's a
still of the replay map (park glowing, great-circle lines to every
contact coloured by band) with the park, date and numbers over it, and a
"WATCH THE REPLAY" pill. The QRZ link points at kn0ble.com/field/latest,
which redirects to the same report.

Rendered once when something changes and saved next to the reports
(field_reports/latest.png + latest.json); requests just send the file.
`refresh()` re-renders only when the newest published report, its last
edit, or CARD_VERSION changed, so calling it is cheap.

Data comes from field_reports.public_index() / public_report(), the same
functions behind /field-reports/index.json and /report/<id>.json.
"""
from __future__ import annotations

import json
import logging
import math
import os
import threading
import time
from datetime import datetime
from functools import lru_cache
from pathlib import Path

from PIL import Image, ImageDraw, ImageFilter, ImageFont

import field_reports

logger = logging.getLogger(__name__)

CARD_VERSION = 1  # bump when the design changes, so cards re-render
W, H = 1200, 630
SS = 2  # drawn at 2x, then scaled down for smooth edges

BG = (11, 18, 32)          # #0b1220
PANEL = (15, 26, 46)       # #0f1a2e
ACCENT = (45, 212, 191)    # #2dd4bf
TEXT = (255, 255, 255)
MUTED = (148, 163, 184)    # #94a3b8
LAND = (21, 35, 60)
COAST = (44, 66, 100)

# Same colours as the live map (field/field.js).
BAND_COLORS = {
    "160M": "#c084fc", "80M": "#a78bfa", "60M": "#818cf8", "40M": "#60a5fa", "30M": "#38bdf8",
    "20M": "#2dd4bf", "17M": "#4ade80", "15M": "#a3e635", "12M": "#facc15", "10M": "#fb923c",
    "6M": "#f87171", "2M": "#f472b6", "1.25M": "#e879f9", "70CM": "#fda4af",
}

US_STATES = {
    "AL": "Alabama", "AK": "Alaska", "AZ": "Arizona", "AR": "Arkansas", "CA": "California",
    "CO": "Colorado", "CT": "Connecticut", "DE": "Delaware", "DC": "District of Columbia",
    "FL": "Florida", "GA": "Georgia", "HI": "Hawaii", "ID": "Idaho", "IL": "Illinois",
    "IN": "Indiana", "IA": "Iowa", "KS": "Kansas", "KY": "Kentucky", "LA": "Louisiana",
    "ME": "Maine", "MD": "Maryland", "MA": "Massachusetts", "MI": "Michigan", "MN": "Minnesota",
    "MS": "Mississippi", "MO": "Missouri", "MT": "Montana", "NE": "Nebraska", "NV": "Nevada",
    "NH": "New Hampshire", "NJ": "New Jersey", "NM": "New Mexico", "NY": "New York",
    "NC": "North Carolina", "ND": "North Dakota", "OH": "Ohio", "OK": "Oklahoma", "OR": "Oregon",
    "PA": "Pennsylvania", "RI": "Rhode Island", "SC": "South Carolina", "SD": "South Dakota",
    "TN": "Tennessee", "TX": "Texas", "UT": "Utah", "VT": "Vermont", "VA": "Virginia",
    "WA": "Washington", "WV": "West Virginia", "WI": "Wisconsin", "WY": "Wyoming",
}

ROOT = Path(__file__).resolve().parent
FONT_DIR = ROOT / "fonts"
LAND_FILE = ROOT / "static" / "qso_map" / "areas.geojson"

_lock = threading.Lock()


def png_path() -> Path:
    return field_reports.data_dir() / "latest.png"


def _meta_path() -> Path:
    return field_reports.data_dir() / "latest.json"


# ---------------------------------------------------------------------
# Which report is "latest"
# ---------------------------------------------------------------------

def latest_report_id() -> str | None:
    """Newest published activation (by first QSO, as on /field/)."""
    reps = field_reports.list_reports(published_only=True)
    return reps[0]["id"] if reps else None


def _key(rid: str) -> str:
    rep = field_reports.get_report(rid) or {}
    return f"{rid}:{rep.get('updated_at', 0)}:{CARD_VERSION}"


def refresh(force: bool = False) -> Path | None:
    """Make sure latest.png shows the newest published report. Renders
    only if that changed. Returns the PNG path, or None if nothing is
    published."""
    with _lock:
        rid = latest_report_id()
        png, meta = png_path(), _meta_path()
        if not rid:
            for p in (png, meta):
                p.unlink(missing_ok=True)
            return None
        key = _key(rid)
        if not force and png.is_file():
            try:
                if json.loads(meta.read_text("utf-8")).get("key") == key:
                    return png
            except (OSError, ValueError):
                pass
        report = field_reports.public_report(rid)
        if report is None:
            return png if png.is_file() else None
        started = time.monotonic()
        img = render(report)
        tmp = png.with_suffix(".tmp.png")
        img.save(tmp, "PNG")
        os.replace(tmp, png)
        meta.write_text(json.dumps({"key": key, "id": rid, "rendered_at": time.time()}), "utf-8")
        logger.info("rendered latest card for %s in %.1fs", rid, time.monotonic() - started)
        return png


# ---------------------------------------------------------------------
# Drawing helpers
# ---------------------------------------------------------------------

@lru_cache(maxsize=None)
def _font(weight: str, px: int) -> ImageFont.FreeTypeFont:
    name = {"x": "Inter-ExtraBold.otf", "b": "Inter-Bold.otf", "s": "Inter-SemiBold.otf",
            "r": "Inter-Regular.otf"}[weight]
    return ImageFont.truetype(str(FONT_DIR / name), px * SS)


@lru_cache(maxsize=1)
def _land() -> list[list[tuple[float, float]]]:
    """Every land ring as (lon, lat) points."""
    try:
        data = json.loads(LAND_FILE.read_text("utf-8"))
    except (OSError, ValueError):
        logger.exception("land polygons unreadable; card map will be bare")
        return []
    rings = []
    for f in data.get("features", []):
        g = f.get("geometry") or {}
        polys = g.get("coordinates", []) if g.get("type") == "MultiPolygon" else [g.get("coordinates", [])]
        for poly in polys:
            for ring in poly:
                if len(ring) >= 3:
                    rings.append([(float(x), float(y)) for x, y in ring])
    return rings


def _hex(c: str, alpha: int = 255) -> tuple:
    c = c.lstrip("#")
    return (int(c[0:2], 16), int(c[2:4], 16), int(c[4:6], 16), alpha)


def _merc_y(lat: float) -> float:
    lat = max(-82.0, min(82.0, lat))
    return math.log(math.tan(math.pi / 4 + math.radians(lat) / 2))


def _gc_path(a, b, steps=48):
    """Great circle from a to b as (lat, lon), lon kept continuous."""
    lat1, lon1, lat2, lon2 = map(math.radians, (a[0], a[1], b[0], b[1]))
    d = 2 * math.asin(math.sqrt(math.sin((lat2 - lat1) / 2) ** 2 +
                                math.cos(lat1) * math.cos(lat2) * math.sin((lon2 - lon1) / 2) ** 2))
    if d < 1e-9:
        return [a, b]
    out, prev = [], None
    for i in range(steps + 1):
        f = i / steps
        A, B = math.sin((1 - f) * d) / math.sin(d), math.sin(f * d) / math.sin(d)
        x = A * math.cos(lat1) * math.cos(lon1) + B * math.cos(lat2) * math.cos(lon2)
        y = A * math.cos(lat1) * math.sin(lon1) + B * math.cos(lat2) * math.sin(lon2)
        z = A * math.sin(lat1) + B * math.sin(lat2)
        lat, lon = math.degrees(math.atan2(z, math.hypot(x, y))), math.degrees(math.atan2(y, x))
        if prev is not None:
            while lon - prev > 180:
                lon -= 360
            while lon - prev < -180:
                lon += 360
        prev = lon
        out.append((lat, lon))
    return out


def _unwrap(lon: float, ref: float) -> float:
    while lon - ref > 180:
        lon -= 360
    while lon - ref < -180:
        lon += 360
    return lon


class _Projection:
    """Web Mercator fitted so the park and its contacts fill `box`."""

    def __init__(self, pts, box):
        x0, y0, x1, y1 = box
        xs = [math.radians(lon) for _, lon in pts]
        ys = [_merc_y(lat) for lat, _ in pts]
        minx, maxx, miny, maxy = min(xs), max(xs), min(ys), max(ys)
        # At least ~14 degrees across, so a local activation still shows
        # the coastline around the park.
        min_span = math.radians(14)
        if maxx - minx < min_span:
            c = (minx + maxx) / 2
            minx, maxx = c - min_span / 2, c + min_span / 2
        if maxy - miny < min_span * 0.6:
            c = (miny + maxy) / 2
            miny, maxy = c - min_span * 0.3, c + min_span * 0.3
        bw, bh = maxx - minx, maxy - miny
        self.k = min((x1 - x0) / bw, (y1 - y0) / bh) * 0.86
        self.cx, self.cy = (minx + maxx) / 2, (miny + maxy) / 2
        self.ox, self.oy = (x0 + x1) / 2, (y0 + y1) / 2

    def __call__(self, lat, lon):
        return (self.ox + (math.radians(lon) - self.cx) * self.k,
                self.oy - (_merc_y(lat) - self.cy) * self.k)

    def lon_at(self, x):
        return math.degrees(self.cx + (x - self.ox) / self.k)


def _rounded(draw, box, r, **kw):
    draw.rounded_rectangle([v * SS for v in box], radius=r * SS, **kw)


def _fit_font(draw, text, weight, size, max_w, min_size=30):
    while size > min_size and draw.textlength(text, font=_font(weight, size)) > max_w * SS:
        size -= 2
    return _font(weight, size)


def _wrap(draw, text, weight, size, max_w, max_lines=2, min_size=40):
    """Biggest size (down to min_size) at which `text` fits in max_lines."""
    words = text.split()
    for s in range(size, min_size - 1, -2):
        f = _font(weight, s)
        lines, cur = [], ""
        for w in words:
            trial = (cur + " " + w).strip()
            if draw.textlength(trial, font=f) <= max_w * SS:
                cur = trial
            else:
                if cur:
                    lines.append(cur)
                cur = w
        if cur:
            lines.append(cur)
        if len(lines) <= max_lines and all(draw.textlength(l, font=f) <= max_w * SS for l in lines):
            return f, s, lines
    f = _font(weight, min_size)
    return f, min_size, lines[:max_lines - 1] + [" ".join(lines[max_lines - 1:])]


def _state_name(parks) -> str:
    for p in parks:
        loc = (p.get("location") or "").split(",")[0].strip()
        if loc.startswith("US-") and loc[3:] in US_STATES:
            return US_STATES[loc[3:]]
        if loc:
            return loc
    return ""


def _date(iso: str) -> str:
    try:
        d = datetime.strptime(iso[:10], "%Y-%m-%d")
    except (TypeError, ValueError):
        return ""
    return f"{d.strftime('%b')} {d.day}, {d.year}"


# ---------------------------------------------------------------------
# The card
# ---------------------------------------------------------------------

def _draw_map(report) -> Image.Image:
    st = report.get("station") or {}
    park = report.get("parks", [{}])[0] if report.get("parks") else {}
    me_lat = st.get("lat") if st.get("lat") is not None else park.get("lat")
    me_lon = st.get("lon") if st.get("lon") is not None else park.get("lon")
    contacts = [q for q in report.get("qso_list", []) if q.get("lat") is not None]

    img = Image.new("RGBA", (W * SS, H * SS), BG + (255,))
    if me_lat is None:
        return img
    me = (me_lat, me_lon)
    # Fit to the nearest ~90% of contacts; lines to the far DX run off
    # the edge instead of shrinking everything else to a speck.
    ranked = sorted(contacts, key=lambda q: q.get("km") or 0)
    keep = ranked[:max(1, math.ceil(len(ranked) * 0.9))] if len(ranked) >= 8 else ranked
    pts = [me] + [(q["lat"], _unwrap(q["lon"], me_lon)) for q in keep]
    # The map sits to the right of the text, but everything is drawn
    # across the whole card so land runs under the text panel too.
    proj = _Projection(pts, (560 * SS, 40 * SS, 1170 * SS, 600 * SS))

    land = ImageDraw.Draw(img)
    lon_lo, lon_hi = proj.lon_at(0), proj.lon_at(W * SS)
    for ring in _land():
        rl = [p[0] for p in ring]
        lo, hi = min(rl), max(rl)
        for shift in (-360, 0, 360):
            if hi + shift < lon_lo - 5 or lo + shift > lon_hi + 5:
                continue
            xy = [proj(lat, lon + shift) for lon, lat in ring]
            land.polygon(xy, fill=LAND + (255,), outline=COAST + (255,), width=SS)

    # Lines, under the dots. One layer so overlapping lines add up.
    lines = Image.new("RGBA", img.size, (0, 0, 0, 0))
    ld = ImageDraw.Draw(lines)
    seen = set()
    line_alpha = 150 if len(contacts) <= 60 else 115 if len(contacts) <= 200 else 90
    order = sorted(contacts, key=lambda q: q.get("km") or 0, reverse=True)
    for q in order:
        key = (round(q["lat"], 2), round(q["lon"], 2), q.get("band"))
        if key in seen:
            continue
        seen.add(key)
        dest = (q["lat"], _unwrap(q["lon"], me_lon))
        color = _hex(BAND_COLORS.get((q.get("band") or "").upper(), "#94a3b8"), 70 if q.get("approx") else line_alpha)
        ld.line([proj(lat, lon) for lat, lon in _gc_path(me, dest)], fill=color, width=2 * SS, joint="curve")
    img.alpha_composite(lines)

    # Contact dots, with a soft glow.
    glow = Image.new("RGBA", img.size, (0, 0, 0, 0))
    gd = ImageDraw.Draw(glow)
    dots = Image.new("RGBA", img.size, (0, 0, 0, 0))
    dd = ImageDraw.Draw(dots)
    for q in contacts:
        x, y = proj(q["lat"], _unwrap(q["lon"], me_lon))
        c = _hex(BAND_COLORS.get((q.get("band") or "").upper(), "#94a3b8"))
        r = 4 * SS
        if q.get("approx"):
            dd.ellipse([x - r, y - r, x + r, y + r], outline=c[:3] + (200,), width=SS)
        else:
            gd.ellipse([x - r * 2.2, y - r * 2.2, x + r * 2.2, y + r * 2.2], fill=c[:3] + (90,))
            dd.ellipse([x - r, y - r, x + r, y + r], fill=c[:3] + (255,))
    img.alpha_composite(glow.filter(ImageFilter.GaussianBlur(5 * SS)))
    img.alpha_composite(dots)

    # The park: a teal glow, rings, and a bright core.
    px, py = proj(*me)
    pg = Image.new("RGBA", img.size, (0, 0, 0, 0))
    pgd = ImageDraw.Draw(pg)
    for rad, a in ((70, 50), (42, 90), (22, 170)):
        pgd.ellipse([px - rad * SS, py - rad * SS, px + rad * SS, py + rad * SS], fill=ACCENT + (a,))
    img.alpha_composite(pg.filter(ImageFilter.GaussianBlur(14 * SS)))
    d = ImageDraw.Draw(img)
    for rad, a in ((30, 70), (19, 130)):
        d.ellipse([px - rad * SS, py - rad * SS, px + rad * SS, py + rad * SS], outline=ACCENT + (a,), width=2 * SS)
    d.ellipse([px - 10 * SS, py - 10 * SS, px + 10 * SS, py + 10 * SS], fill=ACCENT + (255,))
    d.ellipse([px - 4 * SS, py - 4 * SS, px + 4 * SS, py + 4 * SS], fill=(240, 255, 252, 255))
    return img


def _shade(img: Image.Image) -> None:
    """Darken the left side so the text reads over the map."""
    shade = Image.new("L", (W * SS, 1), 0)
    for x in range(W * SS):
        t = x / SS
        a = 238 if t < 470 else max(0, int(238 * (1 - (t - 470) / 260)))
        shade.putpixel((x, 0), a)
    mask = shade.resize((W * SS, H * SS))
    img.paste(Image.new("RGBA", img.size, BG + (255,)), (0, 0), mask)


def _check(d, x, y, s, color):
    d.line([(x, y + s * 0.5), (x + s * 0.38, y + s * 0.88), (x + s, y)], fill=color, width=int(s * 0.2), joint="curve")


def render(report: dict) -> Image.Image:
    img = _draw_map(report)
    _shade(img)
    d = ImageDraw.Draw(img)
    L = 56  # left margin

    parks = report.get("parks") or []
    park = parks[0] if parks else {}
    name = park.get("name") or report.get("title") or "Field activation"
    refs = " + ".join(p.get("ref", "") for p in parks if p.get("ref")) or ""
    state = _state_name(parks)

    # KN0BLE mark, top left.
    y = 46
    d.text((L * SS, y * SS), "KN0BLE", font=_font("x", 26), fill=TEXT)
    mw = d.textlength("KN0BLE", font=_font("x", 26)) / SS
    d.ellipse([(L + mw + 14) * SS, (y + 12) * SS, (L + mw + 20) * SS, (y + 18) * SS], fill=ACCENT)
    d.text(((L + mw + 30) * SS, (y + 5) * SS), "POTA FIELD REPORT", font=_font("s", 17), fill=MUTED)

    # Park reference pill + state.
    y = 124
    if refs:
        f = _font("b", 22)
        tw = d.textlength(refs, font=f) / SS
        _rounded(d, (L, y, L + tw + 30, y + 40), 20, fill=PANEL, outline=ACCENT, width=2 * SS)
        d.text(((L + 15) * SS, (y + 7) * SS), refs, font=f, fill=ACCENT)
        sx = L + tw + 46
    else:
        sx = L
    if state:
        d.text((sx * SS, (y + 8) * SS), state, font=_font("s", 22), fill=MUTED)

    # Park name, up to two lines.
    y = 184
    f, size, lines = _wrap(d, name, "x", 60, 560, max_lines=2, min_size=38)
    lh = int(size * 1.08)
    for i, line in enumerate(lines):
        d.text((L * SS, (y + i * lh) * SS), line, font=f, fill=TEXT)
    y += lh * len(lines) + 10

    d.text((L * SS, y * SS), _date(report.get("first", "")), font=_font("s", 24), fill=MUTED)
    y += 54

    # Numbers.
    stats = report.get("stats") or {}
    nums = [
        (f"{report.get('qsos', 0):,}", "QSOs"),
        (str(report.get("states", 0)), "STATES"),
        (str(report.get("entities", 0)), "DXCC"),
    ]
    bx = L
    for value, label in nums:
        fv = _font("x", 40)
        w = max(d.textlength(value, font=fv) / SS, d.textlength(label, font=_font("s", 15)) / SS) + 40
        w = max(w, 122)
        _rounded(d, (bx, y, bx + w, y + 96), 14, fill=PANEL + (235,), outline=(30, 46, 74), width=SS)
        d.text(((bx + 20) * SS, (y + 12) * SS), value, font=fv, fill=TEXT)
        d.text(((bx + 20) * SS, (y + 64) * SS), label, font=_font("s", 15), fill=MUTED)
        bx += w + 14
    y += 96 + 26

    # Bottom row: the replay pill, then the valid badge.
    y = H - 56 - 58
    pill_text = "WATCH THE REPLAY"
    fp = _font("x", 22)
    tw = d.textlength(pill_text, font=fp) / SS
    pw = tw + 96
    _rounded(d, (L, y, L + pw, y + 58), 29, fill=ACCENT)
    tx, ty = L + 30, y + 29
    d.polygon([(tx * SS, (ty - 11) * SS), (tx * SS, (ty + 11) * SS), ((tx + 19) * SS, ty * SS)], fill=BG)
    d.text(((L + 62) * SS, (y + 15) * SS), pill_text, font=fp, fill=BG)

    valid = report.get("valid", stats.get("valid"))
    if valid:
        bx = L + pw + 18
        fb = _font("b", 17)
        label = "VALID ACTIVATION"
        bw = d.textlength(label, font=fb) / SS + 62
        _rounded(d, (bx, y + 8, bx + bw, y + 50), 21, fill=(15, 46, 48), outline=ACCENT, width=2 * SS)
        _check(d, (bx + 18) * SS, (y + 22) * SS, 15 * SS, ACCENT)
        d.text(((bx + 44) * SS, (y + 18) * SS), label, font=fb, fill=ACCENT)

    # Site address, bottom right, small.
    fu = _font("s", 16)
    url = "kn0ble.com/field"
    d.text(((W - 40) * SS - d.textlength(url, font=fu), (H - 40) * SS), url, font=fu, fill=MUTED)

    return img.resize((W, H), Image.LANCZOS).convert("RGB")
