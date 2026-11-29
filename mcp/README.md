# mcp

Model Context Protocol servers, deployed to the `mcp` namespace. Unlike the
other groups (which are applied push-based with `kubectl apply`), this group
is **pull-based GitOps**: Argo CD watches this repo on GitHub and reconciles
everything under `mcp/` automatically.

## Pieces

| File | Kind | Purpose |
| --- | --- | --- |
| [`project.yaml`](project.yaml) | `AppProject` | The `mcp` project — restricts sources/destinations for the group |
| [`bootstrap.yaml`](bootstrap.yaml) | `Application` | The **app-of-apps** — deploys `project.yaml` + every child app |
| `<service>/application*.yaml` | `Application` | One MCP server each (`project: mcp`) |
| [`basic-memory/applicationset.yaml`](basic-memory/applicationset.yaml) | `ApplicationSet` + `StorageClass` | One basic-memory Application per family member (see its [`README`](basic-memory/README.md)) |
| [`ignis/applicationset.yaml`](ignis/applicationset.yaml) | `ApplicationSet` | One Ignis per family member, over that member's note volume (see its [`README`](ignis/README.md)) |

Services: `atlassian` (Jira + Confluence), `basic-memory`, `gitlab`, `grafana`,
`graphiti`, `homeassistant`, `kubernetes`, `mcpo`, [`yandex-direct`](yandex-direct/README.md). Each has its own `README.md`
for the out-of-band Secrets it expects.

Two members are not servers: [`mcp-gateway/`](mcp-gateway/) is the shared Ingress
that fronts several of them at `/mcp/*`, and [`ignis/`](ignis/) is Obsidian-in-a-
browser over `basic-memory`'s note volume — it lives here because that PVC does
(see [`ignis/README.md`](ignis/README.md)).

The `mcp` AppProject's `sourceRepos` whitelists the chart sources the child
Applications pull from — the `https://arbuzov.github.io/mcp-helm/` and
`https://bjw-s-labs.github.io/helm-charts` Helm repos, plus
`git@github.com:Arbuzov/home-k8s-helm.git` (a **git-path** chart source) —
alongside this repo (the app-of-apps source). Adding a child whose chart lives
elsewhere means adding its repo here first, or the project rejects the sync.
(`kubernetes` renders its chart straight from the private `home-k8s-helm` git
repo by path — the same pattern the `networking/*` charts use — because that
repo is private with no Pages; see [`kubernetes/README.md`](kubernetes/README.md).)

## How it deploys (app-of-apps)

- [`bootstrap.yaml`](bootstrap.yaml) is the app-of-apps. Its source is this repo on
  GitHub over **HTTPS** (`https://github.com/Arbuzov/home-k8s-argo.git`,
  branch `main`), path `mcp`, with `directory.recurse` + an `include` glob
  that picks up `project.yaml` and every `*/application*.yaml` — but **not**
  `bootstrap.yaml` itself, so the app-of-apps never manages itself.
- It runs `automated` sync with `prune` + `selfHeal`, so committing a change
  under `mcp/` and pushing is all it takes to roll out.
- `bootstrap.yaml` lives in the always-present `default` project; the
  [`mcp` AppProject](project.yaml) (sync-wave `-1`, created first) governs the
  child Applications, which all carry `project: mcp`.

## Bootstrap

Once the repo is pushed to GitHub, apply the app-of-apps **once**:

```sh
kubectl apply -f mcp/bootstrap.yaml
```

From then on Argo CD keeps the `mcp` project and all child apps in sync from
git — no further manual `apply` is needed for this group. (No repo credential is
strictly required: the sync uses the public HTTPS URL — see the root
[`README.md`](../README.md) for why the old "SSH deploy key, HTTPS is
DPI-blocked" instruction no longer matches what the manifests do.)

Create each service's Secrets (see its `README.md`) before its first sync.

## Disabling a service (without deleting its manifest)

To stop deploying one app while keeping its manifest in git, add it to the
app-of-apps `exclude` glob in [`bootstrap.yaml`](bootstrap.yaml):

```yaml
    directory:
      recurse: true
      include: '{project.yaml,*/application*.yaml}'
      exclude: '{graphiti/application.yaml}'   # disabled apps, comma-separated
```

Commit + push, then **re-apply the app-of-apps** — `bootstrap.yaml` is excluded
from its own `include` (it never manages itself), so a git push alone does
**not** update the live app-of-apps spec:

```sh
kubectl apply -f mcp/bootstrap.yaml
```

Argo CD then drops that `Application`. Because every child carries the
`resources-finalizer.argocd.argoproj.io` finalizer, pruning the `Application`
**cascade-deletes its workloads** (Deployments, Services, Ingresses, …) for a
clean teardown. StatefulSet PVCs (e.g. graphiti's neo4j data) are retained, so
re-enabling — remove the path from `exclude`, push, and re-apply `bootstrap.yaml` —
redeploys and re-binds the existing data.

List several to disable more at once:
`exclude: '{graphiti/application.yaml,kubernetes/application.yaml}'`.

### Currently excluded

`graphiti`, `homeassistant`, and `gitlab` are held back in the `exclude` glob.

The three are not excluded for the same reason, and it matters which:

> **`gitlab` is a permanent exclusion, not a pending one.** Its committed
> manifest carries a value scrubbed for this public repo — `hostAliases: []` in
> place of the corp-DNS pin. The live Application is applied out-of-band and is
> deliberately left **unmanaged** here: letting Argo sync this file overwrites
> the real entry with the empty list, and the pod instantly loses DNS for the
> upstream host. Removing `gitlab` from `exclude` is an outage, not an
> enablement — see [`gitlab/README.md`](gitlab/README.md).

`graphiti` and `homeassistant` carry no scrubbed values; they are held back only
until they work under Argo CD, and are enabled the ordinary way — by removing
them from the glob.

`homeassistant` uses an `mcp-helm` chart that currently runs the server in
**stdio** mode, which crashloops under Argo CD — it needs a stdio→SSE (HTTP)
bridge before it can be enabled. `graphiti` is a different chart (`bjw-s`
`app-template`, a neo4j-backed server) and is held back separately. `gitlab` is
held back on purpose: its committed manifest is a placeholder (`hostAliases: []`)
because the corp-DNS pin is employer-specific, so it is applied **push-based**,
out-of-band, merged with the live `hostAliases` — see
[`gitlab/README.md`](gitlab/README.md). Remove `graphiti` and `homeassistant`
from `exclude` once they're ready to deploy; `gitlab` is a permanent exclusion,
not a pending one.

`kubernetes` **is now enabled**: it was previously held back for the same
stdio-crashloop reason, but its chart was rebuilt to run a real HTTP server
(see [`kubernetes/README.md`](kubernetes/README.md)).
