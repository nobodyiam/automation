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

"""GitHub API and a non-forcing, compare-and-swap push to the original fork branch."""

import io
import json
import os
from pathlib import Path
import re
import shlex
import subprocess
import tempfile
from urllib.parse import quote
import zipfile


class GitHub:
    def __init__(self, repo, token=None):
        self.token = token
        self.repo = repo
        self.prefix = f"repos/{repo}/"

    def _api(self, args, data=None):
        return subprocess.run(
            ["gh", "api", "--hostname", "github.com", *args],
            input=None if data is None else json.dumps(data).encode(),
            check=True, capture_output=True, timeout=90,
            env={**os.environ, "GH_TOKEN": self.token} if self.token else None,
        ).stdout

    def request(self, path, method="GET", data=None, pages=False):
        args = ["--method", method]
        if pages:
            args += ["--paginate", "--slurp"]
        if data is not None:
            args += ["--input", "-"]
        raw = self._api(args + [path], data)
        value = json.loads(raw) if raw else None
        if pages:
            return [item for page in value for item in page]
        return value

    def get(self, path):
        return self.request(self.prefix + path)

    def job_log(self, job_id):
        # Job logs contain ANSI color codes. Capture the bytes and never replay them.
        path = self.prefix + f"actions/jobs/{job_id}/logs"
        try:
            return self._api(["--allow-escape-sequences", path])
        except subprocess.CalledProcessError as error:
            if b"unknown flag: --allow-escape-sequences" not in (error.stderr or b""):
                raise
            return self._api([path])

    def artifact_plan(self, artifact_id):
        data = self._api([self.prefix + f"actions/artifacts/{artifact_id}/zip"])
        with zipfile.ZipFile(io.BytesIO(data)) as archive:
            return json.loads(archive.read("plan.json"))

    def list(self, path):
        return self.request(self.prefix + path, pages=True)

    def post(self, path, data):
        return self.request(self.prefix + path, "POST", data)

    def graphql(self, query, **variables):
        try:
            result = self.request("graphql", "POST", {"query": query, "variables": variables})
        except subprocess.CalledProcessError as error:
            # gh exits nonzero for GraphQL field errors. Log their type and path,
            # without logging the response data or any comment bodies.
            try:
                errors = json.loads(error.stdout)["errors"]
            except (ValueError, KeyError, TypeError):
                raise error
            fields = [(e.get("type"), e.get("path")) for e in errors]
            raise RuntimeError(f"GitHub GraphQL field errors: {fields}") from error
        if result.get("errors"):
            raise ValueError("GitHub rejected the GraphQL operation")
        return result["data"]


def query_string(value):
    return quote(value, safe="")


class UnpublishableEdit(ValueError):
    """The proposed edit needs a human decision before it can be published."""


class InvalidReplacement(UnpublishableEdit):
    """Codex can try rebuilding this replacement against the current text."""


def fetch_evidence(repo, ticket, directory):
    """Make the complete PR diff and both trees readable, without checking out any PR files."""
    history = ticket.get("review_commits", [])
    revisions = list(dict.fromkeys([ticket["merge_base"], ticket["head"], *history]))
    if not all(re.fullmatch(r"[0-9a-f]{40}", oid) for oid in revisions):
        raise ValueError("Expected immutable Git object IDs")
    env = {"PATH": os.environ["PATH"], "HOME": str(directory.parent), "GIT_CONFIG_NOSYSTEM": "1",
           "GIT_TERMINAL_PROMPT": "0"}
    subprocess.run(["git", "init", "--bare", "-q", str(directory)], env=env, check=True)
    depth = "--depth=2" if history else "--depth=1"
    subprocess.run(["git", "fetch", "--no-tags", depth, f"https://github.com/{repo}.git", *revisions],
                   cwd=directory, env=env, check=True, timeout=180)


def edit_files(edits, sources):
    if not isinstance(edits, list) or not edits:
        raise InvalidReplacement("The proposed fix has no exact replacements. Please clarify the intended change.")
    result = {}
    for edit in edits:
        name, before, after = edit["path"], edit["before"], edit["after"]
        if (name not in sources or not before or before == after
                or any(ord(ch) < 32 and ch not in "\r\n\t" for ch in before + after)):
            raise InvalidReplacement("I could not verify the proposed text change. Please clarify the intended edit.")
        current = result.get(name, sources[name])
        if current.count(before) != 1:
            raise InvalidReplacement("The proposed replacement has no unique match at this head. Which occurrence should change?")
        result[name] = current.replace(before, after, 1)
    if not any(value != sources[name] for name, value in result.items()):
        raise InvalidReplacement("The proposed edits cancel each other. Please confirm the intended result.")
    return result


def fork_ssh_command(api, root, key):
    if not key or not key.strip():
        raise ValueError(f"Missing fork deploy key for {api.repo}. Check the environment secret "
                         "and its mapping in both PR Steward workflows.")
    private = root / "deploy"
    private.touch(mode=0o600)
    private.write_text(key.rstrip() + "\n")
    hosts = root / "known_hosts"
    hosts.write_text("".join("github.com " + k + "\n" for k in api.request("meta")["ssh_keys"]))
    return shlex.join([
        "ssh", "-F", "/dev/null", "-o", "BatchMode=yes", "-o", "IdentitiesOnly=yes",
        "-o", "StrictHostKeyChecking=yes", "-o", "HostKeyAlias=github.com",
        "-o", f"UserKnownHostsFile={hosts}", "-i", str(private), "-p", "443",
    ])


