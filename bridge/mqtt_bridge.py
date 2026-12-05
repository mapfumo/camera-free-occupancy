#!/usr/bin/env python3
"""Gate 5, hops 2 and 3: occupancy from MQTT into InfluxDB and onto the BACnet gateway.

Subscribes to the occupancy topic on the RAK gateway's broker (published by
`serial_to_mqtt.py` today, by the U585 itself if it ever gets Wi-Fi) and, for
every message:

- writes a point to InfluxDB (measurement `occupancy_sensor`);
- writes occupied / state / confidence into Modbus registers 10-12 of the
  BACnet gateway (`gateway/` firmware on an STM32F446RE + W5500, node 2,
  10.10.10.200), which serves them over Modbus TCP and BACnet/IP.

Every POLL_S it also reads the BACnet gateway back (registers 0-13): the SHT3x room
temperature and humidity, and the gateway's own "seconds since the last
occupancy write". That read-back lands in InfluxDB as `room_sensor`, so the
dashboard shows the Modbus path working rather than assuming it.

The BACnet gateway has a single Modbus TCP socket and re-listens only on its next
100 ms pass, so this keeps one connection open and reconnects only when it
breaks.

Points are timestamped on arrival here: the U585 has no wall clock (its
`uptime_ms` is kept as a field), and the hop from serial to here is
milliseconds.

Configuration is by environment variable; the defaults are this lab.
"""

import json
import logging
import os
import queue
import socket
import struct
import time
import urllib.error
import urllib.request

import paho.mqtt.client as mqtt

MQTT_HOST = os.environ.get("MQTT_HOST", "10.10.10.254")
MQTT_PORT = int(os.environ.get("MQTT_PORT", "1883"))
TOPIC = os.environ.get("TOPIC", "coworkos/occupancy/desk1")
NODE = TOPIC.rsplit("/", 1)[-1]

INFLUX_URL = os.environ.get("INFLUX_URL", "http://127.0.0.1:8087")
INFLUX_ORG = os.environ.get("INFLUX_ORG", "coworkos")
INFLUX_BUCKET = os.environ.get("INFLUX_BUCKET", "occupancy")
INFLUX_TOKEN = os.environ.get("INFLUX_TOKEN", "coworkos-dev-token")

MODBUS_HOST = os.environ.get("MODBUS_HOST", "10.10.10.200")
MODBUS_PORT = int(os.environ.get("MODBUS_PORT", "502"))
GATEWAY_NODE = os.environ.get("GATEWAY_NODE", "bacnet-gw")
POLL_S = float(os.environ.get("POLL_S", "10"))

log = logging.getLogger("mqtt_bridge")


# --------------------------------------------------------------------------
# InfluxDB: line protocol over HTTP, no client library needed
# --------------------------------------------------------------------------

def influx_write(lines):
    url = f"{INFLUX_URL}/api/v2/write?org={INFLUX_ORG}&bucket={INFLUX_BUCKET}&precision=ns"
    req = urllib.request.Request(
        url,
        data="\n".join(lines).encode(),
        headers={"Authorization": f"Token {INFLUX_TOKEN}", "Content-Type": "text/plain"},
        method="POST",
    )
    try:
        urllib.request.urlopen(req, timeout=5).close()
        return True
    except (urllib.error.URLError, OSError) as e:
        log.warning("InfluxDB write failed: %s", e)
        return False


def occupancy_line(d, ts_ns):
    return (
        f"occupancy_sensor,node={NODE},protocol=tof "
        f"occupied={int(bool(d['occupied']))}i,state_id={int(d['state_id'])}i,"
        f"state=\"{d['state']}\",confidence={float(d['confidence'])},"
        f"changed={'true' if d['changed'] else 'false'},"
        f"frame={int(d['frame'])}i,uptime_ms={int(d['uptime_ms'])}i {ts_ns}"
    )


# --------------------------------------------------------------------------
# Modbus TCP client: one persistent connection
# --------------------------------------------------------------------------

class Modbus:
    def __init__(self, host, port):
        self.host, self.port = host, port
        self.sock = None
        self.tid = 0
        self.next_try = 0.0

    def _connect(self):
        if self.sock is not None:
            return True
        if time.monotonic() < self.next_try:
            return False
        try:
            self.sock = socket.create_connection((self.host, self.port), timeout=3)
            log.info("Modbus connected to %s:%d", self.host, self.port)
            return True
        except OSError as e:
            log.warning("Modbus connect failed (%s); retrying in 5 s", e)
            self.next_try = time.monotonic() + 5
            return False

    def _drop(self, why):
        log.warning("Modbus connection dropped (%s)", why)
        try:
            self.sock.close()
        except OSError:
            pass
        self.sock = None
        self.next_try = time.monotonic() + 1  # the gateway re-listens within ~100 ms

    def _transact(self, pdu):
        """Send one PDU, return the response PDU, or None on any failure."""
        if not self._connect():
            return None
        self.tid = (self.tid + 1) & 0xFFFF
        try:
            self.sock.sendall(struct.pack(">HHHB", self.tid, 0, len(pdu) + 1, 1) + pdu)
            head = self._recv(7)
            tid, _proto, length, _unit = struct.unpack(">HHHB", head)
            body = self._recv(length - 1)
        except (OSError, ConnectionError) as e:
            self._drop(e)
            return None
        if tid != self.tid:
            self._drop(f"transaction id {tid} != {self.tid}")
            return None
        if body[0] & 0x80:
            log.warning("Modbus exception %d for function %d", body[1], body[0] & 0x7F)
            return None
        return body

    def _recv(self, n):
        buf = b""
        while len(buf) < n:
            chunk = self.sock.recv(n - len(buf))
            if not chunk:
                raise ConnectionError("closed by the device")
            buf += chunk
        return buf

    def write_occupancy(self, occupied, state_id, confidence):
        vals = [int(bool(occupied)), int(state_id), max(0, min(1000, round(confidence * 1000)))]
        pdu = struct.pack(">BHHB", 16, 10, 3, 6) + struct.pack(">HHH", *vals)
        return self._transact(pdu) is not None

    def read_all(self):
        """Registers 0-13 as a tuple, or None."""
        body = self._transact(struct.pack(">BHH", 3, 0, 14))
        if body is None or body[1] != 28:
            return None
        return struct.unpack(">14H", body[2:30])


