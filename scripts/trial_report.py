"""Join private benchmark evidence without returning host or device identifiers."""

from datetime import datetime, timedelta, timezone
import hashlib
import io
from pathlib import Path, PurePosixPath
import re
from typing import NamedTuple

import host_counters
import peer_matrix
from nccl_channels import NCCL_VERSION, connector_key, parse_graph, parse_rank
from nccl_local import local_setup
from nccl_results import parse_results
from trial_input import read_input
from trial_profile import (MODES, PROFILE, Withheld, check_granted_devices, check_plan,
                           counter_delta, monitored_nic, pairing_gpu, require, timestamp, valid_id, valid_rate)
from trial_worker import NATIVE_XML, check_snapshot, evidence_bytes, load


class RankCapture(NamedTuple):
    worker: int
    folder: Path
    record: dict


class WorkerInventory(NamedTuple):
    gpus: dict
    ports: dict
    identities: dict  # Private comparison keys, not report fields.
    rates: dict


class Endpoint(NamedTuple):
    slot: int
    rail: int | None
    gdr: bool
    setup: dict | None = None


class Analysis(NamedTuple):
    report: dict
    workload: str
    communicator: int
    inputs: dict
    link_rates: dict  # Per machine and port, never emitted in the report.
    connectors: dict | None
    groups: dict
    nvlink_samples: dict  # Private absolute samples for cross-run checks only.

    @property
    def edges(self):
        """Only complete direct paths may enter the existing comparisons."""
        return None if self.report['channels']['proxy'] else self.connectors


def roster(roots):
    require(1 <= len(roots) <= 2, 'unsupported_layout')
    ranks = {}
    for index, root in enumerate(roots):
        local = set()
        for folder in root.glob('rank-*'):
            record = load(folder / 'record.json')
            rank = record['rank']
            require(type(rank) is int and folder.name == f'rank-{rank}' and rank not in ranks
                    and type(record['localRank']) is int and len(ranks) < 16, 'invalid_rank')
            local.add(record['localRank'])
            ranks[rank] = RankCapture(index, folder, record)
        records = [r.record for r in ranks.values() if r.worker == index]
        count = len(records)
        require(1 <= count <= 8 and local == set(range(count))
                and all(r['localSize'] == count for r in records), 'incomplete_ranks')
    require(len(ranks) >= 2 and set(ranks) == set(range(len(ranks))) and all(
        type(rec['world']) is int and rec['world'] == len(ranks)
        and type(rec['localSize']) is int and rec['localSize'] * len(roots) == len(ranks)
        for _, _, rec in ranks.values()), 'incomplete_ranks')
    # Even the last starter must have participated before the first rank exited.
    starts, ends = [], []
    for _, _, rec in ranks.values():
        start, end = timestamp(rec['startedAt']), timestamp(rec['endedAt'])
        require(start < end, 'invalid_interval')
        if rec['plan'] is not None:
            expiry = timestamp(rec['plan']['expiresAt'])
            require(start < expiry <= start + timedelta(minutes=3), 'invalid_window')
        starts.append(start)
        ends.append(end)
    require(max(starts) < min(ends), 'disjoint_ranks')
    return ranks


def evidence(path, record):
    raw = evidence_bytes(path)
    require(hashlib.sha256(raw).hexdigest() == record['files'][path.name], 'changed_capture')
    return raw


def mapped_nics(record, placement):
    allocation = placement if placement is not None else record['plan']
    return allocation['nics'] if allocation is not None else {}


def required_ports(plan):
    return {n['port']: n['rail'] for n in plan['nics'].values() if n['rail'] is not None}


def check_xml_input(record, graph):
    # For guarded trials the input observed before launch and NCCL's own
    # selection must agree. A file digest alone cannot tell B from C.
    source, path, digest = record['xmlInput'], record['xmlPath'], record['xmlSha256']
    valid = False
    if source == 'absent':
        valid = path is None and digest is None and not graph['xmlSettings']
    elif source == 'explicit':
        valid = (digest == PROFILE['sha256'] and PurePosixPath(path).is_absolute()
                 and not path.endswith(('/', '/.', '/..')) and path != NATIVE_XML
                 and graph['xmlSettings'] == [f'NCCL_TOPO_FILE set by environment to {path}'])
    elif source == 'native':
        valid = digest == PROFILE['sha256'] and path == NATIVE_XML and not graph['xmlSettings']
    require(record['mode'] == 'baseline' and valid, 'xml_input_mismatch')
    require(not graph['imported'], 'uncontrolled_graph')


