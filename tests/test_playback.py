"""Tests for the cast playback fan-out — timeout, abort, no-double-log."""

import threading
import time
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

import discovery


def _make_device(name: str, *, status_after_wait=True):
    """A MagicMock shaped like a pychromecast.Chromecast.

    ``status_after_wait`` mimics whether the connection actually completed —
    set to ``None`` to force ``_play_once`` to raise TimeoutError.
    """
    dev = MagicMock()
    dev.cast_info.friendly_name = name
    dev.cast_info.cast_type = "cast"
    dev.status = "ok" if status_after_wait else None
    dev.wait = MagicMock(return_value=None)
    dev.set_volume = MagicMock()
    dev.disconnect = MagicMock()
    dev.media_controller = MagicMock()
    def load(content_id, *_args, **_kwargs):
        listener = dev.media_controller.register_status_listener.call_args.args[0]
        listener.new_media_status(_media_status(content_id))

    dev.media_controller.play_media.side_effect = load
    return dev


def _media_status(content_id, *, session=1, state="PLAYING", position=0.5, reason=None, duration=None):
    return SimpleNamespace(
        content_id=content_id, media_session_id=session, player_state=state,
        current_time=position, idle_reason=reason, duration=duration,
    )


class TestPlayOnceTimeout:
    def test_raises_when_device_not_ready_after_wait(self):
        dev = _make_device("Hung", status_after_wait=False)
        with pytest.raises(TimeoutError):
            discovery._play_once(dev, "http://x/a.mp3", "audio/mpeg", 0.5)
        # set_volume / play_media must not be invoked against a dead socket
        dev.set_volume.assert_not_called()
        dev.media_controller.play_media.assert_not_called()

    def test_passes_explicit_wait_timeout(self):
        dev = _make_device("Ready")
        discovery._play_once(dev, "http://x/a.mp3", "audio/mpeg", 0.5)
        # First positional/kwarg call to wait() must carry the cap
        kwargs = dev.wait.call_args.kwargs
        assert kwargs.get("timeout") == discovery.CAST_WAIT_TIMEOUT_SECONDS


