# Testing, updates and releases

## Before pushing

Use a clean Linux checkout, Go (CI pins 1.27.4), PowerShell 7.3+, Helm (CI
pins 4.3.2), Python 3.10+, Docker and actionlint.

```sh
gofmt -l ./*.go ./cmd/agco-access  # expect no output
go mod tidy -diff
go vet ./...
go test -race -shuffle=on -cover ./...
pwsh -NoProfile -File test/verify-optional-admission.ps1
python3 scripts/check-docs.py
actionlint
```

[CI](../.github/workflows/ci.yml) also checks a static Linux build, runs a
disposable CPU-only kind API server and rehearses OCI publication on a
loopback registry. It installs the pulled chart, checks policy transitions and
uses the image executable in the [containerd test](../VALIDATION.md#containerd-cdi-ordering).
It never pushes to GHCR. The Markdown check validates
local file targets, not remote URLs or anchors. See [validation](../VALIDATION.md)
for local NRI tests and [the pilot](aks-infiniband-pilot.md) for hardware gates.

### When changing rail evidence or GPU pairing

Follow [the acceptance matrix](rail-comparison.md#offline-replay) against a
fresh Linux build. Exercise the JSON command through the reporting fixture,
not imported comparison helpers. For each new failure mode keep a negative
case and a neighboring valid control. Redact identifiers even on parse errors.
When changing an NCCL trial, distinguish a smaller allowed port set from a
change to rail identity. Keep the swapped-wiring and all-eight-granted controls.
For worker-specific output, reverse the worker list, then replace only a Pod
UID: the same target must keep its value after the reorder and receive no
value after replacement. A replay verifies evidence handling; use the [hardware pilot](aks-infiniband-pilot.md)
for performance claims.

For placement changes, replay [the four-worker case](rail-comparison.md#compare-worker-placement).
Require two matching pairs, four disjoint comparisons and no worker filters.
Change one leaf or replace just one Pod and check that no pair list survives.
Run `python3 -B test/verify-placement.py bin/agent` for the six archived
captures. Preserve the live expiry and fixed-pair gates. For [split nodes](pod-groups.md),
run `python3 -B test/verify-pod-groups.py bin/agent`. Swap valid grants between
roles without changing a single GPU-to-NIC pair; the checker must flag it.
For rank-order changes, test a three-cycle, not just a swap. Keep a mixed
rail-set mismatch and an expired peer in another role as negative controls.
Rehearse the [native order check](../VALIDATION.md#worker-access) and the
[point-to-point model](../VALIDATION.md#peer-rank-order) separately.
For [GPU selection](pairing-trial.md), run `python3 -B test/verify-pairing.py bin/agent`.
Keep one faster and one slower rail in the fixture. Check a valid worker with
the wrong CUDA ordinal and an idle spare port with unexplained traffic. Mix two
individually valid plans under one launch ID and withhold before launch. The
[native probe check](../VALIDATION.md#worker-access) must also run the crossover.
When changing what runs inside the worker, exercise the [three delivery checks](../VALIDATION.md#worker-access).
Keep the version-only smoke test distinct from a real rank invocation. Start
the worker before supplying its assignment; otherwise access checks can
depend on the same file they are needed to produce.
For [registration](memory-registration.md), require agreement between the
operator, launcher and helper reply. Run the optional symbol controls and
the cleanup failures. Confirm that the ordinary probe still starts without
the newer DMA-BUF interfaces. A registration result is not a transfer test.
For device constraints, run the [gate-off and gate-on scheduler cases](../VALIDATION.md#scheduler-validation);
test each request alone so the other selector cannot mask a missing guard.
For the full-node request, keep seven eligible IB endpoints plus a shareable
device and an alias. Confirm the original worker waits for the eighth, then
check disjoint assignments in the separate split-worker run.

When changing NFD hints, run `python3 -B test/verify-leaf-group.py bin/agent`
with the fresh Linux build. For [peer preference changes](peer-placement.md),
exercise scheduling and fallback separately from NFD discovery. A field on
a node, a bound Pod and an active rail require different evidence.

### When changing the benchmark, NCCL version or capture format

Run [the rank rehearsal](nccl-trial.md#rehearse-before-reserving-gpus) as well as
Python test discovery. Pin fixture changes to the producer's output, including
its final lines. Exercise a nonlocal send with a local receive, a reset counter
and a job that exits cleanly but reports wrong values. Swap only the result
file, then change just a remote GPU ordinal in a coherent fixture: neither can
qualify. Rehearse both matching inputs and a changed generation. A complete diagnostic is
not a clean pair. For cross-NIC work, keep aligned and swapped layouts as
separate controls. Check a channel permutation that preserves the rank's port
set. For each [A/B exclusion](nccl-trial.md#can-i-compare-these-runs), test
`pair` for a nonzero exit and no timing rows. Checking `inspect` for a null
rail summary alone misses false comparisons. For [XML delivery](nccl-trial.md#check-the-environment-that-reaches-each-rank),
drop the launcher's XML export and a required library path independently.
Check `check` and `run` on remote ranks; no capture may start in the wrong
arm. Keep ordinary XML A/B separate from `pair --delivery`. Changes to the graph model or
NCCL pin also need the [native CPU check](../VALIDATION.md#native-nccl-path-model).
For build, MPI or result-header changes, run the [native startup check](../VALIDATION.md#native-benchmark-startup)
on a CPU-only host. Test the [builder](../scripts/build-trial-benchmark.sh) and
parser pins together. Keep the serial-build and dirty-checkout negatives, even
when Git hides untracked files. A crash after a CUDA message must fail. Never put worker
captures or real identifiers in fixtures.

For [peer matrices](peer-matrix.md), run the [wrapper, native startup and
upstream dispatch checks](../VALIDATION.md#peer-matrix-and-cpu-dispatch).
Keep a rotation with at least four pairs: a two-pair swap cannot detect a
wrong inverse. Verify both ends of every peer direction and reject a volume
one byte below the timed payload in either direction. Delete **both** ends of
one channel while another still joins the same peers. For the [optional rail
join](peer-matrix.md#4-did-the-selected-ports-belong-to-the-same-rail), keep
the same logs and reverse only the operator's wiring on one machine. Check
the relay's send rail, not the origin's paired rail. Never reuse a matrix
result as an AllReduce or rail-placement comparison.

For [host counters](host-counters.md), run `python3 -B test/verify-host-counters.py bin/agent`.
Keep the restricted worker view and full synthetic host tree separate.
Distinguish missing files from all reads failing in the real PCI reader.
Expose the same idle outsider to both arms before changing its traffic.
Shift a whole interval down by one counter unit without changing its delta.
The single observation is plausible; the comparison must fail.

For [PXN](pxn-trial.md), run `python3 -B test/verify-pxn.py bin/agent`. Change
the device index in the proxy's enumeration without changing the set of ports.
Reject a timing comparison when the selected connector or local transport
changes. Run [the native counter test](../VALIDATION.md#nvlink-counter-rehearsal)
with the optional reader and the ordinary access tests without it.

### Check the agent and examples separately

1. Run [local diagnostics](../VALIDATION.md#local-diagnostics) and `python3 test/verify-reporting.py bin/agent` with the built binary.
2. [Chart verification](../test/verify-chart.sh) checks the exact template
   with a server-side dry run. This tests API acceptance only.
3. For example changes, run the separate [scheduler test](../VALIDATION.md#scheduler-validation).
   Preserve both negative controls. A grant does not establish device preparation.
4. For inference changes, check the [native UCX consumer](../VALIDATION.md#ucx-selection)
   and the final CDI-created process environment separately. Never infer a
   process-wide binding from a NIXL-only setting.

## Maintenance

The [project site](https://martinforreal.github.io/azure-gpu-communication-optimizer/)
is plain HTML, CSS and JavaScript. Preview it from the checkout with
`python3 -m http.server 8000 --bind 127.0.0.1 --directory site`. When featuring
a new release, update its tag, commands and validation links in
[index.html](../site/index.html) together. The [Pages workflow](../.github/workflows/pages.yml)
publishes only `site/` after changes to that folder or workflow on `main`.

- [Dependabot](../.github/dependabot.yml) checks Go modules, the Dockerfile
  and Actions weekly. Review diffs and tests; there is no auto-merge. Keep
  Docker and CI Go versions aligned. Review CLI downloads and checksums,
  kind and registry image digests and embedded XML provenance manually.
- [CodeQL quality](../.github/workflows/codeql-quality.yml) selects only Go
  duplicate-branch, duplicate-condition and dead-store queries. If supported
  and enabled for the repository, set the Actions variable
  `CODEQL_QUALITY_ENABLED` to `true` and run manually. Otherwise the job skips.
  A skip is not a successful analysis. Do not change visibility or billing.

## Binary release

1. Use an unused tag and a clean, reviewed `main` commit whose push CI passed.
   Confirm the exact remote commit and account.
2. Run `pwsh -NoProfile -File scripts/build-release.ps1 -Version v0.1.0-alpha.1`.
   The script does not publish, refuses an existing output directory, and
   writes six files to `bin/release/v0.1.0-alpha.1/`.
3. On Linux run `sha256sum -c SHA256SUMS` there, inspect `build.json`, check
   `readelf -l agco-linux-amd64` for **no** INTERP or DYNAMIC segments and
   verify `--version` and `--profile` as in [the binary guide](agentbaker.md).
4. Attach all six files to a GitHub release targeting the exact commit. Mark
   experimental builds as prereleases, not latest. Include the commit, binary
   SHA-256, hardware validation limits and install guide. Download into a new
   directory and compare with original checksums. Do not move tags or replace
   released files. Review licensing before external redistribution.

## Docker and Helm release

[Release Docker image and Helm chart](../.github/workflows/release-packages.yml)
runs automatically for newly published stable GitHub releases, not source
pushes, drafts or binary prereleases. To publish a prerelease deliberately,
open Actions → Release Docker image and Helm chart → Run workflow, select
`main`, then enter the existing **published** tag, e.g. `v0.1.0-alpha.1`.
Use `vMAJOR.MINOR.PATCH` or a suffix like `-rc.1`. Dispatch publishes real
packages. Confirm both package versions are unused first. No `latest` tag.

The job checks that the Linux binary is already attached, the tag is on `main`
history and that SHA passed `main` push CI. Build the binary with the same Go
toolchain as the Dockerfile. The consumer job compares the published binary
and the image's `/agent` byte for byte. Only the publisher has package write access.
It strips `v` from package versions. For example, `v0.1.0` produces:

| Artifact | Reference |
| --- | --- |
| Linux amd64 | `ghcr.io/martinforreal/azure-gpu-communication-optimizer:0.1.0` |
| Helm OCI | `oci://ghcr.io/martinforreal/charts/azure-gpu-topology` with `--version 0.1.0` |

The [shared script](../scripts/publish-packages.sh) tests the pulled image by
digest, then [packages a copy](../scripts/package-chart.py) with that immutable
default, matching chart and app versions, and admission off. It pulls the
chart back and compares bytes. A separate job with read-only package access
pulls both artifacts on a fresh runner, compares the image tag to its digest,
checks every embedded SKU and installs the downloaded chart on a CPU-only
kind cluster. It verifies placement, admission, automatic injection and CDI
ordering at container creation, not GPU execution.
If only that job fails, rerun the failed job, not the successful publisher.
Record the digest and workflow URL. Confirm
visibility and read access for both packages; see [consumer instructions](user-guide.md#github-packages).

Publication is **not atomic**. If the chart fails after the image push, do not
advertise the pair. Inspect which assets exist, preserve the original digest,
and cut a new patch or prerelease rather than rerunning over a published tag.
Diagnose package write denials with the package owner. The workflow does not
grant outside access, install a chart, deploy to AKS or update AgentBaker.
