"""Rehearse a four-run pairing contrast through the operator and worker CLIs."""

import argparse
from copy import deepcopy
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import runpy
import shutil
from tempfile import TemporaryDirectory

from verify_locality import bind_grant_ids, drop_extra_grants


trial = runpy.run_path(str(Path(__file__).with_name('verify-trial.py')))
PLANNER, TRIAL, call, target = (trial[k] for k in ('PLANNER', 'TRIAL', 'call', 'target'))
SELECT = PLANNER + ['--fixed-port-pairing', '--worker-plan']
LAUNCH = PLANNER + ['--fixed-port-pairing', '--launch-id']
edited = trial['edited']


def launch_id(data, env, arm):
    result = call(LAUNCH + [arm], env, data=data)
    if result.stderr or not re.fullmatch(r'[0-9a-f]{64}:[0-9a-f]{64}\n', result.stdout):
        raise RuntimeError('expected just the common pair of plan fingerprints')
    return result.stdout.strip()


def example(agent, env):
    request = json.loads(call(trial['PYTHON'] + [trial['ROOT'] / 'test/verify-reporting.py',
                                               agent, '--example'], env).stdout)
    drop_extra_grants(request['workers'])
    for w in request['workers']:
        for key in ('authority', 'fabric', 'generation'):
            w['grant'][key] = request[key]
    request['pairing'] = dict(focusPodUID='pod-worker-1', rail='r0')
    return request


