"""Rehearse operator/Pod IB counter separation without accessing physical devices."""

import argparse
from copy import deepcopy
from datetime import datetime, timedelta
import json
import os
from pathlib import Path
import runpy
import shutil
from tempfile import TemporaryDirectory


peers = runpy.run_path(str(Path(__file__).with_name('verify-peer-matrix.py')))
trial = peers['trial']
TRIAL, call, edited = (trial[k] for k in ('TRIAL', 'call', 'edited'))
reporting = runpy.run_path(str(Path(__file__).with_name('verify-reporting.py')))
SKU = reporting['SKU']


def hosts(root, agent, env, template):
    # Each host has a full synthetic NDv5 PCI tree. Each immutable worker
    # sees only two pairs and neither counter, even with the IB link active.
    result = []
    for i, worker in enumerate(template['workers'], 1):
        host = root / f'private-host-{i}'
        reporting['fixture'](host)
        inventory = worker['pciMap']['devices']
        for file in host.glob('proc/*/information'):
            file.write_text('GPU UUID: ' + inventory[file.parent.name]['uuid'])
        for gid in host.glob('sys/bus/pci/devices/*/infiniband/*/ports/1/gids/0'):
            guid = inventory[gid.parents[5].name]['ports'][0]['guid']
            gid.write_text(f'fe80::{int(guid, 16):x}')
        pod = root / f'private-view-{i}'
        shutil.copytree(host, pod, ignore=shutil.ignore_patterns('counters'))
        trial['pci_reader'](host, agent)
        reader = trial['pci_reader'](pod, agent)
        view = json.loads(call([reader, '--pci-map', '--sku', SKU], env).stdout)
        view['profileMatched'] = False
        keep = ('000b:00:00.0', '000c:00:00.0', '0107:00:00.0', '0108:00:00.0')
        view['devices'] = {k: view['devices'][k] for k in keep}
        result.append(dict(host=host, pciMap=view, grant=deepcopy(worker['grant'])))
    return result


def capture(root, workers, env, pattern):
    samples = root / f'private-{pattern}-samples'
    samples.mkdir()
    collective = pattern.startswith('xml-')
    for worker in workers:
        worker['grant']['workload'] = 'try-' + pattern if collective else pattern

    def sample(phase):
        for i, worker in enumerate(workers):
            call(TRIAL + ['sample', phase, '--sku', SKU, '--agent', worker['host'] / 'agent',
                          '--output', samples / f'{phase}-{i}.json'], env | trial['target'](worker))

    sample('before')
    if collective:
        xml = 'absent' if pattern == 'xml-control' else 'explicit'
        roots = trial['rehearse'](root, dict(workers=workers), env, pattern, xml_input=xml, host_counters=True)
    else:
        roots = peers['capture'](root, workers, env, pattern, host_counters=True)
    for worker in workers:
        devices = worker['host'] / 'sys/bus/pci/devices'
        for path in devices.glob('010[78]*/infiniband/*/ports/1/counters/port_*_data'):
            # The real PCI reader converts from four-octet units.
            path.write_text(str(int(path.read_text()) + 83886080))
    sample('after')
    return roots, samples


