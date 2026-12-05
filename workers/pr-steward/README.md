# GitHub App webhook

GitHub sends installed-repository events to the Cloudflare Worker at
`https://apollo-pr-steward.nobodyiam.workers.dev/github`. The Worker verifies the
HMAC over the original bytes and queues a compact event pointer. The consumer
dispatches the controller workflow on its default branch. Actions retrieves
the live GitHub objects before selecting a PR and again before publication.

## Configuration

Use Wrangler 4 from this directory. Create the two queues named in
`wrangler.jsonc` with `wrangler queues create <name>`, then run
`wrangler deploy`. Configure secrets with `wrangler secret put <name>`.

| Worker secret | Value |
| --- | --- |
| `WEBHOOK_SECRET` | A random shared secret also configured on the App registration |
| `DISPATCH_TOKEN` | A fine-grained token for `nobodyiam/automation` with Actions write permission |

On the GitHub App registration, enable the webhook, set the HTTPS URL and shared
secret, keep TLS verification enabled and subscribe to Pull requests, Pull
request reviews, Pull request review comments, Pull request review threads, Issue comments, Workflow runs,
Check runs and Statuses. Approve installation changes if GitHub requests them.
Select both `apollo` and `apollo-java` in the App installation. The
`REPOSITORIES` map in `wrangler.jsonc` binds each numeric repository ID to
its upstream name and feature fork. The queue carries the verified ID so
identical PR numbers on different upstreams reach the right controller profile. Contributor PRs trigger a review on open, reopen, synchronize,
base retarget and transition out of draft. Completed CI and reviews can wake a deferred
ready notice. The Pull request review threads subscription also wakes it when the final
thread is resolved without another commit or CI event. Keep the model credentials and fork deploy key in Actions.

## Verification and recovery

Set `OBSERVE_ONLY` to `"true"` to verify routing. The queue retains the original
observation flag if live handling resumes before a message is consumed. A
workflow run with `observe_only` stops after `route`; its log gives the PR,
current head and routing decision. Compare that result with the PR or check
identified by the GitHub delivery.
Redeliver an App delivery from GitHub's **Advanced → Recent deliveries** to
repeat a check. Cloudflare retries failed dispatches and places exhausted
messages in `apollo-pr-steward-failed`. A failed HTTP receipt before enqueue
remains visible in GitHub and can be redelivered there.

Set `OBSERVE_ONLY` to `"false"` and deploy to resume live handling.
Overlapping and repeated deliveries on the same PR share the existing Actions
queue and verified publication receipts.

Run `node --test workers/pr-steward/*.test.mjs` and
`python3 -m unittest discover -s automations/pr-steward` from the repository root.
