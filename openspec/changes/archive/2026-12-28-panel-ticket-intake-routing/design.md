# Design

## Context

See `proposal.md` for motivation. Today:
- `autofixer/triage/classifier.py` (`TaskClassifier`) classifies a `Task` across candidate `ProjectProfile`s using `ModelRouter.invoke_triage`, returning `TriageDecision(project_id, work_type, complexity, confidence, rationale, needs_confirmation)`.
- `autofixer/triage/formalizer.py` (`TicketFormalizer`) formalizes raw text into `DraftTicket(title, description, work_type, labels, project_id)` for a known `ProjectProfile`.
- `autofixer/cli.py` builds `optional_router` and `intake_handler = make_intake_handler(profiles, unique_trackers, router=optional_router)` for both `control` and `telegram` services.
- `autofixer/control/web/` (`index.html`, `app.js`, `style.css`) serves both the desktop Web UI and the Telegram Mini App (`window.Telegram.WebApp`, `/api/v1/auth/telegram`, single-column mobile layout, `tgWebApp.BackButton`). Currently `+ Идея` calls `POST /api/v1/intake` with `create_ticket=false`.
- `clients/herdr-mod/main.js` has no top-level ticket/idea intake form.
- `autofixer/messengers/base.py` requires an explicit `project_id` for `/task <project> <text>`, saves private plain-text messages only to inbox, and drops to inbox on `/intake` without a channel rule or project ID.

## Goals / Non-Goals

**Goals:**
- Make analyzer-first routing (intent: `ticket` vs `idea` vs `ambiguous`, plus target `project_id`) the default everywhere so no operator needs to know `project_id` values.
- Share one Service API intake/routing pipeline (`ControlService.submit_intake` + `decide_approval`) across HTTP API, Web UI, Telegram Mini App, Herdr desktop mod, Telegram bot, and MCP.
- Guarantee zero silent misrouting: when intent or project is unclear, ask where to put it (specific project ticket vs idea inbox) via one-click controls.
- Always return and display a clear Russian action report (`ticket_created`, `saved_idea`, or `needs_clarification` → final outcome).
- Preserve all security invariants: reject raw secrets before any LLM/tracker call, redact PII, preserve token scopes (`intake` for submit/preview, `control` for routing approval).

**Non-Goals:**
- Splitting one intake message into multiple tickets across several projects.
- Binary file/image uploads during intake.
- Changing watched group channel matching rules (`channels.toml` continues to take precedence in watched group chats).

## Decisions

### 1. Enriched Project Summary & Intake Intent Classification in `TaskClassifier`
- **Choice**: Add a dedicated `classify_intake(text, candidate_profiles, *, run_id, ...)` method (and `IntakeClassification` dataclass) on `TaskClassifier` in `autofixer/triage/classifier.py`, reusing `ModelRouter.invoke_triage` and a shared helper `_build_projects_summary(candidate_profiles)`.
  - `_build_projects_summary` includes sanitized `id`, `mode`, `board_id`, `labels`, and per-repo alias plus a brief sanitized README heading/first paragraph (up to ~200 chars when locally readable; never reads `.env` or secret files).
  - `INTAKE_CLASSIFY_SCHEMA` returns `intent` (`"ticket" | "idea" | "ambiguous"`), `project_id`, `work_type` (`bug | feature | chore | research | needs_info | manual`), `complexity` (`low | medium | high`), `confidence` (`0.0..1.0`), and `rationale` (in Russian when operator profile `report_language == "ru"`).
  - Guidance in prompt: concrete bug reports, broken behavior, specific actionable tasks → `intent = "ticket"`; rough ideas, brainstorms, "может когда-нибудь", unformed wishes → `intent = "idea"`; unclear target project or unclear whether to ticket now → `intent = "ambiguous"` or low confidence (`< 0.75`).
- **Alternative**: Reusing `TRIAGE_SCHEMA` without `intent`. Rejected because existing `work_type` (`feature` vs `research`) cannot distinguish an actionable feature ticket from a raw brainstorm idea intended for the inbox.