def check(agent, root):
    env = {'PATH': os.environ['PATH'], 'HOME': str(root)}
    help_text = call(TRIAL + ['inspect', '--help'], env).stdout
    if not help_text or any(call(TRIAL + ['inspect', opt], env).stdout != help_text
                            for opt in ('--h', '--he', '--hel')):
        raise RuntimeError('inspect help no longer accepts its old prefixes')
    call(TRIAL + ['inspect', root, '--host', root], env, 2)
    example = trial['PYTHON'] + [trial['ROOT'] / 'test/verify-reporting.py', agent, '--example', '--aligned']
    template = json.loads(call(example, env).stdout)
    workers = hosts(root, agent, env, template)
    grant_a = peers['save_cohort'](root, template, 'rotated')
    control, a = capture(root, workers, env, 'rotated')
    inspect = TRIAL + ['inspect', *control]
    if json.loads(call(inspect, env, 1).stdout)['status'] == 'observed':
        raise RuntimeError('counterless worker accepted without host observations')
    report = json.loads(call([*inspect, '--host-counters', a], env).stdout)
    if (report.get('counterSource') != 'host' or report['channels']['proxy'] != 4
            or [w['peerVolume']['txBytes'] for w in report['workers']] != [671088640, 671088640]):
        raise RuntimeError('expected host TX on the two selected ports, not GPU or send counts')
    print('PASS: full host PCI observations joined to a two-pair Pod with no readable IB counters')
    grant_b = peers['save_cohort'](root, template, 'matched')
    candidate, b = capture(root, workers, env, 'matched')
    pair = TRIAL + ['pair', '--peers', '--control', *control, '--candidate', *candidate[::-1]]
    command = pair + ['--host-counters', a, b]
    result = json.loads(call(command, env).stdout)
    if (result.get('counterSource') != 'host' or result['status'] != 'observed'
            or result['rows'][0]['timeChangePct'] != -20 or result['counterWindowSeconds']['control'] <= 0):
        raise RuntimeError('host-backed peer comparison lost its counter source or used the wrong arm')
    # The cohort may run candidate first. Neither worker order nor filenames
    # decide who a sample belongs to. Swapped *attempts* must be refused.
    failure(pair, env, 'host_samples_required')
    failure(pair + ['--host-counters', b, a], env, 'invalid_host_sample')
    print('PASS: host-backed peer comparison in rank order; absent or exchanged samples cannot earn a time')
    mapped = command + ['--peer-cohorts', grant_a, grant_b]
    joined = json.loads(call(mapped, env).stdout)
    if (joined['peerRails']['rankRailIndexes'] != [0, 1, 0, 1] or joined['counterSource'] != 'host'
            or joined['rows'] != result['rows']):
        raise RuntimeError('independent operator map changed the timing or lost the source')
    # The worker finished but the authorization did not cover the host read.
    expired = json.loads(grant_b.read_text())
    expired['workers'][0]['grant']['expiresAt'] = json.loads((b / 'after-0.json').read_text())['startedAt']
    with edited({grant_b: expired}):
        failure(mapped, env, 'unverified_peer_grant')
    print('PASS: optional peer grants cover the full operator window, not just the child lifetimes')
    check_continuity(command, b, env)
    negative_controls(command, control, candidate, a, b, env)
    # Exercise the other benchmark and reverse the chronological order.
    candidate, b = capture(root, workers, env, 'xml-candidate')
    control, a = capture(root, workers, env, 'xml-control')
    pair = TRIAL + ['pair', '--control', *control[::-1], '--candidate', *candidate, '--host-counters', a, b]
    report = json.loads(call(pair, env).stdout)
    if (report.get('counterSource') != 'host' or len(report['rows']) != 4 or report['railTraffic'] is not None):
        raise RuntimeError('guarded AllReduce lost timings or invented rail identities')
    pid = candidate[1] / 'rank-3/record.json'
    record = json.loads(pid.read_text())
    with edited({pid: record | {'childPid': record['childPid'] + 1}}):
        failure(pair, env, 'wrong_rank_process')
    with edited({pid: {k: v for k, v in record.items() if k != 'counterSource'}}):
        failure(pair, env, 'wrong_host_counter_mode')
    print('PASS: guarded AllReduce with candidate collected first, verified process IDs, no invented rail IDs')


def failure(command, env, reason):
    output = call(command, env, 1)
    result = json.loads(output.stdout)
    if (reason not in result['reasons'] or result.get('rows') or output.stderr or result['status'] == 'observed'
            or any(v in output.stdout for v in ('private-', 'GPU-', 'mlx5', ':00:00.0', 'commId'))):
        raise RuntimeError('expected private rejection for ' + reason)


def check_continuity(command, later, env):
    # Both host intervals still cover the same volume when shifted by one
    # counter unit. A reset between attempts must not look like a clean pair.
    originals = {f: f.read_bytes() for f in later.glob('*-0.json')}
    try:
        for path, value in originals.items():
            record = json.loads(value)
            record['pciMap']['devices']['0108:00:00.0']['ports'][0]['txBytes'] -= 4
            path.write_text(json.dumps(record))
        failure(command, env, 'host_counter_discontinuity')
    finally:
        for path, value in originals.items():
            path.write_bytes(value)


