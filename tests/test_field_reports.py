"""Field Reports: ADIF -> report, gear dropdowns, photos, public JSON."""
import io
import json

import pytest
from PIL import Image

import field_reports as fr
import qrz
from tests.conftest import sign_in_admin, sign_in_qrz


def rec(call, date, time, band="20M", mode="SSB", grid="", state="", country="", extra=""):
    parts = [f"<CALL:{len(call)}>{call}", f"<QSO_DATE:8>{date}", f"<TIME_ON:{len(time)}>{time}",
             f"<BAND:{len(band)}>{band}", f"<MODE:{len(mode)}>{mode}",
             "<MY_SIG:4>POTA", "<MY_SIG_INFO:7>US-1234", "<STATION_CALLSIGN:6>KN0BLE",
             "<MY_RIG:11>Yaesu FT-891"]
    if grid:
        parts.append(f"<GRIDSQUARE:{len(grid)}>{grid}")
    if state:
        parts.append(f"<STATE:{len(state)}>{state}")
    if country:
        parts.append(f"<COUNTRY:{len(country)}>{country}")
    return " ".join(parts) + extra + " <EOR>\n"


def sample_log():
    head = "POTA log <ADIF_VER:5>3.1.4 <EOH>\n"
    body = ""
    # 11 contacts on Dec 10 UTC, 3 after midnight UTC on Dec 11.
    for i in range(11):
        body += rec(f"W{i}ABC", "20261210", f"23{i * 5:02d}" if i < 12 else "2359",
                    grid="FN31" if i % 2 else "EM73", state="CT" if i % 2 else "GA", country="United States")
    body += rec("K4XYZ", "20261211", "0005", band="40M", mode="CW", state="FL", country="United States",
                extra=" <SIG:4>POTA <SIG_INFO:7>US-5678")
    body += rec("DL1AA", "20261211", "0010", band="40M", mode="FT8", grid="JO62QM", country="Fed. Rep. of Germany")
    body += rec("N0GRID", "20261211", "0015", band="40M", mode="CW")
    return head + body


@pytest.fixture(autouse=True)
def isolated(tmp_path, monkeypatch):
    monkeypatch.setenv("FIELD_REPORTS_DIR", str(tmp_path / "field"))
    monkeypatch.setattr(fr, "fetch_park", lambda ref: {
        "ref": ref, "name": "Wekiwa Springs State Park" if ref == "US-1234" else "Other Park",
        "type": "State Park", "location": "US-FL", "grid": "EL98fq", "lat": 28.71, "lon": -81.46, "fetched_at": 0})
    monkeypatch.setattr(fr, "_photomap_locations", lambda: {})

    class Loc:
        grid, lat, lon, state, country = "EM89", 39.5, -84.5, "OH", "United States"

    calls = []

    def fake_lookup(key, call):
        calls.append(call)
        if call == "N0GRID":
            return Loc()
        raise qrz.QrzError(f"Not found: {call}")

    monkeypatch.setattr(qrz, "lookup_location", fake_lookup)
    return calls


def jpeg_bytes(w=3000, h=2000, color=(200, 50, 50)):
    buf = io.BytesIO()
    Image.new("RGB", (w, h), color).save(buf, "JPEG")
    return buf.getvalue()


def upload_log(client, text=None, **extra):
    data = {"csrf_token": "tok", "adif": (io.BytesIO((text or sample_log()).encode()), "pota.adi"), **extra}
    return client.post("/admin/field/new", data=data, content_type="multipart/form-data")


# ---- pure helpers --------------------------------------------------------

def test_grid_and_coords():
    assert fr.grid_to_latlon("FN31") == (41.5, -73.0)
    lat, lon = fr.grid_to_latlon("EL98gp")
    assert 28.6 < lat < 28.7 and -81.5 < lon < -81.4
    assert fr.grid_to_latlon("ZZ99") is None
    assert fr.adif_coord("N028 30.000") == 28.5
    assert fr.adif_coord("W081 15.000") == -81.25
    assert fr.split_refs("us-1234, US-5678@US-FL K-1") == ["US-1234", "US-5678"]
    assert fr.base_call("VE3/W1ABC/P") == "W1ABC"


