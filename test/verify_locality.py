"""Exercise the offline CLI with a real --pci-map report from synthetic sysfs."""

from copy import deepcopy
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import subprocess
import sys


COMMAND = [sys.executable, '-B', str(Path(__file__).resolve().parents[1] / 'scripts/compare-rails.py')]


def make_worker(report, index):
    snapshot = deepcopy(report)
    observed = (datetime.now(timezone.utc) - timedelta(seconds=5)).isoformat()
    instance = f'worker-{index}'
    records = []
    for pci, device in snapshot['devices'].items():
        if device['kind'] == 'gpu':
            device['uuid'] = device['uuid'].replace('GPU-00000000', f'GPU-{index:08x}')
            continue
        port = device['ports'][0]
        port['guid'] = f'{index * 100 + len(records) + 1:016x}'
        records.append(dict(pci=pci, number=1, guid=port['guid'], rail=port['rail'],
                            leaf='private-leaf-' + port['rail']))
    evidence = dict(instance=instance, authority='operator', generation='g1', fabric='lab',
                    observedAt=observed, expiresAt=snapshot['expiresAt'], ports=records)
    return dict(instance=instance, observedAt=observed, pciMap=snapshot, evidence=evidence)


def ib_port(worker, pci='0108:00:00.0'):
    return worker['pciMap']['devices'][pci]['ports'][0]


def bind_grant_ids(worker):
    grant, devices = worker['grant'], worker['pciMap']['devices']
    grant['gpuUUIDs'] = [devices[pci]['uuid'] for pci in grant['gpuPCI']]
    grant['nicGUIDs'] = [devices[pci]['ports'][0]['guid'] for pci in grant['nicPCI']]


def nccl_runtime():
    return dict(version='2.32.7', net='built-in-ib', crossNic=2, crossNicUnset=True,
                unmerged=True, singlePlaneVerified=True, loadedBuildVerified=True, xmlTagsAbsent=True)


def drop_extra_grants(workers):
    for worker in workers:
        worker['grant']['nicPCI'].pop()
        worker['grant']['nicGUIDs'].pop()


