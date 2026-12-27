## ADDED Requirements

### Requirement: Independent plan review before code edits
After Phase 1 investigation produces a structured plan, the workflow engine SHALL submit the plan to an independent reviewer tier before entering Phase 2 code editing to verify task alignment, architectural/safety risks, and policy compliance.

#### Scenario: Approved plan proceeds to Phase 2 with reviewer cautions
- **WHEN** Phase 1 returns an actionable plan (`can_edit_now = true`) and the independent plan reviewer returns `verdict = "approved"`
- **THEN** the engine emits a confirmed `plan_review` journal event and enters Phase 2 code editing with any non-blocking reviewer cautions attached to the investigation context.

#### Scenario: Needs-revision verdict triggers one bounded Phase 1 revision
- **WHEN** the independent plan reviewer returns `verdict = "needs_revision"` with concrete findings (for example, unbounded memory usage or missing target files)
- **THEN** the engine runs at most one bounded Phase 1 revision passing the reviewer findings as `plan_feedback` and re-reviews the revised plan before entering Phase 2.

#### Scenario: Policy or prompt-injection violation pauses for human approval
- **WHEN** the independent plan reviewer returns `verdict = "rejected_policy"` (such as suspected prompt injection, out-of-scope security/auth tampering, or forbidden-path edits)
- **THEN** the engine pauses the run immediately in `awaiting_approval` with `kind = "plan_review_rejected"` and a plain-language summary without modifying any files or creating branches.

#### Scenario: Transient plan-review provider failure degrades safely
- **WHEN** all configured reviewer tiers fail transiently during `plan_review`
- **THEN** the engine logs a rejected `plan_review` journal event with redacted tier errors and proceeds to Phase 2 without crashing the worker process (deterministic edit-path, secret, offline verification, and post-edit code review gates remain enforced).
