"""Compare allocated Pod peers by local GPU rank and operator rail, not reachability."""

from datetime import datetime, timezone
import json
import os
from pathlib import Path
import sys
from tempfile import NamedTemporaryFile

from locality_plan import trial_plan, valid_rails
from rail_evidence import check_grants, compare_at, current_pods, grants_in_scope, unknown
from trial_input import read_input, worker_target
from trial_profile import timestamp, valid_id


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
        if not grants_in_scope(request, grants.values()):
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


def write_access_file(request, deadline, now, path, registration):
    # Called only after all roles and peers have passed. No rail names,
    # other Pods, fabric inventory or executable instructions in this file.
    identity = worker_target()
    for group in request['groups']:
        for grant in group['grants']:
            if any(grant[k] != v for k, v in identity.items()):
                continue
            report = next(w['pciMap'] for w in request['workers'] if w['instance'] == grant['instance'])
            devices = report['devices']
            nics = {devices[p]['localityGroup']: p for p in grant['nicPCI']}
            pairs = []
            for gpu in grant['gpuPCI']:
                nic = nics[devices[gpu]['localityGroup']]
                port, = devices[nic]['ports']
                pairs.append(dict(gpuPCI=gpu, gpuUUID='GPU-' + devices[gpu]['uuid'][4:].lower(), nicPCI=nic,
                                  adapter=port['adapter'], port=port['number'], guid=port['guid']))
            packet = dict(version=1, issuedMs=int(now.timestamp() * 1000), expiresMs=int(deadline.timestamp() * 1000),
                          profileSHA256=report['profileSHA256'], pairs=pairs, **identity)
            # The default remains a byte-compatible v1 grant. A v2 grant
            # authorizes one test method, never a fallback or a peer transfer.
            if registration:
                packet.update(version=2, registration=registration)
            # Publish a complete 0600 file, never truncate a prior attempt.
            with NamedTemporaryFile(dir=path.parent) as staged:
                staged.write(json.dumps(packet, sort_keys=True, separators=(',', ':')).encode('ascii'))
                staged.flush()
                if datetime.now(timezone.utc) >= deadline:
                    return False
                os.link(staged.name, path)
            return True
    return False


def check(request, now, output, registration, suggest_order):
    leaves = compare_at(request, now, allow_rail_only=True)
    if leaves['status'] not in ('match', 'different', 'rail_only'):
        return leaves  # A down link and missing evidence can both be true.
    leaf_status = 'unknown' if leaves['status'] == 'rail_only' else leaves['status']
    result = check_groups(request, leaves, now) | {'leafStatus': leaf_status}
    if suggest_order and result.get('reason') == 'rank_rail_mismatch':
        # Every role has its full set of rails. Map desired local ranks back
        # to positions in this exact grant, not to CUDA or NIC ordinals.
        if datetime.now(timezone.utc) >= timestamp(leaves['expiresAt']):
            return result  # Still a mismatch at observation time, too late for advice.
        result['expiresAt'] = leaves['expiresAt']
        for conflict in result['conflicts']:
            conflict['gpuPositions'] = [conflict['assigned'].index(r) for r in conflict['expected']]
    if output is not None and result['status'] == 'aligned':
        # check_grants shortened the deadline for every member of every role.
        if not write_access_file(request, timestamp(leaves['expiresAt']), now, output, registration):
            return unknown('worker_not_current')
    return result


if __name__ == '__main__':
    try:
        output = registration = None
        suggest_order = sys.argv[1:] == ['--suggest-rank-order']
        if len(sys.argv) in (3, 5) and sys.argv[1] == '--access-file' and not sys.argv[2].startswith('-'):
            output = Path(sys.argv[2])
            if len(sys.argv) == 5:
                if sys.argv[3] != '--registration' or sys.argv[4] not in ('cuda-pointer', 'dmabuf'):
                    raise ValueError('invalid registration option')
                registration = sys.argv[4]
        elif len(sys.argv) != 1 and not suggest_order:
            raise ValueError('invalid invocation')
        request = read_input(sys.stdin.buffer)
        result = check(request, datetime.now(timezone.utc), output, registration, suggest_order)
    except OSError:
        result = unknown('access_file_unavailable')
    except (AttributeError, KeyError, IndexError, TypeError, ValueError, OverflowError, RecursionError):
        print('invalid Pod group input', file=sys.stderr)
        sys.exit(2)
    print(json.dumps(result))
    sys.exit(0 if result['status'] == 'aligned' else 1)