def read_rank(folder, record, reasons, placement):
    policy = MODES[record['mode']]
    plan = record['plan']
    try:
        raw = evidence(folder / 'nccl.log', record).decode('utf-8')
        network_peers = record.get('peerPattern') in ('matched', 'rotated')
        unfiltered = placement is not None or policy.pruning_control or network_peers
        log = parse_rank(raw, require_plain_ib=unfiltered, routes=True, peer_trial='peerPattern' in record,
                         fixed_hca=plan['hcaFilter'] if policy.fixed_port else None)
    except (OSError, ValueError):
        raise Withheld('invalid_rank_log') from None
    require(log['rank'] == record['rank'] and log['world'] == record['world'], 'wrong_rank_log')
    adapters = []
    if policy.inspect_groups or placement is not None:
        selected = sorted((n['rail'], n['port'].split(':')[0]) for n in mapped_nics(record, placement).values()
                          if n['rail'] is not None)
        adapters = [name for _, name in selected]
    graph = parse_graph(raw, adapters, policy.tagged)
    log['groups'] = graph['groups']
    if graph['conflict']:
        reasons.add('conflicting_rail_groups')
    expected = [] if record['xmlSha256'] is None else [record['xmlPath']]
    require(graph['files'] == expected, 'topology_load_mismatch')
    if 'xmlInput' in record:
        check_xml_input(record, graph)
        if 'peerPattern' in record:
            require(not graph['pxn'] and not graph['policies'] and not graph['fallback']
                    and log['filter'] is None, 'uncontrolled_peer_policy')
        policies = graph['policies']
        require(not policies or (len(policies) == 1 and re.fullmatch(r'set by environment to [012]\.', policies[0])),
                'wrong_effective_cross_nic')
        log['xmlCrossNic'] = tuple(policies)
    if placement is not None:
        require(log['gpu'] == placement['gpuOrder'][record['localRank']], 'rank_gpu_mismatch')
        require(log['ibPorts'] == {nic['port'] for nic in placement['nics'].values()}, 'hca_set_mismatch')
        require(log['filter'] is None, 'unexpected_filter')
        runtime = placement['nccl']
        cross = runtime['crossNic']
        unset = runtime.get('crossNicUnset') is True
        expected_policy = [] if unset else [f'set by environment to {cross}.']
        require((not unset or cross == 2) and graph['policies'] == expected_policy, 'wrong_effective_cross_nic')
        require(not graph['imported'] and not graph['fallback'] and graph['winners'] <= {0, cross},
                'uncontrolled_graph')
        if not network_peers:
            require(graph['groups'] is not None and not graph['conflict'], 'unknown_rail_groups')
    if policy.fixed_port:
        require(not graph['policies'] and not graph['imported'] and not graph['fallback']
                and graph['winners'] <= {0, 2}, 'uncontrolled_graph')
    if policy.pxn:
        require(log['gpu'] == plan['pairing']['gpuOrder'][record['localRank']], 'rank_gpu_mismatch')
        expected = ['NCCL_PXN_DISABLE set by environment to 1.'] if policy.arm == 'control' else []
        require(graph['pxn'] == expected, 'wrong_effective_pxn')
    if policy.pairing:
        require((log['cuda'], log['gpu']) == pairing_gpu(plan), 'rank_gpu_mismatch')
    if plan is not None:
        require(log['filter'] == plan['hcaFilter'], 'wrong_effective_filter')
        if policy.filtered and not policy.fixed_port:
            expected = required_ports(plan)
            devices = log['netDevices'].values()
            if log['ibPorts'] != expected.keys() or any(link != 'IB' for _, _, _, link in devices):
                reasons.add('hca_set_mismatch')
            elif any(tag != (expected[f'{name}:{number}'] if policy.tagged else None)
                     for name, number, tag, _ in devices):
                reasons.add('rail_tag_mismatch')
        # A compiled default may be silent; an explicit or contradictory
        # setting may not. The ENV line is the policy, not the winning graph.
        if policy.compare_cross_nic or graph['policies'] or plan['crossNic'] != 2:
            wanted = f"set by environment to {plan['crossNic']}."
            require(graph['policies'] == [wanted], 'wrong_effective_cross_nic')
    if policy.compare_cross_nic:
        if graph['imported'] or not graph['winners'] <= {0, policy.cross_nic}:
            reasons.add('uncontrolled_graph')
        if graph['fallback']:
            reasons.add('graph_fallback')
    return log


