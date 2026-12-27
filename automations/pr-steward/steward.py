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

"""Assess one GitHub event and publish only a result verified against the live PR."""

import hashlib
import json
import math
import os
from pathlib import Path
import re
import subprocess
import sys
import time
import uuid

import contributor
from events import AUTHOR, BASE, CONTROLLER, FORK, PROJECT_DIR, destination, identify
from github_io import GitHub, InvalidReplacement, UnpublishableEdit, fetch_evidence, push_fork, verify_fork_key
from project import dispatch_input, write_prompt
from review import (
    RECHECK_BUFFER_SECONDS, RECHECK_DELAY_SECONDS, assessment_out_of_quota, awaiting_decision, ci_evidence, conversation,
    decision_tag, defer_remaining_seconds, discussion_digest, existing_clean_review,
    external_review_completed, has_verified_artifact, inline_digest, marker, ready_checks,
    ready_receipt, review_in_progress, review_state, safe_text, thread_fix_tag, trusted_reviewer,
    was_sent,
)


def save(path, data):
    path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")


def read(path):
    return json.loads(path.read_text(encoding="utf-8"))


def output(name, value):
    with open(os.environ["GITHUB_OUTPUT"], "a", encoding="utf-8") as stream:
        print(f"{name}={value}", file=stream)


def simple(action, text=""):
    return {"action": action, "text": text, "subject": "", "edits": []}


def load_run(api):
    payload = read(Path(os.environ["GITHUB_EVENT_PATH"]))
    source, pointer, final_only, attempt = dispatch_input(payload, CONTROLLER, os.environ["GITHUB_REF"])
    if source != BASE:
        raise ValueError("Dispatch does not belong to this project")
    fork = api.request(f"repos/{FORK}")
    if (fork["full_name"] != FORK or not fork["fork"] or (fork.get("parent") or {}).get("full_name") != BASE):
        raise ValueError("The configured feature fork does not belong to the upstream repository")
    if pointer is None:
        return None, final_only, attempt
    run = {"webhook": pointer} if isinstance(pointer, dict) else api.get("actions/runs/" + pointer)
    return run, final_only, attempt


def dispatch(run, final_only, attempt):
    receiver = GitHub(CONTROLLER, os.environ["CONTROLLER_ACTIONS_TOKEN"])
    pointer = ({"webhook_event": json.dumps(run["webhook"])} if "webhook" in run
               else {"source_run_id": str(run["id"])})
    receiver.post("actions/workflows/pr-steward.yml/dispatches", {
        "ref": os.environ["CONTROLLER_DEFAULT_BRANCH"],
        "inputs": {"source_repository": BASE, **pointer,
                                    "final_only": str(final_only).lower(), "attempt": str(attempt)},
    })


def schedule_recheck(ticket, first_seen=None, *, folder=None, recheck=False, now=None):
    if os.environ.get("OBSERVE_ONLY") == "true":
        return
    token = os.environ.get("CONTROLLER_ACTIONS_TOKEN")
    branch = os.environ.get("CONTROLLER_DEFAULT_BRANCH")
    if not token or not branch:
        return
    if first_seen is None:
        delay = RECHECK_DELAY_SECONDS
        receipt_name = contributor.defer_receipt_key(ticket)
    else:
        if not recheck or contributor.has_receipt(contributor.rearm_receipt_key(ticket)):
            return
        remaining = defer_remaining_seconds(first_seen, now=now)
        if not remaining:
            return
        delay = math.ceil(remaining) + RECHECK_BUFFER_SECONDS
        receipt_name = contributor.rearm_receipt_key(ticket)
    GitHub(CONTROLLER, token).post("actions/workflows/pr-steward-recheck.yml/dispatches", {
        "ref": branch,
        "inputs": {
            "source_repository": BASE,
            "number": str(ticket["number"]),
            "sha": ticket["head"],
            "delay_seconds": str(delay),
            **({"reassess": "true"} if ticket.get("reassess") else {}),
        },
    })
    if folder is None and "RUNNER_TEMP" in os.environ:
        folder = Path(os.environ["RUNNER_TEMP"]) / "steward"
    if folder is not None:
        folder.mkdir(parents=True, exist_ok=True)
        save(folder / "defer.json", {"number": ticket["number"], "head": ticket["head"]})
    output("defer_receipt", receipt_name)


