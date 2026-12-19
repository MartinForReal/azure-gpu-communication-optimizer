"""Opt-in Open MPI rank wrapper. Work on private files in the worker only."""

from datetime import datetime, timedelta, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess

from trial_input import read_input
from trial_profile import PROFILE, reference_devices, timestamp, valid_id


MODES = ('baseline', 'prune-control', 'prune-candidate', 'rail-control', 'rail-candidate')
ARGS = '-b 16M -e 1G -f 4 -g 1 -t 1 -w 5 -n 20 -c 1 -d float -o sum'.split()


class Withheld(Exception):
    """Only static diagnostic codes may cross the private capture boundary."""


def require(condition, code):
    if not condition:
        raise Withheld(code)


def load(path):
    with path.open('rb') as f:
        return read_input(f)


def target(directory):
    identity = {}
    for key, suffix in [('workload', 'WORKLOAD'), ('instance', 'INSTANCE'), ('podUID', 'POD_UID')]:
        value = os.environ.get('AGCO_TRIAL_' + suffix)
        if directory is not None:
            with (directory / key).open(encoding='ascii') as stream:
                projected = stream.read(130).removesuffix('\n')
            require(value in (None, projected), 'conflicting_identity')
            value = projected
        require(valid_id(value), 'missing_identity')
        identity[key] = value
    return identity


def capture(agent, sku):
    result = subprocess.run([agent, '--pci-map', '--sku', sku], capture_output=True,
                            check=True, timeout=10, stdin=subprocess.DEVNULL)
    return json.loads(result.stdout)


def xml_info():
    default = '/var/run/nvidia-topologyd/virtualTopology.xml'
    path = Path(os.environ.get('NCCL_TOPO_FILE', default))
    if 'NCCL_TOPO_FILE' not in os.environ and not path.exists():
        return None, None
    with path.open('rb') as f:
        raw = f.read(1024 * 1024 + 1)
    require(len(raw) <= 1024 * 1024, 'topology_too_large')
    return str(path), hashlib.sha256(raw).hexdigest()


def check_snapshot(snapshot, sku, local_only=False):
    require(snapshot['source'] == 'guest+profile' and snapshot['sku'] == sku
            and sku in PROFILE['skus'] and snapshot['profileSHA256'] == PROFILE['sha256']
            and (local_only or snapshot.get('incompletePorts', False) is False), 'invalid_guest_snapshot')
    # A Pod may see only its allocated devices. Check those against the reference.
    devices, reference = snapshot['devices'], reference_devices()
    require(devices and all(reference[pci] == (device['kind'], device['localityGroup'])
                            for pci, device in devices.items()), 'wrong_profile')


def check_plan(plan, mode, identity, size, snapshot, start):
    require(type(plan['schema']) is int and plan['schema'] == 1
            and re.fullmatch('[a-f0-9]{64}', plan['cohort'])
            and plan['target'] == identity and plan['mode'] == mode, 'wrong_target_or_arm')
    require(start < timestamp(plan['expiresAt']) <= start + timedelta(minutes=3), 'invalid_window')
    gpus, nics = plan['gpus'], plan['nics']
    devices, reference = snapshot['devices'], reference_devices()
    require(len(gpus) == size and 1 <= size <= len(nics) <= 8, 'wrong_grant_size')
    groups = set()
    for pci, uuid in gpus.items():
        kind, group = reference[pci]
        require(kind == 'gpu' and devices[pci]['uuid'] == uuid and uuid, 'gpu_changed')
        groups.add(group)
    by_rail = {}
    for pci, nic in nics.items():
        kind, group = reference[pci]
        port, = devices[pci]['ports']
        name = port['adapter'] + ':1'
        require(kind == 'ib' and port['state'] == '4: ACTIVE' and port['layer'] == 'InfiniBand'
                and port['number'] == 1 and port['guid'] == nic['guid'] and nic['guid']
                and name == nic['port'] and re.fullmatch(r'[A-Za-z][A-Za-z0-9_.-]{0,14}:1', name),
                'port_changed')
        index = nic['rail']
        if group in groups:
            require(type(index) is int and index not in by_rail, 'ambiguous_rail')
            by_rail[index] = name
        else:
            require(index is None, 'nonlocal_rail')
    require(set(by_rail) == set(range(size)) and len(set(by_rail.values())) == size, 'missing_local_port')
    tagged = mode == 'rail-candidate'
    ports = [f'{by_rail[i]}:{i}' if tagged else by_rail[i] for i in range(size)]
    expected = None if mode == 'prune-control' else '=' + ','.join(ports)
    require(plan['hcaFilter'] == expected and (not mode.startswith('rail-') or size >= 2), 'wrong_filter')