def inventory(folder, record, seen, used_gpus, placement, window):
    before, after = (read_input(io.BytesIO(evidence(folder / name, record)))
                     for name in ('before.json', 'after.json'))
    plan = record['plan']
    fixed_port = MODES[record['mode']].fixed_port
    local_only = record['world'] == record['localSize']
    for snapshot in (before, after):
        check_snapshot(snapshot, record['sku'], local_only)
        if plan is not None:
            require(plan['sku'] == record['sku'] and record['xmlSha256'] == PROFILE['sha256'],
                    'wrong_topology')
            check_plan(plan, record['mode'], record['target'], record['localSize'], snapshot,
                       timestamp(record['startedAt']))
        if placement is not None:
            required = placement['gpus'].keys() | placement['nics'].keys()
            require(required <= snapshot['devices'].keys(), 'missing_granted_device')
            check_granted_devices(placement, record['localSize'], snapshot)
            for pci, nic in placement['nics'].items():
                observed, = snapshot['devices'][pci]['ports']
                require(observed.get('rate') == nic['rate'] and
                        observed.get('rail', nic['railName']) == nic['railName'], 'link_changed')
    if fixed_port or (plan is None and not local_only):
        # Baselines (including placement) and fixed-port trials check all
        # visible NICs. A disappearing port cannot be assumed idle.
        visible = [{pci for pci, dev in view['devices'].items() if dev['kind'] == 'ib'}
                   for view in (before, after)]
        require(visible[0] == visible[1], 'changed_visible_ports')
    measured = None
    if window:
        host = window.hosts[record['target']['instance']]
        measured = host_counters.measurements(host, before, after, used_gpus)
    ports, gpus, identities, rates = {}, {}, {}, {}
    nics = mapped_nics(record, placement)
    for pci, device in after['devices'].items():
        prior = before['devices'][pci]
        slot = int(device['localityGroup'].split('-')[1])
        if device['kind'] == 'gpu':
            if pci in used_gpus and (plan is None or pci in plan['gpus']):
                uuid = device['uuid'].lower()
                require(uuid and prior['uuid'].lower() == uuid and uuid not in seen, 'gpu_changed')
                seen.add(uuid)
                identities[pci] = uuid
                gpus[pci] = slot
            continue
        if local_only or not monitored_nic(pci, plan):
            continue
        previous, = prior['ports']
        port, = device['ports']
        name = f"{port['adapter']}:{port['number']}"
        guid = port.get('guid')
        require(name not in ports and guid and guid not in seen, 'ambiguous_port')
        seen.add(guid)
        identities[pci] = (guid, name)
        # Old or partial snapshots can still explain a path in inspect.
        # Only pair requires a valid, stable rate on every compared link.
        rate = port.get('rate')
        rates[record['target']['instance'], pci] = rate if previous.get('rate') == rate else None
        # A fixed one-port filter cannot select an ungranted adapter. A
        # consistently down outsider still needs valid, idle counters.
        down = MODES[record['mode']].pxn and pci not in nics and port['state'] == '1: DOWN'
        require((port['state'] == '4: ACTIVE' or down) and port['layer'] == 'InfiniBand', 'port_changed')
        delta = measured[pci] if measured is not None else counter_delta(prior, port, ungranted_down=down)
        # Historical placement evidence can label granted ports, but must
        # not hide activity on any other visible port in a baseline capture.
        nic = nics.get(pci)
        ports[name] = dict(slot=slot, railIndex=nic['rail'] if nic else None,
                           send=0, receive=0, txBytes=None, rxBytes=None)
        if fixed_port and nic and nic['rail'] != plan['pairing']['railIndex']:
            ports[name]['heldOut'] = True
        if delta is not None:
            ports[name].update(delta)
    return WorkerInventory(gpus, ports, identities, rates)


def relay_setups(proxies, edges, ranks, logs, inventories):
    """Describe setup and port activity without copying port bytes per edge."""
    def gpu(rank):
        return inventories[ranks[rank].worker].gpus[logs[rank]['gpu']]

    def active(rank, slot, counter):
        ports = inventories[ranks[rank].worker].ports
        value, = (p[counter] for p in ports.values() if p['slot'] == slot)
        return None if value is None else value > 0

    rows = []
    for key, (proxy, port) in sorted(proxies.items()):
        channel, connection, src, dst = key
        send, receive = edges[key]['send'], edges[key]['receive']
        port['relaySend'] = port.get('relaySend', 0) + 1
        rows.append(dict(channel=channel, connection=connection, sender=src, proxy=proxy, receiver=dst,
                         sourceGpuSlot=gpu(src), proxyGpuSlot=gpu(proxy), sendPortSlot=send.slot,
                         receiverGpuSlot=gpu(dst), receivePortSlot=receive.slot,
                         sendRailIndex=send.rail, receiveRailIndex=receive.rail,
                         sendGdr=send.gdr, receiveGdr=receive.gdr,
                         txActive=active(proxy, send.slot, 'txBytes'), rxActive=active(dst, receive.slot, 'rxBytes')))
    return rows


