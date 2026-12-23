"""Opt-in Open MPI rank wrapper. Work on private files in the worker only."""

from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess

import peer_matrix
from nccl_channels import GDR_OVERRIDES, PEER_OVERRIDES, PXN_OVERRIDES
from nccl_results import PEER_TEST
from trial_input import MAX_INPUT_BYTES, read_input, worker_target
from trial_profile import (MODES, PROFILE, check_plan, monitored_nic, ordered_pairs, pairing_gpu,
                           reference_devices, require, timestamp, valid_counter, valid_id, valid_rate)


ARGS = '-b 16M -e 1G -f 4 -g 1 -t 1 -w 5 -n 20 -c 1 -d float -o sum'.split()


def load(path):
    with path.open('rb') as f:
        return read_input(f)


def target(directory):
    identity = worker_target()
    for key, value in identity.items():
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


NATIVE_XML = '/var/run/nvidia-topologyd/virtualTopology.xml'


def xml_info(expected):
    configured = os.environ.get('NCCL_TOPO_FILE')
    if expected:
        # An inaccessible file is not a verified no-XML control. Including
        # both inputs would also mask a lost launcher export in a manual run.
        try:
            os.lstat(NATIVE_XML)
            native = True
        except FileNotFoundError:
            native = False
        kind = 'explicit' if configured is not None else 'native' if native else 'absent'
        require(kind == expected and (configured is None or (os.path.isabs(configured) and not native)),
                'unexpected_xml_input')
        if kind == 'absent':
            return None, None
    elif configured is None and not Path(NATIVE_XML).exists():
        return None, None  # Preserve legacy discovery, including a dangling fallback symlink.
    if configured is None:
        configured = NATIVE_XML
    # fopen in NCCL receives the original string, including any trailing '/'.
    require(os.path.isfile(configured), 'unreadable_topology')
    with open(configured, 'rb') as f:
        raw = f.read(1024 * 1024 + 1)
    require(len(raw) <= 1024 * 1024, 'topology_too_large')
    digest = hashlib.sha256(raw).hexdigest()
    require(not expected or digest == PROFILE['sha256'], 'unexpected_xml_input')
    return configured, digest


def check_libraries(binary, env):
    # List dependencies of an operator-trusted binary without entering the
    # benchmark. The loader and its paths are private to this rank.
    code = 'benchmark_libraries_unavailable'
    loader = '/lib64/ld-linux-x86-64.so.2'
    with binary.open('rb') as stream:
        require(stream.read(7) == b'\x7fELF\x02\x01\x01', code)
    require(os.access(loader, os.X_OK), code)
    result = subprocess.run([loader, '--list', binary.absolute()], env=env, stdin=subprocess.DEVNULL,
                            capture_output=True, timeout=10)
    require(result.returncode == 0 and not result.stderr and b'=> not found' not in result.stdout, code)
    # Relative search paths are resolved from the actual rank's cwd.
    names = re.findall(rb'(?m)^[ \t]*(\S+) => .+ \(0x[0-9a-f]+\)$', result.stdout)
    for pattern in (rb'libmpi\.so(?:\.[0-9]+)*', rb'libcudart\.so(?:\.[0-9]+)*', rb'libnccl\.so\.2'):
        require(sum(bool(re.fullmatch(pattern, name)) for name in names) == 1, code)


def check_snapshot(snapshot, sku, local_only=False):
    require(snapshot['source'] == 'guest+profile' and snapshot['sku'] == sku
            and sku in PROFILE['skus'] and snapshot['profileSHA256'] == PROFILE['sha256']
            and (local_only or snapshot.get('incompletePorts', False) is False), 'invalid_guest_snapshot')
    # A Pod may see only its allocated devices. Check those against the reference.
    devices, reference = snapshot['devices'], reference_devices()
    require(devices and all(reference[pci] == (device['kind'], device['localityGroup'])
                            for pci, device in devices.items()), 'wrong_profile')


def check_ports(snapshot, plan, *, host_counters=False):
    devices = {pci: dev for pci, dev in snapshot['devices'].items()
               if dev['kind'] == 'ib' and monitored_nic(pci, plan)}
    require(devices, 'no_ib_ports')
    seen, adapters = set(), set()
    for pci, device in devices.items():
        require(len(device.get('ports', ())) == 1, 'unverified_ib_port')
        port, = device['ports']
        guid, name = port.get('guid'), port.get('adapter')
        # An ungranted PXN control port may be down. It must still have
        # readable counters: replay checks that it stayed idle.
        down = plan and MODES[plan['mode']].pxn and pci not in plan['nics'] and port['state'] == '1: DOWN'
        require(port['layer'] == 'InfiniBand' and type(port['number']) is int and port['number'] == 1
                and guid and re.fullmatch('[a-f0-9]{16}', guid) and int(guid, 16) and guid not in seen
                and valid_id(name) and name not in adapters
                and (down or (port['state'] == '4: ACTIVE' and valid_rate(port.get('rate')))), 'unverified_ib_port')
        seen.add(guid)
        adapters.add(name)
        if host_counters:
            require('txBytes' not in port and 'rxBytes' not in port, 'mixed_counter_sources')
            require(port.get('countersAbsent') is True, 'unverified_counter_absence')
        else:
            require(port.get('countersAbsent', False) is False
                    and valid_counter(port.get('txBytes')) and valid_counter(port.get('rxBytes')),
                    'ib_counters_unavailable')


