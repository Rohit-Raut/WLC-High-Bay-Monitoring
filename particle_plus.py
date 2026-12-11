#!/usr/bin/env python3
"""
Particle Plus 7000 Series — noether logger + GitHub Pages dashboard
Usage:
    python3 particle_plus.py --sample     run scheduled sampling 24/7
    python3 particle_plus.py --sync       one-shot sync all records to CSV
    python3 particle_plus.py --live       stream live current data to CSV
    python3 particle_plus.py --dashboard  push CSV to GitHub and update plot
    python3 particle_plus.py --all        run everything (recommended for tmux)
"""

import argparse
import struct
import csv
import time
import os
import signal
import socket
import subprocess
from datetime import datetime, timedelta

from pymodbus.client import ModbusTcpClient

# ─── CONFIG ───────────────────────────────────────────────────────────────────
# Optional: load from config.yaml / config.local.yaml (Feature 3)
# Falls back to hardcoded values if config loading fails (backwards compatible)

try:
    from features.config_loader import load_config
    _CONFIG = load_config(os.path.dirname(os.path.abspath(__file__)))
    _USE_CONFIG = True
except Exception as _e:
    print(f"[WARN] Config loader not available ({_e}), using hardcoded defaults")
    _CONFIG = None
    _USE_CONFIG = False

# Helper to get config value with fallback to hardcoded default
def _cfg(section, key, default):
    if _USE_CONFIG and _CONFIG:
        try:
            return _CONFIG.get(section, {}).get(key, default)
        except Exception:
            return default
    return default

COUNTER_IP   = _cfg('counter', 'ip', '10.66.66.68')
PORT         = _cfg('counter', 'port', 502)

BASE_DIR         = os.path.dirname(os.path.abspath(__file__))
DATA_DIR         = f'{BASE_DIR}/data'

# The permanent archive (and its sync-state file) lives in the cluster
# project space when available, so it survives fresh `git clone`s — a new
# checkout can just run the server against the existing data. Falls back to
# the repo-local data/ dir where that path doesn't exist (e.g. Mac dev).
PROJECT_DATA_DIR = _cfg('paths', 'project_data_dir', '/project/dune/slow_control/particle_plus')
try:
    if os.path.isdir(os.path.dirname(PROJECT_DATA_DIR)):
        os.makedirs(PROJECT_DATA_DIR, exist_ok=True)
except OSError:
    pass
ARCHIVE_DIR      = PROJECT_DATA_DIR if os.path.isdir(PROJECT_DATA_DIR) else DATA_DIR

ARCHIVE_CSV      = f'{ARCHIVE_DIR}/measurement_archive.csv'   # all data, never in git
LIVE_CSV         = f'{DATA_DIR}/live.csv'                     # 30-day particle window, GitHub
ENV_SNAPSHOT_CSV = f'{DATA_DIR}/env_live.csv'                 # 10s env snapshots, GitHub
COUNTER_STATE    = f'{ARCHIVE_DIR}/counter_state.json'        # tracks last synced record
SESSION_FILE     = f'{DATA_DIR}/session_baseline.txt'
LOG_FILE         = f'{BASE_DIR}/sync_log.txt'
PID_FILE         = f'{BASE_DIR}/particle_plus.pid'

# sampling schedule
SAMPLE_TIME_S       = _cfg('sampling', 'sample_time_s', 60)
HOLD_TIME_S         = _cfg('sampling', 'hold_time_s', 0)
DELAY_TIME_S        = _cfg('sampling', 'delay_time_s', 5)
CYCLES              = _cfg('sampling', 'cycles', 0)

# Where the counter physically is. The instrument's own location register only
# ever reports a useless "Location 1", so this label is stamped onto every
# record instead — the archive then says which tent each measurement came from,
# and the dashboard reads it back out of the csv (never from this global).
# Set per run:  python3 particle_plus.py --all --location "Clean tent 1"
LOCATION_DEFAULT    = 'Assembly Clean Tent'
LOCATION            = LOCATION_DEFAULT

# sync/erase
ERASE_AFTER_SYNC    = _cfg('sync', 'erase_after_sync', False)
MIN_RECORDS_TO_SYNC = _cfg('sync', 'min_records_to_sync', 1)
TRIM_CAP            = _cfg('sync', 'trim_cap', 20000)

# github — repo root = BASE_DIR so index.html lands at root (GitHub Pages)
# IMPORTANT: GITHUB_ENABLED defaults to FALSE for safety (monitoring only)
# Set to true in config.local.yaml ONLY if you want auto-push to GitHub Pages
GITHUB_ENABLED      = _cfg('github', 'enabled', False)
GITHUB_REPO_DIR     = _cfg('github', 'repo_dir', None) or BASE_DIR
GITHUB_BRANCH       = _cfg('github', 'branch', 'main')
GITHUB_REMOTE       = _cfg('github', 'remote', 'origin')
GITHUB_PUSH_INTERVAL_S = _cfg('github', 'push_interval_s', 300)

# Counter admin password — must be written to register 1000 BEFORE any Protected
# Write (PW) register can be written.  Registers 1016 (Date) and 1027 (Time) are
# R+PW, so without this the clock writes silently fail and date/time stay empty.
# Default is empty string (no password set).  Change if a password was configured.
COUNTER_PASSWORD    = _cfg('counter', 'password', '')

# ──────────────────────────────────────────────────────────────────────────────

# ─── CONNECTION STATE ─────────────────────────────────────────────────────────
_counter_online = True
_last_seen      = None   # datetime of last successful data pull

import threading
import queue
_modbus_lock = threading.Lock()   # only one thread talks to the counter at a time

# Background processing queue for heavy work (CSV rebuild, GitHub push)
# This allows us to do expensive operations during the 60s counting phase
# instead of blocking between samples
_background_queue = queue.Queue()
_background_thread = None
# ──────────────────────────────────────────────────────────────────────────────


# ─── LOGGING ──────────────────────────────────────────────────────────────────

def log(msg, level='INFO'):
    timestamp = datetime.now().strftime('%Y-%m-%d %H:%M:%S')
    line = f"[{timestamp}] [{level}] {msg}"
    print(line)
    with open(LOG_FILE, 'a') as f:
        f.write(line + '\n')


# ─── DECODERS ─────────────────────────────────────────────────────────────────
# Register map: Little-Endian across registers (word swapped)
# registers[0] = LOW word, registers[1] = HIGH word

def decode_u32(registers):
    return (registers[1] << 16) | registers[0]

def decode_i32(registers):
    raw = (registers[1] << 16) | registers[0]
    return raw - 0x100000000 if raw >= 0x80000000 else raw

def decode_float(registers):
    raw = struct.pack('>HH', registers[1], registers[0])
    return struct.unpack('>f', raw)[0]

def encode_u32(value):
    return [value & 0xFFFF, (value >> 16) & 0xFFFF]

def encode_i32(value):
    if value < 0:
        value = value & 0xFFFFFFFF
    return encode_u32(value)

def decode_string(registers):
    # Device stores one ASCII character per register in the LOW byte (high byte is always 0x00)
    result = ''
    for reg in registers:
        low = reg & 0xFF
        if low == 0:
            break
        result += chr(low)
    return result.strip()

def encode_string(text, num_regs):
    """Encode a string into Modbus registers (one char per register in the low byte, zero-terminated)."""
    regs = []
    for i in range(num_regs):
        low = ord(text[i]) if i < len(text) else 0
        regs.append(low)
    return regs


# ─── COUNTER CONTROL ──────────────────────────────────────────────────────────

def get_state(client):
    r = client.read_holding_registers(address=5000, count=1)
    if r.isError():
        return None
    return {0:'Stopped', 1:'Delay', 2:'Counting', 3:'Hold'}.get(
        r.registers[0], f'Unknown({r.registers[0]})')

def set_params(client):
    sync_counter_clock(client)
    log(f"Writing sampling params: "
        f"delay={DELAY_TIME_S}s sample={SAMPLE_TIME_S}s "
        f"hold={HOLD_TIME_S}s cycles={CYCLES}")
    client.write_registers(address=5003, values=encode_u32(DELAY_TIME_S))
    client.write_registers(address=5005, values=encode_u32(SAMPLE_TIME_S))
    client.write_registers(address=5007, values=encode_u32(HOLD_TIME_S))
    client.write_registers(address=5002, values=[CYCLES])
    time.sleep(0.5)

    # verify readback
    rd = client.read_holding_registers(address=5003, count=2)
    rs = client.read_holding_registers(address=5005, count=2)
    rh = client.read_holding_registers(address=5007, count=2)
    rc = client.read_holding_registers(address=5002, count=1)
    log(f"Verified: delay={decode_u32(rd.registers)}s "
        f"sample={decode_u32(rs.registers)}s "
        f"hold={decode_u32(rh.registers)}s "
        f"cycles={rc.registers[0]}")

def sync_counter_clock(client):
    """Sync the counter's RTC to Pi system time.

    Registers 1016 (Date) and 1027 (Time) are Protected Write (R+PW):
    admin password must be written to reg 1000 first.
    Device Status reg 5001 bit 0x0004 = 'Time of day clock not running'.
    """
    # ── 1. Read Device Status 5001 (log full value for diagnostics) ────────────
    rs = client.read_holding_registers(address=5001, count=1)
    if rs.isError():
        log("sync_counter_clock: cannot read Device Status (reg 5001)", 'WARN')
    else:
        dev_status = rs.registers[0]
        log(f"sync_counter_clock: Device Status 5001 = 0x{dev_status:04X}  "
            f"(clock_not_running={bool(dev_status & 0x0004)}, "
            f"flow_err={bool(dev_status & 0x0001)}, "
            f"laser_err={bool(dev_status & 0x0002)})")
        if dev_status & 0x0004:
            log("Counter RTC hardware not running — cannot set clock via Modbus", 'WARN')
            return

    # ── 2. Read current state of 1016/1027 BEFORE write ───────────────────────
    pre_d = client.read_holding_registers(address=1016, count=11)
    pre_t = client.read_holding_registers(address=1027, count=9)
    pre_date = decode_string(pre_d.registers) if not pre_d.isError() else '?'
    pre_time = decode_string(pre_t.registers) if not pre_t.isError() else '?'
    log(f"sync_counter_clock: clock BEFORE write = '{pre_date}' '{pre_time}'  "
        f"raw_regs_1016={pre_d.registers[:3] if not pre_d.isError() else '?'}")

    now      = datetime.now()
    date_str = now.strftime('%Y-%m-%d')
    time_str = now.strftime('%H:%M:%S')

    try:
        # ── 3. Authenticate: write admin password to register 1000 ─────────────
        pw_regs = encode_string(COUNTER_PASSWORD, 16)
        log(f"sync_counter_clock: writing password to reg 1000  "
            f"(COUNTER_PASSWORD={repr(COUNTER_PASSWORD)}, "
            f"first_reg=0x{pw_regs[0]:04X})")
        client.write_registers(address=1000, values=pw_regs)
        time.sleep(0.2)

        # ── 4. Write date (reg 1016) and time (reg 1027) ───────────────────────
        log(f"sync_counter_clock: writing date '{date_str}' → reg 1016, "
            f"time '{time_str}' → reg 1027")
        client.write_registers(address=1016, values=encode_string(date_str, 11))
        time.sleep(0.2)
        client.write_registers(address=1027, values=encode_string(time_str, 9))
        time.sleep(0.3)

        # ── 5. Read back and compare (with tolerance for timing) ───────────────
        rd = client.read_holding_registers(address=1016, count=11)
        rt = client.read_holding_registers(address=1027, count=9)
        rb_date = decode_string(rd.registers) if not rd.isError() else '?'
        rb_time = decode_string(rt.registers) if not rt.isError() else '?'
        log(f"sync_counter_clock: clock AFTER write = '{rb_date}' '{rb_time}'")

        # Check if sync succeeded (allow ±10 second tolerance for delays)
        sync_ok = False
        if rb_date == date_str:
            # Date matches, check if time is within ±10 seconds
            try:
                sent_dt = datetime.strptime(f"{date_str} {time_str}", '%Y-%m-%d %H:%M:%S')
                read_dt = datetime.strptime(f"{rb_date} {rb_time}", '%Y-%m-%d %H:%M:%S')
                diff = abs((read_dt - sent_dt).total_seconds())

                if diff <= 10:
                    sync_ok = True
                    log(f"Counter clock synced OK: {rb_date} {rb_time} "
                        f"(within {diff:.0f}s of target)")
                else:
                    log(f"Counter clock sync FAILED — time diff {diff:.0f}s exceeds 10s tolerance", 'WARN')
            except ValueError:
                # If we can't parse timestamps, fall back to exact match
                if rb_time == time_str:
                    sync_ok = True
                    log(f"Counter clock synced OK: {date_str} {time_str}")

        if not sync_ok:
            log(f"Counter clock sync FAILED — "
                f"sent '{date_str}' '{time_str}' | "
                f"readback '{rb_date}' '{rb_time}' | "
                f"pre-write was '{pre_date}' '{pre_time}'. "
                f"If readback == pre-write the write was rejected — "
                f"check COUNTER_PASSWORD (currently {repr(COUNTER_PASSWORD)}). "
                f"Find the admin password in the device's Settings menu "
                f"(Communications → Admin Password) and set COUNTER_PASSWORD.", 'WARN')
    except Exception as e:
        log(f"sync_counter_clock: exception: {e}", 'WARN')

def start_sampling(client):
    client.write_registers(address=5000, values=[1])
    time.sleep(1)
    state = get_state(client)
    log(f"Start command sent → state: {state}")
    return state in ('Delay', 'Counting')

def stop_sampling(client):
    client.write_registers(address=5000, values=[0])
    time.sleep(1)
    state = get_state(client)
    log(f"Stop command sent → state: {state}")
    return state == 'Stopped'

def wait_for_complete(client):
    timeout = DELAY_TIME_S + SAMPLE_TIME_S + 30
    deadline = time.time() + timeout
    log(f"Waiting for sample completion (timeout={timeout}s)...")
    while time.time() < deadline:
        state = get_state(client)
        log(f"  State: {state}")
        if state in ('Hold', 'Stopped'):
            log("Sample complete")
            return True
        if state is None:
            log("Lost connection", 'ERROR')
            return False
        time.sleep(5)
    log("Timed out waiting for sample", 'WARN')
    return False


# ─── RECORD READING ───────────────────────────────────────────────────────────

