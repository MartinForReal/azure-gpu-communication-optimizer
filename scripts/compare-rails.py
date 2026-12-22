"""Compare operator-supplied IB leaves across a fixed set of worker rails."""

import argparse
from datetime import datetime, timezone
import json
import os
import sys

from locality_plan import attested_nccl_settings, trial_plan
from nccl_channels import GDR_OVERRIDES, NCCL_VERSION, PXN_OVERRIDES
from rail_evidence import check_grants, compare_at, current_pods, fingerprint, local_grant, placement_id
from trial_input import read_input, worker_target
from trial_profile import MODES, Withheld, check_plan, timestamp


def suggest(request, result, options):
    if result['status'] != 'match':
        return {'status': 'withheld', 'reason': 'no_verified_match'}
    workers = request['workers']
    plan = trial_plan(workers, request['requiredRails'], tag_rails=options.suggest_rail_ids,
                      require_reduction=options.require_reduction)
    return check_grants(request, result, plan, datetime.now(timezone.utc))


def select_worker(request, result):
    plan = result['trial']
    target = worker_target()
    if (plan['status'] != 'candidate' or 'NCCL_IB_HCA' in os.environ
            or target['workload'] != request['workload']
            or datetime.now(timezone.utc) >= timestamp(result['expiresAt'])
            or not current_pods(request['workers'])):
        return None
    for worker, advice in zip(request['workers'], plan['workers'], strict=True):
        if worker['instance'] == target['instance'] and worker['grant']['podUID'] == target['podUID']:
            return worker, advice
    return None


def arm_filter(advice, arm):
    return advice['hcaFilter'] if arm == 'candidate' else advice.get('controlHcaFilter')


def fixed_port_output(request, mode, shared):
    from pairing_trial import fixed_port_plans, pairing_launch_id
    plans = fixed_port_plans(request, mode, datetime.now(timezone.utc))
    overrides = {'NCCL_IB_HCA', 'NCCL_CROSS_NIC', 'NCCL_TESTS_DEVICE'}
    if MODES[mode].pxn:
        overrides |= PXN_OVERRIDES | GDR_OVERRIDES
    if not overrides.isdisjoint(os.environ):
        raise Withheld('transport_override')
    now = datetime.now(timezone.utc)
    if any(now >= timestamp(p['expiresAt']) for p in plans.values()):
        raise Withheld('expired_allocation')
    if shared:
        return pairing_launch_id(plans)
    identity = worker_target()
    plan = plans.get(identity['instance'])
    if not plan or plan['target'] != identity:
        raise Withheld('unverified_target')
    return json.dumps(plan)


def worker_plan(request, result, target, mode):
    # Send just this target's grant to the benchmark. Keep peer records and
    # fabric inventory at the operator. A digest detects mixed input snapshots.
    settings = {attested_nccl_settings(w['grant']) for w in request['workers']}
    if len(request['workers']) != 2 or len(settings) != 1 or None in settings:
        sys.exit('benchmark plan withheld')
    version, cross_nic = settings.pop()
    if version != NCCL_VERSION:
        sys.exit('benchmark plan withheld')
    policy = MODES[mode]
    if policy.compare_cross_nic:
        # Equal leaves by rail do not imply equally wired workers. Reserve this
        # experiment for a symmetric layout and an untouched default policy.
        workers = request['workers']
        if (cross_nic != 2 or 'NCCL_CROSS_NIC' in os.environ
                or any(w['grant']['nccl'].get('crossNicUnset') is not True for w in workers)
                or len({w['pciMap']['railProfile'] for w in workers}) != 1):
            sys.exit('cross-NIC plan withheld')
        cross_nic = policy.cross_nic
    common = dict(schema=1, crossNic=cross_nic, mode=mode, expiresAt=result['expiresAt'],
                  cohort=fingerprint(request), placement=placement_id(request))
    # Do not distribute a partial plan if even an extra granted port on a peer
    # would fail the worker's benchmark preflight on the *same* evidence.
    plans = {}
    try:
        for worker, advice in zip(request['workers'], result['trial']['workers'], strict=True):
            local = local_grant(worker, request['requiredRails'])
            hca = advice['hcaFilter'] if policy.compare_cross_nic else arm_filter(advice, policy.arm)
            plan = dict(common, **local, hcaFilter=hca)
            check_plan(plan, mode, plan['target'], len(plan['gpus']), worker['pciMap'], datetime.now(timezone.utc))
            plans[worker['instance']] = plan
    except (Withheld, KeyError, ValueError, TypeError, AttributeError, OverflowError):
        sys.exit('benchmark plan withheld')
    return plans[target[0]['instance']]


