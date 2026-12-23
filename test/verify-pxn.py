"""CPU-only checks for send-side PXN and direct IB evidence."""

import argparse
from copy import deepcopy
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import runpy
import shutil
from tempfile import TemporaryDirectory


trial = runpy.run_path(str(Path(__file__).with_name('verify-trial.py')))
pairing = runpy.run_path(str(Path(__file__).with_name('verify-pairing.py')))
TRIAL, call, edited = (trial[key] for key in ('TRIAL', 'call', 'edited'))
PLAN = trial['PLANNER'] + ['--test-pxn']


def check_relay(root, env, agent):
    example = trial['PYTHON'] + [trial['ROOT'] / 'test/verify-reporting.py', agent, '--example']
    request = json.loads(call(example, env).stdout)
    a, b = trial['rehearse'](root, request, env, 'rail-candidate')
    missing = json.loads(call(TRIAL + ['inspect', a, b], env).stdout)
    if missing['workers'][0].get('localTransport', {}).get('status') != 'unknown':
        raise RuntimeError('no local connector observation must remain unknown')
    send, receive = a / 'rank-0/nccl.log', b / 'rank-3/nccl.log'
    other = a / 'rank-1/nccl.log'
    p2p = 'worker-000:1000:123 [0] NCCL INFO Channel 00/0 : 0[7] -> 1[6] via P2P/CUMEM/read\n'
    shm = 'worker-000:1001:123 [1] NCCL INFO Channel 01 : 1[6] -> 0[7] via SHM/direct\n'
    with edited({send: send.read_text() + p2p, other: other.read_text() + shm}):
        mixed = json.loads(call(TRIAL + ['inspect', b, a], env).stdout)
        if mixed['workers'][1]['localTransport'] != dict(status='observed', p2p=1, shm=1, indirect=0,
                                                         directions=[[0, 1], [1, 0]]):
            raise RuntimeError('wrong local connector directions or transport type')
        if mixed['workers'][0]['localTransport']['status'] != 'unknown' or mixed['channels']['ib'] != 8:
            raise RuntimeError('local sends leaked to another worker or were counted as network sends')
    with edited({send: send.read_text() + p2p.replace('1[6]', '2[6]')}):
        local = json.loads(call(TRIAL + ['inspect', a, b], env).stdout)['workers'][0]['localTransport']
        if local.get('reason') != 'contradictory_local_setup' or local['p2p'] is not None:
            raise RuntimeError('a remote rank with a coincident NVML index qualified as local')
    with edited({send: send.read_text() + p2p.replace('/CUMEM/read', '')}):
        partial = json.loads(call(TRIAL + ['inspect', a, b], env).stdout)
        if (partial['workers'][0]['localTransport'].get('reason') != 'malformed_local_setup'
                or partial['channels']['ib'] != 8 or not partial['railTraffic']):
            raise RuntimeError('a broken local setup erased independent network evidence')
    print('PASS: local setup identifies P2P and shared memory, not NVLink activity')
    outgoing = 'worker-000:1000:123 [0] NCCL INFO Channel 03/0 : 0[7] -> 3[7] [send] via NET/IB/0(1)/GDRDMA\n'
    incoming = 'worker-001:1003:123 [1] NCCL INFO Channel 03/0 : 0[7] -> 3[7] [receive] via NET/IB/1/GDRDMA/flush=None\n'
    changes = {send: send.read_text() + outgoing, receive: receive.read_text() + incoming}
    with edited(changes):
        report = json.loads(call(TRIAL + ['inspect', b, a], env, 1).stdout)
        if report.get('relaySetups') != [dict(channel=3, connection=0, sender=0, proxy=1, receiver=3,
                sourceGpuSlot=8, proxyGpuSlot=7, sendPortSlot=7, receiverGpuSlot=8, receivePortSlot=8,
                sendRailIndex=1, receiveRailIndex=1, sendGdr=True, receiveGdr=True, txActive=True, rxActive=True)]:
            raise RuntimeError('expected an observed send setup through the other local GPU')
        if (report['reasons'] != ['proxy_path'] or report['railTraffic'] is not None
                or report['workers'][1]['paths'][0]['sendSlots'] != [8]):
            raise RuntimeError('a relay is not a direct connector or a clean rail comparison')
    print('PASS: sender, proxy and receiver joined without crediting a direct path')

    def diagnostic(extra, reason=None):
        with edited(changes | extra):
            outcome = call(TRIAL + ['inspect', a, b], env, 1)
        if outcome.stderr or any(s in outcome.stdout for s in ('worker-', 'private-', 'mlx5', ':00:00.0', 'GPU-')):
            raise RuntimeError('private relay input exposed')
        observed = json.loads(outcome.stdout)
        if observed.get('railTraffic') is not None or observed.get('status') == 'observed':
            raise RuntimeError('relayed traffic was attributed to a direct connector')
        if reason and (reason not in observed['reasons'] or observed.get('relaySetups') is not None):
            raise RuntimeError('expected relay evidence withheld for ' + reason)
        return observed

    proxy = a / 'rank-1/nccl.log'
    # Both processes still advertise the same port *set*. Only the device
    # index consumed by the actual sender has changed.
    swapped = proxy.read_text().replace('[0]mlx5_ib6', '[1]mlx5_ib6').replace('[1]mlx5_ib7', '[0]mlx5_ib7')
    diagnostic({proxy: swapped}, 'proxy_port_mismatch')
    diagnostic({send: changes[send].replace('/0(1)', '/0(2)')}, 'proxy_rank_mismatch')
    diagnostic({send: changes[send].replace('/0(1)', '/1(1)')}, 'proxy_not_paired')
    partial = diagnostic({receive: receive.read_text()}, 'unpaired_channel')
    if partial['channels']['proxy'] != 1 or any(p.get('relaySend') for p in partial['workers'][0]['ports']):
        raise RuntimeError('sender-only observation credited as a resolved proxy port')
    conflicting = diagnostic({receive: changes[receive].replace('Channel 03/0', 'Channel 03/1')}, 'unpaired_channel')
    if conflicting['channels']['proxy'] != 1:
        raise RuntimeError('lost the observed proxy setup when the opposite endpoint was missing')
    mixed = diagnostic({receive: changes[receive].replace('/1/GDRDMA/flush=None', '/1')})
    if mixed['relaySetups'][0]['receiveGdr'] or 'non_gdr_channel' not in mixed['reasons']:
        raise RuntimeError('a send flag was copied to the receiver')
    after = a / 'rank-0/after.json'
    for value, expected in ((0, None), (68, False)):
        view = json.loads(after.read_text())
        view['devices']['0107:00:00.0']['ports'][0]['txBytes'] = value
        if diagnostic({after: view})['relaySetups'][0]['txActive'] is not expected:
            raise RuntimeError('reset or idle port reported as active')
    print('PASS: device-index drift, wrong proxy, missing receiver, asymmetric GDR and reset counters')


