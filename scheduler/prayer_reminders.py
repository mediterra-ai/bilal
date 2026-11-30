"""Prayer window boundaries and opt-in reminder settings."""

import datetime as dt
import math

from adhanpy.astronomy.SolarTime import SolarTime
from adhanpy.data.Coordinates import Coordinates
from adhanpy.util.DateComponents import DateComponents

from config import PRAYER_NAMES

REMINDER_AUDIO = "prayer_window_reminder.mp3"
MIN_LEAD = 5
MAX_LEAD = 120
DEFAULT_LEAD = 10
KERAHAT_ELEVATION = 5


def valid_lead(value):
    return type(value) is int and MIN_LEAD <= value <= MAX_LEAD


def reminder_settings(config):
    saved = config.get("prayer_reminders")
    saved = saved if isinstance(saved, dict) else {}
    result = {}
    for prayer in PRAYER_NAMES:
        entry = saved.get(prayer)
        entry = entry if isinstance(entry, dict) else {}
        lead = entry.get("minutes_before")
        result[prayer] = {
            "enabled": entry.get("enabled") is True,
            "minutes_before": lead if valid_lead(lead) else DEFAULT_LEAD,
        }
    return result


def _solar_boundaries(config, date):
    lat, lon = config.get("latitude"), config.get("longitude")
    if lat is None or lon is None:
        return None, None
    midnight_utc = dt.datetime.combine(date, dt.time.min, dt.timezone.utc)
    solar = SolarTime(DateComponents.from_utc(midnight_utc), Coordinates(lat, lon))
    sunset = solar.sunset
    kerahat = solar.hour_angle(KERAHAT_ELEVATION, True)
    return tuple(
        midnight_utc + dt.timedelta(hours=hours) if math.isfinite(hours) else None
        for hours in (sunset, kerahat)
    )


def _utc(value):
    return value.astimezone(dt.timezone.utc) if value is not None else None


def reminder_times(config, date, prayer_times, next_fajr=None):
    if not prayer_times:
        return {}

    sunset, kerahat = _solar_boundaries(config, date)
    fajr_utc = _utc(next_fajr)
    midpoint = sunset + (fajr_utc - sunset) / 2 if sunset and fajr_utc and sunset < fajr_utc else None
    boundaries = {
        "Fajr": _utc(prayer_times.get("Sunrise")),
        "Dhuhr": _utc(prayer_times.get("Asr")),
        "Asr": kerahat if kerahat and sunset and kerahat < sunset else None,
        "Maghrib": _utc(prayer_times.get("Isha")),
        "Isha": midpoint,
    }
    result = {}
    for prayer, settings in reminder_settings(config).items():
        start, boundary = prayer_times.get(prayer), boundaries[prayer]
        if start is None or boundary is None:
            continue
        moment = boundary - dt.timedelta(minutes=settings["minutes_before"])
        if _utc(start) < moment < boundary:
            result[prayer] = moment.astimezone(start.tzinfo)
    return result
