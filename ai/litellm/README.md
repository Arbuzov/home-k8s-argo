# litellm

LiteLLM proxy — one OpenAI-compatible endpoint in front of many LLM
backends. Chart is `litellm-helm` from the official `ghcr.io/berriai` OCI
registry. Reachable at `https://litellm.whitediver.keenetic.link`.

## Required out-of-band secrets

Both must exist in the `litellm` namespace **before** the Application
syncs, otherwise the pod stays in `CreateContainerConfigError` /
`CreateContainerError` (the master key is a `secretKeyRef`, the backend
keys an `envFrom.secretRef` — a missing Secret blocks pod start):

```sh
kubectl create ns litellm

# 1. Proxy master key — callers send it as `Authorization: Bearer <key>`;
#    it's also the proxy admin key. Generate once and keep it.
kubectl -n litellm create secret generic litellm-masterkey \
  --from-literal=masterkey="sk-$(openssl rand -hex 24)"

# 2. Backend keys + admin-UI Google SSO — one literal per env var. The proxy
#    reads backend keys via `os.environ/<KEY>` (see Backends below); the
#    GOOGLE_* pair drives admin-UI SSO (see "Admin UI & Google SSO").
kubectl -n litellm create secret generic litellm-env-secret \
  --from-literal=NVIDIA_NIM_API_KEY="nvapi-..." \
  --from-literal=NVIDIA_NIM_API_BASE="https://integrate.api.nvidia.com/v1" \
  --from-literal=GOOGLE_CLIENT_ID="...apps.googleusercontent.com" \
  --from-literal=GOOGLE_CLIENT_SECRET="..."
```

The `litellm-db` Secret (Postgres credentials) is **not** out-of-band — it is
committed in [`db/postgres.yaml`](db/postgres.yaml) alongside the Postgres
Deployment.

The chart wires `litellm-masterkey` to `PROXY_MASTER_KEY` (resolved by
`general_settings.master_key: os.environ/PROXY_MASTER_KEY`) and exports
every key in `litellm-env-secret` as a pod env var (`environmentSecrets`).

## DB-backed (Postgres)

