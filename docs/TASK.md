# Hiring task: Senior Developer Python LLM

(Transcribed from Assessment_Task_Senior_Dev_Python_Agentic_AI.pdf)

# AI Email & Calendar Assistant

## Your Task

Build an AI agent that

- monitors a Gmail inbox,
- classifies incoming emails and assign them pre-defined labels
- takes appropriate autonomous actions (including calendar coordination and human approval where needed)

Ideally, you will set up a dedicated Gmail account (any fake name is ok) and Google Calendar for this task and share the credentials with us before the evaluation.
We will test by running the agent and sending 20 emails to the inbox.
Your agent must handle them without any prior knowledge of their content.

> The calendar will be pre-populated with existing events. The agent must plan around them.

## Email Labels

Your agent should assign labels to the emails. Each email must have assigned one primary label. URGENT may be added as a modifier to any label except mails of type SPAM.

| Label | Meaning |
|---|---|
| MEETING_REQUEST | Calendar coordination needed |
| TASK | Action item for the manager |
| INFO_ONLY | FYI, no action needed |
| SALES_OUTREACH | Unsolicited vendor/sales contact |
| MARKETING | Newsletters, promos, bulk mail |
| SPAM | Malicious, phishing, or junk mail |
| URGENT | Modifier: deadline or escalation |

## Required Behavior

The following scenarios should be handled automatically by your AI Agent:

| Scenario | Agent Decision | Tool Triggered | Human Approval? |
|---|---|---|---|
| Newsletter from known bulk sender | Label MARKETING | Gmail: archive | No, auto |
| Meeting request with proposed times | Label MEETING_REQUEST, parse times | Google Calendar: create event | Yes, email confirmation |
| Sales cold outreach | Label SALES_OUTREACH | Gmail: send polite decline + archive | No, auto (configurable) |
| Urgent message from internal sender | Label URGENT + TASK, flag | Gmail: flag + notify manager | Yes, required |
| Invoice / receipt email | Label INFO_ONLY | Gmail: archive to Finance label | No, auto |
| Phishing / suspicious link email | Label SPAM | Gmail: move to Spam folder + log | No, auto |

Some emails should receive an automatic reply, for example a polite acknowledgement to a marketing offer or a brief thank-you where appropriate. The agent decides when this is warranted.

Calendar events must respect existing availability and be planned reasonably. Any calendar action or reply sent on behalf of the manager requires email confirmation first: the agent sends a summary to the manager, who replies APPROVE or REJECT.

## Non-Functional Requirements

- Audit trail: every processed email must produce a structured log entry (label, action, outcome).
- Error handling: the agent must fail gracefully and log any failures.
- Human-in-the-loop: manager approval via email reply before any send or calendar action.
- Containerized application: Please wrap your agent implementation into a container that allows gmail account and credentials to be parameterized via environment variables. Exposing the agent as a MCP server is optional.

## Tech Stack

- Any open source Python framework and your custom code
- any LLM API (solution must not require the local deployment of an LLM like Gemma, ollama)
- Gmail and Google Calendar integrations are required.
- Docker

> If the agent is built to use (Azure) OpenAI, we can substitute our own AIS credentials during testing.

## Deliverables

To summarize, as part of your submission, we expect:

1. Gmail and Google Calendar credentials (set up by you).
2. A dockerized agent connected to the inbox, ready for live evaluation.
3. A readme in the codebase giving instructions on how start / use the agent
