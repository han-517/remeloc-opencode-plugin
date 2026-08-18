---
description: Initialize ReMeLoc graph, commit metadata, and selected Agent Tasks
---

Call `remeloc_admin` with `action="init_prepare"` and `host="both"`.
Show the returned Agent Task candidates as a compact numbered list. Ask the user
which task IDs to import; "none" is valid. After the user selects, call
`remeloc_admin` once with `action="init_import_tasks"` and the selected
`taskIds`. Do not import Issue/PR files and do not run shell installation commands.
