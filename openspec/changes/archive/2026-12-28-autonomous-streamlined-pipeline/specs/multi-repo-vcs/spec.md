# Spec Delta: multi-repo-vcs

## MODIFIED Requirements

### Requirement: Operator-triggered PR status check and sequential multi-repo merge
Hosting providers SHALL execute PR status inspection (`get_pr_status`) and sequential `merge_pr` via one shared merge service supporting both operator-confirmed Control API merges and opt-in policy-gated autonomous merges (`autonomy.auto_merge` in `"low_risk"|"all"`). Autonomous merge SHALL run only after green offline `verify`, confirmed independent `review`, conflict-free `git merge-tree`, and path/risk policy checks.

#### Scenario: Auto-merge mode "all" merges verified and reviewed PR automatically
- **WHEN** a profile sets `autonomy.auto_merge = "all"` and a run passes offline verification, independent review, and conflict-free publication with no files matching `require_human_merge_paths`
- **THEN** the engine executes the shared sequential merge chain in `merge_order`, marks the run `merged`, closes the tracker task to `tracker.done`, unblocks dependent tasks, triggers opt-in runtime deploy if applicable, and notifies the operator.

#### Scenario: Auto-merge mode "off" never merges autonomously
- **WHEN** a profile keeps default `autonomy.auto_merge = "off"`
- **THEN** published PRs remain in `published` state awaiting explicit two-step operator merge confirmation.

#### Scenario: Sensitive path match falls back to manual human merge
- **WHEN** a profile sets `autonomy.auto_merge = "all"` with `require_human_merge_paths = ["**/migrations/**"]` and a verified PR edits a migration file
- **THEN** autonomous merge is skipped, the run stays `published`, and the operator is notified that manual merge is required with the matched path reason.

#### Scenario: Multi-repo merge runs strictly in configured merge order
- **WHEN** merging a published multi-repo run (manually or autonomously) whose profile specifies `merge_order = ["web", "mcp"]`
- **THEN** the system verifies all PRs are conflict-free and mergeable before merging any repository, merges `web` first and `mcp` second, and stops immediately without merging remaining repositories if an earlier merge fails.

#### Scenario: Already-merged repository PR is skipped idempotently
- **WHEN** one repository PR in a multi-repo run is already merged while another remains open and mergeable
- **THEN** the merge chain treats the already-merged repository as satisfied, merges only the remaining open PR(s), and marks the overall run `merged` once all PRs are merged.
