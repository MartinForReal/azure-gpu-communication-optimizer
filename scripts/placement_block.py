"""Shared historical capture checks and the six-run worker placement comparison."""

from datetime import datetime, timezone

from nccl_channels import NCCL_VERSION
from rail_evidence import compare_at, local_grant, placement_id
from trial_profile import require, timestamp
from trial_report import analyze_ranks, roster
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


def analyze_once(ranks, seen, *, placement_grants=None):
    run = analyze_ranks(ranks, placement_grants=placement_grants)
    keys = {('attempt', run.workload), ('communicator', int(run.communicator, 16))}
    require(seen.isdisjoint(keys), 'reused_attempt')
    seen.update(keys)
    return run


def placement(root):
    runs, samples, seen = [], {}, set()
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
        run = analyze_once(ranks, seen, placement_grants=grants)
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