def get_record_count(client):
    """Number of records on the counter, or None if the read failed.
    (None, not 0: a failed read must never look like an empty counter.)"""
    r = client.read_holding_registers(address=8000, count=2)
    if r.isError():
        return None
    return decode_u32(r.registers)

def latch_record(client, record_number):
    client.write_registers(address=8002, values=encode_i32(record_number))
    time.sleep(0.3)

def read_latched_record(client):
    data = {}

    r = client.read_holding_registers(address=9000, count=2)
    if r.isError():
        return None
    rec_num = decode_i32(r.registers)
    if rec_num == -1:
        return None
    data['record_number'] = rec_num

    r = client.read_holding_registers(address=9002, count=11)
    data['date'] = decode_string(r.registers) if not r.isError() else ''

    r = client.read_holding_registers(address=9013, count=9)
    data['time'] = decode_string(r.registers) if not r.isError() else ''

    # The counter's own location register is never configured in the field (all
    # 45,130 archived records read "Location 1"), so LOCATION — set by
    # --location, default LOCATION_DEFAULT — is what actually gets stored.
    r = client.read_holding_registers(address=9022, count=21)
    data['location'] = LOCATION or (decode_string(r.registers)
                                    if not r.isError() else '')

    r = client.read_holding_registers(address=9074, count=2)
    data['sample_duration_s'] = (round(decode_float(r.registers), 2)
                                  if not r.isError() else None)

    r = client.read_holding_registers(address=9076, count=2)
    data['flow_CFM'] = (round(decode_float(r.registers), 4)
                        if not r.isError() else None)

    r = client.read_holding_registers(address=9078, count=1)
    if not r.isError():
        bits = r.registers[0]
        data['laser_ok']        = bool(bits & 0x0001)
        data['flow_ok']         = bool(bits & 0x0002)
        data['temp_ok']         = bool(bits & 0x0004)
        data['rh_ok']           = bool(bits & 0x0008)
        data['timestamp_valid'] = not bool(bits & 0x0080)  # 0x0080 = "Timestamp is invalid"

    r = client.read_holding_registers(address=9079, count=1)
    if not r.isError():
        raw = r.registers[0]
        data['temp_C'] = None if raw >= 998 else round(raw * 0.1, 1)
    else:
        data['temp_C'] = None

    r = client.read_holding_registers(address=9080, count=1)
    if not r.isError():
        raw = r.registers[0]
        data['RH_pct'] = None if raw <= 1 else raw
    else:
        data['RH_pct'] = None

    # 6 channels
    for i in range(6):
        offset = i * 2
        ch     = f'ch{i+1}'

        r = client.read_holding_registers(address=10100 + offset, count=2)
        data[f'{ch}_size_um'] = (round(decode_float(r.registers), 3)
                                  if not r.isError() else None)

        r = client.read_holding_registers(address=10300 + offset, count=2)
        data[f'{ch}_diff_counts'] = (round(decode_float(r.registers), 1)
                                      if not r.isError() else None)

        r = client.read_holding_registers(address=10500 + offset, count=2)
        data[f'{ch}_diff_ft3'] = (round(decode_float(r.registers), 3)
                                   if not r.isError() else None)

        r = client.read_holding_registers(address=10700 + offset, count=2)
        data[f'{ch}_diff_m3'] = (round(decode_float(r.registers), 3)
                                  if not r.isError() else None)

        r = client.read_holding_registers(address=10900 + offset, count=2)
        data[f'{ch}_diff_mass_ugm3'] = (round(decode_float(r.registers), 6)
                                         if not r.isError() else None)

        r = client.read_holding_registers(address=11500 + offset, count=2)
        data[f'{ch}_sum_m3'] = (round(decode_float(r.registers), 3)
                                 if not r.isError() else None)

        r = client.read_holding_registers(address=11700 + offset, count=2)
        data[f'{ch}_pm_ugm3'] = (round(decode_float(r.registers), 6)
                                  if not r.isError() else None)

    return data

def read_record_timestamp(client, index):
    """
    Latch record `index` and read ONLY its date/time (3 register reads instead of
    ~45), returning a datetime or None. Used to probe the counter cheaply.
    """
    latch_record(client, index)
    r = client.read_holding_registers(address=9000, count=2)
    # reg 9000 echoes the latched record number; if it isn't `index` the latch
    # hasn't taken effect yet and we'd be reading the PREVIOUS record's time.
    if r.isError() or decode_i32(r.registers) != index:
        return None
    rd = client.read_holding_registers(address=9002, count=11)
    rt = client.read_holding_registers(address=9013, count=9)
    if rd.isError() or rt.isError():
        return None
    try:
        return datetime.strptime(f"{decode_string(rd.registers).strip()} "
                                 f"{decode_string(rt.registers).strip()}",
                                 '%Y-%m-%d %H:%M:%S')
    except ValueError:
        return None


def find_first_new_record(client, total, last_ts, hint=None):
    """
    Return (index, via_fast_path): the counter index of the first record NEWER
    than `last_ts` (total + 1 if there is none), or (None, False) if the
    counter can't be read. via_fast_path=True means continuity was proven
    directly (record `hint` IS the archive's newest sample).

    Why not just "last_synced + 1"? Record numbers are positions, not IDs. Once
    the counter holds 45,000 records it becomes a rotating buffer: every ~29
    samples it drops its oldest 29 and every record's index shifts down. The
    timestamp is the only stable identity, so we search by time:

      1. fast path — if record `hint` (the index we stopped at last time) still
         carries `last_ts`, nothing rotated: answer is hint + 1   (1 read)
      2. otherwise binary search: the counter stores records oldest → newest,
         so "timestamp > last_ts" is False…False True…True along the index;
         find the first True                                      (~16 reads)

    This also covers a genuine erase (record 1 is already newer → returns 1).
    """
    if total <= 0:
        return total + 1, False
    if hint is not None and 1 <= hint <= total:
        ts = read_record_timestamp(client, hint)
        if ts is not None and ts == last_ts:
            return hint + 1, True

    lo, hi = 1, total + 1          # invariant: answer is in [lo, hi]
    while lo < hi:
        mid = (lo + hi) // 2
        ts = read_record_timestamp(client, mid)
        if ts is None:
            log(f"find_first_new_record: cannot read timestamp of record {mid}", 'ERROR')
            return None, False
        if ts > last_ts:
            hi = mid               # mid is new → answer is mid or earlier
        else:
            lo = mid + 1           # mid is old → answer is after mid
    return lo, False


def read_live_snapshot(client):
    """Latch current live data (record 0) and return it"""
    latch_record(client, 0)
    data = read_latched_record(client)
    if data:
        # Host-clock stamp. Stored under 'sync_time' because that is the last
        # column of env_live.csv's header (legacy name); save_to_csv writes by
        # the file's header, so a 'snapshot_time' key was silently dropped
        # (empty timestamps from 2026-12-10, DEBUG_LOG Check #2 B1).
        data['sync_time'] = datetime.now().isoformat()
    return data


# ─── CSV ──────────────────────────────────────────────────────────────────────

_csv_drop_warned = set()   # (filepath, frozenset(keys)) already warned about


def save_to_csv(records, filepath):
    if not records:
        log("No records to save")
        return False
    file_exists = os.path.exists(filepath) and os.path.getsize(filepath) > 0
    if file_exists:
        # Use the FILE's header as the column order, so a record with a missing
        # field (e.g. a failed status-register read) can never shift columns;
        # missing fields are written empty (restval='').
        with open(filepath, newline='') as f:
            fieldnames = next(csv.reader(f))
        # Keys the header has no column for are dropped (extrasaction='ignore').
        # Warn once per (file, keys) so a schema mismatch can't hide silently.
        dropped = frozenset(k for r in records for k in r) - set(fieldnames)
        if dropped and (filepath, dropped) not in _csv_drop_warned:
            _csv_drop_warned.add((filepath, dropped))
            log(f"save_to_csv: {os.path.basename(filepath)} has no column for "
                f"{sorted(dropped)} — those fields are NOT saved", 'WARN')
    else:
        fieldnames = list(records[0].keys())
    with open(filepath, 'a', newline='') as f:
        writer = csv.DictWriter(f, fieldnames=fieldnames, restval='',
                                extrasaction='ignore')
        if not file_exists:
            writer.writeheader()
        writer.writerows(records)
    log(f"Saved {len(records)} records → {filepath}")
    return True

def erase_counter(client):
    log("Erasing counter memory...")
    client.write_registers(address=8004, values=[0x9559])
    time.sleep(3)
    remaining = get_record_count(client)
    # The count register LAGS the erase by more than a few seconds: every
    # logged erase read back its pre-erase count (e.g. 2026-09-01: "41890
    # remaining", yet an hour later the counter held 37 records starting with
    # the very next sample). So this number can't confirm or refute the erase.
    # The next sync confirms it — the timestamp search finds new data at
    # record 1. DO NOT re-issue an erase by hand because of this line.
    log(f"Erase command sent. Count read back: {remaining} "
        f"(this register lags; the next sync confirms the erase)")
    from features.data_manager import reset_sync_state
    reset_sync_state(COUNTER_STATE)   # only the fast-path hint; harmless if wrong
    return True


# ─── GITHUB PAGES DASHBOARD ───────────────────────────────────────────────────