def example(agent, env):
    request = pairing['example'](agent, env)
    for worker in request['workers']:
        grant = worker['grant']
        grant['cudaPeerAccessVerified'] = True
        grant['nccl']['pxnUnset'] = True
    return request


def one_port(request):
    # Both ranks are in one Pod. The approved device list on each worker
    # really contains just one NIC. Never reduce a two-rail request to fit it.
    single = deepcopy(request)
    single['requiredRails'] = ['r0']
    for i, worker in enumerate(single['workers']):
        for field in ('nicPCI', 'nicGUIDs'):
            worker['grant'][field].pop(i)
    return single


def check_single(request, env):
    single = one_port(request)
    job = env | trial['target'](single['workers'][0])
    cmd = PLAN + ['--worker-plan', 'candidate']
    plan = json.loads(call(cmd, job, data=single).stdout)
    if list(plan['nics']) != ['0108:00:00.0'] or len(plan['gpus']) != 2 or plan['hcaFilter'] != '=mlx5_ib7:1':
        raise RuntimeError('a second NIC was invented or one GPU lost')
    # GPU roles do not change between PXN arms. A different virtual CPU
    # region is not itself a reason to reject independently verified peers.
    cross = deepcopy(single)
    focus = cross['workers'][0]
    alternate = '0008:00:00.0'
    focus['grant']['gpuPCI'][1] = alternate
    focus['grant']['gpuUUIDs'][1] = focus['pciMap']['devices'][alternate]['uuid']
    call(cmd, job, data=cross)
    focus['grant']['cudaPeerAccessVerified'] = False
    call(cmd, job, 1, cross)
    # The ordinary direct-path planner still cannot use one NIC for two GPUs.
    for flag in ('--suggest-hcas', '--fixed-port-pairing'):
        if call(trial['PLANNER'] + [flag, '--worker-plan', 'candidate'], job, 1, single).stdout:
            raise RuntimeError('single-rail relay relaxed the direct-pair gate')
    for bad in (single | {'requiredRails': ['r0', 'r1']}, single | {'workers': [single['workers'][0], request['workers'][1]]}):
        call(cmd, job, 1, bad)
    changed = deepcopy(single)
    bad = changed['workers'][1]
    bad['grant']['gpuPCI'] = ['000c:00:00.0', '0009:00:00.0']
    bad['grant']['gpuUUIDs'] = [bad['pciMap']['devices'][p]['uuid'] for p in bad['grant']['gpuPCI']]
    call(cmd, job, 1, changed)  # The assigned NIC has no paired GPU rank.
    for field in ('hcaFilterUnset', 'hostNamesVerified', 'authorized', 'reachable', 'capacityVerified'):
        invalid = deepcopy(single)
        invalid['workers'][1]['grant'][field] = False
        call(cmd, job, 1, invalid)
    print('PASS: one actual grant on each worker, no invented spare or relaxed direct pairing')