def run_recheck(*, sleep_fn=time.sleep):
    branch = os.environ["CONTROLLER_DEFAULT_BRANCH"]
    if os.environ.get("GITHUB_REF") != f"refs/heads/{branch}":
        raise ValueError("Expected a recheck on the controller's default branch")
    number = int(os.environ["RECHECK_PR"])
    head = os.environ["RECHECK_HEAD"]
    delay = int(os.environ.get("RECHECK_DELAY_SECONDS") or RECHECK_DELAY_SECONDS)
    if number <= 0 or not re.fullmatch(r"[0-9a-f]{40}", head) or not 0 <= delay <= RECHECK_DELAY_SECONDS + 60:
        raise ValueError("Invalid deferred recheck input")
    if delay:
        sleep_fn(delay)
    pointer = {"event": "pull_request", "delivery": str(uuid.uuid4()),
               "number": number, "sha": head, "recheck": True}
    if os.environ.get("RECHECK_REASSESS") == "true":
        pointer["reassess"] = True
    dispatch({"webhook": pointer}, False, 0)


def comments_for(api, number):
    return api.list(f"issues/{number}/comments?per_page=100")


def feedback_key(event):
    if event["kind"] == "final":
        return "final-review"
    if event["kind"] == "ci":
        return "ci-" + event["workflow"]
    if "root" in event:
        return f"thread-{event['root']}"
    return event["id"]


def previous_fixes(api, number, event):
    commits = api.list(f"pulls/{number}/commits?per_page=100")
    trailers = [c["commit"]["message"].splitlines() for c in commits]
    seen = any("Steward-event: " + event["id"] in lines for lines in trailers)
    rounds = sum("Steward-feedback: " + feedback_key(event) in lines for lines in trailers)
    return seen, rounds


def current_event(api, run):
    current = identify(api, run)
    expected = os.environ.get("VERIFIED_PR")
    if current and expected and str(current[1]["number"]) != expected:
        return None
    return current


def route(api, run, final_only, *, folder=None):
    if "webhook" in run:
        print(f"Webhook {run['webhook']['delivery']}: {run['webhook']['event']}")
    else:
        print(f"Upstream run {run['id']}: {run['event']} {run['path']} ({run['conclusion']}).")
    current = identify(api, run, contributors=True)
    if not current:
        print("No matching open PR or feedback for this project.")
        return
    pr, ticket, event = current
    if pr["user"]["login"] != AUTHOR:
        webhook = run.get("webhook", {})
        new_diff = webhook.get("event") == "pull_request"
        is_recheck = bool(webhook.get("recheck"))
        review_completed = external_review_completed(event, ticket["head"])
        if not contributor.needs_review(
            api, ticket, new_diff, review_completed=review_completed,
            on_defer=lambda deferred, first_seen: schedule_recheck(
                deferred, first_seen, folder=folder, recheck=is_recheck,
            ),
        ):
            return
        reason = "contributor review"
        output("review_head", ticket["head"])
    elif final_only or event["kind"] == "status":
        if pr["draft"]:
            print(f"PR #{ticket['number']} is a draft; no readiness check needed.")
            return
        # Public branch metadata can lag a completion. Only suppress a known
        # pending rollup at this head; unknown data still goes to the worker.
        owner, repo = BASE.split("/")
        query = """query($owner:String!,$repo:String!,$pr:Int!) {
          repository(owner:$owner,name:$repo) { pullRequest(number:$pr) {
            headRefOid mergeable commits(last:1) { nodes { commit { oid statusCheckRollup { state } } } }
          } }
        }"""
        try:
            state = api.graphql(query, owner=owner, repo=repo, pr=ticket["number"])["repository"]["pullRequest"]
            commits = state["commits"]["nodes"]
            commit = commits[0]["commit"] if commits else {}
            if (commit.get("oid") == state["headRefOid"] == ticket["head"]
                    and state["mergeable"] != "CONFLICTING"
                    and (commit.get("statusCheckRollup") or {}).get("state") in {"PENDING", "EXPECTED"}):
                print(f"PR #{ticket['number']} still has pending checks.")
                return
        except (subprocess.SubprocessError, OSError, ValueError, RuntimeError):
            print("Rollup unavailable; handing readiness to the worker.")
        reason = "readiness"
    elif event["kind"] == "ci" or trusted_reviewer(event):
        reason = event["kind"]
    else:
        return
    print(f"Selected PR #{ticket['number']} at {ticket['head']} for {reason}.")
    output("number", ticket["number"])
    output("reason", reason)


