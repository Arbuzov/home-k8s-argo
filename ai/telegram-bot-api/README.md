# Local Telegram Bot API

Single instance of [Telegram's Bot API server](https://github.com/tdlib/telegram-bot-api) in local mode. The [aiogram container](https://hub.docker.com/r/aiogram/telegram-bot-api) is pinned to its multi-platform 10.5 digest (including linux/arm64). The manifest runs the binary directly as UID/GID 101 to avoid the image entrypoint's root-only ownership changes. It creates private data and temp directories on the retained local-ssd claim on kube-worker-3. The requested 10 GiB is not a disk quota with this provisioner; monitor available space on the underlying SSD.

In-cluster endpoint: `http://telegram-bot-api.telegram-bot-api.svc.cluster.local:8081`. Do not expose it via Ingress or a router. This is plain HTTP on the trusted cluster network, not namespace-level access control. In local mode trusted bots can use internal webhook URLs. Do not share it with untrusted clients. The data directory can contain sensitive bot state and files.

## Activation

1. Obtain application `api_id` and `api_hash` from [my.telegram.org](https://my.telegram.org/apps). These are distinct from any BotFather token.
2. Create the out-of-band Secret `telegram-bot-api-credentials` in namespace `telegram-bot-api` with keys `TELEGRAM_API_ID` and `TELEGRAM_API_HASH`. For example, use an existing private env file outside the checkout with permissions 0600:

   ```sh
   kubectl -n telegram-bot-api create secret generic telegram-bot-api-credentials \
     --from-env-file=/secure/path/telegram-bot-api.env
   ```

   Do not put credentials in Git, chat, command arguments, or logs.
3. Change `replicas: 0` to `replicas: 1` in Git. Argo CD reconciles the StatefulSet and Kubernetes allocates the PVC on its first pod. Do not scale beyond one.
4. Check pod readiness, PVC binding and service endpoints. TCP readiness proves only the HTTP listener. Use a dedicated test bot for an authenticated `getMe` and local-mode file test before any production migration.

## Existing bots

No existing webhooks, pollers, or n8n workflows change when this Application is deployed. Migration is separate: follow the [upstream logout and move procedure](https://github.com/tdlib/telegram-bot-api#moving-a-bot-to-a-local-server), with one consumer and a rollback plan. A local-mode `getFile` can return an absolute path in the server pod rather than a path on the n8n worker; validate the file transfer end to end before changing the audio workflow. Avoid logging request URLs containing bot tokens.