def transport(ranks, logs, inventories, mode, reasons, *, peer_join):
    counts = {key: 0 for key in ('ib', 'socket', 'roce', 'other', 'gdr', 'proxy', 'crossRail', 'nonlocal')}
    edges, proxies = {}, {}
    paths = [[] for _ in inventories]
    for rank in sorted(logs):
        log = logs[rank]
        worker = ranks[rank].worker
        devices = inventories[worker]
        selected = {'send': set(), 'receive': set()}
        for ch in log['channels']:
            direction = ch['direction']
            key = connector_key(ch)
            peer = ch['receiver'] if direction == 'send' else ch['sender']
            require(logs[peer]['nvml'] == ch['peerNvml'], 'peer_gpu_mismatch')
            if ranks[ch['sender']].worker == ranks[ch['receiver']].worker:
                reasons.add('intra_worker_net')
            edge = edges.setdefault(key, {})
            edge[direction] = None  # Observed, even if the port or rail cannot be resolved.
            counts[ch['transport']] += 1
            if ch['transport'] != 'ib':
                reasons.add('non_ib_channel')
                continue
            counts['gdr'] += int(ch['gdr'])
            if not ch['gdr']:
                reasons.add('non_gdr_channel')
            proxy = ch['proxy']
            port = devices.ports.get(ch['port'])
            if proxy is not None:
                counts['proxy'] += 1
                reasons.add('proxy_path')
                index = ch['netIndex']
                if (ranks[proxy].worker != worker or ranks[peer].worker == worker
                        or logs[proxy]['nvml'] == log['nvml']):
                    reasons.add('proxy_rank_mismatch')
                    continue
                if log['netDevices'][index] != logs[proxy]['netDevices'].get(index):
                    reasons.add('proxy_port_mismatch')
                    continue
            if port is None:
                reasons.add('unassigned_port')
                continue
            if proxy is not None:
                if port['slot'] != devices.gpus[logs[proxy]['gpu']]:
                    reasons.add('proxy_not_paired')
                    continue
                proxies[key] = (proxy, port)
            else:
                port[direction] += 1
                selected[direction].add(port['slot'])
            if proxy is None and port['slot'] != devices.gpus[log['gpu']]:
                counts['nonlocal'] += 1
                reasons.add('nonlocal_port')
            rail = port['railIndex']
            if mode != 'baseline' and ch['rail'] != (rail if MODES[mode].tagged else None):
                reasons.add('rail_tag_mismatch')
            edge[direction] = Endpoint(port['slot'], rail, ch['gdr'], ch['setup'] if MODES[mode].pxn else None)
        paths[worker].append(dict(rank=rank, gpuSlot=devices.gpus[log['gpu']],
                                  sendSlots=sorted(selected['send']), receiveSlots=sorted(selected['receive'])))
    complete = bool(edges) and len(inventories) == 2
    unknown_rails = False
    for endpoints in edges.values():
        if set(endpoints) != {'send', 'receive'}:
            reasons.add('unpaired_channel')
            complete = False
        elif None in endpoints.values():
            complete = False
        elif any(end.rail is None for end in endpoints.values()):
            unknown_rails = True
        elif endpoints['send'].rail != endpoints['receive'].rail:
            counts['crossRail'] += 1
    if counts['crossRail']:
        reasons.add('different_rail_endpoints')
    # The sender log alone increments the raw proxy count. Only a complete
    # join may account for a relay on a physical port.
    relays = []
    if counts['proxy']:
        relays = relay_setups(proxies, edges, ranks, logs, inventories) if complete else None

    def sends(port):
        return port['send'] + port.get('relaySend', 0)

    workers = []
    for index, devices in enumerate(inventories):
        rows = sorted(devices.ports.values(), key=lambda p: (p['railIndex'] is None, p['railIndex'], p['slot']))
        if len(inventories) == 2:
            if not any(map(sends, rows)) or not any(p['receive'] for p in rows):
                reasons.add('missing_ib_channels')
            for port in rows:
                used = sends(port) or port['receive']
                # A peer grant permits a port; it does not prescribe its use.
                if not peer_join and not used and port['railIndex'] is not None and not port.get('heldOut'):
                    reasons.add('unused_required_rail')
                if port['txBytes'] is None or port['rxBytes'] is None:
                    reasons.add('invalid_counter_interval')
                elif (sends(port) and not port['txBytes']) or (port['receive'] and not port['rxBytes']):
                    reasons.add('idle_channel_port')
                elif not used and (port['txBytes'] or port['rxBytes']):
                    reasons.add('unexplained_port_activity')
                elif peer_join and port['railIndex'] is not None:
                    port['idle'] = not used
        workers.append({'ports': rows, 'paths': paths[index]})
    if not complete or unknown_rails or counts['proxy']:
        counts['crossRail'] = None
    return counts, workers, edges if complete else None, relays


def rail_traffic(ranks, edges, workers):
    """Join both ends of each directed rail once, not once per connector."""
    if not edges:
        return None
    ports = [{p['slot']: p for p in worker['ports']} for worker in workers]
    grouped = {}
    for (_, _, src, dst), endpoints in edges.items():
        sender, receiver = ranks[src].worker, ranks[dst].worker
        send_port = ports[sender][endpoints['send'].slot]
        receive_port = ports[receiver][endpoints['receive'].slot]
        rail = send_port['railIndex']
        if (rail is None or rail != receive_port['railIndex']
                or not send_port['txBytes'] or not receive_port['rxBytes']):
            return None
        row = grouped.setdefault((sender, receiver, rail), dict(
            fromWorker=sender, toWorker=receiver, railIndex=rail, sendRanks=set(), receiveRanks=set(),
            txBytes=send_port['txBytes'], rxBytes=receive_port['rxBytes']))
        row['sendRanks'].add(src)
        row['receiveRanks'].add(dst)
    required = {p['railIndex'] for worker in workers for p in worker['ports']
                if p['railIndex'] is not None and not p.get('heldOut')}
    if set(grouped) != {(src, 1 - src, rail) for rail in required for src in (0, 1)}:
        return None
    return [dict(row, sendRanks=sorted(row['sendRanks']), receiveRanks=sorted(row['receiveRanks']))
            for _, row in sorted(grouped.items())]