### 2. Unified `submit_intake` + `make_intake_handler` Contract
- **Choice**: Extend `ControlService.submit_intake` with `auto_intent: bool = False`, `dry_run: bool = False`, `labels`, `task_type` and upgrade `make_intake_handler` to handle analysis + ticket materialization:
  - **Step 0 (Security)**: Check `contains_secret(raw_text)` first and raise `ValueError("intake text contains a secret")` before any LLM call, tracker call, or DB write; apply `redact_text`.
  - **Step 1 (Analyze when `project_id == ""` or `dry_run=True`)**:
    - Explicit `project_id` not in profiles → raise `ValueError`.
    - Explicit `project_id` in profiles + `dry_run=False` + `create_ticket=True` → create ticket directly on that project (existing behavior, plus immediate `board_queue_items` upsert and `action: "ticket_created"`).
    - `project_id == ""` (or `dry_run=True`):
      - If `router` is available: run `TaskClassifier(router).classify_intake(clean_text, profiles, run_id=run_id)`.
      - If `router` is `None`: return `intent="ambiguous"`, `confidence=0.0`, `project_id=""`, `rationale="LLM-анализатор не подключён"`, `ambiguous=True`.
      - Compute `ambiguous`:
        - If `auto_intent` and `intent == "idea"` and `confidence >= 0.75` → **not** ambiguous (confidently an idea).
        - If `intent == "ticket"` and `confidence >= 0.75` and `project_id in profiles_by_id` → **not** ambiguous (confidently a ticket for `project_id`).
        - Otherwise → `ambiguous = True`.
  - **Step 2 (Dry-run vs Mutating)**:
    - `dry_run=True`: return `{analyzed: True, action: ..., intent, project_id, ambiguous, candidates, classification, draft}` with zero DB/tracker writes.
    - `dry_run=False` and `create_ticket=False`: save idea directly (`action: "saved_idea"`, backward-compatible).
    - `dry_run=False` and `create_ticket=True`:
      - Confident `idea` (`auto_intent=True`): save `ideas` row (`project_id=matched_or_empty`, `ticket_key=""`), emit `intake_submit`, return `{action: "saved_idea", routed_automatically: True, idea, project_id, classification, candidates}`.
      - Confident `ticket`: formalize via `TicketFormalizer.from_message()`, call `tracker.create_task(...)`, upsert into `board_queue_items` via `store.upsert_board_queue_item(...)`, save `ideas` row with `project_id` and `ticket_key`, emit `intake_submit`, return `{action: "ticket_created", routed_automatically: True, idea, ticket_key, ticket_url, project_id, classification}`.
      - Ambiguous: save `ideas` row (`ticket_key=""`), create pending approval (`kind="intake_routing"`, `project_id=suggested or first_profile.id`, `payload={idea_id, text: clean_text, source, suggested_project_id, intent, candidates, classification, task_type, labels}`), return `{action: "needs_clarification", routed_automatically: False, ambiguous: True, pending_approval_id, idea, classification, candidates}`.
- **Note on explicit `/task` vs free-form text**:
  - Plain-text private messages in Telegram and default panel submit pass `create_ticket=True, auto_intent=True` (so the analyzer distinguishes ticket vs idea automatically!).
  - Explicit `/task <text>` passes `create_ticket=True, auto_intent=False` (operator explicitly asked for a ticket, so analyzer focuses on choosing the project or asking which project).
  - Explicit `/idea <text>` or panel «В инбокс» passes `create_ticket=False` (always saves as idea immediately).

### 3. Completing Ambiguous Routing via `decide_approval(..., project_id=...)`
- **Choice**: Extend `ControlService.decide_approval(auth, approval_id, decision=..., project_id="", idempotency_key=...)` and `POST /api/v1/approvals/{id}/approve` to accept optional `project_id`:
  - `decision == "approved"` on `kind == "intake_routing"`: resolve `target_project = project_id or payload.get("suggested_project_id")`, validate in `self.profiles`, create board ticket via `intake_handler`, upsert `board_queue_items`, call `store.update_idea_ticket(idea_id, project_id=target_project, ticket_key=ticket_key)`, return `{approval, action: "ticket_created", ticket_key, ticket_url, project_id: target_project}`.
  - `decision == "rejected"` on `kind == "intake_routing"`: keep the saved idea in inbox (`ticket_key=""`), create no board ticket, return `{approval, action: "saved_idea", kept_in_inbox: True}`.
