"""Check private worker, rail and allocation evidence at one observation time."""

from datetime import timedelta
import hashlib
from itertools import combinations
import json
import re

from locality_plan import attested_nccl_settings, trial_plan, valid_rails
from trial_profile import PROFILE, counter_delta, reference_devices, timestamp, valid_id, valid_rate


def interval(observation, expiry, now):
    start, end = timestamp(observation), timestamp(expiry)
    if not start <= now < end or end - start > timedelta(hours=24):
        raise ValueError('invalid evidence window')
    return end


def unknown(reason):
    return {'status': 'unknown', 'reason': reason}


def index_ports(report, reference, seen_ids):
    devices = report['devices']
    if devices.keys() != reference.keys():
        raise ValueError('profile endpoints')
    # Mirror attachRails in rails.go using profile order, never JSON insertion order.
    # This detects inconsistent copies; the digest is not proof of authorship.
    layout = hashlib.sha256(f"{PROFILE['sha256']} {report['fabric']}\n".encode())
    ports, adapters = {}, set()
    for pci, (kind, group) in reference.items():
        device = devices[pci]
        if (device['kind'], device['localityGroup']) != (kind, group):
            raise ValueError('profile group')
        if kind == 'gpu':
            uuid = device.get('uuid')
            if (not isinstance(uuid, str) or not re.fullmatch(
                    r'GPU-[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}', uuid, re.I)
                    or uuid.lower() in seen_ids or not int(uuid[4:].replace('-', ''), 16)):
                raise ValueError('missing or ambiguous GPU identity')
            seen_ids.add(uuid.lower())
            continue
        port, = device['ports']
        rail, guid, adapter = port['rail'], port['guid'], port['adapter']
        if (not valid_rails([rail]) or rail in ports or not valid_id(adapter) or adapter in adapters
                or not re.fullmatch('[0-9a-f]{16}', guid) or int(guid, 16) == 0 or guid in seen_ids
                or port['layer'] != 'InfiniBand' or type(port['number']) is not int or port['number'] != 1):
            raise ValueError('ambiguous port')
        seen_ids.add(guid)
        adapters.add(adapter)
        ports[rail] = (pci, port)
        layout.update(f'{pci} {rail}\n'.encode())
    if report['railProfile'] != layout.hexdigest()[:32]:
        raise ValueError('inconsistent rail profile')
    return ports


def leaf_row(evidence, ports, rails):
    leaves = {}
    for record in evidence['ports']:
        rail = record['rail']
        if rail in leaves or rail not in ports:
            raise ValueError('ambiguous rail')
        pci, port = ports[rail]
        if (record['pci'] != pci or record['guid'] != port['guid'] or
                type(record['number']) is not int or record['number'] != port['number']):
            raise ValueError('identity mismatch')
        leaves[rail] = record.get('leaf')
    return [leaves.get(rail) for rail in rails]


def traffic(worker, ports, rails, reference):
    # Counter evidence never upgrades or invalidates an independent leaf observation.
    try:
        before = worker['before']
        report = before['pciMap']
        end = timestamp(worker['observedAt'])
        start = timestamp(before['observedAt'])
        if (before['instance'] != worker['instance'] or start >= end
                or report['profileMatched'] is not True or report.get('incompletePorts', False) is not False
                or any(report[k] != worker['pciMap'][k] for k in ('source', 'fabric', 'sku', 'profileSHA256'))):
            return None
        interval(before['observedAt'], report['expiresAt'], end)
        index_ports(report, reference, set())
        deltas = []
        for rail in rails:
            pci, port = ports[rail]
            deltas.append(counter_delta(report['devices'][pci], port))
        return {'intervalSeconds': (end - start).total_seconds(), 'rails': deltas}
    except (KeyError, ValueError, TypeError, AttributeError, OverflowError):
        return None


def matched_ports(inventories, rails):
    # Compare the reported layout, not a rendered NCCL filter. Include the
    # link width/speed description when the kernel supplies one.
    for rail in rails:
        ports = [inventory[rail][1] for inventory in inventories]
        rate = ports[0].get('rate')
        if not valid_rate(rate):
            return False
        if any(p.get('rate') != rate or p['adapter'] != ports[0]['adapter'] for p in ports[1:]):
            return False
    return True


def grants_in_scope(request, grants):
    # Only the placement and split-Pod contracts require scope on grants.
    return all(isinstance(g, dict) and all(g.get(k) == request[k] for k in ('authority', 'generation', 'fabric'))
               for g in grants)


