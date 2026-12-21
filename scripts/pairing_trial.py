"""Fixed-port experiments. Never offer a nonlocal choice as job advice."""

import re

from locality_plan import attested_nccl_settings, trial_plan, valid_grant
from nccl_channels import NCCL_VERSION
from rail_evidence import (check_grants, compare_at, current_pods, fingerprint, grants_in_scope,
                           local_grant, placement_id)
from trial_profile import MODES, Withheld, check_plan, require


def pairing_launch_id(plans):
    # Order by experimental role, not by a request array or the MPI hostfile.
    # Each digest includes the whole cohort fingerprint, arm and fixed rail.
    focus, peer = sorted(plans.values(), key=lambda p: not p['pairing']['focus'])
    require(focus['pairing']['focus'] and not peer['pairing']['focus'], 'mixed_pairing_design')
    return fingerprint(focus) + ':' + fingerprint(peer)


def check_launch_id(plan, value):
    require(re.fullmatch('[0-9a-f]{64}:[0-9a-f]{64}', value), 'wrong_pairing_launch')
    focus, peer = value.split(':')
    require(focus != peer and fingerprint(plan) == (focus if plan['pairing']['focus'] else peer),
            'wrong_pairing_launch')


def shared_port_eligibility(workers, rail):
    # A relay has one NIC-local GPU, not two direct paths. Check every
    # endpoint without deriving a smaller request or a generic HCA filter.
    for worker in workers:
        grant, devices = worker['grant'], worker['pciMap']['devices']
        require(valid_grant(grant, devices) and len(grant['gpuPCI']) == 2 and len(grant['nicPCI']) == 1,
                'unverified_pairing_grant')
        nic = devices[grant['nicPCI'][0]]
        require(nic['ports'][0]['rail'] == rail and
                sum(devices[p]['localityGroup'] == nic['localityGroup'] for p in grant['gpuPCI']) == 1,
                'no_paired_relay')
    return {'status': 'candidate'}


def fixed_port_plans(request, mode, now):
    """Check both workers together, even for a file sent to just one of them."""
    spec, rails, workers = request['pairing'], request['requiredRails'], request['workers']
    policy = MODES[mode]
    require(policy.fixed_port and len(workers) == 2 and (len(rails) == 2 or policy.pxn and len(rails) == 1)
            and set(spec) == {'focusPodUID', 'rail'} and spec['rail'] in rails, 'invalid_pairing_design')
    result = compare_at(request, now)
    if result['status'] != 'match':
        raise Withheld(result.get('reason', 'different_required_leaves'), status=result['status'])
    grants = [w['grant'] for w in workers]
    eligibility = shared_port_eligibility(workers, rails[0]) if len(rails) == 1 else trial_plan(workers, rails)
    approved = check_grants(request, result, eligibility, now)
    require(approved['status'] == 'candidate' and grants_in_scope(request, grants) and current_pods(workers)
            and spec['focusPodUID'] in {g['podUID'] for g in grants}, 'unverified_pairing_grant')
    require(all(len(g['gpuPCI']) == 2 and len(g['nicPCI']) == len(rails) and g['nccl'].get('crossNicUnset') is True
                and attested_nccl_settings(g) == (NCCL_VERSION, 2) for g in grants), 'unmatched_pairing_controls')
    if policy.pxn:
        require(all(g.get('cudaPeerAccessVerified') is True and g['nccl'].get('pxnUnset') is True
                    for g in grants), 'unverified_pxn_controls')
    rail = rails.index(spec['rail'])
    link_rate = workers[0]['pciMap']['devices'][grants[0]['nicPCI'][0]]['ports'][0].get('rate')
    common = dict(schema=1, mode=mode, expiresAt=result['expiresAt'], cohort=fingerprint(request),
                  placement=placement_id(request), crossNic=2, linkRate=link_rate)
    if policy.pxn:
        counters = [g.get('nvlinkCountersVerified', False) for g in grants]
        require(all(type(v) is bool for v in counters) and counters[0] == counters[1], 'unverified_nvlink_scope')
        common['nvlinkCounters'] = counters[0]
    plans = {}
    for worker in workers:
        grant = worker['grant']
        local = local_grant(worker, rails)
        port, = (n['port'] for n in local['nics'].values() if n['rail'] == rail)
        pairing = dict(focus=spec['focusPodUID'] == grant['podUID'], railIndex=rail, gpuOrder=grant['gpuPCI'])
        plan = dict(common, **local, hcaFilter='=' + port, pairing=pairing)
        check_plan(plan, mode, plan['target'], policy.fixed_ranks, worker['pciMap'], now)
        plans[worker['instance']] = plan
    return plans