`image.repository: ghcr.io/berriai/litellm-database` + `db.useExisting: true`
(pointed at the `litellm-postgres` Deployment in [`db/`](db/)). The `-database`
image variant activates the DB-backed code paths — admin UI, virtual/team keys,
budgets, and request logging — that `db.useExisting` wires up. Schema changes
are applied by the chart's migration Job, run as an Argo CD `PreSync` hook; see
[Migrations](#migrations-run-as-an-argo-cd-presync-hook) below.

> **History / don't-revert notes**
>
> - litellm previously ran **stateless** (`deployStandalone: false` +
>   `useExisting: false` + `migrationJob.enabled: false`) to sidestep the
>   Bitnami-Postgres-on-CIFS corruption trap (see
>   [`../n8n/README.md`](../n8n/README.md)). It now runs its own plain Postgres
>   on `hostPath` instead (see [Postgres](#postgres--migrated-to-cloudnativepg-2026-07) below), which avoids
>   that trap while restoring the DB-backed features.
> - Enabling the `-database` image needs real node disk headroom: an earlier
>   retry hit `kube-worker-3` disk contention (~500 MB above the eviction
>   threshold). Freeing it (disabling opds-shelf's 1.3 GB calibre image)
>   brought the margin to ~5.2 GB.
> - `envVars.CHECKPOINT_DISABLE: "1"` (+ `PRISMA_HIDE_UPDATE_MESSAGE`): the
>   Prisma CLI's telemetry/update-check hangs ~60s with no reachable
>   `checkpoint.prisma.io`, which would otherwise eat a whole 60 s Prisma command
>   timeout. `envVars` reach the migration Job too, so it is covered there.

### Migrations run as an Argo CD `PreSync` hook

`migrationJob.enabled: true` with `hooks.argocd.enabled: true`. On every sync of
this app the chart's `litellm-migrations` Job runs first, with the image of the
version being deployed, and applies whatever is pending with
`prisma migrate deploy`. A Renovate bump therefore migrates the DB before the
new proxy pod starts.

The proxy itself never migrates on boot. Whenever the Job is enabled the chart
appends `DISABLE_SCHEMA_UPDATE=true` as the proxy's last env entry — the exact
slot the hand-pinned `extraEnvVars` copy used to occupy, so removing that copy
and enabling the Job left the pod template unchanged. Verified by rendering
both: every managed object identical, the hook Job the only addition, so the
switch restarted nothing.

**Why this was manual until 2026-10-04, and why that stopped holding.** The Job
was off because it could never succeed here: every Prisma call in
`litellm_proxy_extras` had a hardcoded 60 s timeout, a cold
`prisma migrate status` took 83 s on kube-master (measured 2026-08-11), and the
script then logged `Database migration failed but continuing startup` and
**exited 0** — the Job reported `Complete` without having migrated anything.
Checked against litellm 1.104.0 (`litellm-proxy-extras` 0.4.102.post1), none of
that is true any more:

- `prisma migrate deploy` runs under its own budget,
  `LITELLM_PRISMA_MIGRATE_DEPLOY_TIMEOUT` (default 600 s), and so does the
  toolchain bootstrap, `LITELLM_PRISMA_BOOTSTRAP_TIMEOUT` (600 s). The 60 s
  `LITELLM_PRISMA_COMMAND_TIMEOUT` is left for the recovery and baselining
  commands (`migrate resolve`, `migrate diff`), which a normal run never calls.
- The image bakes the Prisma CLI and engines under `/opt/prisma` with
  `PRISMA_OFFLINE_MODE=true`; nothing is downloaded or installed on first use.
- `prisma_migration.py` passes `--enforce_prisma_migration_check` by default: a
  failed migration exits non-zero, fails the hook, and fails the sync visibly.
- The Job template applies the top-level `affinity`, so it inherits the
  `NotIn kube-worker-3` rule (see [Scheduling](#scheduling)).

What the manual step cost: the Renovate bumps 1.102.1 → 1.103.1 → 1.103.2 →
1.104.0 (2026-09-30 … 10-04) were merged without it, and the schema fell behind
by up to 18 migrations (1.102.1 ships 171, 1.104.0 ships 189, all additive
`IF NOT EXISTS` DDL). The proxy kept serving but logged
`column "total_response_time_ms" of relation "LiteLLM_DailyTeamSpend" does not
exist` (the daily spend rollups were re-queued on every flush and never
written) and `` The column `LiteLLM_UserTable.password_reset_required` does not
exist `` (budget lookups uncached). `litellm-nim-sync` has not succeeded since the
1.103.1 deploy (last success 2026-09-30 18:00 UTC, the deploy at 20:13), which
kept the app `Degraded`.

`migrationJob.resources.requests.memory: 1536Mi`, limit `2560Mi`. The limit
dates from 2026-07-11, when the Job was OOM-killed at a 1536Mi limit; the
request is that observed size, and it also settles placement — worker-1 and
worker-2 have ~817Mi allocatable, so the Job fits only on kube-master (worker-3
is excluded by affinity), which already has the proxy image cached.

Keep `hooks.argocd.enabled: true` (also the chart default). With the hook off
the Job is an ordinary **managed** resource carrying the chart's
`ttlSecondsAfterFinished: 120`: the TTL controller deletes it two minutes after
it completes, `selfHeal` sees it missing and recreates it, and it runs again —
a permanent loop that pins the app at `Progressing` (observed 2026-08-11: Job
UID `d99d5fe0` → `a749f829` in 14 minutes). As a hook it is outside the
steady-state desired set, so its TTL deletion is not drift (verified then: the
hook Job was TTL-deleted and stayed gone).

What to expect from it:

- **A change that touches only the hook does not trigger a sync.** Hooks are
  not part of the diff, so the app stays `Synced` and automated sync does
  nothing. Enabling the Job was such a change: it needs one manual **Sync** of
  `litellm` in the Argo CD UI after the push to apply what is pending; from then
  on every version bump changes the Deployment and syncs (and migrates) by
  itself.
- **The Job pod is briefly an endpoint of `svc/litellm`.** The chart gives it
  the proxy's `app.kubernetes.io/name`/`instance` labels, so the Service selects
  it while it runs (a few minutes per sync), and it does not listen on `:4000`.
  Some requests get `connection refused` in that window — through oathkeeper,
  a 502 on the MCP paths.
- **A failed migration fails the sync and leaves the running pod alone.** Read
  `kubectl -n litellm logs job/litellm-migrations` (gone two minutes after it
  finishes). A ledger row that started but never finished (Prisma `P3009`) is
  only resolved automatically when its SQL demonstrably committed; otherwise
  check what the migration did, `prisma migrate resolve --rolled-back <name>`
  (or `--applied`) from the directory below, and sync again.
- `litellm-proxy-extras` 0.4.100.post1 / 0.4.102.post1 turned two
  `LiteLLM_SpendLogs` index migrations into `SELECT 1;` — upstream now leaves
  `LiteLLM_SpendLogs_api_key_startTime_idx` and
  `LiteLLM_SpendLogs_litellm_call_id_idx` to the operator to build with
  `CREATE INDEX CONCURRENTLY`. The migrations no longer create them.

**Manual check, and the fallback if the Job cannot run.** Run Prisma from
`litellm_proxy_extras`, not from `/app` — that is where the migrations live:

```sh
kubectl exec -n litellm deploy/litellm -- sh -c \
  'cd /app/litellm-proxy-extras/litellm_proxy_extras && \
   python -m prisma migrate status --schema=schema.prisma'
```

`status` is read-only: it prints the number of migrations found (189 in 1.104.0)
plus either `Database schema is up to date!` or the pending list, and exits 1
when any are pending. `migrate deploy` in its place applies them (2026-09-24:
30 migrations in 16 s).

> **`cd /app` gives a false all-clear — don't use it.** `/app/schema.prisma`
> ships with no `prisma/migrations` directory next to it, so from there the CLI
> prints `No migration found in prisma/migrations` and then
> `Database schema is up to date!` — vacuously true, it compared the DB against
> an empty migration set. Observed 2026-08-13 on the 1.90.0 → 1.96.2 bump: `/app`
> reported the schema clean while the real directory had **14 pending
> migrations** (MCP OAuth client table, `key_type`, savings/compression spend,
> daily tool spend, spend-log index). The proxy runs fine in that state until
> something touches a missing column, so the false all-clear is silent.

## Admin UI & Google SSO

The admin UI is at `https://litellm.whitediver.keenetic.link` (`PROXY_BASE_URL`).
Google SSO reuses the cluster's shared Google OAuth client (`GOOGLE_CLIENT_ID` /
`GOOGLE_CLIENT_SECRET` in `litellm-env-secret`, the same client as
argo-cd/grafana/vikunja/photoprism); `ALLOWED_EMAIL_DOMAINS` gates sign-in and
`PROXY_ADMIN_ID` (the owner's Google SSO user id) grants `proxy_admin`.
`ALLOWED_EMAIL_DOMAINS` is `whitediver.com` (the owner) plus the family domains
`arbuzov.info` and `arbuzova.info`, so family members can sign in to the UI and to
the MCP OAuth bridge, which the per-user `basic_memory` token needs. litellm splits
the value on `,` without trimming and matches the domain exactly, so no spaces
around the commas. A family member's first SSO sign-in creates them as
`internal_user_viewer` (`INTERNAL_USER_VIEW_ONLY`, the fallback in `ui_sso.py`
when neither SSO nor DB carries a role); only `PROXY_ADMIN_ID` is admin. That is
enough to store a `basic_memory` token: route checks let every role through on
`/v1/mcp/*` (`route_checks.py`: "authN/authZ handled by api itself"), and the
endpoint checks only that the server is in the caller's allowed set, which
`allow_all_keys` covers. Verified 2026-11-08 with a throwaway
`internal_user_viewer` user and key: GET, POST and DELETE on
`/v1/mcp/server/<id>/user-env-vars` all returned `200`. `AUTO_REDIRECT_UI_LOGIN_TO_SSO: "true"` makes the `/ui` login
page bounce straight to Google instead of showing the username/password form.

## Request logging is redacted

`litellm_settings.turn_off_message_logging: true` keeps spend/usage rows (tool
name, tokens, cost, key, timestamps — the per-tool stats we want) but redacts
request/response **content**, so corp jira/confluence/gitlab tool payloads never
land in the litellm Postgres.

## The 2026-08-28 disk crunch — how it was resolved

`kube-master` ran out of ephemeral storage during the 2026-08-28 outage and kubelet's image
GC dropped the cached `litellm-database` image. It then could not be re-pulled: the eviction
threshold is `4535063527` bytes (~4.5 GB free) and the node was down to ~3.8 GB, so every
pull attempt was evicted part-way, each leaving more partial content behind. Free space fell
while `containerd` stayed pegged, which starved the API server on the same node. The app was
held at `replicaCount: 0` as a circuit breaker until the node had room.

Room was made by cutting Prometheus retention `90d → 30d` (that TSDB is the largest single
consumer of `/srv/kubernetes/local-provisioner` on the master's card) and clearing exited
containers — 3.8 GB → 6.4 GB free. The arm64 image is 380 MB compressed / ~1.5 GB on disk,
so it now fits with the threshold still satisfied.

**Pre-pull it with `crictl pull` rather than letting the kubelet do it.** A `crictl pull` is
not subject to pod eviction, so it either succeeds or fails cleanly; a kubelet pull that
crosses the threshold mid-way is evicted and leaves partial content, which is what turned a
tight disk into a spiral. Check `df -h /` on the node before and after.

Headroom is thin — roughly 400 MB above the threshold with the image cached. The durable
answer is still moving container storage off the master's SD card
(`roles/master/tasks/usb-mount.yml` in local-cluster-ansible).

## Scheduling

`affinity.nodeAffinity` **requires** litellm off `kube-worker-3` (`NotIn`),
leaving master / worker-1 / worker-2 to choose from.

Why: worker-3 is the Pi 5 running the `rpt-rpi-2712` kernel with a 16K page
size, and this image's CPython 3.13 extensions abort there — `import _socket`
fails with `ValueError: module functions cannot set METH_CLASS or METH_STATIC`,
so the proxy never binds `:4000`. The same image imports fine on the 4K-page
nodes.

The blast radius is wider than litellm: oathkeeper proxies every `/mcp/*` path
to `litellm.litellm.svc:4000`, so a litellm crash-loop means **502 on
basic-memory, confluence, jira, grafana and kubernetes MCP** while all of those
pods sit `Running` and healthy. Only `/mcp/gitlab` survives — it has its own
ingress straight to `mcp-gitlab:3002`, bypassing oathkeeper. Observed
2026-08-10: 34 restarts, whole MCP fleet unreachable from outside.

This used to be a **soft** preference *for* worker-3 (it has the most spare
CPU/RAM) — which is exactly how the pod landed on the one node it cannot run
on. Soft is not enough; under pressure the scheduler still picks it. An earlier
hard pin *to a single node* had left litellm `Pending` when that node had no
room, so don't go back to that either: `NotIn` avoids both traps by excluding
one node rather than demanding one.

The exclusion is by hostname, not by a page-size label — cheapest thing that
works while worker-3 is the only 16K-page node. If a second one appears, label
the nodes (e.g. `pagesize=4k`) and match on that instead.

The migration Job follows the same rule. `litellm-helm` has no
`migrationJob.affinity`, but its Job template applies the top-level `affinity`
(checked in charts 1.90.0 and 1.104.0). It landed on worker-3 on 2026-08-10
(`BackoffLimitExceeded`) because the inherited rule was then still the soft
preference *for* worker-3.

### CPU limit must allow a burst at boot

`limits.cpu: "2"`, `requests.cpu: 100m`. Idle draw is tens of millicores, but
startup (imports + prisma) is CPU-bound and the 4K-page nodes are Pi 4s. With
the old `500m` cap the container sat pinned at ~445m and never bound `:4000`
inside the chart's `startupProbe` budget (`failureThreshold: 30` ×
`periodSeconds: 10` = 5 min), so the kubelet killed it — *"Container litellm
failed startup probe, will be restarted"*, exit 137, empty logs. That reads like
a crash but is a throttled boot; check `kubectl top pod` against the limit
before blaming the image. CPU requests stay low on purpose — this is burst
headroom, not a reservation.

**Memory requests are the opposite** — `requests.memory: 1Gi`, raised from
`256Mi`. Actual steady-state RSS is ~1073Mi, so the scheduler was
under-accounting this pod roughly 4×: it packed nodes as if litellm needed a
quarter of what it takes, which is how the pod kept landing somewhere it did not
fit. Memory is not compressible, so an under-sized request buys nothing and
risks eviction; keep the request near the real figure.

### The boot is slow because there is only one node it can use

`startupProbe.failureThreshold: 90` (× `periodSeconds: 10` = 15 min) and
`strategy.type: Recreate`.

Lifting the CPU cap was not enough on its own: the pod went from a throttled
445m to 572m and still missed the 5-minute window. Node reality, 2026-08-10 —

| node | CPU | allocatable RAM | usable for litellm |
|---|---|---|---|
| kube-master | 96% | 8 GB | yes — the only one |
| kube-worker-1 | 68% | 829 MiB | no, needs ~1.1 GB |
| kube-worker-2 | — | 829 MiB | no, needs ~1.1 GB |
| kube-worker-3 | 64% | 8 GB free | no, 16K pages (above) |

So litellm has exactly one home, `kube-master`, and that node runs the control
plane plus ~46 pods. Startup is a single thread (`Threads: 1`, RSS ~1 GB, few
syscalls — it is the import phase), so extra cores cannot parallelise it; it
simply needs wall-clock. Idle draw afterwards is tens of millicores.

`Recreate` because a rolling update on a starved single-replica proxy made
things worse: the old crash-looping pod and the new one both burned CPU on the
same node (~240m + ~572m, alongside the 436m migration Job) while neither
became ready. There is no availability to preserve with one replica — take the
brief downtime and let the new pod boot alone.

## Backends

The static model list contains Whisper. NVIDIA NIM uses only explicit DB
registrations from [the sync job](db/nim-sync-cronjob.yaml). Call the exact
`<org>/<model>` name returned by `/v1/models`. The former `nvidia_nim/*` route
expanded into 90 extra names in the admin inventory even with
`discoverable: false`. Removing the route also removes the prefixed fallback.
The sync job still reads the provider key and base URL from `litellm-env-secret`.

To add another provider: a new `model_list` entry whose `api_key` is
`os.environ/<KEY>`, plus that `<KEY>` added to `litellm-env-secret`
(`environmentSecrets` already exports the whole Secret).

### Self-hosted speech-to-text (`local/whisper-large-v3-turbo`)

The static `model_list` entry routes `POST /v1/audio/transcriptions` to the
whisper.cpp server in [`../whisper/`](../whisper/README.md), which runs on the Pi 5:

```yaml
          - model_name: "local/whisper-large-v3-turbo"
            litellm_params:
              model: "openai/whisper-large-v3-turbo"
              api_base: "http://whisper.whisper.svc.cluster.local:8080/v1"
              api_key: "none"
              timeout: 18000
              max_retries: 0
            model_info:
              mode: audio_transcription
```

- **`local/` prefix**: self-hosted models stay visibly apart from the
  NIM-synced `<org>/<model>` names.
- **`openai/` + `api_base`**: the server listens on the OpenAI path, so the
  stock OpenAI transcription handler posts to `<api_base>/audio/transcriptions`
  unchanged. The URL is plain `http://` inside the cluster, so `HTTPS_PROXY`
  leaves it direct.
- **`api_key: "none"`**: the server has no auth. Without an explicit key, an
  `openai/` entry falls back to the `OPENAI_API_KEY` env var and would send it
  to the self-hosted backend.
- **`timeout: 18000`** (5 h): transcription runs at ~2.6× real time, so an
  hour-long call needs ~2.6 h. That is far past the router-wide `timeout: 280`
  ([below](#router-retries-and-timeout--the-nemotron-times-out-report-2026-09-04)).
  A deployment's own `timeout` wins over the router default — checked in the
  1.108.1 source: `Router._get_non_stream_timeout` tries the request's
  `timeout`, then `litellm_params.timeout`, then `request_timeout`, and only
  then `router_settings.timeout`. The OpenAI transcription handler passes the
  result to every `audio.transcriptions.create(..., timeout=...)` call.
- **`max_retries: 0`**: an explicit guard so the SDK never resends a
  multi-hour upload after a timeout. `router_settings.num_retries: 0` already
  covers router-level retries.
- **`mode: audio_transcription`**: health checks and the admin UI treat the
  model as speech-to-text, not chat.

Long recordings can only come from **in-cluster** clients
(`litellm.litellm.svc.cluster.local:4000`). Through the public ingress they hit
the 600 s `proxy-read-timeout` ([Ingress timeouts](#ingress-timeouts--slow-reasoning-models)).

### Codex quota

[The Codex collector](db/codex-quota.yaml) runs every 15 minutes on ARM64.
It asks the local Codex app server for `account/rateLimits/read` over stdio.
It never opens a listener, runs a model or consumes a reset. The weekly
window is identified by duration. A missing weekly window fails the job.
The `codex_quota` measurement in InfluxDB database `litellm` contains
numeric usage, remaining percentage, reset and sample times, and optional
extra balance and available resets. Grafana uses the same measurement on
`litellm-usage` and `litellm-model-health`. Keep the Windows writer disabled
while Kubernetes is collecting.

The dedicated `codex-quota` claim on local SSD stores the CLI and its own
ChatGPT session. Restrict volume access and pod exec as for credentials.
Losing this disk requires a new login. The claim is retained on pruning.
When upgrading, update the exact ARM64 npm package version, archive
integrity and executable digest together. Allow space for the previous
binary during installation.

For initial setup or renewal, pause scheduled collection and wait for
any active run to finish. Start a temporary pod from the job template
in the same namespace with the same user, mounts and environment. Replace
the collector entry point with a short sleep and use interactive exec.
If the binary is missing, run the embedded Python up to and including
`install()` first. Run the versioned executable under `/state` with
`login --device-auth`. Confirm the requested account in ChatGPT.
Never put session files or device codes in Git or pod logs. Remove the
temporary pod, resume the schedule and verify a fresh Grafana timestamp.

### Copilot AI credits

[The credit collector](db/copilot-credits-cronjob.yaml) reads the GitHub
account quota every 15 minutes independently of discovery. It uses the
existing Copilot token and makes no inference requests. Each observation
writes one point to `litellm.copilot_credits` in InfluxDB with 90-day
retention. Only numeric quota fields and timestamps leave the collector.

The personal Grafana dashboards `litellm-usage` and `litellm-model-health`
show the account-wide balance and consumption for the current billing
cycle. GitHub reports `credits_used` in whole credits and `quota_remaining`
with fractional precision. Their sum may differ slightly from the allowance.
Usage includes clients outside LiteLLM. The history starts with the first
successful observation. Check the most recent `litellm-copilot-credits`
Job if current values show `STALE` after 45 minutes.

### GitHub Copilot

[The Copilot CronJob](db/copilot-sync-cronjob.yaml) checks the account catalog
daily at 04:17 UTC (07:17 Moscow). The NIM job no longer registers Copilot
models. The two jobs share the LiteLLM API but use separate provider keys.
The Copilot job reads the same existing Secret as the proxy. Its request headers
and API host follow the GitHub Copilot provider in LiteLLM 1.110.4 for this
personal account. Recheck them on provider upgrades.

The sync selects picker-visible chat models with an allowed policy and a
supported endpoint. It uses `chat` when Chat Completions is available and
`responses` for Responses-only models. Use the exact `github_copilot/<id>`
from LiteLLM. Council clients using Chat Completions need a chat model.

Before discovery and before each inference probe, the job checks the
personal subscription via GitHub's `/copilot_internal/user`. It requires
chat access, token billing and disabled overage for chat and premium
interactions. Unverified billing stops the run. Exhausted credits defer
new probes until a later run. The GitHub account budget enforces the
spending limit for normal requests. The CronJob cannot enforce a budget
on client traffic or change GitHub billing settings.

New IDs and endpoint changes require a nonempty reply and can consume
included AI credits. Stable and ineligible models receive no inference
probes. Removal requires two matching lists of eligible models, including
when a model disappears, becomes hidden or loses policy access. An empty
or disjoint list or a large loss blocks changes. The job
only manages unique DB rows whose public name matches the provider model,
without custom keys, credentials or endpoints. Check the job logs for
unresolved probes. A successful catalog check cannot guarantee liveness
between changes. The Model Health dashboard shows actual traffic failures.

Two env vars wire that mount up, and the split between them matters:

| Var | Value | Why |
| --- | --- | --- |
| `GITHUB_COPILOT_TOKEN_DIR` | `/tmp/github_copilot` | where litellm **writes** and refreshes the short-lived `api-key.json` — must be writable |
| `GITHUB_COPILOT_ACCESS_TOKEN_FILE` | `/etc/copilot/access-token` | an **absolute** path, so it reads the read-only Secret mount (`litellm-copilot-token`) and ignores `token_dir` |

The retired `gpt-5.4` and `claude-sonnet-4.6` IDs stay excluded even if
they return to the catalog. GitHub can bill usage, including probes,
independently of the spend shown in LiteLLM. The NIM job still maintains the
local price override described in [Copilot models are priced at 0](#copilot-models-are-priced-at-0).

### Provider egress goes through the in-cluster VLESS gateway

`HTTPS_PROXY: http://wg-vless-gateway-proxy.vpn.svc.cluster.local:1080`, plus a
`NO_PROXY` list.

NVIDIA blocks this ISP's IP range at the edge — **451 before authentication**,
so even an unauthenticated `curl` gets it. Proven from inside this pod: direct
→ 451; through the gateway with the same key → 200 and 102 models.

Two details that are easy to get wrong:

- **`http://`, not `socks5://`.** xray's `:1080` answers HTTP `CONNECT`, and
  this image ships no `socksio`, so a `socks5://` URL raises `ImportError` at
  import time.
- **Only `HTTPS_PROXY`, never `HTTP_PROXY`.** The `mcp_servers` below are
  plain `http://` cluster URLs and must stay direct. `NO_PROXY` additionally exempts
  cluster DNS suffixes, the Postgres endpoint, and the two Copilot API hosts
  (`api.githubcopilot.com`, `api.github.com`) — Copilot is reachable directly
  and does not need the hop.

The sync CronJob carries the **same** `HTTPS_PROXY` for the same reason. It is
unaffected for its own traffic: it talks to litellm over `http://litellm:4000`,
which `https://`-only proxying leaves direct.

## MCP gateway

`proxy_config.mcp_servers` in [`application.yaml`](application.yaml) registers the
upstream MCP servers so LiteLLM re-exposes their
tools through its own MCP gateway at `/mcp`:

| Name | Upstream URL |
| --- | --- |
| `jira` | `http://mcp-atlassian-jira.mcp.svc.cluster.local:8000/mcp/jira` |
| `confluence` | `http://mcp-atlassian-confluence.mcp.svc.cluster.local:8000/mcp/confluence` |
| `gitlab` | `http://mcp-gitlab.mcp.svc.cluster.local:3002/mcp` |
| `basic_memory` | `http://basic-memory-router.mcp.svc.cluster.local:8000/mcp` |
| `kubernetes` | `http://mcp-kubernetes.mcp.svc.cluster.local:8080/mcp` |
| `grafana` | `http://grafana-mcp.mcp.svc.cluster.local:8000/mcp` |
| `home_assistant` | `http://192.168.99.89/api/mcp` |
| `yandex_direct` | `http://mcp-yandex-direct.mcp.svc.cluster.local:8000/mcp/yandex-direct` |

`home_assistant` connects directly to the native MCP integration on the separate
Home Assistant host, using Streamable HTTP on port 80. It does not require the
held-back `mcp/homeassistant` deployment or the MCPO OpenAPI bridge. Its existing
Home Assistant bearer token is stored as `HOME_ASSISTANT_TOKEN` in the out-of-band
`litellm-env-secret`; `auth_value: os.environ/HOME_ASSISTANT_TOKEN` resolves it at
startup. Add that key before syncing this Application. As with the other shared
home services, `allow_all_keys: true` grants authenticated LiteLLM keys access to
the tools exposed by Home Assistant. The scoped gateway endpoint is
`https://litellm.whitediver.keenetic.link/mcp/home_assistant`.

`yandex_direct` serves the personal [Yandex Direct MCP](../../mcp/yandex-direct/README.md).
It exposes the upstream tools, including account connection, before a Yandex
token is present. Its stored Yandex account is shared by authorized clients.
The direct authenticated endpoint remains available separately from LiteLLM.

`basic_memory` does not point at one instance. It sends the caller's own
`X-BM-Token: ${BM_TOKEN}` (a `scope: user` env var, filled by each user in the UI
at `/ui/mcp-servers?fill_env_vars=<server_id>`) to a small nginx router, and the
router picks that user's Basic Memory instance by the token. Because every user
writes their own value, the token, not the instance name, is the credential. Until
a user has stored a token, tools still list but calls get `412`, or `403` from the
router. litellm cannot health-probe a server that needs a per-user value, so its
health shows `unknown`. See
[`mcp/basic-memory/README.md`](../../mcp/basic-memory/README.md#per-user-routing-behind-litellm).

`basic_memory` carries a pinned `server_id`. Without it litellm derives the id of a
config-defined server from a hash of `name|url|transport|auth_type|alias`, and the
stored per-user tokens are keyed by that id: changing the `url` would silently
detach every family member's token. The pinned value is the id the tokens were
stored under (pinning a different one would also detach them). Since 2026-11-08
`basic_memory` is the only way into Basic Memory: the old
`dev.whitediver.keenetic.link/mcp/basic-memory` ingress is gone.

`gitlab` differs: port `3002` (its token-injector sidecar adds the `Private-Token`)
and the app serves at `/mcp` (its ingress rewrites `/mcp/gitlab`→`/mcp`), not
`/mcp/gitlab` like the atlassian pair.

Cross-namespace, so the `.mcp.svc.cluster.local` FQDN is required. Talking to the
ClusterIP directly bypasses the ingress basic-auth (same as `mcpo` does), and
`transport: http` matches the streamable-http those servers run with. `gitlab` is
excluded from the `mcp` app-of-apps but is live (applied push-based out-of-band,
merged with the live `hostAliases` — see
[`mcp/gitlab/README.md`](../../mcp/gitlab/README.md)), so it's listed too.
Skipped: `mcpo` (an MCP→OpenAPI proxy, not an MCP server) and
`graphiti`/`homeassistant` (still held back in the `mcp` app-of-apps `exclude`
glob — see [`mcp/README.md`](../../mcp/README.md)).
Add a server here as it comes online — note the name key can't contain `-`
(litellm rejects it; use `_`), even though the URL can.

## Postgres — migrated to CloudNativePG (2026-07)

`db.endpoint` now points at the **CloudNativePG** read-write service
**`litellm-pg-rw`** (`Cluster` `litellm-pg`, operator in `cnpg-system`), not the
old hand-rolled `litellm-postgres` Deployment. `db.useExisting`, the
`litellm-db` Secret (user/password) and `db.database` are unchanged — only the
endpoint moved — so rollback is reverting that one value; the old
`litellm-postgres` Deployment + its `hostPath` data are kept intact until the
CNPG DB is trusted.

Storage until 2026-09-15 followed n8n (see `ai/n8n/README.md`): CNPG runs Postgres as
**uid 26** and the cluster `local-path` class was unusable (exfat/tmpfs), so the
DB used a **static `local` PV on the ext4 root disk** — `/var/lib/litellm-pg` on
**kube-worker-3** (where litellm serving + the old DB already live), pre-created
`chown 26:26 chmod 700`, StorageClass `litellm-pg-local` + PV `litellm-pg-local-1`.

**Moved to the SSD on the same node (2026-09-15).** `storage.storageClass:
local-ssd` is the USB SATA SSD on kube-worker-3 (see
[`platform/local-path`](../../platform/local-path/README.md)). The procedure is
the CNPG-native one from [`apps/vikunja/README.md`](../../apps/vikunja/README.md)
→ *Moved to worker-3's SSD*: `instances: 2` on the new class plus
`primaryUpdateMethod: switchover`, then back to 1 once `status.currentPrimary`
is the SSD instance.

One difference from vikunja/grafana: both instances live on kube-worker-3, so
there was no node to add. The rolling update that carries the switchover is
triggered by rewriting the hard `nodeSelector` as the equivalent `nodeAffinity In
[kube-worker-3]`. The constraint is unchanged, but the pod spec differs.
`podAntiAffinityType` is the default `preferred`, so two instances can share the node.

The old class and PV (`db-cnpg/storage.yaml`) were removed from git the same day.
Argo pruned them, and `Retain` left `/var/lib/litellm-pg` on the SD for a manual `rm`.
Pre-move counts: 25 virtual keys, 2 users, 85 models; `LiteLLM_SpendLogs` 18421
and growing. All matched on `litellm-pg-2` after the switchover. LiteLLM logged
about a second of `FATAL: the database system is shutting down` while the old
primary stepped down, did not restart, and `/health/readiness` reports
`db: connected`.
`Cluster` `litellm-pg`: 1 instance, image `postgresql:15.18`,
`enableSuperuserAccess: true`. Password reuse: Secret **`litellm-pg-app`**
(`kubernetes.io/basic-auth`, `username=litellm` + the existing `litellm-db`
password) — CNPG adopts the `<cluster>-app` secret so the role keeps the same
password. Out-of-band prereqs (not in git): that secret + the `chown` of the
data dir; CNPG CRDs must already be installed (`platform/cnpg-operator/`).

### Old plain Postgres — RETIRED

The old single-replica `postgres:15` Deployment + Service have been **removed**
from [`db/postgres.yaml`](db/postgres.yaml), which now holds only the still-used
`litellm-db` Secret (litellm reads user/password from it). The old DB ran on a
`hostPath` — `/var/lib/litellm-postgres-data` on **kube-worker-3** — which is
**left on disk** as a rollback safety net (revert the endpoint + re-add the
Deployment to bring it back); reclaim it once the CNPG DB is trusted.
[`db/nim-sync-cronjob.yaml`](db/nim-sync-cronjob.yaml) stays — it talks to
litellm's API, not Postgres.

[`db/nim-sync-cronjob.yaml`](db/nim-sync-cronjob.yaml) syncs the NVIDIA NIM model
catalog into the DB every 3h via `POST /model/new` (ported from the corporate
instance, secret refs adapted to the home split of master key vs provider keys).
It relies on `general_settings.store_model_in_db: true` (set in
[`application.yaml`](application.yaml)) — without it the endpoint 500s with
"Set 'STORE_MODEL_IN_DB=True'".

It also **prunes**: after adding, it `POST /model/delete`s any `nvidia_nim/<id>`
that is gone — either no longer in the freshly-fetched catalog, or still listed but
**dead when called**. Without pruning litellm keeps the DB registration and the
council keeps calling a dead id — the "models time out / glitch" symptom (a
`mistral-large-3` EOL on 2026-07-23 was the first case). Scope guards: only **DB**
rows (`model_info.db_model` true in `/model/info`) with
`litellm_params.model == "nvidia_nim/<id>"` — never the `nvidia_nim/*` wildcard,
its config-backed expansions, or `github_copilot/*`. An empty or invalid catalog blocks NIM additions and pruning and marks the
run failed. Copilot discovery runs independently.
The `litellm-council` plugin's `/litellm-council:doctor` command is the client-side
backstop for the same rot.

### Liveness probe: the catalog is not a health signal

Until 2026-10-30 the prune only diffed against `/models`, on the assumption that
NVIDIA drops a dead model from the catalog (true for `mistral-large-3`, which went
`410 Gone` and left `/models`). It is not the general case: on 2026-10-30 **54 of the
85** catalog ids were dead when called — `yi-large`, `fuyu-8b`, `llama2-70b`, `dbrx`,
`kimi-k2.6`, `nemotron-4-340b`, every `palmyra`, `nvclip`, `arctic-embed-l` … — while
`/models` still listed them. The Job ran green every 3h with `0 pruned`, and it kept
**re-adding** them too, since anything in the catalog it did not have counted as
new — a manual delete lasted at most until the next run.

So every catalog id is now called once per run, directly against NVIDIA with the
Job's key, before anything is added or pruned:

| Answer | Read as |
| --- | --- |
| `404` with `Function '<uuid>': Not found for account '…'`, or `410` | **dead** — not added, pruned if registered |
| `404 page not found` (plain text) | route miss — try the next endpoint |
| 2xx with nonempty `choices` or embedding `data` | ok, register if new |
| HTTP 400 with `DEGRADED function cannot be invoked` | unknown, hide after two consecutive matching probes |
| All other responses, including 400/422, timeouts and rate limits | unknown, keep existing registrations and skip new ones |

A route miss on chat is common for embedding models. The probe tries chat,
embeddings and completions in that order on bare 404s. Specialized models can
reject the probe input with 400 or 422 even when available.

NVIDIA can keep a temporarily unavailable model in the catalog for hours.
On the second consecutive HTTP 400 with the explicit `degraded` reason, the
job removes its managed LiteLLM registration. It continues probing the catalog
id every three hours and restores the registration on the first valid response.
The model stays `unknown` in the probe history, with `registered=0` while hidden.
The removal counts toward `pruned` and has a separate log message.

### Model monitoring

Each run writes one `nim_sync` summary and a `nim_model` point per catalog or
registered NIM id to InfluxDB database `litellm` (90 days). The points share
the completion timestamp. The per-model fields include the last endpoint tried,
HTTP code (0 for no HTTP response), a short reason, cumulative request time
and whether the latest LiteLLM snapshot lists the id. Provider bodies and
credentials are excluded. The personal Grafana dashboard `litellm-model-health`
in folder AI combines these probes with actual LiteLLM traffic from
`litellm-pg`. Copilot and Whisper are observed via traffic only.

Check the last completion first. A gap over four hours warrants inspecting the
CronJob and the metrics writer. No positive probes, skipped mass pruning,
failed mutations and metrics write errors fail the job. Individual unknown
responses are visible separately from a failed sweep.

The DB snapshot the prune deletes from (`/model/info`) is read **after** the
sweep, not before it, so a row changed in the UI during the minutes-long sweep is
judged as it is now.

The probe also records **what the model is for**. The endpoint that answered `2xx`
(`chat`, `embedding` or `completion`) is written into `model_info.mode`, on
`/model/new` and as a diff-only PATCH like the limits below. LiteLLM passes `mode`
through to `/v1/models`. Clients should use the matching endpoint.
An inconclusive probe preserves the previous mode.

Guards, one per kind of stale:

- **Missing from the catalog**: `PRUNE_CAP = max(15, catalog // 4)` — if more than
  that are missing, the catalog probably came back short, so that kind is skipped
  rather than mass-deleting good models. It scales with the catalog rather than a
  flat 15 because the 451 outage left a 24-model backlog that a flat 15 refused to
  touch forever; the floor of 15 still blocks a mass delete if NVIDIA ever answers
  with a handful.
- **Dead by probe**: no cap — each one is a per-model 404 from NVIDIA, and the first
  sweep had 54 at once, which any cap sized for a short catalog (21 at 85) would
  have blocked forever. Instead that kind is skipped when **not a single** model
  answered ok in the run: then the account or NVIDIA is broken, not the models.
- **Repeated DEGRADED** — the previous probe must match the exact model id and
  timestamp of the latest `nim_sync` point in InfluxDB. A failed previous run,
  missing history, a read error or any intervening result skips this removal.
  The job never searches further back for a matching failure.

All three prune paths require at least one confirmed response in the current run.
A removed id must pass a new probe before clients can use it again.

Four workers share one start limiter across all endpoints. The default
`PROBE_GAP_S` of four seconds limits starts to 15 per minute. A slow model
can take up to `PROBE_TIMEOUT_S` (60 seconds per socket operation) while
other probes continue. The Job has a 90-minute deadline and one retry.

### Price, rpm and token limits on the NIM models

Since 2026-10-24 the same Job also writes price, `rpm` and (where known) token
limits onto every NIM model it manages: on `/model/new` for new ids, and as a
diff-only `PATCH /model/{id}/update` for rows that already exist. A row already
carrying the target values is not written, so a steady-state run issues no
PATCH.

**NVIDIA has no API for any of this** (checked 2026-10-24): `/v1/models`
returns only `id`/`object`/`created`/`owned_by` (`created` is the same constant
on every entry), and chat responses carry no `x-ratelimit-*` headers — only
`Nvcf-Reqid` / `Nvcf-Status`. So the values are set by policy, not read:

| Field | Where | Value | Source |
| --- | --- | --- | --- |
| `input_cost_per_token`, `output_cost_per_token` | `litellm_params` | `0.0` | the hosted API is free, no per-token billing |
| `rpm` | `litellm_params` | `NIM_RPM` env, `35` | undocumented free tier, ~40 RPM, varies with model and load |
| `max_input_tokens`, `max_output_tokens` | `model_info` | per model | `featured-models.json`, only the few models listed there |

Notes on each:

- **Price on `litellm_params`, not `model_info`.** In 1.106.2 a PATCH silently
  drops `*_cost_per_token` from `model_info` (`without_server_derived_pricing`
  treats it as display pricing echoed from the cost map); a deployment's own
  price belongs on `litellm_params`, and LiteLLM mirrors it into `model_info`.
  Before this, LiteLLM's cost map knew only the three rerank ids above, so chat
  calls had no price at all and were logged with `spend = 0` by default. The
  number does not change; it is now explicit.
- **`rpm` is metadata until enforcement is on.** Without
  `router_settings.optional_pre_call_checks: [enforce_model_rate_limits]` the
  router only uses `rpm` to pick between deployments of one model group, and
  each NIM group has exactly one. Enforcement is deliberately **not** enabled:
  peak NIM traffic through this proxy was 28 requests in one minute
  (2026-08-19), 3 requests in the 30 days to 2026-10-24, and no NIM `429` on
  record; enabling it changes `proxy_config`, which restarts the proxy
  (`Recreate`, a boot of up to 15 min, MCP `502` meanwhile — see above). Turn it
  on when NIM `429`s show up or one model gets near 30 req/min. It is also not
  known whether NVIDIA counts the limit per model or per key; if per key, a
  per-deployment `rpm` cannot protect it, and a virtual key's `rpm_limit` on the
  key the council uses is the right tool.
- **Token limits come from an undocumented asset**,
  `https://assets.ngc.nvidia.com/products/api-catalog/featured-models.json`
  (4 models on 2026-10-24, `context` + `max-output`). It spells ids differently
  from the catalog (`z-ai/glm-5-3` vs `z-ai/glm-5.3`), so ids are matched after
  mapping `.` and `_` to `-`. Best-effort: when it is unreachable, token limits
  are left as they are; price and `rpm` do not depend on it. Everything not
  listed there keeps no token limits rather than a guessed one.
- **A `model_info` PATCH also lands in the proxy's in-memory cost map**, keyed
  by `litellm_params.model`. It outlives deleting and re-adding the model, and
  `/model/info` keeps showing it until the proxy restarts, even though the DB row
  no longer has it. Do not experiment with made-up values on a live model.
- **The catalog lists ids this account cannot call.** `google/gemma-3-4b-it` is
  in `/models` but answers `404 Function '…': Not found for account`
  (2026-10-24). Only a successful probe makes a new id eligible.

### Copilot models are priced at 0

Since 2026-10-25 the Job also zeroes the price of every `github_copilot/*` DB
row for local accounting. LiteLLM's cost map in 1.106.2
prices these ids at the upstream vendor's API rates — `claude-sonnet-4.6` at
$3 / $15 per M tokens plus cache read/write, `gpt-5.4` at $2.50 / $15 plus a
higher tier above 272k tokens. Measured 2026-10-25: a 10 + 4 token call to
`github_copilot/claude-haiku-4.5` logged `spend = 3e-05`; after the override
the same call logged `0`.

History is clean and needs no fix. All earlier Copilot rows in
`LiteLLM_SpendLogs` (last one 2026-09-24) carry `spend = 0`, because the cost
map entry they resolved to had no prices yet — the 2026-09-24 row's
`model_map_information` shows the `github_copilot/gpt-5.4` entry with every
price `null`. The prices arrived with a later chart bump, before any Copilot
call had been made on it.

How the override works:

- **Which fields:** every numeric field with `cost` in its name that
  `/model/info` shows non-zero in the row's `model_info` — that is where it
  displays cost-map pricing — so cache and `*_above_272k_tokens` tiers are
  zeroed too, and any price the cost map adds later is picked up by the next
  run.
- **Where:** on `litellm_params`, for the same reason as the NIM price (a PATCH
  drops prices from `model_info`). LiteLLM mirrors the zeros into `model_info`.
- **Idempotent:** the diff is taken against `litellm_params`, so a zeroed row
  produces no PATCH even if some tier is not mirrored back.
- **New rows** receive zero base prices at registration. The NIM job
  reconciles additional local cost fields on its next run.
- **Scope** covers all DB rows with a `github_copilot/` provider model.
  The local zero price has no effect on GitHub AI credit usage.

`ttlSecondsAfterFinished: 86400` on the job template: failed sync jobs linger
(`failedJobsHistoryLimit: 3`) and Argo CD aggregates child-Job health, so a
transient failure (e.g. the 2026-07-16 power-loss/read-only-fs window on
worker-3) kept the `litellm` app **Degraded** long after recovery. The TTL
self-cleans finished jobs after 24h; it only applies to jobs created after the
change — stale failed jobs need one manual
`kubectl -n litellm delete job <litellm-nim-sync-...>`.

> **Deleting the failed Job does not clear `Degraded` — only the next
> successful scheduled run does.** Argo CD 3.4 also health-checks the
> **CronJob itself**: `status.lastScheduleTime` newer than
> `status.lastSuccessfulTime` reads as Degraded, and neither deleting the failed
> Job nor a manual `kubectl create job --from=cronjob/...` touches those fields
> (a manual Job has no owner reference, so it never updates the CronJob status).
> Observed 2026-08-13 during the 1.90.0 → 1.96.2 bump: the 15:00 sync ran into
> the `Recreate` restart window and failed, and the app stayed Degraded through
> `refresh=normal`, `refresh=hard` and a full `argocd-application-controller`
> restart — a fresh controller with a cold cluster cache still reported it. It
> cleared by itself at the 18:00 run. So: check the two CronJob timestamps
> before hunting for a broken workload.

## Backups

[`db/backup.yaml`](db/backup.yaml) — a nightly (03:45) `pg_dump | gzip` CronJob
(`litellm-db-backup`) of the CNPG DB → PVC `litellm-pg-backup` on the shared
`smb-pgbackup` StorageClass, landing in the unified
`smb-csi/postgres-backups/litellm/` (14-day retention, restore with `gunzip … |
psql -h litellm-pg-rw -U litellm -d litellm`). The `smb-pgbackup` class itself
is defined in `ai/n8n/` (first mover) — a cross-app dependency, so this needs
n8n deployed too. Trigger now: `kubectl -n litellm create job
--from=cronjob/litellm-db-backup litellm-db-backup-now`.

Since 2026-09-15 the job dumps as the CNPG superuser (`litellm-pg-superuser`)
under `bash -o pipefail`, and replaces the day's file only after the
`dump complete` footer is found. The old `sh -e` pipeline exited 0 on a failed
`pg_dump`, which silently emptied vikunja's backups for five weeks. See
[`apps/vikunja/README.md`](../../apps/vikunja/README.md) → *Nightly dump was silently empty*.

## Ingress timeouts — slow reasoning models

The ingress carries two annotations:

```yaml
nginx.ingress.kubernetes.io/proxy-read-timeout: "600"
nginx.ingress.kubernetes.io/proxy-send-timeout: "600"
```

Without them nginx-ingress uses its 60s default `proxy-read-timeout`. The
council (`litellm-council` plugin) sends **non-streaming** requests, so nginx
must hold the connection open until the model finishes the *whole* completion.
Slow reasoning backends (`z-ai/glm-5.2`, `qwen3-next-80b`) on a large diff
routinely run past 60s, and nginx would return **504 Gateway Timeout** — the
"other models periodically 504" symptom. 600s (10 min) is the LLM-gateway norm
and covers the worst case. A per-ingress annotation overrides the controller
default regardless of any global value. (Streaming clients don't hit this — each
chunk resets the read timer — but the council isn't one.)

This does **not** cover long speech-to-text. A transcription answers only when
the whole recording is done (hours for an hour-long call), so long recordings
must come from inside the cluster — see
[Self-hosted speech-to-text](#self-hosted-speech-to-text-localwhisper-large-v3-turbo).

## Router retries and timeout — the "nemotron times out" report (2026-09-04)

```yaml
router_settings:
  num_retries: 0
  timeout: 280
```

Symptom as reported: `nvidia/nemotron-3-super-120b-a12b` "times out", supposedly
only on long prompts. Measured from inside the `litellm` pod, that diagnosis was
wrong on every count:

| test (through the wg-vless egress) | result |
| --- | --- |
| 90 KB prompt, non-streaming | 200 in 3.0s |
| streamed completion | 200, **392 KB** in 52s |
| 3000-token completion, direct to NIM | 200 in 39s |
| same through the proxy | 200 in 74s |
| 120 KB prompt via the council's own client | 200 in 29s |

So there is no 16 KB volumetric freeze (392 KB crossed the tunnel in one
response) and no 60s wall — the ingress annotations above already handle that,
and the council doesn't even use the ingress, it talks to a `127.0.0.1:4000`
port-forward.

What `LiteLLM_SpendLogs` actually shows for that model: 227 successes, **zero**
failures worth the name, and a duration that tracks `completion_tokens`, not
prompt size — the 897s worst case had a 1.5K-token prompt and a 7.7K-token
completion. Weekly p95/max:

| week | avg completion tok | max | p95 dur | max dur |
| --- | --- | --- | --- | --- |
| 2026-07-27 | 5802 | 27396 | 351s | 485s |
| 2026-08-03 | 7957 | 24172 | 887s | 897s |
| 2026-08-17 | 5832 | 32768 | 288s | 726s |
| 2026-08-24 | 2818 | 9142 | 139s | 275s |
| 2026-08-31 | 2990 | 6738 | **96s** | 180s |

The model is simply a slow reasoning model that ran away to its 32768-token
ceiling, at 9–80 tok/s on the free tier. Nothing timed out server-side; the
*client* gave up at its 300s `AbortSignal`, which is why the proxy logs
successes while the user sees "timeout". The drop after 2026-08-17 is the
`litellm-council` plugin learning to cap `max_tokens` at what its deadline can
pay for — that fix is client-side and already landed.

What was still wrong here: with `num_retries` unset, LiteLLM falls through
`num_retries → litellm.num_retries → openai.DEFAULT_MAX_RETRIES` and lands on
**2**, so a slow call could be attempted three times, and with
`litellm.request_timeout` at its 6000s default nothing bounded any of them. A
call the client abandoned at 300s kept generating for another ten minutes and
could be retried twice more — pure waste of a 40 RPM free tier, and the
mechanism that produced the 897s tail in the first place.

`timeout: 280` sits just under the council's 300s client deadline so the proxy
owns the failure and records it, instead of the client aborting silently while
the server grinds on. `num_retries: 0` because retrying a multi-minute reasoning
completion helps nobody and a 429 retry on the free tier makes things worse.

Both are `router_settings`, read at
`proxy_server.py: router_settings = config.get("router_settings")` and applied
to the Router — the per-model NIM entries live in the DB (written by
`litellm-nim-sync`), so a router-level default is the only place to set this
once for all of them.

The one deliberate exception is `local/whisper-large-v3-turbo`, which sets its
own `timeout: 18000` in `litellm_params`. A per-deployment timeout outranks this
router default; see
[Self-hosted speech-to-text](#self-hosted-speech-to-text-localwhisper-large-v3-turbo).

## Smoke test

```sh
kubectl -n litellm port-forward svc/litellm 4000:4000 &
curl -s localhost:4000/v1/models -H "Authorization: Bearer <masterkey>"
curl -s localhost:4000/v1/chat/completions -H "Authorization: Bearer <masterkey>" \
  -d '{"model":"<org>/<model-from-v1-models>","messages":[{"role":"user","content":"hi"}]}'
```
