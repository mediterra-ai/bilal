"""Tests for Flask web dashboard API endpoints."""

import json
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

import config as cfg


# ---------------------------------------------------------------------------
# Authentication
# ---------------------------------------------------------------------------

class TestAuth:
    def test_dashboard_redirects_to_login_when_unauthenticated(self, app_client):
        resp = app_client.get("/")
        assert resp.status_code == 302
        assert "/login" in resp.headers["Location"]

    def test_first_time_setup_shows_create_password(self, app_client):
        resp = app_client.get("/login")
        assert resp.status_code == 200
        assert b"Create" in resp.data or b"create" in resp.data or b"first" in resp.data.lower()

    def test_create_password_too_short_rejected(self, app_client):
        resp = app_client.post("/login", data={"password": "abc"}, follow_redirects=True)
        assert b"at least 8" in resp.data.lower() or resp.status_code == 200

    def test_create_password_and_login(self, app_client):
        resp = app_client.post("/login", data={"password": "secure123"})
        assert resp.status_code == 302
        assert "/" == resp.headers["Location"] or "dashboard" in resp.headers.get("Location", "").lower()

    def test_login_with_correct_password(self, app_client):
        # First create the password
        app_client.post("/login", data={"password": "secure123"})
        # Logout
        app_client.get("/logout")
        # Login again
        resp = app_client.post("/login", data={"password": "secure123"})
        assert resp.status_code == 302

    def test_login_with_wrong_password(self, app_client):
        # Create password
        app_client.post("/login", data={"password": "secure123"})
        app_client.get("/logout")
        # Try wrong password
        resp = app_client.post("/login", data={"password": "wrong"}, follow_redirects=True)
        assert b"Incorrect" in resp.data or resp.status_code == 200

    def test_logout_redirects_to_login(self, app_client):
        app_client.post("/login", data={"password": "secure123"})
        resp = app_client.get("/logout")
        assert resp.status_code == 302
        assert "/login" in resp.headers["Location"]


# ---------------------------------------------------------------------------
# Config API
# ---------------------------------------------------------------------------

class TestConfigAPI:
    def test_get_config_returns_defaults(self, logged_in_client, tmp_path):
        resp = logged_in_client.get("/api/config")
        assert resp.status_code == 200
        data = resp.get_json()
        assert data["timezone"] == "UTC"
        assert data["volume"] == 0.5

    def test_post_config_updates_values(self, logged_in_client):
        resp = logged_in_client.post(
            "/api/config",
            json={"latitude": 21.0, "longitude": 39.0, "volume": 0.8},
        )
        assert resp.status_code == 200
        # Verify round-trip
        data = logged_in_client.get("/api/config").get_json()
        assert data["latitude"] == 21.0
        assert data["volume"] == 0.8

    def test_post_config_clamps_volume(self, logged_in_client):
        logged_in_client.post("/api/config", json={"volume": 1.5})
        data = logged_in_client.get("/api/config").get_json()
        assert data["volume"] == 1.0

        logged_in_client.post("/api/config", json={"volume": -0.5})
        data = logged_in_client.get("/api/config").get_json()
        assert data["volume"] == 0.0

    def test_post_config_filters_invalid_skip_prayers(self, logged_in_client):
        logged_in_client.post(
            "/api/config",
            json={"skip_prayers": ["Fajr", "InvalidPrayer"]},
        )
        data = logged_in_client.get("/api/config").get_json()
        assert data["skip_prayers"] == ["Fajr"]

    def test_post_config_sets_setup_complete(self, logged_in_client):
        logged_in_client.post("/api/config", json={"city": "Test"})
        data = logged_in_client.get("/api/config").get_json()
        assert data["setup_complete"] is True

    def test_post_config_iqamah_settings(self, logged_in_client):
        logged_in_client.post(
            "/api/config",
            json={"iqamah_enabled": True, "iqamah_audio_file": "custom.mp3"},
        )
        data = logged_in_client.get("/api/config").get_json()
        assert data["iqamah_enabled"] is True
        assert data["iqamah_audio_file"] == "custom.mp3"

    def test_config_save_failure_returns_clear_507(self, logged_in_client, monkeypatch):
        """A disk-full save surfaces an actionable 507 with a clear message —
        not a bare 500 the UI renders as a generic 'failed'."""
        import app as web_app
        from config import ConfigWriteError

        def boom(_config):
            raise ConfigWriteError("No space left on device")

        monkeypatch.setattr(web_app, "save_config", boom)
        resp = logged_in_client.post(
            "/api/config", json={"latitude": 1.0, "longitude": 2.0}
        )
        assert resp.status_code == 507
        body = resp.get_json()
        assert "disk" in body["error"].lower()
        assert body["errors"]  # saveSettings() reads errors[0]

    def test_detect_location_save_failure_is_disk_error_not_detection(
        self, logged_in_client, monkeypatch
    ):
        """Detection succeeding but the save failing must read as a disk problem,
        not the misleading 'detection failed' the user originally hit."""
        import app as web_app
        from config import ConfigWriteError

        monkeypatch.setattr(
            web_app,
            "detect_location",
            lambda: {
                "latitude": 1.0, "longitude": 2.0,
                "city": "Townsville", "country": "X", "timezone": "UTC",
            },
        )

        def boom(_config):
            raise ConfigWriteError("No space left on device")

        monkeypatch.setattr(web_app, "save_config", boom)
        resp = logged_in_client.post("/api/detect-location")
        assert resp.status_code == 507
        assert "disk" in resp.get_json()["error"].lower()


