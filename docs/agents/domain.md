# Domain documentation

## Domain layout

This repository uses a single bounded context. Paths are relative to the
repository root.

- `GLOSSARY.md`: canonical domain terminology.
- `docs/adr/`: architecture decision records (ADRs).
- [SPEC.md](../../SPEC.md): current technical specification.
- [VALIDATION.md](../../VALIDATION.md): validation evidence.

## Before exploring

Read `GLOSSARY.md` and the ADRs relevant to the area you are exploring.
If they do not exist, proceed silently. Do not create placeholders. Use
`/domain-modeling` to record terms and decisions as they are resolved.

## Vocabulary

Use canonical glossary terms in documentation, issue titles, tests, and
architecture discussions. Identify conflicting or ambiguous terminology
before introducing new concepts. Keep domain definitions separate from
implementation details.

## Architecture decisions

Record significant, difficult-to-reverse decisions involving real architectural
trade-offs. Use sequential filenames such as `docs/adr/0001-decision-title.md`.

Explain the context, decision, and rationale. Include alternatives considered
and consequences when relevant. Explicitly flag proposals that contradict an
existing ADR, naming the record and explaining the conflict.

## Evidence

Distinguish documented platform contracts, source-code observations, hardware
measurements, inferred behavior, and proposed functionality. Do not present
inferred behavior as a platform guarantee.
