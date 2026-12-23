"""Bracket a guarded network trial with operator-side measurements, not worker mounts."""

from datetime import datetime, timedelta, timezone
import json
import os
from tempfile import NamedTemporaryFile
from typing import NamedTuple

from trial_profile import PROFILE, counter_delta, reference_devices, require, timestamp, valid_gpu_uuid
from trial_worker import capture, check_ports, check_snapshot, load, target


class Window(NamedTuple):
    start: datetime
    end: datetime
    hosts: dict  # Private, keyed by machine incarnation; never serialize this object.


def check_host(snapshot, sku):
    check_snapshot(snapshot, sku)
    require(snapshot['profileMatched'] is True and snapshot['devices'].keys() == reference_devices().keys(),
            'incomplete_host_inventory')
    check_ports(snapshot, None)
    ids = set()
    for device in snapshot['devices'].values():
        if device['kind'] == 'gpu':
            require(valid_gpu_uuid(device.get('uuid')), 'incomplete_host_inventory')
            ids.add(device['uuid'].lower())
        else:
            ids.add(device['ports'][0]['guid'])
    require(len(ids) == len(snapshot['devices']), 'ambiguous_host_devices')
    return ids


def sample(args):
    """Capture only the local guest; the operator owns identity and storage."""
    require(args.sku in PROFILE['skus'] and args.output.suffix == '.json' and not os.path.lexists(args.output),
            'invalid_host_sample')
    identity = target(args.identity_dir)
    start = datetime.now(timezone.utc)
    snapshot = capture(args.agent.resolve(strict=True), args.sku)
    end = datetime.now(timezone.utc)
    require(start < end <= start + timedelta(seconds=15) and target(args.identity_dir) == identity,
            'invalid_host_sample')
    check_host(snapshot, args.sku)
    packet = dict(schema=1, phase=args.phase, target=identity, startedAt=start.isoformat(),
                  endedAt=end.isoformat(), pciMap=snapshot)
    with NamedTemporaryFile(dir=args.output.parent) as staged:
        staged.write(json.dumps(packet, allow_nan=False).encode('utf-8'))
        staged.flush()
        os.link(staged.name, args.output)


def window(directory, ranks, interval):
    """Require a complete bracket on both machines, even if ranks start at different times."""
    start, end = interval
    targets = {r.record['target']['instance']: r.record['target'] for r in ranks.values()}
    require(len(targets) == 2 and all(r.record.get('counterSource') == 'host' for r in ranks.values()),
            'wrong_host_counter_mode')
    hosts = {key: {} for key in targets}
    seen = {'before': set(), 'after': set()}
    starts, ends = [], []
    for path in directory.iterdir():
        require(len(starts) < 4 and path.suffix == '.json' and not path.is_symlink() and path.is_file(),
                'invalid_host_sample')
        data = load(path)
        phase, identity = data['phase'], data['target']
        instance = identity['instance']
        require(type(data['schema']) is int and data['schema'] == 1 and targets.get(instance) == identity
                and phase in ('before', 'after') and phase not in hosts[instance], 'invalid_host_sample')
        a, b = timestamp(data['startedAt']), timestamp(data['endedAt'])
        require(a < b <= a + timedelta(seconds=15) and (b <= start if phase == 'before' else end <= a),
                'invalid_host_window')
        identities = check_host(data['pciMap'], ranks[0].record['sku'])
        require(seen[phase].isdisjoint(identities), 'ambiguous_host_devices')
        seen[phase].update(identities)
        hosts[instance][phase] = data['pciMap']['devices']
        starts.append(a)
        ends.append(b)
    require(len(starts) == 4, 'incomplete_host_samples')
    require(max(ends) <= datetime.now(timezone.utc) and max(ends) - min(starts) <= timedelta(minutes=3),
            'invalid_host_window')
    return Window(min(starts), max(ends), hosts)


def checked_delta(device, port, reason):
    delta = counter_delta(device, port)
    require(delta is not None and device['ports'][0]['rate'] == port['rate'], reason)
    return delta


def check_continuity(windows):
    first, second = sorted(windows, key=lambda w: w.start)
    require(first.end <= second.start, 'invalid_run_order')
    require(first.hosts.keys() == second.hosts.keys(), 'unmatched_inputs')
    for instance, samples in first.hosts.items():
        following = second.hosts[instance]['before']
        for pci, device in samples['after'].items():
            if device['kind'] == 'gpu':
                require(device['uuid'] == following[pci]['uuid'], 'host_gpu_mismatch')
                continue
            port, = following[pci]['ports']
            checked_delta(device, port, 'host_counter_discontinuity')


def measurements(host, before, after, used_gpus):
    """Use only counter values from the host. Never substitute a device or identity."""
    for snapshot in (before, after):
        check_ports(snapshot, None, host_counters=True)
    deltas = {}
    for pci, device in host['before'].items():
        last = host['after'][pci]
        if device['kind'] == 'gpu':
            require(device['uuid'] == last['uuid'], 'host_gpu_mismatch')
            if pci in used_gpus:
                require(device['uuid'] == before['devices'][pci]['uuid'] == after['devices'][pci]['uuid'],
                        'host_gpu_mismatch')
            continue
        port, = last['ports']
        delta = checked_delta(device, port, 'invalid_host_interval')
        if pci not in before['devices']:
            require(not any(delta.values()), 'unexplained_host_traffic')
            continue
        for snapshot in (before, after):
            observed, = snapshot['devices'][pci]['ports']
            require(all(observed[k] == port[k] for k in ('adapter', 'number', 'guid', 'rate')), 'host_port_mismatch')
        deltas[pci] = delta
    return deltas