def skip_key(ticket):
    # Each receipt describes a silent assessment of this exact code and discussion.
    state = [os.environ.get("GITHUB_SHA"), BASE, ticket["number"], ticket["head"], ticket["base"],
             ticket["base_ref"], ticket["event"], ticket["discussion"], ticket["final"]]
    return "steward-skip-" + hashlib.sha256(json.dumps(state).encode()).hexdigest()


def already_skipped(ticket):
    return has_verified_artifact(skip_key(ticket), client_cls=GitHub)


def prepare_contributor(api, number, head, folder, *, on_defer, reassess=False):
    mode = contributor.prepare(api, number, head, folder, on_defer=on_defer, reassess=reassess)
    if mode == "assess":
        receipt = contributor.next_round(number)
        if not receipt:
            return
        output("round_receipt", receipt)
        output("model", "true")
    elif mode != "publish":
        return
    output("active", "true")


def prepare(api, run, final_only, folder, attempt=0):
    current = current_event(api, run)
    if not current:
        return
    pr, ticket, event = current
    number = ticket["number"]
    final = final_only or event["kind"] == "status"
    if final and pr["draft"]:
        return
    trusted = event["kind"] in {"ci", "status"} or trusted_reviewer(event)
    if not trusted:
        return
    comments = comments_for(api, number)
    review, threads = review_state(api, ticket)
    if review is None:
        return
    reviews = api.list(f"pulls/{number}/reviews?per_page=100")
    inline = api.list(f"pulls/{number}/comments?per_page=100")
    discussion = conversation(comments, reviews, inline)
    digest = discussion_digest(threads, discussion)
    plan = None
    if final:
        if awaiting_decision(discussion, ticket["head"]) or review_in_progress(ticket["head"], comments):
            plan = simple("skip")
        elif review["mergeable"] == "CONFLICTING":
            plan = simple("decision", f"The PR conflicts with {pr['base']['ref']}. Please decide how to reconcile the branches.")
        elif ((not threads and was_sent(comments, marker("ready-" + ticket["head"] + digest))
               and was_sent(comments, ready_receipt(ticket["head"], discussion, inline)))
              or not ready_checks(api, ticket, review)):
            plan = simple("skip")
        elif not threads and not discussion and existing_clean_review(ticket, comments, reviews):
            plan = simple("ready", "The required checks passed and an independent review found no outstanding findings.")
    else:
        if event["kind"] == "pull_request_review_comment":
            thread = next((t for t in threads if t["id"] == event["root"]), None)
            if thread is None:
                plan = simple("skip")
            elif was_sent(inline, marker(event["id"])):
                return
        if was_sent(comments, marker(event["id"])):
            return
        if plan is None and previous_fixes(api, number, event)[0]:
            return

    if plan and plan["action"] == "skip" and final:
        return
    ticket["discussion"] = digest
    ticket["event"] = event["id"]
    ticket["final"] = final
    if plan is None:
        if not attempt and already_skipped(ticket):
            print("An identical assessment already skipped this feedback.")
            return
        comparison = api.get(f"compare/{ticket['base']}...{ticket['head']}?per_page=1")
        ticket["merge_base"] = comparison["merge_base_commit"]["sha"]
        evidence = {"task": "final review" if final else "respond to feedback",
                    "head": ticket["head"], "merge_base": ticket["merge_base"], "title": pr["title"],
                    "description": pr["body"] or "", "feedback": None if final else event,
                    "unresolved_threads": threads, "conversation_and_reviews": discussion}
        if final and threads:
            commits = api.list(f"pulls/{number}/commits?per_page=100")
            evidence["pr_commits"] = [{"sha": c["sha"], "message": c["commit"]["message"]} for c in commits]
            ticket["review_commits"] = [c["sha"] for c in commits]
            roots = {t["id"] for t in threads}
            evidence["thread_replies"] = [{"thread": c["in_reply_to_id"], "author": c["user"]["login"], "body": c["body"]}
                                          for c in inline if c.get("in_reply_to_id") in roots]
            ticket["inline_digest"] = inline_digest(inline, ticket["head"])
        if attempt:
            evidence["reassessment"] = "Recheck the current discussion and verify each replacement has exactly one match at this head."
        if not final and event["kind"] == "ci":
            evidence["failures"] = ci_evidence(api, event)
        save(folder / "review.json", evidence)
        write_prompt(PROJECT_DIR, "prompt.md", folder / "prompt.md")
        output("model", "true")
    if plan:
        save(folder / "plan.json", plan)
    save(folder / "ticket.json", ticket)
    output("active", "true")


