# Deployment to Google Cloud

One command puts the whole stack of `docker-compose.yml` on one Compute Engine VM: the worker,
Temporal with its UI, and PostgreSQL. Nothing on it can be reached from the internet.
The optional MCP server is not started there.

## Before you start

- A Google Cloud project with **billing enabled**, where you are Owner. Without Owner you need the
  rights to create what is listed below, plus `roles/iap.tunnelResourceAccessor`,
  `roles/compute.osAdminLogin` and `roles/iam.serviceAccountUser` for the SSH connection.
- The [gcloud CLI](https://cloud.google.com/sdk/docs/install), signed in with `gcloud auth login`, and
  [Terraform](https://developer.hashicorp.com/terraform/install) 1.9 or newer.
- A complete `.env` (`docs/running.md`, "Before the first start"). For the cloud, also:
  - `GCP_PROJECT_ID`, and `GCP_REGION` and `GCP_ZONE` if you want another place;
  - your own `POSTGRES_PASSWORD` and `APP_DB_PASSWORD`, one `openssl rand -hex 24` each. The database
    keeps the passwords it is created with, so set them before the first deployment;
  - optional: `ALERT_EMAIL`, who is told when the assistant stops reading the inbox, and
    `GCP_MACHINE_TYPE`.
- **One inbox, one stack.** Run `make down` first if the assistant runs on your machine. Two copies on
  one inbox both answer every email.

## The commands

```
make deploy     # create everything, or roll out the last commit
make tunnel     # the Temporal UI on localhost, until Ctrl-C
make destroy    # remove everything, the database included (asks for the project id)
```

| Command | What it does |
|---|---|
| `make deploy-check` | only tests `.env`, the sign-in, the project and its billing; changes nothing |
| `make cloud-status` | the VM, its containers, and the result of the last start |
| `make cloud-logs`, `make cloud-logs SINCE=1h` | the worker's latest 100 log lines from Cloud Logging |
| `make tunnel ARGS=--db` | also forwards PostgreSQL |

The tunnel uses the port in `.env`, so the address is the same as with `make up`:
http://localhost:8080 unless you changed it. The report of the VM is printed there, over SSH:
`docs/operations.md`, "Service levels".

`make deploy` tests the set-up, runs Terraform, uploads `.env` and the last commit, and waits until the
VM has built the image, started the stack and passed `make stack-check`. The first time takes several
minutes.

## A new version

Commit, then run `make deploy` again. It deploys **the last commit**, and warns when there are changes
that are not committed. A change of `.env` is rolled out the same way. The VM and its disk stay, so the
database survives; the containers restart, which takes about a minute, and mail that arrives meanwhile is
handled afterwards. To go back, check out the older commit and deploy it. Database migrations are not
undone. Before you go back to a version without search attributes, let the open runs finish:
`docs/operations.md`, "Several workers".

A change that would replace the VM (another project, region or zone) is refused, because the database
is on the VM's disk. `ARGS=--allow-replace` accepts the loss.

## What gets created

| Resource | For |
|---|---|
| VM `email-assistant`, `e2-standard-2`, Debian 12, 20 GB disk | the stack; the database is a Docker volume on this disk |
| network, subnet, one firewall rule | SSH from Google's IAP range `35.235.240.0/20`, nothing else |
| snapshot schedule on that disk | the backup of the database: one snapshot a day (it starts between 04:00 and 05:00 UTC), kept 7 days |
| service account | the identity of the VM, with four narrow roles |
| Secret Manager secret | your `.env` file |
| private Cloud Storage bucket | the release: `git archive` of the last commit |
| log-based metric, alert policy, email channel (with `ALERT_EMAIL`) | an alert when no poll of the inbox succeeded for 15 minutes |

It also enables eight Google APIs in the project. `make destroy` leaves them enabled, and it leaves the
log lines (30 days by default), disk snapshots that you made by hand, and the SSH key that gcloud added to
your account. Only the snapshots cost money. The daily snapshots are deleted.

**Why 8 GB of memory.** The containers may use up to 3 GB. A rollout builds the image while they run,
next to the system and Docker itself, and on 4 GB that leaves no margin. For a test,
`GCP_MACHINE_TYPE=e2-medium` (4 GB) costs half: the stack needs only about 0.7 GB when idle.

**Cost.** A rough estimate, not a quote: about 65 to 75 US dollars a month in Frankfurt, nearly all of
it for the VM, plus the disk and the external address (a few dollars each). The daily snapshots should add
less than a dollar or two, because each one stores only what changed. With `e2-medium` it is
about half. Check the [calculator](https://cloud.google.com/products/calculator) for today's prices. The
model provider bills separately.

## Security

- **No way in from the internet.** The one firewall rule admits SSH from Identity-Aware Proxy, which
  checks your Google account first. SSH keys of the project are blocked; OS Login decides who may sign
  in. The Temporal UI has no login, so it listens on the VM's loopback address only.
- **The external address is for outgoing traffic** (images, Gmail, Calendar, the model). Cloud NAT would
  do the same without an address, but costs more and adds two resources.
- **Secrets** go from your `.env` to Secret Manager, and from there to `/opt/assistant/.env` on the VM,
  readable by root only. They are never in the Terraform state, the VM's metadata or the release. Each
  deployment destroys the older versions. The daily snapshots copy the whole disk, so they hold this file
  and the database too: a key you replaced stays in them until they expire.
- **Least privilege.** The VM may write logs and metrics, read that one secret and that one bucket.
  Containers cannot use this identity: a firewall rule on the VM keeps them from the metadata server. A
  systemd unit sets it before Docker starts, at every boot.
- **Google's own `default` network.** A new project usually gets one, with rules that admit SSH from
  anywhere; the VM is not in it, and if nothing else uses it you can delete it:
  `gcloud compute firewall-rules delete default-allow-icmp default-allow-internal default-allow-rdp default-allow-ssh --project=<id>`,
  then `gcloud compute networks delete default --project=<id>`.

The Terraform state is a file in this folder, ignored by git. It holds no secret, but `make deploy`,
`tunnel` and `destroy` need it: keep the folder.

## Logs and the alert

Docker sends the logs of every container to Cloud Logging (`gcplogs` driver). In the Logs Explorer:

```
logName:"gcplogs-docker-driver" AND jsonPayload.container.name:"email-assistant-worker"
```

The driver delivers a JSON line as text in `jsonPayload.message`, so search it with
`jsonPayload.message:"poll_completed"`. What the lines mean: `docs/operations.md`.

The alert counts successful polls instead of checking a page: nothing is public, so an uptime check from
outside has nothing to call. A poll that ends badly does not count, so the alert also fires while Gmail
refuses the sign-in.

## When something is wrong

| You see | Do |
|---|---|
| `FAILED ...` lines before anything starts | correct what they name; `make deploy-check` tests it again |
| `assistant-startup: failed: make-up` | the output of the VM names the variable or the service; correct `.env`, `make deploy` |
| `assistant-startup: failed: stack-check` | the stack runs, but a test of it failed; the output shows which. Often the Google sign-in: `make auth`, put the new line into `.env`, `make deploy` |
| `unable to connect or authenticate with Google Cloud Logging` | the VM's logging role is not active yet: wait two minutes, `make deploy` again |
| `failed: fetch-configuration` or `fetch-release` | the uploads did not arrive in time: `make deploy` again |
| the VM does not finish in time | `make cloud-status`; the whole output is in `gcloud compute instances get-serial-port-output email-assistant --project=<id> --zone=<zone>` |
| Terraform stops half-way | repair the cause and run `make deploy` again: it continues |
| `Something with this name is in ...` | deploy or destroy from the folder that has the state. If that is lost, delete in the console what "What gets created" lists; the names start with `email-assistant` (the bucket: `<id>-email-assistant-release`) |
| `No SSH connection to the VM` | your account lacks one of the roles in "Before you start" |

On the VM (`gcloud compute ssh email-assistant --project=<id> --zone=<zone> --tunnel-through-iap`) everything is in
`/opt/assistant/current`, and `sudo docker compose -p email-assistant ps` shows the containers. After a
reboot the stack starts by itself.

## Restore

**Read this first: what you lose.** The database no longer knows what happened after the snapshot. The
assistant reads the mail since then again: it **may answer it a second time**, and may ask you again for
approvals you already gave. A meeting that was booked since then is not booked twice.

**These commands have not been run on a real VM yet.** They put a snapshot back as the VM's disk, and first
save the present disk as `before-restore`. Set the first two lines, and `SNAPSHOT` to a name from the list.
Run them **one at a time**, and go on only when a command succeeded: the fifth one after the empty line
deletes the disk.

```
PROJECT=<id>
ZONE=<zone>
gcloud compute snapshots list --project=$PROJECT --sort-by=~creationTimestamp
SNAPSHOT=<name>

gcloud compute ssh email-assistant --project=$PROJECT --zone=$ZONE --tunnel-through-iap \
  --command='sudo docker compose -p email-assistant stop worker'
gcloud compute instances stop email-assistant --project=$PROJECT --zone=$ZONE
gcloud compute disks snapshot email-assistant --project=$PROJECT --zone=$ZONE --snapshot-names=before-restore
gcloud compute instances detach-disk email-assistant --project=$PROJECT --zone=$ZONE --disk=email-assistant
gcloud compute disks delete email-assistant --project=$PROJECT --zone=$ZONE
gcloud compute disks create email-assistant --project=$PROJECT --zone=$ZONE \
  --source-snapshot=$SNAPSHOT --type=pd-balanced --size=20GB
gcloud compute instances attach-disk email-assistant --project=$PROJECT --zone=$ZONE \
  --disk=email-assistant --boot --device-name=persistent-disk-0
gcloud compute instances set-disk-auto-delete email-assistant --project=$PROJECT --zone=$ZONE \
  --disk=email-assistant --auto-delete
```

The new disk must have the old
name, because Terraform knows it by that. Then run `make deploy`: it starts the VM, puts the
schedule on the new disk and tests the stack. If it says that it would replace the VM, stop, and do not use
`--allow-replace`.

Delete `before-restore` when all is well: `gcloud compute snapshots delete before-restore --project=<id>`.

## Limits, and how to grow

One VM is a deliberate choice for one inbox. It has these limits:

- **No high availability.** While the VM is down, mail waits; it is handled after the restart.
- **The database is on the VM's disk**, with one backup a day: up to a day of its data can be lost, and
  nobody is told when a snapshot fails. The disk is copied while PostgreSQL runs, so a snapshot is
  crash-consistent: it looks like a disk after a power cut, and PostgreSQL recovers from its log when it
  starts. Before a risky change, make a snapshot yourself; it stays until you delete it:
  `gcloud compute disks snapshot email-assistant --project=<id> --zone=<zone>`.
  Other numbers than one a day and 7 days: `snapshots_per_day` and `snapshot_retention_days` in
  `deploy/gcp/terraform.tfvars` (see `terraform.tfvars.example`; this file may hold just these two lines).
- **The Terraform state is a local file.** For a team, add a `backend "gcs"` block to `versions.tf`.

Each part can be replaced by a managed one without a change of the Python code. The compose file
must change, though: it sets `DATABASE_URL`, `TEMPORAL_ADDRESS` and an empty `TEMPORAL_API_KEY`
for the worker itself, so that they point at its own containers, and those lines win over `.env`.
Take them out, with the containers they replace:

| Need | Step |
|---|---|
| backups to any minute, a standby database | Cloud SQL for PostgreSQL (`DATABASE_URL`) |
| no Temporal server to run | Temporal Cloud (`TEMPORAL_ADDRESS`, `TEMPORAL_API_KEY`) |
| no VM, more workers | the worker as a Cloud Run worker pool |

Reading the inbox without polling (Gmail push through Pub/Sub) would need new code.