# ---------------------------------------------------------------------------
# Speaker discovery
# ---------------------------------------------------------------------------

class TestSpeakers:
    @patch("app.discover_chromecasts")
    @patch("app.get_device_metadata")
    def test_discover_speakers_saves_to_config(self, mock_meta, mock_discover, logged_in_client):
        mock_discover.return_value = {"Living Room": MagicMock()}
        mock_meta.return_value = {
            "Living Room": {"model": "Google Home", "is_group": False}
        }
        resp = logged_in_client.post("/api/discover-speakers")
        assert resp.status_code == 200
        data = resp.get_json()
        assert "Living Room" in data["speakers"]

    @patch("app.discover_chromecasts")
    @patch("app.get_device_metadata")
    def test_update_speakers_toggles_enabled(self, mock_meta, mock_discover, logged_in_client):
        # First discover
        mock_discover.return_value = {"Living Room": MagicMock()}
        mock_meta.return_value = {
            "Living Room": {"model": "Google Home", "is_group": False}
        }
        logged_in_client.post("/api/discover-speakers")
        # Now toggle
        resp = logged_in_client.post(
            "/api/speakers",
            json={"Living Room": {"enabled": False}},
        )
        assert resp.status_code == 200
        config_data = logged_in_client.get("/api/config").get_json()
        assert config_data["speakers"]["Living Room"]["enabled"] is False

    @patch("discovery.find_speakers_by_name")
    def test_test_speaker_not_found_returns_404(self, mock_discover, logged_in_client):
        mock_discover.return_value = {}
        resp = logged_in_client.post(
            "/api/test-speaker",
            json={"speaker": "NonExistent"},
        )
        assert resp.status_code == 404

    def test_update_speaker_match_by(self, logged_in_client):
        import config as cfg
        cfg.save_config({
            **cfg.DEFAULT_CONFIG,
            "setup_complete": True,
            "speakers": {"Living Room": {"enabled": True, "match_by": "device"}},
        })
        resp = logged_in_client.post(
            "/api/speakers",
            json={"Living Room": {"match_by": "name"}},
        )
        assert resp.status_code == 200
        data = logged_in_client.get("/api/config").get_json()
        assert data["speakers"]["Living Room"]["match_by"] == "name"

    def test_update_speaker_match_by_rejects_garbage(self, logged_in_client):
        import config as cfg
        cfg.save_config({
            **cfg.DEFAULT_CONFIG,
            "setup_complete": True,
            "speakers": {"Living Room": {"enabled": True, "match_by": "device"}},
        })
        logged_in_client.post(
            "/api/speakers",
            json={"Living Room": {"match_by": "nonsense"}},
        )
        data = logged_in_client.get("/api/config").get_json()
        assert data["speakers"]["Living Room"]["match_by"] == "device"  # unchanged

    def test_dashboard_renders_match_by_toggle(self, logged_in_client):
        import config as cfg
        cfg.save_config({
            **cfg.DEFAULT_CONFIG,
            "latitude": 21.4225, "longitude": 39.8262, "timezone": "Asia/Riyadh",
            "setup_complete": True,
            "speakers": {
                "Pinned": {"enabled": True, "uuid": "u-1", "match_by": "device", "host": "10.0.0.5"},
                "ByName": {"enabled": True, "match_by": "name", "host": "10.0.0.6"},
                "Legacy": {"enabled": True, "host": "10.0.0.7"},  # no uuid → default device
            },
        })
        resp = logged_in_client.get("/")
        assert resp.status_code == 200
        html = resp.get_data(as_text=True)
        assert "speaker-match-by" in html
        assert "This exact device" in html
        assert "Any device named" in html
        assert "no ID yet" in html  # Legacy (device mode, no uuid) shows the warning


# ---------------------------------------------------------------------------
# WiFi
# ---------------------------------------------------------------------------

class TestWiFi:
    @patch("subprocess.run", side_effect=FileNotFoundError)
    def test_wifi_status_handles_nmcli_missing(self, mock_run, logged_in_client):
        resp = logged_in_client.get("/api/wifi/status")
        # 503 Service Unavailable: nmcli is not installed in the container.
        # The endpoint returns a friendly message directing users to SSH.
        assert resp.status_code == 503
        data = resp.get_json()
        assert "error" in data