class TestPlayOnAllTimeout:
    """play_on_all must enforce PLAY_DEADLINE_SECONDS as an absolute budget,
    record a timeout for each laggard, and disconnect their casts so the
    daemon thread can't replay the adhan hours later."""

    def test_timeout_reported_and_device_disconnected(self, monkeypatch):
        # Compress the deadline so the test is fast — the behaviour we care
        # about (timeout → disconnect → no phantom log) is independent of
        # the actual number of seconds.
        monkeypatch.setattr(discovery, "PLAY_DEADLINE_SECONDS", 1)

        # Simulate a worker that never returns within the deadline.
        block = threading.Event()

        def _hang(*args, **kwargs):
            block.wait(timeout=10)  # released by the test at the end
            return MagicMock()

        monkeypatch.setattr(discovery, "play_on_chromecast", _hang)

        dev = _make_device("Hung")
        results_logged: list[tuple] = []

        def on_result(name, ok, elapsed, error):
            results_logged.append((name, ok, elapsed, error))

        t0 = time.time()
        results = discovery.play_on_all(
            {"Hung": dev}, ["Hung"], "http://x/a.mp3",
            on_result=on_result,
        )
        elapsed_total = time.time() - t0

        assert results == {"Hung": False}
        assert elapsed_total < 3  # we used a 1s deadline; even with disconnect overhead
        dev.disconnect.assert_called_once()
        # The parent's timeout row is the only one logged.
        assert len(results_logged) == 1
        assert results_logged[0][:2] == ("Hung", False)
        assert results_logged[0][3] == "timeout"

        block.set()  # let the worker unwind so the daemon thread can exit

    def test_no_phantom_log_when_worker_completes_after_deadline(self, monkeypatch):
        """The headline bug: hung daemon threads would complete hours later
        and log a second 'OK' row, prompting the speaker to play the adhan
        at 3 AM.  After the deadline, on_result must never fire for that
        speaker again — even if the worker eventually returns success."""
        monkeypatch.setattr(discovery, "PLAY_DEADLINE_SECONDS", 1)

        late_done = threading.Event()
        worker_entered = threading.Event()

        def _late_success(*args, **kwargs):
            worker_entered.set()
            # Block past the deadline, then return True — the late completion
            # the bug-report screenshot was reading as a 3 AM "OK".
            time.sleep(2)
            late_done.set()
            return MagicMock()

        monkeypatch.setattr(discovery, "play_on_chromecast", _late_success)

        dev = _make_device("Slow")
        on_result_calls: list[tuple] = []

        def on_result(name, ok, elapsed, error):
            on_result_calls.append((name, ok, elapsed, error))

        discovery.play_on_all(
            {"Slow": dev}, ["Slow"], "http://x/a.mp3",
            on_result=on_result,
        )

        # Wait until the worker actually finishes, then give the discarding
        # branch a beat to execute.  If the fix is wrong, on_result would
        # see a second invocation here.
        assert late_done.wait(timeout=5)
        time.sleep(0.2)

        timeouts = [c for c in on_result_calls if c[3] == "timeout"]
        non_timeouts = [c for c in on_result_calls if c[3] != "timeout"]
        assert len(timeouts) == 1, on_result_calls
        assert non_timeouts == [], (
            "Late worker completion logged a phantom result — this is the "
            "3 AM mass-replay bug"
        )

    def test_absolute_deadline_does_not_compound_across_speakers(self, monkeypatch):
        """With N hung speakers, total wall-clock must stay near the
        deadline.  Per-thread join(timeout=...) compounded to N*deadline
        and let workers stay alive long enough to fire after the next
        Nest reboot."""
        monkeypatch.setattr(discovery, "PLAY_DEADLINE_SECONDS", 1)

        block = threading.Event()

        def _hang(*args, **kwargs):
            block.wait(timeout=10)
            return MagicMock()

        monkeypatch.setattr(discovery, "play_on_chromecast", _hang)

        devices = {f"S{i}": _make_device(f"S{i}") for i in range(4)}
        t0 = time.time()
        discovery.play_on_all(devices, list(devices), "http://x/a.mp3")
        elapsed = time.time() - t0
        block.set()

        # Absolute budget = 1s.  Allow generous slack for thread startup +
        # the disconnect loop, but reject anything that smells like N*1s.
        assert elapsed < 2.5, f"play_on_all took {elapsed:.2f}s — deadline is compounding"

    def test_playback_connections_stay_open_until_receiver_finishes(self):
        dev = _make_device("Fast")
        dev.cast_info.cast_type = "audio"
        done = threading.Event()
        reported = []

        def on_result(name, ok, elapsed, error):
            reported.append((name, ok, error))
            done.set()

        results = discovery.play_on_all(
            {"Fast": dev}, ["Fast"], "http://x/a.mp3", on_result=on_result,
        )

        assert results == {"Fast": True}
        assert not done.is_set()
        dev.disconnect.assert_not_called()

        controller = dev.media_controller
        content_id = controller.play_media.call_args.args[0]
        listener = controller.register_status_listener.call_args.args[0]
        listener.new_media_status(_media_status(content_id, state="IDLE", position=12, reason="FINISHED"))

        assert done.wait(timeout=2)
        assert reported == [("Fast", True, None)]
        dev.disconnect.assert_called_once()


class TestPlayOnChromecastRetriesTimeout:
    def test_timeout_error_triggers_retry(self, monkeypatch):
        """A TimeoutError on the first attempt must be caught and retried —
        the bug pattern was a stuck device.wait() with no recovery path."""
        dev = _make_device("Flaky")
        calls = []
        playback = MagicMock()

        def _play_once(device, *args, **kwargs):
            calls.append(1)
            if len(calls) == 1:
                raise TimeoutError("wait timed out")
            return playback

        monkeypatch.setattr(discovery, "_play_once", _play_once)
        # Shrink the retry sleep so the test isn't slow
        monkeypatch.setattr(discovery.time, "sleep", lambda *_: None)

        result = discovery.play_on_chromecast(dev, "http://x/a.mp3")
        assert result is playback
        assert len(calls) == 2


class TestDisconnectAll:
    """Disconnecting devices after use is what prevents the pychromecast
    socket-worker reconnect storm that floods logs and fills the disk."""

    def test_disconnects_every_device(self):
        d1 = _make_device("A")
        d2 = _make_device("B")
        discovery.disconnect_all({"A": d1, "B": d2})
        d1.disconnect.assert_called_once()
        d2.disconnect.assert_called_once()

    def test_swallows_disconnect_errors(self):
        bad = _make_device("Bad")
        bad.disconnect.side_effect = RuntimeError("boom")
        discovery.disconnect_all({"Bad": bad})  # must not raise

    def test_empty_map_is_noop(self):
        discovery.disconnect_all({})  # must not raise


