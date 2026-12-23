"""Rehearse split-Pod allocations with the reporting fixture's synthetic devices."""

import argparse
from copy import deepcopy
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import subprocess
import sys


ROOT = Path(__file__).resolve().parents[1]
COMMAND = [sys.executable, '-B', ROOT / 'scripts/check-pod-groups.py']


def reporting(agent, option):
    source = [sys.executable, '-B', ROOT / 'test/verify-reporting.py', agent, option]
    return json.loads(subprocess.check_output(source, timeout=20))


def example(agent, count=2):
    request = reporting(agent, '--placement-example')
    workers = request['workers'] = request['workers'][:count]
    templates = [w.pop('grant') for w in workers]
    for grant in templates:
        del grant['nccl']
    request['requiredRails'] = ['r0', 'r1', 'r2', 'r3']
    request['groups'] = []
    # GPU order is local rank order. NIC lists deliberately run the other way.
    for role, rails, gpus, nics in [
            ('first', ['r0', 'r1'], ['000c:00:00.0', '000b:00:00.0'], ['0107:00:00.0', '0108:00:00.0']),
            ('second', ['r2', 'r3'], ['000a:00:00.0', '0009:00:00.0'], ['0105:00:00.0', '0106:00:00.0'])]:
        grants = []
        for worker, template in zip(workers, templates, strict=True):
            devices = worker['pciMap']['devices']
            peers = [w['instance'] for w in workers if w is not worker]
            grants.append(dict(template, podUID=role + '-' + worker['instance'], peerInstances=peers,
                               peerPodUIDs=[role + '-' + p for p in peers], gpuPCI=gpus[:], nicPCI=nics[:],
                               gpuUUIDs=[devices[p]['uuid'] for p in gpus],
                               nicGUIDs=[devices[p]['ports'][0]['guid'] for p in nics]))
        request['groups'].append(dict(role=role, requiredRails=rails, grants=grants))
    return request


def expect(request, expected, code=0):
    result = subprocess.run(COMMAND, input=json.dumps(request), text=True, capture_output=True, timeout=10)
    if result.returncode != code or result.stderr or json.loads(result.stdout) != expected:
        raise RuntimeError(f'expected {expected}, exit {code}; got exit {result.returncode}')


def unknown(request, reason):
    expect(request, dict(status='unknown', reason=reason, leafStatus='different'), 1)


def suggest(request, *, expire_during_check=False):
    command = COMMAND
    if expire_during_check:
        # Advance only the process clock after its initial snapshot. The real
        # command must not change a recorded mismatch into a different verdict.
        command = [*COMMAND[:2], '-c', '''
import datetime, runpy, sys
from pathlib import Path
class Clock(datetime.datetime):
    elapsed = datetime.timedelta()
    @classmethod
    def now(cls, tz=None):
        value = super().now(tz) + cls.elapsed
        cls.elapsed = datetime.timedelta(minutes=4)
        return value
datetime.datetime = Clock
sys.argv = sys.argv[1:]
sys.path.insert(0, str(Path(sys.argv[0]).parent))
runpy.run_path(sys.argv[0], run_name='__main__')
''', COMMAND[2]]
    result = subprocess.run(command + ['--suggest-rank-order'], input=json.dumps(request),
                            text=True, capture_output=True, timeout=10)
    if result.returncode != 1 or result.stderr:
        raise RuntimeError('a proposed rank order must not pass the allocation check')
    return json.loads(result.stdout)


def reorder_gpus(grant, positions):
    for key in ('gpuPCI', 'gpuUUIDs'):
        grant[key] = [grant[key][i] for i in positions]


