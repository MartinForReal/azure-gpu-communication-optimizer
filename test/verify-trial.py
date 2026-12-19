"""Rehearse the benchmark CLI on Linux using synthetic devices and ranks only."""

import argparse
from copy import deepcopy
import json
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory


ROOT = Path(__file__).resolve().parents[1]
PYTHON = [sys.executable, '-B']
PLANNER = PYTHON + [ROOT / 'scripts/compare-rails.py']
TRIAL = PYTHON + [ROOT / 'scripts/nccl-trial.py']


def call(command, env, code=0, data=None):
    result = subprocess.run(command, env=env, text=True, capture_output=True, timeout=15,
                            input=json.dumps(data) if data is not None else None)
    if result.returncode != code:
        raise RuntimeError(f'{Path(command[2]).name}: expected {code}, got {result.returncode}: '
                           f'{result.stderr[:300]} {result.stdout[:250]}')
    return result


def target(worker):
    grant = worker['grant']
    return dict(AGCO_TRIAL_WORKLOAD=grant['workload'], AGCO_TRIAL_INSTANCE=grant['instance'],
                AGCO_TRIAL_POD_UID=grant['podUID'])


def executable(path, body):
    path.write_text(f'#!{sys.executable}\n' + body)
    path.chmod(0o700)
    return path


def rank_env(worker, rank, size=4):
    return dict(target(worker), OMPI_COMM_WORLD_RANK=str(rank), OMPI_COMM_WORLD_SIZE=str(size),
                OMPI_COMM_WORLD_LOCAL_RANK=str(rank % 2), OMPI_COMM_WORLD_LOCAL_SIZE='2',
                NCCL_TOPO_FILE=str(ROOT / 'profiles/ndv5-topo.xml'))


def rehearse(root, bundle, env, mode):
    """Create private captures through the public commands, with swapped wiring."""
    sys.path.insert(0, str(ROOT))
    from test_nccl_channels import sample_log
    from test_nccl_results import sample_output

    bundle = deepcopy(bundle)
    workers = bundle['workers']
    baseline = mode.startswith('xml-')
    for worker in workers:
        worker['grant']['workload'] = bundle['workload'] = 'try-' + mode
    gpu = ['000c:00:00.0', '000b:00:00.0', '000b:00:00.0', '000c:00:00.0']
    outputs = []
    for index, worker in enumerate(workers):
        folder = root / mode / str(index)
        folder.mkdir(parents=True)
        outputs.append(folder / 'results')
        arm = mode.split('-')[1]
        if baseline:
            source = ['baseline', '--sku', worker['pciMap']['sku']]
        else:
            flag = '--suggest-rail-ids' if mode.startswith('rail-') else '--suggest-hcas'
            selection = call(PLANNER + [flag, '--worker-plan', arm], env | target(worker), data=bundle)
            plan = folder / 'plan.json'
            plan.write_text(selection.stdout)
            source = [mode, '--plan', plan]
        (folder / 'snapshot.json').write_text(json.dumps(worker['pciMap']))
        probe = executable(folder / 'agent', """import json
from pathlib import Path
root = Path(__file__).parent
snapshot = json.loads((root / 'snapshot.json').read_text())
if (root / 'completed').exists():
    for pci in ('0107:00:00.0', '0108:00:00.0'):
        port = snapshot['devices'][pci]['ports'][0]
        port['txBytes'] += 40000
        port['rxBytes'] += 36000
print(json.dumps(snapshot))
""")
        tags = mode == 'rail-candidate'
        order = [7, 6] if not index else [6, 7]
        names = [f'mlx5_ib{number}:1' + (f':{rail}' if tags else '') for rail, number in enumerate(order)]
        expected = None if baseline or mode == 'prune-control' else '=' + ','.join(names)
        for local in range(2):
            rank, peer, net = index * 2 + local, (1 - index) * 2 + local, order[local] - 6
            job = env | rank_env(worker, rank)
            if mode == 'xml-control':
                del job['NCCL_TOPO_FILE']
            opens = ['Loading topology file ' + job['NCCL_TOPO_FILE']] if 'NCCL_TOPO_FILE' in job else []
            log = sample_log(rank, 4, gpu[rank], expected, sorted(names), opens + [
                f'Channel 00/0 : {rank}[0] -> {peer}[0] [send] via NET/IB/{net}/GDRDMA',
                f'Channel 00/0 : {peer}[0] -> {rank}[0] [receive] via NET/IB/{net}/GDRDMA/flush=Always',
            ])
            if arm == 'control':
                log = log.replace('commId 0xabc', 'commId 0xdef')
            results = sample_output(gpu) if rank == 0 else ''
            (folder / 'input.json').write_text(json.dumps([expected, log, results]))
            bench = executable(folder / 'all_reduce_perf', """import json, os
from pathlib import Path
expected, log, results = json.loads(Path(__file__).with_name('input.json').read_text())
assert os.getenv('NCCL_IB_HCA') == expected
Path(os.environ['NCCL_DEBUG_FILE']).write_text(log)
Path(__file__).with_name('completed').touch()
print(results, end='')
""")
            call(TRIAL + ['run', *source, '--agent', probe, '--binary', bench,
                          '--output', outputs[index]], job)
    return outputs


