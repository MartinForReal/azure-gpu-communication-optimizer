"""Synthetic plain stdout from NVIDIA/nccl-tests v2.22.0 (826b3e6)."""

from pathlib import Path
import sys
import unittest

# Keep sample_output importable by standalone integration scripts in test/.
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
try:
    from nccl_results import check_startup_failure, parse_results
finally:
    sys.path.pop(0)


GPUS = ['000c:00:00.0', '000a:00:00.0', '000c:00:00.0', '000a:00:00.0']


def sample_output(gpus: list[str], nccl=23207, *, time_scale=1) -> str:
    """One synthetic host per global rank, with canonical function-zero BDFs."""
    # src/util.cu:729-747, 774-814, 879-897. CUDA prints no PCI function.
    lines = [
        f'# nccl-tests version 2.22.0 (826b3e6) nccl-headers=23207 nccl-library={nccl}',
        '# Collective test starting: all_reduce_perf',
        '# nThread 1 nGpus 1 minBytes 16777216 maxBytes 1073741824 step: 4(factor) '
        'warmup iters: 5 iters: 20 agg iters: 1 validation: 1 graph: 0 unalign: 0',
        '#', '# Using devices',
    ]
    for rank, gpu in enumerate(gpus):
        lines.append(f'#  Rank {rank:2} Group  0 Pid {1000 + rank:6} on worker-{rank:03} '
                     f'device  0 [{gpu.removesuffix(".0")}] NVIDIA H200')
    lines.extend([
        '#',
        '#                                                              out-of-place                       in-place',
        '#       size         count      type   redop    root     time   algbw   busbw  #wrong     time   algbw   busbw  #wrong',
        '#        (B)    (elements)                               (us)  (GB/s)  (GB/s)             (us)  (GB/s)  (GB/s)',
    ])
    # Invented times, bandwidth per src/all_reduce.cu:59-65; both modes per common.cu:943-948.
    factor = 2 * (len(gpus) - 1) / len(gpus) if gpus else 0
    total = 0
    for mib, out_us, in_us in ((16, 128, 160), (64, 448, 480), (256, 1664, 1728), (1024, 6400, 6528)):
        size = mib << 20
        line = f'{size:12}  {size // 4:12}     float     sum      -1'
        for us in (out_us, in_us):
            us *= time_scale
            alg = size / (1000 * us)
            bus = alg * factor
            total += bus
            line += f'  {us:7.2f}  {alg:6.2f}  {bus:6.2f}       0'
        lines.append(line)
    lines.extend(['# Out of bounds values : 0 OK', f'# Avg bus bandwidth    : {total / 8:g} ',
                  '#', '# Collective test concluded: all_reduce_perf', '#', '', ''])
    return '\n'.join(lines)


