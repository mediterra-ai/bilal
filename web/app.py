"""Bilal – Home Adhan System Web Dashboard."""

import json
import logging
import os
import re
import sys
import time
from pathlib import Path

import pytz
from flask import (
    Flask,
    flash,
    jsonify,
    redirect,
    render_template,
    request,
    send_from_directory,
    url_for,
)
from flask_login import (
    LoginManager,
    UserMixin,
    current_user,
    login_required,
    login_user,
    logout_user,
)
from werkzeug.security import check_password_hash, generate_password_hash

from localization import CATALOGS, LANGUAGES, WEEKDAYS, language, method_label, translate

logger = logging.getLogger(__name__)

# Allow importing from the scheduler package
sys.path.insert(0, os.getenv("SCHEDULER_PATH", "/app/scheduler"))

from config import (  # noqa: E402
    CALCULATION_METHODS,
    EZAN_DUA_AUDIO,
    PRAYER_NAMES,
    ConfigWriteError,
    load_config,
    resolve_iqamah_audio,
    save_config,
    valid_iqamah_filename,
)
from discovery import discover_chromecasts, get_device_metadata  # noqa: E402
from geolocation import detect_location, geocode_address  # noqa: E402
from adhan_scheduler import (  # noqa: E402
    compute_iqamah_times,
    compute_prayer_times,
    compute_reminder_times,
    validate_audio_files,
)
from prayer_reminders import MAX_LEAD, MIN_LEAD, reminder_settings, valid_lead  # noqa: E402
import playback_log  # noqa: E402
import diskspace  # noqa: E402
import bluetooth_output  # noqa: E402

app = Flask(__name__)
app.secret_key = os.getenv("SECRET_KEY", os.urandom(32).hex())


@app.context_processor
def localization_context():
    active = language()
    return {
        "lang": active,
        "languages": LANGUAGES,
        "direction": "rtl" if active == "ar" else "ltr",
        "t": translate,
        "messages": CATALOGS.get(active, {}),
        "weekday_labels": WEEKDAYS[active],
        "method_label": method_label,
    }


@app.post("/language")
def change_language():
    selected = request.form.get("language")
    target = "dashboard" if current_user.is_authenticated else "login"
    response = redirect(url_for(target), code=303)
    if selected in LANGUAGES:
        response.set_cookie("bilal-language", selected, max_age=365 * 86400, httponly=True, samesite="Lax")
    return response


@app.errorhandler(ConfigWriteError)
def _handle_config_write_error(exc):
    """Turn an un-persistable config into a clear, actionable error.

    Any of the config-saving endpoints can hit this when the disk is full or
    read-only.  Returning 507 with a plain message — instead of a bare 500 the
    UI renders as a generic "failed" — is what tells the user the real problem
    (and stops a full disk from looking like "detection failed").  Both
    ``error`` and ``errors`` keys are set so every frontend handler shows it.
    """
    logger.error("Config write failed: %s", exc)
    msg = (
        "Could not save — the device's disk may be full or read-only. "
        "Free up space and try again."
    )
    return jsonify({"status": "error", "error": msg, "errors": [msg]}), 507


AUDIO_DIR = Path(os.getenv("AUDIO_DIR", "/audio"))
AUTH_FILE = Path(os.getenv("CONFIG_DIR", "/data")) / "auth.json"

# Read version from VERSION file at module level
_version_file = Path(__file__).resolve().parent.parent / "VERSION"
APP_VERSION = _version_file.read_text().strip() if _version_file.exists() else "dev"


# ---------------------------------------------------------------------------
# Prayer icons — Phosphor icon classes for each prayer's time of day
# ---------------------------------------------------------------------------
PRAYER_ICONS: dict[str, str] = {
    "Fajr": "ph-cloud-moon",
    "Dhuhr": "ph-sun",
    "Asr": "ph-sun-dim",
    "Maghrib": "ph-sun-horizon",
    "Isha": "ph-moon-stars",
}


# ---------------------------------------------------------------------------
# Audio file display labels
# ---------------------------------------------------------------------------
# Maqam names rendered with proper Turkish orthography. Filenames stay ASCII
# (clean URLs / shells / filesystems); the display layer maps each slug to
# its diacritical form.
MAQAM_LABELS: dict[str, str] = {
    "saba": "Sabâ",
    "ussak": "Uşşak",
    "rast": "Rast",
    "segah": "Segâh",
    "hicaz": "Hicaz",
    "huseyni": "Hüseynî",
}


def audio_display_label(filename: str) -> str:
    """Return a human-readable label for an audio file.

    Supported patterns:

      * ``adhan_<prayer>_<maqam>_<number>.mp3`` → "Saba 1", "Uşşak 2"
      * ``adhan_<prayer>_<maqam>.mp3``           → "Saba"
      * ``iqamah_<name>.mp3``                    → "Bell"

    Maqam slugs are looked up in MAQAM_LABELS for Turkish orthography.
    """
    stem = filename[:-4] if filename.endswith(".mp3") else filename
    parts = stem.split("_")

    # adhan_<prayer>_<maqam>_<number>
    if len(parts) >= 4 and parts[0] == "adhan":
        maqam_slug = parts[2]
        number = parts[3]
        maqam = MAQAM_LABELS.get(maqam_slug, maqam_slug.title())
        return f"{maqam} {number}"

    # adhan_<prayer>_<maqam> (no number)
    if len(parts) == 3 and parts[0] == "adhan":
        maqam_slug = parts[2]
        return MAQAM_LABELS.get(maqam_slug, maqam_slug.title())

    # iqamah_<name>
    if len(parts) >= 2 and parts[0] == "iqamah":
        return parts[1].title()

    # sela_<occasion>_<maqam>_<number>
    if len(parts) >= 4 and parts[0] == "sela":
        maqam = MAQAM_LABELS.get(parts[2], parts[2].title())
        return f"{maqam} {parts[3]}"

    # sela_<occasion>_<maqam> (no number)
    if len(parts) == 3 and parts[0] == "sela":
        return MAQAM_LABELS.get(parts[2], parts[2].title())

    # Fallback
    return " ".join(p.title() for p in parts if p)