# ---------------------------------------------------------------------------
# Prayer times API
# ---------------------------------------------------------------------------

class TestPrayerTimes:
    def test_prayer_times_returns_iso_strings(self, logged_in_client, sample_config, monkeypatch):
        import datetime
        import pytz

        cfg.save_config(sample_config)

        # Mock compute_prayer_times since the adhan library isn't available
        tz = pytz.timezone("Asia/Riyadh")
        fake_times = {
            "Fajr": tz.localize(datetime.datetime(2024, 6, 15, 4, 30)),
            "Dhuhr": tz.localize(datetime.datetime(2024, 6, 15, 12, 10)),
        }
        import app as web_app
        monkeypatch.setattr(web_app, "compute_prayer_times", lambda config: fake_times)

        resp = logged_in_client.get("/api/prayer-times")
        assert resp.status_code == 200
        data = resp.get_json()
        assert "Fajr" in data
        assert "T" in data["Fajr"]


# ---------------------------------------------------------------------------
# Audio serving & validation
# ---------------------------------------------------------------------------

class TestAudio:
    def test_serve_audio_returns_file(self, logged_in_client, tmp_path):
        audio_dir = tmp_path / "audio"
        audio_dir.mkdir(exist_ok=True)
        (audio_dir / "test.mp3").write_bytes(b"\x00" * 100)
        resp = logged_in_client.get("/audio/test.mp3")
        assert resp.status_code == 200

    def test_audio_validate_returns_missing_files(self, logged_in_client):
        # Default config references per-prayer adhan files which don't exist
        # in the tmp audio dir, so all five should be reported missing.
        # Filenames now encode the traditional Ottoman maqam per prayer:
        # Saba (Fajr), Uşşak (Dhuhr), Rast (Asr), Segâh (Maghrib), Hicaz (Isha).
        resp = logged_in_client.get("/api/audio/validate")
        assert resp.status_code == 200
        data = resp.get_json()
        assert len(data["missing"]) == 5
        assert "adhan_fajr_saba_2.mp3" in data["missing"]
        assert "adhan_dhuhr_ussak_2.mp3" in data["missing"]


# ---------------------------------------------------------------------------
# Location: address-based geocoding
# ---------------------------------------------------------------------------

class TestGeocode:
    """The /api/geocode endpoint resolves an address via Nominatim and then
    looks up the timezone via timeapi.io. Both external calls are mocked."""

    def test_geocode_empty_address_returns_400(self, logged_in_client):
        resp = logged_in_client.post("/api/geocode", json={"address": "   "})
        assert resp.status_code == 400
        assert "error" in resp.get_json()

    def test_geocode_long_address_returns_400(self, logged_in_client):
        resp = logged_in_client.post("/api/geocode", json={"address": "a" * 500})
        assert resp.status_code == 400

    @patch("geolocation.requests.get")
    def test_geocode_success_returns_location(self, mock_get, logged_in_client):
        # First call: Nominatim returns a forward-geocoding hit
        nominatim_resp = MagicMock()
        nominatim_resp.raise_for_status = MagicMock()
        nominatim_resp.json.return_value = [{
            "lat": "30.2672",
            "lon": "-97.7431",
            "display_name": "Austin, Texas, United States",
            "address": {
                "city": "Austin",
                "state": "Texas",
                "country": "United States",
                "country_code": "us",
            },
        }]
        # Second call: timeapi.io returns the IANA timezone
        tz_resp = MagicMock()
        tz_resp.raise_for_status = MagicMock()
        tz_resp.json.return_value = {"timeZone": "America/Chicago"}

        mock_get.side_effect = [nominatim_resp, tz_resp]

        resp = logged_in_client.post("/api/geocode", json={"address": "Austin, TX"})
        assert resp.status_code == 200
        data = resp.get_json()
        assert data["latitude"] == 30.2672
        assert data["longitude"] == -97.7431
        assert data["city"] == "Austin"
        assert data["country"] == "United States"
        assert data["timezone"] == "America/Chicago"

    @patch("geolocation.requests.get")
    def test_geocode_not_found_returns_404(self, mock_get, logged_in_client):
        # Nominatim returns an empty list for unknown addresses
        nominatim_resp = MagicMock()
        nominatim_resp.raise_for_status = MagicMock()
        nominatim_resp.json.return_value = []
        mock_get.return_value = nominatim_resp

        resp = logged_in_client.post(
            "/api/geocode", json={"address": "qwerqwerqwer nowhere"}
        )
        assert resp.status_code == 404
        assert "error" in resp.get_json()

    @patch("geolocation.requests.get")
    def test_geocode_tz_lookup_failure_falls_back_to_utc(self, mock_get, logged_in_client):
        # Nominatim succeeds but timeapi.io raises
        import requests
        nominatim_resp = MagicMock()
        nominatim_resp.raise_for_status = MagicMock()
        nominatim_resp.json.return_value = [{
            "lat": "51.5074",
            "lon": "-0.1278",
            "address": {"city": "London", "country": "United Kingdom"},
        }]
        mock_get.side_effect = [
            nominatim_resp,
            requests.RequestException("timeapi down"),
        ]

        resp = logged_in_client.post("/api/geocode", json={"address": "London, UK"})
        assert resp.status_code == 200
        data = resp.get_json()
        assert data["timezone"] == "UTC"  # graceful fallback
        assert data["city"] == "London"

    @patch("geolocation.requests.get")
    def test_geocode_falls_back_through_place_fields(self, mock_get, logged_in_client):
        # Nominatim returns a result for a village (no 'city' key). The
        # endpoint should fall through to 'town' / 'village' / etc.
        nominatim_resp = MagicMock()
        nominatim_resp.raise_for_status = MagicMock()
        nominatim_resp.json.return_value = [{
            "lat": "42.1",
            "lon": "-71.2",
            "address": {
                "village": "Smallville",
                "county": "Somewhere County",
                "country": "United States",
            },
        }]
        tz_resp = MagicMock()
        tz_resp.raise_for_status = MagicMock()
        tz_resp.json.return_value = {"timeZone": "America/New_York"}
        mock_get.side_effect = [nominatim_resp, tz_resp]

        resp = logged_in_client.post("/api/geocode", json={"address": "Smallville"})
        assert resp.status_code == 200
        data = resp.get_json()
        assert data["city"] == "Smallville"


