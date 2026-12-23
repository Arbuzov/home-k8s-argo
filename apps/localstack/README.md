# localstack

A local AWS emulator for testing services such as S3 and SQS without a real
AWS account. Deployed from the official chart at `https://helm.localstack.cloud`
(chart `localstack`, pinned to `0.7.1`).

This file holds the rationale that, by repo convention, must **not** live as
comments inside `application.yaml` (see the root `CLAUDE.md`).

## Community image pin

Use `localstack/localstack:4.14.0` without injecting `LOCALSTACK_AUTH_TOKEN`.
The [unified image](https://blog.localstack.cloud/localstack-for-aws-release-2026-03-0/)
requires activation from 2026.03 onward. The floating `latest` tag pulled
2026.10.0, which exited with code 55 when activation returned `access.restricted`.
The existing Kubernetes Secret can remain unused.

This [legacy Community release](https://blog.localstack.cloud/the-road-ahead-for-localstack/)
has limited service coverage and receives no security backports. Keep it on
the trusted LAN. Before upgrading, verify activation and restore the token
reference from the `localstack` Secret for releases that require it.

## `resources.requests` and long probe tolerances

Keep LocalStack on the two larger nodes, kube-master and kube-worker-3.
When StackPort polled six services on a small worker shared with Grafana,
LocalStack used about 350 MiB. The node went NotReady and StackPort returned
HTTP 502 on S3 and Lambda lists while it could not connect to the emulator.
Reserve 512 MiB for the warmed process and allow room for growth.

The smaller workers have about 830 MiB allocatable RAM each. On first deploy, LocalStack was
stuck in `CrashLoopBackOff`: the chart's default liveness/readiness probes
(10s initial delay, 5 failures × 10s ≈ 60s tolerance) killed the container
mid-boot every time — a single internal init step
(`_resolve_api_provider_specs`) alone took 25-27s, and even a first relaxed
attempt (~120s tolerance) still wasn't enough under node contention.

Fixed with two changes together:

- Request 250m CPU to give the pod a share of CPU under contention. Leave
  memory uncapped to allow for temporary peaks during initialization.
- `livenessProbe`/`readinessProbe` relaxed to a ~10 minute tolerance
  (`initialDelaySeconds: 60`, `periodSeconds: 15`, `failureThreshold: 36`) —
  generous headroom instead of guessing the exact boot time.

The chart has no `startupProbe` field (checked `templates/deployment.yaml` in
`localstack` 0.7.0 — only `livenessProbe`/`readinessProbe` are templated),
so tuning those two is the only lever available.

## No ingress, no persistence

Left at chart defaults: `service.type: NodePort` (edge service on node port
`31566`, the standard way to point an AWS SDK/CLI at an in-cluster
LocalStack), and `persistence.enabled: false` — state resets on pod restart,
which is normal for a throwaway test double.

Keep a single replica. With zero surge and one allowed unavailable pod,
the old replica is scaled down before the replacement can serve traffic.
This avoids routing clients to two independent stores during a rollout.
Expect downtime while the replacement starts. Before a
planned rollout check the active services for resources and let any tests
using the emulator finish.

## `extraDeploy`: a second Service for the cluster's external IP

`192.168.99.44` (`kube-master`'s own `wlan0` address — see
`../../platform/nginx/README.md`) is how this cluster publishes services to
the LAN, since there is no MetalLB or other LoadBalancer controller. The
mechanism kube-proxy actually honors is `spec.externalIPs`, not
`loadBalancerIP` — see `../../platform/argo-cd/README.md`.

The `localstack` chart's own `templates/service.yaml` doesn't template
`externalIPs` at all (checked `0.7.0`), so `service.type`/`service.loadBalancerIP`
values alone can't get traffic to bind there. Instead of forking the chart's
Service, a second plain `Service` named `localstack-external` is injected via
the chart's Bitnami-style `extraDeploy` list (same escape hatch used for the
`n8n` chart's `extraManifests`), selecting the same pod labels
(`app.kubernetes.io/name/instance: localstack`) and re-exposing the edge port
on `4566` — the LocalStack default AWS endpoint port — via `externalIPs:
[192.168.99.44]`. So `awslocal --endpoint-url http://192.168.99.44:4566 ...`
works from any LAN host, alongside the existing in-cluster/NodePort paths.