def check_plans(request, env):
    worker = request['workers'][0]
    job = env | trial['target'](worker)
    selector = PLAN + ['--worker-plan']
    disabled = json.loads(call(selector + ['control'], job, data=request).stdout)
    normal = json.loads(call(selector + ['candidate'], job, data=request).stdout)
    if (disabled['mode'] != 'pxn-control' or normal != disabled | {'mode': 'pxn-candidate'}
            or disabled['hcaFilter'] != '=mlx5_ib7:1'):
        raise RuntimeError('only the PXN policy should change, never the selected port')
    for field in ('cudaPeerAccessVerified', 'pxnUnset'):
        missing = deepcopy(request)
        grant = missing['workers'][1]['grant']
        del (grant if field == 'cudaPeerAccessVerified' else grant['nccl'])[field]
        for option in ('--worker-plan', '--launch-id'):
            if call(PLAN + [option, 'candidate'], job, 1, missing).stdout:
                raise RuntimeError('unverified peer received a PXN plan')
    for key in ('NCCL_PXN_DISABLE', 'NCCL_P2P_PXN_LEVEL', 'NCCL_P2P_DISABLE', 'NCCL_NET_GDR_LEVEL'):
        if call(selector + ['candidate'], job | {key: ''}, 1, request).stdout:
            raise RuntimeError('overrode an existing policy')
    call(PLAN + ['--worker-filter', 'control'], job, 2, request)
    for flag in ('--launch-id', '--worker-plan'):
        if flag not in call(PLAN, job, 2, request).stderr:
            raise RuntimeError('missing PXN operator instructions')
    # The existing pairing command validates GDR settings inside workers,
    # not on the operator machine. Do not widen its CLI override gate.
    call(pairing['LAUNCH'] + ['control'], env | {'NCCL_NET_GDR_LEVEL': 'SYS'}, data=request)
    if normal.get('nvlinkCounters') is not False:
        raise RuntimeError('NVLink counter reads must be off unless both workers opt in')
    counters = deepcopy(request)
    counters['workers'][0]['grant']['nvlinkCountersVerified'] = True
    call(selector + ['control'], job, 1, counters)
    counters['workers'][1]['grant']['nvlinkCountersVerified'] = 1
    call(selector + ['control'], job, 1, counters)
    counters['workers'][1]['grant']['nvlinkCountersVerified'] = True
    if json.loads(call(selector + ['control'], job, data=counters).stdout)['nvlinkCounters'] is not True:
        raise RuntimeError('missing explicit NVLink collection request')
    print('PASS: fixed ports, verified peer access, no unguarded HCA filter or overrides')


