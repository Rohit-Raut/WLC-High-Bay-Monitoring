# Debug log: particle counter monitoring (WLC High Bay clean tent, DUNE @ Yale)

Tracking file for the "dashboard takes 10–15 s to load / system buggy" investigation.
**No code or data was modified during this investigation.** All checks were read-only.

---

## 2026-12-08: Investigation #1 (slow dashboard)

**Status:** root cause confirmed by Fable review (verdict: chain correct; fix plan had blockers, now listed below).
**Nothing fixed yet.**

### Symptom
Dashboard is slow to load (10–15 s or longer) and the system feels buggy.

### Size snapshot at time of investigation

| Item | Value | Expected |
|------|-------|----------|
| `index_local.html` (served by `local_serve.py` :9900) | **2.7 GB** | ~50 MB for ~116k real samples |
| `local_serve.py` process memory (RSS) | **34 GB** | — |
| `particle_plus.py --all` RSS | 5 GB | — |
| `index.html` (public page) | **595 MB** | last commit: 6.5 MB |
| `data/live.csv` (30-day window) | **1,525,232 rows** | 21,602 unique (date,time) ≈ 21,600 expected at 120 s cadence |
| `/project/.../measurement_archive.csv` | **6,270,665 rows, 1.9 GB** | 116,249 unique (date,time) keys (~54×) |
| `sync_log.txt` | 1.3 GB | not rotated |
| `/project` filesystem | 95% full | — |

### Root cause chain (confirmed)

1. **Bug — `features/data_manager.py:92`, `get_archive_last_timestamp()`**
   ```python
   header = tail[0] if not tail[0].startswith('record_number') else None
   ```
   The condition is inverted. For files over 8 KB, `tail[0]` is a partial data row that then
   gets used as the header. The function returns `(0, None)` on the real archive (verified), while
   `auto_erase._archive_tail_record_number` returns `44999` (correct). It works on files under 8 KB,
   which is why a small test would pass. The bare `except: return (0, None)` hides the failure.
   The bug appears to come from commit `f0fede24` (2026-06-21); not proven line-by-line.

2. **Auto-erase disabled.** Check 3 in `verified_auto_erase` always fails. The log shows
   **43,267** "Auto-erase skipped: archive timestamp check failed" lines, the first on
   2026-07-20 13:52 (total = 20001). That is about one per record above the 20000 cap.
   **A daemon-initiated erase has never succeeded since 2026-06-08** (that attempt returned False).
   The 06-21 and 09-01 resets were done externally.

3. **Counter fills (~2026-11-09) and becomes a rotating buffer.** Its capacity is 45,000 records
   (the vendor datasheet says "rotating buffer"). The count climbs to 45000, and then the next
   sample drops the oldest 29 records, so it reads 44972. This **sawtooth** repeats every
   29 samples (~58 min).

4. **False "counter reset".** `mode_sync` (`particle_plus.py:2082`) treats `last_synced > total`
   as an erase and resyncs from record 1. It reads all ~45k records (0.36 s each, **~4.5 h**) and
   appends them again. Only ~145 of them are actually new. **141 false resets** since 2026-11-09
   (the other 4 of the 145 in the log are genuine). The ~4.8 h period comes from the resync duration.

5. **The stale-data guard is disabled by the same bug.** `archive_last_ts` is `None`, so the
   `new_ts < archive_last_ts` check is skipped.

6. **Downstream growth.** The archive has ~54× duplication and `live.csv` ~70×.
   `generate_dashboard_html` loads every row, so `local_serve.py` builds a 2.7 GB page from
   6.27M rows. That takes about 2m20s, every 5 min. It also loads that page into RAM and gzips it.
   → **The slow load.**

### Additional effects (from the Fable review, partly verified)
- **Charts are wrong in time, not just slow.** Duplicate copies share a timestamp, so the
  "bulk batch" logic (`particle_plus.py:598-663`) re-spaces them at 60 s intervals. That smears each
  sample over ~69 min on the 30-day page and ~2.3 h on the full-history page. *(Not independently verified.)*
