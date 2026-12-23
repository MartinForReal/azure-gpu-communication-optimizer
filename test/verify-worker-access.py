"""Exercise the private operator-to-rank handoff without any hardware or cluster."""

import argparse
from copy import deepcopy
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory
import time


ROOT = Path(__file__).resolve().parents[1]
PYTHON = [sys.executable, '-B']
OPERATOR = [*PYTHON, ROOT / 'scripts/check-pod-groups.py', '--access-file']
TARGET = {'AGCO_TRIAL_WORKLOAD': 'job-a', 'AGCO_TRIAL_INSTANCE': 'worker-1',
          'AGCO_TRIAL_POD_UID': 'first-worker-1'}


def select(request, path, target=TARGET, *, code=0, registration=None):
    env = {'PATH': os.environ['PATH']} | target
    argv = [*OPERATOR, path]
    if registration is not None:
        argv.extend(['--registration', registration])
    result = subprocess.run(argv, input=json.dumps(request), text=True, capture_output=True,
                            timeout=10, env=env)
    if result.returncode != code or result.stderr:
        raise RuntimeError(f'expected operator exit {code}, received {result.returncode}')
    report = json.loads(result.stdout)
    if any(key in result.stdout for key in ('worker-', 'GPU-', 'mlx5', 'private-', '00:00.0', str(path))):
        raise RuntimeError('private grant was written to an operator diagnostic')
    return report


def registration_grants(root):
    return {method: root / (method + '.json') for method in ('cuda-pointer', 'dmabuf')}


def check_projection(request, root):
    path = root / 'private-grant.json'
    if select(request, path)['status'] != 'aligned' or path.stat().st_mode & 0o777 != 0o600:
        raise RuntimeError('expected a private projection of an aligned assignment')
    packet = json.loads(path.read_text())
    if not int(time.time() * 1000) < packet['expiresMs'] <= packet['issuedMs'] + 180000:
        raise RuntimeError('expected an expiring projection, not a permanent grant')
    if packet != {
        'version': 1, 'workload': 'job-a', 'instance': 'worker-1', 'podUID': 'first-worker-1',
        'issuedMs': packet['issuedMs'], 'expiresMs': packet['expiresMs'],
        'profileSHA256': 'c26ff47f1decf03d44ee6e90c4a8afd3bddeec334c5545008f33af2a297e2834',
        'pairs': [
            dict(gpuPCI='000c:00:00.0', gpuUUID='GPU-00000001-0000-4000-8000-000000000008',
                 nicPCI='0108:00:00.0', adapter='mlx5_ib7', port=1, guid='000000000000006c'),
            dict(gpuPCI='000b:00:00.0', gpuUUID='GPU-00000001-0000-4000-8000-000000000007',
                 nicPCI='0107:00:00.0', adapter='mlx5_ib6', port=1, guid='000000000000006b'),
        ]}:
        raise RuntimeError('grant must contain just this Pod and its local pairs in rank order')
    if select(request, path, code=1)['reason'] != 'access_file_unavailable' or json.loads(path.read_text()) != packet:
        raise RuntimeError('operator could overwrite an old grant')
    # A registration request needs a separate, explicit operator opt-in.
    for method, scoped in registration_grants(root).items():
        if select(request, scoped, registration=method)['status'] != 'aligned':
            raise RuntimeError('registration input lost alignment')
        authorized = json.loads(scoped.read_text())
        expected = packet | dict(version=2, registration=method, issuedMs=authorized['issuedMs'])
        if authorized != expected or scoped.stat().st_mode & 0o777 != 0o600:
            raise RuntimeError('registration must preserve the original target, scope and deadline')
    for options in (['--registration', 'auto'], ['--registration', 'dmabuf', '--registration', 'dmabuf']):
        invalid = root / 'invalid-request'
        result = subprocess.run([*OPERATOR, invalid, *options], input=json.dumps(request), text=True,
                                env=TARGET, capture_output=True, timeout=10)
        if result.returncode != 2 or result.stdout or result.stderr != 'invalid Pod group input\n' or invalid.exists():
            raise RuntimeError('unexpected operator registration option allowed')
    reordered = deepcopy(request)
    reordered['workers'].reverse()
    reordered['groups'].reverse()
    reordered['groups'][1]['grants'].reverse()
    # Another group's peer expires first. No derived file can outlive it.
    expiry = datetime.now(timezone.utc) + timedelta(seconds=40)
    reordered['groups'][0]['grants'][1]['expiresAt'] = expiry.isoformat()
    other = root / 'second.json'
    select(reordered, other)
    result = json.loads(other.read_text())
    if result['expiresMs'] != int(expiry.timestamp() * 1000) or result['pairs'] != packet['pairs']:
        raise RuntimeError('projection depends on list order or outlives another role')
    missing = root / 'private-withheld.json'
    for key in TARGET:
        if select(request, missing, TARGET | {key: 'private-retired'}, code=1)['reason'] != 'worker_not_current':
            raise RuntimeError('retired workload, worker or Pod received a file')
    # Keep the selector fixed. Even a valid new cohort cannot revive the old Pod.
    replaced = deepcopy(reordered)
    peer, replacement = replaced['groups'][1]['grants']
    replacement['podUID'] = 'replacement'
    peer['peerPodUIDs'] = ['replacement']
    if select(replaced, missing, code=1)['reason'] != 'worker_not_current' or missing.exists():
        raise RuntimeError('a replaced Pod received an access projection')
    select(replaced, root / 'new-pod.json', TARGET | {'AGCO_TRIAL_POD_UID': 'replacement'})
    # The selected Pod is fine, but the other role's remote ranks were reversed.
    remote = reordered['groups'][0]['grants'][1]
    for key in ('gpuPCI', 'gpuUUIDs'):
        remote[key].reverse()
    if select(reordered, missing, code=1)['status'] != 'mismatch' or missing.exists():
        raise RuntimeError('incomplete layout yielded an access projection')
    if select(reordered, missing, code=1, registration='dmabuf')['status'] != 'mismatch' or missing.exists():
        raise RuntimeError('registration authorized despite a rejected peer layout')
    print('PASS: operator projects one Pod only, in GPU rank order')
    return path


