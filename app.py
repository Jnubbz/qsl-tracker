"""
QSL Tracker -- look up callsigns against QRZ and keep track of which
ones want a direct paper QSL card.

No accounts: each visitor gets an anonymous session id (stored in a
signed cookie) that scopes their results in SQLite. Visitors log in
with their own QRZ XML subscriber credentials; we exchange those for a
short-lived QRZ session key and never store the password. That QRZ
session key lives server-side (SQLite, keyed by the anonymous session
id) rather than in the cookie itself -- see db.py's auth_sessions table.
"""
from __future__ import annotations

import logging
import os
import secrets
import time
from datetime import date, datetime, timedelta
from functools import wraps
from urllib.parse import urlparse

from flask import Flask, Response, abort, flash, jsonify, redirect, render_template, request, send_file, session, url_for

import db
import labels
import field_card
import field_reports
import oot_songs
import tv_channels
import tv_fetch
import photomap_store
import qso_map
from adif import distinct_callsigns, parse_adif
from mailer import send_qsl_request_email
from qrz import (
    LOG_PAGE_SIZE,
    QrzError,
    fetch_all_logids,
    fetch_by_logids,
    fetch_log_page,
    fetch_status,
    get_session_key,
    lookup_callsign_raw,
    lookup_location,
    status_total_qsos,
)
from s3 import (
    S3Error,
    delete_object,
    get_object_bytes,
    image_type_for_key,
    is_card_image_key,
    upload_card_image,
)

# Without this, mailer.py's logger.warning()/logger.exception() calls for
# the QSL request email (see /request-qsl below) wouldn't reliably show
# up in Render's Logs tab -- INFO/WARNING records need a configured
# handler. force=True re-configures the root logger even if gunicorn (or
# anything else) already attached its own handler first, so this always
# takes effect regardless of import order.
logging.basicConfig(level=logging.INFO, force=True)
logger = logging.getLogger(__name__)

app = Flask(__name__)
app.secret_key = os.environ.get("SECRET_KEY", secrets.token_hex(32))


def _env_flag(name: str, default: bool) -> bool:
    """True/false from an env var. Unset or blank keeps `default`."""
    raw = os.environ.get(name)
    if raw is None or not raw.strip():
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on"}


# 95 MB: big IPTV playlists (with movie lists) run to tens of MB.
# Cloudflare's Free plan rejects request bodies over 100 MB before they
# reach us, so staying just under it means visitors get our clear "too
# large" message instead of Cloudflare's bare 413. Leave this unset and a
# visitor can post a body large enough to fill the worker's memory.
MAX_UPLOAD_BYTES = 95 * 1024 * 1024

app.config.update(
    MAX_CONTENT_LENGTH=MAX_UPLOAD_BYTES,
    SESSION_COOKIE_HTTPONLY=True,
    # Lax: the cookie is sent on ordinary navigations to this site, and
    # not on a cross-site POST. /request-qsl is the one form posted from
    # kn0ble.com; it is exempt from CSRF below and does not receive this
    # cookie on that cross-site submit.
    SESSION_COOKIE_SAMESITE="Lax",
    # Secure by default so a production cookie is HTTPS-only. Local
    # http://127.0.0.1 needs SESSION_COOKIE_SECURE=0 or the browser
    # drops the cookie. Render is HTTPS, so leave the var unset there.
    SESSION_COOKIE_SECURE=_env_flag("SESSION_COOKIE_SECURE", True),
)
db.init_db()

# Cap how many callsigns the Raw Address Ripper's ADIF bulk-add will
# look up in one request, so one big log file can't tie up the server or hammer QRZ.
MAX_LOOKUPS_PER_UPLOAD = 200

# An ADIF upload does its QRZ lookups synchronously, inside the request
# that's serving the page -- there's no background job queue. Render's
# reverse proxy kills requests that run too long (historically ~30s),
# and 200 sequential QRZ round-trips at even a few hundred ms each can
# blow past that on its own, before any deliberate pacing. So instead of
# trusting MAX_LOOKUPS_PER_UPLOAD alone, the loop below watches the
# clock and stops itself with time to spare, always returning a normal
# response rather than risking a hard proxy timeout that looks like the
# app crashed.
UPLOAD_TIME_BUDGET_SECONDS = 20

# A small pause between lookups so a big upload doesn't fire QRZ
# requests back-to-back as fast as the network allows -- QRZ doesn't
# publish a rate limit, but there's no reason to hammer it.
LOOKUP_DELAY_SECONDS = 0.2

# If QRZ starts erroring on every request (e.g. throttling, an outage,
# or the session key going bad mid-batch), stop after a few in a row
# instead of grinding through the rest of the list for no reason.
MAX_CONSECUTIVE_FAILURES = 5

# The "Request a QSL Card" form (embedded on kn0ble.com, posts here) is
# public and unauthenticated, so it gets its own light rate limit keyed
# off the same anonymous session id everything else uses.
QSL_REQUEST_RATE_LIMIT = 3
QSL_REQUEST_RATE_WINDOW_SECONDS = 600

# Gates the QSL Photo Map's upload/import pages -- just Josh, not the
# QRZ-login system the rest of the app uses (that's per-visitor and
# anonymous; this is one person's admin area). Unset in an environment
# that hasn't configured it yet -- see admin_login() below.
ADMIN_PASSWORD = os.environ.get("ADMIN_PASSWORD", "")

# The QRZ Logbook API's own per-logbook access key (QRZ.com -> Logbook
# -> Settings -> API) -- a different secret from the QRZ username/
# password the logins use. Drives the "Sync from QRZ" button on the log
# page (admin_log() / admin_log_sync() below), which mirrors the whole
# logbook into photomap_store by AFTERLOGID paging -- see qrz.py's
# fetch_log_page() for why this replaced the old per-callsign CALL: fetch.
QRZ_LOGBOOK_API_KEY = os.environ.get("QRZ_LOGBOOK_API_KEY", "")

# A sync pages through the logbook synchronously, inside the request.
# Stop *starting* new pages after this many seconds (one page can still
# take up to its own request timeout). The cursor is saved after every
# page, so clicking Sync again carries on from there.
QRZ_SYNC_TIME_BUDGET_SECONDS = 12

# Hard ceiling for the whole sync or find-missing request, including a
# page that starts just before the budget above and the recent-days
# recheck / STATUS call. gunicorn's timeout in render.yaml (120s) is
# the backstop so a slow call can't kill the worker mid-save; this
# limit keeps one press from holding the only worker anywhere near that.
QRZ_SYNC_HARD_LIMIT_SECONDS = 25

# After an incremental sync catches up, re-read this many recent days by
# date too -- see admin_log_sync().
QRZ_SYNC_RECENT_DAYS = 7

# Valid values for the "how did this card's photo(s) arrive" filter on
# the manage page and the public map -- see photomap_store.card_photo_type().
# "hybrid" has no pill in the UI (it's rarely more than a couple of cards,
# and "All" already includes them) but a direct ?type=hybrid link still
# works, so it stays a valid value here.
PHOTO_CARD_TYPES = ("paper", "electronic", "hybrid")


def _resolve_photo_type_filter():
    """Reads this request's ?type= filter for the photo map / manage page.

    No ?type= at all (a bare visit) defaults to "paper" -- that's the
    common case Josh actually wants to see day to day. An explicit
    ?type=all, or anything that isn't one of PHOTO_CARD_TYPES, means "no
    filter, show everything" (empty string, same meaning it always had)."""
    raw = request.args.get("type")
    if raw is None:
        return "paper"
    raw = raw.strip().lower()
    return raw if raw in PHOTO_CARD_TYPES else ""

# Bearer-style token for the automatic eQSL-from-Gmail import (see
# admin_photomap_import_eqsl() below). Deliberately separate from
# ADMIN_PASSWORD: this one is held by a scheduled background job, not
# typed in by Josh, so it needs to be rotatable/revocable on its own
# without touching his actual login.
EQSL_IMPORT_TOKEN = os.environ.get("EQSL_IMPORT_TOKEN", "")

# QRZ XML Data API credentials for that same import job, so it can look
# up a new callsign's location without a human QRZ session active (the
# manual upload flow borrows the admin's live session instead -- see
# admin_photomap_upload() -- but nothing is "live" when a scheduled job
# runs at 3am). Optional: if unset, imported cards still save, they just
# won't have a map location until Josh looks the callsign up himself
# (same as any upload would, with QRZ down or logged out).
QRZ_USERNAME = os.environ.get("QRZ_USERNAME", "")
QRZ_PASSWORD = os.environ.get("QRZ_PASSWORD", "")

# Big logs make an unfiltered QSO Labels table enormous -- show this
# many most-recent rows and ask for a filter to see further back. The
# page has a "Show" dropdown (QSO_TABLE_SHOW_OPTIONS), remembered in the
# session; QSO_TABLE_ROW_CAP is the default and the most it ever shows
# is the largest option.
QSO_TABLE_SHOW_OPTIONS = (25, 50, 100, 200)
QSO_TABLE_ROW_CAP = 25

# Logbook shows sync, find-missing, and import together. `section` names
# which task a redirect or the old import URL is about (that card is
# marked); it does not hide the others. The route stays /admin/log.
LOG_SECTIONS = ("sync", "missing", "import")


@app.context_processor
def inject_nav():
    """Who is signed in, for the shared header. Read-only: it does not
    create a session or touch QRZ."""
    username = None
    session_id = session.get("session_id")
    if session_id:
        auth = db.get_auth(session_id)
        if auth:
            username = auth["qrz_username"]
    return {
        "nav_qrz_username": username,
        "nav_is_admin": bool(session.get("is_admin")),
    }


@app.template_filter("utc_time")
def utc_time(ts) -> str:
    """Unix timestamp -> "2026-10-04 21:08 UTC" for the log/sync status lines."""
    try:
        return time.strftime("%Y-%m-%d %H:%M UTC", time.gmtime(float(ts)))
    except (TypeError, ValueError):
        return ""


SESSIONLESS_ENDPOINTS = frozenset({"healthz", "field_public_latest", "field_public_latest_png", "field_public_index", "field_public_report", "field_public_photo", "oot_audio_manifest", "oot_audio_file", "tv_config", "tv_config_internal"})


@app.before_request
def ensure_session():
    # /healthz is the container probe. Skip the session cookie and the
    # SQLite purge so a liveness check does not write anything. The
    # route itself never calls S3 or QRZ. The /oot-audio/ files are
    # public and proxied through kn0ble.com, so they skip it too: no
    # cookie on someone else's page, no DB write per audio request.
    if request.endpoint in SESSIONLESS_ENDPOINTS:
        return None
    if "session_id" not in session:
        session["session_id"] = secrets.token_urlsafe(24)
    db.purge_expired()


# /request-qsl is posted from plain HTML on kn0ble.com, which cannot
# carry a token minted here. /healthz is the unauthenticated probe.
# admin_photomap_import_eqsl is the scheduled eQSL-import job's
# endpoint -- it has no browser session to carry a CSRF token at all,
# and authenticates with its own EQSL_IMPORT_TOKEN header instead (see
# that route). Every other POST must present the token stored in the
# session (hidden form field or X-CSRF-Token).
CSRF_EXEMPT_ENDPOINTS = frozenset({"request_qsl", "healthz", "admin_photomap_import_eqsl"})


def _csrf_token() -> str:
    token = session.get("_csrf_token")
    if not isinstance(token, str) or not token:
        token = secrets.token_urlsafe(32)
        session["_csrf_token"] = token
    return token


def _csrf_ok() -> bool:
    expected = session.get("_csrf_token")
    sent = request.form.get("csrf_token") or request.headers.get("X-CSRF-Token") or ""
    if not isinstance(expected, str) or not expected or not isinstance(sent, str) or not sent:
        return False
    try:
        return secrets.compare_digest(expected.encode("utf-8"), sent.encode("utf-8"))
    except Exception:
        return False


@app.before_request
def csrf_protect():
    if request.method in ("GET", "HEAD", "OPTIONS", "TRACE"):
        return None
    if request.endpoint in CSRF_EXEMPT_ENDPOINTS:
        return None
    if _csrf_ok():
        return None
    abort(400, description="Missing or invalid CSRF token. Reload the page and try again.")


@app.context_processor
def inject_csrf():
    return {"csrf_token": _csrf_token}


@app.errorhandler(413)
def request_too_large(_exc):
    flash(f"That upload is too large. The limit is {MAX_UPLOAD_BYTES // (1024 * 1024)} MB.", "error")
    targets = {
        "admin_log": "admin_log",
        "admin_log_sync": "admin_log",
        "admin_photomap_upload": "admin_photomap_upload",
        "admin_photomap_edit": "admin_photomap_manage",
        "raw_address_adif_batch": "raw_address",
        "request_qsl": "request_qsl",
        "admin_oot_upload": "admin_oot",
        "admin_tv_upload": "admin_tv",
        "admin_field_new": "admin_field",
        "admin_field_photos": "admin_field",
        "admin_field_adif": "admin_field",
    }
    return redirect(url_for(targets.get(request.endpoint, "index")))


def current_auth():
    """The (qrz_key, qrz_username) row for this visitor, or None."""
    return db.get_auth(session["session_id"])


def qrz_key_or_none():
    auth = current_auth()
    return auth["qrz_key"] if auth else None


