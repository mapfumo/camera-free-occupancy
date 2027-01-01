#!/usr/bin/env python3
"""Gate 7 background collection: raw frames, a health log, daily summaries.

The occupancy result already reaches InfluxDB around the clock (the bridge).
This adds what the validation write-up needs on top, without touching the
board:

  capture   `probe-rs attach` to the running fused_stream (no reflash, no
            reset) and keep the full RTT stream (grids, logits, states) in
            hourly gzip files. Reconnects if the probe session drops.
            Also an external watchdog: 60 s with no inference line while
            attached -> reset through the probe, logged to resets.log.
  health    MQTT listener: every status change (online/offline), every
            debounced state change, and every gap of more than 5 s between
            occupancy lines, timestamped as they happen. At each local
            midnight it writes the previous day's summary.
  summary   One day's numbers from InfluxDB: time in each state, changes,
            longest gap, offline events, room temperature range. Appended to
            summary.md. Run by hand any time: summary --day 2026-12-31

All three stop at --until (default Wed 6 Jan 2027 08:00 local).

    bridge/.venv/bin/python tools/gate7_collect.py capture
    bridge/.venv/bin/python tools/gate7_collect.py health
    bridge/.venv/bin/python tools/gate7_collect.py summary --day 2026-12-31

Output: trials/gate7/ (raw/ is git-ignored: ~140 MB a day).
"""
import argparse
import csv
import datetime as dt
import gzip
import hashlib
import io
import json
import os
import shutil
import subprocess
import sys
import time
import urllib.request

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
OUT = os.path.join(REPO, "trials", "gate7")
RAW = os.path.join(OUT, "raw")
ELF_SRC = os.path.join(REPO, "firmware", "target", "thumbv8m.main-none-eabihf", "release", "fused_stream")
ELF = os.path.join(OUT, "fused_stream.elf")  # frozen copy: a rebuild cannot break decoding
PROBE = "0483:374e:002300453432511530343838"
BROKER = "10.10.10.254"
TOPIC = "coworkos/occupancy/desk1"
INFLUX = "http://127.0.0.1:8087"
TOKEN = "coworkos-dev-token"  # the local stack's dev token (stack/docker-compose.yml)
GAP_S = 5.0
DEFAULT_UNTIL = "2027-01-06T08:00"
RUN_START = "2026-12-31T07:43"  # Gate 7 began here; summaries never count earlier
CLASSES = ["empty", "seated", "present"]


def now():
    return dt.datetime.now().astimezone()


def stamp(t=None):
    return (t or now()).strftime("%Y-%m-%d %H:%M:%S")


def log_line(name, text):
    os.makedirs(OUT, exist_ok=True)
    with open(os.path.join(OUT, name), "a") as f:
        f.write(f"{stamp()}  {text}\n")
    print(f"{stamp()}  {text}", flush=True)


def until_ts(s):
    return dt.datetime.fromisoformat(s).astimezone()


# --------------------------------------------------------------------------- capture


def freeze_elf():
    """Copy the ELF once. Decoding the RTT stream needs the exact image that
    was flashed; freezing it means a rebuild of coworkos mid-run is harmless."""
    if not os.path.exists(ELF):
        shutil.copy2(ELF_SRC, ELF)
    digest = hashlib.sha256(open(ELF, "rb").read()).hexdigest()[:16]
    return digest


STALL_S = 60          # no inference line for this long while attached = stalled
BOOT_GRACE_S = 90     # after (re)attaching, allow boot + the ToF firmware download
RESET_MIN_GAP_S = 600 # never reset more often than this
RESET_MAX_FAILS = 3   # resets in a row that bring no frames back: stop and leave it


def reader(p, q):
    for line in p.stdout:
        q.put(line)
    q.put(None)


def reset_board():
    r = subprocess.run(["probe-rs", "reset", "--chip", "STM32U585AIIx", "--probe", PROBE],
                       capture_output=True, text=True, timeout=60)
    return r.returncode, (r.stdout + r.stderr).strip().splitlines()[-1:] or [""]


