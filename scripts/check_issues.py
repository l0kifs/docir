"""Checks GitHub issues against .claude/rules/issue-triage.md: one issue-type label, a Severity
and a Category from the rule's lists, and a `Why <severity>:` line on a critical or high issue.

    uv run python scripts/check_issues.py [--list] [--since YYYY-MM-DD] [NUMBER...]

With numbers it checks those issues, open or closed; without, every open issue, or the open ones
created on or after --since (a UTC date, as GitHub keeps it). With --list it prints every issue
read as a Markdown table (number, title, issue type, severity, category, problems) instead of
only the broken ones. It reads GitHub through `gh`, so it runs on a developer's machine and is
not a CI gate. The values are read from the table that opens the body (field names across the
top, values in the row below) or, in a body GitHub's issue form wrote, from its `### Severity`
answers.

Exit 0: every issue read follows the rule; 1: some do not; 2: bad arguments or `gh` failed.
"""

from __future__ import annotations

import argparse
import datetime
import json
import re
import subprocess
import sys
import time
from collections.abc import Callable
from typing import Any

PROG = "scripts/check_issues.py"
RULE = ".claude/rules/issue-triage.md"
ISSUE_TYPES = ("bug", "feature", "question")
SEVERITIES = ("critical", "high", "medium", "low")
CATEGORIES = ("test", "tooling", "documentation", "functional", "UX", "UI")
FIELDS = (("Severity", SEVERITIES), ("Category", CATEGORIES))
COLUMNS = ("Area", "Severity", "Category", "Build", "Found")
NEEDS_WHY = ("critical", "high")
# The form's question for the reason; its answer stands in for the `Why <severity>:` line.
FORM_WHY = "Why critical or high"
FORM_NO_ANSWER = "_No response_"
GH_FIELDS = "number,title,labels,body"
# Far above the repo's issue count; `gh` lists 30 by default.
LIST_LIMIT = "2000"
# GitHub's API answers 502/503/504 now and then; a retry a few seconds later usually works.
GH_TRIES = 3
GH_PAUSE_SECS = 5
GATEWAY_ERROR = re.compile(r"HTTP 50[234]")
SEPARATOR_CELL = re.compile(r"^:?-+:?$")
LIST_HEADER = (
    "| # | Title | Issue type | Severity | Category | Problems |\n|---|---|---|---|---|---|"
)

Issue = dict[str, Any]


def cells(line: str) -> list[str]:
    return [cell.strip() for cell in line.strip().strip("|").split("|")]


def opening_table(body: str) -> list[list[str]] | None:
    """The rows of the table that opens `body`, separator rows left out, or None."""
    rows = []
    for line in body.lstrip("\r\n").splitlines():
        if not line.lstrip().startswith("|"):
            break
        row = cells(line)
        if not all(SEPARATOR_CELL.match(cell) for cell in row):
            rows.append(row)
    return rows or None


def form_answer(body: str, name: str) -> str | None:
    """The first line under the `### name` heading of a body GitHub's issue form wrote, or None."""
    if not body.lstrip().startswith("###"):
        return None
    match = re.search(
        rf"^###\s*{re.escape(name)}[ \t]*\r?\n\s*(\S[^\r\n]*)",
        body,
        re.MULTILINE | re.IGNORECASE,
    )
    return match.group(1).strip() if match else None


def field(body: str, name: str) -> str | None:
    """The value of the field `name`, or None when the body does not give it."""
    rows = opening_table(body)
    if rows is None:
        return form_answer(body, name)
    header = [cell.lower() for cell in rows[0]]
    if name.lower() not in header or len(rows) < 2:
        return None
    column = header.index(name.lower())
    return rows[1][column] if column < len(rows[1]) else ""


def is_reason(text: str | None) -> bool:
    """True for a written reason: not empty, not the form's no-answer, not the rule's
    placeholder."""
    text = (text or "").strip()
    return bool(text) and text != FORM_NO_ANSWER and not text.startswith("<")


def has_why(body: str, severity: str) -> bool:
    line = re.search(rf"^Why {severity}:[ \t]*([^\r\n]*)$", body, re.MULTILINE | re.IGNORECASE)
    return is_reason(line.group(1) if line else form_answer(body, FORM_WHY))