def check_worker_filters(bundle):
    # These are independent launch targets. Neither rank number nor list order is an identity.
    env = dict(os.environ, AGCO_TRIAL_WORKLOAD='job-a', AGCO_TRIAL_INSTANCE='worker-2',
               AGCO_TRIAL_POD_UID='pod-worker-2')
    env.pop('NCCL_IB_HCA', None)

    def select(arm, expected, *, request=bundle, launch=env, mode='--suggest-rail-ids'):
        result = subprocess.run(COMMAND + [mode, '--worker-filter', arm], text=True,
                                input=json.dumps(request), env=launch, capture_output=True, timeout=10)
        if expected is None:
            if result.returncode != 1 or result.stdout or result.stderr != 'worker filter withheld\n':
                raise RuntimeError('unusable trial produced a worker value or leaked identifiers')
        elif result.returncode != 0 or result.stdout != expected + '\n' or result.stderr:
            raise RuntimeError('wrong per-worker filter or unexpected output')

    for flags in (['--worker-filter', 'control', '--worker-filter', 'candidate'],
                  ['--worker-filter', 'private-identity']):
        bad = subprocess.run(COMMAND + ['--suggest-rail-ids', *flags], input=json.dumps(bundle),
                             env=env, text=True, capture_output=True, timeout=10)
        if bad.returncode != 2 or bad.stdout or 'private-identity' in bad.stderr:
            raise RuntimeError('conflicting arms or private identifiers passed argument validation')
    select('control', '=mlx5_ib6:1,mlx5_ib7:1')
    select('candidate', '=mlx5_ib6:1:0,mlx5_ib7:1:1')
    def select_plan(request, launch=env, *, withheld=False):
        output = subprocess.run(COMMAND + ['--suggest-rail-ids', '--worker-plan', 'candidate'],
                                text=True, input=json.dumps(request), env=launch, capture_output=True, timeout=10)
        if withheld:
            if output.returncode != 1 or output.stdout:
                raise RuntimeError('stale worker got a launch plan')
            return
        if output.returncode or output.stderr or 'worker-1' in output.stdout or 'private-leaf' in output.stdout:
            raise RuntimeError('missing or over-broad per-worker launch plan')
        plan = json.loads(output.stdout)
        if (plan['target']['podUID'] != launch['AGCO_TRIAL_POD_UID'] or
                plan['target']['instance'] != 'worker-2' or plan['hcaFilter'] != '=mlx5_ib6:1:0,mlx5_ib7:1:1'):
            raise RuntimeError('wrong plan after reordering or replacement')

    reverse = bundle | {'workers': bundle['workers'][::-1]}
    select_plan(bundle)
    select_plan(reverse)
    select('candidate', '=mlx5_ib6:1:0,mlx5_ib7:1:1', request=reverse)
    select('candidate', '=mlx5_ib7:1:0,mlx5_ib6:1:1', request=reverse,
           launch=env | {'AGCO_TRIAL_INSTANCE': 'worker-1', 'AGCO_TRIAL_POD_UID': 'pod-worker-1'})


    select('candidate', '=mlx5_ib6:1,mlx5_ib7:1', mode='--suggest-hcas')
    for key, value in [('NCCL_IB_HCA', '=mlx5_ib4:1'), ('NCCL_IB_HCA', ''),
                       ('AGCO_TRIAL_WORKLOAD', 'retired'), ('AGCO_TRIAL_INSTANCE', 'worker-10'),
                       ('AGCO_TRIAL_WORKLOAD', None), ('AGCO_TRIAL_INSTANCE', None),
                       ('AGCO_TRIAL_POD_UID', None), ('AGCO_TRIAL_POD_UID', 'pod-worker-1'),
                       ('AGCO_TRIAL_POD_UID', 'replacement')]:
        launch = env.copy()
        if value is None:
            del launch[key]
        else:
            launch[key] = value
        select('candidate', None, launch=launch)
    replacement = deepcopy(reverse)
    replacement['workers'][0]['grant']['podUID'] = 'pod-replacement'
    launch = env | {'AGCO_TRIAL_POD_UID': 'pod-replacement'}
    select('candidate', None, request=replacement, launch=launch)
    select_plan(replacement, launch, withheld=True)
    replacement['workers'][1]['grant']['peerPodUIDs'] = ['pod-replacement']
    select_plan(replacement, withheld=True)
    select_plan(replacement, launch)
    select('candidate', None, request=replacement)  # Original Pod UID must not be reused.
    select('candidate', '=mlx5_ib6:1:0,mlx5_ib7:1:1', request=replacement, launch=launch)
    for field, value in [('podUID', None), ('podUID', 'unknown'), ('podUID', 'bad/uid'),
                         ('peerPodUIDs', None), ('peerPodUIDs', ['pod-worker-1', 'pod-worker-2']),
                         ('expiresAt', '2020-01-01T00:00:00Z')]:
        broken = deepcopy(reverse)
        grant = broken['workers'][1]['grant']
        if value is None:
            del grant[field]
        else:
            grant[field] = value
        select('candidate', None, request=broken)
    duplicate = deepcopy(bundle)
    duplicate['workers'][0]['grant']['podUID'] = 'pod-worker-2'
    select('candidate', None, request=duplicate)
    stale = deepcopy(bundle)
    stale['workers'][0]['grant']['peerInstances'] = ['retired']
    select('candidate', None, request=stale)
    select('control', None, request=stale)
    unchanged = deepcopy(bundle)
    drop_extra_grants(unchanged['workers'])
    select('candidate', None, mode='--suggest-hcas', request=unchanged)


def synthetic_request(report, count=2):
    workers = [make_worker(report, index + 1) for index in range(count)]
    workers[1]['evidence']['ports'].reverse()
    request = dict(workload='job-a', fabric='lab', authority='operator', generation='g1',
                   requiredRails=['r0', 'r1'], workers=workers)

    for w in request['workers']:
        w['grant'] = dict(gpuPCI=['000c:00:00.0', '000b:00:00.0'],
                          nicPCI=['0107:00:00.0', '0108:00:00.0', '0101:00:00.0'],
                          hostNamesVerified=True, hcaFilterUnset=True,
                          authorized=True, reachable=True, capacityVerified=True,
                          instance=w['instance'], workload='job-a', observedAt=w['observedAt'],
                          podUID='pod-' + w['instance'],
                          peerInstances=[p['instance'] for p in request['workers'] if p is not w],
                          peerPodUIDs=['pod-' + p['instance'] for p in request['workers'] if p is not w],
                          expiresAt=w['pciMap']['expiresAt'])
        bind_grant_ids(w)
    return request


