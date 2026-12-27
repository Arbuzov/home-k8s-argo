# n8n

Workflow automation, backed by CloudNativePG (PostgreSQL 17) and Redis. The
chart is `8gears/n8n` from the 8gears OCI registry.

## n8n 3 and PostgreSQL 17

The `n8n-db` Application owns two separate clusters. The live endpoint is
`n8n-pg17-rw`. The hibernated `n8n-pg` retains the PostgreSQL 15 data at
cutover. Keep the old cluster and its PVC until the rollback window closes.
Removing its manifest triggers Argo CD pruning.

Before bootstrapping `n8n-pg17`, provision the `n8n-pg17-login` basic-auth
Secret in the n8n namespace with username `n8n` and the password already in
`postgres-n8n`. Keep the original encryption key. The database backup job
uses `n8n-pg17-superuser` and a PostgreSQL 17 client.

Upgrade the database and application in a maintenance window. Hold Argo CD
auto-sync on the parent and children, pause backups, stop incoming work,
drain the queue and stop all n8n processes before the final dump. Restore
into the empty PostgreSQL 17 database and verify counts, ownership and
credential access. Validate 2.50.20 before starting 3.7.6. Only enable the
new manifests after verifying the new database. Syncing both Applications
alone does not migrate data. Start main before worker and webhook, then
resume backups and reconciliation. Keep the export job on the same version.

To roll back, stop writers first. Preserve any new data and account for
changes since cutover before restoring a matching pre-upgrade database,
user directory and encryption key. To return to 15, wake the old cluster
and wait for readiness before switching **all** database references back,
including both backup jobs and the superuser Secret. Use the matching
application version. Reverting an image alone cannot undo migrations.

All three processes import the main ConfigMap. Set queue mode there so
scheduled and manual runs reach the same worker as webhook executions.
The worker limit increases to 768 MiB for this load. Keep the previous
300-second Code task timeout instead of the new 60-second default.
Keep filesystem storage for binary data. Every process mounts the same
PVC at `/home/node/.n8n` on worker-3. Back up that volume separately
from the database. The export job runs on worker-3 to reuse the exact
application image already cached on the node.

## Landing page

The Homepage tile links to `/`. The `n8n-personal` Ingress redirects only
that exact path to the Personal project's workflow folders. The target uses
HTTPS explicitly because Keenetic terminates TLS before ingress-nginx.
Overview remains available at `/home/workflows`. If the personal project
is recreated, update the project ID in the redirect URL.

The separate `n8n-landing` Application manages the redirect and the editor
login scripts. Changing the redirect alone leaves the n8n processes running.

## Owner sign-in with OpenID Connect

