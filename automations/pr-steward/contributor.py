"""Review a contributor's public diff and publish one advisory review at its verified head."""

import hashlib
import json
import os
import re
import subprocess

from events import AUTHOR, BASE, CONTROLLER, PROJECT_DIR, destination, our_comment
from github_io import GitHub
from project import write_prompt
from review import (
    MAX_RESPONSE_LENGTH, assessment_out_of_quota, conversation, discussion_digest, external_review_in_progress,
    has_verified_artifact, marker, ready_checks, review_state, safe_text, verified_artifact_created_at,
    was_sent,
)


def receipt(ticket):
    return marker(f"contributor-review-{ticket['base_ref']}-{ticket['head']}")


def round_receipt_key(number):
    # A new commit, deployment or base branch must not reset the PR's allowance.
    key = hashlib.sha256(f"{BASE}#{number}".encode()).hexdigest()
    return f"steward-contributor-round-{key}"


def _round_run_ids(controller, name):
    branch = os.environ["CONTROLLER_DEFAULT_BRANCH"]
    page = 1
    seen = set()
    while True:
        artifacts = controller.get(f"actions/artifacts?name={name}&per_page=100&page={page}")["artifacts"]
        for artifact in artifacts:
            run = artifact.get("workflow_run") or {}
            if (artifact["expired"] or artifact["name"] != name or run.get("head_branch") != branch
                    or str(run.get("head_repository_id")) != os.environ["GITHUB_REPOSITORY_ID"]
                    or run["id"] in seen):
                continue
            seen.add(run["id"])
            yield run["id"]
        if len(artifacts) < 100:
            return
        page += 1


def next_round(number):
    """Check inside the per-PR queue. The assess job records the round just before Codex."""
    raw = os.environ.get("PR_STEWARD_CONTRIBUTOR_MAX_ROUNDS", "").strip() or "5"
    if not re.fullmatch(r"[0-9]+", raw):
        print("::warning::Invalid PR_STEWARD_CONTRIBUTOR_MAX_ROUNDS. Skipping contributor assessment.")
        return None
    limit = int(raw)
    if not limit:
        print(f"Contributor assessments disabled for PR #{number}.")
        return None

    name = round_receipt_key(number)
    controller = GitHub(CONTROLLER, os.environ["RECEIPT_READ_TOKEN"])
    used = 0
    quota_runs = None
    # Let receipt lookup failures stop preparation rather than assuming an empty history.
    for run_id in _round_run_ids(controller, name):
        origin = controller.get(f"actions/runs/{run_id}")
        if (origin["event"] != "workflow_dispatch"
                or origin["path"].split("@")[0] != ".github/workflows/pr-steward.yml"):
            continue
        if origin["conclusion"] == "failure" and origin.get("run_attempt", 0) > 0:
            if quota_runs is None:
                quota_runs = set(_round_run_ids(controller, name + "-quota"))
            # Older runs have no quota receipt. Manual reruns share an ID, so
            # a quota failure must not erase an earlier chargeable attempt.
            attempts = origin["run_attempt"]
            if ((attempts == 1 and run_id in quota_runs)
                    or all(assessment_out_of_quota(controller, run_id, n) for n in range(1, attempts + 1))):
                print(f"Excluding run {run_id} from the review limit due to API quota exhaustion.")
                continue
        used += 1
        if used >= limit:
            print(f"PR #{number} reached its {limit}-round contributor review limit. Skipping Codex.")
            return None
    print(f"PR #{number} contributor review round {used + 1} of {limit}.")
    return name


def defer_receipt_key(ticket):
    state = [os.environ.get("GITHUB_SHA"), BASE, ticket["number"], ticket["head"]]
    return "steward-contributor-defer-" + hashlib.sha256(json.dumps(state).encode()).hexdigest()


def rearm_receipt_key(ticket):
    state = [os.environ.get("GITHUB_SHA"), BASE, ticket["number"], ticket["head"]]
    return "steward-contributor-rearm-" + hashlib.sha256(json.dumps(state).encode()).hexdigest()


def _notify_defer(on_defer, ticket, first_seen):
    if on_defer is not None:
        on_defer(ticket, first_seen)


def eval_receipt_key(ticket):
    state = [os.environ.get("GITHUB_SHA"), BASE, ticket["number"], ticket["head"], ticket["base_ref"]]
    return "steward-contributor-eval-" + hashlib.sha256(json.dumps(state).encode()).hexdigest()


def issues_digest(issues):
    return hashlib.sha256(json.dumps(issues, sort_keys=True).encode()).hexdigest()


def _verdict_receipt_key(kind, ticket):
    state = [os.environ.get("GITHUB_SHA"), BASE, ticket["number"], ticket["head"], ticket["base"],
             ticket["base_ref"], ticket["discussion"], ticket["issues"]]
    return f"steward-contributor-{kind}-" + hashlib.sha256(json.dumps(state).encode()).hexdigest()


def clean_receipt_key(ticket):
    return _verdict_receipt_key("clean", ticket)