def check_rank_order(request):
    # A cycle (unlike a swap) catches a map used in the wrong direction.
    data = deepcopy(request)
    a, b = data['groups']
    a['requiredRails'].append(b['requiredRails'].pop(0))
    for x, y in zip(a['grants'], b['grants'], strict=True):
        for key in ('gpuPCI', 'gpuUUIDs', 'nicPCI', 'nicGUIDs'):
            x[key].append(y[key].pop(0 if key.startswith('gpu') else 1))
    target = a['grants'][0]
    reorder_gpus(target, [1, 2, 0])
    initial, = suggest(data)['conflicts']
    if initial != dict(host=0, group=0, expected=[0, 1, 2], assigned=[1, 2, 0], gpuPositions=[2, 0, 1]):
        raise RuntimeError('incorrect source positions for a three-cycle')
    a['grants'].reverse()
    data['workers'].reverse()
    data['requiredRails'].reverse()
    data['groups'].reverse()
    conflict, = suggest(data)['conflicts']
    if conflict != dict(host=1, group=1, expected=[3, 2, 1], assigned=[2, 1, 3], gpuPositions=[2, 0, 1]):
        raise RuntimeError('expected source positions, not rail numbers or the inverse permutation')
    expired = deepcopy(data)
    expired['groups'][0]['grants'][0]['observedAt'] = (datetime.now(timezone.utc) - timedelta(minutes=4)).isoformat()
    if suggest(expired) != dict(status='unknown', leafStatus='different', reason='expired_allocation'):
        raise RuntimeError('an expired grant in an unaffected role must suppress advice')
    replaced = deepcopy(data)
    replaced['groups'][1]['grants'][1]['podUID'] = 'new-pod'
    if suggest(replaced) != dict(status='unknown', leafStatus='different', reason='unverified_pods'):
        raise RuntimeError('a replaced Pod must not inherit an order suggestion')
    reorder_gpus(target, conflict['gpuPositions'])
    expect(data, dict(status='aligned', leafStatus='different', hosts=2, pods=4, railsPerHost=4, railsPerPod=[1, 3]))

    # A different Pod has the wrong *set*. No partial suggestion for anyone.
    mixed = deepcopy(request)
    for group in mixed['groups']:
        reorder_gpus(group['grants'][0], [1, 0])
    left, right = [g['grants'][1] for g in mixed['groups']]
    for key in ('gpuPCI', 'gpuUUIDs', 'nicPCI', 'nicGUIDs'):
        left[key], right[key] = right[key], left[key]
    report = suggest(mixed)
    if report['reason'] != 'rail_set_mismatch' or any('gpuPositions' in c for c in report['conflicts']):
        raise RuntimeError('a missing rail cannot be repaired by reordering GPUs')
    right['peerPodUIDs'] = ['old-pod']
    if suggest(mixed) != dict(status='unknown', leafStatus='different', reason='unverified_pods'):
        raise RuntimeError('an unverified peer yielded a rank order')
    print('PASS: rank-order advice preserves the allocation and cannot fix a missing rail')


def check_partition(request):
    first, second = request['groups']
    for groups in ([first], [first, second | {'role': first['role']}], [first, second | {'role': 'unknown'}],
                   [first, second | {'role': 'private/role'}]):
        unknown(request | {'groups': groups}, 'invalid_roles')
    for rails in ([], ['r2'], ['r1', 'r3'], ['r2', 'r2'], ['r2', 'r4']):
        unknown(request | {'groups': [first, second | {'requiredRails': rails}]}, 'invalid_partition')
    a, b = second['grants']
    for grants in ([a], [a, b, a], [a, a], [a, b | {'instance': 'other'}]):
        unknown(request | {'groups': [first, second | {'grants': grants}]}, 'invalid_group_grants')
    mixed = deepcopy(request)
    mixed['workers'][0]['grant'] = a
    unknown(mixed, 'invalid_group_grants')
    print('PASS: distinct roles partition exactly the requested rails and cover every host once')


def check_grants(request):
    def changed(**fields):
        data = deepcopy(request)
        data['groups'][1]['grants'][1].update(fields)
        return data

    for key in ('authority', 'fabric', 'generation'):
        unknown(changed(**{key: 'other'}), 'unverified_grant_scope')
    unknown(changed(workload='other-attempt'), 'unverified_allocation')
    for key in ('authorized', 'reachable', 'capacityVerified'):
        unknown(changed(**{key: False}), 'unverified_allocation')
    old = (datetime.now(timezone.utc) - timedelta(minutes=4)).isoformat()
    unknown(changed(observedAt=old), 'expired_allocation')
    unknown(changed(peerInstances=['other']), 'unverified_peers')
    unknown(changed(podUID='replacement'), 'unverified_pods')
    unknown(changed(peerPodUIDs=['retired']), 'unverified_pods')
    first, second = [g['grants'][1] for g in request['groups']]
    for key in ('gpuUUIDs', 'nicGUIDs'):
        unknown(changed(**{key: second[key][::-1]}), 'unverified_allocation')
    # An active, corroborated but nonlocal NIC is not an exclusive local pair.
    other = '0101:00:00.0'
    guid = request['workers'][1]['pciMap']['devices'][other]['ports'][0]['guid']
    unknown(changed(nicPCI=[other, second['nicPCI'][1]], nicGUIDs=[guid, second['nicGUIDs'][1]]),
            'unverified_local_path')
    duplicate = changed(podUID=first['podUID'])
    duplicate['groups'][1]['grants'][0]['peerPodUIDs'] = [first['podUID']]
    unknown(duplicate, 'unverified_pods')  # Consistent within each role, but one Pod counted twice.
    for keys in (('gpuPCI', 'gpuUUIDs'), ('nicPCI', 'nicGUIDs')):
        unknown(changed(**{k: first[k] for k in keys}), 'overlapping_devices')
        unknown(changed(**{k: second[k] + first[k][:1] for k in keys}), 'wrong_grant_size')
        unknown(changed(**{k: second[k][:1] * 2 for k in keys}), 'invalid_grant')
    unknown(changed(hostNamesVerified=False), 'invalid_grant')
    unknown(changed(hcaFilterUnset=False), 'invalid_grant')
    print('PASS: current in-role peers, workload, scope, identities and exclusive one-to-one grants')


