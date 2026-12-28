# Spec Delta: project-profiles

## ADDED Requirements

### Requirement: Autonomous merge, ticket sanitization, and simplified model profile settings
Trusted external profiles SHALL support `[autonomy]` fields (`auto_merge` in `"off"|"low_risk"|"all"`, default `"off"`; `auto_merge_max_files`; `auto_merge_max_lines`; `require_human_merge_paths`; `allow_auto_merge_self_repair`; `sanitize_tickets`, default `false`; `skip_intermediate_approvals`, default `true`) and simplified `[models]` fields (`worker`, `reviewer`, `fast`, `plan_review`) inheriting omitted values from `models.toml [defaults]`.

#### Scenario: Safe open-source defaults require explicit opt-in for auto-merge
- **WHEN** a profile omits `autonomy.auto_merge`
- **THEN** it defaults to `"off"` and never auto-merges PRs.

#### Scenario: Invalid auto_merge mode or unsafe path glob fails validation
- **WHEN** a profile sets `autonomy.auto_merge = "always"` or includes `..` in `autonomy.require_human_merge_paths`
- **THEN** profile validation fails closed with a descriptive error before polling or executing work.