def reported_receipt_key(ticket):
    return _verdict_receipt_key("reported", ticket)


def has_receipt(name):
    return has_verified_artifact(name, client_cls=GitHub)


def defer_started_at(ticket):
    return verified_artifact_created_at(defer_receipt_key(ticket), client_cls=GitHub)


def can_announce(api, ticket, state, threads, comments, *, first_seen=None):
    return (not threads
            and not external_review_in_progress(api, ticket["head"], comments, first_seen=first_seen)
            and ready_checks(api, ticket, state))


def review_history(comments, reviews, inline, threads):
    """Enrich open threads in place and keep resolved Steward findings for deduplication."""
    discussion = conversation(comments, reviews, inline)
    open_threads = {thread["id"]: thread for thread in threads}
    for item in inline:
        if not our_comment(item) or item.get("in_reply_to_id"):
            continue
        if item["id"] in open_threads:
            # The hunk ends at the original review location.
            open_threads[item["id"]].update(
                line=item.get("line"), original_line=item.get("original_line"), side=item.get("side"),
                diff_hunk=(item.get("diff_hunk") or "")[-1500:],
            )
        else:
            discussion.append({
                "steward": True, "id": item["id"], "resolved": True, "path": item["path"],
                "original_line": item.get("original_line"), "side": item.get("side"),
                "body": item["body"][:MAX_RESPONSE_LENGTH],
            })
    return discussion


def needs_review(api, ticket, new_diff, *, review_completed=False, on_defer=None):
    number = ticket["number"]
    reviews = api.list(f"pulls/{number}/reviews?per_page=100")
    if was_sent(reviews, receipt(ticket)):
        return False
    comments = api.list(f"issues/{number}/comments?per_page=100")
    first_seen = defer_started_at(ticket)
    evaluated = has_receipt(eval_receipt_key(ticket))
    if (new_diff or review_completed or first_seen is not None) and not evaluated:
        if external_review_in_progress(api, ticket["head"], comments, first_seen=first_seen):
            print(f"PR #{number} has an external review in progress; deferring contributor review.")
            _notify_defer(on_defer, ticket, first_seen)
            return False
        return True
    state, threads = review_state(api, ticket)
    if threads or not ready_checks(api, ticket, state):
        return False
    if external_review_in_progress(api, ticket["head"], comments, first_seen=first_seen):
        print(f"PR #{number} has an external review in progress; deferring contributor announcement.")
        _notify_defer(on_defer, ticket, first_seen)
        return False
    if evaluated:
        pr = api.get(f"pulls/{number}")
        inline = api.list(f"pulls/{number}/comments?per_page=100")
        discussion = review_history(comments, reviews, inline, threads)
        candidate = {
            **ticket,
            "discussion": discussion_digest(threads, [pr["title"], pr["body"], *discussion]),
            "issues": issues_digest(linked_issues(api, number)),
        }
        if has_receipt(reported_receipt_key(candidate)):
            print(f"PR #{number} already has reported findings at {ticket['head'][:10]}; staying silent.")
            return False
    return True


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
    discussion = review_history(comments, reviews, inline, threads)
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


def prepare(api, number, head, folder, *, on_defer=None):
    current = live_pr(api, number, head)
    if not current:
        return False
    pr, ticket = current
    snapshot = context(api, ticket)
    if not snapshot:
        return False
    state, threads, comments, discussion = snapshot
    first_seen = defer_started_at(ticket)
    if external_review_in_progress(api, head, comments, first_seen=first_seen):
        print(f"PR #{number} has an external review in progress; deferring contributor assessment.")
        _notify_defer(on_defer, ticket, first_seen)
        return False
    issues = linked_issues(api, number)
    ticket["discussion"] = discussion_digest(threads, [pr["title"], pr["body"], *discussion])
    ticket["issues"] = issues_digest(issues)
    if has_receipt(eval_receipt_key(ticket)):
        if has_receipt(reported_receipt_key(ticket)):
            print(f"PR #{number} already has reported findings at {head[:10]}; staying silent.")
            return False
        if not can_announce(api, ticket, state, threads, comments, first_seen=first_seen):
            print(f"PR #{number} was already assessed at {head[:10]}; waiting for review threads and checks.")
            return False
        if not threads and has_receipt(clean_receipt_key(ticket)):
            plan = {"verdict": "clean", "text": "", "findings": []}
            for name, data in (("ticket", ticket), ("plan", plan)):
                (folder / f"{name}.json").write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
            print(f"Reusing verified clean assessment for PR #{number} at {head[:10]}.")
            return "publish"
    base = ticket["base"]
    comparison = api.get(f"compare/{base}...{head}?per_page=1")
    ticket["merge_base"] = comparison["merge_base_commit"]["sha"]
    evidence = {"head": head, "merge_base": ticket["merge_base"], "title": pr["title"],
                "description": pr["body"] or "", "linked_issues": issues,
                "unresolved_threads": threads, "conversation_and_reviews": discussion}
    for name, data in (("ticket", ticket), ("review", evidence)):
        (folder / f"{name}.json").write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    write_prompt(PROJECT_DIR, "contributor-review.md", folder / "prompt.md")
    return "assess"