def check_local(root, worker, env):
    sys.path.insert(0, str(ROOT))
    from test_nccl_channels import sample_log
    from test_nccl_results import sample_output

    gpu = ['000c:00:00.0', '000b:00:00.0']
    ids = root / 'identity'
    ids.mkdir()
    for key in ('workload', 'instance', 'podUID'):
        (ids / key).write_text(worker['grant'][key] + '\n')
    # A GPU-only control must not depend on UUIDs of invisible devices or any IB link.
    snapshot = deepcopy(worker['pciMap'])
    for pci, device in snapshot['devices'].items():
        if pci not in gpu:
            device.pop('uuid', None)
        if device['kind'] == 'ib':
            device['ports'][0]['state'] = '1: DOWN'
    (root / 'snapshot.json').write_text(json.dumps(snapshot))
    for rank in range(2):
        log = sample_log(rank, 2, gpu[rank], None, [], [])
        bench = executable(root / 'all_reduce_perf', f"""import os
from pathlib import Path
Path(os.environ['NCCL_DEBUG_FILE']).write_text({log!r})
print({sample_output(gpu) if not rank else ''!r}, end='')
""")
        job = env | {k: v for k, v in rank_env(worker, rank, 2).items() if k.startswith('OMPI_')}
        run = TRIAL + ['run', 'baseline', '--sku', worker['pciMap']['sku'], '--identity-dir', ids,
                       '--agent', root / 'agent', '--binary', bench, '--output', root / 'gpu-only']
        call(run, job | {'AGCO_TRIAL_POD_UID': 'retired'}, 1)
        call(run, job)
    summary = json.loads(call(TRIAL + ['inspect', root / 'gpu-only'], env).stdout)
    if (summary['scope'] != 'one_worker' or summary['topology'] != 'absent'
            or summary['channels']['ib'] or summary['channels']['crossRail'] is not None
            or summary['workers'][0]['ports']):
        raise RuntimeError('GPU-only control asserted fabric evidence')


