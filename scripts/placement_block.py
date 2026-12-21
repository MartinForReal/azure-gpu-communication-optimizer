"""Replay a complete block varying worker placement or local GPU pairing, never both."""

from datetime import datetime, timezone

from nccl_channels import NCCL_VERSION
from pairing_trial import pairing_plans
from rail_evidence import compare_at, fingerprint, local_grant, placement_id
from trial_profile import MODES, require, timestamp
from trial_report import analyze_ranks, connector_delta, roster
from trial_worker import load


def contrasts(samples, same):
    # One collective time belongs to a pair, not a rank. Each launch appears
    # twice in the anchor view. Keep both other peers visible, including ties.
    partners = {a: b for a, b in same} | {b: a for a, b in same}
    rows = []
    for i, sample in enumerate(next(iter(samples.values()))):
        anchors = []
        for worker in range(4):
            peers = {peer: dict(peer=peer, timeUs=samples[tuple(sorted((worker, peer)))][i]['timeUs'])
                     for peer in range(4) if peer != worker}
            control = peers.pop(partners[worker])
            others = list(peers.values())
            for other in others:
                other['sameVsDifferentPct'] = round(100 * (control['timeUs'] / other['timeUs'] - 1), 3)
            anchors.append(dict(worker=worker, same=control, different=others))
        rows.append(dict(bytes=sample['bytes'], anchors=anchors))
    return rows


def cohort_grants(request):
    # Only the attempt and observation windows can change. Check idle workers
    # too: a replacement during a rest run invalidates the whole comparison.
    grants = {}
    for worker in request['workers']:
        local = local_grant(worker, request['requiredRails'])
        grant = worker['grant']
        require(grant['nccl']['version'] == NCCL_VERSION, 'unsupported_runtime')
        local.pop('target')
        local.update(podUID=grant['podUID'], gpuOrder=grant['gpuPCI'], nicOrder=grant['nicPCI'],
                     nccl=grant['nccl'], railProfile=worker['pciMap']['railProfile'])
        for pci, nic in local['nics'].items():
            port, = worker['pciMap']['devices'][pci]['ports']
            nic.update(rate=port['rate'], railName=port['rail'])
        grants[worker['instance']] = local
    return grants


def participants(grants, workload, ranks):
    # Bind every rank to the allocation, not a directory name or the position
    # of a worker in a refreshed operator snapshot. Never mint a plan.
    owners = {}
    for worker, _, record in ranks.values():
        instance = record['target']['instance']
        grant = grants.get(instance)
        require(grant and record['target']['workload'] == workload and record['target']['podUID'] == grant['podUID']
                and record['sku'] == grant['sku']
                and record['mode'] == 'baseline' and record['plan'] is None, 'unmatched_grant')
        owners[worker] = instance
    return owners


def captures(root, count):
    """Use the actual capture interval, not the time of replay, for historical checks."""
    names = [f'run-{i}' for i in range(1, count + 1)]
    require({p.name for p in root.iterdir()} == set(names), 'incomplete_block')
    previous_end = None
    for name in names:
        folder = root / name
        require({p.name for p in folder.iterdir()} == {'cohort.json', 'left', 'right'}, 'incomplete_run')
        request = load(folder / 'cohort.json')
        ranks = roster([folder / 'left', folder / 'right'])
        start = min(timestamp(r.record['startedAt']) for r in ranks.values())
        end = max(timestamp(r.record['endedAt']) for r in ranks.values())
        require((previous_end is None or previous_end <= start) and end <= datetime.now(timezone.utc),
                'invalid_run_order')
        if previous_end is not None:
            require(all(timestamp(observation['observedAt']) >= previous_end
                        for worker in request['workers'] for observation in (worker, worker['grant'])),
                    'reused_observation')
        previous_end = end
        yield request, ranks, start, end


def placement(root):
    runs, samples = [], {}
    attempts, communicators = set(), set()
    for request, ranks, start, end in captures(root, 6):
        result = compare_at(request, start, placement=True)
        require(result.get('placement', {}).get('status') == 'candidate'
                and end < timestamp(result['expiresAt']), 'unverified_placement')
        grants = cohort_grants(request)
        layout = (placement_id(request), grants)
        if not runs:
            reference = layout
            indexes = {w['instance']: i for i, w in enumerate(request['workers'])}
            same = [tuple(pair) for pair in result['placement']['same']]
        require(layout == reference, 'changed_placement')
        owners = participants(grants, request['workload'], ranks)
        run = analyze_ranks(ranks, placement_grants=grants)
        communicator = int(run.communicator, 16)
        require(run.workload not in attempts and communicator not in communicators, 'reused_attempt')
        attempts.add(run.workload)
        communicators.add(communicator)
        report = run.report
        require(run.workload == request['workload'] and report['mode'] == 'baseline'
                and report['topology'] == 'reference' and report['status'] == 'observed', 'invalid_baseline')
        require(report['railTraffic'], 'incomplete_rail_traffic')
        # Compare MPI roles relative to rank zero, not directory order or host IDs.
        roles = {i: (r.worker == ranks[0].worker, r.record['localRank']) for i, r in ranks.items()}
        if not runs:
            rank_layout = roles
            setup = ranks[0].record['setupSha256']
            groups = next(iter(run.groups.values()))
            edges = run.edges
        require(roles == rank_layout, 'changed_rank_layout')
        require(all(r.record['setupSha256'] == setup for r in ranks.values()), 'changed_setup')
        require(all(group == groups for group in run.groups.values()), 'changed_rail_groups')
        require(run.edges == edges, 'changed_connectors')
        pair = tuple(sorted(indexes[instance] for instance in owners.values()))
        require(pair not in samples, 'duplicate_pair')
        samples[pair] = report['rows']
        traffic = [dict(row, fromWorker=indexes[owners[row['fromWorker']]],
                        toWorker=indexes[owners[row['toWorker']]]) for row in report['railTraffic']]
        runs.append(dict(workers=list(pair), relation='same' if pair in same else 'different',
                         railTraffic=sorted(traffic, key=lambda t: (t['fromWorker'], t['railIndex']))))
    return dict(kind='nccl_placement_block', status='observed', scope='one_quartet', reasons=[],
                runs=runs, rows=contrasts(samples, same))


