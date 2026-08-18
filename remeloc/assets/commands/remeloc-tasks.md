---
description: List or import completed Agent Tasks for this repository
---

Interpret `$ARGUMENTS` as `list` or `import <task-id>...`. For list call
`remeloc_admin` with `action="task_list"` and `host="both"`. For import call it
with `action="task_import"` and the exact selected `taskIds`. Never guess session
IDs and never import tasks that the backend did not list for this repository.