The editor loads [an external hook](landing/hooks.js) adapted from
[sequring/n8n-oidc](https://github.com/sequring/n8n-oidc/tree/a559a47f6ae453fc457d8ac1b21f1b7f0404125f)
under the [MIT license](landing/LICENSE.md). It adds a sign-in button beside
the existing password form. The hook never creates accounts, changes roles,
or claims a new installation. Only an existing, enabled owner can use it.
Local MFA users and instances that require MFA must use the regular login.
The normal form remains available at `/signin?showLogin=true`.

The client uses the image's `openid-client` for discovery, authorization
code exchange with PKCE and ID token validation, including signature checks.
Both the subject from the configured issuer and the verified email must
match the owner. Use the provider's stable subject for this client.
The editor keeps each login attempt in memory for up to five minutes and
binds it to a secure host-only cookie. This assumes one editor replica.
After a restart, start a fresh sign-in. Successful login returns to `/`
and the existing Personal redirect.

1. Register a dedicated Google web client with issuer
   `https://accounts.google.com` and the exact callback
   `https://n8n.whitediver.keenetic.link/auth/oidc/callback` and scopes
   `openid email`. The provider must support PKCE S256 and include
   `sub`, `email` and boolean `email_verified` in the ID token. The callback
   for Google Drive workflow credentials is separate.
2. Provision Secret `n8n-owner-sso` in namespace `n8n` outside Git.
   In a private directory outside the checkout, prepare one file per
   value with no trailing newline and run the following command.

   ```sh
   kubectl --context kubernetes-local -n n8n create secret generic n8n-owner-sso \
     --from-file=issuer --from-file=client-id --from-file=client-secret \
     --from-file=owner-email --from-file=owner-sub
   ```

   Only main receives these values. Optional Secret
   references keep local login available when the Secret is missing.
   Restart main after changing the Secret. Never put client credentials
   in Helm values, the ConfigMap or the shared data volume.
3. The two Applications sync independently. Stage the versioned ConfigMap
   before merging the change that mounts it. On first installation, run
   the following from the repository root. Argo CD adopts the ConfigMap
   when `n8n-landing` syncs.

   ```sh
   kubectl --context kubernetes-local -n n8n create configmap n8n-owner-sso-v1 \
     --from-file=ai/n8n/landing/hooks.js --from-file=ai/n8n/landing/identity.js \
     --from-file=ai/n8n/landing/login.js
   ```

   Chart 2.1.1 includes a checksum of
   all values in the worker and webhook pod templates. Allow a short
   interruption to all three processes and drain running jobs before a
   chart change. When changing the scripts, restart main once the new
   ConfigMap has synced. The hook is loaded at startup.
4. Verify `[owner-sso] Login routes registered`, a redirect from
   `/auth/oidc/login` to the expected issuer's authorization endpoint,
   rejection of a callback without state, and both login methods.
   Confirm the owner can still open Personal and no new person was created.
   Use the upgrade checks below before changing versions. The hook uses
   n8n's internal `PersonRepository`, `MfaService` and `AuthService`.

To disable SSO, remove the PostSync check, hook environment variables
and `owner-sso` mount and volume from main, then sync and verify password
login before removing the ConfigMap. Disabling the provider alone does
not revoke existing n8n sessions.

### Automated sign-in checks on upgrades

Before merging an upgrade, wait for [n8n owner sign-in](../../.github/workflows/n8n-owner-login.yml)
to pass. It runs for pull requests and pushes to `main` touching
`ai/n8n/` or the workflow itself. Use **Run workflow** to repeat it.
The check reports a status on the PR. Branch protection is separate.

The [integration test](tests/owner_login.py) starts the image from the
Application on an ARM64 Linux runner with disposable SQLite storage. It
reads the hook settings and Secret key mapping from Helm values. A local
HTTPS [test issuer](tests/provider.py) supplies temporary credentials and
signed ID tokens. Chromium clicks the Google button in the real editor.
The test checks PKCE, the existing owner's session and access to workflows,
denials for incorrect identity or token claims, and the password fallback.
It needs no Google account, cluster access or repository secrets.

After a full sync of the `n8n` Application, Argo CD runs
`n8n-owner-login-check` against the live editor service. It checks the
sign-in script, rejection of a callback without state, and the Google
authorization URL, callback, scopes, PKCE and secure cookie. It stops
before following the redirect. The expected callback is the URL registered
in Google, independent of the editor's base URL. Only an interactive login
can confirm the real Google account, consent screen, client secret and
external ingress.
Repeat that check after changing Google credentials or the public URL.

The Job runs next to the editor to reuse the exact image already on
the node. Pulling the full image again on a small worker can exhaust
the check's three-minute deadline. Reserve 20m CPU and 32 MiB of
request headroom there. If the chart changes, verify that the editor
pod still has the labels selected by the Job's affinity.

A failed PostSync check marks the sync as failed and keeps the Job for
diagnosis. It does not roll back the database or stop the running editor.
Use the password form and inspect the failed pod and editor logs. After
fixing the cause, run a full sync to retry. Successful Jobs are deleted.

```sh
kubectl --context kubernetes-local -n n8n logs -l job-name=n8n-owner-login-check --prefix
kubectl --context kubernetes-local -n n8n logs deploy/n8n | grep -F '[owner-sso]'
```

## Required out-of-band secrets

In addition to the database bootstrap Secret above, two Secrets must exist
in the `n8n` namespace **before** the Application syncs.

```sh
# 1. n8n encryption key — used to encrypt credentials at rest.
#    Generate once and never lose it (rotating it invalidates all
#    stored credentials in n8n).
kubectl -n n8n create secret generic n8n-secrets \
  --from-literal=N8N_ENCRYPTION_KEY="$(openssl rand -hex 32)"
# ⚠ MIGRATING an existing install: do NOT generate a fresh key — reuse the
#    one the running pods already use, or every stored credential in the DB
#    becomes undecryptable. See "Migrating to this layout" below.

# 2. Postgres credentials — used for database bootstrap
#    and by n8n (DB_POSTGRESDB_PASSWORD).
kubectl -n n8n create secret generic postgres-n8n \
  --from-literal=POSTGRES_DB=n8n \
  --from-literal=POSTGRES_USER=n8n \
  --from-literal=POSTGRES_PASSWORD="$(openssl rand -base64 24)"
```

If the namespace doesn't exist yet, run `kubectl create ns n8n` first
(Argo CD will create it on first sync, but the Secrets must precede it,
so do it manually here).

## Notes

- The Postgres `Secret` is **not** rendered by the chart anymore (the old
  inline `extraManifests` Secret was removed to avoid leaking the
  password into git). n8n reads the password via `secretKeyRef`.
- `N8N_ENCRYPTION_KEY` is referenced by all three n8n tiers
  (`main`, `worker`, `webhook`) via `extraEnv.valueFrom.secretKeyRef`.
- `DB_POSTGRESDB_PASSWORD` overrides `db.postgresdb.password` from the
  chart values — n8n picks env vars over file config. The `worker` and
  `webhook` tiers need this env explicitly too (`main` carries its own
  copy); without it they crash with
  `SASL: ... client password must be a string`.
- **Do NOT add `valuesObject` to the `helm:` block.** An empty
  `valuesObject` wins over `values`, and the chart silently renders its
  defaults (no worker/webhook/db tiers).
- `main.resources.requests.cpu` is `250m`, trimmed from `700m`: measured idle
  draw is ~43m, so the old request reserved most of a core for nothing and
  distorted scheduling on this cluster. Burst capacity is unaffected — the
  `1500m` limit still allows it. Trim the request, not the limit.

## Postgres storage (hostPath on kube-master) — RETIRED

> Superseded by CloudNativePG (see above). The `postgres-n8n` Deployment +
> Service have been removed from the manifest; the section below is kept as
> history. Its hostPath data (`/var/lib/postgres-n8n-data` on kube-master) is
> **left on disk** as a rollback safety net — reclaim it once the CNPG DB is
> trusted (`rm -rf` via a root pod, or leave it).

Postgres data lived on a **hostPath** — `/var/lib/postgres-n8n-data` on
kube-master, real local POSIX disk — **not** on `smb-pg` and **not** on the
cluster `local-path` class. Both of those are CIFS-backed here (uid forced to
`1000`, chown/chmod denied even as root), and Postgres **corrupts its WAL on
an ungraceful kill over CIFS**: `could not open file pg_wal/...: Invalid
argument` → recovery PANICs → crashloop. Local disk avoids that. The pod is
**pinned to kube-master** (`nodeSelector`) so the hostPath is always the same
physical disk; if the node is lost, rebuild from the nightly `pg_dump`.

The **`smb-pg` StorageClass is still defined in the manifest but is now
unused** (kept for reference / possible reuse). It was the previous attempt:
the underlying `smb-csi` share forces mode `0777` (chmod is a no-op) and
stores files `1000:1000`, while stock Postgres hard-refuses any PGDATA whose
mode isn't `0700`/`0750` with no flag to disable the check. `smb-pg`'s mount
options (`uid=999,gid=999,dir_mode=0700,file_mode=0600`) make the kernel
*present* the share as a `0700` dir Postgres owns, satisfying the check — but
the CIFS WAL corruption above made it unusable for a live DB.

Operational tuning on the Postgres Deployment:

- **Runs as `999:999`** (`runAsUser/Group`, `fsGroup: 999`). hostPath volumes
  are **not** chowned by `fsGroup`, so a root `initContainer` (`init-pgdata`)
  makes PGDATA owned `999:999` / `0700` before Postgres starts (it refuses
  otherwise). The initContainer is idempotent on restart.
- **`Recreate` strategy** so two postmasters never share one PGDATA, plus
  `-c synchronous_commit=off`.
- **Clean fast shutdown:** a `preStop` `pg_ctl ... -m fast` stop, and
  `terminationGracePeriodSeconds: 60` to let it finish before SIGKILL — the
  k8s default is a slow smart shutdown that hits SIGKILL and forces crash
  recovery (the long "not accepting connections") on the next boot.
- **`readinessProbe` is `pg_isready`** so the Service only routes once the DB
  actually accepts connections — n8n/backups don't hit a still-starting
  Postgres.
- **Guaranteed QoS** (`requests == limits`, `512Mi`/`500m`): it uses ~110Mi,
  so it's not OOMKilled at 512Mi and is evicted last under node memory
  pressure.

## Historical CloudNativePG migration (2026-07)

The DB is being moved off the hand-rolled `postgres-n8n` Deployment (above)
onto a **CloudNativePG** `Cluster` (`n8n-pg`; operator in `cnpg-system`). n8n
now connects to the CNPG read-write service **`n8n-pg-rw`** — the
`db.postgresdb.host` value and both backup CronJobs point there. User,
password (Secret `postgres-n8n`) and database name are unchanged, so **only
the host moved**; rollback is reverting that one value to `postgres-n8n`,
whose Deployment + hostPath data are kept intact until the new DB is trusted.

Same storage lesson as the hostPath section above, for the same reason: CNPG
runs Postgres as **uid 26**, and the cluster `local-path` class is unusable —
kube-master's backing disk is **exfat** and kube-worker-3's is **tmpfs**,
neither of which honours POSIX ownership/permissions (initdb dies with
`chmod ... Operation not permitted`). So CNPG gets a **static `local` PV on
the ext4 root disk**, the operator-native equivalent of the hostPath trick:

- `/var/lib/n8n-pg` on **kube-master**, pre-created `chown 26:26`, `chmod 700`.
- StorageClass `n8n-pg-local` (`no-provisioner`, `WaitForFirstConsumer`,
  `Retain`) + a matching `local` PV `n8n-pg-local-1` pinned to kube-master.
  Both were removed from git (`db/storage.yaml`) on 2026-09-15, after the move to
  `local-ssd` below. `Retain` left the directory on disk for a manual `rm`.
- `Cluster` `n8n-pg`: 1 instance, image `postgresql:15.18` (matches the
  source major), `storageClass: n8n-pg-local`, `enableSuperuserAccess: true`.
- Password reuse: Secret **`n8n-pg-app`** (`kubernetes.io/basic-auth`,
  `username=n8n` + the existing `postgres-n8n` password). CNPG adopts the
  `<cluster>-app`-named secret, so the `n8n` role keeps the same password and
  the host flip needs no credential change.

**Moved to worker-3's SSD (2026-09-15).** `storage.storageClass: local-ssd` is
the USB SATA SSD on kube-worker-3 (see
[`platform/local-path`](../../platform/local-path/README.md)); the reasons above
for avoiding `local-path` no longer apply there. The procedure is the CNPG-native
one from [`apps/vikunja/README.md`](../../apps/vikunja/README.md) → *Moved to
worker-3's SSD*:
1. `instances: 2` on the new class, with affinity widened from the hard
   `nodeSelector: kube-master` to `In [kube-master, kube-worker-3]`.
2. `primaryUpdateMethod: switchover`, so CNPG promotes the SSD replica.
3. Back to one instance, but only once `status.currentPrimary` is the SSD instance.

The n8n pods themselves already run on kube-worker-3, so the DB moves next to
its clients. The old `Retain` PV keeps `/var/lib/n8n-pg` on kube-master as a
rollback copy. Pre-move counts: 22 workflows, 17 credentials, 1 user;
`execution_entity` 11949 rows and growing. After the switchover `n8n-pg-2`
matched: 22 / 17 / 1, and executions had kept coming in (12074) while it
happened. The n8n pods logged DB errors only during the switchover and did not restart.

Out-of-band prerequisites (not chart-rendered — apply before the CNPG DB
comes up; CNPG CRDs must already be installed, see `platform/cnpg-operator/`):

```sh
# 1. app-user secret — reuse the existing password so only the host changes
PW=$(kubectl -n n8n get secret postgres-n8n -o jsonpath='{.data.POSTGRES_PASSWORD}' | base64 -d)
kubectl -n n8n create secret generic n8n-pg-app --type=kubernetes.io/basic-auth \
  --from-literal=username=n8n --from-literal=password="$PW"
# 2. ext4 data dir on kube-master owned by the CNPG uid (one-shot root pod):
#    mkdir -p /var/lib/n8n-pg && chown 26:26 /var/lib/n8n-pg && chmod 700 /var/lib/n8n-pg
```

Data move (quiesced, no lost writes): scale the three writers to 0 →
`pg_dump -Fc` the old DB → `pg_restore` into `n8n-pg` → flip the host → scale
back up.

The `Cluster` + StorageClass + PV live in [`db/`](db/), synced by a **separate
Argo Application** [`n8n-db`](application-db.yaml) (`path: ai/n8n/db`), kept out
of the n8n Helm app so a rendering change can't disturb the DB. That app uses
`ServerSideApply=true` + `ServerSideDiff=true` so Argo owns only the fields in
`db/cluster.yaml`; the ~40 spec fields the CNPG mutating webhook defaults
(`postgresql.parameters`, `probes`, `replicationSlots`, …) stay operator-owned
and don't show as drift. The two out-of-band prerequisites above (the
`n8n-pg-app` secret and the `chown 26:26` data dir) are **not** in git — apply
them before this Application first syncs on a fresh cluster. Removing the old
`postgres-n8n` Deployment/Service is a later follow-up, once the CNPG DB has
soaked.