def diff_lines(patch):
    """Yield GitHub review coordinates for lines actually present in a file patch."""
    old = new = None
    for row in patch.split("\n"):
        if row.startswith("@@"):
            header = re.match(r"@@ -(\d+)(?:,\d+)? \+(\d+)(?:,\d+)? @@", row)
            if not header:
                return
            old, new = map(int, header.groups())
        elif old is None or row.startswith("\\"):
            continue
        elif row.startswith("-"):
            yield "LEFT", old
            old += 1
        elif row.startswith(("+", " ")):
            yield "RIGHT", new
            new += 1
            if row.startswith(" "):
                old += 1


def review_content(plan, files):
    """Keep general findings and unverifiable locations in the review body."""
    findings = plan.get("findings", [])
    if not findings:
        return safe_text(plan), []

    paths = {finding["path"] for finding in findings}
    locations = {
        file["filename"]: set(diff_lines(file.get("patch") or ""))
        for file in files if file["filename"] in paths
    }
    comments = []
    paragraphs = [("", safe_text(plan))] if plan["text"].strip() else []
    for finding in findings:
        text = safe_text(finding)
        path, line, side = finding["path"], finding["line"], finding["side"]
        valid_line = type(line) is int and line > 0
        if valid_line and (side, line) in locations.get(path, ()):
            comments.append({"path": path, "line": line, "side": side, "body": text})
            continue
        # A filename can contain Markdown, mentions or even newlines.
        label = ""
        if valid_line and re.fullmatch(r"[\w./ -]+", path):
            label = f"`{path}:{line}` " + ("(LEFT) " if side == "LEFT" else "")
        paragraphs.append((label, text))

    # Reserve room for every finding and separator before adding optional labels.
    remaining = MAX_RESPONSE_LENGTH - sum(len(c["body"]) for c in comments)
    remaining -= len("\n\n".join(text for _, text in paragraphs))
    if remaining < 0:
        raise ValueError("Contributor review exceeds the combined text limit")
    body = []
    for label, text in paragraphs:
        if len(label) <= remaining:
            text = label + text
            remaining -= len(label)
        body.append(text)
    return "\n\n".join(body), comments


def publish(api, number, head, folder, *, emit=None, on_defer=None):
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
    verdict = plan["verdict"]
    if verdict != "findings" and plan.get("findings"):
        raise ValueError("Unexpected findings for contributor verdict")
    # Read the potentially paginated diff before rechecking receipts and discussion.
    files = []
    if plan.get("findings"):
        try:
            files = api.list(f"pulls/{number}/files?per_page=100")
        except subprocess.TimeoutExpired:
            print(f"PR #{number} file listing timed out. Keeping findings in the review summary.")
    snapshot = context(api, ticket)
    if not snapshot:
        return True
    state, threads, comments, discussion = snapshot
    if discussion_digest(threads, [pr["title"], pr["body"], *discussion]) != expected["discussion"]:
        print("PR discussion changed during contributor assessment; retrying.")
        return False
    if "issues" in expected and issues_digest(linked_issues(api, number)) != expected["issues"]:
        print("Linked issues changed during contributor assessment; retrying.")
        return False
    inline = []
    if verdict == "findings":
        body, inline = review_content(plan, files)
    elif verdict == "already_reported" and plan["text"] == "":
        print("Outstanding findings are already in the PR discussion.")
        if emit:
            emit("eval_receipt", eval_receipt_key(expected))
            emit("reported_receipt", reported_receipt_key(expected))
        return True
    elif verdict == "clean" and plan["text"] == "":
        first_seen = defer_started_at(ticket)
        in_progress = external_review_in_progress(api, ticket["head"], comments, first_seen=first_seen)
        checks_ready = not threads and ready_checks(api, ticket, state)
        if in_progress or not checks_ready:
            print("No findings. Waiting for the PR's review threads and required checks.")
            if emit:
                emit("eval_receipt", eval_receipt_key(expected))
                if not threads:
                    emit("clean_receipt", clean_receipt_key(expected))
            if in_progress and checks_ready:
                print(f"PR #{number} has an external review in progress at publication; scheduling recheck.")
                _notify_defer(on_defer, ticket, first_seen)
            return True
        body = "Ready for a maintainer's final review."
    else:
        raise ValueError("Missing or incomplete contributor assessment")
    fresh = live_pr(api, number, head)
    if not fresh or fresh[1] != ticket or any(fresh[0][k] != pr[k] for k in ("title", "body")):
        print("PR changed right before contributor publication; retrying.")
        return False
    footer = f"_AI review by PR Steward at `{head[:10]}`._\n\n{receipt(ticket)}"
    payload = {"event": "COMMENT", "commit_id": head, "body": f"{body}\n\n{footer}" if body else footer}
    if inline:
        payload["comments"] = inline
    api.post(f"pulls/{number}/reviews", payload)
    return True