def qrz_login_attempt(username: str, password: str) -> str | None:
    """Shared by /login (the main site's per-visitor QRZ login) and
    /admin/login's QRZ step (see below) so both handle a failed QRZ
    login the same way. Flashes an error and returns None on failure;
    on success, stores the session key (never the password) and
    returns it."""
    username = username.strip()
    if not username or not password:
        flash("Enter your QRZ XML subscriber username and password.", "error")
        return None
    try:
        key = get_session_key(username, password)
    except QrzError as exc:
        flash(f"QRZ login failed: {exc}", "error")
        return None
    except Exception:
        flash("Couldn't reach QRZ right now. Try again in a moment.", "error")
        return None
    db.save_auth(session["session_id"], key, username)
    return key


def admin_required(view):
    @wraps(view)
    def wrapped(*args, **kwargs):
        if not session.get("is_admin"):
            flash("Log in as admin first.", "error")
            return redirect(url_for("admin_login", next=request.path))
        return view(*args, **kwargs)
    return wrapped


def s3_config_hint(exc: S3Error) -> str:
    """A friendlier message for an S3Error surfaced to the admin. The
    QSL Photo Map's data lives entirely in S3 now (see photomap_store.py)
    -- the most common cause of a failure here is one of the AWS env
    vars being missing or wrong on Render, not a real S3 outage."""
    logger.warning("QSL Photo Map S3 error: %s", exc)
    return (
        f"Couldn't reach S3 for the QSL Photo Map's data ({exc}). Check "
        "S3_BUCKET, AWS_REGION, AWS_ACCESS_KEY_ID, and "
        "AWS_SECRET_ACCESS_KEY are all set correctly in Render's "
        "Environment settings."
    )


@app.route("/healthz")
def healthz():
    """Liveness probe. Plain 200, no session, no S3, no QRZ."""
    return Response("ok", status=200, mimetype="text/plain")


@app.route("/")
def index():
    if qrz_key_or_none():
        return redirect(url_for("raw_address"))
    return render_template("index.html")


@app.route("/login", methods=["POST"])
def login():
    key = qrz_login_attempt(
        request.form.get("qrz_username", ""), request.form.get("qrz_password", "")
    )
    if key is None:
        return redirect(url_for("index"))
    flash("Logged in to QRZ.", "success")
    return redirect(url_for("raw_address"))


@app.route("/logout", methods=["POST"])
def logout():
    db.clear_auth(session["session_id"])
    return redirect(url_for("index"))


# Retired 2026-10-04: the old Dashboard (direct-only lookup + CSV export)
# was folded into the Raw Address Ripper, which shows every address and
# flags the ones not marked for a direct card. Old bookmarks still land
# somewhere useful.
@app.route("/dashboard")
@app.route("/export.csv")
def dashboard():
    return redirect(url_for("raw_address"))


@app.route("/raw-address")
def raw_address():
    """ADIF Address Extractor -- the app's one mailing-address tool (since
    2026-10-04, when it replaced the old Dashboard and both admin
    address pages). Any visitor logged in with their own QRZ XML
    subscriber account looks up one callsign or bulk-uploads an ADIF log
    (raw_address_adif_batch() below) and gets whatever mailing address
    QRZ has on file, with a warning when the station isn't marked as
    accepting a direct card. Josh uses it too -- admin login already
    requires a QRZ session.

    **Nothing here is ever written to SQLite or S3.** The batch lives
    only in this visitor's own signed session cookie as minimal
    {callsign, name, position} entries, re-fetched fresh from QRZ at
    print time, never an address snapshot."""
    if not qrz_key_or_none():
        flash("Log in with your QRZ credentials first.", "error")
        return redirect(url_for("index"))

    callsign = request.args.get("callsign", "").strip().upper()
    position = labels.clamp_mailing_position(_parse_int(request.args.get("position"), default=1))
    record = None
    error = None

    if callsign:
        key = qrz_key_or_none()
        try:
            record = lookup_callsign_raw(key, callsign)
            if not record.address:
                error = f"QRZ has no address on file at all for {record.callsign}."
                record = None
        except QrzError as exc:
            error = f"QRZ lookup failed: {exc}"
        except Exception:
            error = "Couldn't reach QRZ right now. Try again in a moment."

    batch = session.get("public_raw_batch", [])
    batch_used_positions = {b["position"] for b in batch}
    auth = current_auth()
    return render_template(
        "raw_address.html",
        callsign=callsign,
        position=position,
        label_count=labels.MAILING_LABEL_COUNT,
        record=record,
        label_lines=labels.label_lines(record) if record else [],
        error=error,
        batch=batch,
        batch_full=len(batch) >= labels.MAILING_LABEL_COUNT,
        next_batch_position=_next_free_position(batch_used_positions, labels.MAILING_LABEL_COUNT),
        adif_upload_cap=MAX_LOOKUPS_PER_UPLOAD,
        qrz_username=auth["qrz_username"] if auth else None,
    )


@app.route("/raw-address/pdf")
def raw_address_pdf():
    callsign = request.args.get("callsign", "").strip().upper()
    position = labels.clamp_mailing_position(_parse_int(request.args.get("position"), default=1))
    if not callsign:
        abort(400)

    key = qrz_key_or_none()
    if not key:
        abort(401)

    try:
        record = lookup_callsign_raw(key, callsign)
    except QrzError:
        abort(404)
    except Exception:
        abort(502)

    if not record.address:
        abort(404)

    pdf_bytes = labels.generate_mailing_label_pdf(record, position)
    filename = f"qsl-raw-address-{record.callsign}.pdf"
    return Response(
        pdf_bytes,
        mimetype="application/pdf",
        headers={"Content-Disposition": f"attachment; filename={filename}"},
    )


@app.route("/raw-address/batch/add", methods=["POST"])
def raw_address_batch_add():
    """Add one address to the visitor's own raw-address batch (see
    raw_address() above) at a chosen position, or the next free one if
    no position is sent (the QSO Labels page's per-row "Address"
    button). Stored under this visitor's own `public_raw_batch`."""
    callsign = request.form.get("callsign", "").strip().upper()
    if request.form.get("position"):
        position = labels.clamp_mailing_position(_parse_int(request.form.get("position"), default=1))
    else:
        # No position sent (e.g. the "Address" button on QSO Labels) --
        # take the next free one, same as the ADIF bulk-add does.
        used = {b["position"] for b in session.get("public_raw_batch", [])}
        position = _next_free_position(used, labels.MAILING_LABEL_COUNT) or 1
    redirect_to = _safe_next(url_for("raw_address", callsign=callsign, position=position))

    key = qrz_key_or_none()
    if not key:
        flash("Log in with your QRZ credentials first.", "error")
        return redirect(url_for("index"))

    if not callsign:
        flash("Enter a callsign to add.", "error")
        return redirect(redirect_to)

    try:
        record = lookup_callsign_raw(key, callsign)
    except QrzError as exc:
        flash(f"QRZ lookup failed: {exc}", "error")
        return redirect(redirect_to)
    except Exception:
        flash("Couldn't reach QRZ right now. Try again in a moment.", "error")
        return redirect(redirect_to)

    if not record.address:
        flash(f"QRZ has no address on file at all for {record.callsign} -- not added.", "error")
        return redirect(redirect_to)

    batch = session.get("public_raw_batch", [])
    if len(batch) >= labels.MAILING_LABEL_COUNT:
        flash(
            f"That sheet is full ({labels.MAILING_LABEL_COUNT} of "
            f"{labels.MAILING_LABEL_COUNT} positions used) -- remove one, or "
            "download/clear the batch first.",
            "error",
        )
    elif any(b["position"] == position for b in batch):
        flash(
            f"Position {position} is already used in this batch -- pick a "
            "different position, or remove that item first.",
            "error",
        )
    else:
        batch.append({"callsign": record.callsign, "name": record.name, "position": position})
        session["public_raw_batch"] = batch
        flash(f"Added {record.callsign} at position {position}.", "success")

    return redirect(redirect_to)


@app.route("/raw-address/batch/remove", methods=["POST"])
def raw_address_batch_remove():
    position = _parse_int(request.form.get("position"), default=0)
    batch = session.get("public_raw_batch", [])
    session["public_raw_batch"] = [b for b in batch if b["position"] != position]
    return redirect(_safe_next(url_for("raw_address")))


@app.route("/raw-address/batch/clear", methods=["POST"])
def raw_address_batch_clear():
    session.pop("public_raw_batch", None)
    return redirect(_safe_next(url_for("raw_address")))


@app.route("/raw-address/batch/pdf")
def raw_address_batch_pdf():
    """One combined PDF with every address currently in this visitor's
    own raw-address batch, re-fetching each entry fresh from QRZ at print time rather than
    printing a stale snapshot."""
    batch = session.get("public_raw_batch", [])
    if not batch:
        abort(400)

    key = qrz_key_or_none()
    if not key:
        abort(401)

    items = []
    dropped = []
    for entry in batch:
        try:
            record = lookup_callsign_raw(key, entry["callsign"])
        except Exception:
            dropped.append(entry["callsign"])
            continue
        if not record.address:
            dropped.append(entry["callsign"])
            continue
        items.append((record, entry["position"]))

    if not items:
        abort(404)

    if dropped:
        flash(
            "Skipped in this print (QRZ has no address on file at all): "
            + ", ".join(dropped),
            "error",
        )

    pdf_bytes = labels.generate_mailing_batch_pdf(items)
    filename = f"qsl-raw-addresses-batch-{date.today().isoformat()}.pdf"
    return Response(
        pdf_bytes,
        mimetype="application/pdf",
        headers={"Content-Disposition": f"attachment; filename={filename}"},
    )


@app.route("/raw-address/adif-batch", methods=["POST"])
def raw_address_adif_batch():
    """Public ADIF bulk-upload for ADIF Address Extractor: any logged-in
    visitor uploads their own log and every distinct callsign in it
    (capped at MAX_LOOKUPS_PER_UPLOAD) gets a raw QRZ lookup, added
    straight to their own batch. Paced and circuit-broken
    (LOOKUP_DELAY_SECONDS between requests so a big log doesn't hammer
    QRZ, UPLOAD_TIME_BUDGET_SECONDS wall-clock cutoff, and
    MAX_CONSECUTIVE_FAILURES to bail out of an apparent QRZ outage early)
    since this runs on a real public request, not Josh's own trusted
    admin session. Stops adding once the sheet is full (30 positions)
    without even calling QRZ for anything past that point.

    Same storage guarantee as the rest of this feature: the uploaded
    file and every parsed QSO exist only for this one request and are
    never written anywhere -- only the minimal batch entries land in
    the visitor's own session."""
    redirect_to = _safe_next(url_for("raw_address"))

    key = qrz_key_or_none()
    if not key:
        flash("Log in with your QRZ credentials first.", "error")
        return redirect(url_for("index"))

    file_storage = request.files.get("adif_file")
    if not file_storage or not file_storage.filename:
        flash("Choose an ADIF (.adi/.adif) file to upload.", "error")
        return redirect(redirect_to)

    try:
        text = file_storage.read().decode("utf-8", errors="replace")
    except Exception:
        flash("Couldn't read that file -- is it a text ADIF export?", "error")
        return redirect(redirect_to)

    callsigns = distinct_callsigns(parse_adif(text))[:MAX_LOOKUPS_PER_UPLOAD]

    if not callsigns:
        flash(f"No callsigns found in {file_storage.filename} -- is it a valid ADIF log?", "error")
        return redirect(redirect_to)

    batch = session.get("public_raw_batch", [])
    used_positions = {b["position"] for b in batch}
    already_batched = {b["callsign"] for b in batch}

    added, no_address, lookup_failed, duplicates, sheet_full = [], [], [], [], []
    consecutive_failures = 0
    stopped_early = None
    started_at = time.monotonic()

    for i, callsign in enumerate(callsigns):
        if time.monotonic() - started_at > UPLOAD_TIME_BUDGET_SECONDS:
            stopped_early = "ran out of time for this request"
            break
        if consecutive_failures >= MAX_CONSECUTIVE_FAILURES:
            stopped_early = "QRZ failed several times in a row"
            break

        if callsign in already_batched:
            duplicates.append(callsign)
        else:
            position = _next_free_position(used_positions, labels.MAILING_LABEL_COUNT)
            if position is None:
                sheet_full.append(callsign)
            else:
                try:
                    record = lookup_callsign_raw(key, callsign)
                except QrzError:
                    lookup_failed.append(callsign)
                    consecutive_failures += 1
                except Exception:
                    lookup_failed.append(callsign)
                    consecutive_failures += 1
                else:
                    consecutive_failures = 0
                    if not record.address:
                        no_address.append(callsign)
                    else:
                        batch.append({"callsign": record.callsign, "name": record.name, "position": position})
                        used_positions.add(position)
                        already_batched.add(record.callsign)
                        added.append(record.callsign)

        if i < len(callsigns) - 1:
            time.sleep(LOOKUP_DELAY_SECONDS)

    session["public_raw_batch"] = batch

    summary = [f"{file_storage.filename}: {len(callsigns)} distinct callsign(s) found."]
    if added:
        summary.append(f"Added {len(added)} to the batch: {', '.join(added)}.")
    if no_address:
        summary.append(f"No address on file for {len(no_address)}: {', '.join(no_address)}.")
    if lookup_failed:
        summary.append(f"QRZ lookup failed for {len(lookup_failed)}: {', '.join(lookup_failed)}.")
    if duplicates:
        summary.append(f"Already in the batch, skipped: {', '.join(duplicates)}.")
    if sheet_full:
        summary.append(
            f"Sheet is full ({labels.MAILING_LABEL_COUNT} of {labels.MAILING_LABEL_COUNT}), "
            f"not added: {', '.join(sheet_full)}."
        )
    if stopped_early:
        remaining = len(callsigns) - (len(added) + len(no_address) + len(lookup_failed) + len(duplicates) + len(sheet_full))
        summary.append(
            f"Stopped early ({stopped_early}) -- {remaining} callsign(s) not attempted. "
            "Upload the log again to pick up more (already-added ones will just show as duplicates)."
        )

    flash(" ".join(summary), "success" if added else "error")
    return redirect(redirect_to)