# Valid prayer slugs (lowercase) used in filenames and filtering.
_PRAYER_SLUGS = {"fajr", "dhuhr", "asr", "maghrib", "isha"}


def _audio_file_category(filename: str) -> tuple[str, str | None]:
    """Classify an audio filename.

    Returns one of:
      * ("adhan", "<prayer>") — e.g. ("adhan", "fajr") for a per-prayer adhan
      * ("iqamah", None)      — iqamah_<name>.mp3
      * ("other", None)       — anything else
    """
    stem = filename[:-4] if filename.endswith(".mp3") else filename
    parts = stem.split("_")
    if len(parts) >= 2 and parts[0] == "adhan" and parts[1] in _PRAYER_SLUGS:
        return ("adhan", parts[1])
    if len(parts) >= 2 and parts[0] == "iqamah":
        return ("iqamah", None)
    return ("other", None)


def _build_audio_file_list() -> list[dict]:
    """Scan AUDIO_DIR and return a sorted list of {filename, label} dicts."""
    if not AUDIO_DIR.exists():
        return []
    entries = [
        {"filename": f.name, "label": audio_display_label(f.name)}
        for f in AUDIO_DIR.iterdir()
        if f.suffix == ".mp3"
    ]
    # Sort by label so the dropdowns are alphabetised by human-readable name
    entries.sort(key=lambda e: (e["label"].lower(), e["filename"]))
    return entries


def _build_sela_file_list() -> list[dict]:
    """Scan AUDIO_DIR for sela_*.mp3 files only."""
    if not AUDIO_DIR.exists():
        return []
    entries = [
        {"filename": f.name, "label": audio_display_label(f.name)}
        for f in AUDIO_DIR.iterdir()
        if f.suffix == ".mp3" and f.name.startswith("sela_")
    ]
    entries.sort(key=lambda e: (e["label"].lower(), e["filename"]))
    return entries


IQAMAH_TONES = {
    "iqamah_soft_tap.mp3": "Soft tap",
    "iqamah_double_tap.mp3": "Double tap",
    "iqamah_gentle_pulse.mp3": "Gentle pulse",
}


def _build_iqamah_file_list(selected: str | None) -> list[dict]:
    filenames = dict.fromkeys((*IQAMAH_TONES, *(p.name for p in sorted(AUDIO_DIR.glob("iqamah_*.mp3")))))
    if selected:
        filenames[selected] = None
    return [
        {"filename": name, "label": IQAMAH_TONES.get(name) or audio_display_label(name)}
        for name in filenames
        if (AUDIO_DIR / name).is_file()
    ]


def _build_audio_files_by_prayer() -> dict[str, list[dict]]:
    """Return per-prayer adhan dropdown options.

    Each prayer (Fajr, Dhuhr, Asr, Maghrib, Isha) gets a list of
    {filename, label} entries for the adhan files whose filename prayer
    segment matches. This drives the per-prayer dropdowns so Fajr only
    shows Saba maqam recitations, Dhuhr only shows Uşşak, etc.

    Prayers with no matching files get an empty list; the template shows
    a "(no audio files)" placeholder option in that case.
    """
    result: dict[str, list[dict]] = {
        "Fajr": [], "Dhuhr": [], "Asr": [], "Maghrib": [], "Isha": [],
    }
    if not AUDIO_DIR.exists():
        return result
    slug_to_prayer = {
        "fajr": "Fajr", "dhuhr": "Dhuhr", "asr": "Asr",
        "maghrib": "Maghrib", "isha": "Isha",
    }
    for f in AUDIO_DIR.iterdir():
        if f.suffix != ".mp3":
            continue
        category, prayer_slug = _audio_file_category(f.name)
        if category != "adhan" or prayer_slug is None:
            continue
        prayer = slug_to_prayer[prayer_slug]
        result[prayer].append(
            {"filename": f.name, "label": audio_display_label(f.name)}
        )
    for prayer in result:
        result[prayer].sort(key=lambda e: (e["label"].lower(), e["filename"]))
    return result



# ---------------------------------------------------------------------------
# Authentication
# ---------------------------------------------------------------------------
login_manager = LoginManager()
login_manager.init_app(app)
login_manager.login_view = "login"


class User(UserMixin):
    def __init__(self, uid: str = "admin"):
        self.id = uid


@login_manager.user_loader
def load_user(uid):
    return User(uid)


def _load_auth() -> dict:
    if AUTH_FILE.exists():
        with open(AUTH_FILE) as f:
            return json.load(f)
    return {}


