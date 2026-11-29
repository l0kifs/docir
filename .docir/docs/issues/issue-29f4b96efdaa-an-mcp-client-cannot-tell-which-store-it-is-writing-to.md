---
code:
- src/docir/entry_points/mcp/server.py
- src/docir/entry_points/mcp/cmds.py
- src/docir/config/settings.py
code_baseline:
  src/docir/config/settings.py: f98168b58de2
  src/docir/entry_points/mcp/cmds.py: 8e1def613dc9
  src/docir/entry_points/mcp/server.py: f8bb47d18c39
created: '2026-11-29'
description: docir mcp serve names no store in its instructions, store_status or write
  results, so in a repository with no .docir/ a client writes the project's documents
  into the global ~/.docir unwarned.
id: issue-29f4b96efdaa
owner: maintainer
related:
- issue-34b4f0ca1e13
- adr-354a4270ecd8
- adr-20eec6e2e2ca
status: resolved
tags:
- cli
- material
title: An MCP client cannot tell which store it is writing to
type: issue
updated: '2026-11-29'
verified: '2026-11-29'
verified_code:
  src/docir/config/settings.py: f98168b58de2
  src/docir/entry_points/mcp/cmds.py: 8e1def613dc9
  src/docir/entry_points/mcp/server.py: f8bb47d18c39
verified_content: 51294fad21fd
---

**Class:** misleading · **Severity:** major
**Flow:** arch-90c90751344f · **Step:** a client agent's first write over `docir mcp serve`

## Finding

Nothing an MCP client saw named the store the server serves. In a git repository with no
`.docir/`, every write went to the global `~/.docir`, which the CLI warns about on every
command and the MCP server never mentioned. A client agent following the instructions wrote
the project's decisions where the project's team and git history never see them.

## Measured

Acceptance testing of 0.30.4 over `docir mcp serve --transport http`, twice in a git
repository without a store and twice outside one:

- the handshake `instructions` were byte-identical for a project store and the global store;
- `docir_store_status` returned counts and versions, no path and no origin;
- `docir_add` returned a store-relative `path` and `is_error: false`, no `store`;
- only `docir_doctor` said it (`home_origin: global`, finding `global-fallback`), and its
  description says to read it when an answer looks wrong — which a misplaced write never does.

The fix for the CLI ([[issue-34b4f0ca1e13]]) was a `store` field on the write payload and a
stderr warning. Both were added in the CLI's emit layer, after the dispatcher answered, so
the MCP transport — a client of the same dispatcher ([[adr-354a4270ecd8]]) — got neither, and
an MCP client reads no stderr.

## Resolution

The facts belong to the process that resolved the home, which is the MCP server, not the
dispatcher behind it: with the daemon, the dispatcher runs in a process spawned with
`DOCIR_HOME` set, so its own origin is always `env`. So `ServedStore` in
`entry_points/mcp/server.py` is read off the server's `Settings` once and added to results
after the one `Request` each tool makes:

- the instructions open by naming the store and its `home_origin` (`flag`, `env`, `project`,
  `global` — the concept `config/settings.py` defines and `docir doctor` reports);
- `docir_store_status` carries `home` and `home_origin`;
- every write tool's result carries `store`, filled the way the CLI's `with_store` fills it.

In the global-fallback case the CLI's own sentence, now `Settings.global_fallback_warning`
and printed by the CLI through the same method, leads the instructions and rides on
`docir_store_status` and every write result as `warning`. The write is not an error: the
global store is a legitimate default. `tests/entry_points/test_mcp_names_its_store.py`
resolves each store from a real working directory, and all seven of its tests fail on 0.30.4.
