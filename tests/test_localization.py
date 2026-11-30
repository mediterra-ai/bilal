from string import Formatter

import pytest

from localization import CATALOGS, LANGUAGES


@pytest.mark.parametrize(("code", "label", "direction"), [
    ("tr", "Ayarlar", "ltr"),
    ("ar", "الإعدادات", "rtl"),
    ("fr", "Réglages", "ltr"),
    ("es", "Ajustes", "ltr"),
    ("nl", "Instellingen", "ltr"),
    ("de", "Einstellungen", "ltr"),
])
def test_browser_language_and_persistent_language_override(app_client, code, label, direction):
    headers = {"Accept-Language": f"{code}-ZZ,{code};q=0.9,en;q=0.8"}
    page = app_client.get("/login", headers=headers).get_data(as_text=True)
    assert f'<html lang="{code}" dir="{direction}">' in page
    assert CATALOGS[code]["Create password"] in page
    assert set(LANGUAGES) == {"en", "tr", "ar", "fr", "es", "nl", "de"}
    assert app_client.post("/language", data={"language": code}).status_code == 303

    app_client.post("/login", data={"password": "testpass123"})
    page = app_client.get("/", headers={"Accept-Language": "en"}).get_data(as_text=True)
    assert f'<html lang="{code}" dir="{direction}">' in page
    assert label in page
    assert CATALOGS[code]["Unpair speaker"] in page
    if code == "tr":
        assert CATALOGS[code]["Iqamah reminder sound"] in page


def test_unknown_language_keeps_selection_and_unsupported_browser_language_defaults_to_english(app_client):
    page = app_client.get("/login", headers={"Accept-Language": "xx"}).get_data(as_text=True)
    assert '<html lang="en" dir="ltr">' in page

    app_client.post("/language", data={"language": "de"})
    app_client.post("/language", data={"language": "https://example.test/"})
    assert '<html lang="de" dir="ltr">' in app_client.get("/login").get_data(as_text=True)


def test_every_translation_preserves_template_fields():
    keys = set(CATALOGS["tr"])

    def fields(text):
        return {field for _, field, _, _ in Formatter().parse(text) if field}

    for catalog in CATALOGS.values():
        assert set(catalog) == keys
        for key, value in catalog.items():
            assert value and fields(value) == fields(key), key
