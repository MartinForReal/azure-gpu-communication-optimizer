# Paired AKS GPU performance replay

Run [`scripts/compare-runs.py`](../scripts/compare-runs.py) with Python 3.10+ to
screen baseline A against one candidate B offline. It implements a coarse subset
of the [public proposal](https://github.com/MartinForReal/azure-gpu-communication-optimizer/issues/6#issuecomment-7861747104)
and complements the [rail comparison plan](rail-comparison.md). It neither queries
AKS nor changes a policy. A synthetic pass checks the replay logic, not the hardware.

[Inspect the NCCL trial](nccl-trial.md#3-inspect-the-evidence-offline) separately.
It measures per-size collective time and checks path evidence. Only the job
submitter can supply the original submission clock and full retry history.
Do not drop an unsuccessful or incomplete capture from the workload ledger.

## Prepare one input per load condition

Pair comparable submissions: same workload and correctness check, equivalent
nodes and offered load, one matched block per array entry. Replay normal and
constrained load separately. Use the same terminal deadline policy on both arms
and include all blocks, even when either arm fails to produce a correct result.

Pipe one JSON object into stdin: at most 16 MiB including whitespace, with 1 to
10,000 entries in `pairs`. Older inputs without the required scope, attestation,
and block IDs are rejected. Example:

```json
{
  "elapsed_scope": "submission_through_verification",
  "matched_independent": true,
  "pairs": [
    {
      "block_id": "4e47951bc67e47fc845d6cdf8163919e",
      "a": {"elapsed_ms": 1000, "attempts": ["correct"], "fabric_escape": false, "stale_match": false},
      "b": {"elapsed_ms": 1120, "attempts": ["failed", "correct"], "fabric_escape": false, "stale_match": false}
    }
  ]
}
```

- **`elapsed_scope`** must be `submission_through_verification`. It declares the
  same end-to-end clock for both arms, as defined under `elapsed_ms` below.
- **`matched_independent`** must be the JSON boolean `true`. The producer attests
  that A and B were matched within each block and that the blocks are independent
  under the stated load condition. The replay checks the declaration, not the
  experimental design. Leave the input unscreened if you cannot attest to it.
- **`block_id`**: one distinct opaque token per block, encoded as 32 lowercase
  hexadecimal characters. Generate a random token for each genuine block and
  retain it across exports to catch repeated rows. The replay never echoes tokens.
  Renaming a copied row does not make it an independent block; unique tokens
  alone do not prove independence, and independent blocks can have equal timings.
- **`elapsed_ms`**: integer from 1 through 1,000,000,000,000. Measure wall time
  from the original submission through completion of correctness verification,
  or through terminal failure/deadline if there is no correct result. Include
  queueing, startup/rendezvous, useful work, failed attempts, retry gaps and
  recovery; never substitute just GPU execution time.
- **`attempts`**: ordered, nonempty list of `correct`, `incorrect`, `failed`, or
  `timeout`. The last entry is the terminal outcome; `correct` must be last
  and means the result passed the workload's independent correctness check.
  Include timeout and failure attempts even if a later retry succeeds.
- **`fabric_escape`**, **`stale_match`**: required booleans. Mark an escape from
  the authorized fabric scope or a stale topology/evidence match anywhere in
  the submission, including recovery. False means checked and absent, not
  unknown. Resolve unknown evidence before using the replay to screen a candidate.

Send only these fields. Extra or duplicate fields, duplicate block IDs,
malformed JSON, and invalid values are rejected. Do not send job IDs, hostnames,
raw device identifiers, logs, or artifact contents.

## Read the report

Stdout contains one JSON object. Each arm reports terminal `outcomes`, all
`attempt_outcomes` (including terminal attempts), counts of submissions with
each safety flag, median correct-result time, and nearest-rank p95 (sorted
position `ceil(0.95 * n)`, 1-based). If any submission on an arm has no correct
result, that arm's time statistics and both paired statistics are `null`.
The outcome counts still include every submission. The replay does not discard
failed pairs or pretend the deadline was a successful result.

The paired effect is the median of within-block `B - A` milliseconds, not the
difference of arm medians. The [binomial order-statistic interval](https://nvlpubs.nist.gov/nistpubs/TechnicalNotes/NIST.TN.2119.pdf#page=40)
sorts these differences and picks the largest 1-based rank `k` with
`P(Binomial(n, 0.5) <= k - 1) <= 0.025`. Its endpoints are positions `k` and
`n - k + 1` (10th and 21st for 30 pairs). This is deterministic, uses no
resampling, and has at least 95% coverage for the population median under
independent, identically distributed matched blocks; ties can make it more
conservative. Fewer than six complete pairs give a `null` interval.

| Exit | Report | Meaning |
| --- | --- | --- |
| 0 | `coarse_screen_pass` | At least 30 pairs, correct terminal results throughout, B median at least 5% lower, upper paired interval bound below zero, B p95 at most 5% higher, no increase in either failed or timed-out attempts in any block, and no safety veto. |
| 1 | `diagnostic_only` | A valid comparison did not meet one or more screen conditions. See `reasons`. |
| 1 | `blocked_unsafe` | Either arm had an incorrect result, fabric escape, or stale match. A later correct result does not clear this veto. |
| 2 | `{"error":"invalid_input"}` | Invalid input; no input text or identifiers are echoed. |

A reduction in retries in one block cannot offset an increase in another.
Either a failed-attempt or a timeout increase in any block yields
`attempt_failure_regression`, even when both arms have identical aggregate counts.

Thirty matched blocks is a pilot floor, not a power calculation. This replay
cannot verify the pairing, independence, workload correctness, safety flags,
fallback provenance, GPU hours or fabric behavior. It gives no p95 interval or
tail-risk guarantee. Use fresh, powered measurements with matched-route and
fallback evidence before drawing a measured conclusion; a pass never promotes
the candidate or authorizes a default change.

## Synthetic demo: faster work, slower result

From the repository root, run:

```sh
python -B -c "import json; r=lambda ms: dict(elapsed_ms=ms, attempts=['correct'], fabric_escape=False, stale_match=False); pairs=[dict(block_id=format(i,'032x'), a=r(1000), b=r(1100+i)) for i in range(30)]; print(json.dumps(dict(elapsed_scope='submission_through_verification', matched_independent=True, pairs=pairs)))" | python -B scripts/compare-runs.py
```

A spends 100 ms queueing, 100 ms starting, and 800 ms executing. B executes in
500 ms, but queues for 500–529 ms with the same startup. Observed replay output
(selected fields):

```json
{
  "kind": "offline_coarse_screen",
  "status": "diagnostic_only",
  "pairs": 30,
  "a": {"median_ms": 1000.0, "p95_ms": 1000},
  "b": {"median_ms": 1114.5, "p95_ms": 1128},
  "paired_median_delta_ms": 114.5,
  "paired_ci95_ms": [109, 120],
  "reasons": ["median_gain_below_5_percent", "p95_regression_above_5_percent", "paired_interval_not_below_zero"]
}
```

The demo exits **1**. Change `1100+i` to `800+i` for a synthetic exit **0** with
interval `[-191, -180]` ms; it is still not a measured win.
