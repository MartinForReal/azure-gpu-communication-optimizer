"""Rehearse one complete placement block with synthetic workers and real rank wrappers."""

import argparse
from copy import deepcopy
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import runpy
import shutil
from tempfile import TemporaryDirectory


trial = runpy.run_path(str(Path(__file__).with_name('verify-trial.py')))
call, rehearse, fixture_file = (trial[key] for key in ('call', 'rehearse', 'fixture_file'))
TRIAL = trial['TRIAL']
edited = trial['edited']


def capture_block(agent, root, env):
    example = trial['PYTHON'] + [trial['ROOT'] / 'test/verify-reporting.py', agent, '--placement-example']
    request = json.loads(call(example, env).stdout)
    block = root / 'private-block'
    for i, pair in enumerate([(0, 1), (3, 1), (2, 3), (0, 2), (1, 2), (3, 0)], 1):
        cohort = deepcopy(request)
        observed = datetime.now(timezone.utc).isoformat()
        for worker in cohort['workers']:
            worker['grant']['workload'] = cohort['workload'] = f'private-attempt-{i}'
            worker['observedAt'] = worker['grant']['observedAt'] = observed
        # The operator can reorder the inventory or collect rank zero's directory last.
        participants = [cohort['workers'][j] for j in pair]
        if i % 2 == 0:
            cohort['workers'].reverse()
        folder = block / f'run-{i}'
        folder.mkdir(parents=True)
        (folder / 'cohort.json').write_text(json.dumps(cohort))
        outputs = rehearse(root / str(i), cohort | {'workers': participants}, env,
                           'xml-candidate', placement_attempt=i)
        for src, name in zip(outputs[::-1] if i % 2 else outputs, ('left', 'right')):
            shutil.copytree(src, folder / name)
    return block


def inspect(block, env, failure=None):
    output = call(TRIAL + ['placement', block], env, int(failure is not None))
    if output.stderr or any(marker in output.stdout for marker in (
            'private-', 'worker-', 'pod-', 'GPU-', 'mlx5', ':00:00.0', 'hcaFilter', '0xabc')):
        raise RuntimeError('private placement evidence or launch advice exposed')
    summary = json.loads(output.stdout)
    if failure and summary != {'status': 'incomplete', 'reasons': [failure]}:
        raise RuntimeError(f'expected {failure} with no partial results')
    return summary


def check_rail_grants(block, env):
    root = block / 'run-1/right/rank-0'
    log = root / 'nccl.log'
    text = log.read_text()
    # The missing adapter is not selected by this rank, only by its local peer.
    # The grant and all channel endpoints still look valid across the job.
    with edited({log: text.replace('mlx5_ib6:1/IB', 'mlx5_ib5:1/IB')}):
        inspect(block, env, 'hca_set_mismatch')
    for discovery in (text.replace('mlx5_ib6:1/IB', 'mlx5_ib6:1:0/IB'),
                      text.replace(' [RO];', ' [2]mlx5_eth1:1/RoCE [RO];'),
                      'worker-000:1000:123 [0] NCCL INFO NCCL_IB_HCA set by environment to =private\n' + text):
        with edited({log: discovery}):
            inspect(block, env, 'invalid_rank_log')
    before = root / 'before.json'
    snapshot = json.loads(before.read_text())
    port = snapshot['devices']['0108:00:00.0']['ports'][0]
    port['rate'] = '100 Gb/sec (4X EDR)'
    with edited({before: snapshot}):
        inspect(block, env, 'link_changed')
    port['rate'] = '400 Gb/sec (4X NDR)'
    port['rail'] = 'r1'
    with edited({before: snapshot}):
        inspect(block, env, 'link_changed')
    print('PASS: direct rail evidence requires matching grants, enumerated ports and link modes')