class TestWakeSettle:
    """Display/hub devices need a beat after connect to launch their media
    receiver, or the first cast wakes them and immediately 'hangs up'."""

    def _capture_sleeps(self, monkeypatch):
        slept = []
        monkeypatch.setattr(discovery.time, "sleep", lambda s: slept.append(s))
        return slept

    def test_display_device_gets_wake_settle(self, monkeypatch):
        slept = self._capture_sleeps(monkeypatch)
        dev = _make_device("Display")
        dev.cast_info.cast_type = "cast"  # Nest Hub / Chromecast
        discovery._play_once(dev, "http://x/a.mp3", "audio/mpeg", 0.5)
        assert discovery.DISPLAY_WAKE_SETTLE_SECONDS in slept
        dev.media_controller.play_media.assert_called_once()
        assert dev.media_controller.play_media.call_args.kwargs["stream_type"] == "BUFFERED"

    def test_audio_speaker_takes_no_settle_penalty(self, monkeypatch):
        slept = self._capture_sleeps(monkeypatch)
        dev = _make_device("Office speaker")
        dev.cast_info.cast_type = "audio"  # Nest Mini — ready immediately
        discovery._play_once(dev, "http://x/a.mp3", "audio/mpeg", 0.5)
        assert slept == []

    def test_group_keeps_volume_stagger(self, monkeypatch):
        slept = self._capture_sleeps(monkeypatch)
        dev = _make_device("Upstairs")
        dev.cast_info.cast_type = "group"
        discovery._play_once(dev, "http://x/a.mp3", "audio/mpeg", 0.5)
        assert discovery.GROUP_VOLUME_STAGGER_SECONDS in slept

    def test_unknown_type_defaults_to_settle(self, monkeypatch):
        slept = self._capture_sleeps(monkeypatch)
        dev = _make_device("Mystery")
        dev.cast_info.cast_type = "something-new"
        discovery._play_once(dev, "http://x/a.mp3", "audio/mpeg", 0.5)
        assert discovery.DISPLAY_WAKE_SETTLE_SECONDS in slept


class TestPlayOnSpeakersReleasesConnections:
    """``_play_on_speakers`` must disconnect every device it opened — leaving
    them connected is what let worker threads accumulate into the 53GB-log storm.
    """

    def _config(self):
        return {
            "volume": 0.5,
            "timezone": "UTC",
            "speakers": {"Office": {"enabled": True}},
        }

    def test_transfers_connections_to_playback_workers(self, monkeypatch):
        import adhan_scheduler as sch

        dev = _make_device("Office")
        monkeypatch.setattr(sch, "_filter_by_schedule", lambda enabled, *a, **k: enabled)
        monkeypatch.setattr(sch, "_resolve_devices", lambda *a, **k: {"Office": dev})
        monkeypatch.setattr(sch, "play_on_all", lambda *a, **k: {"Office": True})
        monkeypatch.setattr(sch.heartbeat, "ping_success", lambda *a, **k: None)

        sch._play_on_speakers("http://x/a.mp3", self._config(), "Test", "Dhuhr")
        dev.disconnect.assert_not_called()

    def test_disconnects_even_when_play_raises(self, monkeypatch):
        import adhan_scheduler as sch

        dev = _make_device("Office")
        monkeypatch.setattr(sch, "_filter_by_schedule", lambda enabled, *a, **k: enabled)
        monkeypatch.setattr(sch, "_resolve_devices", lambda *a, **k: {"Office": dev})

        def boom(*_a, **_k):
            raise RuntimeError("cast exploded")

        monkeypatch.setattr(sch, "play_on_all", boom)

        # Should swallow the error (logged) AND still disconnect in the finally.
        sch._play_on_speakers("http://x/a.mp3", self._config(), "Test", "Dhuhr")
        dev.disconnect.assert_called_once()


def test_scheduled_bluetooth_can_play_without_a_lan_route(monkeypatch, tmp_path):
    import adhan_scheduler as scheduler

    path = tmp_path / "adhan.mp3"
    path.touch()
    speaker = {"name": "Bluetooth speaker", "address": "00:11:22:33:44:55", "enabled": True}
    config = {"bluetooth_speaker": speaker, "volume": 0.3}
    bridge = MagicMock()
    record = MagicMock()
    monkeypatch.setattr(scheduler, "AUDIO_DIR", tmp_path)
    monkeypatch.setattr(scheduler, "load_config", lambda: config)
    monkeypatch.setattr(scheduler, "_resolve_audio_file", lambda *_: path.name)
    monkeypatch.setattr(scheduler, "_get_local_ip", lambda: None)
    monkeypatch.setattr(scheduler.bluetooth_output, "request", bridge)
    monkeypatch.setattr(scheduler.playback_log, "record", record)
    monkeypatch.setattr(scheduler.heartbeat, "ping_success", MagicMock())

    scheduler.trigger_adhan("Fajr")

    bridge.assert_called_once_with("play", address=speaker["address"], filename=path.name, volume=0.3)
    assert record.call_args.kwargs["ok"] is True