def environment(folder, plan, *, guarded_xml, peers=False):
    env = os.environ.copy()
    debug = {'NCCL_DEBUG': 'INFO', 'NCCL_DEBUG_SUBSYS': 'INIT,NET,GRAPH,ENV',
             'NCCL_DEBUG_FILE': str(folder / 'nccl.log')}
    restricted = set(debug) | {'NCCL_TOPO_FILE'}
    policy = MODES[plan['mode']] if plan is not None else None
    if peers:
        # Test the peer mapping alone. Never replace a user's transport policy.
        require(PEER_OVERRIDES.isdisjoint(env), 'transport_override')
        restricted.update(PEER_OVERRIDES)
    if guarded_xml or (policy is not None and (policy.compare_cross_nic or policy.fixed_port)):
        # These tests need live search. Imports skip it and dump paths can
        # collide across ranks or trigger a second XML load.
        external = {'NCCL_GRAPH_FILE', 'NCCL_GRAPH_DUMP_FILE', 'NCCL_TOPO_DUMP_FILE'}
        require(external.isdisjoint(env), 'graph_override')
        restricted.update(external)
    if policy is not None:
        restricted.update(('NCCL_IB_HCA', 'NCCL_CROSS_NIC', 'NCCL_IB_DISABLE', 'NCCL_NET'))
        if policy.fixed_port:
            overrides = GDR_OVERRIDES | {'NCCL_CROSS_NIC'}
            if policy.pxn:
                overrides |= PXN_OVERRIDES
            require(overrides.isdisjoint(env), 'transport_override')
            restricted.update(overrides)
    config_files = []
    user_file = env.get('NCCL_CONF_FILE') or Path.home() / '.nccl.conf'
    for path in (Path(user_file), Path('/etc/nccl.conf')):
        if not path.exists():
            continue
        with path.open(encoding='utf-8') as f:
            config = f.read(65537)
        config_files.append(config)
        if peers:
            require(not any(line.lstrip().startswith('NCCL_TESTS_') for line in config.splitlines()),
                    'benchmark_override')
        require(len(config) <= 65536 and all(line.partition('=')[0].strip() not in restricted
                                              for line in config.splitlines()), 'config_override')
    require(not any(key.startswith('NCCL_TESTS_') for key in env), 'benchmark_override')
    require(all(key not in env or env[key] == value for key, value in debug.items())
            and 'NCCL_DEBUG_FILE' not in env, 'debug_override')
    if plan is not None:
        # Only the dedicated cross-NIC experiment supplies this setting. Both
        # arms must start from an unset worker policy, even for the default 2.
        if policy.compare_cross_nic:
            require('NCCL_CROSS_NIC' not in env, 'transport_override')
            env['NCCL_CROSS_NIC'] = str(policy.cross_nic)
        if policy.pxn and policy.arm == 'control':
            # Disable the relay only for the negative control. In particular,
            # do not force activation for the default arm or change P2P policy.
            env['NCCL_PXN_DISABLE'] = '1'
        require(type(plan['crossNic']) is int and plan['crossNic'] in (0, 2)
                and env.get('NCCL_CROSS_NIC', '2') == str(plan['crossNic'])
                and 'NCCL_IB_HCA' not in env and env.get('NCCL_IB_DISABLE', '0') == '0'
                and env.get('NCCL_NET', 'IB') == 'IB', 'transport_override')
        if plan['hcaFilter'] is not None:
            env['NCCL_IB_HCA'] = plan['hcaFilter']
    env.update(debug)
    # Compare tuning inputs before per-arm HCA or policy edits. Never save an
    # environment dump. The XML path can differ; its digest is checked separately.
    settings = {k: v for k, v in os.environ.items() if k.startswith(('NCCL_', 'CUDA_'))
                and k not in ('NCCL_TOPO_FILE', 'NCCL_CONF_FILE')}
    setup = hashlib.sha256(json.dumps([settings, config_files], sort_keys=True).encode())
    if guarded_xml or (policy is not None and policy.fixed_port):
        # These are the inputs at launch, not proof of the DSOs eventually
        # loaded or of a library's later CPU pinning. Store no raw values.
        loader = {k: v for k, v in os.environ.items() if k.startswith(('LD_', 'OMP_', 'NVIDIA_'))}
        affinity = sorted(os.sched_getaffinity(0))
        require(affinity, 'unknown_cpu_mask')
        setup.update(json.dumps([loader, affinity], sort_keys=True).encode())
    return env, setup


