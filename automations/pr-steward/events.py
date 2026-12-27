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

"""Resolve an unprivileged workflow signal against GitHub's current PR and review objects."""

import hashlib
import os
import re

from github_io import query_string
from project import load_project


PROJECT_DIR, POLICY = load_project(os.environ.get("SOURCE_REPOSITORY", ""))
BASE = POLICY["upstream"]
CONTROLLER = os.environ.get("GITHUB_REPOSITORY", "")
AUTHOR = CONTROLLER.partition("/")[0]
FORK = f"{AUTHOR}/{POLICY['fork_name']}"
RELAY = ".github/workflows/pr-event-signal.yml"
CI_FILES = set(POLICY["ci_workflows"])
BOTS = {"github-actions[bot]", "coderabbitai[bot]", "copilot-pull-request-reviewer[bot]",
        "chatgpt-codex-connector[bot]"}
REVIEWS = {"issue_comment", "pull_request_review_comment", "pull_request_review"}
TERMINAL_FAILURE = {"failure", "timed_out", "action_required"}


def our_comment(item):
    login = os.environ.get("PR_STEWARD_BOT_LOGIN")
    user = item.get("user") or {}
    return bool(login and user.get("login") == login and user.get("type") == "Bot")


def destination(pr, *, contributors=False):
    head, base = pr["head"], pr["base"]
    repo = head.get("repo") or {}
    ref = head["ref"]
    other_author = pr["user"]["login"] != AUTHOR
    if other_author:
        if not contributors or not POLICY.get("review_contributors") or pr["draft"]:
            return None
    elif repo.get("full_name") != FORK:
        return None
    if (pr["state"] != "open" or base["repo"]["full_name"] != BASE
            or not repo.get("full_name") or repo.get("private", True)
            or not all(re.fullmatch(r"[0-9a-f]{40}", side["sha"]) for side in (head, base))):
        return None
    return {"number": pr["number"], "repo": repo["full_name"], "ref": ref, "head": head["sha"],
            "base": base["sha"], "base_ref": base["ref"]}


def review_event(api, run, pr, object_id):
    number, kind = pr["number"], run["event"]
    url = f"https://api.github.com/repos/{BASE}"
    if kind == "pull_request_review_comment":
        item = api.get(f"pulls/comments/{object_id}")
        belongs = item["pull_request_url"] == f"{url}/pulls/{number}"
    elif kind == "pull_request_review":
        item = api.get(f"pulls/{number}/reviews/{object_id}")
        belongs = item["pull_request_url"] == f"{url}/pulls/{number}"
    else:
        item = api.get(f"issues/comments/{object_id}")
        belongs = item["issue_url"] == f"{url}/issues/{number}"
    user = item["user"]
    body = item.get("body") or ""
    if not belongs or item["id"] != object_id:
        return None
    if kind == "pull_request_review" and item["state"] == "DISMISSED":
        # GitHub keeps the original author on a review dismissed by a maintainer.
        # A dismissal can only wake a fresh read of the current review state.
        return {"kind": "status", "id": f"dismissed-{object_id}"}
    editor = False
    if user["id"] != run["actor"]["id"]:
        if not item.get("node_id") or not run["actor"].get("node_id"):
            return None
        query = "query($id:ID!){node(id:$id){... on Comment{editor{... on Node{id}}}}}"
        node = api.graphql(query, id=item["node_id"]).get("node") or {}
        editor = (node.get("editor") or {}).get("id") == run["actor"]["node_id"]
        if not editor:
            return None
    if our_comment(item) and f"<!-- {POLICY['receipt_prefix']}:" in body:
        return None
    # Review events already identify a specific reviewer and PR. Keep the bot
    # allowlist only for general conversation, which also includes status reporters.
    if kind == "issue_comment" and user["type"] == "Bot" and user["login"] not in BOTS and not editor:
        return None
    fingerprint = hashlib.sha256(body.encode()).hexdigest()[:16]
    event = {"kind": kind, "id": f"{kind}-{object_id}-{fingerprint}", "body": body,
             "url": item["html_url"], "author": user["login"], "author_type": user["type"],
             "association": item.get("author_association"), "verified_editor": editor}
    if kind == "pull_request_review" and item.get("commit_id"):
        event["commit_id"] = item["commit_id"]
    if kind == "pull_request_review_comment":
        event.update(path=item["path"], line=item.get("line"), hunk=item.get("diff_hunk", ""),
                     root=item.get("in_reply_to_id") or object_id)
        # Previous-head comments can still describe the same bug. Let the model
        # compare the hunk with the actual file at the head used for publication.
    if (not body.strip()
            or "<!-- codex-review-state:v1 " in body and user["login"] == "chatgpt-codex-connector[bot]"):
        event["kind"] = "status"
    return event