@app.route("/request-qsl", methods=["GET", "POST"])
def request_qsl():
    """Public, unauthenticated form (embedded on kn0ble.com) for a
    visitor to ask for a QSL card back -- no QRZ login required. On
    submit it's saved to the database and, if Resend is configured
    (see mailer.py), emailed straight to Josh."""
    if request.method == "POST":
        # Honeypot: a hidden field real visitors never see or fill in.
        # A bot that fills every field trips this -- pretend success
        # without sending an email or storing anything, so it doesn't
        # even learn the trick failed.
        # kn0ble.com posts the honeypot as hp_url. This app's older form
        # used website. Either one being filled is a bot (or autofill).
        if request.form.get("website") or request.form.get("hp_url"):
            logger.warning(
                "QSL request dropped -- honeypot field was filled (likely a bot, "
                "or a password manager / autofill extension filling a hidden field)"
            )
            return redirect(url_for("request_qsl_thanks"))

        callsign = request.form.get("callsign", "").strip().upper()[:20]
        note = request.form.get("note", "").strip()[:500]
        contact_email = request.form.get("email", "").strip()[:200]
        address = request.form.get("address", "").replace("\r\n", "\n").replace("\r", "\n").strip()[:500]

        if not callsign:
            flash("Enter a callsign so I know who to send a card to.", "error")
            return redirect(url_for("request_qsl"))

        session_id = session["session_id"]
        if db.count_recent_qsl_requests(session_id, QSL_REQUEST_RATE_WINDOW_SECONDS) >= QSL_REQUEST_RATE_LIMIT:
            flash("Too many requests from this browser recently -- try again later.", "error")
            return redirect(url_for("request_qsl"))

        db.save_qsl_request(session_id, callsign, note, contact_email, address)
        logger.info("QSL request saved for callsign %s, sending notification email...", callsign)
        send_qsl_request_email(callsign, note, contact_email, address)
        return redirect(url_for("request_qsl_thanks"))

    return render_template("request_qsl.html")


@app.route("/request-qsl/thanks")
def request_qsl_thanks():
    return render_template("request_qsl_thanks.html")


@app.route("/admin/requests")
@admin_required
def admin_requests():
    """Card requests saved from /request-qsl, including an optional
    mailing address. The contact email is shown so Josh can reach the
    operator; it is not a reply-to address."""
    reqs = db.list_qsl_requests()
    open_count = sum(1 for r in reqs if not r["answered_at"])
    return render_template("admin_requests.html", requests=reqs, open_count=open_count)


@app.route("/admin/requests/<int:request_id>/answered", methods=["POST"])
@admin_required
def admin_request_answered(request_id):
    """Tick/untick "Answered" on one card request. The checkbox sends
    answered=1 when ticked and nothing when unticked."""
    answered = request.form.get("answered") == "1"
    if not db.set_qsl_request_answered(request_id, answered):
        flash("That card request no longer exists.", "error")
    return redirect(url_for("admin_requests") + f"#req-{request_id}")


# ---------------------------------------------------------------------
# Song buttons for kn0ble.com/oot. Josh adds one recording per song with
# the /admin/oot wizard; kn0ble.com's nginx proxies /oot/audio/ to the
# public /oot-audio/ routes below. Files live in oot_songs.audio_dir().
# ---------------------------------------------------------------------

@app.route("/admin/oot")
@admin_required
def admin_oot():
    """One song per step. With no ?step, open on the first song that has
    no recording yet (or the first song when all are done)."""
    songs = oot_songs.status()
    done = request.args.get("done") == "1"
    step = request.args.get("step", type=int)
    if step is None:
        step = next((i for i, s in enumerate(songs) if not s["file"]), 0)
    step = max(0, min(step, len(songs) - 1))
    have = sum(1 for s in songs if s["file"])
    return render_template(
        "admin_oot.html",
        songs=songs,
        step=step,
        current=songs[step],
        have=have,
        done=done,
        accept=",".join(["audio/*"] + ["." + e for e in oot_songs.AUDIO_TYPES]),
        max_mb=MAX_UPLOAD_BYTES // (1024 * 1024),
    )


def _oot_step_url(index: int) -> str:
    if index >= len(oot_songs.SONGS):
        return url_for("admin_oot", step=len(oot_songs.SONGS) - 1, done=1)
    return url_for("admin_oot", step=index)


@app.route("/admin/oot/<slug>", methods=["POST"])
@admin_required
def admin_oot_upload(slug):
    """Save the uploaded recording for one song, then go to the next."""
    if slug not in oot_songs.NAMES:
        abort(404)
    index = oot_songs.SLUGS.index(slug)
    upload = request.files.get("audio")
    if upload is None or not upload.filename:
        flash("Pick an audio file first.", "error")
        return redirect(_oot_step_url(index))
    ext = oot_songs.extension_of(upload.filename)
    if ext is None:
        allowed = ", ".join(sorted(oot_songs.AUDIO_TYPES))
        flash(f"That isn't an audio file this page takes. Use one of: {allowed}.", "error")
        return redirect(_oot_step_url(index))
    try:
        oot_songs.save(slug, upload, ext)
    except ValueError as exc:
        flash(f"Couldn't save that file: {exc}.", "error")
        return redirect(_oot_step_url(index))
    flash(f"Saved {oot_songs.NAMES[slug]}.", "success")
    if request.form.get("stay") == "1":
        return redirect(_oot_step_url(index))
    return redirect(_oot_step_url(index + 1))


@app.route("/admin/oot/<slug>/delete", methods=["POST"])
@admin_required
def admin_oot_delete(slug):
    if slug not in oot_songs.NAMES:
        abort(404)
    if oot_songs.delete(slug):
        flash(f"Removed {oot_songs.NAMES[slug]}.", "success")
    return redirect(_oot_step_url(oot_songs.SLUGS.index(slug)))


@app.route("/oot-audio/manifest.json")
def oot_audio_manifest():
    """Public: which songs have a recording. Never cached, so a new
    upload shows up on the next page load."""
    resp = jsonify(oot_songs.manifest())
    resp.headers["Cache-Control"] = "no-store"
    return resp


@app.route("/oot-audio/<name>")
def oot_audio_file(name):
    """Public: one recording. File names come from the manifest, which
    adds ?v=<mtime>, so a replaced file gets a new URL and the cache can
    be long. send_file handles Range requests (Safari needs them)."""
    parsed = oot_songs.parse_served_name(name)
    if parsed is None:
        abort(404)
    slug, ext = parsed
    path = oot_songs.audio_dir() / f"{slug}.{ext}"
    if not path.is_file():
        abort(404)
    return send_file(path, mimetype=oot_songs.AUDIO_TYPES[ext], conditional=True, max_age=86400)


# ---------------------------------------------------------------------
# Field Reports (kn0ble.com/field). Josh uploads an activation's ADIF at
# /admin/field, adds a write-up, gear and photos, and publishes it.
# kn0ble.com's nginx proxies /field/api/ and /field/photos/ to the
# public /field-reports/ routes below. Stored by field_reports on the
# data volume.
# ---------------------------------------------------------------------

def _read_adif_upload():
    upload = request.files.get("adif")
    if upload is None or not upload.filename:
        return None, None, "Pick an ADIF (.adi) file first."
    raw = upload.read()
    if not raw.strip():
        return None, None, "That file is empty."
    for enc in ("utf-8-sig", "latin-1"):
        try:
            return raw.decode(enc), upload.filename, None
        except UnicodeDecodeError:
            continue
    return None, None, "Couldn't read that file as text."


def _locate_message(counts: dict) -> str | None:
    bits = []
    if counts.get("qrz"):
        bits.append(f"{counts['qrz']} looked up on QRZ")
    if counts.get("dxcc"):
        bits.append(f"{counts['dxcc']} placed by state or country only")
    if counts.get("missing"):
        bits.append(f"{counts['missing']} not on the map")
    if counts.get("qrz_skipped"):
        bits.append(f"{counts['qrz_skipped']} still to look up (press Fill missing locations)")
    return "Map positions: " + ", ".join(bits) + "." if bits else None


def _refresh_field_card() -> None:
    """Re-render kn0ble.com/field/latest.png if the newest published
    report changed. Never lets a drawing problem break a save."""
    try:
        field_card.refresh()
    except Exception:
        app.logger.exception("latest field card render failed")


@app.route("/admin/field")
@admin_required
def admin_field():
    return render_template(
        "admin_field.html",
        reports=field_reports.list_reports(),
        gear=field_reports.gear_lists(),
        max_mb=MAX_UPLOAD_BYTES // (1024 * 1024),
    )


@app.route("/admin/field/new", methods=["POST"])
@admin_required
def admin_field_new():
    text, name, err = _read_adif_upload()
    if err:
        flash(err, "error")
        return redirect(url_for("admin_field"))
    try:
        rid, counts = field_reports.create_from_adif(
            text, name, extra_refs=request.form.get("parks", ""), qrz_key=qrz_key_or_none()
        )
    except ValueError as exc:
        flash(f"Couldn't make a report from that log: {exc}.", "error")
        return redirect(url_for("admin_field"))
    radio, antenna = _gear_from_form()
    if radio or antenna:
        rep = field_reports.get_report(rid)
        field_reports.update_meta(rid, rep["title"], ",".join(rep["parks"]), "", False,
                                  radio=radio or rep.get("radio", ""), antenna=antenna or rep.get("antenna", ""))
    flash("Draft saved. Add a write-up and photos, then publish it.", "success")
    msg = _locate_message(counts)
    if msg:
        flash(msg, "warning")
    return redirect(url_for("admin_field_edit", rid=rid))


def _gear_from_form() -> tuple[str, str]:
    """The Radio / Antenna dropdowns. Picking "Add new..." sends
    __new__ plus the typed name in <kind>_new."""
    out = []
    for kind in ("radio", "antenna"):
        typed = request.form.get(f"{kind}_new", "").strip()
        val = request.form.get(kind, "").strip()
        if typed or val == "__new__":
            val = typed
        out.append(val)
    return out[0], out[1]


@app.route("/admin/field/<rid>", methods=["GET", "POST"])
@admin_required
def admin_field_edit(rid):
    rep = field_reports.get_report(rid)
    if not rep:
        abort(404)
    if request.method == "POST":
        for ref, name in zip(request.form.getlist("park_ref"), request.form.getlist("park_name")):
            if name.strip():
                field_reports.set_park_name(ref, name)
        radio, antenna = _gear_from_form()
        missing = field_reports.update_meta(
            rid,
            request.form.get("title", ""),
            request.form.get("parks", ""),
            request.form.get("notes", ""),
            request.form.get("published") == "1",
            refresh_parks=request.form.get("refresh_parks") == "1",
            radio=radio,
            antenna=antenna,
        )
        _refresh_field_card()
        flash("Saved.", "success")
        if missing:
            flash("No park name found for " + ", ".join(missing) + ". Type it in below.", "warning")
        return redirect(url_for("admin_field_edit", rid=rid))
    return render_template(
        "admin_field_edit.html",
        rep=rep,
        gear=field_reports.gear_lists(),
        public_url=f"https://kn0ble.com/field/{rid}",
        max_mb=MAX_UPLOAD_BYTES // (1024 * 1024),
    )


@app.route("/admin/field/<rid>/adif", methods=["POST"])
@admin_required
def admin_field_adif(rid):
    text, name, err = _read_adif_upload()
    if err:
        flash(err, "error")
        return redirect(url_for("admin_field_edit", rid=rid))
    try:
        counts = field_reports.replace_adif(rid, text, name, qrz_key=qrz_key_or_none())
    except KeyError:
        abort(404)
    except ValueError as exc:
        flash(f"Couldn't use that log: {exc}.", "error")
        return redirect(url_for("admin_field_edit", rid=rid))
    _refresh_field_card()
    flash("Log replaced.", "success")
    msg = _locate_message(counts)
    if msg:
        flash(msg, "warning")
    return redirect(url_for("admin_field_edit", rid=rid))


@app.route("/admin/field/<rid>/locate", methods=["POST"])
@admin_required
def admin_field_locate(rid):
    key = qrz_key_or_none()
    if not key:
        flash("Log in to QRZ first (admin login does that) so contacts can be looked up.", "error")
        return redirect(url_for("admin_field_edit", rid=rid))
    try:
        counts = field_reports.relocate(rid, key)
    except KeyError:
        abort(404)
    _refresh_field_card()
    flash(_locate_message(counts) or "Every contact already has a map position.", "warning")
    return redirect(url_for("admin_field_edit", rid=rid) + "#map-status")