def evidence_bytes(path):
    with path.open('rb') as f:
        raw = f.read(MAX_INPUT_BYTES + 1)
    require(len(raw) <= MAX_INPUT_BYTES, 'oversized_capture')
    return raw


def confirm_pairing(probe, plan, local_rank):
    # One rank checks both local pairs in the crossover. Each PXN rank
    # must be able to open the same selected port, even the nonpaired rank.
    require(probe.name == 'agco-access-probe' and probe.is_file() and os.access(probe, os.X_OK),
            'invalid_access_probe')
    if MODES[plan['mode']].pxn:
        selected = plan['pairing']
        active, = (pci for pci, nic in plan['nics'].items() if nic['rail'] == selected['railIndex'])
        probes = [(local_rank, (selected['gpuOrder'][local_rank], active))]
    else:
        probes = enumerate(ordered_pairs(plan))
    for ordinal, (gpu, nic) in probes:
        port = plan['nics'][nic]
        uuid = 'GPU-' + plan['gpus'][gpu][4:].lower()
        adapter = port['port'].removesuffix(':1')
        line = f"2 {ordinal} {gpu} {uuid} {nic} {adapter} 1 {port['guid']}\n"
        remaining = (timestamp(plan['expiresAt']) - datetime.now(timezone.utc)).total_seconds()
        require(remaining > 0, 'invalid_window')
        result = subprocess.run([probe.absolute()], input=line.encode('ascii'), timeout=min(20, remaining),
                                stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
        require(result.returncode == 0 and result.stdout == b'agco-access-v1 ok\n', 'pairing_access_failed')
    require(datetime.now(timezone.utc) < timestamp(plan['expiresAt']), 'invalid_window')


def run(args):
    policy = MODES[args.mode]
    require((args.mode == 'baseline') == (args.plan is None), 'wrong_input_for_mode')
    require(not args.expect_xml or (len(args.expect_xml) == 1 and args.mode == 'baseline'), 'wrong_xml_mode')
    require(not args.peer_pattern or (len(args.peer_pattern) == 1 and args.expect_xml), 'wrong_peer_mode')
    require(len(args.peer_sha256 or []) == int(bool(args.peer_pattern)), 'wrong_peer_build')
    require(policy.fixed_port == (args.access_probe is not None), 'wrong_probe_for_mode')
    require(len(args.launch_id or []) == int(policy.fixed_port), 'wrong_pairing_launch')
    plan = load(args.plan) if args.plan else None
    require((policy.pxn and plan.get('nvlinkCounters') is True) == (args.nvlink_reader is not None),
            'wrong_nvlink_reader_for_mode')
    sku = args.sku if args.mode == 'baseline' else plan['sku']
    if sku not in PROFILE['skus']:
        raise ValueError
    rank, world, local, size = (int(os.environ['OMPI_COMM_WORLD_' + key])
                                for key in ('RANK', 'SIZE', 'LOCAL_RANK', 'LOCAL_SIZE'))
    require(0 <= rank < world and 0 <= local < size <= 8 and world >= 2
            and (world == 2 * size or (plan is None and world == size)), 'unsupported_layout')
    require(not args.host_counters or (args.expect_xml and world == 2 * size), 'wrong_host_counter_mode')
    executable, arguments = 'all_reduce_perf', ARGS
    if args.peer_pattern:
        pattern, = args.peer_pattern
        peer_matrix.check_rank(pattern, world_size=world, local_size=size, global_rank=rank, local_rank=local)
        payload = peer_matrix.matrix(pattern, world)
        executable, arguments = PEER_TEST, peer_matrix.ARGS
    folder = args.output.resolve() / f'rank-{rank}'
    require('%' not in str(folder) and not os.path.lexists(folder), 'invalid_capture_path')
    # Check without writing from `check`. This cannot reserve space or
    # protect against a later remount; run still creates the rank exclusively.
    parent = next((p for p in folder.parents if p.exists()), None)
    require(parent is not None and parent.is_dir() and os.access(parent, os.W_OK | os.X_OK), 'capture_not_writable')
    require(args.binary.name == executable and args.binary.is_file()
            and os.access(args.binary, os.X_OK), 'invalid_binary')
    identity = target(args.identity_dir)
    env, setup = environment(folder, plan, guarded_xml=bool(args.expect_xml), peers=bool(args.peer_pattern))
    binary_hash = hashlib.sha256() if args.peer_pattern else None
    with args.binary.open('rb') as f:
        while chunk := f.read(1024 * 1024):
            setup.update(chunk)
            if binary_hash is not None:
                binary_hash.update(chunk)
    if binary_hash is not None:
        require(binary_hash.hexdigest() == args.peer_sha256[0], 'wrong_peer_build')
    if args.check_libs:
        check_libraries(args.binary, env)
    xml_path, digest = xml_info(args.expect_xml[0] if args.expect_xml else None)
    require(plan is None or digest == PROFILE['sha256'], 'wrong_topology')
    agent = args.agent.resolve(strict=True)
    sample_start = datetime.now(timezone.utc)
    before = capture(agent, sku)
    check_snapshot(before, sku, world == size)
    if (args.check_ports or args.host_counters) and world != size:
        check_ports(before, plan, host_counters=args.host_counters)
    if plan is not None:
        check_plan(plan, args.mode, identity, size, before, datetime.now(timezone.utc))
        if policy.fixed_port:
            from pairing_trial import check_launch_id
            check_launch_id(plan, args.launch_id[0])
            confirm_pairing(args.access_probe, plan, local)
            setup.update(hashlib.sha256(evidence_bytes(args.access_probe)).digest())
        if policy.pairing:
            ordinal, _ = pairing_gpu(plan)
            env['NCCL_TESTS_DEVICE'] = str(ordinal)
    if args.nvlink_reader:
        from nvlink_activity import finish, snapshot
        counters = snapshot(args.nvlink_reader, plan, local)
        setup.update(hashlib.sha256(evidence_bytes(args.nvlink_reader)).digest())
    if args.action == 'check':
        return 0
    os.umask(0o077)
    folder.mkdir(mode=0o700, parents=True, exist_ok=False)
    if args.peer_pattern:
        path = folder / peer_matrix.FILE
        with path.open('xb') as matrix:
            matrix.write(payload)
        path.chmod(0o400)
        env[peer_matrix.VARIABLE] = str(path)
    if local == 0:
        (folder / 'before.json').write_text(json.dumps(before))
    with (folder / 'stdout.txt').open('xb') as out, (folder / 'stderr.txt').open('xb') as err:
        start = datetime.now(timezone.utc)
        if plan is not None:
            require(start < timestamp(plan['expiresAt']), 'invalid_window')
        # nccl-tests uses the basename of argv[0] in both report markers.
        # Keep an absolute executable path without changing a symlink's name.
        with subprocess.Popen([args.binary.absolute(), *arguments], env=env, stdout=out, stderr=err) as result:
            result.wait()
    end = datetime.now(timezone.utc)
    captured = True
    if args.nvlink_reader:
        samples, captured = finish(args.nvlink_reader, counters, plan, rank, local, start, end)
        (folder / 'nvlink.json').write_text(json.dumps(samples))
    if local == 0:
        (folder / 'after.json').write_text(json.dumps(capture(agent, sku)))
    sample_end = datetime.now(timezone.utc)
    # Bind each file to the completed attempt. PIDs can repeat after a Pod
    # restart; file digests detect accidental substitutions, not forgery.
    files = {name: hashlib.sha256(evidence_bytes(folder / name)).hexdigest()
             for name in ('stdout.txt', 'nccl.log', 'before.json', 'after.json', 'nvlink.json')
             if (folder / name).is_file()}
    record = dict(files=files, setupSha256=setup.hexdigest(), xmlPath=xml_path, xmlSha256=digest,
                  target=identity, plan=plan, mode=args.mode, sku=sku, rank=rank, world=world,
                  localRank=local, localSize=size, startedAt=start.isoformat(), endedAt=end.isoformat(),
                  exitCode=result.returncode)
    if args.launch_id:
        record['launchId'] = args.launch_id[0]
    if args.expect_xml:
        record['xmlInput'] = args.expect_xml[0]
    if args.host_counters:
        record['counterSource'] = 'host'
    if args.host_counters or args.peer_pattern:
        record.update(childPid=result.pid, sampleStart=sample_start.isoformat(), sampleEnd=sample_end.isoformat())
    if args.peer_pattern:
        require(evidence_bytes(path) == payload, 'changed_peer_matrix')
        record.update(peerPattern=pattern, peerBinarySha256=binary_hash.hexdigest())
        files[peer_matrix.FILE] = hashlib.sha256(payload).hexdigest()
    (folder / 'record.json').write_text(json.dumps(record))
    return int(result.returncode != 0 or not captured)