def check_single(agent, request):
    # The reporting fixture's other wiring interchanges r0 and r1 on host two.
    # Each Pod now owns one rail, not both rails available across the host.
    single = deepcopy(request)
    single['workers'] = reporting(agent, '--example')['workers']
    for worker in single['workers']:
        del worker['grant']
    single['requiredRails'] = ['r0', 'r1']
    for i, group in enumerate(single['groups']):
        group['requiredRails'] = [single['requiredRails'][i]]
        for host, grant in enumerate(group['grants']):
            source = request['groups'][0]['grants'][host]
            rank = i if host == 0 else 1 - i
            for key in ('gpuPCI', 'gpuUUIDs'):
                grant[key] = [source[key][rank]]
            for key in ('nicPCI', 'nicGUIDs'):
                grant[key] = [source[key][1 - rank]]
    expect(single, dict(status='aligned', leafStatus='match', hosts=2, pods=4, railsPerHost=2, railsPerPod=[1, 1]))
    print('PASS: different guest PCI addresses can align two distinct single-rail Pods per host')


def check_evidence(agent, request):
    triple = example(agent, 3)
    third = triple['groups'][1]['grants'][2]
    third['peerInstances'].reverse()
    third['peerPodUIDs'].reverse()
    expect(triple, dict(status='aligned', leafStatus='different', hosts=3, pods=6, railsPerHost=4, railsPerPod=[2, 2]))
    third['peerPodUIDs'].reverse()
    unknown(triple, 'unverified_pods')
    down = deepcopy(request)
    down['workers'][1]['pciMap']['devices']['0105:00:00.0']['ports'][0]['state'] = '1: DOWN'
    expect(down, dict(status='ineligible', reason='required_port_down'), 1)
    down['workers'][0]['evidence']['ports'] = []
    expect(down, dict(status='ineligible', reason='required_port_down',
                      evidence={'status': 'unknown', 'reason': 'missing_leaf'}), 1)
    missing = deepcopy(request)
    ports = missing['workers'][0]['evidence']['ports']
    del next(p for p in ports if p['rail'] == 'r3')['leaf']
    # A rail assignment is not a first-switch assertion. The independent
    # operator port binding must remain available, even without leaf names.
    expect(missing, dict(status='aligned', leafStatus='unknown', hosts=2, pods=4, railsPerHost=4, railsPerPod=[2, 2]))
    ordinary = subprocess.run([*COMMAND[:2], ROOT / 'scripts/compare-rails.py', '--suggest-hcas'],
                              input=json.dumps(missing), text=True, capture_output=True, check=True, timeout=10)
    summary = json.loads(ordinary.stdout)
    if summary['status'] != 'unknown' or summary['trial']['status'] != 'withheld':
        raise RuntimeError('a rail-only check relaxed the filter gate')
    ports.remove(next(p for p in ports if p['rail'] == 'r3'))
    expect(missing, dict(status='unknown', reason='missing_leaf'), 1)
    broken = deepcopy(request)
    port = next(p for p in broken['workers'][0]['evidence']['ports'] if p['rail'] == 'r3')
    del port['leaf']
    port['guid'] = '0000000000000001'
    expect(broken, dict(status='unknown', reason='invalid_evidence_join'), 1)
    expect(request | {'workers': request['workers'] * 2}, dict(status='unknown', reason='need_distinct_workers'), 1)
    print('PASS: all hosts, in-role peer identities and every required rail need evidence')


