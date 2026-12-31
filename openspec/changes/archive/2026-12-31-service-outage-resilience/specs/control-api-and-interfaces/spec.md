# Delta for control-api-and-interfaces

## ADDED Requirements

### Requirement: Operator visibility for infrastructure-deferred tasks and delivery retries
The Control Service API (`/api/v1/tasks`, `/api/v1/tasks/{project_id}/{task_key}`), Web UI, and Herdr desktop mod SHALL present infrastructure-deferred runs and pending delivery/post-merge retries clearly without misclassifying them as broken tasks requiring manual intervention.

#### Scenario: Infrastructure-deferred run displays as queued with plain outage reason
- **WHEN** a task's latest run has `status = "deferred_infra"` and `internal_tasks.stage = "ready"`
- **THEN** `resolve_effective_task_state` and `canonical_task_status` report `effective_status = "ready"`, `simple_status = "ready"`, `status_group = "queued"`, and `status_reason = "Ожидает сервис / VPN"` (never `needs_attention`)

#### Scenario: Deferred post-merge check surfaces clearly in delivery_status and UIs
- **WHEN** a merged run has a `post_merge_check` event with `state = "deferred"` and no failed prod check
- **THEN** `delivery_status.post_merge.status` is `"deferred"`, `delivery_status.badge` reflects waiting for the monitoring service (e.g. `"Прод ⏳ (сервис)"` with `badge_tone = "attention"`), and it is NOT counted as a prod regression failure in `count_post_merge_checks`

#### Scenario: Pending auto-merge after transient timeout surfaces retry state
- **WHEN** a `published` run passed `stage_verify` and had a transient `auto_merge` failure waiting for supervisor retry
- **THEN** `delivery_status.merge.status` is `"retrying"` and `delivery_status.badge` shows `"Ждёт автомерджа"` (tone `"attention"`) instead of a permanent failure badge
