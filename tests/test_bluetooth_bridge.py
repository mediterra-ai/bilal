from pathlib import Path
import runpy
import subprocess
from io import BytesIO
from unittest.mock import Mock, call

import pytest


def load_bridge():
    return runpy.run_path(str(Path(__file__).parent.parent / "scripts" / "bluetooth-bridge.py"))


def test_pairing_an_already_connected_speaker_only_checks_its_audio_output(monkeypatch):
    bridge = load_bridge()
    pair = bridge["pair"]
    ctl = Mock(return_value="Icon: audio-headset\nPaired: yes\nConnected: yes")
    find_sink = Mock()
    monkeypatch.setitem(pair.__globals__, "ctl", ctl)
    monkeypatch.setitem(pair.__globals__, "find_sink", find_sink)

    pair("00:11:22:33:44:55")

    ctl.assert_called_once_with("info", "00:11:22:33:44:55")
    find_sink.assert_called_once_with("00:11:22:33:44:55")


def test_bluetooth_device_queries_do_not_use_the_scan_timer(monkeypatch):
    ctl = load_bridge()["ctl"]
    run = Mock(return_value="")
    monkeypatch.setitem(ctl.__globals__, "run", run)

    ctl("devices")

    run.assert_called_once_with("bluetoothctl", "devices", timeout=6)


def test_connection_status_requires_an_output_for_the_selected_speaker(monkeypatch):
    status = load_bridge()["connection_status"]
    ctl = Mock(return_value="Connected: yes")
    output = Mock(return_value=None)
    monkeypatch.setitem(status.__globals__, "ctl", ctl)
    monkeypatch.setitem(status.__globals__, "audio_sink", output)
    address = "00:11:22:33:44:55"

    assert status(address) == "connecting"
    output.assert_called_once_with(address)

    output.return_value = "bluez_output.00_11_22_33_44_55.1"
    assert status(address) == "ready"

    ctl.return_value = "Connected: no"
    output.reset_mock()
    assert status(address) == "disconnected"
    output.assert_not_called()


def test_unpair_checks_bluez_forgot_the_device(monkeypatch):
    bridge = load_bridge()
    unpair = bridge["unpair"]
    address = "00:11:22:33:44:55"
    ctl = Mock(side_effect=["", f"Device {address} Speaker"])
    monkeypatch.setitem(unpair.__globals__, "ctl", ctl)
    with pytest.raises(bridge["PlaybackError"], match="Could not unpair"):
        unpair(address)

    for error in (
        subprocess.CalledProcessError(1, ["bluetoothctl", "remove"]),
        subprocess.TimeoutExpired(["bluetoothctl", "remove"], 8),
    ):
        ctl.side_effect = [error, ""]
        unpair(address)
        assert ctl.call_args_list[-2:] == [call("remove", address), call("devices", "Paired")]


@pytest.mark.parametrize("finished", [False, True])
def test_bluetooth_bridge_follows_only_a_finished_recording(monkeypatch, finished):
    bridge = load_bridge()
    handler_class = bridge["Handler"]
    calls = []

    def play(_address, _directory, filename, _volume):
        calls.append(filename)
        yield
        if filename == "adhan.mp3" and not finished:
            raise bridge["PlaybackError"]("Stopped early")

    globals_ = handler_class.handle.__globals__
    monkeypatch.setitem(globals_, "play", play)
    monkeypatch.setitem(globals_, "connection_status", lambda _address: "ready")
    handler = object.__new__(handler_class)
    handler.request = Mock()
    handler.rfile = BytesIO(
        b'{"action":"play","address":"00:11:22:33:44:55","filename":"adhan.mp3",'
        b'"volume":0.5,"followup":"ezan_duasi.mp3"}\n'
    )
    handler.server = Mock()
    handler.respond = Mock()
    handler.handle()

    handler.respond.assert_called_once_with(ok=True)
    assert calls == (["adhan.mp3", "ezan_duasi.mp3"] if finished else ["adhan.mp3"])