def capture(root, request, env, arm, fixture, nvlink=None):
    # Two ranks per worker; the paired GPU is the entry on each modeled ring.
    # Opposite worker wiring gives 0 -> 1 -> 3 -> 2 -> 0 for active rail 0.
    control = arm == 'control'
    number = 1 if control else 2
    folder = root / 'block' / f'run-{number}'
    folder.mkdir(parents=True)
    cohort = deepcopy(request)
    workers = cohort['workers']
    observed = datetime.now(timezone.utc).isoformat()
    for w in workers:
        w['grant']['workload'] = cohort['workload'] = 'private-attempt-' + arm
        w['observedAt'] = w['grant']['observedAt'] = observed
        if nvlink:
            w['grant']['nvlinkCountersVerified'] = True
    if control:
        cohort['workers'] = workers[::-1]
    (folder / 'cohort.json').write_text(json.dumps(cohort))
    launch = call(PLAN + ['--launch-id', arm], env, data=cohort).stdout.strip()
    views = ['000c:00:00.0', '000b:00:00.0'] * 2
    jobs = []
    for host, (entry, sender, remote_entry, remote_sender) in enumerate([(0, 1, 3, 2), (3, 2, 0, 1)]):
        worker = workers[host]
        tools = root / f'tools-{number}-{host}'
        tools.mkdir()
        output = folder / ('left' if host == number % 2 else 'right')
        port = 7 - host
        adapter = f'mlx5_ib{port}:1'
        plan = tools / 'plan.json'
        plan.write_text(call(PLAN + ['--worker-plan', arm], env | trial['target'](worker), data=cohort).stdout)
        guest = deepcopy(worker)
        if len(request['requiredRails']) == 1:
            view = guest['pciMap']
            view['profileMatched'] = False
            view['devices'] = {key: dev for key, dev in view['devices'].items()
                               if key in worker['grant']['gpuPCI'] + worker['grant']['nicPCI']}
        agent = pairing['fixture_agent'](tools, guest)
        probe = tools / 'agco-access-probe'
        if fixture:
            shutil.copy2(fixture, probe)
        else:
            pairing['fixture_probe'](tools)
        if nvlink:
            reader = tools / 'agco-nvlink'
            shutil.copy2(nvlink, reader)
        for rank in (entry, sender):
            job = env | trial['rank_env'](worker, rank) | dict(CUDA_VISIBLE_DEVICES='7,6', FIXTURE_WORLD=str(folder),
                                                              WORKER_FIXTURE=str(host + 1), FIXTURE_PORT=str(port),
                                                              PXN_HCA=str(port))
            messages = ['Loading topology file ' + job['NCCL_TOPO_FILE']]
            if control:
                messages.append('NCCL_PXN_DISABLE set by environment to 1.')
            if rank == entry:
                messages.extend([f'Channel 00/0 : {entry}[0] -> {sender}[0] via P2P/CUMEM',
                                 f'Channel 00/0 : {remote_sender}[0] -> {entry}[0] [receive] via NET/IB/0/GDRDMA/flush=None'])
            else:
                suffix = '' if control else f'({entry})/GDRDMA'
                messages.append(f'Channel 00/0 : {sender}[0] -> {remote_entry}[0] [send] via NET/IB/0{suffix}')
            text = trial['sample_log'](rank, 4, views[rank], '=' + adapter, [adapter], messages)
            text = text.replace('commId 0xabc', f'commId 0xabc{number}')
            log, result = trial['rank_evidence'](views, rank, text, control)
            binary = trial['stand_in'](tools, rank, log, result, '=' + adapter, pxn='1' if control else None)
            options = ['pxn-' + arm, '--agent', agent, '--binary', binary, '--plan', plan, '--launch-id', launch,
                       '--access-probe', probe, '--output', output]
            if nvlink:
                call(TRIAL + ['check', *options], job, 1)
                job.update(NVLINK_FIXTURE='trial', NVLINK_FIXTURE_DIR=str(tools), NVLINK_FIXTURE_RUN=str(number))
                options.extend(['--nvlink-reader', reader])
                if host == 0 and rank == entry:
                    failure = call(TRIAL + ['check', *options], job | {'NVLINK_FIXTURE': 'unknown-uuid'}, 1)
                    if failure.stdout or failure.stderr != 'benchmark withheld: nvlink_unavailable\n':
                        raise RuntimeError('unavailable reader did not hold back the trial privately')
            else:
                call(TRIAL + ['check', *options, '--nvlink-reader', probe], job, 1)
            call(TRIAL + ['check', *options], job)
            if output.exists() or (tools / 'completed').exists():
                raise RuntimeError('preflight launched the benchmark')
            if host == 0 and rank == entry:
                for key in ('NCCL_PXN_DISABLE', 'NCCL_P2P_PXN_LEVEL', 'NCCL_NET_GDR_LEVEL', 'NCCL_P2P_DISABLE'):
                    call(TRIAL + ['check', *options], job | {key: '1'}, 1)
                call(TRIAL + ['check', *options], job | {'OMPI_COMM_WORLD_LOCAL_SIZE': '1'}, 1)
                conf = tools / 'test.conf'
                conf.write_text('# no overrides\n')
                configured = job | {'NCCL_CONF_FILE': str(conf)}
                call(TRIAL + ['check', *options], configured)
                conf.write_text('NCCL_PXN_DISABLE=0\n')
                failure = call(TRIAL + ['check', *options], configured, 1)
                if failure.stderr != 'benchmark withheld: config_override\n':
                    raise RuntimeError('worker config file should have prevented this launch')
            jobs.append((TRIAL + ['run', *options], job))
    trial['concurrent'](jobs)
    for rank in range(4):
        (folder / f'ready-{rank}').unlink()
    report = json.loads(call(TRIAL + ['inspect', folder / 'left', folder / 'right'], env, 1).stdout)
    expected = ['non_gdr_channel', 'nonlocal_port'] if control else ['proxy_path']
    if report.get('reasons') != expected or report['railTraffic'] is not None or not report['correct']:
        raise RuntimeError('wrong PXN capture classification: ' + str(report.get('reasons')))
    print(f'PASS: four-rank {arm} launch with fixed HCA and original CUDA order')