def linked_pulls(run):
    return [pr["number"] for pr in run["pull_requests"]
            if pr.get("url") == f"https://api.github.com/repos/{BASE}/pulls/{pr['number']}"]


def status_at_head(api, head, event_id, *, contributors=False, source_app=None):
    pulls = api.list(f"commits/{head}/pulls?per_page=100")
    eligible = [p for p in pulls if destination(p, contributors=contributors) and p["head"]["sha"] == head]
    if not eligible:
        # GitHub may return no associated upstream PR for a commit in a feature fork.
        pulls = api.list("pulls?state=open&per_page=100")
        eligible = [p for p in pulls if p["head"]["sha"] == head and destination(p, contributors=contributors)]
    if len(eligible) != 1:
        return None
    pr = api.get(f"pulls/{eligible[0]['number']}")
    ticket = destination(pr, contributors=contributors)
    if not ticket or ticket["head"] != head:
        return None
    event = {"kind": "status", "id": event_id}
    if source_app:
        event["source_app"] = source_app
    return pr, ticket, event


def identify_webhook(api, event, contributors):
    kind, object_id = event["event"], event.get("id")
    if api.repo != BASE:
        return None
    if kind == "workflow_run":
        run = api.get(f"actions/runs/{object_id}")
        path = run["path"].split("@", 1)[0]
        if (run["id"] != object_id or run["run_attempt"] != event["run_attempt"]
                or path in {RELAY, ".github/workflows/pr-event-forward.yml"}):
            return None
        return identify(api, run, contributors=contributors)
    if kind == "check_run":
        check = api.get(f"check-runs/{object_id}")
        if check["id"] == object_id and check["status"] == "completed" and check["app"]["slug"] != "github-actions":
            return status_at_head(api, check["head_sha"], f"check-{object_id}",
                                  contributors=contributors, source_app=check["app"]["slug"])
        return None
    if kind == "status":
        head = event["sha"]
        statuses = api.list(f"commits/{head}/statuses?per_page=100")
        if any(s["id"] == object_id and s["state"] in {"success", "error", "failure"} for s in statuses):
            return status_at_head(api, head, f"commit-status-{object_id}", contributors=contributors)
        return None
    pr = api.get(f"pulls/{event['number']}")
    ticket = destination(pr, contributors=contributors)
    if not ticket or ticket["number"] != event["number"]:
        return None
    if kind in {"pull_request", "pull_request_review_thread"}:
        if pr["draft"] or ticket["head"] != event["sha"]:
            return None
        if event.get("reassess"):
            if pr["user"]["login"] == AUTHOR:
                return None
            ticket["reassess"] = True
        return pr, ticket, {"kind": "status", "id": f"ready-for-review-{ticket['head']}"}
    actor = {"id": event["sender"], "node_id": event["sender_node"]}
    feedback = review_event(api, {"event": kind, "actor": actor}, pr, object_id)
    if feedback and kind == "issue_comment" and event.get("review_completed") is True:
        feedback["review_completed"] = True
    return (pr, ticket, feedback) if feedback else None