def check_planner(request, env):
    call(PLANNER + ['--compare', '--help'], env)  # existing cross-NIC abbreviation
    first, second = request['workers']
    for worker, focus, port in [(first, True, '=mlx5_ib7:1'), (second, False, '=mlx5_ib6:1')]:
        job = env | target(worker)
        result = call(SELECT + ['control'], job, data=request)
        plan = json.loads(result.stdout)
        if (plan['mode'] != 'pairing-control' or plan['pairing'] != dict(
                focus=focus, railIndex=0, gpuOrder=['000c:00:00.0', '000b:00:00.0'])
                or plan['hcaFilter'] != port or plan['target']['podUID'] != job['AGCO_TRIAL_POD_UID']
                or len(plan['nics']) != 2 or len(plan['gpus']) != 2 or result.stderr):
            raise RuntimeError('expected both granted pairs and one exact port on the selected rail')
        other = second if focus else first
        if other['instance'] in result.stdout or 'private-leaf' in result.stdout:
            raise RuntimeError('plan exposed another worker or the fabric map')
        reversed_request = request | {'workers': [second, first]}
        reordered = json.loads(call(SELECT + ['control'], job, data=reversed_request).stdout)
        if any(reordered[k] != plan[k] for k in plan if k != 'cohort'):
            raise RuntimeError('worker order changed the selection')
        paired = json.loads(call(SELECT + ['candidate'], job, data=request).stdout)
        if paired != plan | {'mode': 'pairing-candidate'}:
            raise RuntimeError('the paired arm changed an endpoint grant')
    print('PASS: opposite local HCA orders, same rail, one selected worker')

    def rejected(data, changes=None, *, status='unknown', reason=None):
        result = call(SELECT + ['control'], env | target(first) | (changes or {}), 1, data)
        report = json.loads(result.stderr)
        if (result.stdout or report.keys() != {'status', 'reason'} or report['status'] != status
                or not re.fullmatch('[a-z_]+', report['reason']) or reason and report['reason'] != reason):
            raise RuntimeError('unexpected public rejection output')

    rejected(request | {'fabric': 'other'}, status='ineligible', reason='outside_fabric')
    old = deepcopy(request)
    old['workers'][0]['observedAt'] = '2020-01-01T00:00:00Z'
    rejected(old, reason='stale_capture')
    down = deepcopy(request)
    down['workers'][0]['pciMap']['devices']['0107:00:00.0']['ports'][0]['state'] = '1: DOWN'
    rejected(down, status='ineligible', reason='required_port_down')
    withheld = call(LAUNCH + ['candidate'], env, 1, down)
    if withheld.stdout or json.loads(withheld.stderr)['status'] != 'ineligible':
        raise RuntimeError('launch ID issued despite an unavailable rail')
    down['workers'][1]['evidence']['ports'] = None
    malformed = call(LAUNCH + ['candidate'], env, 2, down)
    if malformed.stdout or malformed.stderr != 'invalid pairing input\n':
        raise RuntimeError('malformed leaf evidence exposed data or yielded a launch ID')
    call(PLANNER + ['--suggest-hcas', '--launch-id', 'control'], env, 2, request)
    for name in ('NCCL_CROSS_NIC', 'NCCL_IB_HCA', 'NCCL_TESTS_DEVICE'):
        rejected(request, {name: ''})
    for option in (['--worker-filter', 'candidate'], [], ['--worker-plan', 'control', '--require-reduction']):
        call(PLANNER + ['--fixed-port-pairing', *option], env | target(first), 2, request)
    rejected(request | {'pairing': request['pairing'] | {'rail': 'r2'}})
    rejected(request | {'pairing': request['pairing'] | {'focusPodUID': 'missing'}})
    for change in ({'authorized': False}, {'generation': 'other'}, {'podUID': 'retired'}, {'hcaFilterUnset': False},
                   {'nccl': second['grant']['nccl'] | {'crossNicUnset': False}}):
        invalid = deepcopy(request)
        invalid['workers'][1]['grant'].update(change)
        rejected(invalid)
    # A replacement with all peer references updated is valid, but not for the old target.
    replacement = deepcopy(request)
    replacement['pairing']['focusPodUID'] = replacement['workers'][0]['grant']['podUID'] = 'replacement'
    replacement['workers'][1]['grant']['peerPodUIDs'] = ['replacement']
    rejected(replacement)
    call(SELECT + ['control'], env | target(replacement['workers'][0]), data=replacement)
    unequal = deepcopy(request)
    # This NIC is idle on the requested arm. It still participates in the other half of the crossover.
    unequal['workers'][1]['pciMap']['devices']['0108:00:00.0']['ports'][0]['rate'] = '200 Gb/sec'
    rejected(unequal)
    nonlocal_nic = deepcopy(request)
    peer = nonlocal_nic['workers'][1]
    peer['grant']['nicPCI'][1] = '0101:00:00.0'
    bind_grant_ids(peer)
    rejected(nonlocal_nic)
    for key in ('leaf', 'guid'):
        different = deepcopy(request)
        port = next(p for p in different['workers'][1]['evidence']['ports'] if p['rail'] == 'r1')
        port[key] = 'different'
        rejected(different, status='different' if key == 'leaf' else 'unknown')
    # These are otherwise valid complete assignments, but only r2 shares
    # the same XML CPU as r0. r4 also changes the CPU domain of the GPU.
    for rail, gpu, nic in [('r2', '000a', '0106'), ('r4', '0008', '0104')]:
        changed = deepcopy(request)
        changed['requiredRails'][1] = rail
        for i, w in enumerate(changed['workers']):
            w['grant']['gpuPCI'][1 - i] = gpu + ':00:00.0'
            w['grant']['nicPCI'][i] = nic + ':00:00.0'
            bind_grant_ids(w)
        if rail == 'r2':
            call(SELECT + ['candidate'], env | target(first), data=changed)
        else:
            rejected(changed)
    print('PASS: both rails, live targets, operator scope, identical link rates and no overrides required')


def fixture_probe(root):
    return trial['executable'](root / 'agco-access-probe', '''import os, sys
from pathlib import Path
expected = [
    '2 0 000c:00:00.0 GPU-00000001-0000-4000-8000-000000000008 0108:00:00.0 mlx5_ib7 1 000000000000006c',
    '2 1 000b:00:00.0 GPU-00000001-0000-4000-8000-000000000007 0107:00:00.0 mlx5_ib6 1 000000000000006b',
]
if os.getenv('WORKER_FIXTURE') == '2':
    expected = [s.replace('GPU-00000001', 'GPU-00000002').replace('006c', '00d0').replace('006b', '00cf')
                for s in expected]
if 'PXN_HCA' in os.environ:
    chosen = {'7': 0, '6': 1}[os.environ['PXN_HCA']]
    active = expected[chosen].split(' ', 4)[4]
    expected = [s.rsplit(' ', 4)[0] + ' ' + active for s in expected]
assert os.getenv('CUDA_VISIBLE_DEVICES') == '7,6'
assert 'NCCL_TESTS_DEVICE' not in os.environ
ordinal = expected.index(sys.stdin.read().removesuffix(chr(10)))
Path(__file__).with_name('checked-' + str(ordinal)).touch()
if ordinal == 1 and os.getenv('DENIED'):
    sys.exit(17)
print(os.getenv('RESPONSE', 'agco-access-v1 ok'))
''')