## Historical registration (one-time)

The live `n8n` Argo Application predated this repo: its Helm values were
inline and hand-edited (plaintext secrets). Registering the `ai` app-of-apps
makes git authoritative and flips it in one sync. Do the secret prep first or
you lose DB **access** (the data itself is safe — `Retain` + same subDir —
but auth breaks):

```sh
# 1. Create n8n-secrets with the EXISTING encryption key (NOT a fresh one —
#    a new key makes every stored credential in the DB undecryptable):
kubectl -n n8n create secret generic n8n-secrets \
  --from-literal=N8N_ENCRYPTION_KEY='<your-existing-n8n-encryption-key>'

# 2. Make postgres-n8n an out-of-band Secret so prune won't delete it
#    (it holds the right POSTGRES_DB/USER/PASSWORD):
kubectl -n n8n create secret generic postgres-n8n \
  --from-literal=POSTGRES_DB=n8n --from-literal=POSTGRES_USER=n8n \
  --from-literal=POSTGRES_PASSWORD='<your-existing-postgres-password>'

# 3. Register the app-of-apps (one-time, like the apps/mcp/platform roots):
kubectl apply -f ai/bootstrap.yaml
kubectl -n n8n rollout status deploy/postgres-n8n
```

## Backups

Two nightly CronJobs write to the **shared Postgres-backup share**, 14-day
retention. That share is one place for *every* DB's backups: the
`smb-pgbackup` StorageClass (defined in this manifest) points at the `smb-csi`
share with `subDir: postgres-backups/${namespace}`, so n8n's PVC `n8n-pg-backup`
lands in `smb-csi/postgres-backups/n8n/` and any future DB (e.g. litellm) that
uses the same class lands beside it under its own namespace. Both jobs
retry/wait because Postgres on CIFS can be mid-restart. The `n8n-backup`
(export) job sets
`enableServiceLinks: false` — its own `N8N_PORT` config clashes with the
legacy service-link env k8s would otherwise inject for the `n8n` Service. The
`n8n-db-backup` job is pinned to kube-master. It uses `postgres:17.12` and
the CNPG superuser (`n8n-pg17-superuser`) under `bash -o pipefail`,
and replaces the day's file only
after the `dump complete` footer is found. The old `sh -e` pipeline exited 0 on a
failed `pg_dump`, which silently emptied vikunja's backups for five weeks. See
[`apps/vikunja/README.md`](../../apps/vikunja/README.md) → *Nightly dump was silently empty*.