def replay(block, env, reason=None):
    output = call(TRIAL + ['pxn', block], env, int(reason is not None))
    if output.stderr or any(x in output.stdout for x in (
            'private-', 'worker-', 'pod-', 'GPU-', 'mlx5', ':00:00.0', 'hcaFilter', '0xabc', 'launchId')):
        raise RuntimeError('unexpected private data in PXN comparison')
    report = json.loads(output.stdout)
    if reason and report != dict(status='incomplete', reasons=[reason]):
        raise RuntimeError(f'expected {reason} without partial timings, got {report.get("reasons")}')
    return report


def check_block(block, env, counters):
    report = replay(block, env)
    if report['kind'] != 'nccl_pxn_pair' or report['railIndex'] != 0 or report['status'] != 'observed':
        raise RuntimeError('expected one complete PXN sensitivity test')
    if [(r['sender'], r['proxy'], r['receiver'], r['proxyGpuSlot'], r['receivePortSlot'])
            for r in report['relaySetups']] != [(1, 0, 3, 8, 7), (2, 3, 0, 7, 8)]:
        raise RuntimeError('expected a relay on each host with the other GPU still paired on receive')
    for side in ('disabled', 'default'):
        if report[side] != [dict(ranks=[0, 1], portSlot=8, txBytes=80000, rxBytes=76000),
                            dict(ranks=[2, 3], portSlot=7, txBytes=80000, rxBytes=76000)]:
            raise RuntimeError('expected port deltas once per worker, not per channel')
    if len(report['rows']) != 4 or report['rows'][0]['timeChangePct'] != 0:
        raise RuntimeError('a setup change is not a performance change')
    if counters:
        for side in ('disabled', 'default'):
            samples = report['nvlinkActivity'][side]
            if ([(s['rank'], s['gpuSlot'], s['txKiB'], s['rxKiB']) for s in samples] != [
                    (0, 8, 30, 40), (1, 7, 30, 40), (2, 8, 30, 40), (3, 7, 30, 40)]
                    or any(min(s['txIntervalUs'], s['rxIntervalUs']) <= 0 for s in samples)):
                raise RuntimeError('expected separate GPU endpoint deltas in KiB, not network bytes')
        print('PASS: driver timestamps, one NVLink payload interval per GPU, no per-channel attribution')
    elif report.get('nvlinkActivity', 'missing') is not None:
        raise RuntimeError('lack of NVLink telemetry is not zero activity')
    stdout = block / 'run-2/left/rank-0/stdout.txt'
    # The default can be slower even with the expected change to GDR setup.
    with edited({stdout: stdout.read_text().replace('128.00', '256.00', 1)
                 .replace('131.07', '65.54', 1).replace('196.61', '98.30', 1)}):
        row = replay(block, env)['rows'][0]
        if (row['bytes'], row['disabledUs'], row['defaultUs'], row['timeChangePct']) != (16 << 20, 128, 256, 100):
            raise RuntimeError('a slower default was hidden')
    comparison = TRIAL + ['pair', '--control', block / 'run-1/left', block / 'run-1/right',
                          '--candidate', block / 'run-2/left', block / 'run-2/right']
    if json.loads(call(comparison, env, 1).stdout)['reasons'] != ['pxn_block_required']:
        raise RuntimeError('a relay must not qualify for the ordinary direct-pair test')
    print('PASS: bidirectional PXN setup, separate port deltas, equal timing and regression control')