def note(api, number, event, text, receipt, inline=False):
    if inline:
        endpoint = f"pulls/{number}/comments/{event['root']}/replies"
        previous = api.list(f"pulls/{number}/comments?per_page=100")
    else:
        endpoint = f"issues/{number}/comments"
        previous = comments_for(api, number)
    if not was_sent(previous, receipt):
        api.post(endpoint, {"body": text + "\n\n" + receipt})


def reassess(api, run, ticket, event, final_only, attempt):
    if attempt < 2:
        dispatch(run, final_only, attempt + 1)
    else:
        note(api, ticket["number"], event, f"@{AUTHOR} The branch or discussion changed during two retries. "
             "Please confirm which feedback is still current.", marker("changed-" + event["id"]))


def fix(api, ticket, event, merge_base, plan):
    number = ticket["number"]
    seen, rounds = previous_fixes(api, number, event)
    if seen:
        return
    if rounds >= 2:
        note(api, number, event, f"@{AUTHOR} Two fixes have already addressed this feedback. Which behavior should we keep?",
             marker("rounds-" + feedback_key(event)))
        return
    title = plan["subject"]
    if not re.fullmatch(r"(?:fix|test|docs|style|refactor|ci|build|chore|perf|feat)(?:\([a-z0-9-]+\))?: [^@\r\n\x00-\x1f]{3,90}", title):
        raise ValueError("Invalid Conventional Commit subject")
    trailer = "Steward-event: " + event["id"] + "\nSteward-feedback: " + feedback_key(event)
    if destination(api.get(f"pulls/{number}")) != ticket:
        raise ValueError("PR changed during publication")
    push_fork(api, ticket, merge_base, plan["edits"], title + "\n\n" + trailer, os.environ.get("FORK_DEPLOY_KEY"))


def resolution_replies(plan, threads, expected, repo):
    allowed = set(expected.get("review_commits", []))
    replies = {}
    for fix in plan.get("thread_fixes", []):
        root, commits = fix["thread_id"], fix["commits"]
        if (root in replies or not commits or len(set(commits)) != len(commits)
                or not all(re.fullmatch(r"[0-9a-f]{40}", sha) and sha in allowed for sha in commits)):
            raise ValueError("Cannot verify the fixing commits")
        text = safe_text(fix)
        links = ", ".join(f"[{sha[:10]}](https://github.com/{repo}/commit/{sha})" for sha in commits)
        receipt = marker(f"thread-fix-{root}-" + "-".join(sorted(commits)))
        replies[root] = (f"{text}\n\n{links}\n\n{thread_fix_tag(expected['head'])}\n{receipt}", receipt)
    if replies.keys() != {t["id"] for t in threads}:
        raise ValueError("Every open thread needs verified fixing commits")
    return replies


