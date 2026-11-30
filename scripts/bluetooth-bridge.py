#!/usr/bin/env python3
"""Expose only speaker operations to Bilal over a local Unix socket."""

import argparse
import json
import logging
import os
from pathlib import Path
import re
import shutil
import socketserver
import subprocess
import threading
import time

ADDRESS = re.compile(r"(?:[0-9A-F]{2}:){5}[0-9A-F]{2}", re.IGNORECASE)
DEVICE = re.compile(r"^Device ((?:[0-9A-F]{2}:){5}[0-9A-F]{2}) (.+)$")
OPERATION = threading.Lock()


class PlaybackError(Exception):
    pass


def run(*command, timeout=8):
    return subprocess.run(command, capture_output=True, text=True, timeout=timeout, check=True).stdout


def ctl(*args):
    # Single-shot reads exit after the query. The BlueZ timer is for commands
    # that need to wait for an asynchronous adapter operation.
    if args[0] in {"devices", "info"}:
        return run("bluetoothctl", *args, timeout=6)
    return run("bluetoothctl", "--timeout", "7", *args)


def device_property(info, property_name):
    return any(line.strip() == f"{property_name}: yes" for line in info.splitlines())


def scan():
    ctl("power", "on")
    try:
        run("bluetoothctl", "--timeout", "5", "scan", "bredr", timeout=6)
    except (subprocess.TimeoutExpired, subprocess.CalledProcessError):
        # BlueZ may end the command at the scan deadline.
        pass
    devices = []
    for line in ctl("devices").splitlines():
        match = DEVICE.match(line)
        if match:
            address, name = match.groups()
            devices.append({"address": address, "name": name[:100]})
    return devices[:100]


def connect(address, info=None):
    if info is None:
        info = ctl("info", address)
    if not device_property(info, "Connected"):
        ctl("power", "on")
        ctl("connect", address, "a2dp-sink")


def pair(address):
    info = ctl("info", address)
    if not any(line.strip().startswith(("Icon: audio-", "UUID: Audio Sink")) for line in info.splitlines()):
        raise PlaybackError("Select a Bluetooth audio device.")
    if not device_property(info, "Paired"):
        ctl("power", "on")
        ctl("--agent", "NoInputNoOutput", "pair", address)
        info = ctl("info", address)
        if not device_property(info, "Paired"):
            raise PlaybackError("Pairing failed. Put the speaker in pairing mode and scan again.")
        ctl("trust", address)
    connect(address, info)
    find_sink(address)


def unpair(address):
    try:
        ctl("remove", address)
    except (subprocess.CalledProcessError, subprocess.TimeoutExpired):
        # BlueZ may already have forgotten the speaker even if the command timed out.
        pass
    for line in ctl("devices", "Paired").splitlines():
        match = DEVICE.match(line)
        if match and match.group(1).upper() == address:
            raise PlaybackError("Could not unpair the speaker. Try again.")


def audio_sink(address):
    prefix = "bluez_output." + address.replace(":", "_")
    for sink in json.loads(run("pactl", "--format=json", "list", "sinks", timeout=3)):
        name = sink["name"]
        if name == prefix or name.startswith(prefix + "."):
            return name
    return None


def connection_status(address):
    if not device_property(ctl("info", address), "Connected"):
        return "disconnected"
    return "ready" if audio_sink(address) else "connecting"


def find_sink(address):
    deadline = time.monotonic() + 8
    while time.monotonic() < deadline:
        sink = audio_sink(address)
        if sink:
            return sink
        time.sleep(0.25)
    raise PlaybackError("The speaker's audio output is unavailable. Reconnect the speaker.")


