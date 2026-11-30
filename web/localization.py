"""Dashboard language selection and message catalogs."""

import csv
from pathlib import Path

from flask import request

LANGUAGES = {
    "en": "English",
    "tr": "Türkçe",
    "ar": "العربية",
    "fr": "Français",
    "es": "Español",
    "nl": "Nederlands",
    "de": "Deutsch",
}
METHOD_LABELS = {
    "MuslimWorldLeague": "Muslim World League",
    "Egyptian": "Egyptian General Authority of Survey",
    "Karachi": "University of Islamic Sciences, Karachi",
    "UmmAlQura": "Umm al-Qura",
    "MoonsightingCommittee": "Moonsighting Committee",
    "NorthAmerica": "North America",
    "Turkey": "Türkiye",
}

with (Path(__file__).with_name("locales") / "messages.txt").open(encoding="utf-8", newline="") as source:
    rows = list(csv.DictReader(source, delimiter="|", quoting=csv.QUOTE_NONE))
WEEKDAYS = {
    "en": ("M", "T", "W", "T", "F", "S", "S"),
    "tr": ("Pt", "Sa", "Ça", "Pe", "Cu", "Ct", "Pa"),
    "ar": ("اثن", "ثلا", "أرب", "خمي", "جمع", "سبت", "أحد"),
    "fr": ("Lu", "Ma", "Me", "Je", "Ve", "Sa", "Di"),
    "es": ("Lu", "Ma", "Mi", "Ju", "Vi", "Sá", "Do"),
    "nl": ("Ma", "Di", "Wo", "Do", "Vr", "Za", "Zo"),
    "de": ("Mo", "Di", "Mi", "Do", "Fr", "Sa", "So"),
}
CATALOGS = {
    code: {row["en"]: row[code] for row in rows}
    for code in LANGUAGES if code != "en"
}


def language():
    selected = request.cookies.get("bilal-language")
    if selected in LANGUAGES:
        return selected
    return request.accept_languages.best_match(LANGUAGES) or "en"


def translate(message, **values):
    text = CATALOGS.get(language(), {}).get(message, message)
    return text.format_map(values) if values else text


def method_label(key):
    return translate(METHOD_LABELS.get(key, key))
