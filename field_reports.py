"""Field Reports: POTA activations shown on kn0ble.com/field.

Josh uploads an activation's ADIF log at /admin/field. The log is
parsed into a report (park, date, QSOs with map positions), he adds a
title, a write-up and photos, and publishes it. kn0ble.com's nginx
proxies /field/api/ and /field/photos/ to the public routes in app.py,
so the static pages there draw the map and the infographic from JSON.

Everything lives on the data volume next to the SQLite file, so it
survives container updates:

    field_reports/index.json          every report, plus two caches
    field_reports/<id>/log.adi        the uploaded log, as uploaded
    field_reports/<id>/<photo>.jpg    resized photo (EXIF stripped)
    field_reports/<id>/<photo>-t.jpg  thumbnail

FIELD_REPORTS_DIR overrides the folder (tests use a temp dir).

Positions for the map, best first: the QSO's own LAT/LON, its
GRIDSQUARE, a callsign already looked up (here or on the QSL Photo Map),
a QRZ lookup with the admin's QRZ session, and last the DXCC entity's
reference point (marked approximate so the page can draw it hollow).
"""
from __future__ import annotations

import json
import logging
import math
import os
import re
import secrets
import shutil
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import requests

import db
import dxcc

logger = logging.getLogger(__name__)

POTA_PARK_URL = "https://api.pota.app/park/{ref}"
USER_AGENT = "KN0BLE-FieldReports/1.0 (+https://kn0ble.com/field)"

# A POTA reference: program prefix, dash, number. "US-1234", "VE-0012",
# "GB-0123", "4X-0001". Anything after "@" (ADIF 3.1.4's
# MY_POTA_REF "US-1234@US-FL" location suffix) is dropped first.
PARK_RE = re.compile(r"^[A-Z0-9]{1,4}-\d{4,6}$")

# Bands in the order a chart should list them (long wave first).
BAND_ORDER = [
    "2190M", "630M", "160M", "80M", "60M", "40M", "30M", "20M", "17M",
    "15M", "12M", "10M", "6M", "4M", "2M", "1.25M", "70CM", "33CM", "23CM",
]

# POTA needs 10 QSOs in one UTC day for the activation to count.
POTA_VALID_QSOS = 10

PHOTO_MAX_EDGE = 2400
THUMB_MAX_EDGE = 720
PHOTO_TYPES = {"jpg", "jpeg", "png", "webp", "heic", "heif", "gif"}

_ID_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,80}$")
_PHOTO_RE = re.compile(r"^[a-z0-9-]+\.jpg$")

_lock = threading.RLock()

try:  # iPhone photos, when the browser doesn't convert them to JPEG.
    from pillow_heif import register_heif_opener

    register_heif_opener()
except Exception:  # pragma: no cover - optional
    pass


# ---------------------------------------------------------------------
# Storage
# ---------------------------------------------------------------------

def data_dir() -> Path:
    override = os.environ.get("FIELD_REPORTS_DIR")
    path = Path(override) if override else Path(db.DB_PATH).parent / "field_reports"
    path.mkdir(parents=True, exist_ok=True)
    return path


def _index_path() -> Path:
    return data_dir() / "index.json"


def _empty() -> dict:
    return {"reports": {}, "parks": {}, "locations": {}, "gear": {"radio": [], "antenna": []}}


def _load() -> dict:
    p = _index_path()
    if not p.is_file():
        return _empty()
    try:
        data = json.loads(p.read_text("utf-8"))
    except (OSError, ValueError):
        logger.exception("field_reports index unreadable; starting empty")
        return _empty()
    base = _empty()
    if isinstance(data, dict):
        base.update(data)
    return base


def _save(data: dict) -> None:
    p = _index_path()
    tmp = p.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, separators=(",", ":"), ensure_ascii=False), "utf-8")
    os.replace(tmp, p)


def valid_id(report_id: str) -> bool:
    return bool(report_id and _ID_RE.match(report_id))


def report_dir(report_id: str) -> Path:
    if not valid_id(report_id):
        raise ValueError("bad report id")
    return data_dir() / report_id


# ---------------------------------------------------------------------
# Geography helpers
# ---------------------------------------------------------------------

def grid_to_latlon(grid: str) -> tuple[float, float] | None:
    """Centre of a Maidenhead locator (2, 4, 6 or 8 characters)."""
    g = (grid or "").strip()
    if len(g) < 2 or len(g) % 2 or g[:4].upper() == "AA00":
        return None
    g = g[:8]
    try:
        a, b = g[0].upper(), g[1].upper()
        if not ("A" <= a <= "R" and "A" <= b <= "R"):
            return None
        lon = (ord(a) - 65) * 20 - 180
        lat = (ord(b) - 65) * 10 - 90
        lon_size, lat_size = 20.0, 10.0
        if len(g) >= 4:
            if not (g[2].isdigit() and g[3].isdigit()):
                return None
            lon += int(g[2]) * 2
            lat += int(g[3]) * 1
            lon_size, lat_size = 2.0, 1.0
        if len(g) >= 6:
            c, d = g[4].lower(), g[5].lower()
            if not ("a" <= c <= "x" and "a" <= d <= "x"):
                return None
            lon += (ord(c) - 97) * (2 / 24)
            lat += (ord(d) - 97) * (1 / 24)
            lon_size, lat_size = 2 / 24, 1 / 24
        if len(g) >= 8:
            if not (g[6].isdigit() and g[7].isdigit()):
                return None
            lon += int(g[6]) * (2 / 240)
            lat += int(g[7]) * (1 / 240)
            lon_size, lat_size = 2 / 240, 1 / 240
        return round(lat + lat_size / 2, 5), round(lon + lon_size / 2, 5)
    except (IndexError, ValueError):
        return None


