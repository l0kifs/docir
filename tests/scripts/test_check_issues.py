"""scripts/check_issues.py: which GitHub issues break .claude/rules/issue-triage.md.

The checker is the only thing holding the rule, and the issue forms, the rule's own lists and
the `docir-feedback` skill's draft body each restate a part of it. So beside the checker's own
cases, each of those is read here and held to the checker's lists: a dropdown option renamed in
one place and not the other would otherwise file issues the sweep then flags, every one.
"""

from __future__ import annotations

import pathlib
import sys
from types import SimpleNamespace
from typing import Any

import pytest
import yaml

_REPO = pathlib.Path(__file__).resolve().parents[2]
sys.path.insert(0, str(_REPO / "scripts"))

import check_issues  # noqa: E402

LABEL_PROBLEM = "needs one issue-type label of bug, feature, question; has "
CATEGORY_LIST = "test, tooling, documentation, functional, UX, UI"
COLUMNS_PROBLEM = "the opening table's columns must be Area, Severity, Category, Build, Found"

MEDIUM_BUG = """\
| Area | Severity | Category | Build | Found |
|---|---|---|---|---|
| context | medium | functional | 0.30.4 | 2026-11-29 |

## What happened
The neighbours are missing.
"""

HIGH_BUG = """\
| Area | Severity | Category | Build | Found |
|---|---|---|---|---|
| update | high | functional | 0.30.4 | 2026-11-29 |

Why high: update, a core write, edits the wrong file and its reply names no way past it.
"""

LOW_FEATURE = """\
| Area | Severity | Category | Build | Found |
|---|---|---|---|---|
| docir build | low | UI | - | 2026-11-29 |

Add a dark theme to the published site.
"""

# A layout with field and value pairs side by side, which the rule does not accept.
PAIRED_BUG = """\
| Flow | update | Severity | medium | Type | functional |
|---|---|---|---|---|---|
| Build | 0.30.4 | Found | 2026-11-25 |
"""

FORM_BUG = """\
### What happened

update edits the wrong file.

### Severity

critical

### Why critical or high

It rewrites a document the caller did not name.

### Category

functional
"""


def issue(labels: list[str], body: str | None = "") -> dict[str, Any]:
    return {"number": 1, "title": "t", "labels": [{"name": n} for n in labels], "body": body}


def problems(labels: list[str], body: str | None) -> list[str]:
    return check_issues.problems(issue(labels, body))


class TestIssueType:
    def test_an_issue_without_an_issue_type_label_is_flagged(self) -> None:
        assert problems(["help wanted"], LOW_FEATURE) == [LABEL_PROBLEM + "none"]

    def test_an_issue_with_two_issue_type_labels_is_flagged(self) -> None:
        assert problems(["bug", "question"], MEDIUM_BUG) == [LABEL_PROBLEM + "bug, question"]

    def test_the_old_enhancement_label_is_not_an_issue_type(self) -> None:
        assert problems(["enhancement"], LOW_FEATURE) == [LABEL_PROBLEM + "none"]

    def test_a_feature_with_severity_and_category_passes(self) -> None:
        assert problems(["feature"], LOW_FEATURE) == []

    def test_a_question_without_the_table_is_flagged_for_both_fields(self) -> None:
        assert problems(["question"], "Should delete ask first?") == ["no Severity", "no Category"]

    def test_the_documentation_label_is_not_an_issue_type(self) -> None:
        assert problems(["documentation"], LOW_FEATURE) == [LABEL_PROBLEM + "none"]

    def test_a_docs_bug_takes_the_documentation_category(self) -> None:
        body = MEDIUM_BUG.replace("| functional |", "| documentation |")
        assert "| documentation |" in body
        assert problems(["bug"], body) == []

    def test_an_empty_category_is_flagged(self) -> None:
        body = LOW_FEATURE.replace("| UI |", "|  |")
        assert "|  |" in body
        assert problems(["feature"], body) == ["Category '' is not one of " + CATEGORY_LIST]

    def test_an_issue_without_a_type_label_is_still_checked_for_its_fields(self) -> None:
        body = LOW_FEATURE.replace("| low |", "| S4 |")
        assert "| S4 |" in body
        assert problems([], body) == [
            LABEL_PROBLEM + "none",
            "Severity 'S4' is not one of critical, high, medium, low",
        ]