def check_mpi(root, worker, env):
    """Real CPU rendezvous and Allreduce. This binary deliberately emits no NCCL log."""
    binary = root / 'all_reduce_perf'
    source = root / 'smoke.c'
    source.write_text(r"""#include <mpi.h>
#include <stdio.h>
#include <stdlib.h>
int main(int argc, char **argv) {
  int world = 0, rank = -1, sum = -1;
  MPI_Init(&argc,&argv);
  MPI_Comm_size(MPI_COMM_WORLD, &world);
  MPI_Comm_rank(MPI_COMM_WORLD, &rank);
  MPI_Allreduce(&rank,&sum,1,MPI_INT,MPI_SUM,MPI_COMM_WORLD);
  MPI_Finalize();
  printf("rank=%d world=%d sum=%d\n", rank, world, sum);
  return world != 2 || sum != 1 || rank != atoi(getenv("OMPI_COMM_WORLD_RANK"));
}
""")
    subprocess.run(['mpicc', '-o', binary, source], check=True, timeout=30)
    command = ['mpirun', '--host', 'localhost:2', '-np', '2', '--bind-to', 'none',
               '--map-by', 'ppr:2:node:oversubscribe', '--timeout', '30', *TRIAL]
    output = root / 'mpi'
    options = ['baseline', '--sku', worker['pciMap']['sku'], '--output', output,
               '--agent', root / 'agent', '--binary', binary]
    for action in ('check', 'run'):
        subprocess.run(command + [action, *options], env=env | target(worker), check=True, timeout=40)
    for i in range(2):
        if (output / f'rank-{i}/stdout.txt').read_text().strip() != f'rank={i} world=2 sum=1':
            raise RuntimeError('missing real CPU MPI result')
    call(TRIAL + ['inspect', output], env, 1)  # CPU success is not an NCCL result.
    print('PASS: real CPU Open MPI Allreduce through the rank wrapper (no NCCL)')


