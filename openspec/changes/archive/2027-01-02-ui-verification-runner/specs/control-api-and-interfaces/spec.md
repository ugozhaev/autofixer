## ADDED Requirements

### Requirement: UI verification telemetry and screenshot surfacing in Control API, UI, and Telegram
The Control API, delivery status builder, Web UI, Herdr mod, and Telegram notifier SHALL surface browser UI verification state (`delivery_status.ui_verify`: `passed`, `failed`, `deferred`, `auth_expired`, `skipped`, `pending`, `none`) with concise badges (`UI ✓`, `UI ✗`, `UI ⏳`, `UI 🔑`), safe authenticated screenshot retrieval (`GET /api/v1/runs/{run_id}/ui-artifacts/{filename}` with `read` scope), and Telegram screenshot delivery on UI failures.

#### Scenario: Delivery status reflects UI verification pass, failure, and expired auth states
- **WHEN** a run has `ui_stage_verify` or `ui_post_merge` events in SQLite
- **THEN** `GET /api/v1/tasks` and `GET /api/v1/tasks/{project_id}/{task_key}` populate `delivery_status.ui_verify` with status, summary, screenshots list, and phase (`staging` or `prod`), rendering `UI ✓`, `UI ✗`, `UI ⏳`, or `UI 🔑` in Web UI and Herdr without distorting server `post_merge_stats` failure counts

#### Scenario: Authorized client fetches a UI verification screenshot artifact
- **WHEN** a `read`-scoped client requests `GET /api/v1/runs/{run_id}/ui-artifacts/{filename}` for a verified PNG/JPEG/WebP file inside `<state_dir>/ui-artifacts/<run_id>/`
- **THEN** the HTTP server serves the image with matching `Content-Type` (`image/png`, `image/jpeg`, or `image/webp`) and rejects traversal, symlinks, non-image extensions, or unauthenticated requests with HTTP `400`/`401`/`404`

#### Scenario: Telegram alert attaches failure screenshot when available
- **WHEN** a post-merge UI verification fails and produces a verified screenshot inside `<state_dir>/ui-artifacts/<run_id>/`
- **THEN** the Telegram notifier sends the screenshot via `sendPhoto` with the concise failure caption (falling back to text `sendMessage` if photo upload fails)