def _save_auth(data: dict) -> None:
    AUTH_FILE.parent.mkdir(parents=True, exist_ok=True)
    with open(AUTH_FILE, "w") as f:
        json.dump(data, f)


# Simple in-memory rate limiter for login attempts
_login_attempts: dict[str, list[float]] = {}
MAX_LOGIN_ATTEMPTS = 5
LOGIN_WINDOW_SECONDS = 300  # 5 minutes


def _is_rate_limited(ip: str) -> bool:
    """Return True if the IP has exceeded login attempt limits."""
    now = time.time()
    attempts = _login_attempts.get(ip, [])
    # Remove old attempts outside the window
    attempts = [t for t in attempts if now - t < LOGIN_WINDOW_SECONDS]
    _login_attempts[ip] = attempts
    return len(attempts) >= MAX_LOGIN_ATTEMPTS


def _record_login_attempt(ip: str) -> None:
    _login_attempts.setdefault(ip, []).append(time.time())


@app.route("/login", methods=["GET", "POST"])
def login():
    auth = _load_auth()
    client_ip = request.remote_addr or "unknown"

    # If no password set yet, redirect to initial setup
    if not auth.get("password_hash"):
        if request.method == "POST":
            pw = request.form.get("password", "")
            if len(pw) < 8:
                flash("Password must be at least 8 characters.", "error")
                return render_template("login.html", first_time=True)
            _save_auth({"password_hash": generate_password_hash(pw)})
            login_user(User())
            logger.info("Initial password created from %s", client_ip)
            return redirect(url_for("dashboard"))
        return render_template("login.html", first_time=True)

    if request.method == "POST":
        if _is_rate_limited(client_ip):
            logger.warning("Login rate limited for %s", client_ip)
            flash("Too many login attempts. Please try again later.", "error")
            return render_template("login.html", first_time=False), 429

        pw = request.form.get("password", "")
        if check_password_hash(auth["password_hash"], pw):
            _login_attempts.pop(client_ip, None)  # Clear on success
            login_user(User())
            logger.info("Successful login from %s", client_ip)
            return redirect(url_for("dashboard"))
        _record_login_attempt(client_ip)
        logger.warning("Failed login attempt from %s", client_ip)
        flash("Incorrect password.", "error")
    return render_template("login.html", first_time=False)


@app.route("/logout")
@login_required
def logout():
    logout_user()
    return redirect(url_for("login"))


# ---------------------------------------------------------------------------
# Audio file serving (for Chromecast playback)
# ---------------------------------------------------------------------------
@app.route("/audio/<path:filename>")
def serve_audio(filename):
    # Only serve .mp3 files to prevent path traversal or unexpected file access
    if not filename.endswith(".mp3") or "/" in filename or "\\" in filename:
        return jsonify({"error": "Invalid audio file"}), 400
    return send_from_directory(str(AUDIO_DIR), filename)


# ---------------------------------------------------------------------------
# Dashboard
# ---------------------------------------------------------------------------
@app.route("/")
@login_required
def dashboard():
    config = load_config()
    raw_times = {}
    times = {}
    iqamah_times = {}
    reminder_clock = {}
    next_prayer = None

    if config.get("latitude") is not None:
        import datetime
        raw_times = compute_prayer_times(config)
        tz = pytz.timezone(config.get("timezone", "UTC"))
        now = datetime.datetime.now(tz)

        clock_format = "%I:%M %p" if language() == "en" else "%H:%M"
        times = {k: v.strftime(clock_format) for k, v in raw_times.items()}

        # Iqamah times (only for the five prayers, not Sunrise)
        iq_raw = compute_iqamah_times(config, raw_times)
        iqamah_times = {k: v.strftime(clock_format) for k, v in iq_raw.items()}

        for prayer, when in compute_reminder_times(config, now.date(), raw_times).items():
            clock = when.strftime(clock_format)
            reminder_clock[prayer] = translate("Next day, {time}", time=clock) if when.date() > now.date() else clock

        # Next prayer countdown (ISO string for JS)
        for prayer in PRAYER_NAMES:
            pt = raw_times.get(prayer)
            if pt and pt > now:
                next_prayer = {"name": prayer, "iso": pt.isoformat()}
                break

    audio_files = _build_audio_file_list()
    audio_files_by_prayer = _build_audio_files_by_prayer()
    sela_files = _build_sela_file_list()
    saved_iqamah = config.get("iqamah_audio_file")
    selected_iqamah = resolve_iqamah_audio(saved_iqamah, AUDIO_DIR)
    iqamah_files = _build_iqamah_file_list(selected_iqamah)

    dua_prayers = config.get("ezan_dua_prayers")
    return render_template(
        "dashboard.html",
        config=config,
        prayer_times=times,
        iqamah_times=iqamah_times,
        prayer_reminders=reminder_settings(config),
        reminder_clock=reminder_clock,
        reminder_min_lead=MIN_LEAD,
        reminder_max_lead=MAX_LEAD,
        prayer_names=PRAYER_NAMES,
        prayer_icons=PRAYER_ICONS,
        methods=CALCULATION_METHODS,
        audio_files=audio_files,
        audio_files_by_prayer=audio_files_by_prayer,
        sela_files=sela_files,
        iqamah_files=iqamah_files,
        selected_iqamah=selected_iqamah,
        iqamah_fallback=bool(saved_iqamah and saved_iqamah != selected_iqamah),
        next_prayer=next_prayer,
        ezan_dua_file=EZAN_DUA_AUDIO if (AUDIO_DIR / EZAN_DUA_AUDIO).is_file() else None,
        ezan_dua_prayers=dua_prayers if isinstance(dua_prayers, dict) else {},
    )


