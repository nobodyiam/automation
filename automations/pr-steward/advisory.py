"""Reconcile contributor review findings and render one advisory GitHub review."""

import re

from events import BASE
from review import MAX_RESPONSE_LENGTH, safe_text


# Only the publisher can insert these delimiters. Keep new body findings separate
# from context and cumulative updates, even when GitHub has no usable diff hunk.
FINDING = "<!-- steward-finding -->"
SUMMARY_END = "<!-- steward-review:v1 -->"
ACTIVE = {"blocking": "Blocking", "non_blocking": "Non-blocking", "needs_judgment": "Needs judgment"}
LOCATION = re.compile(r"([\w./-]+)(?::|#L)([1-9]\d*)")


def previous_sources(threads, discussion):
    """Index original bot findings, never a subsequent recap of those findings."""
    sources = {}
    for item in [*threads, *discussion]:
        if not item.get("steward"):
            continue
        if "resolved" in item:
            sources[f"discussion_r{item['id']}"] = {
                "thread": item["id"], "path": item["path"], "line": item.get("line"),
            }
        elif item.get("state"):
            key = f"pullrequestreview-{item['id']}"
            body, version, _ = item["body"].partition(SUMMARY_END)
            if not version:
                # Old reviews can mix prose, inline recaps and standalone issues.
                sources[key] = {"legacy_review": item["id"]}
            else:
                for index, text in enumerate(body.split(FINDING)[1:], 1):
                    sources[f"{key}.{index}"] = {"review": item["id"], "text": text.strip()}
    return sources


def has_impact_reference(item, source):
    """Check the citation. The reviewer verifies what the cited code actually does."""
    basis = item.get("impact_basis")
    refs = LOCATION.findall(item["text"])
    if basis == "direct_failure":
        # A new inline finding can point directly to the failure. An old thread
        # may have moved, so its original coordinates cannot establish impact.
        anchored = source is None and item.get("path") and type(item.get("line")) is int and item["line"] > 0
        return bool(refs or anchored)
    if basis == "contract":
        return bool(refs)
    if basis == "consumer":
        # Repeating the producer's location doesn't identify a downstream caller.
        anchor = source or item
        path, line = anchor.get("path") or "", anchor.get("line")
        return any(str(line) != number or not (path == ref or path.endswith("/" + ref))
                   for ref, number in refs)
    return False


def calibrate(item, source=None):
    """Apply one policy before rendering, sorting or counting any active finding."""
    severity, status = item.get("severity"), item.get("status")
    if (severity not in ("P1", "P2", "P3") or status not in ACTIVE
            or severity == "P1" and status == "non_blocking"
            or severity == "P3" and status != "non_blocking"):
        raise ValueError("Invalid finding severity or status")
    text = safe_text(item)
    basis = item.get("impact_basis")
    if basis == "unverified_compatibility":
        if status == "needs_judgment":
            severity = "P2"
        else:
            severity, status = "P3", "non_blocking"
    elif severity == "P1" and not has_impact_reference(item, source):
        # Keep the concern visible without counting an unsupported blocker.
        severity, status = "P2", "needs_judgment"
    return dict(item, severity=severity, status=status, text=text, label=f"**{severity} · {ACTIVE[status]}**")


def reconcile(plan, sources):
    """Require a disposition for every original finding, including outdated threads."""
    previous = plan.get("previous", [])
    if (len(previous) != len(sources)
            or {item["source"] for item in previous} != sources.keys()):
        raise ValueError("Expected exactly one assessment per previous Steward source")
    active, closed = [], []
    for item in previous:
        status = item["status"]
        if status in ACTIVE:
            active.append(calibrate(item, sources[item["source"]]))
            continue
        if item.get("severity") is not None:
            raise ValueError("Inactive findings cannot have a severity")
        if status == "context" and "legacy_review" in sources[item["source"]] and item["text"] == "":
            continue
        if status not in ("addressed", "obsolete"):
            raise ValueError("Invalid previous finding status")
        text = safe_text(item)
        if status == "addressed" and not LOCATION.search(text):
            raise ValueError("Addressed findings require a current path and line")
        closed.append(dict(item, label=status.capitalize(), text=text))
    if active and plan["verdict"] == "clean":
        raise ValueError("A clean assessment cannot have outstanding Steward findings")
    return sorted(active, key=lambda item: item["severity"]), closed


def summary(number, findings, active, closed):
    issues = [*findings, *active]
    blocking = sum(item["status"] == "blocking" for item in issues)
    if blocking:
        decision = "Changes recommended"
    elif any(item["status"] == "needs_judgment" for item in issues):
        decision = "Needs maintainer judgment"
    else:
        decision = "No blocking findings"
    addressed = sum(item["status"] == "addressed" for item in closed)
    counts = (f"{blocking} blocking · {len(findings)} new · {len(active)} carried over · "
              f"{addressed} addressed · {len(closed) - addressed} obsolete")
    paragraphs = [f"**Review summary — {decision}**\n\n{counts}"]
    if active or closed:
        rows = []
        for item in [*active, *closed]:
            anchor = item["source"].split(".")[0]
            url = f"https://github.com/{BASE}/pull/{number}#{anchor}"
            rows.append(f"- [{item['label']}]({url}) {item['text']}")
        paragraphs.append("**Previous findings rechecked at this head**\n\n" + "\n".join(rows))
    return "\n\n".join(paragraphs)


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


def review_content(number, plan, files, sources):
    """Return a review or None when only another reviewer's findings remain."""
    verdict, findings = plan["verdict"], plan.get("findings", [])
    if verdict == "findings":
        if not findings:
            raise ValueError("Missing structured findings")
    elif verdict not in ("already_reported", "clean") or findings or plan["text"]:
        raise ValueError("Missing or inconsistent contributor assessment")

    active, closed = reconcile(plan, sources)
    if verdict == "already_reported" and not active:
        return None
    findings = [calibrate(item) for item in findings]
    context = safe_text(plan) if plan["text"].strip() else ""

    paths = {finding["path"] for finding in findings}
    locations = {
        file["filename"]: set(diff_lines(file.get("patch") or ""))
        for file in files if file["filename"] in paths
    }
    comments, paragraphs = [], []
    texts = [context] if context else []
    texts.extend(item["text"] for item in [*active, *closed])
    for finding in findings:
        text, label = finding["text"], finding["label"]
        texts.append(text)
        path, line, side = finding["path"], finding["line"], finding["side"]
        valid_line = type(line) is int and line > 0
        if valid_line and (side, line) in locations.get(path, ()):
            comments.append({"path": path, "line": line, "side": side, "body": f"{label} {text}"})
            continue
        # A filename can contain Markdown, mentions or even newlines.
        location = ""
        if valid_line and re.fullmatch(r"[\w./ -]+", path):
            location = f"`{path}:{line}` " + ("(LEFT) " if side == "LEFT" else "")
        paragraphs.append((label, location, text))

    # Keep publisher-generated links, severity labels and markers outside the model budget.
    remaining = MAX_RESPONSE_LENGTH - len("\n\n".join(texts))
    if remaining < 0:
        raise ValueError("Contributor review exceeds the combined text limit")
    body = [summary(number, findings, active, closed)]
    if context:
        body.append(context)
    for label, location, text in paragraphs:
        if len(location) <= remaining:
            text = location + text
            remaining -= len(location)
        body.append(f"{FINDING}\n{label} {text}")
    body.append(SUMMARY_END)
    return "\n\n".join(body), comments
