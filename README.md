# Automation

Personal GitHub development workflows and their project configurations.

## PR Steward

PR Steward receives review and CI events from registered repositories. It checks the upstream PR, assesses the feedback, and publishes a verified fix to the original feature branch in the contributor's fork. It can also answer a question in its thread, stay silent on obsolete feedback, or ask for a maintainer's decision or final review.

The workflow runs on the default branch of this automation repository. Upstream PRs, the contributor's feature branches, and the controller can all have different default branches.

- [The workflow](.github/workflows/pr-steward.yml) selects a project, gathers evidence, runs Codex in a separate job, and publishes validated results.
- [The worker](automations/pr-steward) verifies source runs, current commits, review threads and required checks. Retries come back to this repository.
- [Apollo's policy](projects/apolloconfig/apollo/policy.json) configures its fork name, allowed paths, CI checks and five-PR pilot. Its [review instructions](projects/apolloconfig/apollo/prompt.md) guide Codex. Closed PRs with the pilot label retain their place in the count.

### Connecting a project

1. Add `projects/OWNER/REPO/policy.json` and `prompt.md` for the upstream. Choose the contributor's fork name and a project-specific GitHub environment. The workflow validates the profile before requesting any privileged token.
2. In this repository, restrict the project's environment to the controller's default branch. Configure `PR_STEWARD_APP_ID` (variable), `PR_STEWARD_APP_PRIVATE_KEY` and `PR_STEWARD_FORK_SSH_KEY` (environment secrets). The App needs upstream **Contents**, **Checks**, **Commit statuses** and **Issues** read access, **Pull requests** write access for replies and labels, and **Actions** write access for CI retries. The SSH key belongs to the feature fork. Configure the controller repository's `OPENAI_API_KEY` secret for the assessment job.
3. Register the feature fork with the upstream PR event forwarder and set this repository as its receiver for `pr-steward.yml`. A token with **Actions: write** restricted to this private controller can deliver events from the upstream. GitHub reads the workflow from the controller's default branch.
4. For a receipt-only check, dispatch `pr-steward.yml` with the two string inputs `source_repository` and `source_run_id`. With a registered project and an empty `PR_STEWARD_ACTIVE_PROJECTS` repository variable, only the receipt job runs. Add the upstream's full name to that whitespace-separated variable to enable automated handling. Removing the name pauses it.

Run `python3 -m unittest discover -s automations/pr-steward -v` to test project selection, event handling and publication.