- **Storage helpers (`autofixer/observability/store.py`)**: Add `update_idea_ticket(idea_id, *, project_id, ticket_key)` and single-row `upsert_board_queue_item(...)` (zero schema migration).

### 4. All Three Operator Interfaces
- **Web UI + Telegram Mini App (`autofixer/control/web/index.html`, `app.js`, `style.css`)**:
  - Replace `+ Идея` with `+ Тикет` in the topbar.
  - Inside `intakeDrawer`: textarea, primary **«Отправить (авто)»** (`create_ticket: true, auto_intent: true`), secondary **«Анализ»** (`dry_run: true`), compact optional selectors (`Проект: Авто (анализ)` + `Тип: Авто / Bug / Task`), and subtle **«Только идея»** (`create_ticket: false`).
  - Inline result/report card inside the drawer (persisted in state until dismissed):
    - `ticket_created` → green report: «Создан тикет `<KEY>` в `<project>`», clickable link, work type, rationale + automatic `refreshAll()`.
    - `saved_idea` → neutral report: «Сохранено как идея в инбокс», rationale, plus a 1-click «Всё равно создать тикет» button.
    - `needs_clarification` → clarification card: «Уточни, куда положить», rationale, one-click project buttons (`Тикет: <project>`) + «Оставить как идею».
  - Wire `tgWebApp.BackButton` so pressing Back inside Telegram Mini App closes the open intake drawer cleanly.
- **Herdr Desktop Mod (`clients/herdr-mod/main.js`)**:
  - Add `+ Тикет` button in the topbar opening an inline intake view (`← Назад`, text input, `Авто` default project selector, `Анализ`, `Отправить (авто)`, `Только идея`, inline disambiguation buttons, and clear action report + feed refresh).
- **Telegram Bot (`autofixer/messengers/base.py`)**:
  - Plain-text messages in authorized private chats (outside watched group channels) → `submit_intake(..., project_id="", create_ticket=True, auto_intent=True)`.
  - `/task <текст>` → if `parts[1]` is a known `project_id`, preserve explicit shortcut; otherwise `submit_intake(..., project_id="", create_ticket=True, auto_intent=False)`.
  - `/intake` (reply or text without project and without channel rule) → `submit_intake(..., project_id="", create_ticket=True, auto_intent=True)`.
  - Callback handling: `rt:<approval_id>:<idx>` (creates ticket in `candidates[idx]`) and `reject:<approval_id>` (labeled «Сохранить как идею», keeps in inbox) — both strictly under Telegram's 64-byte `callback_data` limit.
  - Every outcome replies with a clear Russian report (what was done, where it went, clickable URL if available, rationale).

## Risks / Trade-offs

- **[Risk] Telegram `callback_data` 64-byte hard limit** → Mitigation: Index-based callback `rt:<uuid>:<idx>` (42–44 bytes max) and `reject:<uuid>` (43 bytes max), looking up `payload["candidates"][idx]` server-side.
- **[Risk] Over-eager ticket creation from casual private Telegram messages** → Mitigation: `auto_intent=True` classifies brainstorms/ideas as `saved_idea` and unclear messages as `needs_clarification` with inline buttons instead of silently creating board tickets.
- **[Risk] Slow synchronous LLM classification on HTTP request** → Mitigation: Uses fast `triage` tier (`deepseek-flash`), disables submit buttons with loading state, and enforces `Idempotency-Key`.
- **[Risk] Secret leakage into classifier or approval payload** → Mitigation: `contains_secret` runs before any LLM call or DB insert; `redact_text` sanitizes PII on all persisted and displayed strings.

## Migration Plan

- Zero breaking SQLite schema changes (`ideas`, `approvals`, `board_queue_items` already exist).
- After `bash check.sh all` passes, restart `autofixer-control.service` and `autofixer-telegram.service`, and sync `clients/herdr-mod/main.js` to `/home/user/.config/herdr-app/mods/autofixer-panel/main.js` with `herdr-app check`.
