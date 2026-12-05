//! The occupancy line: what the device tells the rest of the building.
//!
//! One JSON object per line, written on every debounced state report (each
//! change, plus a heartbeat once a second), for example:
//!
//! ```text
//! {"frame":1234,"uptime_ms":248110,"state":"seated","state_id":1,"occupied":true,"confidence":0.973,"changed":false}
//! ```
//!
//! Today it goes out on USART1, the ST-LINK virtual COM port, and a script
//! on the PC publishes it to MQTT unchanged (`bridge/serial_to_mqtt.py`). If
//! the device ever publishes over its own Wi-Fi, this same line is the MQTT
//! payload, so nothing downstream has to change.
//!
//! Field names are the contract with the PC side; add fields rather than
//! renaming them.

use core::fmt::Write as _;

use crate::inference::CLASSES;

/// Longest line `format` can produce, with room to spare.
pub const LINE_MAX: usize = 192;

/// One state report.
pub struct Report {
    pub frame: u32,
    pub uptime_ms: u64,
    /// Index into `CLASSES`: 0 empty, 1 seated, 2 present.
    pub state: usize,
    pub occupied: bool,
    /// Model probability of `state` for this frame, 0.0–1.0.
    pub confidence: f32,
    /// True when this report is a state change, false for a heartbeat.
    pub changed: bool,
}

/// Format `r` as one JSON line, newline included. Returns the bytes to send.
pub fn format<'a>(r: &Report, buf: &'a mut [u8; LINE_MAX]) -> &'a [u8] {
    let mut w = Buf { buf, len: 0 };
    // Cannot fail: every field is bounded and LINE_MAX leaves room for all of
    // them at their widest. If it ever does, the line is dropped, not cut.
    let ok = write!(
        w,
        "{{\"frame\":{},\"uptime_ms\":{},\"state\":\"{}\",\"state_id\":{},\"occupied\":{},\"confidence\":{:.3},\"changed\":{}}}\n",
        r.frame,
        r.uptime_ms,
        CLASSES[r.state],
        r.state,
        r.occupied,
        r.confidence,
        r.changed
    )
    .is_ok();
    let len = if ok { w.len } else { 0 };
    &w.buf[..len]
}

struct Buf<'a> {
    buf: &'a mut [u8; LINE_MAX],
    len: usize,
}

impl core::fmt::Write for Buf<'_> {
    fn write_str(&mut self, s: &str) -> core::fmt::Result {
        let b = s.as_bytes();
        let end = self.len + b.len();
        if end > LINE_MAX {
            return Err(core::fmt::Error);
        }
        self.buf[self.len..end].copy_from_slice(b);
        self.len = end;
        Ok(())
    }
}
