"""Client for the optional host Bluetooth service."""

import json
from pathlib import Path
import re
import socket

SOCKET_PATH = Path("/run/bilal-bluetooth/bridge.sock")
ADDRESS = re.compile(r"(?:[0-9A-F]{2}:){5}[0-9A-F]{2}", re.IGNORECASE)
REQUEST_TIMEOUTS = {"pair": 55, "play": 35, "scan": 22, "status": 12, "unpair": 18}


class BluetoothError(RuntimeError):
    """The host bridge could not perform a Bluetooth operation."""


def available() -> bool:
    return SOCKET_PATH.is_socket()


def request(action: str, **arguments):
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as connection:
            connection.settimeout(REQUEST_TIMEOUTS[action])
            connection.connect(str(SOCKET_PATH))
            connection.sendall(json.dumps({"action": action, **arguments}).encode() + b"\n")
            with connection.makefile("rb") as response:
                result = json.loads(response.readline(65536))
    except TimeoutError as exc:
        raise BluetoothError("Bluetooth operation timed out. Try again.") from exc
    except (OSError, ValueError) as exc:
        raise BluetoothError("Bluetooth service unavailable") from exc
    if not result.get("ok"):
        raise BluetoothError(result.get("error", "Bluetooth operation failed"))
    return result.get("data")
