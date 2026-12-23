"""Read one checked NDv5 stdout report from NVIDIA/nccl-tests v2.22.0."""

from dataclasses import dataclass
import io
import math
import re


_REVISION = '826b3e67e00e479cba37196806a5e310bf1adb20'
PEER_BYTES = 16 << 20
PEER_TEST = 'alltoallv_perf'
_VERSION = re.compile(r'# nccl-tests version 2\.22\.0 \(([0-9a-f]{7,40})\) '
                      r'nccl-headers=(2\d{4}) nccl-library=(2\d{4})')
_RANK = re.compile(r'# Rank (\d+) Group 0 Pid ([1-9]\d{0,9}) on ([\w.-]+) device ([0-7]) '
                   r'\[([0-9a-f]{4}:[0-9a-f]{2}:[01][0-9a-f])\] [\w .()+/-]+')
# util.cu prints int64 wrong-element counts with %g, exponential above six digits.
_WRONG = re.compile(r'0|[1-9]\d{0,5}|[1-9](?:\.\d{1,5})?e\+(?:0[6-9]|1[0-8])')
_FAILURE = re.compile(r'\.\. ([\w.-]+ pid [1-9]\d{0,9}): Test failure (?:\S*[/\\])?common\.cu:1530')


@dataclass(frozen=True, repr=False)
class RankProcess:
    """Private join keys, never part of the operator's summary."""

    host: str
    pid: int
    cuda: int


def _require(condition):
    if not condition:
        raise ValueError('invalid nccl-tests stdout')


def _lines(text):
    _require(isinstance(text, str) and len(text) <= 1 << 20)
    for line in io.StringIO(text):
        _require(len(line) <= 2048 and re.fullmatch(r'[\t -~]*\r?\n', line))
        yield ' '.join(line.split())


def _expect(lines, *expected):
    for line in expected:
        _require(next(lines, None) == line)


def _devices(lines):
    gpus, processes = {}, {}
    seen = set()
    while (line := next(lines, '')) != '#':
        rank = _RANK.fullmatch(line)
        # MPI_Gather prints the global ranks in order, starting at zero.
        _require(rank and rank[1] == str(len(gpus)))
        processes[len(gpus)] = RankProcess(rank[3], int(rank[2]), int(rank[4]))
        device = (rank[3].lower(), rank[5])
        _require(device not in seen)
        seen.add(device)
        # CUDA reports only domain:bus:device. Function zero is NDv5-specific.
        gpus[len(gpus)] = rank[5] + '.0'
    _require(gpus)
    return gpus, processes


def _metric(word, *, zero=False, allow_zero=False):
    # AllReduce's bus factor 2*(n-1)/n vanishes for a single rank.
    if zero:
        _require(word in ('0', '0.00'))
        return 0.0
    # Validate before converting: float's exception can include the raw token.
    _require(re.fullmatch(r'\d+(?:\.\d+)?(?:e[+-]?\d+)?', word))
    value = float(word)
    _require(math.isfinite(value) and (value >= 0 if allow_zero else value > 0))
    return value


def _mode(fields, ranks):
    time, alg, bus, wrong = fields
    _require(_WRONG.fullmatch(wrong))
    return _metric(time), _metric(alg), _metric(bus, zero=ranks == 1), wrong == '0'