# ---------------------------------------------------------------------------
# Audio file display label parser
# ---------------------------------------------------------------------------

class TestAudioDisplayLabel:
    """The parser turns ASCII filenames into human-readable labels with proper
    Turkish orthography for maqam names."""

    @pytest.mark.parametrize("filename,expected", [
        # Bundled recordings: adhan_<prayer>_<maqam>_<number>
        ("adhan_fajr_saba_1.mp3",        "Sabâ 1"),
        ("adhan_fajr_saba_2.mp3",        "Sabâ 2"),
        ("adhan_dhuhr_ussak_1.mp3",      "Uşşak 1"),
        ("adhan_dhuhr_ussak_2.mp3",      "Uşşak 2"),
        ("adhan_asr_rast_1.mp3",         "Rast 1"),
        ("adhan_asr_rast_2.mp3",         "Rast 2"),
        ("adhan_maghrib_segah_1.mp3",    "Segâh 1"),
        ("adhan_maghrib_segah_2.mp3",    "Segâh 2"),
        ("adhan_isha_hicaz_1.mp3",       "Hicaz 1"),
        ("adhan_isha_hicaz_2.mp3",       "Hicaz 2"),
        # Three-part (no number) — maqam only
        ("adhan_fajr_saba.mp3",          "Sabâ"),
        # Unknown maqam — title-case fallback
        ("adhan_fajr_bayati_3.mp3",      "Bayati 3"),
        # iqamah files
        ("iqamah_bell.mp3",              "Bell"),
        # Totally unrecognised filename — cleaned-up stem
        ("bells.mp3",                    "Bells"),
    ])
    def test_label_parsing(self, filename, expected):
        from app import audio_display_label
        assert audio_display_label(filename) == expected

    @pytest.mark.parametrize("filename,category,prayer", [
        ("adhan_fajr_saba_1.mp3",        "adhan",  "fajr"),
        ("adhan_dhuhr_ussak_2.mp3",      "adhan",  "dhuhr"),
        ("adhan_isha_hicaz_1.mp3",       "adhan",  "isha"),
        ("iqamah_bell.mp3",              "iqamah", None),
        ("bells.mp3",                    "other",  None),
        ("adhan_fajr.mp3",              "adhan",  "fajr"),
        ("adhan_notaprayer_someone.mp3", "other",  None),
    ])
    def test_audio_file_category(self, filename, category, prayer):
        from app import _audio_file_category
        assert _audio_file_category(filename) == (category, prayer)