def room_line(regs, ts_ns):
    f32 = lambda hi, lo: struct.unpack(">f", struct.pack(">HH", hi, lo))[0]
    temp, hum = f32(regs[0], regs[1]), f32(regs[2], regs[3])
    uptime = (regs[5] << 16) | regs[6]
    fields = [
        f"temperature={temp:.3f}",
        f"humidity={hum:.3f}",
        f"status={regs[4]}i",
        f"uptime={uptime}i",
        f"occupancy_age_s={regs[13]}i",  # 65535 = never written
    ]
    if regs[11] != 0xFFFF:
        fields.append(f"occupancy_state_id={regs[11]}i")
    return f"room_sensor,node={GATEWAY_NODE},protocol=modbus,ip={MODBUS_HOST} {','.join(fields)} {ts_ns}"


# --------------------------------------------------------------------------
# Main loop: MQTT callbacks only queue; everything else runs here, so the
# Modbus connection is never used from two threads.
# --------------------------------------------------------------------------

def main():
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    inbox = queue.Queue(maxsize=1000)

    client = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2, client_id="coworkos-mqtt-bridge")

    def on_connect(c, _u, _f, reason, _p):
        if reason.is_failure:
            log.warning("MQTT connect refused: %s", reason)
            return
        log.info("MQTT connected to %s:%d, subscribing to %s", MQTT_HOST, MQTT_PORT, TOPIC)
        c.subscribe([(TOPIC, 1), (f"{TOPIC}/status", 1)])

    def on_message(_c, _u, msg):
        try:
            inbox.put_nowait((time.time_ns(), msg.topic, msg.payload, msg.retain))
        except queue.Full:
            log.warning("inbox full, message dropped")

    client.on_connect = on_connect
    client.on_message = on_message
    client.reconnect_delay_set(min_delay=1, max_delay=30)
    client.connect_async(MQTT_HOST, MQTT_PORT, keepalive=30)
    client.loop_start()

    mb = Modbus(MODBUS_HOST, MODBUS_PORT)
    next_poll = 0.0
    counts = {"msgs": 0, "influx_fail": 0, "modbus_fail": 0}
    last_report = time.monotonic()

    while True:
        try:
            ts_ns, topic, payload, retained = inbox.get(timeout=1)
        except queue.Empty:
            ts_ns = None

        if ts_ns is not None:
            if topic.endswith("/status"):
                online = payload.decode(errors="replace").strip() == "online"
                log.info("occupancy source is %s", "online" if online else "OFFLINE")
                influx_write([f"occupancy_link,node={NODE} online={int(online)}i {ts_ns}"])
            elif retained:
                # The broker's stored copy, possibly old: don't log it as
                # new data at today's time. The next live message follows
                # within a second if the source is running.
                log.info("skipping retained occupancy message (stored copy, not live)")
            else:
                try:
                    d = json.loads(payload)
                    line = occupancy_line(d, ts_ns)
                except (ValueError, KeyError, TypeError) as e:
                    log.warning("bad occupancy message (%s): %r", e, payload[:120])
                    continue
                counts["msgs"] += 1
                if not influx_write([line]):
                    counts["influx_fail"] += 1
                if not mb.write_occupancy(d["occupied"], d["state_id"], d["confidence"]):
                    counts["modbus_fail"] += 1
                if d["changed"]:
                    log.info("CHANGE %s (confidence %.3f)", d["state"], d["confidence"])

        if time.monotonic() >= next_poll:
            next_poll = time.monotonic() + POLL_S
            regs = mb.read_all()
            if regs is not None:
                influx_write([room_line(regs, time.time_ns())])

        if time.monotonic() - last_report >= 300:
            last_report = time.monotonic()
            log.info(
                "last 5 min: %d messages, %d InfluxDB failures, %d Modbus failures",
                counts["msgs"], counts["influx_fail"], counts["modbus_fail"],
            )
            counts = dict.fromkeys(counts, 0)


if __name__ == "__main__":
    main()