class NcclResults(unittest.TestCase):
    def assert_invalid_edits(self, edits):
        text = sample_output(GPUS)
        for old, new in edits:
            with self.subTest(old=old, new=new):
                self.assertIn(old, text)
                with self.assertRaises(ValueError):
                    parse_results(text.replace(old, new, 1))

    def test_reports_the_runtime_library_not_the_build_headers(self):
        self.assertEqual(parse_results(sample_output(GPUS, nccl=23004))['nccl'], '2.30.4')

    def test_requires_the_pinned_tests_and_a_runtime_version(self):
        self.assert_invalid_edits([
            ('2.22.0', '2.21.0'), ('826b3e6', '826b3e6-dirty'), ('826b3e6', '826b3e60'),
            ('nccl-headers=23207 ', ''), ('nccl-library=23207', ''),
            ('nccl-library=23207', 'nccl-library=00000'), ('nccl-library=23207', 'nccl-library=2.32.7'),
        ])

    def test_requires_the_exact_checked_all_reduce_configuration(self):
        self.assert_invalid_edits([
            ('starting: all_reduce_perf', 'starting: reduce_perf'), ('nThread 1', 'nThread 2'),
            ('nGpus 1', 'nGpus 8'), ('minBytes 16777216', 'minBytes 16'),
            ('maxBytes 1073741824', 'maxBytes 16777216'), ('4(factor)', '4(bytes)'),
            ('warmup iters: 5', 'warmup iters: 1'), ('iters: 20', 'iters: 1'),
            ('agg iters: 1', 'agg iters: 2'), ('validation: 1', 'validation: 0'),
            ('graph: 0', 'graph: 1'), ('unalign: 0', 'unalign: 1'), ('# Using devices\n', ''),
        ])

    def test_maps_global_ranks_not_cuda_ordinals_and_allows_bdf_reuse_across_hosts(self):
        text = sample_output(GPUS).replace('worker-001 device  0', 'worker-000 device  1')
        self.assertEqual(parse_results(text)['gpus'], {
            0: '000c:00:00.0', 1: '000a:00:00.0', 2: '000c:00:00.0', 3: '000a:00:00.0',
        })

    def test_requires_one_ordered_unsplit_rank_per_host_gpu(self):
        with self.assertRaises(ValueError):
            parse_results(sample_output([]))
        self.assert_invalid_edits([
            ('Rank  1', 'Rank  0'), ('Rank  0', 'Rank  9'), ('Group  0', 'Group  1'),
            ('worker-002', 'worker-000'), ('Pid   1000', 'Pid 0'), ('device  0', 'device  8'),
            ('000c:00:00', '000c:00:00.1'), ('000c:00:00', '000c:00:20'),
            ('000c:00:00', '00:00'), ('NVIDIA H200', ''),
        ])

    def test_requires_both_modes_with_measured_time_units_and_check_columns(self):
        self.assert_invalid_edits([
            ('out-of-place', 'in-place'), ('in-place', 'in-place (+ per-iteration)'),
            ('time', 'cputime'), ('#wrong', ''), ('#wrong\n', '#wrong timestamp\n'),
            ('(us)', '(ms)'), ('(GB/s)', '(MB/s)'),
        ])

    def test_preserves_each_sizes_out_of_place_and_in_place_measurements(self):
        rows = parse_results(sample_output(GPUS))['rows']
        self.assertEqual([r['bytes'] for r in rows], [16777216, 67108864, 268435456, 1073741824])
        self.assertEqual(rows[0], {
            'bytes': 16777216, 'timeUs': 128, 'algBw': 131.07, 'busBw': 196.61,
            'inPlaceTimeUs': 160, 'inPlaceAlgBw': 104.86, 'inPlaceBusBw': 157.29,
        })

    def test_requires_exactly_the_ordered_float_sum_sweep(self):
        row = next(line for line in sample_output(GPUS).splitlines() if ' float ' in line)
        self.assert_invalid_edits([
            (row, row + '\n' + row), (row + '\n', ''), ('67108864', '16777216'),
            ('4194304', '4194303'), ('float', 'half'), ('sum', 'avg'), ('-1', '0'),
            (row, row + ' extra'), (row, ' '.join(row.split()[:9])),
        ])

    def test_requires_finite_positive_measurements_for_both_modes(self):
        self.assert_invalid_edits([
            ('128.00', 'NaN'), ('131.07', '1e309'), ('196.61', '-1'), ('128.00', '0.00'),
            ('160.00', 'inf'), ('104.86', '1_00'), ('157.29', '0.00'),
        ])

    def test_bus_bandwidth_is_zero_for_exactly_one_rank(self):
        text = sample_output(['000c:00:00.0'])
        report = parse_results(text)
        self.assertEqual(report['nccl'], '2.32.7')
        self.assertEqual(report['rows'][0]['busBw'], 0)
        with self.assertRaises(ValueError):
            parse_results(text.replace('  0.00 ', '  2.00 ', 1))

    def test_any_nonzero_wrong_counter_overrides_an_ok_summary(self):
        text = sample_output(GPUS)
        self.assertIs(parse_results(text)['correct'], True)
        for old, new in [('196.61       0', '196.61       1'), ('157.29       0', '157.29  4.1943e+06')]:
            with self.subTest(counter=new):
                self.assertIs(parse_results(text.replace(old, new, 1))['correct'], False)

    def test_unchecked_or_invalid_counts_are_not_completed_failures(self):
        self.assert_invalid_edits([
            ('196.61       0', '196.61 N/A'), ('157.29       0', '157.29 N/A'),
            ('157.29       0', '157.29'), ('157.29       0', '157.29 -1'),
            ('157.29       0', '157.29 0.5'), ('157.29       0', '157.29 NaN'),
            ('196.61       0   160.00  104.86  157.29       0', '196.61 1 160.00 104.86 157.29 N/A'),
        ])

    def test_reports_summary_failures_even_with_zero_row_counters(self):
        text = sample_output(GPUS)
        for old, new in [('0 OK', '1 FAILED'), ('0 OK', '0 FAILED'), ('0 OK', '1 OK'),
                         ('220.21 ', '220.21 FAILED')]:
            with self.subTest(summary=new):
                self.assertIs(parse_results(text.replace(old, new))['correct'], False)
        self.assertIs(parse_results(text.replace('220.21 ', '220.21 OK'))['correct'], True)

    def test_explicit_terminal_errors_fail_without_revealing_diagnostics(self):
        text = sample_output(GPUS)
        for failed in (text[:-1] + '# error: synthetic-detail\n',
                       text + ' .. worker-000 pid 1000: Test failure common.cu:1530\n'):
            result = parse_results(failed)
            self.assertIs(result['correct'], False)
            self.assertEqual(set(result), {'nccl', 'gpus', 'processes', 'rows', 'correct'})
            self.assertNotIn('synthetic-detail', repr(result))
            self.assertNotIn('worker-000', repr(result))
        with self.assertRaises(ValueError) as exc:
            parse_results(text.replace('128.00', 'synthetic-detail'))
        self.assertNotIn('synthetic-detail', str(exc.exception))

    def test_requires_a_complete_numeric_summary_and_clean_end_even_on_failure(self):
        end = '# Collective test concluded: all_reduce_perf\n#\n\n'
        self.assert_invalid_edits([
            ('220.21', 'NaN'), ('220.21', '1e+999'), ('220.21', ''), ('220.21', '220.21 SKIPPED'),
            ('0 OK', 'OK'), ('0 OK', '0'), ('0 OK', 'N/A OK'),
            ('# Out of bounds values : 0 OK\n', ''), ('# Avg bus bandwidth    : 220.21 \n', ''),
            (end, ''), (end, end[:-3]), (end, end + 'unexpected'), (end, end + sample_output(GPUS)),
            ('concluded: all_reduce_perf', 'concluded: reduce_perf'),
        ])
        with self.assertRaises(ValueError):
            parse_results(sample_output(GPUS).replace('0 OK', '1 FAILED').removesuffix(end))

    def test_only_bounded_plain_stdout_is_accepted(self):
        text = sample_output(GPUS)
        for bad in (text + '\n' * (1 << 20), ' ' * 2048 + text, text.replace('  0', '\v0'),
                    text.replace('23207', '2320\uff17'), '', None, text.encode(), '{"env":[]}'):
            with self.assertRaises(ValueError):
                parse_results(bad)
        self.assertEqual(parse_results(text.replace('\n', '\r\n')), parse_results(text))

    def test_truncation_must_not_hide_the_last_nccl_error(self):
        # writeErrors emits a blank line on success, or an error after the final '#'.
        prefix = sample_output(GPUS)[:-1]
        for suffix in ('', '# error: clipped', '\n\n'):
            with self.assertRaises(ValueError):
                parse_results(prefix + suffix)

    def test_only_one_terminal_failure_per_mpi_process(self):
        trace = ' .. worker-000 pid 1000: Test failure common.cu:1530\n'
        with self.assertRaises(ValueError):
            parse_results(sample_output(GPUS) + trace * 2)


