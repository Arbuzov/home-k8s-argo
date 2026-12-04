# mcp/ignis

> **Storage update (2026-11-07):** Ignis and Basic Memory mount the same `basic-memory-data-local` PVC on worker-3 NVMe. Historical references to the SMB vault below describe the previous layout. Both deployments must remain on the same node.

[Ignis](https://github.com/Nystik-gh/ignis) (`docker.io/nobbe/ignis:0.8.10`) — Obsidian
running as a real web app in the browser, pointed at the **basic-memory note tree** so the
vault can be read (and edited) from a phone or laptop without a desktop Obsidian install.
Deployed as an `ApplicationSet` (`applicationset.yaml`): one Ignis per family member, each
over that member's [basic-memory](../basic-memory/README.md) note volume. The original
instance is `ignis`: a single replica on `kube-worker-3`.
Everyone opens **https://notes.whitediver.keenetic.link**. The
[`ignis-router`](application-router.yaml) checks the Google session with the shared
[`oauth2-proxy`](../oauth2-proxy/) and selects the account's backend.
Evgenia's backend is `ignis-eugenia`, mounting
`basic-memory-eugenia-data-local` and its own `ignis-eugenia-state-ssd` cache.
Set `replicas: 0` in its list element to stop it and `replicas: 1` to start it
again without deleting the vault or cache PVCs.

Ignis is a shim that reimplements the Electron APIs Obsidian uses; the image ships **no**
Obsidian code — it downloads Obsidian from the official release on first start (see
[Startup is slow the first time](#startup-is-slow-the-first-time)).

This file holds the rationale that, by repo convention, must **not** live as comments
inside `applicationset.yaml` (see the root [`CLAUDE.md`](../../CLAUDE.md)).

## One Ignis per list element

Each element sets its fields explicitly, so the link to a basic-memory instance is visible
rather than derived:

| field | original instance | used for |
| --- | --- | --- |
| `name` | `ignis` | Application, release, Deployment, Service, Ingress; cache PVC `<name>-state-ssd` |
| `vault` | `basic-memory-data-local` | `existingClaim` of the note volume; must be the `<basic-memory name>-data-local` of the same member |
| `host` | `notes.whitediver.keenetic.link` | historical address; no per-member public Ingress is rendered |
| `replicas` | `1` | set to `0` to stop one instance while keeping its volumes |
| `memoryRequest` | `256Mi` | container memory request |
| `cpuRequest` | `100m` | container CPU request |

**Never rename `name` of an existing element.** The cache PVC would start empty (one slow
start), and the old Application would be orphaned rather than deleted: the ApplicationSet runs
with `preserveResourcesOnDeletion: true`, as basic-memory does. The vault is unaffected
either way, because it is only referenced.

### Adding a family member

Do this after the member's basic-memory element exists, because its PVC must already be there:

1. Add an element with `name: ignis-<member>`,
   `vault: basic-memory-<member>-data-local`,
   `host: notes-<member>.whitediver.keenetic.link`, `replicas`, `memoryRequest` and `cpuRequest`.
2. Add the confirmed account-to-Service mapping to the out-of-band
   `mcp/ignis-router-users` Secret (`users.map`) and restart `ignis-router`.
3. Add the member's Google account to `restricted_access` in
   [`oauth2-proxy`](../oauth2-proxy/application.yaml), or the login is refused.

The Google allowlist is global and still grants access to other protected services such
as `homepage` and `esphome`. Ignis additionally requires a mapping in `users.map`:
an authenticated account without one receives 403, with no default personal vault.
Adding a member requires no new hostname or Google redirect URI.

## One public address, separate authenticated backends

The router manifest owns the shared Ingress. The member Applications expose only
ClusterIP Services. Their automated pruning removes the former public Ingresses;
the vault and cache PVC names and mounts remain unchanged.

The router independently calls `/oauth2/auth` with the session cookie and reads
`X-Auth-Request-Email` from **that response**, never from a client-provided identity
header. Only an exact mapping in the mounted Secret selects a backend. Failed auth
denies the request; an authenticated but unmapped email goes to a local 403 server.
HTTP requests and WebSocket handshakes use the same check. Backend DNS is refreshed
through cluster DNS. The router has no vault mount. nginx uses 16 MiB/10m requests;
a Node.js sidecar uses 24 MiB/10m and binds only to loopback. It closes each
WebSocket after at most 60 seconds even while traffic is flowing. Ignis automatically
reconnects, and the new handshake must pass Google auth again. An old socket can
therefore outlive logout or an account switch by at most that interval.
The injected session bootstrap binds same-origin fetch/XHR requests and WebSocket
handshakes to the page's original authenticated backend. Requests from an old page
after switching accounts are rejected with 409 and trigger a reload, so an old editor
cannot write into the newly signed-in account. A 15-second/focus identity check reloads
an idle page too. External-origin requests are left alone. Reload pre-cutover tabs
once: their scripts predate this binding and their writes are rejected until refreshed.

Create `ignis-router-users` out-of-band before the first sync. Its `users.map` key holds
nginx map entries of this form (use the confirmed real account, not the example):

```nginx
"member@example.org" ignis-member.mcp.svc.cluster.local:8080;
```

From the directory containing the prepared `users.map`, run:

```powershell
kubectl --context kubernetes-local -n mcp create secret generic ignis-router-users --from-file=users.map=.\users.map
```

The original account maps to `ignis.mcp.svc.cluster.local:8080`; Evgenia maps to
`ignis-eugenia.mcp.svc.cluster.local:8080`. Restart `ignis-router` after changing
the map because nginx loads it at startup. app-template includes the ConfigMap checksum
in the Deployment, so editing the nginx configuration rolls it out automatically.

`notes-eugenia.whitediver.keenetic.link` is a compatibility alias that redirects to the
shared address; it no longer selects Evgenia's backend. `/oauth2` remains owned by the
existing oauth2-proxy Ingress on the shared host. The Homepage link already uses it.
The router disables browser/proxy caching of protected responses and strips conditional
cache validators before forwarding, so switching accounts and reloading fetches fresh
content. Reload existing Ignis tabs after switching Google accounts to discard the
previous page state; sockets reconnect and reauthenticate at least once a minute.

### Initial two-step cutover

The router was first staged as `application-router.pending`, excluded by
the mcp app-of-apps `*/application*.yaml` include. Activation is a separate commit.
Before applying that activation, first sync the member Applications
and verify that the old `ignis` and `ignis-eugenia` Ingresses are gone. Restart both
backend Deployments once to terminate pre-cutover WebSockets, and wait for Ready:

```powershell
kubectl --context kubernetes-local -n mcp rollout restart deployment/ignis deployment/ignis-eugenia
kubectl --context kubernetes-local -n mcp rollout status deployment/ignis --timeout=120s
kubectl --context kubernetes-local -n mcp rollout status deployment/ignis-eugenia --timeout=120s
```

Only then merge the activation commit, which renames the staged file to
`application-router.yaml` without changing its contents.
This prevents overlap between fixed-backend Ingresses and the account router.
There is a short maintenance gap between removal and activation. All PVCs stay mounted.

Every pair of instances for one member must share a node: the note PVC is `ReadWriteOnce`
(see [the node pin](#why-the-node-pin-has-to-match-basic-memorys)). Evgenia's Ignis
starts at 96 MiB and 50m CPU; the original retains 256 MiB and 100m. Her pair
reserves 352 MiB on worker-3. Check actual memory use after startup; the Ignis
memory limit remains 1 GiB.

## Why it lives under `mcp/`, though it is not an MCP server

It mounts `basic-memory`'s note volume, and a PVC can only be mounted from **its own
namespace**. The vault PVC is `basic-memory-data-local` in `mcp`, so Ignis is an `mcp`
Application too. The alternative — a second static `PersistentVolume` in another namespace
pointing at the same SMB sub-directory — would mean a second object with delete power over
the live note tree, for no gain. [`mcp-gateway/`](../mcp-gateway/) is the other
non-server member of this group.

## The vault volume is *referenced*, never provisioned here

`persistence.vault` is `existingClaim: <vault>` (`basic-memory-data-local` for the original
instance). This Application creates no
PVC, no PV and no `StorageClass` for the notes — all three stay owned by
[`../basic-memory`](../basic-memory/README.md) (whose PVC also carries
`helm.sh/resource-policy: keep`). Deleting or pruning the Ignis Application therefore
cannot touch a single note; it only removes the Deployment, Service, Ingress and its own
`ignis-state-ssd` cache PVC.

**Do not add a `storageClass`/`size` to `persistence.vault`.** That turns the reference
into a provisioning request and would bind a *second*, empty volume over the mount point —
the notes would appear to have vanished.

## Why the node pin has to match basic-memory's

`basic-memory-data-local` is `ReadWriteOnce`. Two pods may share an RWO claim only when they
are **on the same node**, so `nodeSelector: kube-worker-3` here mirrors the pin in
`basic-memory`. If that app is ever moved to another node, move this one in the same
commit or its pod stays `Pending` on the RWO restriction.

(The `smb.csi.k8s.io` driver is `attachRequired: false`, so there is no `VolumeAttachment`
and no multi-attach error to hit — the constraint is the scheduler's RWO check alone.
Concurrent access itself is safe: the class mounts with `nobrl`, and Basic Memory only
watches the tree for `*.md` changes.)

## The vault is mounted read-write, on purpose

Obsidian is not a viewer — it writes `.obsidian/workspace.json` on every layout change,
plus plugin and appearance state. A read-only mount makes it error on ordinary navigation,
so the mount is read-write and the *authentication* in front is what protects the vault.

The vault root already carries an `.obsidian/` directory (bookmarks, graph and workspace
settings from earlier desktop use); Ignis reuses it rather than creating its own.

For a strictly look-but-don't-touch instance, add `readOnly: true` under the
`persistence.vault` mount — accepting that parts of the Obsidian UI will complain.

## `notes.` needs a router entry — the Ingress alone is not enough

`*.whitediver.keenetic.link` reaches the cluster through the Keenetic router's KeenDNS
reverse proxy, and that `ip http proxy` table is **hand-maintained**. A hostname missing
from it does not fall through to ingress-nginx: the router answers `200` with its own web
UI, which reads as "the app is broken". Add the `notes` entry on the router when this
Application first syncs — see [`../../platform/nginx/README.md`](../../platform/nginx/README.md).

The LAN DNS half is automatic: `networking/keenetic-operator` syncs every Ingress host to
an `ip host` record on the router.

`WS_ORIGINS` is the common `https://notes.whitediver.keenetic.link` in every backend.
The router preserves the browser's Origin and explicitly forwards WebSocket Upgrade
headers. Per-member hostnames are not accepted as WebSocket origins.

## Secure context, and the Basic-Auth caveat

Obsidian needs browser APIs that only exist in a secure context, so Ignis must be reached
over **HTTPS** (the router's Let's Encrypt certificate) — not by hitting the node IP
directly. `ssl-redirect: "false"` matches the rest of the cluster: TLS is terminated at the
router and the hop to nginx is plain HTTP.

Ignis ships **no** authentication of its own. The oauth2-proxy session cookie is the only
thing between the internet and a read-write vault. It replaced the earlier `mcp-basic-auth`
htpasswd, whose weak spot was browsers not replaying Basic-Auth credentials on the `wss://`
upgrade.

## It was not this app that took the node down (2026-08-28)

Worth recording, because the timing framed it that way: minutes after this Application
first synced, `kube-worker-3` stopped running anything and the router answered `502` for
every cluster hostname. This app was held at `replicas: 0` while that was investigated.

The cause was unrelated — a corrupt inode on the node's SD card inside
`/var/lib/containerd` (`EXT4-fs error … inode #444422: iget: checksum invalid`). Files
unpacked from the kube-proxy image were damaged, so its `iptables` died with SIGSEGV
(even `iptables --version`), kube-proxy could not program the service VIP, flannel could
not reach the API through it, `/run/flannel/subnet.env` was never written, and **no pod
could get a sandbox on that node** — including the Argo CD controller, so GitOps itself
stopped applying. The identical image ran fine on `kube-worker-1`, and other images ran
fine on `kube-worker-3`, which is what isolated it to the unpacked layer.

Repaired with a forced `fsck` at boot (four orphans went to `lost+found`) plus a
re-pull of the kube-proxy image so its layer was unpacked onto the repaired filesystem.
The card has `Lifetime writes: 1390 GB`; if this recurs, replace it rather than fsck it
again.

The first-start `chown -R` described below is still real work against the Samba server on
`kube-master` — watch that node the first time this app starts, but it is not known to
have caused anything.

## Startup is slow the first time

The entrypoint does three things before the server listens:

1. `chown -R` over `/vaults` and `/app/data`. On the SMB mount the uid/gid are fixed by
   mount options, so every call fails harmlessly — but it still walks the whole note tree.
2. Downloads and extracts the Obsidian release pinned by this Ignis build (~150 MB).
3. `npm install -g obsidian-headless` (optional headless-sync CLI; a warning if it fails).

Hence `startup.failureThreshold: 90` at a 10s period — 15 minutes of grace. Steps 2 and 3
need outbound internet (GitHub releases, npm).

`persistence.state-ssd` is a small `local-path` PVC holding `/app/data` (Ignis' own settings)
and `/app/obsidian-app` (the extracted Obsidian) under two `subPath`s, so a restart skips
step 2. It is node-local by design — the pod is pinned anyway — and holds nothing that
cannot be rebuilt: losing it costs one slow start.

## SMB tuning

| var | value | why |
| --- | --- | --- |
| `WRITE_COALESCE_MS` | `500` | debounces rapid writes; upstream recommends it for SMB/NFS/rclone vaults |
| `UV_THREADPOOL_SIZE` | `64` | default `4` bottlenecks file I/O over the network share |
| `AUTO_CREATE_DEFAULT` | `false` | never invent a "My Vault" in `/vaults`; the only vault is the real one |

## Image tag is pinned, not `latest`

Same reasoning as [`../basic-memory`](../basic-memory/README.md): an unpinned tag moves
under you and leaves no last-known-good. `0.8.10` was byte-identical to `latest` at the
time of pinning (`sha256:e2f62cc8…`, multi-arch with a real `linux/arm64` manifest — every
node here is a Pi). Each Ignis release pins the Obsidian version it was tested against, so
upgrading the image also moves Obsidian; do it as an explicit commit.

## `state` → `state-ssd`: the old claim was in RAM (2026-09-16)

The `state` volume used the `local-path` class, and the PVC was created while that
provisioner still sent kube-worker-3 to `DEFAULT_PATH_FOR_NON_LISTED_NODES` = `/tmp`.
`/tmp` on that node is **tmpfs**: the volume lived in RAM (3.9 GB tmpfs), so Ignis lost
its state on every reboot and paid for it with memory on an 8 GB node.

`local-path` now maps kube-worker-3 to the USB SSD
([`platform/local-path`](../../platform/local-path/README.md)). A PVC cannot change its
StorageClass or path in place, so the persistence key is renamed: Argo creates
`ignis-state-ssd` on the SSD and prunes `ignis-state`. The contents are a cache and a
local copy of the vault, both rebuilt on start — nothing to migrate.

The claim name is pinned with `forceRename: ignis-state-ssd`. app-template 4+ drops the
item key from the name when an app renders a single PVC (the vault is an `existingClaim`,
so it does not count), and the claim would otherwise be renamed to plain `ignis` and
start empty.

## Why the two oauth2-proxy annotations point at different hosts

Access is Google login through the shared `oauth2-proxy`, not a shared password.
The two annotations deliberately use different addresses:

- `auth-url` → `http://oauth2-proxy.mcp.svc.cluster.local/oauth2/auth`, the in-cluster
  Service. nginx calls it on every request; sending that to the public name would push
  each check out through the router and back.
- `auth-signin` → the public `https://notes.whitediver.keenetic.link/oauth2/start`,
  because the browser follows this one, not nginx. It is the same for every account:
  `notes.` is the only host where oauth2-proxy serves `/oauth2` and has a registered
  callback. `rd=https://$host$escaped_request_uri` carries the requested address. This is the
  same form `homepage` and `esphome` use. The session is valid on every host because of
  `cookie-domain: .whitediver.keenetic.link`. Before the ApplicationSet this was
  `rd=$escaped_request_uri` (path only), which was enough while `notes.` was the only host.

(This replaces the comment block that used to sit in `application.yaml`; manifests in
this repo carry no comments.)

## Migration from a plain Application (2026-11-01)

Same two commits as [basic-memory](../basic-memory/README.md#migration-from-a-plain-application-2026-11-01):
first `Prune=false` and no finalizer on the live Application, then the swap to
`applicationset.yaml`, which the ApplicationSet controller adopts in place. Here the risk
was smaller, because the vault is only referenced and a cascade would have deleted just
the workload and the cache PVC. The only rendered difference was the `auth-signin` `rd`
above, an Ingress annotation, so the pod did not restart.

## app-template 5: the Deployment is recreated once (2026-09-24)

The chart's selector label changed and a Deployment selector is immutable, so
the bump goes in two commits: `replicas: 0` plus a temporary
`Force=true,Replace=true` sync option, then replicas restored and the option
dropped together. Zero replicas keeps the old and the new pod from writing the
vault and `ignis-state-ssd` side by side — the forced delete does not wait for
the old pod, and `strategy: Recreate` only orders pods within one Deployment.
Mechanism: [`../basic-memory`](../basic-memory/README.md#app-template-5-the-deployment-is-recreated-once-2026-09-24).
