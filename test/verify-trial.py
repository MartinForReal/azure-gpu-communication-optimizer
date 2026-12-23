"""Rehearse with synthetic inputs. Optionally test native startup with GPUs hidden."""

import argparse
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from copy import deepcopy
from datetime import datetime, timedelta
import hashlib
import json
import os
from pathlib import Path
import runpy
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
try:
    from scripts.nccl_results import check_startup_failure
    from test_nccl_channels import filled_record, sample_log
    from test_nccl_results import sample_output
finally:
    sys.path.pop(0)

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


def pci_reader(root, agent):
    return executable(root / 'agent', f'''import os, sys
os.execv({str(agent)!r}, ['agent', '--sysfs', {str(root / 'sys')!r},
         '--gpu-proc', {str(root / 'proc')!r}, *sys.argv[1:]])
''')


def rank_env(worker, rank, size=4):
    return dict(target(worker), OMPI_COMM_WORLD_RANK=str(rank), OMPI_COMM_WORLD_SIZE=str(size),
                OMPI_COMM_WORLD_LOCAL_RANK=str(rank % 2), OMPI_COMM_WORLD_LOCAL_SIZE='2',
                NCCL_TOPO_FILE=str(ROOT) + '/./profiles/ndv5-topo.xml')


def rank_evidence(gpus, rank, log, control=False):
    # Both producers see the same host, process and CUDA ordinal. PCI slots
    # and CUDA ordinals can repeat across workers, and PIDs can repeat too.
    base = 2000 if control else 1000
    owner = f'worker-{rank // 2:03}:{base + rank}'
    log = log.replace(f'worker:{100 + rank}:123 [0]', f'{owner}:123 [{rank % 2}]')
    log = log.replace('cudaDev 0', f'cudaDev {rank % 2}')
    ordinals = [7 if pci == '000c:00:00.0' else 6 for pci in gpus]
    log = log.replace('nvmlDev 0', f'nvmlDev {ordinals[rank]}')
    for peer, nvml in enumerate(ordinals):
        log = log.replace(f'{peer}[0]', f'{peer}[{nvml}]')
    if rank:
        return log, ''
    table = sample_output(gpus)
    for index in range(len(gpus)):
        table = table.replace(f'Pid   {1000 + index} on worker-{index:03} device  0',
                              f'Pid   {base + index} on worker-{index // 2:03} device  {index % 2}')
    return log, table


def stand_in(folder, rank, log, results, expected=None, cross=None, *, device=None, pxn=None):
    # Real overlapping worker processes. Do not synthesize timestamps in good runs.
    (folder / f'input-{rank}.json').write_text(json.dumps([expected, cross, log, results, device, pxn]))
    return executable(folder / 'all_reduce_perf', """import json, os, re, time
from pathlib import Path
rank = int(os.environ['OMPI_COMM_WORLD_RANK'])
world = int(os.environ['OMPI_COMM_WORLD_SIZE'])
folder = Path(__file__).parent
expected, cross, log, results, device, pxn = json.loads((folder / f'input-{rank}.json').read_text())
assert os.getenv('NCCL_IB_HCA') == expected
assert os.getenv('NCCL_CROSS_NIC') == cross
assert os.getenv('NCCL_TESTS_DEVICE') == device
assert os.getenv('NCCL_PXN_DISABLE') == pxn
if device is not None or pxn is not None:
    assert os.environ['CUDA_VISIBLE_DEVICES'] == '7,6'
barrier = Path(os.environ['FIXTURE_WORLD'])
if 'FIXTURE_PIDS' in os.environ:
    (barrier / f'pid-{rank}').write_text(str(os.getpid()))
(barrier / f'ready-{rank}').touch()
for _ in range(500):
    if all((barrier / f'ready-{r}').exists() for r in range(world)):
        break
    time.sleep(0.01)
else:
    raise RuntimeError('synthetic rendezvous failed')
if 'FIXTURE_PIDS' in os.environ:
    log = re.sub(r':\\d+:123 ', f':{os.getpid()}:123 ', log)
    results = re.sub(r'(#\\s+Rank\\s+(\\d+) Group\\s+0 Pid)\\s+\\d+',
                     lambda m: m[1] + ' ' + (barrier / ('pid-' + m[2])).read_text(), results)
Path(os.environ['NCCL_DEBUG_FILE']).write_text(log)
(folder / 'completed').touch()
print(results, end='')
""")


def concurrent(jobs):
    with ThreadPoolExecutor(max_workers=len(jobs)) as pool:
        running = [pool.submit(call, cmd, job) for cmd, job in jobs]
        for proc in running:
            proc.result()


def rehearse(root, bundle, env, mode, *, placement_attempt=None, xml_input=None, host_counters=False):
    """Create private captures through the public commands, with swapped or aligned wiring."""
    bundle = deepcopy(bundle)
    workers = bundle['workers']
    baseline = mode.startswith('xml-')
    for worker in workers:
        if placement_attempt is None:
            worker['grant']['workload'] = bundle['workload'] = 'try-' + mode
        else:
            # A baseline --pci-map in the worker has no operator inventory.
            for key in ('fabric', 'railProfile', 'expiresAt'):
                del worker['pciMap'][key]
            for device in worker['pciMap']['devices'].values():
                for port in device.get('ports', []):
                    del port['rail']
    gpu = ['000c:00:00.0', '000b:00:00.0', '000b:00:00.0', '000c:00:00.0']
    cross = {'cross-control': '2', 'cross-candidate': '0'}.get(mode)
    aligned = cross is not None or placement_attempt is not None
    if aligned:
        gpu = gpu[:2] * 2
    outputs, jobs = [], []
    for index, worker in enumerate(workers):
        folder = root / mode / str(index)
        folder.mkdir(parents=True)
        outputs.append(folder / 'results')
        arm = mode.split('-')[1]
        if baseline:
            source = ['baseline', '--sku', worker['pciMap']['sku']]
            if xml_input:
                source.extend(['--expect-xml', xml_input])
            if host_counters:
                source.append('--host-counters')
        else:
            flag = {'rail': '--suggest-rail-ids', 'prune': '--suggest-hcas',
                    'cross': '--compare-cross-nic'}[mode.split('-')[0]]
            selection = call(PLANNER + [flag, '--worker-plan', arm], env | target(worker), data=bundle)
            plan = folder / 'plan.json'
            plan.write_text(selection.stdout)
            source = [mode, '--plan', plan]
        (folder / 'snapshot.json').write_text(json.dumps(worker['pciMap']))
        probe = executable(folder / 'agent', """import json
from pathlib import Path
root = Path(__file__).parent
snapshot = json.loads((root / 'snapshot.json').read_text())
if (root / 'completed').exists() and 'txBytes' in snapshot['devices']['0107:00:00.0']['ports'][0]:
    for pci in ('0107:00:00.0', '0108:00:00.0'):
        port = snapshot['devices'][pci]['ports'][0]
        port['txBytes'] += 40000
        port['rxBytes'] += 36000
print(json.dumps(snapshot))
""")
        tags = mode == 'rail-candidate'
        order = [7, 6] if not index or aligned else [6, 7]
        names = [f'mlx5_ib{number}:1' + (f':{rail}' if tags else '') for rail, number in enumerate(order)]
        expected = None if baseline or mode == 'prune-control' else '=' + ','.join(names)
        # The unfiltered control sees an extra adapter before the two
        # endpoints in the NET list. Keep using the same physical ports.
        discovered = sorted(names)
        if mode == 'prune-control':
            discovered.insert(0, 'mlx5_ib0:1')
        for local in range(2):
            rank, peer, net = index * 2 + local, (1 - index) * 2 + local, discovered.index(names[local])
            job = env | rank_env(worker, rank)
            if mode == 'xml-control' and xml_input != 'explicit':
                del job['NCCL_TOPO_FILE']
            opens = ['Loading topology file ' + job['NCCL_TOPO_FILE']] if 'NCCL_TOPO_FILE' in job else []
            if xml_input == 'explicit':
                # Pinned NCCL src/graph/topo.cc:2006-2012, before the open log.
                opens.insert(0, 'NCCL_TOPO_FILE set by environment to ' + job['NCCL_TOPO_FILE'])
            if mode.startswith('rail-') or aligned:
                for rail, name in enumerate(order):
                    effective, supplied = (rail, rail) if tags else (65536 + rail, -1)
                    opens.append(filled_record(f'mlx5_ib{name}', effective, supplied))
            if cross is not None:
                opens.append(f'NCCL_CROSS_NIC set by environment to {cross}.')
            log = sample_log(rank, 4, gpu[rank], expected, discovered, opens + [
                f'Channel 00/0 : {rank}[0] -> {peer}[0] [send] via NET/IB/{net}/GDRDMA',
                f'Channel 00/0 : {peer}[0] -> {rank}[0] [receive] via NET/IB/{net}/GDRDMA/flush=Always',
            ])
            if arm == 'control':
                log = log.replace('commId 0xabc', 'commId 0xdef')
            if placement_attempt is not None:
                log = log.replace('commId 0xabc', f'commId 0xabc{placement_attempt}')
            log, results = rank_evidence(gpu, rank, log, arm == 'control')
            bench = stand_in(folder, rank, log, results, expected, cross)
            job['FIXTURE_WORLD'] = str(root / mode)
            if host_counters:
                job['FIXTURE_PIDS'] = '1'
            cmd = TRIAL + ['run', *source, '--agent', probe, '--binary', bench, '--output', outputs[index]]
            jobs.append((cmd, job))
    concurrent(jobs)
    return outputs


