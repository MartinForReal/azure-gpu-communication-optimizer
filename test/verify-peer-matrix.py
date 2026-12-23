"""Run the peer trial CLI with synthetic ranks. Never use a live device."""

import argparse
from copy import deepcopy
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import runpy
import shutil
from tempfile import TemporaryDirectory


trial = runpy.run_path(str(Path(__file__).with_name('verify-trial.py')))
TRIAL, call, edited = (trial[key] for key in ('TRIAL', 'call', 'edited'))
PEERS = {'matched': [2, 3, 0, 1], 'rotated': [3, 2, 1, 0], 'local': [1, 0]}
GEOMETRY = '4 coll channels, 4 collnet channels, 0 nvls channels, 1 p2p channels, 1 p2p channels per peer'
TWO_CHANNELS = GEOMETRY.replace('1 p2p channels, 1 p2p', '4 p2p channels, 2 p2p')


def rank_outputs(pattern, job, rank):
    peers = PEERS[pattern]
    gpu = ['000c:00:00.0', '000b:00:00.0'] * (len(peers) // 2)
    peer = peers[rank]
    path = job['NCCL_TOPO_FILE']
    lines = ['NCCL_TOPO_FILE set by environment to ' + path, 'Loading topology file ' + path]
    adapters = []
    if pattern == 'local':
        lines.append(f'Channel 00/1 : {rank}[0] -> {peer}[0] via P2P/CUMEM')
    else:
        adapters = ['mlx5_ib7:1', 'mlx5_ib6:1']
        # A rotated sender uses the other local GPU. The receiver selects
        # its own port. These are explicit setup records, not a prediction.
        proxy = f'({rank ^ 1})' if pattern == 'rotated' else ''
        lines.extend([f'Channel 00/1 : {rank}[0] -> {peer}[0] [send] via NET/IB/{peer % 2}{proxy}/GDRDMA/Shared',
                      f'Channel 00/1 : {peer}[0] -> {rank}[0] [receive] via NET/IB/{rank % 2}/GDRDMA/Shared/flush=None'])
    log = trial['sample_log'](rank, len(peers), gpu[rank], None, adapters, lines[:2])
    entries = log.splitlines(keepends=True)
    owner, init = entries[-1].split('NCCL INFO ', 1)
    prefix = owner + 'NCCL INFO '
    entries[-1:] = [prefix + f'[Rank {rank}] ' + init.replace('Init COMPLETE', 'Init START'),
                   prefix + GEOMETRY + '\n', prefix + init]
    # Runtime P2P connect emits these during the first grouped call, after Init.
    log = ''.join(entries + [prefix + line + '\n' for line in lines[2:]])
    if pattern == 'rotated':
        log = log.replace('commId 0xabc', 'commId 0xdef')
    log, stdout = trial['rank_evidence'](gpu, rank, log, pattern == 'rotated')
    if stdout:
        # Matrix mode at 826b3e6: count=0, no in-place correctness check.
        lines_out = stdout.splitlines()
        prologue = lines_out[:next(i for i, line in enumerate(lines_out) if '(elements)' in line) + 1]
        speed = '400 41.94 31.46' if pattern == 'matched' else '500 33.55 25.17'
        stdout = ('\n'.join(prologue).replace('all_reduce_perf', 'alltoallv_perf')
                  .replace('1073741824', '16777216') + '\n'
                  f'16777216 0 uint8 none -1 {speed} 0 600 27.96 20.97 N/A\n'
                  '# Out of bounds values : 0 OK\n# Avg bus bandwidth : 25.17\n#\n'
                  '# Collective test concluded: alltoallv_perf\n#\n\n')
    return log, stdout


def capture(root, workers, env, pattern, *, host_counters=False):
    folder = root / pattern
    folder.mkdir()
    peers = PEERS[pattern]
    world = len(peers)
    outputs = [folder / str(i) for i in range(world // 2)]
    jobs = []
    for index, output in enumerate(outputs):
        worker = workers[index]
        path = folder / f'worker-{index}'
        path.mkdir()
        (path / 'snapshot.json').write_text(json.dumps(worker['pciMap']))
        agent = trial['executable'](path / 'agent', '''import json
from pathlib import Path
root = Path(__file__).parent
view = json.loads((root / 'snapshot.json').read_text())
if (root / 'started').exists() and 'txBytes' in view['devices']['0107:00:00.0']['ports'][0]:
    for pci in ('0107:00:00.0', '0108:00:00.0'):
        port = view['devices'][pci]['ports'][0]
        port['txBytes'] += 335544320
        port['rxBytes'] += 335544320
print(json.dumps(view))
''')
        binary = trial['executable'](path / 'alltoallv_perf', r'''import os, re, sys, time
from pathlib import Path
root = Path(__file__).parent
assert sys.argv[1:] == '-b 16M -e 16M -f 4 -d uint8 -a 3 -g 1 -t 1 -c 1 -w 5 -n 20'.split()
assert not any(k.startswith('NCCL_TESTS_') and k != 'NCCL_TESTS_ALLTOALLV_MATRIX_FILE' for k in os.environ)
rank = int(os.environ['OMPI_COMM_WORLD_RANK'])
peers = [int(v) for v in os.environ['TEST_PEERS'].split(',')]
rows = Path(os.environ['NCCL_TESTS_ALLTOALLV_MATRIX_FILE']).read_text().splitlines()
assert len(rows) == len(peers)
for r, row in enumerate(rows):
    assert [int(v) for v in row.split()] == [16777216 if i == peers[r] else 0 for i in range(len(peers))]
(root / 'started').touch()
(root.parent / f'ready-{rank}-{os.getpid()}').touch()
for _ in range(500):
    if len(list(root.parent.glob('ready-*'))) == len(peers): break
    time.sleep(0.01)
else: raise RuntimeError('fixture ranks did not overlap')
pids = {i: p for _, i, p in (path.name.split('-') for path in root.parent.glob('ready-*'))}
log = re.sub(r':\d+:123 ', f':{os.getpid()}:123 ', (root / f'log-{rank}').read_text())
Path(os.environ['NCCL_DEBUG_FILE']).write_text(log)
stdout = (root / f'out-{rank}').read_text()
sys.stdout.write(re.sub(r'(#\s+Rank\s+(\d+) Group\s+0 Pid)\s+\d+', lambda m: m[1] + ' ' + pids[m[2]], stdout))
''')
        for rank in (index * 2, index * 2 + 1):
            job = env | trial['rank_env'](worker, rank, world)
            job.update(AGCO_TRIAL_WORKLOAD=pattern, TEST_PEERS=','.join(map(str, peers)))
            log, stdout = rank_outputs(pattern, job, rank)
            (path / f'log-{rank}').write_text(log)
            (path / f'out-{rank}').write_text(stdout)
            args = ['baseline', '--sku', worker['pciMap']['sku'], '--agent', agent,
                    '--binary', binary, '--output', output, '--peer-sha256', hashlib.sha256(binary.read_bytes()).hexdigest(),
                    '--expect-xml', 'explicit', '--peer-pattern', pattern]
            if host_counters:
                args.append('--host-counters')
            call(TRIAL + ['check', *args], job)
            if rank == 1 and not host_counters:
                call(TRIAL + ['check', *args[:-5], '0' * 64, *args[-4:]], job, 1)
            if rank == 0 and not host_counters:
                for key in ('NCCL_TESTS_ALLTOALLV_MATRIX_FILE', 'NCCL_TESTS_ALLTOALLV_MATRIX_SCALE',
                            'NCCL_TESTS_SPLIT', 'NCCL_IB_HCA', 'NCCL_PXN_DISABLE', 'NCCL_CROSS_NIC'):
                    call(TRIAL + ['check', *args], job | {key: 'private-value'}, 1)
                call(TRIAL + ['check', *args, '--peer-pattern', pattern], job, 1)
                call(TRIAL + ['check', *args[:-4], '--peer-pattern', pattern], job, 1)
                call(TRIAL + ['check', *args], job | {'OMPI_COMM_WORLD_LOCAL_RANK': '1'}, 1)
            if output.exists() or (path / 'started').exists():
                raise RuntimeError('preflight wrote a file or launched a benchmark')
            jobs.append((TRIAL + ['run', *args], job))
    trial['concurrent'](jobs)
    return outputs


def negative_controls(command, runs, env):
    def withhold(argv, reason):
        result = call(argv, env, 1)
        report = json.loads(result.stdout)
        if (reason not in report['reasons'] or report.get('rows') or report['status'] == 'observed'
                or any(name in result.stdout for name in ('worker-', 'GPU-', 'mlx5', 'private-', ':00:00.0'))):
            raise RuntimeError('expected a private refusal for ' + reason)

    matched, rotated = runs['matched'], runs['rotated']
    withhold(TRIAL + ['pair', '--control', *rotated, '--candidate', *matched], 'invalid_peer_mode')
    withhold(TRIAL + ['pair', '--peers', '--control', *matched, '--candidate', *rotated],
             'unmatched_peer_patterns')
    call(command + ['--delivery'], env, 2)
    local = runs['local'][0]
    logs = [local / f'rank-{i}/nccl.log' for i in (0, 1)]
    with edited({f: f.read_text().replace('00/1 :', '00/0 :') for f in logs}):
        report = json.loads(call(TRIAL + ['inspect', local], env, 1).stdout)
        if 'unverified_local_peers' not in report['reasons']:
            raise RuntimeError('ring setup substituted for a local peer exchange')
    remote = matched[1] / 'rank-3'
    matrix, log, record = (remote / f for f in ('peers.txt', 'nccl.log', 'record.json'))
    # Model a coherent but wrong permutation, not only a changed hash.
    matrix.chmod(0o600)
    with edited({matrix: (rotated[0] / 'rank-0/peers.txt').read_text()}):
        withhold(command, 'changed_peer_matrix')
    row = json.loads(record.read_text())
    for field, value, reason in [('childPid', row['childPid'] + 1, 'wrong_rank_process'),
                                 ('peerBinarySha256', 'f' * 64, 'unmatched_peer_build')]:
        with edited({record: row | {field: value}}):
            withhold(command, reason)
    # Extend the earlier arm's sampling interval into the second run,
    # without changing the nonoverlapping child lifetimes.
    first = matched[0] / 'rank-0/record.json'
    end = json.loads((rotated[0] / 'rank-0/record.json').read_text())['endedAt']
    with edited({first: json.loads(first.read_text()) | {'sampleEnd': end}}):
        withhold(command, 'invalid_run_order')
    with edited({record: row | {'sampleEnd': row['startedAt']}}):
        withhold(command, 'invalid_counter_window')
    # The two local rank sets are both {0,1}, but ranks 1 and 3 are in
    # the opposite worker directories. Never label this a block placement.
    with TemporaryDirectory() as tmp:
        crossed = [Path(tmp) / str(i) for i in (0, 1)]
        for rank in range(4):
            shutil.copytree(matched[rank // 2] / f'rank-{rank}', crossed[(rank in (1, 2))] / f'rank-{rank}')
        withhold(TRIAL + ['pair', '--peers', '--control', *rotated, '--candidate', *crossed],
                 'noncontiguous_workers')
    changes = {}
    for folder in (d for root in matched for d in root.glob('rank-*')):
        path, trace = folder / 'record.json', folder / 'nccl.log'
        meta = json.loads(path.read_text())
        native = '/var/run/nvidia-topologyd/virtualTopology.xml'
        changes[path] = meta | {'xmlInput': 'native', 'xmlPath': native}
        changes[trace] = ''.join(line.replace(meta['xmlPath'], native) for line in trace.read_text().splitlines(True)
                                 if 'NCCL_TOPO_FILE set by environment' not in line)
    with edited(changes):
        call(TRIAL + ['inspect', *matched], env)
        withhold(command, 'unmatched_peer_patterns')
    with edited({log: log.read_text() + log.read_text().split('NCCL INFO')[0] +
                 'NCCL INFO NCCL_NET_GDR_READ set by environment to 0.\n'}):
        withhold(command, 'invalid_rank_log')
    for root in matched:
        changed = {}
        for entry in root.glob('rank-*/record.json'):
            meta = json.loads(entry.read_text())
            meta['target']['podUID'] = 'private-replacement'
            changed[entry] = meta
        with edited(changed):
            withhold(command, 'unmatched_inputs')
    with edited({log: log.read_text().replace('mlx5_ib7:1/IB', 'mlx5_ib7:1/RoCE')}):
        withhold(command, 'invalid_rank_log')
    # A positive delta alone can be unrelated background traffic. Even one
    # missing byte below the timed out-of-place volume invalidates the arm.
    for folder, field in ((rotated[0] / 'rank-0', 'txBytes'), (matched[1] / 'rank-2', 'rxBytes')):
        path = folder / 'after.json'
        snapshot = json.loads(path.read_text())
        snapshot['devices']['0107:00:00.0']['ports'][0][field] -= 1
        with edited({path: snapshot}):
            withhold(command, 'insufficient_peer_volume')
    for field, value, reason in [('peerPattern', 'rotated', 'changed_peer_matrix'),
                                 ('exitCode', 1, 'failed_process'), ('setupSha256', 'f' * 64, 'unmatched_inputs')]:
        with edited({record: row | {field: value}}):
            withhold(command, reason)
    # Remove both endpoints of a direction, leaving a balanced-looking
    # partial log. Also reject a ring-only connection for the same peers.
    sender = matched[0] / 'rank-1/nccl.log'
    for change in ('', 'ring'):
        updates = {}
        for file in (sender, log):
            lines = file.read_text().splitlines(keepends=True)
            updates[file] = ''.join(line if '1[6] -> 3[6]' not in line else
                                    line.replace('Channel 00/1', 'Channel 00/0').replace('/Shared', '')
                                    if change else '' for line in lines)
        with edited(updates):
            withhold(command, 'unverified_network_peers')
    stdout = matched[0] / 'rank-0/stdout.txt'
    for old, new, reason in [('0 uint8', '4194304 uint8', 'invalid_results'),
                             ('31.46 0', '31.46 1', 'incorrect_result'), ('N/A', '0', 'invalid_results'),
                             ('validation: 1', 'validation: 0', 'invalid_results'),
                             ('alltoallv_perf', 'all_reduce_perf', 'invalid_results')]:
        with edited({stdout: stdout.read_text().replace(old, new)}):
            withhold(command, reason)
    print('PASS: switched matrices, missing directions, ring-only setup, failed checks and mixed inputs withheld')


def path_controls(command, runs, env):
    def compared():
        result = json.loads(call(command, env).stdout)
        if len(result['rows']) != 1 or result['rows'][0]['matchedTimeUs'] != 400:
            raise RuntimeError('lost a complete out-of-place timing')
        return result

    local = runs['local'][0]
    file = local / 'rank-0/nccl.log'
    ring = next(line for line in file.read_text().splitlines(True) if ' via P2P/' in line).replace('00/1', '00/0')
    with edited({file: file.read_text() + ring}):
        call(TRIAL + ['inspect', local], env)

    logs = {f: f.read_text() for root in runs['matched'] for f in root.glob('rank-*/nccl.log')}
    extra = {f: text + ''.join(line.replace('00/1', '00/0').replace('/Shared', '')
                               for line in text.splitlines(True) if 'via NET/' in line) for f, text in logs.items()}
    with edited(extra):
        if compared()['candidate']['ib'] != 8:
            raise RuntimeError('auxiliary ring setup changed peer accounting')
    with edited({f: text.replace('/GDRDMA', '').replace('/flush=None', '') for f, text in logs.items()}):
        if compared()['candidateFindings'] != ['non_gdr_channel']:
            raise RuntimeError('known host staging was not distinguished from missing evidence')
    with edited({f: text.replace('NET/IB/1', 'NET/IB/tmp').replace('NET/IB/0', 'NET/IB/1')
                 .replace('NET/IB/tmp', 'NET/IB/0') for f, text in logs.items()}):
        if compared()['candidateFindings'] != ['nonlocal_port']:
            raise RuntimeError('a measured nonlocal path disappeared')
    path = runs['matched'][0] / 'rank-0/after.json'
    extra_port = json.loads(path.read_text())
    extra_port['devices']['0101:00:00.0']['ports'][0]['txBytes'] += 1
    with edited({path: extra_port}):
        if compared()['candidateFindings'] != ['unexplained_port_activity']:
            raise RuntimeError('traffic on an unused port was hidden')
    path = runs['matched'][0] / 'rank-0/stdout.txt'
    with edited({path: path.read_text().replace('31.46 0 600 27.96 20.97 N/A', '0.00 0 0 0.00 0.00 N/A')}):
        compared()
    print('PASS: only peer setups count; known poor paths stay visible; ignored dense columns do not gate time')


def multichannel_controls(command, runs, env):
    def twice(roots):
        return {f: ''.join(
            line.replace('00/1', '02/1') + line.replace('00/1', '03/1') if 'Channel 00/1' in line
            else line.replace(GEOMETRY, TWO_CHANNELS) for line in f.read_text().splitlines(keepends=True))
                for root in roots for f in root.glob('rank-*/nccl.log')}

    def withhold(argv, changes, reason, *, pair=True):
        with edited(changes):
            result = json.loads(call(argv, env, 1).stdout)
        if (result['status'] == 'observed' or (pair and result.get('rows')) or reason not in result['reasons']
                or any(private in json.dumps(result) for private in ('mlx5', 'worker-', '0xabc', 'foreign-fixture'))):
            raise RuntimeError('expected private refusal for ' + reason)

    two_channels = twice(runs['rotated'] + runs['matched'])
    withhold(command, twice(runs['matched']), 'changed_peer_channels')
    with edited(two_channels):
        report = json.loads(call(command, env).stdout)
        if report['candidate']['ib'] != 16 or report['control']['ib'] != 16 or not report['rows']:
            raise RuntimeError('complete two-channel peer capture was withheld')

    def change_matched_edge(transform):
        return {f: ''.join(transform(line) if 'Channel 03/1' in line and '0[7] -> 2[7]' in line
                           else line for line in text.splitlines(keepends=True))
                if f.parent.parent in runs['matched'] else text for f, text in two_channels.items()}

    withhold(command, change_matched_edge(lambda _: ''), 'unverified_network_peers')
    for invalid_channel in ('00', '04'):
        withhold(command, change_matched_edge(lambda line: line.replace('03/1', invalid_channel + '/1')),
                 'unverified_network_peers')
    # The base isn't implicit in the captured MPI rank order. A valid stripe may wrap.
    with edited({f: text.replace('Channel 02/1', 'Channel 00/1') for f, text in two_channels.items()}):
        call(command, env)

    file = runs['matched'][0] / 'rank-0/nccl.log'
    text = two_channels[file]
    for changed, reason in (
        (text.replace(TWO_CHANNELS, TWO_CHANNELS.replace('4 p2p channels', '8 p2p channels')),
         'unverified_peer_channel_geometry'),
        (''.join(line for line in text.splitlines(keepends=True) if TWO_CHANNELS not in line),
         'unverified_peer_channel_geometry'),
        (''.join(line for line in text.splitlines(keepends=True) if ' - Init START' not in line),
         'unverified_peer_channel_geometry'),
        (text.replace(TWO_CHANNELS, TWO_CHANNELS.replace('4 p2p channels', '3 p2p channels')), 'invalid_rank_log'),
        (text.replace(TWO_CHANNELS, TWO_CHANNELS.replace('2 p2p channels per peer', '8 p2p channels per peer')),
         'invalid_rank_log'),
        (re.sub(r'^.*p2p channels per peer\n', lambda m: m[0] * 2, text, flags=re.M), 'invalid_rank_log'),
        (re.sub(r'^([^:]+)(:.*p2p channels per peer)$', r'foreign-fixture\2', text, flags=re.M), 'invalid_rank_log'),
        (re.sub(r'\[0\]( NCCL INFO .*p2p channels per peer)', r'[1]\1', text), 'invalid_rank_log'),
    ):
        if changed == text:
            raise RuntimeError('peer geometry fixture mutation did not apply')
        withhold(command, two_channels | {file: changed}, reason)

    local = runs['local']
    inspect = TRIAL + ['inspect', *local]
    local_channels = twice(local)
    with edited(local_channels):
        report = json.loads(call(inspect, env).stdout)
        if report['workers'][0]['localTransport']['p2p'] != 4:
            raise RuntimeError('complete two-channel local peer capture was withheld')
    file = local[0] / 'rank-0/nccl.log'
    partial = ''.join(line for line in local_channels[file].splitlines(keepends=True) if 'Channel 03/1' not in line)
    withhold(inspect, local_channels | {file: partial}, 'unverified_local_peers', pair=False)
    print('PASS: full cyclic channel stripes only; missing, malformed and foreign geometry withheld')


def save_cohort(root, template, pattern):
    request = deepcopy(template)
    request['workload'] = pattern
    observed = datetime.now(timezone.utc).isoformat()
    for w in request['workers']:
        grant = w['grant']
        w['observedAt'] = grant['observedAt'] = observed
        grant.update(workload=pattern, authority=request['authority'], generation=request['generation'],
                     fabric=request['fabric'])
        grant['nccl']['pxnUnset'] = True
        # This experiment grants one local port per GPU, not a spare.
        grant['nicPCI'].pop()
        grant['nicGUIDs'].pop()
    if pattern == 'matched':
        request['workers'].reverse()
    path = root / ('private-' + pattern) / 'cohort.json'
    path.parent.mkdir()
    path.write_text(json.dumps(request))
    return path


def check_rails(command, cohorts, env, swapped):
    comparison = command + ['--peer-cohorts', cohorts['rotated'], cohorts['matched']]
    reply = call(comparison, env)
    result = json.loads(reply.stdout)
    rails = result['peerRails']
    if (rails['rankRailIndexes'] != [0, 1, 0, 1] or rails['leafStatus'] != 'match'
            or rails['control']['crossRailSetups'] != 0 or rails['candidate']['crossRailSetups'] != 0
            or result['rows'][0]['timeChangePct'] != -20):
        raise RuntimeError('missing actual grant or endpoint rail comparison')
    # Different local positions can still exchange on the same rail via a relay.
    for key, dst, proxy, rail in [('control', 3, 1, 1), ('candidate', 2, None, 0)]:
        arm = rails[key]
        path, = (d for d in arm['directions'] if d['sender'] == 0)
        if (path != dict(sender=0, receiver=dst, proxy=proxy, sendRailIndex=rail, receiveRailIndex=rail,
                         sendGdr=True, receiveGdr=True, channels=1)
                or [(p['worker'], p['railIndex'], p['txBytes'], p['rxBytes']) for p in arm['ports']]
                != [(w, r, 335544320, 335544320) for w in range(2) for r in range(2)]):
            raise RuntimeError('peer rail evidence ignored proxy identity or double-counted a port')
    if reply.stderr or any(s in reply.stdout for s in ('private-', 'mlx5', 'GPU-', 'worker-', 'pod-', ':00:00.0')):
        raise RuntimeError('peer report exposed private identities')
    unknown = {file: json.loads(file.read_text()) for file in cohorts.values()}
    for request in unknown.values():
        for w in request['workers']:
            for port in w['evidence']['ports']:
                del port['leaf']
    with edited(unknown):
        replay = json.loads(call(comparison, env).stdout)
        if replay['peerRails'] != rails | {'leafStatus': 'unknown'}:
            raise RuntimeError('a missing first switch changed the independent rail join')
    alternate = {file: json.loads(file.read_text()) for file in cohorts.values()}
    for request in alternate.values():
        peer, = (w for w in request['workers'] if w['instance'] == swapped['instance'])
        peer['pciMap'] = swapped['pciMap']
        peer['evidence']['ports'] = swapped['evidence']['ports']
    with edited(alternate):
        other = json.loads(call(comparison, env).stdout)
        mapped = other['peerRails']
        if (mapped['rankRailIndexes'] != [0, 1, 1, 0] or mapped['leafStatus'] != 'match'
                or mapped['control']['crossRailSetups'] != 4 or mapped['candidate']['crossRailSetups'] != 4
                or other['candidateFindings'] != ['different_rail_endpoints']
                or other['controlFindings'] != ['different_rail_endpoints'] or other['rows'] != result['rows']):
            raise RuntimeError('rank positions or proxies hid unequal endpoint rails')
    print('PASS: matching leaf groups can still have different selected rails, including relayed sends')
    print('PASS: operator grants and setup rails joined independently of worker order or local rank')


def idle_grant_controls(comparison, matched, env):
    def reject(overrides, reason):
        with edited(overrides):
            refusal = trial['withheld_pair'](comparison, env, reason)
        if 'peerRails' in refusal or refusal['reasons'] != [reason]:
            raise RuntimeError('expected isolated peer refusal: ' + reason)

    # Keep both granted HCAs visible. Both matched peers now use the first
    # port on each worker, with the entire timed payload on that port alone.
    changes = {}
    for worker in matched:
        for log in worker.glob('rank-*/nccl.log'):
            changes[log] = log.read_text().replace('NET/IB/1/', 'NET/IB/0/')
        before, = worker.glob('rank-*/before.json')
        view = json.loads(before.read_text())
        for field in ('txBytes', 'rxBytes'):
            view['devices']['0108:00:00.0']['ports'][0][field] += 671088640
        changes[before.with_name('after.json')] = view
    with edited(changes):
        result = json.loads(call(comparison, env).stdout)
        rails = result['peerRails']
        expected = [dict(worker=w, railIndex=r, idle=idle, txBytes=size, rxBytes=size)
                    for w in range(2) for r, idle, size in [(0, False, 671088640), (1, True, 0)]]
        if (rails['rankRailIndexes'] != [0, 1, 0, 1] or rails['candidate']['ports'] != expected
                or any(p['idle'] for p in rails['control']['ports'])
                or result['candidateFindings'] != ['nonlocal_port'] or result['rows'][0]['timeChangePct'] != -20):
            raise RuntimeError('idle grants changed the rank map, selected-port bytes or peer comparison')
        directions = {(d['sender'], d['receiver'], d['sendRailIndex'], d['receiveRailIndex'])
                      for d in rails['candidate']['directions']}
        if directions != {(src, dst, 0, 0) for src, dst in enumerate(PEERS['matched'])}:
            raise RuntimeError('peer setups must identify the selected rail, not the idle one')
        # A missing direction cannot hide behind another pair's traffic.
        logs = (matched[0] / 'rank-1/nccl.log', matched[1] / 'rank-3/nccl.log')
        reject({f: ''.join(line for line in f.read_text().splitlines(True) if '1[6] -> 3[6]' not in line)
                for f in logs}, 'unverified_network_peers')
        after = matched[0] / 'rank-0/after.json'
        missing = deepcopy(changes[after])
        del missing['devices']['0107:00:00.0']
        reject({after: missing}, 'missing_granted_device')
        for pci, field, delta, reason in [
            ('0107:00:00.0', 'txBytes', 1, 'unexplained_port_activity'),
            ('0101:00:00.0', 'rxBytes', 1, 'unexplained_port_activity'),
            ('0107:00:00.0', 'txBytes', -1, 'invalid_counter_interval'),
            ('0107:00:00.0', 'rxBytes', None, 'invalid_counter_interval'),
            ('0108:00:00.0', 'rxBytes', -1, 'insufficient_peer_volume'),
        ]:
            altered = deepcopy(changes[after])
            port = altered['devices'][pci]['ports'][0]
            if delta is None:
                del port[field]
            else:
                port[field] += delta
            reject({after: altered}, reason)
    print('PASS: complete reciprocal setups can share one granted port while the other stays idle')


def cohort_controls(command, cohorts, runs, env):
    later, earlier = cohorts['rotated'], cohorts['matched']
    options = ['--peer-cohorts', later, earlier]

    def withheld(changes, reason, argv=None):
        with edited(changes):
            reply = call(argv or command + options, env, 1)
        result = json.loads(reply.stdout)
        if result != dict(status='incomplete', reasons=[reason]) or reply.stderr:
            raise RuntimeError('expected only a private peer grant refusal: ' + reason)

    # Neither the physical wiring nor the grant can be inferred from rank order.
    current = json.loads(later.read_text())
    old = json.loads(earlier.read_text())
    end = max(json.loads(p.read_text())['sampleEnd'] for w in runs['rotated'] for p in w.glob('rank-*/record.json'))
    for change, reason in [({'capacityVerified': False}, 'unverified_peer_grant'),
                           ({'authority': 'private-other'}, 'unverified_peer_grant'),
                           ({'peerPodUIDs': ['private-old']}, 'unverified_peer_grant'),
                           ({'nicGUIDs': ['0' * 16] * 2}, 'unverified_peer_grant'),
                           ({'expiresAt': end}, 'unverified_peer_grant'),
                           ({'observedAt': old['workers'][0]['observedAt']}, 'reused_observation')]:
        altered = deepcopy(current)
        altered['workers'][1]['grant'].update(change)
        withheld({later: altered}, reason)
    changed = deepcopy(current)
    changed['workers'][0]['grant']['nccl']['pxnUnset'] = False
    withheld({later: changed}, 'unverified_peer_runtime')
    withheld({later: later.read_text().replace('pod-worker-1', 'private-replacement')}, 'unmatched_grant')
    withheld({later: later.read_text().replace('private-leaf-r1', 'private-new')}, 'changed_peer_cohort')
    withheld({later: later.read_text().replace('"g1"', '"g2"')}, 'changed_peer_cohort')
    withheld({later: '{"private-key":1,"private-key":2}'}, 'invalid_capture')
    partial = deepcopy(current)
    host = partial['workers'][0]
    host['evidence']['ports'] = [p for p in host['evidence']['ports'] if p['rail'] != 'r0']
    withheld({later: partial}, 'unverified_peer_rails')
    for state, reason in [('2: INIT', 'unverified_peer_rails'), ('1: DOWN', 'ineligible_peer_rails')]:
        changed = deepcopy(current)
        changed['workers'][0]['pciMap']['devices']['0108:00:00.0']['ports'][0]['state'] = state
        withheld({later: changed}, reason)
    withheld({earlier: old | {'fabric': 'private-other'}}, 'ineligible_peer_rails')
    print('PASS: unknown rail evidence and known exclusions give distinct private, incomplete results')
    # Identical bad values across both arms must fail on their own merits,
    # not just because a change would break the cross-run comparison.
    for leaf, files in [(None, (earlier, later)), ('Unknown', (earlier, later)),
                        (['private-leaf'], (earlier,)), ('private/bad', (later,))]:
        invalid = {path: json.loads(path.read_text()) for path in files}
        for request in invalid.values():
            for worker in request['workers']:
                next(p for p in worker['evidence']['ports'] if p['rail'] == 'r0')['leaf'] = leaf
        withheld(invalid, 'invalid_peer_leaf')
    print('PASS: only an omitted leaf permits a rail-only join; invalid values fail in either arm')
    # Coherent but reversed across both arms: every local PCI pair is valid,
    # but the operator assertion contradicts the worker's observed GPU order.
    reversed_grants = {f: json.loads(f.read_text()) for f in (earlier, later)}
    for data in reversed_grants.values():
        for host in data['workers']:
            for field in ('gpuPCI', 'gpuUUIDs'):
                host['grant'][field].reverse()
    withheld(reversed_grants, 'rank_gpu_mismatch')
    worker = runs['rotated'][1]
    log = worker / 'rank-3/nccl.log'
    withheld({log: log.read_text().replace('mlx5_ib7:1/IB', 'mlx5_ib5:1/IB')}, 'hca_set_mismatch')
    file = worker / 'rank-2/after.json'
    view = json.loads(file.read_text())
    view['devices']['0107:00:00.0']['ports'][0]['guid'] = '9876123400004321'
    withheld({file: view}, 'port_changed')
    withheld({}, 'invalid_peer_mode', command + options * 2)
    withheld({}, 'invalid_peer_mode', [arg for arg in command if arg != '--peers'] + options)
    if 'peerRails' in json.loads(call(command, env).stdout):
        raise RuntimeError('ordinary peer timings invented an allocation or rail map')
    print('PASS: grant scope, actual devices, lifetime and unchanged operator evidence gate the entire pair')
    idle_grant_controls(command + options, runs['matched'], env)


def verify(root, agent, benchmark):
    env = {'PATH': os.environ['PATH'], 'HOME': str(root)}
    example = trial['PYTHON'] + [trial['ROOT'] / 'test/verify-reporting.py', agent, '--example', '--aligned']
    template = json.loads(call(example, env).stdout)
    swapped = json.loads(call(example[:-1], env).stdout)['workers'][1]
    workers = deepcopy(template['workers'])
    for worker in workers:
        # A normal worker capture has no operator rail labels.
        for key in ('railProfile', 'fabric', 'expiresAt'):
            del worker['pciMap'][key]
        for device in worker['pciMap']['devices'].values():
            for port in device.get('ports', []):
                del port['rail']
    runs, cohorts = {}, {}
    for pattern in PEERS:
        if pattern != 'local':
            cohorts[pattern] = save_cohort(root, template, pattern)
        runs[pattern] = capture(root, workers, env, pattern)
    print('PASS: three single-communicator matrices, no preflight writes, one verified peer per rank')
    for pattern, outputs in runs.items():
        report = json.loads(call(TRIAL + ['inspect', *outputs], env).stdout)
        if (report['kind'] != 'peer_matrix_capture' or not report['correct'] or report['status'] != 'observed'
                or report['peerPattern'] != pattern or report['peerRanks'] != PEERS[pattern]
                or report['rows'] != [dict(bytes=16777216, timeUs=400 if pattern == 'matched' else 500)]
                or report['channels']['proxy'] != (4 if pattern == 'rotated' else 0)):
            raise RuntimeError('incomplete peer evidence or a dense/in-place performance claim')
    print('PASS: peer directions, relay setups, checked out-of-place time only')
    control, candidate = runs['rotated'], runs['matched']
    command = TRIAL + ['pair', '--peers', '--control', *control, '--candidate', *candidate[::-1]]
    comparison = json.loads(call(command, env).stdout)
    if (comparison['kind'] != 'peer_matrix_pair' or comparison['control']['proxy'] != 4
            or comparison['candidate']['proxy'] != 0 or comparison['status'] != 'observed'
            or comparison['rows'] != [dict(bytes=16777216, rotatedTimeUs=500, matchedTimeUs=400, timeChangePct=-20)]):
        raise RuntimeError('expected fixed-GPU peer comparison, not AllReduce throughput')
    print('PASS: peer rotation isolated from rank, GPU and worker order')
    check_rails(command, cohorts, env, swapped)
    cohort_controls(command, cohorts, runs, env)
    negative_controls(command, runs, env)
    path_controls(command, runs, env)
    multichannel_controls(command, runs, env)
    if benchmark:
        trial['check_native'](root / 'local/worker-0', workers[0], env, benchmark.resolve(strict=True), peer=True)


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('agent', type=Path)
    parser.add_argument('--benchmark', type=Path, help='trusted MPI alltoallv_perf; CUDA hidden for startup only')
    args = parser.parse_args()
    with TemporaryDirectory() as tmp:
        verify(Path(tmp), args.agent.resolve(strict=True), args.benchmark)