def fixture_agent(folder, worker):
    snapshot = deepcopy(worker['pciMap'])
    for field in ('fabric', 'railProfile', 'expiresAt'):
        del snapshot[field]
    for device in snapshot['devices'].values():
        for port in device.get('ports', []):
            del port['rail']
    (folder / 'snapshot.json').write_text(json.dumps(snapshot))
    return trial['executable'](folder / 'agent', '''import json, os
from pathlib import Path
root = Path(__file__).parent
snapshot = json.loads((root / 'snapshot.json').read_text())
if (root / 'completed').exists():
    port = snapshot['devices']['010' + str(1 + int(os.environ['FIXTURE_PORT'])) + ':00:00.0']['ports'][0]
    port['txBytes'] += 80000
    port['rxBytes'] += 76000
print(json.dumps(snapshot))
''')


def check_worker(root, request, env):
    worker = request['workers'][0]
    job = env | trial['rank_env'](worker, 0, 2) | {'OMPI_COMM_WORLD_LOCAL_SIZE': '1', 'CUDA_VISIBLE_DEVICES': '7,6'}
    plan = root / 'plan.json'
    plan.write_text(call(SELECT + ['control'], job, data=request).stdout)
    (root / 'snapshot.json').write_text(json.dumps(worker['pciMap']))
    agent = trial['executable'](root / 'agent', '''from pathlib import Path
print(Path(__file__).with_name('snapshot.json').read_text())
''')
    binary = trial['executable'](root / 'all_reduce_perf', '''from pathlib import Path
Path(__file__).with_name('launched').touch()
''')
    probe = fixture_probe(root)
    cmd = ['pairing-control', '--plan', plan, '--output', root / 'preflight', '--agent', agent, '--binary', binary]
    shared = launch_id(request, env, 'control')
    cmd.extend(['--launch-id', shared])
    check = TRIAL + ['check', *cmd, '--access-probe', probe]
    call(check, job)
    if not all((root / f'checked-{ordinal}').exists() for ordinal in (0, 1)):
        raise RuntimeError('preflight must verify both ordinal and device pairs inside this worker')
    call(TRIAL + ['check', *cmd], job, 1)
    call(TRIAL + ['check', *cmd[:-2], '--access-probe', probe], job, 1)
    # Both plans are individually valid for this target and attempt. Only
    # one can be used for the common choice that the launcher distributed.
    for choice in ({'rail': 'r1'}, {'focusPodUID': 'pod-worker-2'}):
        other = request | {'pairing': request['pairing'] | choice}
        plan.write_text(call(SELECT + ['control'], job, data=other).stdout)
        for action in ('check', 'run'):
            bad = call(TRIAL + [action, *cmd, '--access-probe', probe], job, 1)
            if bad.stdout or bad.stderr != 'benchmark withheld: wrong_pairing_launch\n':
                raise RuntimeError('wrong common launch not withheld before the benchmark')
    plan.write_text(call(SELECT + ['control'], job, data=request).stdout)
    print('PASS: two otherwise valid plans for different rails or roles cannot share a launch')
    for change in ({'NCCL_TESTS_DEVICE': ''}, {'NCCL_NET_GDR_LEVEL': 'SYS'}, {'NCCL_GRAPH_FILE': 'private'},
                   {'NCCL_CROSS_NIC': '2'}, {'NCCL_IB_HCA': ''}, {'CUDA_VISIBLE_DEVICES': '6,7'},
                   {'DENIED': 'true'}, {'RESPONSE': 'private-failure'}, {'OMPI_COMM_WORLD_LOCAL_SIZE': '2'}):
        result = call(check, job | change, 1)
        if result.stdout or 'private' in result.stderr:
            raise RuntimeError('preflight exposed a private value')
    call(TRIAL + ['run', *cmd, '--access-probe', probe], job | {'DENIED': 'true'}, 1)
    original = json.loads(plan.read_text())
    for pairing in ({'focus': 1}, {'railIndex': False}, {'gpuOrder': original['pairing']['gpuOrder'][:1]}):
        plan.write_text(json.dumps(original | {'pairing': original['pairing'] | pairing}))
        call(check, job, 1)
    for field, bad in [('hcaFilter', '=mlx5_ib6:1'), ('crossNic', 0), ('linkRate', 'private'),
                       ('expiresAt', '2020-01-01T00:00:00Z')]:
        plan.write_text(json.dumps(original | {field: bad}))
        call(check, job, 1)
    plan.write_text(json.dumps(original))
    if (root / 'launched').exists() or (root / 'preflight').exists():
        raise RuntimeError('preflight or a denied worker launched a benchmark')
    print('PASS: both assigned pairs checked before launch in the original CUDA view')

    # This stand-in emits no benchmark result. Exercise only the recorded
    # launch setup; the block replay separately rejects a changed digest.
    def setup(name, launch):
        dest = root / name
        options = cmd.copy()
        options[options.index('--output') + 1] = dest
        call(TRIAL + ['run', *options, '--access-probe', probe], launch)
        return json.loads((dest / 'rank-0/record.json').read_text())['setupSha256']

    original_setup = setup('ordinary', job)
    if setup('another-loader', job | {'LD_LIBRARY_PATH': str(root / 'unused')}) == original_setup:
        raise RuntimeError('changed loader environment was invisible to replay')
    affinity = os.sched_getaffinity(0)
    if len(affinity) > 1:
        try:
            os.sched_setaffinity(0, {min(affinity)})
            if setup('one-cpu', job) == original_setup:
                raise RuntimeError('changed CPU affinity was invisible to replay')
        finally:
            os.sched_setaffinity(0, affinity)
        print('PASS: changed loader environment and CPU mask change the pairing setup digest')
    else:
        print('SKIP: only one CPU available for the affinity control')


