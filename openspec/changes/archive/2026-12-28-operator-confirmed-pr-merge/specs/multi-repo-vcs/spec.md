## ADDED Requirements

### Requirement: Operator-triggered PR status check and sequential multi-repo merge
Hosting providers (Bitbucket, Forgejo/Gitea, GitHub) SHALL expose PR status inspection (`get_pr_status`) and explicit PR merge (`merge_pr`) operations for use ONLY by authenticated operator-confirmed Control API requests. Autonomous workflows and supervisors SHALL NEVER invoke `merge_pr`.

#### Scenario: Multi-repo merge runs strictly in configured merge order
- **WHEN** an operator confirms merging a published multi-repo run whose profile specifies `merge_order = ["web", "mcp"]`
- **THEN** the system verifies all PRs are conflict-free and mergeable before merging any repository, merges `web` first and `mcp` second, and stops immediately without merging remaining repositories if an earlier merge fails.

#### Scenario: Already-merged repository PR is skipped idempotently
- **WHEN** one repository PR in a multi-repo run is already merged while another remains open and mergeable
- **THEN** the merge chain treats the already-merged repository as satisfied, merges only the remaining open PR(s), and marks the overall run `merged` once all PRs are merged.