| Job | Time | Tool | Covers | Restore |
|-----|------|------|--------|---------|
| `n8n-backup` | 03:00 | `n8n export:*` | workflows + credentials (**encrypted**), as portable JSON | `n8n import:workflow/credentials` (same encryption key) |
| `n8n-db-backup` | 03:30 | `pg_dump \| gzip` | **the whole DB — everything below** | `gunzip … \| psql` into an empty DB |

**What's in n8n (and which job catches it).** The n8n CLI can export *only*
workflows and credentials — there is **no `export:user`**. Everything else
lives in Postgres and is captured **only by the `pg_dump` job**:

- **Users** (`user`, `user_api_keys`, `user_favorites`) — incl. password hashes
- **Roles / RBAC** (`role`, `role_scope`, `scope`, `role_mapping_rule*`)
- **Projects & membership** (`project`, `project_relation`) and **ownership /
  sharing** (`shared_workflow`, `shared_credentials`)
- **Variables** (`variables`), **Tags** (`tag_entity`)
- **Data Tables** (`data_table*` — e.g. your `claude_state`)
- **Execution history** (`execution_entity`, `execution_data`, annotations)
- **Workflow version history** (`workflow_history`, published versions)
- **Settings** (`settings`), **installed community nodes** (`installed_*`)
- **Webhooks** (`webhook_entity`), **log streaming** (`event_destinations`),
  **SSO/LDAP identities** (`auth_identity`), insights, chat-hub, AI-assistant data