def check_visibility(block, env, summary):
    path = block / 'run-1/right/rank-0/after.json'
    hidden = json.loads(path.read_text())
    del hidden['devices']['0101:00:00.0']  # unrelated, but visible at start
    with edited({path: hidden}):
        inspect(block, env, 'changed_visible_ports')
    # Never ask a worker for the host's complete inventory. Seeing just its
    # grant in both snapshots is sufficient; losing an assigned device is not.
    private = {}
    for file in block.glob('run-*/*/rank-*/[ab]*.json'):
        snapshot = json.loads(file.read_text())
        keep = ('000c:00:00.0', '000b:00:00.0', '0107:00:00.0', '0108:00:00.0')
        snapshot['profileMatched'] = False
        snapshot['devices'] = {pci: snapshot['devices'][pci] for pci in keep}
        private[file] = snapshot
    if len(private) != 24:
        raise RuntimeError('missing synthetic worker snapshots')
    with edited(private):
        if inspect(block, env) != summary:
            raise RuntimeError('worker required visibility of unrelated hardware')
        for pci in ('000c:00:00.0', '0108:00:00.0'):
            hidden = deepcopy(private[path])
            del hidden['devices'][pci]
            with edited({path: hidden}):
                inspect(block, env, 'missing_granted_device')
    print('PASS: worker sees only its own grant; missing assigned devices withhold the comparison')


def check_cohort(block, env):
    path = block / 'run-2/cohort.json'
    original = json.loads(path.read_text())
    # These changes are internally consistent on a worker that sat out run 2.
    # Looking only at the two machines in the capture would miss them.
    changed = deepcopy(original)
    idle = changed['workers'][1]
    gpu = idle['grant']['gpuPCI'][0]
    replacement = 'GPU-90000001-0000-4000-8000-000000000000'
    idle['pciMap']['devices'][gpu]['uuid'] = idle['grant']['gpuUUIDs'][0] = replacement
    with edited({path: changed}):
        inspect(block, env, 'changed_placement')
    changed = deepcopy(original)
    pod = changed['workers'][1]['grant']['podUID']
    with edited({path: json.dumps(changed).replace(pod, 'private-replacement')}):
        inspect(block, env, 'changed_placement')
    for field, identities in [('gpuPCI', 'gpuUUIDs'), ('nicPCI', 'nicGUIDs')]:
        changed = deepcopy(original)
        for worker in changed['workers']:
            worker['grant'][field].reverse()
            worker['grant'][identities].reverse()
        with edited({path: changed}):
            inspect(block, env, 'changed_placement')
    with edited({path: json.dumps(original).replace('private-leaf-alt-r0', 'new-first-switch')}):
        inspect(block, env, 'changed_placement')
    rec = block / 'run-2/left/rank-0/record.json'
    wrong = json.loads(rec.read_text())
    wrong['target']['podUID'] = 'private-replacement'
    with edited({rec: wrong}):
        inspect(block, env, 'unmatched_grant')
    first = block / 'run-1/cohort.json'
    wrong = json.loads(first.read_text())
    for worker in wrong['workers']:
        worker['grant']['nccl']['version'] = '2.32.6'
    with edited({first: wrong}):
        inspect(block, env, 'unsupported_runtime')
    wrong = json.loads(first.read_text())
    for worker in wrong['workers']:
        for key in ('gpuPCI', 'gpuUUIDs'):
            worker['grant'][key].reverse()
    with edited({first: wrong}):
        inspect(block, env, 'rank_gpu_mismatch')
    print('PASS: retained quartet, ordered allocations, device identity and switch mapping')