def verify_fork_key(api, repo, key):
    """Authenticate to GitHub's push service without changing any remote refs."""
    with tempfile.TemporaryDirectory() as tmp:
        env = {"PATH": os.environ["PATH"], "HOME": tmp, "GIT_CONFIG_NOSYSTEM": "1",
               "GIT_TERMINAL_PROMPT": "0", "GIT_SSH_COMMAND": fork_ssh_command(api, Path(tmp), key)}
        for args in (
            ["init", "--bare", "-q"],
            ["fetch", "--no-tags", "--depth=1", f"https://github.com/{repo}.git", "HEAD"],
            ["push", "--dry-run", f"ssh://git@ssh.github.com:443/{repo}.git",
             "FETCH_HEAD:refs/heads/pr-steward-key-check"],
        ):
            subprocess.run(["git", *args], cwd=tmp, env=env, check=True, timeout=120)
    print(f"SSH push dry run succeeded for {repo}. No remote refs were updated.")


def push_fork(api, ticket, merge_base, edits, message, key):
    """Use only public Git objects. No checkout, PR hooks, filters, or tests run here."""
    repo, ref, old = ticket["repo"], ticket["ref"], ticket["head"]
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        ssh_command = fork_ssh_command(api, root, key)
        hooks = root / "hooks"
        hooks.mkdir()
        # receive-pack compares the advertised remote OID again when it updates
        # the ref. The hook also rejects a rewind to an ancestor of our parent.
        hook = hooks / "pre-push"
        hook.write_text(
            '#!/bin/sh\nset -eu\nread -r local_ref local_oid remote_ref remote_oid\n'
            '[ "$remote_ref" = "$STEWARD_REF" ] && [ "$remote_oid" = "$STEWARD_PARENT" ] '
            '&& [ "$local_oid" = "$STEWARD_NEW" ] && ! read -r extra\n'
        )
        hook.chmod(0o700)
        env = {
            "PATH": os.environ["PATH"], "HOME": tmp, "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_TERMINAL_PROMPT": "0", "GIT_NO_REPLACE_OBJECTS": "1", "GIT_LITERAL_PATHSPECS": "1",
            "GIT_AUTHOR_NAME": "PR Steward", "GIT_COMMITTER_NAME": "PR Steward",
            "GIT_AUTHOR_EMAIL": "41898282+github-actions[bot]@users.noreply.github.com",
            "GIT_COMMITTER_EMAIL": "41898282+github-actions[bot]@users.noreply.github.com",
            "STEWARD_PARENT": old, "STEWARD_REF": f"refs/heads/{ref}",
        }

        def git(*args, payload=None):
            return subprocess.run(
                ["git", "-c", f"core.hooksPath={hooks}", *args], cwd=root, env=env,
                input=payload, check=True, capture_output=True, timeout=120,
            ).stdout

        git("init", "--bare", "-q")
        git("check-ref-format", "refs/heads/" + ref)
        git("fetch", "--no-tags", "--depth=1", f"https://github.com/{repo}.git", "refs/heads/" + ref)
        if git("rev-parse", "FETCH_HEAD").decode().strip() != old:
            raise ValueError("The branch changed before the fix could be pushed")
        git("fetch", "--no-tags", "--depth=1", f"https://github.com/{api.repo}.git", merge_base)
        changed = set(git("diff", "--name-only", "--no-renames", "-z", merge_base, old).split(b"\0"))
        sources, modes = {}, {}
        for name in dict.fromkeys(edit["path"] for edit in edits):
            path = name.encode()
            if not path or path not in changed:
                raise UnpublishableEdit("The proposed fix needs a file outside the PR diff. Should the change be expanded?")
            entry = git("ls-tree", "-z", old, "--", name).removesuffix(b"\0").partition(b"\t")
            metadata = entry[0].split()
            if entry[2] != path or len(metadata) != 3 or metadata[0] not in {b"100644", b"100755"} or metadata[1] != b"blob":
                raise UnpublishableEdit("The fix needs a file operation I cannot verify as a text replacement. How should it be handled?")
            data = git("cat-file", "blob", metadata[2].decode())
            text = data.decode("utf-8", errors="surrogateescape")
            if "\x00" in text or re.search(r"[\udc80-\udcff]", text):
                raise UnpublishableEdit("The fix needs a non-text edit. Please confirm how this file should be updated.")
            sources[name], modes[name] = text, metadata[0].decode()
        contents = edit_files(edits, sources)
        git("read-tree", old)
        for name, content in contents.items():
            oid = git("hash-object", "-w", "--stdin", payload=content.encode()).decode().strip()
            git("update-index", "--cacheinfo", modes[name], oid, name)
        tree = git("write-tree").decode().strip()
        new = git("commit-tree", tree, "-p", old, payload=message.encode()).decode().strip()
        env["STEWARD_NEW"] = new
        env["GIT_SSH_COMMAND"] = ssh_command
        git("push", f"ssh://git@ssh.github.com:443/{repo}.git", f"{new}:refs/heads/{ref}")
        return new