- **Samples are not lost, only archived late** (up to ~4.6 h). The counter keeps sampling on its
  own. *(Correction: an earlier draft said samples weren't taken; that was wrong.)*
- **The env temp/RH stream (`env_live.csv`) is blind during resyncs.** It has ~94% dead time since 11-09.
- **Alerts judge stale data.** They read the last archive row, which can be up to ~4.8 h old.
- **`alerts.py:294-315`** loads all of `live.csv` (1.5M rows) **and** the 1.9 GB archive into
  memory every 5 min, only to use `rows[-1]`. If either read fails, the alert check gets nothing back
  and reports no error, so alerts can go blind.
- `mode_dashboard()` runs while holding `_modbus_lock` after connection failures (`particle_plus.py:1974`).
- `rebuild_live_csv` re-reads the full archive after every sync.

### Other issues found
| # | Issue | Where |
|---|-------|-------|
| O1 | Thresholds disagree: `config.yaml` 40–**90** °F vs `alerts.py` 40–**85** °F (both comments say they match). The READMEs still say 50–85 / 30–70 %RH. | uncommitted edits |
| O2 | `COOLDOWN_HOURS = 12` (README: 2). Cron runs every 5 min (README: 10). | uncommitted / crontab |
| O3 | `index.html` (595 MB) is git-tracked and modified. **Do not commit it**; GitHub rejects files over 100 MB. | git |
| O4 | `sync_log.txt` is 1.3 GB with no rotation. | `log()` |
| O5 | `config.yaml` IP `10.66.07.169`, but README **and `misc/force_erase.py:14`** hardcode `10.66.66.68`. `force_erase.py` also decodes the record count with the opposite word order to the daemon. | config / misc |
| O6 | `/project` 95% full. | storage |
| O7 | `timestamp_valid` False on 100% of rows. Known quirk, handled at `particle_plus.py:564`. | — |
| O8 | **Real ~1 h data gap at the DST fall-back on 2026-11-01.** The daemon wrote the clock back from 01:58 to 01:00. The record count then stayed at 39125 until 02:00, so ~30 samples were never taken. Two different samples also share the key `2026-11-01 02:00:30` (archive lines 91534–91535, verified). The link to the clock step is inferred from timing. | `sync_counter_clock` |
| O9 | `verified_auto_erase` erases using the `total` read at the start of the sync and never re-reads it. A sample that lands during a long sync could be erased before it is archived. | `auto_erase.py` |
| O10 | `save_to_csv` builds the column list from `records[0].keys()`. If the first record's read is incomplete, the whole batch can be written with misaligned columns. | `particle_plus.py` |

### Blockers before any fix (from the Fable review)
- **B1. Don't dedup on `(date, time)`.** Two different samples share a timestamp (O8).
  - Key on all counter-measured columns instead, excluding `record_number`, `sync_time` and `location`, and keep the first occurrence.
  - Afterwards, list any `(date, time)` that still has more than one distinct row and inspect those by hand.
  - Check that every row has 56 fields.
  - Write the result to a new file and run it with the daemon stopped.
- **B2. The one-time erase has no safe procedure yet.**
  - `record_number` is a position in the counter's buffer, not a stable ID, so "is everything archived?" can't be checked by record number.
  - Neither erase path has worked in production: the daemon's erase hasn't succeeded since June, and `force_erase.py` points at the old IP.
  - Before any erase: stop the daemon, stop sampling, read the newest records down to the archive's newest timestamp, and check that the gaps between samples are about 120 s.
  - Then test auto-erase under supervision with a temporarily low `trim_cap`.
- **B3. Fixing line 92 alone is worse than it looks.** Without an erase, every sync would read
  all 45k records (4.5 h, holding the lock) and then refuse, over and over. Nothing new would be
  archived, and data loss would start once the buffer overwrites (~62 days). At exactly
  `total = 45000` it would also wrongly report "Already up to date".
  - Move the stale-data guard before the read loop.
  - Replace reset detection with a timestamp-based search: binary-search the counter's records for the first one newer than the archive (~16 reads instead of 45k).

### Fix directions (NOT applied; for discussion)
1. Fix `get_archive_last_timestamp`: always read line 1 as the header, as `_archive_tail_record_number` does.
2. Find new records by timestamp instead of by `last_synced > total`.
3. One safe, verified counter erase (B2).
4. Dedup the archive into a new file (B1), then rebuild `live.csv`.
5. Re-read the count right before erasing (O9). Sync the counter clock in UTC, or never step it backward (O8).
6. Make alerts read only the tail of the CSV. Add log rotation. Cap or downsample what goes into the HTML.

---

## 2026-12-08: Fix #1 implemented (daemon stopped by Rohit)

### Code changes
| File | Change |
|------|--------|
| `features/data_manager.py` | New `read_last_row()` that always takes the header from line 1. `get_archive_last_timestamp()` now **raises** on an unreadable archive instead of returning `(0, None)`. |
| `particle_plus.py` | `read_record_timestamp()` reads only date/time. `find_first_new_record()` uses a fast path, then a binary search **by timestamp**. `mode_sync` uses it instead of the `last_synced > total` rule. It discards the batch if the buffer rotated mid-read, refuses to save if the first record isn't newer than the archive, and warns on backward clock steps. `erase_counter` accepts ≤ 2 leftover records (`ERASE_MAX_LEFTOVER`). |
| `features/auto_erase.py` | Check 4: the counter's newest timestamp must equal the archive's newest. Check 5: re-read the count right before erasing and skip if it changed. |
| `features/alerts/alerts.py` | Latest-row readers read only the file tail, and errors are logged instead of swallowed. |
| `misc/dedup_archive.py` (new) | De-duplicates the archive. Identity = measurement columns, excluding `record_number`, `sync_time`, `location` and the PM-mass columns. Keeps the first copy. |

### New finding while de-duplicating
The **PM mass columns are recomputed by the counter on every read-back.** Re-reads of the
same sample differ by ±0.01 µg/m³ (seen in 4,403 samples). Mass values therefore carry at
least ±0.01 µg/m³ of read-out jitter, and they can't be used to identify a sample.

### Data operations (performed)
- Archive de-duplicated: 6,270,665 → **116,249** rows. There were 0 malformed rows.
  - 2 corrupt reads (`20??-??-??`, NaN values) were moved to `measurement_archive.rejects.csv`.
  - The DST collision at 2026-11-01 02:00:30 was kept as 2 samples.
  - Since 2026-10-18 every gap is 117–122 s, so nothing is missing.
- Original kept: `/project/dune/slow_control/particle_plus/measurement_archive.csv.bak-20261208` (1.9 GB).
- `live.csv` rebuilt: 1,525,232 → **21,536** rows (6.5 MB).

### Verified
- Offline ring-buffer simulation, covering the fast path, rotation, rotation mid-read, external erase and auto-erase: 103 samples produced = 103 archived, 0 duplicates, 0 missing.
- All repo tests pass (`test_atomic_write`, `test_local_serve`, `test_location`, `test_alerts`).
- Dashboard build: public 1.8 s / 8.8 MB, local **4.6 s / 55 MB** (was ~2m20s / 2.7 GB).
- `alerts.py` run time: ~2 s.

### Not done / still open
- O1 (thresholds), O2, O3 (don't commit the 595 MB `index.html`), O4 (log rotation), O5 (IP), O8 (DST clock step) and O10 are all still open.
- **First restart = first production erase since June.** Watch `sync_log.txt` for the `Counter at … verified … Erasing` lines.

### Validation
- **Fable review (2026-12-08):** causal chain confirmed. Corrections applied above:
  - 17,423 → 43,267
  - 145 → 141 false resets
  - "drift" → sawtooth
  - "samples not taken" → archived late

  Blockers B1–B3 added. Fable's work was read-only (code and log greps, nothing executed).
- Spot-checked by Claude: 43,267 count, 141 false resets, duplicate key at archive lines 91534–91535, process RSS.

---

## 2026-12-10: Check #2 (post-fix health + remaining optimization)

**Read-only check. No code changed.** One side effect: test builds called `log()` and added ~4 lines to `sync_log.txt` at 19:13.

### Fix #1 is working in production
- **First production auto-erase since June:** 2026-12-10 04:25:46, at 44,981 records. A 04:24 attempt was correctly skipped because the count changed mid-sync (check 5 working). The counter now holds ~443 records and each sync reads 1 new record in ~1 s.
- Archive: 118,291 rows. December rows: 0 duplicate keys, 0 non-monotonic times, 0 gaps > 130 s.
- `sync_log.txt` growth is now ~3 MB/day; it was ~50 MB per few days during the resync storms.
- Processes: daemon RSS 220 MB (was 5 GB), `local_serve.py` 940 MB (was 34 GB).

### Remaining cost, measured
| Item | Now | Note |
|------|-----|------|
| `index_local.html` | 56.3 MB (6.7 MB gzipped) | browser re-downloads and re-parses it on every 5-min auto-reload |
| Local build | 6.6 s + 1.3 s gzip, every 5 min | in the `local_serve` process |
| Public `index.html` | 8.8 MB, 1.5 s, every 5 min | GitHub push is disabled, so nothing reads this page |
| `rebuild_live_csv` | 1.6 s after **every** sync (every 2 min) | re-reads the whole 37 MB archive to append 1 row |

### Findings (P = priority)
- **P1. The timestamp array is embedded 13×.** `build_series_traces` (`features/dashboard/plot_builder.py`) puts the full `x` list into each of the 6 COUNTS and 6 PM traces, on top of `TS`. At 2.7 MB per copy that is ~33 MB of the 56 MB page, and the public page has the same pattern.
  - Fix: emit traces without `x`, then in JS run `COUNTS.forEach(t => t.x = TS); PM.forEach(t => t.x = TS);`. The JS only `.slice()`s `tr.x`, so sharing one array is safe.
  - Expected result: ~23 MB local, ~3.5 MB public.
- **P2. `ENV_SENSORS` is 9.6 MB.** The "Particle Counter" series repeats 118k timestamp strings again, and the Shelly series have full history.
- **P3. `rebuild_live_csv` after every sync.** Appending the new rows and trimming once an hour would avoid re-reading the 37 MB archive, which grows ~22k rows/month.
- **P4. The public `index.html` is regenerated every 5 min although `github.enabled: false`.** Skip it while push is off.
- **P5. Full page reload every 5 min.** The longer-term fix is to serve the data as a JSON endpoint from `local_serve.py` and have the page fetch only rows newer than its last timestamp.
- **P6. Log rotation (O4).** Archive or compress the 1.3 GB legacy `sync_log.txt`, then use `logging.handlers.RotatingFileHandler` or logrotate. `alert_log.txt` and `alert_cron.log` are 4.5–5.4 MB each.
- **P7. `.git` is 2.7 GB:** 2.56 GiB of loose objects against a 108 MB pack, probably from staging the 595 MB `index.html`. Check with `git count-objects -vH`; reclaim with `git gc`.

### Still open from Check #1
- **O1, worse than recorded.** Temp/RH bands now disagree in 3 places:
  - `config.yaml` 40–90 °F / 20–80 %
  - `alerts.py` 40–85 °F / 20–80 %
  - dashboard cards hardcoded 50–85 °F / 30–70 % at `particle_plus.py:886-887`, and the notice uses 30–70 % at `:1210`. These ignore `config.yaml`.
- **O5.** `10.66.66.68` is still hardcoded in `misc/*.py`, `alerts.py:519` (`COUNTER_HINT`) and the defaults in `config_loader.py` and `particle_plus.py:46`.
- **Fix #1 code is uncommitted** (`particle_plus.py`, `features/*`, `misc/dedup_archive.py`, `test_sync_sim.py`, this file). Commit the source only, never `index.html`, `data/*` or the pid file.
- O2, O8, O10 unchanged.

---

## 2026-12-10: Fix #2 (after Fable and impact review), NOT yet live: needs restarts

### Reviews
- **Fable verdict: "has blockers".**
  - New blocker B1, below.
  - P1 and P4 are safe with changes.
  - P2 only with a guard.
  - **P3 rejected** (incremental `live.csv`): a missed append leaves `live.csv` stale, and `alerts.py` reads temp/RH from it with no age check.
- **Impact review:** same verdicts. The deploy-order risk for P1 is handled by putting the `x = TS` line in the generated data block.

### B1, regression from Fix #1 (found by Fable, verified)
- `save_to_csv` now writes by the file's header. `env_live.csv` ends in `sync_time`, but snapshots set `snapshot_time`, so the stamp was silently dropped.
- From 2026-12-10 04:13 every env row has an empty timestamp, and the reader skipped those rows.
- Temp/RH cards were stuck on 2026-12-07 values (RH 21 %, 73.8 °F).
- No data lost: each row still has the counter's date and time.

### Changes (code only; nothing running is affected until restart)
| Change | Where |
|---|---|
| B1: snapshot stamp written as `sync_time`. `save_to_csv` warns once per file and key set when it drops fields. The env reader falls back to the counter's date+time when the stamp is empty, so the 2,643 affected rows are read again and need no backfill. | `particle_plus.py` `read_live_snapshot`, `save_to_csv`, env reader |
| P1: COUNTS/PM traces no longer embed `x`. The data block runs `COUNTS/PM.forEach(t => t.x = TS)`. Unused `CH1_C`/`CH2_PM` removed. | `particle_plus.py`, `features/dashboard/plot_builder.py` (`include_x=`) |
| P4: the daemon's automatic public `index.html` builds (background push path and the ~65 s offline branch, which held `_modbus_lock`) are skipped when `github.enabled: false`. `--dashboard` still builds. | `particle_plus.py` `mode_sample` |
| P2: **reverted.** The guard (share `TS` only if identical) never fires: the bulk-batch re-spacing shifted 23 timestamps on 2026-06-21 by about 11 s. | — |

### Verified (offline, scratchpad builds; live files untouched)
- **Page sizes:** local 56.3 → **21.8 MB** (build 4.8 s); public 8.8 → **2.6 MB**.
- **Node check:** every COUNTS/PM trace `x === TS`, lengths match.
- **Cards now current:** 72.5 °F, RH 26 %.
- **Writer check:** on a copy of `env_live.csv`, the stamp lands in the last column, and the dropped-key warning fires once.
- **Tests pass:** `test_chart_helpers.js`, `test_location.py`, `test_atomic_write.py`, `features/alerts/test_alerts.py`, `test_sync_sim.py`.
- `test_local_serve.py` was NOT run: it overwrites the live `index_local.html`.

### Still open
- P3: alerts should take temp/RH from the newer of `live.csv` and the archive, or from the archive only. After that, `live.csv` could be rebuilt only when needed.
- Temp/RH thresholds: a user decision. Four sets exist, including the `config_loader` defaults.
- `local_serve`/`network_serve` serve the whole repo directory, including `alerts_secrets.py`. Serve only the page.
- Move the auto-erase count re-read to just before the erase (it currently runs before check 6's archive scan).
- The 23 re-spaced June-21 timestamps: the bulk-batch logic does fire on real data.
- Log rotation, `git gc`, misc IPs.
