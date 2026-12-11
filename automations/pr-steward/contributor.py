"""Review a contributor's public diff and publish one advisory review at its verified head."""

import hashlib
import json
import os

from events import AUTHOR, BASE, PROJECT_DIR, destination
from github_io import GitHub
from project import write_prompt
from review import (
    conversation, discussion_digest, external_review_in_progress, has_verified_artifact, marker,
    ready_checks, review_state, safe_text, was_sent,
)


def receipt(ticket):
    return marker(f"contributor-review-{ticket['base_ref']}-{ticket['head']}")


def eval_receipt_key(ticket):
    state = [os.environ.get("GITHUB_SHA"), BASE, ticket["number"], ticket["head"], ticket["base_ref"]]
    return "steward-contributor-eval-" + hashlib.sha256(json.dumps(state).encode()).hexdigest()


def clean_receipt_key(ticket):
    state = [os.environ.get("GITHUB_SHA"), BASE, ticket["number"], ticket["head"], ticket["base"],
             ticket["base_ref"], ticket["discussion"]]
    return "steward-contributor-clean-" + hashlib.sha256(json.dumps(state).encode()).hexdigest()


def has_receipt(name):
    return has_verified_artifact(name, client_cls=GitHub)


def can_announce(api, ticket, state, threads, comments):
    return (not threads and not external_review_in_progress(api, ticket["head"], comments)
            and ready_checks(api, ticket, state))


def needs_review(api, ticket, new_diff, *, review_completed=False):
    number = ticket["number"]
    if was_sent(api.list(f"pulls/{number}/reviews?per_page=100"), receipt(ticket)):
        return False
    comments = api.list(f"issues/{number}/comments?per_page=100")
    if external_review_in_progress(api, ticket["head"], comments):
        print(f"PR #{number} has an external review in progress; deferring contributor review.")
        return False
    if (new_diff or review_completed) and not has_receipt(eval_receipt_key(ticket)):
        return True
    state, threads = review_state(api, ticket)
    return can_announce(api, ticket, state, threads, comments)


def live_pr(api, number, head):
    pr = api.get(f"pulls/{number}")
    ticket = destination(pr, contributors=True)
    if not ticket or pr["user"]["login"] == AUTHOR or ticket["number"] != number or ticket["head"] != head:
        return None
    return pr, ticket


def context(api, ticket):
    number = ticket["number"]
    reviews = api.list(f"pulls/{number}/reviews?per_page=100")
    if was_sent(reviews, receipt(ticket)):
        return None
    state, threads = review_state(api, ticket)
    if not state or state["isDraft"]:
        return None
    comments = api.list(f"issues/{number}/comments?per_page=100")
    inline = api.list(f"pulls/{number}/comments?per_page=100")
    discussion = conversation(comments, reviews, inline)
    return state, threads, comments, discussion


def linked_issues(api, number):
    query = """query($owner:String!,$repo:String!,$n:Int!,$after:String) {
      repository(owner:$owner,name:$repo) { pullRequest(number:$n) {
        closingIssuesReferences(first:50,after:$after) { pageInfo {hasNextPage endCursor}
          nodes { url title body repository {isPrivate} comments(last:10) {nodes {body}} }
        }
      } }
    }"""
    owner, repo = api.repo.split("/")
    result, cursor = [], None
    while True:
        data = api.graphql(query, owner=owner, repo=repo, n=number, after=cursor)
        issues = data["repository"]["pullRequest"]["closingIssuesReferences"]
        result.extend(i for i in issues["nodes"] if not i["repository"]["isPrivate"])
        if not issues["pageInfo"]["hasNextPage"]:
            return result
        cursor = issues["pageInfo"]["endCursor"]


def prepare(api, number, head, folder):
    current = live_pr(api, number, head)
    if not current:
        return False
    pr, ticket = current
    snapshot = context(api, ticket)
    if not snapshot:
        return False
    state, threads, comments, discussion = snapshot
    if external_review_in_progress(api, head, comments):
        print(f"PR #{number} has an external review in progress; deferring contributor assessment.")
        return False
    ticket["discussion"] = discussion_digest(threads, [pr["title"], pr["body"], *discussion])
    if has_receipt(eval_receipt_key(ticket)):
        if not can_announce(api, ticket, state, threads, comments):
            print(f"PR #{number} was already assessed at {head[:10]}; waiting for review threads and checks.")
            return False
        if not threads and has_receipt(clean_receipt_key(ticket)):
            for name, data in (("ticket", ticket), ("plan", {"verdict": "clean", "text": ""})):
                (folder / f"{name}.json").write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
            print(f"Reusing verified clean assessment for PR #{number} at {head[:10]}.")
            return "publish"
    base = ticket["base"]
    comparison = api.get(f"compare/{base}...{head}?per_page=1")
    ticket["merge_base"] = comparison["merge_base_commit"]["sha"]
    evidence = {"head": head, "merge_base": ticket["merge_base"], "title": pr["title"],
                "description": pr["body"] or "", "linked_issues": linked_issues(api, number),
                "unresolved_threads": threads, "conversation_and_reviews": discussion}
    for name, data in (("ticket", ticket), ("review", evidence)):
        (folder / f"{name}.json").write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    write_prompt(PROJECT_DIR, "contributor-review.md", folder / "prompt.md")
    return "assess"


def publish(api, number, head, folder, *, emit=None):
    """Return False when a concurrent update requires a fresh assessment."""
    expected = json.loads((folder / "ticket.json").read_text())
    plan = json.loads((folder / "plan.json").read_text())
    current = live_pr(api, number, head)
    if not current:
        return True
    pr, ticket = current
    if any(expected[k] != v for k, v in ticket.items()):
        print("PR metadata changed during contributor assessment; retrying.")
        return False
    snapshot = context(api, ticket)
    if not snapshot:
        return True
    state, threads, comments, discussion = snapshot
    if discussion_digest(threads, [pr["title"], pr["body"], *discussion]) != expected["discussion"]:
        print("PR discussion changed during contributor assessment; retrying.")
        return False
    verdict = plan["verdict"]
    if verdict == "findings":
        body = safe_text(plan)
    elif verdict == "already_reported" and plan["text"] == "":
        print("Outstanding findings are already in the PR discussion.")
        if emit:
            emit("eval_receipt", eval_receipt_key(expected))
        return True
    elif verdict == "clean" and plan["text"] == "":
        if not can_announce(api, ticket, state, threads, comments):
            print("No findings. Waiting for the PR's review threads and required checks.")
            if emit:
                emit("eval_receipt", eval_receipt_key(expected))
                if not threads:
                    emit("clean_receipt", clean_receipt_key(expected))
            return True
        body = "Ready for a maintainer's final review."
    else:
        raise ValueError("Missing or incomplete contributor assessment")
    fresh = live_pr(api, number, head)
    if not fresh or fresh[1] != ticket or any(fresh[0][k] != pr[k] for k in ("title", "body")):
        print("PR changed right before contributor publication; retrying.")
        return False
    body += f"\n\n_AI review by PR Steward at `{head[:10]}`._\n\n{receipt(ticket)}"
    api.post(f"pulls/{number}/reviews", {"event": "COMMENT", "commit_id": head, "body": body})
    return True