def placement_example(report):
    request = synthetic_request(report, 4)
    drop_extra_grants(request['workers'])
    for i, worker in enumerate(request['workers']):
        for key in ('authority', 'generation', 'fabric'):
            worker['grant'][key] = request[key]
        worker['grant']['nccl'] = nccl_runtime()
        if i in (1, 3):
            for port in worker['evidence']['ports']:
                port['leaf'] = 'private-leaf-alt-' + port['rail']
    return request


def check_placement(report, other_report, unused_swap):
    request = placement_example(report)

    def compare(data):
        result = subprocess.run(COMMAND + ['--placement-pairs'], input=json.dumps(data),
                                capture_output=True, text=True, timeout=10)
        if result.returncode or result.stderr:
            raise RuntimeError(f'placement comparison failed with exit {result.returncode}')
        if any(value in result.stdout for value in ('private-leaf', 'worker-', 'GPU-', ':00:00.0', 'mlx5', 'hcaFilter')):
            raise RuntimeError('placement output must contain only anonymous comparisons')
        return json.loads(result.stdout)

    response = compare(request)
    if response['status'] != 'different' or response['placement'] != {
            'status': 'candidate', 'same': [[0, 2], [1, 3]],
            'different': [[0, 1], [0, 3], [1, 2], [2, 3]]}:
        raise RuntimeError('expected six anonymous two-worker comparisons, not a four-worker run')

    # Report indexes are local to the request, not machine identities.
    workers = request['workers']
    ordered = request | {'workers': [workers[i] for i in (0, 2, 3, 1)]}
    if compare(ordered)['placement']['same'] != [[0, 1], [2, 3]]:
        raise RuntimeError('pair membership changed when workers were reordered')
    # Preserve the ordinary match gate even if placement analysis is possible.
    suggestion = json.loads(subprocess.check_output(COMMAND + ['--suggest-hcas'], input=json.dumps(request),
                                                    text=True, timeout=10))
    if suggestion['trial']['status'] != 'withheld' or 'placement' in suggestion:
        raise RuntimeError('cross-leaf comparison must never authorize an HCA filter')

    def withheld(data, case):
        result = compare(data)['placement']
        if result['status'] != 'withheld' or 'same' in result or 'different' in result:
            raise RuntimeError(f'placement pairs not withheld for {case}')

    for key in ('authority', 'generation', 'fabric'):
        changed = deepcopy(request)
        grant = changed['workers'][2]['grant']
        grant[key] = 'other-scope'
        withheld(changed, 'mismatched grant ' + key)
        del grant[key]
        withheld(changed, 'missing grant ' + key)

    broken = deepcopy(request)
    broken['workers'][2]['grant']['reachable'] = False
    withheld(broken, 'unreachable peer')

    replaced = deepcopy(request)
    replaced['workers'][3]['grant']['podUID'] = 'pod-replacement'
    withheld(replaced, 'replaced Pod')

    # Even if all leaves match within each pair, different layouts or
    # different grants would change more than the placement variable.
    for layout in (other_report, unused_swap):
        changed = deepcopy(request)
        changed['workers'][2] = placement_example(layout)['workers'][2]
        if compare(changed)['status'] != 'different':
            raise RuntimeError('wiring control must be valid on its own')
        withheld(changed, 'swapped PCI-to-rail layout')
    for value in (None, '100 Gb/sec (4X EDR)'):
        changed = deepcopy(request)
        port = ib_port(changed['workers'][0])
        if value is None:
            del port['rate']
        else:
            port['rate'] = value
        withheld(changed, 'unknown or unequal rate on a required port')
    for value in ('unknown', '0 Gb/sec', '400 GB/s', '400 Gb/sec (4X UNKNOWN)', '400 Gb/sec (4X HDR)'):
        changed = deepcopy(request)
        for worker in changed['workers']:
            ib_port(worker)['rate'] = value
        withheld(changed, 'equal invalid link rates')
    changed = deepcopy(request)
    changed['workers'][0]['grant']['nicPCI'].append('0101:00:00.0')
    bind_grant_ids(changed['workers'][0])
    withheld(changed, 'additional granted adapter')
    changed = deepcopy(request)
    changed['workers'][3]['grant']['gpuPCI'].reverse()
    bind_grant_ids(changed['workers'][3])
    withheld(changed, 'changed GPU order')
    changed = deepcopy(request)
    changed['workers'][0]['grant']['nccl']['crossNic'] = 0
    withheld(changed, 'changed transport policy')

    partial = deepcopy(request)
    for i in (1, 3):
        next(p for p in partial['workers'][i]['evidence']['ports'] if p['rail'] == 'r0')['leaf'] = 'private-leaf-r0'
    withheld(partial, 'one common leaf between groups')
    shared = deepcopy(request)
    for worker in shared['workers']:
        ports = worker['evidence']['ports']
        next(p for p in ports if p['rail'] == 'r1')['leaf'] = next(p['leaf'] for p in ports if p['rail'] == 'r0')
    withheld(shared, 'one first switch for multiple rails')
    changed = deepcopy(request)
    ib_port(changed['workers'][1])['adapter'] = 'mlx5_ib25'
    withheld(changed, 'changed local HCA layout')

    for section, field, value in [('grant', 'peerInstances', ['worker-1']),
                                  ('grant', 'capacityVerified', False),
                                  ('grant', 'expiresAt', workers[0]['observedAt']),
                                  ('evidence', 'generation', 'g2'),
                                  ('evidence', 'ports', []),
                                  ('pciMap', 'profileMatched', False)]:
        changed = deepcopy(request)
        changed['workers'][2][section][field] = value
        withheld(changed, field)
    down = deepcopy(request)
    ib_port(down['workers'][0])['state'] = '1: DOWN'
    withheld(down, 'down link')
    one_group = deepcopy(request)
    for w in one_group['workers']:
        for p in w['evidence']['ports']:
            p['leaf'] = 'private-leaf-' + p['rail']
    withheld(one_group, 'one group')
    withheld(request | {'workers': workers[:3]}, 'three workers')