def generate_dashboard_html(csv_path, output_path, days=30, env_days=8,
                            local=False):
    """
    Read CSV data and generate a self-contained static HTML dashboard.

    Defaults produce the public GitHub Pages dashboard (last 30 days).
    The local-only full-history variant (local_serve.py, noether) passes:
      days=None      — no particle-data cutoff (full archive)
      env_days=None  — no env-snapshot cutoff
      local=True     — extended time-range options (14/30/90 days, All),
                       a LOCAL badge in the header, "Generated" label, and
                       IS_LOCAL=true embedded for the chart JS (enables
                       binning beyond the 24 h window).
    """
    import json

    # ── load chart interaction JS from features/dashboard/ ────────────────────
    # Chart rendering logic lives in a separate file so it can be edited without
    # touching this function. LOCAL uses chart_interactions_local.js with extended features.
    _chart_js_filename = 'chart_interactions_local.js' if local else 'chart_interactions.js'
    _chart_js_path = os.path.join(BASE_DIR, 'features', 'dashboard', _chart_js_filename)
    try:
        with open(_chart_js_path) as _jf:
            _chart_js = _jf.read()
    except OSError as _e:
        log(f"WARNING: could not read {_chart_js_path}: {_e} — dashboard JS may be incomplete", 'WARN')
        _chart_js = f'// {_chart_js_filename} not found'

    # ── read CSV ──────────────────────────────────────────────────────────────
    rows = []
    if os.path.exists(csv_path):
        with open(csv_path, 'r') as f:
            reader = csv.DictReader(f)
            rows = list(reader)

    # filter to the last `days` days (None = keep everything) — live.csv is
    # already trimmed; this catches edge cases
    cutoff = (datetime.now() - timedelta(days=days)) if days is not None else None
    recent = []
    for row in rows:
        dt = None
        d = row.get('date', '').strip()
        t = row.get('time', '').strip()
        if d and t:
            try:
                dt = datetime.strptime(f"{d} {t}", '%Y-%m-%d %H:%M:%S')
            except Exception:
                pass
        if dt is None:
            for ts_key in ('sync_time', 'snapshot_time'):
                ts_val = row.get(ts_key, '').strip()
                if ts_val:
                    try:
                        dt = datetime.fromisoformat(ts_val)
                        break
                    except Exception:
                        pass
        # include if timestamp is recent, or if no timestamp at all (unknown age)
        if cutoff is None or dt is None or dt >= cutoff:
            recent.append(row)

    log(f"Dashboard: {len(recent)} records "
        + (f"in last {days} days (cutoff: {cutoff.strftime('%Y-%m-%d %H:%M:%S')})"
           if cutoff is not None else "(full history, no cutoff)"))

    # ── helpers ───────────────────────────────────────────────────────────────
    def sf(val):
        try:
            return float(val) if val not in (None, '', 'None') else None
        except Exception:
            return None

    def latest_val(key):
        for r in reversed(recent):
            v = sf(r.get(key))
            if v is not None:
                return v
        return None

    def latest_bool(key):
        for r in reversed(recent):
            v = r.get(key)
            if v not in (None, '', 'None'):
                return str(v).lower() in ('true', '1', 'yes')
        return None

    def c_to_f(c):
        return round(c * 9/5 + 32, 1) if c is not None else None

    # ── extract data ──────────────────────────────────────────────────────────
    def get_real_ts(r):
        """Return formatted timestamp string if a real one exists, else None."""
        d = r.get('date', '').strip()
        t = r.get('time', '').strip()
        # Trust date/time from counter if they're non-empty strings.
        # The counter's timestamp_valid flag (bit 0x0080) can be incorrectly set
        # even when valid timestamps ARE present — observed on 2026-06-17 when
        # the RTC was running fine but all records had timestamp_valid=False.
        # So we trust the actual date/time strings over the flag.
        if d and t:
            return f"{d} {t}"
        for key in ('sync_time', 'snapshot_time'):
            ts_val = r.get(key, '').strip()
            if ts_val:
                try:
                    return datetime.fromisoformat(ts_val).strftime('%Y-%m-%d %H:%M:%S')
                except Exception:
                    pass
        return None  # no fake fallback — records without real timestamps are excluded from charts

    # ── batch-aware timestamp assignment ─────────────────────────────────────
    # The counter never populates its internal date/time fields; the only
    # timestamp available is sync_time (when the Pi read the record via Modbus).
    #
    # Two modes of syncing:
    #   • Bulk sync  — many records read back-to-back; consecutive sync_times
    #                  are only ~0.35 s apart.  sync_time is meaningless as a
    #                  measurement timestamp; we estimate backward instead.
    #   • Individual — one new record synced right after a sample completes;
    #                  sync_time ≈ actual measurement time (accurate).
    #
    # Detection: if two consecutive records have sync_times within
    # _BULK_THRESHOLD_S of each other, they belong to the same bulk batch.
    # Otherwise each record is an individual sync.
    #
    # For bulk batches: anchor = last record's sync_time, then space all
    # records backward at HOLD_TIME_S intervals (one step per record).
    # For individual records: use sync_time directly.

    _BULK_THRESHOLD_S = 60   # <60 s gap between consecutive sync_times → bulk

    # collect records sorted by record_number
    _all_ts = []
    for r in recent:
        ts = get_real_ts(r)
        try:
            rec_num = int(float(r.get('record_number', 0) or 0))
        except (ValueError, TypeError):
            rec_num = 0
        # parse datetime for gap detection
        _dt = None
        if ts:
            try:
                _dt = datetime.fromisoformat(ts.replace(' ', 'T').split('+')[0])
            except Exception:
                pass
        _all_ts.append((rec_num, r, ts, _dt))
    # Sort by real timestamp, NOT record_number: the counter restarts its record
    # numbers at 1 after an erase, so a record_number sort would interleave the
    # post-erase data with the old session and place new points at the wrong time
    # ("starts from 0"). sync_time/date is wall-clock monotonic across erases;
    # record_number is kept only as a tie-breaker. Records with no parseable
    # timestamp sort last (they're positioned by their assigned anchor later).
    _all_ts.sort(key=lambda x: (x[3] is None, x[3] or datetime.min, x[0]))

    # split into batches
    _batches = []
    _cur = []
    for item in _all_ts:
        if not _cur:
            _cur.append(item)
        else:
            _prev_dt = next((x[3] for x in reversed(_cur) if x[3] is not None), None)
            _this_dt = item[3]
            if (_prev_dt is not None and _this_dt is not None and
                    (_this_dt - _prev_dt).total_seconds() <= _BULK_THRESHOLD_S):
                _cur.append(item)          # same bulk batch
            else:
                _batches.append(_cur)
                _cur = [item]              # start new batch
    if _cur:
        _batches.append(_cur)

    # assign timestamps batch by batch
    chart_records = []
    timestamps    = []
    for _batch in _batches:
        _n = len(_batch)
        _anchor = next((x[3] for x in reversed(_batch) if x[3] is not None), None) \
                  or datetime.now()
        if _n <= 2:
            # individual sync(s) — sync_time ≈ measurement time
            for _rn, _r, _ts, _dt in _batch:
                timestamps.append(_anchor.strftime('%Y-%m-%d %H:%M:%S')
                                   if _dt is None else _dt.strftime('%Y-%m-%d %H:%M:%S'))
                chart_records.append(_r)
        else:
            # bulk batch — estimate backward from last record's sync_time
            _est_ts = [
                (_anchor - timedelta(seconds=HOLD_TIME_S * (_n - 1 - _i)))
                .strftime('%Y-%m-%d %H:%M:%S')
                for _i in range(_n)
            ]
            timestamps.extend(_est_ts)
            chart_records.extend([x[1] for x in _batch])

    # Step-hold: use real timestamps directly — with line.shape='hv' in Plotly,
    # each measured value is held horizontally until the next measurement arrives.
    # No gap sentinels: a long offline period shows as a flat held line, which
    # correctly represents "last known value" rather than a misleading blank.
    # Sort chronologically so the JS time-range filter (sliceIdx) works correctly.
    if timestamps:
        _paired = sorted(zip(timestamps, chart_records), key=lambda x: x[0])
        _plot_timestamps = [x[0] for x in _paired]
        _plot_records    = [x[1] for x in _paired]
    else:
        _plot_timestamps = timestamps
        _plot_records    = chart_records

    # Wong colorblind-safe palette — identical in dark and light themes.
    # (6 of the 7 Wong colors; yellow #F0E442 omitted: poor contrast on white.)
    ch_colors = ['#0072B2', '#E69F00', '#009E73', '#D55E00', '#56B4E9', '#CC79A7']
    pm_colors = ['#0072B2', '#E69F00', '#009E73', '#D55E00', '#56B4E9', '#CC79A7']

    ref = recent[0] if recent else {}
    ch_sizes = {}
    for i in range(1, 7):
        sz = sf(ref.get(f'ch{i}_size_um'))
        ch_sizes[i] = f'{sz:.1f}' if sz is not None else str(i)

    # Replace zeros with None for log-scale plots (log(0) is undefined)
    ch_counts = {i: [sf(r.get(f'ch{i}_diff_m3')) if r is not None else None
                     for r in _plot_records] for i in range(1, 7)}
    ch_counts = {i: [v if v and v > 0 else None for v in vals]
                 for i, vals in ch_counts.items()}

    ch_pm     = {i: [sf(r.get(f'ch{i}_pm_ugm3')) if r is not None else None
                     for r in _plot_records] for i in range(1, 7)}
    ch_pm     = {i: [v if v and v > 0 else None for v in vals]
                 for i, vals in ch_pm.items()}
    flow_vals = [sf(r.get('flow_CFM')) if r is not None else None for r in _plot_records]

    # ── location run-length spans ────────────────────────────────────────────
    # [[start_index, name], ...] against _plot_timestamps. The label only
    # changes when the daemon is restarted somewhere new, so this stays a
    # handful of entries; a flat per-record array would add ~1.1 MB of the
    # same repeated string to the page (see the Change-5 page-size work).
    # A record with a blank location continues the previous span rather than
    # breaking it — unknown means "no reason to think it moved".
    _loc_spans = []
    for _i, _r in enumerate(_plot_records):
        _loc = (_r.get('location') or '').strip() if _r is not None else ''
        if not _loc:
            continue
        if not _loc_spans or _loc_spans[-1][1] != _loc:
            _loc_spans.append([_i, _loc])
    loc_spans_js = json.dumps(_loc_spans)

    # ── env snapshot CSV: counter only stores temp/RH in the live reading (record 0),
    #    not in historical records — read ENV_SNAPSHOT_CSV for the env chart/cards ──
    live_cutoff = (datetime.now() - timedelta(days=env_days)) if env_days is not None else None
    live_ts      = []
    live_temp_f  = []
    live_rh_vals = []
    if os.path.exists(ENV_SNAPSHOT_CSV):
        with open(ENV_SNAPSHOT_CSV, 'r') as _lf:
            _raw = csv.reader(_lf)
            _hdr = next(_raw, [])
            # snapshot_time is always the last column regardless of row width.
            # temp_C / RH_pct are at fixed header positions, but an extra
            # timestamp_valid column was added mid-stream to newer rows,
            # shifting every field after rh_ok by 1.  Detect and correct.
            _tc_col = _hdr.index('temp_C') if 'temp_C' in _hdr else None
            _rh_col = _hdr.index('RH_pct') if 'RH_pct' in _hdr else None
            for _row in _raw:
                if not _row:
                    continue
                _ts = _row[-1].strip()   # snapshot_time is always last
                try:
                    if _ts:
                        _dt = datetime.fromisoformat(_ts)
                    else:
                        # host stamp missing (rows of 2026-12-10, B1) → fall
                        # back to the counter's own date+time (cols 1, 2; these
                        # sit before the timestamp_valid shift)
                        _dt = datetime.strptime(f'{_row[1].strip()} {_row[2].strip()}',
                                                '%Y-%m-%d %H:%M:%S')
                    if live_cutoff is None or _dt >= live_cutoff:
                        _shift = len(_row) - len(_hdr)   # 0 old rows, 1 new rows
                        _tc_raw = _row[_tc_col + _shift] if _tc_col is not None else None
                        _rh_raw = _row[_rh_col + _shift] if _rh_col is not None else None
                        live_ts.append(_dt.strftime('%Y-%m-%d %H:%M:%S'))
                        live_temp_f.append(c_to_f(sf(_tc_raw)))
                        live_rh_vals.append(sf(_rh_raw))
                except Exception:
                    pass

    # ── status strip ──────────────────────────────────────────────────────────
    lv_temp_c = latest_val('temp_C')
    _tf_num = c_to_f(lv_temp_c) if lv_temp_c is not None else None
    _rh_num = latest_val('RH_pct')
    # override env cards with latest live reading if available (live has real values)
    if live_temp_f:
        _ltf = next((v for v in reversed(live_temp_f) if v is not None), None)
        if _ltf is not None:
            _tf_num = _ltf
    if live_rh_vals:
        _lrh = next((v for v in reversed(live_rh_vals) if v is not None), None)
        if _lrh is not None:
            _rh_num = _lrh
    last_temp_f = f'{_tf_num:.1f}' if _tf_num is not None else '—'
    last_rh     = f'{_rh_num:.1f}' if _rh_num is not None else '—'
    lv_flow = latest_val('flow_CFM')
    last_flow = f'{lv_flow:.4f}' if lv_flow is not None else '—'
    last_ts   = timestamps[-1] if timestamps else '—'

    laser_ok = latest_bool('laser_ok')
    flow_ok  = latest_bool('flow_ok')

    # Laser/Flow health flags + last-sample time render as items of the single
    # merged info strip (the old separate status strip was folded into the
    # stats strip to save vertical space on the lab TV). Temp/RH flags were
    # dropped — their live values are status-colored cards already, and the
    # flow VALUE is a card too (only its OK/FAULT flag lives here).
    def _flag_stat(label, ok):
        cls = '' if ok is None else (' ok' if ok else ' alert')
        txt = '&mdash;' if ok is None else ('OK' if ok else 'FAULT')
        return (f'<div class="stat-item"><span class="stat-k">{label}</span>'
                f'<span class="stat-v{cls}">{txt}</span></div>')

    flag_stats_html = (
        _flag_stat('Laser status', laser_ok) +
        _flag_stat('Flow status',  flow_ok)  +
        f'<div class="stat-item"><span class="stat-k">Last sample</span>'
        f'<span class="stat-v">{last_ts}</span></div>'
    )

    # Card colors follow status (user rule: red = bad, orange = approaching bad,
    # green = good). Temp is bad outside 50–85 °F, RH outside 30–70 %; within
    # ENV_WARN_MARGIN of a limit counts as "approaching" → orange. These bands
    # MATCH features/alerts/alerts.py so the dashboard and the email agree.
    ENV_WARN_MARGIN = 5.0   # °F and % RH

    def _band_cls(v, lo, hi):
        if v is None:
            return 'status-mute'
        if v < lo or v > hi:
            return 'status-fault'
        if v < lo + ENV_WARN_MARGIN or v > hi - ENV_WARN_MARGIN:
            return 'status-warn'
        return 'status-ok'

    _temp_card_cls = _band_cls(_tf_num, 50.0, 85.0)
    _rh_card_cls   = _band_cls(_rh_num, 30.0, 70.0)

    def _status_card(lab, val, unit, cls):
        return (f'<div class="card {cls}" style="border-top:3px solid currentColor">'
                f'<div class="card-label">{lab}</div>'
                f'<span class="card-val">{val}</span>'
                f'<span class="card-unit">{unit}</span></div>')

    _flow_card_cls = ('status-mute' if flow_ok is None
                      else 'status-ok' if flow_ok else 'status-fault')
    env_cards_html = (
        _status_card('Temperature', last_temp_f, '°F',  _temp_card_cls) +
        _status_card('Humidity',    last_rh,     '%',   _rh_card_cls) +
        _status_card('Flow Rate',   last_flow,   'CFM', _flow_card_cls)
    )

    # ── pre-serialise all JS data (avoids f-string brace escaping) ────────────
    from features.dashboard.plot_builder import build_series_traces
    ts_js            = json.dumps(_plot_timestamps)
    counts_traces_js = json.dumps(build_series_traces(
        _plot_timestamps,
        [ch_counts[i] for i in range(1, 7)],
        [f'\u2265{ch_sizes[i]}\u00b5m' for i in range(1, 7)],
        [ch_colors[i-1] for i in range(1, 7)],
        include_x=False,   # x = TS, re-attached in the page's data block
    ))
    pm_traces_js = json.dumps(build_series_traces(
        _plot_timestamps,
        [ch_pm[i] for i in range(1, 7)],
        [f'PM\u2265{ch_sizes[i]}\u00b5m' for i in range(1, 7)],
        [pm_colors[i-1] for i in range(1, 7)],
        include_x=False,
    ))
    raw_latest = [
        next((sf(r.get(f'ch{i}_diff_counts')) for r in reversed(recent)
              if sf(r.get(f'ch{i}_diff_counts')) is not None), 0.0) or 0.0
        for i in range(1, 7)
    ]
    dist_traces_js = json.dumps([{
        'x': [f'\u2265{ch_sizes[i]}\u00b5m' for i in range(1, 7)],
        'y': [max(v, 0.5) for v in raw_latest],
        'type': 'bar',
        'marker': {'color': ch_colors, 'line': {'color': '#334155', 'width': 1}},
        'text': [str(int(v)) if v > 0 else '0' for v in raw_latest],
        'textposition': 'outside',
        'textfont': {'color': '#475569', 'size': 11},
    }])
    ch1_lbl       = ch_sizes.get(1, '0.3')
    ch2_lbl       = ch_sizes.get(2, '0.5')
    # env_live.csv series — PUBLIC page only. Its env chart is built from these
    # (chart_interactions.js), but the local page's env section renders from
    # ENV_SENSORS instead, so shipping them there was ~2.6 MB of the 5 MB page
    # that nothing read. Emitted as [] (not removed) because the local JS still
    # references the consts harmlessly. The Python lists stay populated either
    # way — the top summary cards read their last value above.
    live_ts_js    = json.dumps([] if local else live_ts)
    temp_f_js     = json.dumps([] if local else live_temp_f)
    rh_js         = json.dumps([] if local else live_rh_vals)

    # ── distributed Shelly temp/RH sensors (features/temp_humidity_sensor) ──
    # Missing/empty csv → empty list → env section renders sensor-less.
    try:
        from features.temp_humidity_sensor.reader import load_sensor_series
        _env_sensors = load_sensor_series(days=env_days)
    except Exception as _e:
        log(f"WARNING: temp/humidity sensor csv unavailable: {_e}", 'WARN')
        _env_sensors = []

    # LOCAL env section: "Particle Counter" = the counter's own temp/RH, taken
    # from the measurement records (archive rows carry temp_C / RH_pct) and
    # appended after the five Shelly locations so cards render in order. All
    # sensors report °C, embedded as-is — the local env section displays °C.
    if local:
        _s6_ts, _s6_t, _s6_h = [], [], []
        for _r in recent:
            _d = (_r.get('date') or '').strip()
            _t = (_r.get('time') or '').strip()
            if not _d or not _t:
                continue
            _tc  = sf(_r.get('temp_C'))
            _rhv = sf(_r.get('RH_pct'))
            if _tc is None or _rhv is None or _rhv <= 1:   # old rows lack real env values
                continue
            _s6_ts.append(f'{_d} {_t}')
            _s6_t.append(_tc)
            _s6_h.append(_rhv)
        if _s6_ts:
            _env_sensors = _env_sensors + [{'name': 'Particle Counter', 'ts': _s6_ts,
                                            'temp': _s6_t, 'rh': _s6_h}]
    env_sensors_js = json.dumps(_env_sensors)

    # ISO 14644-1:2015 concentration limits (counts/m³) for the 0.5 µm channel.
    # These are added as reference lines on the particle count chart so the
    # measured concentrations can be compared directly to the standard.
    # Colors match the \u22650.5 \u00b5m channel trace (#2ecc71 = ch2) since all limits
    # are defined at that size. The line of the CURRENT ISO class is bolded
    # later (after the class is computed), so the right-side labels show at a
    # glance which level the room is in right now.
    _iso_ref_lines = [
        {'y': 3520,     'label': 'ISO\u00a05',  'color': '#81c784', 'width': 1.5, 'dash': 'dash', 'bold': False},
        {'y': 35200,    'label': 'ISO\u00a06',  'color': '#2ecc71', 'width': 1.5, 'dash': 'dash', 'bold': False},
        {'y': 352000,   'label': 'ISO\u00a07',  'color': '#27ae60', 'width': 1.5, 'dash': 'dash', 'bold': False},
        {'y': 3520000,  'label': 'ISO\u00a08',  'color': '#1e8449', 'width': 1.5, 'dash': 'dash', 'bold': False},
        {'y': 35200000, 'label': 'ISO\u00a09',  'color': '#115f2e', 'width': 1.5, 'dash': 'dash', 'bold': False},
    ]

    updated = datetime.now().strftime('%Y-%m-%d %H:%M:%S')

    # ── time-range dropdown options ───────────────────────────────────────────
    # The local (noether-only) dashboard gets extended ranges over the full
    # archive; value is the window in minutes, 0 = no cutoff ("All data" —
    # sliceIdxForArray() in chart_interactions.js treats 0 as "from start").
    if local:
        # Local version: cleaner progression up to 7 days, then All/Custom
        _ranges = [
            (30, 'Last 30 min'),
            (60, 'Last 1 hr'),
            (360, 'Last 6 hr'),
            (1440, 'Last 24 hr'),
            (2880, 'Last 2 days'),
            (4320, 'Last 3 days'),
            (10080, 'Last 7 days'),
            (0, 'All data'),
            (-1, 'Custom range…'),
        ]
    else:
        # Public version: includes intermediate steps (2hr, 3hr, 12hr)
        _ranges = [
            (30, 'Last 30 min'), (60, 'Last 1 hr'), (120, 'Last 2 hr'),
            (180, 'Last 3 hr'), (360, 'Last 6 hr'), (720, 'Last 12 hr'),
            (1440, 'Last 24 hr'), (2880, 'Last 2 days'), (4320, 'Last 3 days'),
            (10080, 'Last 7 days'),
        ]
    range_options_html = ''.join(
        f'<option value="{v}"{" selected" if v == 1440 else ""}>{lab}</option>'
        for v, lab in _ranges)

    # ── range control ─────────────────────────────────────────────────────────
    # Both dashboards keep the relative "Last N" dropdown. The LOCAL (full-archive)
    # page's list ends in "Custom range…", which opens a modal with Start/End DAY
    # pickers (chart_interactions_local.js) for an absolute window like Aug 01-15.
    # The local <select> has NO inline onchange — the JS wires it so a preset and
    # the custom option are handled distinctly; the public page keeps onchange.
    if local:
        range_control_html = (
            '<div class="ctrl-group">\n'
            '      <label>Time Range</label>\n'
            f'      <select id="sel-range">{range_options_html}</select>\n'
            '    </div>'
        )
    else:
        range_control_html = (
            '<div class="ctrl-group">\n'
            '      <label>Time Range</label>\n'
            f'      <select id="sel-range" onchange="filterAndRender()">{range_options_html}</select>\n'
            '    </div>'
        )

    updated_label    = 'Generated' if local else 'Last Data Updated'
    local_badge_html = '<span class="local-badge">LOCAL</span>' if local else ''
    is_local_js      = 'true' if local else 'false'
    # Public dashboard fits the whole display in one viewport (TV mode);
    # the local full-history dashboard keeps the scrolling layout.
    body_cls         = '' if local else ' class="fit"'
    # PM mass chart is local-only — removed from the public dashboard so
    # everything fits on the lab monitor without scrolling.
    pm_panel_html    = (
        '<div class="chart-panel">\n'
        '  <div class="chart-title">PM Mass Concentration Over Time '
        '&nbsp;(<span class="u">&#956;g / m&#179;</span>)</div>\n'
        '  <div id="legend-pm" class="ch-legend"></div>\n'
        '  <div id="chart-pm" style="height:300px"></div>\n'
        '</div>'
    ) if local else ''

    # Channel tick-legend above the particle-count chart (LOCAL only). Its twin
    # sits in pm_panel_html above; both rows drive the SAME visibility state.
    ch_legend_counts_html = ('<div id="legend-counts" class="ch-legend"></div>'
                             if local else '')

    # Where the counter was during the SELECTED window — filled client-side from
    # LOC_SPANS on every render, so changing Time Range re-answers it. Left empty
    # here (and `.chart-loc:empty` collapses it) so a dataset with no location
    # data costs no vertical space. LOCAL only: the public page is pinned to one
    # TV viewport with no scrolling.
    loc_line_html = ('<div id="chart-loc" class="chart-loc"></div>'
                     if local else '')

    # Environment panel — LOCAL gets the per-sensor card grid (View B) with a
    # click-through cohort view (View C); PUBLIC keeps the classic single chart.
    # Sensor 1 = the particle counter's internal sensor; Sensors 2+ = Shellys.
    env_panel_html = ((
        '<div class="chart-title-row">\n'
        '      <div class="chart-title">Temperature &amp; Humidity</div>\n'
        '      <div class="env-seg" role="group" aria-label="Environment view">\n'
        '        <button id="env-btn-cards" aria-pressed="true">Per-sensor</button>\n'
        '        <button id="env-btn-cohort" aria-pressed="false">Cohort</button>\n'
        '      </div>\n'
        '    </div>\n'
        '    <div class="env-legend" id="env-legend">'
        '<span class="lt">&#9473; Temperature</span>'
        '<span class="lh">&#9473; Humidity</span></div>\n'
        '    <div id="env-cards" class="env-cards"></div>\n'
        '    <div id="env-chips" class="env-chips" style="display:none"></div>\n'
        '    <div id="chart-env" style="height:300px; display:none"></div>'
    ) if local else (
        '<div class="chart-title">Temperature &amp; Humidity Over Time</div>\n'
        '    <div id="chart-env" style="height:280px"></div>'
    ))

    # Custom DATE-range modal (local only) — opened by the "Custom range…" option.
    # Two day pickers; JS bounds them to the loaded data and validates End >= Start.
    _dm = ('padding:8px 12px;background:var(--bg-primary);border:1px solid var(--border-color);'
           'border-radius:5px;color:var(--text-primary);font-size:14px;color-scheme:light dark;')
    custom_range_modal_html = ('''
    <!-- Custom Date Range Modal (LOCAL ONLY) -->
    <div id="custom-range-modal" style="display:none; position:fixed; top:0; left:0; right:0; bottom:0;
         background:rgba(0,0,0,0.7); z-index:9999; align-items:center; justify-content:center;">
      <div style="background:var(--bg-card); border:1px solid var(--border-color); border-radius:8px;
           padding:24px 28px; max-width:400px; box-shadow:0 8px 24px rgba(0,0,0,0.5);">
        <h3 style="margin:0 0 16px; color:var(--text-primary); font-size:18px;">Custom Date Range</h3>
        <div style="display:flex; gap:14px; margin-bottom:14px;">
          <div style="flex:1;">
            <label style="display:block; margin-bottom:6px; color:var(--text-secondary); font-size:13px;">Start date</label>
            <input type="date" id="custom-start" style="''' + _dm + '''width:100%; box-sizing:border-box;" />
          </div>
          <div style="flex:1;">
            <label style="display:block; margin-bottom:6px; color:var(--text-secondary); font-size:13px;">End date</label>
            <input type="date" id="custom-end" style="''' + _dm + '''width:100%; box-sizing:border-box;" />
          </div>
        </div>
        <div style="margin-bottom:12px; color:var(--text-secondary); font-size:12px; font-style:italic;">
          Whole days, e.g. Aug 01 to Aug 15. Bounded to the available data.
        </div>
        <div id="custom-range-error" style="display:none; color:#f87171; font-size:13px; margin-bottom:12px;">
        </div>
        <div style="display:flex; gap:10px; justify-content:flex-end;">
          <button id="custom-range-cancel"
                  style="padding:8px 16px; background:var(--bg-card-alt); border:1px solid var(--border-color);
                  border-radius:5px; color:var(--text-primary); cursor:pointer; font-size:14px;">
            Cancel
          </button>
          <button id="custom-range-apply"
                  style="padding:8px 16px; background:#286dc0; border:1px solid #286dc0;
                  border-radius:5px; color:#ffffff; cursor:pointer; font-size:14px; font-weight:500;">
            Apply
          </button>
        </div>
      </div>
    </div>
    ''') if local else ''

    # ── ISO 14644-1:2015 classification ───────────────────────────────────────
    # Keyed by (class, size_um) → max cumulative particles/m³.
    # Only sizes with defined limits at each class are included.
    # ISO 7-9 have no ≥0.3 µm limit, so exceeding ISO 6 at 0.3 µm does NOT
    # make the room "ISO 9" — it only disqualifies ISO 1-6 at that size.
    _ISO_FULL = {
        (3, 0.3): 102,       (3, 0.5): 35,        (3, 1.0): 8,
        (4, 0.3): 1020,      (4, 0.5): 352,        (4, 1.0): 83,
        (5, 0.3): 10200,     (5, 0.5): 3520,       (5, 1.0): 832,     (5, 5.0): 29,
        (6, 0.3): 102000,    (6, 0.5): 35200,      (6, 1.0): 8320,    (6, 5.0): 293,
        (7,       0.5): 352000,    (7, 1.0): 83200,    (7, 5.0): 2930,
        (8,       0.5): 3520000,   (8, 1.0): 832000,   (8, 5.0): 29300,
        (9,       0.5): 35200000,  (9, 1.0): 8320000,  (9, 5.0): 293000,
    }
    _latest_rec = next((r for r in reversed(recent)), None)
    _iso_class  = None
    if _latest_rec:
        # Use cumulative (sum) counts — the standard specifies ≥ particle size
        _measured = {}
        for _ci in range(1, 7):
            try:
                _sz = round(float(ch_sizes.get(_ci, '')), 1)
            except (ValueError, TypeError):
                continue
            _conc = sf(_latest_rec.get(f'ch{_ci}_sum_m3'))
            if _conc is not None:
                _measured[_sz] = _conc

        # Find the most stringent (lowest-numbered) class where every channel
        # with a defined limit at that class meets its limit.
        for _cls in range(1, 10):
            _applicable = [(sz, lim) for (c, sz), lim in _ISO_FULL.items()
                           if c == _cls and sz in _measured]
            if not _applicable:
                continue
            if all(_measured[sz] <= lim for sz, lim in _applicable):
                _iso_class = _cls
                break

    # Indicator color comes from the theme-aware status classes (CSS variables).
    # Tent target is ISO 8: green when comfortably inside (ISO 7 or better),
    # orange when AT the ISO 8 limit (approaching bad), red when worse (ISO 9+).
    if _iso_class is None:
        _iso_cls   = 'status-mute'
        _iso_label = 'ISO —'
    elif _iso_class <= 7:
        _iso_cls   = 'status-ok'
        _iso_label = f'ISO&nbsp;{_iso_class}'
    elif _iso_class == 8:
        _iso_cls   = 'status-warn'
        _iso_label = f'ISO&nbsp;{_iso_class}'
    else:
        _iso_cls   = 'status-fault'
        _iso_label = f'ISO&nbsp;{_iso_class}'

    # Bold the chart reference line of the CURRENT ISO class so the right-side
    # labels show at a glance which level the room is in right now.
    for _l in _iso_ref_lines:
        _l['bold']  = (_iso_class is not None
                       and _l['label'] == f'ISO\u00a0{_iso_class}')
        _l['width'] = 2.5 if _l['bold'] else 1.5
    iso_lines_js = json.dumps(_iso_ref_lines)

    # ── notification center ────────────────────────────────────────────────────
    # Env thresholds match the status-card bands AND features/alerts/alerts.py:
    # RH 30-70 %, temp 50-85 °F (red outside, orange within ENV_WARN_MARGIN of a
    # limit), so the dashboard and the email agree on what "fine" means.
    # Tent target is ISO 8. ISO 14644-1 defines no 0.3 µm limit for ISO 7-9,
    # so this early-warning row uses the class formula 10^N x (0.1/D)^2.08:
    # ISO 8 equivalent at 0.3 µm ~= 10,200,000 /m³ (cumulative). The hard ISO 9
    # alert (dashboard badge + email) uses the full classification, not this row.
    _N_RH_LOW   = 30.0;  _N_RH_HIGH   = 70.0
    _N_TF_LOW   = 50.0;  _N_TF_HIGH   = 85.0
    _N_P_HIGH   = 10_200_000

    # Read alert state written by alerts.py (if it exists)
    _alert_state = {}
    _alert_state_path = os.path.join(DATA_DIR, 'alert_state.json')
    if os.path.exists(_alert_state_path):
        try:
            with open(_alert_state_path) as _af:
                _alert_state = json.load(_af)
        except Exception:
            pass

    _notif_rows = []

    # 1. Last sample time — warn if stale >1 hr, alert if very stale >6 hr
    _last_ts_str = get_real_ts(_latest_rec) if _latest_rec else None
    if _last_ts_str:
        try:
            _last_dt   = datetime.fromisoformat(_last_ts_str.replace(' ', 'T'))
            _ago_s     = int((datetime.now() - _last_dt).total_seconds())
            _ago_label = (f'{_ago_s // 60} min ago' if _ago_s < 3600
                          else f'{_ago_s // 3600} hr {(_ago_s % 3600) // 60} min ago' if _ago_s < 86400
                          else f'{_ago_s // 86400} day(s) ago')
            _stale_lvl = 'alert' if _ago_s > 21600 else 'warn' if _ago_s > 3600 else 'info'
            _notif_rows.append((_stale_lvl,
                f'● Last sample: {_last_ts_str} ({_ago_label})'))
        except Exception:
            _notif_rows.append(('info', f'● Last sample: {_last_ts_str}'))
    else:
        _notif_rows.append(('alert', '▲ Last sample: unknown — no data received'))

    # 2. ISO classification — tent target is ISO 8: at or better than ISO 8 is
    #    nominal, ISO 9 (or unclassifiable) is the problem state.
    if _iso_class is not None:
        if _iso_class <= 7:
            _notif_rows.append(('ok',
                f'● ISO class: ISO {_iso_class} — within ISO 8 target'))
        elif _iso_class == 8:
            _notif_rows.append(('warn',
                '▲ ISO class: ISO 8 — at the ISO 8 target limit'))
        else:
            _notif_rows.append(('alert',
                f'▲ ISO class: ISO {_iso_class} — WORSE than ISO 8 target'))
    else:
        _notif_rows.append(('alert',
            '▲ ISO class: unclassifiable — particle count off-scale'))

    # 3. >=0.5 um CUMULATIVE concentration vs ISO 8 limit (3,520,000 /m3).
    #    ISO limits are defined on cumulative (>= size) counts, so use
    #    ch2_sum_m3 — NOT the differential ch2_diff_m3.
    _p05_now = sf(_latest_rec.get('ch2_sum_m3')) if _latest_rec else None
    if _p05_now is not None:
        if _p05_now > 3520000:
            _notif_rows.append(('alert',
                f'▲ ≥0.5µm {_p05_now:,.0f}/m³ — exceeds ISO 8 (3 520 000)'))
        elif _p05_now > 352000:
            _notif_rows.append(('warn',
                f'▲ ≥0.5µm {_p05_now:,.0f}/m³ — above ISO 7 (352 000), nearing ISO 8 limit'))
        else:
            _notif_rows.append(('ok',
                f'● ≥0.5µm {_p05_now:,.0f}/m³ — within ISO 8'))
    else:
        _notif_rows.append(('mute', '○ ≥0.5µm: no data'))

    # 4. >=0.3 um CUMULATIVE concentration. ISO 7-9 define no 0.3 µm limit,
    #    so compare against the ISO 8 EQUIVALENT from the class formula
    #    (~10,200,000 /m3 = _N_P_HIGH); warn above the ISO 7 equivalent.
    # ISO 7-9 define no 0.3 µm limit, so a high 0.3 µm count cannot put the
    # room "at ISO 8" — only flag it once it exceeds the ISO 8 equivalent.
    _p_now = sf(_latest_rec.get('ch1_sum_m3')) if _latest_rec else None
    if _p_now is not None:
        if _p_now > _N_P_HIGH:
            _notif_rows.append(('alert',
                f'▲ ≥0.3µm {_p_now:,.0f}/m³ — exceeds ISO 8 equiv. (10 200 000)'))
        else:
            _notif_rows.append(('ok',
                f'● ≥0.3µm {_p_now:,.0f}/m³ — within ISO 8 equiv.'))
    else:
        _notif_rows.append(('mute', '○ ≥0.3µm: no data'))

    # 5. Sensor health: laser and flow
    for _sn, _sok in [('Laser', laser_ok), ('Flow sensor', flow_ok)]:
        if _sok is True:
            _notif_rows.append(('ok',    f'● {_sn}: OK'))
        elif _sok is False:
            _notif_rows.append(('alert', f'▲ {_sn}: FAULT — check instrument'))
        else:
            _notif_rows.append(('mute',  f'○ {_sn}: no data'))

    # 6. Relative humidity
    _rh_now = sf(_latest_rec.get('RH_pct')) if _latest_rec else None
    if _rh_now is not None:
        if _rh_now < _N_RH_LOW:
            _notif_rows.append(('alert',
                f'▲ RH {_rh_now:.0f}% — below {_N_RH_LOW:.0f}% (static discharge risk)'))
        elif _rh_now > _N_RH_HIGH:
            _notif_rows.append(('alert',
                f'▲ RH {_rh_now:.0f}% — above {_N_RH_HIGH:.0f}% (condensation risk)'))
        elif (_rh_now < _N_RH_LOW + ENV_WARN_MARGIN
              or _rh_now > _N_RH_HIGH - ENV_WARN_MARGIN):
            _notif_rows.append(('warn',
                f'▲ RH {_rh_now:.0f}% — nearing the {_N_RH_LOW:.0f}–{_N_RH_HIGH:.0f}% limits'))
        else:
            _notif_rows.append(('ok',
                f'● RH {_rh_now:.0f}% — nominal'))
    else:
        _notif_rows.append(('mute', '○ RH: no sensor data'))

    # 7. Temperature
    _tc_now = sf(_latest_rec.get('temp_C')) if _latest_rec else None
    if _tc_now is not None and _tc_now > 0:
        _tf_now = round(_tc_now * 9/5 + 32, 1)
        if _tf_now < _N_TF_LOW:
            _notif_rows.append(('alert',
                f'▲ Temp {_tc_now:.1f}°C / {_tf_now:.0f}°F — below {_N_TF_LOW:.0f}°F threshold'))
        elif _tf_now > _N_TF_HIGH:
            _notif_rows.append(('alert',
                f'▲ Temp {_tc_now:.1f}°C / {_tf_now:.0f}°F — above {_N_TF_HIGH:.0f}°F threshold'))
        elif (_tf_now < _N_TF_LOW + ENV_WARN_MARGIN
              or _tf_now > _N_TF_HIGH - ENV_WARN_MARGIN):
            _notif_rows.append(('warn',
                f'▲ Temp {_tc_now:.1f}°C / {_tf_now:.0f}°F — nearing the {_N_TF_LOW:.0f}–{_N_TF_HIGH:.0f}°F limits'))
        else:
            _notif_rows.append(('ok',
                f'● Temp {_tc_now:.1f}°C / {_tf_now:.0f}°F — nominal'))
    else:
        _notif_rows.append(('mute', '○ Temp: no sensor data'))

    # 8. Recent emails from alert_state.json (sent within last 24 hr)
    _alert_labels = {
        'rh_low':          'Low humidity',
        'rh_high':         'High humidity',
        'temp_low':        'Low temperature',
        'temp_high':       'High temperature',
        'particle_high':   'High particle count',
        'counter_offline': 'Counter offline',
    }
    _email_cutoff = datetime.now() - timedelta(hours=24)
    _email_sent   = False
    for _ak, _ats in _alert_state.items():
        try:
            _adt = datetime.fromisoformat(_ats)
            if _adt >= _email_cutoff:
                _notif_rows.append(('email',
                    f'✉ Email sent: {_alert_labels.get(_ak, _ak)} '
                    f'at {_adt.strftime("%H:%M")}'))
                _email_sent = True
        except Exception:
            pass
    if not _email_sent:
        _notif_rows.append(('mute', '○ No alerts emailed in last 24 hr'))

    # Build HTML rows
    _css_map = {'ok': 'ni-ok', 'warn': 'ni-warn', 'alert': 'ni-alert',
                'email': 'ni-email', 'info': 'ni-info', 'mute': 'ni-mute'}
    # Dot color follows the worst severity: red = alert, orange = warn, green = ok
    if any(s == 'alert' for s, _ in _notif_rows):
        _dot_html = ' <span class="status-fault">&#9679;</span>'
    elif any(s == 'warn' for s, _ in _notif_rows):
        _dot_html = ' <span class="status-warn">&#9679;</span>'
    else:
        _dot_html = ' <span class="status-ok">&#9679;</span>'
    notif_panel_html = (
        '<div class="notif-wrap">'
        f'<button class="notif-btn" onclick="document.getElementById(\'notif-drop\').classList.toggle(\'open\')">'
        f'\u2299\u00a0ALERTS{_dot_html}</button>'
        '<div class="notif-drop" id="notif-drop">'
        '<div class="notif-hdr">\u2299\u00a0SYSTEM\u00a0STATUS</div>'
        + ''.join(
            f'<div class="notif-row {_css_map.get(s, "ni-mute")}">{msg}</div>'
            for s, msg in _notif_rows)
        + '</div></div>'
    )

    # ── counts/m³ row with the ISO class indicator on its right ──────────────
    # Cumulative (≥ size) concentrations from the latest sample, plus the big
    # ISO 14644-1 numeral. Count cards take the color of the room's overall
    # ISO class (same tiering as the ISO card: ≤7 green, 8 orange, ≥9 red) so
    # the whole row reads consistently — per user, a value is only "orange" if
    # the room is actually at ISO 8, not by per-channel equivalents.
    def _count_card(label, conc, cls):
        val = f'{conc:,.0f}' if conc is not None else '&mdash;'
        return (f'<div class="card {cls}" style="border-top:3px solid currentColor">'
                f'<div class="card-label">{label}</div>'
                f'<span class="card-val">{val}</span>'
                f'<span class="card-unit">counts / m&sup3;</span></div>')

    counts_cards_html = (
        _count_card('&#8805;0.5 <span class="u">&micro;m</span>', _p05_now, _iso_cls) +
        _count_card('&#8805;0.3 <span class="u">&micro;m</span>', _p_now,   _iso_cls) +
        f'<div class="card iso-card {_iso_cls}">'
        f'<div class="card-label">ISO 14644-1 Class</div>'
        f'<span class="iso-card-val">{_iso_label}</span></div>'
    )

    # ── connection banner ─────────────────────────────────────────────────────
    if _counter_online:
        conn_banner = ''
    else:
        last_seen_str = (_last_seen.strftime('%Y-%m-%d %H:%M:%S')
                         if _last_seen else 'unknown')
        conn_banner = (
            '<div style="background:#7f1d1d;border:1px solid #991b1b;'
            'color:#fca5a5;border-radius:6px;padding:10px 16px;'
            'margin-bottom:16px;font-size:13px;">'
            f'&#9888; Particle counter OFFLINE &mdash; '
            f'last connected: {last_seen_str} &mdash; '
            'retrying every 30 min. Showing last recorded data.</div>'
        )

    # ── HTML ──────────────────────────────────────────────────────────────────
    html = f"""<!DOCTYPE html>
<html lang="en">
<head>
<script>
/* no-flash theme bootstrap — must run synchronously before any render */
(function() {{
  var t = localStorage.getItem('wlc-theme');
  if (!t) t = window.matchMedia('(prefers-color-scheme: light)').matches
               ? 'light' : 'dark';
  document.documentElement.setAttribute('data-theme', t);
}})();
</script>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="color-scheme" content="dark light">
<meta http-equiv="refresh" content="1800">
<title>DUNE CRP Assembly Site {'Slow Control' if local else 'Dashboard'}</title>
<script src="https://cdn.plot.ly/plotly-2.27.0.min.js"></script>
<style>
  /* ── theme variables — dark (default) ─────────────────────────────────── */
  :root {{
    --bg-primary:        #0d1117;
    --bg-card:           #161b22;
    --bg-card-alt:       #1c2128;
    --bg-header:         #0d1117;
    --border-color:      #30363d;
    --text-primary:      #e6edf3;
    --text-secondary:    #8b949e;
    --text-accent:       #58a6ff;
    --accent-yale:       #00356b;
    --accent-yale-light: #286dc0;
    --status-ok:         #3fb950;
    --status-warn:       #db6d28;
    --status-fault:      #f85149;
    --status-info:       #58a6ff;
    --plot-bg:           #0d1117;
    --plot-grid:         #21262d;
    --card-shadow:       0 1px 3px rgba(0,0,0,0.4);
  }}
  /* ── theme variables — light ──────────────────────────────────────────── */
  [data-theme="light"] {{
    --bg-primary:        #f6f8fa;
    --bg-card:           #ffffff;
    --bg-card-alt:       #f0f3f6;
    --bg-header:         #00356b;
    --border-color:      #d0d7de;
    --text-primary:      #1f2328;
    --text-secondary:    #656d76;
    --text-accent:       #0969da;
    --accent-yale:       #00356b;
    --accent-yale-light: #286dc0;
    --status-ok:         #1a7f37;
    --status-warn:       #bc4c00;
    --status-fault:      #cf222e;
    --status-info:       #0969da;
    --plot-bg:           #ffffff;
    --plot-grid:         #e8ecf0;
    --card-shadow:       0 1px 3px rgba(0,0,0,0.08), 0 0 0 1px rgba(0,0,0,0.04);
  }}
  *, *::before, *::after {{ box-sizing: border-box; margin: 0; padding: 0; }}
  body {{
    background: var(--bg-primary);
    color: var(--text-primary);
    font-family: Arial, "Helvetica Neue", Helvetica, sans-serif;
    padding: 20px 28px 40px;
    min-height: 100vh;
    transition: background-color 0.2s ease, color 0.2s ease;
  }}
  /* Chromium scrollbar matches the theme */
  ::-webkit-scrollbar {{ width: 8px; }}
  ::-webkit-scrollbar-track {{ background: var(--bg-primary); }}
  ::-webkit-scrollbar-thumb {{ background: var(--border-color); border-radius: 4px; }}
  ::-webkit-scrollbar-thumb:hover {{ background: var(--text-secondary); }}
  /* ── header bar — Yale Blue in BOTH themes, white serif title ─────────── */
  .header {{
    background: var(--accent-yale);
    margin: -20px -28px 16px;
    padding: 10px 28px;
    display: flex; align-items: center; justify-content: space-between;
    gap: 14px; flex-wrap: wrap;
    border-bottom: 1px solid var(--border-color);
    transition: border-color 0.2s ease;
  }}
  .header h1 {{
    color: #ffffff;
    font-family: Arial, "Helvetica Neue", Helvetica, sans-serif;
    font-size: 18px;
    letter-spacing: 0.1em;
    font-weight: normal;
    margin-bottom: 3px;
    line-height: 1.25;
  }}
  .header .sub {{
    color: rgba(255,255,255,0.78);
    font-family: Arial, "Helvetica Neue", Helvetica, sans-serif;
    font-style: italic;
    font-size: 11.5px;
    letter-spacing: 0.06em;
  }}
  .header .sub .sub-sep {{
    color: rgba(255,255,255,0.45);
    font-style: normal;
    margin: 0 10px;
  }}
  /* badge shown only on the noether-local full-history dashboard */
  .local-badge {{
    display: inline-block; vertical-align: middle; margin-left: 14px;
    font-family: inherit;
    font-size: 10px; font-weight: bold; letter-spacing: 2.5px;
    color: #ffd75f; border: 1px solid rgba(255,215,95,0.65);
    border-radius: 4px; padding: 3px 9px 2px;
  }}
  .theme-toggle {{
    background: transparent;
    border: 1px solid rgba(255,255,255,0.45);
    color: #ffffff;
    border-radius: 20px;
    padding: 4px 14px;
    font-size: 0.82rem;
    font-family: inherit;
    cursor: pointer;
    white-space: nowrap;
    transition: background 0.15s, border-color 0.15s;
  }}
  .theme-toggle:hover {{ background: rgba(255,255,255,0.14); border-color: rgba(255,255,255,0.75); }}
  /* label swap is pure CSS — no wrong-label flash on load */
  .theme-toggle .tt-dark {{ display: none; }}
  [data-theme="light"] .theme-toggle .tt-light {{ display: none; }}
  [data-theme="light"] .theme-toggle .tt-dark {{ display: inline; }}
  .controls {{
    display: flex; gap: 16px; align-items: flex-end;
    flex-wrap: wrap; margin-bottom: 14px;
  }}
  /* controls cluster lives inside the blue header — labels/text go light */
  .header .controls {{ margin-bottom: 0; gap: 12px; justify-content: flex-end; }}
  .header .ctrl-group label {{ color: rgba(255,255,255,0.75); }}
  .header .controls select {{ min-width: 0; }}
  .header .updated {{ color: rgba(255,255,255,0.85); }}
  .header .theme-toggle {{ align-self: flex-end; margin-bottom: 2px; }}
  .ctrl-group label {{
    display: block; font-size: 10px; color: var(--text-secondary);
    letter-spacing: 1px; text-transform: uppercase; margin-bottom: 4px;
  }}
  select {{
    background: var(--bg-card); color: var(--text-primary);
    border: 1px solid var(--border-color);
    border-radius: 5px; padding: 6px 10px; font-size: 13px;
    font-family: inherit; cursor: pointer; min-width: 180px;
    transition: background-color 0.2s ease, border-color 0.2s ease, color 0.2s ease;
  }}
  select:focus {{ outline: none; border-color: var(--accent-yale-light); }}
  .updated {{ font-size: 11px; color: var(--text-secondary); align-self: flex-end; padding-bottom: 6px; }}
  /* ── status indicator classes (Part 6) ────────────────────────────────── */
  .status-ok    {{ color: var(--status-ok); }}
  .status-warn  {{ color: var(--status-warn); }}
  .status-fault {{ color: var(--status-fault); }}
  .status-info  {{ color: var(--status-info); }}
  .status-mute  {{ color: var(--text-secondary); }}
  /* unit glyphs inside uppercased labels — CSS uppercase turns µ into Greek
     capital Mu (renders as "M"), so units opt out of the transform */
  .u {{ text-transform: none; }}
  /* ── shared card/panel chrome ─────────────────────────────────────────── */
  .cards .card, .chart-panel, .stats-strip {{
    background: var(--bg-card);
    border: 1px solid var(--border-color);
    box-shadow: var(--card-shadow);
    transition: background-color 0.2s ease, border-color 0.2s ease,
                box-shadow 0.2s ease, color 0.2s ease;
  }}
  .cards {{ display: flex; gap: 10px; flex-wrap: wrap; margin-bottom: 12px; }}
  .card {{
    flex: 1; min-width: 120px;
    border-radius: 7px; padding: 10px 14px;
  }}
  .card .card-label {{
    font-size: 10px; color: var(--text-secondary); text-transform: uppercase;
    letter-spacing: 1.2px; margin-bottom: 6px;
  }}
  .card .card-val {{ font-size: 22px; font-weight: bold; line-height: 1; }}
  .card .card-unit {{ font-size: 12px; color: var(--text-secondary); margin-left: 3px; }}
  /* big ISO class indicator at the right of the counts/m³ row — the soft
     glow takes the current status color (green / orange / red) */
  .cards .iso-card {{
    text-align: center;
    border-top: 3px solid currentColor;
    box-shadow: var(--card-shadow),
                inset 0 0 22px color-mix(in srgb, currentColor 10%, transparent);
  }}
  .cards .iso-card .card-label {{ color: var(--text-secondary); }}
  .cards .iso-card .iso-card-val {{
    font-size: 24px; font-weight: bold; letter-spacing: 2px; line-height: 1;
    text-shadow: 0 0 14px color-mix(in srgb, currentColor 55%, transparent);
  }}
  .chart-panel {{
    border-radius: 8px; padding: 14px 14px 6px; margin-bottom: 12px;
  }}
  .chart-title {{
    font-size: 10px; color: var(--text-secondary); text-transform: uppercase;
    letter-spacing: 1.5px; margin-bottom: 6px;
  }}
  .row2 {{ display: flex; gap: 12px; margin-bottom: 12px; }}
  .row2 .chart-panel {{ flex: 1; margin-bottom: 0; }}
  .stats-strip {{
    display: flex; gap: 0; flex-wrap: wrap;
    background: var(--bg-card-alt);
    border-radius: 7px; padding: 8px 18px;
    margin-bottom: 12px; font-size: 11px;
  }}
  .stat-item {{ flex: 1; min-width: 110px; padding: 3px 12px 3px 0; }}
  .stat-k {{ color: var(--text-secondary); text-transform: uppercase; letter-spacing: 0.8px; display: block; font-size: 9px; }}
  .stat-v {{ color: var(--text-accent); font-weight: bold; font-size: 12px; }}
  .stat-v.ok {{ color: var(--status-ok); }}
  .stat-v.warn {{ color: var(--status-warn); }}
  .stat-v.alert {{ color: var(--status-fault); }}
  .notif-wrap {{ position: relative; align-self: flex-end; margin-bottom: 6px; }}
  .notif-btn {{
    background: var(--bg-card); border: 1px solid var(--border-color); border-radius: 6px;
    color: var(--text-secondary); font-family: inherit; font-size: 11px; letter-spacing: 1.5px;
    text-transform: uppercase; padding: 5px 14px; cursor: pointer; white-space: nowrap;
    transition: background-color 0.2s ease, border-color 0.2s ease, color 0.2s ease;
  }}
  .notif-btn:hover {{ border-color: var(--accent-yale-light); color: var(--text-accent); }}
  .notif-drop {{
    display: none; position: absolute; right: 0; top: calc(100% + 6px);
    min-width: 340px; max-width: 440px;
    max-height: 340px; overflow-y: auto;
    background: var(--bg-card); border: 1px solid var(--border-color); border-radius: 6px;
    box-shadow: var(--card-shadow);
    padding: 10px 16px 14px; z-index: 100;
    flex-direction: column; gap: 5px;
  }}
  .notif-drop.open {{ display: flex; }}
  .notif-hdr {{
    color: var(--text-secondary); font-size: 12px; text-transform: uppercase;
    letter-spacing: 1.8px; padding-bottom: 6px;
    border-bottom: 1px solid var(--border-color); margin-bottom: 4px;
  }}
  .notif-row {{ font-size: 15px; line-height: 1.7; }}
  .ni-ok    {{ color: var(--status-ok); }}
  .ni-warn  {{ color: var(--status-warn); }}
  .ni-alert {{ color: var(--status-fault); }}
  .ni-email {{ color: var(--status-info); }}
  .ni-info  {{ color: var(--text-primary); }}
  .ni-mute  {{ color: var(--text-secondary); }}
  /* ── TV fit mode (public dashboard only, body.fit) ────────────────────────
     The whole display fits one viewport — no scrolling on the lab monitor.
     Fixed rows (header / cards / strip) keep their natural height; the chart
     panels flex to fill whatever vertical space remains (main chart gets
     ~1.7x the height of the bottom row). Mobile and the local full-history
     dashboard keep the normal scrolling layout. */
  @media (min-width: 1100px) and (min-height: 700px) {{
    body.fit {{
      height: 100vh; overflow: hidden;
      display: flex; flex-direction: column;
      padding-bottom: 16px;
    }}
    body.fit .header, body.fit .cards, body.fit .stats-strip {{ flex: 0 0 auto; }}
    body.fit .chart-panel {{
      display: flex; flex-direction: column; min-height: 0;
    }}
    body.fit .chart-panel > div[id^="chart-"] {{
      flex: 1 1 0; min-height: 0; height: auto !important;
    }}
    body.fit .main-panel {{ flex: 1.7 1 0; margin-bottom: 12px; }}
    body.fit .row2 {{ flex: 1 1 0; min-height: 0; margin-bottom: 0; }}
    body.fit .row2 .chart-panel {{ flex: 1 1 0; }}
  }}
  /* ── channel tick-legend for the counts / PM charts (LOCAL only) ─────────
     Plotly's legend already toggled traces on click, but nothing on screen
     said so — a first-time viewer never discovers it. These rows make the
     control explicit: one tick circle per size channel, mirrored above both
     charts and sharing ONE state, so unticking a channel hides it in both.
     Everything ticked on a first visit. Rendered by
     chart_interactions_local.js::renderChannelLegend(). */
  .ch-legend {{ display: flex; flex-wrap: wrap; gap: 6px 16px; margin: 0 0 8px 6px; }}
  .ch-item {{
    display: inline-flex; align-items: center; gap: 7px;
    background: transparent; border: 0; padding: 2px;
    font-family: inherit; font-size: 12.5px; color: var(--text-primary);
    cursor: pointer; line-height: 1;
    transition: opacity 0.12s;
  }}
  .ch-item:hover .ch-name {{ color: var(--text-accent); }}
  .ch-item:focus-visible {{
    outline: 2px solid var(--accent-yale-light); outline-offset: 2px;
    border-radius: 4px;
  }}
  .ch-tick {{
    width: 15px; height: 15px; border-radius: 50%; border: 1.5px solid;
    display: inline-flex; align-items: center; justify-content: center;
    font-size: 10px; font-weight: bold; flex: none;
    transition: background-color 0.12s;
  }}
  .ch-line {{ width: 18px; height: 3px; border-radius: 2px; flex: none; }}
  /* unticked: hollow circle + dimmed row — the trace is gone from both charts */
  .ch-item.off {{ opacity: 0.42; }}
  /* Location of the counter for the selected window. Deliberately quiet — it
     sits between the tick legend and the plot and must never compete with the
     data. Collapses entirely when JS leaves it empty (no location in the csv). */
  .chart-loc {{ font-size: 11px; line-height: 1.4; color: var(--text-secondary);
    margin: 0 0 7px 6px; letter-spacing: .2px; }}
  .chart-loc:empty {{ display: none; margin: 0; }}
  .chart-loc .loc-k {{ opacity: .65; }}
  .chart-loc .loc-v {{ color: var(--text-primary); opacity: .78; }}
  .chart-loc .loc-arrow {{ opacity: .5; padding: 0 2px; }}
  /* ── env sensor cards + cohort view (LOCAL only — public lacks the markup) ── */
  .chart-title-row {{ display: flex; align-items: center; justify-content: space-between;
    gap: 10px; margin-bottom: 8px; }}
  .chart-title-row .chart-title {{ margin-bottom: 0; }}
  .env-seg {{ display: flex; border: 1px solid var(--border-color); border-radius: 6px;
    overflow: hidden; flex: none; }}
  .env-seg button {{ background: var(--bg-card-alt); border: 0; color: var(--text-secondary);
    font-family: inherit; font-size: 11.5px; padding: 5px 12px; cursor: pointer; }}
  .env-seg button + button {{ border-left: 1px solid var(--border-color); }}
  .env-seg button[aria-pressed="true"] {{ background: var(--accent-yale); color: #fff;
    font-weight: 700; }}
  .env-legend {{ display: flex; gap: 18px; font-size: 11.5px; color: var(--text-secondary);
    margin: 0 2px 10px; }}
  .env-legend .lt {{ color: #D55E00; }}  .env-legend .lh {{ color: #0072B2; }}
  [data-theme="light"] .env-legend .lt {{ color: #BC4C00; }}
  [data-theme="light"] .env-legend .lh {{ color: #0550AE; }}
  .env-cards {{ display: grid; grid-template-columns: repeat(3, 1fr); gap: 12px; }}
  .env-card {{ background: var(--bg-card-alt); border: 1px solid var(--border-color);
    border-radius: 8px; padding: 10px 12px 8px; cursor: pointer;
    transition: border-color .15s; }}
  .env-card:hover, .env-card:focus-visible {{ border-color: var(--accent-yale-light);
    outline: none; }}
  .env-card-head {{ display: flex; align-items: center; gap: 7px; }}
  .env-dot {{ width: 9px; height: 9px; border-radius: 50%; flex: none; }}
  .env-card-name {{ font-size: 12.5px; font-weight: 700; flex: 1;
    color: var(--text-primary); }}
  .env-tag {{ font-size: 10.5px; font-weight: 700; letter-spacing: .4px; }}
  .env-tag.ok {{ color: var(--status-ok); }}
  .env-tag.warm {{ color: #D55E00; }}   .env-tag.dry {{ color: #E69F00; }}
  .env-tag.cool, .env-tag.humid {{ color: #58a6ff; }}
  .env-tag.stale {{ color: var(--text-secondary); }}
  [data-theme="light"] .env-tag.warm {{ color: #BC4C00; }}
  [data-theme="light"] .env-tag.dry {{ color: #9A6700; }}
  [data-theme="light"] .env-tag.cool, [data-theme="light"] .env-tag.humid {{ color: #0550AE; }}
  .env-card-vals {{ margin: 7px 0 5px; font-size: 21px; font-weight: 700; }}
  .env-card-vals .vt {{ color: #D55E00; }}
  .env-card-vals .vh {{ color: #0072B2; margin-left: 14px; }}
  [data-theme="light"] .env-card-vals .vt {{ color: #BC4C00; }}
  [data-theme="light"] .env-card-vals .vh {{ color: #0550AE; }}
  .env-card-vals .u {{ font-size: 11px; font-weight: 400; color: var(--text-secondary);
    text-transform: none; }}
  .env-spark-wrap {{ display: flex; align-items: stretch; gap: 4px; }}
  .spark-ax {{ display: flex; flex-direction: column; justify-content: space-between;
    font-size: 8.5px; line-height: 1; flex: none; min-width: 22px; padding: 1px 0; }}
  .spark-ax.ax-t {{ color: #D55E00; text-align: right; }}
  .spark-ax.ax-h {{ color: #0072B2; text-align: left; }}
  [data-theme="light"] .spark-ax.ax-t {{ color: #BC4C00; }}
  [data-theme="light"] .spark-ax.ax-h {{ color: #0550AE; }}
  .spark-x {{ display: flex; justify-content: space-between; font-size: 8.5px;
    color: var(--text-secondary); margin: 3px 24px 0 26px; }}
  .env-spark {{ width: 100%; height: 38px; display: block; flex: 1; min-width: 0; }}
  .env-spark path {{ fill: none; stroke-width: 1.4; vector-effect: non-scaling-stroke; }}
  .env-spark .st {{ stroke: #D55E00; }}  .env-spark .sh {{ stroke: #0072B2; }}
  .env-spark .dt {{ fill: #D55E00; }}    .env-spark .dh {{ fill: #0072B2; }}
  [data-theme="light"] .env-spark .st {{ stroke: #BC4C00; }}
  [data-theme="light"] .env-spark .sh {{ stroke: #0550AE; }}
  [data-theme="light"] .env-spark .dt {{ fill: #BC4C00; }}
  [data-theme="light"] .env-spark .dh {{ fill: #0550AE; }}
  .env-chips {{ display: flex; flex-wrap: wrap; gap: 8px; margin-bottom: 10px; }}
  .env-chip {{ display: inline-flex; align-items: center; gap: 6px;
    background: var(--bg-card-alt); border: 1px solid var(--border-color);
    border-radius: 14px; padding: 4px 10px; font-size: 11.5px; cursor: pointer;
    color: var(--text-secondary); font-family: inherit; }}
  .env-chip b {{ color: var(--text-primary); font-weight: 700; }}
  .env-chip.sel {{ border-color: var(--accent-yale-light);
    box-shadow: 0 0 0 1px var(--accent-yale-light); }}
  @media (max-width: 900px) {{ .env-cards {{ grid-template-columns: repeat(2, 1fr); }} }}
  /* ── mobile ───────────────────────────────────────────────────────────── */
  @media (max-width: 640px) {{
    body {{ padding: 14px 14px 30px; }}
    .header {{ margin: -14px -14px 16px; padding: 12px 14px; }}
    .header h1 {{ font-size: 15px; }}
    .row2 {{ flex-direction: column; }}
    .env-cards {{ grid-template-columns: 1fr; }}
  }}
</style>
</head>
<body{body_cls}>

{custom_range_modal_html}

<div class="header">
  <div class="header-text">
    <h1>DUNE CRP ASSEMBLY SITE {'SLOW CONTROL' if local else 'DASHBOARD'}{local_badge_html}</h1>
    <div class="sub">Particulate &amp; Environmental Monitor<span class="sub-sep">&middot;</span>Particles Plus 7301<span class="sub-sep">&middot;</span>CRP Assembly Tent</div>
  </div>
  <div class="controls">
    {range_control_html}
    <div class="updated">{updated_label}: {updated}</div>
    {notif_panel_html}
    <button id="theme-toggle" class="theme-toggle" type="button" aria-label="Toggle color theme">
      <span class="tt-light">&#9728;&nbsp; Light</span><span class="tt-dark">&#9790;&nbsp; Dark</span>
    </button>
  </div>
</div>

{conn_banner}

<div class="cards">{counts_cards_html}{env_cards_html}</div>

<div class="stats-strip">
  {flag_stats_html}
  <div class="stat-item"><span class="stat-k">Samples in window</span><span class="stat-v" id="stat-n">--</span></div>
  <div class="stat-item"><span class="stat-k">0.3 <span class="u">&micro;m</span> &mdash; mean</span><span class="stat-v" id="stat-mean1">--</span></div>
  <div class="stat-item"><span class="stat-k">0.3 <span class="u">&micro;m</span> &mdash; peak</span><span class="stat-v" id="stat-peak1">--</span></div>
  <div class="stat-item"><span class="stat-k">ISO 8 exceedances &nbsp;(0.5 <span class="u">&micro;m</span> &gt; 3.52M <span class="u">/m&sup3;</span>)</span><span class="stat-v" id="stat-exc7">--</span></div>
  <div class="stat-item"><span class="stat-k">Offline gaps detected</span><span class="stat-v" id="stat-gaps">--</span></div>
</div>

<div class="chart-panel main-panel">
  <div class="chart-title">Particle Concentration Over Time &nbsp;&#8212; all 6 size channels (log scale, <span class="u">counts / m&#179;</span>, ISO 14644-1 reference lines shown for 0.5 <span class="u">&micro;m</span>)</div>
  {ch_legend_counts_html}
  {loc_line_html}
  <div id="chart-counts" style="height:360px"></div>
</div>

{pm_panel_html}

<div class="row2">
  <div class="chart-panel">
    <div class="chart-title">Raw Particle Counts by Size &nbsp;(sample at {last_ts} &mdash; log scale)</div>
    <div id="chart-dist" style="height:{'330px' if local else '280px'}"></div>
  </div>
  <div class="chart-panel">
    {env_panel_html}
  </div>
</div>

<script>
const TS       = {ts_js};
const COUNTS   = {counts_traces_js};
const PM       = {pm_traces_js};
const DIST     = {dist_traces_js};
const LIVE_TS  = {live_ts_js};
const TEMP_F   = {temp_f_js};
const RH_VALS  = {rh_js};
const ENV_SENSORS = {env_sensors_js};
const ISO_LINES = {iso_lines_js};
const LOC_SPANS = {loc_spans_js};
const IS_LOCAL  = {is_local_js};
// Shared x arrays: TS is sent once and attached here, before any chart code
// runs (was 12 embedded copies ≈ 33 MB on the local page). The chart JS only
// ever slices these arrays, never mutates them, so sharing is safe.
COUNTS.forEach(function (t) {{ if (!t.x) t.x = TS; }});
PM.forEach(function (t) {{ if (!t.x) t.x = TS; }});
</script>
<script>
/* chart_interactions.js — embedded by particle_plus.py::generate_dashboard_html() */
{_chart_js}
/**/
</script>
</body>
</html>"""

    # Write to a temp file and rename it into place. open(path,'w') truncates
    # the live file to 0 and streams megabytes back in, so a request landing in
    # that window got truncated HTML — the JS died mid-literal, no charts
    # rendered, and the auto-refresh interval never re-armed, leaving the page
    # dead until a manual reload. local_serve.py rebuilds on a background thread
    # while serving the same file, so this raced routinely. os.replace() is
    # atomic on POSIX: a reader sees the whole old file or the whole new one.
    os.makedirs(os.path.dirname(output_path), exist_ok=True)
    tmp_path = output_path + '.tmp'
    with open(tmp_path, 'w') as f:
        f.write(html)
    os.replace(tmp_path, output_path)
    log(f"Dashboard HTML written → {output_path}")
    return True


