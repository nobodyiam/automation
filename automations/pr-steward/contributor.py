"""Review a contributor's public diff and publish one advisory review at its verified head."""

import json

from events import AUTHOR, PROJECT_DIR, destination
from project import write_prompt
from review import (
    conversation, discussion_digest, marker, ready_checks, review_in_progress, review_state,
    safe_text, was_sent,
)


def receipt(ticket):
    return marker(f"contributor-review-{ticket['base_ref']}-{ticket['head']}")


def can_announce(api, ticket, state, threads, comments):
    return (not threads and not review_in_progress(ticket["head"], comments)
            and ready_checks(api, ticket, state))


def needs_review(api, ticket, new_diff):
    number = ticket["number"]
    if was_sent(api.list(f"pulls/{number}/reviews?per_page=100"), receipt(ticket)):
        return False
    if new_diff:
        return True
    state, threads = review_state(api, ticket)
    return can_announce(api, ticket, state, threads, api.list(f"issues/{number}/comments?per_page=100"))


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
    _, threads, _, discussion = snapshot
    base = ticket["base"]
    comparison = api.get(f"compare/{base}...{head}?per_page=1")
    ticket["merge_base"] = comparison["merge_base_commit"]["sha"]
    ticket["discussion"] = discussion_digest(threads, [pr["title"], pr["body"], *discussion])
    evidence = {"head": head, "merge_base": ticket["merge_base"], "title": pr["title"],
                "description": pr["body"] or "", "linked_issues": linked_issues(api, number),
                "unresolved_threads": threads, "conversation_and_reviews": discussion}
    for name, data in (("ticket", ticket), ("review", evidence)):
        (folder / f"{name}.json").write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    write_prompt(PROJECT_DIR, "contributor-review.md", folder / "prompt.md")
    return True


def publish(api, number, head, folder):
    """Return False when a concurrent update requires a fresh assessment."""
    expected = json.loads((folder / "ticket.json").read_text())
    plan = json.loads((folder / "plan.json").read_text())
    current = live_pr(api, number, head)
    if not current:
        return True
    pr, ticket = current
    if any(expected[k] != v for k, v in ticket.items()):
        return False
    snapshot = context(api, ticket)
    if not snapshot:
        return True
    state, threads, comments, discussion = snapshot
    if discussion_digest(threads, [pr["title"], pr["body"], *discussion]) != expected["discussion"]:
        return False
    verdict = plan["verdict"]
    if verdict == "findings":
        body = safe_text(plan)
    elif verdict == "already_reported" and plan["text"] == "":
        print("Outstanding findings are already in the PR discussion.")
        return True
    elif verdict == "clean" and plan["text"] == "":
        if not can_announce(api, ticket, state, threads, comments):
            print("No findings. Waiting for the PR's review threads and required checks.")
            return True
        body = "Ready for a maintainer's final review."
    else:
        raise ValueError("Missing or incomplete contributor assessment")
    fresh = live_pr(api, number, head)
    if not fresh or fresh[1] != ticket or any(fresh[0][k] != pr[k] for k in ("title", "body")):
        return False
    body += f"\n\n_AI review by PR Steward at `{head[:10]}`._\n\n{receipt(ticket)}"
    api.post(f"pulls/{number}/reviews", {"event": "COMMENT", "commit_id": head, "body": body})
    return True
