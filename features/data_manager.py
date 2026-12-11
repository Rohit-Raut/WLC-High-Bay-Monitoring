#!/usr/bin/env python3
"""
data_manager.py — Dataset lifecycle management for WLC-High-Bay particle monitoring.

Three datasets:
  measurement_archive.csv — ALL synced records ever, local only (gitignored).
                            Never pruned; the complete permanent record.
  live.csv                — Last 30 days of synced particle measurements.
                            Rebuilt from archive after every sync. Pushed to GitHub
                            for display and download.
  env_live.csv            — 10-second live env snapshots (temp/RH).
                            Trimmed to 30 days. Pushed to GitHub.

Called from particle_plus.py after each sync and at startup.
Bug fixes for counter-erase sync tracking live in particle_plus.py;
this module handles only dataset management logic.
"""

import csv
import json
import os
import shutil
from datetime import datetime, timedelta


LIVE_DAYS = 30


# ─── SYNC STATE ───────────────────────────────────────────────────────────────
# The counter resets record numbers to 1 after an erase.  We track the last
# successfully synced record number in a small JSON file so mode_sync can
# detect the reset and restart from record 1 instead of skipping new data.

def get_last_synced(state_path):
    """Return last synced record number from state file, or 0 if absent/corrupt."""
    if not os.path.exists(state_path):
        return 0
    try:
        with open(state_path) as f:
            return int(json.load(f).get('last_synced', 0))
    except (json.JSONDecodeError, ValueError, KeyError, OSError):
        return 0


def set_last_synced(state_path, n):
    """Persist last synced record number to state file."""
    state = {}
    if os.path.exists(state_path):
        try:
            with open(state_path) as f:
                state = json.load(f)
        except Exception:
            pass
    state['last_synced'] = n
    state['updated'] = datetime.now().isoformat()
    with open(state_path, 'w') as f:
        json.dump(state, f)


def reset_sync_state(state_path):
    """Reset last_synced to 0 after a counter erase so the next sync starts from record 1."""
    with open(state_path, 'w') as f:
        json.dump({'last_synced': 0, 'erased': datetime.now().isoformat()}, f)


def read_last_row(csv_path, chunk=8192):
    """
    Return the LAST data row of a CSV as a dict, without reading the whole file.
    Returns None if the file is missing or has no data rows.

    The header is ALWAYS taken from line 1 of the file. (The old code guessed the
    header from the first line of the tail chunk; for any file > 8 KB that line
    is a partial data row, so every lookup silently returned "empty" — which
    disabled auto-erase and the stale-data guard. See DEBUG_LOG.md.)
    Raises OSError / ValueError on a malformed file, so callers can tell
    "empty" apart from "unreadable".
    """
    if not os.path.exists(csv_path):
        return None
    with open(csv_path, 'rb') as f:
        header = f.readline().decode('utf-8', 'replace').strip()
        data_start = f.tell()                 # byte offset where data rows begin
        f.seek(0, os.SEEK_END)
        size = f.tell()
        if size <= data_start:                # header only (or empty file)
            return None
        # Read backwards in growing chunks until we hold at least one full line
        # (a single row is ~400 bytes, so the first chunk almost always suffices).
        while True:
            start = max(data_start, size - chunk)
            f.seek(start)
            lines = f.read().decode('utf-8', 'replace').strip().splitlines()
            if len(lines) >= 2 or start == data_start:
                break
            chunk *= 2
    if not header or not lines:
        return None
    row = next(csv.DictReader([header, lines[-1]]))
    # csv.DictReader marks a short row with None values and a long row with a
    # None key — either way the last line is torn (e.g. a half-written append).
    if None in row or None in row.values():
        raise ValueError(f"last row of {csv_path} has the wrong number of fields")
    return row


def get_archive_last_timestamp(archive_path):
    """
    Get (record_number, datetime) of the last record in the archive.
    Returns (0, None) if the archive doesn't exist or has no data rows.
    Raises ValueError if the archive HAS data but its last row can't be parsed —
    "unreadable" must never look like "empty", or a sync would start over from
    record 1 and re-append the whole counter (the bug fixed 2026-12-08).
    """
    row = read_last_row(archive_path)
    if row is None:
        return (0, None)
    record_num = int(float(row.get('record_number') or 0))
    # Strictly the COUNTER's date+time — no fallback to sync_time (host clock),
    # because this value is compared against counter timestamps.
    try:
        timestamp = datetime.strptime(f"{row.get('date', '').strip()} "
                                      f"{row.get('time', '').strip()}",
                                      '%Y-%m-%d %H:%M:%S')
    except ValueError:
        timestamp = None
    if timestamp is None:
        raise ValueError(f"cannot parse timestamp of last archive row: "
                         f"{row.get('date')!r} {row.get('time')!r}")
    return (record_num, timestamp)