def identify(api, run, *, contributors=False):
    if "webhook" in run:
        return identify_webhook(api, run["webhook"], contributors)
    if (api.repo != BASE or (run.get("repository") or {}).get("full_name") != BASE
            or run["status"] != "completed"):
        return None
    # For non-push events GitHub can append @refs/... to the path.
    path = run["path"].split("@", 1)[0]
    if path == RELAY:
        if (run["conclusion"] != "success"
                or run["event"] not in REVIEWS | {"check_run", "status", "pull_request", "pull_request_target"}
                or run["workflow_id"] != api.get("actions/workflows/pr-event-signal.yml")["id"]):
            return None
        if run["event"] == "status":
            match = re.fullmatch(r"Commit status ([0-9a-f]{40}) (success|failure|error)", run["display_title"])
            if not match:
                return None
            return status_at_head(api, match[1], f"commit-status-{run['id']}")
        match = re.fullmatch(r"PR event (\d+) (\d+)", run["display_title"])
        if not match:
            return None
        number, object_id = map(int, match.groups())
        if run["event"] in {"pull_request", "pull_request_target"}:
            if not number or object_id:
                return None
            pr = api.get(f"pulls/{number}")
            ticket = destination(pr)
            head_repo = (run.get("head_repository") or {}).get("full_name")
            if not ticket or pr["draft"] or (run["pull_requests"] and number not in linked_pulls(run)):
                return None
            if run["event"] == "pull_request_target":
                # The base-controlled relay supplies the PR number. Its run can
                # describe the base commit, so refresh readiness at the live PR head.
                if head_repo not in {BASE, FORK} or (head_repo == FORK and run["head_branch"] != ticket["ref"]):
                    return None
            elif head_repo != FORK or (run["head_sha"], run["head_branch"]) != (ticket["head"], ticket["ref"]):
                return None
            return pr, ticket, {"kind": "status", "id": f"ready-for-review-{run['id']}"}
        if run["event"] == "check_run":
            # App check runs can finish after the last GitHub-hosted CI workflow.
            # A fork check may have an empty pull_requests array.
            check = api.get(f"check-runs/{object_id}")
            if (not object_id or number or check["id"] != object_id or check["status"] != "completed"
                    or check["app"]["slug"] == "github-actions"):
                return None
            return status_at_head(api, check["head_sha"], f"check-{object_id}",
                                  source_app=check["app"]["slug"])
        if not number or not object_id:
            return None
        pr = api.get(f"pulls/{number}")
        ticket = destination(pr)
        if not ticket:
            return None
        if run["event"] != "issue_comment":
            # On fork reviews GitHub can report the base repository and omit
            # pull_requests, but it still supplies the PR's source branch.
            linked = linked_pulls(run)
            if run["head_branch"] != ticket["ref"] or linked and number not in linked:
                return None
        # The source workflow's title is untrusted. Re-fetch the actual comment
        # and verify its PR and actor before using it as feedback.
        event = review_event(api, run, pr, object_id)
    else:
        registered = path in {f".github/workflows/{name}.yml" for name in CI_FILES}
        status_only = (run["event"] in {"pull_request", "pull_request_target", "issue_comment"}
                       and run["conclusion"] in {"success", "neutral", "skipped"}
                       and re.fullmatch(r"\.github/workflows/[A-Za-z0-9_.-]+\.ya?ml", path))
        if (not (registered or status_only)
                or run["event"] not in {"pull_request", "pull_request_target", "issue_comment"}
                or run["conclusion"] not in TERMINAL_FAILURE | {"success", "neutral", "skipped"}
                or run["workflow_id"] != api.get("actions/workflows/" + path.rsplit("/", 1)[1])["id"]):
            return None
        if run["event"] == "issue_comment":
            # Comment-triggered CI executes on the base branch. The verified comment
            # wakes a fresh status check and is never consumed as a new review.
            match = re.fullmatch(r"PR event ([1-9]\d*) ([1-9]\d*)", run["display_title"])
            if not match:
                return None
            number, object_id = map(int, match.groups())
            pr = api.get(f"pulls/{number}")
            ticket = destination(pr, contributors=contributors)
            if not ticket or not review_event(api, run, pr, object_id):
                return None
            return pr, ticket, {"kind": "status", "id": f"status-{run['id']}-{run['run_attempt']}"}
        numbers = linked_pulls(run)
        head_repo = (run.get("head_repository") or {}).get("full_name")
        if not numbers and head_repo and (head_repo == FORK or contributors):
            head = query_string(head_repo.split("/")[0] + ":" + run["head_branch"])
            numbers = [p["number"] for p in api.list(f"pulls?state=open&head={head}")]
        if len(numbers) != 1:
            return None
        pr = api.get(f"pulls/{numbers[0]}")
        ticket = destination(pr, contributors=contributors)
        if not ticket:
            return None
        if run["event"] == "pull_request_target":
            if head_repo not in {ticket["repo"], BASE} or head_repo != BASE and run["head_branch"] != ticket["ref"]:
                return None
            # A target workflow can execute on the base SHA. Only refresh readiness.
            event = {"kind": "status", "id": f"status-{run['id']}"}
        else:
            if (ticket["head"], ticket["repo"], ticket["ref"]) != (
                    run["head_sha"], head_repo, run["head_branch"]):
                return None
            kind = "ci" if run["conclusion"] in TERMINAL_FAILURE else "status"
            event = {"kind": kind, "id": f"ci-{run['id']}-{run['run_attempt']}", "url": run["html_url"],
                     "run": run["id"], "attempt": run["run_attempt"], "workflow": run["name"]}
    return (pr, ticket, event) if event else None