class TestFields:
    def test_a_medium_bug_needs_no_why_line(self) -> None:
        assert problems(["bug"], MEDIUM_BUG) == []

    def test_a_high_bug_with_its_why_line_passes(self) -> None:
        assert problems(["bug"], HIGH_BUG) == []

    def test_a_high_bug_without_a_why_line_is_flagged(self) -> None:
        body = HIGH_BUG.split("\n\nWhy")[0]
        assert problems(["bug"], body) == ["no 'Why high:' line for a high issue"]

    def test_a_why_line_for_another_level_does_not_count(self) -> None:
        body = HIGH_BUG.replace("Why high:", "Why critical:")
        assert problems(["bug"], body) == ["no 'Why high:' line for a high issue"]

    def test_an_empty_why_line_does_not_count(self) -> None:
        body = HIGH_BUG.split("Why high:")[0] + "Why high:\n"
        assert problems(["bug"], body) == ["no 'Why high:' line for a high issue"]

    def test_an_empty_why_line_followed_by_more_text_does_not_count(self) -> None:
        body = HIGH_BUG.split("Why high:")[0] + "Why high:\n\n## What happened\nIt breaks.\n"
        assert problems(["bug"], body) == ["no 'Why high:' line for a high issue"]

    def test_the_rules_placeholder_as_the_why_line_does_not_count(self) -> None:
        body = HIGH_BUG.split("Why high:")[0] + "Why high: <the test below it meets>\n"
        assert problems(["bug"], body) == ["no 'Why high:' line for a high issue"]

    def test_windows_line_ends_read_the_same(self) -> None:
        assert problems(["bug"], HIGH_BUG.replace("\n", "\r\n")) == []

    def test_a_bug_filed_through_the_form_passes(self) -> None:
        assert problems(["bug"], FORM_BUG) == []

    def test_a_critical_form_bug_with_the_why_field_unanswered_is_flagged(self) -> None:
        body = FORM_BUG.replace("It rewrites a document the caller did not name.", "_No response_")
        assert problems(["bug"], body) == ["no 'Why critical:' line for a critical issue"]

    def test_an_unanswered_form_field_is_flagged(self) -> None:
        body = FORM_BUG.replace("\ncritical\n", "\n_No response_\n")
        assert problems(["bug"], body) == [
            "Severity '_No response_' is not one of critical, high, medium, low"
        ]

    def test_the_paired_layout_is_flagged_for_its_columns(self) -> None:
        assert problems(["bug"], PAIRED_BUG) == [COLUMNS_PROBLEM]

    def test_a_table_with_only_some_of_the_columns_is_flagged(self) -> None:
        body = "| Severity | Category |\n|---|---|\n| low | UI |\n"
        assert problems(["bug"], body) == [COLUMNS_PROBLEM]

    def test_a_table_that_does_not_open_the_body_is_not_read(self) -> None:
        body = "## What happened\nIt breaks.\n\n" + MEDIUM_BUG
        assert problems(["bug"], body) == ["no Severity", "no Category"]

    def test_a_table_inside_a_code_fence_is_not_read(self) -> None:
        body = "```\n" + MEDIUM_BUG + "```\n"
        assert problems(["bug"], body) == ["no Severity", "no Category"]

    def test_form_headings_further_down_a_body_are_not_read(self) -> None:
        body = "Some intro.\n\n" + FORM_BUG
        assert problems(["bug"], body) == ["no Severity", "no Category"]

    def test_the_opening_table_may_follow_blank_lines(self) -> None:
        assert problems(["bug"], "\n\n" + MEDIUM_BUG) == []

    def test_a_severity_from_another_scale_is_flagged(self) -> None:
        body = MEDIUM_BUG.replace("| medium |", "| major |")
        assert "| major |" in body
        assert problems(["bug"], body) == [
            "Severity 'major' is not one of critical, high, medium, low"
        ]

    def test_a_category_outside_the_list_is_flagged(self) -> None:
        body = MEDIUM_BUG.replace("| functional |", "| question |")
        assert "| question |" in body
        assert problems(["bug"], body) == ["Category 'question' is not one of " + CATEGORY_LIST]

    def test_values_are_matched_ignoring_case(self) -> None:
        body = MEDIUM_BUG.replace("| medium |", "| Medium |").replace("| functional |", "| ui |")
        assert "| ui |" in body
        assert problems(["bug"], body) == []

    def test_a_table_with_no_value_row_is_flagged_for_both(self) -> None:
        body = "| Area | Severity | Category | Build | Found |\n|---|---|---|---|---|\n"
        assert problems(["bug"], body) == ["no Severity", "no Category"]

    def test_an_empty_body_is_flagged_for_both(self) -> None:
        assert problems(["bug"], None) == ["no Severity", "no Category"]


class TestListRow:
    def test_a_rated_issue_lists_its_values(self) -> None:
        listed = {**issue(["bug", "help wanted"], HIGH_BUG), "number": 44, "title": "a | b"}
        assert check_issues.list_row(listed) == "| 44 | a \\| b | bug | high | functional | ok |"

    def test_an_unrated_issue_lists_what_is_missing(self) -> None:
        listed = {**issue(["enhancement"], "Add a theme."), "number": 7, "title": "Theme"}
        assert check_issues.list_row(listed) == (
            "| 7 | Theme | ? | ? | ? | " + LABEL_PROBLEM + "none; no Severity; no Category |"
        )


class _Run:
    def __init__(self, *results: tuple[int, str, str]) -> None:
        self.results = list(results)
        self.calls = 0

    def __call__(self, *args: Any, **kwargs: Any) -> SimpleNamespace:
        self.calls += 1
        code, out, err = self.results.pop(0)
        return SimpleNamespace(returncode=code, stdout=out, stderr=err)


