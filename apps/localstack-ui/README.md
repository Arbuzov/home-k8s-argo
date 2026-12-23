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
pod network. It strips caller-supplied identity, credentials and cookies
before passing the verified email and a fixed Host to StackPort on loopback.
Writes require the exact StackPort HTTPS origin. Cross-site submissions
are rejected. API requests retain the content type and body, including
multipart uploads. nginx disables browser caching.
The owner in `manifests/policy.py` must also be on the shared Google allow-list.
Other Homepage users can see the tile and its status but get HTTP 403 here.

The [emulator](../localstack/README.md) has its own Argo CD Application.
Deploying StackPort leaves its in-memory state intact. Google login covers
the UI only. Existing LAN and cluster clients still have direct access to
the AWS API through port 4566 and the NodePorts.

## Scope

StackPort enables writes for the owner against the local `test` account
in `us-east-1`. Learn stays disabled. Endpoint configuration is read-only.
The startup warning about saving `endpoints.json` is expected. The process
requires a single default endpoint at the LocalStack Kubernetes service.
The policy rejects other endpoint names, URLs and endpoint management
including connection tests, credential changes and emulator reset. Python
socket connections are restricted to the resolved ClusterIP on port 4566.
Restart StackPort if the Service is recreated with a different IP.

The owner can use native controls and API Explorer, including destructive
operations and access to test data. API Explorer calls LocalStack directly
and can bypass the DNS form's limits. The DNS publisher independently
validates records. The connection guard applies to StackPort, not services
emulated inside LocalStack. Treat any callbacks configured there separately.
S3 uploads are limited to 16 MiB per file. The proxies allow 17 MiB for
multipart overhead. Separate ephemeral directories hold buffered request
bodies and upload scratch files. The application root remains read-only.

Kubernetes probes use HTTP through nginx to the StackPort event loop.
The exact GET /healthz check returns a fixed response without calling
Google, the upstream routes or LocalStack. Spawning a Python process per
probe previously caused timeouts and a restart under node CPU pressure.
Allow up to five minutes for a cold start on ARM.

## Service catalog

The dashboard, page routes and service API groups use the same
`STACKPORT_SERVICES` list. The 23 entries cover S3, SQS, DynamoDB, SNS,
Lambda, CloudFormation, Route 53, IAM, CloudWatch Logs, Systems Manager,
Secrets Manager, Kinesis, EventBridge, EC2, KMS, Step Functions, CloudWatch,
SES, ACM, API Gateway, Firehose, EventBridge Scheduler and OpenSearch.
StackPort calls CloudWatch `monitoring` and OpenSearch `es`. Try It requests
to function and API URLs remain disabled.

StackPort 0.4.16 combines REST and v2 APIs in its API Gateway registry.
On LocalStack Community 4.14.0 GetRestApis answered successfully, but
GetApis failed after about a minute. Exclude the v2 entry from both
statistics and the resource table. Recheck it when upgrading either image.
API Explorer remains available for manual calls.

WebSockets are disabled. One worker probes services sequentially and
StackPort caches dashboard statistics for 30 seconds. The single process
serializes GET /api/stats requests so multiple tabs share one cache fill.
The generic resource tables have their own upstream five-second cache.
On a cold emulator the first request can take over a minute. Keep the UI
and Homepage on the two larger nodes to avoid crowding LocalStack on a
small worker.

## Home DNS lab

Open [Route 53](https://stackport.whitediver.keenetic.link/resources/route53).
The upstream interface lists zones. nginx adds
the local `lab.js` module to the HTML shell. The editor appears on this
one page. Its sole write endpoint accepts POST /api/lab/records with an
exact origin, custom header and JSON. It cannot select an AWS endpoint,
account or zone. Only the owner can use it.

The editor checks the previous record before writing and serializes changes
within one process. This check is best effort. Avoid concurrent writers
during a rollout or via the direct LAN API. LocalStack 4.14.0 accepted a
DELETE with stale values in a DELETE + CREATE batch during testing.

Use a relative name such as `api` for `api.lab.home.arpa`. The editor
supports A addresses in 192.168.99.0/24, AAAA in fc00::/7, CNAME within
the zone and simple TXT strings. TTL is 10 to 3600 seconds. To change
a name or type create a new set and remove the old one. The zone apex,
SOA, NS and the server name `ns` are reserved. All lab records are
temporary. The sync process creates the zone and a demo A record pointing
to 192.168.99.44 when the zone is missing, including after a LocalStack
restart. The existing raw LocalStack API is accessible from the LAN and
can bypass the editor. Treat all data in the lab as untrusted.

LocalStack Community 4.14.0 did not resolve a record created via Route 53
on its own DNS listener. A separate CoreDNS deployment serves only
`lab.home.arpa` without recursion. It uses the existing master node IP
on TCP and UDP port 53 with local traffic policy and a LAN ACL. Keep the
pod on that node. The packaged CoreDNS executable requires NET_BIND_SERVICE
even when listening on 1053. The sync container needs no capabilities.
It validates LocalStack data again before writing a zone file atomically.
Unsupported sets are skipped. Allow 5 seconds for polling, 2 for reload,
and the old TTL in client caches. After 60 seconds of failed polls the
sync loop publishes only the infrastructure records.

Keenetic forwards just this zone with `ip name-server 192.168.99.44 lab.home.arpa`.
Verify with `dig @192.168.99.1 demo.lab.home.arpa A` from a LAN client.
Clients with VPN or private DNS resolvers may ignore DHCP DNS settings.
The router rule lives outside Argo CD. Before decommissioning, remove it
with `no ip name-server 192.168.99.44 lab.home.arpa`, verify normal DNS
and save the router configuration. Keep global DNS and rebind protection intact.

## Upgrades

Pin the multi-architecture image digest. Recheck the upstream API response
fields, frontend paths and theme script hash in the CSP on each upgrade.
Kustomize rolls the deployment on configuration changes. Run the policy
tests against the mounted config in a preview pod with the same image
before switching traffic. From the repository root in PowerShell run

```powershell
Get-Content -Raw apps/localstack-ui/test_policy.py | kubectl -n localstack exec -i stackport-preview -c stackport -- python -
```