def placement_pairs(request, result, rows, inventories, now):
    # A pair is a control only if every requested rail agrees. A different
    # pair must not share even a subset of the leaves with the control.
    withheld = {'status': 'withheld', 'reason': 'no_balanced_contrast'}
    rails, workers = request['requiredRails'], request['workers']
    if len(rows) != 4 or len(rails) < 2 or any(len(set(row)) != len(rails) for row in rows):
        return withheld
    same, different = [], []
    for a, b in combinations(range(4), 2):
        if rows[a] == rows[b]:
            same.append([a, b])
        elif set(rows[a]).isdisjoint(rows[b]):
            different.append([a, b])
        else:
            return withheld
    if len(same) != 2:
        return withheld

    if not grants_in_scope(request, (worker.get('grant') for worker in workers)):
        return {'status': 'withheld', 'reason': 'unverified_grant_scope'}

    # Validate local pairing within each matching group. Never offer an HCA
    # filter across different leaves, or change the worker-plan gate.
    for pair in same:
        plan = trial_plan([workers[i] for i in pair], rails)
        if plan['status'] != 'candidate':
            return plan
    baseline = workers[0]['grant']
    settings = attested_nccl_settings(baseline)
    if (settings is None or not matched_ports(inventories, rails) or len(baseline['nicPCI']) != len(rails)
            or len({w['pciMap']['railProfile'] for w in workers}) != 1
            or any(w['grant'][key] != baseline[key] for w in workers for key in ('gpuPCI', 'nicPCI'))
            or any(attested_nccl_settings(w['grant']) != settings for w in workers)):
        return {'status': 'withheld', 'reason': 'unmatched_controls'}
    plan = check_grants(request, result, {'status': 'candidate', 'same': same, 'different': different}, now)
    if plan['status'] == 'candidate' and not current_pods(workers):
        return {'status': 'withheld', 'reason': 'unverified_pods'}
    return plan


def compare_at(request, now, *, placement=False, allow_rail_only=False, diagnostic_only=False):
    rails, workers = request['requiredRails'], request['workers']
    if not valid_rails(rails):
        return unknown('invalid_required_rails')
    if not isinstance(workers, list) or len(workers) < 2 or len({w['instance'] for w in workers}) != len(workers):
        return unknown('need_distinct_workers')
    if not all(valid_id(request[k]) for k in ('authority', 'generation', 'fabric')):
        return unknown('invalid_scope')
    sku = workers[0]['pciMap']['sku']
    deadlines = []
    for worker in workers:
        evidence, report = worker['evidence'], worker['pciMap']
        if (not valid_id(worker['instance']) or worker['instance'] != evidence['instance']
                or any(request[k] != evidence[k] for k in ('authority', 'generation'))
                or not valid_id(evidence['fabric']) or evidence['fabric'] != report['fabric']):
            return unknown('inconsistent_scope')
        if (report['source'] != 'guest+profile' or report['profileMatched'] is not True
                or report.get('incompletePorts', False) is not False
                or sku not in PROFILE['skus'] or report['sku'] != sku
                or report['profileSHA256'] != PROFILE['sha256']):
            return unknown('invalid_profile')
        try:
            capture_limit = timestamp(worker['observedAt']) + timedelta(minutes=3)
            if now >= capture_limit:
                return unknown('stale_capture')
            deadlines.append(capture_limit)
            deadlines.append(interval(worker['observedAt'], report['expiresAt'], now))
        except (TypeError, ValueError):
            return unknown('invalid_window')
    if any(w['pciMap']['fabric'] != request['fabric'] for w in workers):
        return {'status': 'ineligible', 'reason': 'outside_fabric'}
    reference, seen_ids = reference_devices(), set()
    try:
        inventories = [index_ports(w['pciMap'], reference, seen_ids) for w in workers]
    except (KeyError, ValueError):
        return unknown('invalid_port_identity')
    states = [ports[r][1].get('state') for ports in inventories for r in rails if r in ports]
    # Only a fresh, scoped guest inventory can establish an exclusion. A
    # bad independent switch observation cannot erase that link state.
    down = '1: DOWN' in states
    # Only an ordinary diagnostic may retain a confirmed exclusion over
    # malformed leaf data. Allocation and launch commands stay strict.
    diagnose = down and diagnostic_only
    evidence_error = None
    # Validate the shape across all workers first. An expired observation
    # or a failed join on one peer cannot hide malformed input on another.
    try:
        if any(not isinstance(w['evidence'].get('ports', []), list) for w in workers):
            raise TypeError('expected a port list')
        rows = [leaf_row(w['evidence'], ports, rails) for w, ports in zip(workers, inventories)]
        if not all(valid_id(leaf) for row in rows for leaf in row):
            evidence_error = unknown('missing_leaf')
    except (KeyError, ValueError, TypeError) as error:
        if isinstance(error, TypeError) and not diagnose:
            raise
        evidence_error = unknown('invalid_evidence_join')
    try:
        for worker in workers:
            evidence = worker['evidence']
            deadlines.append(interval(evidence['observedAt'], evidence['expiresAt'], now))
    except (KeyError, TypeError, ValueError) as error:
        if isinstance(error, KeyError) and not diagnose:
            raise
        evidence_error = unknown('invalid_window')
    if down:
        result = {'status': 'ineligible', 'reason': 'required_port_down'}
        if evidence_error:
            result['evidence'] = evidence_error
        return result
    if len(states) != len(workers) * len(rails) or any(s != '4: ACTIVE' for s in states):
        return unknown('unverified_required_port')
    if evidence_error:
        # A Pod layout can check alignment without the name of the first
        # switch. Still require a corroborated PCI/port/GUID on every rail.
        # This status is never a leaf match, filter or placement candidate.
        if (allow_rail_only and not placement and evidence_error['reason'] == 'missing_leaf'
                and all(set(rails) <= {p['rail'] for p in w['evidence']['ports']} for w in workers)):
            return {'status': 'rail_only', 'expiresAt': min(deadlines).isoformat()}
        return evidence_error
    differences = [i for i, column in enumerate(zip(*rows)) if len(set(column)) > 1]
    result = {'status': 'different' if differences else 'match', 'differentRailIndexes': differences,
              'expiresAt': min(deadlines).isoformat()}
    if placement:
        result['placement'] = placement_pairs(request, result, rows, inventories, now)
    if any('before' in w for w in workers):
        result['traffic'] = [traffic(w, ports, rails, reference) for w, ports in zip(workers, inventories)]
    return result