⚠ Whichever you restore, you still need the **same `N8N_ENCRYPTION_KEY`**
(Secret `n8n-secrets`) — credentials are encrypted with it. Back that key up too.

```sh
# Run either backup now (don't wait for the schedule):
kubectl -n n8n create job --from=cronjob/n8n-backup    n8n-backup-now
kubectl -n n8n create job --from=cronjob/n8n-db-backup n8n-db-backup-now

# Portable restore (into a running n8n) — workflows + credentials:
n8n import:workflow --separate --input=/backup/workflows-YYYY-MM-DD.json
n8n import:credentials --input=/backup/credentials-YYYY-MM-DD.json

# Full restore (users + everything) — into an EMPTY database:
gunzip -c /backup/db-YYYY-MM-DD.sql.gz | psql -h n8n-pg17-rw -U n8n -d n8n
```

## `.n8n` and the build cache moved off the SD card (2026-09-16)

`main` mounted `/home/node/.n8n` and `/home/node/.cache` as `emptyDir`, which is a
directory under `/var/lib/kubelet` on the node's root disk — kube-worker-3's SD card.
Measured 2026-09-16: 1.5 GB written there in 8 hours, most of it while the pod was
crash-looping on the corrupt image (each restart rewrote the ~53 MB cache), plus a
steady trickle from the event log in `.n8n`. That card is the one with six
silent-corruption incidents, so this is wear worth avoiding.

Both now use the `local-path` class, which on kube-worker-3 resolves to the USB SSD
(see [`platform/local-path`](../../platform/local-path/README.md)):

- `main.persistence` → `type: dynamic`, `storageClass: local-path`. A normal PVC, so
  `.n8n` (and the binary-data dir) now also survives a restart instead of being rebuilt.
- `n8n-cache` → a **generic ephemeral volume** with the same class. The PVC is created
  with the pod and deleted with it, and `local-path` is `Delete`, so nothing is left
  behind on the SSD. A cache has no reason to outlive its pod.

`worker` and `webhook` keep their `emptyDir` — measured at ~0.1 MB since boot, not worth
a volume each. Rollback is reverting this block; `.n8n` holds no irreplaceable state
(the encryption key lives in the `n8n-secrets` Secret, the data in Postgres).
