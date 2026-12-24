# Fava

Open [Fava](https://dev.whitediver.keenetic.link/fava/) with the owner's Google account.
Ingress starts the shared Google login. The application independently asks oauth2-proxy
to validate the cookie on every report request, then compares the verified email with
the single address in `fava-owner`. Client identity headers have no authority.
Only GET and HEAD reach the read-only Fava application. The health endpoint returns
no ledger data. Cluster administrators with access to Secrets or pod exec retain access.

## Private inputs

Create the `fava` namespace first, then provision these Secrets and the wheel
cache outside Git before the first sync. The router terminates TLS. The shared
Google proxy needs `--set-xauthrequest=true` and the parent-domain session cookie.
Choose the owner's existing address from the Google proxy allowlist. The login
redirect returns to the overview so financial filters stay out of OAuth URLs.

- Secret `fava-owner`, key `email`, contains the single Google account.
- Secret `fava-ledger`, key `finance.beancount`, contains a validated snapshot.
  Keep the canonical file and original statements in private storage. The mounted
  copy is read-only. Check the size before replacing it because a Secret has a
  1 MiB limit. Use private persistent storage when approaching that limit.

From the private directory containing the validated journal and a single-line
`owner-email.txt` file, create the Secrets once.

```sh
kubectl --context kubernetes-local -n fava create secret generic fava-owner --from-file=email=owner-email.txt
kubectl --context kubernetes-local -n fava create secret generic fava-ledger --from-file=finance.beancount
```

Validate each new file with Beancount and reconcile its entries against the source
before replacing the Secret. Restart the deployment after changing either Secret
and verify the owner session, ledger errors and transaction count.

## Offline startup

The worker has intermittent connectivity to PyPI. The independent `fava-wheels`
ReadWriteOnce PVC uses 256Mi on `local-ssd` on `kube-worker-3`. It contains only
public CPython 3.12 ARM64 wheels. To rebuild, create the claim outside Argo,
mount it on a temporary pod on that worker and run the following on a matching
ARM64 Linux environment with the claim mounted at `/wheels`.

```sh
python -m pip download --only-binary=:all: --require-hashes -r manifests/requirements.txt -d /wheels
```

Remove the temporary pod after seeding. The init container verifies every wheel
against the lock file before installation. The upgrade flag replaces partially
installed packages on init retries using the same pinned wheels.
Only the serving container sees the
financial data. Refresh wheels before merging dependency changes.