def capture_run(root, number, template, env, rail, arm, scale, fixture):
    # The two hosts expose opposite network orders for the same two rails.
    # Hold both verbs ports and the second host's GPU fixed within each pair.
    trial_dir = root / 'block' / f'run-{number}'
    trial_dir.mkdir(parents=True)
    request = deepcopy(template)
    workers = request['workers']
    request['pairing']['rail'] = f'r{rail}'
    now = datetime.now(timezone.utc).isoformat()
    for w in workers:
        w['observedAt'] = w['grant']['observedAt'] = now
        w['grant']['workload'] = request['workload'] = f'private-attempt-{number}'
    if number % 2:
        request['workers'] = workers[::-1]
    (trial_dir / 'cohort.json').write_text(json.dumps(request))
    shared = launch_id(request, env, arm)
    ports = [7 - rail, 6 + rail]
    cuda = [rail if arm == 'candidate' else 1 - rail, 1 - rail]
    gpus = [['000c:00:00.0', '000b:00:00.0'][i] for i in cuda]
    reported = trial['sample_output'](gpus, time_scale=scale)
    for rank in (0, 1):
        labels = f'on worker-{rank:03} device  '
        reported = reported.replace(labels + '0', labels + str(cuda[rank]))
    jobs, outputs = [], []
    for rank, worker in enumerate(workers):
        folder = root / f'tools-{number}-{rank}'
        folder.mkdir()
        result = trial_dir / ('left' if rank == number % 2 else 'right')
        outputs.append(result)
        job = env | trial['rank_env'](worker, rank, 2) | dict(
            OMPI_COMM_WORLD_LOCAL_RANK='0', OMPI_COMM_WORLD_LOCAL_SIZE='1', CUDA_VISIBLE_DEVICES='7,6',
            WORKER_FIXTURE=str(rank + 1), FIXTURE_WORLD=str(trial_dir), FIXTURE_PORT=str(ports[rank]))
        plan = folder / 'plan.json'
        plan.write_text(call(SELECT + [arm], job, data=request).stdout)
        agent = fixture_agent(folder, worker)
        probe = folder / 'agco-access-probe'
        shutil.copy2(fixture or root / 'agco-access-probe', probe)
        adapter = f'mlx5_ib{ports[rank]}:1'
        expected = '=' + adapter
        peer = 1 - rank
        gdr = rank == 1 or arm == 'candidate'
        local, remote = f'{rank}[{7 - cuda[rank]}]', f'{peer}[{7 - cuda[peer]}]'
        log = trial['sample_log'](rank, 2, gpus[rank], expected, [adapter], [
            'Loading topology file ' + job['NCCL_TOPO_FILE'],
            f'Channel 00/0 : {local} -> {remote} [send] via NET/IB/0' + ('/GDRDMA' if gdr else ''),
            f'Channel 00/0 : {remote} -> {local} [receive] via NET/IB/0' + ('/GDRDMA/flush=Always' if gdr else ''),
        ])
        log = log.replace(f'worker:{100 + rank}:123 [0]', f'worker-{rank:03}:{1000 + rank}:123 [{cuda[rank]}]')
        log = log.replace('cudaDev 0 nvmlDev 0', f'cudaDev {cuda[rank]} nvmlDev {7 - cuda[rank]}')
        log = log.replace('commId 0xabc', f'commId 0xabc{number}')
        binary = trial['stand_in'](folder, rank, log, reported if rank == 0 else '', expected, device=str(cuda[rank]))
        jobs.append((TRIAL + ['run', 'pairing-' + arm, '--plan', plan, '--launch-id', shared, '--agent', agent, '--binary', binary,
                              '--access-probe', probe, '--output', result], job))
    trial['concurrent'](jobs)
    for rank in (0, 1):
        (trial_dir / f'ready-{rank}').unlink()
    report = json.loads(call(TRIAL + ['inspect', *outputs], env, int(arm == 'control')).stdout)
    expected = ['non_gdr_channel', 'nonlocal_port'] if arm == 'control' else []
    if report.get('reasons') != expected or not report['correct'] or report['channels']['crossRail'] != 0:
        raise RuntimeError('unexpected pairing diagnostic: ' + str(report.get('reasons')))
    if report['workers'][0]['paths'][0]['gpuSlot'] != 8 - cuda[0]:
        raise RuntimeError('CUDA ordinal was confused with a GPU slot')
    print(f'PASS: {arm} on rail {rail}, focus CUDA {cuda[0]}, peer CUDA {cuda[1]}')