def check_grants(request, result, plan, now):
    if plan['status'] != 'candidate':
        return plan
    workers = request['workers']
    deadline = timestamp(result['expiresAt'])
    cohort = {worker['instance'] for worker in workers}
    try:
        for worker in workers:
            grant, devices = worker['grant'], worker['pciMap']['devices']
            peers = grant.get('peerInstances')
            if (not isinstance(peers, list) or len(peers) != len(cohort) - 1
                    or not all(valid_id(peer) for peer in peers)
                    or set(peers) != cohort - {worker['instance']}):
                return {'status': 'withheld', 'reason': 'unverified_peers'}
            if (not valid_id(request['workload']) or grant['workload'] != request['workload']
                    or grant['instance'] != worker['instance']
                    or not all(grant[k] is True for k in ('authorized', 'reachable', 'capacityVerified'))
                    or grant['gpuUUIDs'] != [devices[p]['uuid'] for p in grant['gpuPCI']]
                    or grant['nicGUIDs'] != [devices[p]['ports'][0]['guid'] for p in grant['nicPCI']]):
                return {'status': 'withheld', 'reason': 'unverified_allocation'}
            deadline = min(deadline, interval(grant['observedAt'], grant['expiresAt'], now),
                           timestamp(grant['observedAt']) + timedelta(minutes=3))
    except (AttributeError, KeyError, ValueError, TypeError, OverflowError):
        return {'status': 'withheld', 'reason': 'invalid_allocation_evidence'}
    if deadline <= now:
        return {'status': 'withheld', 'reason': 'expired_allocation'}
    result['expiresAt'] = deadline.isoformat()
    return plan


def current_pods(workers):
    # Check the whole cohort before returning anything, including a peer that
    # was rescheduled on the same machine during the same workload attempt.
    pods = {w['instance']: w['grant'].get('podUID') for w in workers}
    if not all(valid_id(uid) for uid in pods.values()) or len(set(pods.values())) != len(pods):
        return False
    for worker in workers:
        grant = worker['grant']
        if grant.get('peerPodUIDs') != [pods[peer] for peer in grant['peerInstances']]:
            return False
    return True


def fingerprint(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True).encode()).hexdigest()


def placement_id(request):
    # Stable across attempt IDs, Pod replacement and timestamps. Do not compare
    # leaf names outside the same authority, fabric, inventory generation and rail.
    scope = {k: request[k] for k in ('authority', 'generation', 'fabric', 'requiredRails')}
    scope['leaves'] = {
        w['instance']: {p['rail']: (p['pci'], p['guid'], p['number'], p['leaf'])
                        for p in w['evidence']['ports'] if p['rail'] in request['requiredRails']}
        for w in request['workers']
    }
    return fingerprint(scope)


def local_grant(worker, rails):
    grant = worker['grant']
    devices = worker['pciMap']['devices']
    nics = {}
    for pci in grant['nicPCI']:
        port, = devices[pci]['ports']
        nics[pci] = {'port': port['adapter'] + ':1', 'guid': port['guid'],
                     'rail': rails.index(port['rail']) if port['rail'] in rails else None}
    return {
        'target': {key: grant[key] for key in ('workload', 'instance', 'podUID')},
        'sku': worker['pciMap']['sku'],
        'gpus': dict(zip(grant['gpuPCI'], grant['gpuUUIDs'], strict=True)), 'nics': nics,
    }
