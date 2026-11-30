import datetime as dt
from unittest.mock import Mock
from zoneinfo import ZoneInfo

import adhan_scheduler as scheduler
import prayer_reminders as reminders

UTC = dt.timezone.utc


def time_on(day, hour, minute=0, zone=UTC):
    return dt.datetime.combine(day, dt.time(hour, minute), zone)


def test_reminders_use_five_distinct_boundaries_and_individual_lead_times(monkeypatch):
    day = dt.date(2026, 11, 29)
    times = {
        "Fajr": time_on(day, 5),
        "Sunrise": time_on(day, 6, 30),
        "Dhuhr": time_on(day, 12),
        "Asr": time_on(day, 15),
        "Maghrib": time_on(day, 17),
        "Isha": time_on(day, 18),
    }
    monkeypatch.setattr(reminders, "_solar_boundaries", lambda *_: (time_on(day, 17), time_on(day, 16, 20)))
    config = {"prayer_reminders": {
        "Fajr": {"enabled": True, "minutes_before": 5},
        "Dhuhr": {"enabled": False, "minutes_before": 15},
        "Asr": {"enabled": True, "minutes_before": 20},
    }}

    assert reminders.reminder_times(config, day, times, time_on(day + dt.timedelta(days=1), 5)) == {
        "Fajr": time_on(day, 6, 25),
        "Dhuhr": time_on(day, 14, 45),
        "Asr": time_on(day, 16),
        "Maghrib": time_on(day, 17, 50),
        "Isha": time_on(day, 22, 50),
    }
    assert all(not entry["enabled"] for entry in reminders.reminder_settings({}).values())


def test_reminder_is_omitted_if_outside_prayer_window_or_boundary_is_unavailable(monkeypatch):
    day = dt.date(2026, 11, 29)
    monkeypatch.setattr(reminders, "_solar_boundaries", lambda *_: (time_on(day, 17), None))
    times = {
        "Fajr": time_on(day, 5),
        "Sunrise": time_on(day, 6),
        "Asr": time_on(day, 15),
        "Isha": time_on(day, 18),
    }
    config = {"prayer_reminders": {"Fajr": {"enabled": True, "minutes_before": 120}}}

    assert reminders.reminder_times(config, day, times) == {}


def test_solar_kerahat_varies_with_location_and_season():
    winter, summer = dt.date(2026, 1, 15), dt.date(2026, 7, 15)

    def lead(latitude, longitude, date):
        sunset, kerahat = reminders._solar_boundaries({"latitude": latitude, "longitude": longitude}, date)
        assert dt.timedelta(minutes=15) < sunset - kerahat < dt.timedelta(minutes=100)
        return sunset - kerahat

    winter_seattle = lead(47.60, -122.33, winter)
    assert winter_seattle != lead(47.60, -122.33, summer)
    assert winter_seattle != lead(41.01, 28.98, winter)


def test_night_midpoint_uses_elapsed_time_and_can_fall_after_midnight(monkeypatch):
    tz = ZoneInfo("America/Los_Angeles")
    day = dt.date(2026, 10, 31)
    next_day = day + dt.timedelta(days=1)
    sunset = time_on(day, 18, zone=tz).astimezone(UTC)
    monkeypatch.setattr(reminders, "_solar_boundaries", lambda *_: (sunset, None))
    times = {"Isha": time_on(day, 19, zone=tz)}
    next_fajr = time_on(next_day, 6, zone=tz)

    assert reminders.reminder_times({}, day, times, next_fajr)["Isha"] == time_on(next_day, 0, 20, tz)


def test_scheduler_carries_last_nights_isha_into_the_new_day(monkeypatch):
    day = dt.date(2026, 10, 31)
    next_day = day + dt.timedelta(days=1)
    tonight = time_on(next_day, 22)
    previous = time_on(next_day, 0, 20)
    runner = scheduler.AdhanSchedulerService()
    runner.scheduler = Mock()
    today_times = {"Fajr": time_on(next_day, 6)}
    config = {"prayer_reminders": {"Isha": {"enabled": True, "minutes_before": 10}}}
    monkeypatch.setattr(scheduler, "compute_reminder_times", lambda *_a, **_k: {
        "Isha": tonight, "Fajr": time_on(next_day, 7),
    })
    monkeypatch.setattr(scheduler, "_reminder_prayer_times", lambda *_: {})
    monkeypatch.setattr(scheduler, "reminder_times", lambda *_: {"Isha": previous})

    runner._schedule_prayer_reminders({}, today_times, time_on(next_day, 0, 1))
    runner.scheduler.add_job.assert_not_called()
    runner._schedule_prayer_reminders(config, today_times, time_on(next_day, 0, 1))

    assert [(call.kwargs["args"], call.kwargs["run_date"]) for call in runner.scheduler.add_job.call_args_list] == [
        (["Isha", next_day], tonight), (["Isha", day], previous),
    ]
    assert len(set(runner._job_ids)) == 2


def test_after_midnight_reminder_follows_previous_days_speaker_schedule():
    saturday = dt.date(2026, 10, 31)
    speakers = {
        "Saturday": {"schedule": {"Isha": [5]}},
        "Sunday": {"schedule": {"Isha": [6]}},
    }
    active = scheduler._filter_by_schedule(
        list(speakers), speakers, "Isha", "America/Los_Angeles", schedule_key="schedule", prayer_date=saturday,
    )
    assert active == ["Saturday"]


def test_trigger_rechecks_opt_in_and_quiet_hours(monkeypatch, tmp_path):
    (tmp_path / reminders.REMINDER_AUDIO).touch()
    settings = {"skip_prayers": ["Fajr"]}
    cast = Mock()
    quiet = Mock(return_value=False)
    monkeypatch.setattr(scheduler, "AUDIO_DIR", tmp_path)
    monkeypatch.setattr(scheduler, "load_config", lambda: settings)
    monkeypatch.setattr(scheduler, "_play_cast", cast)
    monkeypatch.setattr(scheduler, "_is_dnd_active", quiet)
    day = dt.date(2026, 11, 29)

    scheduler.trigger_prayer_reminder("Fajr", day)
    cast.assert_not_called()
    settings["prayer_reminders"] = {"Fajr": {"enabled": True, "minutes_before": 10}}
    quiet.return_value = True
    scheduler.trigger_prayer_reminder("Fajr", day)
    cast.assert_not_called()
    quiet.return_value = False
    scheduler.trigger_prayer_reminder("Fajr", day)
    cast.assert_called_once_with(
        reminders.REMINDER_AUDIO, settings, "Prayer reminder (Fajr)", "Fajr", "prayer_reminder",
        prayer_date=day,
    )
