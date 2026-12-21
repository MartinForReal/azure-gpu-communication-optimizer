"""Optional, read-only GPU-wide payload counters for the fixed-port PXN test."""

from datetime import datetime, timedelta, timezone
import re
import subprocess
import time

from rail_evidence import fingerprint
from trial_profile import Withheld, require, timestamp


_SAMPLE = re.compile(rb'agco-nvlink-v1 (\d{1,20}) (\d{1,20}) (\d{1,19}) (\d{1,19})\n')
_EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)
_MAX_GAP_US = 5_000_000


def micros(instant):
    return (instant - _EPOCH) // timedelta(microseconds=1)


def snapshot(reader, plan, local):
    """Only the verified rank's full physical GPU; never enumerate host GPUs."""
    require(reader.name == 'agco-nvlink' and reader.is_file(), 'invalid_nvlink_reader')
    pci = plan['pairing']['gpuOrder'][local]
    uuid = 'GPU-' + plan['gpus'][pci][4:].lower()
    deadline = micros(timestamp(plan['expiresAt']))
    start = time.time_ns() // 1000
    require(start < deadline, 'invalid_window')
    try:
        proc = subprocess.run([reader.absolute()], input=f'{uuid} {pci}\n'.encode('ascii'),
                              stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                              timeout=min(deadline - start, _MAX_GAP_US) / 1_000_000)
    except (OSError, subprocess.SubprocessError):
        raise Withheld('nvlink_unavailable') from None
    end = time.time_ns() // 1000
    reply = _SAMPLE.fullmatch(proc.stdout)
    require(proc.returncode == 0 and reply and end < deadline, 'nvlink_unavailable')
    tx, rx, tx_time, rx_time = map(int, reply.groups())
    require(start <= tx_time <= end and start <= rx_time <= end
            and max(tx, rx) < 2**64 - 1, 'nvlink_unavailable')
    return dict(txKiB=tx, rxKiB=rx, txUs=tx_time, rxUs=rx_time)


def interval(samples, plan, rank, local, start, end):
    """Check TX and RX separately. Neither counter identifies a peer or a rail."""
    error = 'invalid_nvlink_interval'
    require(samples.get('binding') == fingerprint([plan, rank, local]), error)
    first, last = samples.get('before'), samples.get('after')
    require(isinstance(first, dict) and isinstance(last, dict), error)
    start, end = micros(start), micros(end)
    expiry = micros(timestamp(plan['expiresAt']))
    activity = {}
    for direction in ('tx', 'rx'):
        counter, stamp = direction + 'KiB', direction + 'Us'
        a, b = first.get(counter), last.get(counter)
        t0, t1 = first.get(stamp), last.get(stamp)
        require(all(type(x) is int for x in (a, b, t0, t1)) and 0 <= a <= b < 2**64 - 1
                and 0 < t0 <= start < end <= t1 < expiry
                and start - t0 <= _MAX_GAP_US and t1 - end <= _MAX_GAP_US, error)
        activity[counter] = b - a
        activity[direction + 'IntervalUs'] = t1 - t0
    return activity


def finish(reader, before, plan, rank, local, start, end):
    # Retain a completed benchmark's evidence even when the post-read fails.
    samples = dict(binding=fingerprint([plan, rank, local]), before=before, after=None)
    try:
        samples['after'] = snapshot(reader, plan, local)
        interval(samples, plan, rank, local, start, end)
    except Withheld:
        return samples, False
    return samples, True


def check_continuity(first, second):
    """The block has already matched each global rank to the same GPU."""
    require(first.keys() == second.keys(), 'nvlink_capture_mismatch')
    for rank in first:
        end, start = first[rank]['after'], second[rank]['before']
        for direction in ('tx', 'rx'):
            require(end[direction + 'KiB'] <= start[direction + 'KiB']
                    and end[direction + 'Us'] < start[direction + 'Us'], 'nvlink_discontinuity')
