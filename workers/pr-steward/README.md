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
request reviews, Pull request review comments, Issue comments, Workflow runs,
Check runs and Statuses. Approve installation changes if GitHub requests them.
The installation and repository IDs in `wrangler.jsonc` bind the ingress to
this installation. Keep the model credentials and fork deploy key in Actions.

## Cutover and recovery

Start with `OBSERVE_ONLY` set to `"true"`. The queue retains the original
observation flag even if cutover occurs before a message is consumed. A
workflow run with `observe_only` stops after `route`; its log gives the PR,
current head and routing decision. Compare it to the legacy run for the same
comment, CI attempt, terminal external check, and draft-to-ready transition.
Redeliver an App delivery from GitHub's **Advanced → Recent deliveries** to
repeat a check. Cloudflare retries failed dispatches and places exhausted
messages in `apollo-pr-steward-failed`. A failed HTTP receipt before enqueue
remains visible in GitHub and can be redelivered there.

Set `OBSERVE_ONLY` to `"false"` and deploy for live handling. Remove this
controller's entry from the upstream `PR_EVENT_SUBSCRIPTIONS` and
`PR_EVENT_COALESCE_CI_FOR` variables after confirming live receipt. Leave other
receivers in place. Retire the old upstream dispatch credential after cutover.
To pause publication from the App, deploy with observation enabled again.
Overlapping and repeated deliveries on the same PR share the existing Actions
queue and verified publication receipts.

Run `node --test workers/pr-steward/*.test.mjs` and
`python3 -m unittest discover -s automations/pr-steward` from the repository root.