def replay(block, env, failure=None):
    result = call(TRIAL + ['pairing', block], env, int(failure is not None))
    if result.stderr or any(x in result.stdout for x in (
            'private-', 'worker-', 'pod-', 'GPU-', 'mlx5', ':00:00.0', 'hcaFilter', '0xabc')):
        raise RuntimeError('private assignment or identifiers in pairing report')
    report = json.loads(result.stdout)
    if failure and report != dict(status='incomplete', reasons=[failure]):
        raise RuntimeError(f'expected {failure} without any partial comparisons, got {report.get("reasons")}')
    return report


def check_block(block, env):
    report = replay(block, env)
    if (report['kind'] != 'nccl_pairing_block' or report['status'] != 'observed' or report['focusRank'] != 0
            or len(report['runs']) != 4 or len(report['rails']) != 2):
        raise RuntimeError('expected one complete two-port crossover')
    expected = [(0, 'control', 7, 8, 7), (1, 'candidate', 7, 7, 8),
                (1, 'control', 8, 7, 8), (0, 'candidate', 8, 8, 7)]
    for run, (rail, arm, gpu, port, remote) in zip(report['runs'], expected, strict=True):
        a, b = run['focus'], run['peer']
        if ((run['railIndex'], run['arm'], a['gpuSlot'], a['portSlot'], b['gpuSlot'], b['portSlot'])
                != (rail, arm, gpu, port, remote, remote)):
            raise RuntimeError('expected fixed peer GPU and both ports, not fixed host ordinals')
        for side, gdr in ((a, int(arm == 'candidate')), (b, 1)):
            if (side['txBytes'], side['rxBytes'], side['send'], side['receive'], side['gdrSend'],
                    side['gdrReceive']) != (80000, 76000, 1, 1, gdr, gdr):
                raise RuntimeError('expected both endpoint observations, even for a non-GDR control')
    for idx, control, candidate, pct in [(0, 1024, 512, -50), (1, 768, 1024, 33.333)]:
        rail = report['rails'][idx]
        if (rail['railIndex'] != idx or len(rail['rows']) != 4 or rail['connectorDelta'] != {
                'common': 2, 'added': 0, 'removed': 0, 'portChanges': 0, 'gdrChanges': 2}):
            raise RuntimeError('expected the same two endpoint slots for both arms')
        row = rail['rows'][0]
        if (row['bytes'], row['nonlocalUs'], row['localUs'], row['timeChangePct']) != (16 << 20, control, candidate, pct):
            raise RuntimeError('incorrect or cherry-picked paired timing')
    single = TRIAL + ['pair', '--control', block / 'run-1/right', block / 'run-1/left',
                      '--candidate', block / 'run-4/left', block / 'run-4/right']
    if json.loads(call(single, env, 1).stdout)['reasons'] != ['pairing_block_required']:
        raise RuntimeError('a single arm pair must not substitute for a complete crossover')
    print('PASS: per-rail comparison retains both faster and slower synthetic results')


