---
description: Inspect or refresh optional ReMeLoc historical evidence sources
---

Interpret `$ARGUMENTS` as `status`, `commit-refresh`, or
`issue-pr-import <file>...`. For status call `remeloc_admin` with
`action="status"`; for commit-refresh call `action="update"`; for Issue/PR
imports call `action="issue_pr_import"` with the explicit `inputFiles`. Commit
refresh is metadata-only and must not expand patches.
