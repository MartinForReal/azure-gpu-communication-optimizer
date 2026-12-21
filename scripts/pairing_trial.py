"""An isolated two-rail crossover. Never offer a nonlocal choice as job advice."""

from locality_plan import attested_nccl_settings, trial_plan
from nccl_channels import NCCL_VERSION
from rail_evidence import (check_grants, compare_at, current_pods, fingerprint, grants_in_scope,
                           local_grant, placement_id)
from trial_profile import MODES, check_plan, require


def pairing_plans(request, mode, now):
    """Check both workers together, even for a file sent to just one of them."""
    spec, rails, workers = request['pairing'], request['requiredRails'], request['workers']
    require(MODES[mode].pairing and len(workers) == len(rails) == 2
            and set(spec) == {'focusPodUID', 'rail'} and spec['rail'] in rails, 'invalid_pairing_design')
    result = compare_at(request, now)
    require(result['status'] == 'match', 'unverified_placement')
    grants = [w['grant'] for w in workers]
    approved = check_grants(request, result, trial_plan(workers, rails), now)
    require(approved['status'] == 'candidate' and grants_in_scope(request, grants) and current_pods(workers)
            and spec['focusPodUID'] in {g['podUID'] for g in grants}, 'unverified_pairing_grant')
    require(all(len(g['gpuPCI']) == len(g['nicPCI']) == 2 and g['nccl'].get('crossNicUnset') is True
                and attested_nccl_settings(g) == (NCCL_VERSION, 2) for g in grants), 'unmatched_pairing_controls')
    rail = rails.index(spec['rail'])
    link_rate = workers[0]['pciMap']['devices'][grants[0]['nicPCI'][0]]['ports'][0].get('rate')
    common = dict(schema=1, mode=mode, expiresAt=result['expiresAt'], cohort=fingerprint(request),
                  placement=placement_id(request), crossNic=2, linkRate=link_rate)
    plans = {}
    for worker in workers:
        grant = worker['grant']
        local = local_grant(worker, rails)
        port, = (n['port'] for n in local['nics'].values() if n['rail'] == rail)
        pairing = dict(focus=spec['focusPodUID'] == grant['podUID'], railIndex=rail, gpuOrder=grant['gpuPCI'])
        plan = dict(common, **local, hcaFilter='=' + port, pairing=pairing)
        check_plan(plan, mode, plan['target'], 1, worker['pciMap'], now)
        plans[worker['instance']] = plan
    return plans
