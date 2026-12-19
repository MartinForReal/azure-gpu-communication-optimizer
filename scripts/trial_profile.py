"""Pinned NDv5 device groups and shared offline/worker input checks."""

from datetime import datetime
import hashlib
import json
from pathlib import Path
import re
from xml.etree import ElementTree


ROOT = Path(__file__).resolve().parents[1]
PROFILE = json.loads((ROOT / 'chart/profiles.json').read_text(encoding='utf-8'))['ndv5']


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