def test_report_from_log_and_stats():
    rid, counts = fr.create_from_adif(sample_log(), "pota.adi", qrz_key="k")
    assert rid == "2026-12-10-us-1234"
    rep = fr.get_report(rid)
    assert rep["parks"] == ["US-1234"]
    assert rep["title"] == "Wekiwa Springs State Park"
    assert rep["radio"] == "Yaesu FT-891"
    assert rep["published"] is False
    s = rep["stats"]
    assert s["qsos"] == 14
    assert s["p2p"] == 1
    assert s["states"] == ["CT", "FL", "GA", "OH"]
    assert [b["band"] for b in s["bands"]] == ["40M", "20M"]
    assert s["utc_days"] == [{"date": "2026-12-10", "qsos": 11, "valid": True},
                             {"date": "2026-12-11", "qsos": 3, "valid": False}]
    assert s["valid"] is True
    assert s["farthest"]["call"] == "DL1AA"
    # N0GRID came from QRZ; K4XYZ isn't on QRZ, so it goes to the middle of FL.
    by_call = {q["call"]: q for q in rep["qsos"]}
    assert by_call["N0GRID"]["loc"] == "qrz" and by_call["N0GRID"]["state"] == "OH"
    assert by_call["K4XYZ"]["loc"] == "state"  # FL in the log, not on QRZ
    assert counts["qrz"] == 1
    assert rep["station"]["source"] == "park"


def test_gear_dropdown_lists():
    rid, _ = fr.create_from_adif(sample_log(), qrz_key=None)
    assert fr.gear_lists() == {"radio": ["Yaesu FT-891"], "antenna": []}
    fr.update_meta(rid, "T", "US-1234", "", False, radio="yaesu ft-891", antenna="EFHW 49:1")
    rep = fr.get_report(rid)
    assert rep["radio"] == "Yaesu FT-891"  # matched the existing spelling
    assert fr.gear_lists()["antenna"] == ["EFHW 49:1"]
    assert fr.remove_gear("antenna", "EFHW 49:1")
    assert fr.gear_lists()["antenna"] == []
    assert fr.get_report(rid)["antenna"] == "EFHW 49:1"  # report keeps it


# ---- admin pages ---------------------------------------------------------

def test_admin_requires_login(client):
    assert client.get("/admin/field").status_code == 302
    assert "/admin/login" in client.get("/admin/field").headers["Location"]


def test_upload_with_new_gear_then_edit(client, isolated):
    sign_in_qrz(client, session_id="admin-session")
    sign_in_admin(client)
    resp = upload_log(client, radio="__new__", radio_new="Lab599 TX-500", antenna="__new__", antenna_new="AlexLoop")
    assert resp.status_code == 302
    rid = resp.headers["Location"].rsplit("/", 1)[1]
    rep = fr.get_report(rid)
    assert rep["radio"] == "Lab599 TX-500" and rep["antenna"] == "AlexLoop"
    assert "N0GRID" in isolated  # looked up with the admin's QRZ session

    html = client.get(f"/admin/field/{rid}").get_data(as_text=True)
    assert '<option value="Lab599 TX-500" selected>' in html
    assert '<option value="Yaesu FT-891">' in html
    assert "+ Add new radio" in html and "+ Add new antenna" in html

    resp = client.post(f"/admin/field/{rid}", data={
        "csrf_token": "tok", "title": "Evening at Wekiwa", "parks": "US-1234", "notes": "Windy.\n\nFun.",
        "published": "1", "radio": "Yaesu FT-891", "antenna": "AlexLoop"})
    assert resp.status_code == 302
    rep = fr.get_report(rid)
    assert rep["published"] and rep["title"] == "Evening at Wekiwa" and rep["radio"] == "Yaesu FT-891"


def test_bad_upload(client):
    sign_in_admin(client)
    resp = upload_log(client, text="not a log")
    assert resp.status_code == 302 and resp.headers["Location"].endswith("/admin/field")
    assert fr.list_reports() == []


