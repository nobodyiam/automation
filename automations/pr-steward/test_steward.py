#
# Copyright 2026 Apollo Authors
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
# http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.
#

"""Exercise event routing, review outcomes and Git publication without contacting GitHub."""

from contextlib import ExitStack
import io
import json
import os
from pathlib import Path
import runpy
import shlex
import shutil
import subprocess
import tempfile
import unittest
import zipfile
from unittest.mock import Mock, patch

with patch.dict(os.environ, {"GITHUB_REPOSITORY": "contributor/automation", "SOURCE_REPOSITORY": "apolloconfig/apollo"}):
    import events
from events import AUTHOR, BASE, CONTROLLER, FORK
from github_io import InvalidReplacement, UnpublishableEdit, edit_files, fetch_evidence, push_fork, verify_fork_key
import advisory
import contributor
import project
import review
import steward


HEAD = "a" * 40
BASE_SHA = "c" * 40
WRITER = "fixture-steward[bot]"


def pull():
    return {"number": 7, "state": "open", "draft": False, "user": {"login": AUTHOR},
            "base": {"sha": BASE_SHA, "ref": "master", "repo": {"full_name": BASE}},
            "head": {"ref": "docs/guide", "sha": HEAD,
                     "repo": {"full_name": FORK, "private": False, "default_branch": "master"}},
            "changed_files": 1, "additions": 1, "deletions": 1, "labels": [],
            "title": "Document the default", "body": "Explain the value."}


def inline():
    return {"id": 21, "user": {"type": "Bot", "login": "coderabbitai[bot]", "id": 17},
            "author_association": "CONTRIBUTOR", "body": "Which value is used?",
            "path": "docs/guide.md", "line": 3, "diff_hunk": "@@ -2 +2 @@",
            "html_url": "https://github.com/apolloconfig/apollo/pull/7#discussion_r21",
            "pull_request_url": "https://api.github.com/repos/apolloconfig/apollo/pulls/7"}


def signal():
    return {"id": 11, "workflow_id": 123, "repository": {"full_name": BASE},
            "pull_requests": [], "head_branch": "docs/guide",
            "path": events.RELAY, "conclusion": "success", "status": "completed",
            "display_title": "PR event 7 21", "actor": {"id": 17},
            "event": "pull_request_review_comment"}


class GitHubFixture:
    repo = BASE

    def __init__(self):
        self.pr = pull()
        self.item = inline()
        self.threads = [{"id": "thread-21", "isResolved": False, "isOutdated": False, "path": "docs/guide.md",
                         "first": {"nodes": [{"databaseId": 21, "body": "Which value?",
                                              "author": {"login": "coderabbitai"}}]}, "last": {"nodes": []}}]
        self.issue_comments = []
        self.review_comments = [self.item]
        self.files = []
        self.writes = []
        self.pr_commits = []
        self.reviews = []
        self.check_runs = []
        self.branch = {"commit": {"sha": BASE_SHA}, "protected": True,
                       "protection": {"required_status_checks": {"contexts": []}}}

    def get(self, path):
        values = {"branches/master": self.branch,
                  f"compare/{BASE_SHA}...{self.pr['head']['sha']}?per_page=1": {"merge_base_commit": {"sha": BASE_SHA}},
                  f"commits/{self.pr['head']['sha']}/check-runs?per_page=100": {"check_runs": self.check_runs},
                  "actions/workflows/pr-event-signal.yml": {"id": 123},
                  "actions/workflows/build.yml": {"id": 42}, "pulls/7": self.pr,
                  "pulls/comments/21": self.item, "issues/comments/21": self.item,
                  "pulls/7/reviews/21": self.item}
        return values[path]

    def list(self, path):
        if path.startswith("pulls?state=open"):
            return [self.pr]
        return {"issues/7/comments": self.issue_comments, "pulls/7/files": self.files,
                "pulls/7/comments": self.review_comments, "pulls/7/commits": self.pr_commits,
                "pulls/7/reviews": self.reviews}[path.split("?")[0]]

    def graphql(self, query, **kwargs):
        if "resolveReviewThread(" in query:
            thread = next(t for t in self.threads if t["id"] == kwargs["id"])
            thread["isResolved"] = True
            self.writes.append(("resolve", thread["id"]))
            return {"resolveReviewThread": {"thread": {"id": thread["id"], "isResolved": True}}}
        return {"repository": {"pullRequest": {"headRefOid": self.pr["head"]["sha"],
                "mergeable": "MERGEABLE", "isDraft": self.pr["draft"], "reviewDecision": "REVIEW_REQUIRED",
                "reviewThreads": {"pageInfo": {"hasNextPage": False}, "nodes": self.threads}}}}

    def post(self, path, data):
        self.writes.append((path, data))
        if path.endswith("replies"):
            self.review_comments.append({"user": {"login": WRITER, "type": "Bot"}, "body": data["body"],
                                         "in_reply_to_id": int(path.split("/")[-2])})
        if path == "issues/7/comments":
            self.issue_comments.append({"user": {"login": WRITER, "type": "Bot"}, "body": data["body"]})


