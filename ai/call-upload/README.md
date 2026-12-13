# Call upload

The interface at `https://dev.whitediver.keenetic.link/calls/` accepts MP3,
WAV, OGG/Opus, M4A and MP4 up to 1,000,000,000 bytes and four hours. The existing
Google oauth2-proxy authenticates the two approved accounts; ingress supplies
the authenticated email, and jobs and downloads are scoped to that email.
The internal callback is separately protected by a bearer token and is not
exposed by the ingress. The callback and webhook tokens belong in n8n
credentials and the out-of-band `call-upload-secrets` Secret, not Git.

The service streams uploads to a local persistent volume, validates duration,
converts M4A and the first audio track of MP4 to 96 kbit/s MP3 with the existing ARM64 FFmpeg image, and
streams the result to Yandex Object Storage. The browser never sends audio to
n8n. The service probes the number of audio channels after conversion: SpeechKit
speaker labeling is enabled for mono and disabled for multichannel recordings,
because its labeling supports only mono. Multichannel results use channel tags;
those identify speakers only when the recording separates speakers by channel.
The service samples the beginning, middle and end of stereo recordings and
downmixes near-identical channels to mono before recognition. Quiet samples do
not count toward the comparison. This avoids duplicate transcripts while
allowing SpeechKit to distinguish voices in a mixed mono recording. Stereo with
distinct channels remains stereo. When a retry needs an additional converted
object, both objects are removed after the transcript is downloaded.
Publish the n8n workflow before deploying the channel-aware service. During a
rolling transition, the workflow treats requests without a channel count as
multichannel to avoid rejecting stereo input; these legacy requests do not get
mono speaker labeling. SpeechKit returns channel tags for stereo without an
additional channel-tagging setting.
Only one upload or preparation runs at a time; simultaneous uploads receive
503. Kubernetes `local-ssd` retains the volume independently of the PVC. The
database and pending uploads live on that volume. An interrupted local upload
or conversion is marked failed on restart; SpeechKit operations already
submitted continue in n8n. A successful transcript is saved in SQLite and can
be downloaded after the browser is closed. The source object is deleted after
the first successful download; if deletion fails, the next download retries.
Failed jobs may leave an object and need manual cleanup. Protect and back up
the volume because transcripts contain private conversations.

`workflow.js` is the n8n Workflow SDK definition for the separate web workflow.
It uses the same SpeechKit model, polling and text assembly as the Telegram
workflow, while leaving the latter unchanged. It uses the existing encrypted
`Yandex SpeechKit` credential and two dedicated credentials, `Call Upload
Webhook` and `Call Upload Callback`. The SDK may auto-assign an unrelated
header credential; inspect all six node credentials before publishing. Errors
from processing nodes are routed to the callback. Waiting executions are
durable in n8n and can resume after a restart.

Ingress uses a separate `/calls` path with its own 1000 MiB HTTP body limit
and streaming enabled; changing the global n8n upload limit is unnecessary.
The S3 secret contains static credentials copied from the existing n8n S3
credential. The FFmpeg image is pinned to the same tested ARM64 digest as the
existing converter, and does not load any Whisper models.
