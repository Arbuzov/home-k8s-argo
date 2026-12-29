# vikunja

The official Vikunja Helm chart `2.7.0` deploys the Linux ARM64 image
`pr4678-kanban-20261229-2`. It combines the Kanban and Gantt lanes patch with
[PR #4678](https://github.com/go-vikunja/vikunja/pull/4678) at
[583333314](https://github.com/Arbuzov/vikunja/commit/583333314b73df11cf9352bdba47c0a7f5a19f4c).
The chart takes all application values under `vikunja:`. It joins the image
repository and tag with a colon, so the tag includes the manifest digest
to keep restarts on the same build. Update the tag and digest together
when replacing the image.

## Kanban and Gantt lanes

This image adds optional label lanes to the frontend of the pinned revision.
The source patch is at `/usr/share/doc/vikunja/lanes.patch` in the image.
Apply it with `git apply` at the repository root before building the frontend.
The server code and database schema are unchanged from the previous image.

After rollout, verify that `/api/v1/info` reports `v2.8.0-554-pr4678-kanban.2`.
On a Kanban board, open **Filters**, check **Group by label**, and select
**Show results**. Moving a card between columns in the same lane keeps its
labels. A card with several labels appears in each matching lane. Turn off
grouping to edit columns. In Gantt, enable **Show tasks without date** to
include undated tasks.

The browser remembers filters and collapsed lanes for each server, account
and view. Search text and filter expressions remain in local storage after
logout. Use **Clear Filters** before signing out on a shared computer.
A link with explicit filters takes precedence over saved values. **All lanes**
clears just the lane selection. Expanding a collapsed lane is independent
of clearing filters.

### Roll back filter persistence

Set `vikunja.image.tag` to the following value to keep both kinds of lanes
and restore the previous Kanban toolbar.

```text
pr4678-kanban-20261227-1@sha256:83cab41790dd6944b7bbd4ebb3fa18baeec058345e3094ff920c5bd68981e428
```

### Roll back the Kanban lanes

To keep Gantt lanes and remove Kanban lanes, set `vikunja.image.tag` in the Helm values
to the previous tag and digest below. Keep the repository and the Codex
protocol setting unchanged.

```text
pr4678-gantt-20261227-1@sha256:7da758f1ad20e376da26c3eb21ee08e2d9e6f1dc5c135060ac2a15e48cdfa850
```

After this rollback, check that the running container's `imageID` matches the
previous digest and that `/api/v1/info` reports `v2.8.0-554-pr4678-gantt.1`.

## Links to Codex threads

`VIKUNJA_SERVICE_ADDITIONALLINKPROTOCOLS=codex` lets the bundled web editor
keep links such as `codex://threads/<id>` in task and project descriptions.
The setting travels with the image in the pod template. Only add trusted
schemes. Opening a thread requires a registered Codex handler on the client.

After a rollout, check the build at `/api/v1/info` and look for
`window.ADDITIONAL_LINK_PROTOCOLS = ["codex"]` in the served HTML. Save a
link and reload the task to verify that the editor preserves its target.

This build includes two migrations since v2.8.0. One pads reminder times to
`HH:MM` and the other indexes `teams.external_id`. Take and verify a fresh
PostgreSQL dump before upgrading.

**Before rolling back to the official v2.8.0 image**, pause description edits and automated writers.
Set `vikunja.controller.replicas: 0` in GitOps and wait for the application
pod to terminate. Leave CloudNativePG running. Take a fresh PostgreSQL
dump from `vikunja-pg-rw` and verify that it contains the current
`codex://` targets.

In a second GitOps change, remove the temporary replica override and
`VIKUNJA_SERVICE_ADDITIONALLINKPROTOCOLS`. Switch back to the official
repository by replacing the entire `vikunja.image` block.

```yaml
image:
  repository: vikunja/vikunja
  tag: "2.8.0@sha256:35d937baf3b5d5803bed6b9e11d007448b7b536df9e4346dc35551e1072636c3"
```

The v2.8.0 editor can strip these links on save. Keep affected descriptions
read-only for users and automations until protocol support returns. Check
the links against the backup before resuming those edits.

Changing images leaves the migrations in place. Restoring a dump would
discard later writes, so keep database recovery a separate decision.

## Storage

The application mounts two volumes from the [SMB storage class](../../storage/smb/README.md).

- `database` → `/db`, retained from the SQLite setup. The live database is PostgreSQL.
- `data` → `/app/vikunja/files`, task attachments

The application excludes two nodes. On `kube-worker-1` the image check
stalled before container startup and the kubelet health check timed out.
Remove that exclusion once the node can start a test pod and the kubelet
responds again. Keep `kube-worker-2` excluded because of earlier container
runtime and SMB CSI failures. This rule applies only to the application.

Run the application as UID and GID 999. The SMB mount fixes ownership at
`uid=999,gid=999` with directory mode `0700` and file mode `0600`. The
image defaults to UID 1000, which cannot write attachments on this mount.

## Database — CloudNativePG (migrated from SQLite-on-SMB, 2026-07)

CloudNativePG manages `vikunja-pg`. The application connects to the
`vikunja` database at `vikunja-pg-rw` as `vikunja`, with the password from
the `vikunja-db` Secret. Keep these PostgreSQL settings during image
rollback. The retained SQLite file predates subsequent writes.

The previous SQLite setup relied on `nobrl` and a single writer because
CIFS byte-range locks failed on that volume. PostgreSQL uses a separate
volume. The application still runs one replica with the `Recreate`
strategy, so an image change briefly interrupts access.

Storage until 2026-09-15 mirrored n8n/litellm: CNPG runs Postgres as **uid 26**, cluster
`local-path` was unusable (exfat/tmpfs), so a **static `local` PV on the ext4
root disk** — `/var/lib/vikunja-pg` on **kube-master**, pre-`chown 26:26`,
StorageClass `vikunja-pg-local` + PV `vikunja-pg-local-1`. It now lives on
kube-worker-3's USB SSD via the `local-ssd` class — see "Moved to worker-3's SSD" below. `Cluster` `vikunja-pg`:
1 instance, `postgresql:15.18`, `enableSuperuserAccess`. Out-of-band (not git):
Secret `vikunja-db` (password) + `vikunja-pg-app` (`<cluster>-app`, same
password so the role adopts it), and the data-dir `chown`.

The one-time data move was **arm64-native** (no `pgloader` for arm64 — it's
amd64-only and dies with `exec format error` on the Pis). Instead: run
`vikunja migrate` in a one-shot pod pointed at the empty CNPG db so **Vikunja
builds its own correct Postgres schema** (needs `VIKUNJA_SERVICE_PUBLICURL` or
it fails CORS validation), then copy the data with a small Python + `pg8000`
script off a `VACUUM INTO` snapshot taken while Vikunja was scaled to 0 (clean,
WAL merged). The script disables FK triggers (`session_replication_role=replica`,
superuser), converts int→bool for boolean columns, **decodes SQLite BLOB→str**
(Vikunja stores some JSON columns like `users.frontend_settings` as bytes, which
PG `jsonb` rejects raw), and resets sequences (`setval(pg_get_serial_sequence…)`).

The `Cluster` + StorageClass + PV live in [`db/`](db/), synced by a separate
Argo Application [`vikunja-db`](application-db.yaml) with `ServerSideApply` (like
`n8n-db`/`litellm-db`). A nightly `pg_dump` CronJob ([`db/backup.yaml`](db/backup.yaml))
backs up to the shared `postgres-backups/vikunja/`. Removing the old SQLite
`database` PVC is the last follow-up, once the CNPG DB has soaked.

### Nightly dump was silently empty, 2026-08-11 → 2026-09-15

The August index fix below left `tasks_index_backup_20260811` owned by
`postgres`. From then on `pg_dump` as `vikunja` died on
`permission denied for table tasks_index_backup_20260811`. The script ran
`pg_dump | gzip` under plain `sh -e`, which has no `pipefail`, so the job still
exited 0 and wrote a **20-byte empty gzip** every night. `find -mtime +14` then
deleted the last real dump. For five weeks there was no usable backup.

The CronJob now:
- dumps as the CNPG superuser (`vikunja-pg-superuser`), so tables created by a
  superuser are included;
- runs under `bash -o pipefail`, so a failing `pg_dump` fails the job;
- writes to `.tmp` and renames only after the `dump complete` footer is found,
  so a bad run can't replace the last good file.

The footer check looks at the last 10 lines, not the last 3. Current `pg_dump`
(the CVE-2025-8714 fix) appends `\unrestrict <key>` after the footer.

### Moved to worker-3's SSD (2026-09-15)

`storage.storageClass: local-ssd` puts PGDATA on the USB SATA SSD on
kube-worker-3 (see [`platform/local-path`](../../platform/local-path/README.md)).
The move uses CNPG itself — no dump/restore, no app change:
1. `instances: 2` with the new class. CNPG clones a replica onto the SSD by
   streaming replication; `local-ssd`'s `allowedTopologies` places it on worker-3.
2. The affinity change (hard `nodeSelector: kube-master` → `In [kube-master,
   kube-worker-3]`) forces a rolling update of the primary.
   `primaryUpdateMethod: switchover` makes CNPG hand the primary role to the SSD
   replica instead of restarting the old primary in place.
3. `instances: 1`, **only after `status.currentPrimary` is the SSD instance.**
   Scale-down removes a replica. If the switchover had not happened, that
   replica would be the SSD copy.

Done 2026-09-15:
- `pg_basebackup` onto the SSD took seconds (39 MB).
- CNPG switched the primary to `vikunja-pg-2`, and counts matched the pre-move
  dump (140 tasks, 5 projects, 2 users).
- The Vikunja pod restarted once when the switchover dropped its connections.

The old static PV `vikunja-pg-local-1` is `Retain`. After the switchover
`vikunja-pg-1` ran as a streaming replica, so `/var/lib/vikunja-pg` on
kube-master holds a copy that is current as of the scale-down: a rollback net.
`db/storage.yaml` (the static class + PV) was removed the same day. Argo
pruned the objects; the `Retain` PV left `/var/lib/vikunja-pg` on disk for a
manual `rm`. The two-node affinity is left in place: it is harmless because the
`local-ssd` PV already pins the instance to worker-3, and tightening it would
cost a primary restart.
Tightening the affinity to worker-3 only restarts the primary once; the
`local-ssd` PV already pins it there.

Pre-move dump: `db-premigrate-2026-09-15-1319.sql.gz` in the backup PVC
(42 tables, 140 tasks).

### Duplicate `tasks (project_id, index)` blocked the v2.5.0 migration (2026-08)

Vikunja v2.5.0 migration `20260720120000` recreates the unique index
`UQE_tasks_tasks_project_index` on `tasks (project_id, "index")`. It refused to
run and crash-looped the pod:

```text
Migration failed: migration 20260720120000 failed: cannot recreate the unique
index on tasks (project_id, index) because 826 sets of duplicate values exist
```

The Postgres schema that `vikunja migrate` built during the CNPG move above did
**not** carry that unique index, so nothing enforced per-project `index`
uniqueness afterwards. The GitHub-issue sync creates tasks in concurrent
batches, and Vikunja's next-index lookup (`max(index) + 1`) is not atomic — so
every batch handed the same `index` to all of its tasks. Duplicates accrued
daily from 2026-07-22 to 2026-08-06: 826 groups, up to 12 rows each, 4726 rows
in total out of 6347.

They are **distinct tasks**, not copies — deleting rows would have destroyed
data. `index` feeds the per-project display reference (`<identifier>-<index>`)
and not the internal `tasks.id` that rows are joined on, so the fix was to
renumber: keep the lowest `id` of each colliding group at its current `index`
and hand every other row a fresh value above the project's `max(index)`
(`max()` is taken from the statement's snapshot, so it cannot collide with a
value already in use). Project 3 went from 1612 distinct indexes over 6338 rows
to 1..6338. The pre-change values are preserved in table
`tasks_index_backup_20260811` (`id, project_id, index`); drop it once the
renumbering has soaked.

That renumbering **changed the visible reference of 4726 tasks**. Nothing in
the database points at a task by `index`: every referencing table
(`task_relations`, `task_attachments`, `task_comments`, `task_assignees`,
`label_tasks`, `task_buckets`, `task_positions`, `task_reminders`,
`time_entries`, …) joins on `task_id` → `tasks.id`, and `index` exists only on
`tasks` itself. What does break is anything that captured the old
`<identifier>-<index>` string as *text* — notes, commit messages, comments on
the synced GitHub issues — which now reads as a different task or none.
`tasks_index_backup_20260811` is what maps an old reference back to its `id`.

The migration then applied cleanly and the unique index now exists, so the race
can no longer produce duplicates — the batch insert fails instead. If the sync
starts erroring on `UQE_tasks_tasks_project_index`, that is this constraint
doing its job; fix the writer's retry, don't drop the index.

## Config

`service.publicurl` is mandatory when CORS is on — without it you get an
`unauthorized` error when creating the first user.

Registration is disabled (`enableregistration: false`). It does not affect
OIDC — signing in with Google provisions the user regardless.

## Branding — custom logo

The header logo is overridden via `service.customlogourl`. Vikunja injects
that value into the served `index.html` as `window.CUSTOM_LOGO_URL` (it is
**not** in `/api/v1/info`) and the frontend uses it as the logo `<img src>`.

The logo source is committed as [`logo.svg`](logo.svg) (a whitediver
dive-mask badge). It is embedded **inline as a `data:` URI** — no external
hosting, ingress path, or CORS needed (the frontend has no CSP that would
block `data:` images). To change the logo, edit `logo.svg` and regenerate
the data URI in `config.yml`:

```sh
python - <<'PY'
import base64, re
uri = "data:image/svg+xml;base64," + base64.b64encode(open('logo.svg','rb').read()).decode()
s = open('application.yaml').read()
open('application.yaml','w').write(re.sub(r'customlogourl: ".*"', f'customlogourl: "{uri}"', s))
PY
```

Then re-apply `application.yaml` (the Google creds live in the `vikunja-oidc`
Secret, not in a `.local.yaml`). A ConfigMap change does **not** auto-restart
the pod — `kubectl rollout restart deploy/vikunja`. (The llama illustration on the login page is a
separate built-in frontend asset and is not affected by `customlogourl`.)

## Auth — Google SSO (OIDC), local login disabled

Login is **Google-only**: `auth.local.enabled: false`, `auth.openid` with
a single Google provider. The web UI shows only "Sign in with Google".

- Reuses the **same Google OAuth client as ArgoCD** (client lives in
  Google Cloud Console; the clientID/secret originate from
  `home-k8s-helm/arbuzov/platform/argo-cd/values.yaml`, Dex config).
  That client must list this redirect URI:
  `https://tasks.whitediver.keenetic.link/auth/openid/google`.
- `authurl` is the **issuer** `https://accounts.google.com` (Vikunja does
  OIDC discovery at `…/.well-known/openid-configuration`) — *not* the full
  authorize endpoint, which would break discovery.
- The provider **map key** (`google`) is what forms the
  `/auth/openid/google` callback path.

> ⚠️ **Config format gotcha.** The pinned build takes
> `auth.openid.providers` as a **map keyed by provider id**, *not* a list.
> The old `providers: - name: Google` array logs `It looks like your
> openid configuration is in the wrong format` and silently yields zero
> providers. Correct shape:
>
> ```yaml
> providers:
>   google:
>     name: "Google"
>     authurl: "https://accounts.google.com"
>     clientid: "…"
>     clientsecret: "…"
>     scope: "openid profile email"
> ```

### Lockout recovery

> ⚠️ **No UI fallback.** With local login off, a broken OIDC config locks
> everyone out of the web UI. To recover, flip `auth.local.enabled: true`
> in `application.yaml` and re-apply. User management still works
> out-of-band via the CLI regardless of UI auth:
>
> ```sh
> kubectl exec deploy/vikunja -n vikunja -- ./vikunja user list
> kubectl exec deploy/vikunja -n vikunja -- \
>   ./vikunja user create --email a@b.c --username someone --password '...'
> ```

### Secrets

The Google `clientid`/`clientsecret` come from the pre-existing Secret
`vikunja-oidc` (namespace `vikunja`). This chart renders `config.yml`
into a **ConfigMap** (so the values can't be a plain `secretKeyRef`
inside the file), but Vikunja reads config overrides from environment
variables, so the manifest injects them via `vikunja.env`:

- `VIKUNJA_AUTH_OPENID_PROVIDERS_GOOGLE_CLIENTID` ← key `google-clientid`
- `VIKUNJA_AUTH_OPENID_PROVIDERS_GOOGLE_CLIENTSECRET` ← key `google-clientsecret`

The committed `config.yml` keeps the `google:` provider skeleton (name /
authurl / scope) but **no** `clientid`/`clientsecret` — that provider key
must stay so the env overrides bind onto the providers map (a
Vikunja/viper requirement). The real values live only in the Secret,
never in git or the ConfigMap.

Create the Secret out-of-band:

```sh
kubectl create secret generic vikunja-oidc -n vikunja \
  --from-literal=google-clientid='<google-oauth-client-id>' \
  --from-literal=google-clientsecret='<google-oauth-client-secret>'
```

Then `kubectl apply -f apps/vikunja/application.yaml`. There is no
longer an `application.local.yaml`. To rotate, update the Secret and
`kubectl rollout restart deploy/vikunja -n vikunja`.

> ⚠️ Env-onto-map binding for OIDC providers needs a Vikunja build with
> the Jan-2025 fix. After deploy, verify a Google sign-in round-trip works.

## Ingress & public access

Vikunja does **not** behave on a subpath (`/vikunja`) because of the SPA
`base href`, so it gets its own **subdomain** rather than a path (unlike
heimdall/octoprint): `tasks.whitediver.keenetic.link`.

Public access follows the same pattern as every other app here (n8n,
photos, homepage): **TLS is terminated by KeenDNS on the Keenetic
router** — the in-cluster ingress serves plain HTTP on port 80 with no
`tls:` block. Adding a `tls:` block would make nginx 308-redirect
http→https and, since the router proxies to port 80, loop. So the
ingress is HTTP-only by design.

The `nginx.ingress.kubernetes.io/proxy-body-size: "0"` annotation removes
the request-body size limit so attachment uploads aren't capped.

> ⚠️ This chart's ingress key is **`ingressClassName`**, not `className`.
> `className` is silently ignored — the Ingress renders with an empty
> class, nginx never claims it, and every request returns a 404 from the
> default backend even though the pod is healthy.

### Keenetic reverse proxy

The router (`192.168.99.1`, KeeneticOS) maps the KeenDNS name to the
cluster ingress. Configured via the `ip http proxy tasks` preset
(mirrors the `n8n` preset) — proxies to the cluster node on HTTP :80,
preserving the `Host` header so nginx can route by hostname:

```text
ip http proxy tasks
    upstream http d8:3a:dd:27:94:7d 80   # cluster node, nginx ingress :80
    domain ndns                          # binds tasks.<keendns-domain>
    ssl redirect                         # public http→https
    security-level public
    x-real-ip                            # X-Real-IP + X-Forwarded-{For,Port,Proto}
    preserve-host                        # keep Host: tasks.whitediver.keenetic.link
    preserve-referer
    preserve-origin
```

The preset **name** (`tasks`) becomes the subdomain under the registered
KeenDNS domain (`whitediver.keenetic.link`). To recreate: `ssh
admin@192.168.99.1`, create the node with `ip http proxy tasks`, then
set each child with `ip http proxy tasks <param>`, and persist with
`system configuration save`.