def capture(until):
    """Keep the RTT stream; and, because fused_stream parks forever on a
    failed ToF read (stall() after get_ranging_data, found 2027-01-01),
    act as an external watchdog: if an attached session sees no inference
    line for STALL_S, detach, reset the board through the probe (the same
    as pressing RESET; no reflash), and reattach. Every reset is logged to
    resets.log with the last error line seen, so the run measures how often
    it happens."""
    import queue
    import threading
    os.makedirs(RAW, exist_ok=True)
    digest = freeze_elf()
    log_line("capture.log", f"start; ELF {digest}; until {stamp(until)}; watchdog {STALL_S:.0f} s")
    backoff = 10
    last_reset = 0.0
    fails_in_row = 0
    while now() < until:
        cmd = ["probe-rs", "attach", "--chip", "STM32U585AIIx", "--probe", PROBE, ELF]
        p = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                             text=True, errors="replace", bufsize=1)
        q = queue.Queue()
        threading.Thread(target=reader, args=(p, q), daemon=True).start()
        log_line("capture.log", f"probe-rs attach started (pid {p.pid})")
        hour, f, lines = None, None, 0
        started = time.monotonic()
        last_infer = None
        last_error = ""
        stalled = False
        try:
            while True:
                try:
                    line = q.get(timeout=1)
                except queue.Empty:
                    line = ""
                if line is None:
                    break  # probe-rs exited
                t = now()
                if t >= until:
                    break
                if line:
                    h = t.strftime("%Y-%m-%d_%H")
                    if h != hour:
                        if f:
                            f.close()
                        hour = h
                        f = gzip.open(os.path.join(RAW, f"{h}.log.gz"), "at")
                    f.write(line)
                    lines += 1
                    if "infer frame" in line:
                        last_infer = time.monotonic()
                        if fails_in_row:
                            log_line("resets.log", "frames back after reset")
                            fails_in_row = 0
                    elif "[ERROR]" in line or "[WARN ]" in line:
                        last_error = line.strip()[:160]
                m = time.monotonic()
                ref = last_infer if last_infer else started + BOOT_GRACE_S - STALL_S
                if m - ref > STALL_S:
                    stalled = True
                    break
        finally:
            if f:
                f.close()
            if p.poll() is None:
                p.terminate()
                try:
                    p.wait(10)
                except subprocess.TimeoutExpired:
                    p.kill()
        ran = time.monotonic() - started
        log_line("capture.log", f"probe-rs attach ended (rc {p.returncode}) after {ran:.0f} s, {lines} lines"
                 + ("; STALLED" if stalled else ""))
        if now() >= until:
            break
        if stalled:
            if fails_in_row >= RESET_MAX_FAILS:
                if fails_in_row == RESET_MAX_FAILS:
                    log_line("resets.log", f"{fails_in_row} resets brought no frames back; watchdog giving up, needs a person")
                    fails_in_row += 1  # log once; frames coming back re-arms it
                stalled = False
            else:
                wait = RESET_MIN_GAP_S - (time.monotonic() - last_reset)
                if last_reset and wait > 0:
                    log_line("resets.log", f"stalled again within {RESET_MIN_GAP_S} s; waiting {wait:.0f} s before resetting")
                    time.sleep(wait)
                rc, tail = reset_board()
                last_reset = time.monotonic()
                fails_in_row += 1
                log_line("resets.log", f"AUTO-RESET (rc {rc}) after {STALL_S:.0f} s without inference; "
                         f"last error: {last_error or 'none seen'}; probe-rs: {tail[0]}")
                time.sleep(2)
                backoff = 10
                continue
        # A session that ran a while gets a quick retry; one that died at once backs off.
        backoff = 10 if ran > 300 else min(backoff * 2, 600)
        time.sleep(backoff)
    log_line("capture.log", "stop")


# --------------------------------------------------------------------------- health


def health(until):
    import paho.mqtt.client as mqtt

    state = {"last_msg": None, "gap_open": None, "status": None, "day": now().date()}

    def on_connect(c, userdata, flags, reason, props):
        log_line("health.log", f"MQTT connected ({reason})")
        c.subscribe([(TOPIC, 0), (TOPIC + "/status", 0)])

    def on_disconnect(c, userdata, flags, reason, props):
        log_line("health.log", f"MQTT disconnected ({reason}); paho will retry")

    def on_message(c, userdata, msg):
        t = time.time()
        if msg.retain:
            return  # the broker's stored copy, not news
        if msg.topic.endswith("/status"):
            v = msg.payload.decode(errors="replace")
            if v != state["status"]:
                log_line("health.log", f"STATUS {v}")
                state["status"] = v
            return
        if state["gap_open"] is not None:
            log_line("health.log", f"GAP ended after {t - state['gap_open']:.1f} s of silence")
            state["gap_open"] = None
        state["last_msg"] = t
        try:
            d = json.loads(msg.payload)
        except ValueError:
            log_line("health.log", "bad JSON line")
            return
        if d.get("changed"):
            log_line("health.log", f"CHANGE {d.get('state')} (confidence {d.get('confidence')}, frame {d.get('frame')})")

    c = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2, client_id=f"gate7-health-{os.getpid()}")
    c.on_connect, c.on_disconnect, c.on_message = on_connect, on_disconnect, on_message
    c.reconnect_delay_set(1, 60)
    c.connect_async(BROKER, 1883, keepalive=30)
    c.loop_start()
    log_line("health.log", f"start; until {stamp(until)}")
    try:
        while now() < until:
            time.sleep(1)
            t = time.time()
            if state["last_msg"] and state["gap_open"] is None and t - state["last_msg"] > GAP_S:
                state["gap_open"] = state["last_msg"]
                log_line("health.log", f"GAP started: no occupancy line for {GAP_S:.0f} s")
            today = now().date()
            if today != state["day"]:
                day = state["day"]
                state["day"] = today
                try:
                    summary(day)
                except Exception as e:  # never let a summary kill the listener
                    log_line("health.log", f"summary for {day} failed: {e}")
    finally:
        c.loop_stop()
        log_line("health.log", "stop")
        try:
            summary(now().date(), partial=True)
        except Exception as e:
            log_line("health.log", f"final summary failed: {e}")


