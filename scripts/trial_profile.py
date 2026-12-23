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
    def pruning_control(self):
        return self.experiment == 'prune' and self.arm == 'control'

    @property
    def inspect_groups(self):
        return self.experiment == 'rail' or self.compare_cross_nic

    @property
    def pairing(self):
        return self.experiment == 'pairing'

    @property
    def pxn(self):
        return self.experiment == 'pxn'

    @property
    def fixed_port(self):
        return self.fixed_ranks is not None

    @property
    def fixed_ranks(self):
        return 2 if self.pxn else 1 if self.pairing else None


MODES = {
    'baseline': Mode('xml', None, False),
    'prune-control': Mode('prune', 'control', False),
    'prune-candidate': Mode('prune', 'candidate', True),
    'rail-control': Mode('rail', 'control', True),
    'rail-candidate': Mode('rail', 'candidate', True, tagged=True),
    'cross-control': Mode('cross', 'control', True, cross_nic=2),
    'cross-candidate': Mode('cross', 'candidate', True, cross_nic=0),
    'pairing-control': Mode('pairing', 'control', True),
    'pairing-candidate': Mode('pairing', 'candidate', True),
    'pxn-control': Mode('pxn', 'control', True),
    'pxn-candidate': Mode('pxn', 'candidate', True),
}


class Withheld(Exception):
    """Only static diagnostic codes may cross the private capture boundary."""

    def __init__(self, reason, *, status='unknown'):
        super().__init__(reason)
        self.status = status


def require(condition, code):
    if not condition:
        raise Withheld(code)


def reference_xml():
    xml = (ROOT / 'profiles/ndv5-topo.xml').read_bytes()
    if hashlib.sha256(xml).hexdigest() != PROFILE['sha256']:
        raise ValueError('reference digest')
    return ElementTree.fromstring(xml)


def reference_devices():
    kinds = {'0x030200': 'gpu', '0x020700': 'ib'}
    return {dev.get('busid'): (kinds[dev.get('class')], f'ndv5-{i:02}')
            for i, bridge in enumerate(reference_xml().findall('cpu/pci'), 1)
            for dev in bridge.findall('pci')}


# Linux v6.18: drivers/infiniband/core/sysfs.c:292-350 (rate_show) and
# include/rdma/ib_verbs.h:560-569 (ib_width_enum_to_int). Keep the legacy
# number-only form, but a supplied link mode must explain the reported rate.
_LANE_GBPS = {'SDR': 2.5, 'DDR': 5, 'QDR': 10, 'FDR10': 10, 'FDR': 14,
              'EDR': 25, 'HDR': 50, 'NDR': 100, 'XDR': 200}


def valid_rate(rate):
    if not isinstance(rate, str):
        return False
    match = re.fullmatch(r'([1-9][0-9]{0,3}(?:\.[0-9]+)?) Gb/sec(?: \((1|2|4|8|12)X ([A-Z0-9]+)\))?', rate)
    if not match:
        return False
    value, width, mode = match.groups()
    if '.' in value:
        value = value.rstrip('0').rstrip('.')
    return width is None or (mode in _LANE_GBPS and value == f'{int(width) * _LANE_GBPS[mode]:g}')


def valid_id(value):
    return (isinstance(value, str) and value.lower() not in ('unknown', 'none', 'null')
            and re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9._-]{0,127}', value))


def valid_gpu_uuid(value):
    return (isinstance(value, str) and re.fullmatch(r'GPU-[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}', value, re.I)
            and int(value[4:].replace('-', ''), 16) != 0)


def timestamp(value):
    # Go time.Time uses Z and up to nine fractional digits; support Python 3.10.
    if not re.fullmatch(r'[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}'
                        r'(?:\.[0-9]{1,9})?(?:Z|[+-](?:[01][0-9]|2[0-3]):[0-5][0-9])', value):
        raise ValueError('expected timezone-aware timestamp')
    value = re.sub(r'\.[0-9]+', lambda m: m[0][:7].ljust(7, '0'), value)
    return datetime.fromisoformat(value.replace('Z', '+00:00'))


def monitored_nic(pci, plan):
    # Baselines and fixed-port controls also check ungranted ports for activity.
    return plan is None or MODES[plan['mode']].fixed_port or pci in plan['nics']


def valid_counter(value):
    return type(value) is int and 0 <= value < 2**64