def environment(folder, plan):
    env = os.environ.copy()
    debug = {'NCCL_DEBUG': 'INFO', 'NCCL_DEBUG_SUBSYS': 'INIT,NET,GRAPH,ENV',
             'NCCL_DEBUG_FILE': str(folder / 'nccl.log')}
    restricted = set(debug) | {'NCCL_TOPO_FILE'}
    if plan is not None:
        restricted.update(('NCCL_IB_HCA', 'NCCL_CROSS_NIC', 'NCCL_IB_DISABLE', 'NCCL_NET'))
    config_files = []
    user_file = env.get('NCCL_CONF_FILE') or Path.home() / '.nccl.conf'
    for path in (Path(user_file), Path('/etc/nccl.conf')):
        if not path.exists():
            continue
        with path.open(encoding='utf-8') as f:
            config = f.read(65537)
        config_files.append(config)
        require(len(config) <= 65536 and all(line.partition('=')[0].strip() not in restricted
                                              for line in config.splitlines()), 'config_override')
    require(not any(key.startswith('NCCL_TESTS_') for key in env), 'benchmark_override')
    require(all(key not in env or env[key] == value for key, value in debug.items())
            and 'NCCL_DEBUG_FILE' not in env, 'debug_override')
    if plan is not None:
        require(type(plan['crossNic']) is int and plan['crossNic'] in (0, 2)
                and env.get('NCCL_CROSS_NIC', '2') == str(plan['crossNic'])
                and 'NCCL_IB_HCA' not in env and env.get('NCCL_IB_DISABLE', '0') == '0'
                and env.get('NCCL_NET', 'IB') == 'IB', 'transport_override')
        if plan['hcaFilter'] is not None:
            env['NCCL_IB_HCA'] = plan['hcaFilter']
    env.update(debug)
    # Compare tuning inputs before the intended per-arm HCA edit. Never save an
    # environment dump. The XML path can differ; its digest is checked separately.
    settings = {k: v for k, v in os.environ.items() if k.startswith(('NCCL_', 'CUDA_'))
                and k not in ('NCCL_TOPO_FILE', 'NCCL_CONF_FILE')}
    setup = hashlib.sha256(json.dumps([settings, config_files], sort_keys=True).encode())
    return env, setup


def run(args):
    require((args.mode == 'baseline') == (args.plan is None), 'wrong_input_for_mode')
    plan = load(args.plan) if args.plan else None
    sku = args.sku if args.mode == 'baseline' else plan['sku']
    if sku not in PROFILE['skus']:
        raise ValueError
    rank, world, local, size = (int(os.environ['OMPI_COMM_WORLD_' + key])
                                for key in ('RANK', 'SIZE', 'LOCAL_RANK', 'LOCAL_SIZE'))
    require(0 <= rank < world and 0 <= local < size <= 8 and world >= 2
            and (world == 2 * size or (plan is None and world == size)), 'unsupported_layout')
    folder = args.output.resolve() / f'rank-{rank}'
    require('%' not in str(folder) and not folder.exists(), 'invalid_capture_path')
    require(args.binary.name == 'all_reduce_perf' and args.binary.is_file()
            and os.access(args.binary, os.X_OK), 'invalid_binary')
    identity = target(args.identity_dir)
    env, setup = environment(folder, plan)
    with args.binary.open('rb') as f:
        while chunk := f.read(1024 * 1024):
            setup.update(chunk)
    xml_path, digest = xml_info()
    require(plan is None or digest == PROFILE['sha256'], 'wrong_topology')
    before = capture(args.agent.resolve(strict=True), sku)
    check_snapshot(before, sku, world == size)
    start = datetime.now(timezone.utc)
    if plan is not None:
        check_plan(plan, args.mode, identity, size, before, start)
    if args.action == 'check':
        return 0
    os.umask(0o077)
    folder.mkdir(mode=0o700, parents=True, exist_ok=False)
    if local == 0:
        (folder / 'before.json').write_text(json.dumps(before))
    with (folder / 'stdout.txt').open('xb') as out, (folder / 'stderr.txt').open('xb') as err:
        result = subprocess.run([args.binary.resolve(), *ARGS], env=env, stdout=out, stderr=err)
    end = datetime.now(timezone.utc)
    if local == 0:
        (folder / 'after.json').write_text(json.dumps(capture(args.agent.resolve(strict=True), sku)))
    record = dict(setupSha256=setup.hexdigest(), xmlPath=xml_path, xmlSha256=digest, target=identity, plan=plan,
                  mode=args.mode, sku=sku, rank=rank, world=world,
                  localRank=local, localSize=size, startedAt=start.isoformat(), endedAt=end.isoformat(),
                  exitCode=result.returncode)
    (folder / 'record.json').write_text(json.dumps(record))
    return int(result.returncode != 0)