# ---------------------------------------------------------------------------
# API endpoints
# ---------------------------------------------------------------------------
@app.route("/api/config", methods=["GET"])
@login_required
def get_config():
    return jsonify(load_config())


def _validate_time_format(value: str) -> bool:
    """Validate HH:MM time format."""
    return bool(re.match(r"^([01]\d|2[0-3]):[0-5]\d$", value))


def _validate_coordinate(lat: float, lon: float) -> str | None:
    """Return an error message if coordinates are out of bounds, else None."""
    if not (-90 <= lat <= 90):
        return f"Latitude must be between -90 and 90, got {lat}"
    if not (-180 <= lon <= 180):
        return f"Longitude must be between -180 and 180, got {lon}"
    return None


def _validate_timezone(tz_name: str) -> bool:
    """Check if the timezone string is valid."""
    return tz_name in pytz.all_timezones


def _valid_ezan_dua_prayers(value) -> bool:
    return isinstance(value, dict) and all(
        prayer in PRAYER_NAMES and isinstance(enabled, bool)
        for prayer, enabled in value.items()
    )


def _valid_prayer_reminders(value) -> bool:
    return isinstance(value, dict) and all(
        prayer in PRAYER_NAMES
        and isinstance(entry, dict)
        and set(entry) == {"enabled", "minutes_before"}
        and isinstance(entry["enabled"], bool)
        and valid_lead(entry["minutes_before"])
        for prayer, entry in value.items()
    )


@app.route("/api/config", methods=["POST"])
@login_required
def update_config():
    config = load_config()
    data = request.get_json(silent=True) or {}
    errors = []

    if "calculation_method" in data:
        config["calculation_method"] = data["calculation_method"]

    if "calculation_method" in data:
        if data["calculation_method"] not in CALCULATION_METHODS:
            errors.append(f"Invalid calculation method: {data['calculation_method']}")

    # Per-prayer adhan audio files
    if "adhan_audio_files" in data:
        raw = data["adhan_audio_files"]
        if not isinstance(raw, dict):
            errors.append("adhan_audio_files must be an object keyed by prayer name")
        else:
            files = config.get("adhan_audio_files", {}) or {}
            for prayer, filename in raw.items():
                if prayer not in PRAYER_NAMES:
                    errors.append(f"Unknown prayer: {prayer}")
                    continue
                if not isinstance(filename, str) or not filename.endswith(".mp3"):
                    errors.append(f"Audio file for {prayer} must be a .mp3 filename")
                    continue
                if "/" in filename or "\\" in filename:
                    errors.append(f"Audio file for {prayer} must not contain path separators")
                    continue
                files[prayer] = filename
            config["adhan_audio_files"] = files

    if "volume" in data:
        config["volume"] = max(0.0, min(1.0, float(data["volume"])))

    if "skip_prayers" in data:
        config["skip_prayers"] = [
            p for p in data["skip_prayers"] if p in PRAYER_NAMES
        ]

    if "latitude" in data and "longitude" in data:
        try:
            lat = float(data["latitude"])
            lon = float(data["longitude"])
            coord_err = _validate_coordinate(lat, lon)
            if coord_err:
                errors.append(coord_err)
            else:
                config["latitude"] = lat
                config["longitude"] = lon
        except (TypeError, ValueError):
            errors.append("Latitude and longitude must be numeric")

    if "timezone" in data:
        tz_value = str(data["timezone"]).strip()
        if tz_value:
            if _validate_timezone(tz_value):
                config["timezone"] = tz_value
            else:
                errors.append(f"Invalid timezone: {tz_value}")
        # Empty string means "leave it alone" — the frontend sends "" when
        # the user hasn't filled in the timezone field.

    if "city" in data:
        city_value = str(data["city"]).strip()[:100]
        if city_value:
            config["city"] = city_value
    if "country" in data:
        country_value = str(data["country"]).strip()[:100]
        if country_value:
            config["country"] = country_value

    # Iqamah offsets
    if "iqamah_offsets" in data:
        offsets = config.get("iqamah_offsets", {})
        for prayer in PRAYER_NAMES:
            if prayer in data["iqamah_offsets"]:
                val = int(data["iqamah_offsets"][prayer])
                if val < 0 or val > 120:
                    errors.append(f"Iqamah offset for {prayer} must be 0-120 minutes")
                else:
                    offsets[prayer] = val
        config["iqamah_offsets"] = offsets

    # Iqamah notifications
    if "iqamah_enabled" in data:
        config["iqamah_enabled"] = bool(data["iqamah_enabled"])
    if "iqamah_audio_file" in data:
        if valid_iqamah_filename(data["iqamah_audio_file"]):
            config["iqamah_audio_file"] = data["iqamah_audio_file"]
        else:
            errors.append("Select a valid Iqamah sound.")

    if "ezan_dua_enabled" in data:
        enabled = data["ezan_dua_enabled"]
        if not isinstance(enabled, bool):
            errors.append("Choose whether to play Ezan duası.")
        elif enabled and not (AUDIO_DIR / EZAN_DUA_AUDIO).is_file():
            errors.append("Add the Ezan duası recording first.")
        else:
            config["ezan_dua_enabled"] = enabled

    if "ezan_dua_prayers" in data:
        changes = data["ezan_dua_prayers"]
        if not _valid_ezan_dua_prayers(changes):
            errors.append("Choose valid prayers for Ezan duası.")
        else:
            existing = config.get("ezan_dua_prayers")
            config["ezan_dua_prayers"] = dict(existing if isinstance(existing, dict) else {}, **changes)

    if "prayer_reminders" in data:
        changes = data["prayer_reminders"]
        if not _valid_prayer_reminders(changes):
            errors.append("Choose valid reminder times.")
        else:
            existing = config.get("prayer_reminders")
            config["prayer_reminders"] = dict(existing if isinstance(existing, dict) else {}, **changes)

    # Friday Sela
    if "friday_sela_enabled" in data:
        config["friday_sela_enabled"] = bool(data["friday_sela_enabled"])
    if "friday_sela_audio_file" in data:
        config["friday_sela_audio_file"] = data["friday_sela_audio_file"]
    if "friday_sela_offset" in data:
        try:
            offset = int(data["friday_sela_offset"])
            config["friday_sela_offset"] = max(1, min(120, offset))
        except (TypeError, ValueError):
            pass

    # Do Not Disturb
    if "dnd_enabled" in data:
        config["dnd_enabled"] = bool(data["dnd_enabled"])
    if "dnd_start" in data:
        if _validate_time_format(data["dnd_start"]):
            config["dnd_start"] = data["dnd_start"]
        else:
            errors.append(f"Invalid DND start time format: {data['dnd_start']} (expected HH:MM)")
    if "dnd_end" in data:
        if _validate_time_format(data["dnd_end"]):
            config["dnd_end"] = data["dnd_end"]
        else:
            errors.append(f"Invalid DND end time format: {data['dnd_end']} (expected HH:MM)")

    if errors:
        return jsonify({"status": "error", "errors": errors}), 400

    config["setup_complete"] = True
    save_config(config)
    return jsonify({"status": "ok"})


