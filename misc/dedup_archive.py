#!/usr/bin/env python3
"""
De-duplicate measurement_archive.csv after the false-"counter reset" re-syncs
of 2026-11-09 → 2026-12-07 (see DEBUG_LOG.md), which appended every counter
record again ~5× a day.

What identifies a sample?
  A row has two kinds of columns:
    * MEASUREMENT columns — date, time, flow, temp, RH, every channel value.
      These were produced by the counter when the sample was taken and are
      identical every time the same sample is read back.
    * READ-OUT columns   — record_number (a position in the counter's buffer,
      which shifts), sync_time (when we read it) and location (stamped by the
      daemon at read time, so a later re-read can carry a newer label).
    * DERIVED columns    — PM mass (*_diff_mass_ugm3, *_pm_ugm3). The counter
      recomputes these when a record is read back, and they jitter by
      ±0.01 µg/m³ between reads of the SAME sample (seen in 4,403 samples
      read more than once), so they can't be part of the identity.
  Two rows are the same sample  ⇔  all MEASUREMENT columns are equal.
  (date+time alone is NOT enough: 2026-11-01 02:00:30 is two different samples
  after the DST clock step.)
  Rows whose date/time can't be parsed (corrupt reads, e.g. '20??-??-??') go
  to <archive>.rejects.csv rather than being silently dropped.

  The FIRST copy of each sample is kept: it was read soonest after the sample
  was taken, so its location label is the right one.

Usage (daemon must be stopped for --apply):
  python3 misc/dedup_archive.py            # report + write <archive>.dedup.csv
  python3 misc/dedup_archive.py --apply    # also swap it in (original kept as .bak-YYYYMMDD)
"""

import argparse
import csv
import os
import subprocess
import sys
from collections import Counter, defaultdict
from datetime import datetime

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, REPO)
import particle_plus as pp                     # only for the resolved ARCHIVE_CSV path

READOUT_COLS = {'record_number', 'sync_time', 'location'}


def is_identity_col(name):
    """True for columns that identify a sample (see module docstring)."""
    derived = name.endswith('_diff_mass_ugm3') or name.endswith('_pm_ugm3')
    return name not in READOUT_COLS and not derived
EXPECTED_GAP_S = 120                            # sample 60 s + hold 60 s
GAP_REPORT_S = 150                              # gaps longer than this get listed


def parse_ts(date, time):
    try:
        return datetime.strptime(f'{date} {time}', '%Y-%m-%d %H:%M:%S')
    except ValueError:
        return None


def dedup(src, dst, rejects_path):
    with open(src, newline='') as f:
        reader = csv.reader(f)
        header = next(reader)
        n_cols = len(header)
        # indices of the identity columns (list comprehension over the header)
        key_idx = [i for i, name in enumerate(header) if is_identity_col(name)]
        i_date, i_time = header.index('date'), header.index('time')

        seen = set()
        kept = []                               # first copy of each sample, in file order
        bad = []                                # (line_no, n_fields) of malformed rows
        n_in = 0
        for line_no, row in enumerate(reader, start=2):
            n_in += 1
            if len(row) != n_cols:
                bad.append((line_no, len(row)))
                continue
            key = tuple(row[i] for i in key_idx)   # generator → tuple: hashable set key
            if key not in seen:
                seen.add(key)
                kept.append(row)

    # Unparseable timestamps can't be placed in time → set aside, not deleted.
    rejects = [r for r in kept if parse_ts(r[i_date], r[i_time]) is None]
    kept = [r for r in kept if parse_ts(r[i_date], r[i_time]) is not None]

    # Sort by sample time; Python's sort is stable, so rows with equal
    # timestamps keep their original (first-read) order.
    kept.sort(key=lambda r: parse_ts(r[i_date], r[i_time]))

    for path, rows in ((dst, kept), (rejects_path, rejects)):
        with open(path, 'w', newline='') as f:
            w = csv.writer(f)
            w.writerow(header)
            w.writerows(rows)

    # ── report ────────────────────────────────────────────────────────────────
    n_dup = n_in - len(bad) - len(kept) - len(rejects)
    print(f'source          : {src}')
    print(f'rows in         : {n_in:,}')
    print(f'malformed rows  : {len(bad):,}' + (f'  first: {bad[:5]}' if bad else ''))
    print(f'unique samples  : {len(kept):,}')
    print(f'duplicates      : {n_dup:,}')
    print(f'bad timestamps  : {len(rejects):,}  → {rejects_path}')
    print(f'written         : {dst}  ({os.path.getsize(dst)/1e6:.1f} MB)')

    # (date, time) keys that hold more than one DIFFERENT sample — inspect these
    by_dt = defaultdict(int)
    for r in kept:
        by_dt[(r[i_date], r[i_time])] += 1
    multi = sorted(k for k, n in by_dt.items() if n > 1)
    print(f'\n(date,time) with >1 distinct sample: {len(multi)}')
    for d, t in multi[:20]:
        print(f'   {d} {t}')

    # gaps between consecutive samples — the archive should tick every ~120 s
    stamps = [parse_ts(r[i_date], r[i_time]) for r in kept]
    gaps = [((b - a).total_seconds(), a, b) for a, b in zip(stamps, stamps[1:])]
    hist = Counter('≤150 s' if g <= GAP_REPORT_S else
                   '150 s–10 min' if g <= 600 else
                   '10 min–1 h' if g <= 3600 else '> 1 h'
                   for g, _, _ in gaps)
    print(f'\ngaps between samples: ' + ', '.join(f'{k}: {v:,}' for k, v in hist.items()))
    big = sorted((g for g in gaps if g[0] > 600), reverse=True)[:15]
    if big:
        print('largest gaps (> 10 min):')
        for g, a, b in big:
            print(f'   {g/3600:7.2f} h   {a} → {b}')
    if stamps:
        print(f'\nspan: {stamps[0]} → {stamps[-1]}')
    locs = Counter(r[header.index('location')] for r in kept)
    print('locations (first copy):', dict(locs))
    return len(bad)


def daemon_running():
    r = subprocess.run(['pgrep', '-f', 'particle_plus.py'], capture_output=True, text=True)
    return any(p != str(os.getpid()) for p in r.stdout.split())


def main():
    ap = argparse.ArgumentParser(description=__doc__.split('\n')[1])
    ap.add_argument('--apply', action='store_true',
                    help='replace the archive with the de-duplicated file '
                         '(original renamed to .bak-YYYYMMDD)')
    args = ap.parse_args()

    src = pp.ARCHIVE_CSV
    dst = src.replace('.csv', '.dedup.csv')
    n_bad = dedup(src, dst, src.replace('.csv', '.rejects.csv'))

    if not args.apply:
        print('\nReport only. Re-run with --apply to swap the file in.')
        return
    if daemon_running():
        sys.exit('\nparticle_plus.py is running — stop it first (rows appended '
                 'during the swap would be lost). Nothing swapped.')
    if n_bad:
        sys.exit(f'\n{n_bad} malformed rows — inspect before swapping. Nothing swapped.')
    bak = f"{src}.bak-{datetime.now():%Y%m%d}"
    if os.path.exists(bak):
        sys.exit(f'\n{bak} already exists — not overwriting a backup. Nothing swapped.')
    os.rename(src, bak)                         # same filesystem → atomic, no copy
    os.rename(dst, src)
    print(f'\nSwapped. Original kept at {bak}')
    print('Next start of particle_plus.py --all rebuilds live.csv from it.')


if __name__ == '__main__':
    main()