def capture_interval(ranks):
    """Include counter sampling, not just the overlapping child lifetimes."""
    sampled = 'peerPattern' in ranks[0].record or 'counterSource' in ranks[0].record
    start = min(timestamp(r.record['sampleStart' if sampled else 'startedAt']) for r in ranks.values())
    end = max(timestamp(r.record['sampleEnd' if sampled else 'endedAt']) for r in ranks.values())
    require(end <= datetime.now(timezone.utc), 'invalid_run_order')
    return start, end


def check_pruning_control(ranks, logs, reasons, *, require_reduction):
    # A grant is not a discovery record. A pruning comparison needs an
    # extra eligible port, not necessarily a change to a selected path.
    discovery = {}
    narrowed = False
    for rank, capture in ranks.items():
        plan = capture.record['plan']
        local = required_ports(plan).keys()
        found = logs[rank]['ibPorts']
        if (not local <= found <= {n['port'] for n in plan['nics'].values()}
                or discovery.setdefault(capture.worker, found) != found):
            reasons.add('hca_set_mismatch')
            return
        narrowed |= local < found
    if require_reduction and not narrowed:
        reasons.add('no_observed_hca_reduction')


def analyze_ranks(ranks, *, placement_grants=None, peer_grants=None, require_reduction=False, window=None):
    worker_count = len({r.worker for r in ranks.values()})
    base = ranks[0].record
    mode = base['mode']
    require(mode in MODES and (base['plan'] is None) == (mode == 'baseline'), 'invalid_mode')
    require(mode == 'baseline' or worker_count == 2, 'unsupported_layout')
    pattern = base.get('peerPattern')
    if peer_grants is not None:
        require(pattern in ('matched', 'rotated') and placement_grants is None, 'invalid_peer_mode')
    grants = peer_grants if peer_grants is not None else placement_grants
    has_counter_source = any('counterSource' in r.record for r in ranks.values())
    if has_counter_source or window:
        require(mode == 'baseline' and worker_count == 2 and 'xmlInput' in base and placement_grants is None
                and all(r.record.get('counterSource') == 'host' for r in ranks.values()), 'wrong_host_counter_mode')
    if any('peerPattern' in r.record or peer_matrix.FILE in r.record['files'] for r in ranks.values()):
        require(pattern in peer_matrix.PATTERNS and mode == 'baseline' and 'xmlInput' in base
                and placement_grants is None, 'invalid_peer_mode')
        payload = peer_matrix.matrix(pattern, len(ranks))
        require(re.fullmatch('[a-f0-9]{64}', base['peerBinarySha256']), 'unmatched_peer_build')
        for rank, (worker, folder, rec) in ranks.items():
            peer_matrix.check_rank(pattern, world_size=len(ranks), local_size=rec['localSize'],
                                   global_rank=rank, local_rank=rec['localRank'])
            require(worker == ranks[rank - rec['localRank']].worker, 'noncontiguous_workers')
            require(rec.get('peerBinarySha256') == base['peerBinarySha256'], 'unmatched_peer_build')
            require(rec.get('peerPattern') == pattern and evidence(folder / peer_matrix.FILE, rec) == payload,
                    'changed_peer_matrix')
    try:
        result = parse_results(evidence(ranks[0].folder / 'stdout.txt', base).decode('utf-8'), peer=bool(pattern))
    except (OSError, ValueError):
        raise Withheld('invalid_results') from None
    require(result['nccl'] == NCCL_VERSION and result['gpus'].keys() == ranks.keys(), 'unsupported_results')
    if pattern or has_counter_source:
        for _, _, rec in ranks.values():
            require(timestamp(rec['sampleStart']) <= timestamp(rec['startedAt'])
                    and timestamp(rec['endedAt']) <= timestamp(rec['sampleEnd']), 'invalid_counter_window')
        processes = result['processes']
        require(len({(p.host.lower(), p.pid) for p in processes.values()}) == len(ranks) and
                all(type(r.record['childPid']) is int and r.record['childPid'] == processes[i].pid
                    for i, r in ranks.items()), 'wrong_rank_process')
    reasons = set()
    if has_counter_source and not window:
        reasons.add('host_samples_required')
    logs, inventories, seen = {}, [], set()
    activity, nvlink_samples = [], {}
    targets, inputs, groups, link_rates = [], {}, {}, {}
    for i in range(worker_count):
        local = [(folder, rec) for w, folder, rec in ranks.values() if w == i]
        leader, first = next((folder, rec) for folder, rec in local if rec['localRank'] == 0)
        target = first['target']
        require(all(valid_id(target[k]) for k in ('workload', 'podUID', 'instance'))
                and target['workload'] == base['target']['workload']
                and all(t['instance'] != target['instance'] and t['podUID'] != target['podUID']
                        for t in targets), 'mixed_workers')
        targets.append(target)
        if base['plan'] is not None:
            require(all(first['plan'][k] == base['plan'][k] for k in ('cohort', 'placement', 'crossNic')),
                    'mixed_cohort')
        used_gpus = {result['gpus'][rec['rank']] for _, rec in local}
        placement = grants[target['instance']] if grants is not None else None
        devices = inventory(leader, first, seen, used_gpus, placement, window)
        link_rates.update(devices.rates)
        inventories.append(devices)
        used, pids = set(), set()
        process_host = result['processes'][first['rank']].host
        for folder, record in local:
            require(record['target'] == target and record['plan'] == first['plan'] and
                    all(record[key] == base[key] for key in ('mode', 'sku', 'xmlSha256')), 'mixed_attempt')
            require(record.get('xmlInput') == base.get('xmlInput'), 'xml_input_mismatch')
            end = timestamp(record['endedAt'])
            if record['plan'] is not None and end >= timestamp(record['plan']['expiresAt']):
                reasons.add('expired_during_run')
            if type(record['exitCode']) is not int or record['exitCode'] != 0:
                reasons.add('failed_process')
            rank = record['rank']
            log = logs[rank] = read_rank(folder, record, reasons, placement)
            if mode == 'baseline' and worker_count == 2 and not log['ibPorts'] <= devices.ports.keys():
                reasons.add('hca_set_mismatch')
            process = result['processes'][rank]
            # The pairing test alone selects a verified CUDA ordinal other
            # than the local MPI rank. read_rank checked it against the plan.
            require(process.host == process_host and process.pid not in pids
                    and log['process'] == f'{process_host}:{process.pid}'
                    and log['cuda'] == process.cuda and (MODES[mode].pairing or process.cuda == record['localRank']),
                    'wrong_rank_process')
            pids.add(process.pid)
            gpu = log['gpu']
            require(gpu in devices.gpus and gpu not in used and result['gpus'][rank] == gpu, 'gpu_mismatch')
            used.add(gpu)
            plan = record['plan']
            if MODES[mode].pxn:
                requested = plan['nvlinkCounters']
                require(requested == ('nvlink.json' in record['files'])
                        and requested == (folder / 'nvlink.json').is_file(), 'nvlink_capture_mismatch')
                if requested:
                    from nvlink_activity import interval
                    samples = read_input(io.BytesIO(evidence(folder / 'nvlink.json', record)))
                    delta = interval(samples, plan, rank, record['localRank'], timestamp(record['startedAt']), end)
                    nvlink_samples[rank] = samples
                    activity.append(dict(rank=rank, gpuSlot=devices.gpus[gpu], **delta))
            require(re.fullmatch('[a-f0-9]{64}', record['setupSha256']), 'invalid_setup')
            selection = (log['filter'], log['ibPorts'])
            if pattern:
                selection += (target['podUID'], record['peerBinarySha256'], log['nvml'], log['netDevices'])
            if 'xmlInput' in record:
                # Changing the requested policy is a different experiment.
                # The graph's winning path, in contrast, is an outcome.
                selection += (log['xmlCrossNic'],)
            if plan:
                # Retain every input except the one deliberately varied in this pair.
                fixed = plan['hcaFilter'] if MODES[mode].compare_cross_nic or MODES[mode].pxn else plan['crossNic']
                selection = (fixed, plan['nics'], plan['placement'])
                if MODES[mode].pxn:
                    # Same local sender setups (including IPC method and read
                    # direction); do not treat a simultaneous SHM change as PXN.
                    selection += (sorted(log['localMessages']),)
            inputs[rank] = (target['instance'], record['localRank'], record['sku'], gpu, devices.identities,
                            record['setupSha256'], selection)
        observed = {logs[rec['rank']]['groups'] for _, rec in local}
        if len(observed - {None}) > 1:
            reasons.add('conflicting_rail_groups')
        groups[target['instance']] = observed.pop() if len(observed) == 1 else None
    require(len({log['comm'] for log in logs.values()}) == 1, 'mixed_communicators')
    if 'xmlInput' in base:
        require(len({log['xmlCrossNic'] for log in logs.values()}) == 1, 'wrong_effective_cross_nic')
    if MODES[mode].pruning_control:
        check_pruning_control(ranks, logs, reasons, require_reduction=require_reduction)
    if MODES[mode].fixed_port:
        from pairing_trial import pairing_launch_id
        plans = {r.worker: r.record['plan'] for r in ranks.values()}
        launch_id = pairing_launch_id(plans)
        require(len({p['pairing']['railIndex'] for p in plans.values()}) == 1
                and all(r.record.get('launchId') == launch_id for r in ranks.values()), 'unmatched_pairing_plan')
    if not result['correct']:
        reasons.add('incorrect_result')
    counts, workers, edges, relays = transport(ranks, logs, inventories, mode, reasons,
                                               peer_join=peer_grants is not None)
    local_channels = {} if pattern == 'local' else None
    for index, (target, worker) in enumerate(zip(targets, workers, strict=True)):
        local = {rank: logs[rank] for rank, rec in ranks.items() if rec.worker == index}
        worker['localTransport'] = local_setup({r: log['localMessages'] for r, log in local.items()},
                                               {r: log['nvml'] for r, log in local.items()},
                                               peers_only=pattern == 'local', channel_sets=local_channels)
        group = groups[target['instance']]
        worker['railGroupCount'] = len(set(group)) if group else None
        if group is None and MODES[mode].compare_cross_nic:
            reasons.add('unknown_rail_groups')
    digest = base['xmlSha256']
    if pattern:
        peers = peer_matrix.peer_ranks(pattern, len(ranks))
        geometry = peer_matrix.geometry(logs)
        peer_matrix.check_setup(pattern, peers, workers, edges, relays, reasons, geometry, local_channels)
        # A slower route is a possible outcome, not missing evidence. Keep
        # incidental activity visible but never count it toward the floor.
        findings = reasons & {'non_gdr_channel', 'nonlocal_port', 'unexplained_port_activity'}
        if peer_grants is not None:
            # Different operator rail endpoints are an observed outcome of
            # changing peers, not grounds for dropping the slower arm.
            findings |= reasons & {'different_rail_endpoints'}
        if window or peer_grants is not None:
            # Never ignore unrelated bytes in the operator's sample window
            # or on any observed port of an independently verified cohort.
            findings.discard('unexplained_port_activity')
        reasons -= findings
    report = dict(
        kind='nccl_trial_capture', mode=mode, ranks=len(ranks), nccl=result['nccl'],
        scope='one_worker' if worker_count == 1 else 'two_workers',
        topology='absent' if digest is None else 'reference' if digest == PROFILE['sha256'] else 'other',
        status='diagnostic_only' if reasons else 'observed', reasons=sorted(reasons),
        correct=result['correct'], rows=result['rows'], channels=counts, workers=workers, relaySetups=relays,
        railTraffic=rail_traffic(ranks, edges, workers) if not reasons and not counts['proxy'] else None,
    )
    if MODES[mode].pxn:
        require(len(activity) in (0, len(ranks)), 'nvlink_capture_mismatch')
        report['nvlinkActivity'] = sorted(activity, key=lambda sample: sample['rank']) if activity else None
    if 'xmlInput' in base:
        report['xmlInput'] = base['xmlInput']
    if window:
        report.update(counterSource='host', counterWindowSeconds=(window.end - window.start).total_seconds())
    if pattern:
        report.update(kind='peer_matrix_capture', peerPattern=pattern, peerRanks=peers,
                      peerChannels=dict(total=geometry.total, perPeer=geometry.per_peer) if geometry else None,
                      pathFindings=sorted(findings))
    return Analysis(report, base['target']['workload'], int(logs[0]['comm'], 16), inputs, link_rates,
                    edges, groups, nvlink_samples)