def play(address, audio_dir, filename, volume):
    if not isinstance(filename, str) or Path(filename).name != filename or not filename.endswith(".mp3"):
        raise PlaybackError("Invalid audio file.")
    audio = (audio_dir / filename).resolve()
    if audio.parent != audio_dir or not audio.is_file():
        raise PlaybackError("Audio file unavailable.")
    if not isinstance(volume, (float, int)) or not 0 <= volume <= 1:
        raise PlaybackError("Invalid playback volume.")
    connect(address)
    sink = find_sink(address)
    if shutil.which("mpg123"):
        command = ["mpg123", "-q", "-s", "-r", "44100", "--stereo", str(audio)]
    else:
        command = ["ffmpeg", "-nostdin", "-v", "error", "-i", str(audio), "-f", "s16le",
                   "-ac", "2", "-ar", "44100", "pipe:1"]
    with subprocess.Popen(command, stdout=subprocess.PIPE) as decoder:
        try:
            with subprocess.Popen(
                ["pacat", "--playback", "--raw", "--format=s16le", "--channels=2",
                 "--rate=44100", "--device", sink, "--volume", str(round(volume * 65536))],
                stdin=decoder.stdout,
            ) as player:
                decoder.stdout.close()
                try:
                    time.sleep(0.4)
                    if player.poll() not in (None, 0) or decoder.poll() not in (None, 0):
                        raise PlaybackError("Bluetooth playback could not start.")
                    yield
                    if player.wait(timeout=900) != 0 or decoder.wait(timeout=3) != 0:
                        raise PlaybackError("Bluetooth playback stopped before the recording finished.")
                finally:
                    if player.poll() is None:
                        player.kill()
        finally:
            if decoder.poll() is None:
                decoder.terminate()


class Handler(socketserver.StreamRequestHandler):
    def respond(self, **body):
        self.wfile.write(json.dumps(body, ensure_ascii=False).encode() + b"\n")

    def handle(self):
        self.request.settimeout(23)
        locked = False
        replied = False
        try:
            request = json.loads(self.rfile.readline(4096))
            if not isinstance(request, dict):
                raise PlaybackError("Invalid Bluetooth request.")
            action = request["action"]
            address = request.get("address")
            if action != "scan":
                if not isinstance(address, str) or not ADDRESS.fullmatch(address):
                    raise PlaybackError("Invalid Bluetooth address.")
                address = address.upper()
            if action == "status":
                self.respond(ok=True, data=connection_status(address))
                return
            locked = OPERATION.acquire(blocking=False)
            if not locked:
                raise PlaybackError("Bluetooth is busy. Try again after playback.")
            if action == "scan":
                self.respond(ok=True, data=scan())
            elif action == "pair":
                pair(address)
                self.respond(ok=True)
            elif action == "unpair":
                unpair(address)
                self.respond(ok=True)
            elif action == "play":
                playback = play(address, self.server.audio_dir, request.get("filename"), request.get("volume"))
                try:
                    next(playback)
                    self.respond(ok=True)
                    replied = True
                    next(playback, None)
                    followup = request.get("followup")
                    if followup and connection_status(address) == "ready":
                        for _ in play(address, self.server.audio_dir, followup, request.get("volume")):
                            pass
                finally:
                    playback.close()
            else:
                raise PlaybackError("Unsupported Bluetooth operation.")
        except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError, PlaybackError) as exc:
            if replied:
                logging.warning("Bluetooth playback failed after startup", exc_info=True)
            else:
                message = str(exc) if isinstance(exc, PlaybackError) else "Bluetooth operation failed. Check the speaker and try again."
                try:
                    self.respond(ok=False, error=message)
                except OSError:
                    pass
        finally:
            if locked:
                OPERATION.release()


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("socket", type=Path)
    parser.add_argument("audio", type=Path)
    args = parser.parse_args()
    os.umask(0o077)
    args.socket.parent.mkdir(mode=0o750, exist_ok=True)
    args.socket.unlink(missing_ok=True)
    with socketserver.ThreadingUnixStreamServer(str(args.socket), Handler) as server:
        server.audio_dir = args.audio.resolve()
        args.socket.chmod(0o660)
        server.serve_forever()


if __name__ == "__main__":
    main()