def push_to_github(repo_dir, csv_path):
    """
    Copy CSV + generated HTML into the repo, commit, and push.
    Requires the repo to already be cloned and have push access
    via SSH key or token.

    If GITHUB_ENABLED is False, only generates HTML locally without git push.
    This is the safe default for new installations.
    """
    import shutil

    # Check if GitHub push is enabled
    if not GITHUB_ENABLED:
        log("GitHub push disabled (monitoring only mode)")
        log("  → Dashboard HTML generated locally, no git push")
        log("  → To enable: set github.enabled=true in config.local.yaml")
        # Still generate HTML locally (useful for debugging)
        html_path = os.path.join(repo_dir, 'index.html')
        generate_dashboard_html(csv_path, html_path)
        return True

    html_path = os.path.join(repo_dir, 'index.html')
    csv_dest  = os.path.join(repo_dir, 'data', 'live.csv')

    os.makedirs(os.path.join(repo_dir, 'data'), exist_ok=True)

    # generate fresh dashboard
    generate_dashboard_html(csv_path, html_path)

    # copy latest CSV into repo (skip if same file or not yet created)
    if os.path.exists(csv_path) and not os.path.samefile(csv_path, csv_dest):
        shutil.copy2(csv_path, csv_dest)
        log(f"Copied CSV → {csv_dest}")
    elif not os.path.exists(csv_path):
        log(f"CSV not yet created, skipping copy")

    # git add + commit + push
    # Only stage known data-output files — never source code or untracked files.
    # Build list dynamically so a missing file (e.g. live.csv before first sync)
    # doesn't cause git add to fail.
    _data_files = [
        'data/live.csv',
        'data/env_live.csv',
        'data/session_baseline.txt',
        'index.html',
    ]
    _to_stage = [f for f in _data_files
                 if os.path.exists(os.path.join(repo_dir, f))]
    if not _to_stage:
        log("No data output files to stage — skipping push")
        return True

    cmds = [
        ['git', '-C', repo_dir, 'add'] + _to_stage,
        ['git', '-C', repo_dir, 'commit', '-m',
         f'Auto-update {datetime.now().strftime("%Y-%m-%d %H:%M:%S")}'],
        ['git', '-C', repo_dir, 'push', GITHUB_REMOTE, GITHUB_BRANCH],
    ]

    for cmd in cmds:
        result = subprocess.run(cmd, capture_output=True, text=True)
        if result.returncode != 0:
            # commit returns 1 if nothing to commit — that's ok
            if 'nothing to commit' in result.stdout:
                log("Nothing new to commit to GitHub")
                return True
            log(f"Git error: {result.stderr}", 'ERROR')
            return False
        log(f"Git: {' '.join(cmd[2:])} → OK")

    log("Dashboard pushed to GitHub Pages")
    return True