def counter_delta(device, current, *, ungranted_down=False):
    previous, = device['ports']
    expected = '1: DOWN' if ungranted_down else '4: ACTIVE'
    if (any(p.get('countersAbsent', False) is not False for p in (previous, current))
            or previous.get('state') != expected or previous.get('layer') != 'InfiniBand'
            or any(previous.get(k) != current.get(k) for k in ('adapter', 'number', 'guid', 'rail'))):
        return None
    delta = {}
    for key in ('txBytes', 'rxBytes'):
        start, end = previous.get(key), current.get(key)
        if not valid_counter(start) or not valid_counter(end) or end < start:
            return None
        delta[key] = end - start
    return delta


def check_granted_devices(grant, size, snapshot, *, shared_port=False):
    gpus, nics = grant['gpus'], grant['nics']
    devices, reference = snapshot['devices'], reference_devices()
    required = 1 if shared_port else size
    require(len(gpus) == size and 1 <= required <= len(nics) <= 8, 'wrong_grant_size')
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
    require(set(by_rail) == set(range(required)) and len(set(by_rail.values())) == required, 'missing_local_port')
    return by_rail


def ordered_pairs(plan):
    """The two verified local pairs in the operator's claimed CUDA order."""
    devices = reference_devices()
    nics = {devices[nic][1]: nic for nic in plan['nics']}
    return [(gpu, nics[devices[gpu][1]]) for gpu in plan['pairing']['gpuOrder']]


def pairing_gpu(plan):
    # Only the focus worker's negative control uses its other granted GPU.
    selected = plan['pairing']
    rail = selected['railIndex']
    if selected['focus'] and MODES[plan['mode']].arm == 'control':
        rail = 1 - rail
    binding, = ((i, gpu) for i, (gpu, nic) in enumerate(ordered_pairs(plan)) if plan['nics'][nic]['rail'] == rail)
    return binding


def check_plan(plan, mode, identity, size, snapshot, start):
    require(type(plan['schema']) is int and plan['schema'] == 1
            and all(re.fullmatch('[a-f0-9]{64}', plan[k]) for k in ('cohort', 'placement'))
            and plan['target'] == identity and plan['mode'] == mode, 'wrong_target_or_arm')
    require(start < timestamp(plan['expiresAt']) <= start + timedelta(minutes=3), 'invalid_window')
    policy = MODES[mode]
    if policy.fixed_port:
        if policy.pxn:
            require(type(plan.get('nvlinkCounters')) is bool, 'unverified_nvlink_scope')
        # Only the two-rank relay experiment can use one declared port.
        shared = policy.pxn and len(plan['nics']) == 1
        require(size == policy.fixed_ranks and (shared or len(plan['nics']) == 2)
                and type(plan['crossNic']) is int and plan['crossNic'] == 2,
                'wrong_pairing_layout')
        by_rail = check_granted_devices(plan, 2, snapshot, shared_port=shared)
        if policy.pairing:
            # The crossover varies the GPU, so keep the CPU group fixed.
            # PXN keeps both GPUs fixed and checks actual peer access instead.
            endpoints = plan['gpus'].keys() | plan['nics'].keys()
            require(any(endpoints <= {dev.get('busid') for dev in cpu.findall('pci/pci')}
                        for cpu in reference_xml().findall('cpu')), 'different_profile_cpus')
        require(valid_rate(plan['linkRate']) and all(snapshot['devices'][pci]['ports'][0].get('rate')
                == plan['linkRate'] for pci in plan['nics']), 'link_changed')
        selected = plan['pairing']
        rail, order = selected['railIndex'], selected['gpuOrder']
        require(type(selected['focus']) is bool and type(rail) is int and rail in by_rail
                and isinstance(order, list) and len(order) == 2 and set(order) == plan['gpus'].keys()
                and plan['hcaFilter'] == '=' + by_rail[rail], 'wrong_pairing_selection')
        return
    by_rail = check_granted_devices(plan, size, snapshot)
    ports = [f'{by_rail[i]}:{i}' if policy.tagged else by_rail[i] for i in range(size)]
    expected = '=' + ','.join(ports) if policy.filtered else None
    require(plan['hcaFilter'] == expected and (policy.experiment == 'prune' or size >= 2), 'wrong_filter')
    if policy.compare_cross_nic:
        require(type(plan['crossNic']) is int and plan['crossNic'] == policy.cross_nic, 'wrong_cross_nic')
