"""Join private benchmark evidence without returning host or device identifiers."""

import re

from nccl_channels import parse_rank
from nccl_results import parse_results
from trial_input import MAX_INPUT_BYTES
from trial_profile import PROFILE, counter_delta, timestamp, valid_id
from trial_worker import MODES, Withheld, check_plan, check_snapshot, load, require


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
            ranks[rank] = (index, folder, record)
        count = sum(worker == index for worker, _, _ in ranks.values())
        require(1 <= count <= 8 and local == set(range(count)), 'incomplete_ranks')
    require(len(ranks) >= 2 and set(ranks) == set(range(len(ranks))) and all(
        type(rec['world']) is int and rec['world'] == len(ranks)
        and type(rec['localSize']) is int and rec['localSize'] * len(roots) == len(ranks)
        for _, _, rec in ranks.values()), 'incomplete_ranks')
    return ranks


def read_text(path):
    with path.open('rb') as f:
        raw = f.read(MAX_INPUT_BYTES + 1)
    require(len(raw) <= MAX_INPUT_BYTES, 'oversized_log')
    return raw.decode('utf-8')


def read_rank(folder, record):
    try:
        raw = read_text(folder / 'nccl.log')
        log = parse_rank(raw)
    except (OSError, ValueError):
        raise Withheld('invalid_rank_log') from None
    require(log['rank'] == record['rank'] and log['world'] == record['world'], 'wrong_rank_log')
    loaded = re.findall(r'NCCL INFO Loading topology file (.+)$', raw, re.MULTILINE)
    expected = [] if record['xmlSha256'] is None else [record['xmlPath']]
    require(loaded == expected, 'topology_load_mismatch')
    if record['plan'] is not None:
        require(log['filter'] == record['plan']['hcaFilter'], 'wrong_effective_filter')
    return log


def inventory(folder, record, seen, used_gpus):
    before, after = (load(folder / name) for name in ('before.json', 'after.json'))
    plan = record['plan']
    local_only = record['world'] == record['localSize']
    for snapshot in (before, after):
        check_snapshot(snapshot, record['sku'], local_only)
        if plan is not None:
            require(plan['sku'] == record['sku'] and record['xmlSha256'] == PROFILE['sha256'],
                    'wrong_topology')
            check_plan(plan, record['mode'], record['target'], record['localSize'], snapshot,
                       timestamp(record['startedAt']))
    ports, gpus, identities = {}, {}, {}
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
        if local_only or (plan is not None and pci not in plan['nics']):
            continue
        port, = device['ports']
        name = f"{port['adapter']}:{port['number']}"
        guid = port.get('guid')
        require(name not in ports and guid and guid not in seen, 'ambiguous_port')
        seen.add(guid)
        identities[pci] = (guid, name)
        require(port['state'] == '4: ACTIVE' and port['layer'] == 'InfiniBand', 'port_changed')
        delta = counter_delta(prior, port)
        ports[name] = dict(slot=slot, railIndex=plan['nics'][pci]['rail'] if plan else None,
                           send=0, receive=0, txBytes=None, rxBytes=None)
        if delta is not None:
            ports[name].update(delta)
    return gpus, ports, identities


