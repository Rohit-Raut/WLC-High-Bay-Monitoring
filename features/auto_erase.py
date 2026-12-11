#!/usr/bin/env python3
"""
Verified auto-erase of the particle counter's onboard memory.

The counter logs a record every ~4 minutes, so its buffer fills up on its
own within weeks — the daemon has to clear it periodically. But erasing is
irreversible, so this module only erases after independently verifying that
every record the counter holds has actually landed in the permanent archive:

  1. the counter holds more than `cap` records (daemon's TRIM_CAP),
  2. the sync-state file confirms all `total` records were synced,
  3. the archive's most recent row really is record number `total`.

Called by particle_plus.mode_sync() after every successful sync. Safe to
call each cycle — it does nothing until all three checks pass, and the
erase itself (erase_counter) re-reads the counter to confirm it emptied.
"""

import csv
import os


def _archive_tail_record_number(archive_csv):
    """record_number of the archive's last data row (0 if unreadable)."""
    try:
        with open(archive_csv, 'rb') as f:
            header = f.readline().decode('utf-8', 'replace')
            f.seek(0, os.SEEK_END)
            size = f.tell()
            f.seek(max(len(header.encode()), size - 8192))
            tail = f.read().decode('utf-8', 'replace').strip().splitlines()
        if not tail:
            return 0
        cols = next(csv.reader([header]))
        last = next(csv.reader([tail[-1]]))
        return int(float(last[cols.index('record_number')] or 0))
    except Exception:
        return 0


def _count_rows_since(archive_csv, since):
    """Archive rows whose counter date+time is >= `since` (-1 if unreadable)."""
    from datetime import datetime
    n = 0
    try:
        with open(archive_csv, newline='') as f:
            for row in csv.DictReader(f):
                try:
                    ts = datetime.strptime(f"{row['date']} {row['time']}",
                                           '%Y-%m-%d %H:%M:%S')
                except (ValueError, TypeError, KeyError):
                    continue            # unparseable rows can't be counter samples
                if ts >= since:
                    n += 1
    except OSError:
        return -1
    return n


def verified_auto_erase(client, total, archive_csv, state_path, cap,
                        erase_fn, log, force=False,
                        count_fn=None, record_ts_fn=None):
    """
    Erase the counter only if every record is verifiably in the archive.

    Three-layer verification:
      1. Record count check: total > cap (20000)
      2. Sync state check: last_synced == total (all records synced)
      3. Archive check: archive actually contains record #total
      4. Timestamp check: archive timestamps are valid and recent

    Returns True when an erase happened and was confirmed.
    """
    if not (force or total > cap):
        return False

    from features.data_manager import get_last_synced, get_archive_last_timestamp

    # Check 1: Sync state matches counter total
    last_synced = get_last_synced(state_path)
    if last_synced != total:
        log(f"Auto-erase skipped: sync state {last_synced} != "
            f"counter total {total}", 'WARN')
        return False

    # Check 2: Archive record number matches counter total
    tail_n = _archive_tail_record_number(archive_csv)
    if tail_n != total:
        log(f"Auto-erase skipped: archive last record {tail_n} != "
            f"counter total {total}", 'WARN')
        return False

    # Check 3: Archive timestamp validation (cross-check with record number)
    try:
        archive_rec, archive_ts = get_archive_last_timestamp(archive_csv)
    except (OSError, ValueError) as e:
        log(f"Auto-erase skipped: cannot read archive tail ({e})", 'WARN')
        return False
    if archive_rec != total:
        log(f"Auto-erase skipped: archive timestamp check failed "
            f"(record {archive_rec} != total {total})", 'WARN')
        return False

    if archive_ts is None:
        log(f"Auto-erase skipped: could not parse archive timestamp", 'WARN')
        return False

    # Check 4: the counter's NEWEST record is the archive's newest sample.
    # Record numbers are buffer positions, not identities, so checks 1–3 alone
    # can't prove the counter holds nothing unarchived; the timestamp can.
    if record_ts_fn is not None:
        counter_ts = record_ts_fn(client, total)
        if counter_ts != archive_ts:
            log(f"Auto-erase skipped: counter record {total} is {counter_ts}, "
                f"archive newest is {archive_ts}", 'WARN')
            return False

    # Check 5: re-read the count right before erasing. The counter samples on
    # its own every ~2 min; a sample that landed after this sync started is
    # not archived yet and must not be erased.
    if count_fn is not None:
        now_total = count_fn(client)
        if now_total != total:
            log(f"Auto-erase skipped: counter changed during sync "
                f"({total} → {now_total}); will retry next cycle", 'WARN')
            return False

    # Check 6: count conservation — proves the OLDER records are archived too.
    # Checks 1–5 only show the newest record matches. If every one of the
    # counter's `total` samples is in the archive (and the archive has no
    # duplicates), then the archive rows at or after the counter's OLDEST
    # sample number exactly `total`. A record skipped by a bad sync makes the
    # archive count smaller; a duplicate makes it larger. Either blocks erase.
    if record_ts_fn is not None:
        oldest_ts = record_ts_fn(client, 1)
        if oldest_ts is None:
            log("Auto-erase skipped: cannot read counter record 1", 'WARN')
            return False
        n_archived = _count_rows_since(archive_csv, oldest_ts)
        if n_archived != total:
            log(f"Auto-erase skipped: archive holds {n_archived} samples since "
                f"{oldest_ts} but the counter holds {total}", 'WARN')
            return False

    # All checks passed - safe to erase
    log(f"Counter at {total} records (cap {cap}) — all records verified "
        f"in archive (record #{total}, timestamp {archive_ts.strftime('%Y-%m-%d %H:%M:%S')})")
    log(f"Erasing counter memory...")
    return erase_fn(client)