def is_one_of(value: str, allowed: tuple[str, ...]) -> bool:
    return value.lower() in (choice.lower() for choice in allowed)


def text_of(issue: Issue) -> str:
    """The issue's body with Windows line ends made plain, or "" when it has none."""
    return (issue["body"] or "").replace("\r\n", "\n")


def issue_types(issue: Issue) -> list[str]:
    return [label["name"] for label in issue["labels"] if label["name"].lower() in ISSUE_TYPES]


def problems(issue: Issue) -> list[str]:
    """What in `issue` breaks the rule, one phrase each; empty when it follows the rule."""
    types = issue_types(issue)
    found = []
    if len(types) != 1:
        found.append(
            f"needs one issue-type label of {', '.join(ISSUE_TYPES)}; "
            f"has {', '.join(types) or 'none'}"
        )
    found.extend(body_problems(text_of(issue)))
    return found


def body_problems(body: str) -> list[str]:
    rows = opening_table(body)
    if rows is not None and [cell.lower() for cell in rows[0]] != [c.lower() for c in COLUMNS]:
        return [f"the opening table's columns must be {', '.join(COLUMNS)}"]
    found = []
    for name, allowed in FIELDS:
        value = field(body, name)
        if value is None:
            found.append(f"no {name}")
        elif not is_one_of(value, allowed):
            found.append(f"{name} '{value}' is not one of {', '.join(allowed)}")
    severity = (field(body, "Severity") or "").lower()
    if severity in NEEDS_WHY and not has_why(body, severity):
        found.append(f"no 'Why {severity}:' line for a {severity} issue")
    return found


def list_row(issue: Issue) -> str:
    """One Markdown table row: number, title, issue type, severity, category, problems."""
    types = issue_types(issue)
    body = text_of(issue)
    values = [
        str(issue["number"]),
        issue["title"],
        types[0] if len(types) == 1 else "?",
        field(body, "Severity") or "?",
        field(body, "Category") or "?",
        "; ".join(problems(issue)) or "ok",
    ]
    return "| " + " | ".join(value.replace("|", "\\|") for value in values) + " |"


def gh(
    args: list[str],
    run: Callable[..., Any] = subprocess.run,
    pause: float = GH_PAUSE_SECS,
) -> Any:
    """`gh args` parsed as JSON; a gateway error is retried, any other failure exits 2."""
    for attempt in range(1, GH_TRIES + 1):
        done = run(["gh", *args], capture_output=True, text=True)
        if done.returncode == 0:
            return json.loads(done.stdout)
        if not GATEWAY_ERROR.search(done.stderr) or attempt == GH_TRIES:
            break
        time.sleep(pause)
    sys.stderr.write(f"{PROG}: gh {' '.join(args)} failed: {done.stderr.strip()}\n")
    sys.exit(2)


def fetch(numbers: list[int], since: datetime.date | None) -> list[Issue]:
    if numbers:
        return [gh(["issue", "view", str(number), "--json", GH_FIELDS]) for number in numbers]
    args = ["issue", "list", "--state", "open", "--limit", LIST_LIMIT, "--json", GH_FIELDS]
    if since:
        args += ["--search", f"created:>={since.isoformat()}"]
    return gh(args)


def parse_args(argv: list[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(prog=PROG, description=(__doc__ or "").split("\n\n")[0])
    parser.add_argument(
        "--list", action="store_true", help="print every issue read as a Markdown table"
    )
    parser.add_argument(
        "--since",
        type=datetime.date.fromisoformat,
        help="open issues created on or after this UTC date",
    )
    parser.add_argument("numbers", nargs="*", type=int, metavar="NUMBER", help="issues to check")
    args = parser.parse_args(argv)
    if args.numbers and args.since:
        parser.error("give issue numbers or --since, not both")
    return args


def main(argv: list[str]) -> int:
    args = parse_args(argv)
    issues = sorted(fetch(args.numbers, args.since), key=lambda issue: issue["number"])
    broken = 0
    if args.list:
        print(LIST_HEADER)
    for issue in issues:
        found = problems(issue)
        broken += bool(found)
        if args.list:
            print(list_row(issue))
        elif found:
            print(f"#{issue['number']} {issue['title']}: {'; '.join(found)}")
    sys.stderr.write(f"{PROG}: {broken} of {len(issues)} issues break {RULE}\n")
    return 1 if broken else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