def test_cast_requires_progress_from_the_requested_recording(monkeypatch):
    import cast_playback

    monkeypatch.setattr(cast_playback, "START_SECONDS", 0)
    device = _make_device("Speaker")
    device.cast_info.cast_type = "audio"
    controller = device.media_controller

    def load(content_id, *_args, **_kwargs):
        listener = controller.register_status_listener.call_args.args[0]
        listener.new_media_status(_media_status("old recording", position=75))
        listener.new_media_status(_media_status(content_id, state="BUFFERING", position=0))
        listener.new_media_status(_media_status(content_id, state="PLAYING", position=0))

    controller.play_media.side_effect = load

    with pytest.raises(cast_playback.CastStartError, match="cast_start_timeout"):
        discovery.play_on_chromecast(device, "http://x/a.mp3")
    controller.play_media.assert_called_once()


@pytest.mark.parametrize(("reason", "expected"), [
    ("FINISHED", "cast_finished_early"),
    ("CANCELLED", "cast_cancelled"),
    ("INTERRUPTED", "cast_interrupted"),
    ("ERROR", "cast_media_error"),
])
def test_cast_records_a_truncated_recording_as_failed(reason, expected):
    device = _make_device("Speaker")
    device.cast_info.cast_type = "audio"
    controller = device.media_controller
    done = threading.Event()
    reported = []

    def on_result(name, ok, elapsed, error):
        reported.append((name, ok, error))
        done.set()

    started = discovery.play_on_all(
        {"Speaker": device}, ["Speaker"], "http://x/asr.mp3", on_result=on_result,
    )
    assert started == {"Speaker": True}

    content_id = controller.play_media.call_args.args[0]
    listener = controller.register_status_listener.call_args.args[0]
    listener.new_media_status(_media_status(
        content_id, state="IDLE", position=10, reason=reason, duration=214,
    ))

    assert done.wait(timeout=2)
    assert reported == [("Speaker", False, expected)]
    device.disconnect.assert_called_once()
    controller.play_media.assert_called_once()


def test_discovery_remains_active_until_all_connections_close():
    browser = MagicMock()
    devices = {name: _make_device(name) for name in ("Main", "Upstairs")}
    discovery._keep_browser(browser, list(devices.values()))

    discovery.disconnect_all({"Main": devices["Main"]})
    browser.stop_discovery.assert_not_called()
    discovery.disconnect_all({"Upstairs": devices["Upstairs"]})
    browser.stop_discovery.assert_called_once()


def test_default_receiver_can_acknowledge_load_as_idle_before_starting():
    device = _make_device("Office speaker")
    device.cast_info.cast_type = "audio"
    controller = device.media_controller

    def load(content_id, *_args, **_kwargs):
        listener = controller.register_status_listener.call_args.args[0]
        listener.new_media_status(_media_status(content_id, state="IDLE", position=0))
        listener.new_media_status(_media_status(content_id, state="BUFFERING", position=0))
        listener.new_media_status(_media_status(content_id, position=1))

    controller.play_media.side_effect = load
    result = discovery.play_on_chromecast(device, "http://x/asr.mp3")

    assert result.position == 1
    assert result.error is None
    controller.play_media.assert_called_once()


@pytest.mark.parametrize("custom_available", [False, True])
def test_scheduled_iqamah_uses_the_saved_sound_or_bundled_fallback(monkeypatch, tmp_path, custom_available):
    import adhan_scheduler as scheduler
    from config import DEFAULT_IQAMAH_AUDIO

    custom = "household-reminder.mp3"
    (tmp_path / DEFAULT_IQAMAH_AUDIO).touch()
    if custom_available:
        (tmp_path / custom).touch()
    settings = {"iqamah_enabled": True, "iqamah_audio_file": custom}
    cast = MagicMock()
    monkeypatch.setattr(scheduler, "AUDIO_DIR", tmp_path)
    monkeypatch.setattr(scheduler, "load_config", lambda: settings)
    monkeypatch.setattr(scheduler, "_play_cast", cast)

    scheduler.trigger_iqamah("Isha")

    expected = custom if custom_available else DEFAULT_IQAMAH_AUDIO
    cast.assert_called_once_with(expected, settings, "Iqamah (Isha)", "Isha", "iqamah")


