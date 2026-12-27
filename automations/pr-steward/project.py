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

"""Select a checked-in project before granting a workflow any publication credentials."""

import json
import os
from pathlib import Path
import re


PROJECTS = Path(__file__).resolve().parents[2] / "projects"


def load_project(source, root=PROJECTS):
    if (not isinstance(source, str) or not re.fullmatch(r"[A-Za-z0-9-]+/[A-Za-z0-9_.-]+", source)
            or source.split("/")[1] in {".", ".."}):
        raise ValueError("Invalid source repository")
    directory = root / source
    file = directory / "policy.json"
    if not file.is_file():
        raise ValueError("No PR Steward profile for this repository")
    policy = json.loads(file.read_text(encoding="utf-8"))
    if policy["upstream"] != source:
        raise ValueError("The project profile belongs to a different upstream")
    return directory, policy


def write_prompt(directory, filename, output):
    instructions = (Path(__file__).parent / filename).read_text(encoding="utf-8")
    guidance = (directory / "review.md").read_text(encoding="utf-8")
    output.write_text(instructions + "\n" + guidance, encoding="utf-8")


def parse_webhook(raw):
    """Only identifiers cross the dispatch boundary. API objects are fetched by the worker."""
    if len(raw) > 1024:
        raise ValueError("Oversized webhook pointer")
    event = json.loads(raw)
    fields = {
        "issue_comment": {"number", "id", "sender", "sender_node"},
        "pull_request_review_comment": {"number", "id", "sender", "sender_node"},
        "pull_request_review": {"number", "id", "sender", "sender_node"},
        "pull_request": {"number", "sha"},
        "pull_request_review_thread": {"number", "sha"},
        "check_run": {"id"},
        "status": {"id", "sha"},
        "workflow_run": {"id", "run_attempt"},
    }
    optional_flags = {
        "issue_comment": {"review_completed"},
        "pull_request": {"recheck", "reassess"},
    }
    if not isinstance(event, dict) or not isinstance(event.get("event"), str):
        raise ValueError("Invalid webhook pointer")
    expected = fields.get(event["event"])
    allowed_flags = optional_flags.get(event["event"], set())
    required = (expected or set()) | {"event", "delivery"}
    if not expected or not (required <= event.keys() <= required | allowed_flags):
        raise ValueError("Unexpected webhook fields")
    if not re.fullmatch(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}", str(event["delivery"])):
        raise ValueError("Invalid delivery ID")
    for key in expected:
        value = event[key]
        if key == "sha":
            valid = isinstance(value, str) and re.fullmatch(r"[0-9a-f]{40}", value)
        elif key == "sender_node":
            valid = isinstance(value, str) and re.fullmatch(r"[A-Za-z0-9_+=/-]{1,200}", value)
        else:
            valid = type(value) is int and 0 < value <= 2 ** 53 - 1
        if not valid:
            raise ValueError(f"Invalid webhook field: {key}")
    for key in allowed_flags & event.keys():
        if type(event[key]) is not bool:
            raise ValueError(f"Invalid webhook field: {key}")
    if event.get("reassess") and not event.get("recheck"):
        raise ValueError("Only an explicit PR recheck can request a reassessment")
    return event


def dispatch_input(payload, controller, ref):
    repository = payload["repository"]
    if not controller or repository["full_name"] != controller or ref != "refs/heads/" + repository["default_branch"]:
        raise ValueError("Expected a dispatch to the controller's default branch")
    args = payload["inputs"]
    run_id, webhook = args.get("source_run_id"), args.get("webhook_event")
    attempt = int(args.get("attempt") or 0)
    if args.get("verify_fork_key") == "true":
        if run_id or webhook or attempt or args.get("observe_only") == "true" or args.get("final_only") == "true":
            raise ValueError("Fork key verification cannot be combined with PR event processing")
        return args["source_repository"], None, False, 0
    if bool(run_id) == bool(webhook) or not 0 <= attempt <= 2:
        raise ValueError("Expected one event source and a valid retry number")
    if run_id and not re.fullmatch(r"[1-9][0-9]{0,19}", run_id):
        raise ValueError("Invalid source run")
    pointer = parse_webhook(webhook) if webhook else run_id
    return args["source_repository"], pointer, args.get("final_only") == "true", attempt


def main():
    payload = json.loads(Path(os.environ["GITHUB_EVENT_PATH"]).read_text())
    source, pointer, _, _ = dispatch_input(payload, os.environ["GITHUB_REPOSITORY"], os.environ["GITHUB_REF"])
    _, policy = load_project(source)
    owner, repo = source.split("/")
    enabled = source in os.environ.get("ACTIVE_PROJECTS", "").split()
    with open(os.environ["GITHUB_OUTPUT"], "a", encoding="utf-8") as out:
        for name, value in (("owner", owner), ("repo", repo), ("environment", policy["environment"]),
                            ("fork_push_secret", policy["fork_push_secret"]), ("enabled", str(enabled).lower())):
            print(f"{name}={value}", file=out)
    if pointer is None:
        print(f"Checking {policy['fork_push_secret']} for {source} in {policy['environment']}.")
        return
    origin = pointer["delivery"] if isinstance(pointer, dict) else pointer
    print(f"Received {source} event {origin}. Automated handling is {'enabled' if enabled else 'paused'}.")


if __name__ == "__main__":
    main()