def inspect(roots, *, host_dirs=None):
    ranks = roster(roots)
    require(not host_dirs or len(host_dirs) == 1, 'invalid_host_sample')
    window = host_counters.window(host_dirs[0], ranks, capture_interval(ranks)) if host_dirs else None
    return analyze_ranks(ranks, window=window).report


def connector_delta(a, b):
    # A numeric rail tag alone is not a different port. Match the two actual
    # connector endpoints by channel, connection, sender rank and receiver rank.
    if a is None or b is None:
        return None
    common = a.keys() & b.keys()
    ports = gdr = 0
    for key in common:
        ports += any(a[key][d].slot != b[key][d].slot for d in ('send', 'receive'))
        gdr += any(a[key][d].gdr != b[key][d].gdr for d in ('send', 'receive'))
    return dict(added=len(b) - len(common), removed=len(a) - len(common), common=len(common),
                portChanges=ports, gdrChanges=gdr)


def paired_traffic(control, candidate):
    # The operator may supply worker directories in different orders. Anchor
    # the comparison to the owner of MPI rank zero in both two-worker runs.
    if not control['railTraffic'] or not candidate['railTraffic']:
        return None

    def ordered(run):
        if run['workers'][0]['paths'][0]['rank'] == 0:
            return run['railTraffic']
        flipped = [dict(row, fromWorker=row['toWorker'], toWorker=row['fromWorker']) for row in run['railTraffic']]
        return sorted(flipped, key=lambda row: (row['fromWorker'], row['railIndex']))

    return {'control': ordered(control), 'candidate': ordered(candidate)}