def negative_controls(command, control, candidate, a, b, env):
    entry = b / 'after-1.json'
    raw = entry.read_bytes()
    value = json.loads(raw)

    def refuse(data, reason):
        try:
            entry.write_text(json.dumps(data))
            failure(command, env, reason)
        finally:
            entry.write_bytes(raw)

    refuse(value | {'phase': 'unexpected'}, 'invalid_host_sample')
    refuse(value | {'target': value['target'] | {'podUID': 'private-retired'}}, 'invalid_host_sample')
    refuse(value | {'startedAt': value['endedAt']}, 'invalid_host_window')
    after = json.loads((candidate[1] / 'rank-2/record.json').read_text())
    refuse(value | {'startedAt': after['startedAt']}, 'invalid_host_window')
    future = datetime.fromisoformat(value['endedAt']) + timedelta(days=1)
    refuse(value | {'startedAt': future.isoformat(), 'endedAt': (future + timedelta(seconds=1)).isoformat()},
           'invalid_host_window')
    for pci, field, new, reason in [
            ('0107', 'rxBytes', 0, 'invalid_host_interval'),
            ('0108', 'txBytes', 671088704, 'insufficient_peer_volume'),  # one four-byte unit short
            ('0107', 'guid', 'abcde0123456ff00', 'invalid_host_interval'),
            ('0107', 'rate', '100 Gb/sec (4X EDR)', 'invalid_host_interval'),
            ('0103', 'txBytes', 72, 'unexplained_host_traffic')]:
        bad = deepcopy(value)
        bad['pciMap']['devices'][pci + ':00:00.0']['ports'][0][field] = new
        refuse(bad, reason)
    replaced = deepcopy(value)
    replaced['pciMap']['devices']['000c:00:00.0']['uuid'] = 'GPU-99999999-0000-4000-8000-000000000008'
    refuse(replaced, 'host_gpu_mismatch')
    # A worker with a real reading cannot override it with operator bytes.
    for name in ('before.json', 'after.json'):
        file = candidate[0] / 'rank-0' / name
        snap = json.loads(file.read_text())
        port = snap['devices']['0108:00:00.0']['ports'][0]
        port['rxBytes'] = 0
        with edited({file: snap}):
            failure(command, env, 'mixed_counter_sources')
        del port['rxBytes'], port['countersAbsent']
        # Older readers and failed reads omit the byte fields too.
        with edited({file: snap}):
            failure(command, env, 'unverified_counter_absence')
        port['countersAbsent'] = 1
        with edited({file: snap}):
            failure(command, env, 'unverified_counter_absence')
    both = {}
    for name in ('before.json', 'after.json'):
        file = candidate[1] / 'rank-2' / name
        snap = json.loads(file.read_text())
        snap['devices']['0108:00:00.0']['ports'][0]['guid'] = '1234123412341234'
        both[file] = snap
    with edited(both):
        failure(command, env, 'host_port_mismatch')
    # Native IB can expose ungranted ports in sysfs. Making an outsider
    # visible to the Pod must not legalize traffic on that port.
    visible = {}
    extra = deepcopy(value['pciMap']['devices']['0103:00:00.0'])
    del extra['ports'][0]['txBytes'], extra['ports'][0]['rxBytes']
    extra['ports'][0]['countersAbsent'] = True
    for arm in (control, candidate):
        for name in ('before.json', 'after.json'):
            file = arm[1] / 'rank-2' / name
            snap = json.loads(file.read_text())
            snap['devices']['0103:00:00.0'] = extra
            visible[file] = snap
    with edited(visible):
        if not json.loads(call(command, env).stdout)['rows']:
            raise RuntimeError('idle visible outsider blocked a complete pair')
        bad = deepcopy(value)
        bad['pciMap']['devices']['0103:00:00.0']['ports'][0]['txBytes'] = 72
        try:
            entry.write_text(json.dumps(bad))
            inspect = TRIAL + ['inspect', *candidate, '--host-counters', b]
            report = json.loads(call(inspect, env, 1).stdout)
            if 'unexplained_port_activity' not in report['reasons']:
                raise RuntimeError('unselected host traffic did not invalidate the interval')
            failure(command, env, 'unexplained_port_activity')
        finally:
            entry.write_bytes(raw)
    # Rank lifetimes and worker samples are disjoint, but the first
    # operator collection extends into the following observation.
    earlier = a / 'after-0.json'
    previous = earlier.read_bytes()
    try:
        until = json.loads((b / 'before-0.json').read_text())['endedAt']
        earlier.write_text(json.dumps(json.loads(previous) | {'endedAt': until}))
        failure(command, env, 'invalid_run_order')
    finally:
        earlier.write_bytes(previous)
    call(command, env)
    print('PASS: host identity, direction, volume, hidden traffic, counter continuity and full time windows')


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('agent', type=Path)
    args = parser.parse_args()
    with TemporaryDirectory() as tmp:
        check(args.agent.resolve(strict=True), Path(tmp))
