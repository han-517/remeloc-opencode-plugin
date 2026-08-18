---
description: Inspect, enable, or disable silent ReMeLoc Post-run learning
---

Interpret `$ARGUMENTS` as `status`, `on`, or `off`. For status call
`remeloc_admin` with `action="status"`. For on/off call it with
`action="post_run_set"` and `enabled=true` or `enabled=false`. Explain that the
hook is silent and direct publication still requires a successful completed task,
a non-empty committed patch, and matching repository identity.