# ─── MODE FUNCTIONS ───────────────────────────────────────────────────────────

def connect():
    client = ModbusTcpClient(COUNTER_IP, port=PORT, timeout=5)
    if not client.connect():
        log("Connection failed", 'ERROR')
        return None
    log(f"Connected to {COUNTER_IP}:{PORT}")
    return client


def _background_worker():
    """
    Background thread that processes heavy tasks (CSV rebuild, GitHub push)
    during the 60s counting phase, so they don't block between samples.
    """
    while True:
        try:
            task = _background_queue.get()
            if task is None:  # Shutdown signal
                break

            task_type = task.get('type')
            if task_type == 'rebuild_and_push':
                # Heavy operations moved here from main loop
                try:
                    from features.data_manager import rebuild_live_csv
                    n_live = rebuild_live_csv(ARCHIVE_CSV, LIVE_CSV)
                    log(f"[BG] live.csv rebuilt: {n_live} records (last 30 days)")

                    # Check if it's time for GitHub push
                    should_push = task.get('should_push', False)
                    if should_push:
                        mode_dashboard()
                        log(f"[BG] GitHub push completed")
                except Exception as e:
                    log(f"[BG] Error in background task: {e}", 'ERROR')

            _background_queue.task_done()
        except Exception as e:
            log(f"[BG] Background worker error: {e}", 'ERROR')


