# Running the stack

One command starts everything on one machine: the worker, Temporal with its UI, and
PostgreSQL.

## Before the first start

You need Docker with Compose 2.21 or later, GNU make and `curl`, on macOS or Linux (on Windows, use
WSL 2), and [uv](https://docs.astral.sh/uv/) for the sign-in step (not needed when you were given a
filled `.env`). The stack uses about 0.7 GB of memory when idle, and its limits add up to about 3 GB.

1. In a Google Cloud project, enable the **Gmail API** and the **Google Calendar API**. Set the
   OAuth consent screen to "In production" (in "Testing" the sign-in expires after 7 days). Create an
   OAuth client of type **Desktop app**.
2. `cp .env.example .env`, and fill in:

   | Variable | Value |
   |---|---|
   | `GMAIL_ADDRESS` | the inbox the assistant works on |
   | `GOOGLE_CLIENT_ID`, `GOOGLE_CLIENT_SECRET` | the OAuth client |
   | `LLM_PROVIDER`, `LLM_MODEL` | `anthropic`, `openai` or `azure_openai`, and the model name |
   | `ANTHROPIC_API_KEY` (or `OPENAI_API_KEY`, or `AZURE_OPENAI_ENDPOINT` and `AZURE_OPENAI_API_KEY`) | the key of that provider |

   Everything else has a default. `MANAGER_TIMEZONE` and the working hours are worth a look.
3. `make auth` opens the browser once. Sign in with the account of `GMAIL_ADDRESS`, and copy the
   `GOOGLE_REFRESH_TOKEN` line it prints into `.env`.
   Google shows "Google hasn't verified this app" for a client of your own project: choose
   **Advanced**, then **Go to ... (unsafe)**, and tick both access boxes (Gmail and Calendar).
   "Back to safety" or an unticked box ends the sign-in with `access_denied`.

**One inbox, one stack.** Two copies that watch the same inbox (say, one on your laptop and one in the
cloud) know nothing of each other: both answer every email. Stop one before you start the other.

## Start

```
make up
```

It builds the image, checks the configuration, starts everything in order and waits until it is
healthy. That takes less than a minute, plus the time to download the images on the first run. It ends
with:

```
Temporal UI:  http://localhost:8080
Recent emails, service levels and connections: make report
```

The assistant starts from "now": mail that was in the inbox before the first start is left alone. A
new email shows up in the Temporal UI, and then in `make report`, within about a minute.

```
make stack-check
```

tests the running stack: every container, the worker's own `--check` (database, Temporal, Gmail,
Calendar), the Temporal UI, the report, the poll schedule, and that a new poll of the inbox succeeds. It changes nothing.
It takes up to two poll intervals, and does not ask the model. To test the model too, for a very
small cost:

```
docker compose exec worker python -m assistant.worker --check --llm
```

## Every day

| Command | What it does |
|---|---|
| `make up` | also applies a change of `.env` or of the code, and new database migrations |
| `make up SCALE=3` | runs three workers; plain `make up` goes back to one |
| `make mcp` | `make up`, and the optional MCP server: `docs/operations.md`, "The MCP server" |
| `make report` | prints the recent emails, the service levels and the connections; `ARGS="--limit 50"`, `"--section levels"` (or `emails`, `connections`), `"--json"` |
| `make ps` | the state of every container |
| `make logs`, `make logs SERVICE=worker` | follows the logs |
| `make down` | stops everything and keeps the data |
| `make reset` | stops everything and **deletes the data**, after asking (`YES=1` does not ask) |

What the logs and the figures of the report mean, and what to do when something is wrong: `docs/operations.md`.

**The data** lives in the Docker volume `email-assistant_pgdata`: the audit trail, the approvals, the
position in the inbox, and the Temporal history. After `make reset` it starts from "now" again.

Mail that arrives while the stack is down is handled after the next start. After a stop of more than
about a week, only the mail of the last `FULL_SYNC_DAYS` (1 to 30, default 7) is:
`docs/operations.md`, "The worker was stopped for a long time".

Temporal keeps the trace of a finished run for
`TEMPORAL_RETENTION_DAYS` (1 to 365, default 30). `make up` applies a change, also to an installation
that exists; it counts for runs that finish afterwards.

**Ports** are bound to 127.0.0.1, so only this machine reaches them: the Temporal UI
and the MCP server have no login.

| Port | Variable |
|---|---|
| 8080, Temporal UI | `TEMPORAL_UI_PORT` |
| 55432, PostgreSQL | `POSTGRES_PORT` |
| 8765, MCP server (only with `make mcp`) | `MCP_PORT` |

**After a crash** of a container, or a restart of Docker or the machine, everything comes back by
itself. A container that you stopped yourself does not, and Docker counts `docker kill` as that: run
`make up`.

## When something is wrong

| You see | Do |
|---|---|
| `There is no .env file` | `cp .env.example .env`, and fill it in |
| `FAILED configuration: ...` | correct the variable it names, then `make up` again |
| `TEMPORAL_RETENTION_DAYS must be a whole number from 1 to 365`, below `--- temporal-namespace` | correct it in `.env`, then `make up` again. Only this job reads the variable, so the check before the start does not find it |
| `port is already allocated` | another program uses the port: change its variable in `.env` |
| the address of the Temporal UI shows another program's page | a program outside Docker already listens on that port, and Docker did not complain: change `TEMPORAL_UI_PORT` in `.env`, then `make up` |
| `warning secrets: DATABASE_URL ...` in `make stack-check` | expected with the template's development passwords, and fine on your own machine; set `POSTGRES_PASSWORD` and `APP_DB_PASSWORD` to long random values anywhere else |
| `FAILED gmail` or `FAILED calendar` in `make stack-check` | the sign-in is missing, expired or of another account: `make auth`, put the new line into `.env`, `make up` |
| `warning calendar: ... its time zone is ...` | works, but the calendar and `MANAGER_TIMEZONE` disagree; set the one that is wrong |
| `password authentication failed`, after you changed `POSTGRES_PASSWORD` or `APP_DB_PASSWORD` | the database keeps the passwords it was created with: put the old ones back, or `make reset` |
| `The stack did not become healthy` | the services that are not fine follow, with their last lines; more with `make logs SERVICE=<name>` |
| old ERROR lines mentioned by `make stack-check` | they are from before the check, for example from an outage; it fails only on new ones |