def check_negatives(block, env):
    # On arm 1 the nonlocal focus uses GPU 7 with port 8. Arm 4 uses GPU 8.
    a = block / 'run-1/right/rank-0'
    b = block / 'run-4/left/rank-0'
    peer = block / 'run-1/left/rank-1'
    rec = b / 'record.json'
    original = json.loads(rec.read_text())
    for change, failure in [({'setupSha256': 'c' * 64}, 'changed_setup'),
                            ({'launchId': 'private-wrong'}, 'unmatched_pairing_plan'),
                            ({'plan': original['plan'] | {'hcaFilter': '=mlx5_ib6:1'}}, 'unmatched_pairing_plan'),
                            ({'exitCode': 1}, 'inconclusive_pairing')]:
        with edited({rec: original | change}):
            replay(block, env, failure)
    path = a / 'nccl.log'
    text = path.read_text()
    # Keep the physical device right and make both producers agree on the
    # wrong ordinal. A join between stdout and the log alone is insufficient.
    stdout = a / 'stdout.txt'
    with edited({path: text.replace('[1] NCCL INFO', '[0] NCCL INFO').replace('cudaDev 1', 'cudaDev 0'),
                 stdout: stdout.read_text().replace('device  1', 'device  0', 1)}):
        replay(block, env, 'rank_gpu_mismatch')
    winner = 'worker-000:1000:123 [1] NCCL INFO Pattern 4, crossNic {}, nChannels 1, bw 1/1\n'
    with edited({path: winner.format(0) + text}):
        replay(block, env)
    with edited({path: winner.format(1) + text}):
        replay(block, env, 'uncontrolled_graph')
    for replacement, reason in [
        (text.replace('busId b00000', 'busId c00000'), 'rank_gpu_mismatch'),
        (text.replace('mlx5_ib7:1/IB', 'mlx5_ib6:1/IB'), 'invalid_rank_log'),
        (text.replace(' [RO];', ' [1]mlx5_eth0:1/RoCE [RO];'), 'invalid_rank_log'),
        (text.replace('mlx5_ib7:1/IB', 'mlx5_ib7:1:0/IB'), 'invalid_rank_log'),
        (text.replace('NET/IB/0', 'NET/IB/0(1)', 1), 'inconclusive_pairing'),
        (text.replace('NET/IB/0', 'NET/Socket/0', 1), 'inconclusive_pairing'),
        (text.replace('Channel 00/0', 'Channel 02/0', 1), 'inconclusive_pairing'),
    ]:
        with edited({path: replacement}):
            replay(block, env, reason)
    for directory, reason in [(peer, 'wrong_pairing_path'), (b, 'inconclusive_pairing')]:
        log = directory / 'nccl.log'
        with edited({log: log.read_text().replace('/GDRDMA', '', 1)}):
            replay(block, env, reason)
    with edited({stdout: stdout.read_text().replace('0 OK', '1 FAILED')}):
        replay(block, env, 'inconclusive_pairing')
    after = b / 'after.json'
    for pci, key, value in [('0108', 'txBytes', 68), ('0108', 'rxBytes', 0),
                            ('0107', 'txBytes', 9000), ('0101', 'rxBytes', 9000)]:
        snapshot = json.loads(after.read_text())
        snapshot['devices'][pci + ':00:00.0']['ports'][0][key] = value
        with edited({after: snapshot}):
            replay(block, env, 'inconclusive_pairing')
    missing = json.loads(after.read_text())
    del missing['devices']['0101:00:00.0']
    with edited({after: missing}):
        replay(block, env, 'changed_visible_ports')
    print('PASS: wrong GPU, extra devices, fallback, mismatched endpoints, counters, failures and incorrect results withheld')

    cohort = block / 'run-4/cohort.json'
    refreshed = json.loads(cohort.read_text())
    old = json.loads((block / 'run-1/cohort.json').read_text())
    stale = deepcopy(refreshed)
    stale['workers'][0]['grant']['observedAt'] = old['workers'][0]['grant']['observedAt']
    with edited({cohort: stale}):
        replay(block, env, 'reused_observation')
    # A coherent fresh grant still cannot change generations mid-block.
    changes = {cohort: refreshed}
    for worker in refreshed['workers']:
        refreshed['generation'] = worker['grant']['generation'] = worker['evidence']['generation'] = 'g2'
    for rank, worker in enumerate(refreshed['workers']):
        plan = json.loads(call(SELECT + ['candidate'], env | target(worker), data=refreshed).stdout)
        record = block / 'run-4' / ('left' if rank == 0 else 'right') / f'rank-{rank}/record.json'
        changes[record] = json.loads(record.read_text()) | {'plan': plan, 'launchId': launch_id(refreshed, env, 'candidate')}
    with edited(changes):
        replay(block, env, 'changed_placement')
    logs = list((block / 'run-4').glob('*/rank-*/nccl.log'))
    with edited({p: p.read_text().replace('0xabc4', '0xabc1') for p in logs}):
        replay(block, env, 'reused_attempt')
    print('PASS: previous grants, changed generations and repeated communicators cannot qualify')
    for override in ('NCCL_IB_HCA set by environment to =private', 'NCCL_NET_GDR_LEVEL set by environment to SYS',
                     'NCCL_NET_GDR_READ set by environment to 1.'):
        with edited({path: 'worker-000:1000:123 [1] NCCL INFO ' + override + '\n' + text}):
            replay(block, env, 'invalid_rank_log')
    with edited({path: 'worker-000:1000:123 [1] NCCL INFO NCCL_IB_HCA set by environment to =mlx5_ib7:1\n' + text}):
        replay(block, env)
    (block / 'run-5').mkdir()
    replay(block, env, 'incomplete_block')
    print('PASS: conflicting launcher overrides and extra attempts cannot qualify')


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('agent', type=Path)
    parser.add_argument('--driver-fixture', type=Path, help='test build from verify-access-probe.sh only')
    parser.add_argument('--example', action='store_true', help='print a synthetic two-rail request and exit')
    args = parser.parse_args()
    with TemporaryDirectory() as temp:
        env = {'PATH': os.environ['PATH'], 'HOME': temp}
        request = example(args.agent.resolve(strict=True), env)
        if args.example:
            print(json.dumps(request))
        else:
            check_planner(request, env)
            check_worker(Path(temp), request, env)
            for number, (rail, arm, scale) in enumerate([(0, 'control', 8), (1, 'candidate', 8),
                                                        (1, 'control', 6), (0, 'candidate', 4)], 1):
                capture_run(Path(temp), number, request, env, rail, arm, scale, args.driver_fixture)
            check_block(Path(temp) / 'block', env)
            check_negatives(Path(temp) / 'block', env)
