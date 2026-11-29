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

"""Build the review context and validate an exact-text edit against the current blobs."""

import hashlib
import json
import re
import subprocess

from events import AUTHOR, BOTS, POLICY, TERMINAL_FAILURE, our_comment
from github_io import query_string


THREADS = """query($owner:String!,$repo:String!,$n:Int!,$after:String) {
  repository(owner:$owner,name:$repo) { pullRequest(number:$n) {
    headRefOid isDraft reviewDecision mergeable
    reviewThreads(first:100,after:$after) {
      pageInfo {hasNextPage endCursor}
      nodes { id isResolved isOutdated path
        first:comments(first:1) { nodes { databaseId body author {login} } }
        last:comments(last:3) { nodes { body author {login} } }
      }
    }
  } }
}"""
QUEUE_CHECKS = set(POLICY["required_checks"])


def review_state(api, ticket):
    owner, repo = api.repo.split("/")
    cursor, unresolved = None, []
    while True:
        data = api.graphql(THREADS, owner=owner, repo=repo, n=ticket["number"], after=cursor)
        pr = data["repository"]["pullRequest"]
        if pr["headRefOid"] != ticket["head"]:
            return None, []
        threads = pr["reviewThreads"]
        for t in threads["nodes"]:
            if t["isResolved"] or not t["first"]["nodes"]:
                continue
            first = t["first"]["nodes"][0]
            unresolved.append({
                "id": first["databaseId"], "node_id": t["id"], "path": t["path"], "outdated": t["isOutdated"],
                "author": (first["author"] or {}).get("login"), "body": first["body"][:3000],
                "last": [c["body"][:1000] for c in t["last"]["nodes"]],
            })
        if not threads["pageInfo"]["hasNextPage"]:
            return pr, unresolved
        cursor = threads["pageInfo"]["endCursor"]


def ready_checks(api, ticket, state):
    if (not state or state["isDraft"] or state["mergeable"] != "MERGEABLE"
            or state["reviewDecision"] == "CHANGES_REQUESTED"):
        return False
    cmd = ["gh", "pr", "view", str(ticket["number"]), "--repo", api.repo,
           "--json", "headRefOid,statusCheckRollup"]
    data = json.loads(subprocess.check_output(cmd, timeout=60))
    if data["headRefOid"] != ticket["head"]:
        return False
    checks = {}
    for item in data["statusCheckRollup"]:
        name = item.get("name") or item.get("context")
        value = (item.get("conclusion") or item.get("state") or item.get("status") or "").upper()
        checks.setdefault(name, set()).add(value)
    # The public branch summary exposes required check names with Contents read.
    # The GraphQL branchProtectionRule field requires separate privileges.
    branch = api.get("branches/" + query_string(ticket["base_ref"]))
    if branch["commit"]["sha"] != ticket["base"]:
        return False
    protection = branch.get("protection") or {}
    contexts = (protection.get("required_status_checks") or {}).get("contexts")
    if branch["protected"] and not isinstance(contexts, list):
        return False
    required = QUEUE_CHECKS.union(contexts or [])
    return (all(checks.get(name) == {"SUCCESS"} for name in required)
            and all(values <= {"SUCCESS", "NEUTRAL", "SKIPPED"} for values in checks.values()))


def conversation(comments, reviews, inline):
    items = []
    # REST also retains answers to older threads after their resolution.
    answers = [c for c in inline if c.get("in_reply_to_id") and c["user"].get("type") == "User"]
    for item in comments + reviews + answers:
        body = (item.get("body") or "").strip()
        author = item["user"]["login"]
        if not body or item.get("state") == "DISMISSED":
            continue
        if our_comment(item) and body.startswith(f"@{AUTHOR} Ready for a maintainer's final review"):
            continue
        if author == "chatgpt-codex-connector[bot]" and body.startswith(
                ("<!-- codex-pull-request-review-summary", "<!-- codex-review-receipt:")):
            continue
        if author == "coderabbitai[bot]" and "<!-- review_stack_entry_start -->" in body and "state" not in item:
            continue
        items.append({"author": author, "steward": our_comment(item), "author_type": item["user"].get("type"),
                      "id": item.get("id"), "state": item.get("state"), "thread": item.get("in_reply_to_id"),
                      "at": max(item.get(k) or "" for k in ("submitted_at", "created_at", "updated_at")),
                      "association": item.get("author_association"), "body": body[:5000],
                      "digest": hashlib.sha256(body.encode()).hexdigest()})
    return sorted(items, key=lambda x: (x["at"], x["id"] or 0))


def decision_tag(head, discussion):
    # Compare the replies themselves. Two edits can share a timestamp and
    # standalone review bodies do not always have an edit timestamp.
    responses = [(item["id"], item["digest"]) for item in discussion if item["author"] == AUTHOR
                 or item["author_type"] == "User" and item["association"] in {"MEMBER", "OWNER", "COLLABORATOR"}]
    digest = hashlib.sha256(json.dumps(responses).encode()).hexdigest()
    return f"<!-- steward-decision {head} {digest} -->"


