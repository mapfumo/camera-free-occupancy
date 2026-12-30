# camera-free-occupancy

Room occupancy detection that never takes a picture. An 8×8 time-of-flight
sensor and an 8×8 thermal array are read by an STM32U585, fused into one
128-value frame, classified on the device, and published into an existing
BACnet / InfluxDB / Grafana building-monitoring stack.

> **Status: Gate 4 of 8 done — live on the device.** A small CNN (11,091
> parameters) runs on the STM32U585 every frame (8.2 ms, ~49 KiB flash,
> 5.75 KiB RAM), matches the PC in class on every frame, and drives an
> ILI9341 readout on the rig. The exit test — walk in, sit, stand, bend
> over, leave, walk past — passed: every change shown within 2 s, no false
> occupied↔vacant change. On recording rounds it never trained on it scores
> 98.8% (143 labelled sessions, 124,551 frames). Gateway integration is
> next. Read [Limitations](#limitations) before trusting it anywhere else.

![The ILI9341 readout on the pole showing PRESENT, 100% confidence, OCCUPIED, with the live 8×8 ToF heatmap](figures/gate4/readout_present_on_pole.jpg)

*The on-device readout, seen from the doorway: debounced state, model
confidence, occupied/vacant and the live time-of-flight heatmap.*

*CoworkOS* is the project's working name, and the docs still use it.

## Why no camera

Occupancy sensing is a privacy problem as much as a sensing problem. A camera
answers "is anyone here?" by recording everyone who is. This project answers it
with 128 numbers per frame — distances and temperatures — that cannot identify
anyone, and it does the classification on the sensor node, so even those
numbers stay in the room.

The two sensors cover each other's blind spots:

| Sensor | Measures | Good at | Blind to |
|--------|----------|---------|----------|
| **VL53L5CX** (ST) | Distance per zone, by 940 nm laser | Position, posture, counting; works in the dark | A still person against a wall the same distance away |
| **AMG8833** Grid-EYE (Panasonic) | Radiated heat per pixel | Still occupants — a person is warm whether or not they move | Warm objects that are not people; slow to forget a warm seat |

That first "blind to" is measured, not assumed: a person standing at 1.8 m in
front of a wall at 1.7–2.0 m moved the ToF by ≤ 5 cm, inside its frame-to-frame
noise. The thermal array saw the same person clearly. That is the case for
fusing the two (details in [`NOTES.md`](NOTES.md)).

## Architecture

```
VL53L5CX (8×8 ToF)  +  AMG8833 (8×8 thermal)      shared I2C1 bus
        │ ST ULD in C, via FFI       │ pure Rust driver
        └──────────────┬─────────────┘
          STM32U585 · Cortex-M33 · Rust + Embassy
                       │ paired frames at 5 Hz → 3×8×8 model input
          STM32Cube AI generated C, via FFI           (Gate 3–4)
                       │ empty / seated / present + confidence, debounced
          ILI9341 on-device readout                   (Gate 4)
                       │ MQTT
          BACnet objects → InfluxDB → Grafana         (Gate 5)
```

- **Rust where it fits, C where it doesn't.** ST's VL53L5CX driver (the ULD)
  is linked as-is through `cc` + `bindgen`, behind a small, hand-written
  platform layer. The AMG8833 is simple enough that a pure, safe Rust driver
  is the honest choice. Both are deliberate; the reasoning is in
  [`LEARNING.md`](LEARNING.md#7-the-c-interop-story).
- **Inference every 1–2 s, not every frame.** Paired frames arrive at 5 Hz;
  occupancy does not change that fast.
- **Three classes, set by the geometry.** Looking down at ~45–50°, a standing
  person's head is out of frame, so standing and walking past look alike:
  `empty`, `seated` (one person in the chair), `present` (in view, not
  seated). The honest claim is workstation occupancy, not room counting.
- **Debounce in firmware**, so the device reports a stable state rather than
  leaving that to the dashboard.
- **Planned BACnet objects:** Binary Input 0 (occupied), Analog Input 0
  (people count), Analog Value 0 (confidence).

## Hardware

| Part | Role |
|------|------|
| B-U585I-IOT02A Discovery Kit (STM32U585, Cortex-M33 @ 160 MHz) | MCU |
| VL53L5CX-SATEL breakout | 8×8 time-of-flight, I2C `0x29` |
| SparkFun Grid-EYE AMG8833 (SEN-14607) | 8×8 thermal IR, I2C `0x69` (AD0 strapped high) |
| HiLetgo ILI9341 2.8" TFT, SPI | On-device readout, Gate 4 — display only |

Both sensors share I2C1 on PB8 (SCL) / PB9 (SDA) through the board's ARDUINO
header, mounted side by side on an Arduino-compatible proto shield. The rig hangs from a
desk-clamped boom at 165 cm, looking down at the seat at 44.5° below
horizontal, 167.3° roll (measured by the board's own accelerometer; the
original dataset was recorded at 50.1° / 161.7° — see
[Limitations](#limitations)). Both grids are corrected into one world frame in the driver
(`firmware/src/orientation.rs`) and registered against each other.

**Wiring warning.** The ARDUINO digital header on this board (`CN13`) runs in
the *opposite* order to a NUCLEO-64's, and its first position is unpopulated.
Wiring by counted position puts SDA on a ground pin, which looks exactly like
an unfixable short. Wire label to label. The SATEL's `PWR_EN` must also be
driven high (A5 = PB0 on this board), or the sensor never appears on the bus.
The full story, including the wrong turns, is in [`NOTES.md`](NOTES.md).

![CN13 wiring](images-wiring-cn13.jpg)

## Building and running

```bash
# one-time
rustup target add thumbv8m.main-none-eabihf
cargo install probe-rs-tools
pip install matplotlib numpy   # for the heatmap viewer

cd firmware
cargo build --release
cargo run --release --bin fused_stream    # both sensors, paired frames
cargo run --release --bin tof_range       # live 8×8 ranging over RTT
cargo run --release --bin thermal_probe   # live 8×8 thermal over RTT
```

`probe-rs` flashes over the on-board ST-LINK and streams `defmt` logs back.
`probe-rs list` shows attached probes.

### Firmware programs

The firmware is a library (`src/lib.rs`, drivers in `src/vl53l5cx/` and
`src/amg8833.rs`) plus small single-purpose programs in `src/bin/`:

| Program | Purpose |
|---------|---------|
| `fused_stream` | Both sensors on one bus, paired at 5 Hz — the dataset format. Clears a stuck I2C bus and retries the AMG8833 probe at start-up (`src/i2c_recovery.rs`) |
| `tilt_check` | The rig's mount angle from the on-board accelerometer |
| `tof_range` | Live VL53L5CX ranging — the Phase 1 checkpoint |
| `thermal_probe` | Live AMG8833 thermal frames, banded against the frame median |
| `tof_probe` | First light through the FFI: ULD `is_alive` and `init` |
| `i2c_scan` | Confirms the bus and finds what answers on it |
| `bus_check` | Electrical check of SDA/SCL before blaming the protocol |
| `pin_wiggle` | Toggles PB8/PB9 for a logic analyser to trace to the header |
| `find_pwren` | Finds which analog pin the SATEL's `PWR_EN` is wired to |

The diagnostic programs are kept on purpose: each one settled a real fault, and
together they are a reusable bring-up kit for this board.

### Dataset

[`sessions/`](sessions/) holds every recording as gzipped CSV — raw ToF
distance and status plus temperature, 64 of each per frame — with the
format in [`sessions/README.md`](sessions/README.md). Walking-past sessions
were filmed by a webcam *only to label them*; the footage stays on the
recording machine, and only the derived per-frame labels are committed.

| Class | Frames | Sessions cover |
|-------|-------:|----------------|
| `empty` | 55,624 | Chair on its marks, pushed in, pulled out, turned, gone |
| `seated` | 37,643 | Upright, hunched, leaning back |
| `present` | 31,284 | Standing at the desk, reaching across, bent over the keyboard, walking past, sitting down and getting up |

Two recordings of the same desk, one person, one room:

- **2026-11-22 to 24**, 71 sessions, 58,451 frames, mount at 50.1° / 161.7°.
- **2026-11-28 to 30**, 72 sessions, 66,106 frames, re-recorded at 44.5° /
  167.3° after the head was knocked out of pose (NOTES, "The redo"): six
  rounds (morning, afternoon, evening on two days), each with the same 12
  sessions, including filmed walk-pasts and sit-down / stand-up
  transitions labelled frame by frame. Lights, weather, clothing and room
  temperature (24–28.8 °C) are recorded per round.

Frames within a session are near-duplicates, so this is 143 situations, not
124,551 independent samples — split by session, never by frame.

| Tool | Purpose |
|------|---------|
| [`tools/heatmap_viewer.py`](tools/heatmap_viewer.py) | Live view and CSV recorder (below) |
| [`tools/label_frames.py`](tools/label_frames.py) | Step through a session beside its video and label each frame |
| [`tools/class_look.py`](tools/class_look.py) | Gate 2 exit check: per-class average grids and a frame-level scatter into `figures/gate2/` |
| [`tools/encode.py`](tools/encode.py) | The model input: 3×8×8 per frame — ToF valid mask, distance with invalid zones read as far, thermal excess over the frame median |

```bash
python3 tools/class_look.py sessions figures/gate2/<round-name>
python3 tools/encode.py sessions          # per-session class counts
```

Why the encoding has a separate valid mask — a "valid" 0 mm reading that
clustered in one corner of the empty sessions — is in
[`NOTES.md`](NOTES.md) and the
[write-up](https://www.mapfumo.net/posts/2026/november/camera-free-occupancy-building-the-dataset/).

### Model

[`ml/`](ml/) trains and scores the classifier. Splits are by *round* — one
daypart on one day — never by frame, so every score is on a day the model
never saw (leave-one-round-out).

Scored on the six rounds of the current pose, holding each out in turn:

| Trained on | accuracy |
|---|---:|
| original 71 sessions only (the previous model, now in the wrong pose) | 76.7% |
| re-recorded 72 only, three seeds | 98.72% |
| **both, 143 sessions, three seeds — deployed (v3)** | **98.84%** |

No round-held-out model ever calls an empty room occupied after debouncing.
Five rounds score 98.5–99.7%; the sixth, a 28.5 °C afternoon, 96% — see
[Limitations](#limitations). (In the original pose, Gate 3: logistic
regression 98.2%, CNN 99.1%.) On the STM32U585 (ST Edge AI Core 4.0,
float32): ~49 KiB flash, 5.75 KiB RAM, 186,787 MACC per inference; the
generated C model matches PyTorch, and on the board 283 of 283 frames give
the PC's class. Previous models are tagged `phase3-model` and `model-v2`.

```bash
python3 -m venv ml/.venv && ml/.venv/bin/pip install torch scikit-learn onnx onnxruntime \
    --extra-index-url https://download.pytorch.org/whl/cpu
ml/.venv/bin/python ml/baseline.py          # baselines
ml/.venv/bin/python ml/train.py --train all --test new --seeds 3   # CNN, LORO
ml/.venv/bin/python ml/train.py --train all --final                # export ONNX
ml/st_check.sh                                                     # ST Edge AI check
```

Details and error analysis: [`NOTES.md`](NOTES.md), "Phase 3 — Model".

### Heatmap viewer

[`tools/heatmap_viewer.py`](tools/heatmap_viewer.py) turns any of the streams
into a live heatmap and can record labelled frames to CSV for training. With
`fused_stream` it shows both sensors side by side and records one row per
pair: raw ToF distance, ToF status and temperature, 64 of each.

```bash
cargo run --release --bin fused_stream \
    | python3 ../tools/heatmap_viewer.py --record session.csv --label empty
cargo run --release --bin tof_range | python3 ../tools/heatmap_viewer.py
cargo run --release --bin thermal_probe \
    | python3 ../tools/heatmap_viewer.py --record session.csv --label empty
python3 tools/heatmap_viewer.py --input saved_log.txt   # replay, no hardware
```

## Status

The project runs as eight gates, each with an exit criterion that is either
met or not ([`occupancy-sensor-project-plan.md`](occupancy-sensor-project-plan.md)
details the phases).

| Gate | | State |
|------|-|-------|
| 1 | Bring-up — both sensors on one bus, fixed rig | done — `phase1-bringup` |
| 2 | Dataset — labelled classes, separable by eye as heatmaps | done — `phase2-data` |
| 3 | Model — confusion matrix on held-out data | done — `phase3-model` |
| 4 | Live inference + on-device readout | done — `phase4-live` |
| 5 | Integrated into BACnet / Grafana | done — 2026-12-05 |
| 6 | Same firmware in C/FreeRTOS, measured against this one | in progress — [camera-free-occupancy-freertos](https://github.com/mapfumo/camera-free-occupancy-freertos) |
| 7 | Validated over a multi-day real-room run | |
| 8 | Published | |

**Working now:** Embassy firmware at 160 MHz; the VL53L5CX ULD linked through
FFI and ranging live; the AMG8833 driver in safe Rust; both grids in one world
frame and registered against each other; the rig re-aimed at the desk, where
both sensors clearly separate a seated person from an empty chair; a paired
two-sensor stream at 5 Hz; the host-side viewer and CSV recorder; 143
labelled sessions, in two mount poses, in which `empty`, `seated` and `present` separate by eye in
every daypart; the model input encoding; the CNN running on the board every
frame (ST Edge AI C over FFI, 8.2 ms), with two debouncers (occupancy and
class, 8 frames in a row each) turning frames into a reported state; a
stuck-bus recovery on the I2C line. A 10.8-minute live scripted test scored
against webcam labels: 0 false empty↔occupied changes, 12/12 caught. The
ILI9341 on the pole, facing the door, shows the debounced state,
occupied/vacant, confidence and the live ToF heatmap, drawn from the same
loop without changing the log. Alignment tools put the sensor head back
after it is moved: tilt and roll on the display (`tilt_check`), and a live
comparison with the empty-room reference for the turn an accelerometer
cannot see (`align`, `tools/compare_empty.py`).

A ten-minute soak confirmed the ToF's self-heating does not reach the
thermal image.

The Gate 4 exit test (2026-11-30, model v3, a 28.5 °C afternoon): the
display followed a scripted walk-in, sit, stand, bend over, sit hunched,
leave, walk past and return; every change within 2 s of the real one,
bent over `present` for 51 s unbroken, the walk-past never `seated`, no
false occupied↔vacant change.

**Next:** Gate 5 — MQTT, a BACnet object and a Grafana panel. The working
list is [`TODO.md`](TODO.md).

## Limitations

Measured, not guessed; the evidence is in [`NOTES.md`](NOTES.md).

- **It knows one viewpoint.** The model learns the room from where the
  sensor hangs. A knock of a few degrees of roll and yaw turned a reliable
  `seated` into a confident `present` and failed the first exit test; the
  previous model scores 76.7% in the new pose against 99% in its own. The
  rig is a camera boom on a ball head, not a fixed mount. The fix used here
  was to re-record the dataset in the new pose; a real installation needs a
  bracket that cannot move, or training data that spans the poses it will
  meet. `tilt_check`, `align` and `tools/compare_empty.py` detect a moved
  head; nothing corrects for one. The boom was always a stand-in: the
  intended installation is on the ceiling, which is a different viewpoint
  and needs its own training data. Gate 7 started at 45.2° / 167.5° after
  the head had drifted 1–3° in three weeks (NOTES, "Phase 6").
- **A hot room weakens the thermal half.** A thermopile sees contrast. At
  ~24 °C a seated person stands +5 °C above the room; at 28.5 °C, +2 °C,
  and 15–20 warm pixels become 2–7. Held out, that afternoon scores 96%
  (98.5–99.7% for the others), and its errors are the costly kind: a seated
  person called `empty`, 2–9 s of false *vacant* after debouncing. Only one
  hot afternoon is in the training data.
- **One person, one desk, one room.** Every session is the same person at
  the same desk. Two people, other furniture, a different room or another
  body shape are untested; `seated` / `present` is workstation occupancy,
  not a people count.
- **Walking past beside the chair can be invisible.** The sensor looks down
  at the seat; a pass alongside a chair on its marks often stays outside
  its view. That is by design for desk occupancy, but it is not a room
  presence sensor.

## Documentation

| File | What it is |
|------|------------|
| [`LEARNING.md`](LEARNING.md) | Plain-language explanation of the whole project, for someone new to embedded |
| [`NOTES.md`](NOTES.md) | Engineering log: measurements, findings, and the theories that failed |
| [`COLLECTION.md`](COLLECTION.md) | Gate 2 recording procedure: classes, labels, and the rules each session follows |
| [`docs/display_wiring.md`](docs/display_wiring.md) | ILI9341 pin map, harness, power, placement and troubleshooting |
| [`sessions/README.md`](sessions/README.md) | Dataset file format, columns and per-frame labels |
| [`TODO.md`](TODO.md) | Working list, ordered by when it matters |
| [`occupancy-sensor-project-plan.md`](occupancy-sensor-project-plan.md) | The seven-phase plan |

Write-ups at [mapfumo.net](https://www.mapfumo.net): [building the
dataset](https://www.mapfumo.net/posts/2026/november/camera-free-occupancy-building-the-dataset/).

## License

[MIT](LICENSE), except:

- `firmware/vendor/vl53l5cx/` — ST's VL53L5CX Ultra Lite Driver (v2.0.1),
  © STMicroelectronics, under [BSD-3-Clause](firmware/vendor/vl53l5cx/LICENSE.txt).
- `firmware/vendor/ai_model/` — C generated by ST Edge AI Core from this
  project's model, © STMicroelectronics, under ST's
  [SLA0104](firmware/vendor/ai_model/LICENSE.txt) (runs on ST devices only).
  ST's runtime library is linked from a local ST Edge AI install and is not
  redistributed here.