class NativeStartup(unittest.TestCase):
    # src/util.cu:728-790, src/common.h:91-111, src/common.cu:1530.
    banner = sample_output(GPUS).split('# Using devices')[0] + '# Using devices\n'
    error = "worker: Test CUDA failure util.cu:781 'CUDA driver version is insufficient for CUDA runtime version'\n"
    trace = ' .. worker pid 37: Test failure common.cu:1530\n'

    def test_requires_matching_cuda_exit_and_a_single_rank_zero_banner(self):
        failure = self.error + self.trace
        check_startup_failure(0, self.banner + failure, '', 2)
        check_startup_failure(1, failure, '', 2)
        for rank, text, code in [(0, self.banner + failure, -11), (0, self.banner + failure, 5),
                                 (0, self.banner * 2 + failure, 2), (1, self.banner + failure, 2),
                                 (0, self.banner.replace('23207', '23004') + failure, 2),
                                 (1, failure + 'aborted\n', 2), (1, 'not a real ' + failure, 2),
                                 (1, self.error, 2), (1, failure, 0)]:
            with self.subTest(rank=rank, code=code), self.assertRaises(ValueError):
                check_startup_failure(rank, text, '', code)
        with self.assertRaises(ValueError):
            parse_results(self.banner + failure)

    def test_driver_with_zero_visible_devices_reports_a_different_failure(self):
        message = ('Invalid number of GPUs: 2 requested but only 0 were found.\n'
                   'Please check the number of processes and GPUs per process.\n')
        check_startup_failure(1, self.trace, message, 5)
        check_startup_failure(0, self.banner + self.trace, message.replace('2 requested', '1 requested'), 5)
        for code, error in ((2, message), (5, message.replace('0 were', '1 were')), (5, message + 'crash\n')):
            with self.assertRaises(ValueError):
                check_startup_failure(1, self.trace, error, code)