@app.route("/api/audio/validate", methods=["GET"])
@login_required
def api_audio_validate():
    """Return a list of configured audio files that are missing from disk."""
    config = load_config()
    missing = validate_audio_files(config)
    return jsonify({"missing": missing})


@app.route("/api/detect-location", methods=["POST"])
@login_required
def api_detect_location():
    loc = detect_location()
    if loc:
        config = load_config()
        config.update(loc)
        save_config(config)
        return jsonify(loc)
    return jsonify({"error": "Location detection failed"}), 500


@app.route("/api/geocode", methods=["POST"])
@login_required
def api_geocode():
    """Look up a street address or place name via OpenStreetMap Nominatim.

    Does NOT persist the result to config — the client populates the form
    fields so the user can review and click Save Settings themselves.
    """
    data = request.get_json(silent=True) or {}
    address = (data.get("address") or "").strip()
    if not address:
        return jsonify({"error": "Address is required"}), 400
    if len(address) > 200:
        return jsonify({"error": "Address is too long"}), 400
    loc = geocode_address(address)
    if loc is None:
        return jsonify({
            "error": (
                "Could not find that address. "
                "Try a simpler form like 'Austin, TX' or enter coordinates manually."
            )
        }), 404
    return jsonify(loc)


@app.route("/api/bluetooth", methods=["GET", "POST"])
@login_required
def api_bluetooth():
    config = load_config()
    selected = config.get("bluetooth_speaker") or {}
    if request.method == "GET":
        available = bluetooth_output.available()
        connection = "unknown"
        if available and selected.get("address") and request.args.get("connection") == "1":
            try:
                connection = bluetooth_output.request("status", address=selected["address"])
            except bluetooth_output.BluetoothError:
                app.logger.debug("Bluetooth speaker status unavailable", exc_info=True)
        return jsonify(available=available, speaker=selected, connection=connection)
    if request.headers.get("X-Bilal-Request") != "1" or not request.is_json:
        return jsonify(error="Invalid Bluetooth request."), 400
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return jsonify(error="Invalid Bluetooth request."), 400
    try:
        match data.get("action"):
            case "scan":
                return jsonify(devices=bluetooth_output.request("scan"))
            case "pair":
                address = data.get("address")
                if not isinstance(address, str) or not bluetooth_output.ADDRESS.fullmatch(address):
                    return jsonify(error="Select a Bluetooth speaker."), 400
                address = address.upper()
                bluetooth_output.request("pair", address=address)
                current = load_config()
                previous = current.get("bluetooth_speaker") or {}
                selected = {
                    "address": address,
                    "name": (
                        previous.get("name") if previous.get("address") == address
                        else str(data.get("name", ""))[:100].strip()
                    ) or address,
                    "enabled": previous.get("address") == address and previous.get("enabled", False),
                }
                current["bluetooth_speaker"] = selected
                save_config(current)
                return jsonify(speaker=selected, connection="ready")
            case "unpair":
                address = selected.get("address")
                if not address or data.get("address") != address:
                    return jsonify(error="The selected speaker changed. Refresh and try again."), 409
                bluetooth_output.request("unpair", address=address)
                current = load_config()
                selected = current.get("bluetooth_speaker") or {}
                if selected.get("address") == address:
                    current.pop("bluetooth_speaker", None)
                    save_config(current)
                    selected = {}
                return jsonify(speaker=selected, connection="unknown")
            case "remove":
                config.pop("bluetooth_speaker", None)
                save_config(config)
                return jsonify(speaker={}, connection="unknown")
            case "enable":
                if not selected.get("address") or not isinstance(data.get("enabled"), bool):
                    return jsonify(error="Connect a Bluetooth speaker first."), 400
                selected["enabled"] = data["enabled"]
                config["bluetooth_speaker"] = selected
                save_config(config)
            case "test":
                if not selected.get("address"):
                    return jsonify(error="Connect a Bluetooth speaker first."), 400
                filename = "iqamah_double_tap.mp3"
                if not (AUDIO_DIR / filename).is_file():
                    return jsonify(error="Test sound unavailable. Update Bilal and try again."), 503
                bluetooth_output.request(
                    "play", address=selected["address"], filename=filename,
                    volume=config.get("volume", 0.5),
                )
                return jsonify(speaker=selected, connection="ready")
            case _:
                return jsonify(error="Unknown Bluetooth action."), 400
    except bluetooth_output.BluetoothError as exc:
        return jsonify(error=str(exc)), 503
    return jsonify(speaker=selected)