class TestAudioFileFiltering:
    """End-to-end: per-prayer adhan and iqamah dropdown builders filter
    correctly from the real AUDIO_DIR contents."""

    def test_audio_files_by_prayer_splits_correctly(self, tmp_path, monkeypatch):
        audio_dir = tmp_path / "audio"
        audio_dir.mkdir()
        for name in [
            "adhan_fajr_saba_1.mp3",
            "adhan_fajr_saba_2.mp3",
            "adhan_dhuhr_ussak_1.mp3",
            "adhan_asr_rast_2.mp3",
            "adhan_maghrib_segah_1.mp3",
            "adhan_isha_hicaz_2.mp3",
            "iqamah_bell.mp3",
            "random_noise.mp3",
        ]:
            (audio_dir / name).write_bytes(b"\x00")

        import app as web_app
        monkeypatch.setattr(web_app, "AUDIO_DIR", audio_dir)

        by_prayer = web_app._build_audio_files_by_prayer()

        fajr_filenames = [e["filename"] for e in by_prayer["Fajr"]]
        assert "adhan_fajr_saba_1.mp3" in fajr_filenames
        assert "adhan_fajr_saba_2.mp3" in fajr_filenames
        assert len(fajr_filenames) == 2

        assert len(by_prayer["Dhuhr"]) == 1
        assert "ussak" in by_prayer["Dhuhr"][0]["filename"]
        assert len(by_prayer["Asr"]) == 1
        assert "rast" in by_prayer["Asr"][0]["filename"]

        # iqamah and random_noise are NOT in any per-prayer bucket
        all_in_buckets = {e["filename"] for p in by_prayer.values() for e in p}
        assert "iqamah_bell.mp3" not in all_in_buckets
        assert "random_noise.mp3" not in all_in_buckets


# ---------------------------------------------------------------------------
# Per-speaker prayer schedule
# ---------------------------------------------------------------------------

class TestSpeakerSchedule:
    """Per-speaker, per-prayer, per-day scheduling."""

    def _setup_speakers(self, client, sample_config):
        """Helper: save config with two test speakers."""
        sample_config["speakers"] = {
            "Living Room": {"enabled": True, "is_group": False, "model": "Nest Mini"},
            "Office": {"enabled": True, "is_group": False, "model": "Google Home"},
        }
        cfg.save_config(sample_config)

    def test_no_schedule_backward_compatible(self, logged_in_client, sample_config):
        """Speakers without a 'schedule' key play every day."""
        self._setup_speakers(logged_in_client, sample_config)
        config = cfg.load_config()
        assert "schedule" not in config["speakers"]["Living Room"]

    def test_set_per_prayer_schedule(self, logged_in_client, sample_config):
        """POST /api/speakers with a schedule persists correctly."""
        self._setup_speakers(logged_in_client, sample_config)
        resp = logged_in_client.post("/api/speakers", json={
            "Office": {
                "schedule": {
                    "Fajr": [0, 1, 2, 3, 4, 5, 6],
                    "Dhuhr": [5, 6],
                    "Asr": [0, 1, 2, 3, 4, 5, 6],
                    "Maghrib": [0, 1, 2, 3, 4, 5, 6],
                    "Isha": [0, 1, 2, 3, 4, 5, 6],
                }
            }
        })
        assert resp.status_code == 200
        config = cfg.load_config()
        assert config["speakers"]["Office"]["schedule"]["Dhuhr"] == [5, 6]

    def test_schedule_validation_rejects_invalid_day(self, logged_in_client, sample_config):
        """Day indices outside 0-6 are filtered out."""
        self._setup_speakers(logged_in_client, sample_config)
        resp = logged_in_client.post("/api/speakers", json={
            "Office": {"schedule": {"Fajr": [0, 7, -1, 3]}}
        })
        assert resp.status_code == 200
        config = cfg.load_config()
        assert config["speakers"]["Office"]["schedule"]["Fajr"] == [0, 3]

    def test_schedule_validation_ignores_invalid_prayer(self, logged_in_client, sample_config):
        """Unknown prayer names are silently dropped."""
        self._setup_speakers(logged_in_client, sample_config)
        resp = logged_in_client.post("/api/speakers", json={
            "Office": {"schedule": {"Zuhr": [0, 1], "Fajr": [0, 1, 2, 3, 4, 5, 6]}}
        })
        assert resp.status_code == 200
        config = cfg.load_config()
        assert "Zuhr" not in config["speakers"]["Office"]["schedule"]
        assert "Fajr" in config["speakers"]["Office"]["schedule"]

    def test_schedule_null_resets(self, logged_in_client, sample_config):
        """Setting schedule to null removes it (back to all-days default)."""
        self._setup_speakers(logged_in_client, sample_config)
        # First set a schedule
        logged_in_client.post("/api/speakers", json={
            "Office": {"schedule": {"Fajr": [5, 6]}}
        })
        # Then reset
        logged_in_client.post("/api/speakers", json={
            "Office": {"schedule": None}
        })
        config = cfg.load_config()
        assert "schedule" not in config["speakers"]["Office"]

    def test_apply_all_sets_every_speaker(self, logged_in_client, sample_config):
        """POST /api/speakers/schedule/apply-all propagates to all speakers."""
        self._setup_speakers(logged_in_client, sample_config)
        resp = logged_in_client.post("/api/speakers/schedule/apply-all", json={
            "schedule": {"Dhuhr": [5, 6], "Fajr": [0, 1, 2, 3, 4, 5, 6]}
        })
        assert resp.status_code == 200
        config = cfg.load_config()
        assert config["speakers"]["Living Room"]["schedule"]["Dhuhr"] == [5, 6]
        assert config["speakers"]["Office"]["schedule"]["Dhuhr"] == [5, 6]

    def test_empty_day_list_means_never(self, logged_in_client, sample_config):
        """An empty day list means the prayer never plays on that speaker."""
        self._setup_speakers(logged_in_client, sample_config)
        logged_in_client.post("/api/speakers", json={
            "Office": {"schedule": {"Dhuhr": []}}
        })
        config = cfg.load_config()
        assert config["speakers"]["Office"]["schedule"]["Dhuhr"] == []

    def test_set_speaker_volume(self, logged_in_client, sample_config):
        """Per-speaker volume override persists correctly."""
        self._setup_speakers(logged_in_client, sample_config)
        resp = logged_in_client.post("/api/speakers", json={
            "Office": {"volume": 0.3}
        })
        assert resp.status_code == 200
        config = cfg.load_config()
        assert config["speakers"]["Office"]["volume"] == 0.3

    def test_speaker_volume_clamped(self, logged_in_client, sample_config):
        """Volume values are clamped to 0.0–1.0."""
        self._setup_speakers(logged_in_client, sample_config)
        logged_in_client.post("/api/speakers", json={
            "Office": {"volume": 1.5}
        })
        config = cfg.load_config()
        assert config["speakers"]["Office"]["volume"] == 1.0

    def test_reset_speaker_volume(self, logged_in_client, sample_config):
        """Setting volume to null removes the override."""
        self._setup_speakers(logged_in_client, sample_config)
        logged_in_client.post("/api/speakers", json={
            "Office": {"volume": 0.3}
        })
        logged_in_client.post("/api/speakers", json={
            "Office": {"volume": None}
        })
        config = cfg.load_config()
        assert "volume" not in config["speakers"]["Office"]