def publish_ready(api, run, ticket, expected, plan, threads, discussion, replies):
    """Recheck before each write. Authenticated thread receipts survive interrupted runs."""
    summary = safe_text(plan)
    number, head = ticket["number"], ticket["head"]
    original = {t["id"]: t["node_id"] for t in threads}
    posted, resolved = set(), set()
    while True:
        pr = api.get(f"pulls/{number}")
        if destination(pr) != ticket or pr["draft"]:
            return False
        state, remaining = review_state(api, ticket)
        if (not state or any(original.get(t["id"]) != t["node_id"] or t["id"] in resolved for t in remaining)):
            return False
        inline = api.list(f"pulls/{number}/comments?per_page=100")
        reviews = api.list(f"pulls/{number}/reviews?per_page=100")
        comments = comments_for(api, number)
        if (conversation(comments, reviews, inline) != discussion or
                ("inline_digest" in expected and inline_digest(inline, head) != expected["inline_digest"])):
            return False
        if awaiting_decision(discussion, head) or state["reviewDecision"] == "CHANGES_REQUESTED":
            return True
        # Our inline replies can start new checks. Finish recording verified fixes,
        # then check the complete rollup again before notifying the maintainer.
        if not remaining or not (posted or resolved):
            if review_in_progress(head, comments) or not ready_checks(api, ticket, state):
                if resolved:
                    dispatch(run, True, 0)
                return True
        if not remaining:
            digest = discussion_digest([], discussion)
            text = f"@{AUTHOR} Ready for a maintainer's final review at {head[:10]}. {summary}"
            note(api, number, {}, text + "\n\n" + marker("ready-" + head + digest), ready_receipt(head, discussion, inline))
            return True
        for thread in remaining:
            root = thread["id"]
            body, receipt = replies[root]
            answers = [c for c in inline if c.get("in_reply_to_id") == root]
            if was_sent(answers, receipt):
                continue
            if root in posted:
                raise RuntimeError("GitHub has not confirmed the thread reply")
            api.post(f"pulls/{number}/comments/{root}/replies", {"body": body})
            posted.add(root)
            break
        else:
            resolver = os.environ.get("THREAD_RESOLUTION_TOKEN")
            if not resolver:
                print("Verified fixes published. Thread resolution is awaiting project permission.")
                return True
            thread = remaining[0]
            result = GitHub(api.repo, resolver).graphql("""mutation($id:ID!){resolveReviewThread(input:{threadId:$id}){
                thread{id isResolved}}}""", id=thread["node_id"])["resolveReviewThread"]["thread"]
            if result["id"] != thread["node_id"] or not result["isResolved"]:
                raise RuntimeError("GitHub has not confirmed thread resolution")
            resolved.add(thread["id"])