@app.route("/api/discover-speakers", methods=["POST"])
@login_required
def api_discover_speakers():
    devices = discover_chromecasts(timeout=10, use_cache=False)
    meta = get_device_metadata(devices)
    config = load_config()
    speakers = config.get("speakers", {})
    for name, info in meta.items():
        if name not in speakers:
            speakers[name] = {
                "enabled": True,
                "is_group": info["is_group"],
                "model": info["model"],
                "host": info.get("host"),
                "port": info.get("port", 8009),
                "uuid": info.get("uuid"),
                # How to re-find this speaker on later runs: "device" pins to
                # this exact unit by UUID (survives IP changes and renames);
                # "name" follows whatever device advertises this name.
                "match_by": "device",
            }
        else:
            # Update metadata + network info on re-scan
            speakers[name]["is_group"] = info["is_group"]
            speakers[name]["model"] = info["model"]
            if info.get("host"):
                speakers[name]["host"] = info["host"]
                speakers[name]["port"] = info.get("port", 8009)
            if info.get("uuid"):
                speakers[name]["uuid"] = info["uuid"]
            speakers[name].setdefault("match_by", "device")
    config["speakers"] = speakers
    save_config(config)
    return jsonify({"speakers": list(speakers.keys())})


def _validate_schedule_payload(raw) -> dict[str, list[int] | None] | None:
    """Coerce a schedule dict from the wire into a safe stored form.

    Returns a dict of ``prayer -> sorted unique weekday ints (0-6)`` or
    ``None`` for "all days".  Non-dict / empty-dict inputs return None so
    the caller can remove the stored value.
    """
    if not isinstance(raw, dict):
        return None
    validated: dict[str, list[int] | None] = {}
    for prayer, days in raw.items():
        if prayer not in PRAYER_NAMES:
            continue
        if days is None:
            validated[prayer] = None
        elif isinstance(days, list):
            validated[prayer] = sorted(
                {d for d in days if isinstance(d, int) and 0 <= d <= 6}
            )
    return validated


@app.route("/api/speakers", methods=["POST"])
@login_required
def api_update_speakers():
    data = request.get_json(silent=True) or {}
    config = load_config()
    speakers = config.get("speakers", {})
    for name, info in data.items():
        if name not in speakers:
            continue
        if "enabled" in info:
            speakers[name]["enabled"] = bool(info["enabled"])
        if isinstance(info.get("ezan_dua_enabled"), bool):
            speakers[name]["ezan_dua_enabled"] = info["ezan_dua_enabled"]
        for key in ("schedule", "iqamah_schedule"):
            if key not in info:
                continue
            raw = info[key]
            if raw is None:
                speakers[name].pop(key, None)
            else:
                validated = _validate_schedule_payload(raw)
                if validated is not None:
                    speakers[name][key] = validated
        if "volume" in info:
            vol = info["volume"]
            if vol is None:
                speakers[name].pop("volume", None)
            else:
                try:
                    vol = float(vol)
                    speakers[name]["volume"] = max(0.0, min(1.0, vol))
                except (TypeError, ValueError):
                    pass
        if "match_by" in info and info["match_by"] in ("device", "name"):
            speakers[name]["match_by"] = info["match_by"]
    config["speakers"] = speakers
    save_config(config)
    return jsonify({"status": "ok"})


@app.route("/api/speakers/<speaker_name>", methods=["DELETE"])
@login_required
def api_remove_speaker(speaker_name):
    """Remove a speaker or group from the saved config."""
    config = load_config()
    speakers = config.get("speakers", {})
    if speaker_name not in speakers:
        return jsonify({"error": f"Speaker '{speaker_name}' not found"}), 404
    del speakers[speaker_name]
    config["speakers"] = speakers
    save_config(config)
    return jsonify({"status": "ok"})


