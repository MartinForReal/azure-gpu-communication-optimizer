"""Compare allocated Pod peers by local GPU rank and operator rail, not reachability."""

from datetime import datetime, timezone
import json
import sys

from locality_plan import trial_plan, valid_rails
from rail_evidence import check_grants, compare_at, current_pods, unknown
from trial_input import read_input
from trial_profile import valid_id


def check_groups(request, leaves, now):
    if not valid_id(request['workload']):
        return unknown('unverified_allocation')
    groups = request['groups']
    if not isinstance(groups, list):
        raise TypeError('expected groups')
    roles = [group['role'] for group in groups]
    if len(roles) < 2 or not all(map(valid_id, roles)) or len(set(roles)) != len(roles):
        return unknown('invalid_roles')
    parts = [g['requiredRails'] for g in groups]
    if not all(map(valid_rails, parts)):
        return unknown('invalid_partition')
    combined = [rail for part in parts for rail in part]
    if sorted(combined) != sorted(request['requiredRails']):
        return unknown('invalid_partition')

    hosts = {w['instance']: w for w in request['workers']}
    if any('grant' in w or 'grants' in w for w in [request, *hosts.values()]):
        return unknown('invalid_group_grants')
    rail_index = {rail: i for i, rail in enumerate(request['requiredRails'])}
    widths, conflicts = [], []
    pods, allocated = set(), set()
    mismatch = 'rank_rail_mismatch'
    for group_index, group in enumerate(groups):
        rails = group['requiredRails']
        if not isinstance(group['grants'], list):
            raise TypeError('expected grants')
        grants = {g['instance']: g for g in group['grants']}
        if 'grant' in group or len(grants) != len(group['grants']) or grants.keys() != hosts.keys():
            return unknown('invalid_group_grants')
        if any(g.get(k) != request[k] for g in grants.values() for k in ('authority', 'generation', 'fabric')):
            return unknown('unverified_grant_scope')
        workers = [host | {'grant': grants[key]} for key, host in hosts.items()]
        checked = check_grants(request | {'workers': workers}, leaves, {'status': 'candidate'}, now)
        if checked['status'] != 'candidate':
            return unknown(checked['reason'])
        if not current_pods(workers):
            return unknown('unverified_pods')
        for host_index, worker in enumerate(workers):
            grant, devices = worker['grant'], worker['pciMap']['devices']
            if grant['podUID'] in pods:
                return unknown('unverified_pods')
            pods.add(grant['podUID'])
            if len(grant['gpuPCI']) != len(rails) or len(grant['nicPCI']) != len(rails):
                return unknown('wrong_grant_size')
            claimed = {(worker['instance'], p) for p in grant['gpuPCI'] + grant['nicPCI']}
            if not allocated.isdisjoint(claimed):
                return unknown('overlapping_devices')
            allocated.update(claimed)

            # Check just this host's local pairs, independent of peer leaves.
            # compare_at verified every locality group against the reference.
            by_group = {devices[p]['localityGroup']: devices[p]['ports'][0]['rail'] for p in grant['nicPCI']}
            local = trial_plan([worker], list(by_group.values()))
            if local['status'] != 'candidate':
                return unknown(local['reason'])
            actual = [by_group[devices[p]['localityGroup']] for p in grant['gpuPCI']]
            if actual != rails:
                if set(actual) != set(rails):
                    mismatch = 'rail_set_mismatch'
                conflicts.append(dict(host=host_index, group=group_index,
                                      expected=[rail_index[r] for r in rails],
                                      assigned=[rail_index.get(r) for r in actual]))
        widths.append(len(rails))
    # One bad or stale grant above invalidates *all* conflicts, even those
    # from a different group. Only return indexes, never Pod or rail names.
    if conflicts:
        return dict(status='mismatch', reason=mismatch, conflicts=conflicts)
    return dict(status='aligned', hosts=len(hosts), pods=len(pods),
                railsPerHost=sum(widths), railsPerPod=widths)


def check(request, now):
    leaves = compare_at(request, now, allow_rail_only=True)
    if leaves['status'] not in ('match', 'different', 'rail_only'):
        return dict(status=leaves['status'], reason=leaves['reason'])
    leaf_status = 'unknown' if leaves['status'] == 'rail_only' else leaves['status']
    return check_groups(request, leaves, now) | {'leafStatus': leaf_status}


if __name__ == '__main__':
    try:
        if len(sys.argv) != 1:
            raise ValueError('no options accepted')
        request = read_input(sys.stdin.buffer)
        result = check(request, datetime.now(timezone.utc))
    except (AttributeError, KeyError, IndexError, TypeError, ValueError, OverflowError, RecursionError):
        print('invalid Pod group input', file=sys.stderr)
        sys.exit(2)
    print(json.dumps(result))
    sys.exit(0 if result['status'] == 'aligned' else 1)