def check_delivery(block, env):
    # Keep every XML byte and placement control unchanged. Simulate the
    # explicit setting line on every rank of each guarded run.
    manual, mixed, partial = {}, {}, {}
    for path in block.glob('run-*/*/rank-*/record.json'):
        rec = json.loads(path.read_text())
        log = path.with_name('nccl.log')
        raw = log.read_text()
        selected = 'NCCL_TOPO_FILE set by environment to ' + rec['xmlPath']
        manual[path] = rec | {'xmlInput': 'explicit'}
        manual[log] = raw.replace('Loading topology file ', selected + '\n' + raw.split('NCCL INFO ', 1)[0]
                                  + 'NCCL INFO Loading topology file ')
        if path.parents[2].name in ('run-2', 'run-4'):
            continue  # both matching-leaf runs keep the explicit setting
        native = '/var/run/nvidia-topologyd/virtualTopology.xml'
        mixed[path] = rec | {'xmlInput': 'native', 'xmlPath': native}
        mixed[log] = raw.replace(rec['xmlPath'], native)
        partial[path] = rec
        partial[log] = raw
    with edited(manual):
        inspect(block, env)
    for changed in (mixed, partial):
        with edited(manual | changed):
            inspect(block, env, 'changed_setup')
    print('PASS: the XML input method stays fixed across all six placement runs')


def check_paths(block, env):
    folder = block / 'run-2'
    rank = folder / 'left/rank-0'
    record = rank / 'record.json'
    original = json.loads(record.read_text())
    with edited({record: original | {'setupSha256': 'c' * 64}}):
        inspect(block, env, 'changed_setup')
    log = rank / 'nccl.log'
    text = log.read_text()
    for extra, reason in [
        ('NCCL_IB_HCA set to =mlx5_ib7:1,mlx5_ib6:1', 'unexpected_filter'),
        ('NCCL_CROSS_NIC set by environment to 0.', 'wrong_effective_cross_nic'),
        ('NCCL_GRAPH_FILE set by environment to private-path', 'uncontrolled_graph'),
        ('Could not find a path for pattern 4, falling back to simple order', 'uncontrolled_graph')]:
        with edited({log: 'worker-000:1000:123 [0] NCCL INFO ' + extra + '\n' + text}):
            inspect(block, env, reason)
    # Keep both endpoints, GDR, port counters and the entire MPI roster intact.
    logs = list(folder.glob('*/rank-*/nccl.log'))
    with edited({p: p.read_text().replace('Channel 00/', 'Channel 01/') for p in logs}):
        inspect(block, env, 'changed_connectors')
    with edited({p: p.read_text().replace('rail=65537 (-1)', 'rail=65536 (-1)') for p in logs}):
        inspect(block, env, 'changed_rail_groups')
    with edited({log: text.replace('ncclTopoPopulateNics', 'other', 1)}):
        inspect(block, env, 'unknown_rail_groups')
    with edited({log: text.replace('NET/IB/1/', 'NET/IB/1(1)/', 1)}):
        inspect(block, env, 'invalid_baseline')
    with edited({log: text.replace('/GDRDMA', '', 1)}):
        inspect(block, env, 'invalid_baseline')
    wrong = rank / 'stdout.txt'
    with edited({wrong: wrong.read_text().replace('0 OK', '2 FAILED')}):
        inspect(block, env, 'invalid_baseline')
    after = rank / 'after.json'
    for pci, tx in [('0108:00:00.0', 68), ('0101:00:00.0', 4096)]:
        snapshot = json.loads(after.read_text())
        snapshot['devices'][pci]['ports'][0]['txBytes'] = tx
        with edited({after: snapshot}):
            inspect(block, env, 'invalid_baseline')
    # Both recorded directions of the reverse connector are absent. An
    # otherwise clean ordinary inspect cannot prove bidirectional rail use.
    with edited({p: ''.join(s for s in p.read_text().splitlines(keepends=True)
                            if '2[7] -> 0[7]' not in s) for p in logs}):
        inspect(block, env, 'incomplete_rail_traffic')
    print('PASS: identical setup and connectors, unfiltered NCCL, clean bidirectional IB evidence')