@app.route("/admin/field/<rid>/photos", methods=["POST"])
@admin_required
def admin_field_photos(rid):
    """One or more photos. The page's script sends them one per request
    (so a phone's worth of photos never hits the upload limit) and asks
    for JSON; without the script, the form posts them all at once."""
    wants_json = request.headers.get("Accept", "").startswith("application/json")
    files = [f for f in request.files.getlist("photos") if f and f.filename]
    if not files:
        if wants_json:
            return jsonify(ok=False, error="no file"), 400
        flash("Pick one or more photos first.", "error")
        return redirect(url_for("admin_field_edit", rid=rid))
    saved, errors = 0, []
    for f in files:
        if not field_reports.photo_ext_ok(f.filename):
            errors.append(f"{f.filename}: not a photo type this takes (jpg, png, webp, heic)")
            continue
        try:
            field_reports.add_photo(rid, f.stream)
            saved += 1
        except KeyError:
            abort(404)
        except ValueError as exc:
            errors.append(f"{f.filename}: {exc}")
    if wants_json:
        return jsonify(ok=not errors, saved=saved, errors=errors), (200 if saved else 400)
    if saved:
        flash(f"Added {saved} photo{'s' if saved != 1 else ''}.", "success")
    for e in errors:
        flash(e, "error")
    return redirect(url_for("admin_field_edit", rid=rid) + "#photos")


@app.route("/admin/field/<rid>/photo", methods=["POST"])
@admin_required
def admin_field_photo_edit(rid):
    action = request.form.get("action", "")
    if action not in ("caption", "cover", "left", "right", "delete"):
        abort(400)
    try:
        field_reports.edit_photo(rid, request.form.get("file", ""), action, request.form.get("caption", ""))
    except KeyError:
        flash("That photo is gone already.", "error")
    return redirect(url_for("admin_field_edit", rid=rid) + "#photos")


@app.route("/admin/field/<rid>/delete", methods=["POST"])
@admin_required
def admin_field_delete(rid):
    if request.form.get("confirm") != rid:
        flash("Type the report's id to delete it.", "error")
        return redirect(url_for("admin_field_edit", rid=rid))
    field_reports.delete_report(rid)
    _refresh_field_card()
    flash("Report deleted.", "success")
    return redirect(url_for("admin_field"))


@app.route("/admin/field/gear/remove", methods=["POST"])
@admin_required
def admin_field_gear_remove():
    field_reports.remove_gear(request.form.get("kind", ""), request.form.get("name", ""))
    return redirect(url_for("admin_field") + "#gear")


@app.route("/admin/field/<rid>/preview.json")
@admin_required
def admin_field_preview(rid):
    data = field_reports.public_report(rid, include_drafts=True)
    if data is None:
        abort(404)
    return jsonify(data)


@app.route("/field-reports/index.json")
def field_public_index():
    resp = jsonify(field_reports.public_index())
    resp.headers["Cache-Control"] = "no-cache"
    return resp


@app.route("/field-reports/report/<rid>.json")
def field_public_report(rid):
    data = field_reports.public_report(rid)
    if data is None:
        abort(404)
    resp = jsonify(data)
    resp.headers["Cache-Control"] = "no-cache"
    return resp


@app.route("/field-reports/photos/<rid>/<name>")
def field_public_photo(rid, name):
    """Photos of published reports only. URLs carry ?v=, so the cache
    can be long. Drafts' photos are served to a logged-in admin."""
    if not field_reports.is_published(rid) and not session.get("is_admin"):
        abort(404)
    path = field_reports.photo_path(rid, name)
    if path is None:
        abort(404)
    return send_file(path, mimetype="image/jpeg", conditional=True, max_age=7 * 86400)


# kn0ble.com/field/latest and /field/latest.png: always the newest
# published activation, for places that can show a link and an image
# but can't run scripts (the QRZ bio). Cloudflare-CDN-Cache-Control
# keeps Cloudflare's edge from storing either; browsers may keep the
# image 5 minutes.
_NO_EDGE = {"Cloudflare-CDN-Cache-Control": "no-store"}


@app.route("/field-reports/latest")
def field_public_latest():
    rid = field_card.latest_report_id()
    resp = redirect(f"/field/{rid}" if rid else "/field/", code=302)
    resp.headers["Cache-Control"] = "no-store"
    resp.headers.update(_NO_EDGE)
    return resp


@app.route("/field-reports/latest.png")
def field_public_latest_png():
    # Renders only if the newest report changed since the saved card
    # (covers a fresh deploy); otherwise this is a file send.
    try:
        path = field_card.refresh()
    except Exception:
        app.logger.exception("latest field card render failed")
        path = field_card.png_path() if field_card.png_path().is_file() else None
    if path is None:
        abort(404)
    resp = send_file(path, mimetype="image/png", conditional=True, etag=True)
    resp.headers["Cache-Control"] = "public, max-age=300"
    resp.headers.update(_NO_EDGE)
    return resp


# ---------------------------------------------------------------------
# kn0ble.com/tv. Josh pastes stream URLs or uploads an IPTV .m3u at
# /admin/tv and picks the channel that's "on TV". kn0ble.com's nginx
# proxies /tv/config.json to the public /tv-config.json below; the /tv
# page only plays. Stored by tv_channels on the data volume.
# ---------------------------------------------------------------------

TV_ADMIN_ROWS = 500


@app.route("/admin/tv")
@admin_required
def admin_tv():
    data = tv_channels.load_cached()
    active = next((c for c in data["channels"] if c["id"] == data["active"]), None)
    # Big playlists can hold tens of thousands of entries: filter here and
    # draw at most TV_ADMIN_ROWS of them.
    q = request.args.get("q", "").strip()
    rows = data["channels"]
    if q:
        ql = q.lower()
        rows = [c for c in rows if ql in c["name"].lower() or ql in c["group"].lower() or ql in c["epg_id"].lower()]
    return render_template(
        "admin_tv.html",
        epg_url=data["epg_url"],
        channels=rows[:TV_ADMIN_ROWS],
        total=len(data["channels"]),
        matches=len(rows),
        q=q,
        active=active,
        max_mb=MAX_UPLOAD_BYTES // (1024 * 1024),
        link=tv_fetch.status(),
    )


@app.route("/admin/tv/link", methods=["POST"])
@admin_required
def admin_tv_link():
    """Load (or with refresh=1, re-load) the channel list from a link."""
    replace = request.form.get("replace") == "1"
    try:
        if request.form.get("forget") == "1":
            tv_fetch.forget()
            flash("Playlist link removed. The channels stay.", "success")
        elif tv_fetch.start(None if request.form.get("refresh") == "1" else request.form.get("url", ""), replace=replace):
            flash("Loading the playlist on the server. This page updates when it's done.", "success")
        else:
            flash("A playlist is already loading.", "error")
    except ValueError as exc:
        flash(f"Couldn't start: {exc}.", "error")
    return redirect(url_for("admin_tv"))


@app.route("/admin/tv/link/status.json")
@admin_required
def admin_tv_link_status():
    resp = jsonify(tv_fetch.status())
    resp.headers["Cache-Control"] = "no-store"
    return resp


@app.route("/admin/tv/add", methods=["POST"])
@admin_required
def admin_tv_add():
    url = request.form.get("url", "")
    name = request.form.get("name", "")
    try:
        ch = tv_channels.add(name, url)
    except ValueError as exc:
        flash(f"Couldn't add that: {exc}.", "error")
        return redirect(url_for("admin_tv"))
    if request.form.get("play") == "1":
        tv_channels.set_active(ch["id"])
        flash(f"{ch['name']} is the default channel now.", "success")
    else:
        flash(f"Added {ch['name']}.", "success")
    return redirect(url_for("admin_tv"))


@app.route("/admin/tv/upload", methods=["POST"])
@admin_required
def admin_tv_upload():
    upload = request.files.get("playlist")
    if upload is None or not upload.filename:
        flash("Pick a playlist file first.", "error")
        return redirect(url_for("admin_tv"))
    # Any extension (.m3u, .m3u8, a typo'd .3mu, none): the content
    # decides. Binary files fail the "no channels" check below.
    raw = upload.read()
    if b"\x00" in raw[:4096]:
        flash("That isn't a playlist file (it isn't text).", "error")
        return redirect(url_for("admin_tv"))
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        text = raw.decode("latin-1")
    try:
        channels = tv_channels.parse_m3u(text)
    except tv_channels.NotAChannelList:
        flash("That file is a stream itself, not a channel list. It only plays from its own "
              "server, so paste the stream's URL instead.", "error")
        return redirect(url_for("admin_tv"))
    if not channels:
        flash("No channels found in that file.", "error")
        return redirect(url_for("admin_tv"))
    added, dupes, over = tv_channels.add_many(channels, replace=request.form.get("replace") == "1")
    msg = f"Added {added:,} channel{'s' if added != 1 else ''}."
    if dupes:
        msg += f" {dupes:,} were already in the list."
    if over:
        msg += (f" {over:,} didn't fit: the limit is {tv_channels.MAX_CHANNELS:,}, and live"
                " channels were kept first, so it's movies/series that were left out.")
    flash(msg, "warning" if over else "success")
    return redirect(url_for("admin_tv"))


@app.route("/admin/tv/<channel_id>/play", methods=["POST"])
@admin_required
def admin_tv_play(channel_id):
    ch = tv_channels.set_active(channel_id)
    if not ch:
        abort(404)
    flash(f"{ch['name']} is the default channel now.", "success")
    return redirect(url_for("admin_tv"))


@app.route("/admin/tv/<channel_id>/rename", methods=["POST"])
@admin_required
def admin_tv_rename(channel_id):
    if not tv_channels.rename(channel_id, request.form.get("name", "")):
        flash("Couldn't rename that channel.", "error")
    return redirect(url_for("admin_tv"))


@app.route("/admin/tv/<channel_id>/guide-id", methods=["POST"])
@admin_required
def admin_tv_guide_id(channel_id):
    if not tv_channels.set_epg_id(channel_id, request.form.get("epg_id", "")):
        abort(404)
    flash("Guide ID saved.", "success")
    return redirect(url_for("admin_tv"))


@app.route("/admin/tv/guide", methods=["POST"])
@admin_required
def admin_tv_guide():
    url = "" if request.form.get("clear") == "1" else request.form.get("epg_url", "")
    try:
        tv_channels.set_epg_url(url)
    except ValueError as exc:
        flash(f"Couldn't save that: {exc}.", "error")
        return redirect(url_for("admin_tv"))
    flash("Guide URL saved. kn0ble.com/tv loads it on the next visit." if url else "Guide removed.", "success")
    return redirect(url_for("admin_tv"))


@app.route("/admin/tv/<channel_id>/delete", methods=["POST"])
@admin_required
def admin_tv_delete(channel_id):
    if tv_channels.delete(channel_id):
        flash("Removed.", "success")
    return redirect(url_for("admin_tv"))


@app.route("/admin/tv/clear", methods=["POST"])
@admin_required
def admin_tv_clear():
    tv_channels.clear()
    flash("All channels removed.", "success")
    return redirect(url_for("admin_tv"))


@app.route("/tv-config-internal.json")
def tv_config_internal():
    """The active channel WITH its URL, for the kn0ble-tv relay container.
    Needs X-TV-Token = TV_PROXY_TOKEN (set the same value on both
    containers). Without the env var set, the route doesn't exist."""
    expected = os.environ.get("TV_PROXY_TOKEN", "")
    sent = request.headers.get("X-TV-Token", "")
    if not expected or not secrets.compare_digest(expected.encode(), sent.encode()):
        abort(404)
    # The relay asks every few seconds while someone watches. With a big
    # list, answer "unchanged" (304) without reading or sending it.
    etag = tv_channels.version()
    if request.headers.get("If-None-Match") == etag:
        resp = app.response_class(status=304)
    else:
        resp = jsonify(tv_channels.internal_config())
    resp.headers["ETag"] = etag
    resp.headers["Cache-Control"] = "no-store"
    return resp


@app.route("/tv-config.json")
def tv_config():
    """Public: the channel that's on TV. Never cached, so switching
    channels at /admin/tv reaches the /tv page on its next check."""
    resp = jsonify(tv_channels.public_config())
    resp.headers["Cache-Control"] = "no-store"
    return resp


# ---------------------------------------------------------------------
# QSL Photo Map -- admin (Josh-only) upload/import, plus the public map.
# ---------------------------------------------------------------------

@app.route("/admin/login", methods=["GET", "POST"])
def admin_login():
    """Two steps, QRZ first: the QSL Photo Map's upload flow needs a
    QRZ session (to look up a new callsign's map location) as often as
    it needs the admin password itself, and discovering that need
    *mid-upload* -- after already getting past the password -- was the
    original annoyance. So if there's no QRZ session yet, that's asked
    for first; only once it's in place (or was already there from an
    earlier /login) does the password step show. Both steps land back
    on `next` when done, and a QRZ session already established via the
    main site's /login skips the QRZ step here entirely."""
    next_url = _safe_redirect(request.values.get("next"), url_for("admin_qso_label"))

    if request.method == "POST" and "qrz_username" in request.form:
        key = qrz_login_attempt(
            request.form.get("qrz_username", ""), request.form.get("qrz_password", "")
        )
        if key is None:
            return render_template("admin_login.html", next=next_url, stage="qrz")
        flash("Logged in to QRZ.", "success")
        # Fall through to the password step below -- no redirect needed,
        # qrz_key_or_none() will now see the session just saved.

    elif request.method == "POST" and "password" in request.form:
        password = request.form.get("password", "")
        if not ADMIN_PASSWORD:
            flash("Admin login isn't configured yet (ADMIN_PASSWORD isn't set on the server).", "error")
            return render_template("admin_login.html", next=next_url, stage="password")
        if not _password_matches(password, ADMIN_PASSWORD):
            flash("Wrong password.", "error")
            return render_template("admin_login.html", next=next_url, stage="password")
        session["is_admin"] = True
        flash("Logged in.", "success")
        return redirect(next_url)

    if not qrz_key_or_none():
        return render_template("admin_login.html", next=next_url, stage="qrz")
    return render_template("admin_login.html", next=next_url, stage="password")


