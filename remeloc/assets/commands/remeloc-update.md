---
description: Reconcile the graph and refresh commit and Agent Task candidates
---

Call `remeloc_admin` with `action="update"`, `host="both"`, and pass any
repository-relative paths in `$ARGUMENTS` as `paths`. Report reparsed/removed
files, commit candidate count, and newly discovered Agent Task candidates. Never
import a task automatically.
