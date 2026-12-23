"""Run the peer trial CLI with synthetic ranks. Never use a live device."""

import argparse
import json
import os
from pathlib import Path
import runpy
from tempfile import TemporaryDirectory


trial = runpy.run_path(str(Path(__file__).with_name('verify-trial.py')))
TRIAL, call, edited = (trial[key] for key in ('TRIAL', 'call', 'edited'))
PEERS = {'matched': [2, 3, 0, 1], 'rotated': [3, 2, 1, 0], 'local': [1, 0]}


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
    log = trial['sample_log'](rank, len(peers), gpu[rank], None, adapters, lines)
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


def capture(root, workers, env, pattern):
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
if (root / 'started').exists():
    for pci in ('0107:00:00.0', '0108:00:00.0'):
        port = view['devices'][pci]['ports'][0]
        port['txBytes'] += 335544320
        port['rxBytes'] += 335544320
print(json.dumps(view))
''')
        binary = trial['executable'](path / 'alltoallv_perf', '''import os, sys, time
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
(root.parent / f'ready-{rank}').touch()
for _ in range(500):
    if len(list(root.parent.glob('ready-*'))) == len(peers): break
    time.sleep(0.01)
else: raise RuntimeError('fixture ranks did not overlap')
Path(os.environ['NCCL_DEBUG_FILE']).write_bytes((root / f'log-{rank}').read_bytes())
sys.stdout.buffer.write((root / f'out-{rank}').read_bytes())
''')
        for rank in (index * 2, index * 2 + 1):
            job = env | trial['rank_env'](worker, rank, world)
            job.update(AGCO_TRIAL_WORKLOAD=pattern, TEST_PEERS=','.join(map(str, peers)))
            log, stdout = rank_outputs(pattern, job, rank)
            (path / f'log-{rank}').write_text(log)
            (path / f'out-{rank}').write_text(stdout)
            args = ['baseline', '--sku', worker['pciMap']['sku'], '--agent', agent,
                    '--binary', binary, '--output', output, '--expect-xml', 'explicit', '--peer-pattern', pattern]
            call(TRIAL + ['check', *args], job)
            if rank == 0:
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


def verify(root, agent, benchmark):
    env = {'PATH': os.environ['PATH'], 'HOME': str(root)}
    example = trial['PYTHON'] + [trial['ROOT'] / 'test/verify-reporting.py', agent, '--example', '--aligned']
    workers = json.loads(call(example, env).stdout)['workers']
    runs = {pattern: capture(root, workers, env, pattern) for pattern in PEERS}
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
    negative_controls(command, runs, env)
    if benchmark:
        trial['check_native'](root / 'local/worker-0', workers[0], env, benchmark.resolve(strict=True), peer=True)


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('agent', type=Path)
    parser.add_argument('--benchmark', type=Path, help='trusted MPI alltoallv_perf; CUDA hidden for startup only')
    args = parser.parse_args()
    with TemporaryDirectory() as tmp:
        verify(Path(tmp), args.agent.resolve(strict=True), args.benchmark)
