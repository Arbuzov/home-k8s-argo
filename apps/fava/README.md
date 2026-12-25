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
- Secret `fava-base`, key `finance.beancount`, contains the validated original
  snapshot. Keep this file unchanged and retain the source documents privately.
- Secret `fava-sources`, key `config.json`, holds the expected Gmail address
  (`owner`), exact bank addresses (`banks`), receipt domains (`ofd`), earliest
  Gmail timestamp in seconds (`since`), SHA-256 hashes of included files
  (`originals`) and the private map of hashed account IDs to open Beancount
  accounts (`accounts`). Build the mapping using the adapters in `formats.py`.
- Secret `fava-trigger`, key `key`, contains the random n8n header credential.
- Secret `fava-gmail`, key `oauth.json`, contains the desktop OAuth client ID,
  client secret and offline refresh token as `client_id`, `client_secret` and
  `refresh_token`. Only the Gmail read-only scope is accepted. The importer
  verifies the mailbox address after refresh. Missing consent pauses imports.

From the private directory containing the validated journal and a single-line
`owner-email.txt` file, create the Secrets once.

```sh
kubectl --context kubernetes-local -n fava create secret generic fava-owner --from-file=email=owner-email.txt
kubectl --context kubernetes-local -n fava create secret generic fava-base --from-file=finance.beancount
kubectl --context kubernetes-local -n fava create secret generic fava-sources --from-file=config.json
kubectl --context kubernetes-local -n fava create secret generic fava-trigger --from-file=key
kubectl --context kubernetes-local -n fava create secret generic fava-gmail --from-file=oauth.json
```

The importer expects this application's baseline format with one asset posting
first and one balancing posting per transaction, exact minor units and currency
suffixes on bank accounts. Keep an offline backup of the original journal.
Provision a separate 1Gi ReadWriteOnce claim `fava-state` on the same local SSD
as the wheel cache. Before first deployment, run `Ledger(base, sources, root).publish()`
with the exact base text, parsed private config and mounted claim root. Restore an
existing index when migrating. Keep `index.json` and `published/finance.beancount`
together, writable by UID 10001. Back up the index, original baseline and private
settings before changing the adapters. A missing index with an existing journal
or a changed baseline stops the importer. Restore the matching files to recover.
Fava sees only the published directory, mounted read-only.

## Mail import

The workflow is managed in n8n separately from Git. Connect an hourly Schedule
Trigger at minute 17 and a Manual Trigger to a single HTTP Request node with
header auth, a 240 second timeout and no saved success data. Publish it to call
`POST http://fava-import.fava.svc.cluster.local:8081/sync` with the
`X-Fava-Trigger` credential. There is no public route to this port. Responses
contain counts or an error code. A NetworkPolicy limits the sync port to n8n
pods on networks with policy enforcement. Only the importer can read Gmail credentials.
The report container retains the existing owner check. Neither container needs
a Kubernetes API token.

Each run processes up to 40 messages. A seven-day lookback protects against
late delivery. Message and file hashes suppress replays. The importer accepts
supported IDBank PDF and XLSX statements, T-Bank CSV and RUB movement PDF
exports, and itemized fiscal mail. It checks statement totals where available.

For card PDFs, add the exact authenticated sender to the private bank list and
map SHA-256 of the UTF-8 string `movement:` followed by the twenty account digits
to a dedicated RUB account in `movement_accounts`. Use one unique account per
mapping, with one component between Assets:TBank or Liabilities:TBank and
the RUB suffix, outside the baseline. Keep
the mapping stable. The importer verifies both signed totals and preserves
repeated payments within a minute. It rejects conflicting overlaps in either
order for completed days. A statement issued on the final day may include
only part of that day. Later statements can add rows for it. Use the
saved card turnover query to compare each side against the bank. Dates are
operation dates. The query shows both totals as positive amounts. In the
journal a credit card purchase credits the liability (negative posting)
and debits expenses. Cash withdrawals and transfers post to clearing, while card
purchases and refunds affect expenses. Movements exclude opening balances.
PDF extraction is limited to 180 pages and the existing attachment size cap.

For the remaining formats the
importer compares signed amounts, posting dates and occurrence counts. Nearby
dates with equal amounts or increased multiplicity require reconciliation.
Equal amounts on the same day across separate statements may also need manual
comparison. Each validated attachment is independent, so a locked attachment
does not block its valid siblings. A failed Gmail API run discards uncommitted
changes and leaves the checkpoint untouched. The worker rebuilds the published
view from the index on startup. Unsupported formats and conflicting receipts remain
in the private review index. Inspect `review` by hashed Gmail message ID and
optional MIME part number. To retry a corrected parser, stop the worker, back
up the index, clear the affected mail and review keys and rewind the checkpoint.
This retries rejected documents only. For previously accepted data, restore
the last clean index and replay from that checkpoint. Monitor free space on
the private claim and expand it before it lacks room for a second copy of
the index and journal. Messages over the whole-response limit go to review.

Fiscal identifiers deduplicate final receipts. Returns carry negative quantities
and amounts. Advances are skipped. Item events are separate from monetary
postings. A bank reference requires a unique merchant, date and amount match.
Every publish repeats matching across the whole journal, including late
statements and refunds. Receipt items expose `reconciliation` as `matched`,
`unknown-shop`, `no-operation` or `ambiguous`. Only matched items have a
nonempty `bank_ref`. A second candidate on either side removes the link.

Keep merchant configuration in the private source JSON. Optional `bank_shops`
maps individual terminal aliases (literal text delimited by non-alphanumeric
characters) to exact receipt domains. For receipts without a domain,
`issuer_shops` maps the SHA-256 hex digest of UTF-8 `inn:<digits>` to the
verified domain. For automatic recognition, `issuer_names` maps the same
digest to a verified seller name. Require the name directly before the sole
INN in the receipt and as the seller in the dated email subject. Historical receipts
can use `receipt_issuers`, keyed by full receipt digest with the issuer digest
as value, after verifying the original receipt. These digests remain private.
The published shop displays the verified domain. The raw receipt, bank amounts
and account categories are preserved. Multiple possible shops for the same
bank payment block matching for every candidate.

The importer validates the complete journal before replacing the published file.
Verify the owner's session, transaction count, item count and zero ledger errors
after deployment. Run tests from this directory with the locked dependencies.

```sh
PYTHONPATH=manifests python -B -m unittest discover -s tests
```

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
The install container sees no financial data. Refresh wheels before merging
dependency changes.