def check_local(root, worker, env):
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
            del device['ports'][0]['rate']
    (root / 'snapshot.json').write_text(json.dumps(snapshot))
    jobs = []
    for rank in range(2):
        log, results = rank_evidence(gpu, rank, sample_log(rank, 2, gpu[rank], None, [], []))
        bench = stand_in(root, rank, log, results)
        job = env | {k: v for k, v in rank_env(worker, rank, 2).items() if k.startswith('OMPI_')}
        run = TRIAL + ['run', 'baseline', '--sku', worker['pciMap']['sku'], '--identity-dir', ids,
                       '--agent', root / 'agent', '--binary', bench, '--output', root / 'gpu-only']
        call(run, job | {'AGCO_TRIAL_POD_UID': 'retired'}, 1)
        jobs.append((run, job | {'FIXTURE_WORLD': str(root)}))
    concurrent(jobs)
    summary = json.loads(call(TRIAL + ['inspect', root / 'gpu-only'], env).stdout)
    if (summary['scope'] != 'one_worker' or summary['topology'] != 'absent'
            or summary['channels']['ib'] or summary['channels']['crossRail'] is not None
            or summary['workers'][0]['ports'] or summary['railTraffic'] is not None):
        raise RuntimeError('GPU-only control asserted fabric evidence')
    if summary['workers'][0]['localTransport']['status'] != 'unknown':
        raise RuntimeError('GPU-only timing established a local transport without setup records')
    # Re-run locally with the XML. Unavailable IB rates must not block a
    # GPU-only comparison or create a multi-rail claim.
    candidate = root / 'local-xml'
    candidate.mkdir()
    jobs = []
    for rank in range(2):
        job = env | rank_env(worker, rank, 2) | {'AGCO_TRIAL_WORKLOAD': 'local-xml'}
        log = sample_log(rank, 2, gpu[rank], None, [], ['Loading topology file ' + job['NCCL_TOPO_FILE']])
        log, results = rank_evidence(gpu, rank, log.replace('commId 0xabc', 'commId 0x123'))
        bench = stand_in(candidate, rank, log, results)
        run = TRIAL + ['run', *baseline_args(root, worker, candidate, bench)]
        jobs.append((run, job | {'FIXTURE_WORLD': str(candidate)}))
    concurrent(jobs)
    pair = TRIAL + ['pair', '--control', root / 'gpu-only', '--candidate', candidate]
    comparison = json.loads(call(pair, env).stdout)
    if comparison['railTraffic'] is not None or len(comparison['rows']) != 4:
        raise RuntimeError('GPU-only XML comparison depended on IB')
    path = root / 'gpu-only/rank-0/nccl.log'
    msg = 'worker-000:1000:123 [0] NCCL INFO Channel 01 : 0[7] -> 1[6] via SHM/direct\n'
    with edited({path: path.read_text() + msg}):
        report = json.loads(call(TRIAL + ['inspect', root / 'gpu-only'], env).stdout)
        if report['workers'][0]['localTransport'] != dict(status='observed', p2p=0, shm=1, indirect=0,
                                                         directions=[[0, 1]]):
            raise RuntimeError('missing the observed single-worker SHM setup')


LOCAL_MPI = ['mpirun', '--host', 'localhost:2', '-np', '2', '--bind-to', 'none',
             '--map-by', 'ppr:2:node:oversubscribe', '--timeout', '30']


def baseline_args(root, worker, output, binary):
    return ['baseline', '--sku', worker['pciMap']['sku'], '--output', output,
            '--agent', root / 'agent', '--binary', binary]


def check_native(root, worker, env, binary, *, peer=False):
    """Run the real MPI test through the worker with CUDA devices hidden."""
    launch = env | target(worker) | {'CUDA_VISIBLE_DEVICES': '-1'}
    if 'LD_LIBRARY_PATH' in os.environ:
        launch['LD_LIBRARY_PATH'] = os.environ['LD_LIBRARY_PATH']
    output = root / 'native'
    options = [*baseline_args(root, worker, output, binary), '--check-libs']
    if peer:
        options.extend(['--peer-pattern', 'local', '--expect-xml', 'absent',
                        '--peer-sha256', hashlib.sha256(binary.read_bytes()).hexdigest()])
    command = LOCAL_MPI + ['-x', 'CUDA_VISIBLE_DEVICES', *TRIAL]
    def start(phase):
        try:
            return subprocess.run(command + [phase, *options], env=launch, capture_output=True, timeout=45)
        except (OSError, subprocess.SubprocessError):
            raise RuntimeError('native MPI invocation failed') from None

    if start('check').returncode or output.exists():
        raise RuntimeError('native library check failed or created a capture')
    result = start('run')
    if result.returncode != 1:
        raise RuntimeError('expected the two worker wrappers to reject missing CUDA devices')
    for rank in range(2):
        folder = output / f'rank-{rank}'
        record = json.loads((folder / 'record.json').read_text())
        stdout = (folder / 'stdout.txt').read_text()
        stderr = (folder / 'stderr.txt').read_text()
        try:
            check_startup_failure(rank, stdout, stderr, record['exitCode'], peer=peer)
        except ValueError:
            raise RuntimeError('unexpected startup: check MPI=1, pinned versions and CUDA visibility') from None
    result = call(TRIAL + ['inspect', output], env, 1)
    if json.loads(result.stdout) != {'status': 'incomplete', 'reasons': ['invalid_results']}:
        raise RuntimeError('expected an incomplete benchmark, not a different inspection outcome')
    print('PASS: native MPI startup, tests 2.22.0, NCCL headers/library 23207; no GPU result')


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
    command = LOCAL_MPI + TRIAL
    output = root / 'mpi'
    options = baseline_args(root, worker, output, binary)
    for action in ('check', 'run'):
        subprocess.run(command + [action, *options], env=env | target(worker), check=True, timeout=40)
    for i in range(2):
        if (output / f'rank-{i}/stdout.txt').read_text().strip() != f'rank={i} world=2 sum=1':
            raise RuntimeError('missing real CPU MPI result')
    call(TRIAL + ['inspect', output], env, 1)  # CPU success is not an NCCL result.
    print('PASS: real CPU Open MPI Allreduce through the rank wrapper (no NCCL)')


def fixture_file(path, content):
    """Model an originally captured failure, as distinct from a later file swap."""
    path.write_text(content)
    if path.name != 'record.json':
        manifest = path.with_name('record.json')
        record = json.loads(manifest.read_text())
        record['files'][path.name] = hashlib.sha256(content.encode()).hexdigest()
        manifest.write_text(json.dumps(record))


@contextmanager
def edited(changes):
    """Change a private fixture as if it had been captured that way, then restore it."""
    def write(path, text):
        if path.name == 'cohort.json':
            path.write_text(text)
        else:
            fixture_file(path, text)

    original = {p: p.read_text() for p in changes}
    try:
        for path, value in changes.items():
            write(path, value if isinstance(value, str) else json.dumps(value))
        yield
    finally:
        for path, text in original.items():
            write(path, text)


@contextmanager
def shared_graph_id(worker):
    original = {p: p.read_text() for p in worker.glob('rank-*/nccl.log')}
    try:
        for path, raw in original.items():
            fixture_file(path, raw.replace('rail=65537 (-1)', 'rail=65536 (-1)'))
        yield
    finally:
        for path, raw in original.items():
            fixture_file(path, raw)


def check_cross_plans(agent, swapped, env):
    # Same leaf on every rail does not imply the same PCI-to-rail wiring.
    command = PYTHON + [ROOT / 'test/verify-reporting.py', agent, '--example', '--aligned']
    aligned = json.loads(call(command, env).stdout)
    launch = env | target(aligned['workers'][1])
    planner = PLANNER + ['--compare-cross-nic', '--worker-plan']
    for arm, expected in [('control', 2), ('candidate', 0)]:
        plan = json.loads(call(planner + [arm], launch, data=aligned).stdout)
        if (plan['mode'] != 'cross-' + arm or plan['crossNic'] != expected
                or plan['hcaFilter'] != '=mlx5_ib7:1,mlx5_ib6:1'):
            raise RuntimeError('cross-NIC trial must hold the exact untagged port set fixed')
        if call(planner + [arm], launch, 1, swapped).stdout:
            raise RuntimeError('a leaf match was substituted for an aligned layout')
    reversed_input = aligned | {'workers': aligned['workers'][::-1]}
    reordered_plan = json.loads(call(planner + ['candidate'], launch, data=reversed_input).stdout)
    if any(reordered_plan[k] != plan[k] for k in ('target', 'hcaFilter', 'crossNic')):
        raise RuntimeError('worker ordering changed the selected cross-NIC policy')
    retired = deepcopy(aligned)
    retired['workers'][1]['grant']['podUID'] = 'replacement'
    if call(planner + ['candidate'], launch, 1, retired).stdout:
        raise RuntimeError('retired Pod received a policy')
    missing = deepcopy(aligned)
    del missing['workers'][0]['grant']['nccl']['crossNicUnset']
    call(planner + ['control'], launch, 1, missing)
    for key, value in [('crossNicUnset', False), ('crossNicUnset', 1), ('crossNic', 0)]:
        altered = deepcopy(aligned)
        for worker in altered['workers']:
            worker['grant']['nccl'][key] = value
        call(planner + ['candidate'], launch, 1, altered)
    call(planner + ['candidate'], launch | {'NCCL_CROSS_NIC': '2'}, 1, aligned)
    call(PLANNER + ['--compare-cross-nic', '--worker-filter', 'candidate'], launch, 2, aligned)
    call(PLANNER + ['--compare-cross-nic'], launch, 2, aligned)
    single = deepcopy(aligned)
    single['requiredRails'] = ['r0']
    for worker in single['workers']:
        for field in ('gpuPCI', 'gpuUUIDs'):
            worker['grant'][field].pop()
    call(PLANNER + ['--suggest-hcas', '--worker-plan', 'candidate'], launch, data=single)
    call(planner + ['candidate'], launch, 1, single)
    return aligned


