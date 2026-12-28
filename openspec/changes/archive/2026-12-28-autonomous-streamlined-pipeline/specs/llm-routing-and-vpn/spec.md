# Spec Delta: llm-routing-and-vpn

## MODIFIED Requirements

### Requirement: Per-project model routing and complexity-based escalation
`models.toml` SHALL support an optional `[defaults]` table (`worker`, `reviewer`, `reviewer_fallback`, `fast`) inherited by project profiles. Profiles SHALL support a single reliable `worker` model (alongside `reviewer` and optional `fast`) while remaining backwards-compatible with legacy `low`/`medium`/`high`/`planner`/`triage` fields. `ModelRouter` SHALL resolve live SQLite runtime overrides (per-project -> global -> profile -> catalog defaults) without service restarts.

#### Scenario: Simple bug escalates only after cheaper tier fails
- **WHEN** a legacy project profile defines distinct `low`/`medium`/`high` tiers without an explicit `worker` tier and `escalation = true`
- **THEN** attempt 1 runs on the starting complexity tier and subsequent attempts escalate up the ladder while recording provider, model, tokens, and cost.

#### Scenario: Single reliable worker model runs directly without weak-tier retries
- **WHEN** a project inherits or configures `worker` (via `models.toml [defaults]`, profile `[models]`, or live runtime override)
- **THEN** execution uses that reliable `worker` tier directly on attempt 1 without cycling through weaker tiers.

#### Scenario: Live runtime model switch takes effect immediately
- **WHEN** an operator sets a global or per-project runtime override changing `worker` or `reviewer` to another tier from `models.toml`
- **THEN** the next LLM invocation uses the overridden tier immediately without editing TOML files or restarting services, and clearing the override reverts immediately.

#### Scenario: Unknown tier in runtime override is rejected fail-closed
- **WHEN** a runtime model override requests a tier name that does not exist in `models.toml`
- **THEN** the Control API rejects the request with HTTP 400 and leaves existing overrides unchanged.