def awaiting_decision(items, head):
    tag = decision_tag(head, items)
    return any(item["steward"] and tag in item["body"] for item in items)


def discussion_digest(threads, discussion):
    return hashlib.sha256(json.dumps([threads, discussion], sort_keys=True).encode()).hexdigest()


def thread_fix_tag(head):
    return f"<!-- steward-thread-fix {head} -->"


def inline_digest(inline, head):
    # Publication adds its own replies. All other inline edits, including
    # changes to older comments outside the GraphQL preview, invalidate the plan.
    rows = [(c.get("id"), c.get("in_reply_to_id"), c["user"]["login"], c["body"]) for c in inline
            if not (our_comment(c) and thread_fix_tag(head) in c["body"])]
    return hashlib.sha256(json.dumps(rows).encode()).hexdigest()


def ready_receipt(head, discussion, inline=()):
    decisions = [item["id"] for item in discussion if item["steward"]
                 and f"<!-- steward-decision {head} " in item["body"]]
    key = f"ready-notice-{head}-{decisions[-1] if decisions else 0}"
    closed = sorted({c["in_reply_to_id"] for c in inline if c.get("in_reply_to_id")
                     and our_comment(c) and thread_fix_tag(head) in c["body"]})
    return marker(key + ("-threads-" + ",".join(map(str, closed)) if closed else ""))


def codex_review(head, comments):
    for item in comments:
        if item["user"]["login"] != "chatgpt-codex-connector[bot]":
            continue
        match = re.search(r"<!-- codex-review-state:v1 (.*?) -->", item["body"])
        if match:
            try:
                review = json.loads(match[1])["code_review"]
            except (KeyError, TypeError, ValueError):
                continue
            if review.get("commit_sha") == head:
                return review
    return {}


def review_in_progress(head, comments):
    if codex_review(head, comments).get("status") in {"queued", "pending", "running", "in_progress"}:
        return True
    for item in comments:
        if item["user"]["login"] == "coderabbitai[bot]":
            progress = re.search(r"<!-- This is an auto-generated comment: review in progress by coderabbit.ai -->(.*?)"
                                 r"<!-- end of auto-generated comment: review in progress by coderabbit.ai -->",
                                 item["body"], re.DOTALL)
            if progress and head in progress.group(1):
                return True
    return False


def existing_clean_review(ticket, comments, reviews):
    result = codex_review(ticket["head"], comments)
    if result.get("status") == "completed" and result.get("has_unresolved_findings") is False:
        return True
    return any(r.get("commit_id") == ticket["head"] and r["state"] == "APPROVED"
               and r["user"]["type"] == "User" and r["user"]["login"] != AUTHOR for r in reviews)


def ci_evidence(api, event):
    path = f"actions/runs/{event['run']}/attempts/{event['attempt']}/jobs?per_page=100"
    # A run attempt is immutable. Collect the failed steps and log tails as data.
    jobs = api.get(path)["jobs"]
    evidence = []
    for job in jobs:
        if job["conclusion"] not in TERMINAL_FAILURE:
            continue
        steps = [s["name"] for s in job.get("steps", []) if s.get("conclusion") in TERMINAL_FAILURE]
        result = subprocess.run(["gh", "run", "view", str(event["run"]), "--repo", api.repo,
                                 "--attempt", str(event["attempt"]), "--job", str(job["id"]),
                                 "--log-failed"], capture_output=True, timeout=90)
        log = result.stdout.decode(errors="replace")
        evidence.append({"job": job["name"], "steps": steps, "log": log[-7000:]})
        if len(evidence) == 3:
            break
    return evidence


def safe_text(plan):
    text = plan["text"].strip()
    if (len(text) > 1800 or not text or "<!--" in text
            or re.search(r"[\x00-\x08\x0b-\x1f\x7f]|!\[|<[^>]+>|^\s*/\w", text, re.MULTILINE)):
        raise ValueError("Expected a short, plain-language response")
    return text.replace("@", "@\u200b")


def marker(key):
    return f"<!-- {POLICY['receipt_prefix']}:" + hashlib.sha256(key.encode()).hexdigest()[:24] + " -->"


def was_sent(items, receipt):
    return any(our_comment(c) and receipt in c["body"] for c in items)


def trusted_reviewer(event):
    return (event["kind"] in {"pull_request_review", "pull_request_review_comment"}
            or event.get("verified_editor") or event.get("author") in BOTS or event.get("author") == AUTHOR
            or event.get("association") in {"OWNER", "MEMBER", "COLLABORATOR", "CONTRIBUTOR"})