def test_photos_upload_edit_and_privacy(client):
    sign_in_admin(client)
    rid, _ = fr.create_from_adif(sample_log())
    resp = client.post(f"/admin/field/{rid}/photos", headers={"Accept": "application/json"},
                       data={"csrf_token": "tok", "photos": (io.BytesIO(jpeg_bytes()), "IMG_1.JPG")},
                       content_type="multipart/form-data")
    assert resp.status_code == 200 and resp.get_json()["saved"] == 1
    client.post(f"/admin/field/{rid}/photos",
                data={"csrf_token": "tok", "photos": [(io.BytesIO(jpeg_bytes(800, 1200)), "b.png"),
                                                      (io.BytesIO(b"nope"), "c.jpg")]},
                content_type="multipart/form-data")
    rep = fr.get_report(rid)
    assert len(rep["photos"]) == 2
    first = rep["photos"][0]
    assert max(first["w"], first["h"]) == fr.PHOTO_MAX_EDGE
    assert rep["cover"] == first["file"]
    with Image.open(fr.report_dir(rid) / first["file"]) as im:
        assert not im.info.get("exif")

    second = rep["photos"][1]["file"]
    client.post(f"/admin/field/{rid}/photo", data={"csrf_token": "tok", "file": second, "action": "left"})
    client.post(f"/admin/field/{rid}/photo", data={"csrf_token": "tok", "file": second, "action": "caption",
                                                   "caption": "The antenna"})
    rep = fr.get_report(rid)
    assert rep["photos"][0]["file"] == second and rep["photos"][0]["caption"] == "The antenna"

    # Draft: public routes hide it from visitors.
    anon = client.application.test_client()
    assert anon.get(f"/field-reports/report/{rid}.json").status_code == 404
    assert anon.get(f"/field-reports/photos/{rid}/{second}").status_code == 404
    assert anon.get("/field-reports/index.json").get_json()["reports"] == []

    fr.update_meta(rid, "", "US-1234", "", True)
    assert anon.get(f"/field-reports/photos/{rid}/{second}").status_code == 200
    assert anon.get(f"/field-reports/photos/{rid}/..%2Findex.json").status_code == 404
    client.post(f"/admin/field/{rid}/photo", data={"csrf_token": "tok", "file": second, "action": "delete"})
    assert anon.get(f"/field-reports/photos/{rid}/{second}").status_code == 404
    assert fr.get_report(rid)["cover"] == rep["photos"][1]["file"]


def test_public_json(client):
    rid, _ = fr.create_from_adif(sample_log(), qrz_key="k")
    fr.update_meta(rid, "", "US-1234", "Notes", True, antenna="EFHW")
    fr.add_photo(rid, io.BytesIO(jpeg_bytes(400, 300)))
    anon = client.application.test_client()
    idx = anon.get("/field-reports/index.json").get_json()
    assert idx["totals"] == {"activations": 1, "parks": 1, "qsos": 14, "states": 4, "entities": 2, "photos": 1}
    card = idx["reports"][0]
    assert card["id"] == rid and card["valid"] and card["cover"].startswith(f"/field/photos/{rid}/")
    assert card["radio"] == "Yaesu FT-891" and card["antenna"] == "EFHW"
    full = anon.get(f"/field-reports/report/{rid}.json").get_json()
    assert len(full["qso_list"]) == 14 and full["notes"] == "Notes"
    assert full["station"]["lat"] == 28.71
    k4 = next(q for q in full["qso_list"] if q["call"] == "K4XYZ")
    assert k4["approx"] is True and k4["p2p"] == "US-5678"
    assert "set-cookie" not in {h.lower() for h in anon.get("/field-reports/index.json").headers.keys()}


def test_delete_needs_id(client):
    sign_in_admin(client)
    rid, _ = fr.create_from_adif(sample_log())
    client.post(f"/admin/field/{rid}/delete", data={"csrf_token": "tok", "confirm": "nope"})
    assert fr.get_report(rid)
    client.post(f"/admin/field/{rid}/delete", data={"csrf_token": "tok", "confirm": rid})
    assert fr.get_report(rid) is None
    assert not fr.report_dir(rid).exists()


def test_unknown_aa00_positions_are_not_antarctica(isolated, monkeypatch):
    """QRZ / loggers give AA00 (-90, -180) for 'no location'. Seen live:
    W6MJZ (TN) landed at -89.98, -179.96."""
    assert fr.grid_to_latlon("AA00aa") is None
    assert fr.bogus_point(-89.9773, -179.955) and fr.bogus_point(0, 0)
    assert not fr.bogus_point(28.4, -81.7)

    log = "<EOH>\n" + rec("W6MJZ", "20261011", "1354", grid="AA00aa", state="TN", country="United States of America")
    log += "".join(rec(f"W{i}ZZ", "20261011", f"14{i:02d}", grid="EM73") for i in range(3))

    class Unknown:
        grid, lat, lon, state, country = "AA00aa", -89.9773, -179.955, "TN", "United States"

    monkeypatch.setattr(qrz, "lookup_location", lambda key, call: Unknown())
    rid, _ = fr.create_from_adif(log, qrz_key="k")
    rep = fr.get_report(rid)
    w6 = next(q for q in rep["qsos"] if q["call"] == "W6MJZ")
    assert w6["loc"] == "state" and (w6["lat"], w6["lon"]) == fr.US_STATE_CENTERS["TN"]
    assert rep["stats"]["farthest"]["call"] != "W6MJZ"
    pub = fr.public_report(rid, include_drafts=True)
    assert next(q for q in pub["qso_list"] if q["call"] == "W6MJZ")["approx"] is True