@app.route("/admin/logout", methods=["POST"])
def admin_logout():
    session.pop("is_admin", None)
    flash("Logged out.", "success")
    return redirect(url_for("index"))


# Retired 2026-10-04: "Print Mailing Label" and the admin Raw Address
# Ripper were both superseded by the public Raw Address Ripper (admin
# login already requires a QRZ session, so it works as-is for Josh).
@app.route("/admin/label")
@app.route("/admin/raw-address")
def admin_label_retired():
    return redirect(url_for("raw_address"))


def _parse_int(raw: str | None, default: int) -> int:
    try:
        return int(raw) if raw is not None else default
    except ValueError:
        return default


def _next_free_position(used: set, count: int) -> int | None:
    """The lowest sheet position (1..count) not already in `used` --
    the default a batch "add" form pre-selects, so the common case
    (keep adding, let it fill in order) needs no extra clicks. Returns
    None if every position is already taken (the sheet is full)."""
    for position in range(1, count + 1):
        if position not in used:
            return position
    return None


def _is_local_path(target: object) -> bool:
    """True for a same-origin path. Rejects absolute URLs, protocol-
    relative URLs (`//host`), and backslash forms (`/\\host`) that
    browsers treat the same way. Also rejects control characters, which
    would be a response-splitting trick in a Location header."""
    if not isinstance(target, str) or not target:
        return False
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in target):
        return False
    if "\\" in target:
        return False
    if not target.startswith("/") or target.startswith("//"):
        return False
    parsed = urlparse(target)
    return not parsed.scheme and not parsed.netloc


def _safe_redirect(target: object, fallback: str) -> str:
    if isinstance(target, str) and _is_local_path(target):
        return target
    return fallback


def _safe_next(fallback: str) -> str:
    """Where a batch add/remove/clear form should redirect back to.
    Every such form's default target is its own page (`fallback`,
    already a same-app url_for(...) result) -- but the browse-by-DXCC
    page also points these same forms at itself via a hidden `next`
    field, so adding/removing from there doesn't bounce Josh away.
    Only a same-app path is trusted; see _is_local_path()."""
    return _safe_redirect(request.form.get("next", ""), fallback)


def _sync_timeout(started_at: float, cap: float) -> float | None:
    """Seconds to give the next QRZ call, or None if there isn't time
    to start one and still finish inside QRZ_SYNC_HARD_LIMIT_SECONDS."""
    remaining = QRZ_SYNC_HARD_LIMIT_SECONDS - (time.monotonic() - started_at)
    if remaining < 2:
        return None
    return max(1.0, min(cap, remaining - 1))


def _password_matches(provided: str, expected: str) -> bool:
    """Constant-time compare that accepts non-ASCII passwords.

    secrets.compare_digest rejects non-ASCII *str* with TypeError (and
    that 500'd admin login). Comparing the UTF-8 bytes keeps the
    constant-time check and treats any encoding failure as a mismatch."""
    try:
        return secrets.compare_digest(provided.encode("utf-8"), expected.encode("utf-8"))
    except Exception:
        return False


@app.route("/admin/qso-label")
@admin_required
def admin_qso_label():
    """QSO Labels -- the one page for printing labels of Josh's own
    logged QSOs (callsign, UTC date/time, and a details grid of
    band/mode/freq/grid/RST, on an Avery 5163/8163 2"x4" sheet).

    Merged 2026-10-04 from the old single-callsign "Print QSO Label"
    page and the "Browse by DXCC Entity" list: one table of the log,
    filterable by callsign (substring) and/or DXCC entity, with
    checkbox multi-select into the batch, a per-row "Preview" (which
    also allows a hand-picked sheet position), and a per-row "Address"
    button that drops that station into the ADIF Address Extractor batch.

    The log itself comes from photomap_store -- filled by "Sync from
    QRZ" or an ADIF upload on the log page (admin_log())."""
    callsign = request.args.get("callsign", "").strip().upper()
    entity = request.args.get("entity", "")
    qso_key = request.args.get("qso_key", "")
    position = labels.clamp_qso_position(_parse_int(request.args.get("position"), default=1))

    qso = None
    rows = []
    entities = []
    total = 0
    sync_state = {}
    card_nudge = {"nudge_x": 0.0, "nudge_y": 0.0}
    try:
        entities = photomap_store.list_dxcc_entities()
        rows = photomap_store.list_all_my_qsos(dxcc_entity=entity, callsign=callsign)
        total = photomap_store.count_my_qsos()
        sync_state = photomap_store.qrz_sync_state()
        card_nudge = photomap_store.card_print_settings()
        if qso_key:
            qso = photomap_store.get_my_qso(_parse_int(qso_key, default=0))
            if qso is None:
                flash("That logged QSO couldn't be found -- pick it again.", "error")
    except S3Error as exc:
        flash(s3_config_hint(exc), "error")

    show = _parse_int(request.args.get("show"), default=0)
    if show in QSO_TABLE_SHOW_OPTIONS:
        session["qso_table_show"] = show
    else:
        show = session.get("qso_table_show")
        if show not in QSO_TABLE_SHOW_OPTIONS:
            show = QSO_TABLE_ROW_CAP
    shown_rows = rows[:show]
    self_url = url_for(
        "admin_qso_label", callsign=callsign or None, entity=entity or None
    )

    batch = session.get("qso_batch", [])
    batch_used_positions = {b["position"] for b in batch}
    address_batch = session.get("public_raw_batch", [])
    return render_template(
        "admin_qso_label.html",
        callsign=callsign,
        entity=entity,
        entities=entities,
        rows=shown_rows,
        row_count=len(rows),
        row_cap=show,
        show_options=QSO_TABLE_SHOW_OPTIONS,
        total_qsos=total,
        sync_state=sync_state,
        logbook_configured=bool(QRZ_LOGBOOK_API_KEY),
        self_url=self_url,
        position=position,
        label_count=labels.QSO_LABEL_COUNT,
        qso=qso,
        qso_fields=labels.qso_label_fields(qso) if qso else None,
        batch=batch,
        batch_full=len(batch) >= labels.QSO_LABEL_COUNT,
        next_batch_position=_next_free_position(batch_used_positions, labels.QSO_LABEL_COUNT),
        address_batch_count=len(address_batch),
        mailing_label_count=labels.MAILING_LABEL_COUNT,
        has_qrz_session=bool(qrz_key_or_none()),
        card_nudge=card_nudge,
        card_nudge_max=labels.CARD_NUDGE_MAX,
    )


@app.route("/admin/qso-label/pdf")
@admin_required
def admin_qso_label_pdf():
    qso_key = request.args.get("qso_key", "")
    position = labels.clamp_qso_position(_parse_int(request.args.get("position"), default=1))
    if not qso_key:
        abort(400)

    qso_id = _parse_int(qso_key, default=0)
    try:
        qso = photomap_store.get_my_qso(qso_id) if qso_id else None
    except S3Error:
        abort(502)
    if qso is None:
        abort(404)

    pdf_bytes = labels.generate_qso_label_pdf(qso, position)
    filename = f"qso-label-{qso['callsign']}-{qso.get('qso_date', '')}.pdf"
    return Response(
        pdf_bytes,
        mimetype="application/pdf",
        headers={"Content-Disposition": f"attachment; filename={filename}"},
    )


@app.route("/admin/qso-label/batch/add", methods=["POST"])
@admin_required
def admin_qso_label_batch_add():
    """Add one QSO label to the running batch (see admin_qso_label()
    above) at a Josh-chosen position. Only `qso_id`/`position` plus
    `callsign`/`qso_date` (for display) are kept in the session --
    admin_qso_label_batch_pdf() below re-reads the full record fresh
    from photomap_store at print time."""
    qso_id = _parse_int(request.form.get("qso_id"), default=0)
    position = labels.clamp_qso_position(_parse_int(request.form.get("position"), default=1))
    callsign = request.form.get("callsign", "").strip().upper()
    redirect_to = _safe_next(url_for("admin_qso_label", callsign=callsign))

    try:
        qso = photomap_store.get_my_qso(qso_id) if qso_id else None
    except S3Error as exc:
        flash(s3_config_hint(exc), "error")
        return redirect(redirect_to)
    if qso is None:
        flash("Couldn't find that QSO to add -- try picking it again.", "error")
        return redirect(redirect_to)

    batch = session.get("qso_batch", [])
    if len(batch) >= labels.QSO_LABEL_COUNT:
        flash(
            f"That sheet is full ({labels.QSO_LABEL_COUNT} of "
            f"{labels.QSO_LABEL_COUNT} positions used) -- remove one, or "
            "download/clear the batch first.",
            "error",
        )
    elif any(b["position"] == position for b in batch):
        flash(
            f"Position {position} is already used in this batch -- pick a "
            "different position, or remove that item first.",
            "error",
        )
    else:
        batch.append({
            "qso_id": qso_id,
            "position": position,
            "callsign": qso["callsign"],
            "qso_date": qso.get("qso_date", ""),
        })
        session["qso_batch"] = batch
        flash(f"Added {qso['callsign']} ({qso.get('qso_date', '')}) at position {position}.", "success")

    return redirect(redirect_to)


@app.route("/admin/qso-label/batch/add-selected", methods=["POST"])
@admin_required
def admin_qso_label_batch_add_selected():
    """Add every checked QSO from the matches table on admin_qso_label()
    to the running batch in one action, instead of picking a position
    and submitting one at a time for each -- the common case when one
    callsign has several logged QSOs and Josh wants more than one of
    them on the sheet. Positions are auto-assigned in order via
    _next_free_position(); for manual control over which exact
    position one QSO lands on, click "Select" to preview it and add it
    from there instead (unchanged).

    All-or-nothing: if there isn't room for every newly-checked (not
    already-batched) QSO, nothing is added, so a partial batch never
    gets built by surprise."""
    raw_ids = request.form.getlist("qso_id")
    callsign = request.form.get("callsign", "").strip().upper()
    redirect_to = _safe_next(url_for("admin_qso_label", callsign=callsign))

    if not raw_ids:
        flash("Check at least one QSO to add, then try again.", "error")
        return redirect(redirect_to)

    batch = session.get("qso_batch", [])
    used_positions = {b["position"] for b in batch}
    already_batched_ids = {b["qso_id"] for b in batch}

    seen = set()
    qso_ids = []
    for raw in raw_ids:
        qso_id = _parse_int(raw, default=0)
        if qso_id and qso_id not in seen:
            seen.add(qso_id)
            qso_ids.append(qso_id)

    to_add = []  # list of (qso_id, qso dict)
    skipped_already_batched = 0
    not_found = 0
    for qso_id in qso_ids:
        if qso_id in already_batched_ids:
            skipped_already_batched += 1
            continue
        try:
            qso = photomap_store.get_my_qso(qso_id)
        except S3Error as exc:
            flash(s3_config_hint(exc), "error")
            return redirect(redirect_to)
        if qso is None:
            not_found += 1
            continue
        to_add.append((qso_id, qso))

    if not to_add:
        if skipped_already_batched and not not_found:
            flash("Every QSO you checked is already in the batch.", "error")
        else:
            flash("Couldn't find any of the checked QSOs -- try again.", "error")
        return redirect(redirect_to)

    free_slots = labels.QSO_LABEL_COUNT - len(batch)
    if len(to_add) > free_slots:
        flash(
            f"You checked {len(to_add)} new QSO{'s' if len(to_add) != 1 else ''}, "
            f"but only {free_slots} position{'s' if free_slots != 1 else ''} "
            f"{'are' if free_slots != 1 else 'is'} free on this sheet -- remove "
            "some from the batch, or check fewer, and try again. Nothing was added.",
            "error",
        )
        return redirect(redirect_to)

    for qso_id, qso in to_add:
        position = _next_free_position(used_positions, labels.QSO_LABEL_COUNT)
        used_positions.add(position)
        batch.append({
            "qso_id": qso_id,
            "position": position,
            "callsign": qso["callsign"],
            "qso_date": qso.get("qso_date", ""),
        })
    session["qso_batch"] = batch

    parts = [f"Added {len(to_add)} QSO{'s' if len(to_add) != 1 else ''} to the batch."]
    if skipped_already_batched:
        parts.append(f"{skipped_already_batched} already in the batch, skipped.")
    if not_found:
        parts.append(f"{not_found} couldn't be found, skipped.")
    flash(" ".join(parts), "success")

    return redirect(redirect_to)


@app.route("/admin/qso-label/batch/remove", methods=["POST"])
@admin_required
def admin_qso_label_batch_remove():
    position = _parse_int(request.form.get("position"), default=0)
    batch = session.get("qso_batch", [])
    session["qso_batch"] = [b for b in batch if b["position"] != position]
    return redirect(_safe_next(url_for("admin_qso_label")))


@app.route("/admin/qso-label/batch/clear", methods=["POST"])
@admin_required
def admin_qso_label_batch_clear():
    session.pop("qso_batch", None)
    return redirect(_safe_next(url_for("admin_qso_label")))