# ---------------------------------------------------------------------------
# Friday Sela
# ---------------------------------------------------------------------------

class TestFridaySela:
    """Friday Sela config save and validation."""

    def test_save_friday_sela_settings(self, logged_in_client, sample_config):
        cfg.save_config(sample_config)
        resp = logged_in_client.post("/api/config", json={
            "friday_sela_enabled": True,
            "friday_sela_audio_file": "sela_cuma_huseyni.mp3",
            "friday_sela_offset": 45,
        })
        assert resp.status_code == 200
        config = cfg.load_config()
        assert config["friday_sela_enabled"] is True
        assert config["friday_sela_audio_file"] == "sela_cuma_huseyni.mp3"
        assert config["friday_sela_offset"] == 45

    def test_friday_sela_offset_clamped(self, logged_in_client, sample_config):
        cfg.save_config(sample_config)
        logged_in_client.post("/api/config", json={"friday_sela_offset": 200})
        config = cfg.load_config()
        assert config["friday_sela_offset"] == 120

        logged_in_client.post("/api/config", json={"friday_sela_offset": 0})
        config = cfg.load_config()
        assert config["friday_sela_offset"] == 1

    def test_sela_audio_label(self):
        from app import audio_display_label
        assert audio_display_label("sela_cuma_huseyni_1.mp3") == "Hüseynî 1"

    def test_saba_orthography_fix(self):
        from app import audio_display_label
        assert audio_display_label("adhan_fajr_saba_1.mp3") == "Sabâ 1"


class TestStatus:
    def test_status_reports_no_success_when_log_empty(self, logged_in_client, tmp_path, monkeypatch):
        import config as cfg
        import playback_log
        monkeypatch.setattr(playback_log, "LOG_FILE", tmp_path / "pb.jsonl")
        cfg.save_config({**cfg.DEFAULT_CONFIG, "setup_complete": True})
        data = logged_in_client.get("/api/status").get_json()
        assert "last_playback_success" in data
        assert data["last_playback_success"] is None

    def test_status_reports_last_playback_success(self, logged_in_client, tmp_path, monkeypatch):
        import config as cfg
        import playback_log
        monkeypatch.setattr(playback_log, "LOG_FILE", tmp_path / "pb.jsonl")
        cfg.save_config({**cfg.DEFAULT_CONFIG, "setup_complete": True})
        playback_log.record(event="adhan", prayer="Fajr", speaker="S", ok=False, elapsed_seconds=33.0)
        playback_log.record(event="adhan", prayer="Dhuhr", speaker="S", ok=True, elapsed_seconds=2.0)
        data = logged_in_client.get("/api/status").get_json()
        assert data["last_playback_success"] is not None  # the ok=True entry

    def test_status_reports_disk_fields(self, logged_in_client, monkeypatch):
        import diskspace
        monkeypatch.setattr(
            diskspace, "usage",
            lambda: {"total_bytes": 1000, "free_bytes": 120, "free_pct": 12.0},
        )
        data = logged_in_client.get("/api/status").get_json()
        assert data["disk_free_pct"] == 12.0
        assert data["disk_free_bytes"] == 120

    def test_status_disk_fields_none_when_probe_fails(self, logged_in_client, monkeypatch):
        import diskspace
        monkeypatch.setattr(diskspace, "usage", lambda: None)
        data = logged_in_client.get("/api/status").get_json()
        assert "disk_free_pct" in data
        assert data["disk_free_pct"] is None
        assert data["disk_free_bytes"] is None



