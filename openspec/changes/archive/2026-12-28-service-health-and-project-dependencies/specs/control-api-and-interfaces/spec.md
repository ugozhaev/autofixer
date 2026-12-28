## ADDED Requirements

### Requirement: Cached external service availability monitoring and Control API exposure
The Control API SHALL expose `GET /api/v1/services` (`read` scope) and `POST /api/v1/services/check` (`control` scope, optional `project_id`), and enrich `GET /api/v1/status`, `GET /api/v1/projects`, and `GET /api/v1/projects/{project_id}` with cached read-only service health summaries (`ok`, `auth_error`, `unreachable`, `error`, `unknown`). Probes SHALL be derived dynamically from loaded profiles and runtime config without leaking tokens or blocking status reads.

#### Scenario: Auth failure on a tracker surfaces immediately as auth_error without leaking secrets
- **WHEN** a configured tracker endpoint responds with HTTP `401` (or lacks credentials) during a service check
- **THEN** `GET /api/v1/services` and `GET /api/v1/status` report that tracker with `status: "auth_error"` and a sanitized detail (such as `HTTP 401`), every project linked to that tracker includes the same `auth_error` entry in its `services` list, and no authorization token appears in the response

#### Scenario: Per-project linked services isolate project-specific dependencies
- **WHEN** `proj-a` configures a Vibe tracker, Bitbucket and Forgejo hosting, and an MCP server while `proj-b` configures only a GitHub tracker and Docker runner
- **THEN** `GET /api/v1/projects/proj-a` returns health entries for its Vibe tracker, Bitbucket, Forgejo, MCP server, and Docker runner, whereas `GET /api/v1/projects/proj-b` returns only its GitHub tracker and Docker runner

#### Scenario: Read-only token cannot trigger active service re-probe
- **WHEN** a client authenticated with a `read`-scoped token sends `POST /api/v1/services/check`
- **THEN** the API returns HTTP `403`, whereas a `control`-scoped client triggers a live re-check and receives the refreshed snapshot

### Requirement: Service status indicators in Herdr panel and Web UI
Both the Herdr desktop mod and the built-in Web UI SHALL display shared service availability indicators (including configured trackers and any degraded service) in the top panel header, compact linked-service status indicators on project cards, and a detailed linked-services section with a manual re-check button inside the project detail view.

#### Scenario: Operator inspects top-bar tracker availability and project linked services
- **WHEN** a tracker returns `auth_error` and a hosting provider returns `ok`
- **THEN** the Herdr panel and Web UI display the degraded tracker badge prominently in the top bar with explanatory tooltip and click-to-recheck, show per-project service dots on project cards, and list each linked service's status, detail, and latency in the project detail view