def check(agent, root, mpi):
    env = {'PATH': os.environ['PATH'], 'HOME': str(root)}
    bundle = json.loads(call(PYTHON + [ROOT / 'test/verify-reporting.py', agent, '--example'], env).stdout)
    first, second = bundle['workers']
    launch = env | target(second)
    cmd = PLANNER + ['--suggest-hcas', '--worker-plan', 'control']
    control = json.loads(call(cmd, launch, data=bundle).stdout)
    if control['hcaFilter'] is not None or control['mode'] != 'prune-control':
        raise RuntimeError('pruning changed the control')
    for change in [{'version': '2.32.6'}, {'crossNic': 0}, {'unmerged': False}]:
        mixed = deepcopy(bundle)
        mixed['workers'][0]['grant']['nccl'].update(change)
        if call(cmd, launch, 1, mixed).stdout:
            raise RuntimeError('mixed runtime generated a benchmark plan')
    doc = call(PLANNER + ['--suggest-rail-ids', '--worker-plan', 'candidate'], launch, data=bundle)
    private = root / 'worker.json'
    private.write_text(doc.stdout)
    # Only the two external binaries are substituted. Never read physical devices.
    (root / 'snapshot.json').write_text(json.dumps(second['pciMap']))
    probe = executable(root / 'agent', """from pathlib import Path
print(Path(__file__).with_name('snapshot.json').read_text())
""")
    bench = executable(root / 'all_reduce_perf', """import os, sys
from pathlib import Path
assert sys.argv[1:] == '-b 16M -e 1G -f 4 -g 1 -t 1 -w 5 -n 20 -c 1 -d float -o sum'.split()
assert os.environ['NCCL_DEBUG'] == 'INFO'
assert os.environ['NCCL_IB_HCA'] == '=mlx5_ib6:1:0,mlx5_ib7:1:1'
Path(os.environ['NCCL_DEBUG_FILE']).write_text('rank-private-log')
print('private-results')
""")
    job = env | rank_env(second, 2)
    capture = root / 'output'
    run = TRIAL + ['run', 'rail-candidate', '--plan', private, '--output', capture,
                   '--agent', probe, '--binary', bench]
    plan = json.loads(doc.stdout)
    for bad in [{'expiresAt': '2020-01-01T00:00:00Z'}, {'expiresAt': '2099-01-01T00:00:00Z'},
                {'mode': 'rail-control'}, {'hcaFilter': '=mlx5_ib6:1:1,mlx5_ib7:1:0'}, {'schema': True},
                {'gpus': next(iter(plan['gpus']))}, {'nics': {}}, {'gpus': first['grant']['gpuUUIDs']}]:
        private.write_text(json.dumps(plan | bad))
        if call(run, job, 1).stdout or capture.exists():
            raise RuntimeError('expired, mismatched or malformed plan reached the benchmark')
    private.write_text(doc.stdout)
    for key, value in [('AGCO_TRIAL_POD_UID', 'private-retired'), ('AGCO_TRIAL_INSTANCE', 'worker-1'),
                       ('AGCO_TRIAL_WORKLOAD', 'other'), ('NCCL_IB_HCA', ''), ('NCCL_DEBUG_FILE', 'private'),
                       ('NCCL_CROSS_NIC', '0'), ('NCCL_DEBUG', 'WARN'), ('OMPI_COMM_WORLD_SIZE', '2'),
                       ('NCCL_TOPO_FILE', str(private)), ('NCCL_TESTS_SPLIT', 'DIV 2')]:
        refused = call(run, job | {key: value}, 1)
        if refused.stdout or 'private' in refused.stderr.split('check ')[0] or capture.exists():
            raise RuntimeError(f'unsafe worker environment accepted or leaked: {key}')
    for mutation in [{'profileSHA256': 'wrong'}, {'source': 'profile-only'}, {'incompletePorts': True},
                     {'devices': first['pciMap']['devices']}]:
        (root / 'snapshot.json').write_text(json.dumps(second['pciMap'] | mutation))
        if call(run, job, 1).stdout or capture.exists():
            raise RuntimeError('invalid guest snapshot reached benchmark')
    (root / 'snapshot.json').write_text(json.dumps(second['pciMap']))
    conf = root / '.nccl.conf'
    for setting in ('NCCL_IB_HCA==private_override:1', 'NCCL_DEBUG_FILE=/private', 'NCCL_CROSS_NIC=0'):
        conf.write_text(setting + '\n')
        if call(run, job, 1).stdout or capture.exists():
            raise RuntimeError('benchmark overwrote NCCL config')
    conf.unlink()
    preflight = run.copy()
    preflight[3] = 'check'
    if call(preflight, job).stdout or capture.exists():
        raise RuntimeError('preflight launched a benchmark')
    result = call(run, job)
    slot = capture / 'rank-2'
    if (result.stdout or result.stderr or (slot / 'nccl.log').read_text() != 'rank-private-log'
            or (slot / 'stdout.txt').read_text().strip() != 'private-results'
            or json.loads((slot / 'record.json').read_text())['exitCode'] != 0
            or not (slot / 'before.json').is_file() or not (slot / 'after.json').is_file()
            or slot.stat().st_mode & 0o077):
        raise RuntimeError('incomplete or exposed benchmark capture')
    call(run, job, 1)  # An existing rank capture cannot be reused or overwritten.
    executable(bench, """import os
assert os.environ['NCCL_IB_HCA'] == '=user:1'
print('local baseline')
""")
    local = env | rank_env(second, 0, size=2) | {'NCCL_IB_HCA': '=user:1'}
    del local['NCCL_TOPO_FILE']
    baseline = TRIAL + ['run', 'baseline', '--sku', second['pciMap']['sku'],
                        '--output', root / 'local', '--agent', probe, '--binary', bench]
    call(baseline, local)
    record = json.loads((root / 'local/rank-0/record.json').read_text())
    if record['plan'] is not None or record['mode'] != 'baseline' or record['xmlSha256'] is not None:
        raise RuntimeError('unplanned intra-node baseline changed')
    partial = call(TRIAL + ['inspect', root / 'local'], env, 1)
    if json.loads(partial.stdout) != {'status': 'incomplete', 'reasons': ['incomplete_ranks']}:
        raise RuntimeError('partial GPU-only run not flagged')
    if mpi:
        check_mpi(root, second, env)
    check_local(root, second, env)
    print('PASS: synthetic benchmark handoff, preflight, private rank and unmodified local baseline')
    workers = rehearse(root, bundle, env, 'rail-candidate')
    report = call(TRIAL + ['inspect', *workers], env)
    observed = json.loads(report.stdout)
    if (observed['status'] != 'observed' or observed['ranks'] != 4 or not observed['correct']
            or observed['rows'][-1]['timeUs'] != 6400 or observed['channels']['gdr'] != 8
            or observed['channels']['crossRail'] != 0 or observed['channels']['nonlocal'] != 0
            or observed['workers'][1]['ports'][0]['txBytes'] != 40000
            or observed['workers'][1]['ports'][1]['rxBytes'] != 36000
            or observed['workers'][0]['ports'][0]['slot'] != 8
            or observed['workers'][1]['ports'][0]['slot'] != 7):
        raise RuntimeError('wrong controlled trial measurements')
    if observed['workers'][0]['paths'][0] != dict(rank=0, gpuSlot=8, sendSlots=[8], receiveSlots=[8]):
        raise RuntimeError('cannot identify the reference pair used by a rank')
    print('PASS: per-rank channel, transport, counter and benchmark join')
    folder = workers[0] / 'rank-0'
    original = {name: (folder / name).read_text() for name in
                ('record.json', 'after.json', 'nccl.log', 'stdout.txt')}

    def reject(file, replacement, reason):
        if replacement == original[file]:
            raise RuntimeError('ineffective negative fixture')
        path = folder / file
        try:
            path.write_text(replacement)
            response = call(TRIAL + ['inspect', *workers], env, 1)
            if reason not in json.loads(response.stdout)['reasons'] or response.stderr:
                raise RuntimeError(f'{reason} not diagnosed: {response.stdout[:200]}')
            if any(k in response.stdout for k in ('worker-', 'pod-', 'GPU-', 'mlx5', 'private', ':00:00')):
                raise RuntimeError('private data in report')
        finally:
            path.write_text(original[file])

    stdout = original['stdout.txt']
    reject('stdout.txt', stdout.replace('validation: 1', 'validation: 0'), 'invalid_results')
    reject('stdout.txt', stdout.replace('0 OK', '1 FAILED'), 'incorrect_result')
    log = original['nccl.log']
    for before, after, reason in [('/GDRDMA', '', 'non_gdr_channel'),
                                  ('NET/IB/1/GDRDMA', 'NET/Socket/0', 'non_ib_channel'),
                                  ('NET/IB/1', 'NET/IB/0', 'nonlocal_port'),
                                  ('NET/IB/1', 'NET/IB/0', 'different_rail_endpoints'),
                                  ('0xabc', '0xcafe', 'mixed_communicators'),
                                  ('Loading topology file', 'No topology file', 'topology_load_mismatch'),
                                  ('set to =', 'set to =private', 'wrong_effective_filter')]:
        reject('nccl.log', log.replace(before, after, 1), reason)
    (folder / 'nccl.log').write_text(log.replace('NET/IB/1', 'NET/IB/0', 1))
    bad_path = json.loads(call(TRIAL + ['inspect', *workers[::-1]], env, 1).stdout)
    if (bad_path['workers'][1]['paths'][0]['sendSlots'] != [7]
            or bad_path['workers'][1]['paths'][0]['receiveSlots'] != [8]
            or bad_path['channels']['crossRail'] != 1):
        raise RuntimeError('directional mispairing lost after reordering workers')
    (folder / 'nccl.log').write_text(log)
    reject('nccl.log', '\n'.join(line for line in log.splitlines() if '[send]' not in line),
           'unpaired_channel')
    for tx, reason in ((0, 'invalid_counter_interval'), (None, 'invalid_counter_interval'),
                       (68, 'idle_channel_port')):
        after = json.loads(original['after.json'])
        after['devices']['0108:00:00.0']['ports'][0]['txBytes'] = tx
        reject('after.json', json.dumps(after), reason)
    record = json.loads(original['record.json'])
    reject('record.json', json.dumps(record | {'exitCode': 1}), 'failed_process')
    reject('record.json', json.dumps(record | {'endedAt': record['plan']['expiresAt']}), 'expired_during_run')
    # A quiet extra port is expected, but unexplained traffic is not a clean interval.
    noisy = json.loads(original['after.json'])
    noisy['devices']['0101:00:00.0']['ports'][0]['txBytes'] += 4096
    reject('after.json', json.dumps(noisy), 'unexplained_port_activity')
    print('PASS: bad paths, mixed evidence, idle/reset ports, stale and incorrect results withheld')
    control = rehearse(root, bundle, env, 'rail-control')
    pair = TRIAL + ['pair', '--control', *control[::-1], '--candidate', *workers]
    comparison = json.loads(call(pair, env).stdout)
    if (comparison['experiment'] != 'rail' or comparison['rankPortsChanged']
            or comparison['rows'][0]['timeChangePct'] != 0 or comparison['rows'][-1]['busBwChangePct'] != 0):
        raise RuntimeError('unchanged rank-local paths presented as a gain')
    call(TRIAL + ['pair', '--control', *workers, '--candidate', *control], env, 1)
    path = folder / 'stdout.txt'
    path.write_text(stdout.replace('0 OK', '3 FAILED'))
    if json.loads(call(pair, env, 1).stdout)['rows']:
        raise RuntimeError('timing delta published for an incorrect result')
    path.write_text(stdout)
    for local in (0, 1):
        path = workers[0] / f'rank-{local}' / 'record.json'
        fields = json.loads(path.read_text())
        fields['target']['instance'] = fields['plan']['target']['instance'] = 'replacement'
        path.write_text(json.dumps(fields))
    if json.loads(call(pair, env, 1).stdout)['reasons'] != ['unmatched_inputs']:
        raise RuntimeError('replacement worker was not rejected')
    left = rehearse(root, bundle, env | {'NCCL_ALGO': 'Ring'}, 'prune-control')
    right = rehearse(root, bundle, env, 'prune-candidate')
    mismatched = call(TRIAL + ['pair', '--control', *left, '--candidate', *right], env, 1)
    if json.loads(mismatched.stdout)['reasons'] != ['unmatched_inputs']:
        raise RuntimeError('changed NCCL settings passed as a controlled comparison')
    left = rehearse(root, bundle, env, 'xml-control')
    right = rehearse(root, bundle, env, 'xml-candidate')
    unfiltered = TRIAL + ['pair', '--control', *left, '--candidate', *right]
    comparison = json.loads(call(unfiltered, env).stdout)
    if (comparison['experiment'] != 'xml' or comparison['candidate']['crossRail'] is not None
            or len(comparison['rows']) != 4):
        raise RuntimeError('unfiltered XML comparison asserted rail identity')
    # A complete, correct but non-GDR control can explain a diagnostic delta.
    trace = left[0] / 'rank-0/nccl.log'
    trace.write_text(trace.read_text().replace('/GDRDMA', '', 1))
    table = left[0] / 'rank-0/stdout.txt'
    table.write_text(table.read_text().replace('128.00', '256.00', 1)
                     .replace('131.07', '65.54', 1).replace('196.61', '98.30', 1))
    diagnostic = json.loads(call(unfiltered, env, 1).stdout)
    if (diagnostic['status'] != 'diagnostic_only' or diagnostic['controlReasons'] != ['non_gdr_channel']
            or diagnostic['rows'][0]['timeChangePct'] != -50 or diagnostic['candidateReasons']):
        raise RuntimeError('known GDR change was lost or presented as a clean comparison')
    for name in ('before.json', 'after.json'):
        path = right[0] / 'rank-0' / name
        guest = json.loads(path.read_text())
        guest['devices']['000c:00:00.0']['uuid'] = 'GPU-90000001-0000-4000-8000-000000000000'
        path.write_text(json.dumps(guest))
    if json.loads(call(unfiltered, env, 1).stdout)['reasons'] != ['unmatched_inputs']:
        raise RuntimeError('replacement device passed as a matched XML pair')
    print('PASS: matched A/B diagnostics without a speedup claim')


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('agent', type=Path)
    parser.add_argument('--mpi', action='store_true', help='also run a real two-process CPU Open MPI test on localhost')
    args = parser.parse_args()
    with TemporaryDirectory() as tmp:
        check(args.agent.resolve(strict=True), Path(tmp), args.mpi)
