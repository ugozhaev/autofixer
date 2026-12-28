# Spec Delta: control-api-and-interfaces

## ADDED Requirements

### Requirement: Runtime model switching across Control API, UI, MCP, and Telegram
The Control API, MCP adapter, Web UI / Telegram Mini App, Herdr mod, and Telegram bot SHALL allow operators to inspect catalog tiers and set or reset live global and per-project model overrides (`GET/POST /api/v1/models`, `POST /api/v1/projects/{id}/models`, `/model`, MCP tools `autofixer_list_models` and `autofixer_set_models`) without restarting services.

#### Scenario: Operator switches global worker model to a strong tier via API or UI
- **WHEN** an authenticated `control` request posts `{"worker": "strong-tier"}` to `/api/v1/models`
- **THEN** the override is persisted in SQLite `runtime_flags`, immediately returned by `GET /api/v1/models`, emitted over SSE, and used by the next worker run without restart.

#### Scenario: Operator resets project override to inherit global defaults
- **WHEN** an authenticated `control` request posts `{"reset": true}` to `/api/v1/projects/{project_id}/models`
- **THEN** the per-project override is cleared and the project immediately inherits the global override or `models.toml [defaults]`.