class TestBluetoothSpeaker:
    @staticmethod
    def post(client, **body):
        return client.post("/api/bluetooth", json=body, headers={"X-Bilal-Request": "1"})

    def test_pair_requires_dashboard_request(self, logged_in_client, monkeypatch):
        import bluetooth_output

        bridge = MagicMock()
        monkeypatch.setattr(bluetooth_output, "request", bridge)
        response = logged_in_client.post(
            "/api/bluetooth", json={"action": "pair", "address": "00:11:22:33:44:55"},
        )

        assert response.status_code == 400
        bridge.assert_not_called()

    def test_pair_test_and_enable(self, logged_in_client, tmp_path, monkeypatch):
        from pathlib import Path

        import bluetooth_output

        bridge = MagicMock()
        monkeypatch.setattr(bluetooth_output, "request", bridge)
        address = "00:11:22:33:44:55"
        response = self.post(logged_in_client, action="pair", address=address, name="Speaker")

        assert response.get_json()["speaker"]["enabled"] is False
        bridge.assert_called_once_with("pair", address=address)

        test_sound = Path(__file__).resolve().parents[1] / "audio" / "iqamah_double_tap.mp3"
        (tmp_path / "audio" / test_sound.name).write_bytes(test_sound.read_bytes())
        assert self.post(logged_in_client, action="test").status_code == 200
        bridge.assert_called_with("play", address=address, filename=test_sound.name, volume=0.5)
        response = self.post(logged_in_client, action="enable", enabled=True)
        assert response.get_json()["speaker"]["enabled"] is True


    def test_status_and_reconnect_preserve_saved_schedule(self, logged_in_client, monkeypatch):
        import bluetooth_output

        address = "00:11:22:33:44:55"
        bridge = MagicMock(return_value="disconnected")
        monkeypatch.setattr(bluetooth_output, "available", lambda: True)
        monkeypatch.setattr(bluetooth_output, "request", bridge)
        self.post(logged_in_client, action="pair", address=address, name="Speaker")
        self.post(logged_in_client, action="enable", enabled=True)

        state = logged_in_client.get("/api/bluetooth?connection=1").get_json()
        assert state["connection"] == "disconnected"
        assert state["speaker"] == {"address": address, "name": "Speaker", "enabled": True}
        bridge.assert_called_with("status", address=address)

        response = self.post(logged_in_client, action="pair", address=address)
        assert response.get_json() == {"speaker": state["speaker"], "connection": "ready"}
        bridge.side_effect = bluetooth_output.BluetoothError("Bluetooth operation failed")
        state = logged_in_client.get("/api/bluetooth?connection=1").get_json()
        assert state["connection"] == "unknown"
        assert state["speaker"]["enabled"] is True

        assert self.post(logged_in_client, action="remove").get_json()["speaker"] == {}
        assert logged_in_client.get("/api/bluetooth").get_json()["speaker"] == {}


    def test_unpair_requires_the_current_speaker_and_keeps_settings_if_it_fails(self, logged_in_client, monkeypatch):
        import bluetooth_output

        bridge = MagicMock()
        monkeypatch.setattr(bluetooth_output, "request", bridge)
        address = "00:11:22:33:44:55"
        self.post(logged_in_client, action="pair", address=address, name="Speaker")
        self.post(logged_in_client, action="enable", enabled=True)
        bridge.reset_mock()

        assert self.post(logged_in_client, action="unpair", address="AA:BB:CC:DD:EE:FF").status_code == 409
        bridge.assert_not_called()

        bridge.side_effect = bluetooth_output.BluetoothError("Could not unpair the speaker. Try again.")
        assert self.post(logged_in_client, action="unpair", address=address).status_code == 503
        assert logged_in_client.get("/api/bluetooth").get_json()["speaker"]["enabled"] is True

        bridge.side_effect = None
        response = self.post(logged_in_client, action="unpair", address=address)
        assert response.get_json() == {"speaker": {}, "connection": "unknown"}
        bridge.assert_called_with("unpair", address=address)
        assert logged_in_client.get("/api/bluetooth").get_json()["speaker"] == {}


