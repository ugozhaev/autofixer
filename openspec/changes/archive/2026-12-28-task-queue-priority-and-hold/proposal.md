# Proposal: Per-Task Queue Priority Reordering and Execution Hold

## Why

Operators currently can only pause an entire project or the whole platform, and cannot reorder which queued `TO DO` task the worker picks next or exclude a specific task from autonomous execution. In addition, pending `TO DO` board tasks that have never run yet are not surfaced in the Tasks feed, making queue order opaque.

## What Changes

- **Persistent per-task queue controls & pending queue snapshot (`StateStore`):**
  - Add `task_queue_controls` table keyed by `(board_id, task_key)` (with optional `project_id`) storing integer `priority` (`-1000..1000`, higher runs first), `held` flag (`0`/`1` = exclude from autonomous execution), sanitized `reason`, `updated_by`, and `updated_at`.
  - Add `board_queue_items` table refreshed on every board poll to snapshot live pending `TO DO` tickets (including tasks with zero prior runs) so the entire upcoming queue is visible and controllable in the Tasks feed.
- **Worker queue ordering and zero-token hold skip (`autofixer/core/budgets.py`, `autofixer/cli.py`):**
  - Add `order_tasks_with_queue_controls(...)` that filters out `held = 1` tasks before classification or claiming (spending zero tokens) and sorts eligible tasks by `priority` descending, then fresh-first (`order_tasks_fresh_first`), preserving board/sprint order within each tier.
  - Wire this ordering into `_run_poll_cycle` before `TaskClassifier` and `claim_with_lease`.
- **Control API & MCP controls (`autofixer/control/service.py`, `http.py`, `mcp.py`):**
  - Surface pending `board_queue_items` (even with `attempts_count: 0`) alongside run-backed tasks in `GET /api/v1/tasks` and `GET /api/v1/tasks/{project_id}/{task_key}`, exposing `queue_priority`, `queue_position`, `held`, `hold_reason`, and `effective_status: "held"` (kept in the `queued` bucket below runnable queued items so held tasks stay easy to find and unhold without inflating `problem`).
  - Add `POST /api/v1/tasks/{project_id}/{task_key}/queue` (`control` scope, `Idempotency-Key`) supporting relative actions (`top`, `up`, `down`, `bottom`, `reset`, `hold`, `unhold`) or explicit `priority` / `held` / `reason`, plus matching MCP tool `autofixer_set_task_queue`.
- **Herdr mod & Web UI queue controls (`clients/herdr-mod/main.js`, `autofixer/control/web/app.js`):**
  - Show queue position (`#1`, `#2`, ...) and `не брать` badge on queued/held task cards and task detail.
  - Provide one-click queue controls with tooltips (**«В начало ⤒»**, **«↑ Выше»**, **«↓ Ниже»**, **«В конец ⤓»**, **«Не брать» / «Вернуть в очередь»**) in task detail (and quick buttons on queued cards).

## Capabilities

### New Capabilities

(None — extends existing `control-api-and-interfaces` capability.)

### Modified Capabilities

- `control-api-and-interfaces`: Add per-task queue priority reordering, per-task execution hold (`held`), pending board queue visibility in the Tasks feed, `POST /api/v1/tasks/{project_id}/{task_key}/queue`, and corresponding MCP/Herdr/Web UI controls.

## Impact

- **Backend:** `autofixer/observability/store.py`, `autofixer/core/budgets.py`, `autofixer/cli.py`, `autofixer/control/service.py`, `autofixer/control/http.py`, `autofixer/control/mcp.py`.
- **Clients:** `clients/herdr-mod/main.js` (and live copy), `autofixer/control/web/app.js`.
- **Security:** `control` scope required for all queue mutations; `reason` rejects secrets and redacts PII; holding/reordering never mutates tracker columns or weakens profile rules.
- **Out of scope / Deferred:** Drag-and-drop reordering in UI; cancelling an already mid-flight Docker candidate run when `hold` is toggled (holding stops any future claim/retry while letting the active run finish cleanly).