def mode_sample():
    """
    Main 24/7 sampling loop.
    - Sets sampling params on counter
    - Starts sampling
    - Waits for completion
    - Syncs records to CSV
    - Pushes dashboard to GitHub
    - Sleeps until next cycle
    """
    log("="*55)
    log("MODE: --sample  (24/7 scheduler)")
    if HOLD_TIME_S == 0:
        log(f"  Continuous sampling (HOLD_TIME_S=0, no pause between samples)")
    elif HOLD_TIME_S < 60:
        log(f"  Sampling every {HOLD_TIME_S}s")
    else:
        log(f"  Sampling every {HOLD_TIME_S}s ({HOLD_TIME_S//60} min)")
    if GITHUB_ENABLED:
        log(f"  GitHub push: ENABLED (interval: {GITHUB_PUSH_INTERVAL_S}s / {GITHUB_PUSH_INTERVAL_S//60} min)" if GITHUB_PUSH_INTERVAL_S > 0 else "  GitHub push: ENABLED (after every sample)")
    else:
        log(f"  GitHub push: DISABLED (monitoring only)")
    log(f"  Background processing: enabled (heavy tasks during counting phase)")
    log("="*55)

    # Start background worker thread
    global _counter_online, _last_seen, _background_thread
    if _background_thread is None:
        _background_thread = threading.Thread(target=_background_worker, daemon=True)
        _background_thread.start()
        log("Background worker thread started")

    params_written = False
    last_github_push = time.time()  # Track when we last pushed to GitHub

    while True:
        with _modbus_lock:
            client = connect()
            if client is None:
                _counter_online = False
                retry_msg = "immediately" if HOLD_TIME_S == 0 else f"in {HOLD_TIME_S}s"
                if GITHUB_ENABLED:
                    log(f"Connection failed — pushing last-known dashboard, retrying {retry_msg}...")
                    mode_dashboard()
                else:
                    # push off → nothing reads the public index.html, so don't
                    # rebuild it (this branch runs ~every 65 s, holding the lock)
                    log(f"Connection failed — retrying {retry_msg}...")
            else:
                try:
                    _counter_online = True

                    if not params_written:
                        set_params(client)
                        params_written = True

                    state = get_state(client)
                    log(f"State: {state}")

                    if state == 'Stopped':
                        start_sampling(client)

                    completed = wait_for_complete(client)

                    if completed:
                        # Quick sync of new records only (minimal overhead)
                        mode_sync(client=client)
                        _last_seen = datetime.now()

                        # Queue heavy operations for background thread
                        # (CSV rebuild, GitHub push) - these run during next sample's counting phase
                        current_time = time.time()
                        time_since_last_push = current_time - last_github_push
                        # Push off → skip the public index.html build too:
                        # nothing reads it (local/network_serve remap / to
                        # index_local.html). `--dashboard` still builds it.
                        should_push = GITHUB_ENABLED and (
                            GITHUB_PUSH_INTERVAL_S == 0 or
                            time_since_last_push >= GITHUB_PUSH_INTERVAL_S)

                        if should_push:
                            last_github_push = current_time

                        # Queue background work (runs during next counting phase)
                        _background_queue.put({
                            'type': 'rebuild_and_push',
                            'should_push': should_push
                        })

                        if should_push:
                            log(f"Queued GitHub push to background (will execute during counting)")
                        elif GITHUB_ENABLED:
                            log(f"Queued CSV rebuild to background (next push in {int(GITHUB_PUSH_INTERVAL_S - time_since_last_push)}s)")
                        else:
                            log("Queued CSV rebuild to background (GitHub push disabled)")

                except Exception as e:
                    log(f"Error in sample loop: {e}", 'ERROR')
                finally:
                    client.close()

        if HOLD_TIME_S > 0:
            log(f"Sleeping {HOLD_TIME_S}s until next sample...")
            time.sleep(HOLD_TIME_S)
        else:
            log(f"Continuous mode: starting next sample immediately")
            # Brief pause to prevent CPU spinning (allow other threads to run)
            time.sleep(0.1)