class Projects(unittest.TestCase):
    def test_workflow_separates_contributor_and_owner_model_settings(self):
        workflow = project.PROJECTS.parent / ".github" / "workflows" / "pr-steward-handle.yml"
        worker = workflow.read_text()
        prepare, assess = worker.split("\n  assess:\n")
        self.assertIn("PR_STEWARD_CONTRIBUTOR_MAX_ROUNDS: ${{ vars.PR_STEWARD_CONTRIBUTOR_MAX_ROUNDS }}", prepare)
        self.assertIn("round_receipt: ${{ steps.prepare.outputs.round_receipt }}", prepare)
        before, codex = assess.split("uses: openai/codex-action@")
        self.assertIn("if: inputs.review_head != ''\n        uses: actions/upload-artifact@", before)
        self.assertIn("name: ${{ needs.prepare.outputs.round_receipt }}", before)
        self.assertIn("path: ${{ runner.temp }}/review-head.txt", before)
        for field, variable, default in (("model", "MODEL", "gpt-6.2-sol"),
                                         ("effort", "REASONING_EFFORT", "medium")):
            self.assertIn(f"{field}: ${{{{ inputs.review_head && (vars.PR_STEWARD_CONTRIBUTOR_{variable}"
                          f" || '{default}') || vars.PR_STEWARD_{variable} }}}}", codex)

    def test_quota_receipt_is_only_uploaded_by_contributor_recovery(self):
        workflow = project.PROJECTS.parent / ".github" / "workflows" / "pr-steward-handle.yml"
        before, worker = workflow.read_text().split("\n  publish-contributor:\n")
        for section in (before, worker):
            self.assertIn("needs.assess.result == 'failure' && 'assess'", section)
        self.assertNotIn("quota-head.txt", before)
        retry, receipt = worker.split("steward.py retry-contributor")
        self.assertIn("id: retry", retry)
        self.assertIn("steps.retry.outputs.quota_exceeded == 'true'", receipt)
        self.assertIn("name: ${{ needs.prepare.outputs.round_receipt }}-quota", receipt)
        self.assertIn("path: ${{ runner.temp }}/quota-head.txt", receipt)

    def test_profile_keys_are_explicitly_passed_to_the_reusable_workflow(self):
        workflows = project.PROJECTS.parent / ".github" / "workflows"
        caller = (workflows / "pr-steward.yml").read_text().split("  handle:\n", 1)[1]
        worker = (workflows / "pr-steward-handle.yml").read_text()
        for profile in project.PROJECTS.glob("*/*/policy.json"):
            key = json.loads(profile.read_text())["fork_push_secret"]
            with self.subTest(profile=profile):
                self.assertIn(f"      {key}: ${{{{ secrets.{key} }}}}", caller.splitlines())
                self.assertIn(f"      {key}:\n", worker.split("permissions: {}", 1)[0])
        binding = "FORK_DEPLOY_KEY: ${{ secrets[inputs.fork_push_secret] }}"
        self.assertIn(binding, worker.split("  verify-fork-key:\n")[1].split("  prepare:\n")[0])
        self.assertIn(binding, worker.split("  publish:\n")[1].split("  publish-contributor:\n")[0])
        self.assertEqual(2, worker.count("FORK_DEPLOY_KEY:"))
        for filename, expected_count in (("pr-steward.yml", 1), ("pr-steward-handle.yml", 4),
                                         ("pr-steward-recheck.yml", 0)):
            content = (workflows / filename).read_text()
            self.assertEqual(expected_count, content.count("\n    environment:\n"))
            self.assertEqual(expected_count, content.count("\n      deployment: false\n"))
        recheck = (workflows / "pr-steward-recheck.yml").read_text()
        self.assertIn("github.ref == format('refs/heads/{0}', github.event.repository.default_branch)", recheck)
        self.assertIn("group: steward-recheck-${{ inputs.source_repository }}-pr-${{ inputs.number }}-${{ inputs.sha }}",
                      recheck)

    def test_fork_key_verification_is_separate_from_event_processing(self):
        args = {"verify_fork_key": "true", "source_repository": BASE}
        request = {"repository": {"full_name": CONTROLLER, "default_branch": "main"}, "inputs": args}
        self.assertEqual((BASE, None, False, 0), project.dispatch_input(request, CONTROLLER, "refs/heads/main"))
        with self.assertRaises(ValueError):
            project.dispatch_input(request, CONTROLLER, "refs/heads/feature")
        for field, value in (("webhook_event", "{}"), ("source_run_id", "1"), ("observe_only", "true"),
                             ("final_only", "true"), ("attempt", "1")):
            with self.subTest(field=field), self.assertRaises(ValueError):
                project.dispatch_input(dict(request, inputs={**args, field: value}), CONTROLLER, "refs/heads/main")

    def test_only_checked_in_source_profiles_can_select_credentials(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            directory = root / "team" / "second"
            directory.mkdir(parents=True)
            policy = {"upstream": "team/second", "environment": "second-project"}
            (directory / "policy.json").write_text(json.dumps(policy))
            self.assertEqual((directory, policy), project.load_project("team/second", root))
            for source in ("team/unknown", "team/..", "../second", "team/second/else"):
                with self.subTest(source=source), self.assertRaises(ValueError):
                    project.load_project(source, root)
            (directory / "policy.json").write_text(json.dumps(dict(policy, upstream="another/repo")))
            with self.assertRaises(ValueError):
                project.load_project("team/second", root)

    def test_java_selects_its_own_key_checks_and_sdk_guidance_for_both_modes(self):
        directory, policy = project.load_project("apolloconfig/apollo-java")
        self.assertEqual("apollo-java", policy["fork_name"])
        self.assertTrue(policy["review_contributors"])
        self.assertNotEqual(events.POLICY["fork_push_secret"], policy["fork_push_secret"])
        self.assertNotEqual(events.POLICY["receipt_prefix"], policy["receipt_prefix"])
        self.assertTrue({"CLAssistant", "compat-api", "compile-matrix (8)"} <= set(policy["required_checks"]))
        self.assertNotIn("build (21)", policy["required_checks"])
        with tempfile.TemporaryDirectory() as tmp:
            prompt = Path(tmp) / "prompt.md"
            for mode in ("prompt.md", "contributor-review.md"):
                project.write_prompt(directory, mode, prompt)
                self.assertIn("source.git", prompt.read_text())
                self.assertIn("ConfigData", prompt.read_text())
                self.assertNotIn("Portal OpenAPI", prompt.read_text())

    def test_paused_private_controller_accepts_receipts_without_publication_credentials(self):
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            payload = {"repository": {"full_name": CONTROLLER, "private": True, "fork": False, "default_branch": "main"},
                       "inputs": {"source_repository": BASE, "source_run_id": "11"}}
            event_file, output = folder / "event.json", folder / "output"
            event_file.write_text(json.dumps(payload))
            env = {"GITHUB_REPOSITORY": CONTROLLER, "GITHUB_REF": "refs/heads/main", "GITHUB_EVENT_PATH": str(event_file),
                   "GITHUB_OUTPUT": str(output), "ACTIVE_PROJECTS": "another/repo"}
            with patch.dict(os.environ, env, clear=True):
                project.main()
            self.assertIn("enabled=false", output.read_text().splitlines())
            self.assertIn("environment=pr-steward-apollo", output.read_text().splitlines())


class Events(unittest.TestCase):
    def setUp(self):
        self.api = GitHubFixture()
        login = patch.dict(os.environ, {"PR_STEWARD_BOT_LOGIN": WRITER})
        login.start()
        self.addCleanup(login.stop)

    def test_native_review_reuses_verified_feedback_identity_and_retries_same_pointer(self):
        pointer = {"delivery": "dc932fbe-8ba0-4170-9c8e-6e109382d969", "event": "pull_request_review_comment",
                   "number": 7, "id": 21, "sender": 17, "sender_node": "U_review"}
        webhook = {"webhook": project.parse_webhook(json.dumps(pointer))}
        self.assertEqual(events.identify(self.api, signal()), events.identify(self.api, webhook))
        with patch("steward.GitHub") as client, patch.dict(os.environ, {
                "CONTROLLER_ACTIONS_TOKEN": "fixture", "CONTROLLER_DEFAULT_BRANCH": "main"}):
            steward.dispatch(webhook, True, 1)
        args = client.return_value.post.call_args.args[1]["inputs"]
        self.assertEqual((BASE, pointer, True, 1), project.dispatch_input({
            "inputs": args, "repository": {"full_name": CONTROLLER, "default_branch": "main"}},
            CONTROLLER, "refs/heads/main"))
        for change in [{"sender": False}, {"id": "../21"}, {"untrusted": "text"}, {"delivery": "bad"},
                       {"review_completed": True}, {"recheck": True},
                       {"event": "issue_comment", "review_completed": "true"},
                       {"event": "issue_comment", "review_completed": 1}]:
            with self.assertRaises(ValueError):
                project.parse_webhook(json.dumps(dict(pointer, **change)))
        self.api.item["pull_request_url"] += "0"
        self.assertIsNone(events.identify(self.api, webhook))

    def test_webhook_check_status_ready_and_ci_recheck_live_objects(self):
        api = Mock(wraps=self.api, repo=BASE)
        def resolve(**event):
            return events.identify(api, {"webhook": event})
        self.assertEqual("status", resolve(event="pull_request", number=7, sha=HEAD)[2]["kind"])
        self.api.pr["draft"] = True
        self.assertIsNone(resolve(event="pull_request", number=7, sha=HEAD))
        self.api.pr["draft"] = False
        api.list.side_effect = lambda path: ([{"id": 44, "state": "success"}] if "statuses?" in path else [self.api.pr])
        self.assertEqual("commit-status-44", resolve(event="status", id=44, sha=HEAD)[2]["id"])
        self.assertIsNone(resolve(event="status", id=45, sha=HEAD))
        with patch.object(api, "get", side_effect=lambda path: self.api.pr if path.startswith("pulls/") else
                          {"id": 33, "status": "completed", "app": {"slug": "third-party"}, "head_sha": HEAD}):
            self.assertEqual("check-33", resolve(event="check_run", id=33)[2]["id"])
        ci = dict(signal(), workflow_id=42, name="build", path=".github/workflows/build.yml",
                  event="pull_request", run_attempt=2, head_repository={"full_name": FORK},
                  head_sha=HEAD, conclusion="failure", html_url="url")
        api.get.side_effect = lambda path: ci if path.startswith("actions/runs/") else self.api.get(path)
        self.assertIsNone(resolve(event="workflow_run", id=11, run_attempt=1))
        self.assertEqual("ci-11-2", resolve(event="workflow_run", id=11, run_attempt=2)[2]["id"])

    def test_review_binds_real_actor_to_original_fork_pr(self):
        _, ticket, event = events.identify(self.api, signal())
        self.assertEqual((FORK, "docs/guide", HEAD), (ticket["repo"], ticket["ref"], ticket["head"]))
        self.assertEqual(("pull_request_review_comment", 21), (event["kind"], event["root"]))
        other = dict(signal(), actor={"id": 18})
        self.assertIsNone(events.identify(self.api, other))
        self.api.item["pull_request_url"] += "1"
        self.assertIsNone(events.identify(self.api, signal()))

    def test_cross_author_edit_requires_the_canonical_last_editor(self):
        self.api.item["node_id"] = "CO_node"
        run = dict(signal(), actor={"id": 19, "node_id": "U_editor"})
        with patch.object(self.api, "graphql", return_value={"node": {"editor": {"id": "U_editor"}}}):
            event = events.identify(self.api, run)[2]
            self.assertTrue(event["verified_editor"])
            self.assertTrue(review.trusted_reviewer(event))
        with patch.object(self.api, "graphql", return_value={"node": {"editor": {"id": "U_elsewhere"}}}):
            self.assertIsNone(events.identify(self.api, run))

    def test_comment_triggered_ci_and_target_runs_only_wake_readiness(self):
        ci = dict(signal(), path=".github/workflows/build.yml", workflow_id=42, event="issue_comment", run_attempt=1)
        self.api.item["issue_url"] = f"https://api.github.com/repos/{BASE}/issues/7"
        self.assertEqual("status", events.identify(self.api, ci)[2]["kind"])
        self.assertIsNone(events.identify(self.api, dict(ci, display_title="Unrelated issue title")))
        target = dict(ci, event="pull_request_target", head_repository={"full_name": FORK}, head_sha="d" * 40)
        self.assertEqual("status", events.identify(self.api, target)[2]["kind"])
        foreign = dict(target, head_repository={"full_name": BASE},
                       pull_requests=[{"number": 7, "url": "https://api.github.com/repos/other/project/pulls/7"}])
        self.assertIsNone(events.identify(self.api, foreign))

    def test_general_review_and_conversation(self):
        self.api.item["issue_url"] = f"https://api.github.com/repos/{BASE}/issues/7"
        event = events.identify(self.api, dict(signal(), event="issue_comment"))[2]
        self.assertEqual(event["kind"], "issue_comment")
        self.api.item["state"] = "APPROVED"
        self.assertEqual("pull_request_review", events.identify(self.api, dict(signal(), event="pull_request_review"))[2]["kind"])
        self.api.item["body"] = ""
        self.assertEqual("status", events.identify(self.api, dict(signal(), event="pull_request_review"))[2]["kind"])
        different_actor = dict(signal(), event="pull_request_review", actor={"id": 999})
        self.assertIsNone(events.identify(self.api, different_actor))
        self.api.item["state"] = "DISMISSED"
        self.assertEqual({"kind": "status", "id": "dismissed-21"}, events.identify(self.api, different_actor)[2])
        self.api.item["pull_request_url"] += "1"
        self.assertIsNone(events.identify(self.api, different_actor))

    def test_rejects_spoofed_workflow_and_closed_or_foreign_branch(self):
        for change in [dict(workflow_id=122), dict(path=".github/workflows/unrelated.yml"),
                       dict(display_title="PR event 7 $(anything)"), dict(event="push"), dict(head_branch="other"),
                       dict(pull_requests=[{"number": 8, "url": f"https://api.github.com/repos/{BASE}/pulls/8"}])]:
            self.assertIsNone(events.identify(self.api, dict(signal(), **change)))
        pr = self.api.pr
        pr["user"]["login"] = "another-author"
        self.assertIsNone(events.destination(pr))
        pr["user"]["login"] = AUTHOR
        pr["base"]["repo"]["full_name"] = "another/upstream"
        self.assertIsNone(events.destination(pr))
        pr["base"]["repo"]["full_name"] = BASE
        pr["head"]["repo"]["full_name"] = "other/apollo"
        self.assertIsNone(events.destination(pr))
        pr["head"]["repo"]["full_name"] = BASE
        self.assertIsNone(events.destination(pr))
        pr["head"]["repo"]["full_name"] = FORK
        pr["state"] = "closed"
        self.assertIsNone(events.destination(pr))

    def test_ci_on_fork_with_no_associated_pulls_requires_exact_head(self):
        run = dict(signal(), workflow_id=42, name="build", path=".github/workflows/build.yml",
                   event="pull_request", pull_requests=[], head_repository={"full_name": FORK},
                   head_branch="docs/guide", head_sha=HEAD, run_attempt=1, conclusion="failure", html_url="url")
        self.assertEqual("ci", events.identify(self.api, run)[2]["kind"])
        for change in [dict(head_sha="c" * 40), dict(head_branch="stale"), dict(head_repository={"full_name": BASE})]:
            self.assertIsNone(events.identify(self.api, dict(run, **change)))

    def test_inline_reviews_accept_other_bots_without_echoing_our_receipts(self):
        self.api.item["user"]["login"] = "another-reviewer[bot]"
        self.api.item["author_association"] = "NONE"
        self.assertTrue(review.trusted_reviewer(events.identify(self.api, signal())[2]))
        self.api.item["user"]["login"] = WRITER
        self.api.item["body"] += "\n\n" + review.marker("the-steward-reply")
        self.assertIsNone(events.identify(self.api, signal()))

    def test_ready_transition_is_bound_to_the_fork_and_current_head(self):
        r = dict(signal(), event="pull_request", display_title="PR event 7 0",
                 head_sha=HEAD, head_repository={"full_name": FORK})
        self.assertEqual("status", events.identify(self.api, r)[2]["kind"])
        self.assertIsNone(events.identify(self.api, dict(r, head_sha="0" * 40)))
        self.api.pr["draft"] = True
        self.assertIsNone(events.identify(self.api, r))

    def test_target_ready_signal_reads_the_live_fork_pr_even_with_a_base_sha(self):
        run = dict(signal(), event="pull_request_target", display_title="PR event 7 0",
                   head_repository={"full_name": BASE}, head_branch="master", head_sha=BASE_SHA)
        for context in (run, dict(run, head_repository={"full_name": FORK}, head_branch="docs/guide", head_sha=HEAD)):
            _, ticket, event = events.identify(self.api, context)
            self.assertEqual(HEAD, ticket["head"])
            self.assertEqual({"kind": "status", "id": "ready-for-review-11"}, event)
        for change in (dict(workflow_id=999), dict(display_title="PR event 7 21"),
                       dict(head_repository={"full_name": "another/fork"}),
                       dict(head_repository={"full_name": FORK}, head_branch="unrelated"),
                       dict(pull_requests=[{"number": 8, "url": f"https://api.github.com/repos/{BASE}/pulls/8"}])):
            with self.subTest(change=change):
                self.assertIsNone(events.identify(self.api, dict(run, **change)))
        self.api.pr["draft"] = True
        self.assertIsNone(events.identify(self.api, run))
        self.api.pr["draft"] = False
        self.api.pr["head"]["repo"]["full_name"] = "another/fork"
        self.assertIsNone(events.identify(self.api, run))

    def test_terminal_commit_status_rechecks_only_the_matching_live_pr(self):
        run = dict(signal(), event="status", display_title=f"Commit status {HEAD} success",
                   head_sha=BASE_SHA, head_branch="master")
        with patch.object(self.api, "list", return_value=[self.api.pr]):
            for state in ("success", "failure", "error"):
                _, ticket, event = events.identify(self.api, dict(run, display_title=f"Commit status {HEAD} {state}"))
                self.assertEqual((HEAD, "status"), (ticket["head"], event["kind"]))
            for title in (f"Commit status {HEAD} pending", f"Commit status {BASE_SHA} success", "PR event 7 0"):
                self.assertIsNone(events.identify(self.api, dict(run, display_title=title)))

    def test_fork_sha_without_upstream_commit_association_needs_one_matching_open_head(self):
        def lookup(path):
            return [] if path.startswith("commits/") else open_pulls
        open_pulls = [self.api.pr]
        with patch.object(self.api, "list", side_effect=lookup):
            self.assertEqual(7, events.status_at_head(self.api, HEAD, "check-33")[1]["number"])
            self.assertIsNone(events.status_at_head(self.api, BASE_SHA, "check-33"))
            open_pulls.append(dict(self.api.pr, number=8))
            self.assertIsNone(events.status_at_head(self.api, HEAD, "check-33"))

    def test_external_check_wakes_only_the_current_head(self):
        run = dict(signal(), event="check_run", display_title="PR event 0 81")
        check = {"id": 81, "status": "completed", "app": {"slug": "coderabbitai"}, "head_sha": HEAD}
        original_get = self.api.get
        with patch.object(self.api, "get", side_effect=lambda path: check if path == "check-runs/81" else original_get(path)), \
             patch.object(self.api, "list", return_value=[self.api.pr]):
            self.assertEqual("status", events.identify(self.api, run)[2]["kind"])
            self.api.pr["head"]["sha"] = "b" * 40
            self.assertIsNone(events.identify(self.api, run))


class Handling(unittest.TestCase):
    def setUp(self):
        self.api = GitHubFixture()
        stack = ExitStack()
        self.addCleanup(stack.close)
        self.receiver = GitHubFixture()
        self.receiver_client = stack.enter_context(patch("steward.GitHub", return_value=self.receiver))
        self.receiver_client.side_effect = lambda repo, token: (self.api if (repo, token) == (BASE, "resolver-token")
                                                               else self.receiver_client.return_value)
        self.folder = Path(stack.enter_context(tempfile.TemporaryDirectory()))
        stack.enter_context(patch.dict(os.environ, {"GITHUB_OUTPUT": str(self.folder / "output"),
                                                   "FORK_DEPLOY_KEY": "fixture", "CONTROLLER_ACTIONS_TOKEN": "controller-token",
                                                   "CONTROLLER_DEFAULT_BRANCH": "trunk", "PR_STEWARD_BOT_LOGIN": WRITER,
                                                   "THREAD_RESOLUTION_TOKEN": "resolver-token"}))

    def prepare(self, final=False):
        steward.prepare(self.api, signal(), final, self.folder)

    def test_conflicted_ready_transition_creates_a_decision_for_the_live_head(self):
        run = dict(signal(), event="pull_request_target", display_title="PR event 7 0",
                   head_repository={"full_name": BASE}, head_branch="master", head_sha=BASE_SHA)
        state = self.api.graphql("")["repository"]["pullRequest"]
        state["mergeable"] = "CONFLICTING"
        with patch.object(self.api, "graphql", return_value={"repository": {"pullRequest": state}}):
            steward.prepare(self.api, run, False, self.folder)
            self.assertEqual("decision", steward.read(self.folder / "plan.json")["action"])
            self.assertEqual(HEAD, steward.read(self.folder / "ticket.json")["head"])

    def publish(self, action, text="", edits=None, subject="", final=False, thread_fixes=()):
        steward.save(self.folder / "plan.json", dict(action=action, text=text, edits=edits or [], subject=subject,
                                                    thread_fixes=thread_fixes))
        steward.publish(self.api, signal(), final, 0, self.folder)

    def test_dispatch_binds_the_payload_to_the_configured_repositories_and_default_branch(self):
        event_file = self.folder / "github-event.json"
        event = {"inputs": {"source_repository": BASE, "source_run_id": "11", "attempt": "0"},
                 "repository": {"full_name": CONTROLLER, "fork": False, "private": True, "default_branch": "trunk"}}
        api = Mock()
        api.get.return_value = signal()
        api.request.return_value = {"full_name": FORK, "fork": True, "parent": {"full_name": BASE}, "default_branch": "master"}
        with patch.dict(os.environ, {"GITHUB_EVENT_PATH": str(event_file), "GITHUB_REF": "refs/heads/trunk"}):
            steward.save(event_file, event)
            self.assertNotEqual(CONTROLLER, FORK)
            self.assertEqual((signal(), False, 0), steward.load_run(api))
            api.request.assert_called_once_with(f"repos/{FORK}")
            api.get.assert_called_once_with("actions/runs/11")
            invalid = [
                dict(event, repository={"full_name": BASE, "fork": True, "default_branch": "trunk"}),
                dict(event, repository={"full_name": CONTROLLER, "fork": False, "default_branch": "topic"}),
                dict(event, repository={"full_name": FORK, "fork": True, "default_branch": "trunk"}),
                dict(event, inputs=dict(event["inputs"], source_repository="other/repo")),
                dict(event, inputs=dict(event["inputs"], source_run_id="../../other")),
            ]
            for payload in invalid:
                with self.subTest(payload=payload), self.assertRaises(ValueError):
                    steward.save(event_file, payload)
                    steward.load_run(api)
            api.get.assert_called_once()
            steward.save(event_file, event)
            api.request.return_value = {"full_name": FORK, "fork": True, "parent": {"full_name": "other/source"}}
            with self.assertRaises(ValueError):
                steward.load_run(api)
            api.get.assert_called_once()

    def test_receipts_belong_to_the_configured_app_even_on_inline_comments(self):
        body = review.marker("receipt")
        def comment(login, kind):
            return {"user": {"login": login, "type": kind}, "body": body}
        self.assertTrue(review.was_sent([comment(WRITER, "Bot")], body))
        self.assertFalse(review.was_sent([comment("github-actions[bot]", "Bot"), comment(WRITER, "User")], body))

    @patch("steward.ready_checks", return_value=False)
    def test_factual_reply_once_in_original_thread_and_skip_is_silent(self, _):
        self.prepare()
        self.assertIn("Which value is used?", (self.folder / "review.json").read_text())
        self.publish("skip")
        self.assertFalse(any(p.startswith(("issues/", "pulls/")) for p, _ in self.api.writes))
        self.publish("reply", "The guide uses three.")
        self.publish("reply", "The guide uses three.")
        self.assertEqual(1, sum(p == "pulls/7/comments/21/replies" for p, _ in self.api.writes))
        (self.folder / "output").write_text("")
        self.prepare()
        self.assertEqual("", (self.folder / "output").read_text())

    def test_fix_uses_the_original_branch_and_no_comment(self):
        self.prepare()
        with patch("steward.push_fork") as push:
            self.publish("fix", subject="docs: correct the default",
                         edits=[{"path": "docs/guide.md", "before": "three", "after": "four"}])
        _, ticket, merge_base, edits, message, _ = push.call_args.args
        self.assertEqual((FORK, HEAD, "docs/guide"), (ticket["repo"], ticket["head"], ticket["ref"]))
        self.assertEqual(BASE_SHA, merge_base)
        self.assertEqual([{"path": "docs/guide.md", "before": "three", "after": "four"}], edits)
        self.assertIn("Steward-feedback: thread-21", message)
        self.assertFalse(self.api.writes)
        self.api.pr_commits.append({"commit": {"message": message}})
        (self.folder / "output").write_text("")
        self.prepare()
        self.assertEqual("", (self.folder / "output").read_text())

    def test_stale_head_or_resolved_thread_cannot_publish(self):
        self.prepare()
        self.api.pr["head"]["sha"] = "c" * 40
        self.publish("reply", "The guide uses three.")
        self.assertEqual(["actions/workflows/pr-steward.yml/dispatches"], [p for p, _ in self.receiver.writes])
        self.receiver_client.assert_called_with(CONTROLLER, "controller-token")
        self.assertEqual({"ref": "trunk", "inputs": {"source_repository": BASE, "source_run_id": "11",
                         "final_only": "false", "attempt": "1"}}, self.receiver.writes[0][1])
        self.assertEqual([], self.api.writes)
        self.receiver.writes.clear()
        self.api.pr["head"]["sha"] = HEAD
        self.api.threads[0]["isResolved"] = True
        with patch("steward.ready_checks", return_value=True):
            self.publish("reply", "The guide uses three.")
        self.assertEqual(["actions/workflows/pr-steward.yml/dispatches"], [p for p, _ in self.receiver.writes])
        self.assertEqual("true", self.receiver.writes[0][1]["inputs"]["final_only"])

    def test_route_discards_draft_status_before_the_pr_queue(self):
        self.api.pr["draft"] = True
        steward.route(self.api, signal(), True)
        self.assertFalse((self.folder / "output").exists())
        steward.route(self.api, signal(), False)
        self.assertIn("number=7", (self.folder / "output").read_text())
        with patch.dict(os.environ, {"VERIFIED_PR": "8"}):
            self.assertIsNone(steward.current_event(self.api, signal()))

    def test_pending_rollup_does_not_queue_a_readiness_worker(self):
        state = {"mergeable": "MERGEABLE", "headRefOid": HEAD, "commits": {"nodes": [
            {"commit": {"oid": HEAD, "statusCheckRollup": {"state": "PENDING"}}}]}}
        with patch.object(self.api, "graphql", return_value={"repository": {"pullRequest": state}}):
            steward.route(self.api, signal(), True)
            self.assertFalse((self.folder / "output").exists())
            state["commits"]["nodes"][0]["commit"]["statusCheckRollup"]["state"] = "SUCCESS"
            steward.route(self.api, signal(), True)
            self.assertIn("reason=readiness", (self.folder / "output").read_text())

    def test_silent_skip_is_private_and_bound_to_head_discussion_and_workflow(self):
        self.api.pr["draft"] = True
        with patch.dict(os.environ, {"GITHUB_SHA": HEAD, "RECEIPT_READ_TOKEN": "read"}):
            controller = Mock()
            controller.get.return_value = {"artifacts": []}
            self.receiver_client.return_value = controller
            self.prepare()
            expected = steward.read(self.folder / "ticket.json")
            self.publish("skip")
            key = steward.skip_key(expected)
            self.assertIn("skip_receipt=" + key, (self.folder / "output").read_text())
            self.assertNotEqual(key, steward.skip_key(dict(expected, discussion="new discussion")))
            self.assertNotEqual(key, steward.skip_key(dict(expected, head="another head")))
            self.assertEqual([], self.api.writes)
            artifact = {"name": key, "expired": False, "workflow_run": {"head_sha": HEAD, "head_branch": "trunk", "id": 1}}
            origin = {"event": "workflow_dispatch", "conclusion": "success", "path": ".github/workflows/pr-steward.yml"}
            controller.get.side_effect = [{"artifacts": [artifact]}, origin]
            (self.folder / "output").write_text("")
            self.prepare()
            self.assertEqual("", (self.folder / "output").read_text())
            controller.get.side_effect = [{"artifacts": [artifact]}, dict(origin, event="pull_request")]
            self.assertFalse(steward.already_skipped(expected))

    def test_recovery_suppresses_passive_mentions_and_deduplicates_one_failed_stage(self):
        with patch.dict(os.environ, {"GITHUB_RUN_ID": "123", "FAILURE_STAGE": "assess"}):
            steward.recover(self.api, signal(), True, 1)
            self.assertFalse(self.api.writes)
            steward.recover(self.api, signal(), False, 1)
            self.api.item["body"] += " Follow-up."
            steward.recover(self.api, signal(), False, 1)
            self.assertEqual(1, len(self.api.issue_comments))
            self.assertIn("assess step failed twice", self.api.issue_comments[0]["body"])
        self.api.pr["draft"] = True
        steward.recover(self.api, signal(), True, 0)
        self.assertFalse(self.receiver.writes)

    @patch("steward.ready_checks", return_value=True)
    def test_thread_resolution_resumes_after_a_reply_and_supersedes_an_older_ready_notice(self, checks):
        root = self.api.threads[0]
        self.api.threads.append(dict(root, id="thread-22", first={"nodes": [dict(root["first"]["nodes"][0], databaseId=22)]}))
        self.api.pr_commits = [{"sha": HEAD, "commit": {"message": "fix: update the guide"}}]
        fixes = [dict(thread_id=i, commits=[HEAD], text="The guide now gives the correct value.") for i in (21, 22)]
        ticket = events.destination(self.api.pr)
        _, threads = review.review_state(self.api, ticket)
        legacy = (f"@{AUTHOR} Ready for a maintainer's final review.\n" + review.ready_receipt(HEAD, [])
                  + "\n" + review.marker("ready-" + HEAD + review.discussion_digest(threads, [])))
        self.api.issue_comments.append({"user": {"login": WRITER, "type": "Bot"}, "body": legacy})
        self.prepare(final=True)
        evidence = steward.read(self.folder / "review.json")
        self.assertEqual(HEAD, evidence["pr_commits"][0]["sha"])
        original = self.api.graphql
        def interrupt_second_resolution(query, **kwargs):
            if "resolveReviewThread(" in query and kwargs["id"] == "thread-22":
                raise RuntimeError("transport interrupted")
            return original(query, **kwargs)
        with patch.object(self.api, "graphql", side_effect=interrupt_second_resolution), self.assertRaises(RuntimeError):
            self.publish("ready", "Both fixes verified.", final=True, thread_fixes=fixes)
        self.assertEqual([True, False], [t["isResolved"] for t in self.api.threads])
        self.assertEqual(1, len(self.api.issue_comments))
        self.prepare(final=True)
        self.publish("ready", "Both fixes verified.", final=True, thread_fixes=fixes[1:])
        self.assertEqual(["pulls/7/comments/21/replies", "pulls/7/comments/22/replies", "resolve", "resolve",
                          "issues/7/comments"], [path for path, _ in self.api.writes])
        self.assertIn(f"https://github.com/{FORK}/commit/{HEAD}", self.api.review_comments[-1]["body"])
        self.assertIn(f"@{AUTHOR}", self.api.issue_comments[-1]["body"])
        (self.folder / "output").write_text("")
        self.prepare(final=True)
        self.assertEqual("", (self.folder / "output").read_text())

    @patch("steward.ready_checks", return_value=True)
    def test_unverified_or_missing_thread_attribution_cannot_publish(self, checks):
        self.api.pr_commits = [{"sha": HEAD, "commit": {"message": "fix: clarify the guide"}}]
        self.prepare(final=True)
        for fixes in ([], [dict(thread_id=21, commits=[BASE_SHA], text="Fixed.")],
                      [dict(thread_id=22, commits=[HEAD], text="Fixed.")]):
            self.publish("ready", "Reviewed.", final=True, thread_fixes=fixes)
            self.assertFalse(self.api.writes)
            self.assertFalse(self.api.threads[0]["isResolved"])

    @patch("steward.ready_checks", return_value=True)
    def test_new_feedback_after_reply_stops_resolution_and_notification(self, checks):
        self.api.pr_commits = [{"sha": HEAD, "commit": {"message": "fix: clarify the guide"}}]
        self.prepare(final=True)
        post = self.api.post
        def new_feedback(path, data):
            post(path, data)
            self.api.review_comments.append(dict(inline(), id=123, in_reply_to_id=21, body="The other case still fails."))
        with patch.object(self.api, "post", side_effect=new_feedback):
            self.publish("ready", "Reviewed.", final=True,
                         thread_fixes=[dict(thread_id=21, commits=[HEAD], text="Fixed.")])
        self.assertFalse(self.api.threads[0]["isResolved"])
        self.assertFalse(self.api.issue_comments)
        self.assertEqual(1, len(self.receiver.writes))

    @patch("steward.ready_checks", return_value=True)
    def test_without_resolution_permission_links_are_posted_once_and_no_final_notice_is_sent(self, checks):
        self.api.pr_commits = [{"sha": HEAD, "commit": {"message": "fix: clarify the guide"}}]
        with patch.dict(os.environ, {"THREAD_RESOLUTION_TOKEN": ""}):
            for _ in range(2):
                self.prepare(final=True)
                self.publish("ready", "Reviewed.", final=True,
                             thread_fixes=[dict(thread_id=21, commits=[HEAD], text="Fixed.")])
        self.assertEqual(["pulls/7/comments/21/replies"], [path for path, _ in self.api.writes])
        self.assertFalse(self.api.threads[0]["isResolved"])

    def test_checks_started_by_a_reply_defer_only_the_final_notification(self):
        self.api.pr_commits = [{"sha": HEAD, "commit": {"message": "fix: clarify the guide"}}]
        with patch("steward.ready_checks", side_effect=[True, True, False]):
            self.prepare(final=True)
            self.publish("ready", "Reviewed.", final=True,
                         thread_fixes=[dict(thread_id=21, commits=[HEAD], text="Fixed.")])
        self.assertTrue(self.api.threads[0]["isResolved"])
        self.assertFalse(self.api.issue_comments)
        self.assertEqual(1, len(self.receiver.writes))
        with patch("steward.ready_checks", return_value=True):
            self.prepare(final=True)
            self.publish("ready", "Reviewed.", final=True)
        self.assertEqual(1, len(self.api.issue_comments))

    def test_ready_rechecks_current_threads_and_all_checks(self):
        self.api.threads = []
        with patch("steward.ready_checks", return_value=True):
            self.prepare(final=True)
            self.publish("ready", "All checks passed.", final=True)
            self.publish("ready", "All checks passed.", final=True)
        self.assertEqual(1, sum(p == "issues/7/comments" for p, _ in self.api.writes))
        self.assertIn(f"@{AUTHOR}", self.api.issue_comments[0]["body"])
        self.api.issue_comments.append({"user": {"login": "reviewer", "type": "User"}, "body": "Thanks!"})
        with patch("steward.ready_checks", return_value=True):
            self.prepare(final=True)
            self.publish("ready", "All checks passed.", final=True)
        self.assertEqual(1, sum(p == "issues/7/comments" for p, _ in self.api.writes))
        self.api.issue_comments.clear()
        with patch("steward.ready_checks", return_value=True):
            self.prepare(final=True)
        with patch("steward.ready_checks", return_value=False):
            self.publish("ready", "All checks passed.", final=True)
        self.assertEqual([], self.api.issue_comments)

    def test_wait_for_in_progress_review_of_the_current_head(self):
        status = {"code_review": {"commit_sha": HEAD, "status": "running"}}
        self.api.issue_comments.append({"user": {"login": "chatgpt-codex-connector[bot]"},
                                        "body": "<!-- codex-review-state:v1 " + json.dumps(status) + " -->"})
        self.prepare(final=True)
        self.assertFalse((self.folder / "ticket.json").exists())
        self.assertFalse(review.review_in_progress("b" * 40, self.api.issue_comments))

    def test_refuses_out_of_scope_ambiguous_and_noop_edits(self):
        files = {"README.md": "a a"}
        for path, old, new in [("README.md", "a", "b"), ("README.md", "", "x"),
                               (".github/workflows/a.yml", "a", "b"), ("README.md", "a a", "a a")]:
            with self.assertRaises(ValueError):
                edit_files([{"path": path, "before": old, "after": new}], files)

    def test_unlabeled_large_draft_on_maintenance_branch_assesses_feedback(self):
        self.api.pr.update(changed_files=4200, additions=30000, deletions=1000, draft=True)
        self.api.pr["base"]["ref"] = "release/2.x"
        self.api.pr["head"]["ref"] = "release/修复"
        self.api.item["path"] = ".github/workflows/build.yml"
        run = dict(signal(), head_branch=self.api.pr["head"]["ref"])
        steward.prepare(self.api, run, False, self.folder)
        evidence = steward.read(self.folder / "review.json")
        self.assertEqual(".github/workflows/build.yml", evidence["feedback"]["path"])
        self.assertEqual((BASE_SHA, HEAD), (evidence["merge_base"], evidence["head"]))
        self.assertIn("model=true", (self.folder / "output").read_text())
        self.assertEqual([], self.api.writes)
        (self.folder / "output").write_text("")
        steward.prepare(self.api, run, True, self.folder)
        self.assertEqual("", (self.folder / "output").read_text())

    def test_unpublishable_fix_gets_a_single_maintainer_ping(self):
        for primary in (True, False):
            with self.subTest(primary=primary):
                self.api = GitHubFixture()
                if primary:
                    self.api.pr["head"]["repo"]["default_branch"] = signal()["head_branch"]
                self.prepare()
                with patch("steward.push_fork", side_effect=UnpublishableEdit("Which occurrence should change?")) as push:
                    self.publish("fix", subject="fix: correct default")
                    (self.folder / "output").write_text("")
                    self.prepare()
                    self.assertEqual("", (self.folder / "output").read_text())
                    self.assertEqual(not primary, push.called)
                self.assertEqual(["issues/7/comments"], [path for path, _ in self.api.writes])
                self.assertIn(f"@{AUTHOR}", self.api.issue_comments[0]["body"])
                self.assertIn("primary branch" if primary else "Which occurrence", self.api.issue_comments[0]["body"])

    def test_nonmatching_proposal_reassesses_before_pinging(self):
        self.prepare()
        with patch("steward.push_fork", side_effect=InvalidReplacement("Which occurrence should change?")):
            self.publish("fix", subject="fix: correct default")
            self.assertFalse(self.api.writes)
            self.assertEqual("1", self.receiver.writes[0][1]["inputs"]["attempt"])
            steward.prepare(self.api, signal(), False, self.folder, attempt=1)
            self.assertIn("reassessment", steward.read(self.folder / "review.json"))
            steward.publish(self.api, signal(), False, 1, self.folder)
            self.assertIn(f"@{AUTHOR} Which occurrence", self.api.issue_comments[0]["body"])

    def test_editing_an_earlier_answer_reopens_assessment(self):
        for is_inline in (False, True):
            with self.subTest(is_inline=is_inline):
                original = {"id": 40, "user": {"login": AUTHOR, "type": "User"},
                            "body": "Investigating", "created_at": "2026-10-01"}
                comments, inline = [], []
                if is_inline:
                    original["in_reply_to_id"] = 21
                    inline.append(original)
                else:
                    comments.append(original)
                tag = review.decision_tag(HEAD, review.conversation(comments, [], inline))
                comments.append({"id": 41, "user": {"login": WRITER, "type": "Bot"},
                                 "body": tag, "created_at": "2026-10-10"})
                self.assertTrue(review.awaiting_decision(review.conversation(comments, [], inline), HEAD))
                original["body"] = "Use the existing client behavior."
                self.assertFalse(review.awaiting_decision(review.conversation(comments, [], inline), HEAD))
                original["updated_at"] = "2026-10-11"
                self.assertEqual(40, review.conversation(comments, [], inline)[-1]["id"])

    def test_ci_fix_rechecks_discussion_when_a_new_thread_arrives(self):
        event = {"kind": "ci", "id": "ci-15-1", "workflow": "build", "run": 15, "attempt": 1}
        pr = self.api.pr
        current = (pr, events.destination(pr), event)
        with patch("steward.identify", return_value=current), patch("steward.ci_evidence", return_value=[]), \
             patch("steward.push_fork") as push:
            self.prepare()
            self.api.threads = [dict(self.api.threads[0], path="docs/other.md")]
            self.publish("fix", subject="docs: correct the default",
                         edits=[{"path": "docs/guide.md", "before": "three", "after": "four"}])
            push.assert_not_called()
        self.assertEqual("actions/workflows/pr-steward.yml/dispatches", self.receiver.writes[-1][0])

    def test_fresh_approval_cannot_bypass_a_standalone_question_or_decision(self):
        self.api.threads = []
        self.api.reviews.append({"user": {"login": "reviewer", "type": "User"}, "commit_id": HEAD,
                                 "state": "APPROVED", "body": ""})
        self.api.issue_comments.append({"user": {"login": "reviewer", "type": "User"},
                                        "body": "Which clients should receive this change?", "id": 88})
        with patch("steward.ready_checks", return_value=True):
            self.prepare(final=True)
            self.assertIn("Which clients", (self.folder / "review.json").read_text())
            self.publish("decision", "Which clients should receive the change?", final=True)
            (self.folder / "output").write_text("")
            self.prepare(final=True)
            self.assertEqual("", (self.folder / "output").read_text())
            answer = {"user": {"login": AUTHOR, "type": "User"}, "id": 90,
                      "created_at": "2026-11-29T04:00:00Z", "body": "Only the existing clients."}
            for channel in (self.api.issue_comments, self.api.review_comments):
                channel.append(dict(answer, in_reply_to_id=21) if channel is self.api.review_comments else answer)
                (self.folder / "review.json").unlink(missing_ok=True)
                self.prepare(final=True)
                self.assertIn("Only the existing clients", (self.folder / "review.json").read_text())
                channel.pop()

    def test_ci_retries_only_the_failed_jobs_of_the_first_attempt(self):
        pr = self.api.pr
        event = {"kind": "ci", "id": "ci-15-1", "workflow": "build", "run": 15, "attempt": 1, "url": "url"}
        ticket = events.destination(pr)
        steward.save(self.folder / "ticket.json", dict(ticket, event=event["id"], final=False))
        with patch("steward.identify", return_value=(pr, ticket, event)), \
             patch.object(self.api, "get", return_value={"run_attempt": 1}):
            self.publish("retry")
        self.assertEqual([("actions/runs/15/rerun-failed-jobs", {})], self.api.writes)
        event.update(id="ci-15-2", attempt=2)
        steward.save(self.folder / "ticket.json", dict(ticket, event=event["id"], final=False))
        with patch("steward.identify", return_value=(pr, ticket, event)), \
             patch.object(self.api, "get", return_value={"run_attempt": 2}):
            self.publish("retry")
        self.assertEqual("issues/7/comments", self.api.writes[-1][0])

    def test_review_feedback_uses_read_only_thread_fields_and_draft_status_skips_graphql(self):
        with patch.object(self.api, "graphql", wraps=self.api.graphql) as read:
            self.prepare()
            self.assertNotIn("branchProtectionRule", read.call_args.args[0])
            self.api.pr["draft"] = True
            read.reset_mock()
            self.prepare(final=True)
            read.assert_not_called()

    def test_ready_waits_if_required_contexts_are_unavailable_or_the_base_has_moved(self):
        ticket = events.destination(self.api.pr)
        state, _ = review.review_state(self.api, ticket)
        items = [{"name": n, "conclusion": "SUCCESS"} for n in review.QUEUE_CHECKS]
        rollup = json.dumps({"headRefOid": HEAD, "statusCheckRollup": items})
        with patch("review.subprocess.check_output", return_value=rollup):
            self.assertTrue(review.ready_checks(self.api, ticket, state))
            self.api.branch["commit"]["sha"] = HEAD
            self.assertFalse(review.ready_checks(self.api, ticket, state))
            self.api.branch["commit"]["sha"] = BASE_SHA
            self.api.branch.pop("protection")
            self.assertFalse(review.ready_checks(self.api, ticket, state))

    def test_check_gate_includes_additional_branch_protection_contexts(self):
        ticket, state = events.destination(self.api.pr), review.review_state(self.api, events.destination(self.api.pr))[0]
        self.api.branch["protection"]["required_status_checks"]["contexts"].append("extra")
        items = [{"name": n, "conclusion": "SUCCESS"} for n in review.QUEUE_CHECKS]
        def result(*args, **kwargs):
            return json.dumps({"headRefOid": HEAD, "statusCheckRollup": items})
        with patch("review.subprocess.check_output", side_effect=result):
            self.assertFalse(review.ready_checks(self.api, ticket, state))
            items.append({"context": "extra", "state": "SUCCESS"})
            self.assertTrue(review.ready_checks(self.api, ticket, state))
            items.append({"name": "optional", "status": "IN_PROGRESS"})
            self.assertFalse(review.ready_checks(self.api, ticket, state))


class QuotaFailures(unittest.TestCase):
    error = b"\x1b[1m\x1b[31mERROR:\x1b[0m\x1b[0m Quota exceeded. Check your plan and billing details."

    def setUp(self):
        self.controller = Mock()
        self.step = {"name": "Assess the current diff and feedback", "conclusion": "failure"}
        self.job = {"id": 12, "name": "PR #7 · contributor review / assess", "conclusion": "failure",
                    "steps": [self.step]}
        self.controller.get.return_value = {"jobs": [self.job]}
        self.controller.job_log.return_value = self.log(self.error, self.error)

    @staticmethod
    def log(*lines):
        timestamp = b"2026-12-17T15:29:34.7792226Z "
        return b"\n".join(timestamp + line for line in (
            b"##[endgroup]", b"::stop-commands::***", *lines, b"", b"::***::",
            b"Error: /usr/bin/sudo exited with code 1", b"##[error]Process completed with exit code 1."))

    def test_both_recovery_commands_stop_before_loading_the_upstream_event(self):
        for command, head in (("retry-contributor", HEAD), ("recover", "")):
            with self.subTest(command=command), tempfile.TemporaryDirectory() as tmp:
                output = Path(tmp) / "output"
                env = {"RUNNER_TEMP": tmp, "GITHUB_OUTPUT": str(output), "VERIFIED_HEAD": head,
                       "CONTROLLER_ACTIONS_TOKEN": "controller", "FAILURE_STAGE": "assess",
                       "GITHUB_RUN_ID": "123", "GITHUB_RUN_ATTEMPT": "2"}
                with patch.dict(os.environ, env), patch("sys.argv", ["steward.py", command]), \
                        patch("github_io.GitHub", return_value=self.controller) as client, \
                        self.assertRaises(SystemExit) as result:
                    runpy.run_module("steward", run_name="__main__")
                self.assertEqual(0, result.exception.code)
                client.assert_called_once_with(CONTROLLER, "controller")
                self.controller.get.assert_called_with("actions/runs/123/attempts/2/jobs?per_page=100")
                self.controller.job_log.assert_called_with(12)
                self.controller.post.assert_not_called()
                if head:
                    self.assertEqual("quota_exceeded=true\n", output.read_text())
                    self.assertEqual(head + "\n", (Path(tmp) / "quota-head.txt").read_text())
                else:
                    self.assertFalse(output.exists())

    def test_throttling_and_quoted_errors_cannot_exempt_a_failed_review(self):
        for log in (self.log(b"ERROR: Rate limit reached. 429 Too Many Requests"),
                    self.log(self.error, b"::***::", b"ERROR: Connection failed"),
                    self.log(b"echo ERROR: Quota exceeded. Check your plan and billing details."),
                    self.log(b"ERROR: network") + b"\n" + self.error,
                    self.error):
            self.controller.job_log.return_value = log
            self.assertFalse(review.assessment_out_of_quota(self.controller, 123, 2))

    def test_only_failed_codex_steps_are_inspected(self):
        with patch.dict(self.step, conclusion="success"):
            self.assertFalse(review.assessment_out_of_quota(self.controller, 123, 2))
        with patch.dict(self.job, name="PR #7 · contributor review / prepare"):
            self.assertFalse(review.assessment_out_of_quota(self.controller, 123, 2))
        self.controller.job_log.assert_not_called()
        with patch.dict(os.environ, FAILURE_STAGE="publish"), patch.object(steward, "GitHub") as client:
            self.assertFalse(steward.skip_quota_retry())
            client.assert_not_called()

    @patch("review.time.sleep")
    def test_delayed_and_unavailable_job_logs(self, sleep):
        missing = subprocess.CalledProcessError(1, "gh")
        self.controller.job_log.side_effect = [missing, self.log(self.error)]
        self.assertTrue(review.assessment_out_of_quota(self.controller, 123, 2))
        sleep.assert_called_once()
        self.controller.job_log.side_effect = missing
        self.assertFalse(review.assessment_out_of_quota(self.controller, 123, 2))

    @patch("github_io.subprocess.run")
    def test_job_log_uses_controller_token_and_never_prints_ansi_output(self, run):
        log = self.log(self.error)
        run.side_effect = [subprocess.CalledProcessError(1, "gh", stderr=b"unknown flag: --allow-escape-sequences"),
                           subprocess.CompletedProcess("gh", 0, stdout=log)]
        self.assertEqual(log, review.GitHub(CONTROLLER, "controller").job_log(12))
        for call in run.call_args_list:
            self.assertEqual(f"repos/{CONTROLLER}/actions/jobs/12/logs", call.args[0][-1])
            self.assertEqual("controller", call.kwargs["env"]["GH_TOKEN"])
            self.assertTrue(call.kwargs["capture_output"])


class ContributorRounds(unittest.TestCase):
    def setUp(self):
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        self.stack.enter_context(patch.dict(os.environ, {
            "CONTROLLER_DEFAULT_BRANCH": "main", "GITHUB_REPOSITORY_ID": "42",
            "RECEIPT_READ_TOKEN": "read", "PR_STEWARD_CONTRIBUTOR_MAX_ROUNDS": "",
        }))
        self.name = contributor.round_receipt_key(7)
        self.client = self.stack.enter_context(patch.object(contributor, "GitHub"))
        self.artifacts = []
        self.quota_artifacts = []
        self.origin = {"path": ".github/workflows/pr-steward.yml", "event": "workflow_dispatch",
                       "conclusion": "failure", "run_attempt": 1}
        self.client.return_value.get.side_effect = self.lookup

    def artifact(self, run_id, **changes):
        run = {"head_branch": "main", "head_repository_id": 42, "id": run_id, "head_sha": BASE_SHA}
        return {"expired": False, "name": self.name, "workflow_run": {**run, **changes}}

    def lookup(self, path):
        if "/attempts/" in path:
            return {"jobs": []}
        if path.startswith("actions/runs/"):
            return self.origin
        if path.startswith(f"actions/artifacts?name={self.name}-quota&per_page=100&page="):
            artifacts = self.quota_artifacts
        else:
            self.assertTrue(path.startswith(f"actions/artifacts?name={self.name}&per_page=100&page="))
            artifacts = self.artifacts
        start = (int(path.split("=")[-1]) - 1) * 100
        return {"artifacts": artifacts[start:start + 100]}

    def outputs(self, mode):
        with patch.object(contributor, "prepare", return_value=mode), patch.object(steward, "output") as emit:
            steward.prepare_contributor(None, 7, HEAD, None, on_defer=None)
            return dict(call.args for call in emit.call_args_list)

    def test_default_allows_fifth_and_stops_sixth_even_after_failures_and_deploys(self):
        self.artifacts = [self.artifact(i) for i in range(1, 5)]
        with patch.dict(os.environ, {"GITHUB_SHA": HEAD}):
            self.assertEqual({"round_receipt": self.name, "model": "true", "active": "true"},
                             self.outputs("assess"))
            self.client.assert_called_with(CONTROLLER, "read")
            self.artifacts.append(self.artifact(5))
            self.assertEqual({}, self.outputs("assess"))
        self.assertNotEqual(self.name, contributor.round_receipt_key(8))
        with patch.object(contributor, "BASE", "apolloconfig/apollo-java"):
            self.assertNotEqual(self.name, contributor.round_receipt_key(7))

    def test_zero_and_malformed_limits_stop_new_calls_but_allow_cached_publication(self):
        for limit in ("0", "-1", "invalid", "2.5"):
            with self.subTest(limit=limit), patch.dict(os.environ, {"PR_STEWARD_CONTRIBUTOR_MAX_ROUNDS": limit}):
                self.assertEqual({}, self.outputs("assess"))
                self.assertEqual({"active": "true"}, self.outputs("publish"))
                self.assertEqual({}, self.outputs(False))
        self.client.assert_not_called()

    def test_only_distinct_controller_dispatches_count_across_pages(self):
        self.artifacts = [dict(self.artifact(i), expired=True) for i in range(100)]
        self.artifacts += [self.artifact(101, head_branch="topic"), self.artifact(102, head_repository_id=99),
                           self.artifact(103), self.artifact(103), self.artifact(104)]
        with patch.dict(os.environ, {"PR_STEWARD_CONTRIBUTOR_MAX_ROUNDS": "3"}):
            self.assertEqual(self.name, contributor.next_round(7))
            self.artifacts.append(self.artifact(105))
            self.assertIsNone(contributor.next_round(7))
            for override in ({"event": "pull_request"}, {"path": ".github/workflows/other.yml"}):
                with patch.dict(self.origin, override):
                    self.assertEqual(self.name, contributor.next_round(7))

    def test_receipt_api_failure_cannot_enable_an_assessment(self):
        self.client.return_value.get.side_effect = RuntimeError("lookup failed")
        with patch.object(contributor, "prepare", return_value="assess"), patch.object(steward, "output") as emit:
            with self.assertRaisesRegex(RuntimeError, "lookup failed"):
                steward.prepare_contributor(None, 7, HEAD, None, on_defer=None)
        emit.assert_not_called()

    def test_quota_receipt_exempts_only_the_same_failed_dispatch(self):
        self.artifacts = [self.artifact(1)]
        receipt = dict(self.artifact(1), name=self.name + "-quota")
        self.quota_artifacts = [receipt]
        with patch.dict(os.environ, PR_STEWARD_CONTRIBUTOR_MAX_ROUNDS="1"):
            with patch.object(contributor, "assessment_out_of_quota") as inspect:
                self.assertEqual(self.name, contributor.next_round(7))
                inspect.assert_not_called()
            with patch.dict(self.origin, conclusion="success"):
                self.assertIsNone(contributor.next_round(7))
            for other in (dict(receipt, expired=True), dict(self.artifact(2), name=self.name + "-quota"),
                          dict(self.artifact(1, head_repository_id=99), name=self.name + "-quota")):
                self.quota_artifacts = [other]
                self.assertIsNone(contributor.next_round(7))

    def test_older_quota_failures_are_exempt_but_a_paid_manual_attempt_still_counts(self):
        self.artifacts = [self.artifact(1)]
        with patch.dict(os.environ, PR_STEWARD_CONTRIBUTOR_MAX_ROUNDS="1"), \
                patch.object(contributor, "assessment_out_of_quota", return_value=True) as inspect:
            self.assertEqual(self.name, contributor.next_round(7))
            inspect.assert_called_once_with(self.client.return_value, 1, 1)
            self.origin["run_attempt"] = 2
            self.quota_artifacts = [dict(self.artifact(1), name=self.name + "-quota")]
            inspect.side_effect = [True, False]
            self.assertIsNone(contributor.next_round(7))
            inspect.assert_called_with(self.client.return_value, 1, 2)


def new_finding(path, line, side, text, *, severity="P2", status="blocking", impact_basis=None):
    return {"path": path, "line": line, "side": side, "text": text, "severity": severity,
            "status": status, "impact_basis": impact_basis}


class ContributorReview(unittest.TestCase):
    def setUp(self):
        self.api = GitHubFixture()
        self.api.pr["user"]["login"] = "guest"
        self.api.pr["head"]["repo"]["full_name"] = "guest/apollo"
        self.api.threads.clear()
        self.run = {"webhook": {"event": "pull_request", "number": 7, "sha": HEAD, "delivery": "test"}}
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        self.folder = Path(self.stack.enter_context(tempfile.TemporaryDirectory()))
        self.stack.enter_context(patch.dict(os.environ, {"PR_STEWARD_BOT_LOGIN": WRITER,
                                                        "GITHUB_OUTPUT": str(self.folder / "output")}))
        self.stack.enter_context(patch.object(contributor, "linked_issues", return_value=[]))
        self.checks = self.stack.enter_context(patch.object(contributor, "ready_checks", return_value=True))

    def prepare(self):
        self.assertTrue(contributor.prepare(self.api, 7, HEAD, self.folder))

    def publish(self, verdict, text="", findings=(), previous=()):
        steward.save(self.folder / "plan.json", {"verdict": verdict, "text": text,
                                                "findings": findings, "previous": previous})
        return contributor.publish(self.api, 7, HEAD, self.folder)

    def test_both_fork_and_same_repo_heads_select_only_review(self):
        for repo in ("guest/apollo", BASE, FORK):
            self.api.pr["head"]["repo"]["full_name"] = repo
            self.assertIsNone(steward.current_event(self.api, self.run))
            steward.route(self.api, self.run, False)
            self.assertIn("review_head=" + HEAD, (self.folder / "output").read_text())
            self.assertIsNone(events.destination(self.api.pr))
        for change in ({"draft": True}, {"state": "closed"}, {"user": {"login": AUTHOR}}):
            with patch.dict(self.api.pr, change):
                self.assertIsNone(contributor.live_pr(self.api, 7, HEAD))

    def test_foreign_ci_without_association_can_wake_only_its_verified_head(self):
        run = dict(signal(), workflow_id=42, name="build", path=".github/workflows/build.yml",
                   event="pull_request", head_repository={"full_name": "guest/apollo"},
                   head_sha=HEAD, run_attempt=2, conclusion="success", html_url="url")
        self.assertEqual(7, events.identify(self.api, run, contributors=True)[1]["number"])
        self.assertIsNone(events.identify(self.api, run))
        self.assertIsNone(events.identify(self.api, dict(run, head_sha=BASE_SHA), contributors=True))

    def test_manual_reassessment_requires_a_verified_review_and_publishes_once(self):
        env = {"CONTROLLER_DEFAULT_BRANCH": "main", "GITHUB_REF": "refs/heads/main",
               "RECHECK_PR": "7", "RECHECK_HEAD": HEAD, "RECHECK_DELAY_SECONDS": "0",
               "RECHECK_REASSESS": "true"}
        with patch.dict(os.environ, env), patch.object(steward, "dispatch") as dispatch:
            steward.run_recheck()
        pointer = dispatch.call_args.args[0]["webhook"]
        run = {"webhook": project.parse_webhook(json.dumps(pointer))}
        ticket = events.identify(self.api, run, contributors=True)[1]
        self.assertTrue(ticket["reassess"])
        regular = events.destination(self.api.pr, contributors=True)
        self.assertNotEqual(contributor.eval_receipt_key(regular), contributor.eval_receipt_key(ticket))
        previous = {"id": 42, "state": "COMMENTED", "body": "Fix the alias.\n" + contributor.receipt(regular),
                    "user": {"type": "User", "login": "guest"}}
        self.api.reviews.append(previous)
        self.assertFalse(contributor.needs_review(self.api, ticket, True))
        self.assertFalse(contributor.prepare(self.api, 7, HEAD, self.folder, reassess=True))

        previous["user"] = {"type": "Bot", "login": WRITER}
        self.assertFalse(contributor.needs_review(self.api, regular, True))
        steward.route(self.api, run, False)
        self.assertIn("review_head=" + HEAD, (self.folder / "output").read_text())
        with patch.object(contributor, "next_round", return_value=None) as limit, patch.object(steward, "output") as emit:
            steward.prepare_contributor(self.api, 7, HEAD, self.folder, reassess=True, on_defer=None)
            limit.assert_called_once_with(7)
            emit.assert_not_called()

        self.assertEqual("assess", contributor.prepare(self.api, 7, HEAD, self.folder, reassess=True))
        plan = {"verdict": "already_reported", "text": "", "findings": [],
                "previous": [{"source": "pullrequestreview-42", "severity": "P2", "status": "blocking",
                              "text": "The alias is still missing in docs/guide.md:3."}]}
        steward.save(self.folder / "plan.json", plan)
        with self.assertRaises(ValueError):
            contributor.publish(self.api, 7, HEAD, self.folder)
        self.assertTrue(contributor.publish(self.api, 7, HEAD, self.folder, reassess=True))
        (_, payload), = self.api.writes
        self.assertEqual(("COMMENT", HEAD), (payload["event"], payload["commit_id"]))
        self.assertNotIn("comments", payload)
        self.assertIn(contributor.receipt(regular), payload["body"])
        self.assertIn(contributor.reassessment_receipt(ticket), payload["body"])
        self.api.reviews.append(dict(previous, id=43, body=payload["body"]))
        with patch.dict(os.environ, GITHUB_SHA=BASE_SHA):
            self.assertFalse(contributor.needs_review(self.api, regular, True))
            self.assertFalse(contributor.needs_review(self.api, ticket, True))
            self.assertFalse(contributor.prepare(self.api, 7, HEAD, self.folder, reassess=True))
            self.assertTrue(contributor.publish(self.api, 7, HEAD, self.folder, reassess=True))
        self.assertEqual(1, len(self.api.writes))

    def test_reassessment_is_limited_to_explicit_rechecks_on_a_live_contributor_head(self):
        pointer = dict(self.run["webhook"], delivery="be9a96e9-aab2-4ea8-b107-8eada8e52db9",
                       recheck=True, reassess=True)
        for change in ({"recheck": False}, {"reassess": "true"}, {"event": "pull_request_review_thread"}):
            with self.subTest(change=change), self.assertRaises(ValueError):
                project.parse_webhook(json.dumps(dict(pointer, **change)))
        run = {"webhook": pointer}
        self.assertIsNone(events.identify(GitHubFixture(), run, contributors=True))
        with patch.dict(self.api.pr["head"], sha=BASE_SHA):
            self.assertIsNone(events.identify(self.api, run, contributors=True))
        ticket = events.identify(self.api, run, contributors=True)[1]
        with patch.dict(os.environ, CONTROLLER_ACTIONS_TOKEN="test", CONTROLLER_DEFAULT_BRANCH="main"), \
             patch.object(steward, "GitHub") as client:
            steward.schedule_recheck(ticket, folder=self.folder)
            self.assertEqual("true", client.return_value.post.call_args.args[1]["inputs"]["reassess"])

    def test_posts_one_comment_review_pinned_to_head_even_on_failing_ci(self):
        self.checks.return_value = False
        self.prepare()
        self.api.files = [
            {"filename": "docs/guide.md", "patch": "@@ -2,2 +2,2 @@\n context\n-old\n+new"},
            {"filename": "docs/new.md", "patch": "@@ -0,0 +1 @@\n+added"},
        ]
        findings = [
            new_finding("docs/guide.md", 3, "RIGHT", "Fix the new default."),
            new_finding("docs/guide.md", 3, "LEFT", "Retain the old alias."),
            new_finding("docs/new.md", 1, "RIGHT", "Document the new option."),
        ]
        self.assertTrue(self.publish("findings", "The migration guide needs updates.", findings))
        endpoint, payload = self.api.writes.pop()
        self.assertEqual(("pulls/7/reviews", "COMMENT", HEAD), (endpoint, payload["event"], payload["commit_id"]))
        self.assertIn("The migration guide needs updates.", payload["body"])
        self.assertIn("Review summary — Changes recommended", payload["body"])
        self.assertIn("3 blocking · 3 new", payload["body"])
        self.assertEqual([{"path": f["path"], "line": f["line"], "side": f["side"],
                           "body": "**P2 · Blocking** " + f["text"]}
                          for f in findings], payload["comments"])
        for finding in findings:
            self.assertNotIn(finding["text"], payload["body"])
        self.api.reviews.append({"id": 25, "state": "COMMENTED", "body": payload["body"],
                                 "user": {"type": "User", "login": "spoof"}})
        self.assertTrue(contributor.needs_review(self.api, events.destination(self.api.pr, contributors=True), True))
        self.api.reviews.append(dict(self.api.reviews[0], user={"type": "Bot", "login": WRITER}))
        self.assertFalse(contributor.prepare(self.api, 7, HEAD, self.folder))
        self.assertTrue(self.publish("findings", "duplicate"))
        self.assertEqual([], self.api.writes)

    def test_only_visible_lines_become_threads_and_other_findings_stay_in_summary(self):
        self.prepare()
        path = "tests/Export.java"
        self.api.files = [
            {"filename": path, "previous_filename": "old.java",
             "patch": "@@ -33 +33,2 @@\n import A;\n+import B;\n@@ -78,2 +79,3 @@ test\n"
                      " assertDefault();\n+assertUtf8();\n }"},
            {"filename": "large.txt"},
        ]
        findings = [
            new_finding(path, 79, "RIGHT", "Use UTF-8 here and on line 113."),
            new_finding(path, 113, "RIGHT", "Outside the diff."),
            new_finding(path, 78, "LEFT", "Context on the wrong side."),
            new_finding("old.java", 79, "RIGHT", "Unverified path."),
            new_finding("large.txt", 1, "RIGHT", "No patch available."),
        ]
        self.publish("findings", "Check the encoding across modules.", findings)
        self.assertEqual(1, len(self.api.writes))
        payload = self.api.writes[0][1]
        self.assertEqual([{"path": path, "line": 79, "side": "RIGHT",
                           "body": "**P2 · Blocking** " + findings[0]["text"]}],
                         payload["comments"])
        self.assertIn("Check the encoding across modules.", payload["body"])
        self.assertIn("`tests/Export.java:113` Outside the diff.", payload["body"])
        for finding in findings[1:]:
            self.assertEqual(1, payload["body"].count(finding["text"]))

    def test_diff_lines_counts_each_side_across_hunks_and_skips_missing_newline_markers(self):
        patch_text = ("@@ -7,4 +7,3 @@\n context\n-deleted\n-old\n\\ No newline at end of file\n"
                      "+new\n tail\n@@ -40 +39,0 @@\n-last\n\\ No newline at end of file")
        self.assertEqual([("RIGHT", 7), ("LEFT", 8), ("LEFT", 9), ("RIGHT", 8), ("RIGHT", 9),
                          ("LEFT", 40)], list(advisory.diff_lines(patch_text)))

    def test_invalid_locations_cannot_inject_markdown_into_summary(self):
        self.prepare()
        finding = new_finding("evil`\n@team\n/merge", 3, "RIGHT", "Check @name.")
        self.publish("findings", "General concern.", [finding])
        payload = self.api.writes[0][1]
        self.assertNotIn("comments", payload)
        self.assertIn("Check @\u200bname.", payload["body"])
        self.assertNotIn("evil", payload["body"])

    def test_inline_only_review_has_safe_text_and_a_receipt(self):
        self.prepare()
        self.api.files = [{"filename": "file", "patch": "@@ -0,0 +1 @@\n+added"}]
        finding = new_finding("file", 1, "RIGHT", "Check @name.")
        self.publish("findings", findings=[finding])
        payload = self.api.writes[0][1]
        self.assertIn(contributor.receipt(steward.read(self.folder / "ticket.json")), payload["body"])
        self.assertEqual("**P2 · Blocking** Check @\u200bname.", payload["comments"][0]["body"])

    def test_fallback_reserves_paragraph_breaks_before_optional_location_labels(self):
        finding = new_finding("a", 1, "RIGHT", "Check this.")
        label = "`a:1` "
        summary = "x" * (review.MAX_RESPONSE_LENGTH - len(finding["text"]) - len(label))
        plan = {"verdict": "findings", "text": summary, "findings": [finding]}
        body, comments = advisory.review_content(7, plan, [], {})
        self.assertIn(summary, body)
        self.assertIn("Check this.", body)
        self.assertNotIn(label, body)
        self.assertEqual([], comments)
        plan["text"] = "x" * (review.MAX_RESPONSE_LENGTH - len(finding["text"]) - 1)
        with self.assertRaises(ValueError):
            advisory.review_content(7, plan, [], {})

    def test_rejects_unsafe_or_inconsistent_findings_before_any_publication(self):
        self.prepare()
        self.api.files = [{"filename": "file", "patch": "@@ -0,0 +1 @@\n+added"}]
        finding = new_finding("file", 1, "RIGHT", "Check this.")
        for text in ("", "/merge", "<!-- forged -->", "a" * 1000):
            with self.subTest(text=text[:10]), self.assertRaises(ValueError):
                self.publish("findings", "Summary.", [dict(finding, text=text), dict(finding, text=text)])
        for verdict in ("clean", "already_reported"):
            with self.assertRaises(ValueError):
                self.publish(verdict, "", [finding])
        for invalid in (dict(finding, severity="P0"), dict(finding, status="approve"),
                        dict(finding, severity="P3"), dict(finding, severity="P1", status="non_blocking")):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                self.publish("findings", findings=[invalid])
        self.assertEqual([], self.api.writes)

    def test_files_timeout_preserves_all_findings_and_still_checks_for_new_reviews(self):
        self.prepare()
        original_list = self.api.list
        findings = [
            new_finding("docs/guide.md", 12, "RIGHT", "Check the default."),
            new_finding("docs/new.md", 90, "LEFT", "Keep the old alias."),
        ]

        def list_files(path):
            if path == "pulls/7/files?per_page=100":
                raise subprocess.TimeoutExpired(["gh", "api"], 90)
            return original_list(path)

        with patch.object(self.api, "list", side_effect=list_files):
            self.assertTrue(self.publish("findings", "Summary.", findings))
            self.api.reviews.append({"id": 27, "state": "COMMENTED", "body": "Check the default.",
                                     "user": {"type": "User", "login": AUTHOR}})
            self.assertFalse(self.publish("findings", "Summary.", findings))
        (endpoint, payload), = self.api.writes
        self.assertEqual(("pulls/7/reviews", "COMMENT", HEAD), (endpoint, payload["event"], payload["commit_id"]))
        self.assertNotIn("comments", payload)
        self.assertIn("Summary.", payload["body"])
        self.assertIn(contributor.receipt(steward.read(self.folder / "ticket.json")), payload["body"])
        for finding in findings:
            self.assertEqual(1, payload["body"].count(finding["text"]))

    def test_timeout_reading_review_receipts_still_stops_publication(self):
        self.prepare()
        original_list = self.api.list

        def list_reviews(path):
            if path == "pulls/7/reviews?per_page=100":
                raise subprocess.TimeoutExpired(["gh", "api"], 90)
            return original_list(path)

        with patch.object(self.api, "list", side_effect=list_reviews), self.assertRaises(subprocess.TimeoutExpired):
            self.publish("findings", "Summary.", [
                new_finding("docs/guide.md", 12, "RIGHT", "Check the default.")])
        self.assertEqual([], self.api.writes)

    def test_rechecks_discussion_after_reading_review_locations(self):
        self.prepare()
        original_list = self.api.list
        finding = new_finding("file", 1, "RIGHT", "Check this.")

        def list_files(path):
            if path == "pulls/7/files?per_page=100":
                self.api.reviews.append({"id": 27, "state": "COMMENTED", "body": "Check this.",
                                         "user": {"type": "User", "login": AUTHOR}})
                return [{"filename": "file", "patch": "@@ -0,0 +1 @@\n+added"}]
            return original_list(path)

        with patch.object(self.api, "list", side_effect=list_files):
            self.assertFalse(self.publish("findings", "Summary.", [finding]))
        self.assertEqual([], self.api.writes)

    def test_rechecks_head_immediately_before_posting_threads(self):
        self.prepare()
        self.api.files = [{"filename": "file", "patch": "@@ -0,0 +1 @@\n+added"}]
        finding = new_finding("file", 1, "RIGHT", "Check this.")
        current = contributor.live_pr(self.api, 7, HEAD)
        with patch.object(contributor, "live_pr", side_effect=[current, None]):
            self.assertFalse(self.publish("findings", "Summary.", [finding]))
        self.assertEqual([], self.api.writes)

    def test_existing_standalone_finding_is_review_evidence_and_stays_silent(self):
        self.api.reviews.append({"id": 27, "state": "CHANGES_REQUESTED", "body": "Rerunning A cancels B.",
                                 "user": {"type": "User", "login": AUTHOR}})
        self.prepare()
        discussion = steward.read(self.folder / "review.json")["conversation_and_reviews"]
        self.assertTrue(any(item["state"] == "CHANGES_REQUESTED" and item["body"] == "Rerunning A cancels B."
                            for item in discussion))
        self.assertTrue(self.publish("already_reported"))
        self.assertEqual([], self.api.writes)
        self.checks.assert_not_called()

    def test_inline_comments_without_authors_do_not_count_as_steward_feedback(self):
        self.api.review_comments.extend([dict(inline(), user=None), dict(inline(), user=None, in_reply_to_id=21)])
        self.prepare()
        self.assertEqual([], steward.read(self.folder / "review.json")["conversation_and_reviews"])
        self.assertTrue(self.publish("already_reported"))
        self.assertEqual([], self.api.writes)

    def test_prior_inline_finding_remains_review_evidence_once_after_resolution(self):
        self.api.item.update(user={"type": "Bot", "login": WRITER}, original_line=3, line=12, side="RIGHT",
                             diff_hunk="x" * 5000 + "\n+alias", body="Retain the old alias.")
        self.api.threads = GitHubFixture().threads
        root = self.api.threads[0]["first"]["nodes"][0]
        root.update(author={"login": WRITER}, body=self.api.item["body"])
        self.prepare()
        evidence = steward.read(self.folder / "review.json")
        self.assertEqual("Retain the old alias.", evidence["unresolved_threads"][0]["body"])
        self.assertEqual([], evidence["conversation_and_reviews"])
        thread, = evidence["unresolved_threads"]
        self.assertEqual((12, 3, "RIGHT"), (thread["line"], thread["original_line"], thread["side"]))
        self.assertTrue(thread["diff_hunk"].endswith("+alias"))
        self.assertLessEqual(len(thread["diff_hunk"]), 1500)
        previous = steward.read(self.folder / "ticket.json")["discussion"]
        self.api.item["line"] = 90
        self.assertFalse(self.publish("findings", "Stale plan."))
        self.prepare()
        self.assertNotEqual(previous, steward.read(self.folder / "ticket.json")["discussion"])

        self.api.threads[0]["isResolved"] = True
        self.prepare()
        evidence = steward.read(self.folder / "review.json")
        self.assertEqual([], evidence["unresolved_threads"])
        prior, = evidence["conversation_and_reviews"]
        self.assertEqual(("docs/guide.md", 3, "Retain the old alias."),
                         (prior["path"], prior["original_line"], prior["body"]))
        previous = [{"source": "discussion_r21", "severity": "P2", "status": "blocking",
                     "text": "The alias is still missing in docs/guide.md:90."}]
        self.assertTrue(self.publish("already_reported", previous=previous))
        self.assertIn("1 carried over", self.api.writes[0][1]["body"])
        self.assertNotIn("comments", self.api.writes[0][1])

    def test_outdated_blocker_and_legacy_summary_survive_a_new_minor_finding(self):
        bot = {"type": "Bot", "login": WRITER}
        self.api.item.update(user=bot, line=None, original_line=106, body="Anonymous diagnostic access.")
        self.api.threads = GitHubFixture().threads
        self.api.threads[0]["isOutdated"] = True
        self.api.threads[0]["first"]["nodes"][0].update(author={"login": WRITER}, body=self.api.item["body"])
        self.api.review_comments.append(dict(inline(), user=bot, id=22, body="Add the HTTP test."))
        self.api.reviews = [
            {"id": 31, "state": "COMMENTED", "user": bot, "body": "OpenAPI is unchanged."},
            {"id": 32, "state": "COMMENTED", "user": bot, "body": "Existing groups silently change order."},
            {"id": 33, "state": "COMMENTED", "user": {"type": "User", "login": "guest"},
             "body": advisory.FINDING + "Spoofed finding" + advisory.SUMMARY_END},
        ]
        self.checks.return_value = False
        self.prepare()
        evidence = steward.read(self.folder / "review.json")
        self.assertTrue(evidence["unresolved_threads"][0]["outdated"])
        self.assertEqual({"discussion_r21", "discussion_r22", "pullrequestreview-31", "pullrequestreview-32"},
                         set(evidence["previous_sources"]))
        previous = [
            {"source": "discussion_r22", "severity": None, "status": "addressed", "text": "HttpTest.java:81"},
            {"source": "pullrequestreview-31", "severity": None, "status": "context", "text": ""},
            {"source": "pullrequestreview-32", "severity": "P2", "status": "blocking",
             "text": "application.yml:68 still overrides the group order."},
            {"source": "discussion_r21", "severity": "P1", "status": "blocking", "impact_basis": "direct_failure",
             "text": "Auth.java:110 still exposes diagnostics."},
        ]
        self.api.files = [{"filename": "docs", "patch": "@@ -0,0 +1 @@\n+added"}]
        new = new_finding("docs", 1, "RIGHT", "Note the extra field.", severity="P3", status="non_blocking")
        self.assertTrue(self.publish("findings", findings=[new], previous=previous))
        (_, payload), = self.api.writes
        body = payload["body"]
        self.assertIn("Changes recommended", body)
        self.assertIn("2 blocking · 1 new · 2 carried over · 1 addressed", body)
        self.assertLess(body.index("P1 · Blocking"), body.index("P2 · Blocking"))
        self.assertIn(f"https://github.com/{BASE}/pull/7#discussion_r21", body)
        self.assertIn("#pullrequestreview-32", body)
        self.assertNotIn("#pullrequestreview-31", body)
        self.assertIn("HttpTest.java:81", body)
        self.assertEqual("COMMENT", payload["event"])
        self.assertEqual(["**P3 · Non-blocking** Note the extra field."], [c["body"] for c in payload["comments"]])

    def test_hypothetical_consumers_cannot_make_an_additive_change_blocking(self):
        self.prepare()
        self.api.files = [{"filename": "application.yml", "patch": "@@ -64 +64,2 @@\n health:\n+  groups:"}]
        finding = new_finding("application.yml", 65, "RIGHT",
                              "A strict client might reject the extra groups field. Document the response.",
                              severity="P1", impact_basis="unverified_compatibility")
        self.publish("findings", findings=[finding])
        (_, payload), = self.api.writes
        self.assertIn("No blocking findings", payload["body"])
        self.assertIn("0 blocking · 1 new", payload["body"])
        self.assertNotIn("Ready for", payload["body"])
        self.assertEqual("**P3 · Non-blocking** " + finding["text"], payload["comments"][0]["body"])
        self.checks.assert_not_called()

    def test_recalibrates_prior_p1_before_sorting_and_counting(self):
        bot = {"type": "Bot", "login": WRITER}
        self.api.item.update(user=bot, body="**P1 · Blocking** Exact-match probes could break.")
        self.api.review_comments.append(dict(inline(), id=22, user=bot, body="Name collision at startup."))
        self.prepare()
        previous = [
            {"source": "discussion_r21", "severity": "P1", "status": "blocking",
             "impact_basis": "unverified_compatibility", "text": "application.yml:65 adds groups to the response."},
            {"source": "discussion_r22", "severity": "P1", "status": "blocking",
             "impact_basis": "direct_failure", "text": "application.yml:65 prevents startup with a strict contributor."},
        ]
        self.publish("already_reported", previous=previous)
        (_, payload), = self.api.writes
        body = payload["body"]
        self.assertIn("Changes recommended", body)
        self.assertIn("1 blocking · 0 new · 2 carried over", body)
        self.assertLess(body.index("P1 · Blocking"), body.index("P3 · Non-blocking"))
        self.assertLess(body.index("#discussion_r22"), body.index("#discussion_r21"))
        self.assertNotIn("comments", payload)

    def test_unsupported_p1_requires_judgment_without_counting_a_blocker(self):
        self.prepare()
        for basis, text, status in (
                (None, "The producer at application.yml:65 changes.", "blocking"),
                ("consumer", "A client might reject the response.", "blocking"),
                ("consumer", "application.yml:65 adds groups.", "blocking"),
                ("contract", "Clients assume the old shape.", "blocking"),
                ("unverified_compatibility", "Must the response have exactly one field?", "needs_judgment")):
            with self.subTest(basis=basis, text=text):
                finding = new_finding("src/application.yml", 65, "RIGHT", text,
                                      severity="P1", status=status, impact_basis=basis)
                self.publish("findings", findings=[finding])
                body = self.api.writes.pop()[1]["body"]
                self.assertIn("P2 · Needs judgment", body)
                self.assertIn("0 blocking", body)
                self.assertIn("Needs maintainer judgment", body)
                self.assertNotIn("P1", body)

    def test_prior_consumer_claim_needs_a_reference_beyond_the_original_change(self):
        self.api.item.update(user={"type": "Bot", "login": WRITER}, path="src/application.yml", line=65)
        self.prepare()
        prior = {"source": "discussion_r21", "severity": "P1", "status": "blocking", "impact_basis": "consumer",
                 "text": "application.yml:65 adds groups to the health response."}
        self.publish("already_reported", previous=[prior])
        body = self.api.writes.pop()[1]["body"]
        self.assertIn("P2 · Needs judgment", body)
        self.assertIn("0 blocking", body)

        prior["text"] += " Probe.java:44 rejects unknown fields and marks all instances down."
        self.publish("already_reported", previous=[prior])
        body = self.api.writes.pop()[1]["body"]
        self.assertIn("P1 · Blocking", body)
        self.assertIn("1 blocking", body)

    def test_concrete_caller_contract_and_direct_failure_can_still_block_as_p1(self):
        self.prepare()
        findings = [
            new_finding("src/application.yml", 65, "RIGHT", "Probe.java:44 rejects any additional property.",
                        severity="P1", impact_basis="consumer"),
            new_finding("", 0, "RIGHT", "schema.json#L27 forbids additional properties on the public response.",
                        severity="P1", impact_basis="contract"),
            new_finding("Auth.java", 106, "RIGHT", "The new rule exposes private diagnostics without login.",
                        severity="P1", impact_basis="direct_failure"),
        ]
        self.publish("findings", findings=findings)
        body = self.api.writes[0][1]["body"]
        self.assertIn("3 blocking · 3 new", body)
        self.assertEqual(3, body.count("P1 · Blocking"))

    def test_summary_findings_survive_repeated_rounds_without_counting_recaps(self):
        self.prepare()
        findings = [new_finding("", 0, "RIGHT", "Keep both modules compatible."),
                    new_finding("file", 2, "LEFT", "Restore the alias.", status="needs_judgment")]
        self.publish("findings", "Static review.", findings)
        first = self.api.writes.pop()[1]
        self.assertNotIn("comments", first)
        self.assertIn("Changes recommended", first["body"])
        self.assertIn("**P2 · Needs judgment**", first["body"])
        bot = {"type": "Bot", "login": WRITER}
        # A long recap can put the actual findings beyond the conversation preview.
        self.api.reviews.append({"id": 40, "user": bot, "state": "COMMENTED", "body": "x" * 5000 + first["body"]})
        second = "b" * 40
        self.api.pr["head"]["sha"] = second
        self.assertTrue(contributor.prepare(self.api, 7, second, self.folder))
        sources = steward.read(self.folder / "review.json")["previous_sources"]
        self.assertEqual({"pullrequestreview-40.1", "pullrequestreview-40.2"}, set(sources))
        self.assertIn("Keep both modules", sources["pullrequestreview-40.1"]["text"])
        self.assertIn("`file:2` (LEFT)", sources["pullrequestreview-40.2"]["text"])
        previous = [
            {"source": "pullrequestreview-40.1", "severity": None, "status": "obsolete",
             "text": "The module split was reverted."},
            {"source": "pullrequestreview-40.2", "severity": "P2", "status": "needs_judgment",
             "text": "Confirm alias support for the next release."},
        ]
        steward.save(self.folder / "plan.json", {"verdict": "already_reported", "text": "",
                                                "findings": [], "previous": previous})
        self.assertTrue(contributor.publish(self.api, 7, second, self.folder))
        (_, payload), = self.api.writes
        self.assertNotIn("comments", payload)
        self.assertIn("Needs maintainer judgment", payload["body"])
        self.assertIn("0 blocking · 0 new · 1 carried over · 0 addressed · 1 obsolete", payload["body"])
        self.assertNotIn("Ready for", payload["body"])
        self.api.reviews.append({"id": 41, "user": bot, "state": "COMMENTED", "body": payload["body"]})
        self.assertFalse(contributor.prepare(self.api, 7, second, self.folder))
        self.api.pr["head"]["sha"] = BASE_SHA
        self.assertTrue(contributor.prepare(self.api, 7, BASE_SHA, self.folder))
        self.assertEqual(sources, steward.read(self.folder / "review.json")["previous_sources"])

    def test_rejects_incomplete_forged_and_contradictory_reassessments(self):
        self.api.item.update(user={"type": "Bot", "login": WRITER})
        self.prepare()
        prior = {"source": "discussion_r21", "severity": "P1", "status": "blocking", "text": "Still exposed."}
        for previous in ([], [prior, prior], [dict(prior, source="discussion_r99")],
                         [dict(prior, status="context", severity=None, text="")],
                         [dict(prior, status="addressed", severity=None, text="")],
                         [dict(prior, status="addressed", severity=None, text="Thread was resolved.")],
                         [dict(prior, text="<!-- forged -->")], [dict(prior, status="non_blocking")],
                         [dict(prior, severity="P3")], [dict(prior, status="approve")]):
            with self.subTest(previous=previous), self.assertRaises(ValueError):
                self.publish("already_reported", previous=previous)
        with self.assertRaises(ValueError):
            self.publish("clean", previous=[prior])
        with self.assertRaises(ValueError):
            self.publish("findings", "Missing structured finding.", previous=[prior])
        with self.assertRaises(ValueError):
            self.publish("findings", findings=[new_finding("", 0, "RIGHT", "x" * 1800)], previous=[prior])
        self.assertEqual([], self.api.writes)
        self.checks.assert_not_called()

    def test_clean_reuse_preserves_resolved_evidence_and_revalidates_sources(self):
        self.api.item.update(user={"type": "Bot", "login": WRITER})
        self.prepare()
        self.checks.return_value = False
        previous = [{"source": "discussion_r21", "severity": None, "status": "addressed",
                     "text": "Alias restored in docs/guide.md:12."}]
        self.assertTrue(self.publish("clean", previous=previous))
        self.assertEqual([], self.api.writes)
        self.checks.return_value = True
        archive = io.BytesIO()
        with zipfile.ZipFile(archive, "w") as output:
            output.write(self.folder / "plan.json", "plan.json")
        (self.folder / "plan.json").unlink()
        with patch.dict(os.environ, {"RECEIPT_READ_TOKEN": "read"}), \
             patch.object(contributor, "has_receipt", side_effect=[True, False]), \
             patch.object(contributor, "verified_artifact", return_value={"id": 13}), \
             patch.object(contributor.GitHub, "_api", return_value=archive.getvalue()) as download:
            self.assertEqual("publish", contributor.prepare(self.api, 7, HEAD, self.folder))
            download.assert_called_once_with([f"repos/{CONTROLLER}/actions/artifacts/13/zip"])
        self.assertTrue(contributor.publish(self.api, 7, HEAD, self.folder))
        (_, payload), = self.api.writes
        self.assertIn("Ready for a maintainer", payload["body"])
        self.assertIn("No blocking findings", payload["body"])
        self.assertIn("1 addressed", payload["body"])
        self.assertIn("Alias restored", payload["body"])
        self.api.item["body"] = "Updated after preparation."
        self.assertFalse(contributor.publish(self.api, 7, HEAD, self.folder))
        self.assertEqual(1, len(self.api.writes))

    def test_clean_waits_for_current_checks_threads_and_posts_fixed_handoff(self):
        self.checks.return_value = False
        self.prepare()
        self.assertTrue(self.publish("clean"))
        self.assertEqual([], self.api.writes)
        ticket = events.destination(self.api.pr, contributors=True)
        self.assertFalse(contributor.needs_review(self.api, ticket, False))
        self.checks.return_value = True
        self.api.threads = GitHubFixture().threads
        self.prepare()
        self.assertTrue(self.publish("clean"))
        self.assertEqual([], self.api.writes)
        self.api.threads.clear()
        self.assertTrue(contributor.needs_review(self.api, ticket, False))
        self.prepare()
        self.assertTrue(self.publish("clean"))
        self.assertTrue(self.api.writes[0][1]["body"].startswith("Ready for a maintainer's final review."))

    def test_changed_head_draft_and_incomplete_assessment_cannot_publish(self):
        self.prepare()
        for verdict in ("fix", "retry", "incomplete", "approve"):
            with self.assertRaises(ValueError):
                self.publish(verdict)
        with patch.dict(self.api.pr, {"draft": True}):
            self.publish("clean")
        with patch.dict(self.api.pr["head"], {"sha": "b" * 40}):
            self.publish("clean")
        with patch.dict(self.api.pr, {"title": "new scope"}):
            self.assertFalse(self.publish("clean"))
        self.assertEqual([], self.api.writes)

    def test_noisy_bot_issue_comments_do_not_invalidate_contributor_publish(self):
        self.prepare()
        # Simulate Codecov, CLA Assistant, and CodeRabbit walkthrough arriving mid-assessment.
        self.api.issue_comments.extend([
            {"id": 50, "user": {"type": "Bot", "login": "codecov[bot]"},
             "body": "## [Codecov](https://app.codecov.io/gh/apolloconfig/apollo/pull/7) Report"},
            {"id": 51, "user": {"type": "Bot", "login": "github-actions[bot]"},
             "body": "****CLA Assistant Lite bot**** All contributors have signed the CLA"},
            {"id": 52, "user": {"type": "Bot", "login": "coderabbitai[bot]"},
             "body": "<!-- coderabbit-ai-generated:v1 -->\n<!-- This is an auto-generated comment: summarize by coderabbit.ai -->"},
        ])
        self.assertTrue(self.publish("findings", findings=[
            new_finding("docs/guide.md", 3, "RIGHT", "Correct the typo.", severity="P3", status="non_blocking")]))
        self.assertEqual(1, len(self.api.writes))
        self.assertIn("No blocking findings", self.api.writes[0][1]["body"])
        self.assertNotIn("Ready for", self.api.writes[0][1]["body"])
        # Standalone bot PR reviews still enter conversation and invalidate a stale plan.
        self.api.writes.clear()
        self.api.reviews.clear()
        self.prepare()
        self.api.reviews.append({"id": 53, "state": "COMMENTED", "user": {"type": "Bot", "login": "coderabbitai[bot]"},
                                 "body": "<!-- coderabbit-ai-generated:v1 -->\n## Actionable comments"})
        self.assertFalse(self.publish("findings", "stale finding"))
        self.assertEqual([], self.api.writes)

    def test_defers_while_external_ai_reviews_are_in_progress_and_wakes_on_completion(self):
        self.checks.return_value = False
        self.api.threads = GitHubFixture().threads
        ticket = events.destination(self.api.pr, contributors=True)
        now = "2099-01-01T00:00:00Z"
        stale = "2020-01-01T00:00:00Z"

        # Codex running on an earlier commit of the same PR defers contributor review.
        codex_state = {"code_review": {"commit_sha": BASE_SHA, "status": "running"}}
        codex_comment = {"id": 60, "user": {"type": "Bot", "login": "chatgpt-codex-connector[bot]"},
                         "updated_at": now,
                         "body": "<!-- codex-review-state:v1 " + json.dumps(codex_state) + " -->"}
        self.api.issue_comments.append(codex_comment)
        self.assertFalse(contributor.needs_review(self.api, ticket, True))
        self.assertFalse(contributor.prepare(self.api, 7, HEAD, self.folder))
        # Stale (>20m) progress does not block forever.
        codex_comment["updated_at"] = stale
        self.assertTrue(contributor.needs_review(self.api, ticket, True))
        self.api.issue_comments.clear()

        # CodeRabbit check-run in progress also defers contributor review.
        self.api.check_runs.append({"app": {"slug": "coderabbitai"}, "status": "in_progress", "started_at": now})
        steward.route(self.api, self.run, False)
        self.assertFalse((self.folder / "output").exists())
        self.assertFalse(contributor.prepare(self.api, 7, HEAD, self.folder))

        # Completing the CodeRabbit check-run wakes contributor review even with failing CI and open threads.
        self.api.check_runs[0]["status"] = "completed"
        check_webhook = {"webhook": {"event": "check_run", "id": 81, "delivery": "test"}}
        check = {"id": 81, "status": "completed", "app": {"slug": "coderabbitai"}, "head_sha": HEAD}
        original_get = self.api.get
        with patch.object(self.api, "get", side_effect=lambda p: check if p == "check-runs/81" else original_get(p)), \
             patch.object(self.api, "list", side_effect=lambda p: [self.api.pr] if p.startswith("commits/") else GitHubFixture.list(self.api, p)):
            steward.route(self.api, check_webhook, False)
        self.assertIn("review_head=" + HEAD, (self.folder / "output").read_text())

    def test_silent_eval_and_clean_receipts_skip_duplicate_model_runs(self):
        self.checks.return_value = False
        ticket = events.destination(self.api.pr, contributors=True)
        emitted = {}
        with patch.dict(os.environ, {"GITHUB_SHA": HEAD, "CONTROLLER_DEFAULT_BRANCH": "main",
                                     "RECEIPT_READ_TOKEN": "read"}):
            with patch.object(contributor, "GitHub") as client_cls:
                controller = Mock()
                controller.get.return_value = {"artifacts": []}
                client_cls.return_value = controller
                self.assertEqual("assess", contributor.prepare(self.api, 7, HEAD, self.folder))
                steward.save(self.folder / "plan.json", {"verdict": "clean", "text": ""})
                self.assertTrue(contributor.publish(self.api, 7, HEAD, self.folder,
                                                    emit=lambda k, v: emitted.__setitem__(k, v)))
                expected = steward.read(self.folder / "ticket.json")
                eval_key = contributor.eval_receipt_key(expected)
                clean_key = contributor.clean_receipt_key(expected)
                self.assertEqual(eval_key, emitted["eval_receipt"])
                self.assertEqual(clean_key, emitted["clean_receipt"])

                # With eval_receipt present and checks still failing, duplicate wake-up events skip Codex.
                origin = {"event": "workflow_dispatch", "conclusion": "success",
                          "path": ".github/workflows/pr-steward.yml"}
                def lookup(path):
                    if path == f"actions/artifacts?name={eval_key}&per_page=100":
                        return {"artifacts": [{"name": eval_key, "expired": False,
                                               "workflow_run": {"head_sha": HEAD, "head_branch": "main", "id": 1}}]}
                    if path == f"actions/artifacts?name={clean_key}&per_page=100":
                        return {"artifacts": [{"name": clean_key, "expired": False,
                                               "workflow_run": {"head_sha": HEAD, "head_branch": "main", "id": 1}}]}
                    if path == "actions/runs/1":
                        return origin
                    return {"artifacts": []}
                controller.get.side_effect = lookup
                self.assertFalse(contributor.needs_review(self.api, ticket, False, review_completed=True))
                self.assertFalse(contributor.prepare(self.api, 7, HEAD, self.folder))

                # Once checks pass with unchanged discussion, prepare reuses clean_receipt and skips assess.
                self.checks.return_value = True
                self.assertTrue(contributor.needs_review(self.api, ticket, False))
                self.assertEqual("publish", contributor.prepare(self.api, 7, HEAD, self.folder))
                self.assertTrue(contributor.publish(self.api, 7, HEAD, self.folder))
                self.assertTrue(self.api.writes[0][1]["body"].startswith("Ready for a maintainer's final review."))

    def test_clean_receipt_revalidates_linked_issues_before_publishing(self):
        self.checks.return_value = False
        issues = [{"url": "https://github.com/apolloconfig/apollo/issues/1", "title": "Spec",
                   "body": "Initial scope", "comments": {"nodes": [{"body": "Original note"}]}}]
        emitted = {}
        with patch.object(contributor, "linked_issues", side_effect=lambda *_: json.loads(json.dumps(issues))), \
             patch.dict(os.environ, {"GITHUB_SHA": HEAD, "CONTROLLER_DEFAULT_BRANCH": "main",
                                     "RECEIPT_READ_TOKEN": "read"}), \
             patch.object(contributor, "GitHub") as client_cls:
            artifacts = {}
            origin = {"event": "workflow_dispatch", "conclusion": "success",
                      "path": ".github/workflows/pr-steward.yml"}
            def lookup(path):
                if path == "actions/runs/1":
                    return origin
                for key, item in artifacts.items():
                    if path == f"actions/artifacts?name={key}&per_page=100":
                        return {"artifacts": [item]}
                return {"artifacts": []}
            controller = Mock()
            controller.get.side_effect = lookup
            client_cls.return_value = controller

            self.assertEqual("assess", contributor.prepare(self.api, 7, HEAD, self.folder))
            steward.save(self.folder / "plan.json", {"verdict": "clean", "text": ""})
            self.assertTrue(contributor.publish(self.api, 7, HEAD, self.folder,
                                                emit=lambda k, v: emitted.__setitem__(k, v)))
            for name in (emitted["eval_receipt"], emitted["clean_receipt"]):
                artifacts[name] = {"name": name, "expired": False,
                                   "workflow_run": {"head_sha": HEAD, "head_branch": "main", "id": 1}}

            # Changing only a linked issue comment invalidates clean_receipt and reruns assess.
            issues[0]["comments"]["nodes"].append({"body": "Must also reject empty namespaces."})
            self.checks.return_value = True
            self.assertEqual("assess", contributor.prepare(self.api, 7, HEAD, self.folder))
            self.assertEqual(2, len(steward.read(self.folder / "review.json")["linked_issues"][0]["comments"]["nodes"]))

            # A linked issue edit landing mid-assessment also forces publish() to retry.
            issues[0]["comments"]["nodes"].append({"body": "And log a warning."})
            steward.save(self.folder / "plan.json", {"verdict": "clean", "text": ""})
            self.assertFalse(contributor.publish(self.api, 7, HEAD, self.folder))
            self.assertEqual([], self.api.writes)

    def test_reported_receipt_skips_unchanged_verdict_and_reassesses_when_evidence_changes(self):
        self.checks.return_value = True
        self.api.reviews.append({"id": 27, "state": "COMMENTED", "body": "Rerunning A cancels B.",
                                 "user": {"type": "User", "login": "reviewer"}})
        ticket = events.destination(self.api.pr, contributors=True)
        emitted = {}
        with patch.dict(os.environ, {"GITHUB_SHA": HEAD, "CONTROLLER_DEFAULT_BRANCH": "main",
                                     "RECEIPT_READ_TOKEN": "read"}), \
             patch.object(contributor, "GitHub") as client_cls:
            artifacts = {}
            origin = {"event": "workflow_dispatch", "conclusion": "success",
                      "path": ".github/workflows/pr-steward.yml"}
            def lookup(path):
                if path == "actions/runs/1":
                    return origin
                for key, item in artifacts.items():
                    if path == f"actions/artifacts?name={key}&per_page=100":
                        return {"artifacts": [item]}
                return {"artifacts": []}
            controller = Mock()
            controller.get.side_effect = lookup
            client_cls.return_value = controller

            self.assertEqual("assess", contributor.prepare(self.api, 7, HEAD, self.folder))
            steward.save(self.folder / "plan.json", {"verdict": "already_reported", "text": ""})
            self.assertTrue(contributor.publish(self.api, 7, HEAD, self.folder,
                                                emit=lambda k, v: emitted.__setitem__(k, v)))
            for name in (emitted["eval_receipt"], emitted["reported_receipt"]):
                artifacts[name] = {"name": name, "expired": False,
                                   "workflow_run": {"head_sha": HEAD, "head_branch": "main", "id": 1}}

            # With green CI, no open inline threads, and unchanged evidence, wake-ups stay silent.
            self.assertFalse(contributor.needs_review(self.api, ticket, False))
            self.assertFalse(contributor.prepare(self.api, 7, HEAD, self.folder))

            # Once discussion changes (e.g., reviewer clarifies the concern is resolved), Steward reassesses.
            self.api.issue_comments.append({"id": 28, "user": {"type": "User", "login": "reviewer"},
                                            "body": "Confirmed safe on this branch; withdraws the earlier note."})
            self.assertTrue(contributor.needs_review(self.api, ticket, False))
            self.assertEqual("assess", contributor.prepare(self.api, 7, HEAD, self.folder))

    def test_only_completion_signals_bypass_normal_contributor_gates(self):
        self.checks.return_value = False
        self.api.threads = GitHubFixture().threads
        self.api.item["issue_url"] = f"https://api.github.com/repos/{BASE}/issues/7"

        def route_webhook(event_kind, *, author, body, state=None, commit_id=None, review_completed=None):
            output_file = self.folder / "output"
            output_file.unlink(missing_ok=True)
            self.api.item.update(user={"type": "Bot", "login": author, "id": 17}, body=body)
            self.api.item.pop("state", None)
            self.api.item.pop("commit_id", None)
            if state is not None:
                self.api.item["state"] = state
            if commit_id is not None:
                self.api.item["commit_id"] = commit_id
            webhook = {"event": event_kind, "number": 7, "id": 21, "sender": 17,
                       "sender_node": "U_bot", "delivery": "be9a96e9-aab2-4ea8-b107-8eada8e52db9"}
            if review_completed is not None:
                webhook["review_completed"] = review_completed
            run = {"webhook": project.parse_webhook(json.dumps(webhook))}
            steward.route(self.api, run, False)
            return output_file.read_text() if output_file.exists() else ""

        # Walkthrough issue comments, inline comments, running Codex status, security-only Codex edits,
        # and stale-head reviews stay gated.
        self.assertEqual("", route_webhook("issue_comment", author="coderabbitai[bot]",
                                           body="<!-- walkthrough_start -->\n## Walkthrough"))
        self.assertEqual("", route_webhook("pull_request_review_comment", author="coderabbitai[bot]",
                                           body="Nit: consider renaming this local variable."))
        running = {"code_review": {"commit_sha": HEAD, "status": "running"}}
        self.assertEqual("", route_webhook("issue_comment", author="chatgpt-codex-connector[bot]",
                                           body="<!-- codex-review-state:v1 " + json.dumps(running) + " -->",
                                           review_completed=True))
        completed = {"code_review": {"commit_sha": HEAD, "status": "completed", "has_unresolved_findings": False}}
        completed_body = "<!-- codex-review-state:v1 " + json.dumps(completed) + " -->"
        self.assertEqual("", route_webhook("issue_comment", author="chatgpt-codex-connector[bot]",
                                           body=completed_body))
        self.assertEqual("", route_webhook("issue_comment", author="coderabbitai[bot]",
                                           body=completed_body, review_completed=True))
        stale_completed = {"code_review": {"commit_sha": BASE_SHA, "status": "completed"}}
        self.assertEqual("", route_webhook("issue_comment", author="chatgpt-codex-connector[bot]",
                                           body="<!-- codex-review-state:v1 " + json.dumps(stale_completed) + " -->",
                                           review_completed=True))
        self.assertEqual("", route_webhook("pull_request_review", author="coderabbitai[bot]",
                                           body="Old finding", state="COMMENTED", commit_id=BASE_SHA))

        # Submitted reviews (including empty-body inline batches) and verified Codex transitions wake review.
        self.assertIn("review_head=" + HEAD, route_webhook(
            "pull_request_review", author="coderabbitai[bot]", body="", state="COMMENTED", commit_id=HEAD))
        self.assertIn("review_head=" + HEAD, route_webhook(
            "issue_comment", author="chatgpt-codex-connector[bot]",
            body=completed_body, review_completed=True))

    def test_deferred_review_schedules_bounded_recheck_and_expires_null_check_timestamps(self):
        self.checks.return_value = False
        self.api.threads = GitHubFixture().threads
        # Queued check-run with started_at: None and no created_at.
        self.api.check_runs.append({"app": {"slug": "coderabbitai"}, "status": "queued", "started_at": None})
        ci_fail = dict(signal(), workflow_id=42, name="build", path=".github/workflows/build.yml",
                       event="pull_request", head_repository={"full_name": "guest/apollo"},
                       head_sha=HEAD, run_attempt=1, conclusion="failure", html_url="url")

        artifacts = {}
        dispatches = []
        origin = {"event": "workflow_dispatch", "conclusion": "success",
                  "path": ".github/workflows/pr-steward.yml"}
        def lookup(path):
            if path == "actions/runs/1":
                return origin
            for key, item in artifacts.items():
                if path == f"actions/artifacts?name={key}&per_page=100":
                    return {"artifacts": [item]}
            return {"artifacts": []}

        controller = Mock()
        controller.get.side_effect = lookup
        controller.post.side_effect = lambda path, data: dispatches.append((path, data))

        env = {"GITHUB_SHA": HEAD, "CONTROLLER_DEFAULT_BRANCH": "main", "RECEIPT_READ_TOKEN": "read",
               "CONTROLLER_ACTIONS_TOKEN": "write", "GITHUB_REF": "refs/heads/main"}
        with patch.dict(os.environ, env), \
             patch.object(contributor, "GitHub", return_value=controller), \
             patch.object(steward, "GitHub", return_value=controller):
            # An unrelated failing CI event before any PR review request does not schedule a recheck.
            steward.route(self.api, ci_fail, False, folder=self.folder)
            self.assertEqual([], dispatches)
            self.assertFalse((self.folder / "output").exists())

            # Deferring the PR event schedules exactly one recheck and records defer_receipt.
            steward.route(self.api, self.run, False, folder=self.folder)
            self.assertEqual(1, len(dispatches))
            self.assertEqual("actions/workflows/pr-steward-recheck.yml/dispatches", dispatches[0][0])
            self.assertEqual({"source_repository": BASE, "number": "7", "sha": HEAD,
                              "delay_seconds": str(review.RECHECK_DELAY_SECONDS)}, dispatches[0][1]["inputs"])
            ticket = events.destination(self.api.pr, contributors=True)
            defer_key = contributor.defer_receipt_key(ticket)
            self.assertIn(f"defer_receipt={defer_key}", (self.folder / "output").read_text())

            # While defer_receipt is fresh (<20m), repeat route/prepare calls defer without rescheduling.
            artifacts[defer_key] = {"name": defer_key, "expired": False, "created_at": "2099-01-01T00:00:00Z",
                                    "workflow_run": {"head_sha": HEAD, "head_branch": "main", "id": 1}}
            (self.folder / "output").unlink()
            steward.route(self.api, self.run, False, folder=self.folder)
            self.assertFalse(contributor.prepare(
                self.api, 7, HEAD, self.folder,
                on_defer=lambda d, fs: steward.schedule_recheck(d, fs, folder=self.folder)))
            self.assertEqual(1, len(dispatches))
            self.assertFalse((self.folder / "output").exists())

            # Simulate a 6-minute artifact upload delay under a 1,500-second (25-minute) per-job timeout budget:
            # Job 1 finishes within 1,500s and dispatches the marked recheck; route re-arms once for the remaining
            # time, and Job 2 finishes within 1,500s to reach assessment without any extra external webhook.
            from datetime import datetime, timedelta, timezone
            clock = [datetime(2026, 12, 12, 0, 0, 0, tzinfo=timezone.utc)]
            artifacts.clear()
            dispatches.clear()
            (self.folder / "output").unlink(missing_ok=True)

            def run_recheck_within_budget(inputs, budget_seconds=1500):
                job_slept = 0
                def advance(seconds):
                    nonlocal job_slept
                    job_slept += seconds
                    self.assertLessEqual(job_slept, budget_seconds)
                    clock[0] += timedelta(seconds=seconds)
                with patch.dict(os.environ, {"RECHECK_PR": inputs["number"], "RECHECK_HEAD": inputs["sha"],
                                             "RECHECK_DELAY_SECONDS": inputs["delay_seconds"]}):
                    steward.run_recheck(sleep_fn=advance)
                return job_slept

            with patch("review.datetime") as mock_dt:
                mock_dt.now.side_effect = lambda tz=None: clock[0]
                mock_dt.fromisoformat.side_effect = datetime.fromisoformat

                # T=00:00: initial PR event defers and arms Recheck Job 1 (1,230s); artifact lands 6m late at 06:00.
                steward.route(self.api, self.run, False, folder=self.folder)
                self.assertEqual(1, len(dispatches))
                first_recheck_inputs = dispatches.pop()[1]["inputs"]
                artifacts[defer_key] = {"name": defer_key, "expired": False, "created_at": "2026-12-12T00:06:00Z",
                                        "workflow_run": {"head_sha": HEAD, "head_branch": "main", "id": 1}}

                # Job 1 sleeps 1,230s (<= 1,500s budget) to T=20:30 and dispatches the marked recheck.
                self.assertEqual(1230, run_recheck_within_budget(first_recheck_inputs))
                self.assertEqual("actions/workflows/pr-steward.yml/dispatches", dispatches[0][0])
                first_replay = {"webhook": project.parse_webhook(dispatches.pop()[1]["inputs"]["webhook_event"])}
                self.assertTrue(first_replay["webhook"]["recheck"])

                # T=20:30: 5m30s (330s) remain before 26:00; route re-arms once for 360s and records rearm_receipt.
                (self.folder / "output").unlink(missing_ok=True)
                steward.route(self.api, first_replay, False, folder=self.folder)
                self.assertEqual(1, len(dispatches))
                self.assertEqual("actions/workflows/pr-steward-recheck.yml/dispatches", dispatches[0][0])
                second_recheck_inputs = dispatches.pop()[1]["inputs"]
                self.assertEqual("360", second_recheck_inputs["delay_seconds"])
                rearm_key = contributor.rearm_receipt_key(ticket)
                self.assertIn(f"defer_receipt={rearm_key}", (self.folder / "output").read_text())
                artifacts[rearm_key] = {"name": rearm_key, "expired": False,
                                        "created_at": clock[0].isoformat().replace("+00:00", "Z"),
                                        "workflow_run": {"head_sha": HEAD, "head_branch": "main", "id": 1}}

                # A duplicate early replay cannot re-arm a second time.
                (self.folder / "output").unlink()
                steward.route(self.api, first_replay, False, folder=self.folder)
                self.assertEqual([], dispatches)

                # Job 2 sleeps 360s (<= 1,500s budget) to T=26:30 (>= 26:00 deadline) and reaches assessment.
                self.assertEqual(360, run_recheck_within_budget(second_recheck_inputs))
                second_replay = {"webhook": project.parse_webhook(dispatches.pop()[1]["inputs"]["webhook_event"])}
                (self.folder / "output").unlink(missing_ok=True)
                steward.route(self.api, second_replay, False, folder=self.folder)
                self.assertIn("review_head=" + HEAD, (self.folder / "output").read_text())
                self.assertEqual("assess", contributor.prepare(self.api, 7, HEAD, self.folder))

            # Prepare also schedules a recheck if external review first appears between route and prepare.
            artifacts.clear()
            dispatches.clear()
            self.assertFalse(contributor.prepare(
                self.api, 7, HEAD, self.folder,
                on_defer=lambda d, fs: steward.schedule_recheck(d, fs, folder=self.folder)))
            self.assertEqual(1, len(dispatches))

            # Once defer_receipt expires (>=20m), even a null-timestamp queued check and an ordinary failing CI
            # event start the deferred assessment.
            artifacts[defer_key] = {"name": defer_key, "expired": False, "created_at": "2020-01-01T00:00:00Z",
                                    "workflow_run": {"head_sha": HEAD, "head_branch": "main", "id": 1}}
            (self.folder / "output").unlink()
            steward.route(self.api, ci_fail, False, folder=self.folder)
            self.assertIn("review_head=" + HEAD, (self.folder / "output").read_text())
            self.assertEqual("assess", contributor.prepare(self.api, 7, HEAD, self.folder))

            # The scheduled recheck replays pull_request for HEAD and is discarded if the PR head moved.
            slept = []
            dispatches.clear()
            with patch.dict(os.environ, {"RECHECK_PR": "7", "RECHECK_HEAD": HEAD, "RECHECK_DELAY_SECONDS": "5"}):
                steward.run_recheck(sleep_fn=slept.append)
            self.assertEqual([5], slept)
            self.assertEqual("actions/workflows/pr-steward.yml/dispatches", dispatches[0][0])
            replayed = {"webhook": project.parse_webhook(dispatches[0][1]["inputs"]["webhook_event"])}
            (self.folder / "output").unlink()
            steward.route(self.api, replayed, False, folder=self.folder)
            self.assertIn("review_head=" + HEAD, (self.folder / "output").read_text())

            (self.folder / "output").unlink()
            with patch.dict(self.api.pr["head"], {"sha": "b" * 40}):
                steward.route(self.api, replayed, False, folder=self.folder)
            self.assertFalse((self.folder / "output").exists())

    def test_clean_publication_schedules_recheck_if_external_review_starts_mid_assessment(self):
        self.checks.return_value = True
        artifacts = {}
        dispatches = []
        emitted = {}
        origin = {"event": "workflow_dispatch", "conclusion": "success",
                  "path": ".github/workflows/pr-steward.yml"}
        def lookup(path):
            if path == "actions/runs/1":
                return origin
            for key, item in artifacts.items():
                if path == f"actions/artifacts?name={key}&per_page=100":
                    return {"artifacts": [item]}
            return {"artifacts": []}

        controller = Mock()
        controller.get.side_effect = lookup
        controller.post.side_effect = lambda path, data: dispatches.append((path, data))
        env = {"GITHUB_SHA": HEAD, "CONTROLLER_DEFAULT_BRANCH": "main", "RECEIPT_READ_TOKEN": "read",
               "CONTROLLER_ACTIONS_TOKEN": "write", "GITHUB_REF": "refs/heads/main"}
        with patch.dict(os.environ, env), \
             patch.object(contributor, "GitHub", return_value=controller), \
             patch.object(steward, "GitHub", return_value=controller):
            self.assertEqual("assess", contributor.prepare(self.api, 7, HEAD, self.folder))
            # External review starts after prepare() and before publish().
            codex_running = {"code_review": {"commit_sha": HEAD, "status": "running"}}
            self.api.issue_comments.append({
                "id": 70, "user": {"type": "Bot", "login": "chatgpt-codex-connector[bot]"},
                "updated_at": "2099-01-01T00:00:00Z",
                "body": "<!-- codex-pull-request-review-summary -->\n<!-- codex-review-state:v1 "
                        + json.dumps(codex_running) + " -->",
            })
            steward.save(self.folder / "plan.json", {"verdict": "clean", "text": ""})
            self.assertTrue(contributor.publish(
                self.api, 7, HEAD, self.folder,
                emit=lambda k, v: emitted.__setitem__(k, v),
                on_defer=lambda d, fs: steward.schedule_recheck(d, fs, folder=self.folder),
            ))
            self.assertEqual([], self.api.writes)
            self.assertEqual(1, len(dispatches))
            self.assertEqual("actions/workflows/pr-steward-recheck.yml/dispatches", dispatches[0][0])
            ticket = events.destination(self.api.pr, contributors=True)
            defer_key = contributor.defer_receipt_key(ticket)
            self.assertIn(f"defer_receipt={defer_key}", (self.folder / "output").read_text())

            # Once the deferral deadline expires, the recheck reuses clean_receipt and posts Ready.
            for name in (emitted["eval_receipt"], emitted["clean_receipt"], defer_key):
                artifacts[name] = {"name": name, "expired": False, "created_at": "2020-01-01T00:00:00Z",
                                   "workflow_run": {"head_sha": HEAD, "head_branch": "main", "id": 1}}
            slept = []
            dispatches.clear()
            with patch.dict(os.environ, {"RECHECK_PR": "7", "RECHECK_HEAD": HEAD, "RECHECK_DELAY_SECONDS": "5"}):
                steward.run_recheck(sleep_fn=slept.append)
            replayed = {"webhook": project.parse_webhook(dispatches[0][1]["inputs"]["webhook_event"])}
            (self.folder / "output").unlink()
            steward.route(self.api, replayed, False, folder=self.folder)
            self.assertIn("review_head=" + HEAD, (self.folder / "output").read_text())
            self.assertEqual("publish", contributor.prepare(self.api, 7, HEAD, self.folder))
            self.assertTrue(contributor.publish(self.api, 7, HEAD, self.folder))
            self.assertTrue(self.api.writes[0][1]["body"].startswith("Ready for a maintainer's final review."))


class ForkPush(unittest.TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        self.root = Path(stack.enter_context(tempfile.TemporaryDirectory()))
        self.remote, self.source = self.root / "fork.git", self.root / "source"
        self.real_git = shutil.which("git")
        self.git("init", "-q", "--bare", str(self.remote))
        self.git("init", "-q", "-b", "topic", str(self.source))
        def commit(body):
            (self.source / "README.md").write_text(body)
            self.git("add", "README.md", cwd=self.source)
            self.git("-c", "user.name=Test", "-c", "user.email=test@example.org",
                     "commit", "-qm", "docs: edit", cwd=self.source)
            return self.git("rev-parse", "HEAD", cwd=self.source)
        self.parent = commit("old\n")
        self.head = commit("new\n")
        self.git("push", str(self.remote), "refs/heads/topic", cwd=self.source)
        self.bin = self.root / "bin"
        self.bin.mkdir()
        stack.enter_context(patch.dict(os.environ, {"PATH": str(self.bin) + os.pathsep + os.environ["PATH"]}))
        self.ticket = {"head": self.head, "repo": FORK, "ref": "topic"}
        self.api = Mock(repo=BASE)
        self.api.request.return_value = {"ssh_keys": []}
        self.edits = [{"path": "README.md", "before": "new", "after": "fixed"}]

    def git(self, *args, cwd=None):
        return subprocess.check_output([self.real_git, *args], cwd=cwd, stderr=subprocess.PIPE, text=True).strip()

    def use_local_transport(self, rewind=False):
        opts = []
        for url in [f"https://github.com/{BASE}.git", f"https://github.com/{FORK}.git", f"ssh://git@ssh.github.com:443/{FORK}.git"]:
            opts.extend(["-c", f"url.{self.remote}.insteadOf={url}"])
        script = "#!/bin/sh\nset -eu\n"
        if rewind:
            # Simulate a maintainer moving the branch after fetch, before send-pack.
            command = shlex.join([self.real_git, "-C", str(self.remote), "update-ref", "refs/heads/topic", self.parent])
            script += 'if [ "$3" = push ]; then ' + command + '; fi\n'
        script += "exec " + shlex.join([self.real_git, *opts]) + ' "$@"\n'
        wrapper = self.bin / "git"
        wrapper.write_text(script)
        wrapper.chmod(0o700)

    def test_empty_key_fails_before_any_git_or_api_calls(self):
        with patch("github_io.subprocess.run") as git:
            for key in (None, "", " \n"):
                with self.subTest(key=key), self.assertRaisesRegex(ValueError, "Missing fork deploy key"):
                    push_fork(self.api, self.ticket, self.parent, self.edits, "docs: fix guide", key)
            git.assert_not_called()
        self.api.request.assert_not_called()

    def test_verifying_push_access_leaves_all_refs_unchanged(self):
        self.use_local_transport()
        self.git("symbolic-ref", "HEAD", "refs/heads/topic", cwd=self.remote)
        before = self.git("show-ref", cwd=self.remote)
        verify_fork_key(self.api, FORK, "test only")
        self.assertEqual(before, self.git("show-ref", cwd=self.remote))

    def test_push_preserves_the_parent_and_updates_the_existing_ref(self):
        self.use_local_transport()
        new = push_fork(self.api, self.ticket, self.parent, self.edits, "docs: fix guide", "test only")
        self.assertEqual(new, self.git("rev-parse", "refs/heads/topic", cwd=self.remote))
        self.assertEqual(self.head, self.git("rev-parse", new + "^", cwd=self.remote))
        self.assertEqual("fixed", self.git("show", new + ":README.md", cwd=self.remote))

    def test_review_and_publish_one_text_fix_in_a_large_mixed_diff(self):
        script = "scripts/[release] check.sh"
        before, after = "VALUE=old", "VALUE=new"
        (self.source / "scripts").mkdir()
        target = self.source / script
        target.write_text(before + "\n")
        target.chmod(0o755)
        (self.source / "renamed.md").write_text("new\n")
        (self.source / "README.md").unlink()
        (self.source / "image.bin").write_bytes(b"\x00\xff")
        (self.source / "link").symlink_to("image.bin")
        for i in range(12):
            (self.source / f"{i}.sql").write_text("SELECT 1;\n" * 100)
        self.git("add", "-A", cwd=self.source)
        self.git("-c", "user.name=Test", "-c", "user.email=test@example.org",
                 "commit", "-qm", "test: mixed changes", cwd=self.source)
        self.git("push", str(self.remote), "refs/heads/topic", cwd=self.source)
        self.ticket["head"] = self.git("rev-parse", "HEAD", cwd=self.source)
        self.use_local_transport()
        bare = self.root / "source.git"
        fetch_evidence(BASE, dict(self.ticket, merge_base=self.head), bare)
        names = self.git("diff", "--name-status", self.head, self.ticket["head"], cwd=bare)
        self.assertIn("R100\tREADME.md\trenamed.md", names)
        self.assertIn("image.bin", names)
        self.assertIn("11.sql", names)
        self.assertEqual(before, self.git("show", self.ticket["head"] + ":" + script, cwd=bare))

        for file in ("image.bin", "link", "README.md", "outside.md"):
            with self.subTest(file=file), self.assertRaises(UnpublishableEdit):
                push_fork(self.api, self.ticket, self.head, [dict(path=file, before=before, after=after)],
                          "fix: update value", "test only")
        new = push_fork(self.api, self.ticket, self.head, [dict(path=script, before=before, after=after)],
                        "fix: update value", "test only")
        self.assertEqual(after, self.git("show", new + ":" + script, cwd=self.remote))
        self.assertTrue(self.git("ls-tree", new, "--", script, cwd=self.remote).startswith("100755 blob"))
        self.assertEqual(script, self.git("diff", "--name-only", self.ticket["head"], new, cwd=self.remote))

    def test_pre_push_compare_rejects_even_a_rewind_to_an_ancestor(self):
        self.use_local_transport(rewind=True)
        with self.assertRaises(subprocess.CalledProcessError):
            push_fork(self.api, self.ticket, self.parent, self.edits, "docs: fix guide", "test only")
        self.assertEqual(self.parent, self.git("rev-parse", "refs/heads/topic", cwd=self.remote))