def without_identity(env):
    return {k: v for k, v in env.items() if k not in TARGET}


def registration_report(method, rank):
    return {'status': 'registered', 'scope': 'local_memory_region', 'method': method,
            'localRank': rank, 'topologyFile': 'matches_grant'}


def invoke(binary, grant, env, expected, code=0, *, identity=None, registration=None, cuda_order=False):
    argv = [binary, '--grant', grant]
    if identity is not None:
        argv.extend(['--identity-dir', identity])
    if registration is not None:
        argv.extend(['--registration', registration])
    if cuda_order:
        argv.append('--cuda-order')
    result = subprocess.run(argv, env=env, capture_output=True, timeout=30, text=True)
    if result.returncode != code or result.stderr or json.loads(result.stdout) != expected:
        raise RuntimeError(f'wrong or non-private rank report: expected {expected}, exit {result.returncode}')
    return json.loads(result.stdout)


def check_packet(binary, grant, env, root):
    packet = json.loads(grant.read_text())
    forged = root / 'private-invalid.json'

    def reject(data, reason='invalid_grant'):
        encoded = json.dumps(data, sort_keys=True, separators=(',', ':')) if isinstance(data, dict) else data
        forged.write_text(encoded)
        invoke(binary, forged, env, {'status': 'unknown', 'reason': reason}, 1)

    reject(packet | {'version': 2})
    reject(packet | {'registration': 'dmabuf'})
    reject(packet | {'version': 2, 'registration': 'auto'})
    reject(packet | {'workload': ''})
    reject(packet | {'profileSHA256': 'unknown'})
    reject(packet | {'issuedMs': packet['expiresMs']}, 'invalid_window')
    reject(packet | {'expiresMs': packet['issuedMs']}, 'invalid_window')
    reject(packet | {'expiresMs': packet['issuedMs'] + 180001}, 'invalid_window')
    reject(packet | {'pairs': []})
    reject(packet | {'extra': 'private'})
    reject('{"version":1,' + grant.read_text()[1:])
    reject('a' * 16385)
    for key, bad in [('gpuPCI', '0001:00:7f.0'), ('gpuUUID', 'GPU-00000000-0000-0000-0000-000000000000'),
                     ('adapter', 'private\nrecord'), ('nicPCI', 'private'), ('port', 2), ('guid', '0' * 16)]:
        # Alter only the *other* rank's record. It must still be rejected.
        for value in (bad, packet['pairs'][1][key]) if key != 'port' else (bad,):
            changed = deepcopy(packet)
            changed['pairs'][0][key] = value
            reject(changed)
    print('PASS: stale, ambiguous, duplicated and malformed local assignments withheld')


