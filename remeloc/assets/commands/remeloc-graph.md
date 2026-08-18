---
description: Inspect, update, or fully rebuild the ReMeLoc code graph
---

Interpret `$ARGUMENTS` as `status`, `update [paths...]`, or `rebuild`.
For status call `remeloc_admin` with `action="status"`; for update call it with
`action="update"` and repository-relative `paths`; for rebuild call it with
`action="graph_rebuild"`. If no argument is supplied, use status.