def transport(ranks, logs, inventories, mode, reasons):
    counts = dict(ib=0, socket=0, other=0, gdr=0, proxy=0, crossRail=0)
    counts['nonlocal'] = 0
    edges = {}
    paths = [[] for _ in inventories]
    for rank in sorted(logs):
        log = logs[rank]
        worker = ranks[rank][0]
        gpus, ports = inventories[worker]
        selected = {'send': set(), 'receive': set()}
        for ch in log['channels']:
            direction = ch['direction']
            key = (ch['channel'], ch['connection'], ch['sender'], ch['receiver'])
            if ranks[ch['sender']][0] == ranks[ch['receiver']][0]:
                reasons.add('intra_worker_net')
            edge = edges.setdefault(key, {})
            counts[ch['transport']] += 1
            if ch['transport'] != 'ib':
                reasons.add('non_ib_channel')
                continue
            counts['gdr'] += int(ch['gdr'])
            if not ch['gdr']:
                reasons.add('non_gdr_channel')
            if ch['proxy'] is not None:
                counts['proxy'] += 1
                reasons.add('proxy_path')
                continue
            port = ports.get(ch['port'])
            if port is None:
                reasons.add('unassigned_port')
                continue
            port[direction] += 1
            selected[direction].add(port['slot'])
            if port['slot'] != gpus[log['gpu']]:
                counts['nonlocal'] += 1
                reasons.add('nonlocal_port')
            rail = port['railIndex']
            if mode != 'baseline' and ch['rail'] != (rail if mode == 'rail-candidate' else None):
                reasons.add('rail_tag_mismatch')
            edge[direction] = rail
        paths[worker].append(dict(rank=rank, gpuSlot=gpus[log['gpu']],
                                  sendSlots=sorted(selected['send']), receiveSlots=sorted(selected['receive'])))
    unresolved = not edges
    for endpoints in edges.values():
        if set(endpoints) != {'send', 'receive'}:
            reasons.add('unpaired_channel')
            unresolved = True
        elif None in endpoints.values():
            unresolved = True
        elif endpoints['send'] != endpoints['receive']:
            counts['crossRail'] += 1
    if counts['crossRail']:
        reasons.add('different_rail_endpoints')
    workers = []
    for index, (_, ports) in enumerate(inventories):
        rows = sorted(ports.values(), key=lambda p: (p['railIndex'] is None, p['railIndex'], p['slot']))
        if len(inventories) == 2:
            if not all(any(p[direction] for p in rows) for direction in ('send', 'receive')):
                reasons.add('missing_ib_channels')
            for port in rows:
                if port['railIndex'] is not None and not (port['send'] or port['receive']):
                    reasons.add('unused_required_rail')
                if port['txBytes'] is None or port['rxBytes'] is None:
                    reasons.add('invalid_counter_interval')
                elif (port['send'] and not port['txBytes']) or (port['receive'] and not port['rxBytes']):
                    reasons.add('idle_channel_port')
                elif not (port['send'] or port['receive']) and (port['txBytes'] or port['rxBytes']):
                    reasons.add('unexplained_port_activity')
        workers.append({'ports': rows, 'paths': paths[index]})
    if unresolved:
        counts['crossRail'] = None
    return counts, workers


