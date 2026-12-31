# Spec Delta: project-profiles

## MODIFIED Requirements

### Requirement: Autonomous merge, ticket sanitization, and simplified model profile settings
Trusted external profiles SHALL support `[autonomy]` fields (`auto_merge` in `"off"|"safe"|"all"`, default `"off"`; `require_human_merge_paths`; `forbidden_topics`; `stage_verify_cmd`; `stage_verify_timeout_s`; `post_merge_check_cmd`; `post_merge_check_delays_min`; `auto_revert_on_post_merge_failure`; `quiet_auto_merge_notifications`; `report_language`) and simplified `[models]` fields inheriting omitted values from `models.toml [defaults]`.

#### Scenario: Safe open-source defaults require explicit opt-in for auto-merge
- **WHEN** a profile omits `autonomy.auto_merge`
- **THEN** it defaults to `"off"` and never auto-merges PRs

#### Scenario: Invalid auto_merge mode or unsafe path glob fails validation
- **WHEN** a profile sets `autonomy.auto_merge = "always"` or includes `..` in `autonomy.require_human_merge_paths`
- **THEN** profile validation fails closed with a descriptive error before polling or executing work

#### Scenario: Safe mode and external verification hooks validate cleanly
- **WHEN** a profile configures `autonomy.auto_merge = "safe"`, `forbidden_topics = ["billing", "payment"]`, `require_human_merge_paths = ["**/tariffs/**", "**/auth/**"]`, `stage_verify_cmd = "/path/to/stage_check.sh"`, and `post_merge_check_cmd = "/path/to/prod_check.sh"`
- **THEN** profile validation succeeds and exposes all parsed autonomy settings with safe defaults for omitted fields

#### Scenario: Non-positive verification timeout or delay fails validation
- **WHEN** a profile sets `stage_verify_timeout_s = 0` or sets `post_merge_check_delays_min = [-5]`
- **THEN** profile validation fails closed with a clear error before polling or executing work