class TrialParser(argparse.ArgumentParser):
    def error(self, message):
        # argparse includes the offending argument in its default error.
        self.exit(2, 'invalid comparison options; see --help\n')


if __name__ == '__main__':
    parser = TrialParser(description=__doc__)
    trial = parser.add_mutually_exclusive_group()
    trial.add_argument('--placement-pairs', action='store_true',
                       help='compare two matched pairs across four workers; no launch plan or HCA filter')
    trial.add_argument('--suggest-hcas', action='store_true',
                       help='limit a verified trial to GPU-local allocated HCAs')
    trial.add_argument('--suggest-rail-ids', action='store_true',
                       help='compare identical HCAs with and without explicit NCCL rail IDs')
    trial.add_argument('--compare-cross-nic', action='store_true',
                       help='plan 2 vs 0 on the same ports of aligned workers; requires --worker-plan')
    trial.add_argument('--fixed-port-pairing', action='store_true',
                       help='hold both IB ports fixed and change one GPU; use --worker-plan or --launch-id')
    trial.add_argument('--test-pxn', action='store_true',
                       help='plan the two-rank PXN test; requires --worker-plan ARM or --launch-id ARM')
    parser.add_argument('--require-reduction', action='store_true',
                        help='with --suggest-hcas, withhold unchanged active grant sets')
    output = parser.add_mutually_exclusive_group()
    output.add_argument('--worker-filter', action='append', choices=('control', 'candidate'),
                        help='emit only the exact HCA value for the target workload, machine and Pod UID')
    output.add_argument('--worker-plan', action='append', choices=('control', 'candidate'),
                        help='emit a private short-lived plan for one benchmark worker')
    output.add_argument('--launch-id', action='append', choices=('control', 'candidate'),
                        help='print both plan fingerprints for a shared fixed-port launch')
    args = parser.parse_args()
    if args.fixed_port_pairing or args.test_pxn:
        selection = args.worker_plan or args.launch_id
        if not selection or len(selection) != 1 or args.require_reduction:
            if args.test_pxn:
                parser.exit(2, '--test-pxn requires --launch-id ARM or --worker-plan ARM (control or candidate)\n')
            parser.error('pairing requires a single worker plan or launch ID')
        try:
            mode = ('pxn-' if args.test_pxn else 'pairing-') + selection[0]
            print(fixed_port_output(read_input(sys.stdin.buffer), mode, bool(args.launch_id)))
        except Withheld as error:
            sys.exit(json.dumps({'status': error.status, 'reason': str(error)}))
        except (AttributeError, KeyError, IndexError, TypeError, ValueError, OverflowError, RecursionError):
            parser.exit(2, 'invalid pairing input\n')
        sys.exit(0)
    if args.launch_id:
        parser.error('launch IDs are for fixed-port pairing only')
    if args.compare_cross_nic and not args.worker_plan:
        parser.error('cross-NIC comparisons require a worker plan')
    selection = args.worker_filter or args.worker_plan
    experiment = ('cross' if args.compare_cross_nic else 'rail' if args.suggest_rail_ids
                  else 'prune' if args.suggest_hcas else None)
    if selection:
        if len(selection) != 1 or not experiment:
            parser.error('select exactly one arm and trial mode')
        if args.worker_filter == ['control'] and not args.suggest_rail_ids:
            parser.error('HCA pruning uses the unmodified workload as control')
        if args.suggest_hcas:
            args.require_reduction = True
    if args.require_reduction and not args.suggest_hcas:
        parser.error('--require-reduction requires --suggest-hcas')
    try:
        request = read_input(sys.stdin.buffer)
        result = compare_at(request, datetime.now(timezone.utc), placement=args.placement_pairs,
                            diagnostic_only=not selection and not args.placement_pairs)
        if args.placement_pairs:
            result.setdefault('placement', {'status': 'withheld', 'reason': 'no_verified_leaves'})
        if experiment:
            result['trial'] = suggest(request, result, args)
    except (AttributeError, KeyError, TypeError, ValueError, OverflowError, RecursionError):
        print('invalid comparison input', file=sys.stderr)
        sys.exit(2)
    if selection:
        target = select_worker(request, result)
        if not target:
            sys.exit('worker filter withheld')
        if args.worker_filter:
            print(arm_filter(target[1], selection[0]))
        else:
            print(json.dumps(worker_plan(request, result, target, experiment + '-' + selection[0])))
    else:
        print(json.dumps(result))