def check_cli(request):
    valid = json.dumps(request).encode()
    malformed = deepcopy(request)
    malformed['workers'][0]['evidence']['ports'] = None
    malformed['workers'][1]['pciMap']['devices']['0105:00:00.0']['ports'][0]['state'] = '1: DOWN'
    expired = deepcopy(malformed)
    expired['workers'][1]['evidence']['expiresAt'] = '2020-01-01T00:00:00Z'
    for raw, args in [(valid, ['--private-option', 'private-value']),
                      (valid, ['--suggest-rank-order', '--access-file', 'private-value']),
                      (valid, ['--suggest-rank-order'] * 2),
                      (json.dumps(malformed).encode(), []), (json.dumps(expired).encode(), []),
                      (b'{"private":', []), (b'{"workload":"private",' + valid[1:], []), (b'\xff', []),
                      (b'null', []), (json.dumps(request | {'groups': None}).encode(), [])]:
        result = subprocess.run(COMMAND + args, input=raw, capture_output=True, timeout=10)
        if result.returncode != 2 or result.stdout or result.stderr != b'invalid Pod group input\n':
            raise RuntimeError('malformed input or arguments were accepted or exposed')
    print('PASS: malformed inputs and options fail without disclosing private data')


def check(agent, request):
    aligned = dict(status='aligned', leafStatus='different', hosts=2, pods=4, railsPerHost=4, railsPerPod=[2, 2])
    expect(request, aligned)
    reordered = deepcopy(request)
    reordered['workers'].reverse()
    reordered['groups'][0]['grants'].reverse()
    reordered['requiredRails'].reverse()
    expect(reordered, aligned)
    print('PASS: two hosts, two Pods per host, two local pairs per Pod across different leaves')

    # Keep both identity arrays corroborated: only local rank order is wrong.
    reversed_gpu = deepcopy(request)
    remote = reversed_gpu['groups'][1]['grants'][1]
    reorder_gpus(remote, [1, 0])
    mismatch = dict(status='mismatch', reason='rank_rail_mismatch', leafStatus='different',
                    conflicts=[dict(host=1, group=1, expected=[2, 3], assigned=[3, 2])])
    expect(reversed_gpu, mismatch, 1)
    if suggest(reversed_gpu, expire_during_check=True) != mismatch:
        raise RuntimeError('expiry during validation must withhold only the advice')
    expiry = (datetime.now(timezone.utc) + timedelta(seconds=45)).isoformat()
    reversed_gpu['groups'][0]['grants'][0]['expiresAt'] = expiry
    advice = suggest(reversed_gpu)
    if advice != dict(status='mismatch', reason='rank_rail_mismatch', leafStatus='different',
                      expiresAt=expiry, conflicts=[dict(host=1, group=1, expected=[2, 3], assigned=[3, 2],
                                                       gpuPositions=[1, 0])]):
        raise RuntimeError('expected the same two local pairs in rail order, bounded by the whole cohort')
    reorder_gpus(remote, advice['conflicts'][0]['gpuPositions'])
    expect(reversed_gpu, aligned)

    # The same four pairs are allocated, but to the wrong peer Pods on host two.
    swapped = deepcopy(request)
    a, b = [group['grants'][1] for group in swapped['groups']]
    for key in ('gpuPCI', 'gpuUUIDs', 'nicPCI', 'nicGUIDs'):
        a[key], b[key] = b[key], a[key]
    expect(swapped, dict(status='mismatch', reason='rail_set_mismatch', leafStatus='different', conflicts=[
        dict(host=1, group=0, expected=[0, 1], assigned=[2, 3]),
        dict(host=1, group=1, expected=[2, 3], assigned=[0, 1])]), 1)
    b['peerPodUIDs'] = ['retired']
    unknown(swapped, 'unverified_pods')  # A mismatch needs current evidence from every role.
    print('PASS: a correct host-wide allocation cannot hide swapped peers or reversed local ranks')
    check_rank_order(request)
    check_partition(request)
    check_grants(request)
    check_single(agent, request)
    check_evidence(agent, request)
    check_cli(request)


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument('agent', type=Path)
    parser.add_argument('--example', action='store_true', help='print one synthetic split-Pod request and exit')
    args = parser.parse_args()
    agent = args.agent.resolve(strict=True)
    data = example(agent)
    if args.example:
        print(json.dumps(data))
    else:
        check(agent, data)