@app.route("/admin/qso-label/batch/pdf")
@admin_required
def admin_qso_label_batch_pdf():
    """One combined PDF with every QSO currently in the batch, each at
    its own chosen position -- everything else on the sheet left blank,
    same as the single-label PDF. Re-reads each QSO fresh from
    photomap_store (the session only ever kept the id/position)."""
    batch = session.get("qso_batch", [])
    if not batch:
        abort(400)

    items = []
    dropped = 0
    for entry in batch:
        try:
            qso = photomap_store.get_my_qso(entry["qso_id"])
        except S3Error:
            abort(502)
        if qso is None:
            dropped += 1
            continue
        items.append((qso, entry["position"]))

    if not items:
        abort(404)

    if dropped:
        flash(f"Skipped {dropped} item(s) in this print -- no longer found in your imported log.", "error")

    pdf_bytes = labels.generate_qso_batch_pdf(items)
    filename = f"qso-labels-batch-{date.today().isoformat()}.pdf"
    return Response(
        pdf_bytes,
        mimetype="application/pdf",
        headers={"Content-Disposition": f"attachment; filename={filename}"},
    )


def _card_nudge() -> tuple[float, float]:
    """Saved printer nudge for card printing; a `nudge_x`/`nudge_y`
    query param overrides it for one download (handy for a quick test)."""
    try:
        saved = photomap_store.card_print_settings()
    except S3Error:
        saved = {"nudge_x": 0.0, "nudge_y": 0.0}
    nx = request.args.get("nudge_x")
    ny = request.args.get("nudge_y")
    return (
        labels.clamp_card_nudge(nx if nx is not None else saved["nudge_x"]),
        labels.clamp_card_nudge(ny if ny is not None else saved["nudge_y"]),
    )


def _card_pdf_response(qsos: list[dict], filename_stem: str) -> Response:
    proof = request.args.get("proof") == "1"
    nudge_x, nudge_y = _card_nudge()
    pdf_bytes = labels.generate_qso_card_pdf(qsos, nudge_x, nudge_y, proof=proof)
    filename = f"{filename_stem}{'-proof' if proof else ''}.pdf"
    # Proofs open inline (look, don't print); real prints download.
    disposition = "inline" if proof else "attachment"
    return Response(
        pdf_bytes,
        mimetype="application/pdf",
        headers={"Content-Disposition": f"{disposition}; filename={filename}"},
    )


@app.route("/admin/qso-label/card-pdf")
@admin_required
def admin_qso_card_pdf():
    """One QSO printed straight onto the QSL card: a 6"x4" page with the
    details grid in the card's blank lower-left area. `proof=1` draws
    the scanned card back underneath instead, for checking placement."""
    qso_id = _parse_int(request.args.get("qso_key"), default=0)
    if not qso_id:
        abort(400)
    try:
        qso = photomap_store.get_my_qso(qso_id)
    except S3Error:
        abort(502)
    if qso is None:
        abort(404)
    return _card_pdf_response([qso], f"qsl-card-{qso['callsign']}-{qso.get('qso_date', '')}")


@app.route("/admin/qso-label/batch/card-pdf")
@admin_required
def admin_qso_batch_card_pdf():
    """Every QSO in the batch, one 6"x4" card page each, in sheet-position
    order (so the stack of cards matches the batch list)."""
    batch = session.get("qso_batch", [])
    if not batch:
        abort(400)
    qsos = []
    for entry in sorted(batch, key=lambda b: b["position"]):
        try:
            qso = photomap_store.get_my_qso(entry["qso_id"])
        except S3Error:
            abort(502)
        if qso is not None:
            qsos.append(qso)
    if not qsos:
        abort(404)
    return _card_pdf_response(qsos, f"qsl-cards-batch-{date.today().isoformat()}")


@app.route("/admin/qso-label/card-settings", methods=["POST"])
@admin_required
def admin_qso_card_settings():
    """Save the printer nudge used for every card print from now on."""
    nudge_x = labels.clamp_card_nudge(request.form.get("nudge_x", "0"))
    nudge_y = labels.clamp_card_nudge(request.form.get("nudge_y", "0"))
    try:
        photomap_store.save_card_print_settings(nudge_x, nudge_y)
        flash(f'Card alignment saved: {nudge_x:+.2f}" right, {nudge_y:+.2f}" down.', "success")
    except S3Error as exc:
        flash(s3_config_hint(exc), "error")
    return redirect(_safe_next(url_for("admin_qso_label")))


@app.route("/admin/qso-map")
@admin_required
def admin_qso_map():
    """QSO Map -- a world map of the log by DXCC entity. Click a country
    (or an island's dot) to list its QSOs, check some, and add them to
    the same QSO-label batch QSO Labels uses. Map data and entity
    matching live in qso_map.py; the batch routes are QSO Labels' own,
    pointed back here with `next`.

    `area` / `key` (optional) reopen a panel -- the add-to-batch forms
    redirect back with them so the list stays open after adding."""
    area = request.args.get("area", "")
    key = request.args.get("key", "")
    summary = {"areas": {}, "dots": [], "unplaced": [], "worked": 0, "total": 0, "qsos": 0}
    try:
        summary = qso_map.summary(photomap_store.list_all_my_qsos())
    except S3Error as exc:
        flash(s3_config_hint(exc), "error")

    batch = session.get("qso_batch", [])
    return render_template(
        "admin_qso_map.html",
        summary=summary,
        open_area=area if area in summary["areas"] else "",
        open_key=key,
        batch=batch,
        batch_ids=[b["qso_id"] for b in batch],
        batch_full=len(batch) >= labels.QSO_LABEL_COUNT,
        label_count=labels.QSO_LABEL_COUNT,
        has_qrz_session=bool(qrz_key_or_none()),
    )


@app.route("/admin/qso-map/api/area")
@admin_required
def admin_qso_map_api_area():
    """QSOs for one map area (`area` = polygon group id) or one entity
    (`key` = cty entity name, or "?<stored name>" for an unplaced one),
    grouped by entity, newest first."""
    area = request.args.get("area", "")
    key = request.args.get("key", "")
    if area:
        keys = qso_map.area_entities(area)
    elif key:
        keys = [key]
    else:
        return {"groups": []}, 400
    try:
        rows = photomap_store.list_all_my_qsos()
    except S3Error as exc:
        logger.warning("QSO map S3 error: %s", exc)
        return {"groups": [], "error": "Couldn't read your log from S3."}, 502

    found = qso_map.qsos_for_keys(rows, set(keys))
    fields = ("id", "callsign", "qso_date", "time_on", "band", "mode")
    groups = [
        {
            "key": k,
            "name": (k[1:] or "(no entity recorded)") if k.startswith("?") else k,
            "qsos": [{f: q.get(f) or "" for f in fields} for q in found[k]],
        }
        for k in keys
    ]
    groups.sort(key=lambda g: -len(g["qsos"]))
    return {"groups": groups}


# Merged into admin_qso_label() above on 2026-10-04 -- keep the old
# browse-by-DXCC URL (filters included) working.
@app.route("/admin/qsos")
@admin_required
def admin_qsos():
    return redirect(url_for(
        "admin_qso_label",
        entity=request.args.get("entity") or None,
        callsign=request.args.get("callsign") or None,
    ))


# /admin/log is listed second so url_for("admin_log") builds that path.
# Flask builds with the first rule registered, and the decorator closest
# to the function runs first. The older import URL stays as an alias.
@app.route("/admin/photomap/import-adif", methods=["GET", "POST"])
@app.route("/admin/log", methods=["GET", "POST"])
@admin_required
def admin_log():
    """Josh's own log, as the app sees it -- the data behind QSO Labels
    and the card-upload page's QSO auto-fill. Two ways to fill it, both
    landing in the same photomap_store rows (deduplicated, so using both
    is safe): "Sync from QRZ" (admin_log_sync() below) or uploading an
    ADIF export here (POST)."""
    if request.method == "POST":
        file = request.files.get("adif_file")
        if not file or not file.filename:
            flash("Choose an ADIF (.adi) file to upload.", "error")
            return redirect(url_for("admin_log", section="import"))
        try:
            text = file.read().decode("utf-8", errors="ignore")
        except Exception:
            flash("Couldn't read that file.", "error")
            return redirect(url_for("admin_log", section="import"))

        qsos = parse_adif(text)
        try:
            added, backfilled = photomap_store.import_my_qsos(qsos)
        except S3Error as exc:
            flash(s3_config_hint(exc), "error")
            return redirect(url_for("admin_log", section="import"))
        message = f"Imported {added} new QSO record(s) ({len(qsos)} found in the file)."
        if backfilled:
            message += f" Filled in missing details on {backfilled} already-imported record(s)."
        flash(message, "success")
        return redirect(url_for("admin_log", section="import"))

    # The retired import URL still lands on the import task.
    section = "import" if request.path.rstrip("/").endswith("import-adif") else None
    return _render_log_page(section=section)


def _log_section(requested, *, missing_report=None) -> str:
    if requested in LOG_SECTIONS:
        return requested
    if missing_report:
        return "missing"
    return "sync"


def _render_log_page(**extra):
    section = extra.pop("section", None) or request.args.get("section")
    section = _log_section(section, missing_report=extra.get("missing_report"))
    try:
        qso_count = photomap_store.count_my_qsos()
        sync_state = photomap_store.qrz_sync_state()
        newest = photomap_store.newest_qso_date()
    except S3Error as exc:
        flash(s3_config_hint(exc), "error")
        qso_count, sync_state, newest = 0, {}, ""
    return render_template(
        "admin_log.html",
        qso_count=qso_count,
        sync_state=sync_state,
        logbook_configured=bool(QRZ_LOGBOOK_API_KEY),
        newest_qso_date=f"{newest[:4]}-{newest[4:6]}-{newest[6:]}" if newest else "",
        section=section,
        **extra,
    )


# How many missing QSOs the diagnostic will fetch and show in one go.
MISSING_QSO_REPORT_CAP = 200


@app.route("/admin/log/missing", methods=["POST"])
@admin_required
def admin_log_missing():
    """Find exactly which QRZ Logbook entries this log doesn't account
    for: list every QRZ log id (TYPE:LOGIDS, no QSO data), subtract the
    ids already attached to rows (or recorded as QRZ-side duplicates),
    fetch just the leftovers by id, and show what an import would do
    with each. With `import=1`, imports the ones that are new and records the ones
    that are a second QRZ copy of a contact already here (those used to
    stay "missing" forever, because this path never passed qrz_dupes).
    Read-only otherwise."""
    if not QRZ_LOGBOOK_API_KEY:
        flash("QRZ sync isn't set up yet (QRZ_LOGBOOK_API_KEY).", "error")
        return redirect(url_for("admin_log"))
    started_at = time.monotonic()
    report = {"error": None, "truncated": False}
    try:
        timeout = _sync_timeout(started_at, 20)
        if timeout is None:
            report["error"] = "Not enough time left to ask QRZ. Try again."
            return _render_log_page(missing_report=report)
        qrz_ids = fetch_all_logids(QRZ_LOGBOOK_API_KEY, timeout=timeout)
        have = photomap_store.stored_qrz_logids()
        missing_ids = sorted(i for i in set(qrz_ids) if str(i) not in have)
        report.update(qrz_listed=len(set(qrz_ids)), accounted=len(have & {str(i) for i in qrz_ids}),
                      missing_count=len(missing_ids))
        shown = missing_ids[:MISSING_QSO_REPORT_CAP]
        if shown:
            adif_text, requested = fetch_by_logids(
                QRZ_LOGBOOK_API_KEY,
                shown,
                timeout=20,
                deadline=started_at + QRZ_SYNC_HARD_LIMIT_SECONDS,
            )
        else:
            adif_text, requested = "", 0
        if requested < len(shown):
            report["truncated"] = True
            shown = shown[:requested]
        qsos = parse_adif(adif_text) if adif_text else []
        report["sent"] = adif_text.lower().count("<eor>") if adif_text else 0
        report["rows"] = photomap_store.explain_qsos(qsos)
        returned = {str(r["logid"]) for r in report["rows"]}
        report["not_returned"] = [i for i in shown if str(i) not in returned]
        if request.form.get("import") == "1" and qsos:
            dupes = set(photomap_store.qrz_sync_state().get("qrz_dupe_logids") or [])
            before = set(dupes)
            added, backfilled = photomap_store.import_my_qsos(qsos, dupes)
            if dupes != before:
                photomap_store.save_qrz_sync_state({"qrz_dupe_logids": sorted(dupes)})
            marked = len(dupes - before)
            bits = []
            if added:
                bits.append(f"Imported {added} new QSO(s)")
            if marked:
                bits.append(f"marked {marked} as QRZ duplicates")
            if backfilled:
                bits.append(f"filled in {backfilled} already here")
            if bits:
                text = ", ".join(bits)
                flash(text[0].upper() + text[1:] + ".", "success")
            else:
                flash("Imported 0 of the missing QSOs.", "error")
            return redirect(url_for("admin_log"))
    except QrzError as exc:
        report["error"] = str(exc)
    except S3Error as exc:
        report["error"] = s3_config_hint(exc)
    except Exception as exc:
        logger.warning("Missing-QSO check failed: %s", exc)
        report["error"] = f"Couldn't complete the check ({exc.__class__.__name__}). Try again in a moment."
    return _render_log_page(missing_report=report, section="missing")