# ─── TIMESTAMP PARSING ────────────────────────────────────────────────────────

def _parse_row_ts(row):
    """Return datetime for a data row using counter date/time, then sync/snapshot fallback."""
    d = row.get('date', '').strip()
    t = row.get('time', '').strip()
    if d and t:
        try:
            return datetime.strptime(f"{d} {t}", '%Y-%m-%d %H:%M:%S')
        except ValueError:
            pass
    for key in ('sync_time', 'snapshot_time'):
        val = row.get(key, '').strip()
        if val:
            try:
                return datetime.fromisoformat(val)
            except ValueError:
                pass
    return None


# ─── LIVE CSV (30-day particle window) ────────────────────────────────────────

def rebuild_live_csv(archive_path, live_path, days=LIVE_DAYS):
    """
    Rewrite live.csv as the last `days` days of records from measurement_archive.csv.
    Called after every sync so live.csv is always a fresh 30-day rolling window.
    Returns count of rows written.
    """
    cutoff = datetime.now() - timedelta(days=days)
    rows = []
    fieldnames = None
    if os.path.exists(archive_path):
        with open(archive_path, 'r', newline='') as f:
            reader = csv.DictReader(f)
            fieldnames = reader.fieldnames
            for row in reader:
                dt = _parse_row_ts(row)
                if dt is None or dt >= cutoff:
                    rows.append(row)
    if not rows or fieldnames is None:
        return 0
    with open(live_path, 'w', newline='') as f:
        writer = csv.DictWriter(f, fieldnames=fieldnames)
        writer.writeheader()
        writer.writerows(rows)
    return len(rows)


# ─── ENV SNAPSHOT TRIMMING ────────────────────────────────────────────────────

def trim_env_csv(env_path, days=LIVE_DAYS):
    """
    Remove rows older than `days` days from the env snapshot CSV (in-place rewrite).
    Called periodically from mode_live to prevent unbounded growth.
    Returns count of rows kept.
    """
    if not os.path.exists(env_path):
        return 0
    cutoff = datetime.now() - timedelta(days=days)
    rows = []
    fieldnames = None
    with open(env_path, 'r', newline='') as f:
        reader = csv.DictReader(f)
        fieldnames = reader.fieldnames
        for row in reader:
            # DictReader puts extra (beyond-header) columns under key None — strip them
            row.pop(None, None)
            dt = _parse_row_ts(row)
            if dt is None or dt >= cutoff:
                rows.append(row)
    if fieldnames is None:
        return 0
    # Fieldnames list itself may contain None if header had trailing comma — remove it
    clean_fieldnames = [f for f in fieldnames if f is not None]
    with open(env_path, 'w', newline='') as f:
        writer = csv.DictWriter(f, fieldnames=clean_fieldnames, extrasaction='ignore')
        writer.writeheader()
        writer.writerows(rows)
    return len(rows)


# ─── MIGRATION ────────────────────────────────────────────────────────────────

def migrate_old_files(data_dir):
    """
    One-time migration from legacy file names to the new naming scheme.
    Safe to call at every startup — only copies if the destination doesn't exist.

      measurements.csv  →  measurement_archive.csv  (all particle data, local)
      live.csv          →  env_live.csv              (10s env snapshots)
    """
    _safe_copy(
        os.path.join(data_dir, 'measurements.csv'),
        os.path.join(data_dir, 'measurement_archive.csv'),
    )
    _safe_copy(
        os.path.join(data_dir, 'live.csv'),
        os.path.join(data_dir, 'env_live.csv'),
    )


def migrate_archive_dir(data_dir, archive_dir):
    """
    One-time copy of the permanent archive (+ its sync-state file) from the
    repo-local data/ dir into the shared project space. Safe to call at every
    startup — only copies files the destination doesn't have yet. The
    originals are left behind in data/ as a backup (gitignored, never read
    again once the project-space copies exist).
    """
    if os.path.abspath(archive_dir) == os.path.abspath(data_dir):
        return
    for name in ('measurement_archive.csv', 'counter_state.json'):
        _safe_copy(os.path.join(data_dir, name),
                   os.path.join(archive_dir, name))


def _safe_copy(src, dst):
    """Copy src → dst only if src exists and dst does not."""
    if os.path.exists(src) and not os.path.exists(dst):
        shutil.copy2(src, dst)
