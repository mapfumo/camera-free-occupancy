#!/usr/bin/env python3
"""Gate 5, hop 1: the U585's occupancy line, from USB serial to MQTT.

The firmware (`fused_stream`, see firmware/src/telemetry.rs) writes one JSON
line per debounced state report on the ST-LINK virtual COM port: each change,
plus a heartbeat once a second. This script publishes each line, unchanged,
to the RAK gateway's broker. If the U585 ever publishes over its own Wi-Fi,
it sends the same payload to the same topic and this script goes away;
nothing downstream changes.

Topics (DESK = coworkos/occupancy/desk1 by default):

    DESK          the JSON line, retained, so a new subscriber gets the
                  current state at once instead of waiting for the heartbeat
    DESK/status   "online" while occupancy lines are arriving; "offline" when
                  the serial port is gone or silent for SILENT_S, when this
                  script stops, and (as the broker's last will) when it dies
                  or loses the network. It describes the *device*, not just
                  this script: an unplugged U585 is offline.

Both the serial port and the broker are allowed to go away (replugging the
board, reflashing it, the gateway rebooting): the script waits and
reconnects rather than exiting.

Run:
    bridge/.venv/bin/python bridge/serial_to_mqtt.py
"""

import argparse
import json
import logging
import signal
import time

import paho.mqtt.client as mqtt
import serial

# The U585's ST-LINK-V3, by serial number: /dev/ttyACM* numbers swap when the
# F446's ST-LINK is plugged in too.
DEFAULT_PORT = "/dev/serial/by-id/usb-STMicroelectronics_STLINK-V3_002300453432511530343838-if02"
DEFAULT_BROKER = "10.10.10.254"
DEFAULT_TOPIC = "coworkos/occupancy/desk1"

# Fields every line must have; the contract in telemetry.rs.
REQUIRED = ("frame", "uptime_ms", "state", "state_id", "occupied", "confidence", "changed")

# readline() timeout: a heartbeat arrives every second, so this long without
# one means the device has stopped talking.
SILENT_S = 5

log = logging.getLogger("serial_to_mqtt")


class Status:
    """The DESK/status value, published only when it changes (and again on
    every MQTT reconnect, since the broker may have published the will)."""

    def __init__(self, topic):
        self.topic = f"{topic}/status"
        self.value = "offline"  # nothing heard yet
        self.client = None

    def set(self, value, why=""):
        if value == self.value:
            return
        self.value = value
        log.info("device %s%s", value.upper(), f" ({why})" if why else "")
        if self.client is not None:
            self.client.publish(self.topic, value, qos=1, retain=True)


def parse(raw: bytes):
    """The line as a dict, or None if it isn't a complete occupancy line.

    The first line after opening the port is often a fragment, and a reflash
    can leave noise on the wire; both are dropped, not published.
    """
    try:
        d = json.loads(raw.decode("ascii").strip())
    except (UnicodeDecodeError, json.JSONDecodeError):
        return None
    if not isinstance(d, dict) or any(k not in d for k in REQUIRED):
        return None
    return d


def connect_mqtt(broker: str, port: int, topic: str, status: Status) -> mqtt.Client:
    client = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2, client_id="coworkos-serial-bridge")
    client.will_set(status.topic, "offline", qos=1, retain=True)

    def on_connect(c, _userdata, _flags, reason, _props):
        if reason.is_failure:
            log.warning("MQTT connect refused: %s", reason)
            return
        log.info("MQTT connected to %s:%d", broker, port)
        c.publish(status.topic, status.value, qos=1, retain=True)

    def on_disconnect(_c, _userdata, _flags, reason, _props):
        log.warning("MQTT disconnected (%s); paho will reconnect", reason)

    client.on_connect = on_connect
    client.on_disconnect = on_disconnect
    client.reconnect_delay_set(min_delay=1, max_delay=30)
    client.connect_async(broker, port, keepalive=30)
    client.loop_start()
    return client


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--port", default=DEFAULT_PORT, help="serial device (default: the U585's ST-LINK)")
    ap.add_argument("--baud", type=int, default=115200)
    ap.add_argument("--broker", default=DEFAULT_BROKER)
    ap.add_argument("--broker-port", type=int, default=1883)
    ap.add_argument("--topic", default=DEFAULT_TOPIC)
    ap.add_argument("-v", "--verbose", action="store_true", help="log every line, not just changes")
    args = ap.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    # systemd stops the service with SIGTERM: take the same clean exit as
    # Ctrl-C, so "offline" is published at once rather than by the broker's
    # last will after the keepalive runs out.
    signal.signal(signal.SIGTERM, lambda *_: (_ for _ in ()).throw(KeyboardInterrupt))

    status = Status(args.topic)
    client = connect_mqtt(args.broker, args.broker_port, args.topic, status)
    status.client = client
    published = dropped = 0
    missing_since = None  # when the port was last found missing, for quiet logging
    try:
        while True:
            try:
                ser = serial.Serial(args.port, args.baud, timeout=SILENT_S)
            except serial.SerialException as e:
                status.set("offline", "serial port gone")
                now = time.monotonic()
                if missing_since is None or now - missing_since >= 60:
                    log.warning("serial port not available (%s); retrying every 2 s", e)
                    missing_since = now
                time.sleep(2)
                continue
            missing_since = None
            log.info("reading %s at %d baud", args.port, args.baud)
            ser.reset_input_buffer()  # stale lines from before we started are not news
            silent = 0
            try:
                while True:
                    raw = ser.readline()
                    if not raw:
                        silent += 1
                        status.set("offline", f"no line for {SILENT_S} s")
                        if silent in (1, 6):  # 5 s, then 30 s
                            log.warning("no line from the device for %d s", silent * SILENT_S)
                        continue
                    silent = 0
                    d = parse(raw)
                    if d is None:
                        dropped += 1
                        log.debug("dropped: %r", raw[:80])
                        continue
                    client.publish(args.topic, raw.strip(), qos=1, retain=True)
                    status.set("online", "lines arriving")
                    published += 1
                    if d["changed"] or args.verbose:
                        log.info(
                            "%s %s (confidence %.3f, frame %d)",
                            "CHANGE" if d["changed"] else "beat",
                            d["state"],
                            d["confidence"],
                            d["frame"],
                        )
                    elif published % 300 == 0:
                        log.info("%d lines published, %d dropped; now %s", published, dropped, d["state"])
            except serial.SerialException as e:
                log.warning("serial port lost (%s); reopening", e)
                status.set("offline", "serial port lost")
                ser.close()
                time.sleep(1)
    except KeyboardInterrupt:
        pass
    finally:
        client.publish(status.topic, "offline", qos=1, retain=True).wait_for_publish(2)
        client.loop_stop()
        client.disconnect()
        log.info("stopped: %d lines published, %d dropped", published, dropped)


if __name__ == "__main__":
    main()