_ADIF_LOC_RE = re.compile(r"^([NSEW])\s*(\d{1,3})\s+(\d{1,2}(?:\.\d+)?)$", re.IGNORECASE)


def adif_coord(value: str) -> float | None:
    """ADIF LAT/LON ("N028 30.123") -> decimal degrees. Plain decimals
    (which some loggers write anyway) are accepted too."""
    v = (value or "").strip()
    if not v:
        return None
    m = _ADIF_LOC_RE.match(v)
    if m:
        deg = int(m.group(2)) + float(m.group(3)) / 60
        return round(-deg if m.group(1).upper() in "SW" else deg, 5)
    try:
        return round(float(v), 5)
    except ValueError:
        return None


def bogus_point(lat, lon) -> bool:
    """Positions that mean "unknown": the AA00 grid corner (-90, -180),
    which QRZ and some loggers hand back for an empty locator, the poles
    in general, and 0,0 ("Null Island")."""
    if lat is None or lon is None:
        return False
    try:
        lat, lon = float(lat), float(lon)
    except (TypeError, ValueError):
        return True
    return abs(lat) > 89.0 or abs(lon) > 180.5 or (abs(lat) < 0.02 and abs(lon) < 0.02)


def distance_km(lat1, lon1, lat2, lon2) -> float:
    r = 6371.0088
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp = p2 - p1
    dl = math.radians(lon2 - lon1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * r * math.asin(min(1.0, math.sqrt(a)))


def _entity_point(entity: str) -> tuple[float, float] | None:
    try:
        import qso_map

        key = qso_map.entity_by_name(entity) if entity else None
        if key:
            e = qso_map.entities().get(key) or {}
            if e.get("lat") is not None and e.get("lon") is not None:
                return float(e["lat"]), float(e["lon"])
    except Exception:
        logger.exception("entity point lookup failed for %r", entity)
    return None


def base_call(call: str) -> str:
    """W1ABC/P -> W1ABC, VE3/W1ABC -> W1ABC: the part that is a callsign."""
    parts = [p for p in (call or "").upper().split("/") if p]
    if len(parts) <= 1:
        return (call or "").upper()
    with_digit = [p for p in parts if any(ch.isdigit() for ch in p) and any(ch.isalpha() for ch in p)]
    return max(with_digit or parts, key=len)


# ---------------------------------------------------------------------
# Parks
# ---------------------------------------------------------------------

def normalize_ref(raw: str) -> str | None:
    ref = (raw or "").strip().upper().split("@", 1)[0].strip()
    return ref if PARK_RE.match(ref) else None


def split_refs(raw: str) -> list[str]:
    out: list[str] = []
    for piece in re.split(r"[,\s;]+", raw or ""):
        ref = normalize_ref(piece)
        if ref and ref not in out:
            out.append(ref)
    return out


def fetch_park(ref: str) -> dict | None:
    """Name and position of a park from the POTA API. None when the API
    is unreachable or doesn't know the reference."""
    try:
        resp = requests.get(POTA_PARK_URL.format(ref=ref), timeout=8, headers={"User-Agent": USER_AGENT})
        if resp.status_code != 200:
            return None
        j = resp.json()
    except Exception:
        logger.warning("POTA park lookup failed for %s", ref, exc_info=True)
        return None
    if not isinstance(j, dict) or not j.get("name"):
        return None

    def num(key):
        try:
            return round(float(j[key]), 5)
        except (KeyError, TypeError, ValueError):
            return None

    return {
        "ref": ref,
        "name": str(j.get("name") or "").strip(),
        "type": str(j.get("parktypeDesc") or "").strip(),
        "location": str(j.get("locationDesc") or "").strip(),
        "grid": str(j.get("grid6") or j.get("grid4") or "").strip(),
        "lat": num("latitude"),
        "lon": num("longitude"),
        "fetched_at": time.time(),
    }


def park_info(data: dict, ref: str, refresh: bool = False) -> dict:
    """Cached park details; looked up once and kept."""
    cache = data.setdefault("parks", {})
    if not refresh and cache.get(ref, {}).get("name"):
        return cache[ref]
    found = fetch_park(ref)
    if found:
        cache[ref] = found
        return found
    return cache.get(ref) or {"ref": ref, "name": "", "type": "", "location": "", "grid": "", "lat": None, "lon": None}


# ---------------------------------------------------------------------
# ADIF -> report rows
# ---------------------------------------------------------------------

def _mode(f: dict) -> str:
    mode = (f.get("mode") or "").upper()
    sub = (f.get("submode") or "").upper()
    if mode in ("MFSK", "PSK", "DIGITALVOICE") and sub:
        return sub
    return mode


def _band(f: dict) -> str:
    band = (f.get("band") or "").upper()
    if band:
        return band
    try:
        mhz = float(f.get("freq") or 0)
    except ValueError:
        return ""
    edges = [
        (1.8, 2.0, "160M"), (3.5, 4.0, "80M"), (5.3, 5.41, "60M"), (7.0, 7.3, "40M"),
        (10.1, 10.15, "30M"), (14.0, 14.35, "20M"), (18.068, 18.168, "17M"),
        (21.0, 21.45, "15M"), (24.89, 24.99, "12M"), (28.0, 29.7, "10M"),
        (50.0, 54.0, "6M"), (144.0, 148.0, "2M"), (222.0, 225.0, "1.25M"), (420.0, 450.0, "70CM"),
    ]
    for lo, hi, name in edges:
        if lo <= mhz <= hi:
            return name
    return ""


def rows_from_adif(qsos) -> list[dict]:
    rows = []
    for q in qsos:
        f = q.fields
        call = (f.get("call") or "").strip().upper()
        if not call:
            continue
        country = (f.get("country") or "").strip()
        entity = country or (dxcc.entity_for_callsign(call) or "")
        p2p = ""
        sig = (f.get("sig") or "").strip().upper()
        for raw in ((f.get("pota_ref") or ""), (f.get("sig_info") or "") if sig in ("", "POTA") else ""):
            refs = split_refs(raw)
            if refs:
                p2p = ",".join(refs)
                break
        lat, lon = adif_coord(f.get("lat", "")), adif_coord(f.get("lon", ""))
        loc = "latlon" if lat is not None and lon is not None and not bogus_point(lat, lon) else ""
        grid = (f.get("gridsquare") or "").strip()
        if not loc and grid:
            pt = grid_to_latlon(grid)
            if pt:
                lat, lon = pt
                loc = "grid"
        rows.append({
            "call": call,
            "date": (f.get("qso_date") or "").strip(),
            "time": (f.get("time_on") or "").strip(),
            "band": _band(f),
            "mode": _mode(f),
            "freq": (f.get("freq") or "").strip(),
            "rst_s": (f.get("rst_sent") or "").strip(),
            "rst_r": (f.get("rst_rcvd") or "").strip(),
            "grid": grid,
            "state": (f.get("state") or "").strip().upper(),
            "country": entity,
            "p2p": p2p,
            "lat": lat if loc else None,
            "lon": lon if loc else None,
            "loc": loc,
        })
    rows.sort(key=lambda r: (r["date"], r["time"].ljust(6, "0")))
    return rows


def _my_station(qsos) -> dict:
    """Operator call, position and park refs from the MY_* fields."""
    me = {"call": "", "grid": "", "lat": None, "lon": None, "refs": [], "radio": "", "antenna": ""}
    for q in qsos:
        f = q.fields
        if not me["call"]:
            me["call"] = (f.get("station_callsign") or f.get("operator") or "").strip().upper()
        if not me["grid"] and f.get("my_gridsquare"):
            me["grid"] = f["my_gridsquare"].strip()
        if me["lat"] is None:
            lat, lon = adif_coord(f.get("my_lat", "")), adif_coord(f.get("my_lon", ""))
            if lat is not None and lon is not None:
                me["lat"], me["lon"] = lat, lon
        if not me["radio"] and f.get("my_rig"):
            me["radio"] = f["my_rig"].strip()[:80]
        if not me["antenna"] and f.get("my_antenna"):
            me["antenna"] = f["my_antenna"].strip()[:80]
        my_sig = (f.get("my_sig") or "").strip().upper()
        for raw in (f.get("my_pota_ref") or "", (f.get("my_sig_info") or "") if my_sig in ("", "POTA") else ""):
            for ref in split_refs(raw):
                if ref not in me["refs"]:
                    me["refs"].append(ref)
    return me


# ---------------------------------------------------------------------
# Locating contacts
# ---------------------------------------------------------------------

# Rough middle of each US state (and DC), for a contact whose log entry
# names the state but has no usable grid and isn't on QRZ. Drawn hollow.
US_STATE_CENTERS = {
    "AL": (32.8, -86.8), "AK": (64.0, -152.0), "AZ": (34.3, -111.7), "AR": (34.9, -92.4),
    "CA": (37.2, -119.5), "CO": (39.0, -105.5), "CT": (41.6, -72.7), "DE": (39.0, -75.5),
    "DC": (38.9, -77.0), "FL": (28.6, -82.4), "GA": (32.7, -83.4), "HI": (20.8, -156.3),
    "ID": (44.4, -114.6), "IL": (40.0, -89.2), "IN": (39.9, -86.3), "IA": (42.1, -93.5),
    "KS": (38.5, -98.4), "KY": (37.5, -85.3), "LA": (31.0, -92.0), "ME": (45.4, -69.2),
    "MD": (39.0, -76.8), "MA": (42.3, -71.8), "MI": (44.3, -85.4), "MN": (46.3, -94.3),
    "MS": (32.7, -89.7), "MO": (38.4, -92.5), "MT": (47.0, -109.6), "NE": (41.5, -99.8),
    "NV": (39.3, -116.6), "NH": (43.7, -71.6), "NJ": (40.2, -74.7), "NM": (34.4, -106.1),
    "NY": (42.9, -75.5), "NC": (35.5, -79.4), "ND": (47.5, -100.5), "OH": (40.3, -82.8),
    "OK": (35.6, -97.5), "OR": (43.9, -120.6), "PA": (40.9, -77.8), "RI": (41.7, -71.5),
    "SC": (33.9, -80.9), "SD": (44.4, -100.2), "TN": (35.9, -86.4), "TX": (31.5, -99.3),
    "UT": (39.3, -111.7), "VT": (44.1, -72.7), "VA": (37.5, -78.9), "WA": (47.4, -120.5),
    "WV": (38.6, -80.6), "WI": (44.6, -89.9), "WY": (43.0, -107.6),
}

def _photomap_locations() -> dict:
    """The QSL Photo Map's QRZ cache, read once (it lives in S3)."""
    try:
        import photomap_store

        return photomap_store._load().get("callsign_locations", {}) or {}
    except Exception:
        logger.warning("couldn't read the photo map's location cache", exc_info=True)
        return {}


def _apply_location(row: dict, loc: dict, source: str) -> bool:
    lat, lon = loc.get("lat"), loc.get("lon")
    if (lat is None or lon is None) and loc.get("grid"):
        pt = grid_to_latlon(loc["grid"])
        if pt:
            lat, lon = pt
    if (lat is None or lon is None or bogus_point(lat, lon)) and loc.get("grid"):
        pt = grid_to_latlon(loc["grid"])
        lat, lon = pt if pt else (None, None)
    if lat is None or lon is None or bogus_point(lat, lon):
        return False
    row["lat"], row["lon"], row["loc"] = round(float(lat), 5), round(float(lon), 5), source
    if not row.get("state") and loc.get("state") and len(str(loc["state"])) <= 3:
        row["state"] = str(loc["state"]).upper()
    if not row.get("grid") and loc.get("grid"):
        row["grid"] = loc["grid"]
    return True


def locate_rows(data: dict, rows: list[dict], qrz_key: str | None, budget_s: float = 20.0,
                lookup=None) -> dict:
    """Fill lat/lon on rows that have none (or only a DXCC guess).
    Returns counts. `lookup(session_key, call)` defaults to QRZ's."""
    if lookup is None:
        from qrz import lookup_location as lookup
    cache = data.setdefault("locations", {})
    for r in rows:  # older reports may hold an "unknown" position
        if bogus_point(r.get("lat"), r.get("lon")):
            r["lat"] = r["lon"] = None
            r["loc"] = ""
    needs = [r for r in rows if r.get("loc") in ("", None, "dxcc", "state")]
    counts = {"qrz": 0, "cache": 0, "dxcc": 0, "missing": 0, "qrz_skipped": 0}
    if not needs:
        return counts
    shared = None
    deadline = time.monotonic() + budget_s
    failures = 0
    for row in needs:
        call = base_call(row["call"])
        hit = cache.get(call)
        if hit is None:
            if shared is None:
                shared = _photomap_locations()
            if call in shared:
                hit = dict(shared[call])
                cache[call] = hit
        if hit and _apply_location(row, hit, "qrz"):
            counts["cache"] += 1
            continue
        if hit is None and qrz_key and time.monotonic() < deadline and failures < 5:
            try:
                q = lookup(qrz_key, call)
                hit = {"grid": q.grid, "lat": q.lat, "lon": q.lon, "state": q.state, "country": q.country,
                       "looked_up_at": time.time()}
                cache[call] = hit
                failures = 0
                if _apply_location(row, hit, "qrz"):
                    counts["qrz"] += 1
                    continue
            except Exception as exc:  # QrzError, network
                failures += 1
                if "not found" in str(exc).lower():
                    cache[call] = {"lat": None, "lon": None, "grid": "", "missing": True, "looked_up_at": time.time()}
                logger.info("QRZ lookup for %s failed: %s", call, exc)
        elif hit is None:
            counts["qrz_skipped"] += 1
        if row.get("loc") in ("dxcc", "state"):
            counts["dxcc"] += 1
            continue
        st = US_STATE_CENTERS.get(row.get("state", "")) if _is_us(row) else None
        if st:
            row["lat"], row["lon"], row["loc"] = st[0], st[1], "state"
            counts["dxcc"] += 1
            continue
        pt = _entity_point(row.get("country", ""))
        if pt:
            row["lat"], row["lon"], row["loc"] = pt[0], pt[1], "dxcc"
            counts["dxcc"] += 1
            continue
        counts["missing"] += 1
    return counts


# ---------------------------------------------------------------------
# Stats (the infographic)
# ---------------------------------------------------------------------

def _dt(row: dict) -> datetime | None:
    d, t = row.get("date", ""), (row.get("time", "") or "").ljust(6, "0")[:6]
    try:
        return datetime.strptime(d + t, "%Y%m%d%H%M%S").replace(tzinfo=timezone.utc)
    except ValueError:
        return None


def _is_us(row: dict) -> bool:
    c = (row.get("country") or "").lower()
    return c in ("united states", "united states of america", "usa")


def _band_key(b: str) -> int:
    return BAND_ORDER.index(b) if b in BAND_ORDER else len(BAND_ORDER)


def _iso(dt: datetime | None) -> str:
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ") if dt else ""


def compute_stats(report: dict) -> dict:
    rows = report.get("qsos", [])
    me = report.get("station", {})
    my_lat, my_lon = me.get("lat"), me.get("lon")

    times = [t for t in (_dt(r) for r in rows) if t]
    first = min(times) if times else None
    last = max(times) if times else None
    minutes = int(round((last - first).total_seconds() / 60)) if first and last else 0

    bands: dict[str, int] = {}
    modes: dict[str, int] = {}
    states, entities, calls = set(), set(), set()
    p2p = 0
    for r in rows:
        calls.add(base_call(r["call"]))
        if r.get("band"):
            bands[r["band"]] = bands.get(r["band"], 0) + 1
        if r.get("mode"):
            modes[r["mode"]] = modes.get(r["mode"], 0) + 1
        if r.get("country"):
            entities.add(r["country"])
        if _is_us(r) and r.get("state") and len(r["state"]) == 2:
            states.add(r["state"])
        if r.get("p2p"):
            p2p += 1

    # Distances from the operating position.
    far = None
    dists = []
    if my_lat is not None and my_lon is not None:
        for r in rows:
            if r.get("lat") is None or r.get("loc") in ("dxcc", "state") and r.get("country") == me.get("country"):
                continue
            km = distance_km(my_lat, my_lon, r["lat"], r["lon"])
            r_km = round(km)
            dists.append(r_km)
            if r.get("loc") in ("dxcc", "state"):
                continue
            if far is None or km > far[0]:
                far = (km, r)

    # Rate: best rolling 60 minutes, and a timeline.
    peak_hour = 0
    if times:
        ts = sorted(times)
        j = 0
        for i, t in enumerate(ts):
            while ts[j] < t - timedelta(minutes=60):
                j += 1
            peak_hour = max(peak_hour, i - j + 1)
    bin_minutes = 10 if minutes <= 180 else 30 if minutes <= 600 else 60 if minutes <= 2880 else 240
    timeline = []
    if first:
        start = first.replace(minute=(first.minute // bin_minutes) * bin_minutes if bin_minutes < 60 else 0, second=0)
        if bin_minutes > 60:
            start = start.replace(hour=(start.hour // (bin_minutes // 60)) * (bin_minutes // 60))
        n_bins = int((last - start).total_seconds() // (bin_minutes * 60)) + 1
        counts = [0] * min(n_bins, 400)
        for t in times:
            k = int((t - start).total_seconds() // (bin_minutes * 60))
            if 0 <= k < len(counts):
                counts[k] += 1
        timeline = [{"t": _iso(start + timedelta(minutes=bin_minutes * k)), "n": n} for k, n in enumerate(counts)]

    # POTA counts per UTC day (a call on the same band and mode twice is one).
    days: dict[str, set] = {}
    for r in rows:
        if r.get("date"):
            days.setdefault(r["date"], set()).add((base_call(r["call"]), r.get("band"), r.get("mode")))
    utc_days = [
        {"date": f"{d[:4]}-{d[4:6]}-{d[6:8]}", "qsos": len(s), "valid": len(s) >= POTA_VALID_QSOS}
        for d, s in sorted(days.items())
    ]

    located = sum(1 for r in rows if r.get("lat") is not None)
    return {
        "qsos": len(rows),
        "unique_calls": len(calls),
        "bands": [{"band": b, "n": bands[b]} for b in sorted(bands, key=_band_key)],
        "modes": [{"mode": m, "n": n} for m, n in sorted(modes.items(), key=lambda kv: -kv[1])],
        "states": sorted(states),
        "entities": sorted(entities),
        "p2p": p2p,
        "first": _iso(first),
        "last": _iso(last),
        "minutes": minutes,
        "rate_per_hour": round(len(rows) / (minutes / 60), 1) if minutes >= 10 else None,
        "peak_hour": peak_hour,
        "timeline": timeline,
        "bin_minutes": bin_minutes,
        "utc_days": utc_days,
        "valid": any(d["valid"] for d in utc_days),
        "farthest": (
            {"call": far[1]["call"], "km": round(far[0]), "mi": round(far[0] * 0.621371),
             "country": far[1].get("country", ""), "state": far[1].get("state", "")}
            if far else None
        ),
        "avg_km": round(sum(dists) / len(dists)) if dists else None,
        "total_km": sum(dists) if dists else None,
        "located": located,
    }


# ---------------------------------------------------------------------
# Gear (the Radio / Antenna dropdowns)
# ---------------------------------------------------------------------

GEAR_KINDS = ("radio", "antenna")


def _gear(data: dict) -> dict:
    g = data.setdefault("gear", {})
    for k in GEAR_KINDS:
        g.setdefault(k, [])
    return g


def _remember_gear(data: dict, kind: str, name: str) -> str:
    """Add `name` to the dropdown list (case-insensitive match keeps the
    existing spelling). Returns the stored spelling, or "" for blank."""
    name = " ".join((name or "").split())[:80]
    if not name or kind not in GEAR_KINDS:
        return ""
    items = _gear(data)[kind]
    for existing in items:
        if existing.lower() == name.lower():
            return existing
    items.append(name)
    items.sort(key=str.lower)
    return name


def gear_lists() -> dict:
    data = _load()
    g = _gear(data)
    return {k: list(g[k]) for k in GEAR_KINDS}


def remove_gear(kind: str, name: str) -> bool:
    """Take a name off the dropdown. Reports that used it keep it."""
    with _lock:
        data = _load()
        items = _gear(data).get(kind, [])
        if name in items:
            items.remove(name)
            _save(data)
            return True
        return False


# ---------------------------------------------------------------------
# Reports
# ---------------------------------------------------------------------

def _station_from(data: dict, me: dict, parks: list[dict]) -> dict:
    station = {"call": me.get("call", ""), "grid": me.get("grid", ""), "lat": me.get("lat"), "lon": me.get("lon"),
               "source": "my_latlon" if me.get("lat") is not None else ""}
    if station["lat"] is None:
        for p in parks:
            if p.get("lat") is not None and p.get("lon") is not None:
                station.update(lat=p["lat"], lon=p["lon"], source="park")
                break
    if station["lat"] is None and station["grid"]:
        pt = grid_to_latlon(station["grid"])
        if pt:
            station.update(lat=pt[0], lon=pt[1], source="my_grid")
    station["country"] = dxcc.entity_for_callsign(station["call"]) if station["call"] else ""
    return station


def _new_id(data: dict, date: str, refs: list[str]) -> str:
    stem = f"{date[:4]}-{date[4:6]}-{date[6:8]}" if len(date) == 8 else time.strftime("%Y-%m-%d")
    stem += "-" + (refs[0].lower() if refs else "field")
    rid, n = stem, 2
    while rid in data["reports"] or (data_dir() / rid).exists():
        rid = f"{stem}-{n}"
        n += 1
    return rid


def _default_title(parks: list[dict]) -> str:
    if not parks:
        return "Field activation"
    names = [p["name"] for p in parks if p.get("name")]
    if len(parks) > 1:
        return " + ".join(p["ref"] for p in parks) + (" · " + names[0] if names else "")
    return names[0] if names else parks[0]["ref"]


def create_from_adif(text: str, filename: str = "", extra_refs: str = "", qrz_key: str | None = None,
                     lookup=None, budget_s: float = 20.0) -> tuple[str, dict]:
    """Make a draft report from a log. Returns (id, locate counts)."""
    from adif import parse_adif

    qsos = parse_adif(text)
    rows = rows_from_adif(qsos)
    if not rows:
        raise ValueError("no QSOs found in that file")
    me = _my_station(qsos)
    refs = me["refs"] + [r for r in split_refs(extra_refs) if r not in me["refs"]]
    with _lock:
        data = _load()
        parks = [park_info(data, ref) for ref in refs]
        rid = _new_id(data, rows[0]["date"], refs)
        counts = locate_rows(data, rows, qrz_key, budget_s=budget_s, lookup=lookup)
        d = report_dir(rid)
        d.mkdir(parents=True, exist_ok=True)
        (d / "log.adi").write_text(text, "utf-8")
        now = time.time()
        data["reports"][rid] = {
            "id": rid,
            "title": _default_title(parks),
            "parks": [p["ref"] for p in parks],
            "notes": "",
            "published": False,
            "adif_name": os.path.basename(filename or "log.adi")[:120],
            "station": _station_from(data, me, parks),
            "radio": _remember_gear(data, "radio", me["radio"]),
            "antenna": _remember_gear(data, "antenna", me["antenna"]),
            "qsos": rows,
            "photos": [],
            "cover": "",
            "created_at": now,
            "updated_at": now,
        }
        _save(data)
    return rid, counts


def replace_adif(rid: str, text: str, filename: str = "", qrz_key: str | None = None, lookup=None,
                 budget_s: float = 20.0) -> dict:
    from adif import parse_adif

    qsos = parse_adif(text)
    rows = rows_from_adif(qsos)
    if not rows:
        raise ValueError("no QSOs found in that file")
    me = _my_station(qsos)
    with _lock:
        data = _load()
        rep = data["reports"].get(rid)
        if not rep:
            raise KeyError(rid)
        for ref in me["refs"]:
            if ref not in rep["parks"]:
                rep["parks"].append(ref)
        parks = [park_info(data, ref) for ref in rep["parks"]]
        counts = locate_rows(data, rows, qrz_key, budget_s=budget_s, lookup=lookup)
        (report_dir(rid) / "log.adi").write_text(text, "utf-8")
        if not rep.get("radio") and me["radio"]:
            rep["radio"] = _remember_gear(data, "radio", me["radio"])
        if not rep.get("antenna") and me["antenna"]:
            rep["antenna"] = _remember_gear(data, "antenna", me["antenna"])
        rep.update(qsos=rows, station=_station_from(data, me, parks), updated_at=time.time(),
                   adif_name=os.path.basename(filename or "log.adi")[:120])
        _save(data)
    return counts


def relocate(rid: str, qrz_key: str | None, lookup=None, budget_s: float = 20.0) -> dict:
    """Try again for contacts with no position or only a DXCC guess."""
    with _lock:
        data = _load()
        rep = data["reports"].get(rid)
        if not rep:
            raise KeyError(rid)
        # Forget cached "not found" misses so a retry really retries.
        for r in rep["qsos"]:
            c = base_call(r["call"])
            hit = data["locations"].get(c, {})
            if (r.get("loc") in ("", None, "dxcc", "state") or bogus_point(r.get("lat"), r.get("lon"))) and (
                    hit.get("lat") is None or bogus_point(hit.get("lat"), hit.get("lon"))):
                data["locations"].pop(c, None)
        counts = locate_rows(data, rep["qsos"], qrz_key, budget_s=budget_s, lookup=lookup)
        rep["updated_at"] = time.time()
        _save(data)
    return counts


def update_meta(rid: str, title: str, parks_raw: str, notes: str, published: bool,
                refresh_parks: bool = False, radio: str | None = None,
                antenna: str | None = None) -> list[str]:
    """Save the edit form. Returns refs whose park lookup came back empty."""
    with _lock:
        data = _load()
        rep = data["reports"].get(rid)
        if not rep:
            raise KeyError(rid)
        refs = split_refs(parks_raw)
        parks = [park_info(data, ref, refresh=refresh_parks) for ref in refs]
        rep["parks"] = refs
        rep["title"] = (title or "").strip()[:140] or _default_title(parks)
        rep["notes"] = (notes or "").strip()[:20000]
        rep["published"] = bool(published)
        if radio is not None:
            rep["radio"] = _remember_gear(data, "radio", radio)
        if antenna is not None:
            rep["antenna"] = _remember_gear(data, "antenna", antenna)
        if rep["station"].get("source") in ("park", "", None) or refresh_parks:
            me = {k: rep["station"].get(k) for k in ("call", "grid")}
            me.update(lat=rep["station"]["lat"] if rep["station"].get("source") == "my_latlon" else None,
                      lon=rep["station"]["lon"] if rep["station"].get("source") == "my_latlon" else None)
            rep["station"] = _station_from(data, me, parks)
        rep["updated_at"] = time.time()
        _save(data)
        return [p["ref"] for p in parks if not p.get("name")]


def set_park_name(ref: str, name: str) -> None:
    """Hand-entered park name, for when the POTA API doesn't answer."""
    ref = normalize_ref(ref)
    if not ref:
        return
    with _lock:
        data = _load()
        p = data["parks"].setdefault(ref, {"ref": ref, "type": "", "location": "", "grid": "", "lat": None, "lon": None})
        p["name"] = (name or "").strip()[:140]
        _save(data)


def delete_report(rid: str) -> bool:
    with _lock:
        data = _load()
        if data["reports"].pop(rid, None) is None:
            return False
        _save(data)
        shutil.rmtree(report_dir(rid), ignore_errors=True)
        return True


def _clean_rows(rows: list[dict]) -> list[dict]:
    """Rows as stored, minus "unknown" positions saved before those were
    caught (they show as not on the map until Fill missing locations)."""
    out = []
    for r in rows:
        if bogus_point(r.get("lat"), r.get("lon")):
            r = dict(r, lat=None, lon=None, loc="")
        out.append(r)
    return out


def get_report(rid: str) -> dict | None:
    if not valid_id(rid):
        return None
    data = _load()
    rep = data["reports"].get(rid)
    if not rep:
        return None
    rep = dict(rep)
    rep["qsos"] = _clean_rows(rep.get("qsos", []))
    rep["park_info"] = [data["parks"].get(ref) or {"ref": ref, "name": ""} for ref in rep["parks"]]
    rep["stats"] = compute_stats(rep)
    return rep


def list_reports(published_only: bool = False) -> list[dict]:
    data = _load()
    out = []
    for rep in data["reports"].values():
        if published_only and not rep.get("published"):
            continue
        r = dict(rep)
        r["qsos"] = _clean_rows(rep.get("qsos", []))
        r["park_info"] = [data["parks"].get(ref) or {"ref": ref, "name": ""} for ref in rep["parks"]]
        r["stats"] = compute_stats(r)
        out.append(r)
    out.sort(key=lambda r: (r["stats"]["first"] or "", r["created_at"]), reverse=True)
    return out


# ---------------------------------------------------------------------
# Photos
# ---------------------------------------------------------------------

def photo_ext_ok(filename: str) -> bool:
    return "." in (filename or "") and filename.rsplit(".", 1)[1].lower() in PHOTO_TYPES


def add_photo(rid: str, stream) -> dict:
    """Resize, fix rotation, strip EXIF (GPS included), save as JPEG."""
    from PIL import Image, ImageOps, UnidentifiedImageError

    with _lock:
        data = _load()
        rep = data["reports"].get(rid)
        if not rep:
            raise KeyError(rid)
    try:
        img = Image.open(stream)
        img.load()
    except (UnidentifiedImageError, OSError, ValueError, Image.DecompressionBombError) as exc:
        raise ValueError("that file isn't a photo this page can read") from exc
    img = ImageOps.exif_transpose(img)
    if img.mode not in ("RGB", "L"):
        bg = Image.new("RGB", img.size, (16, 29, 46))
        rgba = img.convert("RGBA")
        bg.paste(rgba, mask=rgba.split()[3])
        img = bg
    img = img.convert("RGB")
    stem = f"{time.strftime('%Y%m%d%H%M%S')}-{secrets.token_hex(3)}"
    d = report_dir(rid)
    d.mkdir(parents=True, exist_ok=True)
    big = img.copy()
    big.thumbnail((PHOTO_MAX_EDGE, PHOTO_MAX_EDGE), Image.LANCZOS)
    big.save(d / f"{stem}.jpg", "JPEG", quality=85, optimize=True, progressive=True)
    thumb = img.copy()
    thumb.thumbnail((THUMB_MAX_EDGE, THUMB_MAX_EDGE), Image.LANCZOS)
    thumb.save(d / f"{stem}-t.jpg", "JPEG", quality=80, optimize=True, progressive=True)
    entry = {"file": f"{stem}.jpg", "thumb": f"{stem}-t.jpg", "w": big.width, "h": big.height, "caption": ""}
    with _lock:
        data = _load()
        rep = data["reports"].get(rid)
        if not rep:
            (d / entry["file"]).unlink(missing_ok=True)
            (d / entry["thumb"]).unlink(missing_ok=True)
            raise KeyError(rid)
        rep["photos"].append(entry)
        if not rep.get("cover"):
            rep["cover"] = entry["file"]
        rep["updated_at"] = time.time()
        _save(data)
    return entry


def _find_photo(rep: dict, name: str) -> int:
    for i, p in enumerate(rep["photos"]):
        if p["file"] == name:
            return i
    raise KeyError(name)


def edit_photo(rid: str, name: str, action: str, caption: str = "") -> None:
    with _lock:
        data = _load()
        rep = data["reports"].get(rid)
        if not rep:
            raise KeyError(rid)
        i = _find_photo(rep, name)
        photos = rep["photos"]
        if action == "caption":
            photos[i]["caption"] = (caption or "").strip()[:300]
        elif action == "cover":
            rep["cover"] = name
        elif action == "left" and i > 0:
            photos[i - 1], photos[i] = photos[i], photos[i - 1]
        elif action == "right" and i < len(photos) - 1:
            photos[i + 1], photos[i] = photos[i], photos[i + 1]
        elif action == "delete":
            p = photos.pop(i)
            for key in ("file", "thumb"):
                (report_dir(rid) / p[key]).unlink(missing_ok=True)
            if rep.get("cover") == name:
                rep["cover"] = photos[0]["file"] if photos else ""
        rep["updated_at"] = time.time()
        _save(data)


def photo_path(rid: str, name: str) -> Path | None:
    """A stored photo, only if it belongs to a published report (or
    `include_drafts` is handled by the caller)."""
    if not valid_id(rid) or not _PHOTO_RE.match(name or ""):
        return None
    p = report_dir(rid) / name
    return p if p.is_file() else None


def is_published(rid: str) -> bool:
    rep = _load()["reports"].get(rid) if valid_id(rid) else None
    return bool(rep and rep.get("published"))


# ---------------------------------------------------------------------
# Public JSON (published reports only)
# ---------------------------------------------------------------------

def _park_public(p: dict) -> dict:
    return {k: p.get(k) for k in ("ref", "name", "type", "location", "grid", "lat", "lon")}


def _photo_url(rid: str, name: str, version) -> str:
    return f"/field/photos/{rid}/{name}?v={int(version)}"


def public_summary(rep: dict) -> dict:
    s = rep["stats"]
    cover = next((p for p in rep["photos"] if p["file"] == rep.get("cover")), None)
    return {
        "id": rep["id"],
        "title": rep["title"],
        "parks": [_park_public(p) for p in rep["park_info"]],
        "first": s["first"],
        "last": s["last"],
        "qsos": s["qsos"],
        "unique_calls": s["unique_calls"],
        "states": len(s["states"]),
        "entities": len(s["entities"]),
        "p2p": s["p2p"],
        "valid": s["valid"],
        "bands": [b["band"] for b in s["bands"]],
        "modes": [m["mode"] for m in s["modes"]],
        "photos": len(rep["photos"]),
        "radio": rep.get("radio", ""),
        "antenna": rep.get("antenna", ""),
        "cover": _photo_url(rep["id"], cover["thumb"], rep["updated_at"]) if cover else None,
        "lat": rep["station"].get("lat"),
        "lon": rep["station"].get("lon"),
    }


def public_index() -> dict:
    reps = list_reports(published_only=True)
    parks = set()
    states = set()
    entities = set()
    for r in reps:
        parks.update(r["parks"])
        states.update(r["stats"]["states"])
        entities.update(r["stats"]["entities"])
    return {
        "totals": {
            "activations": len(reps),
            "parks": len(parks),
            "qsos": sum(r["stats"]["qsos"] for r in reps),
            "states": len(states),
            "entities": len(entities),
            "photos": sum(len(r["photos"]) for r in reps),
        },
        "reports": [public_summary(r) for r in reps],
    }


def public_report(rid: str, include_drafts: bool = False) -> dict | None:
    rep = get_report(rid)
    if not rep or (not rep.get("published") and not include_drafts):
        return None
    st = rep["station"]
    qsos = []
    for r in rep["qsos"]:
        dt = _dt(r)
        km = None
        if r.get("lat") is not None and st.get("lat") is not None:
            km = round(distance_km(st["lat"], st["lon"], r["lat"], r["lon"]))
        qsos.append({
            "call": r["call"],
            "utc": _iso(dt),
            "band": r.get("band", ""),
            "mode": r.get("mode", ""),
            "state": r.get("state", "") if _is_us(r) else "",
            "country": r.get("country", ""),
            "p2p": r.get("p2p", ""),
            "lat": r.get("lat"),
            "lon": r.get("lon"),
            "approx": r.get("loc") in ("dxcc", "state"),
            "km": km,
        })
    out = public_summary(rep)
    out.update(
        notes=rep.get("notes", ""),
        station={"call": st.get("call", ""), "grid": st.get("grid", ""), "lat": st.get("lat"), "lon": st.get("lon")},
        stats=rep["stats"],
        qso_list=qsos,
        photo_list=[
            {"src": _photo_url(rid, p["file"], rep["updated_at"]), "thumb": _photo_url(rid, p["thumb"], rep["updated_at"]),
             "w": p["w"], "h": p["h"], "caption": p.get("caption", "")}
            for p in rep["photos"]
        ],
        published=bool(rep.get("published")),
    )
    return out