def check_rank_layout(block, env):
    # Exchange ranks 1 and 3 between hosts, keeping connector IDs, ports and
    # local GPU order intact. A complete rank/peer roster alone is insufficient.
    alternate = block.parent / 'alternate'
    shutil.copytree(block, alternate, ignore=shutil.ignore_patterns('run-2'))
    run = alternate / 'run-2'
    shutil.copytree(block / 'run-2', run, ignore=shutil.ignore_patterns('rank-1', 'rank-3'))
    stdout = run / 'left/rank-0/stdout.txt'
    table = stdout.read_text()
    for rank, src, dst, old, new in [(1, 'left', 'right', 'worker-000', 'worker-001'),
                                     (3, 'right', 'left', 'worker-001', 'worker-000')]:
        folder = run / dst / f'rank-{rank}'
        shutil.copytree(block / 'run-2' / src / folder.name, folder)
        record = folder / 'record.json'
        target = json.loads((run / dst / f'rank-{3-rank}/record.json').read_text())['target']
        fixture_file(record, json.dumps(json.loads(record.read_text()) | {'target': target}))
        log = folder / 'nccl.log'
        fixture_file(log, log.read_text().replace(old, new))
        table = table.replace(f'{1000+rank} on {old}', f'{1000+rank} on {new}')
    fixture_file(stdout, table)
    call(TRIAL + ['inspect', run / 'left', run / 'right'], env)
    inspect(alternate, env, 'changed_rank_layout')
    print('PASS: same global rank layout modulo worker identity and directory order')


def check_attempts(block, env):
    first, second = (block / f'run-{i}' for i in (1, 2))
    cohort = second / 'cohort.json'
    captures = list(second.glob('*/rank-*/record.json'))
    changes = {p: p.read_text().replace('private-attempt-2', 'private-attempt-1') for p in [cohort, *captures]}
    with edited(changes):
        inspect(block, env, 'reused_attempt')
    # Even if the string is reformatted this is the same communicator.
    with edited({p: p.read_text().replace('0xabc2', '0x0ABC1') for p in second.glob('*/rank-*/nccl.log')}):
        inspect(block, env, 'reused_attempt')
    # Run 2 now uses the same two machines as run 1, but fresh processes,
    # timestamps, communicator and workload. One of the six pairs is missing.
    changes = {p: p.read_text().replace('worker-4', 'worker-1') for p in second.glob('left/rank-*/record.json')}
    for key in ('before.json', 'after.json'):
        changes[second / 'left/rank-0' / key] = (first / 'right/rank-0' / key).read_text()
    with edited(changes):
        inspect(block, env, 'duplicate_pair')
    # Fail if even an idle member's authorization expired before all ranks finished.
    original = json.loads(cohort.read_text())
    original['workers'][1]['grant']['expiresAt'] = max(json.loads(p.read_text())['endedAt'] for p in captures)
    with edited({cohort: original}):
        inspect(block, env, 'unverified_placement')
    rec = json.loads(captures[0].read_text())
    rec['startedAt'] = json.loads((first / 'right/rank-0/record.json').read_text())['startedAt']
    with edited({captures[0]: rec}):
        inspect(block, env, 'invalid_run_order')
    with edited({cohort: '{"private-path": 1,"private-path": 2}'}):
        inspect(block, env, 'invalid_capture')
    for section in ('host', 'grant'):
        stale = json.loads(cohort.read_text())
        inactive = stale['workers'][1]
        record = inactive if section == 'host' else inactive['grant']
        record['observedAt'] = json.loads((first / 'cohort.json').read_text())['workers'][2]['observedAt']
        with edited({cohort: stale}):
            inspect(block, env, 'reused_observation')
    extra = second / 'spare'
    extra.mkdir()
    try:
        inspect(block, env, 'incomplete_run')
    finally:
        extra.rmdir()
    (block / 'run-7').mkdir()
    try:
        inspect(block, env, 'incomplete_block')
    finally:
        (block / 'run-7').rmdir()
    print('PASS: six fresh non-overlapping attempts; all pairs, no partial or extra captures')