def test_old_report_with_antarctica_point_is_cleaned(isolated):
    rid, _ = fr.create_from_adif(sample_log())
    with fr._lock:
        data = fr._load()
        row = data["reports"][rid]["qsos"][0]
        row.update(lat=-89.9773, lon=-179.955, loc="qrz")
        data["locations"][fr.base_call(row["call"])] = {"lat": -89.9773, "lon": -179.955, "grid": "AA00aa"}
        fr._save(data)
    rep = fr.get_report(rid)
    assert rep["qsos"][0]["lat"] is None and rep["qsos"][0]["loc"] == ""
    assert all(not fr.bogus_point(q["lat"], q["lon"]) for q in fr.public_report(rid, True)["qso_list"])
    fr.relocate(rid, "k")  # Fill missing locations: falls back to the state
    rep = fr.get_report(rid)
    assert rep["qsos"][0]["loc"] in ("state", "qrz") and rep["qsos"][0]["lat"] > 20


# ---- /field/latest and /field/latest.png --------------------------------

def test_latest_redirect_and_card(client):
    import field_card

    anon = client.application.test_client()
    resp = anon.get("/field-reports/latest")
    assert resp.status_code == 302 and resp.headers["Location"] == "/field/"
    assert anon.get("/field-reports/latest.png").status_code == 404

    older, _ = fr.create_from_adif(sample_log().replace("20261210", "20261001").replace("20261211", "20261002"))
    newer, _ = fr.create_from_adif(sample_log())
    fr.update_meta(older, "", "US-1234", "", True)
    resp = anon.get("/field-reports/latest")
    assert resp.status_code == 302 and resp.headers["Location"] == f"/field/{older}"
    assert resp.headers["Cache-Control"] == "no-store"
    assert resp.headers["Cloudflare-CDN-Cache-Control"] == "no-store"
    assert "set-cookie" not in {k.lower() for k in resp.headers.keys()}

    png = anon.get("/field-reports/latest.png")
    assert png.status_code == 200 and png.mimetype == "image/png"
    assert png.headers["Cache-Control"] == "public, max-age=300"
    assert png.headers["Cloudflare-CDN-Cache-Control"] == "no-store"
    with Image.open(io.BytesIO(png.data)) as im:
        assert im.size == (1200, 630)
    first_bytes = png.data
    stamp = field_card.png_path().stat().st_mtime_ns

    # Asking again doesn't redraw.
    anon.get("/field-reports/latest.png")
    assert field_card.png_path().stat().st_mtime_ns == stamp

    # Publishing a newer activation from the admin page swaps both.
    sign_in_admin(client)
    client.post(f"/admin/field/{newer}", data={"csrf_token": "tok", "title": "", "parks": "US-1234",
                                               "notes": "", "published": "1"})
    assert anon.get("/field-reports/latest").headers["Location"] == f"/field/{newer}"
    assert field_card.png_path().stat().st_mtime_ns != stamp
    assert anon.get("/field-reports/latest.png").data != first_bytes
    assert '"id": "%s"' % newer in field_card._meta_path().read_text()

    # Unpublishing it falls back to the older one; deleting all clears the card.
    client.post(f"/admin/field/{newer}", data={"csrf_token": "tok", "title": "", "parks": "US-1234", "notes": ""})
    assert anon.get("/field-reports/latest").headers["Location"] == f"/field/{older}"
    client.post(f"/admin/field/{older}/delete", data={"csrf_token": "tok", "confirm": older})
    assert anon.get("/field-reports/latest").headers["Location"] == "/field/"
    assert anon.get("/field-reports/latest.png").status_code == 404
    assert not field_card.png_path().exists()


def test_card_without_location_or_states_still_renders():
    import field_card

    img = field_card.render({"parks": [{"ref": "US-0001", "name": "A Park With A Rather Long Name For Testing Wraps",
                                        "location": "US-FL,US-GA"}],
                             "first": "2026-12-01T10:00:00Z", "qsos": 3, "states": 0, "entities": 1,
                             "valid": False, "station": {}, "qso_list": [], "stats": {}})
    assert img.size == (1200, 630)
