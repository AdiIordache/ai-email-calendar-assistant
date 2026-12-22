# Privacy

This project is a self-hosted assistant for a single Gmail inbox. It is run by the person or
team that owns that inbox, on infrastructure they control. There is no hosted service and no
shared backend.

## What it accesses

With the consent of the inbox owner (Google OAuth, scopes `gmail.modify` and
`calendar.events`) the assistant:

- reads incoming mail in that one inbox and changes its labels;
- sends replies from that inbox, either fixed templates or drafts approved by the manager;
- reads the owner's primary calendar and creates events after approval.

## Where data goes

- **Your own database.** An audit entry per processed email (sender, subject, label, actions,
  outcome), pending approvals and bookkeeping are stored in the PostgreSQL instance you deploy.
- **Your configured model provider.** The text of an email is sent to the language model you
  configure (Anthropic, OpenAI or Azure OpenAI) to classify it and, where needed, to draft a
  reply. That provider's terms apply to this processing.
  When a failover model provider is configured (`LLM_FALLBACK_PROVIDER`), the same text may be
  sent to that second provider while the first one is failing. Leave it empty to use one provider.
- **Nowhere else.** The project has no analytics, no telemetry and no third-party sharing.
  Links in emails are never opened and attachments are never downloaded.

## Retention and removal

The record of each processing run, which holds the email text and the draft, is deleted
`TEMPORAL_RETENTION_DAYS` (30) after the run finished. All other data stays until you delete it:
drop the database volume to remove everything the assistant stored. Access can be withdrawn at any
time at <https://myaccount.google.com/permissions>.

## Contact

Open an issue on this repository.