def check_archive(block, env, summary):
    # Shift all clocks together. This must remain readable as history, never
    # qualify as a live placement candidate or depend on a CLI clock override.
    def earlier(obj, *fields):
        for key in fields:
            t = datetime.fromisoformat(obj[key].replace('Z', '+00:00'))
            obj[key] = (t - timedelta(days=2)).isoformat()

    changes = {}
    for path in block.glob('run-*/cohort.json'):
        data = json.loads(path.read_text())
        for worker in data['workers']:
            earlier(worker, 'observedAt')
            earlier(worker['pciMap'], 'expiresAt')
            for key in ('grant', 'evidence'):
                earlier(worker[key], 'observedAt', 'expiresAt')
        changes[path] = data
    for path in block.glob('run-*/*/rank-*/record.json'):
        data = json.loads(path.read_text())
        earlier(data, 'startedAt', 'endedAt')
        changes[path] = data
    with edited(changes):
        if inspect(block, env) != summary:
            raise RuntimeError('completed historical block changed on replay')
        command = trial['PLANNER'] + ['--placement-pairs']
        live = json.loads(call(command, env, data=changes[block / 'run-1/cohort.json']).stdout)
        if live['placement']['status'] != 'withheld':
            raise RuntimeError('historical evidence admitted to a live placement plan')
        call(command + ['--at', '2020-01-01T00:00:00Z'], env, 2)
    print('PASS: historical report, unchanged live expiry gate')


def check(agent, root):
    env = {'PATH': os.environ['PATH'], 'HOME': str(root)}
    block = capture_block(agent, root, env)
    # The comparison must use out-of-place timing, not the in-place value or run order.
    path = block / 'run-1/right/rank-0/stdout.txt'
    fixture_file(path, path.read_text().replace('128.00', '256.00', 1)
                 .replace('131.07', '65.54', 1).replace('196.61', '98.30', 1))
    summary = inspect(block, env)
    if (summary['status'] != 'observed' or len(summary['rows']) != 4 or len(summary['runs']) != 6
            or summary['rows'][0]['bytes'] != 16 << 20 or summary['rows'][0]['anchors'][0] != {
                'worker': 0, 'same': {'peer': 2, 'timeUs': 128},
                'different': [{'peer': 1, 'timeUs': 256, 'sameVsDifferentPct': -50},
                              {'peer': 3, 'timeUs': 128, 'sameVsDifferentPct': 0}]}):
        raise RuntimeError('expected both peer contrasts in one descriptive placement block')
    # Directory order is reversed in the first run. Worker indexes must follow
    # the first cohort, not the input path or the later inventory order.
    expected = [(0, 1), (3, 1), (2, 3), (0, 2), (1, 2), (3, 0)]
    for i, (run, (a, b)) in enumerate(zip(summary['runs'], expected, strict=True), 1):
        if (run['workers'] != sorted([a, b]) or run['relation'] != ('same' if i in (2, 4) else 'different')
                or sorted((row['fromWorker'], row['toWorker'], row['railIndex'], row['txBytes'], row['rxBytes'])
                          for row in run.get('railTraffic', [])) != sorted([
                    (a, b, 0, 40000, 36000), (a, b, 1, 40000, 36000),
                    (b, a, 0, 40000, 36000), (b, a, 1, 40000, 36000)])):
            raise RuntimeError('expected direct evidence in both directions on every rail')
        sending = next(t for t in run['railTraffic'] if t['fromWorker'] == a and t['railIndex'] == 0)
        if sending['sendRanks'] != [0] or sending['receiveRanks'] != [2]:
            raise RuntimeError('mixed MPI rank and cohort indexes')
    # Without a verified four-worker join, these same files still have unknown rails.
    single = TRIAL + ['inspect', block / 'run-1/left', block / 'run-1/right']
    if json.loads(call(single, env).stdout)['railTraffic'] is not None:
        raise RuntimeError('unmapped capture invented rail membership')
    print('PASS: four workers, six two-worker captures, both peer comparisons per anchor and size')
    check_rail_grants(block, env)
    check_visibility(block, env, summary)
    check_cohort(block, env)
    check_delivery(block, env)
    check_paths(block, env)
    check_rank_layout(block, env)
    check_attempts(block, env)
    check_archive(block, env, summary)


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('agent', type=Path)
    args = parser.parse_args()
    with TemporaryDirectory() as tmp:
        check(args.agent.resolve(strict=True), Path(tmp))