def check_counters(block, env):
    path = block / 'run-2/left/rank-1/nvlink.json'
    original = json.loads(path.read_text())
    after = original['after']
    for update in ({'txKiB': 0}, {'rxKiB': None}, {'txKiB': 2**64 - 1}, {'txKiB': True},
                   {'txUs': original['before']['txUs']}, {'rxUs': after['rxUs'] + 10_000_000}):
        with edited({path: original | {'after': after | update}}):
            replay(block, env, 'invalid_nvlink_interval')
    with edited({path: original | {'after': None}}):
        replay(block, env, 'invalid_nvlink_interval')
    other_rank = path.parent.parent / 'rank-0/nvlink.json'
    with edited({path: other_rank.read_text()}):
        replay(block, env, 'invalid_nvlink_interval')
    # Two increasing intervals do not establish continuity across a block.
    for counter, value in [('txKiB', 229), ('rxKiB', 139)]:
        reset = deepcopy(original)
        reset['before'][counter] = value
        with edited({path: reset}):
            replay(block, env, 'nvlink_discontinuity')
    boundary = original | {'before': original['before'] | {'txKiB': 230, 'rxKiB': 140}}
    with edited({path: boundary}):
        replay(block, env)
    with edited({path: original | {'after': after | {'rxKiB': original['before']['rxKiB']}}}):
        gpu = replay(block, env)['nvlinkActivity']['default'][1]
        if gpu['rxKiB'] != 0 or gpu['txKiB'] != 30:
            raise RuntimeError('a measured idle direction must remain zero, not missing')
    record = path.parent / 'record.json'
    changed = json.loads(record.read_text())
    del changed['files']['nvlink.json']
    with edited({record: changed}):
        replay(block, env, 'nvlink_capture_mismatch')
    print('PASS: NVLink zero differs from a reset, missing, stale or wrong-GPU sample')