@pytest.mark.parametrize("error", [None, "cast_finished_early"])
def test_cast_only_calls_the_followup_after_verified_end(monkeypatch, error):
    device = _make_device("Office")
    playback = MagicMock()
    playback.wait_for_finish.return_value = error
    playback.position = 10 if error else 214
    playback.duration = 214
    monkeypatch.setattr(discovery, "play_on_chromecast", lambda *_a, **_kw: playback)
    complete = threading.Event()
    outcome = []

    def record(name, ok, _elapsed, result):
        outcome.append((name, ok, result))
        if not ok:
            complete.set()

    def followup(name, connected_device, volume):
        outcome.append((name, connected_device, volume))
        outcome.append(device.disconnect.call_count)
        complete.set()

    discovery.play_on_all(
        {"Office": device}, ["Office"], "http://example.test/audio/adhan.mp3",
        volume=0.5, on_result=record, after_finish=followup,
    )
    assert complete.wait(timeout=2)
    expected = [("Office", error is None, error)]
    if error is None:
        expected.extend([("Office", device, 0.5), 0])
    assert outcome == expected


@pytest.mark.parametrize("prayer_name", ["Fajr", "Isha"])
def test_cast_dua_checks_prayer_and_speaker_options(monkeypatch, tmp_path, prayer_name):
    import adhan_scheduler as scheduler
    from config import EZAN_DUA_AUDIO

    (tmp_path / EZAN_DUA_AUDIO).touch()
    settings = {
        "ezan_dua_enabled": True,
        "ezan_dua_prayers": {"Isha": False},
        "speakers": {"Office": {"enabled": True}, "Upstairs": {"enabled": True, "ezan_dua_enabled": False}},
    }
    device = _make_device("Office")
    monkeypatch.setattr(scheduler, "AUDIO_DIR", tmp_path)
    monkeypatch.setattr(scheduler, "load_config", lambda: settings)
    monkeypatch.setattr(scheduler, "_resolve_devices", lambda *_: {})
    play_dua = MagicMock()
    monkeypatch.setattr(scheduler, "_play_cast_dua", play_dua)

    starts = []

    def play(_devices, _enabled, _url, **options):
        starts.append("after_finish" in options)
        if prayer_name == "Isha":
            return
        options["after_finish"]("Office", device, 0.5)
        options["after_finish"]("Upstairs", device, 0.4)
        settings["ezan_dua_prayers"]["Fajr"] = False
        options["after_finish"]("Office", device, 0.5)

    monkeypatch.setattr(scheduler, "play_on_all", play)
    scheduler._play_on_speakers("http://example.test/audio/adhan.mp3", settings, prayer_name, prayer_name)

    assert starts == [prayer_name == "Fajr"]
    if prayer_name == "Isha":
        play_dua.assert_not_called()
    else:
        play_dua.assert_called_once_with(
            device, f"http://example.test/audio/{EZAN_DUA_AUDIO}", 0.5, "Office", "Fajr",
        )


@pytest.mark.parametrize("prayer_name, has_followup", [("Fajr", False), ("Isha", True)])
def test_bluetooth_dua_honors_the_prayer_switch_without_skipping_adhan(
    monkeypatch, tmp_path, prayer_name, has_followup,
):
    import adhan_scheduler as scheduler
    from config import EZAN_DUA_AUDIO

    recording = tmp_path / "adhan.mp3"
    recording.touch()
    (tmp_path / EZAN_DUA_AUDIO).touch()
    address = "00:11:22:33:44:55"
    settings = {
        "ezan_dua_enabled": True,
        "ezan_dua_prayers": {"Fajr": False},
        "bluetooth_speaker": {"address": address, "name": "Speaker", "enabled": True},
    }
    bridge = MagicMock()
    monkeypatch.setattr(scheduler, "AUDIO_DIR", tmp_path)
    monkeypatch.setattr(scheduler, "load_config", lambda: settings)
    monkeypatch.setattr(scheduler, "_resolve_audio_file", lambda *_: recording.name)
    monkeypatch.setattr(scheduler, "_play_cast", MagicMock())
    monkeypatch.setattr(scheduler.playback_log, "record", MagicMock())
    monkeypatch.setattr(scheduler.heartbeat, "ping_success", MagicMock())
    monkeypatch.setattr(scheduler.bluetooth_output, "request", bridge)

    scheduler.trigger_adhan(prayer_name)

    followup = {"followup": EZAN_DUA_AUDIO} if has_followup else {}
    bridge.assert_called_once_with("play", address=address, filename=recording.name, volume=0.5, **followup)
