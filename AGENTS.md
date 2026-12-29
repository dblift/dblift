# DBLift coding agent guidance

Follow [CONTRIBUTING.md](CONTRIBUTING.md) for tests, quality checks, and independent review.

## Ponytail ultra

Coding agents must use Ponytail ultra for implementation and review. Question unnecessary scope, trace affected callers and tests, and choose the smallest complete change. Reuse the existing owner or pattern and skip speculative features, configuration, dependencies, and abstractions. Preserve validation, security, data-loss protections, accessibility, and behavior outside the requested change. Verify the affected behavior and report relevant gaps or risks. Follow these rules directly if the skill is unavailable.

For SQL-only migration PRs, follow the [DBLift migration skill](skills/dblift/SKILL.md).