class TestGh:
    def test_a_gateway_timeout_is_retried(self) -> None:
        run = _Run((1, "", "HTTP 504: 504 Gateway Timeout"), (0, "[]", ""))
        assert check_issues.gh(["issue", "list"], run=run, pause=0) == []
        assert run.calls == 2

    def test_three_gateway_timeouts_give_up_with_exit_2(self) -> None:
        run = _Run(*[(1, "", "HTTP 502: Bad Gateway")] * 3)
        with pytest.raises(SystemExit) as stop:
            check_issues.gh(["issue", "list"], run=run, pause=0)
        assert (stop.value.code, run.calls) == (2, 3)

    def test_any_other_failure_is_not_retried(self) -> None:
        run = _Run((1, "", "GraphQL: Could not resolve to an issue"))
        with pytest.raises(SystemExit) as stop:
            check_issues.gh(["issue", "view", "9"], run=run, pause=0)
        assert (stop.value.code, run.calls) == (2, 1)


class TestMain:
    def test_numbers_and_since_together_are_refused(self) -> None:
        with pytest.raises(SystemExit) as stop:
            check_issues.parse_args(["5", "--since", "2026-11-01"])
        assert stop.value.code == 2

    def test_a_sweep_exits_1_and_names_only_the_broken_issue(
        self, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        good = {**issue(["bug"], MEDIUM_BUG), "number": 2, "title": "good"}
        bad = {**issue(["enhancement"], ""), "number": 1, "title": "bad"}
        monkeypatch.setattr(check_issues, "fetch", lambda numbers, since: [good, bad])
        assert check_issues.main([]) == 1
        out = capsys.readouterr()
        assert out.out.splitlines() == [
            "#1 bad: " + LABEL_PROBLEM + "none; no Severity; no Category"
        ]
        assert "1 of 2 issues break" in out.err


# --- the places that restate the rule -------------------------------------------------------

_FORMS = _REPO / ".github" / "ISSUE_TEMPLATE"
_FEEDBACK = _REPO / "src/docir/modules/agents/infra/templates/feedback/SKILL.md"


def _form(name: str) -> dict[str, Any]:
    return yaml.safe_load((_FORMS / name).read_text(encoding="utf-8"))


def _dropdown(form: dict[str, Any], label: str) -> list[str]:
    for item in form["body"]:
        if item.get("type") == "dropdown" and item["attributes"]["label"] == label:
            return item["attributes"]["options"]
    raise AssertionError(f"the form has no {label!r} dropdown")


def _labels(form: dict[str, Any]) -> list[str]:
    return [
        item["attributes"]["label"]
        for item in form["body"]
        if "label" in item.get("attributes", {})
    ]


@pytest.mark.parametrize(
    ("name", "issue_type"), [("bug_report.yml", "bug"), ("feature_request.yml", "feature")]
)
class TestForms:
    def test_it_applies_its_issue_type_label(self, name: str, issue_type: str) -> None:
        assert _form(name)["labels"] == [issue_type]

    def test_its_dropdowns_offer_exactly_the_checkers_values(
        self, name: str, issue_type: str
    ) -> None:
        form = _form(name)
        assert tuple(_dropdown(form, "Severity")) == check_issues.SEVERITIES
        assert tuple(_dropdown(form, "Category")) == check_issues.CATEGORIES

    def test_it_asks_for_area_and_the_reason_under_the_names_the_checker_reads(
        self, name: str, issue_type: str
    ) -> None:
        labels = _labels(_form(name))
        assert "Area" in labels
        assert check_issues.FORM_WHY in labels

    def test_a_body_it_would_write_passes(self, name: str, issue_type: str) -> None:
        """GitHub writes each answered field as `### <label>` and its answer."""
        answers = {"Severity": "high", "Category": "UX", check_issues.FORM_WHY: "a reason"}
        body = "\n\n".join(
            f"### {label}\n\n{answers.get(label, 'something')}" for label in _labels(_form(name))
        )
        assert problems([issue_type], body) == []


def test_the_rule_names_every_value_the_checker_accepts() -> None:
    rule = (_REPO / ".claude" / "rules" / "issue-triage.md").read_text(encoding="utf-8")
    for value in (*check_issues.ISSUE_TYPES, *check_issues.SEVERITIES, *check_issues.CATEGORIES):
        assert f"`{value}`" in rule, f"the rule no longer names {value!r}"
    assert "| " + " | ".join(check_issues.COLUMNS) + " |" in rule


def test_the_feedback_skills_draft_body_passes() -> None:
    """The skill files its draft with `--body-file`, so the draft is a hand-written body and
    must open with the rule's table; the agent copies the fenced skeleton, so it is checked."""
    skeleton = _FEEDBACK.read_text(encoding="utf-8").split("````markdown\n")[1].split("````")[0]
    found = check_issues.body_problems(skeleton.replace("<", "").replace(">", ""))
    assert found == [], found