def publish(api, run, final_only, attempt, folder):
    expected, plan = read(folder / "ticket.json"), read(folder / "plan.json")
    current = current_event(api, run)
    if not current:
        return
    pr, ticket, event = current
    number = ticket["number"]
    final = final_only or event["kind"] == "status"
    if (number, ticket["repo"], ticket["ref"], event["id"], final) != (
            expected["number"], expected["repo"], expected["ref"], expected["event"], expected["final"]):
        return
    if any(ticket[k] != expected[k] for k in ("head", "base", "base_ref")):
        reassess(api, run, ticket, event, final_only, attempt)
        return
    if final and pr["draft"]:
        return
    if event["kind"] == "pull_request_review_comment" or plan["action"] in {"ready", "fix", "decision", "reply", "skip"}:
        state, threads = review_state(api, ticket)
        if not state:
            reassess(api, run, ticket, event, final_only, attempt)
            return
        if not final and "root" in event and not any(t["id"] == event["root"] for t in threads):
            # A maintainer can answer and resolve the thread while this job is running.
            if not pr["draft"] and ready_checks(api, ticket, state):
                dispatch(run, True, 0)
            return
        reviews = api.list(f"pulls/{number}/reviews?per_page=100")
        inline = api.list(f"pulls/{number}/comments?per_page=100")
        comments = comments_for(api, number)
        discussion = conversation(comments, reviews, inline)
        digest = discussion_digest(threads, discussion)
        if digest != expected["discussion"] and plan["action"] != "skip":
            reassess(api, run, ticket, event, final_only, attempt)
            return
    action = plan["action"]
    receipt = marker(event["id"])
    if action == "fix":
        if final:
            event = {"kind": "final", "id": "final-" + ticket["head"]}
        try:
            if ticket["ref"] in {"main", "master", pr["head"]["repo"]["default_branch"]}:
                raise UnpublishableEdit("The proposed fix would write to a primary branch of your fork. "
                                        "Please apply it yourself or move it to a feature branch.")
            fix(api, ticket, event, expected["merge_base"], plan)
            return
        except UnpublishableEdit as error:
            if isinstance(error, InvalidReplacement) and attempt == 0:
                dispatch(run, final_only, 1)
                return
            action, plan = "decision", simple("decision", str(error))
        except (ValueError, RuntimeError, OSError, subprocess.CalledProcessError):
            fresh = destination(api.get(f"pulls/{number}"))
            if fresh == ticket:
                raise
            if fresh and (fresh["repo"], fresh["ref"]) == (ticket["repo"], ticket["ref"]):
                reassess(api, run, fresh, event, final_only, attempt)
            return
    if action == "retry" and event["kind"] == "ci" and not final:
        live = api.get(f"actions/runs/{event['run']}")
        if live["run_attempt"] == event["attempt"] == 1:
            api.post(f"actions/runs/{event['run']}/rerun-failed-jobs", {})
        elif live["run_attempt"] == event["attempt"]:
            note(api, number, event, f"@{AUTHOR} The CI infrastructure still failed after a retry. " + event["url"], receipt)
        return
    if action == "ready" and final:
        try:
            replies = resolution_replies(plan, threads, expected, ticket["repo"])
        except ValueError:
            if attempt == 0:
                dispatch(run, True, 1)
            else:
                text = f"@{AUTHOR} Please confirm the fixing commits for the outstanding review threads."
                note(api, number, event, text + "\n\n" + decision_tag(ticket["head"], discussion),
                     marker("decision-" + ticket["head"] + digest))
            return
        if not publish_ready(api, run, ticket, expected, plan, threads, discussion, replies):
            reassess(api, run, ticket, event, final_only, attempt)
        return
    if action == "decision":
        key = marker("decision-" + ticket["head"] + digest) if final else receipt
        origin = event["url"] + "\n\n" if "root" in event and not final else ""
        text = f"@{AUTHOR} " + safe_text(plan) + "\n\n" + origin + decision_tag(ticket["head"], discussion)
        note(api, number, event, text, key)
    elif action == "reply" and not final and event["kind"] != "ci":
        inline = event["kind"] == "pull_request_review_comment"
        prefix = "" if inline else event["url"] + "\n\n"
        note(api, number, event, prefix + safe_text(plan), receipt, inline)
    elif action != "skip":
        raise ValueError("The proposed action does not apply to this event")
    if (not final and not pr["draft"] and action in {"reply", "skip"}
            and ready_checks(api, ticket, state)):
        # This may be the final review after CI already passed.
        dispatch(run, True, 0)
    if action == "skip" and "merge_base" in expected and expected["discussion"] == digest:
        output("skip_receipt", skip_key(expected))