def check_comparison(report, other_report, example):
    request = synthetic_request(report)
    a, b = request['workers']
    switched = make_worker(other_report, 2)
    switched['grant'] = deepcopy(b['grant'])
    switched['grant']['nccl'] = nccl_runtime()
    if example:
        a['grant']['nccl'] = nccl_runtime()
        request['workers'][1] = switched
        print(json.dumps(request))
        return

    def compare(status, suggest=False, tag_rails=False, require_reduction=False, **changes):
        cmd = COMMAND + (['--suggest-rail-ids'] if tag_rails else ['--suggest-hcas'] if suggest else [])
        if require_reduction:
            cmd.append('--require-reduction')
        result = subprocess.run(cmd, input=json.dumps(request | changes),
                                capture_output=True, text=True, timeout=10)
        if result.returncode or result.stderr:
            raise RuntimeError(f'comparison failed with exit {result.returncode}')
        response = json.loads(result.stdout)
        if any(marker in result.stdout for marker in ('private-leaf', 'worker-', 'GPU-', ':00:00.0')):
            raise RuntimeError('comparison output leaked identity data')
        if response['status'] != status:
            raise RuntimeError(f'wrong comparison status: expected {status}')
        return response

    if 'trial' in compare('match'):
        raise RuntimeError('unexpected opt-in plan')
    c = make_worker(report, 3)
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
                         ('observedAt', future), ('fabric', 'other')]:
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
    ib_port(down)['state'] = '1: DOWN'
    down_verdict = {'status': 'ineligible', 'reason': 'required_port_down'}
    if compare('ineligible', workers=[a, down]) != down_verdict:
        raise RuntimeError('down link with complete evidence changed the ordinary report')
    compare('match', workers=[a, down], requiredRails=['r1'])
    incomplete = compare('ineligible', workers=[a, c, down])
    if incomplete.get('evidence') != {'status': 'unknown', 'reason': 'missing_leaf'}:
        raise RuntimeError('a known down port masked missing leaf evidence')
    for value in [None, '3: ARMED', '']:
        invalid = deepcopy(b)
        ib_port(invalid)['state'] = value
        compare('unknown', workers=[a, invalid])

    # Fail closed for malformed input without reflecting the source in logs.
    malformed = deepcopy(request)
    malformed['workers'][0]['evidence']['ports'] = None
    for raw in ('{"private-leaf":', 'null', '{"workers":[]}', '{"private-leaf":1,"private-leaf":2}',
                '{"fabric":"wrong",' + json.dumps(request)[1:], '[]' * 200, json.dumps(malformed)):
        result = subprocess.run(COMMAND, input=raw, capture_output=True, text=True, timeout=10)
        if result.returncode != 2 or result.stdout or result.stderr != 'invalid comparison input\n':
            raise RuntimeError('malformed input was accepted or leaked diagnostics')

    # The leaf failure can be on the down worker itself or on a peer.
    withheld = {'status': 'withheld', 'reason': 'no_verified_match'}
    expired = deepcopy(b)
    expired['evidence']['expiresAt'] = past
    if compare('unknown', suggest=True, workers=[a, expired]) != {
            'status': 'unknown', 'reason': 'invalid_window', 'trial': withheld}:
        raise RuntimeError('expired leaves with active ports must not authorize a trial')
    ib_port(expired)['state'] = '1: DOWN'
    missing_expiry = deepcopy(down)
    del missing_expiry['evidence']['expiresAt']
    for pair, reason in [([malformed['workers'][0], down], 'invalid_evidence_join'),
                         ([a, expired], 'invalid_window'), ([a, missing_expiry], 'invalid_window')]:
        result = compare('ineligible', suggest=True, workers=pair)
        if result != down_verdict | {'evidence': {'status': 'unknown', 'reason': reason}, 'trial': withheld}:
            raise RuntimeError(f'{reason} changed a known down link or allowed a filter')

    # A DOWN bit alone is not proof: both guest clocks and the port identity matter.
    expired_map = deepcopy(down)
    expired_map['pciMap']['expiresAt'] = past
    bad_port = deepcopy(down)
    ib_port(bad_port)['guid'] = '0' * 16
    for peer in (down | {'observedAt': old}, expired_map, bad_port):
        if compare('unknown', suggest=True, workers=[a, peer])['trial'] != withheld:
            raise RuntimeError('unverified guest port allowed a filter')
    compare('unknown', requiredRails='r0')
    for field, value in [('layer', 'Ethernet'), ('number', True), ('guid', '0' * 16),
                         ('adapter', 'mlx5_ib6'), ('rail', 'r1')]:
        bad = deepcopy(b)
        ib_port(bad)[field] = value
        compare('unknown', workers=[a, bad])

    # A quiet rail is not a counter that was missing, reset or captured on a replacement.
    measured = deepcopy(a)
    before = measured['before'] = deepcopy(a)
    before.pop('evidence')
    before['observedAt'] = (datetime.fromisoformat(a['observedAt']) - timedelta(seconds=2)).isoformat()
    port = ib_port(before)
    port['txBytes'] = 8
    port['rxBytes'] = 56
    delta = compare('match', workers=[measured, b])['traffic']
    if delta != [{'intervalSeconds': 2, 'rails': [{'txBytes': 60, 'rxBytes': 20},
                                                 {'txBytes': 0, 'rxBytes': 0}]}, None]:
        raise RuntimeError('counter units, rail order or missing peer changed')
    for bad in [{'txBytes': 100}, {'rxBytes': None}, {'txBytes': False},
                {'guid': '1111111111111111'}, {'state': '1: DOWN'}]:
        broken = deepcopy(measured)
        ib_port(broken['before']).update(bad)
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
    for value in ['', None, 'not-a-gpu', a['pciMap']['devices']['000c:00:00.0']['uuid'].upper()]:
        bad = deepcopy(b)
        bad['pciMap']['devices']['000c:00:00.0']['uuid'] = value
        compare('unknown', workers=[a, bad], suggest=True)
    for rail in ['R_1', 'r.1', 'r0-', 'x' * 64]:
        if compare('unknown', requiredRails=[rail])['reason'] != 'invalid_required_rails':
            raise RuntimeError('noncanonical rail accepted')
    for field, value in [('authorized', False), ('reachable', False), ('capacityVerified', None),
                         ('workload', 'other'), ('instance', 'replacement'), ('observedAt', future),
                         ('expiresAt', past), ('hcaFilterUnset', False), ('hostNamesVerified', False),
                         ('nicPCI', 'bad'), ('gpuUUIDs', []), ('nicGUIDs', ['bad'])]:
        bad = deepcopy(b)
        bad['grant'][field] = value
        if compare('match', workers=[a, bad], suggest=True)['trial']['status'] != 'withheld':
            raise RuntimeError(f'unsafe grant accepted for {field}')
    short = deepcopy(b)
    short['grant']['expiresAt'] = future
    plan = compare('match', workers=[a, short], suggest=True)
    if plan['expiresAt'] != future or plan['trial']['status'] != 'candidate':
        raise RuntimeError('filter lifetime must be bounded by the grant')
    fewer = deepcopy(b)
    for field in ('gpuPCI', 'gpuUUIDs'):
        fewer['grant'][field].pop()
    unsafe = deepcopy(b)
    ib_port(unsafe)['adapter'] = 'bad.name.' * 3
    for peer in (fewer, unsafe):
        if compare('match', workers=[a, peer], suggest=True)['trial']['status'] != 'withheld':
            raise RuntimeError('unsafe HCA or asymmetric GPU count produced a filter')
    # Replacing only one peer invalidates the other worker's reachability attestation.
    replacement = deepcopy(b)
    for scope in (replacement, replacement['grant'], replacement['evidence']):
        scope['instance'] = 'replacement'
    if compare('match', workers=[a, replacement], suggest=True)['trial']['status'] != 'withheld':
        raise RuntimeError('reachability for a different peer set authorized a trial')
    refreshed = deepcopy(a)
    refreshed['grant']['peerInstances'] = ['replacement']
    if compare('match', workers=[replacement, refreshed], suggest=True)['trial']['status'] != 'candidate':
        raise RuntimeError('fresh symmetric reachability was not recognized')
    for field, value in [('peerInstances', [a['instance'], a['instance']]),
                         ('peerInstances', [b['instance']]), ('reachable', None),
                         ('authorized', None), ('hostNamesVerified', None), ('hcaFilterUnset', None),
                         ('capacityVerified', None), ('peerInstances', None),
                         ('gpuPCI', ['000c:00:00.0'] * 2), ('nicPCI', ['000c:00:00.0'])]:
        bad = deepcopy(b)
        if value is None:
            del bad['grant'][field]
        else:
            bad['grant'][field] = value
        if compare('match', workers=[a, bad], suggest=True)['trial']['status'] != 'withheld':
            raise RuntimeError(f'grant guard failed for {field}')
    for flags in (['--worker-filter', 'candidate'], ['--suggest-hcas', '--worker-filter', 'control'],
                  ['--placement-pairs', '--worker-plan', 'control'], ['--placement-pairs', '--suggest-hcas'],
                  ['--placement-pairs', '--suggest-rail-ids'], ['--placement-pairs', '--compare-cross-nic'],
                  ['--require-reduction'], ['--suggest-hcas', '--suggest-rail-ids'],
                  ['--suggest-rail-ids', '--require-reduction']):
        invalid_mode = subprocess.run(COMMAND + flags, input=json.dumps(request),
                                      capture_output=True, text=True, timeout=10)
        if invalid_mode.returncode != 2 or invalid_mode.stdout:
            raise RuntimeError('incompatible trial flags must fail before producing a recommendation')

    # Same authorized adapters in control and treatment. Only the rail tags differ.
    same_set = deepcopy([a, b])
    drop_extra_grants(same_set)
    if compare('match', suggest=True, workers=same_set)['trial'] != candidate:
        raise RuntimeError('the existing explicit filter mode must preserve an exact granted list')
    if compare('match', suggest=True, require_reduction=True)['trial'] != candidate:
        raise RuntimeError('active extra grant should make the subset test useful')
    simple = compare('match', suggest=True, require_reduction=True, workers=same_set)['trial']
    if simple != {'status': 'withheld', 'reason': 'no_active_hca_excluded'}:
        raise RuntimeError('unchanged allowed set is not a pruning experiment')
    for worker in same_set:
        worker['grant']['nccl'] = nccl_runtime()
    ib_port(same_set[1])['adapter'] = 'mlx5_10'
    ib_port(same_set[1], '0107:00:00.0')['adapter'] = 'mlx5_1'
    tagged = compare('match', tag_rails=True, workers=same_set)['trial']
    if tagged != {'status': 'candidate', 'workers': [
            {'controlHcaFilter': '=mlx5_ib7:1,mlx5_ib6:1', 'hcaFilter': '=mlx5_ib7:1:0,mlx5_ib6:1:1'},
            {'controlHcaFilter': '=mlx5_10:1,mlx5_1:1', 'hcaFilter': '=mlx5_10:1:0,mlx5_1:1:1'}]}:
        raise RuntimeError('rail identities must follow the verified join, not the local HCA name')
    for field, value in [('loadedBuildVerified', False), ('xmlTagsAbsent', False),
                         ('loadedBuildVerified', None), ('xmlTagsAbsent', None), ('version', '2.30.4'), ('version', '2.32.3'), ('version', '2.32.8'),
                         ('net', 'plugin'), ('singlePlaneVerified', False), ('unmerged', 1),
                         ('crossNic', 1), ('crossNic', 0), ('crossNic', False), ('crossNic', None)]:
        invalid = deepcopy(same_set)
        if value is None:
            invalid[1]['grant']['nccl'].pop(field)
        else:
            invalid[1]['grant']['nccl'][field] = value
        refusal = compare('match', tag_rails=True, workers=invalid)['trial']
        if refusal != {'status': 'withheld', 'reason': 'unverified_nccl_rail_support'}:
            raise RuntimeError(f'unsafe rail assignment accepted: {field}')
    if compare('match', tag_rails=True)['trial']['status'] != 'withheld':
        raise RuntimeError('missing NCCL attestations did not prevent rail assignment')
    for version in ('2.32.3', '2.32.6', '2.32.7'):
        for worker in same_set:
            worker['grant']['nccl'].update(version=version, crossNic=0)
        if compare('match', tag_rails=True, workers=same_set)['trial'] != tagged:
            raise RuntimeError('matching supported workers lost rail identity')
    single = deepcopy(same_set)
    for worker in single:
        worker['grant']['gpuPCI'].pop()
        worker['grant']['gpuUUIDs'].pop()
    if compare('match', tag_rails=True, workers=single, requiredRails=['r0'])['trial']['status'] != 'withheld':
        raise RuntimeError('a single rail cannot demonstrate rail alignment')
    # PCI-to-rail permutations across hosts must not reorder rail identity.
    first = deepcopy(a)
    first['grant']['nccl'] = nccl_runtime()
    check_worker_filters(request | {'workers': [first, switched]})
    swap = compare('match', tag_rails=True, workers=[first, switched])['trial']
    if swap['workers'][1] != {'controlHcaFilter': '=mlx5_ib6:1,mlx5_ib7:1',
                              'hcaFilter': '=mlx5_ib6:1:0,mlx5_ib7:1:1'}:
        raise RuntimeError('rail tags followed the PCI slot instead of the trusted port mapping')
    stale_peer = deepcopy(switched)
    stale_peer['evidence']['generation'] = 'old'
    different_peer = deepcopy(switched)
    next(p for p in different_peer['evidence']['ports'] if p['rail'] == 'r0')['leaf'] = 'other'
    down_peer = deepcopy(switched)
    ib_port(down_peer)['state'] = '1: DOWN'
    for status, peer in [('different', different_peer), ('ineligible', down_peer), ('unknown', stale_peer)]:
        if compare(status, tag_rails=True, workers=[first, peer])['trial']['status'] != 'withheld':
            raise RuntimeError('invalid comparison authorized a rail identity experiment')
    # The full-node control already grants all eight local HCAs. Use an independent
    # literal for the reversed layout; never derive expected IDs from the planner.
    full = deepcopy([first, switched])
    for worker in full:
        grant, devices = worker['grant'], worker['pciMap']['devices']
        for kind in ('gpu', 'nic'):
            grant[kind + 'PCI'] = [pci for pci, d in devices.items()
                                   if d['kind'] == ('ib' if kind == 'nic' else 'gpu')]
        bind_grant_ids(worker)
    all_rails = [f'r{i}' for i in range(8)]
    if compare('match', suggest=True, require_reduction=True, workers=full, requiredRails=all_rails)['trial'] != {
            'status': 'withheld', 'reason': 'no_active_hca_excluded'}:
        raise RuntimeError('a full-node filter alone should not change eligibility')
    tagged = compare('match', tag_rails=True, workers=full, requiredRails=all_rails)['trial']
    if tagged['workers'][1]['hcaFilter'] != ('=mlx5_ib6:1:0,mlx5_ib7:1:1,mlx5_ib5:1:2,mlx5_ib4:1:3,'
                                             'mlx5_ib3:1:4,mlx5_ib2:1:5,mlx5_ib1:1:6,mlx5_ib0:1:7'):
        raise RuntimeError('mismatched full-node rail IDs')
    full[1]['grant']['peerInstances'] = ['a-retired-node']
    if compare('match', tag_rails=True, workers=full, requiredRails=all_rails)['trial']['status'] != 'withheld':
        raise RuntimeError('replaced peer authorized a full-node rail trial')
    print('PASS: AGCO required rails, counter intervals, local grants and tagged rail controls')