def analyze(roots):
    ranks = roster(roots)
    base = ranks[0][2]
    mode = base['mode']
    require(mode in MODES and (base['plan'] is None) == (mode == 'baseline'), 'invalid_mode')
    require(mode == 'baseline' or len(roots) == 2, 'unsupported_layout')
    try:
        result = parse_results(read_text(ranks[0][1] / 'stdout.txt'))
    except (OSError, ValueError):
        raise Withheld('invalid_results') from None
    require(result['nccl'] == '2.32.7' and result['gpus'].keys() == ranks.keys(), 'unsupported_results')
    reasons = set()
    logs, inventories, seen = {}, [], set()
    targets, inputs = [], {}
    for i in range(len(roots)):
        local = [(folder, rec) for w, folder, rec in ranks.values() if w == i]
        leader, first = next((folder, rec) for folder, rec in local if rec['localRank'] == 0)
        target = first['target']
        require(all(valid_id(target[k]) for k in ('workload', 'podUID', 'instance'))
                and target['workload'] == base['target']['workload']
                and all(t['instance'] != target['instance'] and t['podUID'] != target['podUID']
                        for t in targets), 'mixed_workers')
        targets.append(target)
        if base['plan'] is not None:
            require(first['plan']['cohort'] == base['plan']['cohort'], 'mixed_cohort')
        used_gpus = {result['gpus'][rec['rank']] for _, rec in local}
        gpus, ports, identities = inventory(leader, first, seen, used_gpus)
        inventories.append((gpus, ports))
        used = set()
        for folder, record in local:
            require(record['target'] == target and record['plan'] == first['plan'] and
                    all(record[key] == base[key] for key in ('mode', 'sku', 'xmlSha256')), 'mixed_attempt')
            start, end = timestamp(record['startedAt']), timestamp(record['endedAt'])
            require(start < end, 'invalid_interval')
            if record['plan'] is not None and end >= timestamp(record['plan']['expiresAt']):
                reasons.add('expired_during_run')
            if type(record['exitCode']) is not int or record['exitCode'] != 0:
                reasons.add('failed_process')
            rank = record['rank']
            log = logs[rank] = read_rank(folder, record)
            gpu = log['gpu']
            require(gpu in gpus and gpu not in used and result['gpus'][rank] == gpu, 'gpu_mismatch')
            used.add(gpu)
            plan = record['plan']
            require(re.fullmatch('[a-f0-9]{64}', record['setupSha256']), 'invalid_setup')
            inputs[rank] = (target['instance'], record['localRank'], record['sku'], gpu, identities,
                            record['setupSha256'], (plan['crossNic'], plan['nics']) if plan else None)
    require(len({log['comm'] for log in logs.values()}) == 1, 'mixed_communicators')
    if not result['correct']:
        reasons.add('incorrect_result')
    counts, workers = transport(ranks, logs, inventories, mode, reasons)
    digest = base['xmlSha256']
    report = dict(kind='nccl_trial_capture', mode=mode, ranks=len(ranks), nccl=result['nccl'],
                scope='one_worker' if len(roots) == 1 else 'two_workers',
                topology='absent' if digest is None else 'reference' if digest == PROFILE['sha256'] else 'other',
                status='diagnostic_only' if reasons else 'observed', reasons=sorted(reasons),
                correct=result['correct'], rows=result['rows'], channels=counts, workers=workers)
    return report, base['target']['workload'], logs[0]['comm'], inputs


def inspect(roots):
    return analyze(roots)[0]


def pair(control, candidate):
    a, a_job, a_comm, a_inputs = analyze(control)
    b, b_job, b_comm, b_inputs = analyze(candidate)
    require(a_job != b_job and a_comm != b_comm, 'reused_attempt')
    experiments = {('rail-control', 'rail-candidate'): 'rail',
                   ('prune-control', 'prune-candidate'): 'prune'}
    mode = experiments.get((a['mode'], b['mode']))
    if (a['mode'] == b['mode'] == 'baseline' and a['topology'] == 'absent'
            and b['topology'] == 'reference'):
        mode = 'xml'
    require(mode and a['ranks'] == b['ranks'], 'unmatched_arms')
    require(a_inputs == b_inputs, 'unmatched_inputs')

    def rank_ports(run):
        return {path['rank']: path for worker in run['workers'] for path in worker['paths']}

    reasons = sorted(set(a['reasons'] + b['reasons']))
    # A measured bad path is a useful control, unlike missing or unsafe evidence.
    # Keep the nonzero exit even when there is enough information to show a delta.
    rows = []
    known_control = {'non_gdr_channel', 'nonlocal_port', 'different_rail_endpoints', 'unused_required_rail'}
    if not b['reasons'] and set(a['reasons']) <= known_control:
        for left, right in zip(a['rows'], b['rows'], strict=True):
            rows.append(dict(bytes=left['bytes'],
                             timeChangePct=round(100 * (right['timeUs'] / left['timeUs'] - 1), 3),
                             busBwChangePct=round(100 * (right['busBw'] / left['busBw'] - 1), 3)))
    return dict(kind='nccl_trial_pair', experiment=mode, rankPortsChanged=rank_ports(a) != rank_ports(b),
                status='diagnostic_only' if reasons else 'observed', reasons=reasons, rows=rows,
                control=a['channels'], candidate=b['channels'],
                controlReasons=a['reasons'], candidateReasons=b['reasons'])
