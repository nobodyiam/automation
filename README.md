# Automation

Personal GitHub development workflows and their project configurations.

## PR Steward

PR Steward receives review and CI events from registered repositories. It checks the upstream PR, assesses the feedback, and publishes a verified fix to the original feature branch in the contributor's fork. It can also answer a question in its thread, stay silent on obsolete feedback, or ask for a maintainer's decision or final review.

For Apollo server and Java SDK PRs opened by other authors, Steward independently reviews the current diff.
Steward submits one advisory GitHub review per assessed head with actionable findings.
It posts line-specific findings as individual threads on the PR diff, including
deletions and visible context. General findings and any locations that cannot be
verified against GitHub's diff stay in the review summary. A clean
assessment can announce **Ready for a maintainer's final review** once required checks
pass, the PR is mergeable and outstanding review threads are resolved. New commits
receive a fresh assessment. Duplicate deliveries share a per-PR queue and a bot-authored
receipt for the head and base branch. Contributor reviews have their own schema and
publisher. The publisher's upstream token can post PR reviews and read checks. Only
the owner's fix publisher uses a fork deploy key during PR processing.

The workflow runs on the default branch of this automation repository. Upstream PRs, the contributor's feature branches, and the controller can all have different default branches.

- [The workflow](.github/workflows/pr-steward.yml) identifies the project and PR, and drops draft or pending readiness signals. Eligible work enters a queue for that PR. [The processing workflow](.github/workflows/pr-steward-handle.yml) gathers evidence, runs Codex in a separate job and publishes validated results.
- [The worker](automations/pr-steward) verifies source runs, current commits, review threads and required checks. Retries come back to this repository.
- During final review, Steward checks the fixing commits against the current head. It replies to each open thread with links to the verified commits and resolves the thread after GitHub confirms the reply. It checks the PR and CI again before mentioning the maintainer. A retry can resume after a partial publication. Feedback that cannot be traced to a verified fix stays open for a decision.
- The [Apollo server](projects/apolloconfig/apollo/policy.json) and [Java SDK](projects/apolloconfig/apollo-java/policy.json) profiles select their own forks, deploy keys and CI checks. Open PRs from the controller owner and the matching fork qualify for fixes, including drafts. The optional `review_contributors` policy also enables advisory review on non-draft PRs from other authors with public heads, including same-repository branches.
- [Shared review instructions](automations/pr-steward/prompt.md) ask Codex to assess each review comment against the current head. It can inspect the entire diff, including renames, deletions and binary entries. For a verified fix, the publisher applies exact replacements to existing changed text files on the original feature branch. A decision or an edit the publisher cannot verify goes to the maintainer. Drafts can receive fixes and replies. The final ready notice goes only to a non-draft PR, and a human retains approval and merge.

### Connecting a project

1. Add `projects/OWNER/REPO/policy.json` and `review.md`. Both assessment modes append the project guidance to their shared instructions. The policy selects the project's protected environment, fork and required checks. The receiver checks the actual upstream PR before assessing or publishing feedback.
2. Install the upstream GitHub App on the repository and configure its [webhook receiver](workers/pr-steward/README.md). The receiver authenticates deliveries, queues object identifiers and dispatches this repository. The controller checks the current PR, author and source fork again. Existing projects using the Actions forwarder can keep delivering source run IDs during migration.
3. Configure the following settings. Restrict the controller project environment to this repository's default branch.

| Location | Setting | Used for |
| --- | --- | --- |
| Controller repository variable | `PR_STEWARD_ACTIVE_PROJECTS` | Whitespace-separated upstream names enabled for processing. Remove a name to keep receiving events while pausing handling. |
| Controller repository variable | `PR_STEWARD_MODEL` | Codex model ID for assessments across all enabled projects. |
| Controller repository variable | `PR_STEWARD_REASONING_EFFORT` | Codex reasoning effort for those assessments. Choose a level supported by the selected model. |
| Controller repository secret | `OPENAI_API_KEY` | Calls Codex in the isolated assessment job. |
| Project environment variable | `PR_STEWARD_UPSTREAM_APP_ID` | GitHub App used to read and respond to the upstream PR. |
| Project environment variable | `PR_STEWARD_AUTO_RESOLVE` | Set to `true` after granting the installed App Contents write on the upstream. Only final assessments with verified fixing commits request a separate short-lived token for GitHub's thread-resolution mutation. With this setting off, Steward posts the verified commit links and waits for someone to resolve the threads before sending a final notice. |
| Project environment secret | `PR_STEWARD_UPSTREAM_APP_PRIVATE_KEY` | Signs short-lived upstream installation tokens. Configure Contents, Checks, Commit statuses and Issues read, Pull requests and Actions write. The App posts replies and handoffs under its bot account. |
| Project environment secret | Secret named by `fork_push_secret` in the profile | Pushes the fix to the original branch. The matching write-enabled deploy key belongs to the contributor's fork. |

To change the model or reasoning effort for new runs, edit the repository variables under **Settings → Secrets and variables → Actions → Variables**. An unset variable uses the corresponding Codex default.

The two Apollo profiles share the protected `pr-steward-apollo` environment and GitHub App.
Each installation token is scoped to the selected upstream. The owner publisher selects
`PR_STEWARD_FORK_PUSH_SSH_PRIVATE_KEY` for Apollo or
`PR_STEWARD_APOLLO_JAVA_FORK_PUSH_SSH_PRIVATE_KEY` for the Java SDK.
Each public key is registered only on the corresponding feature fork.
Declare each profile's secret name in `pr-steward-handle.yml` and pass it under
the same name in the `handle` job of `pr-steward.yml`. Keep the values in the
protected environment. Only the selected key is bound to `FORK_DEPLOY_KEY`.

To verify a project's deploy key, dispatch `pr-steward.yml` on the default
branch with `source_repository` and `verify_fork_key=true` only. The reusable
workflow checks the fork's parent and uses the publisher's SSH settings to run
`git push --dry-run`. This checks access to GitHub's push service without
creating a branch, processing PR feedback or testing branch protection rules.

The Actions title includes the webhook delivery ID or original run ID and the retry number. The routing job logs the event and workflow path. Separate comments and failed CI attempts queue independently on the same PR. The publisher verifies the latest head and discussion. Bot-authored receipts and commit trailers identify previously applied replies and fixes. A silent skip has a private seven-day receipt scoped to the assessed head, event, discussion and controller version. An edit or a new head can therefore get a new assessment. Background readiness failures stay in Actions. Repeated processing failures for actionable feedback produce one public handoff per PR, failing stage and deployed controller version.

For a receipt check, dispatch `pr-steward.yml` with the upstream repository name and a real completed source run ID. `select` records receipt. For an enabled project, `route` verifies the original event and the worker rechecks the PR before acting. `assess` and `publish` run only when the event qualifies. When rotating credentials, set the replacements, verify dispatch, App authentication and fork push access, then revoke the replaced credentials at their issuers.

Run `python3 -m unittest discover -s automations/pr-steward -v` to test project selection, event handling and publication.