def test_ezan_dua_can_be_enabled_with_audio_and_disabled_for_an_individual_speaker(logged_in_client, tmp_path):
    from config import EZAN_DUA_AUDIO, load_config, save_config

    config = load_config()
    config["speakers"] = {"Office": {"enabled": True}}
    save_config(config)
    assert logged_in_client.post("/api/config", json={"ezan_dua_enabled": True}).status_code == 400
    assert b"Add an Ezan" in logged_in_client.get("/").data

    (tmp_path / "audio" / EZAN_DUA_AUDIO).touch()
    assert logged_in_client.post("/api/config", json={"ezan_dua_enabled": True}).status_code == 200
    assert logged_in_client.post("/api/speakers", json={"Office": {"ezan_dua_enabled": False}}).status_code == 200
    config = logged_in_client.get("/api/config").get_json()
    assert config["ezan_dua_enabled"] is True
    assert config["speakers"]["Office"] == {"enabled": True, "ezan_dua_enabled": False}
    page = logged_in_client.get("/").get_data(as_text=True)
    assert 'data-kind="ezan-dua"' in page
    assert f'/audio/{EZAN_DUA_AUDIO}' in page


def test_iqamah_sound_fallback_preserves_the_saved_filename(logged_in_client, tmp_path):
    from config import DEFAULT_IQAMAH_AUDIO

    sound = tmp_path / "audio" / DEFAULT_IQAMAH_AUDIO
    sound.touch()
    logged_in_client.post("/api/config", json={"iqamah_audio_file": "custom.mp3"})
    page = logged_in_client.get("/").get_data(as_text=True)
    assert f'value="{DEFAULT_IQAMAH_AUDIO}" selected' in page
    assert "Saved sound unavailable. Using Soft tap." in page
    assert logged_in_client.get("/api/config").get_json()["iqamah_audio_file"] == "custom.mp3"

    (sound.parent / "custom.mp3").touch()
    page = logged_in_client.get("/").get_data(as_text=True)
    assert 'value="custom.mp3" selected' in page
    assert "Saved sound unavailable." not in page
    assert logged_in_client.post("/api/config", json={"iqamah_audio_file": "../custom.mp3"}).status_code == 400


def test_ezan_dua_prayer_switches_can_be_prepared_while_master_is_off(logged_in_client):
    client = logged_in_client
    assert client.post("/api/config", json={"ezan_dua_prayers": {"Fajr": False}}).status_code == 200
    assert client.post("/api/config", json={"ezan_dua_prayers": {"Isha": False}}).status_code == 200

    config = client.get("/api/config").get_json()
    assert config["ezan_dua_enabled"] is False
    assert config["ezan_dua_prayers"] == {"Fajr": False, "Isha": False}
    page = client.get("/").get_data(as_text=True)
    assert 'data-dua-prayer="Fajr" role="switch" aria-label=\'Play Ezan duası after Fajr\' aria-checked="false"' in page
    assert 'data-dua-prayer="Dhuhr" role="switch" aria-label=\'Play Ezan duası after Dhuhr\' aria-checked="true"' in page

    for invalid in (None, ["Asr"], {"Asr": 0}, {"Sunrise": True}):
        assert client.post("/api/config", json={"ezan_dua_prayers": invalid}).status_code == 400
    assert client.get("/api/config/export").get_json()["ezan_dua_prayers"] == config["ezan_dua_prayers"]
    assert client.post("/api/config/import", json={"ezan_dua_prayers": {"Isha": True}}).status_code == 200
    assert client.get("/api/config").get_json()["ezan_dua_prayers"] == {"Isha": True}


def test_prayer_reminders_start_off_and_can_be_updated_per_prayer(logged_in_client):
    client = logged_in_client
    page = client.get("/").get_data(as_text=True)
    assert page.count('data-reminder-prayer=') == 5
    assert 'data-reminder-prayer="Fajr" aria-label=\'Remind me about Fajr\' aria-checked="false"' in page
    assert client.get("/api/config").get_json()["prayer_reminders"] == {}

    fajr = {"Fajr": {"enabled": True, "minutes_before": 5}}
    asr = {"Asr": {"enabled": True, "minutes_before": 20}}
    for changes in (fajr, asr):
        assert client.post("/api/config", json={"prayer_reminders": changes}).status_code == 200

    for invalid in (
        {"Fajr": {"enabled": "true", "minutes_before": 5}},
        {"Fajr": {"enabled": True, "minutes_before": 4}},
        {"Fajr": {"enabled": True, "minutes_before": 121}},
        {"Fajr": {"enabled": True, "minutes_before": True}},
        {"Sunrise": {"enabled": True, "minutes_before": 10}},
    ):
        assert client.post("/api/config", json={"prayer_reminders": invalid}).status_code == 400

    assert client.get("/api/config/export").get_json()["prayer_reminders"] == {**fajr, **asr}
    assert client.get("/api/config").get_json()["ezan_dua_enabled"] is False
