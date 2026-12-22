# LocalStack dashboard

The Homepage **System → LocalStack** tile opens
[the resource dashboard](https://homepage.whitediver.keenetic.link/localstack).
This separate Application shares the emulator's namespace. Deploying it
does not restart [LocalStack](../localstack/README.md) or reset its data.
Both Applications can create the namespace on a fresh cluster. The dashboard
and Homepage run on the two larger nodes to avoid crowding the small workers
when LocalStack is already running there.

## Access

The exact path `/localstack` uses the existing [Google login](../../mcp/oauth2-proxy/README.md).
TLS terminates at the home router. The ingress sends anonymous visitors
to sign in. The web container also checks the session with oauth2-proxy
on every page request, including direct ClusterIP requests. It forwards
only the cookie and fixed proxy headers. The email from the auth response
must match the owner's entry in `manifests/nginx.conf`. Other Homepage
users can see the tile and its availability indicator but get HTTP 403
on the dashboard. Keep the owner entry aligned with the Google account
when changing the shared allow-list.

The page contains no scripts, external assets or AWS credentials. nginx
serves a read-only file with private, no-store caching. There is no route
from the browser to the collector or AWS API. Existing direct LAN clients
still have their original access to port 4566 and the NodePorts outside
this login boundary.

## Snapshot

The collector uses the Python SDK bundled with the pinned LocalStack
image, without starting another emulator. It calls the internal service
with the local `test` identity in `us-east-1`. Only already-running services
are queried to avoid starting idle emulators on the small cluster nodes.
The page shows service states and up to 100 names per resource type.
Object bodies, queue messages, table rows, stack parameters and function
configuration are excluded from the page.

The collector replaces the snapshot atomically and waits 60 seconds
between runs. Reload to see the latest snapshot and check its Moscow
timestamp. A dash means an inactive service or an unavailable result,
while zero indicates a successful empty list. The collector checks the
snapshot age once a minute and restarts after two consecutive checks
with a missing file or a snapshot older than four minutes. Kustomize changes the
ConfigMap name on edits to roll out the new code and nginx configuration.
