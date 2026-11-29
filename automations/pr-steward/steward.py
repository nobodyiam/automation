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

import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys

from events import AUTHOR, BASE, CONTROLLER, FORK, PROJECT_DIR, destination, identify
from github_io import GitHub, InvalidReplacement, UnpublishableEdit, fetch_evidence, push_fork
from project import dispatch_input
from review import (
    awaiting_decision, ci_evidence, conversation, decision_tag, discussion_digest, existing_clean_review,
    marker, ready_checks, ready_receipt, review_in_progress, review_state, safe_text,
    trusted_reviewer, was_sent,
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
    source, run_id, final_only, attempt = dispatch_input(payload, CONTROLLER, os.environ["GITHUB_REF"])
    if source != BASE:
        raise ValueError("Dispatch does not belong to this project")
    fork = api.request(f"repos/{FORK}")
    if (fork["full_name"] != FORK or not fork["fork"] or (fork.get("parent") or {}).get("full_name") != BASE):
        raise ValueError("The configured feature fork does not belong to the upstream repository")
    return api.get("actions/runs/" + run_id), final_only, attempt


def dispatch(run, final_only, attempt):
    receiver = GitHub(CONTROLLER, os.environ["CONTROLLER_ACTIONS_TOKEN"])
    receiver.post("actions/workflows/pr-steward.yml/dispatches", {
        "ref": os.environ["CONTROLLER_DEFAULT_BRANCH"],
        "inputs": {"source_repository": BASE, "source_run_id": str(run["id"]),
                                    "final_only": str(final_only).lower(), "attempt": str(attempt)},
    })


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


def prepare(api, run, final_only, folder, attempt=0):
    current = identify(api, run)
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
        elif was_sent(comments, marker("ready-" + ticket["head"] + digest)) or not ready_checks(api, ticket, review):
            plan = simple("skip")
        elif not threads and not discussion and existing_clean_review(ticket, comments, reviews):
            plan = simple("ready", "The required checks passed and an independent review found no outstanding findings.")
    else:
        if event["kind"] == "pull_request_review_comment":
            thread = next((t for t in threads if t["id"] == event["root"]), None)
            if thread is None:
                plan = simple("skip")
            elif was_sent(inline, marker(event["id"])):
                plan = simple("skip")
        if was_sent(comments, marker(event["id"])):
            plan = simple("skip")
        if plan is None and previous_fixes(api, number, event)[0]:
            plan = simple("skip")

    if plan and plan["action"] == "skip" and final:
        return
    ticket["discussion"] = digest
    ticket["event"] = event["id"]
    ticket["final"] = final
    if plan is None:
        comparison = api.get(f"compare/{ticket['base']}...{ticket['head']}?per_page=1")
        ticket["merge_base"] = comparison["merge_base_commit"]["sha"]
        evidence = {"task": "final review" if final else "respond to feedback",
                    "head": ticket["head"], "merge_base": ticket["merge_base"], "title": pr["title"],
                    "description": pr["body"] or "", "feedback": None if final else event,
                    "unresolved_threads": threads, "conversation_and_reviews": discussion}
        if attempt:
            evidence["reassessment"] = "Recheck the current discussion and verify each replacement has exactly one match at this head."
        if not final and event["kind"] == "ci":
            evidence["failures"] = ci_evidence(api, event)
        save(folder / "review.json", evidence)
        shutil.copyfile(PROJECT_DIR / "prompt.md", folder / "prompt.md")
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
    push_fork(api, ticket, merge_base, plan["edits"], title + "\n\n" + trailer, os.environ["FORK_DEPLOY_KEY"])


def publish(api, run, final_only, attempt, folder):
    expected, plan = read(folder / "ticket.json"), read(folder / "plan.json")
    current = identify(api, run)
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
    if event["kind"] == "pull_request_review_comment" or plan["action"] in {"ready", "fix", "decision", "reply"}:
        state, threads = review_state(api, ticket)
        if not state:
            reassess(api, run, ticket, event, final_only, attempt)
            return
        if not final and "root" in event and not any(t["id"] == event["root"] for t in threads):
            # A maintainer can answer and resolve the thread while this job is running.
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
        if (not awaiting_decision(discussion, ticket["head"]) and not review_in_progress(ticket["head"], comments)
                and ready_checks(api, ticket, state)):
            text = f"@{AUTHOR} Ready for a maintainer's final review at {ticket['head'][:10]}. " + safe_text(plan)
            note(api, number, event, text + "\n\n" + marker("ready-" + ticket["head"] + digest),
                 ready_receipt(ticket["head"], discussion))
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
    if not final and action in {"reply", "skip"}:
        # This may be the final review after CI already passed.
        dispatch(run, True, 0)


def recover(api, run, final_only, attempt):
    current = identify(api, run)
    if not current:
        return
    _, ticket, event = current
    if attempt == 0:
        dispatch(run, final_only, 1)
    else:
        url = f"https://github.com/{CONTROLLER}/actions/runs/{os.environ['GITHUB_RUN_ID']}"
        note(api, ticket["number"], event, f"@{AUTHOR} PR Steward needs help after a retry. "
             f"Please check the [workflow run]({url}).", marker("error-" + event["id"]))


if __name__ == "__main__":
    api = GitHub(BASE)
    folder = Path(os.environ["RUNNER_TEMP"]) / "steward"
    folder.mkdir(exist_ok=True)
    if sys.argv[1] == "fetch-evidence":
        fetch_evidence(BASE, read(folder / "ticket.json"), folder / "source.git")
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
