"""Join already completed peer exchanges to operator grants. Never supply a launch plan."""

from locality_plan import attested_nccl_settings, valid_grant
from nccl_channels import NCCL_VERSION
from placement_block import cohort_grants, participants
from rail_evidence import check_grants, compare_at, current_pods, grants_in_scope, placement_id
from trial_profile import require, timestamp, valid_id
from trial_worker import load


def verified_cohort(request, ranks, interval):
    start, end = interval
    workers, rails = request['workers'], request['requiredRails']
    require(len(workers) == 2 and len(rails) * 2 == len(ranks), 'wrong_peer_cohort')
    result = compare_at(request, start, allow_rail_only=True)
    require(result['status'] != 'ineligible', 'ineligible_peer_rails')
    require(result['status'] in ('match', 'different', 'rail_only'), 'unverified_peer_rails')
    # Only omission means the operator made no first-switch assertion.
    require(all('leaf' not in port or valid_id(port['leaf'])
                for worker in workers for port in worker['evidence']['ports']), 'invalid_peer_leaf')
    grants = [w['grant'] for w in workers]
    require(grants_in_scope(request, grants) and all(
        valid_grant(w['grant'], w['pciMap']['devices']) and len(w['grant']['nicPCI']) == len(rails)
        and len(w['grant']['gpuPCI']) == len(rails) for w in workers), 'unverified_peer_grant')
    checked = check_grants(request, result, {'status': 'candidate'}, start)
    require(checked['status'] == 'candidate' and current_pods(workers)
            and end < timestamp(result['expiresAt']), 'unverified_peer_grant')
    require(all(attested_nccl_settings(g) == (NCCL_VERSION, 2) and g['nccl'].get('crossNicUnset') is True
                and g['nccl'].get('pxnUnset') is True for g in grants), 'unverified_peer_runtime')
    by_instance = cohort_grants(request)
    participants(by_instance, request['workload'], ranks)
    return by_instance, placement_id(request), result['status']


def assignments(files, rosters, intervals):
    first = None
    previous_end = None
    for path, ranks, interval in sorted(zip(files, rosters, intervals, strict=True), key=lambda item: item[2]):
        request = load(path)
        if previous_end is not None:
            require(all(timestamp(item['observedAt']) >= previous_end for w in request['workers']
                        for item in (w, w['grant'])), 'reused_observation')
        current = verified_cohort(request, ranks, interval)
        if first is None:
            first = current
        require(current == first, 'changed_peer_cohort')
        previous_end = interval[1]
    grants, _, leaves = first
    return grants, 'unknown' if leaves == 'rail_only' else leaves


def endpoints(run):
    # A proxy may send on a different rail from the originating GPU's
    # locality group. Count its known port once, not once per channel.
    proxies = {(r['channel'], r['connection'], r['sender'], r['receiver']): r['proxy']
               for r in run.report['relaySetups']}
    paths = {}
    crossed = 0
    for key, edge in sorted(run.connectors.items()):
        src, dst = key[2:]
        send, receive = edge['send'], edge['receive']
        require(send.rail is not None and receive.rail is not None, 'unmapped_peer_port')
        crossed += send.rail != receive.rail
        path = (src, dst, proxies.get(key), send.rail, receive.rail, send.gdr, receive.gdr)
        paths[path] = paths.get(path, 0) + 1
    directions = [dict(sender=src, receiver=dst, proxy=proxy, sendRailIndex=tx, receiveRailIndex=rx,
                       sendGdr=sg, receiveGdr=rg, channels=count)
                  for (src, dst, proxy, tx, rx, sg, rg), count in paths.items()]
    ports, paired = [], {}
    ordered = sorted(run.report['workers'], key=lambda w: w['paths'][0]['rank'])
    for index, worker in enumerate(ordered):
        by_slot = {}
        for p in worker['ports']:
            if p['railIndex'] is not None:
                by_slot[p['slot']] = p['railIndex']
                ports.append(dict(worker=index, railIndex=p['railIndex'], idle=p['idle'],
                                  txBytes=p['txBytes'], rxBytes=p['rxBytes']))
        for path in worker['paths']:
            paired[path['rank']] = by_slot[path['gpuSlot']]
    return ([paired[i] for i in range(len(paired))],
            dict(crossRailSetups=crossed, directions=directions, ports=ports))


def report(rotated, matched, leaves):
    a, control = endpoints(rotated)
    b, candidate = endpoints(matched)
    require(a == b, 'changed_peer_cohort')
    return dict(rankRailIndexes=a, leafStatus=leaves, control=control, candidate=candidate)