def skip_quota_retry():
    if os.environ.get("FAILURE_STAGE") != "assess":
        return False
    controller = GitHub(CONTROLLER, os.environ["CONTROLLER_ACTIONS_TOKEN"])
    if not assessment_out_of_quota(controller, os.environ["GITHUB_RUN_ID"], os.environ["GITHUB_RUN_ATTEMPT"]):
        return False
    print("::warning::OpenAI API quota exceeded. Skipping automatic retry.")
    if os.environ.get("VERIFIED_HEAD"):
        (Path(os.environ["RUNNER_TEMP"]) / "quota-head.txt").write_text(os.environ["VERIFIED_HEAD"] + "\n")
        output("quota_exceeded", "true")
    return True


def recover(api, run, final_only, attempt):
    current = current_event(api, run)
    if not current:
        return
    pr, ticket, event = current
    if final_only or event["kind"] == "status":
        if not pr["draft"] and attempt == 0:
            dispatch(run, final_only, 1)
        # A failed background readiness check is visible in private Actions.
        # Subsequent review and CI events also recheck the current head.
        return
    stage = os.environ.get("FAILURE_STAGE", "process")
    receipt = marker("workflow-error-" + os.environ.get("GITHUB_SHA", "") + "-" + stage)
    if attempt == 0:
        dispatch(run, final_only, 1)
    else:
        url = f"https://github.com/{CONTROLLER}/actions/runs/{os.environ['GITHUB_RUN_ID']}"
        note(api, ticket["number"], event, f"@{AUTHOR} PR Steward's {stage} step failed twice. "
             f"See the [workflow run]({url}) for the automation error.", receipt)


if __name__ == "__main__":
    if sys.argv[1] in {"recover", "retry-contributor"} and skip_quota_retry():
        sys.exit(0)
    if sys.argv[1] == "run-recheck":
        run_recheck()
        sys.exit(0)
    api = GitHub(BASE)
    if sys.argv[1] == "verify-fork-key":
        run, _, _ = load_run(api)
        if run is not None:
            raise ValueError("Expected a fork key verification dispatch")
        verify_fork_key(api, FORK, os.environ.get("FORK_DEPLOY_KEY"))
        sys.exit(0)
    folder = Path(os.environ["RUNNER_TEMP"]) / "steward"
    folder.mkdir(exist_ok=True)
    if sys.argv[1] == "fetch-evidence":
        fetch_evidence(BASE, read(folder / "ticket.json"), folder / "source.git")
        sys.exit(0)
    if sys.argv[1] == "route":
        for attempt_number in range(2):
            try:
                run, final_only, _ = load_run(api)
                route(api, run, final_only, folder=folder)
                break
            except (subprocess.SubprocessError, OSError, RuntimeError):
                if attempt_number:
                    raise
                print("Retrying the read-only event lookup in this job.")
        sys.exit(0)
    if sys.argv[1] in {"prepare-contributor", "publish-contributor", "retry-contributor"}:
        number, head = int(os.environ["VERIFIED_PR"]), os.environ["VERIFIED_HEAD"]
        run, final_only, attempt = load_run(api)
        webhook = (run or {}).get("webhook", {})
        reassess = webhook.get("reassess", False)
        if reassess and (webhook["number"], webhook["sha"]) != (number, head):
            raise ValueError("Reassessment target changed")
        on_defer = lambda deferred, first_seen: schedule_recheck(
            deferred, first_seen, folder=folder, recheck=webhook.get("recheck", False),
        )
        if sys.argv[1] == "prepare-contributor":
            prepare_contributor(api, number, head, folder, on_defer=on_defer, reassess=reassess)
        elif sys.argv[1] == "retry-contributor" or not contributor.publish(
            api, number, head, folder, emit=output, on_defer=on_defer, reassess=reassess,
        ):
            if attempt < 1 and contributor.live_pr(api, number, head):
                dispatch(run, final_only, attempt + 1)
        sys.exit(0)
    run, final_only, attempt = load_run(api)
    if sys.argv[1] == "prepare":
        prepare(api, run, final_only, folder, attempt)
    elif sys.argv[1] == "publish":
        publish(api, run, final_only, attempt, folder)
    elif sys.argv[1] == "recover":
        recover(api, run, final_only, attempt)
    else:
        raise ValueError("Unknown command")
