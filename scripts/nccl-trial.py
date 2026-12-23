"""Run one private NCCL benchmark rank or inspect a completed capture."""

import argparse
import json
from pathlib import Path
import subprocess
import sys

import peer_matrix
from trial_profile import MODES, Withheld
from trial_worker import run


class Parser(argparse.ArgumentParser):
    def error(self, message):
        self.exit(2, 'invalid benchmark options; see --help\n')


def main():
    parser = Parser(description=__doc__, allow_abbrev=False)
    actions = parser.add_subparsers(dest='action', required=True)
    preview = actions.add_parser('matrix', help='print one alltoallv byte matrix without launching', allow_abbrev=False)
    preview.add_argument('pattern', choices=peer_matrix.PATTERNS)
    preview.add_argument('--world', required=True, type=int, help='total GPU ranks, one per process')
    observer = actions.add_parser('sample', help='record a private operator-side IB counter snapshot', allow_abbrev=False)
    observer.add_argument('phase', choices=('before', 'after'))
    observer.add_argument('--sku', required=True, help='explicit NDv5 SKU')
    observer.add_argument('--agent', required=True, type=Path, help='trusted AGCO binary with --pci-map')
    observer.add_argument('--identity-dir', type=Path, help='independent workload, instance and podUID files')
    observer.add_argument('--output', required=True, type=Path, help='fresh private JSON file on the operator side')
    for command, desc in [('check', 'preflight without launching'), ('run', 'launch one benchmark rank')]:
        worker = actions.add_parser(command, help=desc, allow_abbrev=False)
        worker.add_argument('mode', choices=MODES)
        source = worker.add_mutually_exclusive_group(required=True)
        source.add_argument('--plan', type=Path, help='private short-lived worker plan')
        source.add_argument('--sku', help='explicit NDv5 SKU for baseline only')
        worker.add_argument('--identity-dir', type=Path, help='mounted workload, instance and podUID files')
        worker.add_argument('--expect-xml', action='append', choices=('absent', 'explicit', 'native'),
                            help='require the baseline XML input on each rank before launching')
        worker.add_argument('--peer-pattern', action='append', choices=peer_matrix.PATTERNS,
                            help='guarded baseline only: run a fixed alltoallv peer exchange instead of AllReduce')
        worker.add_argument('--peer-sha256', action='append',
                            help='required only with --peer-pattern: approved alltoallv_perf SHA-256')
        worker.add_argument('--check-libs', action='store_true',
                            help='check the trusted MPI benchmark dependencies with the x86-64 glibc loader')
        counters = worker.add_mutually_exclusive_group()
        counters.add_argument('--check-ports', action='store_true',
                              help='check two-worker IB port identities, rates and byte counters before launch')
        counters.add_argument('--host-counters', action='store_true',
                              help='guarded two-worker baseline only: expect counters only on the host')
        worker.add_argument('--output', type=Path, required=True, help='private, fresh directory for this attempt')
        worker.add_argument('--agent', type=Path, required=True, help='trusted AGCO binary with --pci-map')
        worker.add_argument('--access-probe', type=Path, help='trusted agco-access-probe for fixed-port trials')
        worker.add_argument('--nvlink-reader', type=Path, help='optional agco-nvlink reader for opted-in PXN trials')
        worker.add_argument('--launch-id', action='append', help='common launcher value for all fixed-port ranks')
        worker.add_argument('--binary', type=Path, required=True, help='trusted all_reduce_perf or peer alltoallv_perf')
    report = actions.add_parser('inspect', help='inspect one or two private worker captures offline', allow_abbrev=False)
    # Keep the former help prefixes without abbreviating the new counter source.
    report.add_argument('--h', '--he', '--hel', action='help', help=argparse.SUPPRESS)
    report.add_argument('workers', nargs='+', type=Path, help='one directory per worker in this run')
    report.add_argument('--host-counters', type=Path, action='append', metavar='DIR',
                        help='one private directory containing all four operator samples')
    comparison = actions.add_parser('pair', help='compare one matched control and candidate offline', allow_abbrev=False)
    comparison_type = comparison.add_mutually_exclusive_group()
    comparison_type.add_argument('--delivery', action='store_true',
                                 help='compare guarded explicit and native delivery of the same reference XML')
    comparison_type.add_argument('--peers', action='store_true',
                                 help='compare rotated and matched peer matrices on the same two workers')
    comparison.add_argument('--host-counters', nargs=2, type=Path, action='extend', metavar=('CONTROL', 'CANDIDATE'),
                            help='private operator sample directories for both arms, in that order')
    comparison.add_argument('--peer-cohorts', nargs=2, type=Path, action='extend', metavar=('ROTATED', 'MATCHED'),
                            help='with --peers only: verify both attempts against private rail and grant records')
    for arm in ('control', 'candidate'):
        comparison.add_argument('--' + arm, type=Path, nargs='+', required=True, help='one directory per worker')
    for name, count, description in [('placement', 6, 'compare worker placement'),
                                     ('pxn', 2, 'compare disabled and default PXN on one fixed rail'),
                                     ('pairing', 4, 'compare GPU locality with both ports fixed')]:
        block = actions.add_parser(name, help=description + ' offline', allow_abbrev=False)
        block.add_argument('block', type=Path, help=f'private directory with run-1 through run-{count}')
    args = parser.parse_args()
    offline = args.action in ('inspect', 'pair', 'placement', 'pairing', 'pxn')
    try:
        if args.action == 'matrix':
            sys.stdout.buffer.write(peer_matrix.matrix(args.pattern, args.world))
            return 0
        if args.action == 'sample':
            from host_counters import sample
            sample(args)
            return 0
        if offline:
            if args.action == 'placement':
                from placement_block import placement
                result = placement(args.block)
            elif args.action == 'pairing':
                from pairing_block import pairing
                result = pairing(args.block)
            elif args.action == 'pxn':
                from pxn_block import pxn
                result = pxn(args.block)
            else:
                from trial_report import inspect, pair
                result = (inspect(args.workers, host_dirs=args.host_counters) if args.action == 'inspect'
                          else pair(args.control, args.candidate, delivery=args.delivery, peers=args.peers,
                                    host_dirs=args.host_counters, peer_cohorts=args.peer_cohorts))
            print(json.dumps(result, allow_nan=False))
            return int(result['status'] != 'observed')
        return run(args)
    except Withheld as exc:
        if offline:
            print(json.dumps({'status': 'incomplete', 'reasons': [str(exc)]}))
            return 1
        sys.exit(f'benchmark withheld: {exc}')
    except (ValueError, TypeError, KeyError, AttributeError, OSError, OverflowError,
            RecursionError, subprocess.SubprocessError):
        if offline:
            print(json.dumps({'status': 'incomplete', 'reasons': ['invalid_capture']}))
            return 1
        sys.exit('benchmark withheld; check private worker inputs')


if __name__ == '__main__':
    sys.exit(main())