def endpoint(run, ranks, rank, rail):
    worker = run.report['workers'][ranks[rank].worker]
    path, = worker['paths']
    port, = (p for p in worker['ports'] if p['railIndex'] == rail)
    require(path['sendSlots'] == path['receiveSlots'] == [port['slot']]
            and port['txBytes'] and port['rxBytes'], 'incomplete_pairing_traffic')
    sends, receives = [], []
    for (_, _, src, dst), ends in run.edges.items():
        if src == rank:
            sends.append(ends['send'].gdr)
        if dst == rank:
            receives.append(ends['receive'].gdr)
    return dict(gpuSlot=path['gpuSlot'], portSlot=port['slot'], txBytes=port['txBytes'], rxBytes=port['rxBytes'],
                send=len(sends), receive=len(receives), gdrSend=sum(sends), gdrReceive=sum(receives))


def pairing_observation(run, ranks, focus, rail, arm):
    # Only the focus control can be nonlocal or stage instead of using GDR.
    allowed = {'nonlocal_port', 'non_gdr_channel'} if arm == 'control' else set()
    require(run.edges and set(run.report['reasons']) <= allowed and run.report['topology'] == 'reference',
            'inconclusive_pairing')
    active = endpoint(run, ranks, focus, rail)
    peer = endpoint(run, ranks, 1 - focus, rail)
    require((active['gpuSlot'] == active['portSlot']) == (arm == 'candidate')
            and peer['gpuSlot'] == peer['portSlot'] and peer['send'] == peer['gdrSend']
            and peer['receive'] == peer['gdrReceive'], 'wrong_pairing_path')
    return dict(railIndex=rail, arm=arm, focus=active, peer=peer)


def pairing_contrast(rail, control, candidate):
    rows = []
    for a, b in zip(control.report['rows'], candidate.report['rows'], strict=True):
        rows.append(dict(bytes=a['bytes'], nonlocalUs=a['timeUs'], localUs=b['timeUs'],
                         timeChangePct=round(100 * (b['timeUs'] / a['timeUs'] - 1), 3),
                         nonlocalBusBw=a['busBw'], localBusBw=b['busBw']))
    delta = connector_delta(control.edges, candidate.edges)
    return dict(railIndex=rail, connectorDelta=delta, rows=rows)


def pairing(root):
    """Reverse GPU roles on the other port; never select just the favorable rail."""
    runs, samples = [], {}
    attempts, communicators = set(), set()
    for request, ranks, start, end in captures(root, 4):
        mode = ranks[0].record['mode']
        require(len(ranks) == 2 and MODES[mode].pairing, 'wrong_pairing_layout')
        # Reconstruct exactly what could have been issued then, using both
        # independently supplied host snapshots. No live clock override.
        plans = pairing_plans(request, mode, start)
        layout = (placement_id(request), cohort_grants(request), request['pairing']['focusPodUID'])
        setup = {}
        for rank, rec in ranks.items():
            record = rec.record
            instance = record['target']['instance']
            require(instance in plans and fingerprint(record['plan']) == fingerprint(plans[instance])
                    and end < timestamp(plans[instance]['expiresAt']), 'unmatched_pairing_plan')
            setup[rank] = (instance, record['setupSha256'], record['xmlPath'])
        if not runs:
            reference, settings = layout, setup
        require(layout == reference, 'changed_placement')
        require(setup == settings, 'changed_setup')
        run = analyze_ranks(ranks)
        communicator = int(run.communicator, 16)
        require(run.workload not in attempts and communicator not in communicators, 'reused_attempt')
        attempts.add(run.workload)
        communicators.add(communicator)
        focus, = (rank for rank, r in ranks.items() if r.record['plan']['pairing']['focus'])
        rail = request['requiredRails'].index(request['pairing']['rail'])
        key = rail, MODES[mode].arm
        require(key not in samples, 'duplicate_pairing_arm')
        runs.append(pairing_observation(run, ranks, focus, *key))
        samples[key] = run
    rails = [pairing_contrast(i, samples[i, 'control'], samples[i, 'candidate']) for i in range(2)]
    return dict(kind='nccl_pairing_block', status='observed', scope='one_port_at_a_time', reasons=[],
                focusRank=focus, runs=runs, rails=rails)
