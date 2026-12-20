# AGENTS.md

## Agent skills

### Issue tracker

Use GitHub Issues in `MartinForReal/azure-gpu-communication-optimizer`.
See [docs/agents/issue-tracker.md](docs/agents/issue-tracker.md).

### Triage labels

Use the five canonical triage labels.
See [docs/agents/triage-labels.md](docs/agents/triage-labels.md).

### Domain docs

Use a single domain context with `GLOSSARY.md` and `docs/adr/`.
See [docs/agents/domain.md](docs/agents/domain.md).

## Engineering principles

- Prefer integration with existing Kubernetes and GPU ecosystem components
  over duplicating their responsibilities.
- Distinguish observed topology from inferred topology.
- Never represent missing topology information as verified.
- Preserve backward compatibility unless explicitly approved.
- Distinguish source-code validation, hardware validation, and measured
  performance improvements.
- Keep optional integrations independently configurable.

## Public repository boundary

- Use publicly available sources and reproducible evidence.
- Never publish confidential information, internal links, private infrastructure
  identifiers, or unpublished roadmaps.
- Clearly distinguish community functionality from officially supported
  Azure or AKS functionality.