def mode_sync(client=None):
    """Pull all records from counter → CSV, optionally erase"""
    log("MODE: --sync")
    own_client = client is None
    if own_client:
        client = connect()
        if client is None:
            return False

    try:
        sync_counter_clock(client)   # set RTC so new records get real timestamps
        total = get_record_count(client)
        if total is None:
            log("Cannot read record count — skipping this sync", 'ERROR')
            return False
        log(f"Records on counter: {total}")

        # ── find where the new data starts — by TIMESTAMP, not record number ──
        # Record numbers are buffer positions: after an erase they restart at 1,
        # and once the counter is full (45,000) they shift down every ~29
        # samples. The old "last_synced > total ⇒ counter was reset" rule
        # mistook every shift for an erase and re-appended all ~45k records
        # (~5×/day from 2026-11-09 to 2026-12-07; see DEBUG_LOG.md). The archive's
        # newest timestamp is the one stable reference, so search for it.
        from features.data_manager import (get_last_synced, set_last_synced,
                                            get_archive_last_timestamp)

        try:
            _, archive_last_ts = get_archive_last_timestamp(ARCHIVE_CSV)
        except (OSError, ValueError) as e:
            # Fail CLOSED: an unreadable archive must never be treated as an
            # empty one (that is what caused the full re-syncs).
            log(f"Cannot read archive tail ({e}) — refusing to sync", 'ERROR')
            return False

        via_fast_path = False
        if archive_last_ts is None:          # no archive yet → first ever sync
            start = 1
        else:
            hint = get_last_synced(COUNTER_STATE) if os.path.exists(COUNTER_STATE) else None
            start, via_fast_path = find_first_new_record(client, total,
                                                         archive_last_ts, hint=hint)
            if start is None:
                return False                 # counter read failed; retry next cycle
            if hint is not None and start != hint + 1:
                log(f"Counter indices shifted (rotating buffer or erase): "
                    f"last synced index {hint}, new data starts at {start}")

        if start > total:
            log(f"Already up to date (counter has {total}, newest archived "
                f"{archive_last_ts:%Y-%m-%d %H:%M:%S})")
            set_last_synced(COUNTER_STATE, total)   # keep the fast-path hint current
            return True

        last_saved = start - 1
        n_new = total - last_saved
        log(f"New records to sync: {n_new}  (records {start}–{total})")

        if n_new < MIN_RECORDS_TO_SYNC:
            log("Below sync threshold, skipping")
            return True

        def _rec_ts(rec):
            try:
                return datetime.strptime(f"{rec.get('date','').strip()} "
                                         f"{rec.get('time','').strip()}",
                                         '%Y-%m-%d %H:%M:%S')
            except ValueError:
                return None

        # ── read records start..total, STOPPING at the first failure ─────────
        # The archive's newest timestamp is the only sync state, so the archive
        # must never contain a hole: if record k fails and k+1.. were saved, the
        # next sync would start after them and k would never be retried (and
        # could then be erased). So keep only the unbroken prefix; the next
        # cycle resumes exactly at k.
        records = []
        failed_at = None
        for i in range(start, total + 1):
            try:
                latch_record(client, i)
                data = read_latched_record(client)
            except Exception as e:
                log(f"  [{i:4d}/{total}] Error: {e}", 'ERROR')
                data = None
            # a record counts as read only if it is the one we asked for and
            # carries a parseable timestamp
            if (not data or data.get('record_number') != i
                    or _rec_ts(data) is None):
                failed_at = i
                break
            data['sync_time'] = datetime.now().isoformat()
            records.append(data)
            log(f"  [{i:4d}/{total}] (new {i-last_saved}/{n_new}) "
                f"Date: {data.get('date','')}  Time: {data.get('time','')}  "
                f"ts_valid={data.get('timestamp_valid', None)}  "
                f"temp={data.get('temp_C','?')}C  "
                f"RH={data.get('RH_pct','?')}%  "
                f"ch1={data.get('ch1_diff_m3','?')}/m³")

        if failed_at is not None:
            log(f"Read failed at record {failed_at} — saving the {len(records)} "
                f"records before it; the rest are retried next cycle", 'WARN')
        if not records:
            return False

        # ── continuity check: did the indices shift while we worked? ─────────
        # Re-read by IDENTITY, not by count: record `start` must still be the
        # first sample we saved, and record `start-1` must still be the
        # archive's newest sample. A rotation (or anything else that moved the
        # indices) during the search or the read loop breaks one of these, and
        # the batch is discarded instead of saved with a gap.
        first_ts = _rec_ts(records[0])
        if read_record_timestamp(client, start) != first_ts:
            log(f"Counter indices shifted during read — discarding batch of "
                f"{len(records)}, will re-locate next cycle", 'WARN')
            return False
        if start > 1 and archive_last_ts is not None:
            prev_ts = read_record_timestamp(client, start - 1)
            if prev_ts != archive_last_ts:
                log(f"Continuity check failed: record {start-1} is {prev_ts}, "
                    f"archive newest is {archive_last_ts} — refusing to save "
                    f"(would leave a gap). Check the counter clock.", 'ERROR')
                return False

        # Binary-search starts are > archive newest by construction; re-check.
        # (Skipped for the fast path: there continuity was proven directly, and
        # an equal timestamp is a real second sample — e.g. the 2026-11-01 DST
        # step produced two samples at 02:00:30.)
        if (not via_fast_path and archive_last_ts is not None
                and first_ts <= archive_last_ts):
            log(f"First record to save ({first_ts}) is not newer than the archive "
                f"({archive_last_ts}) — refusing to save to avoid duplicates", 'ERROR')
            return False

        # Warn (don't block) if time runs backwards — the counter clock is set
        # from local time, so a DST fall-back steps it back an hour.
        stamps = [first_ts] + [_rec_ts(r) for r in records[1:]]
        if archive_last_ts is not None and start > 1:
            stamps.insert(0, archive_last_ts)
        backwards = sum(1 for a, b in zip(stamps, stamps[1:]) if b < a)
        if backwards:
            log(f"{backwards} backward time step(s) — check the counter clock "
                f"(DST change?). Records saved as read.", 'WARN')

        # ── save to archive (never trimmed) ──────────────────────────────────
        saved = save_to_csv(records, ARCHIVE_CSV)
        if not saved:
            return False
        last_index = start + len(records) - 1
        set_last_synced(COUNTER_STATE, last_index)    # fast-path hint for next time

        if failed_at is not None:
            log("Not erasing: this sync was incomplete", 'WARN')
            return False

        # ── auto-erase counter above TRIM_CAP ─────────────────────────────────
        # Erase only after features/auto_erase.py independently verifies that
        # every counter record is present in the permanent archive.
        if ARCHIVE_DIR != PROJECT_DATA_DIR:
            # /project wasn't available at start-up, so we're writing to the
            # repo-local fallback archive. Keep syncing, but never erase the
            # counter on the strength of a fallback copy.
            log(f"Archive is the fallback {ARCHIVE_CSV} (project dir "
                f"{PROJECT_DATA_DIR} unavailable at start-up) — auto-erase "
                f"disabled; restart once /project is mounted", 'ERROR')
        else:
            from features.auto_erase import verified_auto_erase
            verified_auto_erase(client, last_index,
                                archive_csv=ARCHIVE_CSV,
                                state_path=COUNTER_STATE,
                                cap=TRIM_CAP, erase_fn=erase_counter,
                                log=log, force=ERASE_AFTER_SYNC,
                                count_fn=get_record_count,
                                record_ts_fn=read_record_timestamp)

        return True

    finally:
        if own_client:
            client.close()


