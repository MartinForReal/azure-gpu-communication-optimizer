"""Exercise the offline CLI with a real --pci-map report from synthetic sysfs."""

from copy import deepcopy
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import subprocess
import sys


COMMAND = [sys.executable, '-B', str(Path(__file__).resolve().parents[1] / 'scripts/compare-rails.py')]


def worker(report, index):
    snapshot = deepcopy(report)
    observed = (datetime.now(timezone.utc) - timedelta(seconds=5)).isoformat()
    instance = f'worker-{index}'
    records = []
    for pci, device in snapshot['devices'].items():
        if device['kind'] != 'ib':
            continue
        port = device['ports'][0]
        port['guid'] = f'{index * 100 + len(records) + 1:016x}'
        records.append(dict(pci=pci, number=1, guid=port['guid'], rail=port['rail'],
                            leaf='private-leaf-' + port['rail']))
    evidence = dict(instance=instance, authority='operator', generation='g1', fabric='lab',
                    observedAt=observed, expiresAt=snapshot['expiresAt'], ports=records)
    return dict(instance=instance, observedAt=observed, pciMap=snapshot, evidence=evidence)


def check_comparison(report, example):
    a, b = worker(report, 1), worker(report, 2)
    b['evidence']['ports'].reverse()
    request = dict(fabric='lab', authority='operator', generation='g1',
                   requiredRails=['r0', 'r1'], workers=[a, b])

    for w in request['workers']:
        w['grant'] = dict(gpuPCI=['000c:00:00.0', '000b:00:00.0'],
                          nicPCI=['0107:00:00.0', '0108:00:00.0', '0101:00:00.0'],
                          hostNamesVerified=True, hcaFilterUnset=True)
    if example:
        print(json.dumps(request))
        return

    def compare(status, suggest=False, **changes):
        cmd = COMMAND + (['--suggest-hcas'] if suggest else [])
        result = subprocess.run(cmd, input=json.dumps(request | changes),
                                capture_output=True, text=True, timeout=10)
        if result.returncode or result.stderr:
            raise RuntimeError(f'comparison failed: {result.stderr}')
        response = json.loads(result.stdout)
        if response['status'] != status or 'private-leaf' in result.stdout or 'worker-' in result.stdout:
            raise RuntimeError(f'expected {status}, got {response}')
        return response

    if 'trial' in compare('match'):
        raise RuntimeError('unexpected opt-in plan')
    c = worker(report, 3)
    row = next(p for p in c['evidence']['ports'] if p['rail'] == 'r1')
    row['leaf'] = 'other'
    different = compare('different', workers=[a, b, c])
    if different['differentRailIndexes'] != [1]:
        raise RuntimeError('missed the last worker on rail 1')
    compare('match', workers=[a, c], requiredRails=['r0'])
    del row['leaf']
    compare('unknown', workers=[a, c])
    compare('match', workers=[a, c], requiredRails=['r0'])
    compare('unknown', requiredRails=[])
    compare('unknown', requiredRails=['r0', 'r0'])
    compare('unknown', workers=[a])
    compare('unknown', workers=[a, a])

    # A snapshot belongs to one authority, generation and machine incarnation.
    past = (datetime.now(timezone.utc) - timedelta(seconds=1)).isoformat()
    future = (datetime.now(timezone.utc) + timedelta(minutes=1)).isoformat()
    for field, value in [('generation', 'old'), ('authority', 'other'), ('instance', 'replaced'),
                         ('observedAt', future), ('expiresAt', past), ('fabric', 'other')]:
        stale = deepcopy(b)
        stale['evidence'][field] = value
        compare('unknown', workers=[a, stale])
    for field, value in [('source', 'profile-only'), ('profileMatched', False),
                         ('expiresAt', past), ('profileSHA256', 'wrong'), ('sku', 'wrong')]:
        invalid = deepcopy(b)
        invalid['pciMap'][field] = value
        compare('unknown', workers=[a, invalid])
    # A long-lived fabric inventory must not keep a superseded guest capture fresh.
    old = (datetime.now(timezone.utc) - timedelta(minutes=4)).isoformat()
    compare('unknown', workers=[a, b | {'observedAt': old}], suggest=True)
    compare('ineligible', fabric='elsewhere')
    # The earliest evidence expiry caps the lifetime, even on a healthy guest.
    earlier = deepcopy(b)
    earlier['evidence']['expiresAt'] = future
    if compare('match', workers=[a, earlier])['expiresAt'] != future:
        raise RuntimeError('report outlived the input evidence')

    # Deliberately keep leaf names identical while breaking the join.
    for field, value in [('guid', '1000000000000033'), ('pci', '0108:00:00.0'),
                         ('number', 2), ('rail', 'r9'), ('leaf', 'unknown')]:
        bad = deepcopy(b)
        next(p for p in bad['evidence']['ports'] if p['rail'] == 'r1')[field] = value
        compare('unknown', workers=[a, bad])
    duplicate = deepcopy(b)
    duplicate['evidence']['ports'] += duplicate['evidence']['ports'][:1]
    compare('unknown', workers=[a, duplicate])
    duplicate = deepcopy(a)
    duplicate['instance'] = duplicate['evidence']['instance'] = 'different-machine'
    compare('unknown', workers=[a, duplicate])
    down = deepcopy(b)
    down['pciMap']['devices']['0108:00:00.0']['ports'][0]['state'] = '1: DOWN'
    compare('ineligible', workers=[a, down])
    compare('match', workers=[a, down], requiredRails=['r1'])
    compare('ineligible', workers=[a, c, down])
    for value in [None, '3: ARMED', '']:
        invalid = deepcopy(b)
        invalid['pciMap']['devices']['0108:00:00.0']['ports'][0]['state'] = value
        compare('unknown', workers=[a, invalid])

    # Fail closed for malformed input without reflecting the source in logs.
    for raw in ('{"private-leaf":', 'null', '{"workers":[]}', '{"private-leaf":1,"private-leaf":2}',
                '{"fabric":"wrong",' + json.dumps(request)[1:], '[]' * 200):
        result = subprocess.run(COMMAND, input=raw, capture_output=True, text=True, timeout=10)
        if result.returncode != 2 or result.stdout or result.stderr != 'invalid comparison input\n':
            raise RuntimeError('malformed input was accepted or leaked diagnostics')
    compare('unknown', requiredRails='r0')
    for field, value in [('layer', 'Ethernet'), ('number', True), ('guid', '0' * 16),
                         ('adapter', 'mlx5_ib6'), ('rail', 'r1')]:
        bad = deepcopy(b)
        bad['pciMap']['devices']['0108:00:00.0']['ports'][0][field] = value
        compare('unknown', workers=[a, bad])

    # A quiet rail is not a counter that was missing, reset or captured on a replacement.
    measured = deepcopy(a)
    before = measured['before'] = deepcopy(a)
    before.pop('evidence')
    before['observedAt'] = (datetime.fromisoformat(a['observedAt']) - timedelta(seconds=2)).isoformat()
    port = before['pciMap']['devices']['0108:00:00.0']['ports'][0]
    port['txBytes'] = 8
    port['rxBytes'] = 56
    delta = compare('match', workers=[measured, b])['traffic']
    if delta != [{'intervalSeconds': 2, 'rails': [{'txBytes': 60, 'rxBytes': 20},
                                                 {'txBytes': 0, 'rxBytes': 0}]}, None]:
        raise RuntimeError('counter units, rail order or missing peer changed')
    for bad in [{'txBytes': 100}, {'rxBytes': None}, {'txBytes': False},
                {'guid': '1111111111111111'}, {'state': '1: DOWN'}]:
        broken = deepcopy(measured)
        broken['before']['pciMap']['devices']['0108:00:00.0']['ports'][0].update(bad)
        if compare('match', workers=[broken, b])['traffic'][0]['rails'][0] is not None:
            raise RuntimeError('unreliable counter interval was reported')
    cloned = deepcopy(measured)
    old_devices = cloned['before']['pciMap']['devices']
    old_devices['0106:00:00.0']['ports'][0]['guid'] = port['guid']
    if compare('match', workers=[cloned, b])['traffic'][0] is not None:
        raise RuntimeError('ambiguous earlier inventory was treated as trustworthy')
    for bad in [{'instance': 'replacement'}, {'observedAt': measured['observedAt']}]:
        broken = deepcopy(measured)
        broken['before'].update(bad)
        if compare('match', workers=[broken, b])['traffic'][0] is not None:
            raise RuntimeError('invalid time or worker was compared')

    # A local-only plan must never be mistaken for an aligned set of workers.
    candidate = compare('match', suggest=True)['trial']
    if candidate != {'status': 'candidate', 'workers': [{'hcaFilter': '=mlx5_ib7:1,mlx5_ib6:1'}] * 2}:
        raise RuntimeError('only GPU-local adapters in the grant should be suggested')
    other = deepcopy(b)
    other['grant']['nicPCI'] = ['0107:00:00.0']
    for status, peer in [('unknown', c), ('match', other), ('ineligible', down)]:
        trial = compare(status, suggest=True, workers=[a, peer])['trial']
        if trial['status'] != 'withheld' or 'workers' in trial:
            raise RuntimeError('unverified path produced a trial filter')
    row['leaf'] = 'other'
    if compare('different', suggest=True, workers=[a, c])['trial']['status'] != 'withheld':
        raise RuntimeError('different leaves produced a trial filter')
    for key, value in [('railProfile', '0' * 32), ('railProfile', ''), ('sku', 'Standard_ND96isr_H200_v5')]:
        invalid = deepcopy(b)
        invalid['pciMap'][key] = value
        compare('unknown', suggest=True, workers=[a, invalid])
    inconsistent = deepcopy(b)
    devs = inconsistent['pciMap']['devices']
    devs['0107:00:00.0']['localityGroup'] = 'ndv5-08'
    compare('unknown', suggest=True, workers=[a, inconsistent])
    print('PASS: AGCO required rails, counter intervals and local grants')
