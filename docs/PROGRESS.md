# Build progress

Slice checklist. Updated by the overseer after each slice is merged and verified.

| # | Slice | Status |
|---|---|---|
| 0 | Design, scaffold, shared contracts (models, ports, config) | done |
| 1 | Policy, guardrails, templates, approval-reply parsing, deterministic ids | in progress |
| 2 | Email parsing (RFC 822) and deterministic signals | in progress |
| 3 | Eval set v1 and grader | in progress |
| 4 | Model layer: Anthropic, OpenAI/Azure, bridge, prompts | in progress |
| 5 | Gmail adapter, OAuth bootstrap, fake Gmail | in progress |
| 6 | Calendar adapter, slot finder, fake calendar | in progress |
| 7 | PostgreSQL store, migrations, in-memory store | in progress |
| 8 | EmailWorkflow, activities, failure handling | pending |
| 9 | Approval flow | pending |
| 10 | Poller, routing, loop prevention, worker, first live run | pending |
| 11 | Dashboard, metrics, structured logs | pending |
| 12 | Compose stack, `make up` | pending |
| 13 | Google Cloud deploy and validation | pending |
| 14 | Blind 20-email exam, paid confirmation run, fresh-clone test, README, eval report | pending |
