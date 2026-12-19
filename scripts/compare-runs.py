"""Read one paired AKS GPU replay from stdin; emit an offline screen as JSON."""

from collections import Counter
import json
import re
from statistics import median
import sys

from trial_input import read_input


OUTCOMES = ("correct", "incorrect", "failed", "timeout")
MAX_PAIRS = 10_000


def require_fields(obj, *names):
    if not isinstance(obj, dict) or obj.keys() != set(names):
        raise ValueError


def read_pairs():
    data = read_input(sys.stdin.buffer)
    require_fields(data, "elapsed_scope", "matched_independent", "pairs")
    if (data["elapsed_scope"] != "submission_through_verification"
            or data["matched_independent"] is not True):
        raise ValueError
    pairs = data["pairs"]
    if not isinstance(pairs, list) or not 1 <= len(pairs) <= MAX_PAIRS:
        raise ValueError
    block_ids = set()
    for pair in pairs:
        require_fields(pair, "block_id", "a", "b")
        block_id = pair["block_id"]
        if (not isinstance(block_id, str) or not re.fullmatch(r"[0-9a-f]{32}", block_id)
                or block_id in block_ids):
            raise ValueError
        block_ids.add(block_id)
        for run in (pair["a"], pair["b"]):
            require_fields(run, "elapsed_ms", "attempts", "fabric_escape", "stale_match")
            elapsed, attempts = run["elapsed_ms"], run["attempts"]
            if type(elapsed) is not int or not 1 <= elapsed <= 10**12:
                raise ValueError
            if (not isinstance(attempts, list) or not attempts
                    or any(o not in OUTCOMES for o in attempts) or "correct" in attempts[:-1]):
                raise ValueError
            if any(type(run[field]) is not bool for field in ("fabric_escape", "stale_match")):
                raise ValueError
    return pairs


def timings(values):
    ordered = sorted(values)
    return {"median_ms": median(ordered),
            "p95_ms": ordered[(95 * len(ordered) + 99) // 100 - 1]}


def median_interval(ordered):
    # Find the narrowest symmetric order-statistic interval with >=95% coverage.
    n = len(ordered)
    denominator = 2**n
    tail, term, rank = 0, 1, 0
    while rank < n // 2 and 40 * (tail + term) <= denominator:
        tail += term
        rank += 1
        term = term * (n - rank + 1) // rank
    return [ordered[rank - 1], ordered[-rank]] if rank else None


def summarize(runs):
    final = Counter(run["attempts"][-1] for run in runs)
    attempts = Counter(outcome for run in runs for outcome in run["attempts"])
    stats = (timings([run["elapsed_ms"] for run in runs]) if final["correct"] == len(runs)
             else {"median_ms": None, "p95_ms": None})
    return {
        **stats,
        "outcomes": {outcome: final[outcome] for outcome in OUTCOMES},
        "attempt_outcomes": {outcome: attempts[outcome] for outcome in OUTCOMES},
        "fabric_escapes": sum(run["fabric_escape"] for run in runs),
        "stale_matches": sum(run["stale_match"] for run in runs),
    }


def screen(pairs):
    a_stats, b_stats = (summarize([pair[arm] for pair in pairs]) for arm in ("a", "b"))
    arms = (a_stats, b_stats)
    unsafe = []
    if any(arm["fabric_escapes"] for arm in arms):
        unsafe.append("fabric_escape")
    if any(arm["stale_matches"] for arm in arms):
        unsafe.append("stale_match")
    if any(arm["attempt_outcomes"]["incorrect"] for arm in arms):
        unsafe.append("incorrect_result")
    reasons = unsafe.copy()
    if len(pairs) < 30:
        reasons.append("too_few_pairs")
    if any(pair["b"]["attempts"].count(o) > pair["a"]["attempts"].count(o)
           for pair in pairs for o in ("failed", "timeout")):
        reasons.append("attempt_failure_regression")
    deltas, interval = [], None
    if any(arm["median_ms"] is None for arm in arms):
        reasons.append("missing_correct_result")
    else:
        deltas = sorted(pair["b"]["elapsed_ms"] - pair["a"]["elapsed_ms"] for pair in pairs)
        interval = median_interval(deltas)
        if 100 * b_stats["median_ms"] > 95 * a_stats["median_ms"]:
            reasons.append("median_gain_below_5_percent")
        if 100 * b_stats["p95_ms"] > 105 * a_stats["p95_ms"]:
            reasons.append("p95_regression_above_5_percent")
        if interval is None or interval[1] >= 0:
            reasons.append("paired_interval_not_below_zero")
    status = "blocked_unsafe" if unsafe else "diagnostic_only" if reasons else "coarse_screen_pass"
    return {
        "kind": "offline_coarse_screen",
        "status": status,
        "pairs": len(pairs), "a": a_stats, "b": b_stats,
        "paired_median_delta_ms": median(deltas) if deltas else None,
        "paired_ci95_ms": interval,
        "reasons": reasons,
    }


def main():
    try:
        pairs = read_pairs()
    except (ValueError, RecursionError):
        print('{"error":"invalid_input"}')
        return 2
    report = screen(pairs)
    print(json.dumps(report))
    return int(report["status"] != "coarse_screen_pass")


if __name__ == "__main__":
    sys.exit(main())
