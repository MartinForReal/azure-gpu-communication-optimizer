"""Compare operator-supplied IB leaves across a fixed set of worker rails."""

import argparse
from datetime import datetime, timedelta, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import sys
from xml.etree import ElementTree

from locality_plan import trial_plan, valid_rails
from trial_input import read_input


ROOT = Path(__file__).resolve().parents[1]
PROFILE = json.loads((ROOT / 'chart/profiles.json').read_text(encoding='utf-8'))['ndv5']


def reference_devices():
    xml = (ROOT / 'profiles/ndv5-topo.xml').read_bytes()
    if hashlib.sha256(xml).hexdigest() != PROFILE['sha256']:
        raise ValueError('reference digest')
    kinds = {'0x030200': 'gpu', '0x020700': 'ib'}
    return {dev.get('busid'): (kinds[dev.get('class')], f'ndv5-{i:02}')
            for i, bridge in enumerate(ElementTree.fromstring(xml).findall('cpu/pci'), 1)
            for dev in bridge.findall('pci')}


def valid_id(value):
    return (isinstance(value, str) and value.lower() not in ('unknown', 'none', 'null')
            and re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9._-]{0,127}', value))


def timestamp(value):
    # Go time.Time uses Z and up to nine fractional digits; support Python 3.10.
    if not re.fullmatch(r'[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}'
                        r'(?:\.[0-9]{1,9})?(?:Z|[+-](?:[01][0-9]|2[0-3]):[0-5][0-9])', value):
        raise ValueError('expected timezone-aware timestamp')
    value = re.sub(r'\.[0-9]+', lambda m: m[0][:7].ljust(7, '0'), value)
    return datetime.fromisoformat(value.replace('Z', '+00:00'))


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


def counter_delta(device, current):
    previous, = device['ports']
    if (previous.get('state') != '4: ACTIVE' or previous.get('layer') != 'InfiniBand'
            or any(previous.get(k) != current[k] for k in ('adapter', 'number', 'guid', 'rail'))):
        return None
    delta = {}
    for key in ('txBytes', 'rxBytes'):
        start, end = previous.get(key), current.get(key)
        if type(start) is not int or type(end) is not int or not 0 <= start <= end < 2**64:
            return None
        delta[key] = end - start
    return delta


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


def compare(request):
    rails, workers = request['requiredRails'], request['workers']
    if not valid_rails(rails):
        return unknown('invalid_required_rails')
    if not isinstance(workers, list) or len(workers) < 2 or len({w['instance'] for w in workers}) != len(workers):
        return unknown('need_distinct_workers')
    now = datetime.now(timezone.utc)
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
            deadlines.append(interval(evidence['observedAt'], evidence['expiresAt'], now))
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
    if '1: DOWN' in states:
        return {'status': 'ineligible', 'reason': 'required_port_down'}
    if len(states) != len(workers) * len(rails) or any(s != '4: ACTIVE' for s in states):
        return unknown('unverified_required_port')
    try:
        rows = [leaf_row(w['evidence'], ports, rails) for w, ports in zip(workers, inventories)]
    except (KeyError, ValueError):
        return unknown('invalid_evidence_join')
    if not all(valid_id(leaf) for row in rows for leaf in row):
        return unknown('missing_leaf')
    differences = [i for i, column in enumerate(zip(*rows)) if len(set(column)) > 1]
    result = {'status': 'different' if differences else 'match', 'differentRailIndexes': differences,
              'expiresAt': min(deadlines).isoformat()}
    if any('before' in w for w in workers):
        result['traffic'] = [traffic(w, ports, rails, reference) for w, ports in zip(workers, inventories)]
    return result


def suggest(request, result, options):
    if result['status'] != 'match':
        return {'status': 'withheld', 'reason': 'no_verified_match'}
    workers = request['workers']
    plan = trial_plan(workers, request['requiredRails'], tag_rails=options.suggest_rail_ids,
                      require_reduction=options.require_reduction)
    if plan['status'] != 'candidate':
        return plan
    now = datetime.now(timezone.utc)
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
    except (KeyError, ValueError, TypeError, OverflowError):
        return {'status': 'withheld', 'reason': 'invalid_allocation_evidence'}
    if deadline <= now:
        return {'status': 'withheld', 'reason': 'expired_allocation'}
    result['expiresAt'] = deadline.isoformat()
    return plan


def worker_filter(request, result, arm):
    plan = result['trial']
    if (plan['status'] != 'candidate' or 'NCCL_IB_HCA' in os.environ
            or os.environ.get('AGCO_TRIAL_WORKLOAD') != request['workload']
            or datetime.now(timezone.utc) >= timestamp(result['expiresAt'])):
        return None
    # Check the whole cohort before returning anything, including a peer that
    # was rescheduled on the same machine during the same workload attempt.
    pods = {w['instance']: w['grant'].get('podUID') for w in request['workers']}
    if not all(valid_id(uid) for uid in pods.values()) or len(set(pods.values())) != len(pods):
        return None
    for worker in request['workers']:
        grant = worker['grant']
        if grant.get('peerPodUIDs') != [pods[peer] for peer in grant['peerInstances']]:
            return None
    target = os.environ.get('AGCO_TRIAL_INSTANCE')
    pod_uid = os.environ.get('AGCO_TRIAL_POD_UID')
    key = 'controlHcaFilter' if arm == 'control' else 'hcaFilter'
    for worker, advice in zip(request['workers'], plan['workers'], strict=True):
        if worker['instance'] == target and worker['grant']['podUID'] == pod_uid:
            return advice[key]
    return None


class TrialParser(argparse.ArgumentParser):
    def error(self, message):
        # argparse includes the offending argument in its default error.
        self.exit(2, 'invalid comparison options; see --help\n')


if __name__ == '__main__':
    parser = TrialParser(description=__doc__)
    trial = parser.add_mutually_exclusive_group()
    trial.add_argument('--suggest-hcas', action='store_true',
                       help='limit a verified trial to GPU-local allocated HCAs')
    trial.add_argument('--suggest-rail-ids', action='store_true',
                       help='compare identical HCAs with and without explicit NCCL rail IDs')
    parser.add_argument('--require-reduction', action='store_true',
                        help='with --suggest-hcas, withhold unchanged active grant sets')
    parser.add_argument('--worker-filter', action='append', choices=('control', 'candidate'),
                        help='emit only the exact HCA value for the target workload, machine and Pod UID')
    args = parser.parse_args()
    if args.worker_filter:
        if len(args.worker_filter) != 1:
            parser.error('select exactly one arm')
        args.worker_filter = args.worker_filter[0]
    if args.worker_filter and not (args.suggest_hcas or args.suggest_rail_ids):
        parser.error('--worker-filter needs a trial mode')
    if args.worker_filter == 'control' and not args.suggest_rail_ids:
        parser.error('HCA pruning uses the unmodified workload as control')
    if args.worker_filter and args.suggest_hcas:
        args.require_reduction = True
    if args.require_reduction and not args.suggest_hcas:
        parser.error('--require-reduction requires --suggest-hcas')
    try:
        request = read_input(sys.stdin.buffer)
        result = compare(request)
        if args.suggest_hcas or args.suggest_rail_ids:
            result['trial'] = suggest(request, result, args)
    except (AttributeError, KeyError, TypeError, ValueError, OverflowError, RecursionError):
        print('invalid comparison input', file=sys.stderr)
        sys.exit(2)
    if args.worker_filter:
        value = worker_filter(request, result, args.worker_filter)
        if not value:
            sys.exit('worker filter withheld')
        print(value)
    else:
        print(json.dumps(result))
