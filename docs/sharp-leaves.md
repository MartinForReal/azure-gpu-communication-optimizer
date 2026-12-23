# Add SHARP leaves to a private rail comparison

**Shadow only.** This [offline adapter](../scripts/sharp-leaves.py) fills missing
`workers[].evidence.ports[].leaf` values. It does not query the fabric, discover
rails, authorize placement, change a workload or measure performance.

The operator must attest that **one complete, authorized snapshot** covers the
declared authority, generation, fabric, worker instances and observation windows.
Verify that its GUIDs identify these IB ports and each switch name uniquely
identifies their first network switch in this scope. The rows cannot establish
source trust, age or scope. Do not combine captures, filter out unfamiliar rows
or use host-level ToRset lists. If uncertain, withhold the comparison.

Start with the [private comparison request](rail-comparison.md#input-contract).
Keep both inputs, the output and all linkage between them operator-only, out of
logs, source control and worker plans. Pipe the private result directly to the
comparison, without saving another copy. Use Bash with `pipefail`:

```sh
set -o pipefail
python3 -B scripts/sharp-leaves.py --topology topology.txt < request.json |
  python3 -B scripts/compare-rails.py
```

The adapter requires matching scope IDs, distinct workers and ordered guest
and evidence timestamps. Each reported device kind must agree with its NDv5
PCI address, including unrequested adapters. GPUs must omit `ports`.
Supply each requested rail once per worker. Every listed evidence port,
including any extra rail, must match the guest IB PCI address, integer port 1,
rail and canonical 16-digit lowercase port GUID.
Each needs exactly one membership, even if `leaf` is already present (it must
agree exactly). A missing field is not the same as an empty or null leaf.

Success writes only the augmented UTF-8 JSON request (unique keys, 16 MiB
maximum on input and output, including the final output newline). No grants
or timestamps are added or changed.
Invalid arguments, file or data: exit 2, generic stderr, empty stdout.
**Still run the comparison** and inspect its status and expiry: conversion
does not verify freshness, the full profile, link health or eligibility.

## Supported snapshot

[Azure's `torset-tool` source](https://github.com/Azure/azhpc-images/blob/ebb526f434ad2005d2c9dd192da60dcf300ee012/components/torset-tool/torset-tool.py#L49-L90)
shows `ibstat` port GUIDs, omitted leading zeros and comma-separated SHARP
membership rows. We use the rows, not its first match per host. This is a
narrow subset, not a general SHARP parser or a guarantee of tenant access.

- Regular UTF-8 file, at most 1 MiB. Only `SwitchName=ID Nodes=GUID[,GUID...]`
  rows with one literal space, LF or CRLF, optional final newline. No headers,
  comments, blank lines, extra fields or other whitespace.
- One row per case-sensitive opaque ID, copied verbatim. Use 1–128 ASCII letters,
  digits, `.`, `_` or `-`, starting alphanumeric. `unknown`, `none` and `null`
  in any case are not IDs.
- Each GUID is `0x` plus 1–16 hex digits (either case), nonzero. Leading zeros
  do not distinguish GUIDs. Duplicate memberships anywhere invalidate the file.
  Unrequested members are validated but not copied into the request.

## Synthetic replay

From the repo root with Python 3.10+, run
`python3 -B -m unittest discover -s test -p 'test_sharp_leaves.py'`.
This runs both CLIs without an agent. With fresh synthetic evidence the
comparison matches and `--suggest-hcas` yields a candidate. Expire just one
worker's evidence and conversion still succeeds, but the comparison returns
`unknown` and withholds the trial.

For a full example on Linux with a [built agent](../README.md#build-and-inspect),
remove the simulated leaves **only from the fixture** and compare all eight rails:

```sh
umask 077
d=$(mktemp -d)
cat > "$d/topology.txt" <<'EOF'
SwitchName=L0 Nodes=0x6c,0xcf
SwitchName=L1 Nodes=0x6b,0xd0
SwitchName=L2 Nodes=0x6a,0xce
SwitchName=L3 Nodes=0x69,0xcd
SwitchName=L4 Nodes=0x68,0xcc
SwitchName=L5 Nodes=0x67,0xcb
SwitchName=L6 Nodes=0x66,0xca
SwitchName=L7 Nodes=0x65,0xc9
EOF
python3 -B test/verify-reporting.py bin/agent --example |
python3 -B -c 'import json, sys
r = json.load(sys.stdin)
r["requiredRails"] = [f"r{i}" for i in range(8)]
for worker in r["workers"]:
    for port in worker["evidence"]["ports"]:
        del port["leaf"]
json.dump(r, sys.stdout)' |
python3 -B scripts/sharp-leaves.py --topology "$d/topology.txt" > "$d/private.json" &&
python3 -B scripts/compare-rails.py < "$d/private.json"
```

Expect `match` despite swapped wiring on the first two rails. Omit `,0xc9`
and rerun to see conversion fail rather than report a partial match.