def check_cross(root, aligned, env):
    a = rehearse(root, aligned, env, 'cross-control')
    b = rehearse(root, aligned, env, 'cross-candidate')
    cmd = TRIAL + ['pair', '--control', *a, '--candidate', *b]
    initial = json.loads(call(cmd, env).stdout)
    if initial['railGroupingChanged'] is not False:
        raise RuntimeError('unchanged implicit groups were not recognized')
    if initial['experiment'] != 'cross' or initial['connectorDelta'] != {
            'added': 0, 'removed': 0, 'common': 4, 'portChanges': 0, 'gdrChanges': 0}:
        raise RuntimeError('missing controlled cross-NIC comparison')
    # Do not mistake absent topology records for a clean grouping match.
    path = a[0] / 'rank-0/nccl.log'
    content = path.read_text()
    fixture_file(path, content.replace('ncclTopoPopulateNics', 'unrelated', 1))
    unknown = json.loads(call(TRIAL + ['inspect', *a], env, 1).stdout)
    if unknown['workers'][0]['railGroupCount'] is not None or 'unknown_rail_groups' not in unknown['reasons']:
        raise RuntimeError('missing graph rail metadata was given a value')
    fixture_file(path, content)
    # The fixture uses different workload IDs for each arm; preflight the
    # actual target again without writing into the retained output directory.
    worker = b[0].parent
    job = env | rank_env(aligned['workers'][0], 0) | {'AGCO_TRIAL_WORKLOAD': 'try-cross-candidate'}
    preflight = TRIAL + ['check', 'cross-candidate', '--plan', worker / 'plan.json', '--output', root / 'pre',
                         '--agent', worker / 'agent', '--binary', worker / 'all_reduce_perf']
    call(preflight, job)
    path = worker / 'plan.json'
    plan = json.loads(path.read_text())
    for invalid in (False, '0', 2, None):
        path.write_text(json.dumps(plan | {'crossNic': invalid}))
        call(preflight, job, 1)
    path.write_text(json.dumps(plan))
    for setting in ('NCCL_CROSS_NIC', 'NCCL_GRAPH_FILE', 'NCCL_GRAPH_DUMP_FILE', 'NCCL_TOPO_DUMP_FILE'):
        call(preflight, job | {setting: '0'}, 1)
        conf = root / '.nccl.conf'
        conf.write_text(setting + '=0\n')
        call(preflight, job, 1)
        conf.unlink()
    # The cross policy can only be isolated with identical effective rail groups.
    with shared_graph_id(a[0]):
        withheld_pair(cmd, env, 'unmatched_rail_groups')
    trace = b[0] / 'rank-0/nccl.log'
    original = trace.read_text()
    fixture_file(trace, original.replace(' [RO];', ' [2]mlx5_ib5:1/IB [RO];'))
    withheld_pair(cmd, env, 'hca_set_mismatch')
    # Rank 0 selects the other adapter. The unused discovery entry must
    # still be untagged on both arms of a cross-NIC policy comparison.
    fixture_file(trace, original.replace('mlx5_ib6:1/IB', 'mlx5_ib6:1:7/IB'))
    withheld_pair(cmd, env, 'rail_tag_mismatch')
    fixture_file(trace, original)
    # A configured default may legitimately win a strict search. A loaded
    # graph, or a crossing winner under 0, cannot count as a controlled search.
    prefix = 'worker-000:1000:123 [0] NCCL INFO '
    for line in ('Search 0 : 8 channels loaded from XML graph',
                 'Pattern 4, crossNic 2, nChannels 8, bw 40.000000/40.000000, type NVL/PIX, sameChannels 0'):
        fixture_file(trace, original + prefix + line + '\n')
        withheld_pair(cmd, env, 'uncontrolled_graph')
    fixture_file(trace, original)
    default = a[0] / 'rank-0/nccl.log'
    previous_log = default.read_text()
    fixture_file(default, previous_log + prefix.replace('1000', '2000') + 'Pattern 4, crossNic 0, nChannels 8, '
                 'bw 40.000000/40.000000, type NVL/PIX, sameChannels 0\n')
    call(cmd, env)
    fixture_file(default, previous_log)
    setting = 'NCCL_CROSS_NIC set by environment to 0.'
    for replacement in ('unrelated', 'note: NCCL INFO ' + setting, 'NCCL_CROSS_NIC set by environment to 2.'):
        fixture_file(trace, original.replace(setting, replacement))
        withheld_pair(cmd, env, 'wrong_effective_cross_nic')
    fixture_file(trace, original + 'worker-000:1000:123 [0] NCCL INFO Could not find a path '
                 'for pattern 4, falling back to simple order\n')
    withheld_pair(cmd, env, 'graph_fallback')
    fixture_file(trace, original)
    fixture_file(trace, original.replace('NET/IB/1/', 'NET/IB/0/', 1))
    moved = withheld_pair(cmd, env, 'nonlocal_port')
    if moved['connectorDelta']['portChanges'] != 1:
        raise RuntimeError('wrong port change count on a nonlocal candidate')
    fixture_file(trace, original.replace('NET/IB/1/', 'NET/IB/1(1)/', 1))
    if withheld_pair(cmd, env, 'proxy_path')['connectorDelta'] is not None:
        raise RuntimeError('unresolved proxy was compared as a direct endpoint')
    fixture_file(trace, original)
    # Same rank-level port sets, but two directed edges moved to another channel.
    for rank in (0, 2):
        path = b[rank // 2] / f'rank-{rank}/nccl.log'
        fixture_file(path, path.read_text().replace('Channel 00/', 'Channel 01/'))
    changed = json.loads(call(cmd, env).stdout)
    if changed['rankPortsChanged'] or changed['connectorDelta'] != {
            'added': 2, 'removed': 2, 'common': 2, 'portChanges': 0, 'gdrChanges': 0}:
        raise RuntimeError('per-channel changes were hidden by identical port sets')
    # Now keep the exact channel IDs, but exchange the two ports on both
    # directions of the 0 <-> 2 pair. Each rank still uses the same port set.
    for workers, order in ((a, (1, 0)), (b, (0, 1))):
        for rank in (0, 2):
            path = workers[rank // 2] / f'rank-{rank}/nccl.log'
            lines = []
            for line in path.read_text().replace('Channel 01/', 'Channel 00/').splitlines(keepends=True):
                if 'Channel 00/' not in line:
                    lines.append(line)
                    continue
                for channel, device in enumerate(order):
                    lines.append(line.replace('Channel 00/', f'Channel {channel:02d}/')
                                 .replace('NET/IB/1/', f'NET/IB/{device}/'))
            fixture_file(path, ''.join(lines))
    exchanged = withheld_pair(cmd, env, 'nonlocal_port')  # both include a nonlocal port
    if exchanged['rankPortsChanged'] or exchanged['connectorDelta'] != {
            'added': 0, 'removed': 0, 'common': 6, 'portChanges': 4, 'gdrChanges': 0}:
        raise RuntimeError('missed a real port exchange on unchanged directed channels')
    print('PASS: cross-NIC 2 vs 0 on the same untagged local ports, directed channel changes')


def check(agent, root, mpi, benchmark):
    env = {'PATH': os.environ['PATH'], 'HOME': str(root)}
    check_ports(agent, root / 'ports', env)
    bundle = json.loads(call(PYTHON + [ROOT / 'test/verify-reporting.py', agent, '--example'], env).stdout)
    aligned = check_cross_plans(agent, bundle, env)
    check_cross(root, aligned, env)
    check_launch(root, bundle, env, mpi, benchmark)
    workers = rehearse(root, bundle, env, 'rail-candidate')
    check_inspection(root, workers, env)
    check_pairs(root, workers, bundle, env)


def check_launch(root, bundle, env, mpi, benchmark):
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
    candidate = PLANNER + ['--suggest-rail-ids', '--worker-plan', 'candidate']
    older = deepcopy(bundle)
    for worker in older['workers']:
        worker['grant']['nccl']['version'] = '2.32.6'
    if call(candidate, launch, 1, older).stdout:
        raise RuntimeError('advisory runtime was accepted by pinned benchmark')
    down = deepcopy(bundle)
    down['workers'][0]['pciMap']['devices']['0101:00:00.0']['ports'][0]['state'] = '1: DOWN'
    if call(candidate, launch, 1, down).stdout:
        raise RuntimeError('one bad extra grant let another worker start a partial trial')
    doc = call(candidate, launch, data=bundle)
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
    call(preflight + ['--expect-xml', 'explicit'], job, 1)  # not an XML baseline
    # The new cross-NIC guard does not change legacy preflight acceptance.
    call(preflight, job | {'NCCL_GRAPH_FILE': '/operator/graph.xml'})
    if call(preflight, job).stdout or capture.exists():
        raise RuntimeError('preflight launched a benchmark')
    # Rail plans monitor their granted set. An unmapped baseline monitors
    # every visible port, including a device outside this plan.
    snapshot = deepcopy(second['pciMap'])
    ungranted = next(d for pci, d in snapshot['devices'].items() if d['kind'] == 'ib' and pci not in plan['nics'])
    del ungranted['ports'][0]['txBytes']
    (root / 'snapshot.json').write_text(json.dumps(snapshot))
    call(preflight + ['--check-ports'], job)
    withhold_launch(TRIAL + ['check', *baseline_args(root, second, capture, bench), '--check-ports'],
                    job, 'ib_counters_unavailable')
    del snapshot['devices'][next(iter(plan['nics']))]['ports'][0]['rxBytes']
    (root / 'snapshot.json').write_text(json.dumps(snapshot))
    withhold_launch(preflight + ['--check-ports'], job, 'ib_counters_unavailable')
    (root / 'snapshot.json').write_text(json.dumps(second['pciMap']))
    # A missing output mount in a read-only worker can fail only after
    # other workers have launched. Detect it without writing a test file.
    private_parent = root / 'private-output'
    private_parent.mkdir(mode=0o500)
    destinations = [bench]
    if not os.access(private_parent, os.W_OK):
        destinations.append(private_parent)
    for parent in destinations:
        unwritable = preflight.copy()
        unwritable[unwritable.index('--output') + 1] = parent / 'job' / 'attempt'
        result = call(unwritable, job, 1)
        if result.stdout or result.stderr != 'benchmark withheld: capture_not_writable\n':
            raise RuntimeError('unwritable private output was not rejected cleanly')
    private_parent.chmod(0o700)
    writable = preflight.copy()
    writable[writable.index('--output') + 1] = private_parent / 'job' / 'attempt'
    call(writable, job)
    if list(private_parent.iterdir()):
        raise RuntimeError('check wrote a private capture')
    result = call(run, job)
    slot = capture / 'rank-2'
    if (result.stdout or result.stderr or (slot / 'nccl.log').read_text() != 'rank-private-log'
            or (slot / 'stdout.txt').read_text().strip() != 'private-results'
            or json.loads((slot / 'record.json').read_text())['exitCode'] != 0
            or not (slot / 'before.json').is_file() or not (slot / 'after.json').is_file()
            or slot.stat().st_mode & 0o077):
        raise RuntimeError('incomplete or exposed benchmark capture')
    call(run, job, 1)  # An existing rank capture cannot be reused or overwritten.
    # The pinned program prints argv[0]'s basename. Preserve the operator's
    # unsuffixed entry point, even for an image with an MPI-specific file name.
    tools = root / 'tools'
    tools.mkdir()
    target_exe = executable(tools / 'all_reduce_perf_mpi', """import sys
from pathlib import Path
print(Path(sys.argv[0]).name)
""")
    entry = tools / 'all_reduce_perf'
    entry.symlink_to(target_exe.name)
    linked = TRIAL + ['run', 'rail-candidate', '--plan', private, '--output', root / 'linked',
                     '--agent', probe, '--binary', entry]
    call(linked, job)
    if (root / 'linked/rank-2/stdout.txt').read_text().strip() != 'all_reduce_perf':
        raise RuntimeError('launcher changed the benchmark name in the results header')
    executable(bench, """import os
assert os.environ['NCCL_IB_HCA'] == '=user:1'
print('local baseline')
""")
    local = env | rank_env(second, 0, size=2) | {'NCCL_IB_HCA': '=user:1'}
    del local['NCCL_TOPO_FILE']
    baseline = TRIAL + ['run', 'baseline', '--sku', second['pciMap']['sku'],
                        '--output', root / 'local', '--agent', probe, '--binary', bench]
    withhold_launch(baseline + ['--check-libs'], local, 'benchmark_libraries_unavailable')
    check_loader(baseline, local, root)
    check_xml_input(baseline, local, root)
    call(baseline, local)
    record = json.loads((root / 'local/rank-0/record.json').read_text())
    if record['plan'] is not None or record['mode'] != 'baseline' or record['xmlSha256'] is not None:
        raise RuntimeError('unplanned intra-node baseline changed')
    partial = call(TRIAL + ['inspect', root / 'local'], env, 1)
    if json.loads(partial.stdout) != {'status': 'incomplete', 'reasons': ['incomplete_ranks']}:
        raise RuntimeError('partial GPU-only run not flagged')
    if benchmark is not None:
        check_native(root, second, env, benchmark)
    if mpi:
        check_mpi(root, second, env)
    check_local(root, second, env)
    print('PASS: synthetic benchmark handoff, preflight, private rank and unmodified local baseline')


def withhold_launch(options, env, reason):
    output = options[options.index('--output') + 1]
    for phase in ('check', 'run'):
        cmd = options.copy()
        cmd[3] = phase
        result = call(cmd, env, 1)
        if result.stdout or result.stderr != f'benchmark withheld: {reason}\n' or output.exists():
            raise RuntimeError(f'{reason} did not withhold a private launch')


def check_ports(agent, root, env):
    # Read the real agent's worker view, not a hand-built JSON approximation.
    reporting = runpy.run_path(str(ROOT / 'test/verify-reporting.py'))
    reporting['fixture'](root)
    pci_reader(root, agent)
    binary = executable(root / 'all_reduce_perf', 'raise SystemExit(79)')
    worker = {'pciMap': {'sku': reporting['SKU']},
              'grant': dict(instance='private-host', podUID='private-pod', workload='private-attempt')}
    job = env | rank_env(worker, 0)
    command = TRIAL + ['check', *baseline_args(root, worker, root / 'out', binary)]
    port = root / 'sys/bus/pci/devices/0101:00:00.0/infiniband/mlx5_ib0/ports/1'
    # A separate operator can take a private, time-bounded reading. This is
    # not a benchmark, and the observer gets its own target identity.
    observer = root / 'before.json'
    sample = TRIAL + ['sample', 'before', '--sku', reporting['SKU'], '--agent', root / 'agent', '--output', observer]
    result = call(sample, env | target(worker))
    raw = observer.read_bytes()
    view = json.loads(raw)
    if (result.stdout or result.stderr or observer.stat().st_mode & 0o777 != 0o600
            or view['target'] != worker['grant'] or view['phase'] != 'before'
            or view['startedAt'] >= view['endedAt']
            or view['pciMap']['devices']['0101:00:00.0']['ports'][0]['txBytes'] != 68):
        raise RuntimeError('operator snapshot missing its private target, clock or PCI observation')
    call(sample, env | target(worker), 1)
    if observer.read_bytes() != raw:
        raise RuntimeError('host reading overwritten')
    unnamed = root / 'no-extension'
    call([*sample[:-1], unnamed], env | target(worker), 1)
    gpu_file = root / 'proc/000c:00:00.0/information'
    good_gpu = gpu_file.read_text()
    gpu_file.write_text('GPU UUID: unknown')
    call([*sample[:-1], root / 'invalid.json'], env | target(worker), 1)
    gpu_file.write_text(good_gpu)
    if unnamed.exists() or (root / 'invalid.json').exists():
        raise RuntimeError('unusable operator export was written')
    guarded = command + ['--expect-xml', 'explicit', '--host-counters']
    withhold_launch(guarded, job, 'mixed_counter_sources')
    rx = port / 'counters/port_rcv_data'
    rx.unlink()  # Verbs and link identity can be visible without PMA counters.
    refused = call([*sample[:-1], root / 'missing.json'], env | target(worker), 1)
    if (root / 'missing.json').exists() or refused.stdout or 'private-' in refused.stderr:
        raise RuntimeError('incomplete operator capture saved or disclosed')
    call(command, job)  # Preserve ordinary diagnostic captures.
    withhold_launch(command + ['--check-ports'], job, 'ib_counters_unavailable')
    withhold_launch(guarded, job, 'mixed_counter_sources')
    rx.write_text('0')  # A readable zero is not a missing counter.
    call(command + ['--check-ports'], job)
    for name, value, reason in [('counters/port_xmit_data', str(2**62), 'ib_counters_unavailable'),
                                ('gids/0', 'fe80::2', 'unverified_ib_port'),  # same as another HCA
                                ('gids/0', '', 'unverified_ib_port'),
                                ('rate', '100 Gb/sec (4X NDR)', 'unverified_ib_port'),
                                ('state', '1: DOWN', 'unverified_ib_port')]:
        path = port / name
        good = path.read_text()
        path.write_text(value)
        withhold_launch(command + ['--check-ports'], job, reason)
        path.write_text(good)
    # A complete read failure must never authorize a different counter source.
    counters = list((root / 'sys/bus/pci/devices').glob('01*/infiniband/*/ports/1/counters/port_*_data'))
    if len(counters) != 16:
        raise RuntimeError('expected eight synthetic IB ports')
    for bad in ('unavailable', str(2**62)):
        for counter in counters:
            counter.write_text(bad)
        withhold_launch(guarded, job, 'unverified_counter_absence')
    for counter in counters:
        counter.unlink()
        counter.mkdir()  # Open succeeds; read fails, including as root.
    withhold_launch(guarded, job, 'unverified_counter_absence')
    for counter in counters:
        counter.rmdir()
    rx.write_text('invalid')  # Missing TX and failed RX is not a missing pair.
    withhold_launch(guarded, job, 'unverified_counter_absence')
    rx.unlink()
    call(guarded, job)
    for group in {counter.parent for counter in counters}:
        group.rmdir()
    call(guarded, job)  # A namespace may omit the entire counter group.
    call(guarded + ['--check-ports'], job, 2)
    withhold_launch(command + ['--host-counters'], job, 'wrong_host_counter_mode')
    withhold_launch(guarded, env | rank_env(worker, 0, size=2), 'wrong_host_counter_mode')
    withhold_launch(command + ['--check-ports'], job, 'ib_counters_unavailable')
    for vendor in (root / 'sys/bus/pci/devices').glob('01*/vendor'):
        vendor.write_text('0x1234')
    withhold_launch(command + ['--check-ports'], job, 'no_ib_ports')
    withhold_launch(guarded, job, 'no_ib_ports')
    local = env | rank_env(worker, 0, size=2)
    call(command + ['--check-ports'], local)
    if (root / 'out').exists():
        raise RuntimeError('port preflight created a capture')
    print('PASS: actual PCI reader; network preflight checks identities, rates and readable counters, including zero')


def check_loader(baseline, local, root):
    # Exercise glibc, not just a script failing the ELF header check. These
    # empty test libraries and the executable live only in this temporary tree.
    if not shutil.which('gcc') or not Path('/lib64/ld-linux-x86-64.so.2').is_file():
        print('SKIP: ELF dependency rehearsal requires GCC and x86-64 glibc')
        return
    lib = root / 'private-libs'
    lib.mkdir()
    names = ('libmpi.so.999', 'libnccl.so.2', 'libcudart.so.999')
    for name in names:
        subprocess.run(['gcc', '-x', 'c', '-shared', '-fPIC', '-Wl,-soname,' + name, '-o', lib / name, '-'],
                       input=b'int fixture;', check=True, timeout=15)
    binary = lib / 'all_reduce_perf'
    subprocess.run(['gcc', '-o', binary, '-x', 'c', '-', '-x', 'none', '-Wl,--no-as-needed',
                    *(lib / name for name in names)], input=b'int main(void) {return 61;}', check=True, timeout=15)
    guarded = baseline.copy() + ['--check-libs']
    guarded[guarded.index('--binary') + 1] = binary
    guarded[3] = 'check'
    withhold_launch(guarded, local, 'benchmark_libraries_unavailable')
    for directory in (str(lib), os.path.relpath(lib)):
        resolved = call(guarded, local | {'LD_LIBRARY_PATH': directory})
        if resolved.stdout or resolved.stderr or (root / 'local').exists():
            raise RuntimeError('loader check launched its target or printed private paths')
    print('PASS: missing dynamic dependencies withheld before launch; rank-local search paths resolved')


def check_xml_input(baseline, local, root):
    check = baseline.copy()
    check[3] = 'check'
    manual = local | {'NCCL_TOPO_FILE': str(ROOT / 'profiles/ndv5-topo.xml')}
    call(check + ['--expect-xml', 'absent'], local)
    call(check + ['--expect-xml', 'explicit'], manual)
    # NCCL opens the exact string in the environment, not a normalized Path.
    for suffix in ('/', '/.'):
        broken = manual | {'NCCL_TOPO_FILE': manual['NCCL_TOPO_FILE'] + suffix}
        withhold_launch(baseline + ['--expect-xml', 'explicit'], broken, 'unreadable_topology')
    call(check + ['--expect-xml', 'explicit'] * 2, manual, 1)
    for override in ('NCCL_GRAPH_FILE', 'NCCL_GRAPH_DUMP_FILE', 'NCCL_TOPO_DUMP_FILE'):
        result = call(check + ['--expect-xml', 'explicit'], manual | {override: '/private/graph'}, 1)
        if result.stdout or result.stderr != 'benchmark withheld: graph_override\n':
            raise RuntimeError('a graph import or dump could interfere with the XML arm')
    if (root / 'local').exists():
        raise RuntimeError('an XML preflight wrote a capture')
    # An SSH rank can lose an export even when its parent container had it.
    wrong = manual | {'NCCL_TOPO_FILE': str(root / 'snapshot.json')}
    for wanted, observed in [('explicit', local), ('native', local), ('native', manual),
                             ('absent', manual), ('explicit', wrong)]:
        withhold_launch(baseline + ['--expect-xml', wanted], observed, 'unexpected_xml_input')
    print('PASS: guard the expected XML source and digest before launch')


def missing_direction(workers, *, both=False):
    # Drop the send and its matching receive, not just one endpoint.
    edges = ('3[7] -> 1[6]', '1[6] -> 3[7]') if both else ('3[7] -> 1[6]',)
    return {p: ''.join(line for line in p.read_text().splitlines(keepends=True)
                       if not any(edge in line for edge in edges))
            for w in workers for p in w.glob('rank-*/nccl.log')}


def check_inspection(root, workers, env):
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
    # Make every endpoint distinguishable, even though the worker-local PCI
    # slots repeat. The second worker connects those slots to opposite rails.
    originals = {}
    for directory, ranks, deltas in ((workers[0], 0, ((100, 110), (200, 210))),
                                     (workers[1], 2, ((300, 310), (400, 410)))):
        path = directory / f'rank-{ranks}/after.json'
        originals[path] = path.read_text()
        after = json.loads(originals[path])
        for pci, (tx, rx) in zip(('0108:00:00.0', '0107:00:00.0'), deltas):
            port = after['devices'][pci]['ports'][0]
            port.update(txBytes=68 + tx, rxBytes=76 + rx)
        fixture_file(path, json.dumps(after))
    observed = json.loads(call(TRIAL + ['inspect', *workers], env).stdout)
    if observed.get('railTraffic') != [
            {'fromWorker': 0, 'toWorker': 1, 'railIndex': 0, 'sendRanks': [0], 'receiveRanks': [2],
             'txBytes': 100, 'rxBytes': 410},
            {'fromWorker': 0, 'toWorker': 1, 'railIndex': 1, 'sendRanks': [1], 'receiveRanks': [3],
             'txBytes': 200, 'rxBytes': 310},
            {'fromWorker': 1, 'toWorker': 0, 'railIndex': 0, 'sendRanks': [2], 'receiveRanks': [0],
             'txBytes': 400, 'rxBytes': 110},
            {'fromWorker': 1, 'toWorker': 0, 'railIndex': 1, 'sendRanks': [3], 'receiveRanks': [1],
             'txBytes': 300, 'rxBytes': 210}]:
        raise RuntimeError('missing aligned rail evidence across swapped local NIC layouts')
    # A second channel between the same ranks is not a second byte counter.
    original_logs = {p: p.read_text() for w in workers for p in w.glob('rank-*/nccl.log')}
    for path, text in original_logs.items():
        added = ''.join(line.replace('Channel 00/', 'Channel 01/')
                        for line in text.splitlines(keepends=True) if 'Channel 00/' in line)
        fixture_file(path, text + added)
    repeated = json.loads(call(TRIAL + ['inspect', *workers], env).stdout)
    if repeated['channels']['gdr'] != 16 or repeated['railTraffic'] != observed['railTraffic']:
        raise RuntimeError('repeated connectors double-counted traffic on the same rail')
    for path, text in originals.items():
        fixture_file(path, text)
    # One missing complete edge still leaves both workers sending and receiving.
    # Never turn that into a verified bidirectional rail summary.
    for path, text in original_logs.items():
        fixture_file(path, text)
    with edited(missing_direction(workers)):
        partial = json.loads(call(TRIAL + ['inspect', *workers], env).stdout)
        if partial['channels']['gdr'] != 6 or partial['railTraffic'] is not None:
            raise RuntimeError('incomplete directional evidence counted as verified rail traffic')
    print('PASS: per-rank channel, transport, counter and benchmark join')
    folder = workers[0] / 'rank-0'
    original = {name: (folder / name).read_text() for name in
                ('record.json', 'after.json', 'nccl.log', 'stdout.txt')}

    for name, replacement in [('stdout.txt', original['stdout.txt'].replace('128.00', '127.00', 1)),
                              ('nccl.log', original['nccl.log'] + '\n'), ('after.json', original['after.json'] + ' ')]:
        path = folder / name
        path.write_text(replacement)
        if 'changed_capture' not in call(TRIAL + ['inspect', *workers], env, 1).stdout:
            raise RuntimeError('substituted evidence accepted')
        path.write_text(original[name])

    def reject(file, replacement, reason):
        if replacement == original[file]:
            raise RuntimeError('ineffective negative fixture')
        path = folder / file
        try:
            fixture_file(path, replacement)
            response = call(TRIAL + ['inspect', *workers], env, 1)
            diagnostic = json.loads(response.stdout)
            if reason not in diagnostic['reasons'] or response.stderr or diagnostic.get('railTraffic') is not None:
                raise RuntimeError(f'{reason} not diagnosed: {response.stdout[:200]}')
            if any(k in response.stdout for k in ('worker-', 'pod-', 'GPU-', 'mlx5', 'private', ':00:00')):
                raise RuntimeError('private data in report')
        finally:
            fixture_file(path, original[file])

    stdout = original['stdout.txt']
    reject('stdout.txt', stdout.replace('Pid   1000', 'Pid   9999', 1), 'wrong_rank_process')
    reject('stdout.txt', stdout.replace('validation: 1', 'validation: 0'), 'invalid_results')
    reject('stdout.txt', stdout.replace('0 OK', '1 FAILED'), 'incorrect_result')
    log = original['nccl.log']
    reject('nccl.log', log + 'worker-000:1000:123 [0] NCCL INFO NCCL_CROSS_NIC set by environment to 0.\n',
           'wrong_effective_cross_nic')
    reject('nccl.log', log.replace('rail=0 (0)', 'rail=1 (1)'), 'conflicting_rail_groups')
    endpoints = {p: p.read_text() for root in workers for p in root.glob('rank-*/nccl.log')}
    for path, content in endpoints.items():
        for index in (0, 1):
            content = content.replace(f'NET/IB/{index}/GDRDMA', 'NET/Socket/0')
        fixture_file(path, content.replace('/flush=Always', ''))
    fallback = json.loads(call(TRIAL + ['inspect', *workers], env, 1).stdout)
    if (fallback['channels']['socket'] != 8 or 'non_ib_channel' not in fallback['reasons']
            or 'unpaired_channel' in fallback['reasons']):
        raise RuntimeError('complete socket fallback mistaken for missing evidence')
    for path, content in endpoints.items():
        fixture_file(path, content)
    for before, after, reason in [('2[6]', '2[7]', 'peer_gpu_mismatch'),
                                  ('/GDRDMA', '', 'non_gdr_channel'),
                                  ('NET/IB/1/GDRDMA', 'NET/Socket/0', 'non_ib_channel'),
                                  ('NET/IB/1/', 'NET/IB/1(1)/', 'proxy_path'),
                                  ('mlx5_ib7:1:0/IB', 'mlx5_ib7:1:1/IB', 'rail_tag_mismatch'),
                                  ('mlx5_ib7:1:0/IB', 'mlx5_ib8:1:0/IB', 'unassigned_port'),
                                  ('NET/IB/1', 'NET/IB/0', 'nonlocal_port'),
                                  ('NET/IB/1', 'NET/IB/0', 'different_rail_endpoints'),
                                  ('0xabc', '0xcafe', 'mixed_communicators'),
                                  ('Loading topology file', 'No topology file', 'topology_load_mismatch'),
                                  ('Loading topology file', 'note: NCCL INFO Loading topology file',
                                   'topology_load_mismatch'),
                                  ('set to =', 'set to =private', 'wrong_effective_filter')]:
        reject('nccl.log', log.replace(before, after, 1), reason)
    fixture_file(folder / 'nccl.log', log.replace('NET/IB/1', 'NET/IB/0', 1))
    bad_path = json.loads(call(TRIAL + ['inspect', *workers[::-1]], env, 1).stdout)
    if (bad_path['workers'][1]['paths'][0]['sendSlots'] != [7]
            or bad_path['workers'][1]['paths'][0]['receiveSlots'] != [8]
            or bad_path['channels']['crossRail'] != 1 or bad_path['railTraffic'] is not None):
        raise RuntimeError('directional mispairing lost after reordering workers')
    fixture_file(folder / 'nccl.log', log)
    reject('nccl.log', '\n'.join(line for line in log.splitlines() if '[send]' not in line),
           'unpaired_channel')
    for tx, reason in ((0, 'invalid_counter_interval'), (None, 'invalid_counter_interval'),
                       (68, 'idle_channel_port')):
        after = json.loads(original['after.json'])
        after['devices']['0108:00:00.0']['ports'][0]['txBytes'] = tx
        reject('after.json', json.dumps(after), reason)
    for rx, reason in ((0, 'invalid_counter_interval'), (76, 'idle_channel_port')):
        after = json.loads(original['after.json'])
        after['devices']['0108:00:00.0']['ports'][0]['rxBytes'] = rx
        reject('after.json', json.dumps(after), reason)
    record = json.loads(original['record.json'])
    reject('record.json', json.dumps(record | {'exitCode': 1}), 'failed_process')
    start = datetime.fromisoformat(record['startedAt'])
    disjoint = dict(startedAt=(start - timedelta(seconds=3)).isoformat(),
                    endedAt=(start - timedelta(seconds=2)).isoformat())
    reject('record.json', json.dumps(record | disjoint), 'disjoint_ranks')
    bad_roster = [root / 'three', root / 'one']
    for rank in range(4):
        path = bad_roster[int(rank == 3)] / f'rank-{rank}'
        path.mkdir(parents=True)
        fake = record | {'rank': rank, 'localRank': rank % 3}
        (path / 'record.json').write_text(json.dumps(fake))
    wrong = call(TRIAL + ['inspect', *bad_roster], env, 1)
    if json.loads(wrong.stdout)['reasons'] != ['incomplete_ranks']:
        raise RuntimeError('3+1 capture accepted as a 2+2 roster')
    reject('record.json', json.dumps(record | {'endedAt': record['plan']['expiresAt']}), 'expired_during_run')
    # A quiet extra port is expected, but unexplained traffic is not a clean interval.
    noisy = json.loads(original['after.json'])
    noisy['devices']['0101:00:00.0']['ports'][0]['txBytes'] += 4096
    reject('after.json', json.dumps(noisy), 'unexplained_port_activity')
    print('PASS: bad paths, mixed evidence, idle/reset ports, stale and incorrect results withheld')


def withheld_pair(cmd, env, reason):
    result = call(cmd, env, 1)
    if result.stderr or not result.stdout:
        raise RuntimeError(f'{reason} did not return a private JSON diagnostic')
    report = json.loads(result.stdout)
    if (reason not in report['reasons'] or report.get('rows')
            or report.get('railTraffic') is not None or report['status'] == 'observed'):
        raise RuntimeError(f'{reason} did not withhold the timing comparison')
    return report


def link_samples(worker, rate):
    samples = {}
    for name in ('before.json', 'after.json'):
        path = worker / 'rank-0' / name
        snapshot = json.loads(path.read_text())
        port, = snapshot['devices']['0108:00:00.0']['ports']
        if rate is None:
            del port['rate']
        else:
            port['rate'] = rate
        samples[path] = snapshot
    return samples


def check_pairs(root, workers, bundle, env):
    control = rehearse(root, bundle, env, 'rail-control')
    pair = TRIAL + ['pair', '--control', *control[::-1], '--candidate', *workers]
    comparison = json.loads(call(pair, env).stdout)
    if (comparison['experiment'] != 'rail' or comparison['rankPortsChanged']
            or comparison['connectorDelta']['portChanges'] or comparison['connectorDelta']['added']
            or comparison['rows'][0]['timeChangePct'] != 0 or comparison['rows'][-1]['busBwChangePct'] != 0):
        raise RuntimeError('unchanged rank-local paths presented as a gain')
    if comparison['railGroupingChanged'] is not False:
        raise RuntimeError('distinct group relabeling shown as a grouping change')
    # Counter-source evidence must never contradict the observed bytes.
    for arm, phase in ((control, 'before'), (workers, 'after')):
        sample = arm[0] / f'rank-0/{phase}.json'
        snapshot = json.loads(sample.read_text())
        snapshot['devices']['0108:00:00.0']['ports'][0]['countersAbsent'] = True
        with edited({sample: snapshot}):
            withheld_pair(pair, env, 'invalid_counter_interval')
    # The control directories were reversed. Worker 0 in both summaries must
    # still be the host of rank 0, not the first path on the command line.
    traffic = comparison.get('railTraffic')
    if (not traffic or traffic['control'] != traffic['candidate'] or len(traffic['control']) != 4
            or traffic['control'][0]['sendRanks'] != [0] or traffic['control'][0]['fromWorker'] != 0):
        raise RuntimeError('paired traffic is missing or follows directory order')
    # Drop both records of one direction. An opposite-direction connector
    # on that rail and valid traffic on both workers must not hide the loss.
    for arm in (control, workers):
        with edited(missing_direction(arm)):
            withheld_pair(pair, env, 'incomplete_rail_traffic')
    # A completely unused rail with stable idle counters is not a measured
    # bad path that can justify diagnostic timing rows.
    quiet = missing_direction(control, both=True)
    for w, r, pci in ((control[0], 0, '0107:00:00.0'), (control[1], 2, '0108:00:00.0')):
        folder = w / f'rank-{r}'
        path = folder / 'after.json'
        quiet[path] = json.loads(path.read_text())
        quiet[path]['devices'][pci] = json.loads((folder / 'before.json').read_text())['devices'][pci]
    with edited(quiet):
        unused = withheld_pair(pair, env, 'unused_required_rail')
        if unused['controlReasons'] != ['incomplete_rail_traffic', 'unused_required_rail']:
            raise RuntimeError('unused rail control had another failure')
    # Same identities and endpoints but a different negotiated link mode.
    with edited(link_samples(workers[0], '200 Gb/sec (4X HDR)')):
        withheld_pair(pair, env, 'link_changed')
    log = workers[0] / 'rank-0/nccl.log'
    with edited({log: log.read_text().replace('mlx5_ib6:1:1/IB', 'mlx5_ib6:1:0/IB')}):
        withheld_pair(pair, env, 'rail_tag_mismatch')
    with shared_graph_id(control[0]):
        grouped = json.loads(call(pair, env).stdout)
        if grouped['railGroupingChanged'] is not True or grouped['rankPortsChanged']:
            raise RuntimeError('changing effective groups was confused with a connector change')
    withheld_pair(TRIAL + ['pair', '--control', *workers, '--candidate', *control], env, 'unmatched_arms')
    withheld_pair(TRIAL + ['pair', '--control', *workers, '--candidate', *workers], env, 'reused_attempt')
    with edited({p: p.read_text().replace('commId 0xdef', 'commId 0x0ABC')
                 for w in control for p in w.glob('rank-*/nccl.log')}):
        withheld_pair(pair, env, 'reused_attempt')
    changed = deepcopy(bundle)
    for worker in changed['workers']:
        worker['evidence']['generation'] = changed['generation'] = 'next'
        for port in worker['evidence']['ports']:
            port['leaf'] += '-other'
    moved = rehearse(root / 'change', changed, env, 'rail-control')
    cohort = json.loads((moved[1] / 'rank-2/record.json').read_text())['plan']['cohort']
    originals = {p: p.read_text() for p in control[1].glob('rank-*/record.json')}
    for rec, raw in originals.items():
        data = json.loads(raw)
        data['plan']['cohort'] = cohort
        rec.write_text(json.dumps(data))
    if 'mixed_cohort' not in call(TRIAL + ['inspect', *control], env, 1).stdout:
        raise RuntimeError('mixed placement within one attempt was not diagnosed')
    for rec, raw in originals.items():
        rec.write_text(raw)
    withheld_pair(TRIAL + ['pair', '--control', *moved, '--candidate', *workers], env, 'unmatched_inputs')
    path = workers[0] / 'rank-0/stdout.txt'
    stdout = path.read_text()
    fixture_file(path, stdout.replace('0 OK', '3 FAILED'))
    withheld_pair(pair, env, 'incorrect_result')
    fixture_file(path, stdout)
    for local in (0, 1):
        path = workers[0] / f'rank-{local}' / 'record.json'
        fields = json.loads(path.read_text())
        fields['target']['instance'] = fields['plan']['target']['instance'] = 'replacement'
        fixture_file(path, json.dumps(fields))
    withheld_pair(pair, env, 'unmatched_inputs')
    check_pruning_pair(root, bundle, env)
    check_xml_pair(root, bundle, env)
    print('PASS: matched A/B diagnostics without a speedup claim')


def check_pruning_pair(root, bundle, env):
    left = rehearse(root, bundle, env | {'NCCL_ALGO': 'Ring'}, 'prune-control')
    right = rehearse(root, bundle, env, 'prune-candidate')
    withheld_pair(TRIAL + ['pair', '--control', *left, '--candidate', *right], env, 'unmatched_inputs')
    matching = rehearse(root / 'match', bundle, env, 'prune-control')
    pruning = TRIAL + ['pair', '--control', *matching, '--candidate', *right]
    valid = json.loads(call(pruning, env).stdout)
    if valid['experiment'] != 'prune' or valid['rankPortsChanged'] or not valid['railTraffic']:
        raise RuntimeError('matched default vs restricted set lost its pruning comparison')
    # Simulate an unfiltered NCCL which never discovered the extra grant.
    # Shift its NET indexes too, so the selected paths remain fully valid.
    no_extra = {p: p.read_text().replace('[0]mlx5_ib0:1/IB ', '')
                .replace('[1]mlx5_ib6', '[0]mlx5_ib6').replace('[2]mlx5_ib7', '[1]mlx5_ib7')
                .replace('NET/IB/1/', 'NET/IB/0/').replace('NET/IB/2/', 'NET/IB/1/')
                for w in matching for p in w.glob('rank-*/nccl.log')}
    with edited(no_extra):
        standalone = json.loads(call(TRIAL + ['inspect', *matching], env).stdout)
        if standalone['status'] != 'observed' or not standalone['railTraffic']:
            raise RuntimeError('a no-op comparison erased a complete unfiltered control')
        withheld_pair(pruning, env, 'no_observed_hca_reduction')
    # One worker genuinely narrowing its set is enough. A single rank
    # disagreeing with its local peers is not.
    with edited({p: raw for p, raw in no_extra.items() if matching[0] in p.parents}):
        call(pruning, env)
    one = matching[0] / 'rank-0/nccl.log'
    with edited({one: no_extra[one]}):
        withheld_pair(pruning, env, 'hca_set_mismatch')
    for other, reason in (('mlx5_ib5:1/IB', 'hca_set_mismatch'), ('mlx5_ib0:1:2/IB', 'invalid_rank_log'),
                          ('mlx5_ib0:1/RoCE', 'invalid_rank_log')):
        with edited({p: p.read_text().replace('mlx5_ib0:1/IB', other) for p in no_extra}):
            withheld_pair(pruning, env, reason)
    candidate = right[0] / 'rank-0/nccl.log'
    with edited({candidate: candidate.read_text().replace(' [RO];', ' [2]mlx5_eth1:1/RoCE [RO];')}):
        withheld_pair(pruning, env, 'hca_set_mismatch')
    override = 'worker-000:2000:123 [0] NCCL INFO NCCL_IB_HCA set by environment to =private\n'
    with edited({one: override + one.read_text()}):
        withheld_pair(pruning, env, 'invalid_rank_log')
    print('PASS: grant, discovered adapters and selected paths checked separately for pruning')


def check_delivery(root, bundle, env):
    manual = rehearse(root, bundle, env, 'xml-control', xml_input='explicit')
    inspected = json.loads(call(TRIAL + ['inspect', *manual], env).stdout)
    if inspected.get('xmlInput') != 'explicit' or inspected['topology'] != 'reference':
        raise RuntimeError('a checked manual XML load was not identified')
    fallback = rehearse(root, bundle, env, 'xml-candidate', xml_input='explicit')
    different_loader = rehearse(root / 'other-loader', bundle, env | {'LD_LIBRARY_PATH': '/different'},
                                 'xml-control', xml_input='explicit')
    absent = rehearse(root / 'discovery', bundle, env, 'xml-control', xml_input='absent')
    ab = TRIAL + ['pair', '--control', *absent, '--candidate', *fallback]
    call(ab, env)
    for arm in (absent, fallback):
        unguarded = {}
        for worker in arm:
            for path in worker.glob('rank-*/record.json'):
                record = json.loads(path.read_text())
                del record['xmlInput']
                unguarded[path] = record
        with edited(unguarded):
            withheld_pair(ab, env, 'unmatched_arms')
    compare = TRIAL + ['pair', '--control', *manual, '--candidate', *fallback[::-1]]
    # The CI runner does not own /var/run. Model records produced with a
    # mounted fallback on each Worker, including the absence of an ENV line.
    native = '/var/run/nvidia-topologyd/virtualTopology.xml'
    changes = {}
    for worker in fallback:
        for path in worker.glob('rank-*/record.json'):
            rec = json.loads(path.read_text())
            changes[path] = rec | {'xmlPath': native, 'xmlInput': 'native'}
            log = path.with_name('nccl.log')
            changes[log] = ''.join(line.replace(rec['xmlPath'], native) for line in log.read_text().splitlines(True)
                                   if 'NCCL_TOPO_FILE set by environment' not in line)
    with edited(changes):
        # Comparing two reference inputs must never silently become XML A/B.
        withheld_pair(compare, env, 'unmatched_arms')
        delivery = compare + ['--delivery']
        report = json.loads(call(delivery, env).stdout)
        if (report['experiment'] != 'xml-delivery' or report['rankPortsChanged'] or len(report['rows']) != 4
                or any(row['timeChangePct'] != 0 for row in report['rows'])):
            raise RuntimeError('expected a separate explicit to native contrast with unchanged paths')
        call(ab, env)  # discovery to native is also an ordinary guarded XML comparison
        log = manual[0] / 'rank-1/nccl.log'
        text = log.read_text()
        for changed in (text.replace('NCCL_TOPO_FILE set', 'unrelated set'),
                        text.replace('set by environment to /', 'set by environment to /wrong/')):
            with edited({log: changed}):
                result = call(TRIAL + ['inspect', *manual], env, 1)
                if result.stderr or json.loads(result.stdout) != {'status': 'incomplete', 'reasons': ['xml_input_mismatch']}:
                    raise RuntimeError('a manual arm lost or contradicted its rank-local XML setting')
                withheld_pair(delivery, env, 'xml_input_mismatch')
        withheld_pair(TRIAL + ['pair', '--delivery', '--control', *fallback, '--candidate', *manual],
                      env, 'unmatched_arms')
        withheld_pair(TRIAL + ['pair', '--delivery', '--control', *different_loader, '--candidate', *fallback],
                      env, 'unmatched_inputs')
        # Keep every recorded input hash unchanged. The runtime ENV lines
        # can contradict them. A different search policy is a second change.
        def policies(workers, value):
            updates = {}
            for worker in workers:
                for path in worker.glob('rank-*/nccl.log'):
                    trace = path.read_text()
                    owner = trace.split('NCCL INFO ', 1)[0]
                    updates[path] = trace + owner + f'NCCL INFO NCCL_CROSS_NIC set by environment to {value}.\n'
            return updates

        with edited(policies(manual, 2) | policies(fallback, 2)):
            call(delivery, env)
        with edited(policies(manual, 2) | policies(fallback, 0)):
            withheld_pair(delivery, env, 'unmatched_inputs')
        with edited(policies(manual[:1], 0)):
            withheld_pair(delivery, env, 'wrong_effective_cross_nic')
        path = fallback[1] / 'rank-3/record.json'
        legacy = json.loads(path.read_text())
        del legacy['xmlInput']
        with edited({path: legacy}):
            withheld_pair(delivery, env, 'xml_input_mismatch')
        log = fallback[0] / 'rank-0/nccl.log'
        with edited({log: log.read_text() + 'worker-000:1000:123 [0] NCCL INFO NCCL_TOPO_FILE set by environment to '
                     + native + '\n'}):
            withheld_pair(delivery, env, 'xml_input_mismatch')
        with edited({log: log.read_text() + 'worker-000:1000:123 [0] NCCL INFO Search 0 : 8 channels loaded from XML graph\n'}):
            withheld_pair(delivery, env, 'uncontrolled_graph')
    withheld_pair(compare + ['--delivery'], env, 'unmatched_arms')  # two explicit inputs
    print('PASS: explicit vs native XML requires matching worker observations and NCCL logs on every rank')


def check_xml_pair(root, bundle, env):
    check_delivery(root / 'delivery', bundle, env)
    left = rehearse(root, bundle, env, 'xml-control')
    right = rehearse(root, bundle, env, 'xml-candidate')
    unmapped = json.loads(call(TRIAL + ['inspect', *right], env).stdout)
    if unmapped['railTraffic'] is not None or not unmapped['channels']['ib']:
        raise RuntimeError('active IB ports without an operator mapping do not establish a rail')
    unfiltered = TRIAL + ['pair', '--control', *left, '--candidate', *right]
    withheld_pair(unfiltered + ['--delivery'], env, 'unmatched_arms')  # historical XML A/B
    comparison = json.loads(call(unfiltered, env).stdout)
    if (comparison['experiment'] != 'xml' or comparison['candidate']['crossRail'] is not None
            or comparison['railTraffic'] is not None
            or len(comparison['rows']) != 4):
        raise RuntimeError('unfiltered XML comparison asserted rail identity')
    changed = link_samples(right[0], '200 Gb/sec (4X HDR)')
    del changed[right[0] / 'rank-0/after.json']
    with edited(changed):
        withheld_pair(unfiltered, env, 'link_changed')
    # An archived capture with no rate still has useful diagnostics. Two
    # equally missing or invalid rates cannot qualify an XML comparison.
    for rate in (None, 'unknown', '400 Gb/sec (4X UNKNOWN)', '400 Gb/sec (99X 0)', '400 Gb/sec (4X HDR)'):
        with edited(link_samples(left[0], rate) | link_samples(right[0], rate)):
            call(TRIAL + ['inspect', *right], env)
            withheld_pair(unfiltered, env, 'link_changed')
    for rate in ('200 Gb/sec (4X HDR)', '400 Gb/sec', '400 Gb/sec (2X XDR)', '400.0 Gb/sec (4X NDR)'):
        with edited(link_samples(left[0], rate) | link_samples(right[0], rate)):
            call(unfiltered, env)
    # Use the whole attempt, not just rank zero. Only the last control
    # rank's lifetime now overlaps the second run.
    last = left[1] / 'rank-3/record.json'
    end = json.loads((right[0] / 'rank-0/record.json').read_text())['endedAt']
    with edited({last: json.loads(last.read_text()) | {'endedAt': end}}):
        withheld_pair(unfiltered, env, 'invalid_run_order')
    late = right[1] / 'rank-3/record.json'
    future = (datetime.fromisoformat(end) + timedelta(days=1)).isoformat()
    with edited({late: json.loads(late.read_text()) | {'endedAt': future}}):
        withheld_pair(unfiltered, env, 'invalid_run_order')
    # Both after-snapshots lose a visible port. Comparing only the surviving
    # ports must not turn the unknown interval into evidence it was idle.
    disappearing = {}
    for arm in (left, right):
        after = arm[0] / 'rank-0/after.json'
        disappearing[after] = json.loads(after.read_text())
        del disappearing[after]['devices']['0101:00:00.0']
    with edited(disappearing):
        withheld_pair(unfiltered, env, 'changed_visible_ports')
    # Both arms discover the same extra HCA. First verify both samples,
    # then hide it in both snapshots while retaining the NCCL records.
    discovered = {p: p.read_text().replace(' [RO];', ' [2]mlx5_ib0:1/IB [RO];')
                  for w in (left[0], right[0]) for p in w.glob('rank-*/nccl.log')}
    with edited(discovered):
        call(unfiltered, env)
        for arm in (left, right):
            before = arm[0] / 'rank-0/before.json'
            disappearing[before] = json.loads(before.read_text())
            del disappearing[before]['devices']['0101:00:00.0']
        with edited(disappearing):
            withheld_pair(unfiltered, env, 'hca_set_mismatch')
    # A malformed sample must yield a redacted result, never a traceback.
    before = left[0] / 'rank-0/before.json'
    malformed = json.loads(before.read_text())
    malformed['devices']['0108:00:00.0']['ports'] = []
    with edited({before: malformed}):
        withheld_pair(unfiltered, env, 'invalid_capture')
        raw = call(TRIAL + ['inspect', *left], env, 1)
        if raw.stderr or json.loads(raw.stdout) != {'status': 'incomplete', 'reasons': ['invalid_capture']}:
            raise RuntimeError('malformed prior port list did not yield a private inspection error')
    log_file = right[0] / 'rank-0/nccl.log'
    initial = log_file.read_text()
    fixture_file(log_file, 'worker-000:1000:123 [0] NCCL INFO NCCL_IB_HCA set to =mlx5_ib7:1\n' + initial)
    withheld_pair(unfiltered, env, 'unmatched_inputs')
    fixture_file(log_file, initial)
    # Matching prefix strings can still admit different adapters.
    control_log = left[0] / 'rank-0/nccl.log'
    control_text = control_log.read_text()
    prefix = 'worker-000:1000:123 [0] NCCL INFO NCCL_IB_HCA set to mlx5_ib\n'
    fixture_file(control_log, prefix.replace('1000', '2000') + control_text)
    fixture_file(log_file, prefix + initial.replace(' [RO];', ' [2]mlx5_ib5:1/IB [RO];'))
    withheld_pair(unfiltered, env, 'unmatched_inputs')
    fixture_file(control_log, control_text)
    fixture_file(log_file, initial)
    # A complete, correct but non-GDR control can explain a diagnostic delta.
    trace = left[0] / 'rank-0/nccl.log'
    fixture_file(trace, trace.read_text().replace('/GDRDMA', '', 1))
    table = left[0] / 'rank-0/stdout.txt'
    fixture_file(table, table.read_text().replace('128.00', '256.00', 1)
                     .replace('131.07', '65.54', 1).replace('196.61', '98.30', 1))
    diagnostic = json.loads(call(unfiltered, env, 1).stdout)
    if (diagnostic['status'] != 'diagnostic_only' or diagnostic['controlReasons'] != ['non_gdr_channel']
            or diagnostic['rows'][0]['timeChangePct'] != -50 or diagnostic['candidateReasons']
            or diagnostic['connectorDelta']['gdrChanges'] != 1):
        raise RuntimeError('known GDR change was lost or presented as a clean comparison')
    for name in ('before.json', 'after.json'):
        path = right[0] / 'rank-0' / name
        guest = json.loads(path.read_text())
        guest['devices']['000c:00:00.0']['uuid'] = 'GPU-90000001-0000-4000-8000-000000000000'
        fixture_file(path, json.dumps(guest))
    withheld_pair(unfiltered, env, 'unmatched_inputs')
    print('PASS: unmapped XML pair, complete time windows and stable IB link rates')


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('agent', type=Path)
    parser.add_argument('--mpi', action='store_true', help='also run a real two-process CPU Open MPI test on localhost')
    parser.add_argument('--benchmark', type=Path, help='test trusted MPI all_reduce_perf with GPU visibility disabled')
    args = parser.parse_args()
    with TemporaryDirectory() as tmp:
        check(args.agent.resolve(strict=True), Path(tmp), args.mpi, args.benchmark)
