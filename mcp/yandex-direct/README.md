# Yandex Direct MCP

[askads/mcp-yandex-direct](https://github.com/askads/mcp-yandex-direct) 1.14.0,
served over Streamable HTTP by
[Supergateway](https://github.com/supercorp-ai/supergateway) 4.3.1.

The deployment chart lives in
[`home-k8s-helm/arbuzov/mcp/yandex-direct`](https://github.com/Arbuzov/home-k8s-helm/tree/master/arbuzov/mcp/yandex-direct).
This directory holds its Argo CD Application and home-cluster overrides: the
worker-3 placement, authenticated Ingress, StorageClass and existing claim name.

## Endpoints and access

- Public: `https://dev.whitediver.keenetic.link/mcp/yandex-direct`
- In-cluster: `http://mcp-yandex-direct.mcp.svc.cluster.local:8000/mcp/yandex-direct`

The dedicated Ingress uses the existing `mcp-basic-auth` Secret in `mcp`.
TLS terminates at the router, as for the other paths on this host. The bridge
serves `/mcp/yandex-direct` directly, so no path rewrite or router change is needed.
It connects directly to this server. LiteLLM also registers it as `yandex_direct`
using the in-cluster URL, and exposes its tools at
`https://litellm.whitediver.keenetic.link/mcp/yandex_direct` with LiteLLM
authentication. See the [LiteLLM configuration](../../ai/litellm/README.md#mcp-gateway).

This is a personal, single-account installation. Every authorized client shares
the same stored Yandex account. The server exposes the upstream read and write
tools; deploying it does not connect an advertising account or change campaigns.

## Connecting Yandex

No Yandex token is required to start the server. In an authenticated MCP session,
call `start_login`, open the returned Yandex URL, and pass its confirmation code
to `finish_login` in the same session. Use `auth_status` to check the connection.
The PKCE verifier stays in that session's child process, so the bridge runs in
stateful mode with a 30-minute idle timeout. A pod restart interrupts unfinished
logins; start again in a new session if that happens.

Completed credentials are stored at `/data/mcp-yandex-direct/credentials.json`
on PVC `mcp-yandex-direct-credentials`, not in Git or a ConfigMap. The upstream
server creates this file with mode `0600` and rereads it on API calls.
The built-in OAuth app does not automatically refresh credentials; log in again
when Yandex requires it. No real advertising API calls are needed to verify the
deployment before an account is connected.

## Runtime and persistence

The Node 24 Alpine image is pinned by its multi-platform digest, which includes
Linux arm64. An unprivileged init container installs the two version-pinned npm
packages into an `emptyDir`; startup therefore requires npm registry access.
The application mounts the installed packages read-only. Both containers run as
UID/GID 1000 with a read-only root filesystem and dropped capabilities.

The credential PVC uses `local-ssd`, restricted to `kube-worker-3`; the pod is
pinned there too. One replica and `Recreate` avoid overlapping deployments that
write the same credentials. `retain: true` and Argo CD `Prune=false,Delete=false`
preserve the claim when the Application is removed, and the StorageClass retains
the backing PV. This is persistent local storage, not a backup or failover copy.

`ASKADS_TELEMETRY=0` disables upstream telemetry. Supergateway logging is disabled
to keep tool arguments and results out of its logs. `/healthz` initializes and
pings a fresh child server without contacting the advertising API; probes can
therefore detect an unusable stdio server as well as a failed HTTP listener.

## GitOps

The existing `mcp` app-of-apps discovers `application.yaml` automatically after
it reaches `main`; no bootstrap edit is required. The Application reads chart
`mcp-yandex-direct` 0.1.0 from the private `home-k8s-helm` repository's `master`
branch at `arbuzov/mcp/yandex-direct`. The existing `mcp` AppProject permits its
SSH repository URL, and Argo CD already has access through the shared repository
credential. The chart bundles app-template 5.3.0 with a lock file.

The move from an inline app-template deployment preserves the rendered resource
names, deployment selector and credential claim. The deployment definition is
owned by the Helm repository; this repository keeps the cluster-specific values.

Only `mcp-basic-auth` must already exist. Account authorization is a separate
interactive step after deployment. Restarting the pod preserves completed
authorization; removing the retained PVC or its backing storage does not.