def check_failures(binary, grant, env, root):
    for status, reason, code in [
        ('unknown', 'invalid_probe_request', 10), ('unknown', 'cuda_unavailable', 11),
        ('mismatch', 'gpu_count', 12), ('mismatch', 'gpu_identity', 13),
        ('unknown', 'cuda_access_failed', 14), ('unknown', 'verbs_unavailable', 15),
        ('unknown', 'adapter_not_visible', 16), ('denied', 'verbs_permission', 17),
        ('unknown', 'verbs_query_failed', 18), ('ineligible', 'not_active_ib', 19),
        ('mismatch', 'port_identity', 20), ('unknown', 'nic_pci_unverified', 21),
        ('unknown', 'cleanup_failed', 22), ('unknown', 'port_identity_unverified', 23),
        ('mismatch', 'nic_pci', 24), ('unknown', 'probe_unavailable', 127),
    ]:
        invoke(binary, grant, env | {'FIXTURE_EXIT': str(code)}, {'status': status, 'reason': reason}, 1)
    for reply in ('private-driver-output', 'agco-access-v1 ok\n' + 'x' * 65536):
        invoke(binary, grant, env | {'FIXTURE_RESPONSE': reply},
               {'status': 'unknown', 'reason': 'probe_unavailable'}, 1)
    expiring = root / 'expiring.json'
    deadline = int(time.time() * 1000) + 500
    packet = json.loads(grant.read_text()) | {'expiresMs': deadline}
    expiring.write_text(json.dumps(packet, sort_keys=True, separators=(',', ':')))
    invoke(binary, expiring, env | {'FIXTURE_DELAY': '1'}, {'status': 'unknown', 'reason': 'invalid_window'}, 1)
    # A registration timeout may interrupt teardown. It must not look like
    # the pre-launch rejection of an already expired file.
    packet = json.loads(registration_grants(root)['dmabuf'].read_text())
    packet['expiresMs'] = int(time.time() * 1000) + 600
    expiring.write_text(json.dumps(packet, sort_keys=True, separators=(',', ':')))
    job = env | {'EXPECT_REGISTRATION': 'dmabuf', 'FIXTURE_RESPONSE': 'agco-mr-v1 dmabuf ok', 'FIXTURE_DELAY': '2'}
    invoke(binary, expiring, job, {'status': 'unknown', 'reason': 'probe_timeout'}, 1, registration='dmabuf')
    invoke(binary, expiring, job, {'status': 'unknown', 'reason': 'invalid_window'}, 1, registration='dmabuf')
    print('PASS: device failures, late results, driver output and unavailable libraries do not qualify')


def fixture_mask(visible, report):
    return ','.join(visible[i] for i in report['cudaOrdinals'])


