# Automation

Personal GitHub development workflows and their project configurations.

## PR Steward

PR Steward receives review and CI events from registered repositories. It checks the upstream PR, assesses the feedback, and publishes a verified fix to the original feature branch in the contributor's fork. It can also answer a question in its thread, stay silent on obsolete feedback, or ask for a maintainer's decision or final review.

The workflow runs on the default branch of this automation repository. Upstream PRs, the contributor's feature branches, and the controller can all have different default branches.

- [The workflow](.github/workflows/pr-steward.yml) identifies the project and PR, and drops draft or pending readiness signals. Eligible work enters a queue for that PR. [The processing workflow](.github/workflows/pr-steward-handle.yml) gathers evidence, runs Codex in a separate job and publishes validated results.
- [The worker](automations/pr-steward) verifies source runs, current commits, review threads and required checks. Retries come back to this repository.
- During final review, Steward checks the fixing commits against the current head. It replies to each open thread with links to the verified commits and resolves the thread after GitHub confirms the reply. It checks the PR and CI again before mentioning the maintainer. A retry can resume after a partial publication. Feedback that cannot be traced to a verified fix stays open for a decision.
- [Apollo's policy](projects/apolloconfig/apollo/policy.json) configures the fork and CI checks. Every open Apollo PR authored by the controller owner from that owner's Apollo fork qualifies, including drafts. No enrollment label, PR count, file type or diff size determines admission.
- [Apollo's review instructions](projects/apolloconfig/apollo/prompt.md) ask Codex to assess each review comment against the current head. It can inspect the entire diff, including renames, deletions and binary entries. For a verified fix, the publisher applies exact replacements to existing changed text files on the original feature branch. A decision or an edit the publisher cannot verify goes to the maintainer. Drafts can receive fixes and replies. The final ready notice goes only to a non-draft PR, and a human retains approval and merge.

### Connecting a project

1. Add `projects/OWNER/REPO/policy.json` and `prompt.md`. The policy selects the project's protected environment, fork and required checks. The receiver checks the actual upstream PR before assessing or publishing feedback.
2. Enable the event forwarder in the upstream repository and add the controller as a receiving repository in its `PR_EVENT_SUBSCRIPTIONS` Actions variable. Receivers get every supported event by default. Apollo lists this controller in the optional upstream variable `PR_EVENT_COALESCE_CI_FOR` to group terminal CI signals and omit intermediate successes. The trusted receiver filters by project, open PR, author and source fork.
3. Configure the following settings. Restrict the upstream forwarding environment to its default branch and the controller project environment to this repository's default branch.

| Location | Setting | Used for |
| --- | --- | --- |
| Upstream repository variable | `PR_EVENT_SUBSCRIPTIONS` | Apollo uses `{"nobodyiam/automation":{"workflow":"pr-steward.yml","token_id":"53838070"}}`. The map key is the destination. The numeric suffix selects its credential. |
| Upstream environment secret | `PR_EVENT_DISPATCH_TOKEN_53838070` | Personal access token with Actions write access to this private receiver. |
| Controller repository variable | `PR_STEWARD_ACTIVE_PROJECTS` | Whitespace-separated upstream names enabled for processing. Remove a name to keep receiving events while pausing handling. |
| Controller repository variable | `PR_STEWARD_MODEL` | Codex model ID for assessments across all enabled projects. |
| Controller repository variable | `PR_STEWARD_REASONING_EFFORT` | Codex reasoning effort for those assessments. Choose a level supported by the selected model. |
| Controller repository secret | `OPENAI_API_KEY` | Calls Codex in the isolated assessment job. |
| Project environment variable | `PR_STEWARD_UPSTREAM_APP_ID` | GitHub App used to read and respond to the upstream PR. |
| Project environment variable | `PR_STEWARD_AUTO_RESOLVE` | Set to `true` after granting the installed App Contents write on the upstream. Only final assessments with verified fixing commits request a separate short-lived token for GitHub's thread-resolution mutation. With this setting off, Steward posts the verified commit links and waits for someone to resolve the threads before sending a final notice. |
| Project environment secret | `PR_STEWARD_UPSTREAM_APP_PRIVATE_KEY` | Signs short-lived upstream installation tokens. Configure Contents, Checks, Commit statuses and Issues read, Pull requests and Actions write. The App posts replies and handoffs under its bot account. |
| Project environment secret | `PR_STEWARD_FORK_PUSH_SSH_PRIVATE_KEY` | Pushes the fix to the original branch. The matching write-enabled deploy key belongs to the contributor's fork. |

To change the model or reasoning effort for new runs, edit the repository variables under **Settings → Secrets and variables → Actions → Variables**. An unset variable uses the corresponding Codex default.

For another upstream, create its own profile and environment with the project settings above. Install the App on the new upstream and register a dedicated deploy key on its feature fork. The repository-level OpenAI key is shared.

The Actions title includes the original run ID and retry number. The routing job logs the event and workflow path. Separate comments and failed CI attempts queue independently on the same PR. The publisher verifies the latest head and discussion. Bot-authored receipts and commit trailers identify previously applied replies and fixes. A silent skip has a private seven-day receipt scoped to the assessed head, event, discussion and controller version. An edit or a new head can therefore get a new assessment. Background readiness failures stay in Actions. Repeated processing failures for actionable feedback produce one public handoff per PR, failing stage and deployed controller version.

For a receipt check, dispatch `pr-steward.yml` with the upstream repository name and a real completed source run ID. `select` records receipt. For an enabled project, `route` verifies the original event and the worker rechecks the PR before acting. `assess` and `publish` run only when the event qualifies. When rotating credentials, set the replacements, verify dispatch, App authentication and fork push access, then revoke the replaced credentials at their issuers.

Run `python3 -m unittest discover -s automations/pr-steward -v` to test project selection, event handling and publication.
