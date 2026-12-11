"""Offline simulation of mode_sync against a fake rotating-buffer counter,
mocked at the MODBUS REGISTER level so the real get_record_count,
read_record_timestamp, read_latched_record, erase_counter, save_to_csv and
auto-erase code all run. No hardware, no real files."""
import csv, os, sys, tempfile
from datetime import datetime, timedelta

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import particle_plus as pp

tmp = tempfile.mkdtemp()
pp.ARCHIVE_CSV = os.path.join(tmp, 'archive.csv')
pp.COUNTER_STATE = os.path.join(tmp, 'state.json')
pp.ARCHIVE_DIR = pp.PROJECT_DATA_DIR            # pretend /project is mounted
pp.sync_counter_clock = lambda c: None
pp.time.sleep = lambda s: None
LOG = []
pp.log = lambda msg, level='INFO': LOG.append((level, msg))


class Resp:
    def __init__(self, regs=None, err=False): self.registers, self._err = regs or [], err
    def isError(self): return self._err


class FakeCounter:
    """Ring buffer of timestamps. Full → next sample drops the oldest DROP."""
    def __init__(self, cap=60, drop=7):
        self.cap, self.drop, self.buf = cap, drop, []
        self.t = datetime(2026, 12, 1)
        self.latched = 0
        self.fail_once = set()     # indices whose next full read errors out
        self.lag_once = False      # next latch echoes the previous index
        self.on_latch = None
        self.rotate_after_full_reads = 0   # rotate on the Nth full-record read
        self.erases = 0
        self.produced = []

    def sample(self, n=1, step=timedelta(minutes=2)):
        for _ in range(n):
            if len(self.buf) >= self.cap:
                del self.buf[:self.drop]
            self.t += step
            self.buf.append(self.t); self.produced.append(self.t)

    # ── Modbus surface ──
    def write_registers(self, address, values):
        if address == 8002:
            prev = self.latched
            self.latched = pp.decode_i32(values)
            self.echo = prev if self.lag_once else self.latched
            self.lag_once = False
            if self.on_latch: self.on_latch(self.latched)
        elif address == 8004 and values == [0x9559]:
            self.buf.clear(); self.erases += 1

    def read_holding_registers(self, address, count):
        i = self.latched
        ts = self.buf[i - 1] if 1 <= i <= len(self.buf) else None
        if address == 8000:
            return Resp(pp.encode_u32(len(self.buf)))
        if address == 9000:
            return Resp(pp.encode_i32(self.echo if ts else -1))
        if address == 9074 and self.rotate_after_full_reads:
            self.rotate_after_full_reads -= 1
            if self.rotate_after_full_reads == 0:
                assert len(self.buf) == self.cap; self.sample(1)   # full → shift mid-loop
        if i in self.fail_once and address == 9074:       # mid-record read error
            self.fail_once.discard(i); raise ConnectionError('simulated timeout')
        if address == 9002:
            return Resp(pp.encode_string(f'{ts:%Y-%m-%d}', 11))
        if address == 9013:
            return Resp(pp.encode_string(f'{ts:%H:%M:%S}', 9))
        if address == 10300:                              # ch1 counts = minute → payload varies
            return Resp(pp.encode_u32(0) if False else [0, 0])
        return Resp([0] * count)


C = FakeCounter()
pp.TRIM_CAP = 10**9


def archive():
    if not os.path.exists(pp.ARCHIVE_CSV): return []
    with open(pp.ARCHIVE_CSV) as f:
        return [datetime.strptime(r['date'] + ' ' + r['time'], '%Y-%m-%d %H:%M:%S')
                for r in csv.DictReader(f)]


def sync(label):
    LOG.clear()
    ok = pp.mode_sync(client=C)
    a = archive()
    warn = [m for lvl, m in LOG if lvl in ('WARN', 'ERROR')]
    print(f'{label:<40} ok={ok!s:5} counter={len(C.buf):3d} archive={len(a):4d} '
          f'size={os.path.getsize(pp.ARCHIVE_CSV) if a else 0:6d}B')
    for w in warn: print('      ', w[:120])
    return ok


C.sample(10); sync('1 first sync')
C.sample(3);  sync('2 three new (fast path)')
sync('3 nothing new')
C.sample(47); sync('4 fill to capacity')
for k in range(6):
    C.sample(1 + k % 2); sync(f'5.{k} rotating buffer')

C.sample(5); C.fail_once = {len(C.buf) - 2}
sync('6a read fails mid-batch')
sync('6b retry picks up the rest')

C.sample(1)
fired = {'done': False}
def rotate_mid(i):
    if not fired['done'] and i == len(C.buf) - 1:
        fired['done'] = True; C.sample(1)
C.sample(3); C.on_latch = rotate_mid
sync('7a rotation during search/read'); C.on_latch = None
sync('7b recovers')

# 7c: buffer FULL, rotation fires inside the read loop (2nd record of batch)
C.sample(C.cap - len(C.buf)); sync('7c0 top up to full')
C.sample(1); C.sample(C.cap - len(C.buf))       # rotate, then refill to exactly full (7 unsynced)
reads = {'n': 0}
def rotate_in_loop(i):
    if i >= len(C.buf) - 6:                   # only latches inside the batch
        reads['n'] += 1
        if reads['n'] == 2 and len(C.buf) == C.cap:
            C.sample(1)                       # full → drops oldest DROP mid-read

C.rotate_after_full_reads = 2
sync('7c rotation inside read loop'); C.on_latch = None
sync('7d recovers')

C.sample(1, step=timedelta(0))   # DST-like: new sample has SAME timestamp as last
sync('8 equal timestamp at batch boundary')
C.sample(1); sync('8b next sample after it')

C.sample(2); C.lag_once = True
sync('9a latch lags once')
sync('9b retry')

C.buf.clear(); C.sample(4); sync('10 external erase')

pp.TRIM_CAP = 20
C.sample(30); sync('11 over cap → auto-erase')
erase_logs = [m for _, m in LOG if 'Erase' in m or 'erase' in m]
for m in erase_logs: print('      ', m[:120])
C.sample(3); sync('12 after auto-erase')

a = archive()
dup = len(a) - len(set(a))
expected_dup = len(C.produced) - len(set(C.produced))     # the deliberate equal timestamp
missing = sorted(set(C.produced) - set(a))
print(f'\nproduced={len(C.produced)} archived={len(a)} dup_ts={dup} (expected {expected_dup}) '
      f'missing={len(missing)} sorted={a == sorted(a)} erases={C.erases} '
      f'archive_bytes={os.path.getsize(pp.ARCHIVE_CSV)}')
assert len(a) == len(C.produced) and not missing and dup == expected_dup, 'FAIL'
print('PASS')
