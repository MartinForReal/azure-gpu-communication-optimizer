"""Compare both directions of the fixed-port GPU-to-NIC crossover offline."""

from pairing_trial import fixed_port_plans
from placement_block import analyze_once, captures, cohort_grants
from rail_evidence import fingerprint, placement_id
from trial_profile import MODES, require, timestamp
from trial_report import connector_delta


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
    focus_endpoint = endpoint(run, ranks, focus, rail)
    peer = endpoint(run, ranks, 1 - focus, rail)
    require((focus_endpoint['gpuSlot'] == focus_endpoint['portSlot']) == (arm == 'candidate')
            and peer['gpuSlot'] == peer['portSlot'] and peer['send'] == peer['gdrSend']
            and peer['receive'] == peer['gdrReceive'], 'wrong_pairing_path')
    return dict(railIndex=rail, arm=arm, focus=focus_endpoint, peer=peer)


def pairing_contrast(rail, control, candidate):
    rows = []
    for a, b in zip(control.report['rows'], candidate.report['rows'], strict=True):
        rows.append(dict(bytes=a['bytes'], nonlocalUs=a['timeUs'], localUs=b['timeUs'],
                         timeChangePct=round(100 * (b['timeUs'] / a['timeUs'] - 1), 3),
                         nonlocalBusBw=a['busBw'], localBusBw=b['busBw']))
    delta = connector_delta(control.edges, candidate.edges)
    return dict(railIndex=rail, connectorDelta=delta, rows=rows)


def fixed_port_runs(root, experiment, count):
    """Require fresh, independently reconstructed plans for both fixed-port tests."""
    seen = set()
    reference = None
    for request, ranks, start, end in captures(root, count):
        mode = ranks[0].record['mode']
        require(MODES[mode].experiment == experiment and len(ranks) == 2 * MODES[mode].fixed_ranks,
                'wrong_pairing_layout')
        # Reconstruct exactly what could have been issued then, using both
        # independently supplied host snapshots. No live clock override.
        plans = fixed_port_plans(request, mode, start)
        layout = (placement_id(request), cohort_grants(request), request['pairing']['focusPodUID'])
        setup = {}
        for rank, rec in ranks.items():
            record = rec.record
            instance = record['target']['instance']
            require(instance in plans and fingerprint(record['plan']) == fingerprint(plans[instance])
                    and end < timestamp(plans[instance]['expiresAt']), 'unmatched_pairing_plan')
            setup[rank] = (instance, record['localRank'], record['setupSha256'], record['xmlPath'])
        if reference is None:
            reference, settings = layout, setup
        require(layout == reference, 'changed_placement')
        require(setup == settings, 'changed_setup')
        run = analyze_once(ranks, seen)
        rail = request['requiredRails'].index(request['pairing']['rail'])
        yield run, ranks, rail, MODES[mode].arm


def pairing(root):
    """Reverse GPU roles on the other port; never select just the favorable rail."""
    runs, samples = [], {}
    for run, ranks, rail, arm in fixed_port_runs(root, 'pairing', 4):
        focus, = (rank for rank, r in ranks.items() if r.record['plan']['pairing']['focus'])
        key = rail, arm
        require(key not in samples, 'duplicate_pairing_arm')
        runs.append(pairing_observation(run, ranks, focus, *key))
        samples[key] = run
    rails = [pairing_contrast(i, samples[i, 'control'], samples[i, 'candidate']) for i in range(2)]
    return dict(kind='nccl_pairing_block', status='observed', scope='one_port_at_a_time', reasons=[],
                focusRank=focus, runs=runs, rails=rails)