def check_rank(checker, grant, root, mpi, driver_fixture):
    tools = root / 'read-only-tools'
    tools.mkdir()
    binary = tools / 'agco-access'
    shutil.copy2(checker, binary)
    binary.chmod(0o555)
    probe = tools / 'agco-access-probe'
    # Stand in for the external driver process, not the controller. No GPU,
    # verbs device, node inventory or coordinator is present in this test.
    probe.write_text(f'#!{sys.executable}\n' + '''import os, sys, time
assert os.environ['CUDA_VISIBLE_DEVICES'] == '7,6'
expected = [
    '2 0 000c:00:00.0 GPU-00000001-0000-4000-8000-000000000008 0108:00:00.0 mlx5_ib7 1 000000000000006c',
    '2 1 000b:00:00.0 GPU-00000001-0000-4000-8000-000000000007 0107:00:00.0 mlx5_ib6 1 000000000000006b',
]
if sys.argv[1:] == ['--cuda-order']:
    assert sys.stdin.read() == chr(10).join(expected) + chr(10)
    print(os.getenv('FIXTURE_RESPONSE', 'agco-order-v1 10'))
    sys.exit(0)
assert sys.argv[1:] == (['--registration', os.environ['EXPECT_REGISTRATION']]
                        if 'EXPECT_REGISTRATION' in os.environ else [])
assert sys.stdin.read() == expected[int(os.getenv('FIXTURE_ORDINAL') or os.environ['OMPI_COMM_WORLD_LOCAL_RANK'])] + chr(10)
print('private-driver-warning', file=sys.stderr)
time.sleep(float(os.getenv('FIXTURE_DELAY', '0')))
print(os.getenv('FIXTURE_RESPONSE', 'agco-access-v1 ok'))
sys.exit(int(os.getenv('FIXTURE_EXIT', '0')))
''')
    probe.chmod(0o555)
    env = TARGET | {'CUDA_VISIBLE_DEVICES': '7,6', 'OMPI_COMM_WORLD_LOCAL_RANK': '1',
                    'OMPI_COMM_WORLD_LOCAL_SIZE': '2', 'FIXTURE_ORDINAL': '1',
                    'NCCL_TOPO_FILE': str(ROOT / 'profiles/ndv5-topo.xml')}
    # A byte match is against this grant only. It neither proves provenance
    # nor tells us which XML file NCCL actually used.
    success = {'status': 'accessible', 'scope': 'local_devices', 'localRank': 1, 'topologyFile': 'matches_grant'}
    invoke(binary, grant, env, success)
    # An SSH-launched rank may not inherit its Pod's identity variables.
    remote = without_identity(env)
    wrong = {'status': 'unknown', 'reason': 'wrong_target'}
    invoke(binary, grant, remote, wrong, 1)
    ids = root / 'trial-id'
    ids.mkdir()
    (ids / 'workload').write_text('job-a\n')
    (ids / 'instance').write_text('worker-1')
    (ids / 'podUID').write_text('first-worker-1')
    invoke(binary, grant, remote, success, identity=ids)
    invoke(binary, grant, env, success, identity=ids)
    candidate = {'status': 'candidate', 'scope': 'visible_gpu_order', 'localRank': 1, 'cudaOrdinals': [1, 0]}
    invoke(binary, grant, remote, candidate, identity=ids, cuda_order=True)
    invoke(binary, grant, remote, wrong, 1, cuda_order=True)
    for reply in ('agco-access-v1 ok', 'agco-order-v1 00', 'agco-order-v1 12', 'agco-order-v1 /1',
                  'agco-order-v1 0', 'agco-order-v1 10x', 'private-driver-output'):
        invoke(binary, grant, env | {'FIXTURE_RESPONSE': reply},
               {'status': 'unknown', 'reason': 'probe_unavailable'}, 1, cuda_order=True)
    # A benchmark override changes a benchmark binding, not CUDA enumeration.
    invoke(binary, grant, env | {'NCCL_TESTS_DEVICE': '1'}, candidate, cuda_order=True)
    for key, name in (('AGCO_TRIAL_WORKLOAD', 'workload'), ('AGCO_TRIAL_INSTANCE', 'instance'),
                      ('AGCO_TRIAL_POD_UID', 'podUID')):
        # An inherited conflict (even a present empty value) cannot be
        # hidden by the files, nor a missing or stale file by the environment.
        for bad in ('private-retired', ''):
            invoke(binary, grant, remote | {key: bad}, wrong, 1, identity=ids)
        path = ids / name
        path.unlink()
        invoke(binary, grant, env, wrong, 1, identity=ids)
        for bad in ('private-retired', TARGET[key] + '\n\n', 'x' * 130):
            path.write_text(bad)
            invoke(binary, grant, env, wrong, 1, identity=ids)
        path.write_text(TARGET[key])
    print('PASS: private worker identity files, no launcher-wide identity, mismatches withheld')
    for method, scoped in registration_grants(root).items():
        response = {'FIXTURE_RESPONSE': f'agco-mr-v1 {method} ok', 'EXPECT_REGISTRATION': method}
        registered = registration_report(method, 1)
        invoke(binary, scoped, remote | response, registered, identity=ids, registration=method)
        invoke(binary, scoped, env | response, registered, registration=method)
        other = 'dmabuf' if method == 'cuda-pointer' else 'cuda-pointer'
        unapproved = {'status': 'unknown', 'reason': 'registration_not_authorized'}
        invoke(binary, scoped, env, unapproved, 1, cuda_order=True)
        invoke(binary, grant, env, unapproved, 1, registration=method)
        invoke(binary, scoped, env, unapproved, 1)
        invoke(binary, scoped, env, unapproved, 1, registration=other)
        invoke(binary, scoped, env | {'AGCO_TRIAL_POD_UID': 'old'}, wrong, 1, registration=method)
        # Neither the old success record nor a different method is valid.
        for marker in ('agco-access-v1 ok', f'agco-mr-v1 {other} ok', response['FIXTURE_RESPONSE'] + 'x'):
            invoke(binary, scoped, env | response | {'FIXTURE_RESPONSE': marker},
                   {'status': 'unknown', 'reason': 'probe_unavailable'}, 1, registration=method)
    for option in (['--registration', 'auto'], ['--registration', 'dmabuf'] * 2,
                   ['--cuda-order'] * 2, ['--cuda-order', '--registration', 'dmabuf'],
                   ['--registration', 'dmabuf', '--cuda-order']):
        result = subprocess.run([binary, '--grant', grant, *option], env=env, capture_output=True, timeout=10)
        if result.returncode != 2 or result.stdout or not result.stderr.startswith(b'usage: agco-access '):
            raise RuntimeError('unknown or repeated registration method accepted')
    print('PASS: registration requires a matching new grant, launcher request and method-specific reply')
    torch = {k: v for k, v in env.items() if not k.startswith('OMPI_')}
    torch.update(LOCAL_RANK='0', LOCAL_WORLD_SIZE='2', FIXTURE_ORDINAL='0')
    invoke(binary, grant, torch, success | {'localRank': 0})
    invoke(binary, grant, env | {'LOCAL_RANK': '1', 'LOCAL_WORLD_SIZE': '2'}, success)
    for changes in ({'LOCAL_RANK': '0', 'LOCAL_WORLD_SIZE': '2'}, {'LOCAL_WORLD_SIZE': '2'},
                    {'OMPI_COMM_WORLD_LOCAL_RANK': '01'}, {'OMPI_COMM_WORLD_LOCAL_SIZE': '3'},
                    {'OMPI_COMM_WORLD_LOCAL_RANK': '2'}, {'NCCL_TESTS_DEVICE': '0'}):
        invoke(binary, grant, env | changes, {'status': 'unknown', 'reason': 'invalid_rank'}, 1)
    for key in TARGET:
        invoke(binary, grant, env | {key: 'private-retired'}, {'status': 'unknown', 'reason': 'wrong_target'}, 1)
    other = root / 'private-other.xml'
    invoke(binary, grant, env | {'NCCL_TOPO_FILE': str(other)}, success | {'topologyFile': 'unreadable'})
    other.write_text('private-other')
    invoke(binary, grant, env | {'NCCL_TOPO_FILE': str(other)}, success | {'topologyFile': 'different'})
    check_packet(binary, grant, env, root)
    check_failures(binary, grant, env, root)
    print('PASS: fixed sibling probe uses local rank, not a machine ordinal, no identifiers in the report')
    drivers = {}
    if driver_fixture:
        # Switch only the external CUDA/verbs/sysfs calls to stand-ins. Exercise
        # the real process protocol with the operator's unmodified projection.
        probe.unlink()
        shutil.copy2(driver_fixture, probe)
        probe.chmod(0o555)
        drivers = {'SCENARIO': 'matching', 'WORKER_FIXTURE': '1'}
        invoke(binary, grant, env | drivers, success)
        invoke(binary, grant, torch | drivers, success | {'localRank': 0})
        # The user controls the existing mask; the checker reports only
        # positions in it. Rehearse the launcher's change in this fixture.
        original = ['6', '7']
        for job, rank in ((env, 1), (torch, 0)):
            reversed_job = job | drivers | {'CUDA_VISIBLE_DEVICES': ','.join(original)}
            invoke(binary, grant, reversed_job, {'status': 'mismatch', 'reason': 'gpu_identity'}, 1)
            report = invoke(binary, grant, reversed_job, candidate | {'localRank': rank}, cuda_order=True)
            reordered = fixture_mask(original, report)
            corrected = reversed_job | {'CUDA_VISIBLE_DEVICES': reordered}
            invoke(binary, grant, corrected, candidate | {'localRank': rank, 'cudaOrdinals': [0, 1]}, cuda_order=True)
            invoke(binary, grant, corrected, success | {'localRank': rank})
        # Rank 1 can still open its own correct pair despite a stale rank 0
        # GPU. The complete view must also match before passing the relaunch.
        invoke(binary, grant, env | drivers | {'SCENARIO': 'other-uuid'}, success)
        for scenario, reason in [('count-mismatch', 'gpu_count'), ('duplicate-gpu', 'gpu_identity'),
                                 ('other-uuid', 'gpu_identity')]:
            invoke(binary, grant, env | drivers | {'SCENARIO': scenario},
                   {'status': 'mismatch', 'reason': reason}, 1, cuda_order=True)
        # A complete order is not evidence that the NIC opened.
        denied = env | drivers | {'SCENARIO': 'open-denied'}
        invoke(binary, grant, denied, candidate | {'cudaOrdinals': [0, 1]}, cuda_order=True)
        invoke(binary, grant, denied, {'status': 'denied', 'reason': 'verbs_permission'}, 1)
        print('PASS: CUDA order is a complete permutation; both ranks must recheck access after the launcher change')
        for fault, status, reason in [
            ('uuid-mismatch', 'mismatch', 'gpu_identity'), ('open-denied', 'denied', 'verbs_permission'),
            ('no-gids', 'unknown', 'port_identity_unverified'), ('zero-gid', 'unknown', 'port_identity_unverified'),
            ('guid', 'mismatch', 'port_identity'), ('unreadable', 'unknown', 'nic_pci_unverified'),
            ('wrong-nic', 'mismatch', 'nic_pci'),
        ]:
            invoke(binary, grant, torch | drivers | {'SCENARIO': fault}, {'status': status, 'reason': reason}, 1)
        print('PASS: operator to checker to native probe; missing evidence, mismatch and denied access differ')
        for method, scoped in registration_grants(root).items():
            job = remote | drivers | {'EXPECT_METHOD': method}
            invoke(binary, scoped, job, registration_report(method, 1), identity=ids, registration=method)
            invoke(binary, scoped, job | {'RDMAV_ALLOW_DISASSOC_DESTROY': '1'},
                   {'status': 'unknown', 'reason': 'unverified_cleanup_policy'}, 1, identity=ids, registration=method)
            faults = [('pd', 'unknown', 'protection_domain_failed'), ('mr-denied', 'denied', 'verbs_permission'),
                      ('mr', 'unknown', 'memory_registration_failed'), ('deregister', 'unknown', 'cleanup_failed')]
            if method == 'dmabuf':
                faults += [('no-dmabuf', 'unknown', 'dmabuf_unavailable'),
                           ('export-failed', 'unknown', 'dmabuf_export_failed')]
            else:
                faults += [('sync-memops', 'unknown', 'sync_memops_failed')]
            for fault, status, reason in faults:
                invoke(binary, scoped, job | {'SCENARIO': fault}, {'status': status, 'reason': reason},
                       1, identity=ids, registration=method)
        print('PASS: registration via the selected adapter; method-specific failures and cleanup are not access passes')
    if mpi:
        env = TARGET | drivers | {'PATH': os.environ['PATH'], 'HOME': str(root), 'CUDA_VISIBLE_DEVICES': '7,6',
                                  'NCCL_TOPO_FILE': str(ROOT / 'profiles/ndv5-topo.xml')}
        launch = ['mpirun', '--host', 'localhost:2', '-np', '2', '--bind-to', 'none',
                  '--map-by', 'ppr:2:node:oversubscribe', '--timeout', '30', binary, '--grant']
        remote = without_identity(env)

        def launch_pair(options, variables, expected):
            result = subprocess.run(launch + options, capture_output=True, text=True, env=variables, timeout=45, check=True)
            reports = [json.loads(line) for line in result.stdout.splitlines()]
            if sorted(reports, key=lambda x: x['localRank']) != expected:
                raise RuntimeError('the launcher must check each local rank exactly once')
            return reports

        expected = [success | {'localRank': 0}, success]
        launch_pair([grant], env, expected)
        launch_pair([grant, '--identity-dir', ids], remote, expected)
        print('PASS: real two-process Open MPI launcher with and without inherited identity, simulated hardware')
        if driver_fixture:
            visible = ['6', '7']
            reports = launch_pair([grant, '--identity-dir', ids, '--cuda-order'],
                                  remote | {'CUDA_VISIBLE_DEVICES': ','.join(visible)},
                                  [candidate | {'localRank': i} for i in (0, 1)])
            mask = fixture_mask(visible, reports[0])
            launch_pair([grant, '--identity-dir', ids, '--cuda-order'], remote | {'CUDA_VISIBLE_DEVICES': mask},
                        [candidate | {'localRank': i, 'cudaOrdinals': [0, 1]} for i in (0, 1)])
            launch_pair([grant, '--identity-dir', ids], remote | {'CUDA_VISIBLE_DEVICES': mask}, expected)
            print('PASS: two MPI ranks agree on the order and pass an independent access check after relaunch')
            for method, scoped in registration_grants(root).items():
                launch_pair([scoped, '--identity-dir', ids, '--registration', method],
                            remote | {'EXPECT_METHOD': method}, [registration_report(method, i) for i in (0, 1)])
            print('PASS: both registration methods on both local MPI ranks with simulated CUDA and verbs')


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('agent', type=Path)
    parser.add_argument('checker', type=Path)
    parser.add_argument('--mpi', action='store_true', help='also run two local Open MPI processes as a non-root user')
    parser.add_argument('--driver-fixture', type=Path, help='test build from verify-access-probe.sh only')
    args = parser.parse_args()
    example = [*PYTHON, ROOT / 'test/verify-pod-groups.py', args.agent.resolve(strict=True), '--example']
    data = json.loads(subprocess.check_output(example, timeout=30))
    with TemporaryDirectory() as tmp:
        grant = check_projection(data, Path(tmp))
        check_rank(args.checker, grant, Path(tmp), args.mpi, args.driver_fixture)
