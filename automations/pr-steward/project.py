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


def dispatch_input(payload, controller, ref):
    repository = payload["repository"]
    if not controller or repository["full_name"] != controller or ref != "refs/heads/" + repository["default_branch"]:
        raise ValueError("Expected a dispatch to the controller's default branch")
    args = payload["inputs"]
    run_id, attempt = args["source_run_id"], int(args.get("attempt") or 0)
    if not re.fullmatch(r"[1-9][0-9]{0,19}", run_id) or not 0 <= attempt <= 2:
        raise ValueError("Invalid source run or retry number")
    return args["source_repository"], run_id, args.get("final_only") == "true", attempt


def main():
    payload = json.loads(Path(os.environ["GITHUB_EVENT_PATH"]).read_text())
    source, run_id, _, _ = dispatch_input(payload, os.environ["GITHUB_REPOSITORY"], os.environ["GITHUB_REF"])
    _, policy = load_project(source)
    owner, repo = source.split("/")
    enabled = source in os.environ.get("ACTIVE_PROJECTS", "").split()
    with open(os.environ["GITHUB_OUTPUT"], "a", encoding="utf-8") as out:
        for name, value in (("owner", owner), ("repo", repo), ("environment", policy["environment"]),
                            ("enabled", str(enabled).lower())):
            print(f"{name}={value}", file=out)
    print(f"Received {source} run {run_id}. Automated handling is {'enabled' if enabled else 'paused'}.")


if __name__ == "__main__":
    main()