def pair(control, candidate, *, delivery=False, peers=False, host_dirs=None, peer_cohorts=None):
    rosters = roster(control), roster(candidate)
    windows = (None, None)
    if host_dirs:
        require(len(host_dirs) == 2, 'invalid_host_sample')
        windows = tuple(host_counters.window(path, ranks, capture_interval(ranks))
                        for path, ranks in zip(host_dirs, rosters, strict=True))
        host_counters.check_continuity(windows)
    intervals = [(w.start, w.end) for w in windows] if host_dirs else list(map(capture_interval, rosters))
    grants = None
    if peer_cohorts:
        from peer_rails import assignments, report
        require(peers and len(peer_cohorts) == 2, 'invalid_peer_mode')
        grants, leaves = assignments(peer_cohorts, rosters, intervals)
    before = analyze_ranks(rosters[0], require_reduction=True, window=windows[0], peer_grants=grants)
    after = analyze_ranks(rosters[1], window=windows[1], peer_grants=grants)
    result = compare_arms(before, after, intervals, delivery=delivery, peers=peers)
    if peer_cohorts and result['status'] == 'observed':
        result['peerRails'] = report(before, after, leaves)
    if host_dirs:
        result.update(counterSource='host', counterWindowSeconds=dict(
            control=before.report['counterWindowSeconds'], candidate=after.report['counterWindowSeconds']))
    return result


