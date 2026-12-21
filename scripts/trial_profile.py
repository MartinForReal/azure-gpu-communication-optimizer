"""Pinned NDv5 device groups and shared offline/worker input checks."""

from datetime import datetime, timedelta
import hashlib
import json
from pathlib import Path
import re
from typing import NamedTuple
from xml.etree import ElementTree


ROOT = Path(__file__).resolve().parents[1]
PROFILE = json.loads((ROOT / 'chart/profiles.json').read_text(encoding='utf-8'))['ndv5']


class Mode(NamedTuple):
    experiment: str
    arm: str | None
    filtered: bool
    tagged: bool = False
    cross_nic: int | None = None

    @property
    def compare_cross_nic(self):
        return self.cross_nic is not None

    @property
    def inspect_groups(self):
        return self.experiment == 'rail' or self.compare_cross_nic


MODES = {
    'baseline': Mode('xml', None, False),
    'prune-control': Mode('prune', 'control', False),
    'prune-candidate': Mode('prune', 'candidate', True),
    'rail-control': Mode('rail', 'control', True),
    'rail-candidate': Mode('rail', 'candidate', True, tagged=True),
    'cross-control': Mode('cross', 'control', True, cross_nic=2),
    'cross-candidate': Mode('cross', 'candidate', True, cross_nic=0),
}


class Withheld(Exception):
    """Only static diagnostic codes may cross the private capture boundary."""


def require(condition, code):
    if not condition:
        raise Withheld(code)


def reference_devices():
    xml = (ROOT / 'profiles/ndv5-topo.xml').read_bytes()
    if hashlib.sha256(xml).hexdigest() != PROFILE['sha256']:
        raise ValueError('reference digest')
    kinds = {'0x030200': 'gpu', '0x020700': 'ib'}
    return {dev.get('busid'): (kinds[dev.get('class')], f'ndv5-{i:02}')
            for i, bridge in enumerate(ElementTree.fromstring(xml).findall('cpu/pci'), 1)
            for dev in bridge.findall('pci')}


def valid_id(value):
    return (isinstance(value, str) and value.lower() not in ('unknown', 'none', 'null')
            and re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9._-]{0,127}', value))


def timestamp(value):
    # Go time.Time uses Z and up to nine fractional digits; support Python 3.10.
    if not re.fullmatch(r'[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}'
                        r'(?:\.[0-9]{1,9})?(?:Z|[+-](?:[01][0-9]|2[0-3]):[0-5][0-9])', value):
        raise ValueError('expected timezone-aware timestamp')
    value = re.sub(r'\.[0-9]+', lambda m: m[0][:7].ljust(7, '0'), value)
    return datetime.fromisoformat(value.replace('Z', '+00:00'))


def counter_delta(device, current):
    previous, = device['ports']
    if (previous.get('state') != '4: ACTIVE' or previous.get('layer') != 'InfiniBand'
            or any(previous.get(k) != current.get(k) for k in ('adapter', 'number', 'guid', 'rail'))):
        return None
    delta = {}
    for key in ('txBytes', 'rxBytes'):
        start, end = previous.get(key), current.get(key)
        if type(start) is not int or type(end) is not int or not 0 <= start <= end < 2**64:
            return None
        delta[key] = end - start
    return delta


def check_granted_devices(grant, size, snapshot):
    gpus, nics = grant['gpus'], grant['nics']
    devices, reference = snapshot['devices'], reference_devices()
    require(len(gpus) == size and 1 <= size <= len(nics) <= 8, 'wrong_grant_size')
    groups = set()
    for pci, uuid in gpus.items():
        kind, group = reference[pci]
        require(kind == 'gpu' and devices[pci]['uuid'] == uuid and uuid, 'gpu_changed')
        groups.add(group)
    by_rail = {}
    for pci, nic in nics.items():
        kind, group = reference[pci]
        port, = devices[pci]['ports']
        name = port['adapter'] + ':1'
        require(kind == 'ib' and port['state'] == '4: ACTIVE' and port['layer'] == 'InfiniBand'
                and port['number'] == 1 and port['guid'] == nic['guid'] and nic['guid']
                and name == nic['port'] and re.fullmatch(r'[A-Za-z][A-Za-z0-9_.-]{0,14}:1', name),
                'port_changed')
        index = nic['rail']
        if group in groups:
            require(type(index) is int and index not in by_rail, 'ambiguous_rail')
            by_rail[index] = name
        else:
            require(index is None, 'nonlocal_rail')
    require(set(by_rail) == set(range(size)) and len(set(by_rail.values())) == size, 'missing_local_port')
    return by_rail


def check_plan(plan, mode, identity, size, snapshot, start):
    require(type(plan['schema']) is int and plan['schema'] == 1
            and all(re.fullmatch('[a-f0-9]{64}', plan[k]) for k in ('cohort', 'placement'))
            and plan['target'] == identity and plan['mode'] == mode, 'wrong_target_or_arm')
    require(start < timestamp(plan['expiresAt']) <= start + timedelta(minutes=3), 'invalid_window')
    by_rail = check_granted_devices(plan, size, snapshot)
    policy = MODES[mode]
    ports = [f'{by_rail[i]}:{i}' if policy.tagged else by_rail[i] for i in range(size)]
    expected = '=' + ','.join(ports) if policy.filtered else None
    require(plan['hcaFilter'] == expected and (policy.experiment == 'prune' or size >= 2), 'wrong_filter')
    if policy.compare_cross_nic:
        require(type(plan['crossNic']) is int and plan['crossNic'] == policy.cross_nic, 'wrong_cross_nic')