def check_controls(block, env):
    left, right = block / 'run-2/left', block / 'run-2/right'
    disable = 'NCCL_PXN_DISABLE set by environment to 1.'
    source = left / 'rank-1/nccl.log'
    receiving = right / 'rank-3/nccl.log'
    proxy = left / 'rank-0/nccl.log'
    txt, recv, via = (p.read_text() for p in (source, receiving, proxy))
    for field in (disable, 'NCCL_P2P_PXN_LEVEL set by environment to 0.', 'PXN Disabled as plugin is v4'):
        with edited({source: 'worker-000:1001:123 [1] NCCL INFO ' + field + '\n' + txt}):
            replay(block, env, 'wrong_effective_pxn')
    control = block / 'run-1/right/rank-1/nccl.log'
    original = control.read_text()
    with edited({control: original.replace(disable, 'unrelated')}):
        replay(block, env, 'wrong_effective_pxn')
    with edited({control: original.replace('[send] via NET/IB/0', '[send] via NET/IB/0/GDRDMA')}):
        replay(block, env, 'unmatched_gdr_transition')
    with edited({source: txt.replace('0(0)/GDRDMA', '0/GDRDMA')}):
        replay(block, env, 'inconclusive_pxn')
    with edited({source: txt.replace('0(0)/GDRDMA', '0(0)')}):
        replay(block, env, 'inconclusive_pxn')
    with edited({receiving: recv.replace('/GDRDMA/flush=None', '')}):
        replay(block, env, 'inconclusive_pxn')
    for suffix in ('/GDRDMA/flush=Always', '/GDRDMA(PCI)/flush=None'):
        with edited({receiving: recv.replace('/GDRDMA/flush=None', suffix)}):
            replay(block, env, 'changed_receive_setup')
    with edited({proxy: via.replace('[0]mlx5_ib7', '[1]mlx5_ib7').replace('via NET/IB/0', 'via NET/IB/1')}):
        replay(block, env, 'inconclusive_pxn')
    # A connector number change at both ends is internally coherent, but
    # changing the graph is not a comparison on the original directed edges.
    with edited({p: p.read_text().replace('Channel 00/0 : 1[', 'Channel 01/0 : 1[') for p in (source, receiving)}):
        replay(block, env, 'changed_connectors')
    with edited({proxy: via.replace('P2P/CUMEM', 'P2P/IPC')}):
        replay(block, env, 'unmatched_inputs')
    with edited({proxy: via.replace('Channel 00/0 : 0[7] -> 1[6] via P2P/CUMEM',
                                    'Channel 00 : 0[7] -> 1[6] via SHM/direct')}):
        replay(block, env, 'unverified_local_p2p')
    with edited({proxy: ''.join(line for line in via.splitlines(keepends=True) if 'via P2P/' not in line)}):
        replay(block, env, 'unverified_local_p2p')
    print('PASS: default/disabled policy, proxy process, GPU peer transport and per-edge transitions required')

    record = left / 'rank-0/record.json'
    original = json.loads(record.read_text())
    for change, reason in [({'exitCode': 1}, 'inconclusive_pxn'), ({'setupSha256': '1' * 64}, 'changed_setup'),
                           ({'launchId': 'private-wrong'}, 'unmatched_pairing_plan')]:
        with edited({record: original | change}):
            replay(block, env, reason)
    stdout = left / 'rank-0/stdout.txt'
    with edited({stdout: stdout.read_text().replace('0 OK', '1 FAILED')}):
        replay(block, env, 'inconclusive_pxn')
    after = left / 'rank-0/after.json'
    for pci, tx in [('0108', 68), ('0108', 0), ('0107', 80068), ('0101', 1068)]:
        snapshot = json.loads(after.read_text())
        snapshot['devices'][pci + ':00:00.0']['ports'][0]['txBytes'] = tx
        with edited({after: snapshot}):
            replay(block, env, 'inconclusive_pxn')
    # A visible, never-granted adapter can be down for the entire test. It
    # still needs two matching samples and must have no unexplained traffic.
    unused = {}
    for path in block.glob('run-*/*/rank-*/[ab]*.json'):
        unused[path] = json.loads(path.read_text())
        unused[path]['devices']['0101:00:00.0']['ports'][0]['state'] = '1: DOWN'
    with edited(unused):
        replay(block, env)
        changed = deepcopy(unused[after])
        port = changed['devices']['0101:00:00.0']['ports'][0]
        port['txBytes'] += 4
        with edited({after: changed}):
            replay(block, env, 'inconclusive_pxn')
        port['state'] = '4: ACTIVE'
        with edited({after: changed}):
            replay(block, env, 'inconclusive_pxn')
    cohort = block / 'run-2/cohort.json'
    stale = json.loads(cohort.read_text())
    stale['workers'][0]['grant']['observedAt'] = json.loads(
        (block / 'run-1/cohort.json').read_text())['workers'][1]['grant']['observedAt']
    with edited({cohort: stale}):
        replay(block, env, 'reused_observation')
    replay(block, env)
    (block / 'run-3').mkdir()
    replay(block, env, 'incomplete_block')
    print('PASS: no partial timing on stale or extra attempts, failed checks, missing traffic or a noisy spare')


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('agent', type=Path)
    parser.add_argument('--driver-fixture', type=Path, help='test build from verify-access-probe.sh only')
    parser.add_argument('--nvlink-fixture', type=Path, help='test build from verify-nvlink-reader.sh only')
    parser.add_argument('--example', action='store_true', help='print a synthetic PXN input only')
    parser.add_argument('--single-port', action='store_true', help='request only the one assigned port per worker')
    args = parser.parse_args()
    with TemporaryDirectory() as tmp:
        env = {'HOME': tmp, 'PATH': os.environ['PATH']}
        agent = args.agent.resolve(strict=True)
        request = example(agent, env)
        if args.example:
            print(json.dumps(one_port(request) if args.single_port else request))
        else:
            check_relay(Path(tmp), env, agent)
            check_plans(request, env)
            check_single(request, env)
            if args.single_port:
                request = one_port(request)
            for arm in ('control', 'candidate'):
                capture(Path(tmp), request, env, arm, args.driver_fixture, args.nvlink_fixture)
            check_block(Path(tmp) / 'block', env, bool(args.nvlink_fixture))
            if args.nvlink_fixture:
                check_counters(Path(tmp) / 'block', env)
            if not args.single_port:
                check_controls(Path(tmp) / 'block', env)