def compare_arms(before, after, intervals, *, delivery, peers):
    require(before.workload != after.workload and before.communicator != after.communicator,
            'reused_attempt')
    a, b = before.report, after.report
    if peers:
        require((a.get('peerPattern'), b.get('peerPattern')) == ('rotated', 'matched')
                and a['xmlInput'] == b['xmlInput'], 'unmatched_peer_patterns')
    else:
        require('peerPattern' not in a and 'peerPattern' not in b, 'invalid_peer_mode')
    control_mode, candidate_mode = MODES[a['mode']], MODES[b['mode']]
    require(not (control_mode.pairing or candidate_mode.pairing), 'pairing_block_required')
    require(not (control_mode.pxn or candidate_mode.pxn), 'pxn_block_required')
    mode = control_mode.experiment
    if peers:
        matched = a['topology'] == b['topology']
    elif delivery:
        matched = mode == 'xml' and (a.get('xmlInput'), b.get('xmlInput')) == ('explicit', 'native')
    elif mode == 'xml':
        matched = (a['topology'] == 'absent' and b['topology'] == 'reference'
                   and ('xmlInput' in a) == ('xmlInput' in b))
    else:
        matched = (control_mode.arm, candidate_mode.arm) == ('control', 'candidate')
    require(matched and mode == candidate_mode.experiment and a['ranks'] == b['ranks'], 'unmatched_arms')
    earlier, later = sorted(intervals)
    require(earlier[1] <= later[0], 'invalid_run_order')
    require(before.inputs == after.inputs, 'unmatched_inputs')
    require(before.link_rates == after.link_rates and all(map(valid_rate, before.link_rates.values())),
            'link_changed')
    if peers:
        return peer_matrix.comparison(a, b)
    grouping_changed = None
    if None not in before.groups.values() and None not in after.groups.values():
        grouping_changed = before.groups != after.groups
        require(not control_mode.compare_cross_nic or not grouping_changed, 'unmatched_rail_groups')

    def rank_ports(run):
        return {path['rank']: path for worker in run['workers'] for path in worker['paths']}

    def comparison_reasons(run):
        # inspect can show a partial observation. Comparing planned rails
        # requires both directions on each required port, even when both
        # records of a missing connector disappeared together. Extra grants
        # in a pruning control and unmapped XML tests are not required rails.
        issues = set(run['reasons'])
        if mode != 'xml' and any(not p['send'] or not p['receive']
                                 for w in run['workers'] for p in w['ports'] if p['railIndex'] is not None):
            issues.add('incomplete_rail_traffic')
        return issues

    control_reasons, candidate_reasons = comparison_reasons(a), comparison_reasons(b)
    reasons = sorted(control_reasons | candidate_reasons)
    # A measured bad path is a useful control, unlike missing or unsafe evidence.
    # Keep the nonzero exit even when there is enough information to show a delta.
    rows = []
    known_control = {'non_gdr_channel', 'nonlocal_port', 'different_rail_endpoints'}
    if not candidate_reasons and control_reasons <= known_control:
        for left, right in zip(a['rows'], b['rows'], strict=True):
            rows.append(dict(bytes=left['bytes'],
                             timeChangePct=round(100 * (right['timeUs'] / left['timeUs'] - 1), 3),
                             busBwChangePct=round(100 * (right['busBw'] / left['busBw'] - 1), 3)))
    return dict(kind='nccl_trial_pair', experiment='xml-delivery' if delivery else mode,
                rankPortsChanged=rank_ports(a) != rank_ports(b),
                status='diagnostic_only' if reasons else 'observed', reasons=reasons, rows=rows,
                railGroupingChanged=grouping_changed, connectorDelta=connector_delta(before.edges, after.edges),
                railTraffic=paired_traffic(a, b),
                control=a['channels'], candidate=b['channels'],
                controlReasons=sorted(control_reasons), candidateReasons=sorted(candidate_reasons))