@app.route("/admin/log/sync", methods=["POST"])
@admin_required
def admin_log_sync():
    """Pull Josh's QRZ Logbook into the app's log store, 250 QSOs per
    request to QRZ, resuming from the saved AFTERLOGID cursor (so the
    first sync walks the whole logbook and later ones only fetch new
    QSOs). `full=1` restarts from the beginning -- useful once, to tag
    already-imported ADIF rows with their QRZ log ids, or if something
    looks off. Stops starting new pages after QRZ_SYNC_TIME_BUDGET_SECONDS
    and says so; the cursor is saved after every page, so pressing Sync
    again carries on exactly where it stopped."""
    redirect_to = _safe_next(url_for("admin_log"))
    if not QRZ_LOGBOOK_API_KEY:
        flash(
            "QRZ sync isn't set up yet: add QRZ_LOGBOOK_API_KEY to the "
            "server's .env file (QRZ.com -> Logbook -> Settings -> API key).",
            "error",
        )
        return redirect(redirect_to)

    try:
        state = photomap_store.qrz_sync_state()
    except S3Error as exc:
        flash(s3_config_hint(exc), "error")
        return redirect(redirect_to)

    full = request.form.get("full") == "1"
    since = until = None
    mode = "incremental"
    if full:
        cursor = 0
        mode = "full"
    elif not state.get("caught_up") and state.get("mode") == "full":
        # Carry on an unfinished "Re-sync everything" walk where it stopped.
        cursor = int(state.get("next_logid") or 0)
        mode = "full"
    elif state.get("caught_up") or state.get("mode") == "incremental":
        # Normal incremental sync, or one that stopped partway (time
        # budget, a QRZ error, or the worker being killed). Resume the
        # AFTERLOGID cursor with no date window. Treating a partial
        # incremental as a first sync used to open a window from the
        # newest stored date, then jump the cursor past anything QRZ
        # received in between with an older QSO date.
        cursor = int(state.get("next_logid") or 0)
        mode = "incremental"
    else:
        # First sync (or an unfinished date-window one): if the log
        # already holds an ADIF import, don't walk the whole QRZ logbook
        # -- only ask for QSOs dated from the newest one already here
        # (minus a day of overlap; duplicates are skipped anyway). Once
        # this catches up, later syncs switch to plain AFTERLOGID paging
        # above.
        today_iso = date.today().isoformat()
        saved_since = state.get("since") or ""
        # A saved window that starts in the future never matches anything
        # and used to freeze every later sync on that same window.
        since = saved_since if saved_since and saved_since <= today_iso else None
        if not since:
            try:
                newest = photomap_store.newest_qso_date()
            except S3Error as exc:
                flash(s3_config_hint(exc), "error")
                return redirect(redirect_to)
            if newest:
                since = (datetime.strptime(newest, "%Y%m%d").date() - timedelta(days=1)).isoformat()
        until = (date.today() + timedelta(days=2)).isoformat() if since else None
        # A window that wasn't saved with the cursor means the cursor came
        # from an old whole-logbook walk -- restart paging inside the window.
        cursor = int(state.get("next_logid") or 0) if state.get("since") == since else 0
        mode = "window"
    started_at = time.monotonic()
    pages = fetched = added = backfilled = 0
    unparsed = 0
    caught_up = False
    error = None
    # QRZ log ids that turned out to be a second QRZ entry for a contact
    # already held here. Accumulated across the presses of a full re-read
    # (a fresh full re-read starts the tally over).
    qrz_dupes = set() if full else set(state.get("qrz_dupe_logids") or [])

    while True:
        if pages and time.monotonic() - started_at > QRZ_SYNC_TIME_BUDGET_SECONDS:
            break
        page_timeout = _sync_timeout(started_at, 12)
        if page_timeout is None:
            break
        try:
            adif_text = fetch_log_page(
                QRZ_LOGBOOK_API_KEY, cursor, timeout=page_timeout, since=since, until=until
            )
        except QrzError as exc:
            error = str(exc)
            break
        except Exception as exc:  # network trouble, timeouts, non-200s
            logger.warning("QRZ Logbook sync request failed: %s", exc)
            error = "Couldn't reach QRZ's Logbook API right now. Try again in a moment."
            break

        qsos = parse_adif(adif_text) if adif_text else []
        # How many records QRZ actually *sent* -- not how many parsed. A
        # record that fails to parse must never make a full page look short
        # (which would end the sync early, believing it reached the end).
        sent = adif_text.lower().count("<eor>") if adif_text else 0
        unparsed += max(0, sent - len(qsos))
        pages += 1
        if sent and not qsos:
            # QRZ sent records and none of them parsed. Marking this
            # caught up (the old behavior) would leave the cursor where
            # it is and never retry the page.
            logger.warning(
                "QRZ sync: page at AFTERLOGID %s returned %d record(s) and none of them parsed",
                cursor, sent,
            )
            error = (
                "QRZ returned a page of records that couldn't be read, so the sync "
                "stopped instead of skipping past them. The callsign and log id, "
                "when the record had them, are in the server logs."
            )
            break
        if not qsos:
            caught_up = True
            break

        if since:
            # Guard: if QRZ ignored the date window, most of this page will
            # predate it -- stop instead of walking thousands of old QSOs.
            floor = since.replace("-", "")
            too_old = sum(1 for q in qsos if (q.fields.get("qso_date") or "99999999") < floor)
            if too_old > len(qsos) // 2:
                error = (
                    f"QRZ didn't apply the date filter (got QSOs older than {since}), "
                    "so the sync stopped rather than download your whole logbook."
                )
                break

        logids = [_parse_int(q.fields.get("app_qrzlog_logid"), default=0) for q in qsos]
        if not any(logids):
            error = "QRZ returned QSOs without log ids, so the sync can't page past them."
            break
        try:
            a, b = photomap_store.import_my_qsos(qsos, qrz_dupes)
        except S3Error as exc:
            error = s3_config_hint(exc)
            break
        added += a
        backfilled += b
        fetched += len(qsos)
        cursor = max(logids) + 1
        try:
            photomap_store.save_qrz_sync_state({
                "next_logid": cursor,
                "last_sync": time.time(),
                "caught_up": False,
                "since": since,
                "mode": mode,
                "qrz_dupe_logids": sorted(qrz_dupes),
            })
        except S3Error as exc:
            error = s3_config_hint(exc)
            break
        if sent < LOG_PAGE_SIZE:
            caught_up = True
            break

    # Safety net for an incremental sync: QRZ's docs never promise log
    # ids only increase, and a QSO with an id below the saved cursor
    # would be skipped forever. So once caught up, also re-read the last
    # few days by date (normally one small request; duplicates skipped).
    recent_added = 0
    if caught_up and not error and mode == "incremental":
        recent_since = (date.today() - timedelta(days=QRZ_SYNC_RECENT_DAYS)).isoformat()
        recent_until = (date.today() + timedelta(days=2)).isoformat()
        recent_cursor = 0
        try:
            for _ in range(4):  # a few pages at most -- days, not the whole log
                page_timeout = _sync_timeout(started_at, 12)
                if page_timeout is None:
                    break
                adif_text = fetch_log_page(
                    QRZ_LOGBOOK_API_KEY, recent_cursor, timeout=page_timeout,
                    since=recent_since, until=recent_until,
                )
                qsos = parse_adif(adif_text) if adif_text else []
                sent = adif_text.lower().count("<eor>") if adif_text else 0
                unparsed += max(0, sent - len(qsos))
                if sent and not qsos:
                    logger.warning(
                        "QRZ recent-days recheck: %d record(s) failed to parse", sent
                    )
                    break
                if not qsos:
                    break
                a_, b_ = photomap_store.import_my_qsos(qsos, qrz_dupes)
                recent_added += a_
                added += a_
                backfilled += b_
                fetched += len(qsos)
                ids = [_parse_int(q.fields.get("app_qrzlog_logid"), default=0) for q in qsos]
                if sent < LOG_PAGE_SIZE or not any(ids):
                    break
                recent_cursor = max(ids) + 1
        except (QrzError, S3Error) as exc:
            logger.warning("QRZ recent-days recheck failed: %s", exc)
        except Exception as exc:
            logger.warning("QRZ recent-days recheck failed: %s", exc)

    # QRZ's own count, so the page can say whether the two actually match.
    qrz_total = None
    status_timeout = None if error else _sync_timeout(started_at, 10)
    if status_timeout is not None:
        try:
            qrz_total = status_total_qsos(fetch_status(QRZ_LOGBOOK_API_KEY, timeout=status_timeout))
        except Exception as exc:
            logger.warning("QRZ Logbook STATUS failed: %s", exc)
    if qrz_total is not None:
        try:
            photomap_store.save_qrz_sync_state({"qrz_total": qrz_total, "qrz_total_at": time.time()})
        except S3Error:
            pass

    if caught_up:
        try:
            # A date-window sync that found nothing new has no log id to
            # resume from -- keep the window (cheap to re-ask) rather than
            # marking caught up at cursor 0, which would mean a whole-
            # logbook walk next time.
            no_anchor = since is not None and cursor == 0
            photomap_store.save_qrz_sync_state({
                "next_logid": cursor,
                "last_sync": time.time(),
                "caught_up": not no_anchor,
                "since": since if no_anchor else None,
                "mode": None,
                "qrz_dupe_logids": sorted(qrz_dupes),
            })
        except S3Error as exc:
            error = error or s3_config_hint(exc)

    parts = [f"Fetched {fetched} QSO(s) from QRZ: {added} new"]
    if backfilled:
        parts[0] += f", {backfilled} already-logged ones filled in"
    parts[0] += "."
    if recent_added:
        parts.append(f"({recent_added} of those turned up only in the recent-days recheck.)")
    if caught_up and not error:
        parts.append("Up to date with your QRZ Logbook.")
    elif not error:
        parts.append(
            "Stopped partway to stay under the server's time limit -- press Sync again to keep going"
            + (
                " (it picks up the full re-read where it left off)."
                if mode == "full"
                else " (it keeps the same place in the log, including older-dated QSOs)."
            )
        )
    if unparsed:
        logger.warning("QRZ sync: %d record(s) failed to parse", unparsed)
        if not error:
            parts.append(
                f"{unparsed} record(s) from QRZ couldn't be read and were skipped (see the server logs)."
            )
    if caught_up and not error and qrz_total is not None:
        try:
            here = photomap_store.count_my_qsos()
        except S3Error:
            here = None
        if here is not None and here + len(qrz_dupes) < qrz_total:
            parts.append(
                f"QRZ's STATUS reports {qrz_total} QSOs; this log has {here}"
                + (f" plus {len(qrz_dupes)} QRZ duplicate ids" if qrz_dupes else "")
                + ". Open Find missing QSOs on the Logbook page for the exact gap -- that STATUS total "
                "can include entries the id list doesn't return, and this log can "
                "include ADIF contacts that were never uploaded to QRZ."
            )
    if error:
        parts.append(error)
    flash(" ".join(parts), "error" if error else "success")
    return redirect(redirect_to)


@app.route("/admin/photomap/api/qsos")
@admin_required
def admin_photomap_api_qsos():
    """JSON list of Josh's logged QSOs for one callsign, used by the
    upload form's JS to offer auto-filling date/band/mode/freq/RST."""
    callsign = request.args.get("callsign", "").strip().upper()
    if not callsign:
        return {"qsos": []}
    try:
        rows = photomap_store.find_my_qsos(callsign)
    except S3Error as exc:
        logger.warning("QSL Photo Map S3 error: %s", exc)
        return {"qsos": [], "error": str(exc)}
    return {"qsos": [dict(r) for r in rows]}


@app.route("/admin/photomap/upload", methods=["GET", "POST"])
@admin_required
def admin_photomap_upload():
    if request.method == "POST":
        callsign = request.form.get("callsign", "").strip().upper()
        if not callsign:
            flash("Enter a callsign.", "error")
            return redirect(url_for("admin_photomap_upload"))

        files = [f for f in request.files.getlist("images") if f and f.filename]
        if not files:
            flash("Choose at least one photo of the card front.", "error")
            return redirect(url_for("admin_photomap_upload", callsign=callsign))

        qso_date = request.form.get("qso_date", "").strip()
        band = request.form.get("band", "").strip().upper()
        mode = request.form.get("mode", "").strip().upper()
        freq = request.form.get("freq", "").strip()
        rst_sent = request.form.get("rst_sent", "").strip()
        rst_rcvd = request.form.get("rst_rcvd", "").strip()
        note = request.form.get("note", "").strip()

        # Location is cached per callsign so a repeat upload for the
        # same station doesn't re-hit QRZ. The admin needs a QRZ
        # session to populate it the first time -- the same login used
        # everywhere else in the app (see /login).
        try:
            location = photomap_store.get_callsign_location(callsign)
        except S3Error as exc:
            flash(s3_config_hint(exc), "error")
            return redirect(url_for("admin_photomap_upload", callsign=callsign))

        if location is None:
            key = qrz_key_or_none()
            if not key:
                flash(f"Log in with QRZ so {callsign}'s location can be looked up, then try again.", "error")
                return redirect(
                    url_for("admin_login", next=url_for("admin_photomap_upload", callsign=callsign))
                )
            try:
                loc = lookup_location(key, callsign)
            except QrzError as exc:
                flash(f"QRZ lookup failed: {exc}", "error")
                return redirect(url_for("admin_photomap_upload", callsign=callsign))
            except Exception:
                flash("Couldn't reach QRZ right now. Try again in a moment.", "error")
                return redirect(url_for("admin_photomap_upload", callsign=callsign))
            try:
                photomap_store.save_callsign_location(loc)
                location = photomap_store.get_callsign_location(callsign)
            except S3Error as exc:
                flash(s3_config_hint(exc), "error")
                return redirect(url_for("admin_photomap_upload", callsign=callsign))

        try:
            card_id = photomap_store.add_photo_card(callsign, qso_date, band, mode, freq, rst_sent, rst_rcvd, note)
        except S3Error as exc:
            flash(s3_config_hint(exc), "error")
            return redirect(url_for("admin_photomap_upload", callsign=callsign))

        uploaded, failed = 0, 0
        for f in files:
            try:
                key = upload_card_image(f, callsign)
                photomap_store.add_photo_card_image(card_id, key)
                uploaded += 1
            except S3Error:
                failed += 1

        message = f"Saved {callsign} with {uploaded} photo(s)."
        if location and (location["lat"] is None or location["lon"] is None):
            message += " QRZ has no grid/lat-lon on file for this station, so it won't show up on the map yet."
        if failed:
            message += f" {failed} image(s) failed to upload to S3."
        flash(message, "success" if uploaded else "error")
        return redirect(url_for("admin_photomap_upload"))

    try:
        recent_cards = photomap_store.list_recent_photo_cards(10)
    except S3Error as exc:
        flash(s3_config_hint(exc), "error")
        recent_cards = []
    return render_template(
        "admin_photomap_upload.html",
        callsign_prefill=request.args.get("callsign", ""),
        recent_cards=recent_cards,
    )


