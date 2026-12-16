"""Forward signed ESP32 telemetry from one physical USB serial adapter."""
import argparse
import http.client
import json
import logging
import re
import ssl
import time
from urllib.parse import urlsplit

import serial
from serial.tools import list_ports

LOG = logging.getLogger("environment.usb")


def forward(frame, device_id, server, tls_context=None):
    if not isinstance(frame, dict) or frame.get("device_id") != device_id:
        return None
    headers = {"Content-Type": "application/json", "X-Device-Id": device_id}
    for name, pattern in (("timestamp", r"[0-9]{10,11}"), ("nonce", r"[a-f0-9]{32}"),
                          ("signature", r"[a-f0-9]{64}")):
        value = frame.get(name)
        if not isinstance(value, str) or not re.fullmatch(pattern, value):
            return None
        headers["X-Device-" + name] = value
    if abs(time.time() - int(frame["timestamp"])) > 5:
        return None
    body = frame.get("body")
    if not isinstance(body, str) or not body.isascii() or len(body) > 1024:
        return None
    target = "/api/environment/devices/" + device_id + "/telemetry"
    if server.scheme == "https":
        connection = http.client.HTTPSConnection(server.hostname, server.port, timeout=3, context=tls_context)
    else:
        connection = http.client.HTTPConnection(server.hostname, server.port, timeout=3)
    try:
        connection.request("POST", target, body.encode("ascii"), headers)
        response = connection.getresponse()
        payload = response.read(4096)
        view = None
        if response.status == 200:
            try:
                reply = json.loads(payload)
                alarms = reply.get("alarm_ids") if isinstance(reply, dict) else None
                if isinstance(alarms, list) and all(isinstance(item, str) for item in alarms):
                    view = b"VIEW ALARM\n" if alarms else b"VIEW OK\n"
            except (ValueError, UnicodeDecodeError):
                pass
        return response.status, view
    finally:
        connection.close()


def listen(port, device_id, server, tls_context=None):
    next_clock = 0
    last_status = None
    # CH343 uses DTR/RTS for reset and boot selection. Leave both released.
    device = serial.Serial(baudrate=115200, timeout=1, write_timeout=2)
    device.port = port
    device.dtr = False
    device.rts = False
    with device as board:
        board.reset_input_buffer()
        LOG.info("Connected to %s", port)
        while True:
            if time.monotonic() >= next_clock:
                board.write(f"TIME {int(time.time())}\n".encode("ascii"))
                next_clock = time.monotonic() + 10
            line = board.read_until(b"\n", size=1536)
            if not line.endswith(b"\n") or not line.startswith(b"{"):
                continue
            try:
                data = json.loads(line)
            except (UnicodeDecodeError, ValueError):
                continue
            try:
                result = forward(data, device_id, server, tls_context)
            except (OSError, http.client.HTTPException):
                result = ("server unavailable", None)
            if result is None:
                continue
            status, view = result
            if view:
                board.write(view)
            if status is not None and status != last_status:
                LOG.info("Telemetry status: %s", status)
                last_status = status
            # Drop queued readings after network stalls; their timestamps would misrepresent freshness.
            if board.in_waiting > 1536:
                board.reset_input_buffer()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--serial-number", required=True)
    parser.add_argument("--device-id", required=True)
    parser.add_argument("--server", default="http://127.0.0.1:8000")
    parser.add_argument("--ca-file", help="PEM trust file for a private HTTPS endpoint")
    args = parser.parse_args()
    server = urlsplit(args.server)
    if not re.fullmatch(r"[a-f0-9]{32}", args.device_id):
        parser.error("expected a 32-character registered device ID")
    if (server.scheme not in ("http", "https") or not server.hostname or server.username is not None
            or server.password is not None or server.path not in ("", "/") or server.query or server.fragment):
        parser.error("expected an HTTP(S) server origin")
    if server.scheme == "http" and server.hostname not in ("localhost", "127.0.0.1", "::1"):
        parser.error("use HTTPS for a remote server")
    if args.ca_file and server.scheme != "https":
        parser.error("--ca-file requires HTTPS")
    tls_context = ssl.create_default_context(cafile=args.ca_file) if server.scheme == "https" else None
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s")
    while True:
        matches = [p for p in list_ports.comports()
                   if p.serial_number == args.serial_number and (p.vid, p.pid) == (0x1A86, 0x55D3)]
        if len(matches) == 1:
            try:
                listen(matches[0].device, args.device_id, server, tls_context)
            except (serial.SerialException, OSError) as error:
                LOG.warning("Serial connection unavailable: %s", type(error).__name__)
        time.sleep(3)


if __name__ == "__main__":
    main()
