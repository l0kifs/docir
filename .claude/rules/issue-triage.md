---
paths:
  - ".github/ISSUE_TEMPLATE/**"
  - "scripts/check_issues.py"
  - "tests/scripts/**"
  - "src/docir/modules/agents/infra/templates/feedback/**"
---

# Issue triage

Every open GitHub issue in this repo carries an issue type, a category and a business severity.
This rule overrides any skill's issue template or severity scale, an acceptance-testing skill's
S1-S4 or blocker/major/minor included: rate on this ladder afresh, never by mapping another
scale onto it.

It covers GitHub issues only. The store's `issue` documents (the gap register,
`docir query --type issue`) are not GitHub issues and are not rated here.

The check reads GitHub, so it is not a CI gate (a badly filed issue must not turn an unrelated
pull request red). Run it locally:

- `uv run python scripts/check_issues.py <number>` after filing or editing an issue;
- `uv run python scripts/check_issues.py` to sweep every open issue;
- `uv run python scripts/check_issues.py --list --since <YYYY-MM-DD>` to list issues with their
  number, title, issue type, severity and category (dates are UTC, as GitHub keeps them).

It exits 0 when every issue it read follows this rule. Closed issues are not swept and may keep
older layouts.

## Issue type: exactly one label

"Issue type" means only this label.

- `bug`: something that should work does not. It contradicts the README, a command's `--help`,
  a module's `CONTRACT.md`, an accepted decision in the store, what its own output says, or what
  the previous release did; or docir loses, rewrites, deletes or publishes something without
  being asked, even where nothing written covers it.
- `feature`: new behaviour, or a change to behaviour that works as designed, including a change
  to what an accepted decision chose.
- `question`: a design choice nobody has made yet. Relabel it `bug` or `feature` once it is
  decided, and rate its severity again on that type's ladder. A question about *using* docir is
  not an issue; it belongs in Discussions → Q&A.

Docs follow the same split: docs that are wrong are a `bug`, docs that are missing are a
`feature`, both with the category `documentation`. The `documentation` and `enhancement` labels
are not used. `good first issue` and `help wanted` may sit beside the issue type; they are not
issue types. An open issue labelled `duplicate`, `invalid` or `wontfix` is closed, not triaged.

## The opening table

A body written by hand, a draft from the `docir-feedback` skill included, starts with this table,
nothing above it, these five columns in this order:

| Area | Severity | Category | Build | Found |
|---|---|---|---|---|
| <command or part of docir> | <severity> | <category> | <docir version or commit, or -> | <date first seen> |

Area names the command (`update`, `context`, `check`) or the part (the daemon, the MCP server,
`docir build`, the packaged skill, the release). A critical or high issue adds one line under the
table, `Why <severity>: <reason>`, where the reason names the test of that level it meets, for
example `Why high: context, a core read, drops every graph neighbour and its reply names no way
to get them back.`

An issue filed through GitHub's bug-report or feature-request form keeps the form's sections
(Area, Severity, Why critical or high, Category, and docir version on a bug) instead of the
table; its Found date is the day it was filed. Do not rewrite a form body into a table.

A reporter's rating is a first read. Whoever triages rates the issue again on this ladder and
edits the value where it stands, in the table or in the form's answer.

## Category: what has to change to fix or build it

- `test`: a test or gate, while the product itself works: the test is wrong, missing, flaky or
  never runs. A product defect that a test caught is not `test`.
- `tooling`: developer scripts, the CI workflows, packaging and release: what docir's user never
  runs.
- `documentation`: the docs (README, CONTRIBUTING, `--help` text, the packaged skills, a
  `CONTRACT.md`, the store's own decisions and runbooks), while the product itself is right.
- `functional`: what docir computes, decides or does: ids, writes, the index, ranking, check
  findings, exit codes, and a value or field it reports that it got wrong.
- `UX`: the flow: its steps, flag names, error messages, defaults, and the way forward a reply
  names.
- `UI`: how output is laid out: tables, wrapping at a terminal width, colour, and the published
  site's pages.

When two seem to fit, take the one earlier in this list.

## Business severity

One ladder for every issue type and for docir's users and developers alike, so the backlog sorts
by severity across types. A level means the same harm whatever the type:

- `critical`: someone loses or corrupts documents, ids or the store; something is published or
  exposed that they did not mean to share; or docir hangs.
- `high`: a core flow does the wrong thing or cannot be done, with no way past it in the
  command's own reply; or the project breaks a licence's terms.
- `medium`: someone is misled, stuck or slowed and there is a way past it, or a check gives a
  wrong result every run.
- `low`: nothing anyone does changes, a nice-to-have, or a developer loses a re-run or a few
  minutes.

Core flows for docir's users, agents and people alike, through the CLI or the MCP server:
install or upgrade docir and set up a store (`init`, `self upgrade`, `agent install`); write a
document (`add`, `update`, `archive`, `delete`, a tag rename); read (`get`, `query`, `search`,
`context`); keep the store sound (`reindex`, `check`, `doctor`); and a store one release wrote
being read by another. For developers: the gate suite in CLAUDE.md and cutting a release. Every
other feature is secondary (`docir build`, peer stores, `bench`, `lint --deep`). A way past it
is in the command's own reply when docir itself names it there (an error naming the fix, a
finding's command, the command's `--help`); one that needs the source, a decision document or a
hand edit of the store does not count.

Rate the worst outcome someone can reach, not how often it happens: a rare race that loses a
document is critical, and any work the user made counts, one written description included. Take
the highest level whose test holds.

### Bug: what the defect does

- `critical`: loses or corrupts a document, its id or the store's files, or leaves the store
  unusable until someone repairs it by hand; writes, rewrites or deletes a document the caller
  did not ask to change; publishes, exposes or runs content the user did not mean to (a page
  `docir build` should not contain, a script from a body running on the published site, a draft
  that leaves the machine unreviewed); or a command hangs.
- `high`: a core flow does the wrong thing, including a reply that is wrong in a way that looks
  right and leads the caller to a wrong write, delete or merge, or fails, with no way past it in
  the command's own reply; a developer core flow blocked the same way; or a published wheel
  breaks a licence's terms.
- `medium`: a core flow is wrong but its reply names a way past it; wrong or misleading
  information the caller acts on elsewhere; a step the caller is stuck at until they find the
  way out; a secondary feature broken; a check that gives a wrong result on every run.
- `low`: cosmetic; a wrong word or missing message that changes nothing the caller does; a flaky
  or machine-dependent test; an internal function no user path reaches.

### Feature: what users cannot do while it does not exist

- `critical`: without it users lose documents or data in a way docir does not cause.
- `high`: a core flow cannot be done with docir at all, so users leave docir for it: they
  hand-edit the markdown, or keep a second source of truth beside the store.
- `medium`: a core flow takes extra steps, a wrapper script or another tool today.
- `low`: anything else: a secondary feature, a nice-to-have, a cosmetic change, or time saved
  for developers.

### Question: what today's behaviour does while it is undecided

Rate today's behaviour as the bug it would be if the answer goes against it.

### Documentation category: what a reader who follows the docs runs into

A bug or feature with the category `documentation` is rated by these tests instead of its type's.
An agent follows the packaged skill and `--help` literally, so it counts as a reader:

- `critical`: following them loses work or data, publishes something, or exposes a secret.
- `high`: following them, a core flow fails with no hint why.
- `medium`: they mislead or say nothing about a secondary feature, or the reader has to ask or
  read the code.
- `low`: typos, style, or outdated wording that misleads no one.