def _eqsl_import_authorized() -> bool:
    token = request.headers.get("X-Eqsl-Import-Token", "")
    return bool(EQSL_IMPORT_TOKEN) and secrets.compare_digest(token, EQSL_IMPORT_TOKEN)


@app.route("/admin/photomap/api/import-eqsl", methods=["POST"])
def admin_photomap_import_eqsl():
    """Machine endpoint for the automatic eQSL-from-Gmail import --
    adds one photo card the same way admin_photomap_upload() does, but
    authenticated by EQSL_IMPORT_TOKEN instead of an admin session,
    since the caller is a scheduled background job with nobody logged
    in. See README's "Automatic eQSL import" section for the full
    picture (what sends this, how duplicates are avoided on the Gmail
    side via a label, what fields are required vs optional).

    Fields (multipart/form-data): `callsign` (required), `image`
    (required, the card file), and the usual optional QSO fields --
    `qso_date`, `band`, `mode`, `freq`, `rst_sent`, `rst_rcvd`, `note`.
    A card with no QSO fields saves anyway, flagged "No QSO info" on
    the manage page exactly like a manual upload missing that info --
    Josh's call (see the project notes), since several real eQSL
    senders (QSLMaster's bureau relay, World Radio League) genuinely
    don't include QSO specifics in the notification email at all.

    One card per callsign (Josh's call): unlike the manual upload page
    (which always makes a new card -- a human choosing to add another
    one is deliberate), this endpoint reuses the callsign's existing
    card when it already has one -- the new photo is appended to it
    instead of creating a second entry, and any QSO field that's still
    blank on the existing card gets filled in from this import (a
    field that's already set is left alone, so this never clobbers
    something Josh typed in by hand on the manage/edit page). Picks
    the most recent card when a callsign somehow already has more than
    one (from before this rule, or a manual upload).
    """
    if not EQSL_IMPORT_TOKEN:
        return {"error": "EQSL_IMPORT_TOKEN isn't configured on the server."}, 503
    if not _eqsl_import_authorized():
        return {"error": "Bad or missing import token."}, 401

    callsign = request.form.get("callsign", "").strip().upper()
    if not callsign:
        return {"error": "Missing callsign."}, 400
    image = request.files.get("image")
    if not image or not image.filename:
        return {"error": "Missing image file."}, 400

    qso_date = request.form.get("qso_date", "").strip()
    band = request.form.get("band", "").strip().upper()
    mode = request.form.get("mode", "").strip().upper()
    freq = request.form.get("freq", "").strip()
    rst_sent = request.form.get("rst_sent", "").strip()
    rst_rcvd = request.form.get("rst_rcvd", "").strip()
    note = request.form.get("note", "").strip()

    try:
        location = photomap_store.get_callsign_location(callsign)
    except S3Error as exc:
        return {"error": s3_config_hint(exc)}, 502

    if location is None and QRZ_USERNAME and QRZ_PASSWORD:
        try:
            key = get_session_key(QRZ_USERNAME, QRZ_PASSWORD)
            loc = lookup_location(key, callsign)
            photomap_store.save_callsign_location(loc)
            location = photomap_store.get_callsign_location(callsign)
        except QrzError as exc:
            logger.warning("eQSL import: QRZ lookup failed for %s: %s", callsign, exc)
        except Exception:
            logger.warning("eQSL import: QRZ unreachable for %s", callsign)

    try:
        existing = photomap_store.get_cards_for_callsign(callsign)
        reused_existing_card = bool(existing)
        if existing:
            card = existing[0]
            card_id = card["id"]
            merged = {
                "qso_date": card["qso_date"] or qso_date,
                "band": card["band"] or band,
                "mode": card["mode"] or mode,
                "freq": card["freq"] or freq,
                "rst_sent": card["rst_sent"] or rst_sent,
                "rst_rcvd": card["rst_rcvd"] or rst_rcvd,
                "note": card["note"] or note,
            }
            if any(merged[f] != card[f] for f in merged):
                photomap_store.update_photo_card(card_id, **merged)
        else:
            card_id = photomap_store.add_photo_card(callsign, qso_date, band, mode, freq, rst_sent, rst_rcvd, note)
        img_key = upload_card_image(image, callsign)
        photomap_store.add_photo_card_image(card_id, img_key, source="electronic")
    except S3Error as exc:
        return {"error": s3_config_hint(exc)}, 502

    return {
        "ok": True,
        "card_id": card_id,
        "callsign": callsign,
        "has_location": location is not None,
        "reused_existing_card": reused_existing_card,
    }


@app.route("/admin/photomap/manage")
@admin_required
def admin_photomap_manage():
    """Every uploaded card, callsign by callsign, with Edit/Delete
    actions -- for fixing entries that went up without a photo or
    without QSO info (both are optional at upload time; this is where
    that gets cleaned up after the fact).

    ?type=paper|electronic|hybrid filters the list by how each card's
    photo(s) arrived -- see photomap_store.card_photo_type(). A bare visit
    (no ?type=) defaults to paper; ?type=all shows everything, including
    a card with no photo yet (which doesn't match any of the three)."""
    type_filter = _resolve_photo_type_filter()
    try:
        cards = photomap_store.list_all_photo_cards()
    except S3Error as exc:
        flash(s3_config_hint(exc), "error")
        cards = []
    if type_filter:
        cards = [c for c in cards if photomap_store.card_photo_type(c) == type_filter]
    return render_template(
        "admin_photomap_manage.html",
        cards=cards,
        type_filter=type_filter,
        card_photo_type=photomap_store.card_photo_type,
    )


@app.route("/admin/photomap/edit/<int:card_id>", methods=["GET", "POST"])
@admin_required
def admin_photomap_edit(card_id):
    try:
        card = photomap_store.get_photo_card(card_id)
    except S3Error as exc:
        flash(s3_config_hint(exc), "error")
        return redirect(url_for("admin_photomap_manage"))

    if card is None:
        flash("That card no longer exists.", "error")
        return redirect(url_for("admin_photomap_manage"))

    if request.method == "POST":
        qso_date = request.form.get("qso_date", "").strip()
        band = request.form.get("band", "").strip().upper()
        mode = request.form.get("mode", "").strip().upper()
        freq = request.form.get("freq", "").strip()
        rst_sent = request.form.get("rst_sent", "").strip()
        rst_rcvd = request.form.get("rst_rcvd", "").strip()
        note = request.form.get("note", "").strip()
        try:
            photomap_store.update_photo_card(card_id, qso_date, band, mode, freq, rst_sent, rst_rcvd, note)
        except S3Error as exc:
            flash(s3_config_hint(exc), "error")
            return redirect(url_for("admin_photomap_edit", card_id=card_id))

        removed = 0
        for s3_key in request.form.getlist("remove_image"):
            try:
                # Only delete the object after the key was actually
                # attached to this card. A posted key that isn't on the
                # card (including the JSON index) is ignored.
                if not photomap_store.remove_photo_card_image(card_id, s3_key):
                    continue
                delete_object(s3_key)
                removed += 1
            except S3Error:
                # The card's metadata is already updated even if the S3
                # delete itself fails -- a leftover orphaned object in
                # the bucket isn't worth blocking the save over.
                logger.warning("Couldn't delete card photo %s", s3_key)

        added, failed = 0, 0
        for f in request.files.getlist("images"):
            if not f or not f.filename:
                continue
            try:
                key = upload_card_image(f, card["callsign"])
                photomap_store.add_photo_card_image(card_id, key)
                added += 1
            except S3Error:
                failed += 1

        message = f"Updated {card['callsign']}."
        if added:
            message += f" Added {added} photo(s)."
        if removed:
            message += f" Removed {removed} photo(s)."
        if failed:
            message += f" {failed} new image(s) failed to upload."
        flash(message, "success")
        return redirect(url_for("admin_photomap_edit", card_id=card_id))

    try:
        images = photomap_store.get_images_for_card(card_id)
    except S3Error as exc:
        flash(s3_config_hint(exc), "error")
        images = []
    image_entries = [
        {"s3_key": img["s3_key"], "source": img["source"], "url": url_for("photomap_image", key=img["s3_key"])}
        for img in images
    ]
    return render_template("admin_photomap_edit.html", card=card, images=image_entries)


@app.route("/admin/photomap/delete/<int:card_id>", methods=["POST"])
@admin_required
def admin_photomap_delete(card_id):
    try:
        removed = photomap_store.delete_photo_card(card_id)
    except S3Error as exc:
        flash(s3_config_hint(exc), "error")
        return redirect(url_for("admin_photomap_manage"))

    if removed is None:
        flash("That card was already gone.", "error")
        return redirect(url_for("admin_photomap_manage"))

    for s3_key in removed.get("images", []):
        try:
            delete_object(s3_key)
        except S3Error:
            logger.warning("Couldn't delete card photo %s", s3_key)

    flash(f"Deleted {removed['callsign']}'s card.", "success")
    return redirect(url_for("admin_photomap_manage"))


@app.route("/photomap")
def photomap():
    type_filter = _resolve_photo_type_filter()
    return render_template("photomap.html", type_filter=type_filter)


@app.route("/photomap/image/<path:key>")
def photomap_image(key):
    """Serves a QSL card photo's bytes straight from S3 through Flask,
    instead of redirecting the browser to a presigned S3 URL -- see
    get_object_bytes() in s3.py for why.

    The key comes from the URL, so this is not a general "fetch any
    object" proxy. Only a card image key is served. photocards/_index.json
    lives under the same prefix and holds the whole log; it must 404."""
    if not is_card_image_key(key):
        abort(404)
    try:
        body, _stored_type = get_object_bytes(key)
    except S3Error as exc:
        logger.warning("QSL Photo Map S3 error: %s", exc)
        abort(404)
    return Response(
        body,
        mimetype=image_type_for_key(key),
        headers={
            "Cache-Control": "public, max-age=86400",
            "X-Content-Type-Options": "nosniff",
        },
    )


@app.route("/photomap/api/pins")
def photomap_api_pins():
    type_filter = _resolve_photo_type_filter()
    try:
        points = photomap_store.list_map_points(type_filter or None)
    except S3Error as exc:
        logger.warning("QSL Photo Map S3 error: %s", exc)
        return {"pins": [], "error": str(exc)}
    return {
        "pins": [
            {
                "callsign": p["callsign"],
                "lat": p["lat"],
                "lon": p["lon"],
                "country": p["country"],
                "state": p["state"],
                "card_count": p["card_count"],
            }
            for p in points
        ]
    }


@app.route("/photomap/api/callsign")
def photomap_api_callsign():
    # Callsign comes in as a query param, not a URL path segment --
    # callsigns like FP/KJ1V contain a "/", and a "/" inside a path
    # segment gets split into two segments (or mangled by %2F-decoding
    # upstream of Flask) before routing ever sees it. A query string
    # doesn't have that problem.
    callsign = request.args.get("callsign", "").strip().upper()
    if not callsign:
        return {"callsign": "", "country": None, "state": None, "cards": [], "error": "Missing callsign."}, 400
    try:
        location = photomap_store.get_callsign_location(callsign)
        cards = photomap_store.get_cards_for_callsign(callsign)
    except S3Error as exc:
        logger.warning("QSL Photo Map S3 error: %s", exc)
        return {"callsign": callsign, "country": None, "state": None, "cards": [], "error": str(exc)}

    result_cards = []
    for card in cards:
        try:
            images = photomap_store.get_images_for_card(card["id"])
        except S3Error as exc:
            logger.warning("QSL Photo Map S3 error: %s", exc)
            images = []
        urls = [url_for("photomap_image", key=img["s3_key"]) for img in images]
        result_cards.append(
            {
                "qso_date": card["qso_date"],
                "band": card["band"],
                "mode": card["mode"],
                "freq": card["freq"],
                "rst_sent": card["rst_sent"],
                "rst_rcvd": card["rst_rcvd"],
                "note": card["note"],
                "images": urls,
            }
        )

    return {
        "callsign": callsign,
        "country": location["country"] if location else None,
        "state": location["state"] if location else None,
        "cards": result_cards,
    }


if __name__ == "__main__":
    app.run(debug=True)