@app.route("/api/speakers/schedule/apply-all", methods=["POST"])
@login_required
def api_speakers_schedule_apply_all():
    """Apply one schedule template to every speaker.

    Accepts ``{schedule: {...}, kind: "adhan"|"iqamah"}`` where ``kind``
    picks which per-speaker schedule field is overwritten.  ``kind``
    defaults to ``"adhan"`` for backward compatibility.
    """
    data = request.get_json(silent=True) or {}
    schedule_template = data.get("schedule")
    kind = data.get("kind", "adhan")
    key = "iqamah_schedule" if kind == "iqamah" else "schedule"
    config = load_config()
    speakers = config.get("speakers", {})
    for name in speakers:
        if schedule_template is None:
            speakers[name].pop(key, None)
        else:
            validated = _validate_schedule_payload(schedule_template)
            if validated is not None:
                speakers[name][key] = validated
    config["speakers"] = speakers
    save_config(config)
    return jsonify({"status": "ok"})


@app.route("/api/playback-log", methods=["GET"])
@login_required
def api_playback_log():
    """Return recent playback log entries for observability.

    Query params:
        speaker: filter to one speaker name (optional)
        limit:   max entries to return (default 50, cap 500)
        days:    look back this many days (default 7, cap 30)
    """
    speaker = request.args.get("speaker") or None
    try:
        limit = max(1, min(500, int(request.args.get("limit", 50))))
    except (TypeError, ValueError):
        limit = 50
    try:
        days = max(1, min(30, int(request.args.get("days", 7))))
    except (TypeError, ValueError):
        days = 7
    entries = playback_log.query(speaker=speaker, limit=limit, days=days)
    return jsonify({"entries": entries, "count": len(entries)})


@app.route("/api/playback-log", methods=["DELETE"])
@login_required
def api_playback_log_purge():
    """Force-prune the playback log.

    ``?older_than_days=N`` overrides the default retention; pass 0 to
    clear everything.
    """
    try:
        days = int(request.args.get("older_than_days", playback_log.RETENTION_DAYS))
    except (TypeError, ValueError):
        days = playback_log.RETENTION_DAYS
    days = max(0, min(90, days))
    removed = playback_log.purge(older_than_days=days)
    return jsonify({"removed": removed})


@app.route("/api/test-speaker", methods=["POST"])
@login_required
def api_test_speaker():
    """Play a short test on a specific speaker."""
    import socket

    from discovery import connect_by_host, find_speakers_by_name, play_on_all

    data = request.get_json(silent=True) or {}
    speaker_name = data.get("speaker", "")
    config = load_config()
    speakers = config.get("speakers", {})
    speaker_info = speakers.get(speaker_name, {})

    # Use the Dhuhr file as the default test sample (any weekday adhan works)
    audio_files = config.get("adhan_audio_files", {}) or {}
    audio_file = audio_files.get("Dhuhr") or next(
        (audio_files[p] for p in PRAYER_NAMES if audio_files.get(p)),
        None,
    )
    if not audio_file:
        return jsonify({"error": "No adhan audio file configured"}), 400

    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("8.8.8.8", 80))
        local_ip = s.getsockname()[0]
        s.close()
    except Exception:
        local_ip = "127.0.0.1"

    web_port = os.getenv("WEB_PORT", "5000")
    media_url = f"http://{local_ip}:{web_port}/audio/{audio_file}"

    target_uuid = speaker_info.get("uuid") if speaker_info.get("match_by", "device") == "device" else None
    device = None
    host = speaker_info.get("host")
    if host:
        device = connect_by_host(
            host, speaker_info.get("port", 8009), timeout=10,
            expected_name=speaker_name, expected_uuid=target_uuid,
        )
    if not device:
        device = find_speakers_by_name(
            [speaker_name], timeout=10, identities={speaker_name: speaker_info},
        ).get(speaker_name)
    if not device:
        return jsonify({"error": f"Speaker '{speaker_name}' not found"}), 404

    def record_result(name, ok, elapsed, error):
        playback_log.record(
            event="test", prayer=None, speaker=name, ok=ok,
            elapsed_seconds=elapsed, error=error, verified_completion=ok,
        )

    volume = speaker_info.get("volume")
    started = play_on_all(
        {speaker_name: device}, [speaker_name], media_url,
        volume=config.get("volume", 0.5) if volume is None else volume,
        retries=2, on_result=record_result,
    )[speaker_name]
    return jsonify(status="started" if started else "failed"), 202 if started else 502


@app.route("/api/prayer-times", methods=["GET"])
@login_required
def api_prayer_times():
    config = load_config()
    times = compute_prayer_times(config)
    return jsonify({k: v.isoformat() for k, v in times.items()})


# ---------------------------------------------------------------------------
# WiFi status (read-only)
# ---------------------------------------------------------------------------
# The web container intentionally does not have nmcli or NetworkManager dbus
# access — active WiFi management from the dashboard would require widening
# the container's privileges significantly for a feature the user exercises
# maybe once.  Status reporting is best-effort: if nmcli happens to be
# available we surface the current SSID, otherwise we return a 503 with a
# helpful message and the dashboard shows SSH instructions.
@app.route("/api/wifi/status", methods=["GET"])
@login_required
def api_wifi_status():
    """Return current WiFi connection info if nmcli is reachable."""
    import subprocess
    try:
        result = subprocess.run(
            ["nmcli", "-t", "-f", "DEVICE,TYPE,STATE,CONNECTION", "device", "status"],
            capture_output=True, text=True, timeout=10,
        )
        for line in result.stdout.strip().splitlines():
            parts = line.split(":")
            if len(parts) >= 4 and parts[1] == "wifi":
                return jsonify({
                    "device": parts[0],
                    "state": parts[2],
                    "connection": parts[3],
                })
        return jsonify({"state": "unknown"})
    except FileNotFoundError:
        return jsonify({
            "error": "WiFi management is not available from the dashboard. "
                     "SSH to the Pi and run: sudo nmcli device wifi list"
        }), 503
    except Exception as exc:
        return jsonify({"error": str(exc)}), 500


