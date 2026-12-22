# Privacy

This project is a self-hosted assistant for a single Gmail inbox. It is run by the person or
team that owns that inbox, on infrastructure they control. There is no hosted service and no
shared backend.

## What it accesses

With the consent of the inbox owner (Google OAuth, scopes `gmail.modify` and
`calendar.events`) the assistant:

- reads incoming mail in that one inbox and changes its labels;
- sends replies from that inbox, either fixed templates or drafts approved by the manager;
- sends the manager approval requests, reminders and notices about urgent email. Requests and urgent
  notices quote the sender, the subject and a summary, and a request also holds the draft;
- reads one calendar (`GOOGLE_CALENDAR_ID`, by default the owner's primary one) and creates events
  in it after approval.

## Where data goes

- **Your own database.** The PostgreSQL instance you deploy stores an audit entry per processed email
  (sender, subject, a one-sentence summary written by the model, label, actions, outcome), every
  approval request, also a decided one (summary, draft, proposed event), and bookkeeping. The Temporal
  server keeps the record of each run there too: the email text, the sender, the subject, the summary
  and the draft. Its web page shows sender, subject and summary on the page of each run. The label,
  the outcome, the approval and the urgency are also stored as search attributes, which hold no text
  from an email. `make report` prints senders and subjects of the latest emails to whoever runs it on
  that machine.
- **Your configured model provider.** The text of an email, its sender, recipients and subject, and
  the names of its attachments are sent to the language model you configure (Anthropic, OpenAI or
  Azure OpenAI) to classify it and, where needed, to draft a reply. That provider's terms apply to this processing.
  When a failover model provider is configured (`LLM_FALLBACK_PROVIDER`), the same text may be
  sent to that second provider while the first one is failing. Leave it empty to use one provider.
- **The sender of a meeting request.** After approval, Google Calendar sends them an invitation to the
  event.
- **Google Cloud, if you deploy there** (`deploy/gcp`). The database is on the VM's disk and in its
  daily snapshots, the log lines go to Cloud Logging, and `.env` is in Secret Manager, all in your
  own project.
- **Your MCP client, if you start the optional MCP server.** The sender, subject and summary of the
  processed emails go to the client that asks, and so to the model behind it. An email you paste
  for a dry run is sent to your configured model provider.
- **Nowhere else.** The project has no analytics, no telemetry and no third-party sharing.

Links in emails are never opened. Gmail delivers an email together with its attachments, so they pass
through the worker's memory. They are never opened or stored; only their file names are used.

## Retention and removal

The record of each processing run, which holds the email text and the draft, is deleted
`TEMPORAL_RETENTION_DAYS` (30) after the run finished. All other data, the drafts in the approval
requests included, stays until you delete it: drop the database volume (`make reset`) to remove
everything the assistant stored there. Mail it sent, labels and calendar events stay in the Google
account. Access can be withdrawn at any time at <https://myaccount.google.com/permissions>.

## Contact

Open an issue on this repository.