# --------------------------------------------------------------------------- summary


def flux(query):
    req = urllib.request.Request(
        f"{INFLUX}/api/v2/query?org=coworkos", data=query.encode(),
        headers={"Authorization": f"Token {TOKEN}", "Content-Type": "application/vnd.flux",
                 "Accept": "application/csv"})
    with urllib.request.urlopen(req, timeout=120) as r:
        text = r.read().decode()
    rows = [row for row in csv.DictReader(io.StringIO(text)) if row.get("_time")]
    return rows


def parse_time(s):
    """InfluxDB RFC 3339 with up to 9 fractional digits -> aware datetime (us)."""
    s = s.rstrip("Z")
    if "." in s:
        whole, frac = s.split(".", 1)
        s = f"{whole}.{frac[:6].ljust(6, '0')}"
    return dt.datetime.fromisoformat(s).replace(tzinfo=dt.timezone.utc)


def summary(day, partial=False):
    tz = now().tzinfo
    day_start = dt.datetime.combine(day, dt.time(0), tz)
    start = max(day_start, until_ts(RUN_START))
    stop = min(day_start + dt.timedelta(days=1), now())
    rng = f'range(start: {start.isoformat()}, stop: {stop.isoformat()})'
    pts = flux(f'from(bucket:"occupancy") |> {rng} '
               '|> filter(fn:(r)=> r._measurement=="occupancy_sensor" and '
               '(r._field=="state_id" or r._field=="changed")) '
               '|> pivot(rowKey:["_time"], columnKey:["_field"], valueColumn:"_value") '
               '|> keep(columns:["_time","state_id","changed"])')
    temps = flux(f'from(bucket:"occupancy") |> {rng} '
                 '|> filter(fn:(r)=> r._measurement=="room_sensor" and r._field=="temperature")')
    links = flux(f'from(bucket:"occupancy") |> {rng} '
                 '|> filter(fn:(r)=> r._measurement=="occupancy_link" and r._field=="online")')

    secs = [0.0, 0.0, 0.0]
    no_data = 0.0
    longest_gap = 0.0
    changes = 0
    prev_t, prev_s = None, None
    for row in pts:
        t = parse_time(row["_time"])
        s = int(float(row["state_id"])) if row.get("state_id") not in (None, "") else None
        if row.get("changed") in ("true", "True", "1"):
            changes += 1
        if prev_t is not None:
            gap = (t - prev_t).total_seconds()
            longest_gap = max(longest_gap, gap)
            if gap > GAP_S:
                no_data += gap
            elif prev_s is not None and 0 <= prev_s <= 2:
                secs[prev_s] += gap
        prev_t, prev_s = t, s
    covered = (stop - start).total_seconds()
    offline = sum(1 for r in links if float(r["_value"]) == 0.0)
    tv = [float(r["_value"]) for r in temps]

    def hm(x):
        return f"{int(x // 3600)} h {int(x % 3600 // 60):02d} min"

    lines = [
        f"\n## {day}, {start.strftime('%H:%M')} to {stop.strftime('%H:%M')}{' (so far)' if partial else ''}\n",
        f"- Points: {len(pts)}; state changes: {changes}",
        f"- Empty {hm(secs[0])}, seated {hm(secs[1])}, present {hm(secs[2])}",
        f"- No data (gaps > {GAP_S:.0f} s): {hm(no_data)}; longest gap {longest_gap:.1f} s",
        f"- Offline events: {offline}",
        (f"- Room temperature {min(tv):.1f} to {max(tv):.1f} °C" if tv else "- Room temperature: no data"),
        f"- Window covered: {hm(covered)}",
    ]
    os.makedirs(OUT, exist_ok=True)
    path = os.path.join(OUT, "summary.md")
    if not os.path.exists(path):
        with open(path, "w") as f:
            f.write("# Gate 7 daily summaries\n\nWritten by tools/gate7_collect.py from InfluxDB. "
                    "Scoring against the diary is separate (TODO.md, Gate 7).\n")
    with open(path, "a") as f:
        f.write("\n".join(lines) + "\n")
    print("\n".join(lines))


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("mode", choices=["capture", "health", "summary"])
    ap.add_argument("--until", default=DEFAULT_UNTIL, help="local ISO time to stop (default %(default)s)")
    ap.add_argument("--day", help="summary: YYYY-MM-DD (default today, partial)")
    a = ap.parse_args()
    until = until_ts(a.until)
    if a.mode == "capture":
        capture(until)
    elif a.mode == "health":
        health(until)
    else:
        day = dt.date.fromisoformat(a.day) if a.day else now().date()
        summary(day, partial=day == now().date())


if __name__ == "__main__":
    main()