def _rows(lines, ranks):
    rows = []
    correct = True
    for mib in (16, 64, 256, 1024):
        size = mib << 20
        fields = next(lines, '').split()
        _require(len(fields) == 13 and fields[:5] == [str(size), str(size // 4), 'float', 'sum', '-1'])
        time, alg, bus, ok = _mode(fields[5:9], ranks)
        itime, ialg, ibus, iok = _mode(fields[9:], ranks)
        correct = correct and ok and iok
        rows.append(dict(bytes=size, timeUs=time, algBw=alg, busBw=bus,
                         inPlaceTimeUs=itime, inPlaceAlgBw=ialg, inPlaceBusBw=ibus))
    return rows, correct


def _peer_row(lines, _ranks):
    # alltoallv.cu sets paramcount to zero for file mode, even with
    # nonzero traffic. In-place is not checked and busbw uses a dense factor.
    fields = next(lines, '').split()
    _require(len(fields) == 13 and fields[:5] == [str(PEER_BYTES), '0', 'uint8', 'none', '-1'])
    for field in fields[6:8] + fields[9:12]:
        _metric(field, allow_zero=True)
    _require(fields[12] == 'N/A' and _WRONG.fullmatch(fields[8]))
    return [dict(bytes=PEER_BYTES, timeUs=_metric(fields[5]))], fields[8] == '0'


def _footer(lines, ranks, benchmark):
    bounds = re.fullmatch(r'# Out of bounds values : (0|[1-9]\d{0,9}) (OK|FAILED)', next(lines, ''))
    avg = re.fullmatch(r'# Avg bus bandwidth : (\S+)(?: (OK|FAILED))?', next(lines, ''))
    _require(bounds and avg)
    _metric(avg[1], zero=ranks == 1, allow_zero=benchmark == PEER_TEST)
    _expect(lines, '#', '# Collective test concluded: ' + benchmark, '#')
    # writeErrors() prints a blank line or a diagnostic after finalizeFooter().
    status = next(lines, None)
    _require(status is not None and (not status or status.startswith('# error: ')))
    ok = not status and bounds[1] == '0' and bounds[2] == 'OK' and avg[2] != 'FAILED'
    failures = set()
    for line in lines:  # TESTCHECK(result) on failing MPI processes
        trace = _FAILURE.fullmatch(line)
        _require(trace and len(failures) < ranks and trace[1] not in failures)
        failures.add(trace[1])
    return ok and not failures


def _preamble(lines, benchmark):
    version = _VERSION.fullmatch(next(lines, ''))
    _require(version and _REVISION.startswith(version[1]))
    # NCCL 2.9+ uses major * 10000 + minor * 100 + patch.
    code = int(version[3])
    _require(int(version[2]) >= 20900 and code >= 20900)
    if benchmark == PEER_TEST:
        _require(version[2] == version[3] == '23207')
    maximum = PEER_BYTES if benchmark == PEER_TEST else 1073741824
    _expect(lines, '# Collective test starting: ' + benchmark,
            f'# nThread 1 nGpus 1 minBytes 16777216 maxBytes {maximum} step: 4(factor) '
            'warmup iters: 5 iters: 20 agg iters: 1 validation: 1 graph: 0 unalign: 0',
            '#', '# Using devices')
    return int(version[2]), code


def check_startup_failure(rank, stdout, stderr, exit_code, *, peer=False):
    """Validate the pinned two-rank negative control. Never a benchmark result."""
    _require(type(rank) is int and rank in (0, 1) and type(exit_code) is int and exit_code in (2, 5))
    lines = _lines(stdout)
    if rank == 0:
        _require(_preamble(lines, PEER_TEST if peer else 'all_reduce_perf') == (23207, 23207))
    # nccl-tests src/common.h:91-111 and src/util.cu:781-790.
    if exit_code == 2:  # testCudaError at cudaGetDeviceCount
        failure = re.fullmatch(r"([\w.-]+): Test CUDA failure (?:\S*[/\\])?util\.cu:781 "
                               r"'(?:CUDA driver version is insufficient for CUDA runtime version|"
                               r"no CUDA-capable device is detected)'", next(lines, ''))
        _require(failure and not stderr)
    else:  # testNotImplemented: driver present but no visible device
        _require(stderr == f'Invalid number of GPUs: {rank + 1} requested but only 0 were found.\n'
                           'Please check the number of processes and GPUs per process.\n')
    trace = _FAILURE.fullmatch(next(lines, ''))
    _require(trace and next(lines, None) is None)
    if exit_code == 2:
        _require(trace[1].split()[0] == failure[1])


def parse_results(text: str, *, peer=False) -> dict:
    """Parse unstripped stdout. A completed failure is a result, not a parse error."""
    lines = _lines(text)
    benchmark, read_rows = (PEER_TEST, _peer_row) if peer else ('all_reduce_perf', _rows)
    _, code = _preamble(lines, benchmark)
    nccl = f'{code // 10000}.{code // 100 % 100}.{code % 100}'
    gpus, processes = _devices(lines)
    _expect(lines, '# out-of-place in-place',
            '# size count type redop root time algbw busbw #wrong time algbw busbw #wrong',
            '# (B) (elements) (us) (GB/s) (GB/s) (us) (GB/s) (GB/s)')
    rows, correct = read_rows(lines, len(gpus))
    footer_ok = _footer(lines, len(gpus), benchmark)
    return {'nccl': nccl, 'gpus': gpus, 'processes': processes, 'rows': rows, 'correct': correct and footer_ok}
