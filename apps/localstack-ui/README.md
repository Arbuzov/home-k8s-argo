# StackPort for LocalStack

Homepage → System → LocalStack opens [StackPort](https://stackport.whitediver.keenetic.link/).
The [upstream UI](https://github.com/DaviReisVieira/stackport/releases/tag/v0.4.16)
uses root-relative routes for assets, API calls and navigation. A separate
host replaces the old Homepage path `/localstack`. The Keenetic operator
publishes this Ingress and the router terminates TLS.

## Access

The ingress sends anonymous visitors to the shared
[Google login](../../mcp/oauth2-proxy/README.md). The nginx container checks
the session again with oauth2-proxy on every request except the static
health probe. This also protects the ClusterIP. Only nginx listens on the
pod network. It drops incoming headers and bodies, passes only the verified
email and a fixed Host to StackPort on loopback, and prevents browser caching.
The owner in `manifests/policy.py` must also be on the shared Google allow-list.
Other Homepage users can see the tile and its status but get HTTP 403 here.

The [emulator](../localstack/README.md) has its own Argo CD Application.
Deploying StackPort leaves its in-memory state intact. Google login covers
the UI only. Existing LAN and cluster clients still have direct access to
the AWS API through port 4566 and the NodePorts.

## Scope

StackPort uses the local `test` account in `us-east-1`, with writes and Learn
disabled. The read-only filesystem keeps endpoint configuration ephemeral.
The startup warning about saving `endpoints.json` is expected. StackPort uses
the endpoint supplied by the deployment in memory.

Kubernetes probes use HTTP through nginx to the StackPort event loop.
The exact GET /healthz check returns a fixed response without calling
Google, the upstream routes or LocalStack. Spawning a Python process per
probe previously caused timeouts and a restart under node CPU pressure.
Allow up to five minutes for a cold start on ARM.

The FastAPI middleware allows the dashboard, static assets and specific
list routes for S3, SQS, DynamoDB, SNS, Lambda and CloudFormation. It
discards client endpoint overrides and keeps only S3 folder navigation
parameters. The owner can see metadata including names, tags and object
keys. Lambda list responses are filtered because ListFunctions can include
environment variables.

Some upstream controls remain visible. Requests for object bodies, queue
messages, table items, stack details, function code, secrets, API Explorer,
Try It and endpoint changes are blocked. WebSockets are disabled so the UI
falls back to polling. StackPort probes one service at a time and caches
statistics for 30 seconds. On a cold emulator the first request can take
over a minute. Keep the UI and Homepage on the two larger nodes to avoid
crowding LocalStack on a small worker.

## Upgrades

Pin the multi-architecture image digest. Recheck the upstream API response
fields, frontend paths and theme script hash in the CSP on each upgrade.
Kustomize rolls the deployment on configuration changes. Run the policy
tests against the mounted config in a preview pod with the same image
before switching traffic. From the repository root in PowerShell run

```powershell
Get-Content -Raw apps/localstack-ui/test_policy.py | kubectl -n localstack exec -i stackport-preview -c stackport -- python -
```
