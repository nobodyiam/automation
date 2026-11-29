# Automation

Personal GitHub development workflows and their project configurations.

## PR Steward

PR Steward receives review and CI events from registered repositories. It checks the upstream PR, assesses the feedback, and publishes a verified fix to the original feature branch in the contributor's fork. It can also answer a question in its thread, stay silent on obsolete feedback, or ask for a maintainer's decision or final review.

The workflow runs on the default branch of this automation repository. Upstream PRs, the contributor's feature branches, and the controller can all have different default branches.

- [The workflow](.github/workflows/pr-steward.yml) selects a project, gathers evidence, runs Codex in a separate job, and publishes validated results.
- [The worker](automations/pr-steward) verifies source runs, current commits, review threads and required checks. Retries come back to this repository.
- [Apollo's policy](projects/apolloconfig/apollo/policy.json) configures its fork name, allowed paths, CI checks and five-PR pilot. Its [review instructions](projects/apolloconfig/apollo/prompt.md) guide Codex. Closed PRs with the pilot label retain their place in the count.

### Connecting a project

1. Add `projects/OWNER/REPO/policy.json` and `prompt.md`. The policy selects the project's protected environment, fork, base branch, allowed files and required checks. The receiver checks the actual upstream PR before assessing or publishing feedback.
2. Enable the event forwarder in the upstream repository and add the controller as a receiving repository in its `PR_EVENT_SUBSCRIPTIONS` Actions variable. Each receiver gets every supported event. The trusted receiver filters by project, PR author, source fork, branch and pilot scope.
3. Configure the following settings. Restrict the upstream forwarding environment to its default branch and the controller project environment to this repository's default branch.

| Location | Setting | Used for |
| --- | --- | --- |
| Upstream repository variable | `PR_EVENT_SUBSCRIPTIONS` | Apollo uses `{"nobodyiam/automation":{"workflow":"pr-steward.yml","token_id":"53838070"}}`. The map key is the destination. The numeric suffix selects its credential. |
| Upstream environment secret | `PR_EVENT_DISPATCH_TOKEN_53838070` | Personal access token with Actions write access to this private receiver. |
| Controller repository variable | `PR_STEWARD_ACTIVE_PROJECTS` | Whitespace-separated upstream names enabled for processing. Remove a name to keep receiving events while pausing handling. |
| Controller repository secret | `OPENAI_API_KEY` | Calls Codex in the isolated assessment job. |
| Project environment variable | `PR_STEWARD_UPSTREAM_APP_ID` | GitHub App used to read and respond to the upstream PR. |
| Project environment secret | `PR_STEWARD_UPSTREAM_APP_PRIVATE_KEY` | Signs short-lived upstream installation tokens. Configure Contents, Checks, Commit statuses and Issues read, Pull requests and Actions write. The App posts replies and handoffs under its bot account. |
| Project environment secret | `PR_STEWARD_FORK_PUSH_SSH_PRIVATE_KEY` | Pushes the fix to the original branch. The matching write-enabled deploy key belongs to the contributor's fork. |

For another upstream, create its own profile and environment with the same three project setting names. Install the App on the new upstream and register a dedicated deploy key on its feature fork. The repository-level OpenAI key is shared.

For a receipt check, dispatch `pr-steward.yml` with the upstream repository name and a real completed source run ID. `select` records receipt. For an enabled project, `prepare` verifies the original event. `assess` and `publish` run only when the event qualifies. When rotating credentials, set the replacements, verify dispatch, App authentication and fork push access, then revoke the replaced credentials at their issuers.

Run `python3 -m unittest discover -s automations/pr-steward -v` to test project selection, event handling and publication.
