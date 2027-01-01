# Gate 7 failure log

One row per wrong report, short or long. Kind: false vacant, false
occupied, wrong class (seated vs present), or outage. Every row ends up in
README "Limitations" or is explained away with evidence.

| When (local) | Duration | Board said | Truth | Kind | Likely cause | Evidence |
|---|---|---|---|---|---|---|
| 2027-01-01 09:31:04 | 3 h 46 min (to 13:17:21) | nothing (OFFLINE after 5 s; last state `seated`) | unknown: diary has no entry for the morning | outage | `vl53l5cx_get_ranging_data` returned an error once; `fused_stream` parks in `stall()` on that by design (`fused_stream.rs:333`) and never retries. Possibly the same loose contact behind the AMG8833 drop on 31 Dec | raw `trials/gate7/raw/2027-01-01_09.log.gz` ends `[ERROR] get_ranging_data failed` after frame 467280; health.log GAP 13582.8 s; kernel log shows USB re-enumeration at 13:17:09 and the board restarting from frame 0: restarted by hand (confirmed by Tony). Response: external watchdog in `tools/gate7_collect.py` from 2027-01-02 00:49 (resets.log); firmware retry/re-init after the run |