def mode_live():
    """
    Continuously snapshot live (in-progress) data to ENV_SNAPSHOT_CSV.
    Useful for watching what the counter is currently seeing (temp/RH).
    Trims the snapshot file to the last 30 days every 6 hours.
    """
    log("MODE: --live  (streaming live snapshots every 10s)")
    log(f"  Output: {ENV_SNAPSHOT_CSV}")
    log("  Ctrl+C to stop")

    from features.data_manager import trim_env_csv
    _last_trim = time.time()

    while True:
        # skip this cycle if the sample thread is using the counter
        if not _modbus_lock.acquire(blocking=False):
            time.sleep(10)
            continue
        try:
            client = connect()
            if client is None:
                time.sleep(30)
                continue
            try:
                data = read_live_snapshot(client)
                if data:
                    save_to_csv([data], ENV_SNAPSHOT_CSV)
                    log(f"Live: "
                        f"Date: {data.get('date','') or '(empty)'}  "
                        f"Time: {data.get('time','') or '(empty)'}  "
                        f"ts_valid={data.get('timestamp_valid',None)}  "
                        f"temp={data.get('temp_C')}C  "
                        f"RH={data.get('RH_pct')}%  "
                        f"ch1={data.get('ch1_diff_m3')}/m³")
            except Exception as e:
                log(f"Live error: {e}", 'ERROR')
            finally:
                client.close()
        finally:
            _modbus_lock.release()

        # trim env snapshots to 30 days every 6 hours
        if time.time() - _last_trim > 21600:
            n_kept = trim_env_csv(ENV_SNAPSHOT_CSV)
            log(f"Trimmed env_live.csv to 30 days: {n_kept} rows kept")
            _last_trim = time.time()

        time.sleep(10)


def mode_trim():
    """Flush new records to archive then erase counter if above TRIM_CAP.

    Delegates entirely to mode_sync(), which already handles:
      • counter_state.json-based last-synced tracking
      • post-erase counter-reset detection
      • auto-erase when total > TRIM_CAP
    misc/trim_counter.py is kept as a standalone emergency tool only.
    """
    log(f"MODE: --trim  (cap={TRIM_CAP})")
    return mode_sync()


def mode_dashboard():
    """Generate HTML and push to GitHub Pages (if enabled)"""
    if not GITHUB_ENABLED:
        log("MODE: --dashboard (GitHub push disabled)")
        log("  Generating dashboard HTML locally only")
        log("  To enable GitHub push: set github.enabled=true in config.local.yaml")
        generate_dashboard_html(LIVE_CSV, os.path.join(GITHUB_REPO_DIR, 'index.html'))
        return

    log("MODE: --dashboard (GitHub push enabled)")
    push_to_github(GITHUB_REPO_DIR, LIVE_CSV)


def mode_all():
    """
    Run sampling + live streaming + dashboard updates together.
    Recommended for the tmux session on noether.
    """
    import threading
    from features.data_manager import (migrate_old_files, migrate_archive_dir,
                                       rebuild_live_csv, trim_env_csv)

    log("MODE: --all  (sample + live + dashboard)")
    if GITHUB_ENABLED:
        log(f"  GitHub push: ENABLED → {GITHUB_REPO_DIR}")
    else:
        log(f"  GitHub push: DISABLED (monitoring only)")
        log(f"  To enable: set github.enabled=true in config.local.yaml")

    # ── one-time migration from legacy file names ─────────────────────────────
    migrate_old_files(DATA_DIR)
    # one-time copy of the archive + sync state into the project space
    migrate_archive_dir(DATA_DIR, ARCHIVE_DIR)
    log(f"Data file migration check complete (archive dir: {ARCHIVE_DIR})")

    # ── rebuild live.csv from archive at startup ──────────────────────────────
    if os.path.exists(ARCHIVE_CSV):
        n_live = rebuild_live_csv(ARCHIVE_CSV, LIVE_CSV)
        log(f"Startup: live.csv rebuilt with {n_live} records (last 30 days)")
    trim_env_csv(ENV_SNAPSHOT_CSV)

    # write PID so --stop can find and signal this process
    with open(PID_FILE, 'w') as _pf:
        _pf.write(str(os.getpid()))

    # record how many records the counter already had before this session —
    # those are pre-existing data of unknown age and will be excluded from charts
    try:
        _cl = connect()
        if _cl:
            _baseline = get_record_count(_cl)
            _cl.close()
            if _baseline is None:
                raise RuntimeError("record count read failed")
            with open(SESSION_FILE, 'w') as _sf:
                _sf.write(str(_baseline))
            log(f"Session baseline: {_baseline} pre-existing counter records (excluded from charts)")
    except Exception as _e:
        log(f"Could not read session baseline: {_e}", 'WARN')

    try:
        t_live = threading.Thread(target=mode_live, daemon=True)
        t_live.start()

        # main thread runs the scheduler (includes dashboard push after each sync)
        mode_sample()
    finally:
        if os.path.exists(PID_FILE):
            os.remove(PID_FILE)


# ─── ENTRY POINT ──────────────────────────────────────────────────────────────

def main():
    parser = argparse.ArgumentParser(
        description='Particle Plus 7000 Series logger for noether cluster')
    parser.add_argument('--sample',    action='store_true',
                        help='Run 24/7 sampling scheduler')
    parser.add_argument('--sync',      action='store_true',
                        help='One-shot: pull all records to CSV')
    parser.add_argument('--live',      action='store_true',
                        help='Stream live current data to CSV')
    parser.add_argument('--dashboard', action='store_true',
                        help='Generate HTML and push to GitHub Pages')
    parser.add_argument('--all',       action='store_true',
                        help='Run everything (recommended for tmux)')
    parser.add_argument('--stop',      action='store_true',
                        help='Gracefully stop a running --all instance')
    parser.add_argument('--trim',      action='store_true',
                        help=f'Flush + erase counter if records > TRIM_CAP ({TRIM_CAP})')
    parser.add_argument('--location',  default=LOCATION_DEFAULT,
                        help='Where the counter physically is; stamped onto '
                             f'every record (default: "{LOCATION_DEFAULT}")')
    args = parser.parse_args()

    # Stamped into data['location'] by read_latched_record on every record read.
    global LOCATION
    LOCATION = args.location.strip() or LOCATION_DEFAULT
    log(f"Location: {LOCATION}")

    os.makedirs(BASE_DIR, exist_ok=True)
    os.makedirs(DATA_DIR, exist_ok=True)

    if args.stop:
        if os.path.exists(PID_FILE):
            with open(PID_FILE) as _pf:
                _pid = int(_pf.read().strip())
            os.kill(_pid, signal.SIGTERM)
            print(f"Stop signal sent to particle monitor (PID {_pid}).")
            print("The current sample cycle will finish, then the process will exit.")
        else:
            print("No running particle monitor found (no PID file).")
        return
    elif args.sample:
        mode_sample()
    elif args.sync:
        mode_sync()
    elif args.live:
        mode_live()
    elif args.dashboard:
        mode_dashboard()
    elif args.all:
        mode_all()
    elif args.trim:
        mode_trim()
    else:
        parser.print_help()


if __name__ == '__main__':
    main()