@app.route("/api/wifi/hotspot", methods=["POST"])
@login_required
def api_wifi_hotspot():
    """Start or stop the WiFi setup hotspot."""
    import subprocess

    data = request.get_json(silent=True) or {}
    action = data.get("action", "start")
    script = Path(__file__).resolve().parent.parent / "scripts" / "captive-portal.sh"

    if not script.exists():
        return jsonify({"error": "Captive portal script not found"}), 404

    try:
        if action == "start":
            cmd = ["bash", str(script), "hotspot"]
        elif action == "stop":
            cmd = ["bash", str(script), "stop"]
        else:
            return jsonify({"error": "Invalid action, use 'start' or 'stop'"}), 400

        result = subprocess.run(cmd, capture_output=True, text=True, timeout=30)
        if result.returncode == 0:
            return jsonify({"status": "ok", "action": action})
        return jsonify({"error": result.stderr.strip() or "Command failed"}), 500
    except FileNotFoundError:
        return jsonify({"error": "bash not available"}), 503
    except subprocess.TimeoutExpired:
        return jsonify({"error": "Hotspot command timed out"}), 504
    except Exception as exc:
        return jsonify({"error": str(exc)}), 500


# ---------------------------------------------------------------------------
# System status & maintenance
# ---------------------------------------------------------------------------
@app.route("/api/status", methods=["GET"])
@login_required
def api_status():
    """Return system health information for monitoring."""
    import datetime

    config = load_config()
    audio_missing = validate_audio_files(config)
    disk = diskspace.usage()

    status = {
        "version": APP_VERSION,
        "setup_complete": config.get("setup_complete", False),
        "location_configured": config.get("latitude") is not None,
        "city": config.get("city", "Unknown"),
        "timezone": config.get("timezone", "UTC"),
        "calculation_method": config.get("calculation_method", "ISNA"),
        "speakers_count": len(config.get("speakers", {})),
        "speakers_enabled": sum(
            1 for s in config.get("speakers", {}).values() if s.get("enabled")
        ),
        "audio_files_missing": audio_missing,
        "dnd_enabled": config.get("dnd_enabled", False),
        "iqamah_enabled": config.get("iqamah_enabled", False),
        # Staleness signal: when did this unit last successfully play an adhan?
        "last_playback_success": playback_log.last_success(),
        # Disk headroom on the data volume — a near-full SD card silently takes
        # a unit dark even while playback still works (the 2026-06-07 outage).
        # ``None`` when the probe can't read the filesystem.
        "disk_free_pct": disk["free_pct"] if disk else None,
        "disk_free_bytes": disk["free_bytes"] if disk else None,
        "server_time": datetime.datetime.now(
            pytz.timezone(config.get("timezone", "UTC"))
        ).isoformat(),
    }

    # Add next prayer info if location is configured
    if config.get("latitude") is not None:
        times = compute_prayer_times(config)
        tz = pytz.timezone(config.get("timezone", "UTC"))
        now = datetime.datetime.now(tz)
        for prayer in PRAYER_NAMES:
            pt = times.get(prayer)
            if pt and pt > now:
                delta = pt - now
                status["next_prayer"] = prayer
                status["next_prayer_time"] = pt.isoformat()
                status["next_prayer_minutes"] = int(delta.total_seconds() / 60)
                break

    return jsonify(status)


@app.route("/api/config/export", methods=["GET"])
@login_required
def api_config_export():
    """Export configuration as a downloadable JSON file (excludes secrets)."""
    config = load_config()
    # Redact sensitive fields
    safe_config = dict(config)
    response = jsonify(safe_config)
    response.headers["Content-Disposition"] = "attachment; filename=bilal-config.json"
    return response


@app.route("/api/config/import", methods=["POST"])
@login_required
def api_config_import():
    """Import configuration from a JSON payload (merges with current config)."""
    data = request.get_json(silent=True)
    if not data or not isinstance(data, dict):
        return jsonify({"error": "Invalid JSON payload"}), 400

    # Only allow importing safe keys
    safe_keys = {
        "latitude", "longitude", "timezone", "city", "country",
        "calculation_method", "volume", "skip_prayers",
        "adhan_audio_files", "ezan_dua_enabled", "ezan_dua_prayers", "prayer_reminders",
        "iqamah_offsets", "iqamah_enabled", "iqamah_audio_file",
        "dnd_enabled", "dnd_start", "dnd_end",
    }
    if "ezan_dua_prayers" in data and not _valid_ezan_dua_prayers(data["ezan_dua_prayers"]):
        return jsonify(error="Choose valid prayers for Ezan duası."), 400

    if "prayer_reminders" in data and not _valid_prayer_reminders(data["prayer_reminders"]):
        return jsonify(error="Choose valid reminder times."), 400

    config = load_config()
    imported = 0
    for key in safe_keys:
        if key in data:
            config[key] = data[key]
            imported += 1

    save_config(config)
    return jsonify({"status": "ok", "keys_imported": imported})


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.getenv("WEB_PORT", "5000")), debug=False)
